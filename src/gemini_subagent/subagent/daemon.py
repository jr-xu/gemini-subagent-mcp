"""Single-instance Gemini subagent scheduler and serial Accessibility executor."""

from __future__ import annotations

import itertools
import logging
import math
import os
import queue
import signal
import sqlite3
import statistics
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import Future, InvalidStateError
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import IO, Any

from gemini_subagent import __version__
from gemini_subagent.host import db as host_db
from gemini_subagent.host import env
from gemini_subagent.mcp_common import (
    acquire_exclusive_lock,
    configure_service_logging,
    consume_private_sentinel,
    parse_iso_utc,
    same_workspace,
    validate_utf8_text,
)

from . import ax_client, db, driver, policy

logger = logging.getLogger(__name__)
DEFAULT_MAX_CONCURRENT_TASKS = 8
PRIORITY_STOP = 0
PRIORITY_DISPATCH = 1
PRIORITY_POLL = 2
PRIORITY_MAINT = 3
_FOLLOWUP_RETRIES = 8
_FOLLOWUP_RETRY_SECONDS = 2.5
_FRESH_AX_RETRIES = 1
_FRESH_AX_RETRY_SECONDS = 2.5
_FRESH_DISPATCH_SETTLE_SECONDS = 0.6
_HOST_RETRIES = 3
_DONE_STABILITY_SECONDS = 0.3
_DENIAL_COOLDOWN_SECONDS = 30.0

_NUMERIC_LOWER_BOUNDS: dict[str, int | float] = {
    "poll_interval": 0.01,
    "max_concurrent_tasks": 1,
    "attention_poll_fast_sec": 0.01,
    "attention_poll_slow_sec": 0.01,
    "attention_fast_window_sec": 0.0,
    "continue_check_sec": 0.0,
    "needs_attention_fail_sec": 0.01,
    "conv_lost_sec": 0.01,
    "extend_active_window_sec": 0.0,
    "extend_step_sec": 0.0,
    "max_timeout_multiplier": 1.0,
    "max_no_progress_continues": 0,
    "max_total_continues": 0,
    "heartbeat_interval": 0.01,
    "ax_check_interval_sec": 0.01,
    "max_workspace_probes_per_tick": 1,
    "retention_days": 0,
    "retention_min": 0,
}


@dataclass
class SubagentDaemonConfig:
    state_dir: Path = field(default_factory=db.get_state_dir)
    bus_dir: Path = field(default_factory=host_db.get_bus_dir)
    poll_interval: float = 0.5
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS
    attention_poll_fast_sec: float = 2.0
    attention_poll_slow_sec: float = 5.0
    attention_fast_window_sec: float = 30.0
    continue_check_sec: float = 45.0
    needs_attention_fail_sec: float = 300.0
    conv_lost_sec: float = 600.0
    extend_active_window_sec: float = 600.0
    extend_step_sec: float = 1800.0
    max_timeout_multiplier: float = 3.0
    max_no_progress_continues: int = 2
    max_total_continues: int = 12
    heartbeat_interval: float = 20.0
    ax_check_interval_sec: float = 60.0
    max_workspace_probes_per_tick: int = 16
    retention_days: int = 14
    retention_min: int = 50
    allow_dispatch: bool = True
    allow_unrestricted_roots: bool = False
    approval_policy: str = "deny"
    # Keep server prefixes until the request's host_commands policy is known.
    approval_allowlist: tuple[str, ...] = ()
    max_auto_approvals_per_run: int = 20

    @classmethod
    def from_env(cls) -> SubagentDaemonConfig:
        approval = policy.get_approval_policy_config()
        config = cls(
            allow_dispatch=policy.is_dispatch_allowed(),
            allow_unrestricted_roots=os.environ.get("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS") == "1",
            approval_policy=approval["policy"],
            approval_allowlist=approval["raw_allowlist"],
            max_auto_approvals_per_run=approval["max_approvals"],
        )
        for item in fields(config):
            default = item.default
            if type(default) in (int, float) and item.name != "max_auto_approvals_per_run":
                raw = os.environ.get("SUBAGENT_" + item.name.upper())
                if raw is None:
                    continue
                try:
                    value = type(default)(raw.strip())
                except (ValueError, OverflowError):
                    logger.warning("Ignoring invalid %s=%r; using default %r", item.name, raw, default)
                    continue
                if isinstance(value, float) and not math.isfinite(value):
                    logger.warning("Ignoring non-finite %s=%r; using default %r", item.name, raw, default)
                    continue
                lower = _NUMERIC_LOWER_BOUNDS.get(item.name, 0)
                if value < lower:
                    logger.warning("Ignoring out-of-range %s=%r (< %r); using default %r", item.name, raw, lower, default)
                    continue
                setattr(config, item.name, value)
        return config


def _open_lock(path: Path, *, blocking: bool = True) -> IO[str]:
    """The direct CLI waits for AX. The scheduler requeues on contention."""
    while True:
        try:
            return acquire_exclusive_lock(path, label="AX operation")
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, BlockingIOError):
                raise
            if not blocking:
                raise exc.__cause__ from None
            time.sleep(0.05)


def acquire_daemon_lock(state_dir=None) -> IO[str]:
    return acquire_exclusive_lock(db.get_daemon_lock_path(state_dir), label="subagent daemon")


def release_daemon_lock(fh: IO[str] | None) -> None:
    if fh and not fh.closed:
        fh.close()


def _timestamp(stamp: str | None) -> float:
    value = parse_iso_utc(stamp)
    return value.timestamp() if value else 0.0


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds")


def _is_display_blocked(reply: dict) -> bool:
    return bool(reply.get("screen_locked") or reply.get("password_required") or reply.get("display_asleep"))


def _is_ambiguous_send(code: int, reply: dict) -> bool:
    if reply.get("ambiguous") is False:
        return False
    return bool(reply.get("ambiguous")) or code == 124 or code < 0 or "MAYBE_SENT" in str(reply.get("error") or "")


def _is_ambiguous_approval(code: int, reply: dict) -> bool:
    return _is_ambiguous_send(code, reply) or (
        reply.get("ambiguous") is not False and "MAYBE_ALLOWED" in str(reply.get("error") or "")
    )


def _needs_stop_after_done(operation: str, code: int, reply: dict) -> bool:
    if operation == "continue-conv":
        return bool(reply.get("continued")) or _is_ambiguous_send(code, reply)
    if operation == "approve":
        receipt = reply.get("tool_allowed_recorded") or reply.get("unexpected_tool_allowed")
        return bool(receipt) or _is_ambiguous_approval(code, reply)
    return False


def _is_transient_fresh_ax_failure(code: int, reply: dict) -> bool:
    if code == 12:
        return True
    # Pre-UI resolveMount failures retain connected_folders, even for an exact but ambiguous basename.
    return code == 13 and (
        bool(reply.get("switch_diag"))
        or ("connected_folders" not in reply and reply.get("folder_mode") in ("exact", "parent"))
    )


def _reply_diag_fields(reply: dict) -> dict[str, Any]:
    diag = {}
    for key in ("dispatch_mode", "switch_diag", "conv_id", "window_unavailable_reason"):
        value = reply.get(key)
        if isinstance(value, str) and value:
            diag[key] = value[:256]
        elif isinstance(value, bool):
            diag[key] = value
        elif isinstance(value, list):
            items = [item[:256] for item in value[:8] if isinstance(item, str) and item]
            if items:
                diag[key] = items
    return diag


def _pending_tool(reply: dict) -> str:
    raw = reply.get("pending_tool_confirmation")
    return raw if not validate_utf8_text(raw) and raw.strip() else ""


def _display_block_state(reply: dict) -> str:
    if reply.get("display_asleep") and not (reply.get("screen_locked") or reply.get("password_required")):
        return "display_asleep"
    return "screen_locked"


def _clean_connected_folders(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return sorted({os.path.realpath(p) for p in raw if isinstance(p, str) and p.startswith("/") and "\0" not in p})


def _clean_landmarks(raw: object) -> dict[str, dict[str, Any]] | None:
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or not isinstance(value, dict):
            continue
        found = value.get("found")
        count = value.get("count")
        if type(found) is bool and type(count) is int and count >= 0:
            cleaned[key] = {"found": found, "count": count}
    return cleaned or None


def _normalize_ax_check(code: int, reply: dict) -> dict[str, Any]:
    value = reply.get("code") if code is None or (type(code) is int and code == 0) else code
    error = reply.get("error")
    try:
        if value is not None and type(value) not in (int, str):
            raise TypeError
        effective_code = 0 if value is None else int(value)
    except (TypeError, ValueError):
        effective_code = 1
        error = "invalid_ax_check_code"
    ok = bool(not effective_code and reply.get("ok") is True)
    if ok:
        error = None
    elif error is not None:
        error = str(error)
    normalized: dict[str, Any] = {
        "checked_at": db.utc_now_iso(),
        "ok": ok,
        "code": effective_code,
        "trusted": reply.get("trusted"),
        "gemini_installed": reply.get("gemini_installed"),
        "gemini_running": reply.get("gemini_running"),
        "active_user_alias": reply.get("active_user_alias"),
        "connected_folders": _clean_connected_folders(reply.get("connected_folders")),
        "screen_locked": reply.get("screen_locked"),
        "display_asleep": reply.get("display_asleep"),
        "password_required": reply.get("password_required"),
        "main_window_ready": reply.get("main_window_ready"),
        "sidebar_ready": reply.get("sidebar_ready"),
        "ui_warning": reply.get("ui_warning"),
        "error": error,
    }
    landmarks = _clean_landmarks(reply.get("landmarks"))
    if landmarks is not None:
        normalized["landmarks"] = landmarks
    return normalized


@dataclass
class _Watch:
    """Only the scheduler mutates these timers. Durable counters live in SQLite."""

    fast_until: float
    next_continue: float
    next_poll: float = 0
    next_inspect_at: float = 0
    operation: str = ""
    future: Future | None = None
    stopping: tuple | None = None
    deferred_done: bool = False
    result_check: driver.ResultCheck | None = None
    last_result_sig: driver.ResultSignature | None = None
    recovered: bool = False
    done_seen_sig: driver.ResultSignature | None = None
    done_seen_at: float = 0
    denied_cards: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)


def _observe_result_progress(
    watch: _Watch, task: dict, signature: driver.ResultSignature | None, now: float
) -> float | None:
    """Detect non-empty result.md growth on guest clock, clamping only first post-restart observation."""
    first_recovered = watch.recovered
    watch.recovered = False
    if not (signature and signature[1]):
        watch.last_result_sig = None
        return None
    if first_recovered:
        watch.last_result_sig = signature
        output = min(signature[2] / 1e9, now)
        return output if output > _timestamp(task["last_progress_at"]) + 0.001 else None
    if signature != watch.last_result_sig:
        watch.last_result_sig = signature
        return now
    return None


class SubagentDaemon:
    def __init__(self, config: SubagentDaemonConfig | None = None):
        self.config = config or SubagentDaemonConfig.from_env()
        self.state_dir = self.config.state_dir
        self._watches: dict[str, _Watch] = {}
        self._tick_host_snapshot: Callable[[], dict] | None = None
        self._jobs = queue.PriorityQueue()
        self._sequence = itertools.count()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._ax_loop, name="serial-ax")
        self._latencies = deque(maxlen=5)
        self._started_at = db.utc_now_iso()
        self._heartbeat_at = self._prune_at = self._ax_check_at = 0.0
        self._ax_check: dict[str, Any] | None = None
        self._ax_check_future: Future | None = None
        self._ax_check_pending = True
        self._ax_check_promote_at = math.inf
        self._next_fresh_dispatch_at = 0.0

    def _log_task(self, tid: str, event: str, message: str = "", **data: Any) -> None:
        try:
            db.append_task_log(tid, event, message, data=data or None, state_dir=self.state_dir)
        except (OSError, ValueError) as exc:
            logger.warning("Failed to append task log for %s (%s): %s", tid, event, exc)

    def _host_snapshot(self, snap: dict | None = None) -> tuple[dict, set[str], set[str], bool, str | None]:
        """Use the host's stable WAL snapshot, never a writable host connection."""
        if snap is None:
            snap = db.read_host_workspace_activity(self.config.bus_dir, busy_timeout_ms=250)
        return (
            snap["state"],
            snap["active_workspaces"],
            snap["quarantined_workspaces"],
            bool(snap["degraded"]),
            snap["error"],
        )

    def _access(self, task: dict, mounts: list[str], *, require_host: bool, snap: dict | None = None) -> dict:
        state, _, raw_quarantine, degraded, error = self._host_snapshot(snap)
        quarantine = set(raw_quarantine)
        workspace = task["workspace_key"] or task["cwd"]
        if any(policy.paths_overlap(workspace, key) for key in quarantine):
            quarantine.add(workspace)
        result = policy.evaluate_dual_allowlist(
            task["cwd"],
            connected_folders=mounts,
            host_state=state,
            host_commands=require_host,
            allow_unrestricted_roots=self.config.allow_unrestricted_roots,
            quarantined_workspaces=[{"workspace_key": key} for key in quarantine],
        )
        result["host_db_degraded"] = degraded
        result["host_db_error"] = error
        if degraded:
            result["host_commands_ready"] = False
            if require_host and result["ok"]:
                result.update(
                    ok=False,
                    error="host_state_unavailable",
                    message=error or "Host workspace state is temporarily unavailable.",
                )
        return result

    def _claim(self, slots: int) -> None:
        if slots <= 0 or not self.config.allow_dispatch or self._stop.is_set():
            return
        pending = db.list_pending_subagent_cwds(self.state_dir)
        if not pending:
            return
        unresolved = list(dict.fromkeys(cwd for _, cwd, key in pending if not key))[
            : self.config.max_workspace_probes_per_tick
        ]
        probes = {cwd: env.probe_workspace_key(cwd) for cwd in unresolved}
        if probes:
            db.update_subagent_workspace_keys(
                {
                    tid: (probes[cwd].workspace_key, probes[cwd].status != "git_root")
                    for tid, cwd, key in pending
                    if not key and cwd in probes
                },
                self.state_dir,
            )
        # Only the northbound queue waits. No host lock or transaction spans a claim.
        snap = self._tick_host_snapshot() if self._tick_host_snapshot else None
        _, active_host, quarantine, degraded, error = self._host_snapshot(snap)
        if degraded:
            logger.warning("Deferring task claim while host bus snapshot is degraded: %s", error)
            return
        blocked = active_host | quarantine
        for _ in range(min(slots, len(pending))):
            if self._stop.is_set():
                return
            task = db.claim_next_subagent_task(
                blocked_workspaces=blocked, conservative_blocked=blocked, state_dir=self.state_dir
            )
            if not task:
                break
            self._log_task(
                task["id"],
                "claimed",
                mode=task["mode"],
                cwd=task["cwd"],
                workspace_key=task["workspace_key"],
                conv_id=task["conv_id"],
            )
            if self._stop.is_set():
                return
            self._watch(task)

    def _submit(self, task: dict, watch: _Watch, operation: str, arg: str = "") -> None:
        priority = PRIORITY_DISPATCH
        if operation == "stop-conv":
            priority = PRIORITY_STOP
        elif operation == "conv-status":
            priority = PRIORITY_POLL
        watch.operation = operation
        watch.future = Future()
        self._jobs.put((priority, next(self._sequence), task["id"], operation, arg, watch.future))

    def _fast_poll_interval(self) -> float:
        base = self.config.attention_poll_fast_sec
        extra = max(0, len(self._watches) - 2)
        return min(max(5.0, base), base * (1 + 0.175 * extra))

    def _ax_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    job = self._jobs.get(timeout=0.1)
                except queue.Empty:
                    continue
                _, _, tid, operation, arg, future = job
                try:
                    try:
                        lock = _open_lock(db.get_ax_lock_path(self.state_dir), blocking=False)
                    except BlockingIOError:
                        # Let urgent operations overtake a job waiting behind the CLI.
                        self._jobs.put(job)
                        self._stop.wait(0.05)
                        continue
                    with lock:
                        if not future.set_running_or_notify_cancel():
                            continue
                        started = time.monotonic()
                        code, reply = self._execute(tid, operation, arg)
                        elapsed = time.monotonic() - started
                    future.set_result((code, reply, elapsed))
                except Exception as exc:
                    logger.exception("AX operation %s failed for %s", operation, tid)
                    payload: dict[str, Any] = {"ok": False, "error": str(exc)}
                    if operation in ("dispatch", "continue-conv", "approve"):
                        payload["ambiguous"] = True
                    with suppress(InvalidStateError):
                        future.set_result((1, payload, 0))
                finally:
                    self._jobs.task_done()
                self._wake.set()
        finally:
            self._wake.set()

    def _execute(self, tid: str, operation: str, arg: str) -> ax_client.HelperResult:
        if operation == "ax-check":
            if self._stop.is_set():
                return 130, {}
            return ax_client.check_environment()
        task = db.get_subagent_task(tid, self.state_dir, readonly=False)
        if not task or task["status"] in db.TERMINAL_STATUSES:
            return 0, {}
        if operation == "stop-conv":
            return ax_client.stop_conversation(task["conv_id"])
        if task["cancel_requested"] or self._stop.is_set():
            return 130, {}
        if operation == "conv-status":
            return ax_client.conv_status(task["conv_id"], inspect_attention=False)
        if operation == "approve":
            return self._approve(task, arg)
        if operation in ("dispatch", "continue-conv"):
            return self._send(task, initial=operation == "dispatch")
        raise ValueError(f"Unknown AX operation: {operation}")

    def _ax_cancelled(self, tid: str, expected_status: str) -> bool:
        if self._stop.is_set():
            return True
        task = db.get_subagent_task(tid, self.state_dir, readonly=False)
        return self._stop.is_set() or not task or task["cancel_requested"] or task["status"] != expected_status

    def _dispatch_preflight(self, task: dict) -> ax_client.HelperResult:
        code, resolved = ax_client.resolve_mount(task["cwd"])
        if code or not resolved.get("ok"):
            return code or 13, resolved
        mounts = resolved.get("connected_folders", [resolved.get("mount_dir")])
        access = self._access(task, mounts, require_host=task["host_commands"])
        if not access["ok"]:
            if access.get("host_db_degraded"):
                return 13, {"error": access["error"], "host_db_degraded": True}
            return 13, {"error": access["error"]}
        if task["mount_dir"] and not same_workspace(task["mount_dir"], access["mount_dir"]):
            return 13, {"error": "Connected mount changed"}
        if self._ax_cancelled(task["id"], "dispatching"):
            return 130, {"error": "Dispatch cancelled", "not_sent": True}
        # Swift dispatch may launch the app. Never dispatch into a closed session.
        code, check = ax_client.check_environment()
        if self._ax_cancelled(task["id"], "dispatching"):
            return 130, {"error": "Dispatch cancelled", "not_sent": True}
        if code or not check.get("ok") or check.get("gemini_running") is not True:
            return code or 11, {"error": check.get("error") or "Gemini.app is not running"}
        return 0, access

    def _send(self, task: dict, *, initial: bool) -> ax_client.HelperResult:
        tid, cwd = task["id"], task["cwd"]
        project = Path(cwd)
        if not self.config.allow_dispatch:
            return 13, {"error": "Dispatch disabled"}
        if initial:
            code, access = self._dispatch_preflight(task)
            if code:
                return code, access
            mount = access["mount_dir"]
            driver.prepare_task_dir(project, tid, task["prompt"], mount_dir=mount)
            conv = task["target_conv_id"]
            db.update_subagent_progress(tid, state_dir=self.state_dir, mount_dir=mount, conv_id=conv or task["conv_id"])
        else:
            mount = task["mount_dir"] or cwd
            snap = db.read_host_workspace_activity(
                self.config.bus_dir, shell_updates_since=_timestamp(task["started_at"]), busy_timeout_ms=250
            )
            access = self._access(task, [mount], require_host=False, snap=snap)
            conv = task["conv_id"]
            # A shell command, DONE, or oversized result may have appeared while this nudge was queued.
            done, detail, _ = driver.check_result_done(project, tid)
            activity = self._activity(task, snapshot=snap)
            if (
                activity["active"]
                or (task["host_commands"] and (access.get("host_db_degraded") or not activity.get("available", True)))
                or done
                or detail == "result.md exceeds the safe read limit"
            ):
                return 0, {"skipped": True}

        host_ready = task["host_commands"] and access["host_commands_ready"]
        if not conv and initial:
            prompt = driver.build_opening_prompt(
                project, mount, tid, host_commands_ready=host_ready, task_title=task["prompt"]
            )
        elif conv:
            builder = driver.build_followup_prompt if initial else driver.build_continue_prompt
            prompt = builder(project, mount, tid, host_commands_ready=host_ready)
        else:
            return 19, {"error": "Missing conversation ID"}
        model = task["model"] or os.environ.get("SUBAGENT_DEFAULT_MODEL") or None
        prior_pool = None
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_dir) as stream:
            stream.write(prompt)
            stream.flush()
            if conv and initial:
                if self._ax_cancelled(tid, "dispatching"):
                    return 130, {"error": "Dispatch cancelled", "not_sent": True}
                prior_pool = db.get_pool_entry(conv, self.state_dir)
                if not db.lease_pool_entry(conv, tid, mount, self.state_dir):
                    return 18, {"error": "Target conversation unavailable", "conv_id": conv, "not_sent": True}

            # Commit the fence as late as possible, after preflight and before either send.
            if not initial:
                if self._ax_cancelled(tid, "running"):
                    return 130, {"error": "Continue cancelled", "skipped": True}
            elif self._stop.is_set() or not db.mark_subagent_ax_invoked(tid, self.state_dir):
                if conv:
                    db.restore_pool_entry(conv, tid, prior_pool, self.state_dir)
                return 130, {"error": "Dispatch cancelled", "not_sent": True}
            if conv:
                code, reply = ax_client.continue_conversation(
                    conv, mount, stream.name, model=model, skip_post_wait=True
                )
            else:
                code, reply = ax_client.dispatch_prompt(mount, stream.name, model=model, skip_post_wait=True)
        if not initial:
            return self._record_continue_outcome(tid, code, reply)
        return self._record_dispatch_outcome(task, mount, prior_pool, code, reply)

    def _record_continue_outcome(self, tid: str, code: int, reply: dict) -> ax_client.HelperResult:
        # Only the daemon may mark a continuation count as already persisted.
        result = {k: v for k, v in reply.items() if k != "continue_persisted"}
        if result.get("continued") or _is_ambiguous_send(code, result):
            try:
                updated = db.record_subagent_continue(tid, self.state_dir)
            except sqlite3.Error:
                logger.warning("Failed to persist continue count for %s; deferring to scheduler", tid)
            else:
                if updated:
                    result["continue_persisted"] = True
                    self._log_task(
                        tid,
                        "continue_sent",
                        continue_count=updated["continue_count"],
                        no_progress_continue_count=updated["no_progress_continue_count"],
                    )
        return code, result

    def _record_dispatch_outcome(
        self, task: dict, mount: str, prior_pool: dict | None, code: int, reply: dict
    ) -> ax_client.HelperResult:
        tid, conv = task["id"], task["target_conv_id"]
        # Only the daemon can confirm rollback and authorize a retry.
        reply.pop("not_sent", None)
        reply.pop("transient_fresh_ax", None)
        maybe = _is_ambiguous_send(code, reply)
        if conv and not maybe and (code or not reply.get("continued")):
            db.restore_pool_entry(conv, tid, prior_pool, self.state_dir, clear_ax_invoked=True)
            if not code:
                return 18, {
                    **reply,
                    "ok": False,
                    "code": 18,
                    "error": reply.get("error") or "Followup target is not idle",
                    "not_sent": True,
                }
            return code, {**reply, "not_sent": True}
        if not conv and not maybe and (code or not reply.get("ok")):
            db.clear_subagent_ax_invoked(tid, self.state_dir)
            if _is_transient_fresh_ax_failure(code, reply):
                reply["transient_fresh_ax"] = True
            return code, {**reply, "not_sent": True}
        cid = conv or reply.get("conv_id")
        if cid and (maybe or (not code and reply.get("ok"))):
            # Protect the conversation before the executor can take another dispatch.
            if conv:
                db.update_subagent_progress(tid, state_dir=self.state_dir, conv_id=cid, dispatch_mode="followup")
            elif not db.record_fresh_dispatch(tid, cid, mount, self.state_dir):
                return 14, {
                    **reply,
                    "ok": False,
                    "code": 14,
                    "lease_conflict": True,
                    "error": reply.get("error") or "MAYBE_SENT: conversation lease conflict",
                }
        return code, reply

    def _has_potential_approvals(self, task: dict) -> bool:
        tools, _ = policy.compute_effective_approval_tools(
            self.config.approval_policy,
            self.config.approval_allowlist,
            task["tool_approval_mode"],
            host_commands=task["host_commands"],
        )
        return bool(tools)

    def _has_approval_budget(self, task: dict) -> bool:
        return 0 <= task["auto_approvals_count"] < self.config.max_auto_approvals_per_run

    def _audit_denial(self, task: dict, raw: str, tool: str, reason: str, *, charge_cap: bool = False) -> None:
        tid, conv = task["id"], task["conv_id"]
        if not charge_cap and task["app_state"] in ("awaiting_approval", "needs_attention", "waiting_shell"):
            previous = db.list_approval_audit(tid, limit=1, state_dir=self.state_dir)
            if (
                previous
                and previous[0]["raw_title"] == raw
                and previous[0]["decision"] == "deny"
                and previous[0]["reason"] == reason
            ):
                return
        db.record_approval_audit(
            tid, conv, raw, tool, self.config.approval_policy, "deny", reason, self.state_dir, charge_cap=charge_cap
        )
        if charge_cap:
            task["auto_approvals_count"] += 1
        self._log_task(tid, "approval_denied", reason, tool=tool, raw_title=raw)

    def _record_unexpected_tool_allowed(self, task: dict, raw_allowed: str, canonical: str, reason: str) -> None:
        tid, conv = task["id"], task["conv_id"]
        logger.warning(
            "Task %s received unvalidated tool_allowed=%r (canonical=%r, reason=%s); auditing and charging cap",
            tid,
            raw_allowed,
            canonical,
            reason,
        )
        db.record_approval_audit(
            tid,
            conv,
            raw_allowed,
            canonical,
            self.config.approval_policy,
            "deny",
            reason,
            self.state_dir,
            charge_cap=True,
        )
        task["auto_approvals_count"] += 1
        self._log_task(
            tid,
            "approval_unexpected_click",
            reason,
            tool=canonical,
            raw_title=raw_allowed,
            auto_approvals_count=task["auto_approvals_count"],
        )

    def _maybe_record_tool_allowed(
        self,
        task: dict,
        reply: dict,
        eligible: Iterable[str],
        *,
        deny_host_prefixed: bool,
        evaluate: Callable[[str], dict] | None = None,
    ) -> bool:
        reply.pop("tool_allowed_recorded", None)
        reply.pop("unexpected_tool_allowed", None)
        raw = reply.get("tool_allowed")
        # A failed post-click snapshot cannot undo an Allow click.
        if not isinstance(raw, str) or not raw.strip():
            return False
        try:
            canonical = "" if validate_utf8_text(raw) else policy.canonicalize_tool_name(raw)
        except ValueError:
            canonical = ""
        reject_reason = None
        if not canonical:
            raw = raw.encode("utf-8", errors="replace").decode("utf-8")
            reject_reason = "unexpected_click_invalid_tool"
        elif deny_host_prefixed and policy.is_host_prefixed_tool(raw):
            reject_reason = "unexpected_click_host_prefixed"
        elif canonical not in eligible:
            reject_reason = "unexpected_click_not_eligible"
        elif evaluate is not None:
            verdict = evaluate(raw)
            if not verdict["allowed"]:
                reject_reason = f"unexpected_click_{verdict['reason']}"
        if reject_reason is not None:
            self._record_unexpected_tool_allowed(task, raw, canonical, reject_reason)
            reply["unexpected_tool_allowed"] = reject_reason
            return False
        self._record_tool_allowed(task, raw, canonical)
        reply["tool_allowed_recorded"] = True
        return True

    def _record_tool_allowed(self, task: dict, raw_allowed: str, canonical: str) -> None:
        tid, conv = task["id"], task["conv_id"]
        db.record_approval_audit(
            tid, conv, raw_allowed, canonical, self.config.approval_policy, "allow", "allowed", self.state_dir
        )
        task["auto_approvals_count"] += 1
        self._log_task(
            tid,
            "approval_allowed",
            canonical,
            raw_title=raw_allowed,
            auto_approvals_count=task["auto_approvals_count"],
        )

    def _inspect_unselected_approval(
        self,
        task: dict,
        *,
        deny_host_prefixed: bool,
        evaluate: Callable[[str], dict],
    ) -> tuple[str | None, ax_client.HelperResult | None]:
        """Inspect an unselected attention card; return (raw_for_scoped_click, None) or (None, helper_result)."""
        potential, _ = policy.compute_effective_approval_tools(
            self.config.approval_policy,
            self.config.approval_allowlist,
            task["tool_approval_mode"],
            host_commands=task["host_commands"],
        )
        if not potential or not self._has_approval_budget(task):
            return None, (0, {"needs_attention": True, "inspect_skipped": True})
        eligible = tuple(sorted(candidate for candidate in potential if evaluate(candidate)["allowed"]))
        code, reply = ax_client.conv_status(
            task["conv_id"], approve_tools=eligible, inspect_attention=True, deny_host_prefixed=deny_host_prefixed
        )
        if self._maybe_record_tool_allowed(
            task, reply, eligible, deny_host_prefixed=deny_host_prefixed, evaluate=evaluate
        ):
            return None, (code, reply)
        # A post-click snapshot may already show another card. Preserve the first receipt.
        if reply.get("unexpected_tool_allowed"):
            return None, (code, reply)
        pending_str = _pending_tool(reply)
        if eligible and _is_ambiguous_approval(code, reply):
            tool = evaluate(pending_str)["canonical_tool"] if pending_str else ""
            self._audit_denial(task, pending_str, tool, "ambiguous_click", charge_cap=True)
            return None, (code, {**reply, "denied": True, "denial_reason": "ambiguous_click"})
        if _is_display_blocked(reply) or not pending_str:
            return None, (code, reply)
        decision = evaluate(pending_str)
        if not code and reply.get("ok") is True and decision["allowed"] and decision["canonical_tool"] not in eligible:
            # Host-scoped custom allowlist entries are omitted from blind inspect so bare app cards
            # cannot be auto-clicked; once the conversation is selected and the raw title matches
            # policy, perform the exact scoped click below.
            return pending_str, None
        reason = (
            ("click_failed" if (code or reply.get("error")) else "click_not_performed")
            if decision["allowed"]
            else decision["reason"]
        )
        self._audit_denial(task, pending_str, decision["canonical_tool"], reason)
        return None, (code, {**reply, "denied": True, "denial_reason": reason})

    def _approve(self, task: dict, raw: str) -> ax_client.HelperResult:
        """Decide under the AX lock with fresh policy inputs, just before a scoped click."""
        access = self._access(task, [task["mount_dir"] or task["cwd"]], require_host=True)
        quarantined = access["error"] == "workspace_quarantined"
        host_alive = not access.get("host_db_degraded") and (access["host_commands_ready"] or quarantined)
        deny_host_prefixed = not task["host_commands"] or not host_alive or quarantined
        conv = task["conv_id"]

        def evaluate(tool_name: str) -> dict:
            return policy.evaluate_tool_approval(
                tool_name,
                daemon_policy=self.config.approval_policy,
                daemon_allowlist=self.config.approval_allowlist,
                request_mode=task["tool_approval_mode"],
                approvals_so_far=task["auto_approvals_count"],
                max_approvals=self.config.max_auto_approvals_per_run,
                host_worker_alive=host_alive,
                workspace_quarantined=quarantined,
                host_commands=task["host_commands"],
            )

        if not raw:
            selected_raw, inspected = self._inspect_unselected_approval(
                task, deny_host_prefixed=deny_host_prefixed, evaluate=evaluate
            )
            if inspected is not None:
                return inspected
            if self._ax_cancelled(task["id"], "running"):
                return 130, {"error": "Approval cancelled"}
            assert selected_raw is not None
            raw = selected_raw

        decision = evaluate(raw)
        tool = decision["canonical_tool"]
        if not decision["allowed"]:
            self._audit_denial(task, raw, tool, decision["reason"])
            return 0, {"denied": True, "denial_reason": decision["reason"], "pending_tool_confirmation": raw}
        conv_kwargs: dict[str, Any] = {"deny_host_prefixed": deny_host_prefixed}
        if not evaluate(tool)["allowed"]:
            conv_kwargs["require_host_prefixed"] = True
        code, reply = ax_client.conv_status(conv, approve_tools=(tool,), **conv_kwargs)
        if self._maybe_record_tool_allowed(
            task, reply, (tool,), deny_host_prefixed=deny_host_prefixed, evaluate=evaluate
        ):
            return code, reply
        # A post-click snapshot may already show another card. Preserve the first receipt.
        if reply.get("unexpected_tool_allowed"):
            return code, reply
        if _is_ambiguous_approval(code, reply):
            self._audit_denial(task, raw, tool, "ambiguous_click", charge_cap=True)
            return code, {**reply, "denied": True, "denial_reason": "ambiguous_click", "pending_tool_confirmation": raw}
        if _is_display_blocked(reply):
            return code, reply
        pending = _pending_tool(reply)
        if not pending and not code and reply.get("ok") is True and not reply.get("needs_attention"):
            return code, reply
        if pending:
            pending_decision = evaluate(pending)
            actual_raw = pending
            actual_tool = pending_decision["canonical_tool"] or tool
            if not pending_decision["allowed"]:
                reason = pending_decision["reason"]
            elif code or reply.get("error"):
                reason = "click_failed"
            elif actual_tool != tool:
                reason = "card_changed"
            else:
                reason = "click_not_performed"
        else:
            actual_raw = raw
            actual_tool = tool
            reason = "click_failed" if (code or reply.get("error")) else "click_not_performed"
        self._audit_denial(task, actual_raw, actual_tool, reason)
        return code, {**reply, "denied": True, "denial_reason": reason, "pending_tool_confirmation": actual_raw}

    def _finish(
        self,
        task: dict,
        status: str,
        code: int,
        message: str | None = None,
        state: str | None = None,
        *,
        mark_unhealthy: bool = False,
    ) -> None:
        tid = task["id"]
        watch = self._watches.get(tid)
        if watch and watch.future and watch.future.cancel():
            watch.future = None
        finished = db.complete_subagent_task(
            tid,
            status,
            exit_code=code,
            error=message,
            app_state=state or status,
            mark_unhealthy=mark_unhealthy,
            state_dir=self.state_dir,
        )
        if finished:
            logger.info("Task %s completed status=%s code=%s", tid, status, code)
            self._log_task(
                tid,
                "completed",
                message or "",
                status=status,
                exit_code=code,
                app_state=state or status,
            )
        self._watches.pop(tid, None)

    def _stop_task(self, task: dict, watch: _Watch, status: str, code: int, message: str) -> None:
        if not task["conv_id"]:
            self._finish(task, status, code, message)
            return
        # Keep the lease through stop-conv, including when another AX call is in flight.
        if watch.future:
            watch.future.cancel()
        watch.stopping = (status, code, message)
        self._log_task(task["id"], "stopping", message, target_status=status, exit_code=code, conv_id=task["conv_id"])
        self._submit(task, watch, "stop-conv")

    def _running(self, task: dict, watch: _Watch, now: float) -> dict[str, Any] | None:
        timeout = task["timeout_seconds"]
        watch.fast_until = now + self.config.attention_fast_window_sec
        watch.next_continue = now + self.config.continue_check_sec
        watch.next_poll = now + self._fast_poll_interval()
        running = db.mark_subagent_running(
            task["id"],
            task["conv_id"],
            dispatch_mode=task["dispatch_mode"],
            app_state="working",
            deadline_at=_iso(now + timeout),
            max_deadline_at=_iso(now + timeout * self.config.max_timeout_multiplier),
            state_dir=self.state_dir,
        )
        if running:
            self._log_task(
                running["id"],
                "running",
                conv_id=running["conv_id"],
                dispatch_mode=running["dispatch_mode"],
                mount_dir=running["mount_dir"],
            )
        return running

    def _fail_send(self, task: dict, operation: str, code: int, reply: dict) -> None:
        event = f"{operation}_error"
        error = str(reply.get("error") or f"{operation.capitalize()} failed")
        diag = _reply_diag_fields(reply)
        self._log_task(task["id"], event, error, code=code, **diag)
        logger.warning("Task %s %s (code=%s): %s diag=%s", task["id"], event, code, " ".join(error[:256].split()), diag)
        self._finish(task, "failed", code, error)

    def _handle_not_sent_dispatch(self, task: dict, watch: _Watch, code: int, reply: dict, now: float) -> None:
        tid = task["id"]
        if task["cancel_requested"]:
            self._finish(task, "cancelled", 130, "Cancelled before send")
            return
        if (
            task["mode"] == "followup"
            and code == 18
            and reply.get("in_progress") is True
            and not reply.get("needs_attention")
            and not reply.get("sidebar_needs_attention")
            and not _is_ambiguous_send(code, reply)
            and task["redispatch_count"] < _FOLLOWUP_RETRIES
        ):
            # DONE may precede the app going idle. No AX lock or DB transaction spans the delay.
            if db.requeue_dispatching_task(tid, "followup_busy", self.state_dir):
                watch.next_poll = now + _FOLLOWUP_RETRY_SECONDS
                self._log_task(tid, "followup_busy", redispatch_count=task["redispatch_count"] + 1)
            else:
                self._finish(task, "cancelled", 130, "Cancelled before retry")
            return
        if (
            task["mode"] == "new"
            and reply.get("transient_fresh_ax") is True
            and code in (12, 13)
            and not _is_ambiguous_send(code, reply)
            and task["redispatch_count"] < _FRESH_AX_RETRIES
        ):
            if db.requeue_dispatching_task(tid, "ax_dispatch_retry", self.state_dir):
                watch.next_poll = now + _FRESH_AX_RETRY_SECONDS
                self._log_task(
                    tid,
                    "ax_dispatch_retry",
                    str(reply.get("error") or ""),
                    code=code,
                    redispatch_count=task["redispatch_count"] + 1,
                    **_reply_diag_fields(reply),
                )
            else:
                self._finish(task, "cancelled", 130, "Cancelled before retry")
            return
        self._fail_send(task, "dispatch", code or 14, reply)

    def _dispatch_result(self, task: dict | None, watch: _Watch, code: int, reply: dict, now: float) -> dict | None:
        if not task:
            return None
        if code == 130 and self._stop.is_set() and not task["cancel_requested"]:
            return None
        tid = task["id"]
        if task["mode"] == "new":
            self._next_fresh_dispatch_at = max(self._next_fresh_dispatch_at, now + _FRESH_DISPATCH_SETTLE_SECONDS)
        if reply.get("lease_conflict"):
            # Never poll or stop the other task's conversation.
            self._log_task(tid, "dispatch_error", reply["error"], code=code, **_reply_diag_fields(reply))
            self._finish(task, "interrupted", 14, reply["error"], "maybe_sent")
            return None
        if reply.get("not_sent"):
            self._handle_not_sent_dispatch(task, watch, code, reply, now)
            return None
        if task["ax_invoked_at"] and _is_ambiguous_send(code, reply):
            error = str(reply.get("error") or "Dispatch may already have sent the prompt")
            self._log_task(tid, "dispatch_error", error, code=code, **_reply_diag_fields(reply))
            return task
        if task["cancel_requested"]:
            return task
        if not code and reply.get("ok") and task["conv_id"]:
            if not self._ensure_lease(task):
                return None
            return self._running(task, watch, now)
        if reply.get("host_db_degraded") and not task["ax_invoked_at"] and task["redispatch_count"] < _HOST_RETRIES:
            if db.requeue_dispatching_task(tid, "host_db_degraded", self.state_dir):
                self._log_task(tid, "host_db_degraded", str(reply.get("error") or "Host state unavailable"))
                watch.next_poll = now + 1.0
            return None
        if task["ax_invoked_at"] and not task["conv_id"]:
            error = str(reply.get("error") or "Dispatch may already have sent the prompt (missing conversation ID)")
            self._log_task(tid, "dispatch_error", error, code=code or 14, **_reply_diag_fields(reply))
            self._finish(task, "interrupted", 14, error, "maybe_sent")
            return None
        self._fail_send(task, "dispatch", code or 14, reply)
        return None

    def _activity(self, task: dict, *, snapshot: dict | None = None) -> dict:
        if snapshot is not None:
            workspace = task.get("workspace_key") or task["cwd"]
            since = _timestamp(task["started_at"])
            active = False
            latest, latest_at = None, since
            for key, created, updated in snapshot["shell_updates"]:
                if created is not None and created < since:
                    continue
                if not policy.paths_overlap(workspace, key):
                    continue
                if created is None:
                    active = True
                if (updated_at := _timestamp(updated)) >= latest_at:
                    latest, latest_at = updated, updated_at
            return {"active": active, "latest_shell_at": latest, "available": not snapshot.get("degraded")}
        return host_db.query_workspace_host_activity(
            task["cwd"], task.get("workspace_key"), since_iso=task["started_at"], bus_dir=self.config.bus_dir
        )

    def _progress(self, task: dict, **changes) -> None:
        previous_state = task.get("app_state")
        db.update_subagent_progress(task["id"], state_dir=self.state_dir, **changes)
        task.update(changes)
        new_state = changes.get("app_state")
        if new_state and new_state != previous_state and new_state in (
            "waiting_shell",
            "screen_locked",
            "display_asleep",
            "needs_attention",
            "awaiting_approval",
            "conv_not_found",
            "idle",
        ):
            self._log_task(task["id"], "state_change", f"{previous_state} -> {new_state}", app_state=new_state)

    def _working(self, task: dict, now: float, state: str = "working") -> None:
        self._progress(
            task,
            app_state=state,
            last_progress_at=_iso(now),
            no_progress_continue_count=0,
            conv_not_found_since=None,
            needs_attention_since=None,
        )
        with suppress(OSError):
            driver.touch_alive_file(Path(task["task_dir"]))

    def _check_deadline(self, task: dict, watch: _Watch, now: float, latest_shell: float) -> bool:
        deadline = _timestamp(task["deadline_at"])
        if not deadline or now < deadline:
            return False
        started = _timestamp(task["started_at"])
        maximum = (
            _timestamp(task["max_deadline_at"])
            or started + task["timeout_seconds"] * self.config.max_timeout_multiplier
        )
        progress = _timestamp(task["last_progress_at"])
        # mark_subagent_running initializes last_progress_at to started_at.
        # Only subsequent activity counts; a real shell event may share that millisecond.
        recent = now - self.config.extend_active_window_sec
        active = (
            task["app_state"] == "waiting_shell"
            or (progress > started and progress >= recent)
            or latest_shell >= max(started, recent)
        )
        extended = min(maximum, max(now, deadline) + self.config.extend_step_sec)
        if active and extended > now:
            self._progress(
                task,
                deadline_at=_iso(extended),
                max_deadline_at=_iso(maximum),
                extended_count=task["extended_count"] + 1,
            )
            self._log_task(
                task["id"],
                "deadline_extended",
                deadline_at=_iso(extended),
                extended_count=task["extended_count"],
            )
            return False
        self._stop_task(task, watch, "timed_out", 124, "Timed out waiting for result.md")
        return True

    def _status(self, task: dict, watch: _Watch, code: int, reply: dict, now: float, *, approval: bool) -> None:
        config = self.config
        stamp = _iso(now)
        attention_flag = bool(reply.get("needs_attention") or reply.get("sidebar_needs_attention"))
        pending = _pending_tool(reply)
        awaiting = approval and bool(reply.get("denied") or pending)
        if approval or attention_flag or pending:
            watch.fast_until = now + config.attention_fast_window_sec
        interval = self._fast_poll_interval() if now < watch.fast_until else config.attention_poll_slow_sec
        watch.next_poll = now + interval
        if approval and reply.get("tool_allowed_recorded"):
            with suppress(OSError):
                driver.touch_alive_file(Path(task["task_dir"]))
            watch.next_continue = now + config.continue_check_sec
            watch.next_inspect_at = 0.0
            watch.denied_cards.clear()
            return
        if approval:
            watch.next_inspect_at = now + config.attention_poll_slow_sec
        if _is_display_blocked(reply):
            self._progress(task, app_state=_display_block_state(reply), app_checked_at=stamp)
        elif reply.get("gemini_running") is False:
            self._finish(task, "interrupted", 11, "Gemini.app is not running")
        elif code and not awaiting:
            self._progress(task, app_checked_at=stamp)
        elif reply.get("denied") or attention_flag or pending:
            self._attention_status(task, watch, reply, now, pending, approval=approval, awaiting=awaiting)
        elif task["app_state"] == "waiting_shell":
            watch.denied_cards.clear()
            watch.next_inspect_at = 0.0
            self._progress(task, app_checked_at=stamp)
        elif reply.get("conv_found") is False:
            missing = task["conv_not_found_since"] or stamp
            last_seen = max(_timestamp(missing), _timestamp(task["last_progress_at"]))
            if now - last_seen >= config.conv_lost_sec:
                self._finish(task, "failed", 19, "Conversation lost", "lost", mark_unhealthy=True)
            else:
                self._progress(
                    task,
                    app_checked_at=stamp,
                    app_state="conv_not_found",
                    conv_not_found_since=missing,
                    needs_attention_since=None,
                )
        elif reply.get("in_progress"):
            # Do NOT reset no_progress_continue_count or advance last_progress_at on in_progress=True;
            # only concrete progress (result.md growth, shell activity, tool_allowed) resets the stall budget.
            watch.next_inspect_at = 0.0
            watch.denied_cards.clear()
            self._progress(
                task,
                app_state="working",
                app_checked_at=stamp,
                conv_not_found_since=None,
                needs_attention_since=None,
            )
            with suppress(OSError):
                driver.touch_alive_file(Path(task["task_dir"]))
        elif reply.get("conv_found") and reply.get("in_progress") is False:
            watch.next_inspect_at = 0.0
            watch.denied_cards.clear()
            self._progress(
                task, app_checked_at=stamp, app_state="idle", needs_attention_since=None, conv_not_found_since=None
            )
            if now >= watch.next_continue and config.allow_dispatch:
                if (
                    task["no_progress_continue_count"] >= config.max_no_progress_continues
                    or task["continue_count"] >= config.max_total_continues
                ):
                    self._finish(task, "failed", 16, "Continue limit reached without DONE")
                else:
                    self._submit(task, watch, "continue-conv")
            elif config.allow_dispatch:
                watch.next_poll = min(watch.next_poll, watch.next_continue)

    def _attention_status(
        self, task: dict, watch: _Watch, reply: dict, now: float, pending: str, *, approval: bool, awaiting: bool
    ) -> None:
        config = self.config
        stamp = _iso(now)
        # A passive sidebar poll cannot identify the card, so keep the most recent
        # denial until the attention signal clears or a different title is visible.
        key = task["conv_id"], pending
        denied = watch.denied_cards.get(key)
        reason = reply.get("denial_reason") if reply.get("denied") else None
        if not approval and pending:
            if denied and now < denied[1]:
                awaiting = True
            elif not self._has_potential_approvals(task):
                reason = "tool_not_allowed"
                try:
                    canonical = policy.canonicalize_tool_name(pending)
                except ValueError:
                    canonical = ""
                self._audit_denial(task, pending, canonical, reason)
            else:
                self._submit(task, watch, "approve", pending)
                return
        elif not approval and reply.get("is_selected") is False:
            if now >= watch.next_inspect_at and self._has_potential_approvals(task) and self._has_approval_budget(task):
                self._submit(task, watch, "approve", "")
                return
            awaiting = bool(watch.denied_cards) or task["app_state"] == "awaiting_approval"

        if reason:
            if reason in ("tool_not_allowed", "policy_deny", "approval_limit_reached"):
                until = math.inf
            elif reason in ("host_worker_offline", "workspace_quarantined"):
                until = now + _DENIAL_COOLDOWN_SECONDS
            else:
                until = now + config.attention_poll_slow_sec
            watch.denied_cards[key] = (reason, until)
            watch.next_inspect_at = until
            awaiting = True
        state = "awaiting_approval" if awaiting else "needs_attention"
        since = task["needs_attention_since"] or stamp
        self._progress(
            task, app_checked_at=stamp, app_state=state, conv_not_found_since=None, needs_attention_since=since
        )
        expires = _timestamp(since) + config.needs_attention_fail_sec
        watch.next_poll = min(watch.next_poll, expires)
        if now >= expires:
            self._finish(task, "failed", 17, "Conversation is awaiting confirmation", state, mark_unhealthy=True)

    def _continued(self, task: dict, watch: _Watch, code: int, reply: dict, now: float) -> None:
        if code == 130 and self._stop.is_set() and not task["cancel_requested"]:
            return
        watch.next_continue = now + self.config.continue_check_sec
        if reply.get("skipped"):
            return
        if reply.get("continued") or _is_ambiguous_send(code, reply):
            watch.fast_until = now + self.config.attention_fast_window_sec
            if not reply.get("continue_persisted"):
                self._progress(
                    task,
                    app_state="working",
                    continue_count=task["continue_count"] + 1,
                    no_progress_continue_count=task["no_progress_continue_count"] + 1,
                )
                self._log_task(
                    task["id"],
                    "continue_sent",
                    continue_count=task["continue_count"],
                    no_progress_continue_count=task["no_progress_continue_count"],
                )
        elif code and not _is_display_blocked(reply):
            self._fail_send(task, "continue", code, reply)
        else:
            self._status(task, watch, code, reply, now, approval=False)

    def _can_submit_dispatch(self, task: dict, watch: _Watch, now: float) -> bool:
        if now < watch.next_poll:
            return False
        if task["mode"] != "new":
            return True
        if now < self._next_fresh_dispatch_at:
            return False
        return not any(
            other is not watch and other.future and other.operation == "dispatch"
            for other in self._watches.values()
        )

    def _ensure_lease(self, task: dict) -> bool:
        """A fenced row may name a conversation even when its lease was refused."""
        cid = task["conv_id"] or (task["target_conv_id"] if task["ax_invoked_at"] else None)
        if not cid:
            return True
        tid = task["id"]
        entry = db.get_pool_entry(cid, self.state_dir)
        if entry and entry["status"] == "busy":
            owned = entry["task_id"] == tid
        else:
            owned = db.lease_pool_entry(cid, tid, task["mount_dir"] or task["cwd"], self.state_dir)
        if not owned:
            self._log_task(tid, "dispatch_error", "Conversation lease conflict", conv_id=cid)
            self._finish(task, "interrupted", 14, "Conversation lease conflict", "maybe_sent")
            return False
        if not task["conv_id"]:
            self._progress(task, conv_id=cid)
        return True

    def _watch(self, task: dict) -> None:
        """Consume only ready replies. Disk, cancellation and deadlines run even during a slow AX call."""
        tid = task["id"]
        now = time.time()
        started = _timestamp(task["started_at"]) or now
        watch = self._watches.setdefault(
            tid,
            _Watch(
                started + self.config.attention_fast_window_sec,
                started + self.config.continue_check_sec,
                recovered=task["status"] == "running",
            ),
        )
        if watch.future and watch.operation in ("dispatch", "stop-conv"):
            if watch.operation == "dispatch" and task["cancel_requested"] and watch.future.cancel():
                watch.future = None
                self._finish(task, "cancelled", 130, "Cancelled before dispatch")
                return
            if not watch.future.done():
                return
            code, reply, _ = watch.future.result()
            if watch.operation == "stop-conv":
                stopped = not code and reply.get("stopped") is True
                if not stopped:
                    self._log_task(
                        tid,
                        "stop_failed",
                        str(reply.get("error") or "Failed to stop conversation"),
                        code=code or reply.get("code") or 1,
                        conv_id=task.get("conv_id"),
                    )
                self._finish(task, *watch.stopping, mark_unhealthy=not stopped)
                watch.future = None
                return
            task = self._dispatch_result(db.get_subagent_task(tid, self.state_dir, readonly=False), watch, code, reply, now)
            watch.future = None
            if not task:
                return
        if task["status"] == "dispatching" and not task["ax_invoked_at"]:
            if task["cancel_requested"]:
                self._finish(task, "cancelled", 130, "Cancelled before dispatch")
            elif self._can_submit_dispatch(task, watch, now):
                self._submit(task, watch, "dispatch")
            return
        if task["status"] == "dispatching" and not self._ensure_lease(task):
            return
        if not self._check_result(task, watch):
            return

        # A transient DB failure must leave the receipt available for the next tick.
        # A successful handler may already have queued the next AX operation.
        completed = watch.future if watch.future and watch.future.done() else None
        op = watch.operation if completed else ""
        code, reply, elapsed = completed.result() if completed else (0, {}, 0)
        self._watch_active(task, watch, now, op, code, reply)
        if completed and watch.future is completed:
            watch.future = None
        if op == "conv-status" or (op == "approve" and not reply.get("denied") and not reply.get("inspect_skipped")):
            self._latencies.append(elapsed)

    def _check_result(self, task: dict, watch: _Watch) -> bool:
        """Defer processing while DONE is settling or an AX write is still in flight."""
        watch.result_check = driver.check_result_done(Path(task["cwd"]), task["id"], previous=watch.result_check)
        done, _, signature = watch.result_check
        if done:
            # Leave completed writes on the watch until stability is confirmed. If the
            # marker disappears, their normal accounting must still run exactly once.
            observed = time.monotonic()
            if signature != watch.done_seen_sig:
                watch.done_seen_sig = signature
                watch.done_seen_at = observed
            if watch.future and watch.operation in ("continue-conv", "approve"):
                if watch.future.cancel():
                    watch.future = None
                elif not watch.future.done():
                    watch.deferred_done = True
                    return False
            if observed - watch.done_seen_at < _DONE_STABILITY_SECONDS:
                return False
        else:
            watch.done_seen_sig = None
        watch.deferred_done = False
        return True

    def _watch_active(self, task: dict, watch: _Watch, now: float, op: str, code: int, reply: dict) -> None:
        tid = task["id"]
        done, detail, signature = watch.result_check
        if op in ("approve", "continue-conv"):
            task = db.get_subagent_task(tid, self.state_dir, readonly=False)
            if not task or task["status"] in db.TERMINAL_STATUSES:
                self._watches.pop(tid, None)
                return
        if done:
            if _needs_stop_after_done(op, code, reply):
                self._stop_task(task, watch, "done", 0, "")
            else:
                self._finish(task, "done", 0)
            return
        if detail == "result.md exceeds the safe read limit":
            self._log_task(tid, "result_oversized", detail)
            self._stop_task(task, watch, "failed", 15, detail)
            return
        if task["cancel_requested"]:
            if task["status"] == "dispatching" and not task["conv_id"]:
                self._finish(
                    task,
                    "interrupted",
                    14,
                    "Dispatch may already have sent the prompt (cancellation could not stop unknown conversation)",
                    "maybe_sent",
                )
                return
            self._stop_task(task, watch, "cancelled", 130, "Cancellation requested")
            return
        if task["status"] == "dispatching":
            task = self._probe_dispatch(task, watch, op, code, reply, now)
            if not task:
                return

        if not op and watch.future and watch.operation == "approve":
            # AX can commit progress after this tick's task read. Consume its reply
            # and reload the row above before updating progress or deciding a timeout.
            return
        snap = self._tick_host_snapshot() if self._tick_host_snapshot else None
        activity = self._activity(task, snapshot=snap)
        result_progress = _observe_result_progress(watch, task, signature, now)
        latest_shell = _timestamp(activity["latest_shell_at"])
        if activity["active"]:
            # Repeated shell activity must not clear a pending approval's timeout.
            if not task["needs_attention_since"]:
                self._working(task, now, "waiting_shell")
            watch.next_continue = now + self.config.continue_check_sec
        elif result_progress is not None:
            self._working(task, result_progress)
            watch.next_continue = now + self.config.continue_check_sec
        elif latest_shell > _timestamp(task["last_progress_at"]) + 0.001:
            if not task["needs_attention_since"]:
                self._working(task, latest_shell)
            watch.next_continue = now + self.config.continue_check_sec
        elif task["app_state"] == "waiting_shell" and not (snap and snap.get("degraded")):
            self._progress(task, app_state="working")
            watch.next_poll = now
        if self._check_deadline(task, watch, now, latest_shell):
            return
        if op in ("conv-status", "approve"):
            self._status(task, watch, code, reply, now, approval=op == "approve")
        elif op == "continue-conv":
            self._continued(task, watch, code, reply, now)
        elif not watch.future and now >= watch.next_poll:
            self._submit(task, watch, "conv-status")

    def _probe_dispatch(
        self, task: dict, watch: _Watch, op: str, code: int, reply: dict, now: float
    ) -> dict | None:
        # A fenced send without a committed running row must never be repeated.
        if task["conv_id"] and op != "conv-status":
            if not watch.future and now >= watch.next_poll:
                self._submit(task, watch, "conv-status")
            return None
        if task["conv_id"] and _is_display_blocked(reply):
            self._progress(task, app_state=_display_block_state(reply), app_checked_at=_iso(now))
            watch.next_poll = now + self._fast_poll_interval()
            return None
        if code or not reply.get("conv_found") or not (
            reply.get("in_progress") or reply.get("needs_attention") or reply.get("sidebar_needs_attention")
        ):
            if code == 130 and self._stop.is_set() and not task["cancel_requested"]:
                return None
            self._finish(
                task,
                "interrupted",
                14,
                "Dispatch may already have sent the prompt",
                "maybe_sent",
                mark_unhealthy=bool(code or not reply.get("conv_found")),
            )
            return None
        return self._running(task, watch, now)

    @contextmanager
    def _shared_host_snapshot(self, tasks: list[dict]):
        # Only the scheduler shares this snapshot. AX sends and approvals recheck live state.
        @cache
        def tick_snapshot() -> dict:
            earliest = min((_timestamp(task["started_at"] or task["created_at"]) for task in tasks), default=None)
            return db.read_host_workspace_activity(
                self.config.bus_dir, shell_updates_since=earliest, busy_timeout_ms=250
            )

        self._tick_host_snapshot = tick_snapshot
        try:
            yield
        finally:
            self._tick_host_snapshot = None

    def recover_on_startup(self) -> None:
        """Recover durable state immediately and schedule live probes on the AX lane."""
        logger.info("Subagent daemon starting pid=%s version=%s", os.getpid(), __version__)
        db.init_db(self.state_dir)
        db.reset_uninvoked_dispatching_tasks(self.state_dir)
        db.reset_pending_workspace_keys(self.state_dir)
        active = db.list_active_subagent_tasks(self.state_dir)
        db.reconcile_pool_leases({task["id"] for task in active}, self.state_dir)
        with self._shared_host_snapshot(active):
            for task in active:
                if task["status"] == "running" and not self._ensure_lease(task):
                    continue
                cid = task["conv_id"] or task["target_conv_id"]
                self._log_task(task["id"], "recovered", status=task["status"], conv_id=cid, app_state=task["app_state"])
                self._watch(task)

    def _effective_daemon_allowlist(self) -> list[str]:
        if self.config.approval_policy == "deny":
            return []
        if self.config.approval_policy == "allowlist":
            # MCP applies the same per-request host filter to the published list.
            return sorted(set(policy.parse_tool_allowlist(self.config.approval_allowlist)[1]))
        tools, _ = policy.compute_effective_approval_tools(
            self.config.approval_policy, self.config.approval_allowlist, "allow_host_commands"
        )
        return sorted(tools)

    def _heartbeat(self) -> None:
        median = statistics.median(self._latencies) if self._latencies else 0
        db.write_daemon_state(
            {
                "daemon_pid": os.getpid(),
                "daemon_version": __version__,
                "daemon_started_at": self._started_at,
                "heartbeat_at": db.utc_now_iso(),
                "active_tasks": len(self._watches),
                "max_concurrent_tasks": self.config.max_concurrent_tasks,
                "allow_dispatch": self.config.allow_dispatch,
                "allow_fresh_conversation": True,
                "allow_unrestricted_roots": self.config.allow_unrestricted_roots,
                "tool_approval_policy": self.config.approval_policy,
                "tool_approval_allowlist": self._effective_daemon_allowlist(),
                "max_auto_approvals_per_run": self.config.max_auto_approvals_per_run,
                "ax_check": self._ax_check,
                "ax_latency_median_sec": round(median, 3),
                "ax_slow_warning": len(self._latencies) == self._latencies.maxlen and median > 15,
            },
            state_dir=self.state_dir,
        )

    def _consume_ax_check_sentinel(self) -> bool:
        return consume_private_sentinel(self.state_dir, db.get_ax_check_request_path(self.state_dir).name)

    def _pump_system_jobs(self, now: float) -> None:
        if self._stop.is_set():
            return

        if self._ax_check_future and self._ax_check_future.done():
            code, reply, _ = self._ax_check_future.result()
            self._ax_check_future = None
            if code != 130 or reply:
                self._ax_check = _normalize_ax_check(code, reply)
                self._ax_check_at = now + self.config.ax_check_interval_sec
                self._heartbeat()
                self._heartbeat_at = now + self.config.heartbeat_interval

        if self._consume_ax_check_sentinel():
            self._ax_check_pending = True

        if not self._ax_check_future and (self._ax_check_pending or now >= self._ax_check_at):
            self._ax_check_pending = False
            self._ax_check_future = Future()
            self._ax_check_promote_at = now + min(15.0, self.config.ax_check_interval_sec)
            self._jobs.put((PRIORITY_MAINT, next(self._sequence), "", "ax-check", "", self._ax_check_future))
        elif self._ax_check_future and now >= self._ax_check_promote_at and self._ax_check_future.cancel():
            # Once overdue, join the dispatch FIFO. Stop requests still take precedence.
            self._ax_check_promote_at = math.inf
            self._ax_check_future = Future()
            self._jobs.put((PRIORITY_DISPATCH, next(self._sequence), "", "ax-check", "", self._ax_check_future))

    def tick(self) -> None:
        now = time.monotonic()
        self._pump_system_jobs(now)
        if now >= self._heartbeat_at:
            self._heartbeat()
            self._heartbeat_at = now + self.config.heartbeat_interval
        if now >= self._prune_at:
            db.prune_subagent_tasks(self.config.retention_days, self.config.retention_min, self.state_dir)
            db.prune_stale_pool_entries(self.state_dir, max_age_seconds=self.config.retention_days * 86400)
            self._prune_at = now + 86400
        if self._stop.is_set():
            return
        tasks = db.list_active_subagent_tasks(self.state_dir)
        with self._shared_host_snapshot(tasks):
            for task in tasks:
                if self._stop.is_set():
                    return
                self._watch(task)
            if self._stop.is_set():
                return
            self._claim(self.config.max_concurrent_tasks - len(self._watches))

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run_forever(self) -> None:
        lock = acquire_daemon_lock(self.state_dir)
        try:
            # Keep the WAL files stable between short-lived DB calls from both
            # threads. This idle autocommit connection holds no transaction.
            with closing(db.connect_db(self.state_dir)):
                self.recover_on_startup()
                self._thread.start()
                while not self._stop.is_set():
                    if not self._thread.is_alive() and not self._stop.is_set():
                        raise RuntimeError("Serial AX worker thread exited unexpectedly")
                    self._wake.clear()
                    try:
                        self.tick()
                    except (sqlite3.Error, OSError):
                        logger.exception("Supervisor tick failed")
                    if not self._stop.is_set():
                        if not self._thread.is_alive() and not self._stop.is_set():
                            raise RuntimeError("Serial AX worker thread exited unexpectedly")
                        self._wake.wait(self.config.poll_interval)
        finally:
            self.stop()
            if self._thread.is_alive():
                self._thread.join()
            release_daemon_lock(lock)


def main() -> int:
    configure_service_logging(
        tag="gemini-subagent-daemon",
        logger_name=__name__,
        get_logs_dir=db.get_logs_dir,
        filename="subagent_daemon.log",
    )
    daemon = SubagentDaemon()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: daemon.stop())
    try:
        daemon.run_forever()
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        logger.error("Cannot run subagent daemon: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
