"""Host-side path and stdio bridge to a Gemini subagent running in a Tart VM."""

from __future__ import annotations

import errno
import ipaddress
import json
import math
import os
import plistlib
import posixpath
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, BinaryIO
from xml.parsers.expat import ExpatError

from .mcp_common import (
    dumps_utf8,
    fold_path,
    has_control_chars,
    paths_overlap,
    relative_to_parent,
)
from .subagent import db as sub_db
from .subagent import policy

DEFAULT_VM_CONFIG_PATH = Path("~/.config/gemini-subagent/vm.json")
VM_CONFIG_ENV = "SUBAGENT_VM_CONFIG"
VM_LAUNCHAGENT_LABEL = "com.local.gemini-subagent.vm"
ALLOWLISTED_PROXY_ENV_KEYS = frozenset(
    {
        "SUBAGENT_DEFAULT_WAIT_SECONDS",
        "SUBAGENT_MAX_WAIT_SECONDS",
        "SUBAGENT_DEFAULT_MODEL",
        "SUBAGENT_ALLOW_DISPATCH",
        "SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS",
    }
)


class MountMappingError(ValueError):
    """A path cannot be mapped safely between the host and guest."""


class BridgeToolError(Exception):
    def __init__(self, error: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.error = error
        self.message = message
        self.extra = extra


def _check_text(value: str, label: str, *, allow_empty: bool = False) -> None:
    if not isinstance(value, str) or (not value and not allow_empty) or has_control_chars(value):
        raise ValueError(f"Invalid {label}")
    value.encode("utf-8")


def _check_name(value: str, label: str) -> None:
    _check_text(value, label)
    if not re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._-]*", value) or value in (".", ".."):
        raise ValueError(f"Invalid {label}: {value!r}")


def _absolute(value: str, label: str) -> str:
    _check_text(value, label)
    if not posixpath.isabs(value) or ".." in value.split("/"):
        raise ValueError(f"{label} must be an absolute path without '..'")
    return posixpath.normpath("/" + value.lstrip("/"))


def _guest_relative_parts(path: str, root: str) -> tuple[str, ...] | None:
    # Guest paths cannot be checked against the host filesystem.
    parts = Path(path).parts
    depth = len(Path(root).parts)
    if len(parts) < depth:
        return None
    prefix = posixpath.join(*parts[:depth])
    if fold_path(prefix, darwin_only=False) != fold_path(root, darwin_only=False):
        return None
    return parts[depth:]


@dataclass(frozen=True)
class VMMount:
    name: str
    host_path: str
    guest_path: str

    def __post_init__(self) -> None:
        _check_name(self.name, "mount name")
        host = _absolute(self.host_path, "host_path")
        if os.path.isdir(host):
            host = _absolute(os.path.realpath(host, strict=True), "host_path")
        if ":" in host or ":" in self.host_path:
            raise ValueError("host_path cannot contain ':'")
        object.__setattr__(self, "host_path", host)
        object.__setattr__(self, "guest_path", _absolute(self.guest_path, "guest_path"))


def _validate_mounts(mounts: tuple[VMMount, ...]) -> None:
    if not mounts or not all(isinstance(m, VMMount) for m in mounts):
        raise ValueError("Expected a non-empty collection of VM mounts")
    if len({fold_path(m.name, darwin_only=False) for m in mounts}) != len(mounts):
        raise ValueError("Duplicate mount name")
    for a, b in combinations(mounts, 2):
        if paths_overlap(a.host_path, b.host_path):
            raise ValueError(f"Overlapping host_path roots for mounts {a.name} and {b.name}")
        left = fold_path(a.guest_path, darwin_only=False)
        right = fold_path(b.guest_path, darwin_only=False)
        if posixpath.commonpath((left, right)) in (left, right):
            raise ValueError(f"Overlapping guest_path roots for mounts {a.name} and {b.name}")


@dataclass(frozen=True)
class VMConfig:
    vm_name: str
    ssh_user: str
    ssh_key: Path
    mounts: tuple[VMMount, ...]
    guest_mcp_bin: str = ""
    guest_cli_bin: str = ""
    ssh_timeout_sec: float = 10.0
    tart_bin: str = "tart"

    def __post_init__(self) -> None:
        _check_name(self.vm_name, "vm_name")
        _check_name(self.ssh_user, "ssh_user")
        if not isinstance(self.ssh_key, Path):
            raise ValueError("ssh_key must be a Path")
        _absolute(str(self.ssh_key), "ssh_key")
        if not isinstance(self.mounts, tuple):
            raise ValueError("mounts must be a tuple")
        _validate_mounts(self.mounts)
        for key, name in (("guest_mcp_bin", "gemini-subagent-mcp"), ("guest_cli_bin", "gemini-subagent")):
            value = getattr(self, key)
            if value == "":
                value = f"/Users/{self.ssh_user}/.local/bin/{name}"
            object.__setattr__(self, key, _absolute(value, key))
        timeout = self.ssh_timeout_sec
        if type(timeout) not in (float, int) or not 1 <= timeout <= 120 or not math.isfinite(timeout):
            raise ValueError("ssh_timeout_sec must be a finite number between 1 and 120")
        object.__setattr__(self, "ssh_timeout_sec", float(timeout))
        object.__setattr__(self, "tart_bin", _validate_tart_bin(self.tart_bin))


def resolve_vm_config_path(path: str | Path | None = None, *, env_map: Mapping[str, str] | None = None) -> Path:
    if path is None:
        env = os.environ if env_map is None else env_map
        path = env.get(VM_CONFIG_ENV) or DEFAULT_VM_CONFIG_PATH
    return Path(path).expanduser()


def _check_dir_stat(info: os.stat_result, euid: int, path_desc: str, *, is_parent: bool) -> None:
    if is_parent:
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != euid or info.st_mode & 0o022:
            raise PermissionError(f"Insecure parent directory ownership or permissions: {path_desc}")
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, euid):
        raise PermissionError(f"Insecure ancestor directory ownership: {path_desc}")
    if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
        raise PermissionError(f"Insecure ancestor directory permissions: {path_desc}")


def _expand_darwin_system_alias(root_fd: int, parts: tuple[str, ...]) -> tuple[str, ...]:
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


def _open_private_parent(parent: Path, euid: int, *, create: bool = False) -> int:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", dir_flags)
    try:
        parts = _expand_darwin_system_alias(fd, parent.parts[1:])
        _check_dir_stat(os.fstat(fd), euid, "/", is_parent=not parts)
        current = Path("/")
        for index, part in enumerate(parts):
            current = current / part
            try:
                child = os.open(part, dir_flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, dir_flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PermissionError(f"Refusing symlinked directory component: {current}") from exc
                if exc.errno == errno.ENOTDIR:
                    try:
                        is_link = stat.S_ISLNK(os.lstat(part, dir_fd=fd).st_mode)
                    except OSError:
                        is_link = False
                    if is_link:
                        raise PermissionError(f"Refusing symlinked directory component: {current}") from exc
                raise
            os.close(fd)
            fd = child
            _check_dir_stat(os.fstat(fd), euid, str(current), is_parent=index == len(parts) - 1)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _private_file(path: Path, *, create: bool = False):
    raw = Path(path)
    if ".." in raw.parts or raw.name in ("", ".", ".."):
        raise PermissionError(f"Refusing invalid private file path: {path}")
    full = raw if raw.is_absolute() else Path(os.getcwd()) / raw
    if ".." in full.parts or full.name in ("", ".", ".."):
        raise PermissionError(f"Refusing invalid private file path: {path}")
    euid = os.geteuid()
    parent_fd = _open_private_parent(full.parent, euid, create=create)
    try:
        if create and stat.S_IMODE(os.fstat(parent_fd).st_mode) != 0o700:
            os.fchmod(parent_fd, 0o700)
        flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        fd = os.open(full.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != euid:
            raise PermissionError(f"Expected a singly linked regular file owned by the current user: {path}")
        if create:
            os.fchmod(fd, 0o600)
        elif info.st_mode & 0o077:
            raise PermissionError(f"Expected a regular file owned by the current user with mode 0600: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _config_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate field in VM config")
    return data


def load_vm_config(
    path: str | Path | None = None,
    *,
    env_map: Mapping[str, str] | None = None,
    validate_ssh_key: bool = True,
) -> VMConfig:
    with _private_file(resolve_vm_config_path(path, env_map=env_map)) as stream:
        data = json.load(stream, object_pairs_hook=_config_object)
    if not isinstance(data, dict) or not isinstance(data.get("mounts"), list):
        raise ValueError("VM config must be an object with a mounts array")
    for key in ("ssh_key", "guest_mcp_bin", "guest_cli_bin"):
        if key in data:
            _check_text(data[key], key)
    try:
        data["mounts"] = tuple(VMMount(**entry) for entry in data["mounts"])
        data["ssh_key"] = Path(data["ssh_key"])
        config = VMConfig(**data)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid VM config: {exc}") from exc
    if validate_ssh_key:
        with _private_file(config.ssh_key):
            pass
    return config


def _guest_root_pattern(path: str) -> str:
    parts = []
    for ch in unicodedata.normalize("NFC", path):
        variants = [ch]
        for candidate in (unicodedata.normalize("NFD", ch), fold_path(ch, darwin_only=False)):
            if not any(re.fullmatch(re.escape(existing), candidate, re.IGNORECASE) for existing in variants):
                variants.append(candidate)
        if len(variants) == 1:
            parts.append(re.escape(ch))
        else:
            ordered = sorted(variants, key=len, reverse=True)
            parts.append(f"(?:{'|'.join(re.escape(v) for v in ordered)})")
    return "".join(parts)


class MountTable:
    def __init__(self, mounts: Iterable[VMMount]) -> None:
        self.mounts = tuple(mounts)
        _validate_mounts(self.mounts)
        # A not-yet-created root may already have a symlinked parent.
        self._host_roots = tuple(os.path.realpath(m.host_path) for m in self.mounts)
        self._guest_hosts = {fold_path(m.guest_path, darwin_only=False): m.host_path for m in self.mounts}
        ordered = sorted(self.mounts, key=lambda m: len(fold_path(m.guest_path, darwin_only=False)), reverse=True)
        roots = "|".join(_guest_root_pattern(m.guest_path) for m in ordered)
        self._guest_text_pattern = re.compile(
            rf"(?<![A-Za-z0-9_./-])(?:{roots})(?![A-Za-z0-9_.-])",
            re.IGNORECASE,
        )

    def replace_guest_paths_in_text(self, text: str) -> str:
        def _replace(match: re.Match[str]) -> str:
            if match.end() < len(text) and unicodedata.combining(text[match.end()]):
                return match[0]
            return self._guest_hosts.get(fold_path(match[0], darwin_only=False), match[0])

        return self._guest_text_pattern.sub(_replace, text)

    def host_to_guest(self, host_path: str, *, require_exists: bool = True) -> str:
        try:
            _check_text(host_path, "host path")
            if not os.path.isabs(host_path):
                raise ValueError("Host path must be absolute")
            real = os.path.realpath(host_path, strict=require_exists)
            _check_text(real, "resolved host path")
            if require_exists and not (os.path.isdir(host_path) and os.path.isdir(real)):
                raise ValueError(f"Not an existing directory: {host_path}")
        except (OSError, ValueError) as exc:
            raise MountMappingError(str(exc)) from exc
        for mount, root in zip(self.mounts, self._host_roots, strict=True):
            tail = relative_to_parent(real, root)
            if tail is not None:
                return posixpath.join(mount.guest_path, *tail.parts)
        raise MountMappingError(f"Host path outside VM mounts: {host_path}")

    def guest_to_host(self, guest_path: str) -> str:
        try:
            guest = _absolute(guest_path, "guest path")
        except ValueError as exc:
            raise MountMappingError(str(exc)) from exc
        for mount in self.mounts:
            parts = _guest_relative_parts(guest, mount.guest_path)
            if parts is not None:
                return os.path.join(mount.host_path, *parts)
        raise MountMappingError(f"Guest path outside VM mounts: {guest_path}")

    def translate_guest_path_best_effort(self, value: str) -> str:
        if isinstance(value, str) and posixpath.isabs(value):
            with suppress(MountMappingError):
                return self.guest_to_host(value)
        return value


def translate_tool_arguments(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    mounts: MountTable,
    *,
    env_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    args = dict(arguments or {})
    cwd = args.get("cwd")
    if tool_name == "dispatch_subagent":
        if not policy.is_dispatch_allowed(env_map):
            raise BridgeToolError("dispatch_disabled", "Dispatch is disabled on host bridge.")
        try:
            blocked, reason = policy.check_recursion_guard(cwd=cwd if isinstance(cwd, str) else None, env_map=env_map)
        except (ValueError, RuntimeError, OSError) as exc:
            raise BridgeToolError("dir_outside_vm_mounts", str(exc)) from exc
        if blocked:
            raise BridgeToolError("recursion_blocked", f"Blocked by recursion guard: {reason}", reason=reason)
    elif tool_name not in ("get_subagent_health", "list_subagent_tasks") or not isinstance(cwd, str) or not cwd:
        return args
    try:
        args["cwd"] = mounts.host_to_guest(cwd, require_exists=tool_name != "list_subagent_tasks")
    except MountMappingError as exc:
        raise BridgeToolError("dir_outside_vm_mounts", str(exc)) from exc
    return args


_PATH_KEYS = {"cwd", "mount_dir", "target_dir", "matched_allowed_root", "result_path", "workspace_key"}
_TEXT_KEYS = {"error", "message", "hint"}
_TEXT_LIST_KEYS = {"issues", "hints"}
_PATH_LIST_KEYS = {
    "connected_folders",
    "allowed_roots",
    "gemini_bus_allowed_roots",
    "effective_dispatch_roots",
    "connected_only",
    "allowed_only",
}


def translate_guest_payload(payload: Any, mounts: MountTable) -> Any:
    translate = mounts.translate_guest_path_best_effort
    if isinstance(payload, list):
        return [translate_guest_payload(item, mounts) for item in payload]
    if not isinstance(payload, dict):
        return payload
    result = {}
    for key, value in payload.items():
        if key in _PATH_KEYS and isinstance(value, str):
            result[key] = translate(value)
        elif key in _TEXT_KEYS and isinstance(value, str):
            result[key] = mounts.replace_guest_paths_in_text(value)
        elif key in _TEXT_LIST_KEYS and isinstance(value, list):
            result[key] = [
                mounts.replace_guest_paths_in_text(v) if isinstance(v, str) else translate_guest_payload(v, mounts)
                for v in value
            ]
        elif key in _PATH_LIST_KEYS and isinstance(value, list):
            result[key] = [translate(v) if isinstance(v, str) else translate_guest_payload(v, mounts) for v in value]
        elif key == "pool_by_mount" and isinstance(value, dict):
            result[key] = {translate(k): translate_guest_payload(v, mounts) for k, v in value.items()}
        else:
            result[key] = translate_guest_payload(value, mounts)
    return result


def translate_mcp_tool_result(result: Mapping[str, Any], mounts: MountTable) -> dict[str, Any]:
    output = dict(result)
    if isinstance(result.get("content"), list):
        content = []
        for item in result["content"]:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                with suppress(ValueError):
                    payload = json.loads(item["text"])
                    if isinstance(payload, (dict, list)):
                        item = {**item, "text": dumps_utf8(translate_guest_payload(payload, mounts))}
            content.append(item)
        output["content"] = content
    return output


def _validate_tart_bin(tart_bin: str) -> str:
    _check_text(tart_bin, "tart_bin")
    if "/" in tart_bin:
        return _absolute(tart_bin, "tart_bin")
    _check_name(tart_bin, "tart_bin")
    return tart_bin


def resolve_tart_bin(tart_bin: str = "tart") -> str:
    tart_bin = _validate_tart_bin(tart_bin)
    candidates = [tart_bin]
    if tart_bin == "tart":
        candidates.extend(("/opt/homebrew/bin/tart", "/usr/local/bin/tart"))
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved:
            return os.path.abspath(resolved)
    raise FileNotFoundError(f"Cannot find Tart executable: {tart_bin}")


def _validate_ip(value: str) -> str:
    _check_text(value, "VM IP")
    # ipaddress accepts arbitrary scope IDs on IPv6. Tart must return a bare IP.
    if "%" in value:
        raise ValueError("Expected an unscoped VM IP address")
    ipaddress.ip_address(value)
    return value


def resolve_vm_ip(config: VMConfig, *, timeout_sec: float | None = None, runner=subprocess.run) -> str:
    try:
        result = runner(
            [resolve_tart_bin(config.tart_bin), "ip", config.vm_name],
            capture_output=True,
            text=True,
            timeout=config.ssh_timeout_sec if timeout_sec is None else timeout_sec,
        )
        if result.returncode:
            raise RuntimeError(f"Tart ip exited with {result.returncode}: {(result.stderr or '').strip()}")
        return _validate_ip((result.stdout or "").removesuffix("\n").removesuffix("\r"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Cannot resolve VM IP: {exc}") from exc


def build_ssh_command(
    config: VMConfig,
    vm_ip: str,
    remote_argv: Sequence[str],
    *,
    env_forward: Mapping[str, str] | None = None,
) -> list[str]:
    _validate_ip(vm_ip)
    if not remote_argv or isinstance(remote_argv, (str, bytes)):
        raise ValueError("Expected remote command arguments")
    for index, arg in enumerate(remote_argv):
        _check_text(arg, "remote argument", allow_empty=index > 0)
    remote = []
    if env_forward:
        if "=" in remote_argv[0]:
            raise ValueError("Remote command cannot contain '=' when forwarding environment variables")
        remote.append("env")
        for key, value in env_forward.items():
            if key not in ALLOWLISTED_PROXY_ENV_KEYS:
                raise ValueError(f"Disallowed proxy environment key: {key}")
            _check_text(value, key, allow_empty=True)
            remote.append(f"{key}={value}")
    _check_name(config.vm_name, "vm_name")
    known_hosts = Path.home() / ".config/gemini-subagent/vm_known_hosts"
    known_hosts = Path(_absolute(str(known_hosts), "VM known_hosts path"))
    with _private_file(known_hosts, create=True):
        pass
    # OpenSSH parses -o as a config line, including token expansion and spaces.
    host_file = str(known_hosts).replace("%", "%%")
    if any(c in host_file for c in " \"\\#'"):
        host_file = json.dumps(host_file, ensure_ascii=False)
    options = (
        "BatchMode=yes",
        f"UserKnownHostsFile={host_file}",
        "GlobalKnownHostsFile=/dev/null",
        f"HostKeyAlias={config.vm_name}",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=accept-new",
        f"ConnectTimeout={int(config.ssh_timeout_sec)}",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=3",
        "ClearAllForwardings=yes",
        "ForwardAgent=no",
        "ForwardX11=no",
        "PermitLocalCommand=no",
        "ControlMaster=no",
        "ControlPath=none",
        "ProxyCommand=none",
        "ProxyJump=none",
    )
    argv = ["ssh", "-T", "-F", "/dev/null", "-i", str(config.ssh_key)]
    for option in options:
        argv.extend(("-o", option))
    return [*argv, "--", f"{config.ssh_user}@{vm_ip}", shlex.join([*remote, *remote_argv])]


def run_remote_cli(
    config: VMConfig,
    cli_args: Sequence[str],
    *,
    vm_ip: str | None = None,
    timeout_sec: float = 120.0,
    input_text: str | None = None,
    env_forward: Mapping[str, str] | None = None,
    runner=subprocess.run,
) -> subprocess.CompletedProcess[str]:
    if vm_ip is None:
        vm_ip = resolve_vm_ip(config, runner=runner)
    argv = build_ssh_command(config, vm_ip, [config.guest_cli_bin, *cli_args], env_forward=env_forward)
    if input_text is None:
        return runner(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_sec)
    return runner(argv, input=input_text, capture_output=True, text=True, timeout=timeout_sec)


def _in_memory(stream: BinaryIO) -> bool:
    try:
        return not isinstance(stream.fileno(), int)
    except (AttributeError, OSError):
        return True


def _read_lines(stream: BinaryIO, buffer: bytearray):
    """Read at most one chunk. Keep partial lines across select calls and VM restarts."""
    chunk = getattr(stream, "read1", stream.read)(65536)
    if not chunk:
        if buffer.strip():
            yield bytes(buffer) + b"\n"
        buffer.clear()
        yield b""
        return
    lines = chunk.split(b"\n")
    for line in lines[:-1]:
        buffer.extend(line)
        if buffer.strip():
            yield bytes(buffer) + b"\n"
        buffer.clear()
    buffer.extend(lines[-1])


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


def _loads_json_strict(raw: bytes | str) -> Any:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _is_valid_request_id(value: Any) -> bool:
    return type(value) in (int, str)


def _rpc_bytes(message: dict) -> bytes:
    return (dumps_utf8(message) + "\n").encode("utf-8")


def _rpc_error(req_id: Any, code: int, message: str) -> bytes:
    return _rpc_bytes({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _write_line(stream: BinaryIO, line: bytes) -> None:
    stream.write(line)
    stream.flush()


class _SSHSession:
    """One SSH subprocess. Never carry its pending writes or diagnostics into another session."""

    def __init__(self, proc):
        self.proc = proc
        self.outgoing = bytearray()
        self.buffer = bytearray()
        self.stderr = getattr(proc, "stderr", None)
        self.tail = bytearray()
        self.broken = False
        self.replay_id = None
        self.deadline = None
        self.after_init = bytearray()

    def replay(self, initialize, initialized, timeout):
        self.replay_id, request = initialize
        self.deadline = time.monotonic() + timeout
        self.outgoing.extend(request)
        self.after_init.extend(initialized)

    def finish_replay(self, msg):
        if msg["id"] != self.replay_id:
            return
        if "error" in msg or not isinstance(msg.get("result"), dict):
            raise ConnectionError("VM MCP reinitialization failed")
        self.replay_id = self.deadline = None
        self.outgoing.extend(self.after_init)
        self.after_init.clear()

    def _read_stderr(self):
        chunk = getattr(self.stderr, "read1", self.stderr.read)(8192)
        if not chunk:
            self.stderr.close()
            self.stderr = None
        else:
            self.tail.extend(chunk)
            del self.tail[:-2048]

    def pump(self, host, deadline):
        """Drain both SSH pipes even while a large request blocks further host reads."""
        guest = self.proc.stdout
        writer = self.proc.stdin
        if self.outgoing or self.broken or self.replay_id is not None:
            host = None
        if self.deadline is not None:
            deadline = min(deadline, self.deadline) if deadline is not None else self.deadline
        timeout = None if deadline is None else max(0, deadline - time.monotonic())
        if timeout == 0:
            raise TimeoutError("VM SSH response deadline exceeded")
        if host is not None and _in_memory(host):
            return host
        if _in_memory(guest):
            if self.outgoing:
                try:
                    _write_line(writer, bytes(self.outgoing))
                except OSError:
                    self.broken = True
                self.outgoing.clear()
            return guest

        readers = [guest]
        if self.stderr is not None:
            readers.append(self.stderr)
        if host is not None:
            readers.append(host)
        ready, writable, _ = select.select(readers, [writer] if self.outgoing else [], [], timeout)
        if not ready and not writable:
            raise TimeoutError("VM SSH response deadline exceeded")
        if self.stderr in ready:
            self._read_stderr()
        if writable:
            try:
                written = os.write(writer.fileno(), self.outgoing[:select.PIPE_BUF])
                del self.outgoing[:written]
            except OSError:
                # There can still be completed responses buffered on stdout.
                self.outgoing.clear()
                self.broken = True
                self.deadline = time.monotonic() + 1
                with suppress(OSError):
                    writer.close()
        if guest in ready:
            return guest
        if host in ready:
            return host
        return None

    def close(self, reason=""):
        proc = self.proc
        with suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            proc.stdout.close()
            if self.stderr is not None:
                # Pick up the final diagnostic if stdout reached EOF first.
                with self.stderr, suppress(OSError):
                    if not _in_memory(self.stderr):
                        os.set_blocking(self.stderr.fileno(), False)
                    while self.stderr is not None:
                        self._read_stderr()
        detail = " ".join(self.tail.decode(errors="replace").split())[-512:]
        if proc.returncode:
            reason += f" (exit {proc.returncode})"
        return f"{reason}: {detail}" if detail else reason


def _host_request(line, msg, pending, mounts, env, output):
    req_id = msg.get("id")
    if "id" in msg and not _is_valid_request_id(req_id):
        _write_line(output, _rpc_error(None, -32600, "Invalid Request"))
        return None
    if "method" in msg and req_id in pending:
        _write_line(output, _rpc_error(req_id, -32600, "Duplicate request id"))
        return None
    if msg.get("method") == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("arguments"), (dict, type(None))):
            if "id" in msg:
                _write_line(output, _rpc_error(req_id, -32602, "Invalid tool parameters"))
            return None
        try:
            params["arguments"] = translate_tool_arguments(
                params.get("name"), params.get("arguments"), mounts, env_map=env
            )
        except BridgeToolError as exc:
            if "id" in msg:
                payload = {"error": exc.error, "message": exc.message, **exc.extra}
                result = {"content": [{"type": "text", "text": dumps_utf8(payload)}], "isError": True}
                _write_line(output, _rpc_bytes({"jsonrpc": "2.0", "id": req_id, "result": result}))
            return None
        line = _rpc_bytes(msg)
    return line


def run_vm_mcp_proxy(
    config_path: str | Path | None = None,
    *,
    env_map: Mapping[str, str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    resolve_ip=None,
    spawn_proc=None,
    eof_wait_sec: float = 300.0,
) -> int:
    env = os.environ if env_map is None else env_map
    source = sys.stdin.buffer if stdin is None else stdin
    output = sys.stdout.buffer if stdout is None else stdout
    host_buffer = bytearray()
    forward = {k: env[k] for k in sorted(ALLOWLISTED_PROXY_ENV_KEYS) if k in env}

    def connect():
        # One retry before any request bytes have been sent. Never retry a tool call.
        for attempt in range(2):
            try:
                ip = (resolve_ip or resolve_vm_ip)(config)
                argv = build_ssh_command(config, ip, [config.guest_mcp_bin], env_forward=forward)
                proc = (spawn_proc or subprocess.Popen)(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
                return _SSHSession(proc)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                if attempt:
                    raise

    try:
        config = load_vm_config(config_path, env_map=env)
        mounts = MountTable(config.mounts)
        session = connect()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        reason = f"VM bridge startup failed: {str(exc)[-512:]}"
        print(reason, file=sys.stderr)
        with suppress(OSError):
            while _in_memory(source) or select.select([source], [], [], 0)[0]:
                for line in _read_lines(source, host_buffer):
                    if not line:
                        return 1
                    with suppress(ValueError):
                        request = _loads_json_strict(line)
                        if (
                            isinstance(request, dict)
                            and request.get("jsonrpc") == "2.0"
                            and "method" in request
                            and _is_valid_request_id(request.get("id"))
                        ):
                            _write_line(output, _rpc_error(request["id"], -32000, reason))
        return 1

    # Only validated integer/string IDs enter this map. Guest requests have a separate ID space.
    pending: dict[int | str, str] = {}
    initialize = None
    initialized = _rpc_bytes({"jsonrpc": "2.0", "method": "notifications/initialized"})
    eof_deadline = None
    failed = False

    def disconnect(reason):
        nonlocal session, failed
        reason = session.close(reason)
        failed = session.broken or bool(pending)
        session = None
        for req_id in pending:
            _write_line(output, _rpc_error(req_id, -32000, reason))
        pending.clear()

    try:
        while True:
            if eof_deadline is not None and not pending and not (session and session.outgoing):
                break
            if session is None:
                stream = source
            else:
                try:
                    stream = session.pump(None if eof_deadline is not None else source, eof_deadline)
                except OSError as exc:
                    disconnect(f"VM SSH I/O failed: {exc}")
                    continue
                if stream is None:
                    continue
            for line in _read_lines(stream, host_buffer if stream is source else session.buffer):
                if not line:
                    if stream is source:
                        eof_deadline = time.monotonic() + eof_wait_sec
                    else:
                        disconnect("VM SSH connection closed before a response")
                    break
                try:
                    msg = _loads_json_strict(line)
                except ValueError:
                    if stream is source:
                        _write_line(output, _rpc_error(None, -32700, "Parse error"))
                    continue
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or isinstance(msg.get("id"), (dict, list)):
                    if stream is source:
                        _write_line(output, _rpc_error(None, -32600, "Invalid Request"))
                    continue
                req_id = msg.get("id")
                if stream is not source:
                    if "method" not in msg and ("result" in msg or "error" in msg) and _is_valid_request_id(req_id):
                        if session.replay_id is not None:
                            try:
                                session.finish_replay(msg)
                            except ConnectionError as exc:
                                disconnect(str(exc))
                                break
                            continue
                        method = pending.pop(req_id, None)
                        if method == "tools/call" and isinstance(msg.get("result"), dict):
                            msg["result"] = translate_mcp_tool_result(msg["result"], mounts)
                            line = _rpc_bytes(msg)
                    _write_line(output, line)
                    continue

                line = _host_request(line, msg, pending, mounts, env, output)
                if line is None:
                    continue
                method = msg.get("method")
                if method == "notifications/initialized":
                    initialized = line
                # Prefer EOF over a simultaneous new host request. poll() also
                # covers an exit between select() and parsing the host message.
                if session and not pending and not session.outgoing and isinstance(session.proc.poll(), int):
                    disconnect("VM SSH connection closed")
                if session is None:
                    if "method" not in msg or "id" not in msg:
                        continue  # Stale notifications and server responses belong to the old session.
                    try:
                        session = connect()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        failed = True
                        _write_line(output, _rpc_error(req_id, -32000, f"VM SSH reconnect failed: {str(exc)[-512:]}"))
                        continue
                    failed = False
                    if initialize and method != "initialize":
                        session.replay(initialize, initialized, config.ssh_timeout_sec)
                if "id" in msg and "method" in msg:
                    pending[req_id] = method
                    if method == "initialize":
                        initialize = (req_id, line)
                target = session.after_init if session.replay_id is not None else session.outgoing
                target.extend(line)
    except (OSError, ValueError) as exc:
        reason = f"VM bridge I/O failed: {exc}"
        print(reason, file=sys.stderr)
        if session is not None:
            with suppress(OSError):
                disconnect(reason)
        return 1
    finally:
        if session is not None:
            session.close()
    return int(failed)


def vm_plist_path(env_map: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env_map is None else env_map
    override = env.get("SUBAGENT_VM_PLIST_PATH", "").strip()
    if override:
        return Path(override).expanduser().absolute()
    return Path.home() / "Library/LaunchAgents" / f"{VM_LAUNCHAGENT_LABEL}.plist"


def vm_doctor(
    config_path: str | Path | None = None,
    *,
    read_only: bool = True,
    env_map: Mapping[str, str] | None = None,
    resolve_ip=None,
    run_cli=None,
) -> dict[str, Any]:
    path = resolve_vm_config_path(config_path, env_map=env_map)
    plist = vm_plist_path(env_map)
    issues: list[str] = []
    hints: list[str] = []
    report = {
        "ok": False,
        "ready": False,
        "config_path": str(path),
        "vm_plist_exists": os.path.lexists(plist),
        "vm_plist_drift": False,
        "issues": issues,
        "hints": hints,
        "vm": {},
        "mounts": [],
        "guest_doctor": None,
    }
    try:
        config = load_vm_config(path)
    except (OSError, ValueError) as exc:
        issues.append(f"Invalid VM config or SSH key: {exc}")
        hints.append("Check the VM config and SSH key paths, ownership and 0600 permissions.")
        return report

    report["vm"] = {"name": config.vm_name, "ssh_user": config.ssh_user}
    if report["vm_plist_exists"]:
        try:
            raw, truncated = sub_db.safe_read_regular_file(plist)
            log_dir = (
                None
                if env_map is None
                else sub_db.get_logs_dir(
                    (env_map.get("SUBAGENT_STATE_DIR") or "").strip() or "~/.local/state/gemini-subagent"
                )
            )
            report["vm_plist_drift"] = truncated or plistlib.loads(raw) != render_vm_launchagent(
                config, log_dir=log_dir
            )
        except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
            report["vm_plist_drift"] = True
        if report["vm_plist_drift"]:
            issues.append(f"VM LaunchAgent plist drift: {plist}")
            hints.append("Review the VM configuration and run gemini-subagent install-vm-service to update the LaunchAgent.")
    report["mounts"] = [asdict(mount) for mount in config.mounts]
    for mount in config.mounts:
        if not os.path.isdir(mount.host_path):
            issues.append(f"Missing host mount directory: {mount.host_path}")
    try:
        ip = _validate_ip((resolve_ip or resolve_vm_ip)(config))
        report["vm"]["ip"] = ip
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        issues.append(f"VM IP unavailable: {exc}")
        hints.append("Check that Tart is installed and the VM is running.")
        return report

    args = ["doctor", "--role", "all"]
    if read_only:
        args.append("--read-only")
    args.append("--json")
    try:
        result = (run_cli or run_remote_cli)(config, args, vm_ip=ip)
        ssh_ok = result.returncode == 0
        if not ssh_ok:
            issues.append(f"SSH guest doctor exited with {result.returncode}: {(result.stderr or '').strip()}")
        guest = json.loads(result.stdout or "{}")
        if not isinstance(guest, dict) or not guest:
            raise ValueError("Expected a guest doctor JSON object")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        issues.append(f"SSH guest doctor failed: {exc}")
        hints.append("Check SSH connectivity and the guest CLI installation.")
        return report

    mounts = MountTable(config.mounts)
    report["guest_doctor"] = translate_guest_payload(guest, mounts)
    report["ok"] = ssh_ok and guest.get("ok") is True
    if guest.get("ready") is not True or guest.get("ok") is not True:
        issues.append("Guest doctor is not ready")
    guest_app = guest.get("gemini_app")
    if isinstance(guest_app, dict) and guest_app.get("backup_warning_suppressed") is False:
        issues.append("Guest Gemini.app VirtioFS backup warning is not suppressed")
        alias = guest_app.get("active_user_alias") or "user1"
        safe_alias = alias if isinstance(alias, str) and re.fullmatch(r"[A-Za-z0-9._-]+", alias) else "<alias>"
        hints.append(
            f"In the VM, run: defaults write com.google.GeminiMacOS {safe_alias}_backup_warning_suppressed_for_all -bool true"
        )
    for section, key in (("allowlist_intersection", "effective_dispatch_roots"), ("gemini_app", "connected_folders")):
        layer = guest.get(section)
        paths = layer.get(key) if isinstance(layer, dict) else None
        paths = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
        if key == "effective_dispatch_roots":
            report["guest_effective_roots"] = paths
        norm_guests = []
        for guest_path in paths:
            with suppress(ValueError):
                norm_guest = _absolute(guest_path, "guest path")
                if fold_path(norm_guest, darwin_only=False) not in policy.BROAD_MOUNTS:
                    norm_guests.append(norm_guest)
        for mount in config.mounts:
            if not any(_guest_relative_parts(mount.guest_path, norm_guest) is not None for norm_guest in norm_guests):
                issues.append(f"Guest mount missing from {section}.{key}: {mount.guest_path}")
    report["ready"] = report["ok"] and not issues
    return report


def render_vm_launchagent(
    config: VMConfig,
    *,
    tart_bin: str | None = None,
    log_dir: Path | None = None,
    caffeinate_bin: str = "/usr/bin/caffeinate",
) -> dict[str, Any]:
    _check_name(config.vm_name, "vm_name")
    tart = resolve_tart_bin(config.tart_bin) if tart_bin is None else tart_bin
    logs = Path(
        _absolute(str(log_dir if log_dir is not None else sub_db.get_logs_dir()), "log_dir")
    )
    argv = [
        _absolute(caffeinate_bin, "caffeinate_bin"),
        "-i",
        _absolute(tart, "tart_bin"),
        "run",
        "--no-graphics",
        "--no-audio",
        "--no-clipboard",
    ]
    for mount in config.mounts:
        _check_name(mount.name, "mount name")
        host_path = _absolute(mount.host_path, "host_path")
        if ":" in host_path:
            raise ValueError("host_path cannot contain ':'")
        argv.append(f"--dir={mount.name}:{host_path}")
    argv.append(config.vm_name)
    return {
        "Label": VM_LAUNCHAGENT_LABEL,
        "ProgramArguments": argv,
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "LimitLoadToSessionType": "Aqua",
        "RunAtLoad": True,
        "KeepAlive": True,
        "Umask": 63,
        "StandardOutPath": str(logs / "vm.launchd.stdout.log"),
        "StandardErrorPath": str(logs / "vm.launchd.stderr.log"),
    }
