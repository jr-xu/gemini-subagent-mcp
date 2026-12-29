"""SQLite WAL state layer, private permissions, idempotent queueing, and workspace mutex for gemini-bus."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Literal

from gemini_subagent import mcp_common
from gemini_subagent.host.env import paths_overlap, same_workspace, workspace_mutex_key
from gemini_subagent.mcp_common import (
    REQUEST_ID_MAX_LEN as REQUEST_ID_MAX_LEN,
    RequestIdConflictError,
    SnapshotConnection,
    connect_sqlite_readonly,
    dumps_utf8,
    enable_sqlite_wal,
    ensure_private_dir,
    has_control_chars,
    is_db_busy_error as is_db_busy_error,
    parse_iso_utc,
    read_private_json,
    utc_now_iso,
    validate_request_id,
    write_private_json,
)

# The CLI's read-only doctor still passes this factory to sqlite3.connect.
_SnapshotConnection = SnapshotConnection

CURRENT_SCHEMA_VERSION = 3
_TASK_COLUMNS = {
    "id": "TEXT PRIMARY KEY",
    "kind": "TEXT NOT NULL DEFAULT 'shell'",
    "prompt": "TEXT NOT NULL",
    "cwd": "TEXT NOT NULL",
    "timeout_seconds": "INTEGER",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "exit_code": "INTEGER",
    "summary": "TEXT",
    "log_path": "TEXT NOT NULL",
    "started_at": "TEXT",
    "pid": "INTEGER",
    "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
    "workspace_key": "TEXT",
    "request_id": "TEXT",
    "request_fingerprint": "TEXT",
    "queue_expires_at": "TEXT",
    "output_lines": "INTEGER",
    "log_bytes": "INTEGER",
    "log_capped": "INTEGER NOT NULL DEFAULT 0",
    "readable_lines": "INTEGER",
    "truncated": "INTEGER NOT NULL DEFAULT 0",
    "evidence_json": "TEXT",
    "created_at": "TEXT NOT NULL",
    "updated_at": "TEXT NOT NULL",
}
_TASK_FIELDS = ", ".join(_TASK_COLUMNS)
_REQUIRED_TABLES: tuple[str, ...] = ("tasks", "workspace_quarantine")
_REQUIRED_INDEXES: tuple[str, ...] = (
    "idx_tasks_status_created",
    "idx_tasks_request_id",
    "idx_tasks_cwd_created",
)
CompleteTaskResult = Literal["committed", "already_committed", "conflict", "not_found"]

VALID_STATUSES = ("pending", "running", "done", "failed", "cancelled", "timed_out", "interrupted")
TERMINAL_STATUSES = ("done", "failed", "cancelled", "timed_out", "interrupted")
TASK_ID_RE = re.compile(r"^task_[0-9]+_[0-9a-f]{8}$")
MAX_COMMAND_BYTES = 128 * 1024
MAX_TIMEOUT_SECONDS = 3600
MAX_VALID_PID = 2_147_483_647

_INIT_LOCK = threading.Lock()
_DB_FILES_LOCK = threading.Lock()
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_INITIALIZED_DB_PATHS: dict[Path, tuple[int, int, int, int]] = {}
_DB_BUSY_TIMEOUT_MS: ContextVar[int | None] = ContextVar("host_db_busy_timeout_ms", default=None)

DEFAULT_BUS_DIR = Path("~/.local/state/gemini-bus")


@contextmanager
def db_busy_timeout(timeout_ms: int) -> Iterator[None]:
    """Temporarily override SQLite busy_timeout for DB calls in this context."""
    token = _DB_BUSY_TIMEOUT_MS.set(max(50, int(timeout_ms)))
    try:
        yield
    finally:
        _DB_BUSY_TIMEOUT_MS.reset(token)


def canonicalize_cwd(cwd: str) -> str:
    """Normalize a working directory path so equivalent paths match reliably across OSes."""
    if not isinstance(cwd, str):
        raise ValueError("cwd must be a string")
    cleaned = cwd.strip()
    if not cleaned:
        raise ValueError("cwd must be a non-empty path")
    if "\x00" in cleaned:
        raise ValueError("cwd must not contain NUL bytes")
    expanded = os.path.expanduser(cleaned)
    return os.path.realpath(expanded)


def _checked_workspace_key(workspace_key: str, *, require_absolute: bool = False) -> str:
    if not isinstance(workspace_key, str) or not workspace_key.strip():
        raise ValueError("workspace_key must be a non-empty string")
    if has_control_chars(workspace_key):
        raise ValueError("workspace_key must not contain control characters")
    if require_absolute and not os.path.isabs(os.path.expanduser(workspace_key.strip())):
        raise ValueError(f"workspace_key must be an absolute path, got: {workspace_key!r}")
    try:
        workspace_key.encode("utf-8")
        canonical = canonicalize_cwd(workspace_key)
        canonical.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("workspace_key must be valid UTF-8 (no lone surrogates)") from exc
    if has_control_chars(canonical):
        raise ValueError("workspace_key must not contain control characters")
    return canonical


def _try_workspace_key(value: Any) -> str | None:
    try:
        return _checked_workspace_key(value)
    except (OSError, ValueError):
        return None


def validate_task_id(task_id: Any) -> bool:
    """Validate that task_id strictly matches task_<unix>_<8 hex chars>."""
    return isinstance(task_id, str) and bool(TASK_ID_RE.fullmatch(task_id))


def _normalize_bus_dir(raw: str) -> Path:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("bus_dir must be a non-empty path")
    expanded = os.path.abspath(os.path.expanduser(cleaned))
    parent, name = os.path.split(expanded)
    if name:
        return Path(os.path.realpath(parent)) / name
    return Path(os.path.realpath(expanded))


def get_bus_dir(bus_dir: str | Path | None = None) -> Path:
    """Resolve the gemini-bus data directory from argument or GEMINI_BUS_DIR env var."""
    if bus_dir is not None:
        return _normalize_bus_dir(str(bus_dir))
    env_dir = os.environ.get("GEMINI_BUS_DIR")
    if env_dir and env_dir.strip():
        return _normalize_bus_dir(env_dir)
    return DEFAULT_BUS_DIR.expanduser()


def get_db_path(bus_dir: str | Path | None = None) -> Path:
    """Return the path to bus.db."""
    return get_bus_dir(bus_dir) / "bus.db"


def get_logs_dir(bus_dir: str | Path | None = None) -> Path:
    """Return the path to the logs directory."""
    return get_bus_dir(bus_dir) / "logs"


def get_host_state_path(bus_dir: str | Path | None = None) -> Path:
    """Return the path to the Worker-maintained host_state.json file."""
    return get_bus_dir(bus_dir) / "host_state.json"


def get_worker_lock_path(bus_dir: str | Path | None = None) -> Path:
    """Return the path to the single-instance worker.lock file."""
    return get_bus_dir(bus_dir) / "worker.lock"


def get_env_refresh_marker_path(bus_dir: str | Path | None = None) -> Path:
    """Return the path to the refresh_env.request marker file."""
    return get_bus_dir(bus_dir) / "refresh_env.request"


def derive_log_path(task_id: str, bus_dir: str | Path | None = None) -> Path:
    """Derive a task log path strictly from get_logs_dir() and a validated task_id."""
    if not validate_task_id(task_id):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    return get_logs_dir(bus_dir) / f"{task_id}.log"


def write_host_state(payload: dict[str, Any], bus_dir: str | Path | None = None) -> Path:
    """Atomically write Worker runtime metadata to host_state.json with 0600 permissions."""
    return write_private_json(get_host_state_path(bus_dir), payload, indent=2)


def read_host_state(bus_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Read cached Worker host_state.json, or return None if unavailable."""
    return read_private_json(get_host_state_path(bus_dir))


def request_env_refresh(bus_dir: str | Path | None = None) -> Path:
    """Create the refresh_env.request marker file so the running Worker reloads L2 env."""
    return write_private_json(get_env_refresh_marker_path(bus_dir), {"requested_at": utc_now_iso()})


def _db_identity(db_path: Path) -> tuple[int, int, int, int]:
    base = db_path.parent
    if not stat.S_ISDIR(os.lstat(base).st_mode):
        raise OSError(f"Refusing unsafe bus directory: {base}")
    logs = os.lstat(base / "logs")
    if not stat.S_ISDIR(logs.st_mode):
        raise OSError(f"Refusing unsafe logs directory: {base / 'logs'}")
    info = os.lstat(db_path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise OSError(f"Refusing unsafe SQLite DB: {db_path}")
    return info.st_dev, info.st_ino, logs.st_dev, logs.st_ino


def _is_initialized(db_path: Path) -> bool:
    cached = _INITIALIZED_DB_PATHS.get(db_path)
    if cached is None:
        return False
    try:
        return cached == _db_identity(db_path)
    except FileNotFoundError:
        return False


def _prepare_db_files(db_path: Path) -> None:
    ensure_private_dir(db_path.parent)
    ensure_private_dir(db_path.parent / "logs")
    with _DB_FILES_LOCK:
        if not os.path.lexists(db_path):
            try:
                fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass  # A concurrent process created it. Validate below without reopening.
            else:
                os.close(fd)
    mcp_common.ensure_sqlite_files_private(db_path, lock=_DB_FILES_LOCK, sidecars=_SQLITE_SIDECARS)


def connect_db(bus_dir: str | Path | None = None) -> sqlite3.Connection:
    """Open a lightweight SQLite connection with per-connection pragmas."""
    db_path = get_db_path(bus_dir)
    if _is_initialized(db_path):
        mcp_common.ensure_sqlite_files_private(db_path, lock=_DB_FILES_LOCK, sidecars=_SQLITE_SIDECARS)
    else:
        _prepare_db_files(db_path)
    return _open_db(db_path)


def _open_db(db_path: Path, *, exist_only: bool = False) -> sqlite3.Connection:
    busy_ms = _current_busy_timeout_ms()
    target = f"{db_path.as_uri()}?mode=rw" if exist_only else str(db_path)
    conn = sqlite3.connect(
        target,
        timeout=busy_ms / 1000.0,
        isolation_level=None,
        check_same_thread=False,
        uri=exist_only,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={busy_ms};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn
    except BaseException:
        conn.close()
        raise


def _current_readonly_busy_timeout_ms(default_ms: int = 5000) -> int:
    busy_ms = _DB_BUSY_TIMEOUT_MS.get()
    return default_ms if busy_ms is None else max(50, int(busy_ms))


def _readonly_snapshot(db_path: Path, busy_timeout_ms: int | None = None) -> SnapshotConnection:
    return connect_sqlite_readonly(
        db_path,
        busy_timeout_ms=_current_readonly_busy_timeout_ms() if busy_timeout_ms is None else max(0, int(busy_timeout_ms)),
        verify_dirs=(db_path.parent / "logs",),
    )


def connect_db_readonly(bus_dir: str | Path | None = None) -> SnapshotConnection:
    """Inspect an existing bus.db without opening the live DB in SQLite."""
    return _readonly_snapshot(get_db_path(bus_dir))


def _clone_snapshot(path: Path, dest: Path) -> bool:
    """Clone a stable DB/WAL pair on APFS without opening the live SQLite files."""
    clone = mcp_common._darwin_clonefileat()
    if clone is None:
        return False
    with mcp_common._directory_fd(path.parent) as parent, ExitStack() as cleanup:
        if os.fstat(parent).st_uid != os.geteuid():
            raise OSError(f"Refusing unsafe bus directory: {path.parent}")
        try:
            logs_info = os.lstat("logs", dir_fd=parent)
        except FileNotFoundError:
            logs_info = None
        if logs_info is not None and stat.S_ISLNK(logs_info.st_mode):
            raise OSError("Refusing symlinked logs directory")

        def signatures() -> dict[str, tuple[int, ...]]:
            result = {}
            for suffix in ("", *_SQLITE_SIDECARS):
                name = path.name + suffix
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    if not suffix:
                        raise
                    continue
                if suffix and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
                    # A closing writer can unlink its WAL/SHM during the directory lookup.
                    raise BlockingIOError(f"SQLite sidecar disappeared: {name}")
                result[suffix] = mcp_common._sqlite_signature(info, path.with_name(name))
            return result

        before = signatures()
        if "-journal" in before and before["-journal"][2]:
            raise BlockingIOError("active rollback journal")
        try:
            cloned = mcp_common._try_clone_pair(
                clone, path, path.with_name(path.name + "-wal"), dest, dest.with_name(dest.name + "-wal"),
                parent, before[""], before.get("-wal"), cleanup,
            )
        except OSError as exc:
            if before != signatures():
                raise BlockingIOError("SQLite sidecars changed during snapshot") from exc
            raise
        if cloned is False or before != signatures():
            raise BlockingIOError("SQLite files changed during snapshot")
        if cloned is None:
            return False
        cleanup.pop_all()
        return True


@contextmanager
def _query_snapshot(path: Path, busy_timeout_ms: int | None = None) -> Iterator[sqlite3.Connection]:
    """Read only the pages needed by a short query. Never let SQLite edit the source WAL index."""
    timeout = _current_readonly_busy_timeout_ms() if busy_timeout_ms is None else max(0, busy_timeout_ms)
    if sys.platform == "darwin":
        deadline = time.monotonic() + timeout / 1000
        while True:
            with tempfile.TemporaryDirectory(prefix="host-query-") as tmp:
                snapshot = Path(tmp) / path.name
                try:
                    if not _clone_snapshot(path, snapshot):
                        break
                except BlockingIOError as exc:
                    # A concurrent commit/checkpoint needs a new pair, never a raw open/close
                    # of the live DB that would drop another thread's SQLite locks.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise sqlite3.OperationalError(f"database is busy: {exc}") from exc
                    time.sleep(min(0.005, remaining))
                    continue
                with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as conn:
                    conn.row_factory = sqlite3.Row
                    conn.execute(f"PRAGMA busy_timeout = {int(timeout)}")
                    conn.execute("PRAGMA query_only = ON")
                    yield conn
                return
    # Other filesystems may not support copy-on-write clones.
    with closing(_readonly_snapshot(path, timeout)) as conn:
        yield conn


def inspect_db_readonly(
    bus_dir: str | Path | None = None,
    *,
    connect_fn: Callable[[str | Path | None], sqlite3.Connection] | None = None,
) -> dict[str, Any]:
    """Inspect bus.db schema readiness, legacy task counts, and quarantined workspaces read-only."""
    db_path = get_db_path(bus_dir)
    conn = connect_db_readonly(bus_dir) if connect_fn is None else connect_fn(bus_dir)
    try:
        tables, _indexes = _inspect_schema_objects(conn)
        if "tasks" not in tables:
            raise sqlite3.OperationalError("SQLite DB schema is not initialized (missing 'tasks' table)")

        schema_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        schema_ready = _is_schema_ready_readonly(conn)
        task_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks);").fetchall()}

        legacy_filter = "WHERE COALESCE(kind, '') != 'shell'" if "kind" in task_cols else ""
        counts = conn.execute(
            f"SELECT COUNT(*), COUNT(CASE WHEN status = 'pending' THEN 1 END) FROM tasks {legacy_filter}"
        ).fetchone()
        legacy = {"total": counts[0], "pending": counts[1]}

        quarantined = _quarantine_rows(conn) if "workspace_quarantine" in tables else []

        return {
            "db_path": db_path,
            "schema_version": schema_version,
            "schema_ready": schema_ready,
            "legacy": legacy,
            "quarantined": quarantined,
        }
    finally:
        conn.close()


@contextmanager
def _db_conn(
    bus_dir: str | Path | None = None, *, conn: sqlite3.Connection | None = None,
) -> Iterator[sqlite3.Connection]:
    if conn is not None:
        yield conn
        return
    if not _is_initialized(get_db_path(bus_dir)):
        init_db(bus_dir)
    with closing(connect_db(bus_dir)) as active:
        yield active


@contextmanager
def _transaction(
    bus_dir: str | Path | None = None, *, conn: sqlite3.Connection | None = None,
) -> Iterator[sqlite3.Connection]:
    """Commit or roll back one immediate transaction, leaving borrowed connections open."""
    with _db_conn(bus_dir, conn=conn) as active, active:
        active.execute("BEGIN IMMEDIATE;")
        _checked_schema_version(active)
        yield active


def _current_busy_timeout_ms() -> int:
    busy_ms = _DB_BUSY_TIMEOUT_MS.get()
    return 10000 if busy_ms is None else max(50, int(busy_ms))


def _inspect_schema_objects(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """Return (table_names, index_names) from sqlite_master using a pure read query."""
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index');"
    ).fetchall()
    tables = {r[1] for r in rows if r[0] == "table"}
    indexes = {r[1] for r in rows if r[0] == "index"}
    return tables, indexes


def _is_schema_ready_readonly(conn: sqlite3.Connection) -> bool:
    """Verify WAL mode, user_version, tables, indexes, and active columns without taking a write lock."""
    journal_row = conn.execute("PRAGMA journal_mode;").fetchone()
    mode = getattr(conn, "source_journal_mode", journal_row[0] if journal_row else "")
    if str(mode).lower() != "wal":
        return False
    uv_row = conn.execute("PRAGMA user_version;").fetchone()
    if uv_row is None or int(uv_row[0]) not in (2, CURRENT_SCHEMA_VERSION):
        return False
    tables, indexes = _inspect_schema_objects(conn)
    if not all(t in tables for t in _REQUIRED_TABLES):
        return False
    if not all(idx in indexes for idx in _REQUIRED_INDEXES):
        return False
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks);").fetchall()}
    return _TASK_COLUMNS.keys() <= cols


@contextmanager
def _existing_db_transaction(
    bus_dir: str | Path | None,
    *,
    required_table: str,
    required_columns: Iterable[str],
) -> Iterator[sqlite3.Connection | None]:
    """Open an existing bus.db in BEGIN IMMEDIATE without creating or migrating schema v2 -> v3."""
    if required_table not in _REQUIRED_TABLES:
        raise ValueError(f"Unsupported required table: {required_table!r}")
    db_path = get_db_path(bus_dir)
    if db_path.parent.is_symlink():
        raise OSError(f"Refusing unsafe bus directory: {db_path.parent}")
    if not os.path.lexists(db_path):
        yield None
        return
    with mcp_common._directory_fd(db_path.parent) as parent_fd:
        dir_info = os.fstat(parent_fd)
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.geteuid():
            raise OSError(f"Refusing unsafe bus directory: {db_path.parent}")
        try:
            info = os.lstat(db_path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            yield None
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise OSError(f"Refusing unsafe SQLite DB: {db_path}")
    mcp_common.ensure_sqlite_files_private(db_path, lock=_DB_FILES_LOCK, sidecars=_SQLITE_SIDECARS)
    try:
        raw_conn = _open_db(db_path, exist_only=True)
    except sqlite3.OperationalError:
        if not os.path.lexists(db_path):
            yield None
            return
        raise
    with closing(raw_conn) as conn, conn:
        conn.execute("BEGIN IMMEDIATE;")
        version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if version not in (2, CURRENT_SCHEMA_VERSION):
            raise sqlite3.DatabaseError(f"Unsupported host schema version {version}")
        if not _is_schema_ready_readonly(conn):
            raise sqlite3.OperationalError("SQLite DB schema is not ready for host operations")
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({required_table});").fetchall()}
        missing = set(required_columns) - cols
        if missing:
            raise sqlite3.OperationalError(
                f"SQLite DB table {required_table!r} is missing required columns: {sorted(missing)}"
            )
        yield conn


_TASK_V3_NOT_NULL_DEFAULTS: dict[str, str] = {
    "kind": "'legacy'",
    "prompt": "''",
    "cwd": "''",
    "status": "'failed'",
    "log_path": "''",
    "cancel_requested": "0",
    "log_capped": "0",
    "truncated": "0",
    "created_at": "''",
    "updated_at": "''",
}


def _collect_custom_task_indexes(conn: sqlite3.Connection) -> list[str]:
    """Collect non-required legacy task indexes whose columns all survive in schema v3."""
    required = set(_REQUIRED_INDEXES)
    preserved: list[str] = []
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'tasks' AND sql IS NOT NULL"
    ).fetchall()
    for row in rows:
        name = row["name"]
        if name in required:
            continue
        quoted = name.replace('"', '""')
        info_rows = conn.execute(f'PRAGMA index_info("{quoted}")').fetchall()
        if any(info["name"] is not None and info["name"] not in _TASK_COLUMNS for info in info_rows):
            continue
        preserved.append(row["sql"])
    return preserved


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Upgrade inside an immediate transaction. Recheck the version after acquiring the lock."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > CURRENT_SCHEMA_VERSION:
        raise sqlite3.DatabaseError(f"Unsupported host schema version {version}")
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
    if existing and version < 2:
        # Commands with no recorded kind must never acquire the new shell default.
        if "kind" not in existing:
            conn.execute("ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'legacy'")
            existing.add("kind")
        if "queue_expires_at" not in existing:
            conn.execute("ALTER TABLE tasks ADD COLUMN queue_expires_at TEXT")
            existing.add("queue_expires_at")
        conn.execute(
            """
            UPDATE tasks SET status = 'cancelled', exit_code = -15,
                summary = 'Cancelled legacy pending shell task during upgrade. Re-submit manually if needed.',
                updated_at = ?
            WHERE status = 'pending' AND kind = 'shell' AND queue_expires_at IS NULL
            """,
            (utc_now_iso(),),
        )

    definitions = ", ".join(f"{name} {spec}" for name, spec in _TASK_COLUMNS.items())
    custom_indexes: list[str] = []
    if not existing:
        conn.execute(f"CREATE TABLE tasks ({definitions})")
    elif version < 3:
        custom_indexes = _collect_custom_task_indexes(conn)
        conn.execute(f"CREATE TABLE tasks_v3 ({definitions})")
        # Preserve rowid as well as the task id: rowid breaks ties in queue order.
        preserved_cols = [name for name in _TASK_COLUMNS if name in existing]
        target_cols = ", ".join(["rowid", *preserved_cols])
        select_exprs = [
            f"COALESCE({name}, {_TASK_V3_NOT_NULL_DEFAULTS[name]})"
            if name in _TASK_V3_NOT_NULL_DEFAULTS
            else name
            for name in preserved_cols
        ]
        select_cols = ", ".join(["rowid", *select_exprs])
        conn.execute(f"INSERT INTO tasks_v3 ({target_cols}) SELECT {select_cols} FROM tasks")
        conn.execute("DROP TABLE tasks")
        conn.execute("ALTER TABLE tasks_v3 RENAME TO tasks")
    elif not _TASK_COLUMNS.keys() <= existing:
        raise sqlite3.DatabaseError("Missing required columns in host tasks table")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS workspace_quarantine (
            workspace_key TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            pgid INTEGER NOT NULL,
            quarantined_at TEXT NOT NULL,
            reason TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks (status, created_at)")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_request_id
        ON tasks (request_id) WHERE request_id IS NOT NULL
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_cwd_created ON tasks (cwd, created_at DESC)")
    for sql in custom_indexes:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            continue
    if version < CURRENT_SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")


def _checked_schema_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > CURRENT_SCHEMA_VERSION:
        raise sqlite3.DatabaseError(f"Unsupported host schema version {version}")
    return version


def init_db(bus_dir: str | Path | None = None) -> Path:
    """Ensure private bus directories, WAL mode, atomic schema migrations, and indexes exist."""
    db_path = get_db_path(bus_dir)
    # Only ordinary queue operations use the identity cache. Explicit initialization
    # must also see a legacy schema restored in place on the same inode.
    with _INIT_LOCK:
        _INITIALIZED_DB_PATHS.pop(db_path, None)
        _prepare_db_files(db_path)
        identity = _db_identity(db_path)
        with closing(_open_db(db_path)) as conn:
            version = _checked_schema_version(conn)
            if version < CURRENT_SCHEMA_VERSION or not _is_schema_ready_readonly(conn):
                enable_sqlite_wal(conn, busy_timeout_ms=_current_busy_timeout_ms())
                with _transaction(conn=conn):
                    _migrate_schema(conn)

        if identity != _db_identity(db_path):
            raise OSError(f"SQLite DB or logs directory changed during initialization: {db_path}")
        mcp_common.ensure_sqlite_files_private(db_path, lock=_DB_FILES_LOCK, sidecars=_SQLITE_SIDECARS)
        _INITIALIZED_DB_PATHS[db_path] = identity
    return db_path


def _parse_json_column(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["cancel_requested"] = bool(data.get("cancel_requested", 0))
    data["truncated"] = bool(data.get("truncated", 0))
    data["log_capped"] = bool(data.get("log_capped", 0))
    parsed_evidence = _parse_json_column(data.get("evidence_json"), default=None)
    data["evidence"] = parsed_evidence if isinstance(parsed_evidence, dict) else None
    return data


def _validate_request_id(request_id: str | None) -> str | None:
    return validate_request_id(request_id, allow_blank_as_none=True)


def _format_enqueued(row_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        **row_dict,
        "task_id": row_dict["id"],
    }


def _request_fingerprint(command: str, canonical_cwd: str, timeout_seconds: int) -> str:
    payload = json.dumps(
        [command, canonical_cwd, timeout_seconds],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _format_iso_utc(dt: datetime) -> str:
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    if utc_dt.microsecond % 1000 == 0:
        return utc_dt.isoformat(timespec="milliseconds")
    return utc_dt.isoformat()


def _check_request_id_match(
    existing: sqlite3.Row,
    clean_request_id: str,
    expected_fp: str,
) -> dict[str, Any]:
    existing_dict = _row_to_dict(existing)
    existing_fp = existing_dict.get("request_fingerprint")
    if not isinstance(existing_fp, str) or not existing_fp:
        existing_prompt = existing_dict.get("prompt")
        existing_cwd = existing_dict.get("cwd")
        existing_timeout = existing_dict.get("timeout_seconds")
        if (
            isinstance(existing_prompt, str)
            and isinstance(existing_cwd, str)
            and isinstance(existing_timeout, int)
            and not isinstance(existing_timeout, bool)
        ):
            try:
                canonical_existing_cwd = canonicalize_cwd(existing_cwd)
            except (OSError, ValueError):
                canonical_existing_cwd = existing_cwd
            existing_fp = _request_fingerprint(existing_prompt, canonical_existing_cwd, existing_timeout)
        else:
            existing_fp = ""
    if existing_fp != expected_fp:
        conflict = RequestIdConflictError(
            f"request_id {clean_request_id!r} already used with different command/cwd/timeout "
            f"(existing task_id={existing_dict['id']})",
            existing_task=existing_dict,
        )
        # Preserve the host exception attribute for existing callers.
        conflict.existing_task_id = existing_dict["id"]
        raise conflict
    return _format_enqueued(existing_dict)


def enqueue_command(
    command: str,
    cwd: str,
    timeout_seconds: int = 120,
    queue_ttl_seconds: int | None = None,
    request_id: str | None = None,
    workspace_key: str | None = None,
    bus_dir: str | Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Validate and enqueue a host shell command, returning (task_dict, deduplicated)."""
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    if "\x00" in command:
        raise ValueError("command must not contain NUL bytes")
    try:
        command_bytes = command.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("command must be valid UTF-8 (no lone surrogates)") from exc
    if len(command_bytes) > MAX_COMMAND_BYTES:
        raise ValueError(f"command exceeds maximum size of {MAX_COMMAND_BYTES} bytes")
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("cwd must be a non-empty absolute directory path")
    if has_control_chars(cwd):
        raise ValueError("cwd must not contain control characters")
    try:
        cwd.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("cwd must be valid UTF-8 (no lone surrogates)") from exc
    expanded_cwd = os.path.expanduser(cwd.strip())
    if not os.path.isabs(expanded_cwd):
        raise ValueError(f"cwd must be an absolute path, got: {cwd!r}")
    normalized_cwd = os.path.realpath(expanded_cwd)
    if has_control_chars(normalized_cwd):
        raise ValueError("cwd must not contain control characters")

    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        raise ValueError("timeout_seconds must be an integer")
    if not 0 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout_seconds must be between 0 and {MAX_TIMEOUT_SECONDS}, got: {timeout_seconds}")

    if queue_ttl_seconds is not None:
        if isinstance(queue_ttl_seconds, bool) or not isinstance(queue_ttl_seconds, int):
            raise ValueError("queue_ttl_seconds must be an integer")
        if queue_ttl_seconds < 1:
            raise ValueError(f"queue_ttl_seconds must be >= 1, got: {queue_ttl_seconds}")

    clean_request_id = _validate_request_id(request_id)
    req_fp = _request_fingerprint(command, normalized_cwd, timeout_seconds) if clean_request_id else None

    ws_key = _checked_workspace_key(workspace_key, require_absolute=True) if workspace_key is not None else None

    task_id = f"task_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    log_path = str(derive_log_path(task_id, bus_dir))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="milliseconds")
    queue_expires_at = (
        (now_dt + timedelta(seconds=queue_ttl_seconds)).isoformat(timespec="milliseconds")
        if queue_ttl_seconds is not None
        else None
    )

    with _transaction(bus_dir) as conn:
        if clean_request_id is not None and req_fp is not None:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE request_id = ?;",
                (clean_request_id,),
            ).fetchone()
            if existing is not None:
                return _check_request_id_match(existing, clean_request_id, req_fp), True

        conn.execute(
            """
            INSERT INTO tasks (
                id, kind, prompt, cwd,
                timeout_seconds, status, exit_code, summary, log_path,
                started_at, pid, cancel_requested,
                workspace_key, request_id, request_fingerprint, queue_expires_at,
                output_lines, log_bytes, log_capped, readable_lines, truncated, evidence_json,
                created_at, updated_at
            ) VALUES (
                ?, 'shell', ?, ?,
                ?, 'pending', NULL, NULL, ?,
                NULL, NULL, 0,
                ?, ?, ?, ?,
                NULL, NULL, 0, NULL, 0, NULL,
                ?, ?
            );
            """,
            (
                task_id,
                command,
                normalized_cwd,
                timeout_seconds,
                log_path,
                ws_key,
                clean_request_id,
                req_fp,
                queue_expires_at,
                now,
                now,
            ),
        )
        inserted = conn.execute("SELECT * FROM tasks WHERE id = ?;", (task_id,)).fetchone()
        assert inserted is not None
        return _format_enqueued(_row_to_dict(inserted)), False


def list_pending_shell_cwds(
    bus_dir: str | Path | None = None,
    only_unresolved: bool = False,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[tuple[str, str, str | None]]:
    """Return (task_id, cwd, workspace_key) for pending shell tasks."""
    extra = "AND (workspace_key IS NULL OR TRIM(workspace_key) = '')" if only_unresolved else ""
    with _db_conn(bus_dir, conn=conn) as conn:
        rows = conn.execute(
            f"""
            SELECT id, cwd, workspace_key FROM tasks
            WHERE status = 'pending' AND kind = 'shell' {extra}
            ORDER BY created_at ASC, rowid ASC;
            """
        ).fetchall()
        return [(r["id"], r["cwd"], r["workspace_key"]) for r in rows]


def update_task_workspace_keys(
    updates: dict[str, str], bus_dir: str | Path | None = None, *, conn: sqlite3.Connection | None = None,
) -> None:
    """Update workspace_key for pending tasks once Git worktree roots are resolved."""
    if not updates:
        return
    checked = [(_checked_workspace_key(wk, require_absolute=True), tid) for tid, wk in updates.items()]
    now = utc_now_iso()
    with _transaction(bus_dir, conn=conn) as conn:
        conn.executemany(
            """
            UPDATE tasks
            SET workspace_key = ?, updated_at = ?
            WHERE id = ? AND status = 'pending';
            """,
            [(wk, now, tid) for wk, tid in checked],
        )


def reset_pending_workspace_keys(bus_dir: str | Path | None = None) -> int:
    """Reset persisted workspace_key to NULL for pending shell tasks so restarts re-probe."""
    now = utc_now_iso()
    with _transaction(bus_dir) as conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET workspace_key = NULL, updated_at = ?
            WHERE status = 'pending'
              AND kind = 'shell'
              AND workspace_key IS NOT NULL;
            """,
            (now,),
        )
        count = cur.rowcount
        return count


def reject_legacy_tasks(bus_dir: str | Path | None = None) -> int:
    """Fail any pending non-shell legacy tasks so they are never executed via bash."""
    now = utc_now_iso()
    msg = "Rejected legacy non-shell task: gemini-bus removed non-shell execution."
    with _db_conn(bus_dir) as conn:
        if conn.execute(
            "SELECT 1 FROM tasks WHERE status = 'pending' AND COALESCE(kind, '') != 'shell' LIMIT 1;"
        ).fetchone() is None:
            return 0
        with _transaction(conn=conn):
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    exit_code = -4,
                    pid = NULL,
                    summary = ?,
                    updated_at = ?
                WHERE status = 'pending'
                  AND COALESCE(kind, '') != 'shell';
                """,
                (msg, now),
            )
            count = cur.rowcount
            return count


def effective_queue_expiry(
    created_at: str | None,
    queue_expires_at: str | None,
    default_ttl_seconds: int | None = None,
) -> tuple[datetime | None, str | None]:
    """Compute effective queue expiry timestamp (explicit queue_expires_at or created_at + Worker TTL)."""
    if queue_expires_at is not None:
        exp_dt = parse_iso_utc(queue_expires_at)
        if exp_dt is None:
            return None, "Queued command had malformed queue_expires_at."
        return exp_dt, None
    if default_ttl_seconds is not None:
        created_dt = parse_iso_utc(created_at)
        if created_dt is None:
            return None, "Queued command had malformed created_at."
        return created_dt + timedelta(seconds=max(1, int(default_ttl_seconds))), None
    return None, None


def expire_queued_tasks(
    now_iso: str | None = None,
    default_ttl_seconds: int | None = None,
    bus_dir: str | Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Cancel pending shell tasks whose effective queue deadline is malformed or has elapsed."""
    cutoff_str = now_iso or utc_now_iso()
    cutoff_dt = parse_iso_utc(cutoff_str) or datetime.now(timezone.utc)
    now = cutoff_dt.isoformat(timespec="milliseconds")
    with _db_conn(bus_dir, conn=conn) as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE status = 'pending' AND kind = 'shell' LIMIT 1;").fetchone() is None:
            return 0
        with _transaction(conn=conn):
            rows = conn.execute(
                """
                SELECT id, created_at, queue_expires_at FROM tasks
                WHERE status = 'pending'
                  AND kind = 'shell';
                """
            ).fetchall()
            expired_updates: list[tuple[str, str, str]] = []
            for row in rows:
                exp_dt, err_msg = effective_queue_expiry(
                    row["created_at"],
                    row["queue_expires_at"],
                    default_ttl_seconds,
                )
                if err_msg is not None:
                    expired_updates.append((err_msg, now, row["id"]))
                elif exp_dt is not None and exp_dt <= cutoff_dt:
                    expired_updates.append(("Queued command expired before execution.", now, row["id"]))
            if expired_updates:
                conn.executemany(
                    """
                    UPDATE tasks
                    SET status = 'cancelled',
                        exit_code = -15,
                        pid = NULL,
                        summary = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'pending';
                    """,
                    expired_updates,
                )
            return len(expired_updates)


def claim_next_task(
    busy_workspaces: Iterable[str] = (),
    default_ttl_seconds: int | None = None,
    bus_dir: str | Path | None = None,
    conservative_busy_workspaces: Iterable[str] = (),
    conservative_task_ids: Iterable[str] = (),
    *,
    conn: sqlite3.Connection | None = None,
    quarantined: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Atomically claim the oldest runnable pending shell task whose workspace_key is resolved, free, and unquarantined."""
    try:
        busy_set = {_checked_workspace_key(w) for w in busy_workspaces}
        conservative_busy_set = {_checked_workspace_key(w) for w in conservative_busy_workspaces}
        for item in quarantined or ():
            if not isinstance(item, dict):
                return None
            conservative_busy_set.add(_checked_workspace_key(item.get("workspace_key")))
    except (OSError, ValueError):
        return None
    conservative_tids = set(conservative_task_ids)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="milliseconds")

    with _db_conn(bus_dir, conn=conn) as conn:
        if conn.execute(
            "SELECT 1 FROM tasks WHERE status = 'pending' AND kind = 'shell' "
            "AND workspace_key IS NOT NULL AND TRIM(workspace_key) != '' LIMIT 1;"
        ).fetchone() is None:
            return None
        with _transaction(conn=conn):
            running_rows = conn.execute(
                "SELECT DISTINCT workspace_key, cwd FROM tasks WHERE status = 'running';"
            ).fetchall()
            for r in running_rows:
                running_ws = _try_workspace_key(r["workspace_key"]) or _try_workspace_key(r["cwd"])
                if running_ws is None:
                    return None
                busy_set.add(running_ws)
            busy_keys = {workspace_mutex_key(ws) for ws in busy_set}

            pending_rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'pending'
                  AND kind = 'shell'
                  AND workspace_key IS NOT NULL
                  AND TRIM(workspace_key) != ''
                ORDER BY created_at ASC, rowid ASC;
                """
            ).fetchall()

            selected: sqlite3.Row | None = None
            new_quarantines: set[str] | None = None
            for row in pending_rows:
                exp_dt, err_msg = effective_queue_expiry(
                    row["created_at"],
                    row["queue_expires_at"],
                    default_ttl_seconds,
                )
                if err_msg is not None or (exp_dt is not None and exp_dt <= now_dt):
                    continue
                canon_ws = _try_workspace_key(row["workspace_key"])
                if canon_ws is None:
                    continue
                if workspace_mutex_key(canon_ws) in busy_keys:
                    continue
                if sys.platform == "darwin" and any(same_workspace(canon_ws, ws) for ws in busy_set):
                    continue
                if row["id"] in conservative_tids and any(
                    paths_overlap(canon_ws, busy_ws) for busy_ws in busy_set
                ):
                    continue
                if any(paths_overlap(canon_ws, cb_ws) for cb_ws in conservative_busy_set):
                    continue
                # A runtime quarantine can be committed after the worker's tick snapshot.
                # Check live keys under the write lock only if a claim is otherwise possible.
                if new_quarantines is None:
                    keys = conn.execute("SELECT workspace_key FROM workspace_quarantine")
                    try:
                        new_quarantines = {_checked_workspace_key(q[0]) for q in keys} - conservative_busy_set
                    except (OSError, ValueError):
                        return None
                if any(paths_overlap(canon_ws, ws) for ws in new_quarantines):
                    continue
                selected = row
                break

            if selected is None:
                return None

            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'running',
                    started_at = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'pending' AND kind = 'shell' AND workspace_key IS NOT NULL AND workspace_key != '';
                """,
                (now, now, selected["id"]),
            )
            if cur.rowcount != 1:
                return None

            claimed = conn.execute("SELECT * FROM tasks WHERE id = ?;", (selected["id"],)).fetchone()
            return _row_to_dict(claimed) if claimed is not None else None


def set_task_pid(task_id: str, pid: int | None, bus_dir: str | Path | None = None) -> None:
    """Record or clear the active subprocess PID for a running task."""
    now = utc_now_iso()
    with _transaction(bus_dir) as conn:
        conn.execute(
            "UPDATE tasks SET pid = ?, updated_at = ? WHERE id = ? AND status = 'running';",
            (pid, now, task_id),
        )


def is_cancel_requested(task_id: str, bus_dir: str | Path | None = None) -> bool:
    """Return True if cancellation has been requested for the given task."""
    with _db_conn(bus_dir) as conn:
        row = conn.execute(
            "SELECT cancel_requested FROM tasks WHERE id = ?;",
            (task_id,),
        ).fetchone()
        return bool(row["cancel_requested"]) if row is not None else False


def list_cancel_requested_running_ids(
    bus_dir: str | Path | None = None, *, conn: sqlite3.Connection | None = None,
) -> set[str]:
    """Read all outstanding cancellations in one indexed query per worker tick."""
    with _db_conn(bus_dir, conn=conn) as conn:
        return {row["id"] for row in conn.execute(
            "SELECT id FROM tasks WHERE status = 'running' AND cancel_requested = 1"
        )}


def _normalize_evidence_for_compare(raw: Any) -> str | None:
    """Canonicalize evidence JSON so dict key ordering differences do not trigger false conflicts."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def complete_task(
    task_id: str,
    status: str,
    exit_code: int | None,
    summary: str,
    output_lines: int | None = None,
    log_bytes: int | None = None,
    truncated: bool = False,
    evidence: dict[str, Any] | None = None,
    bus_dir: str | Path | None = None,
    log_capped: bool = False,
    readable_lines: int | None = None,
) -> CompleteTaskResult:
    """Transition a running task to a terminal state idempotently without overwriting conflicts."""
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"Terminal status must be one of {TERMINAL_STATUSES}, got: {status!r}")

    evidence_json = dumps_utf8(evidence) if evidence is not None else None
    evidence_canonical = _normalize_evidence_for_compare(evidence_json)
    log_capped_int = 1 if log_capped else 0
    truncated_int = 1 if truncated else 0
    now = utc_now_iso()
    with _transaction(bus_dir) as conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = ?,
                exit_code = ?,
                summary = ?,
                output_lines = ?,
                log_bytes = ?,
                log_capped = ?,
                readable_lines = ?,
                truncated = ?,
                evidence_json = ?,
                pid = NULL,
                updated_at = ?
            WHERE id = ? AND status = 'running';
            """,
            (
                status,
                exit_code,
                summary,
                output_lines,
                log_bytes,
                log_capped_int,
                readable_lines,
                truncated_int,
                evidence_json,
                now,
                task_id,
            ),
        )
        result: CompleteTaskResult
        if cur.rowcount == 1:
            result = "committed"
        else:
            existing = conn.execute(
                """
                SELECT status, exit_code, summary, output_lines, log_bytes,
                       log_capped, readable_lines, truncated, evidence_json
                FROM tasks
                WHERE id = ?;
                """,
                (task_id,),
            ).fetchone()
            if existing is None:
                result = "not_found"
            elif (
                existing["status"] == status
                and existing["exit_code"] == exit_code
                and existing["summary"] == summary
                and existing["output_lines"] == output_lines
                and existing["log_bytes"] == log_bytes
                and int(existing["log_capped"] or 0) == log_capped_int
                and existing["readable_lines"] == readable_lines
                and int(existing["truncated"] or 0) == truncated_int
                and _normalize_evidence_for_compare(existing["evidence_json"]) == evidence_canonical
            ):
                result = "already_committed"
            else:
                result = "conflict"
        return result


def get_task(task_id: str, bus_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Fetch a single task record by ID."""
    try:
        with _query_snapshot(get_db_path(bus_dir)) as conn:
            _checked_schema_version(conn)
            row = conn.execute(f"SELECT {_TASK_FIELDS} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return _row_to_dict(row) if row is not None else None
    except FileNotFoundError:
        return None


def task_elapsed_seconds(task: dict[str, Any]) -> float | None:
    """Measure execution time, excluding time spent in the queue."""
    start = parse_iso_utc(task.get("started_at"))
    if start is None:
        return None
    end = parse_iso_utc(task.get("updated_at")) if task["status"] in TERMINAL_STATUSES else None
    elapsed = (end or datetime.now(timezone.utc)) - start
    return round(max(0.0, elapsed.total_seconds()), 1)


_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _workspace_activity_rows(
    conn: sqlite3.Connection, target: str, since_dt: datetime | None, queue_ttl: int,
) -> Iterator[sqlite3.Row]:
    """Filter shell rows by activity window, queue expiry, and workspace overlap."""
    overlaps: dict[str, bool] = {}
    task_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(tasks);").fetchall()
    }
    expires_expr = (
        "queue_expires_at"
        if "queue_expires_at" in task_cols
        else "NULL AS queue_expires_at"
    )
    now_dt = datetime.now(timezone.utc)
    rows = conn.execute(
        f"""
        SELECT rowid, id, status, prompt, cwd, workspace_key, created_at, started_at, updated_at, exit_code, {expires_expr}
        FROM tasks
        WHERE kind = 'shell' AND (
            status IN ('running', 'pending') OR COALESCE(julianday(created_at) >= julianday(?), 1)
        )
        """,
        (_format_iso_utc(since_dt) if since_dt is not None else None,),
    )
    for row in rows:
        # Active commands may predate the observation window. Compare historical
        # timestamps in UTC, including offsets and sub-millisecond precision.
        status = row["status"]
        if status in TERMINAL_STATUSES and since_dt is not None:
            created_dt = parse_iso_utc(row["created_at"])
            if created_dt is None or created_dt < since_dt:
                continue
        elif status == "pending":
            expires_dt, error = effective_queue_expiry(row["created_at"], row["queue_expires_at"], queue_ttl)
            if error or (expires_dt is not None and expires_dt <= now_dt):
                continue
        elif status not in VALID_STATUSES:
            continue

        row_ws = row["workspace_key"].strip() if isinstance(row["workspace_key"], str) else ""
        row_cwd = row["cwd"].strip() if isinstance(row["cwd"], str) else ""
        row_target = row_ws or row_cwd
        if not row_target:
            continue
        if row_target not in overlaps:
            overlaps[row_target] = paths_overlap(row_target, target)
        if not overlaps[row_target]:
            continue
        yield row


def query_workspace_host_activity(
    cwd: str,
    workspace_key: str | None = None,
    since_iso: str | None = None,
    bus_dir: str | Path | None = None,
    max_active: int = 5,
    busy_timeout_ms: int = 250,
) -> dict[str, Any]:
    """Read overlapping shell activity without initializing or changing the host queue."""
    unavailable = {
        "available": False,
        "active": [],
        "recent_completed_count": 0,
        "last_failure": None,
        "latest_shell_at": None,
    }
    try:
        if not isinstance(cwd, str) or "\x00" in cwd:
            return unavailable
        ws_clean = ""
        if workspace_key is not None:
            if not isinstance(workspace_key, str) or "\x00" in workspace_key:
                return unavailable
            ws_clean = workspace_key.strip()
        target = canonicalize_cwd(ws_clean) if ws_clean else canonicalize_cwd(cwd)

        since_dt: datetime | None = None
        if since_iso is not None:
            if not isinstance(since_iso, str):
                return unavailable
            if since_iso.strip():
                since_dt = parse_iso_utc(since_iso)
                if since_dt is None:
                    return unavailable

        path = get_db_path(bus_dir)
        running_items: list[tuple[tuple[datetime, int], dict[str, Any]]] = []
        pending_items: list[tuple[tuple[datetime, int], dict[str, Any]]] = []
        completed = 0
        failure: dict[str, Any] | None = None
        failure_key: tuple[datetime, int] | None = None
        latest: str | None = None
        latest_key: tuple[datetime, int] | None = None

        queue_ttl = (read_host_state(bus_dir) or {}).get("queue_ttl")
        if type(queue_ttl) is not int or queue_ttl < 1:
            queue_ttl = 300
        with _query_snapshot(path, busy_timeout_ms) as conn:
            _checked_schema_version(conn)
            for row in _workspace_activity_rows(conn, target, since_dt, queue_ttl):
                status = row["status"]
                updated_dt = parse_iso_utc(row["updated_at"])
                rowid = int(row["rowid"])
                if updated_dt is not None and (since_dt is None or updated_dt >= since_dt):
                    cand_key = (updated_dt, rowid)
                    if latest_key is None or cand_key > latest_key:
                        latest_key = cand_key
                        latest = _format_iso_utc(updated_dt)

                if status in TERMINAL_STATUSES:
                    completed += 1
                    if status not in ("failed", "timed_out", "interrupted"):
                        continue
                    fail_key = (updated_dt or _EPOCH_MIN_UTC, rowid)
                    if failure_key is None or fail_key > failure_key:
                        failure_key = fail_key
                        preview = " ".join(str(row["prompt"] or "").split())[:100]
                        failure = {
                            "task_id": row["id"],
                            "status": status,
                            "command_preview": preview,
                            "elapsed_seconds": task_elapsed_seconds(dict(row)),
                            "exit_code": row["exit_code"],
                        }
                else:
                    sort_key = (updated_dt or _EPOCH_MIN_UTC, rowid)
                    preview = " ".join(str(row["prompt"] or "").split())[:100]
                    entry = {
                        "task_id": row["id"],
                        "status": status,
                        "command_preview": preview,
                        "elapsed_seconds": task_elapsed_seconds(dict(row)),
                        "cwd": row["cwd"],
                        "workspace_key": row["workspace_key"],
                    }
                    if status == "running":
                        running_items.append((sort_key, entry))
                    else:
                        pending_items.append((sort_key, entry))
    except (sqlite3.DatabaseError, OSError, ValueError, OverflowError):
        return unavailable

    running_items.sort(key=lambda pair: pair[0], reverse=True)
    pending_items.sort(key=lambda pair: pair[0], reverse=True)
    limit_active = max(0, int(max_active))
    active = [item for _, item in [*running_items, *pending_items][:limit_active]]

    return {
        "available": True,
        "correlation": "workspace",
        "active": active,
        "recent_completed_count": completed,
        "last_failure": failure,
        "latest_shell_at": latest,
    }


def list_tasks(
    limit: int = 10,
    status: str | None = None,
    cwd: str | None = None,
    workspace: str | None = None,
    bus_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List recent tasks ordered by creation time descending with optional status, cwd, and workspace filters."""
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}, got: {status!r}")
    safe_limit = max(1, min(int(limit), 200))

    cwd_target = canonicalize_cwd(cwd) if cwd is not None and cwd.strip() else None
    ws_target = canonicalize_cwd(workspace) if workspace is not None and workspace.strip() else None
    darwin_path_filter = sys.platform == "darwin" and (cwd_target is not None or ws_target is not None)

    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if not darwin_path_filter:
        if cwd_target is not None:
            clauses.append("cwd = ?")
            params.append(cwd_target)
        if ws_target is not None:
            clauses.append("workspace_key = ?")
            params.append(ws_target)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = "" if darwin_path_filter else "LIMIT ?"
    if not darwin_path_filter:
        params.append(safe_limit)

    try:
        with _query_snapshot(get_db_path(bus_dir)) as conn:
            _checked_schema_version(conn)
            rows = conn.execute(
                f"""
                SELECT {_TASK_FIELDS} FROM tasks
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                {limit_sql};
                """,
                params,
            )
            if not darwin_path_filter:
                return [_row_to_dict(row) for row in rows]
            cwd_matches: dict[str, bool] = {}
            ws_matches: dict[str, bool] = {}
            matched: list[dict[str, Any]] = []
            for row in rows:
                if cwd_target is not None:
                    row_cwd = row["cwd"]
                    if not isinstance(row_cwd, str):
                        continue
                    is_cwd_match = cwd_matches.get(row_cwd)
                    if is_cwd_match is None:
                        is_cwd_match = same_workspace(row_cwd, cwd_target)
                        cwd_matches[row_cwd] = is_cwd_match
                    if not is_cwd_match:
                        continue
                if ws_target is not None:
                    row_ws = row["workspace_key"]
                    if not isinstance(row_ws, str):
                        continue
                    is_ws_match = ws_matches.get(row_ws)
                    if is_ws_match is None:
                        is_ws_match = same_workspace(row_ws, ws_target)
                        ws_matches[row_ws] = is_ws_match
                    if not is_ws_match:
                        continue
                matched.append(_row_to_dict(row))
                if len(matched) >= safe_limit:
                    break
            return matched
    except FileNotFoundError:
        return []


def cancel_task(task_id: str, bus_dir: str | Path | None = None) -> dict[str, Any]:
    """Cancel a pending task immediately, or signal the Worker to terminate a running task."""
    now = utc_now_iso()
    with _existing_db_transaction(
        bus_dir,
        required_table="tasks",
        required_columns=("id", "status", "cancel_requested", "exit_code", "summary", "updated_at"),
    ) as conn:
        if conn is None:
            return {
                "task_id": task_id,
                "cancelled": False,
                "status": None,
                "message": f"Task not found: {task_id}",
            }
        row = conn.execute(
            "SELECT id, status, cancel_requested FROM tasks WHERE id = ?;",
            (task_id,),
        ).fetchone()
        if row is None:
            return {
                "task_id": task_id,
                "cancelled": False,
                "status": None,
                "message": f"Task not found: {task_id}",
            }

        if row["status"] == "pending":
            conn.execute(
                """
                UPDATE tasks
                SET status = 'cancelled',
                    cancel_requested = 1,
                    exit_code = -15,
                    summary = 'Cancelled by user before execution.',
                    updated_at = ?
                WHERE id = ? AND status = 'pending';
                """,
                (now, task_id),
            )
            return {
                "task_id": task_id,
                "cancelled": True,
                "status": "cancelled",
                "message": "Task cancelled before execution.",
            }

        if row["status"] == "running":
            conn.execute(
                """
                UPDATE tasks
                SET cancel_requested = 1,
                    updated_at = ?
                WHERE id = ? AND status = 'running';
                """,
                (now, task_id),
            )
            return {
                "task_id": task_id,
                "cancelled": True,
                "status": "cancelling",
                "message": "Cancellation requested for running task; Worker will terminate the process group shortly.",
            }

        return {
            "task_id": task_id,
            "cancelled": False,
            "status": row["status"],
            "message": f"Cannot cancel task in '{row['status']}' state (already finished).",
        }


def _is_valid_pgid(pid: Any) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and 1 <= pid <= MAX_VALID_PID


def _is_pgid_alive(pid: Any) -> bool:
    if not _is_valid_pgid(pid):
        return False
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError, OSError):
        return False


def _predates_boot(boot: float | None, *timestamps: str | None) -> bool:
    if boot is None:
        return False
    latest = max((dt for value in timestamps if (dt := parse_iso_utc(value)) is not None), default=None)
    return latest is not None and latest.timestamp() < boot - 5.0


def _resolve_recovery_workspace_key(raw_ws: Any, raw_cwd: Any, task_id: str) -> str:
    """Resolve a safe non-empty quarantine key without letting malformed workspace_key abort recovery."""
    for candidate in (raw_ws, raw_cwd):
        canonical = _try_workspace_key(candidate)
        if canonical:
            return canonical
    for candidate in (raw_cwd, raw_ws):
        if isinstance(candidate, str):
            sanitized = "".join(ch for ch in candidate if not has_control_chars(ch)).strip()
            if sanitized:
                return sanitized
    return f"<corrupt-workspace:{task_id}>"


def _store_quarantine(
    conn: sqlite3.Connection, workspace_key: str, task_id: str, pgid: int, reason: str, now: str,
) -> dict[str, Any]:
    row = conn.execute(
        """
        INSERT OR REPLACE INTO workspace_quarantine (workspace_key, task_id, pgid, reason, quarantined_at)
        VALUES (?, ?, ?, ?, ?)
        RETURNING workspace_key, task_id, pgid, reason, quarantined_at
        """,
        (workspace_key, task_id, pgid, reason, now),
    ).fetchone()
    return dict(row)


def quarantine_workspace(
    workspace_key: str,
    task_id: str,
    pgid: int | None,
    reason: str,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Block overlapping claims. The non-null pgid column uses 0 for an unknown process group."""
    key = _checked_workspace_key(workspace_key)
    for field, value in (("task_id", task_id), ("reason", reason)):
        if not isinstance(value, str) or not value.strip() or has_control_chars(value):
            raise ValueError(f"{field} must be a non-empty string without control characters")
        value.encode("utf-8")
    if pgid is not None and not _is_valid_pgid(pgid):
        raise ValueError("pgid must be a valid process group ID or None")
    with _transaction(bus_dir) as conn:
        return _store_quarantine(conn, key, task_id, pgid if pgid is not None else 0, reason, utc_now_iso())


def recover_stale_tasks(bus_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Mark leftover 'running' tasks as 'interrupted' and quarantine workspaces with still-live process groups."""
    now = utc_now_iso()
    boot = mcp_common.system_boot_epoch()
    recovered: list[dict[str, Any]] = []
    with _transaction(bus_dir) as conn:
        rows = conn.execute(
            "SELECT id, cwd, pid, workspace_key, started_at, updated_at FROM tasks WHERE status = 'running';"
        ).fetchall()
        for row in rows:
            try:
                pid = row["pid"]
                valid_pid = _is_valid_pgid(pid)
                try:
                    predates = _predates_boot(boot, row["started_at"], row["updated_at"])
                except Exception:
                    predates = False
                pgid_alive = valid_pid and not predates and _is_pgid_alive(pid)
                ws_key = _resolve_recovery_workspace_key(row["workspace_key"], row["cwd"], row["id"])
                summary = (
                    "Worker restarted while task was running; execution outcome is unknown. "
                    "Do NOT blindly retry commands with side effects."
                )
                quarantined = False
                if pgid_alive:
                    quarantined = True
                    q_reason = (
                        f"Interrupted task {row['id']} process group pid={pid} still responds to signal 0 "
                        "(may be orphaned process or reused PID)."
                    )
                    summary += (
                        f" Process group pid={pid} still responds to signal 0; "
                        "workspace is quarantined until it exits or is unlocked via `gemini-subagent unlock`."
                    )
                    _store_quarantine(conn, ws_key, row["id"], int(pid), q_reason, now)
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'interrupted',
                        pid = NULL,
                        summary = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'running';
                    """,
                    (summary, now, row["id"]),
                )
                recovered.append(
                    {
                        "task_id": row["id"],
                        "cwd": row["cwd"],
                        "workspace_key": ws_key,
                        "pid": pid if valid_pid else None,
                        "pgid_alive": pgid_alive,
                        "quarantined": quarantined,
                        "summary": summary,
                    }
                )
            except Exception:
                # Ensure one corrupt row cannot crash-loop Worker startup.
                fallback_summary = (
                    "Worker restarted while task was running; execution outcome is unknown "
                    "(corrupt pid metadata ignored). Do NOT blindly retry commands with side effects."
                )
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'interrupted',
                        pid = NULL,
                        summary = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'running';
                    """,
                    (fallback_summary, now, row["id"]),
                )
                recovered.append(
                    {
                        "task_id": row["id"],
                        "cwd": row["cwd"],
                        "workspace_key": row["workspace_key"],
                        "pid": None,
                        "pgid_alive": False,
                        "quarantined": False,
                        "summary": fallback_summary,
                    }
                )
        return recovered


def _quarantine_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT workspace_key, task_id, pgid, quarantined_at, reason
        FROM workspace_quarantine ORDER BY quarantined_at ASC
    """)
    return [dict(row) for row in rows]


def list_quarantined_workspaces_readonly(bus_dir: str | Path | None = None) -> list[dict[str, Any]] | None:
    """Return [] for a missing DB, None for an unsafe or unreadable quarantine."""
    try:
        path = get_db_path(bus_dir)
        if path.parent.is_symlink():
            return None
        try:
            path.lstat()
        except FileNotFoundError:
            return []
        with _query_snapshot(path) as conn:
            if not _is_schema_ready_readonly(conn):
                return None
            return mcp_common.validate_quarantined_workspaces(_quarantine_rows(conn))
    except (OSError, sqlite3.Error, ValueError):
        return None


def list_quarantined_workspaces(bus_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Return all currently quarantined workspaces persisted in SQLite."""
    with _db_conn(bus_dir) as conn:
        return _quarantine_rows(conn)


def refresh_quarantined_workspaces(
    bus_dir: str | Path | None = None, *, conn: sqlite3.Connection | None = None, return_active: bool = False,
) -> list[dict[str, Any]]:
    """Release exited groups. A worker tick can consume the remaining rows from the same scan."""
    with _db_conn(bus_dir, conn=conn) as conn:
        rows = _quarantine_rows(conn)
        if not rows:
            return []
        boot = mcp_common.system_boot_epoch()
        released, active = [], []
        for row in rows:
            # An unknown or corrupt group cannot be probed. Keep it until manual unlock or reboot.
            if _predates_boot(boot, row["quarantined_at"]) or (
                _is_valid_pgid(row["pgid"]) and not _is_pgid_alive(row["pgid"])
            ):
                released.append(row)
            else:
                active.append(row)
        if released:
            # Never remove a new quarantine installed between the probe and the write.
            with _transaction(conn=conn):
                conn.executemany(
                    """DELETE FROM workspace_quarantine WHERE workspace_key = :workspace_key
                       AND task_id = :task_id AND pgid = :pgid AND quarantined_at = :quarantined_at""",
                    released,
                )
        return active if return_active else released


def unlock_workspace(
    workspace_key: str | None = None,
    *,
    unlock_all: bool = False,
    bus_dir: str | Path | None = None,
) -> list[str]:
    """Manually clear one quarantined workspace (or all) after user verification."""
    with _existing_db_transaction(
        bus_dir,
        required_table="workspace_quarantine",
        required_columns=("workspace_key",),
    ) as conn:
        if conn is None:
            return []
        if unlock_all:
            rows = conn.execute("SELECT workspace_key FROM workspace_quarantine;").fetchall()
            unlocked = [r["workspace_key"] for r in rows]
            conn.execute("DELETE FROM workspace_quarantine;")
            return unlocked
        if not workspace_key or not workspace_key.strip():
            return []
        target = canonicalize_cwd(workspace_key)
        unlocked = []
        for row in conn.execute("SELECT workspace_key FROM workspace_quarantine;"):
            stored = row["workspace_key"]
            try:
                canonical = canonicalize_cwd(stored)
            except (OSError, ValueError):
                continue
            if same_workspace(canonical, target):
                unlocked.append(stored)
        conn.executemany(
            "DELETE FROM workspace_quarantine WHERE workspace_key = ?;",
            [(key,) for key in unlocked],
        )
        return unlocked


def prune_tasks(
    keep_days: int = 14,
    keep_min: int = 50,
    dry_run: bool = False,
    bus_dir: str | Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Prune old terminal tasks and safely derived log files while keeping keep_min newest tasks."""
    safe_days = max(0, int(keep_days))
    safe_min = max(0, int(keep_min))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=safe_days)).isoformat(timespec="milliseconds")
    logs_dir = get_logs_dir(bus_dir)
    placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
    empty = {"deleted_tasks": 0, "deleted_logs": 0, "freed_bytes": 0,
             "dry_run": bool(dry_run), "keep_days": safe_days, "keep_min": safe_min}

    if dry_run:
        try:
            context = closing(connect_db_readonly(bus_dir))
        except FileNotFoundError:
            return empty
    else:
        context = _transaction(bus_dir, conn=conn)

    with context as conn:
        if dry_run:
            _checked_schema_version(conn)
        keep_rows = conn.execute(
            """
            SELECT id FROM tasks
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?;
            """,
            (safe_min + 1,),
        ).fetchall()
        if len(keep_rows) <= safe_min:
            return empty
        keep_ids = {r["id"] for r in keep_rows[:safe_min]}

        tables, _ = _inspect_schema_objects(conn)
        exclude_quarantined = (
            "AND id NOT IN (SELECT task_id FROM workspace_quarantine)" if "workspace_quarantine" in tables else ""
        )
        candidates = conn.execute(
            f"""
            SELECT id FROM tasks
            WHERE status IN ({placeholders})
              AND julianday(updated_at) IS NOT NULL
              AND julianday(updated_at) < julianday(?)
              {exclude_quarantined};
            """,
            (*TERMINAL_STATUSES, cutoff),
        ).fetchall()

        deleted_ids = []
        for row in candidates:
            tid = row["id"]
            if tid in keep_ids:
                continue
            if dry_run or conn.execute("DELETE FROM tasks WHERE id = ?;", (tid,)).rowcount:
                deleted_ids.append(tid)

    # Only committed deletions may remove logs. Never trust a stored log_path.
    deleted_logs = freed_bytes = 0
    if deleted_ids:
        try:
            with mcp_common._directory_fd(logs_dir) as logs_fd:
                if os.fstat(logs_fd).st_uid == os.geteuid():
                    for tid in deleted_ids:
                        if not validate_task_id(tid):
                            continue
                        name = f"{tid}.log"
                        try:
                            info = os.lstat(name, dir_fd=logs_fd)
                            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                                continue
                            if not dry_run:
                                os.unlink(name, dir_fd=logs_fd)
                        except OSError:
                            continue
                        deleted_logs += 1
                        freed_bytes += info.st_size
        except OSError:
            pass

    return {
        "deleted_tasks": len(deleted_ids),
        "deleted_logs": deleted_logs,
        "freed_bytes": freed_bytes,
        "dry_run": bool(dry_run),
        "keep_days": safe_days,
        "keep_min": safe_min,
    }
