"""Northbound dispatch, host workspace and single-use tool approval checks."""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
from collections import deque
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from gemini_subagent.mcp_common import (
    compute_service_liveness,
    extract_quarantine_keys,
    fold_path,
    has_control_chars,
    normalize_allowed_roots,
    parse_allowed_roots_env,
    paths_overlap,
    relative_to_parent,
)

READONLY_GEMINI_BUS_TOOLS = frozenset({"get_task_status", "read_task_output", "list_tasks", "get_host_info"})
MUTATING_GEMINI_BUS_TOOLS = frozenset({"cancel_task", "run_host_command"})
GEMINI_BUS_HOST_TOOLS = READONLY_GEMINI_BUS_TOOLS | MUTATING_GEMINI_BUS_TOOLS
VALID_APPROVAL_POLICIES = ("deny", "readonly_gemini_bus", "allowlist")
REQUEST_MODES = ("deny", "readonly_only", "allow_host_commands")
_SERVER_PREFIX = re.compile(r"^(?:mcp__gemini[-_]bus__|gemini[-_ ]bus\s*[:/])")
_LEADING_TRIM = re.compile(r"^[\s\"'‘’“”「」『』`]+")
_LEADING_TRIM_Q = re.compile(r"^[\s\"'‘’“”「」『』`?？]+")
_TRAILING_TRIM = re.compile(r"[\s\"'‘’“”「」『』`?？]+$")
_TRAILING_TRIM_NO_Q = re.compile(r"[\s\"'‘’“”「」『』`]+$")
BROAD_MOUNTS = {
    "/",
    "/users",
    "/volumes",
    "/tmp",
    "/private/tmp",
    "/system/volumes/data",
    "/system/volumes/data/users",
    "/system/volumes/data/volumes",
    "/system/volumes/data/private/tmp",
}
_USE_HOST_QUARANTINE = object()
_MAX_SKILL_SCAN_BYTES = 256 * 1024
_MAX_SKILL_SCAN_DEPTH = 16
_MAX_SKILL_SCAN_DIRS = 256
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_LOGGER = logging.getLogger(__name__)


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER)


def is_host_prefixed_tool(raw_name: str) -> bool:
    if not isinstance(raw_name, str) or has_control_chars(raw_name):
        return False
    name = _ascii_lower(_TRAILING_TRIM.sub("", _LEADING_TRIM_Q.sub("", raw_name)))
    return bool(_SERVER_PREFIX.match(name))


def canonicalize_tool_name(raw_name: str) -> str:
    if not isinstance(raw_name, str):
        raise ValueError("Tool name must be a string")
    if has_control_chars(raw_name):
        raise ValueError("Tool name must not contain control characters")
    name = _ascii_lower(_TRAILING_TRIM.sub("", _LEADING_TRIM.sub("", raw_name)))
    name = _SERVER_PREFIX.sub("", name)
    name = _TRAILING_TRIM_NO_Q.sub("", _LEADING_TRIM.sub("", name))
    if not name:
        raise ValueError("Tool name must not be empty")
    return re.sub(r"[\s-]+", "_", name)


def is_dispatch_allowed(env_map: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env_map is None else env_map
    return env.get("SUBAGENT_ALLOW_DISPATCH", "1").strip().lower() not in {"", "0", "false", "no", "off"}


def parse_tool_allowlist(names: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    tools = set()
    raw = []
    for name in names:
        if not isinstance(name, str) or has_control_chars(name) or any(ch in name for ch in "*?？[]"):
            continue
        name = name.strip()
        try:
            tools.add(canonicalize_tool_name(name))
        except ValueError:
            continue
        raw.append(name)
    return frozenset(tools), tuple(raw)


def get_approval_policy_config(env_map: Mapping[str, str] | None = None) -> dict:
    env = os.environ if env_map is None else env_map
    policy = env.get("SUBAGENT_TOOL_APPROVAL_POLICY", "deny").strip()
    if policy not in VALID_APPROVAL_POLICIES:
        policy = "deny"
    allowlist, raw_allowlist = parse_tool_allowlist(env.get("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "").split(","))
    try:
        cap = max(0, int(env.get("SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN", "20")))
    except ValueError:
        cap = 0
    return {"policy": policy, "allowlist": allowlist, "raw_allowlist": raw_allowlist, "max_approvals": cap}


def resolve_daemon_security_state(
    daemon: Mapping[str, Any] | None,
    *,
    daemon_alive: bool,
    env_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve dispatch and approval limits without trusting an offline daemon's state."""
    env_cfg = get_approval_policy_config(env_map)
    live = daemon if daemon_alive and daemon is not None else {}
    policy = live.get("tool_approval_policy", env_cfg["policy"])
    cap = live.get("max_auto_approvals_per_run", env_cfg["max_approvals"])
    if policy == "readonly_gemini_bus":
        allowlist = READONLY_GEMINI_BUS_TOOLS
        raw_allowlist = tuple(sorted(allowlist))
    elif policy == "allowlist":
        if "tool_approval_policy" in live:
            names = live.get("tool_approval_allowlist")
            allowlist, raw_allowlist = parse_tool_allowlist(names if isinstance(names, (list, tuple)) else ())
        else:
            allowlist, raw_allowlist = env_cfg["allowlist"], env_cfg["raw_allowlist"]
    else:
        policy, allowlist, raw_allowlist = "deny", frozenset(), ()
    return {
        "allow_dispatch": is_dispatch_allowed(env_map) and live.get("allow_dispatch", True) is True,
        "policy": policy,
        "allowlist": allowlist,
        "raw_allowlist": raw_allowlist,
        "max_approvals": cap if type(cap) is int and cap >= 0 else 0,
    }


def compute_effective_approval_tools(
    daemon_policy: str,
    daemon_allowlist: Iterable[str],
    request_mode: str,
    *,
    host_commands: bool = True,
) -> tuple[frozenset[str], str]:
    if request_mode not in ("readonly_only", "allow_host_commands"):
        return frozenset(), "deny"
    if daemon_policy == "readonly_gemini_bus":
        if not host_commands:
            return frozenset(), "deny"
        return READONLY_GEMINI_BUS_TOOLS, daemon_policy
    if daemon_policy == "allowlist":
        tools, _ = parse_tool_allowlist(
            name for name in daemon_allowlist if host_commands or not is_host_prefixed_tool(name)
        )
        if not host_commands:
            tools -= GEMINI_BUS_HOST_TOOLS
        if request_mode == "readonly_only":
            tools &= READONLY_GEMINI_BUS_TOOLS
        return tools, "allowlist" if tools else "deny"
    return frozenset(), "deny"


def evaluate_tool_approval(
    raw_tool_name: str,
    *,
    daemon_policy: str,
    daemon_allowlist: Iterable[str],
    request_mode: str,
    approvals_so_far: int,
    max_approvals: int,
    host_worker_alive: bool,
    workspace_quarantined: bool,
    host_commands: bool = True,
) -> dict:
    allowlist = tuple(daemon_allowlist)
    tools, _ = compute_effective_approval_tools(
        daemon_policy, allowlist, request_mode, host_commands=host_commands
    )
    non_host_tools, _ = compute_effective_approval_tools(
        daemon_policy, allowlist, request_mode, host_commands=False
    )
    try:
        name = canonicalize_tool_name(raw_tool_name)
    except ValueError:
        name = ""
    host_scoped_only = bool(name) and name in tools and name not in non_host_tools
    host_tool = name in GEMINI_BUS_HOST_TOOLS or is_host_prefixed_tool(raw_tool_name) or host_scoped_only
    if (
        name not in tools
        or (host_tool and not host_commands)
        or (host_scoped_only and name not in GEMINI_BUS_HOST_TOOLS and not is_host_prefixed_tool(raw_tool_name))
    ):
        reason = "tool_not_allowed"
    elif not 0 <= approvals_so_far < max_approvals:
        reason = "approval_limit_reached"
    elif host_tool and not host_worker_alive:
        reason = "host_worker_offline"
    elif host_tool and workspace_quarantined:
        reason = "workspace_quarantined"
    else:
        reason = "allowed"
    allowed = reason == "allowed"
    return {"allowed": allowed, "canonical_tool": name, "decision": "allow" if allowed else "deny", "reason": reason}


def _absolute_path(value: str) -> str | None:
    if not isinstance(value, str) or has_control_chars(value) or not os.path.isabs(value):
        return None
    try:
        value.encode("utf-8")
        real = os.path.realpath(value)
        real.encode("utf-8")
    except (OSError, ValueError):
        return None
    return None if has_control_chars(real) else real


def parse_allowed_roots_checked(raw: Any) -> tuple[list[str], bool]:
    """Return canonical worker roots and validity. Unconfigured roots are valid but empty."""
    if raw is None or raw == "":
        return [], True
    if isinstance(raw, str):
        return parse_allowed_roots_env(raw)
    if isinstance(raw, (list, tuple)):
        return normalize_allowed_roots(raw)
    return [], False


def _parse_allowed_roots(raw: object) -> tuple[list[str], bool]:
    """Preserve the legacy malformed-configuration flag."""
    roots, valid = parse_allowed_roots_checked(raw)
    return roots, not valid


def parse_allowed_roots(raw: object) -> list[str]:
    return parse_allowed_roots_checked(raw)[0]


def _deepest_parent(target: str, paths: Iterable[str]) -> str | None:
    # Inputs are canonical. Firmlinks can add components to the parent's spelling.
    matches = ((len(tail.parts), path) for path in paths if (tail := relative_to_parent(target, path)) is not None)
    return min(matches, key=lambda pair: pair[0], default=(0, None))[1]


def evaluate_dual_allowlist(
    target_cwd: str,
    *,
    connected_folders: list[str],
    host_state: dict | None,
    host_commands: bool = True,
    allow_unrestricted_roots: bool = False,
    quarantined_workspaces: object = _USE_HOST_QUARANTINE,
) -> dict:
    target = _absolute_path(target_cwd)
    result = {
        "ok": False,
        "error": None,
        "message": None,
        "target_dir": target or target_cwd,
        "mount_dir": None,
        "matched_allowed_root": None,
        "host_commands_ready": False,
    }
    if not target or not os.path.isdir(target_cwd) or not os.path.isdir(target):
        return {**result, "error": "invalid_cwd", "message": "cwd must be an absolute, existing directory."}
    mounts = (
        real
        for folder in connected_folders
        if (real := _absolute_path(folder)) and real.casefold() not in BROAD_MOUNTS and os.path.isdir(folder)
    )
    mount = _deepest_parent(target, mounts)
    if not mount:
        return {**result, "error": "dir_not_connected", "message": "No eligible connected folder contains cwd."}
    result["mount_dir"] = mount

    # Even app-only requests need an accurate readiness signal for later tool approvals.
    state = host_state or {}
    roots, valid_roots = parse_allowed_roots_checked(state.get("allowed_roots"))
    matched = _deepest_parent(target, roots)
    result["matched_allowed_root"] = matched
    # Only an omitted argument may use the heartbeat. Explicit None means a failed read.
    if quarantined_workspaces is _USE_HOST_QUARANTINE:
        quarantined_workspaces = state.get("quarantined_workspaces")
    keys = extract_quarantine_keys(quarantined_workspaces) if isinstance(quarantined_workspaces, (list, tuple)) else None
    if not compute_service_liveness(state)[0]:
        error, message = "host_worker_offline", "Host worker heartbeat is missing or stale."
    elif state.get("allow_host_commands", True) is not True:
        error, message = "host_commands_disabled", "Host commands are disabled by the worker."
    elif not valid_roots or (not roots and allow_unrestricted_roots is not True):
        error, message = "allowed_roots_unconfigured", "Configure valid GEMINI_BUS_ALLOWED_ROOTS on the host worker."
    elif roots and not matched:
        error, message = "dir_outside_allowed_roots", "cwd is outside the host worker's allowed roots."
    elif keys is None:
        error, message = "host_quarantine_unavailable", "Cannot verify workspace quarantine."
    elif any(paths_overlap(target, key) for key in keys):
        error, message = "workspace_quarantined", "cwd overlaps a quarantined workspace."
    else:
        result["host_commands_ready"] = True
        return {**result, "ok": True}
    if host_commands:
        return {**result, "error": error, "message": message}
    return {**result, "ok": True}


def _ancestor_commands() -> Iterable[str]:
    pid = os.getppid()
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            line = subprocess.check_output(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=,command="],
                stderr=subprocess.DEVNULL,
                text=True,
                errors="replace",
                timeout=2,
            )
            parent, command = line.strip().split(None, 1)
            pid = int(parent)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
        yield command


def _has_gemini_task_component(path: Path) -> bool:
    candidates = [path]
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        resolved = None
    if resolved is not None and resolved != path:
        candidates.append(resolved)
    for candidate in candidates:
        if any(fold_path(part, darwin_only=False) == ".gemini-task" for part in candidate.parts):
            return True
    return False


def check_recursion_guard(
    cwd: str | None = None,
    env_map: Mapping[str, str] | None = None,
    ancestor_commands: Iterable[str] | None = None,
) -> tuple[bool, str | None]:
    env = os.environ if env_map is None else env_map
    if env.get("SUBAGENT_ALLOW_NESTED") == "1":
        return False, None
    if env.get("GEMINI_BUS_IN_HOST_COMMAND") == "1":
        return True, "GEMINI_BUS_IN_HOST_COMMAND"
    if "com.google.GeminiMacOS" in env.get("APP_SANDBOX_CONTAINER_ID", ""):
        return True, "Gemini.app sandbox"
    paths_to_check: list[Path] = []
    try:
        paths_to_check.append(Path.cwd())
    except OSError:
        pass
    if cwd is not None:
        paths_to_check.append(Path(cwd))
    for path in paths_to_check:
        if _has_gemini_task_component(path):
            return True, ".gemini-task"
    for command in _ancestor_commands() if ancestor_commands is None else ancestor_commands:
        lower = command.casefold()
        if "/applications/gemini.app/" in lower or "gemini.app/contents/" in lower:
            return True, "Gemini.app ancestor"
    return False, None


def _file_contains_marker(path: Path, markers: tuple[str, ...]) -> tuple[bool, bool]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False, False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False, False
        remaining = _MAX_SKILL_SCAN_BYTES + 1
        chunks: list[bytes] = []
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return False, False
    finally:
        os.close(fd)
    data = b"".join(chunks)
    truncated = len(data) > _MAX_SKILL_SCAN_BYTES
    text = data[:_MAX_SKILL_SCAN_BYTES].decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in markers), truncated


def _scan_skill_root(
    root: Path,
    markers: tuple[str, ...],
    visited_roots: set[tuple[int, int]],
    matches: set[str],
) -> None:
    if root.is_symlink() and any(marker in os.path.realpath(root).lower() for marker in markers):
        matches.add(str(root))
    try:
        root_info = root.stat()
    except OSError:
        return
    if not stat.S_ISDIR(root_info.st_mode):
        return
    root_key = (root_info.st_dev, root_info.st_ino)
    if root_key in visited_roots:
        return
    visited_roots.add(root_key)
    visited_dirs = {root_key}
    dir_cap_hit = False
    depth_cap_hit = False
    bytes_cap_hit = False
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue:
        current, depth = queue.popleft()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for path in entries:
            try:
                linfo = path.lstat()
            except OSError:
                continue
            is_link = stat.S_ISLNK(linfo.st_mode)
            if any(marker in path.name.lower() for marker in markers):
                matches.add(str(path))
            if is_link:
                if any(marker in os.path.realpath(path).lower() for marker in markers):
                    matches.add(str(path))
                try:
                    tinfo = path.stat()
                except OSError:
                    continue
            else:
                tinfo = linfo
            if stat.S_ISDIR(tinfo.st_mode):
                key = (tinfo.st_dev, tinfo.st_ino)
                if key in visited_dirs:
                    continue
                if depth + 1 >= _MAX_SKILL_SCAN_DEPTH:
                    depth_cap_hit = True
                elif len(visited_dirs) >= _MAX_SKILL_SCAN_DIRS:
                    dir_cap_hit = True
                else:
                    visited_dirs.add(key)
                    queue.append((path, depth + 1))
            elif stat.S_ISREG(tinfo.st_mode) and str(path) not in matches:
                found, truncated = _file_contains_marker(path, markers)
                if found:
                    matches.add(str(path))
                elif truncated:
                    bytes_cap_hit = True
    capped = [
        label
        for hit, label in (
            (dir_cap_hit, f"max_dirs={_MAX_SKILL_SCAN_DIRS}"),
            (depth_cap_hit, f"max_depth={_MAX_SKILL_SCAN_DEPTH}"),
            (bytes_cap_hit, f"max_file_bytes={_MAX_SKILL_SCAN_BYTES}"),
        )
        if hit
    ]
    if capped:
        _LOGGER.warning(
            "Recursive skill scan cap hit under %s (%s); scan may be incomplete",
            root,
            ", ".join(capped),
        )


def detect_recursive_skill_files(home_dir: Path | None = None) -> list[str]:
    gemini = (Path.home() if home_dir is None else Path(home_dir)) / ".gemini"
    markers = ("gemini-subagent", "gemini-app", "dispatch_subagent")
    matches: set[str] = set()
    visited_roots: set[tuple[int, int]] = set()
    for root in (gemini / "config/skills", gemini / "skills"):
        _scan_skill_root(root, markers, visited_roots, matches)
    return sorted(matches)
