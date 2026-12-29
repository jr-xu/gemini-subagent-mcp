"""Private SQLite state for the Gemini.app subagent queue and conversation leases."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO

from gemini_subagent.mcp_common import (
    REQUEST_ID_MAX_LEN as REQUEST_ID_MAX_LEN,
    RequestIdConflictError,
    SnapshotConnection,
    _check_regular,
    _directory_fd,
    _tighten_private_dir,
    connect_sqlite_readonly,
    copy_sqlite_files,
    enable_sqlite_wal,
    ensure_private_dir,
    ensure_private_file,
    ensure_sqlite_files_private,
    extract_quarantine_keys,
    has_control_chars,
    parse_iso_utc,
    paths_overlap,
    read_private_json,
    same_workspace,
    utc_now_iso,
    validate_request_id,
    validate_utf8_text,
    write_private_json,
)

from .policy import REQUEST_MODES

CURRENT_SCHEMA_VERSION = 3
SUBAGENT_TASK_ID_RE = re.compile(r"^sub_[0-9]+_[0-9a-f]{8}$")
TERMINAL_STATUSES = ("done", "failed", "cancelled", "timed_out", "interrupted")
VALID_STATUSES = ("pending", "dispatching", "running", *TERMINAL_STATUSES)
EMPTY_POOL = {"idle": 0, "available": 0, "reserved": 0, "busy": 0, "unhealthy": 0}
MAX_PROMPT_BYTES = 256 * 1024
MAX_TASK_LOG_BYTES = 1024 * 1024
MAX_RESULT_BYTES = 2 * 1024 * 1024
_DONE_TRIM = "`*_ \t\r"
ResultSignature = tuple[int, int, int]
ResultCheck = tuple[bool, str, ResultSignature | None]
_DB_FILES_LOCK = Lock()
_BUSY_MS = ContextVar("subagent_db_busy_timeout_ms", default=10_000)
StateDir = str | Path | None


def get_state_dir(state_dir: StateDir = None) -> Path:
    if state_dir is None:
        state_dir = os.environ.get("SUBAGENT_STATE_DIR", "").strip() or "~/.local/state/gemini-subagent"
    path = Path(os.path.expanduser(state_dir))
    if path.is_symlink():  # Must check before realpath erases the final link.
        raise OSError(f"Refusing symlinked state directory: {path}")
    return Path(os.path.realpath(path))


def get_db_path(state_dir: StateDir = None) -> Path:
    return get_state_dir(state_dir) / "subagent.db"


def get_logs_dir(state_dir: StateDir = None) -> Path:
    path = get_state_dir(state_dir) / "logs"
    if path.is_symlink():
        raise OSError(f"Refusing symlinked logs directory: {path}")
    return path


def get_daemon_state_path(state_dir: StateDir = None) -> Path:
    return get_state_dir(state_dir) / "subagent_state.json"


def get_daemon_lock_path(state_dir: StateDir = None) -> Path:
    return get_state_dir(state_dir) / "subagent.lock"


def get_ax_lock_path(state_dir: StateDir = None) -> Path:
    return get_state_dir(state_dir) / "ax.lock"


def get_ax_check_request_path(state_dir: StateDir = None) -> Path:
    return get_state_dir(state_dir) / "ax_check.request"


def get_task_log_path(task_id: str, state_dir: StateDir = None) -> Path:
    if not isinstance(task_id, str) or not SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid subagent task_id")
    return get_logs_dir(state_dir) / f"{task_id}.log"


def _regular_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _check_regular(info, path)
    return info


@contextmanager
def _open_regular(path: Path) -> Iterator[BinaryIO]:
    """Pin each ancestor directory through the file's parent with openat."""
    if ".." in path.parts:
        raise ValueError("Parent traversal is not allowed")
    parent = path.parent
    if ".gemini-task" in parent.parts:
        base = Path(*parent.parts[: parent.parts.index(".gemini-task")])
        tail = parent.relative_to(base)
        with _directory_fd(base) as base_fd, _directory_fd(tail, dir_fd=base_fd) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    else:
        with _directory_fd(parent) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        # Allow st_nlink == 0 on already-opened read fds (concurrent os.replace or
        # WAL checkpoint unlinking), while still strictly refusing hardlinks (>= 2).
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_uid != os.geteuid():
            raise OSError(f"Refusing linked, non-regular or foreign file: {path}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        yield stream


def safe_read_regular_file(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> tuple[bytes, bool]:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    target = max_bytes + 1
    buf = bytearray()
    with _open_regular(Path(path)) as stream:
        while len(buf) < target:
            chunk = stream.read(min(65536, target - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
    return bytes(buf[:max_bytes]), len(buf) > max_bytes


def append_task_log(
    task_id: str,
    event: str,
    message: str = "",
    *,
    data: dict[str, Any] | None = None,
    state_dir: StateDir = None,
) -> Path:
    """Append a bounded single-line entry to SUBAGENT_STATE_DIR/logs/<task_id>.log safely."""
    path = get_task_log_path(task_id, state_dir)
    if not isinstance(event, str) or not event.strip():
        raise ValueError("event must be a non-empty string")
    clean_event = " ".join(event.split())
    clean_message = " ".join(str(message).split()) if message else ""
    parts = [utc_now_iso(), f"[{clean_event}]"]
    if clean_message:
        parts.append(clean_message)
    if data is not None:
        parts.append(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    line_bytes = (" ".join(parts) + "\n").encode("utf-8", errors="replace")

    logs_dir = path.parent
    with _directory_fd(logs_dir.parent, create=True) as parent:
        _tighten_private_dir(parent, logs_dir.parent)
        with _directory_fd(Path(logs_dir.name), create=True, dir_fd=parent) as dir_fd:
            _tighten_private_dir(dir_fd, logs_dir)
            fd = os.open(
                path.name,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=dir_fd,
            )
    with ExitStack() as cleanup:
        cleanup.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        cleanup.callback(fcntl.flock, fd, fcntl.LOCK_UN)
        info = os.fstat(fd)
        _check_regular(info, path, require_owner=True)
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        remaining = MAX_TASK_LOG_BYTES - info.st_size
        if remaining <= 0:
            return path
        payload = line_bytes
        if len(payload) > remaining:
            suffix = b"...[capped]\n"
            if remaining < len(suffix):
                return path
            cut = remaining - len(suffix)
            prefix = payload[:cut].decode("utf-8", errors="ignore").encode("utf-8")
            payload = prefix + suffix
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                break
            written += n
    return path


def safe_read_task_result(project_dir: Path, task_id: str, *, max_bytes: int = MAX_RESULT_BYTES) -> tuple[bytes, bool]:
    if not isinstance(task_id, str) or not SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid subagent task_id")
    # _open_regular checks both task directories with O_DIRECTORY | O_NOFOLLOW.
    path = Path(project_dir) / ".gemini-task" / task_id / "result.md"
    return safe_read_regular_file(path, max_bytes=max_bytes)


def inspect_task_result(
    project_dir: Path,
    task_id: str,
    *,
    check_done: bool = False,
    max_bytes: int = MAX_RESULT_BYTES,
) -> tuple[int, bool, bool | None]:
    """O(1) safe fstat (and optional 4 KiB tail DONE check) on result.md.

    Returns (size_bytes, capped, has_done_or_none).
    """
    if not isinstance(task_id, str) or not SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid subagent task_id")
    project = Path(project_dir)
    task_rel = Path(".gemini-task") / task_id
    with _directory_fd(project) as project_fd, _directory_fd(task_rel, dir_fd=project_fd) as directory:
        fd = os.open("result.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            _check_regular(info, project / task_rel / "result.md")
            capped = info.st_size > max_bytes
            if not check_done:
                return info.st_size, capped, None
            if capped:
                return info.st_size, True, False
            start = max(0, info.st_size - 4096)
            os.lseek(fd, start, os.SEEK_SET)
            data = os.read(fd, info.st_size - start)
            if len(data) != info.st_size - start:
                return info.st_size, False, False
        finally:
            os.close(fd)
    marker = _done_start(data.decode("utf-8-sig" if start == 0 else "utf-8", errors="replace"))
    has_done = marker is not None and not (start and not marker)
    return info.st_size, False, has_done


def stat_task_result(project_dir: Path, task_id: str, *, max_bytes: int = MAX_RESULT_BYTES) -> tuple[int, bool]:
    """O(1) safe fstat on result.md using pinned directory fds and O_NOFOLLOW."""
    size, capped, _ = inspect_task_result(project_dir, task_id, check_done=False, max_bytes=max_bytes)
    return size, capped


def _done_start(text: str) -> int | None:
    text = text.rstrip()
    start = max(text.rfind("\n"), text.rfind("\r")) + 1
    return start if text[start:].strip(_DONE_TRIM) == "DONE" else None


def check_result_done(project_dir: Path, task_id: str, *, previous: ResultCheck | None = None) -> ResultCheck:
    """Inspect only a changed tail. Return the pinned file signature for cross-tick stability."""
    if not isinstance(task_id, str) or not SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        return False, "Cannot read result.md: Invalid subagent task_id", None
    project = Path(project_dir)
    task_rel = Path(".gemini-task") / task_id
    try:
        with _directory_fd(project) as project_fd, _directory_fd(task_rel, dir_fd=project_fd) as directory:
            fd = os.open("result.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_uid != os.geteuid():
                    raise OSError("Refusing linked, non-regular or foreign result.md")
                if info.st_size > MAX_RESULT_BYTES:
                    return False, "result.md exceeds the safe read limit", None
                signature = info.st_ino, info.st_size, info.st_mtime_ns
                if previous and previous[2] == signature:
                    return previous
                start = max(0, info.st_size - 4096)
                os.lseek(fd, start, os.SEEK_SET)
                data = os.read(fd, info.st_size - start)
                if len(data) != info.st_size - start:
                    return False, "result.md is still changing", None
            finally:
                os.close(fd)
    except FileNotFoundError:
        return False, "result.md not found", None
    except (OSError, ValueError) as exc:
        return False, f"Cannot read result.md: {exc}", None
    marker = _done_start(data.decode("utf-8-sig" if start == 0 else "utf-8", errors="replace"))
    # A truncated first line might only end in DONE. Require a visible line boundary.
    if marker is None or (start and not marker):
        return False, "result.md is incomplete", signature
    return True, "DONE", signature


def check_result_done_stable(
    project_dir: Path,
    task_id: str,
    *,
    settle_seconds: float = 0.3,
) -> ResultCheck:
    """Confirm result.md ends with DONE and keeps an unchanged file signature across a settle window."""
    first = check_result_done(project_dir, task_id)
    if not first[0] or first[2] is None:
        return first
    if settle_seconds > 0:
        time.sleep(settle_seconds)
    second = check_result_done(project_dir, task_id)
    if not second[0] or second[2] != first[2]:
        return False, "result.md is still changing", second[2]
    return second


def is_reconcilable_terminal_task(task: Mapping[str, Any] | None) -> bool:
    """Non-cancelled timed_out, interrupted, or UI-reached non-oversized failed tasks may reconcile late DONE."""
    if not task or task.get("cancel_requested"):
        return False
    status = task.get("status")
    if status in ("timed_out", "interrupted"):
        return True
    if status != "failed" or task.get("exit_code") == 15:
        return False
    return task.get("exit_code") in (16, 17) or bool(task.get("ax_invoked_at"))


def write_daemon_state(payload: dict, state_dir: StateDir = None) -> Path:
    return write_private_json(get_daemon_state_path(state_dir), payload)


def read_subagent_state(state_dir: StateDir = None) -> dict | None:
    return read_private_json(get_daemon_state_path(state_dir))


read_daemon_state = read_subagent_state


_TABLES = {
    "subagent_tasks": """
        id TEXT PRIMARY KEY NOT NULL,
        request_id TEXT,
        request_fingerprint TEXT,
        mode TEXT NOT NULL,
        cwd TEXT NOT NULL,
        workspace_key TEXT,
        workspace_key_conservative INTEGER NOT NULL DEFAULT 0,
        mount_dir TEXT,
        target_conv_id TEXT,
        prompt TEXT NOT NULL,
        model TEXT,
        timeout_seconds INTEGER NOT NULL,
        tool_approval_mode TEXT NOT NULL,
        host_commands INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        app_state TEXT,
        conv_id TEXT,
        dispatch_mode TEXT,
        task_dir TEXT,
        result_path TEXT,
        ax_invoked_at TEXT,
        started_at TEXT,
        finished_at TEXT,
        deadline_at TEXT,
        max_deadline_at TEXT,
        last_progress_at TEXT,
        app_checked_at TEXT,
        needs_attention_since TEXT,
        conv_not_found_since TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        continue_count INTEGER NOT NULL DEFAULT 0,
        no_progress_continue_count INTEGER NOT NULL DEFAULT 0,
        redispatch_count INTEGER NOT NULL DEFAULT 0,
        extended_count INTEGER NOT NULL DEFAULT 0,
        auto_approvals_count INTEGER NOT NULL DEFAULT 0,
        exit_code INTEGER,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    """,
    "conv_pool": """
        conv_id TEXT PRIMARY KEY NOT NULL,
        mount_dir TEXT NOT NULL,
        status TEXT NOT NULL,
        task_id TEXT,
        updated_at TEXT NOT NULL
    """,
    "approval_audit": """
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        conv_id TEXT,
        raw_title TEXT NOT NULL,
        canonical_tool TEXT NOT NULL,
        policy TEXT NOT NULL,
        decision TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    """,
}
_INDEXES = {
    "idx_subagent_tasks_status_created": "subagent_tasks(status, created_at)",
    "idx_subagent_tasks_request_id": "subagent_tasks(request_id) WHERE request_id IS NOT NULL",
    "idx_subagent_tasks_cwd_created": "subagent_tasks(cwd, created_at)",
    "idx_conv_pool_mount_status": "conv_pool(mount_dir, status)",
    "idx_approval_audit_task_created": "approval_audit(task_id, created_at)",
}


@contextmanager
def db_busy_timeout(timeout_ms: int) -> Iterator[None]:
    token = _BUSY_MS.set(max(0, int(timeout_ms)))
    try:
        yield
    finally:
        _BUSY_MS.reset(token)


def _schema_ready(conn: sqlite3.Connection) -> bool:
    if conn.execute("PRAGMA user_version").fetchone()[0] != CURRENT_SCHEMA_VERSION:
        return False
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    if not indexes.issuperset(_INDEXES):
        return False
    for name, definition in _TABLES.items():
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({name})")]
        if columns != [field.split()[0] for field in definition.split(",")]:
            return False
    return True


def _install_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > CURRENT_SCHEMA_VERSION:
            raise sqlite3.DatabaseError("Cannot downgrade a newer subagent schema")
        if 0 < version < 3:
            # v1 and v2 share the task and lease layouts. Only v2 had prep requests.
            # Dropping the old tables also removes their obsolete indexes.
            conn.execute("DROP TABLE IF EXISTS pool_prep_requests")
            for name in ("subagent_tasks", "conv_pool"):
                old_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}
                if not old_columns:
                    continue
                definition = _TABLES[name]
                columns = [field.split()[0] for field in definition.split(",")]
                # Preserve rowid too: it breaks ties for tasks enqueued in the same millisecond.
                projection = ", ".join(["rowid", *(col for col in columns if col in old_columns)])
                conn.execute(f"CREATE TABLE {name}_v3 ({definition})")
                conn.execute(f"INSERT INTO {name}_v3 ({projection}) SELECT {projection} FROM {name}")
                conn.execute(f"DROP TABLE {name}")
                conn.execute(f"ALTER TABLE {name}_v3 RENAME TO {name}")
                if name == "conv_pool":
                    conn.execute("UPDATE conv_pool SET status='idle', task_id=NULL WHERE status='reserved'")
        for name, columns in _TABLES.items():
            conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
        for name, spec in _INDEXES.items():
            unique = "UNIQUE" if name == "idx_subagent_tasks_request_id" else ""
            conn.execute(f"CREATE {unique} INDEX IF NOT EXISTS {name} ON {spec}")
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
        if not _schema_ready(conn):
            raise sqlite3.DatabaseError("Invalid subagent schema")


def _enable_wal(conn: sqlite3.Connection) -> None:
    enable_sqlite_wal(conn, busy_timeout_ms=_BUSY_MS.get())


def connect_db(state_dir: StateDir = None) -> sqlite3.Connection:
    path = get_db_path(state_dir)
    ensure_private_dir(path.parent)
    ensure_private_dir(get_logs_dir(path.parent))
    with _DB_FILES_LOCK:
        if _regular_info(path) is None:
            ensure_private_file(path, create=True)
    ensure_sqlite_files_private(path, lock=_DB_FILES_LOCK, sidecars=("-wal", "-shm", "-journal"))
    conn = sqlite3.connect(path, timeout=_BUSY_MS.get() / 1000, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > CURRENT_SCHEMA_VERSION:
            raise sqlite3.DatabaseError(f"Unsupported subagent schema version {version}")
        _enable_wal(conn)
        if version < CURRENT_SCHEMA_VERSION:
            _install_schema(conn)
        ensure_sqlite_files_private(path, lock=_DB_FILES_LOCK, sidecars=("-wal", "-shm", "-journal"))
        return conn
    except BaseException:
        conn.close()
        raise


def init_db(state_dir: StateDir = None) -> Path:
    base = get_state_dir(state_dir)
    ensure_private_dir(base)
    ensure_private_file(get_daemon_state_path(base))
    ensure_private_file(get_daemon_lock_path(base), create=True)
    ensure_private_file(get_ax_lock_path(base), create=True)
    path = get_db_path(base)
    with closing(connect_db(base)) as conn:
        if not _schema_ready(conn):
            _install_schema(conn)
            ensure_sqlite_files_private(path, lock=_DB_FILES_LOCK, sidecars=("-wal", "-shm", "-journal"))
    return path


@contextmanager
def _transaction(state_dir: StateDir) -> Iterator[sqlite3.Connection]:
    with closing(connect_db(state_dir)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def connect_db_readonly(state_dir: StateDir = None) -> SnapshotConnection:
    path = get_db_path(state_dir)
    return connect_sqlite_readonly(path, busy_timeout_ms=_BUSY_MS.get(), verify_dirs=(get_logs_dir(path.parent),))


@contextmanager
def _readonly_query_conn(state_dir: StateDir = None) -> Iterator[sqlite3.Connection]:
    """Open a temporary read-only snapshot without touching live SQLite state or running migrations."""
    path = get_db_path(state_dir)
    for directory in (path.parent, get_logs_dir(path.parent)):
        if directory.is_symlink():
            raise OSError(f"Refusing symlinked directory: {directory}")
    info = path.lstat()
    _check_regular(info, path)
    busy_ms = _BUSY_MS.get()
    with tempfile.TemporaryDirectory(prefix="subagent-query-") as tmp:
        snapshot = Path(tmp) / path.name
        copy_sqlite_files(path, snapshot, busy_timeout_ms=busy_ms)
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_ms))}")
            conn.execute("PRAGMA query_only = ON")
            yield conn


def inspect_db_readonly(
    state_dir: StateDir = None, *, connect_fn: Callable[[StateDir], SnapshotConnection] | None = None
) -> dict:
    """Inspect a snapshot for doctor, including uninitialized and pre-migration state."""
    connect = connect_fn or connect_db_readonly
    try:
        with closing(connect(state_dir)) as conn:
            pool, _ = summarize_pool_conn(conn)
            return {
                "db_path": get_db_path(state_dir),
                "db_ok": True,
                "db_error": None,
                "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
                "schema_ready": _schema_ready(conn) and str(conn.source_journal_mode).lower() == "wal",
                "journal_mode": conn.source_journal_mode,
                "pool": {key: pool[key] for key in EMPTY_POOL},
            }
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {"db_ok": False, "schema_ready": False, "db_error": str(exc), "pool": EMPTY_POOL.copy()}


def _protected_conv_ids_conn(conn: sqlite3.Connection) -> set[str]:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(subagent_tasks)")}
    ids = [name for name in ("conv_id", "target_conv_id") if name in columns]
    if not ids or "status" not in columns:
        return set()
    rows = conn.execute(
        f"SELECT {', '.join(ids)} FROM subagent_tasks WHERE status IN ('pending','dispatching','running')"
    )
    return {cid for row in rows for cid in row if cid is not None}


def summarize_pool_conn(conn: sqlite3.Connection) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """Summarize leases on the same snapshot, including databases awaiting migration."""
    pool = {**EMPTY_POOL, "total": 0}
    by_mount: dict[str, dict[str, int]] = {}
    columns = {row[1] for row in conn.execute("PRAGMA table_info(conv_pool)")}
    if "status" not in columns:
        return pool, by_mount

    protected = _protected_conv_ids_conn(conn)
    mount = "mount_dir" if "mount_dir" in columns else "NULL"
    cid = "conv_id" if "conv_id" in columns else "NULL"
    for directory, status, conv in conn.execute(f"SELECT {mount}, status, {cid} FROM conv_pool"):
        if status not in ("idle", "busy", "unhealthy"):
            continue
        pool["total"] += 1
        bucket = pool if directory is None else by_mount.setdefault(directory, EMPTY_POOL.copy())
        bucket[status] += 1
        # Preserve the MCP counters. Only explicit followups may acquire idle leases.
        if status == "idle" and conv not in protected:
            bucket["available"] += 1
    for bucket in by_mount.values():
        for key, count in bucket.items():
            pool[key] += count
    return pool, by_mount


def readonly_subagent_snapshot(state_dir: StateDir = None) -> dict | None:
    """Return task and pool counts strictly read-only, or None if subagent.db does not exist."""
    try:
        conn = connect_db_readonly(state_dir)
    except FileNotFoundError:
        return None
    with closing(conn):
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        task_counts = {status: 0 for status in VALID_STATUSES}
        if "subagent_tasks" in tables:
            for status, count in conn.execute("SELECT status, COUNT(*) FROM subagent_tasks GROUP BY status"):
                task_counts[status] = int(count)
        pool_counts, pool_by_mount = summarize_pool_conn(conn)
        return {
            "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "schema_ready": _schema_ready(conn) and str(conn.source_journal_mode).lower() == "wal",
            "journal_mode": conn.source_journal_mode,
            "tasks": task_counts,
            "active_tasks": task_counts["dispatching"] + task_counts["running"],
            "pool": {key: pool_counts[key] for key in EMPTY_POOL},
            "pool_by_mount": pool_by_mount,
        }


def read_host_workspace_activity(
    bus_dir: str | Path | None = None,
    *,
    shell_updates_since: float | None = None,
    busy_timeout_ms: int | None = None,
) -> dict[str, Any]:
    """Read claim blockers and optional shell progress from one read-only host snapshot."""
    from gemini_subagent.host import db as host_db

    raw_state = host_db.read_host_state(bus_dir)
    state = raw_state or {}
    queue_ttl = state.get("queue_ttl")
    if type(queue_ttl) is not int or queue_ttl < 1:
        queue_ttl = 300
    result = {
        "state": state,
        "active_workspaces": set(),
        "quarantined_workspaces": set(),
        "db_checked": False,
        "degraded": False,
        "error": None,
    }
    active_statuses = ("running", "pending")
    statuses = active_statuses
    if shell_updates_since is not None:
        statuses += host_db.TERMINAL_STATUSES
        result["shell_updates"] = []
    budget = host_db.db_busy_timeout(busy_timeout_ms) if busy_timeout_ms is not None else nullcontext()
    try:
        with budget, closing(host_db.connect_db_readonly(bus_dir)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "tasks" not in tables:
                raise sqlite3.OperationalError("Missing tasks table in host bus.db")
            # An unlock is authoritative immediately, even before the next worker heartbeat.
            quarantined: set[str] = set()
            if "workspace_quarantine" in tables:
                rows = conn.execute("SELECT workspace_key FROM workspace_quarantine")
                keys = extract_quarantine_keys({"workspace_key": row[0]} for row in rows)
                if keys is None:
                    raise sqlite3.DatabaseError("Invalid workspace_quarantine key")
                quarantined = keys

            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            cwd = "NULLIF(TRIM(cwd), '')"
            ws = f"COALESCE(NULLIF(TRIM(workspace_key), ''), {cwd})" if "workspace_key" in cols else cwd
            kind = "kind='shell' AND " if "kind" in cols else ""
            times = ", ".join(c if c in cols else "NULL" for c in ("queue_expires_at", "created_at", "updated_at"))
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"SELECT {ws}, status, {times} FROM tasks WHERE {kind}status IN ({placeholders})", statuses
            )
            now = datetime.now(timezone.utc)
            active: set[str] = set()
            updates = []
            for key, status, expires, created, updated in rows:
                if key is None or (isinstance(key, str) and not key.strip()):
                    continue
                if not isinstance(key, str) or has_control_chars(key):
                    raise sqlite3.DatabaseError("Invalid host task workspace")
                if status in active_statuses:
                    if status == "pending":
                        expiry, err = host_db.effective_queue_expiry(created, expires, queue_ttl)
                        if err or (expiry is not None and expiry <= now):
                            continue
                    active.add(key)
                    if shell_updates_since is not None:
                        updates.append((key, None, updated))
                elif shell_updates_since is not None:
                    stamp = parse_iso_utc(created)
                    if stamp is not None and (created_at := stamp.timestamp()) >= shell_updates_since:
                        updates.append((key, created_at, updated))
        result.update(
            db_checked="workspace_quarantine" in tables, active_workspaces=active, quarantined_workspaces=quarantined
        )
        if shell_updates_since is not None:
            result["shell_updates"] = updates
    except FileNotFoundError:
        pass
    except (OSError, sqlite3.DatabaseError) as exc:
        result.update(degraded=True, error=str(exc))
        return result
    if not result["db_checked"]:
        if raw_state is None and os.path.lexists(host_db.get_host_state_path(bus_dir)):
            result.update(degraded=True, error="Unreadable or unsafe host_state.json")
        elif (keys := extract_quarantine_keys(state.get("quarantined_workspaces", []))) is None:
            result.update(degraded=True, error="Invalid quarantined_workspaces in host state")
        else:
            result["quarantined_workspaces"] = keys
    return result


def _absolute(value: str, field: str) -> str:
    if error := validate_utf8_text(value, field=field):
        raise ValueError(error)
    if not os.path.isabs(value):
        raise ValueError(f"{field} must be an absolute path")
    real = os.path.realpath(value)
    if error := validate_utf8_text(real, field=field):
        raise ValueError(error)
    return real


def _validate_text(value: str, field: str) -> None:
    if error := validate_utf8_text(value, field=field):
        raise ValueError(error)
    if not value or value != value.strip():
        raise ValueError(f"{field} must be non-empty without surrounding whitespace")


def _task(row: sqlite3.Row) -> dict:
    task = dict(row)
    task["task_id"] = row["id"]
    for name in ("host_commands", "cancel_requested", "workspace_key_conservative"):
        if name in task:
            task[name] = bool(task[name])
    return task


def enqueue_subagent_task(
    prompt: str,
    cwd: str,
    timeout_seconds: int = 1800,
    *,
    mode: str | None = None,
    conv_id: str | None = None,
    target_conv_id: str | None = None,
    model: str | None = None,
    tool_approval_mode: str = "deny",
    host_commands: bool = True,
    request_id: str | None = None,
    workspace_key: str | None = None,
    workspace_key_conservative: bool = False,
    mount_dir: str | None = None,
    state_dir: StateDir = None,
) -> tuple[dict, bool]:
    """Return (task, deduplicated). Workspace resolution may follow enqueue."""
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or "\0" in prompt
        or len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES
    ):
        raise ValueError("prompt must be non-empty, NUL-free, and at most 256 KiB")
    cwd = _absolute(cwd, "cwd")
    if target_conv_id is not None and conv_id is not None and target_conv_id != conv_id:
        raise ValueError("Conflicting target conversation IDs")
    target = target_conv_id if target_conv_id is not None else conv_id
    for value, name in ((target, "conv_id"), (model, "model")):
        if value is not None:
            _validate_text(value, name)
    request_id = validate_request_id(request_id, allow_blank_as_none=False)
    if mode is None:
        mode = "followup" if target else "new"
    if mode not in ("new", "followup") or (mode == "followup") != bool(target):
        raise ValueError("Only followup tasks require a target conversation")
    if type(timeout_seconds) is not int or not 60 <= timeout_seconds <= 7200:
        raise ValueError("timeout_seconds must be an integer between 60 and 7200")
    if tool_approval_mode not in REQUEST_MODES:
        raise ValueError(f"Invalid tool_approval_mode: {tool_approval_mode!r}")
    if not isinstance(host_commands, bool):
        raise ValueError("host_commands must be a boolean")
    if workspace_key is not None:
        workspace_key = _absolute(workspace_key, "workspace_key")
    if mount_dir is not None:
        mount_dir = _absolute(mount_dir, "mount_dir")

    # Derived scheduling metadata can change between retries of the same request.
    fingerprint = None
    if request_id is not None:
        payload = [
            prompt,
            cwd,
            mode,
            target,
            model,
            timeout_seconds,
            tool_approval_mode,
            host_commands,
            None,  # Keep the v1/v2 fingerprint of requests without a queue deadline.
        ]
        fingerprint = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
    with _transaction(state_dir) as conn:
        if request_id is not None:
            row = conn.execute("SELECT * FROM subagent_tasks WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["request_fingerprint"] != fingerprint:
                    conflict = RequestIdConflictError(
                        f"request_id {request_id!r} already used for a different payload (task {row['id']})",
                        existing_task=_task(row),
                    )
                    conflict.existing_task_id = row["id"]  # Preserve the northbound exception API.
                    raise conflict
                return _task(row), True
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds")
        task_id = f"sub_{int(now.timestamp())}_{secrets.token_hex(4)}"
        task_dir = Path(cwd) / ".gemini-task" / task_id
        row = conn.execute(
            """INSERT INTO subagent_tasks (
                id, request_id, request_fingerprint, mode, cwd, workspace_key, workspace_key_conservative,
                mount_dir, target_conv_id, prompt, model, timeout_seconds, tool_approval_mode, host_commands,
                task_dir, result_path, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
            (
                task_id,
                request_id,
                fingerprint,
                mode,
                cwd,
                workspace_key,
                int(workspace_key_conservative),
                mount_dir,
                target,
                prompt,
                model,
                timeout_seconds,
                tool_approval_mode,
                host_commands,
                str(task_dir),
                str(task_dir / "result.md"),
                stamp,
                stamp,
            ),
        ).fetchone()
        return _task(row), False


def _has_tasks_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='subagent_tasks'").fetchone() is not None
    )


def get_subagent_task(task_id: str, state_dir: StateDir = None, *, readonly: bool = True) -> dict | None:
    if not readonly:
        if _regular_info(get_db_path(state_dir)) is None:
            return None
        with closing(connect_db(state_dir)) as conn:
            row = conn.execute("SELECT * FROM subagent_tasks WHERE id=?", (task_id,)).fetchone()
            return _task(row) if row else None
    try:
        with _readonly_query_conn(state_dir) as conn:
            if not _has_tasks_table(conn):
                return None
            row = conn.execute("SELECT * FROM subagent_tasks WHERE id=?", (task_id,)).fetchone()
            return _task(row) if row else None
    except FileNotFoundError:
        return None


def list_subagent_tasks(
    limit: int = 10,
    status: str | None = None,
    cwd: str | None = None,
    state_dir: StateDir = None,
    *,
    readonly: bool = True,
) -> list[dict]:
    filters = []
    params: list[Any] = []
    if status is not None:
        if status not in VALID_STATUSES:
            raise ValueError("Invalid subagent task status")
        filters.append("status=?")
        params.append(status)
    cwd = _absolute(cwd, "cwd") if cwd is not None else None
    darwin_filter = sys.platform == "darwin" and cwd is not None
    if cwd is not None and not darwin_filter:
        filters.append("cwd=?")
        params.append(cwd)
    where = "WHERE " + " AND ".join(filters) if filters else ""
    query = f"SELECT * FROM subagent_tasks {where} ORDER BY created_at DESC, rowid DESC"
    limit = max(0, int(limit))
    if not darwin_filter:
        query += " LIMIT ?"
        params.append(limit)

    def fetch(conn: sqlite3.Connection) -> list[dict]:
        rows = conn.execute(query, params)
        if darwin_filter:
            matches = (row for row in rows if same_workspace(row["cwd"], cwd))
            return [_task(row) for row in islice(matches, limit)]
        return [_task(row) for row in rows]

    if not readonly:
        if _regular_info(get_db_path(state_dir)) is None:
            return []
        with closing(connect_db(state_dir)) as conn:
            return fetch(conn)
    try:
        with _readonly_query_conn(state_dir) as conn:
            if not _has_tasks_table(conn):
                return []
            return fetch(conn)
    except FileNotFoundError:
        return []


def list_active_subagent_tasks(state_dir: StateDir = None) -> list[dict]:
    if _regular_info(get_db_path(state_dir)) is None:
        return []
    with closing(connect_db(state_dir)) as conn:
        rows = conn.execute(
            "SELECT * FROM subagent_tasks WHERE status IN ('dispatching','running') ORDER BY created_at, rowid"
        )
        return [_task(row) for row in rows]


def list_pending_subagent_cwds(
    state_dir: StateDir = None, only_unresolved: bool = False
) -> list[tuple[str, str, str | None]]:
    if _regular_info(get_db_path(state_dir)) is None:
        return []
    with closing(connect_db(state_dir)) as conn:
        rows = conn.execute(
            """SELECT id, cwd, workspace_key FROM subagent_tasks WHERE status='pending'
               AND (?=0 OR workspace_key IS NULL) ORDER BY created_at, rowid""",
            (only_unresolved,),
        )
        return [(row["id"], row["cwd"], row["workspace_key"]) for row in rows]


def update_subagent_workspace_keys(updates: dict[str, str | tuple[str, bool]], state_dir: StateDir = None) -> int:
    """Map task IDs to resolved keys or (key, conservative) probe results."""
    values = []
    now = utc_now_iso()
    for task_id, value in updates.items():
        key, conservative = (value, False) if isinstance(value, str) else value
        values.append((_absolute(key, "workspace_key"), bool(conservative), now, task_id))
    with _transaction(state_dir) as conn:
        return conn.executemany(
            """UPDATE subagent_tasks SET workspace_key=?, workspace_key_conservative=?, updated_at=?
               WHERE id=? AND status='pending'""",
            values,
        ).rowcount


def reset_pending_workspace_keys(state_dir: StateDir = None) -> int:
    with _transaction(state_dir) as conn:
        return conn.execute(
            """UPDATE subagent_tasks SET workspace_key=NULL, workspace_key_conservative=0, updated_at=?
               WHERE status='pending' AND (workspace_key IS NOT NULL OR workspace_key_conservative!=0)""",
            (utc_now_iso(),),
        ).rowcount


def reset_uninvoked_dispatching_tasks(state_dir: StateDir = None) -> int:
    """Only tasks without a send fence can safely return to the pending queue on restart."""
    with _transaction(state_dir) as conn:
        return conn.execute(
            """UPDATE subagent_tasks SET status='pending', conv_id=NULL, app_state=NULL, updated_at=?
               WHERE status='dispatching' AND ax_invoked_at IS NULL AND cancel_requested=0""",
            (utc_now_iso(),),
        ).rowcount


def requeue_dispatching_task(task_id: str, app_state: str, state_dir: StateDir = None) -> bool:
    """Keep the workspace claimed during backoff. Call only after a confirmed non-send."""
    with _transaction(state_dir) as conn:
        return (
            conn.execute(
                """UPDATE subagent_tasks SET ax_invoked_at=NULL, redispatch_count=redispatch_count+1,
                   app_state=?, updated_at=?
               WHERE id=? AND status='dispatching' AND cancel_requested=0""",
                (app_state, utc_now_iso(), task_id),
            ).rowcount
            == 1
        )


def claim_next_subagent_task(
    blocked_workspaces: Iterable[str] = (), conservative_blocked: Iterable[str] = (), state_dir: StateDir = None
) -> dict | None:
    """Claim the oldest resolved, runnable task under the same writer lock as the busy check."""
    busy = {os.path.realpath(key) for key in blocked_workspaces if key}
    conservative = {os.path.realpath(key) for key in conservative_blocked if key}
    with _transaction(state_dir) as conn:
        now = utc_now_iso()
        busy_convs = set()
        for row in conn.execute(
            """SELECT COALESCE(NULLIF(TRIM(workspace_key), ''), cwd) AS key, workspace_key_conservative, conv_id, target_conv_id
               FROM subagent_tasks WHERE status IN ('dispatching','running')"""
        ):
            key = os.path.realpath(row["key"])
            busy.add(key)
            if row["workspace_key_conservative"]:
                conservative.add(key)
            # Cover the interval between claiming a followup and acquiring its pool lease.
            busy_convs.add(row["conv_id"] or row["target_conv_id"])
        candidates = conn.execute(
            """SELECT id, workspace_key, workspace_key_conservative, target_conv_id FROM subagent_tasks t
               WHERE status='pending' AND cancel_requested=0 AND workspace_key IS NOT NULL AND workspace_key!=''
                 AND NOT (mode='followup' AND EXISTS (
                     SELECT 1 FROM conv_pool WHERE conv_id=t.target_conv_id AND status='busy'
                 ))
               ORDER BY created_at, rowid"""
        )
        for row in candidates:
            if row["target_conv_id"] and row["target_conv_id"] in busy_convs:
                continue
            key = os.path.realpath(row["workspace_key"])
            if key in busy or any(paths_overlap(key, other) for other in conservative):
                continue
            if any(
                paths_overlap(key, other) if row["workspace_key_conservative"] else same_workspace(key, other)
                for other in busy
            ):
                continue
            claimed = conn.execute(
                """UPDATE subagent_tasks
                   SET status='dispatching', conv_id=COALESCE(conv_id, target_conv_id), ax_invoked_at=NULL, updated_at=?
                   WHERE id=? AND status='pending' RETURNING *""",
                (now, row["id"]),
            ).fetchone()
            return _task(claimed)
    return None


def mark_subagent_ax_invoked(task_id: str, state_dir: StateDir = None) -> bool:
    """Commit the one-way fence before AX. Only the caller receiving True may invoke it."""
    with _transaction(state_dir) as conn:
        now = utc_now_iso()
        return (
            conn.execute(
                """UPDATE subagent_tasks
                   SET ax_invoked_at=?, conv_id=COALESCE(conv_id, target_conv_id), updated_at=?
                   WHERE id=? AND status='dispatching' AND ax_invoked_at IS NULL AND cancel_requested=0""",
                (now, now, task_id),
            ).rowcount
            == 1
        )


def clear_subagent_ax_invoked(task_id: str, state_dir: StateDir = None) -> bool:
    """Clear the send fence only after a confirmed pre-send failure."""
    with _transaction(state_dir) as conn:
        return (
            conn.execute(
                "UPDATE subagent_tasks SET ax_invoked_at=NULL, updated_at=? WHERE id=? AND status='dispatching'",
                (utc_now_iso(), task_id),
            ).rowcount
            == 1
        )


def mark_subagent_running(
    task_id: str,
    conv_id: str,
    *,
    dispatch_mode: str | None = None,
    mount_dir: str | None = None,
    task_dir: str | None = None,
    result_path: str | None = None,
    app_state: str | None = None,
    deadline_at: str | None = None,
    max_deadline_at: str | None = None,
    state_dir: StateDir = None,
) -> dict | None:
    _validate_text(conv_id, "conv_id")
    with _transaction(state_dir) as conn:
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds")
        row = conn.execute(
            """SELECT timeout_seconds FROM subagent_tasks
               WHERE id=? AND status='dispatching' AND ax_invoked_at IS NOT NULL""",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        if deadline_at is None:
            deadline_at = (now + timedelta(seconds=row["timeout_seconds"])).isoformat(timespec="milliseconds")
        row = conn.execute(
            """UPDATE subagent_tasks SET status='running', conv_id=?, dispatch_mode=?,
                   mount_dir=COALESCE(?,mount_dir), task_dir=COALESCE(?,task_dir), result_path=COALESCE(?,result_path),
                   app_state=?, started_at=?, deadline_at=?, max_deadline_at=?, last_progress_at=?, updated_at=?
               WHERE id=? RETURNING *""",
            (
                conv_id,
                dispatch_mode,
                mount_dir,
                task_dir,
                result_path,
                app_state,
                stamp,
                deadline_at,
                max_deadline_at,
                stamp,
                stamp,
                task_id,
            ),
        ).fetchone()
        return _task(row)


_PROGRESS_FIELDS = frozenset(
    {
        "app_state",
        "conv_id",
        "dispatch_mode",
        "mount_dir",
        "task_dir",
        "result_path",
        "deadline_at",
        "max_deadline_at",
        "last_progress_at",
        "app_checked_at",
        "needs_attention_since",
        "conv_not_found_since",
        "continue_count",
        "no_progress_continue_count",
        "redispatch_count",
        "extended_count",
        "auto_approvals_count",
    }
)


def update_subagent_progress(task_id: str, *, state_dir: StateDir = None, **fields: Any) -> dict | None:
    """Only write supplied fields. Explicit None clears e.g. needs_attention_since."""
    unknown = fields.keys() - _PROGRESS_FIELDS
    if unknown:
        raise ValueError(f"Invalid progress fields: {sorted(unknown)}")
    for key, value in fields.items():
        if key.endswith("_count") and (type(value) is not int or value < 0):
            raise ValueError(f"Invalid {key}")
    with _transaction(state_dir) as conn:
        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{name}=?" for name in fields)
        row = conn.execute(
            f"""UPDATE subagent_tasks SET {assignments}
                WHERE id=? AND status IN ('dispatching','running') RETURNING *""",
            (*fields.values(), task_id),
        ).fetchone()
        return _task(row) if row else None


def record_subagent_continue(task_id: str, state_dir: StateDir = None) -> dict | None:
    """Persist a confirmed or ambiguous continue-conv send atomically."""
    with _transaction(state_dir) as conn:
        row = conn.execute(
            """UPDATE subagent_tasks
               SET app_state='working',
                   continue_count=continue_count+1,
                   no_progress_continue_count=no_progress_continue_count+1,
                   updated_at=?
               WHERE id=? AND status='running' RETURNING *""",
            (utc_now_iso(), task_id),
        ).fetchone()
        return _task(row) if row else None


def complete_subagent_task(
    task_id: str,
    status: str,
    *,
    exit_code: int | None = None,
    error: str | None = None,
    app_state: str | None = None,
    result_path: str | None = None,
    mark_unhealthy: bool = False,
    state_dir: StateDir = None,
) -> dict | None:
    """Commit the first terminal outcome and release its lease together."""
    if status not in TERMINAL_STATUSES:
        raise ValueError("Expected a terminal task status")
    with _transaction(state_dir) as conn:
        now = utc_now_iso()
        row = conn.execute(
            """UPDATE subagent_tasks SET status=?, exit_code=?, error=?,
                   app_state=COALESCE(?,app_state), result_path=COALESCE(?,result_path), finished_at=?, updated_at=?
               WHERE id=? AND status IN ('pending','dispatching','running') RETURNING *""",
            (
                status,
                exit_code,
                error,
                app_state,
                result_path,
                now,
                now,
                task_id,
            ),
        ).fetchone()
        if row and row["conv_id"]:
            release = mark_pool_entry_unhealthy if mark_unhealthy else release_pool_entry
            release(row["conv_id"], task_id=task_id, conn=conn)
        return _task(row) if row else None


def reconcile_subagent_task_done(
    task_id: str,
    *,
    result_path: str | None = None,
    state_dir: StateDir = None,
) -> dict | None:
    """Promote an eligible non-cancelled terminal task to done after verifying a late stable DONE result."""
    if not isinstance(task_id, str) or not SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid subagent task_id")
    if _regular_info(get_db_path(state_dir)) is None:
        return None
    old_status: str | None = None
    updated: dict | None = None
    with _transaction(state_dir) as conn:
        prior = conn.execute(
            "SELECT status, exit_code, cancel_requested, ax_invoked_at FROM subagent_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not prior or not is_reconcilable_terminal_task(dict(prior)):
            return None
        old_status = prior["status"]
        now = utc_now_iso()
        row = conn.execute(
            """UPDATE subagent_tasks
                  SET status='done', exit_code=0, error=NULL, app_state='done',
                      result_path=COALESCE(?, result_path),
                      finished_at=COALESCE(finished_at, ?), updated_at=?
                WHERE id=? AND cancel_requested=0
                  AND (
                      status IN ('timed_out', 'interrupted')
                      OR (
                          status='failed'
                          AND COALESCE(exit_code, -1) != 15
                          AND (exit_code IN (16, 17) OR ax_invoked_at IS NOT NULL)
                      )
                  )
            RETURNING *""",
            (result_path, now, now, task_id),
        ).fetchone()
        if not row:
            return None
        if row["conv_id"]:
            release_pool_entry(row["conv_id"], task_id=task_id, conn=conn)
        updated = _task(row)
    try:
        append_task_log(
            task_id,
            "reconciled_done",
            f"Reconciled late DONE result from {old_status}",
            data={"reconciled_from": old_status},
            state_dir=state_dir,
        )
    except (OSError, ValueError):
        pass
    return updated


def maybe_reconcile_subagent_task(
    task: dict | None,
    *,
    state_dir: StateDir = None,
    settle_seconds: float = 0.3,
) -> tuple[dict | None, bool]:
    """Check and promote an eligible terminal task when a stable DONE result.md appeared after timeout/stop."""
    if not is_reconcilable_terminal_task(task):
        return task, False
    tid = task.get("id")
    cwd = task.get("cwd")
    if not isinstance(tid, str) or not isinstance(cwd, str) or not cwd:
        return task, False
    done, _, _ = check_result_done_stable(Path(cwd), tid, settle_seconds=settle_seconds)
    if not done:
        return task, False
    result_path = str(Path(cwd) / ".gemini-task" / tid / "result.md")
    updated = reconcile_subagent_task_done(tid, result_path=result_path, state_dir=state_dir)
    if updated is None:
        return task, False
    return updated, True


def request_cancel_subagent_task(task_id: str, state_dir: StateDir = None) -> dict:
    if _regular_info(get_db_path(state_dir)) is None:
        return {"task_id": task_id, "cancelled": False, "status": None, "message": "Task not found."}
    with _transaction(state_dir) as conn:
        row = conn.execute("SELECT status FROM subagent_tasks WHERE id=?", (task_id,)).fetchone()
        status = row["status"] if row else None
        now = utc_now_iso()
        if status == "pending":
            conn.execute(
                """UPDATE subagent_tasks SET status='cancelled', cancel_requested=1,
                       finished_at=?, updated_at=? WHERE id=?""",
                (now, now, task_id),
            )
            return {
                "task_id": task_id,
                "cancelled": True,
                "status": "cancelled",
                "message": "Cancelled before dispatch.",
            }
        if status in ("dispatching", "running"):
            conn.execute("UPDATE subagent_tasks SET cancel_requested=1, updated_at=? WHERE id=?", (now, task_id))
            return {"task_id": task_id, "cancelled": True, "status": "cancelling", "message": "Cancellation requested."}
        message = "Task already finished." if row else "Task not found."
        return {"task_id": task_id, "cancelled": False, "status": status, "message": message}


def list_protected_conv_ids(state_dir: StateDir = None) -> set[str]:
    """Return all conversation IDs currently owned or targeted by pending/active tasks."""
    if _regular_info(get_db_path(state_dir)) is None:
        return set()
    with closing(connect_db(state_dir)) as conn:
        return _protected_conv_ids_conn(conn)


def get_pool_entry(conv_id: str, state_dir: StateDir = None) -> dict | None:
    if _regular_info(get_db_path(state_dir)) is None:
        return None
    with closing(connect_db(state_dir)) as conn:
        row = conn.execute("SELECT * FROM conv_pool WHERE conv_id=?", (conv_id,)).fetchone()
        return dict(row) if row else None


def list_pool_entries(mount_dir: str | None = None, state_dir: StateDir = None) -> list[dict]:
    mount_dir = _absolute(mount_dir, "mount_dir") if mount_dir is not None else None
    darwin_filter = sys.platform == "darwin" and mount_dir is not None
    params = () if mount_dir is None or darwin_filter else (mount_dir,)
    where = "WHERE mount_dir=?" if params else ""
    if _regular_info(get_db_path(state_dir)) is None:
        return []
    with closing(connect_db(state_dir)) as conn:
        return [
            dict(row)
            for row in conn.execute(f"SELECT * FROM conv_pool {where} ORDER BY updated_at DESC, rowid DESC", params)
            if not darwin_filter or same_workspace(row["mount_dir"], mount_dir)
        ]


def record_fresh_dispatch(task_id: str, conv_id: str, mount_dir: str, state_dir: StateDir = None) -> bool:
    """Bind the returned ID and acquire its lease atomically. Retain the ID even on conflict."""
    _validate_text(conv_id, "conv_id")
    mount_dir = _absolute(mount_dir, "mount_dir")
    with _transaction(state_dir) as conn:
        now = utc_now_iso()
        updated = conn.execute(
            """UPDATE subagent_tasks SET conv_id=?, dispatch_mode='fresh', updated_at=?
               WHERE id=? AND mode='new' AND status='dispatching' AND ax_invoked_at IS NOT NULL""",
            (conv_id, now, task_id),
        )
        if not updated.rowcount:
            return False
        lease = conn.execute(
            """INSERT INTO conv_pool (conv_id,mount_dir,status,task_id,updated_at) VALUES (?,?,'busy',?,?)
               ON CONFLICT(conv_id) DO NOTHING""",
            (conv_id, mount_dir, task_id, now),
        )
        return lease.rowcount == 1


def lease_pool_entry(conv_id: str, task_id: str, mount_dir: str, state_dir: StateDir = None) -> bool:
    """Acquire an explicit followup or recovered conversation without stealing a live lease."""
    _validate_text(conv_id, "conv_id")
    mount_dir = _absolute(mount_dir, "mount_dir")
    with _transaction(state_dir) as conn:
        existing = conn.execute("SELECT mount_dir, status FROM conv_pool WHERE conv_id=?", (conv_id,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO conv_pool (conv_id,mount_dir,status,task_id,updated_at) VALUES (?,?,'busy',?,?)",
                (conv_id, mount_dir, task_id, utc_now_iso()),
            )
            return True
        if existing["status"] != "idle" or not same_workspace(existing["mount_dir"], mount_dir):
            return False
        conn.execute(
            "UPDATE conv_pool SET status='busy', task_id=?, updated_at=? WHERE conv_id=?",
            (task_id, utc_now_iso(), conv_id),
        )
        return True


def restore_pool_entry(
    conv_id: str,
    task_id: str,
    previous_entry: dict | None,
    state_dir: StateDir = None,
    *,
    clear_ax_invoked: bool = False,
) -> bool:
    """Undo a followup lease only when AX definitely did not send."""
    with _transaction(state_dir) as conn:
        if previous_entry is None:
            restored = (
                conn.execute(
                    "DELETE FROM conv_pool WHERE conv_id=? AND status='busy' AND task_id=?", (conv_id, task_id)
                ).rowcount
                == 1
            )
        else:
            restored = (
                conn.execute(
                    """UPDATE conv_pool SET status='idle', task_id=NULL, updated_at=?
                   WHERE conv_id=? AND status='busy' AND task_id=?""",
                    (previous_entry["updated_at"], conv_id, task_id),
                ).rowcount
                == 1
            )
        if restored and clear_ax_invoked:
            conn.execute(
                "UPDATE subagent_tasks SET ax_invoked_at=NULL, updated_at=? WHERE id=? AND status='dispatching'",
                (utc_now_iso(), task_id),
            )
        return restored


def release_pool_entry(
    conv_id: str, *, task_id: str, state_dir: StateDir = None, conn: sqlite3.Connection | None = None
) -> bool:
    with nullcontext(conn) if conn is not None else _transaction(state_dir) as conn:
        return (
            conn.execute(
                """UPDATE conv_pool SET status='idle', task_id=NULL, updated_at=?
               WHERE conv_id=? AND status='busy' AND task_id=?""",
                (utc_now_iso(), conv_id, task_id),
            ).rowcount
            == 1
        )


def mark_pool_entry_unhealthy(
    conv_id: str, *, task_id: str, state_dir: StateDir = None, conn: sqlite3.Connection | None = None
) -> bool:
    with nullcontext(conn) if conn is not None else _transaction(state_dir) as conn:
        return (
            conn.execute(
                """UPDATE conv_pool SET status='unhealthy', task_id=NULL, updated_at=?
               WHERE conv_id=? AND status='busy' AND task_id=?""",
                (utc_now_iso(), conv_id, task_id),
            ).rowcount
            == 1
        )


def reconcile_pool_leases(active_task_ids: Iterable[str], state_dir: StateDir = None) -> int:
    active = set(active_task_ids)
    with _transaction(state_dir) as conn:
        busy = conn.execute("SELECT conv_id, status, task_id FROM conv_pool WHERE status IN ('busy', 'reserved')").fetchall()
        now = utc_now_iso()
        return conn.executemany(
            "UPDATE conv_pool SET status='idle', task_id=NULL, updated_at=? WHERE conv_id=?",
            [(now, row["conv_id"]) for row in busy if row["status"] == "reserved" or row["task_id"] not in active],
        ).rowcount


def prune_stale_pool_entries(state_dir: StateDir = None, *, max_age_seconds: int = 14 * 86400) -> int:
    """Retain live leases and queued followup targets regardless of age."""
    if _regular_info(get_db_path(state_dir)) is None:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(0, max_age_seconds))
    with _transaction(state_dir) as conn:
        return conn.execute(
            """DELETE FROM conv_pool WHERE status IN ('idle','unhealthy')
               AND julianday(updated_at) < julianday(?)
               AND NOT EXISTS (
                   SELECT 1 FROM subagent_tasks
                   WHERE status IN ('pending','dispatching','running')
                     AND conv_pool.conv_id IN (subagent_tasks.target_conv_id, subagent_tasks.conv_id)
               )""",
            (cutoff.isoformat(),),
        ).rowcount


def record_approval_audit(
    task_id: str,
    conv_id: str | None,
    raw_title: str,
    canonical_tool: str,
    policy: str,
    decision: str,
    reason: str,
    state_dir: StateDir = None,
    *,
    charge_cap: bool = False,
) -> int:
    if decision not in ("allow", "deny"):
        raise ValueError("Invalid approval decision")
    with _transaction(state_dir) as conn:
        now = utc_now_iso()
        audit = conn.execute(
            """INSERT INTO approval_audit (task_id,conv_id,raw_title,canonical_tool,policy,decision,reason,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (task_id, conv_id, raw_title, canonical_tool, policy, decision, reason, now),
        )
        if decision == "allow":
            # A click and its charge against the cap must survive a restart together.
            conn.execute(
                """UPDATE subagent_tasks SET auto_approvals_count=auto_approvals_count+1,
                       app_state='working', last_progress_at=?, app_checked_at=?, updated_at=?,
                       no_progress_continue_count=0, conv_not_found_since=NULL, needs_attention_since=NULL
                   WHERE id=? AND status='running'""",
                (now, now, now, task_id),
            )
        elif charge_cap:
            # Charge the cap atomically for an unvalidated click without rewarding progress.
            conn.execute(
                "UPDATE subagent_tasks SET auto_approvals_count=auto_approvals_count+1, updated_at=? WHERE id=? AND status='running'",
                (now, task_id),
            )
        return audit.lastrowid


def list_approval_audit(task_id: str | None = None, limit: int = 50, state_dir: StateDir = None) -> list[dict]:
    where = "" if task_id is None else "WHERE task_id=?"
    params = () if task_id is None else (task_id,)
    if _regular_info(get_db_path(state_dir)) is None:
        return []
    with closing(connect_db(state_dir)) as conn:
        return [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM approval_audit {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                (*params, max(0, int(limit))),
            )
        ]


def _unlink_task_logs(task_ids: Iterable[str], state_dir: StateDir, *, dry_run: bool = False) -> int:
    deleted = 0
    try:
        logs_dir = get_logs_dir(state_dir)
        with _directory_fd(logs_dir) as directory:
            if os.fstat(directory).st_uid != os.geteuid():
                return 0
            for tid in task_ids:
                if not isinstance(tid, str) or not SUBAGENT_TASK_ID_RE.fullmatch(tid):
                    continue
                name = f"{tid}.log"
                try:
                    _check_regular(os.lstat(name, dir_fd=directory), logs_dir / name)
                    if not dry_run:
                        os.unlink(name, dir_fd=directory)
                    deleted += 1
                except OSError:
                    continue  # One unsafe log must not prevent cleanup of the others.
    except OSError:
        pass
    return deleted


def prune_subagent_tasks(
    keep_days: int = 14,
    keep_min: int = 50,
    state_dir: StateDir = None,
    *,
    dry_run: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Count or remove old terminal tasks, their audits and logs. Callers own supplied connections."""
    if conn is None and _regular_info(get_db_path(state_dir)) is None:
        return {"deleted_tasks": 0, "deleted_audits": 0, "deleted_logs": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(keep_days)))
    keep_limit = max(0, int(keep_min))
    placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
    eligible = f"""status IN ({placeholders}) AND julianday(updated_at) < julianday(?)
                   AND id NOT IN (SELECT id FROM subagent_tasks ORDER BY created_at DESC, rowid DESC LIMIT ?)"""
    params = (*TERMINAL_STATUSES, cutoff.isoformat(), keep_limit)
    if conn is not None:
        context = nullcontext(conn)
    elif dry_run:
        try:
            context = closing(connect_db_readonly(state_dir))
        except FileNotFoundError:
            return {"deleted_tasks": 0, "deleted_audits": 0, "deleted_logs": 0}
    else:
        context = _transaction(state_dir)

    with context as conn:
        if dry_run:
            rows = conn.execute(
                f"""SELECT id, (SELECT COUNT(*) FROM approval_audit WHERE task_id = t.id)
                    FROM subagent_tasks AS t WHERE {eligible}""",
                params,
            ).fetchall()
            return {
                "deleted_tasks": len(rows),
                "deleted_audits": sum(row[1] for row in rows),
                "deleted_logs": _unlink_task_logs((row[0] for row in rows), state_dir, dry_run=True),
            }
        db_file = conn.execute("PRAGMA database_list").fetchone()[2]
        removed = conn.execute(f"DELETE FROM subagent_tasks WHERE {eligible} RETURNING id", params).fetchall()
        count = conn.executemany("DELETE FROM approval_audit WHERE task_id=?", removed).rowcount
    removed_ids = [row[0] for row in removed]
    deleted_logs = _unlink_task_logs(removed_ids, state_dir) if db_file and removed_ids else 0
    return {"deleted_tasks": len(removed), "deleted_audits": count, "deleted_logs": deleted_logs}
