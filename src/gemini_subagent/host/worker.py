"""Single-instance background host command worker for gemini-bus.

Polls the SQLite WAL queue, serializes tasks per Git worktree root while
running distinct workspaces concurrently, enforces a deterministic three-tier
environment via `/bin/bash -c`, streams bounded logs to disk, supports clean
process-group cancellation and timeouts, and publishes `host_state.json`.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import math
import os
import platform
import selectors
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

from gemini_subagent.host import __version__, db, env, output
from gemini_subagent.mcp_common import (
    acquire_exclusive_lock,
    configure_service_logging,
    consume_private_sentinel,
    has_control_chars,
    is_db_busy_error,
    validate_quarantined_workspaces,
)


def _configure_logging() -> None:
    configure_service_logging(
        tag="gemini-bus-worker",
        logger_name=__name__,
        get_logs_dir=db.get_logs_dir,
        filename="worker.log",
    )


logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 0.5
DEFAULT_MAX_WORKERS = 2
DEFAULT_MAX_WORKSPACE_PROBES_PER_TICK = 16
DEFAULT_TASK_TIMEOUT = 120
DEFAULT_QUEUE_TTL = 300
DEFAULT_NOTIFY_MIN_SECONDS = 25.0
DEFAULT_HEARTBEAT_INTERVAL = 20.0
DEFAULT_PRUNE_INTERVAL = 86400.0
DEFAULT_RETENTION_DAYS = 14
DEFAULT_RETENTION_MIN = 50
DEFAULT_SHUTDOWN_GRACE_SECONDS = 135.0
COMPLETE_RETRY_BUSY_TIMEOUT_MS = 500
COMPLETE_RETRY_DELAYS = (0.15, 0.35, 0.7, 1.3)
MAX_PENDING_COMPLETIONS = 128
HOST_STATE_BUSY_TIMEOUT_MS = 500
HOST_STATE_ERROR_LOG_INTERVAL = 30.0
POLL_LOOP_BUSY_TIMEOUT_MS = 1000
QUARANTINE_PROBE_FAILED_RETRY_SECONDS = 15.0
_RECOVERABLE_PERSISTENCE_ERRORS = (sqlite3.OperationalError, OSError)
_CACHED_QUARANTINE = object()


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _env_int(name: str, default: int, *, min_value: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(min_value, int(raw))
    except ValueError:
        logger.warning("Invalid %s=%r (expected integer); falling back to default %d.", name, raw, default)
        return default


def _env_float(name: str, default: float, *, min_value: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
        if math.isfinite(value):
            return max(min_value, value)
    except ValueError:
        pass
    logger.warning("Invalid %s=%r (expected finite number); falling back to default %s.", name, raw, default)
    return default


@dataclass
class WorkerConfig:
    bus_dir: Path
    poll_interval: float = DEFAULT_POLL_INTERVAL
    max_workers: int = DEFAULT_MAX_WORKERS
    max_workspace_probes_per_tick: int = DEFAULT_MAX_WORKSPACE_PROBES_PER_TICK
    task_timeout: int = DEFAULT_TASK_TIMEOUT
    queue_ttl: int = DEFAULT_QUEUE_TTL
    max_log_bytes: int = output.DEFAULT_MAX_LOG_BYTES
    notify: bool = True
    notify_min_seconds: float = DEFAULT_NOTIFY_MIN_SECONDS
    allow_host_commands: bool = True
    allowed_roots: list[str] = field(default_factory=list)
    skip_shell_probe: bool = False
    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL
    retention_days: int = DEFAULT_RETENTION_DAYS
    retention_min: int = DEFAULT_RETENTION_MIN
    shutdown_grace_seconds: float = DEFAULT_SHUTDOWN_GRACE_SECONDS

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        return cls(
            bus_dir=db.get_bus_dir(),
            poll_interval=_env_float("GEMINI_BUS_POLL_INTERVAL", DEFAULT_POLL_INTERVAL, min_value=0.05),
            max_workers=_env_int("GEMINI_BUS_MAX_WORKERS", DEFAULT_MAX_WORKERS, min_value=1),
            max_workspace_probes_per_tick=_env_int(
                "GEMINI_BUS_MAX_WORKSPACE_PROBES_PER_TICK",
                DEFAULT_MAX_WORKSPACE_PROBES_PER_TICK,
                min_value=1,
            ),
            task_timeout=_env_int("GEMINI_BUS_TASK_TIMEOUT", DEFAULT_TASK_TIMEOUT, min_value=1),
            queue_ttl=_env_int("GEMINI_BUS_QUEUE_TTL", DEFAULT_QUEUE_TTL, min_value=1),
            max_log_bytes=_env_int("GEMINI_BUS_MAX_LOG_BYTES", output.DEFAULT_MAX_LOG_BYTES, min_value=1024),
            notify=_env_bool("GEMINI_BUS_NOTIFY", default=True),
            notify_min_seconds=_env_float("GEMINI_BUS_NOTIFY_MIN_SECONDS", DEFAULT_NOTIFY_MIN_SECONDS, min_value=0.0),
            allow_host_commands=_env_bool("GEMINI_BUS_ALLOW_HOST_COMMANDS", default=True),
            allowed_roots=env.parse_allowed_roots(os.environ.get("GEMINI_BUS_ALLOWED_ROOTS")),
            skip_shell_probe=_env_bool("GEMINI_BUS_SKIP_SHELL_PROBE", default=False),
            heartbeat_interval=_env_float("GEMINI_BUS_HEARTBEAT_INTERVAL", DEFAULT_HEARTBEAT_INTERVAL, min_value=1.0),
            retention_days=_env_int("GEMINI_BUS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS, min_value=0),
            retention_min=_env_int("GEMINI_BUS_RETENTION_MIN", DEFAULT_RETENTION_MIN, min_value=0),
        )


def acquire_worker_lock(bus_dir: str | Path | None = None) -> IO[str]:
    """Acquire an exclusive non-blocking flock on worker.lock or raise RuntimeError."""
    lock_path = db.get_worker_lock_path(bus_dir)
    try:
        return acquire_exclusive_lock(lock_path, label="gemini-bus worker")
    except RuntimeError as exc:
        raise RuntimeError(f"Another gemini-bus worker already holds lock {lock_path}") from exc


def release_worker_lock(fh: IO[str] | None) -> None:
    """Release and close the single-instance worker lock file handle."""
    if fh is None:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


def _leader_exited_no_reap(proc: subprocess.Popen[bytes]) -> bool:
    """Check whether proc exited; uses non-reaping waitid where available (Linux).

    Note: macOS Python lacks os.waitid and falls back to proc.poll(), which reaps the
    leader; the group itself stays valid while any member lives, though a negligible
    PID-reuse race exists if the entire group already exited before the final killpg.
    """
    if hasattr(os, "waitid"):
        try:
            res = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            return res is not None
        except ChildProcessError:
            return True
        except OSError:
            pass
    return proc.poll() is not None


def _terminate_process_tree(proc: subprocess.Popen[bytes], grace_seconds: float = 3.0) -> None:
    """Gracefully terminate a process group, escalating unconditionally to SIGKILL before reaping."""
    pgid = proc.pid
    if proc.returncode is not None:
        return
    try:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass

        deadline = time.monotonic() + grace_seconds
        while not _leader_exited_no_reap(proc) and time.monotonic() < deadline:
            time.sleep(0.05)

        # Unconditionally SIGKILL the process group while the leader PID is still unreaped
        # (prevents PID/pgid reuse and kills any TERM-ignoring grandchildren).
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    except Exception as exc:
        logger.debug("Process termination error for pid=%s: %s", pgid, exc)


def _cleanup_lingering_process_group(pgid: int, grace_seconds: float = 0.5) -> bool:
    """Terminate any lingering child processes left in pgid after leader exits; 0ms no-op when empty."""
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except OSError:
        pass

    deadline = time.monotonic() + max(0.05, grace_seconds)
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            break
        time.sleep(0.025)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        pass
    return True


def _process_group_survived(proc: subprocess.Popen[bytes]) -> bool:
    """Reap the leader and give asynchronous group termination a short settling period."""
    deadline = time.monotonic() + 0.2
    while True:
        if proc.poll() is not None:
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                # An inaccessible group after reap may belong to a reused PID.
                return False
            except OSError:
                # A failed probe cannot establish that the workspace is safe.
                pass
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.01)


def send_notification(title: str, message: str) -> None:
    """Send a macOS desktop notification via osascript; never raises."""
    if sys.platform != "darwin":
        return
    try:
        safe_title = title.replace("\r", " ").replace("\n", " ")[:180]
        safe_msg = message.replace("\r", " ").replace("\n", " ")[:180]
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e", "on run argv",
                "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                "-e", "end run",
                "--", safe_msg, safe_title,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        logger.debug("Desktop notification skipped/failed: %s", exc)


class HostCommandWorker:
    """Single-instance host command worker with per-workspace mutual exclusion."""

    def __init__(self, config: WorkerConfig | None = None) -> None:
        self.config = config or WorkerConfig.from_env()
        self._lock = threading.Lock()
        self._host_state_lock = threading.Lock()
        self._last_quarantined_workspaces: list[dict[str, Any]] | None = None
        self._busy_workspaces: set[str] = set()
        self._conservative_pending_tasks: set[str] = set()
        self._conservative_running_workspaces: dict[str, set[str]] = {}
        self._quarantine_probe_cache: dict[str, env.WorkspaceProbeResult] = {}
        self._quarantine_probe_retry_at: dict[str, float] = {}
        self._quarantine_conservative_workspaces: set[str] = set()
        self._pending_quarantines: dict[str, tuple[str, int, str]] = {}
        self._quarantine_changed_during_tick = False
        self._running_task_ids: set[str] = set()
        self._active_futures: set[Future[None]] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._pending_completions: dict[str, dict[str, Any]] = {}
        self._last_persistence_error: str | None = None
        self._host_state_write_failures = 0
        self._last_host_state_error_log_ts: float | None = None
        self._shutdown_requested = False
        self._wake = threading.Event()
        self._last_activity = float("-inf")
        self._started_at = db.utc_now_iso()
        self._last_heartbeat_ts = float("-inf")
        self._last_prune_ts = float("-inf")
        self._exec_env: dict[str, str] = env.build_execution_env()
        self._env_meta: dict[str, Any] = {
            "shell": env.get_login_shell(),
            "env_source": "base",
            "env_degraded": False,
            "env_degraded_reason": None,
            "env_refreshed_at": self._started_at,
        }
        self._worker_lock_fh: IO[str] | None = None

    def stop(self) -> None:
        """Signal the polling loop to stop claiming new tasks."""
        self._shutdown_requested = True
        self._wake.set()

    def _poll_delay(self) -> float:
        with self._lock:
            if self._active_futures:
                return min(0.1, self.config.poll_interval)
            if self._pending_completions or self._pending_quarantines:
                return min(0.25, self.config.poll_interval)
            idle = time.monotonic() - self._last_activity
        for threshold, delay in ((5.0, 0.05), (30.0, 0.1), (300.0, 0.25)):
            if idle <= threshold:
                return min(delay, self.config.poll_interval)
        return min(0.5, self.config.poll_interval)

    def _refresh_env(self, quarantined: list[dict[str, Any]] | None = None) -> None:
        shell = env.get_login_shell()
        if self.config.skip_shell_probe:
            probed: dict[str, str] = {}
            degraded = False
            reason: str | None = None
            env_source = "base"
        else:
            probed, degraded, reason = env.probe_login_shell_env(shell=shell)
            env_source = "base_fallback" if degraded else "login_shell"

        new_exec_env = env.build_execution_env(probed_env=probed)
        new_env_meta = {
            "shell": shell,
            "env_source": env_source,
            "env_degraded": degraded,
            "env_degraded_reason": reason,
            "env_refreshed_at": db.utc_now_iso(),
        }
        with self._lock:
            self._exec_env = new_exec_env
            self._env_meta = new_env_meta
            self._quarantine_probe_cache.clear()
            self._quarantine_probe_retry_at.clear()
        if degraded:
            logger.warning("Login shell env probe degraded to base PATH (%s).", reason)
        self._write_host_state(force=True, quarantined=quarantined)

    def _write_host_state(
        self,
        force: bool = False,
        *,
        quarantined: list[dict[str, Any]] | None | object = None,
    ) -> None:
        # Lock order is strictly _host_state_lock -> _lock (never hold _lock during I/O).
        with self._host_state_lock:
            now_mono = time.monotonic()
            with self._lock:
                quarantine_invalidated = self._quarantine_changed_during_tick
            if quarantine_invalidated:
                quarantined = None
            quarantine_changed = quarantine_invalidated or (
                quarantined is not _CACHED_QUARANTINE
                and quarantined is not None
                and quarantined != self._last_quarantined_workspaces
            )
            if (
                not force and not quarantine_changed and not self._host_state_write_failures
                and now_mono - self._last_heartbeat_ts < self.config.heartbeat_interval
            ):
                return
            with self._lock:
                active_tasks = len(self._running_task_ids)
                pending_completions = len(self._pending_completions)
                degraded = pending_completions > 0
                last_persistence_error = self._last_persistence_error if degraded else None
                meta = dict(self._env_meta)
                exec_path = self._exec_env.get("PATH", "")

            resolved_quarantined: list[dict[str, Any]] | None
            if quarantined is _CACHED_QUARANTINE:
                resolved_quarantined = self._last_quarantined_workspaces
            elif quarantined is None:
                try:
                    with db.db_busy_timeout(HOST_STATE_BUSY_TIMEOUT_MS):
                        resolved_quarantined = db.list_quarantined_workspaces(bus_dir=self.config.bus_dir)
                except Exception:
                    resolved_quarantined = self._last_quarantined_workspaces
                    if resolved_quarantined is None:
                        previous = db.read_host_state(bus_dir=self.config.bus_dir)
                        resolved_quarantined = validate_quarantined_workspaces(
                            (previous or {}).get("quarantined_workspaces")
                        )
            else:
                resolved_quarantined = list(quarantined)  # type: ignore[arg-type]

            payload: dict[str, Any] = {
                "worker_pid": os.getpid(),
                "worker_version": __version__,
                "worker_started_at": self._started_at,
                "heartbeat_at": db.utc_now_iso(),
                "platform": platform.system(),
                "max_workers": self.config.max_workers,
                "default_task_timeout": self.config.task_timeout,
                "queue_ttl": self.config.queue_ttl,
                "max_log_bytes": self.config.max_log_bytes,
                "allow_host_commands": self.config.allow_host_commands,
                "allowed_roots": list(self.config.allowed_roots),
                "active_tasks": active_tasks,
                "degraded": degraded,
                "pending_completions": pending_completions,
                "quarantined_workspaces": resolved_quarantined,
                "path": exec_path,
                **meta,
            }
            if last_persistence_error is not None:
                payload["last_persistence_error"] = last_persistence_error
            try:
                db.write_host_state(payload, bus_dir=self.config.bus_dir)
                self._last_quarantined_workspaces = resolved_quarantined
                # Retry on the next tick if we had no quarantine snapshot to publish.
                if resolved_quarantined is not None:
                    self._last_heartbeat_ts = now_mono
                with self._lock:
                    prev_failures = self._host_state_write_failures
                    self._host_state_write_failures = 0
                    self._last_host_state_error_log_ts = None
                if prev_failures > 0:
                    logger.info(
                        "Recovered host_state.json writes after %d consecutive failure(s).",
                        prev_failures,
                    )
            except Exception as exc:
                with self._lock:
                    self._host_state_write_failures += 1
                    failures = self._host_state_write_failures
                    should_log_error = (
                        self._last_host_state_error_log_ts is None
                        or (now_mono - self._last_host_state_error_log_ts) >= HOST_STATE_ERROR_LOG_INTERVAL
                    )
                    if should_log_error:
                        self._last_host_state_error_log_ts = now_mono
                if should_log_error:
                    logger.error(
                        "Failed to write host_state.json (consecutive_failures=%d): %s",
                        failures,
                        exc,
                    )
                else:
                    logger.debug(
                        "Failed to write host_state.json (suppressed, consecutive_failures=%d): %s",
                        failures,
                        exc,
                    )

    def _check_env_refresh_marker(self, quarantined: list[dict[str, Any]] | None = None) -> None:
        marker = db.get_env_refresh_marker_path(self.config.bus_dir)
        if consume_private_sentinel(marker.parent, marker.name):
            logger.info("Refreshing host shell environment (refresh_env.request detected).")
            self._refresh_env(quarantined)

    def _prune_if_needed(self, conn: sqlite3.Connection | None = None) -> None:
        now_mono = time.monotonic()
        if now_mono - self._last_prune_ts < DEFAULT_PRUNE_INTERVAL:
            return
        try:
            res = db.prune_tasks(
                keep_days=self.config.retention_days,
                keep_min=self.config.retention_min,
                conn=conn,
                bus_dir=self.config.bus_dir,
            )
            self._last_prune_ts = now_mono
            if res["deleted_tasks"] > 0:
                logger.info(
                    "Auto-pruned %d old task(s) and %d log file(s) (%d bytes).",
                    res["deleted_tasks"],
                    res["deleted_logs"],
                    res["freed_bytes"],
                )
        except Exception as exc:
            logger.debug("Auto-prune skipped/failed: %s", exc)

    def _release_workspace_locked(self, ws_key: str | None, task_id: str) -> None:
        """Release all reservations for a claimed task (caller holds self._lock)."""
        self._running_task_ids.discard(task_id)
        self._cancel_events.pop(task_id, None)
        self._conservative_pending_tasks.discard(task_id)
        if ws_key is None:
            return
        self._busy_workspaces.discard(ws_key)
        cons_tids = self._conservative_running_workspaces.get(ws_key)
        if cons_tids is not None:
            cons_tids.discard(task_id)
            if not cons_tids:
                self._conservative_running_workspaces.pop(ws_key, None)

    def _sync_quarantine_workspace_probes(self, quarantined: list[dict[str, Any]] | None = None) -> bool:
        """Probe active quarantined workspaces (cached by key) to preserve conservative/root exclusion.

        Returns True when additional unprobed quarantined workspaces remain for the next poll tick.
        """
        if quarantined is None:
            quarantined = db.list_quarantined_workspaces(bus_dir=self.config.bus_dir)
        active_keys: set[str] = set()
        for item in quarantined:
            raw_ws = item.get("workspace_key")
            if not isinstance(raw_ws, str) or not raw_ws.strip():
                continue
            try:
                active_keys.add(db.canonicalize_cwd(raw_ws))
            except (OSError, ValueError):
                active_keys.add(raw_ws.strip())

        now_mono = time.monotonic()
        with self._lock:
            if self._quarantine_changed_during_tick:
                return True
            active_keys.update(key for key, _, _ in self._pending_quarantines.values())
            if not active_keys:
                self._quarantine_probe_cache.clear()
                self._quarantine_probe_retry_at.clear()
                self._quarantine_conservative_workspaces.clear()
                return False

            cached: dict[str, env.WorkspaceProbeResult] = {
                k: v for k, v in self._quarantine_probe_cache.items() if k in active_keys
            }
            retry_at: dict[str, float] = {
                k: v for k, v in self._quarantine_probe_retry_at.items() if k in active_keys
            }
            env_path = self._exec_env.get("PATH")

        to_probe = [
            k
            for k in sorted(active_keys)
            if k not in cached
            or (cached[k].status == "probe_failed" and now_mono >= retry_at.get(k, 0.0))
        ]
        probe_budget = max(1, int(self.config.max_workspace_probes_per_tick))
        deferred = len(to_probe) > probe_budget
        for q_ws in to_probe[:probe_budget]:
            probe_res = env.probe_workspace_key(q_ws, env_path=env_path)
            cached[q_ws] = probe_res
            if probe_res.status == "probe_failed":
                retry_at[q_ws] = time.monotonic() + QUARANTINE_PROBE_FAILED_RETRY_SECONDS
                logger.warning(
                    "Git workspace probe failed for quarantined workspace=%s (%s); "
                    "holding conservative ancestor/descendant exclusion.",
                    q_ws,
                    probe_res.reason or "unknown",
                )
            else:
                retry_at.pop(q_ws, None)

        # A runtime exclusion can appear and expire between two identical probe snapshots.
        cons_ws = set(active_keys)
        for q_ws in active_keys:
            probe_res = cached.get(q_ws)
            if probe_res is not None and probe_res.status == "git_root":
                try:
                    resolved_root = db.canonicalize_cwd(probe_res.workspace_key)
                except (OSError, ValueError):
                    continue
                cons_ws.add(resolved_root)

        with self._lock:
            if self._quarantine_changed_during_tick:
                return True
            self._quarantine_probe_cache = cached
            self._quarantine_probe_retry_at = retry_at
            self._quarantine_conservative_workspaces = cons_ws
            if deferred:
                self._last_activity = time.monotonic()
        return deferred

    def _sync_pending_workspace_keys(self, conn: sqlite3.Connection | None = None) -> bool:
        """Resolve unresolved pending shell workspace keys within the per-tick probe budget.

        Returns True when additional unresolved unique cwds remain for the next poll tick.
        """
        all_pending = db.list_pending_shell_cwds(self.config.bus_dir, conn=conn)
        all_pending_ids = {task_id for task_id, _cwd, _key in all_pending}
        with self._lock:
            self._conservative_pending_tasks.intersection_update(all_pending_ids)
            env_path = self._exec_env.get("PATH")
        unresolved = [
            (task_id, cwd)
            for task_id, cwd, existing_key in all_pending
            if not (isinstance(existing_key, str) and existing_key.strip())
        ]
        if not unresolved:
            return False

        probe_budget = max(1, int(self.config.max_workspace_probes_per_tick))
        resolved_cache: dict[str, env.WorkspaceProbeResult] = {}
        updates: dict[str, str] = {}
        failed_tids: set[str] = set()
        succeeded_tids: set[str] = set()
        deferred = False
        for task_id, cwd in unresolved:
            if not self.config.allow_host_commands or not env.is_cwd_allowed(cwd, self.config.allowed_roots):
                if (
                    isinstance(cwd, str)
                    and cwd.strip()
                    and not has_control_chars(cwd)
                    and os.path.isabs(os.path.expanduser(cwd.strip()))
                ):
                    try:
                        cwd.encode("utf-8")
                        real_cwd = db.canonicalize_cwd(cwd)
                        real_cwd.encode("utf-8")
                    except (OSError, ValueError, UnicodeEncodeError):
                        continue
                    if not has_control_chars(real_cwd):
                        updates[task_id] = real_cwd
                        succeeded_tids.add(task_id)
                continue
            if cwd not in resolved_cache:
                if len(resolved_cache) >= probe_budget:
                    deferred = True
                    continue
                probe_res = env.probe_workspace_key(cwd, env_path=env_path)
                resolved_cache[cwd] = probe_res
                if probe_res.status == "probe_failed":
                    logger.warning(
                        "Git workspace probe failed for cwd=%s (%s); "
                        "falling back to workspace_key=%s with conservative ancestor/descendant serialization.",
                        cwd,
                        probe_res.reason or "unknown",
                        probe_res.workspace_key,
                    )
            probe_res = resolved_cache[cwd]
            updates[task_id] = probe_res.workspace_key
            if probe_res.status == "probe_failed":
                failed_tids.add(task_id)
            else:
                succeeded_tids.add(task_id)

        if updates:
            db.update_task_workspace_keys(updates, bus_dir=self.config.bus_dir, conn=conn)
        with self._lock:
            self._conservative_pending_tasks.intersection_update(all_pending_ids)
            self._conservative_pending_tasks.update(failed_tids)
            self._conservative_pending_tasks.difference_update(succeeded_tids)
            if deferred:
                self._last_activity = time.monotonic()
        return deferred

    def _drain_stream(
        self,
        proc: subprocess.Popen[bytes],
        writer: output.BoundedLogWriter,
        stop_reading: threading.Event,
    ) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            fd = stdout.fileno()
            drain_deadline: float | None = None
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                while True:
                    finishing = stop_reading.is_set()
                    if finishing:
                        if drain_deadline is None:
                            drain_deadline = time.monotonic() + 2.0
                        remaining = drain_deadline - time.monotonic()
                        if remaining <= 0:
                            logger.warning("Stream still active at the 2s drain limit for task %s", writer.task_id)
                            break
                        wait_timeout = min(0.2, remaining)
                    else:
                        wait_timeout = 0.05
                    try:
                        events = sel.select(timeout=wait_timeout)
                    except (ValueError, OSError) as exc:
                        logger.warning("Stream selector error for task %s: %s", writer.task_id, exc)
                        break
                    if not events:
                        if finishing:
                            break
                        continue
                    try:
                        chunk = os.read(fd, 65536)
                    except InterruptedError:
                        continue
                    except OSError as exc:
                        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                            continue
                        logger.debug("Stream read error for task %s: %s", writer.task_id, exc)
                        break
                    if not chunk:
                        break
                    writer.write_bytes(chunk)
        except (ValueError, OSError) as exc:
            logger.warning("Stream setup error for task %s: %s", writer.task_id, exc)
        finally:
            try:
                stdout.close()
            except OSError:
                pass

    def _maybe_notify(
        self,
        *,
        task_id: str,
        cwd: str,
        status: str,
        exit_code: int | None,
        spawned: bool,
        exec_elapsed: float,
    ) -> None:
        if (
            spawned
            and self.config.notify
            and self.config.notify_min_seconds > 0
            and exec_elapsed >= self.config.notify_min_seconds
        ):
            send_notification(
                title=f"gemini-bus: {status}",
                message=f"{task_id} ({Path(cwd).name}) exit={exit_code}",
            )

    def _queue_pending_completion(self, task_id: str, fields: dict[str, Any], error: str) -> None:
        with self._lock:
            if task_id not in self._pending_completions and len(self._pending_completions) >= MAX_PENDING_COMPLETIONS:
                evicted = next(
                    (tid for tid in self._pending_completions if tid not in self._pending_quarantines),
                    next(iter(self._pending_completions)),
                )
                self._pending_completions.pop(evicted, None)
                logger.warning("Pending completion queue full (%d); evicted oldest task %s.", MAX_PENDING_COMPLETIONS, evicted)
            self._pending_completions[task_id] = dict(fields)
            self._last_persistence_error = error[:300]

    def _clear_pending_completion(self, task_id: str) -> None:
        with self._lock:
            self._pending_completions.pop(task_id, None)
            if not self._pending_completions and not self._pending_quarantines:
                self._last_persistence_error = None

    def _commit_completion(self, task_id: str, fields: dict[str, Any]) -> str:
        # Never clear the running row's PID before its replacement exclusion is durable.
        with self._lock:
            pending = self._pending_quarantines.get(task_id)
        if pending is not None:
            ws_key, pgid, reason = pending
            db.quarantine_workspace(ws_key, task_id, pgid, reason, bus_dir=self.config.bus_dir)
            with self._lock:
                self._pending_quarantines.pop(task_id, None)
                self._quarantine_changed_during_tick = True
        return db.complete_task(task_id=task_id, bus_dir=self.config.bus_dir, **fields)

    def _flush_pending_completions(self) -> bool:
        """Attempt idempotent completion and orphaned quarantine flushes."""
        with self._lock:
            pending_items = list(self._pending_completions.items())
            orphan_quarantines = [
                (tid, entry)
                for tid, entry in self._pending_quarantines.items()
                if tid not in self._pending_completions and tid not in self._running_task_ids
            ]
        if not pending_items and not orphan_quarantines:
            return False
        changed = False
        for task_id, (ws_key, pgid, reason) in orphan_quarantines:
            try:
                with db.db_busy_timeout(COMPLETE_RETRY_BUSY_TIMEOUT_MS):
                    db.quarantine_workspace(ws_key, task_id, pgid, reason, bus_dir=self.config.bus_dir)
            except _RECOVERABLE_PERSISTENCE_ERRORS as exc:
                with self._lock:
                    self._last_persistence_error = str(exc)[:300]
                return changed
            with self._lock:
                self._pending_quarantines.pop(task_id, None)
                self._quarantine_changed_during_tick = True
                if not self._pending_completions and not self._pending_quarantines:
                    self._last_persistence_error = None
            changed = True
            logger.info("Flushed orphaned quarantine for evicted task %s (%s).", task_id, ws_key)
        for task_id, fields in pending_items:
            try:
                with db.db_busy_timeout(COMPLETE_RETRY_BUSY_TIMEOUT_MS):
                    result = self._commit_completion(task_id, fields)
            except _RECOVERABLE_PERSISTENCE_ERRORS as exc:
                with self._lock:
                    self._last_persistence_error = str(exc)[:300]
                break
            self._clear_pending_completion(task_id)
            changed = True
            if result in ("committed", "already_committed"):
                logger.info(
                    "Flushed deferred completion for task %s -> status=%s exit_code=%s (%s)",
                    task_id,
                    fields["status"],
                    fields["exit_code"],
                    result,
                )
            else:
                logger.error("Dropping deferred completion for task %s (result=%s)", task_id, result)
        return changed

    def _persist_completion(self, task_id: str, **fields: Any) -> bool:
        """Bound lock waits plus backoff to about five seconds. Never replay the command."""
        for attempt, delay in enumerate((*COMPLETE_RETRY_DELAYS, 0), start=1):
            try:
                with db.db_busy_timeout(COMPLETE_RETRY_BUSY_TIMEOUT_MS):
                    result = self._commit_completion(task_id, fields)
            except _RECOVERABLE_PERSISTENCE_ERRORS as exc:
                if attempt <= len(COMPLETE_RETRY_DELAYS):
                    time.sleep(delay)
                    continue
                self._queue_pending_completion(task_id, fields, str(exc))
                logger.error(
                    "Could not persist completion for %s after %d attempts: %s. "
                    "Queued for deferred flush in worker tick.", task_id, attempt, exc,
                )
                return False
            self._clear_pending_completion(task_id)
            if result not in ("committed", "already_committed"):
                logger.error("Completion persistence returned %s for task %s", result, task_id)
                return False
            logger.info("Finished task %s -> status=%s exit_code=%s", task_id, fields["status"], fields["exit_code"])
            return True
        return False

    def execute_task(self, task: dict[str, Any], *, ws_key: str | None = None) -> None:
        """Always release the exact key reserved by dispatch, even if a symlink changes."""
        raw_task_id = task.get("id")
        task_id = raw_task_id if isinstance(raw_task_id, str) else repr(raw_task_id)
        if ws_key is None:
            ws_key = task.get("workspace_key") or task.get("cwd") or ""
        with self._lock:
            cancel_event = self._cancel_events.get(task_id) or threading.Event()
        try:
            self._execute_task(task, task_id, ws_key, cancel_event)
        except Exception as exc:
            logger.exception("Failed to finalize task %s", task_id)
            self._persist_completion(task_id, status="failed", exit_code=-1, summary=f"Task finalization failed: {exc}"[:500])
        finally:
            with self._lock:
                refresh_quarantine = ws_key in self._quarantine_conservative_workspaces
                self._release_workspace_locked(ws_key, task_id)
            self._write_host_state(force=True, quarantined=None if refresh_quarantine else _CACHED_QUARANTINE)

    def _launch_task(
        self, task: dict[str, Any], task_id: str, cwd: str, command: str,
        effective_timeout: int, cancel_event: threading.Event,
    ) -> tuple[subprocess.Popen[bytes] | None, int | None, str | None]:
        """Validate a task and return its process or the prelaunch failure details."""
        kind = task.get("kind") or ""
        expires_dt, expiry_err = db.effective_queue_expiry(
            task.get("created_at"),
            task.get("queue_expires_at"),
            self.config.queue_ttl,
        )

        def _prelaunch_cancel_requested() -> bool:
            for attempt in range(3):
                try:
                    with db.db_busy_timeout(500):
                        return db.is_cancel_requested(task_id, bus_dir=self.config.bus_dir)
                except sqlite3.OperationalError as exc:
                    if not is_db_busy_error(exc) or attempt == 2:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            return False

        real_cwd: str | None = None
        cwd_invalid = not cwd.strip() or has_control_chars(cwd)
        cwd_not_abs = not cwd_invalid and not os.path.isabs(os.path.expanduser(cwd.strip()))
        if not cwd_invalid and not cwd_not_abs:
            try:
                real_cwd = db.canonicalize_cwd(cwd)
            except (OSError, ValueError):
                real_cwd = None

        if kind != "shell":
            exit_code = -4
            note = "Rejected legacy non-shell task: gemini-bus removed non-shell execution."
        elif not command.strip():
            exit_code = -4
            note = "Refusing task with missing or empty command."
        elif not self.config.allow_host_commands:
            exit_code = -3
            note = (
                "Host shell commands are disabled on the Worker (GEMINI_BUS_ALLOW_HOST_COMMANDS=0). "
                "Unset it or set GEMINI_BUS_ALLOW_HOST_COMMANDS=1 to allow execution."
            )
        elif cwd_invalid:
            exit_code = -2
            note = f"Working directory does not exist: {cwd}"
        elif cwd_not_abs:
            exit_code = -3
            note = f"Working directory must be an absolute path: {cwd}"
        elif real_cwd is None or not env.is_cwd_allowed(real_cwd, self.config.allowed_roots):
            exit_code = -3
            note = f"Working directory is outside GEMINI_BUS_ALLOWED_ROOTS: {cwd}"
        elif not os.path.isdir(real_cwd):
            exit_code = -2
            note = f"Working directory does not exist: {cwd}"
        elif cancel_event.is_set() or _prelaunch_cancel_requested():
            exit_code = -15
            note = "Command cancelled by user before process launch."
        elif expiry_err is not None or (expires_dt is not None and datetime.now(timezone.utc) >= expires_dt):
            exit_code = -15
            note = expiry_err or "Queued command expired before execution."
        else:
            shell_cmd = env.build_shell_command(command)
            logger.info("Starting task %s in %s (timeout=%ds)", task_id, real_cwd, effective_timeout)
            with self._lock:
                child_env = self._exec_env.copy()
            child_env.pop("SUBAGENT_ALLOW_NESTED", None)
            child_env["GEMINI_BUS_IN_HOST_COMMAND"] = "1"
            child_env["GEMINI_BUS_HOST_TASK_ID"] = task_id
            proc = subprocess.Popen(
                shell_cmd,
                cwd=real_cwd,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                start_new_session=True,
                umask=0o022,
            )
            return proc, None, None
        return None, exit_code, note

    def _monitor_process(
        self, proc: subprocess.Popen[bytes], task_id: str, cancel_event: threading.Event,
        start_mono: float, effective_timeout: int,
    ) -> tuple[str, int | None, str | None]:
        pid_persisted = False
        pid_retry_failures = 0
        next_pid_retry_at = 0.0
        remaining_timeout = effective_timeout - (time.monotonic() - start_mono)
        if remaining_timeout > 0:
            pid_busy_ms = max(50, min(500, int(remaining_timeout * 1000)))
            try:
                with db.db_busy_timeout(pid_busy_ms):
                    db.set_task_pid(task_id, proc.pid, bus_dir=self.config.bus_dir)
                pid_persisted = True
            except sqlite3.OperationalError as exc:
                pid_retry_failures = 1
                next_pid_retry_at = time.monotonic() + (0.2 if is_db_busy_error(exc) else 1.0)
                logger.warning("Could not persist pid=%s for task %s, will retry: %s", proc.pid, task_id, exc)

        while proc.poll() is None:
            now_mono = time.monotonic()
            remaining_timeout = effective_timeout - (now_mono - start_mono)
            if remaining_timeout <= 0:
                return "timed_out", 124, f"Command timed out after {effective_timeout}s."

            if not pid_persisted and now_mono >= next_pid_retry_at:
                poll_busy_ms = max(50, min(500, int(remaining_timeout * 1000)))
                try:
                    with db.db_busy_timeout(poll_busy_ms):
                        db.set_task_pid(task_id, proc.pid, bus_dir=self.config.bus_dir)
                    pid_persisted = True
                    if pid_retry_failures > 0:
                        logger.info(
                            "Persisted pid=%s for task %s after %d busy retry(s).",
                            proc.pid,
                            task_id,
                            pid_retry_failures,
                        )
                except sqlite3.OperationalError as exc:
                    pid_retry_failures += 1
                    backoff = min(2.0, 0.1 * (2 ** min(pid_retry_failures - 1, 4)))
                    next_pid_retry_at = time.monotonic() + backoff
                    if not is_db_busy_error(exc):
                        logger.warning(
                            "SQLite error persisting pid=%s for running task %s (retry in %.2fs): %s",
                            proc.pid,
                            task_id,
                            backoff,
                            exc,
                        )

            now_mono = time.monotonic()
            remaining_timeout = effective_timeout - (now_mono - start_mono)
            if remaining_timeout <= 0:
                return "timed_out", 124, f"Command timed out after {effective_timeout}s."

            if cancel_event.wait(min(0.1, remaining_timeout)):
                return "cancelled", -15, "Command cancelled by user while running."

        return ("done" if proc.returncode == 0 else "failed"), proc.returncode, None

    def _finish_process(
        self, proc: subprocess.Popen[bytes], task_id: str, ws_key: str, status: str,
        stop_reading: threading.Event | None, reader: threading.Thread | None,
    ) -> str | None:
        """Clean up on normal exit, timeout, cancellation or a post-launch exception."""
        cleaned = False
        if status in ("timed_out", "cancelled"):
            _terminate_process_tree(proc)
        elif proc.poll() is None:
            _terminate_process_tree(proc, grace_seconds=0.5)
        else:
            cleaned = _cleanup_lingering_process_group(proc.pid)

        warning = None
        if _process_group_survived(proc):
            warning = f"Workspace quarantined: process group {proc.pid} survived SIGKILL."
            with self._lock:
                self._pending_quarantines[task_id] = (ws_key, proc.pid, warning)
                self._quarantine_conservative_workspaces.add(ws_key)
                self._quarantine_changed_during_tick = True
            logger.error("Task %s: %s", task_id, warning)
        elif cleaned:
            warning = "Cleaned up lingering background child process(es) in task process group."
            logger.warning("Task %s (pgid=%s): %s", task_id, proc.pid, warning)

        if stop_reading is not None:
            stop_reading.set()
        if reader is not None and reader.is_alive():
            reader.join(timeout=2.5)
        if proc.stdout is not None and (reader is None or not reader.is_alive()):
            try:
                proc.stdout.close()
            except OSError:
                pass
        elif reader is not None and reader.is_alive():
            logger.warning(
                "Stream reader thread for task %s is still alive after join; "
                "deferring stdout close to reader cleanup to avoid FD reuse.",
                task_id,
            )
        return warning

    def _execute_task(
        self, task: dict[str, Any], task_id: str, ws_key: str, cancel_event: threading.Event,
    ) -> None:
        raw_cwd = task.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) else ""
        status = "failed"
        exit_code: int | None = None
        note: str | None = None
        summary = ""
        truncated = False
        evidence: dict[str, Any] | None = None
        writer: output.BoundedLogWriter | None = None
        exec_elapsed = 0.0
        proc: subprocess.Popen[bytes] | None = None
        stop_reading: threading.Event | None = None
        reader: threading.Thread | None = None

        try:
            raw_command = task.get("prompt")
            command = raw_command if isinstance(raw_command, str) else ""
            effective_timeout = (
                int(task["timeout_seconds"]) if task.get("timeout_seconds") else self.config.task_timeout
            )
            if not db.validate_task_id(task_id):
                note = f"Refusing task with invalid task_id: {task_id!r}"
                exit_code = -4
                summary = note
                return

            log_path = db.derive_log_path(task_id, self.config.bus_dir)
            writer = output.BoundedLogWriter(
                task_id=task_id,
                log_path=log_path,
                cwd=cwd,
                workspace_key=ws_key,
                command=command,
                max_log_bytes=self.config.max_log_bytes,
            )

            proc, exit_code, note = self._launch_task(task, task_id, cwd, command, effective_timeout, cancel_event)
            if proc is None:
                status = "cancelled" if exit_code == -15 else "failed"
                return
            start_mono = time.monotonic()

            stop_reading = threading.Event()
            reader = threading.Thread(
                target=self._drain_stream,
                args=(proc, writer, stop_reading),
                daemon=True,
            )
            reader.start()

            status, exit_code, note = self._monitor_process(proc, task_id, cancel_event, start_mono, effective_timeout)
        except Exception as exc:
            exit_code = -1
            note = f"Failed to execute command: {exc}"
        finally:
            if proc is not None:
                warning = self._finish_process(proc, task_id, ws_key, status, stop_reading, reader)
                exec_elapsed = time.monotonic() - start_mono
                if status == "cancelled" and proc.returncode is not None:
                    exit_code = proc.returncode
                if warning:
                    note = f"{note} {warning}" if note else warning

            if writer is not None:
                writer.finalize(status=status, exit_code=exit_code, note=note)
                reason = note or (f"Command exited with code {exit_code}." if exit_code else "")
                summary, truncated, evidence = writer.build_summary(
                    status=status,
                    reason=reason,
                )
                output_lines = writer.output_lines
                log_bytes = writer.log_bytes
                log_capped = writer.log_capped
                readable_lines = writer.persisted_lines()
            else:
                output_lines = None
                log_bytes = None
                log_capped = False
                readable_lines = None
                summary = summary or note or "Task failed before log initialization."

            if self._persist_completion(
                task_id, status=status, exit_code=exit_code, summary=summary, output_lines=output_lines,
                log_bytes=log_bytes, log_capped=log_capped, readable_lines=readable_lines,
                truncated=truncated, evidence=evidence,
            ):
                self._maybe_notify(
                    task_id=task_id, cwd=cwd, status=status, exit_code=exit_code,
                    spawned=proc is not None, exec_elapsed=exec_elapsed,
                )

    def _on_done(self, future: Future[None]) -> None:
        with self._lock:
            self._active_futures.discard(future)
            self._last_activity = time.monotonic()
        self._wake.set()
        if not future.cancelled() and (exc := future.exception()) is not None:
            logger.error("Unhandled exception in worker thread: %s", exc)

    def _poll_and_dispatch(
        self, executor: ThreadPoolExecutor, *, conn: sqlite3.Connection | None = None,
        quarantined: list[dict[str, Any]] | None = None,
    ) -> int:
        dispatched = 0
        while not self._shutdown_requested:
            with self._lock:
                if len(self._active_futures) >= self.config.max_workers:
                    break
                busy_snapshot = set(self._busy_workspaces)
                conservative_busy_snapshot = (
                    set(self._conservative_running_workspaces) | self._quarantine_conservative_workspaces
                )
                conservative_tids_snapshot = set(self._conservative_pending_tasks)

            task = db.claim_next_task(
                busy_workspaces=busy_snapshot,
                default_ttl_seconds=self.config.queue_ttl,
                bus_dir=self.config.bus_dir,
                conservative_busy_workspaces=conservative_busy_snapshot,
                conservative_task_ids=conservative_tids_snapshot,
                conn=conn,
                quarantined=quarantined,
            )
            if task is None:
                break

            task_id = task["id"]
            ws_key = None
            try:
                ws_key = db.canonicalize_cwd(task["workspace_key"] or task["cwd"])
                with self._lock:
                    self._busy_workspaces.add(ws_key)
                    self._running_task_ids.add(task_id)
                    self._cancel_events[task_id] = threading.Event()
                    if task_id in self._conservative_pending_tasks:
                        self._conservative_pending_tasks.discard(task_id)
                        self._conservative_running_workspaces.setdefault(ws_key, set()).add(task_id)
                future = executor.submit(self.execute_task, task, ws_key=ws_key)
            except Exception as exc:
                with self._lock:
                    self._release_workspace_locked(ws_key, task_id)
                logger.exception("Could not dispatch claimed task %s", task_id)
                self._persist_completion(task_id, status="failed", exit_code=-1, summary=f"Dispatch failed: {exc}"[:500])
                break

            with self._lock:
                self._active_futures.add(future)
                self._last_activity = time.monotonic()
            future.add_done_callback(self._on_done)
            dispatched += 1
        return dispatched

    def _tick(self, executor: ThreadPoolExecutor) -> float:
        """Use a single main-thread connection, without holding a transaction during probes."""
        flushed_pending = self._flush_pending_completions()
        with db.db_busy_timeout(POLL_LOOP_BUSY_TIMEOUT_MS), closing(db.connect_db(self.config.bus_dir)) as conn:
            with self._lock:
                events = self._cancel_events.copy()
            if events:
                for task_id in db.list_cancel_requested_running_ids(self.config.bus_dir, conn=conn):
                    if task_id in events:
                        events[task_id].set()
            if self._shutdown_requested:
                self._write_host_state(force=flushed_pending, quarantined=_CACHED_QUARANTINE)
                return 0.1

            with self._lock:
                self._quarantine_changed_during_tick = False
            quarantined = db.refresh_quarantined_workspaces(self.config.bus_dir, conn=conn, return_active=True)
            self._check_env_refresh_marker(quarantined)
            self._prune_if_needed(conn)
            db.expire_queued_tasks(default_ttl_seconds=self.config.queue_ttl, bus_dir=self.config.bus_dir, conn=conn)
            more_quarantine = self._sync_quarantine_workspace_probes(quarantined)
            more_pending = self._sync_pending_workspace_keys(conn)
            dispatched = self._poll_and_dispatch(executor, conn=conn, quarantined=quarantined)
            self._write_host_state(
                force=bool(dispatched) or flushed_pending,
                quarantined=quarantined,
            )
        return min(0.05, self.config.poll_interval) if dispatched or more_pending or more_quarantine else self._poll_delay()

    def _check_shutdown_state(
        self,
        shutdown_deadline: float | None,
        shutdown_cancelled: bool,
    ) -> tuple[bool, float | None, bool]:
        with self._lock:
            shutdown = self._shutdown_requested
            has_active = bool(self._active_futures)
            has_pending = bool(self._pending_completions or self._pending_quarantines)
        if shutdown and not has_active:
            # No producers remain. Publish both successful flushes and any final retry error.
            if has_pending:
                try:
                    self._flush_pending_completions()
                except (sqlite3.Error, OSError) as exc:
                    logger.exception("Failed flushing completions at shutdown: %s", exc)
                self._write_host_state(force=True, quarantined=_CACHED_QUARANTINE)
            return True, shutdown_deadline, shutdown_cancelled
        if shutdown:
            now_mono = time.monotonic()
            if shutdown_deadline is None:
                shutdown_deadline = now_mono + max(0.0, float(self.config.shutdown_grace_seconds))
            if not shutdown_cancelled and now_mono >= shutdown_deadline:
                shutdown_cancelled = True
                with self._lock:
                    events = list(self._cancel_events.values())
                if events:
                    logger.warning(
                        "Shutdown drain grace period (%.1fs) expired with %d active task(s); "
                        "signalling cancellation.",
                        self.config.shutdown_grace_seconds,
                        len(events),
                    )
                    for event in events:
                        event.set()
        return False, shutdown_deadline, shutdown_cancelled

    def run_forever(self) -> None:
        """Acquire worker.lock, recover stale tasks, probe env, and poll until shutdown."""
        self._worker_lock_fh = acquire_worker_lock(self.config.bus_dir)
        try:
            db.init_db(self.config.bus_dir)
            recovered: list[dict[str, Any]] = []
            for attempt in range(5):
                try:
                    recovered = db.recover_stale_tasks(bus_dir=self.config.bus_dir)
                    break
                except sqlite3.OperationalError as exc:
                    if not is_db_busy_error(exc) or attempt == 4:
                        logger.exception("Failed recovering stale tasks during startup: %s", exc)
                        raise
                    delay = 0.1 * (attempt + 1)
                    logger.warning(
                        "Transient SQLite busy error recovering stale tasks during startup "
                        "(attempt %d/5, retrying in %.2fs): %s",
                        attempt + 1,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
            for item in recovered:
                logger.warning(
                    "Recovered stale running task %s as 'interrupted' (pgid_alive=%s, pid=%s, quarantined=%s).",
                    item["task_id"],
                    item["pgid_alive"],
                    item["pid"],
                    item.get("quarantined", False),
                )

            reset_count = db.reset_pending_workspace_keys(bus_dir=self.config.bus_dir)
            if reset_count:
                logger.info(
                    "Reset workspace_key for %d pending shell task(s) to re-probe on startup.",
                    reset_count,
                )

            quarantined = db.refresh_quarantined_workspaces(self.config.bus_dir, return_active=True)
            rejected = db.reject_legacy_tasks(bus_dir=self.config.bus_dir)
            if rejected:
                logger.warning("Rejected %d legacy pending non-shell task(s).", rejected)

            expired = db.expire_queued_tasks(
                default_ttl_seconds=self.config.queue_ttl,
                bus_dir=self.config.bus_dir,
            )
            if expired:
                logger.info("Expired %d stale queued command(s).", expired)

            self._refresh_env(quarantined)
            try:
                self._sync_quarantine_workspace_probes(quarantined)
            except Exception as exc:
                logger.exception("Failed probing quarantined workspaces during startup: %s", exc)
            self._prune_if_needed()

            logger.info(
                "Worker started (version=%s, bus_dir=%s, max_workers=%d, poll=%.2fs, timeout=%ds, queue_ttl=%ds, env_source=%s, env_degraded=%s, notify=%s, notify_min=%.1fs)",
                __version__,
                self.config.bus_dir,
                self.config.max_workers,
                self.config.poll_interval,
                self.config.task_timeout,
                self.config.queue_ttl,
                self._env_meta["env_source"],
                self._env_meta["env_degraded"],
                self.config.notify,
                self.config.notify_min_seconds,
            )

            with ThreadPoolExecutor(
                max_workers=self.config.max_workers,
                thread_name_prefix="gemini-bus-worker",
            ) as executor:
                shutdown_deadline: float | None = None
                shutdown_cancelled = False
                while True:
                    self._wake.clear()
                    stopping, shutdown_deadline, shutdown_cancelled = self._check_shutdown_state(
                        shutdown_deadline, shutdown_cancelled,
                    )
                    if stopping:
                        break
                    try:
                        delay = self._tick(executor)
                    except Exception as exc:
                        logger.exception("Error in worker poll loop: %s", exc)
                        self._write_host_state(quarantined=_CACHED_QUARANTINE)
                        delay = min(0.5, self.config.poll_interval)
                    if shutdown_deadline is not None and not shutdown_cancelled:
                        delay = min(delay, max(0.0, shutdown_deadline - time.monotonic()))
                    self._wake.wait(timeout=delay)

            logger.info("Worker stopped cleanly.")
        finally:
            release_worker_lock(self._worker_lock_fh)
            self._worker_lock_fh = None


def main() -> None:
    """CLI entry point for the single-instance background worker."""
    _configure_logging()
    worker = HostCommandWorker()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        # Signals can interrupt Event.clear/wait while its non-reentrant lock is held.
        # The main loop checks this flag at least once per idle poll (<= 0.5s).
        worker._shutdown_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    try:
        worker.run_forever()
    except RuntimeError as exc:
        logger.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
