"""Shared MCP utilities for validation, service state, SQLite snapshots and logging."""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Callable, Iterator, TypeVar

from mcp.types import CallToolResult, TextContent
from pydantic import BeforeValidator

_T = TypeVar("_T")


def dumps_utf8(obj: Any, *, indent: int | None = None) -> str:
    """Serialize JSON guaranteed to be valid UTF-8 (escapes lone UTF-16 surrogates)."""
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(obj, ensure_ascii=True, indent=indent)
    return text


REQUEST_ID_MAX_LEN = 128


class RequestIdConflictError(ValueError):
    """Raised when an existing request_id is reused with different parameters."""

    def __init__(self, message: str, *, existing_task: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.existing_task = existing_task

    @property
    def existing_task_id(self) -> str | None:
        return (self.existing_task or {}).get("id")


def utc_now_iso() -> str:
    """Return current UTC timestamp in millisecond ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def validate_request_id(value: str | None, *, allow_blank_as_none: bool = False) -> str | None:
    """Validate optional idempotency key rejecting control chars and any Unicode whitespace."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("request_id must be a string")
    if has_control_chars(value):
        raise ValueError("request_id must not contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("request_id must be valid UTF-8") from exc
    cleaned = value.strip()
    if not cleaned:
        if allow_blank_as_none:
            return None
        raise ValueError("request_id must not be blank")
    if len(cleaned) > REQUEST_ID_MAX_LEN:
        raise ValueError(f"request_id must be <= {REQUEST_ID_MAX_LEN} characters")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("request_id must not contain whitespace")
    return cleaned


def validate_utf8_text(value: str, *, field: str = "value", reject_control_chars: bool = True) -> str | None:
    """Return an error description if value is invalid UTF-8 or contains control characters."""
    if not isinstance(value, str):
        return f"{field} must be a string."
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return f"{field} must be valid UTF-8 (no lone surrogates)."
    if reject_control_chars and has_control_chars(value):
        return f"{field} must not contain control characters."
    return None


def json_result(payload: dict[str, Any], *, is_error: bool = False) -> CallToolResult:
    """Build a standard FastMCP CallToolResult containing compact UTF-8 JSON."""
    return CallToolResult(
        content=[TextContent(type="text", text=dumps_utf8(payload))],
        isError=is_error,
    )


def json_list_result(items: list[dict[str, Any]]) -> CallToolResult:
    """Build a CallToolResult with one TextContent item per dict."""
    return CallToolResult(
        content=[TextContent(type="text", text=dumps_utf8(item)) for item in items],
        isError=False,
    )


def add_optional_fields(target: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Add fields omitting None, False, and empty strings/containers (numeric 0 is kept)."""
    for key, value in fields.items():
        if value is None or value is False:
            continue
        if isinstance(value, (str, list, tuple, dict, set)) and not value:
            continue
        target[key] = value
    return target


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into timezone-aware UTC datetime, or None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def has_control_chars(value: str) -> bool:
    """Return True if value contains Unicode control (Cc) or format/bidi (Cf) characters."""
    return any(unicodedata.category(ch) in ("Cc", "Cf") for ch in value)


def fold_path(value: str, *, darwin_only: bool = True) -> str:
    """Fold case and Unicode spelling for macOS workspace comparisons."""
    if not darwin_only or sys.platform == "darwin":
        return unicodedata.normalize("NFD", value).casefold()
    return value


def _same_path_or_missing_tail(a: Path, b: Path) -> bool:
    # Existing components must agree by inode, even on case-sensitive APFS.
    while True:
        try:
            return os.path.samefile(a, b)
        except FileNotFoundError:
            if sys.platform != "darwin" or os.path.lexists(a) or os.path.lexists(b):
                return False
            if not a.name or not b.name or fold_path(a.name) != fold_path(b.name):
                return False
            a, b = a.parent, b.parent


def workspace_mutex_key(path: str) -> str:
    """Return a canonical workspace mutex key folded for macOS APFS."""
    resolved = os.path.realpath(os.path.expanduser(path))
    return fold_path(resolved)


def same_workspace(a: str, b: str) -> bool:
    """Return True if two workspace paths refer to the same directory (or missing Darwin alias)."""
    if any(not isinstance(p, str) or not p.strip() or has_control_chars(p) for p in (a, b)):
        return False
    try:
        ra, rb = (os.path.realpath(os.path.expanduser(p)) for p in (a, b))
        if ra == rb:
            return True
        return _same_path_or_missing_tail(Path(ra), Path(rb))
    except (OSError, ValueError):
        return False


def _relative_to_alias(target: Path, parent: Path) -> Path | None:
    # Firmlinks can change the number of components in either direction.
    ancestor = target
    while True:
        if _same_path_or_missing_tail(ancestor, parent):
            return target.relative_to(ancestor)
        if ancestor == ancestor.parent:
            return None
        ancestor = ancestor.parent


def relative_to_parent(target: str | Path, parent: str | Path) -> Path | None:
    """Return the original tail of an absolute path under parent, including Darwin aliases.

    Callers enforcing a physical boundary should resolve symlinks before this lexical check.
    """
    if not all(isinstance(p, (str, Path)) for p in (target, parent)):
        return None
    target, parent = Path(target), Path(parent)
    if any(not p.is_absolute() or ".." in p.parts or has_control_chars(str(p)) for p in (target, parent)):
        return None
    try:
        if os.path.commonpath((target, parent)) == str(parent):
            return target.relative_to(parent)
        if sys.platform == "darwin":
            return _relative_to_alias(target, parent)
    except (OSError, ValueError):
        return None
    return None


def paths_overlap(a: str, b: str) -> bool:
    """Check containment in either direction, including aliases and missing descendants."""
    if any(not isinstance(p, str) or not p.strip() or has_control_chars(p) for p in (a, b)):
        return False
    try:
        ra, rb = (os.path.realpath(os.path.expanduser(p)) for p in (a, b))
        if os.path.commonpath((ra, rb)) in (ra, rb):
            return True
        left, right = Path(ra), Path(rb)
        if sys.platform == "darwin":
            return _relative_to_alias(left, right) is not None or _relative_to_alias(right, left) is not None
        short, long = sorted((left, right), key=lambda p: len(p.parts))
        return _same_path_or_missing_tail(short, Path(*long.parts[: len(short.parts)]))
    except (OSError, ValueError):
        return False


def normalize_allowed_roots(items: Iterable[Any]) -> tuple[list[str], bool]:
    """Return ordered canonical roots and validity. Never expose a partial allowlist."""
    if not isinstance(items, Iterable) or isinstance(items, (str, bytes, Mapping)):
        return [], False
    roots: dict[str, None] = {}
    for item in items:
        if not isinstance(item, str) or has_control_chars(item):
            return [], False
        value = item.strip()
        if not os.path.isabs(value) or ".." in Path(value).parts:
            return [], False
        try:
            value.encode("utf-8")
            root = os.path.realpath(value)
            root.encode("utf-8")
        except (OSError, ValueError):
            return [], False
        if has_control_chars(root):
            return [], False
        roots[root] = None
    return list(roots), True


def parse_allowed_roots_env(raw: str | None) -> tuple[list[str], bool]:
    """Validate GEMINI_BUS_ALLOWED_ROOTS, including that the result can round-trip through the environment."""
    if not isinstance(raw, str) or not raw.strip() or has_control_chars(raw):
        return [], False
    roots, valid = normalize_allowed_roots(raw.split(os.pathsep))
    if any(os.pathsep in root for root in roots):
        return [], False
    return roots, valid


def extract_quarantine_keys(entries: Iterable[Mapping[str, Any]]) -> set[str] | None:
    """Return all quarantine keys, distinguishing malformed state from an empty quarantine."""
    if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes, Mapping)):
        return None
    keys: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        key = entry.get("workspace_key")
        if key is None or key == "":
            key = entry.get("cwd")
        if not isinstance(key, str) or not key.strip() or has_control_chars(key):
            return None
        try:
            key.encode("utf-8")
        except UnicodeEncodeError:
            return None
        keys.add(key)
    return keys


def validate_quarantined_workspaces(raw: Any) -> list[dict[str, Any]] | None:
    """Validate a complete quarantine list while retaining each entry's metadata."""
    if not isinstance(raw, (list, tuple)) or extract_quarantine_keys(raw) is None:
        return None
    return list(raw)


def system_boot_epoch() -> float | None:
    """Return macOS boot time as Unix seconds when available."""
    if sys.platform != "darwin":
        return None
    import ctypes

    class Timeval(ctypes.Structure):
        _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int)]

    boot = Timeval()
    size = ctypes.c_size_t(ctypes.sizeof(boot))
    try:
        sysctl = ctypes.CDLL(None).sysctlbyname
        sysctl.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        sysctl.restype = ctypes.c_int
        if sysctl(b"kern.boottime", ctypes.byref(boot), ctypes.byref(size), None, 0) != 0:
            return None
    except (AttributeError, OSError, ctypes.ArgumentError):
        return None
    return boot.tv_sec + boot.tv_usec / 1_000_000


def compute_service_liveness(
    state: Mapping[str, Any] | None,
    *,
    max_age_sec: float = 90.0,
    future_skew_sec: float = 60.0,
    boot_epoch: float | None = None,
    check_boot: bool = True,
    now_utc: datetime | None = None,
) -> tuple[bool, float | None]:
    """Return heartbeat freshness and signed age, ignoring state from previous boots."""
    if not isinstance(state, Mapping) or not state:
        return False, None
    stamp = parse_iso_utc(state.get("heartbeat_at"))
    if stamp is None:
        return False, None
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = (now - stamp).total_seconds()
    fresh = -future_skew_sec <= age <= max_age_sec
    if check_boot:
        boot = system_boot_epoch() if boot_epoch is None else boot_epoch
        if boot is not None and stamp.timestamp() < boot - 5.0:
            fresh = False
    return fresh, round(age, 1)


def clamp_env_int(name: str, default: int, low: int, high: int, *, env_map: Mapping[str, str] | None = None) -> int:
    """Read an integer setting and clamp both configured and fallback values."""
    env = os.environ if env_map is None else env_map
    try:
        value = int(env.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


DEFAULT_MCP_DB_BUSY_TIMEOUT_MS = 2000


def mcp_db_busy_timeout_ms(
    env_var: str,
    remaining_seconds: float | None = None,
    *,
    env_map: Mapping[str, str] | None = None,
) -> int:
    """Return a bounded SQLite busy timeout in milliseconds for an MCP server call."""
    base_ms = clamp_env_int(env_var, DEFAULT_MCP_DB_BUSY_TIMEOUT_MS, 100, 5000, env_map=env_map)
    if remaining_seconds is None:
        return base_ms
    return max(100, min(base_ms, int(max(0.1, remaining_seconds) * 1000)))


def none_to(default: _T) -> BeforeValidator:
    """Pydantic BeforeValidator coercing explicit JSON null to default without emitting anyOf."""
    return BeforeValidator(lambda v: default if v is None else v)


def is_db_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def db_busy_response(action: str, list_tool: str = "list_tasks") -> dict[str, Any]:
    return {
        "error": "db_busy",
        "retryable": True,
        "message": (
            f"SQLite queue is temporarily busy during {action}. "
            f"Call {list_tool}(cwd=...) before retrying commands with side effects "
            "(or retry with the same request_id)."
        ),
    }


def is_version_compatible(bridge_ver: str, worker_ver: Any) -> bool:
    """Check major-version compatibility between MCP bridge and worker/daemon."""
    if not isinstance(worker_ver, str) or not worker_ver.strip():
        return False
    try:
        return int(bridge_ver.split(".", 1)[0]) == int(worker_ver.strip().split(".", 1)[0])
    except ValueError:
        return False


def expand_darwin_system_alias(root_fd: int, parts: tuple[str, ...]) -> tuple[str, ...]:
    """Expand macOS SIP-protected root symlinks (/var, /tmp, /etc -> /private/...) via pinned root_fd."""
    if sys.platform != "darwin" or not parts or parts[0] not in ("var", "tmp", "etc"):
        return parts
    alias = parts[0]
    try:
        info = os.lstat(alias, dir_fd=root_fd)
        if (
            stat.S_ISLNK(info.st_mode)
            and info.st_uid == 0
            and not (info.st_mode & 0o022)
            and os.readlink(alias, dir_fd=root_fd) == f"private/{alias}"
        ):
            return ("private", *parts)
    except OSError:
        pass
    return parts


@contextmanager
def _directory_fd(path: Path, *, create: bool = False, dir_fd: int | None = None) -> Iterator[int]:
    """Pin each directory in turn so a symlink cannot redirect a later open or mkdir."""
    if ".." in path.parts or (dir_fd is not None and path.is_absolute()):
        raise OSError(f"Refusing directory traversal: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags, dir_fd=dir_fd)
    try:
        parts = expand_darwin_system_alias(fd, path.parts[1:]) if path.is_absolute() else path.parts
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass  # A concurrent creator must pass the same no-follow open.
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _tighten_private_dir(fd: int, path: Path, *, reject_group_world_writable: bool = False) -> None:
    if path.is_absolute() and path.parent == path:
        raise OSError(f"Refusing root directory: {path}")
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError(f"Refusing directory not owned by current user: {path}")
    if reject_group_world_writable and info.st_mode & 0o022:
        raise OSError(f"Refusing group/world-writable directory: {path}")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.fchmod(fd, 0o700)


def ensure_private_dir(path: Path) -> Path:
    """Create private components and tighten only the owned target directory."""
    with _directory_fd(path, create=True) as fd:
        _tighten_private_dir(fd, path)
    return path


def _check_regular(info: os.stat_result, path: Path, *, reject_group_world_writable: bool = False) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Refusing non-regular file: {path}")
    if info.st_nlink != 1:
        raise OSError(f"Refusing hardlinked or unlinked file: {path}")
    if info.st_uid != os.geteuid():
        raise OSError(f"Refusing file not owned by current user: {path}")
    if reject_group_world_writable and info.st_mode & 0o022:
        raise OSError(f"Refusing group/world-writable file: {path}")


def _open_private_file(
    path: Path, *, create: bool = False, tighten: bool = False, parent_fd: int | None = None
) -> int:
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
    with _directory_fd(path.parent) if parent_fd is None else nullcontext(parent_fd) as parent:
        fd = os.open(path.name, flags, 0o600, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not create and info.st_nlink == 0:
            raise FileNotFoundError(path)
        _check_regular(info, path)
        if tighten:
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def ensure_private_file(path: Path, *, create: bool = False) -> None:
    """Restrict an owned, singly linked regular file without following symlinks."""
    try:
        fd = _open_private_file(path, create=create, tighten=True)
    except FileNotFoundError:
        if create:
            raise
        return
    os.close(fd)


_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def ensure_sqlite_files_private(
    db_path: Path,
    *,
    lock: threading.RLock | threading.Lock,
    sidecars: tuple[str, ...] = _SQLITE_SIDECARS,
) -> None:
    """Tighten existing SQLite files, preserving POSIX locks on already-private inodes."""
    with lock, ExitStack() as stack:
        try:
            parent = stack.enter_context(_directory_fd(db_path.parent))
        except FileNotFoundError:
            return
        for suffix in ("", *sidecars):
            path = db_path.with_name(db_path.name + suffix)
            try:
                info = os.lstat(path.name, dir_fd=parent)
                if stat.S_ISREG(info.st_mode) and not info.st_nlink:
                    continue
                _check_regular(info, path)
                # Closing any fd for an already-private inode would drop SQLite's byte-range locks.
                if stat.S_IMODE(info.st_mode) == 0o600:
                    continue
                fd = _open_private_file(path, tighten=True, parent_fd=parent)
            except FileNotFoundError:
                continue  # A sidecar may disappear between lstat and open.
            os.close(fd)


def read_private_json(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> dict[str, Any] | None:
    """Read one bounded JSON object without creating or repairing state."""
    for attempt in range(2):
        try:
            fd = _open_private_file(path)
        except FileNotFoundError:
            if attempt == 0 and os.path.lexists(path):
                continue
            return None
        except OSError:
            return None
        try:
            try:
                size = os.fstat(fd).st_size
                if size > max_bytes:
                    return None
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(max_bytes + 1)
            finally:
                os.close(fd)
            if len(raw) != size or len(raw) > max_bytes:
                return None
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, RecursionError):
            return None
    return None


def write_private_json(path: Path, payload: Mapping[str, Any], *, indent: int | None = None) -> Path:
    """Atomically replace a private state file after flushing its complete contents."""
    with _directory_fd(path.parent, create=True) as dfd:
        _tighten_private_dir(dfd, path.parent)
        with suppress(FileNotFoundError):
            _check_regular(os.lstat(path.name, dir_fd=dfd), path)
        tmp_name = f".{path.name}-{secrets.token_hex(8)}"
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
        fd = os.open(tmp_name, flags, 0o600, dir_fd=dfd)
        try:
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                    stream.write(dumps_utf8(dict(payload), indent=indent))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=dfd)
            raise
    return path


def _valid_basename(name: str) -> bool:
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and not has_control_chars(name)
        and Path(name).name == name
    )


def prune_private_files_in_dir(
    directory: Path,
    names: Iterable[str],
    *,
    dry_run: bool = False,
    skip_unsafe: bool = True,
) -> tuple[int, int]:
    """Count or remove owned regular files from a pinned, owned directory.

    Return (count, bytes). Skip missing entries. Invalid basenames raise ValueError.
    Unsafe directories raise OSError; unsafe file entries are skipped when skip_unsafe
    is True and raise OSError otherwise. Earlier successful removals are not rolled back.
    """
    if isinstance(names, (str, bytes)):
        raise ValueError("Expected an iterable of filenames")
    removed = 0
    freed_bytes = 0
    with ExitStack() as stack:
        try:
            dir_fd = stack.enter_context(_directory_fd(directory))
        except FileNotFoundError:
            return 0, 0
        if os.fstat(dir_fd).st_uid != os.geteuid():
            raise OSError(f"Refusing directory not owned by current user: {directory}")
        for name in names:
            if not _valid_basename(name):
                raise ValueError(f"Invalid filename: {name!r}")
            try:
                info = os.lstat(name, dir_fd=dir_fd)
                _check_regular(info, directory / name)
                if not dry_run:
                    os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            except OSError:
                if skip_unsafe:
                    continue
                raise
            removed += 1
            freed_bytes += info.st_size
    return removed, freed_bytes


def unlink_private_files_in_dir(
    directory: Path,
    names: Iterable[str],
    *,
    dry_run: bool = False,
    skip_unsafe: bool = False,
) -> int:
    """Remove owned regular files from a pinned, owned directory.

    Skip missing entries. Invalid basenames raise ValueError and unsafe files raise
    OSError unless skip_unsafe is True. Earlier successful removals are not rolled back.
    """
    removed, _ = prune_private_files_in_dir(directory, names, dry_run=dry_run, skip_unsafe=skip_unsafe)
    return removed


def consume_private_sentinel(directory: Path, name: str) -> bool:
    """Consume a private regular sentinel, returning False for missing or unsafe entries."""
    try:
        return unlink_private_files_in_dir(directory, (name,)) == 1
    except (OSError, ValueError):
        return False


def acquire_exclusive_lock(path: Path, *, label: str = "service") -> IO[str]:
    """Acquire a non-blocking PID lock. Closing the returned stream releases it."""
    ensure_private_dir(path.parent)
    fd = _open_private_file(path, create=True, tighten=True)
    stream: IO[str] | None = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another {label} holds {path}") from exc
        stream = os.fdopen(fd, "r+", encoding="utf-8")
        stream.truncate(0)
        stream.write(f"{os.getpid()}\n")
        stream.flush()
        return stream
    except BaseException:
        if stream is None:
            os.close(fd)
        else:
            stream.close()
        raise


class SnapshotConnection(sqlite3.Connection):
    """An in-memory snapshot retaining the original on-disk journal mode."""

    source_journal_mode: str


def enable_sqlite_wal(conn: sqlite3.Connection, *, busy_timeout_ms: int) -> None:
    """Retry only journal-mode negotiation, including SQLITE_BUSY without a busy callback."""
    deadline = time.monotonic() + busy_timeout_ms / 1000
    # A longer connection timeout must not block a single attempt past our deadline.
    previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    if previous:
        conn.execute("PRAGMA busy_timeout=0")
    try:
        while True:
            try:
                if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                    return
                if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
                    raise sqlite3.OperationalError("Could not enable WAL")
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - time.monotonic()
                code = getattr(exc, "sqlite_errorcode", 0)
                if remaining <= 0 or (code & 0xFF != sqlite3.SQLITE_BUSY and not is_db_busy_error(exc)):
                    raise
                time.sleep(min(0.01, remaining))
    finally:
        if previous:
            conn.execute(f"PRAGMA busy_timeout={previous}")


def _sqlite_signature(info: os.stat_result, path: Path) -> tuple[int, ...]:
    _check_regular(info, path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _copy_sqlite_file(path: Path, dest: Path, parent: int, expected: tuple[int, ...], cleanup: ExitStack) -> bool:
    """Return False if the opened inode does not match the sampled directory entry."""
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if not info.st_nlink or _sqlite_signature(info, path) != expected:
            return False
        with os.fdopen(fd, "rb", closefd=False) as src:
            dst_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                cleanup.callback(dest.unlink, missing_ok=True)
                os.fchmod(dst_fd, 0o600)
                with os.fdopen(dst_fd, "wb", closefd=False) as dst:
                    shutil.copyfileobj(src, dst)
                    if dst.tell() != expected[2]:
                        return False
            finally:
                os.close(dst_fd)
        info = os.fstat(fd)
        return bool(info.st_nlink) and _sqlite_signature(info, path) == expected
    finally:
        os.close(fd)


def _darwin_clonefileat() -> Any:
    if sys.platform != "darwin":
        return None
    import ctypes

    clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefileat", None)
    if clone is not None:
        clone.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        clone.restype = ctypes.c_int
    return clone


def _clone_sqlite_file(
    clone: Any, path: Path, dest: Path, parent: int, expected: tuple[int, ...], cleanup: ExitStack
) -> bool | None:
    """Try APFS copy-on-write clone without opening source.

    Returns True on match, False on transient mismatch, None when clonefileat is unsupported.
    """
    import ctypes

    at_fdcwd, clone_nofollow = -2, 1
    if clone(parent, os.fsencode(path.name), at_fdcwd, os.fsencode(dest), clone_nofollow) != 0:
        err = ctypes.get_errno()
        if err in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
            return None
        if err == errno.ENOENT:
            return False
        raise OSError(err, os.strerror(err), str(dest if err == errno.EEXIST else path))
    info = dest.lstat()
    if stat.S_ISDIR(info.st_mode):
        cleanup.callback(shutil.rmtree, dest)
    else:
        cleanup.callback(dest.unlink, missing_ok=True)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"Unsafe SQLite clone: {dest}")
    if stat.S_IMODE(info.st_mode) != 0o600:
        fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                raise OSError(f"Unsafe SQLite clone: {dest}")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    return info.st_size == expected[2]


def _try_clone_pair(
    clone: Any,
    source: Path,
    wal_source: Path,
    snapshot: Path,
    snapshot_wal: Path,
    parent: int,
    db: tuple[int, ...],
    wal: tuple[int, ...] | None,
    cleanup: ExitStack,
) -> bool | None:
    db_ok = _clone_sqlite_file(clone, source, snapshot, parent, db, cleanup)
    if db_ok is not True:
        return db_ok
    if wal is None:
        return True
    return _clone_sqlite_file(clone, wal_source, snapshot_wal, parent, wal, cleanup)


def copy_sqlite_files(source: Path, snapshot: Path, *, busy_timeout_ms: int) -> None:
    """Copy a stable database/WAL pair to a fresh destination. SQLite rebuilds its own SHM."""
    suffixes = ("", "-wal", "-journal", "-shm")
    paths = [source.with_name(source.name + suffix) for suffix in suffixes]
    snapshot_wal = snapshot.with_name(snapshot.name + "-wal")
    for suffix in ("-wal", "-journal", "-shm"):
        if os.path.lexists(f"{snapshot}{suffix}"):
            raise FileExistsError(f"Refusing stale SQLite snapshot sidecar: {snapshot}{suffix}")
    deadline = time.monotonic() + busy_timeout_ms / 1000
    delay = 0.01
    clone = _darwin_clonefileat()
    with _directory_fd(source.parent) as parent:

        def signatures() -> list[tuple[int, ...] | None]:
            result = []
            for suffix, path in zip(suffixes, paths, strict=True):
                try:
                    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    result.append(None)
                else:
                    if suffix and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
                        # A closing writer can unlink its WAL/SHM during the directory lookup.
                        raise BlockingIOError(f"SQLite sidecar disappeared: {path.name}")
                    result.append(_sqlite_signature(info, path))
            return result

        while True:
            try:
                before = signatures()
                db, wal, journal, _ = before
                if db is None:
                    raise FileNotFoundError(source)
                if journal and journal[2]:
                    reason = "active rollback journal during read-only snapshot"
                else:
                    reason = "SQLite files changed during read-only snapshot"
                    if clone is not None:
                        with ExitStack() as cleanup:
                            cloned = _try_clone_pair(
                                clone, source, paths[1], snapshot, snapshot_wal, parent, db, wal, cleanup
                            )
                            if cloned is None:
                                clone = None
                            elif cloned and before == signatures():
                                cleanup.pop_all()
                                return
                    if clone is None:
                        with ExitStack() as cleanup:
                            if (
                                _copy_sqlite_file(source, snapshot, parent, db, cleanup)
                                and (wal is None or _copy_sqlite_file(paths[1], snapshot_wal, parent, wal, cleanup))
                                and before == signatures()
                            ):
                                cleanup.pop_all()
                                return
            except BlockingIOError as exc:
                reason = str(exc)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise sqlite3.OperationalError(f"database is busy: {reason}")
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 0.05)


def _verify_snapshot_subdirs(parent: int, verify_subdirs: Iterable[str]) -> None:
    for subdir in verify_subdirs:
        if not _valid_basename(subdir):
            raise ValueError(f"Invalid subdirectory name: {subdir!r}")
        try:
            info = os.lstat(subdir, dir_fd=parent)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise OSError(f"Refusing symlinked {subdir} directory")


def _open_readonly_snapshot_conn(snapshot: Path, timeout_ms: int) -> sqlite3.Connection:
    conn = sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA query_only = ON")
        return conn
    except BaseException:
        conn.close()
        raise


def clone_sqlite_snapshot(
    source: Path,
    snapshot: Path,
    *,
    verify_subdirs: Iterable[str] = (),
) -> bool:
    """Clone a stable DB/WAL pair on APFS without opening the live SQLite files.

    Returns True on a consistent clone, False when APFS clonefileat is unavailable or
    unsupported, and raises BlockingIOError on transient contention for caller retries.
    """
    clone = _darwin_clonefileat()
    if clone is None:
        return False
    for suffix in _SQLITE_SIDECARS:
        if os.path.lexists(f"{snapshot}{suffix}"):
            raise FileExistsError(f"Refusing stale SQLite snapshot sidecar: {snapshot}{suffix}")
    try:
        with _directory_fd(source.parent) as parent, ExitStack() as cleanup:
            if os.fstat(parent).st_uid != os.geteuid():
                raise OSError(f"Refusing directory not owned by current user: {source.parent}")
            _verify_snapshot_subdirs(parent, verify_subdirs)

            def signatures() -> dict[str, tuple[int, ...]]:
                result: dict[str, tuple[int, ...]] = {}
                for suffix in ("", *_SQLITE_SIDECARS):
                    name = source.name + suffix
                    try:
                        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        if not suffix:
                            raise
                        continue
                    if suffix and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
                        # A closing writer can unlink its WAL/SHM during the directory lookup.
                        raise BlockingIOError(f"SQLite sidecar disappeared: {name}")
                    result[suffix] = _sqlite_signature(info, source.with_name(name))
                return result

            before = signatures()
            if "-journal" in before and before["-journal"][2]:
                raise BlockingIOError("active rollback journal")
            try:
                cloned = _try_clone_pair(
                    clone,
                    source,
                    source.with_name(source.name + "-wal"),
                    snapshot,
                    snapshot.with_name(snapshot.name + "-wal"),
                    parent,
                    before[""],
                    before.get("-wal"),
                    cleanup,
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
    except FileNotFoundError as exc:
        raise FileNotFoundError(source) from exc


@contextmanager
def open_sqlite_snapshot_readonly(
    path: Path,
    *,
    busy_timeout_ms: int,
    verify_dirs: Iterable[Path] = (),
    verify_subdirs: Iterable[str] = (),
    tmp_prefix: str = "mcp-query-",
) -> Iterator[sqlite3.Connection]:
    """Yield a direct read-only SQLite connection on a temporary snapshot without :memory: backup."""
    timeout = max(0, int(busy_timeout_ms))
    for directory in verify_dirs:
        with suppress(FileNotFoundError), _directory_fd(directory):
            pass
    if sys.platform == "darwin":
        deadline = time.monotonic() + timeout / 1000
        while True:
            with tempfile.TemporaryDirectory(prefix=tmp_prefix) as tmp:
                snapshot = Path(tmp) / path.name
                try:
                    cloned = clone_sqlite_snapshot(path, snapshot, verify_subdirs=verify_subdirs)
                except BlockingIOError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise sqlite3.OperationalError(f"database is busy: {exc}") from exc
                    time.sleep(min(0.005, remaining))
                    continue
                if not cloned:
                    break
                with closing(_open_readonly_snapshot_conn(snapshot, timeout)) as conn:
                    yield conn
                return
    try:
        with _directory_fd(path.parent) as parent:
            if os.fstat(parent).st_uid != os.geteuid():
                raise OSError(f"Refusing directory not owned by current user: {path.parent}")
            _verify_snapshot_subdirs(parent, verify_subdirs)
            info = os.lstat(path.name, dir_fd=parent)
    except FileNotFoundError as exc:
        raise FileNotFoundError(path) from exc
    _check_regular(info, path)
    with tempfile.TemporaryDirectory(prefix=tmp_prefix) as tmp:
        snapshot = Path(tmp) / path.name
        copy_sqlite_files(path, snapshot, busy_timeout_ms=timeout)
        with closing(_open_readonly_snapshot_conn(snapshot, timeout)) as conn:
            yield conn


def connect_sqlite_readonly(
    path: Path, *, busy_timeout_ms: int, verify_dirs: Iterable[Path] = ()
) -> SnapshotConnection:
    """Never let SQLite open live state, even read-only opens can modify its WAL index."""
    for directory in verify_dirs:
        with suppress(FileNotFoundError), _directory_fd(directory):
            pass
    try:
        with _directory_fd(path.parent) as parent:
            info = os.lstat(path.name, dir_fd=parent)
    except FileNotFoundError as exc:
        raise FileNotFoundError(path) from exc
    _check_regular(info, path)

    memory = None
    try:
        with tempfile.TemporaryDirectory(prefix="mcp-readonly-") as tmp:
            snapshot = Path(tmp) / path.name
            copy_sqlite_files(path, snapshot, busy_timeout_ms=busy_timeout_ms)
            with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as disk:
                disk.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
                disk.execute("PRAGMA query_only = ON")
                memory = sqlite3.connect(":memory:", isolation_level=None, factory=SnapshotConnection)
                memory.source_journal_mode = disk.execute("PRAGMA journal_mode").fetchone()[0]
                disk.backup(memory)
                memory.row_factory = sqlite3.Row
                memory.execute("PRAGMA query_only = ON")
        return memory
    except BaseException:
        if memory is not None:
            memory.close()
        raise


DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3


def _assert_safe_regular_or_missing(logs_fd: int, name: str, path: Path) -> bool:
    """Return True if regular private file exists, False if missing, else raise OSError."""
    try:
        st = os.lstat(name, dir_fd=logs_fd)
    except FileNotFoundError:
        return False
    _check_regular(st, path, reject_group_world_writable=True)
    return True


class SafePrivateFileHandler(logging.FileHandler):
    """Append-only rotating private file handler refusing symlinks, unsafe parents, and non-regular files."""

    def __init__(
        self,
        logs_dir: Path,
        filename: str,
        *,
        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    ) -> None:
        if not _valid_basename(filename):
            raise ValueError(f"Invalid log filename: {filename!r}")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError(f"Invalid max_bytes: {max_bytes!r}")
        if isinstance(backup_count, bool) or not isinstance(backup_count, int) or backup_count < 0:
            raise ValueError(f"Invalid backup_count: {backup_count!r}")
        self._logs_dir = Path(os.path.abspath(os.path.expanduser(str(logs_dir))))
        self._filename = filename
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        target = self._logs_dir / filename
        super().__init__(str(target), mode="a", encoding="utf-8", delay=False)

    @contextmanager
    def _validated_logs_fd(self) -> Iterator[int]:
        parent = self._logs_dir.parent
        with _directory_fd(parent, create=True) as parent_fd:
            _tighten_private_dir(parent_fd, parent, reject_group_world_writable=True)
            with _directory_fd(Path(self._logs_dir.name), create=True, dir_fd=parent_fd) as logs_fd:
                _tighten_private_dir(logs_fd, self._logs_dir, reject_group_world_writable=True)
                yield logs_fd

    def _open(self) -> Any:
        with self._validated_logs_fd() as logs_fd:
            return self._open_stream(logs_fd)

    def _open_stream(self, logs_fd: int) -> Any:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self._filename, flags, 0o600, dir_fd=logs_fd)
        try:
            _check_regular(os.fstat(fd), Path(self.baseFilename), reject_group_world_writable=True)
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, "a", encoding=self.encoding or "utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _current_log_stat(self, logs_fd: int) -> os.stat_result | None:
        if self.stream is None:
            return None
        try:
            current = os.lstat(self._filename, dir_fd=logs_fd)
        except FileNotFoundError:
            return None
        opened = os.fstat(self.stream.fileno())
        if not os.path.samestat(current, opened):
            return None
        _check_regular(opened, Path(self.baseFilename), reject_group_world_writable=True)
        return opened

    def _reopen(self, logs_fd: int) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.stream = self._open_stream(logs_fd)

    def _should_rollover(self, size: int, msg_bytes: int) -> bool:
        return self._max_bytes > 0 and size > 0 and size + msg_bytes >= self._max_bytes

    def _rollover(self, logs_fd: int | None = None, *, msg_bytes: int = 0) -> None:
        with self._validated_logs_fd() if logs_fd is None else nullcontext(logs_fd) as logs_fd:
            # Upgrading a shared flock can drop it first. Another process may have
            # rotated the file or truncated it while we waited for exclusivity.
            fcntl.flock(logs_fd, fcntl.LOCK_EX)
            current = self._current_log_stat(logs_fd)
            if current is None:
                self._reopen(logs_fd)
                current = os.fstat(self.stream.fileno())
            if not self._should_rollover(current.st_size, msg_bytes):
                return
            if self._backup_count > 0:
                for idx in range(self._backup_count - 1, 0, -1):
                    src = f"{self._filename}.{idx}"
                    dst = f"{self._filename}.{idx + 1}"
                    if _assert_safe_regular_or_missing(logs_fd, src, self._logs_dir / src):
                        _assert_safe_regular_or_missing(logs_fd, dst, self._logs_dir / dst)
                        os.replace(src, dst, src_dir_fd=logs_fd, dst_dir_fd=logs_fd)
                if _assert_safe_regular_or_missing(logs_fd, self._filename, self._logs_dir / self._filename):
                    dst = f"{self._filename}.1"
                    _assert_safe_regular_or_missing(logs_fd, dst, self._logs_dir / dst)
                    os.replace(self._filename, dst, src_dir_fd=logs_fd, dst_dir_fd=logs_fd)
            else:
                if _assert_safe_regular_or_missing(logs_fd, self._filename, self._logs_dir / self._filename):
                    os.unlink(self._filename, dir_fd=logs_fd)
            self._reopen(logs_fd)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record) + self.terminator
            encoded = message.encode(self.encoding, errors="replace")
            message = encoded.decode(self.encoding)
            msg_bytes = len(encoded) if self._max_bytes else 0
            with self._validated_logs_fd() as logs_fd:
                # Pin the directory entry through the write, even with rotation disabled.
                fcntl.flock(logs_fd, fcntl.LOCK_SH)
                current = self._current_log_stat(logs_fd)
                if current is None:
                    self._reopen(logs_fd)
                    current = os.fstat(self.stream.fileno())
                if self._should_rollover(current.st_size, msg_bytes):
                    self._rollover(logs_fd, msg_bytes=msg_bytes)
                self.stream.write(message)
                self.flush()
        except Exception:
            self.handleError(record)


def _configure_logging(
    *,
    tag: str,
    logger_name: str,
    get_logs_dir: Callable[[], Path],
    filename: str,
    mcp: bool,
    attach_file: bool,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> None:
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    handlers: list[logging.Handler] = [stderr_handler]
    skip_warning: str | None = None
    if attach_file:
        try:
            file_handler = SafePrivateFileHandler(
                get_logs_dir(), filename, max_bytes=max_bytes, backup_count=backup_count
            )
            file_handler.setLevel(logging.INFO)
            handlers.append(file_handler)
        except OSError as exc:
            skip_warning = f"Skipping {'MCP' if mcp else 'service'} log file: {exc}"
    logging.basicConfig(
        level=logging.INFO,
        handlers=handlers,
        format=f"%(asctime)s [{tag}] %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    if mcp:
        logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.WARNING)
        logging.getLogger("mcp.server.fastmcp").setLevel(logging.WARNING)
    if skip_warning:
        logging.getLogger(logger_name).warning("%s", skip_warning)


def configure_service_logging(
    *,
    tag: str,
    logger_name: str,
    get_logs_dir: Callable[[], Path],
    filename: str,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> None:
    """Configure stderr (WARNING+) + rotating private file logging (INFO+) for a background service."""
    _configure_logging(
        tag=tag,
        logger_name=logger_name,
        get_logs_dir=get_logs_dir,
        filename=filename,
        mcp=False,
        attach_file=True,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def configure_mcp_logging(
    *,
    tag: str,
    logger_name: str,
    get_logs_dir: Callable[[], Path],
    filename: str,
    attach_file: bool = False,
) -> None:
    """Configure stderr + optional rotating private file logging for a stdio FastMCP server."""
    _configure_logging(
        tag=tag,
        logger_name=logger_name,
        get_logs_dir=get_logs_dir,
        filename=filename,
        mcp=True,
        attach_file=attach_file,
    )
