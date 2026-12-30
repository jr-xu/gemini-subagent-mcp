"""Local management commands for the Gemini.app daemon and the host worker."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import plistlib
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from pathlib import Path
from xml.parsers.expat import ExpatError

from . import __version__, mcp_common, vm_bridge
from .host import __version__ as host_version
from .host import db as host_db
from .host import env, output
from .mcp_common import has_control_chars
from .subagent import ax_client, policy
from .subagent import db as sub_db

PACKAGE = Path(__file__).resolve().parent
PROJECT = PACKAGE.parents[1]
APP = Path("/Applications/Gemini.app")
NAME = "gemini-subagent"
SERVICES = {"subagent": "daemon", "host": "worker"}
CONFIGS = {
    "antigravity": ".gemini/config/mcp_config.json",
    "codex": ".codex/config.toml",
    "claude": ".claude.json",
    "cursor": ".cursor/mcp.json",
}


def _print_json(value):
    print(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _roles(role):
    return list(SERVICES) if role == "all" else [role]


def _bin(suffix):
    # Resolving the python symlink would point outside the virtual environment.
    return Path(sys.executable).absolute().parent / f"{NAME}-{suffix}"


def _write(path, data, *, backup=False, mode=None):
    if path.is_symlink():
        raise OSError(f"Refusing to replace symlink {path}")
    if path.exists():
        old = path.read_bytes()
        if old == data and (mode is None or stat.S_IMODE(path.stat().st_mode) == mode):
            return
        if backup:
            _write(path.with_name(path.name + ".bak"), old)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if mode is not None:
                os.fchmod(fd, mode)
            stream.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _label(role):
    return f"com.local.{NAME}.{SERVICES[role]}"


def _plist_path(role):
    key = "GEMINI_BUS_PLIST_PATH" if role == "host" else "SUBAGENT_PLIST_PATH"
    override = os.getenv(key, "").strip()
    if override:
        return Path(override).expanduser().absolute()
    return Path.home() / "Library/LaunchAgents" / f"{_label(role)}.plist"


def _effective_install_dir(existing=None, *, env=None):
    environ = os.environ if env is None else env
    saved = (existing or {}).get("EnvironmentVariables", {})
    configured = (environ.get("GEMINI_SUBAGENT_INSTALL_DIR") or "").strip() or (
        saved.get("GEMINI_SUBAGENT_INSTALL_DIR") or ""
    ).strip()
    if not configured:
        return ax_client.resolve_install_dir(env)
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        raise ValueError(f"GEMINI_SUBAGENT_INSTALL_DIR must be absolute: {candidate}")
    return candidate


def _effective_helper_bin(install_dir, existing=None, *, env=None):
    environ = os.environ if env is None else env
    env_override = (environ.get("GEMINI_SUBAGENT_HELPER_BIN") or "").strip()
    if env_override:
        return Path(env_override).expanduser().absolute()
    if isinstance(existing, dict):
        existing_env = existing.get("EnvironmentVariables", {})
        if isinstance(existing_env, dict):
            saved_helper = (existing_env.get("GEMINI_SUBAGENT_HELPER_BIN") or "").strip()
            saved_dir = (existing_env.get("GEMINI_SUBAGENT_INSTALL_DIR") or "").strip()
            explicit_dir = bool((environ.get("GEMINI_SUBAGENT_INSTALL_DIR") or "").strip())
            same_dir = not explicit_dir or (saved_dir and Path(saved_dir).expanduser().absolute() == install_dir)
            if saved_helper and same_dir:
                return Path(saved_helper).expanduser().absolute()
    return install_dir / ax_client.HELPER_BINARY_NAME


LAUNCHER = Path("Contents/MacOS/gemini-subagent-launcher")


def _c_string_literal(value: str) -> str:
    if "\0" in value or "\n" in value or "\r" in value:
        raise ValueError(f"Unsupported control character in launcher path: {value!r}")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _launcher_info_plist() -> bytes:
    return plistlib.dumps(
        {
            "CFBundleExecutable": LAUNCHER.name,
            "CFBundleIdentifier": _label("subagent"),
            "CFBundleName": "GeminiSubagent",
            "CFBundlePackageType": "APPL",
            "CFBundleVersion": "1",
            "LSUIElement": True,
        }
    )


def _launcher_digest(source_bytes: bytes, daemon_bin: Path, helper_bin: Path, identity: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(source_bytes)
    for part in (str(daemon_bin), str(helper_bin), identity, "hardened_runtime=1"):
        hasher.update(b"\0")
        hasher.update(part.encode("utf-8"))
    return hasher.hexdigest()


def _saved_identity(path: Path) -> str:
    try:
        raw, truncated = sub_db.safe_read_regular_file(path)
        if truncated:
            raise ValueError("Invalid codesign identity")
        return re.sub(r"\r?\n\Z", "", raw.decode("utf-8"))
    except FileNotFoundError:
        return "-"


def _codesign_identity(identity: str | None, path: Path) -> str:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Invalid signing identity file: {path}")
    if identity is None:
        identity = _saved_identity(path)
    if not identity.strip() or "\0" in identity or identity.splitlines() != [identity]:
        raise ValueError("Invalid codesign identity")
    return identity


def _build_launcher(identity, *, install_dir: Path | None = None, daemon_bin: Path | None = None, helper_bin: Path | None = None):
    source = PACKAGE / "subagent/native/launcher.c"
    resolved_install = _effective_install_dir() if install_dir is None else Path(install_dir).expanduser().absolute()
    resolved_daemon = (_bin("daemon") if daemon_bin is None else Path(daemon_bin)).expanduser().absolute()
    resolved_helper = (
        _effective_helper_bin(resolved_install) if helper_bin is None else Path(helper_bin).expanduser().absolute()
    )
    bundle, bundle_ok = _bundle_status(resolved_install)
    stamp = bundle.parent / "gemini-subagent-launcher.sha256"
    identity_path = stamp.with_suffix(".identity")
    if bundle.is_symlink() or stamp.is_symlink():
        raise OSError(f"Refusing symlinked launcher artifact in {bundle.parent}")
    if stamp.exists() and not stamp.is_file():
        raise ValueError(f"Invalid launcher stamp: {stamp}")
    reuse_identity = identity is None and identity_path.exists() and stat.S_IMODE(identity_path.lstat().st_mode) == 0o600
    identity = _codesign_identity(identity, identity_path)
    digest = _launcher_digest(source.read_bytes(), resolved_daemon, resolved_helper, identity)
    info = _launcher_info_plist()
    info_path = bundle / "Contents/Info.plist"
    try:
        cached = (
            bundle_ok
            and stamp.is_file()
            and stamp.read_text(encoding="ascii").strip() == digest
            and info_path.read_bytes() == info
        )
    except (OSError, UnicodeError):
        cached = False
    if cached and reuse_identity:
        return
    bundle.parent.mkdir(parents=True, exist_ok=True)
    # Stage and sign the complete replacement before disturbing a working TCC identity.
    with tempfile.TemporaryDirectory(dir=bundle.parent) as tmp:
        new_identity = Path(tmp) / identity_path.name
        _write(new_identity, identity.encode("utf-8"), mode=0o600)
        if cached:
            new_identity.replace(identity_path)
            return
        new_stamp = Path(tmp) / stamp.name
        _write(new_stamp, (digest + "\n").encode("ascii"))
        new = Path(tmp) / bundle.name
        binary = new / LAUNCHER
        binary.parent.mkdir(parents=True)
        (new / "Contents/Info.plist").write_bytes(info)
        subprocess.run(
            [
                "clang",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL={_c_string_literal(str(resolved_daemon))}",
                f"-DGEMINI_SUBAGENT_HELPER_BIN_LITERAL={_c_string_literal(str(resolved_helper))}",
                str(source),
                "-o",
                str(binary),
            ],
            check=True,
        )
        subprocess.run(["codesign", "--force", "--sign", identity, "--options", "runtime", str(new)], check=True)
        previous = Path(tmp) / "previous.app"
        if bundle.exists():
            bundle.rename(previous)
        try:
            new.rename(bundle)
        except OSError:
            if previous.exists():
                previous.rename(bundle)
            raise
        new_identity.replace(identity_path)
        new_stamp.replace(stamp)


def _read_plist(path):
    try:
        raw, truncated = sub_db.safe_read_regular_file(path)
    except FileNotFoundError:
        return {}
    if truncated:
        raise ValueError(f"Invalid plist {path}")
    try:
        data = plistlib.loads(raw)
    except (ExpatError, plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Invalid plist {path}") from exc
    settings = data.get("EnvironmentVariables", {}) if isinstance(data, dict) else None
    if not isinstance(settings, dict) or not all(isinstance(value, str) for value in settings.values()):
        raise ValueError(f"Invalid plist environment in {path}")
    return data


def _render_service(role, existing, *, include_ambient_env: bool = True):
    environ = os.environ if include_ambient_env else {}
    service = SERVICES[role]
    template = PACKAGE / role / f"{service}.plist.example"
    data = plistlib.loads(template.read_bytes())
    data["Umask"] = 63
    settings = data["EnvironmentVariables"]
    settings["GEMINI_BUS_DIR"] = str(host_db.get_bus_dir() if include_ambient_env else host_db.DEFAULT_BUS_DIR.expanduser())
    if role == "subagent":
        install_dir = _effective_install_dir(existing, env=environ)
        helper_bin = _effective_helper_bin(install_dir, existing, env=environ)
        settings["SUBAGENT_STATE_DIR"] = str(
            sub_db.get_state_dir() if include_ambient_env else Path.home() / ".local/state" / NAME
        )
        keys = (
            "SUBAGENT_TOOL_APPROVAL_POLICY",
            "SUBAGENT_TOOL_APPROVAL_ALLOWLIST",
            "SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN",
            "SUBAGENT_MAX_CONCURRENT_TASKS",
            "SUBAGENT_ALLOW_UNRESTRICTED_ROOTS",
            "SUBAGENT_ALLOW_DISPATCH",
            "SUBAGENT_DEFAULT_MODEL",
            "GEMINI_SUBAGENT_HELPER_BIN",
            "GEMINI_SUBAGENT_INSTALL_DIR",
        )
        data["ProgramArguments"] = [str(install_dir / "GeminiSubagent.app" / LAUNCHER)]
    else:
        keys = (*settings, "GEMINI_BUS_ALLOWED_ROOTS", "GEMINI_BUS_ALLOW_HOST_COMMANDS", "GEMINI_BUS_MAX_WORKERS")
        data["ProgramArguments"] = [str(_bin("worker"))]
        data["WorkingDirectory"] = str(Path.home() if PACKAGE.parent.name == "site-packages" else PROJECT)
    settings.update({k: environ[k] for k in keys if k not in ("PATH", "GEMINI_BUS_DIR") and k in environ})
    settings.update(existing.get("EnvironmentVariables", {}))
    if role == "subagent":
        settings.pop("GEMINI_SUBAGENT_DAEMON_BIN", None)
        settings["GEMINI_SUBAGENT_INSTALL_DIR"] = str(install_dir)
        settings["GEMINI_SUBAGENT_HELPER_BIN"] = str(helper_bin)
    base = Path(settings["SUBAGENT_STATE_DIR" if role == "subagent" else "GEMINI_BUS_DIR"])
    if not base.is_absolute():
        raise ValueError(f"LaunchAgent needs an absolute state path, got {base}")
    for key, stream in (("StandardOutPath", "stdout"), ("StandardErrorPath", "stderr")):
        data[key] = str(base / "logs" / f"{service}.launchd.{stream}.log")
    return data


def _launchctl_reload(domain: str, label: str, plist_path: Path) -> None:
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=False, capture_output=True)
    delay = 0.2
    attempts = 11  # 8.4 seconds of backoff while bootout drains the old job.
    for attempt in range(attempts):
        result = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if result is None or result.returncode == 0:
            return
        if result.returncode not in (5, 37) or attempt == attempts - 1:
            raise subprocess.CalledProcessError(
                result.returncode,
                result.args,
                output=result.stdout,
                stderr=result.stderr,
            )
        time.sleep(delay)
        delay = min(1.0, delay * 2)


def _contains(parent: Path, path: Path) -> bool:
    if parent.exists() and path.exists() and parent.samefile(path):
        return True
    base = mcp_common.fold_path(os.path.realpath(parent))
    target = mcp_common.fold_path(os.path.realpath(path))
    return os.path.commonpath([base, target]) == base


def _validate_install_dir(install_dir: Path) -> Path | None:
    """Return the marker to create, or None for an already marked installation."""
    home = Path.home()
    local = home / ".local"
    shared = (
        home, local, local / "share", local / "bin", local / "state", local / "state" / NAME,
        home / "Library/LaunchAgents", home / ".config", home / ".config" / NAME,
        *(home / path for path in CONFIGS.values()),
        home / ".agents/skills", home / ".codex/skills", home / ".claude/skills", home / ".cursor/skills",
    )
    buses = (local / "share/gemini-bus", local / "state/gemini-bus", host_db.get_bus_dir())
    if (
        ".." in install_dir.parts
        or install_dir.is_symlink()
        or any(p.is_symlink() and p not in (Path("/var"), Path("/tmp")) for p in install_dir.parents)
        or "gemini-bus" in (part.casefold() for part in install_dir.parts)
        or any(_contains(install_dir, path) for path in shared)
        or any(_contains(install_dir, bus) or _contains(bus, install_dir) for bus in buses)
    ):
        raise ValueError(f"Unsafe installation directory: {install_dir}")
    if install_dir.exists() and not install_dir.is_dir():
        raise ValueError(f"Installation path is not a directory: {install_dir}")
    marker = install_dir / ax_client.INSTALL_MARKER_NAME
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise ValueError(f"Unsafe install marker: {marker}")
    if marker.is_file():
        return None
    # Older direct installs may have native build artifacts but no marker.
    artifacts = {
        ax_client.HELPER_BINARY_NAME,
        f"{ax_client.HELPER_BINARY_NAME}.sha256",
        f".{ax_client.HELPER_BINARY_NAME}.build.lock",
        LAUNCHER.name,
        f"{LAUNCHER.name}.sha256",
        f"{LAUNCHER.name}.identity",
    }
    if install_dir.exists():
        for path in install_dir.iterdir():
            known = path.is_dir() if path.name == "GeminiSubagent.app" else path.name in artifacts and path.is_file()
            if path.is_symlink() or not known:
                raise ValueError(f"Use an empty or previously managed directory: {install_dir}")
    return marker


def _mark_install_dir(install_dir: Path) -> None:
    marker = _validate_install_dir(install_dir)
    if marker is not None:
        _write(marker, b"")


def _validate_plist_target(path: Path, label: str) -> dict:
    if (
        path.is_symlink()
        or path.parent.is_symlink()
        or any(p.is_symlink() and p not in (Path("/var"), Path("/tmp")) for p in path.parents)
    ):
        raise ValueError(f"Refusing to overwrite {path}")
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"Refusing to overwrite non-file {path}")
    existing = _read_plist(path)
    if existing.get("Label") != label:
        raise ValueError(f"LaunchAgent belongs to another service: {path}")
    return existing


def _install_overrides(args):
    roots = None
    if args.allowed_roots is not None:
        if args.role == "subagent":
            raise ValueError("--allowed-roots requires --role host or all")
        roots, valid = mcp_common.parse_allowed_roots_env(args.allowed_roots)
        if not valid:
            raise ValueError("--allowed-roots requires colon-separated absolute paths without '..' or control characters")
    daemon_options = {
        "SUBAGENT_MAX_CONCURRENT_TASKS": args.max_concurrent_tasks,
        "SUBAGENT_TOOL_APPROVAL_POLICY": args.approval_policy,
        "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": args.approval_allowlist,
        "SUBAGENT_ALLOW_UNRESTRICTED_ROOTS": "1" if args.allow_unrestricted_roots else None,
    }
    if args.role == "host" and args.codesign_identity is not None:
        raise ValueError("--codesign-identity requires --role subagent or all")
    if args.role == "host" and any(value is not None for value in daemon_options.values()):
        raise ValueError("Daemon options require --role subagent or all")
    if args.role == "subagent" and args.max_workers is not None:
        raise ValueError("--max-workers requires --role host or all")
    return {
        "subagent": daemon_options,
        "host": {
            "GEMINI_BUS_MAX_WORKERS": args.max_workers,
            "GEMINI_BUS_ALLOWED_ROOTS": os.pathsep.join(roots) if roots is not None else None,
        },
    }


def _install(args):
    overrides = _install_overrides(args)
    plans = []
    targets = set()
    for role in _roles(args.role):
        path = _plist_path(role)
        existing = _validate_plist_target(path, _label(role))
        target = mcp_common.fold_path(os.path.realpath(path))
        if target in targets:
            raise ValueError(f"Multiple LaunchAgents target {path}")
        targets.add(target)
        data = _render_service(role, existing)
        settings = data["EnvironmentVariables"]
        settings.update({k: str(v) for k, v in overrides[role].items() if v is not None})
        if role == "subagent":
            install_dir = Path(settings["GEMINI_SUBAGENT_INSTALL_DIR"])
            _validate_install_dir(install_dir)
            _codesign_identity(args.codesign_identity, install_dir / f"{LAUNCHER.name}.identity")
        plans.append((role, path, data, plistlib.dumps(data, sort_keys=False)))

    for role, path, data, serialized in plans:
        print(f"{'[dry-run] ' if args.dry_run else ''}{_label(role)} -> {path}")
        if role == "host":
            from .host.mcp_server import SERVER_INSTRUCTIONS

            print(f"Gemini Desktop Local MCP command: {_bin('host-mcp')}")
            print("Recommended Gemini Desktop Local MCP Description")
            print(SERVER_INSTRUCTIONS)
        if args.dry_run:
            continue
        if role == "subagent":
            install_dir = Path(data["EnvironmentVariables"]["GEMINI_SUBAGENT_INSTALL_DIR"])
            helper_bin = Path(data["EnvironmentVariables"]["GEMINI_SUBAGENT_HELPER_BIN"])
            _mark_install_dir(install_dir)
            _build_launcher(
                args.codesign_identity,
                install_dir=install_dir,
                daemon_bin=_bin("daemon"),
                helper_bin=helper_bin,
            )
            ax_client.ensure_helper_binary(helper_bin=helper_bin)
        base = Path(data["StandardOutPath"]).parent.parent
        (sub_db if role == "subagent" else host_db).init_db(base)
        _write(path, serialized, mode=0o600)
        if not args.no_load:
            _launchctl_reload(f"gui/{os.getuid()}", _label(role), path)
    return 0


def _install_vm_service(args):
    label = vm_bridge.VM_LAUNCHAGENT_LABEL
    path = vm_bridge.vm_plist_path()
    _validate_plist_target(path, label)

    config = vm_bridge.load_vm_config(args.config)
    log_dir = sub_db.get_logs_dir()
    data = vm_bridge.render_vm_launchagent(config, tart_bin=args.tart_bin, log_dir=log_dir)
    print(f"{'[dry-run] ' if args.dry_run else ''}{label} -> {path}")
    if not args.dry_run:
        mcp_common.ensure_private_dir(log_dir.parent)
        mcp_common.ensure_private_dir(log_dir)
        _write(path, plistlib.dumps(data, sort_keys=False), mode=0o600)
        if not args.no_load:
            _launchctl_reload(f"gui/{os.getuid()}", label, path)
    return 0


def _config(path):
    text = path.read_bytes().decode() if path.exists() else ""
    codex = path.suffix == ".toml"
    data = (tomllib.loads(text) if codex else json.loads(text)) if text.strip() else {}
    key = "mcp_servers" if codex else "mcpServers"
    if not isinstance(data, dict) or not isinstance(data.setdefault(key, {}), dict):
        raise ValueError(f"Invalid {key} in {path}")
    return text, data, data[key]


def _scan_toml_line(line: str, ml_delim: str | None, bracket_depth: int) -> tuple[str | None, int]:
    i = 0
    n = len(line)
    while i < n:
        if ml_delim == '"""':
            if line[i] == "\\":
                i += 2
                continue
            if line.startswith('"""', i):
                end = i
                while end < n and line[end] == '"':
                    end += 1
                ml_delim = None
                i = end
                continue
            i += 1
            continue
        if ml_delim == "'''":
            if line.startswith("'''", i):
                end = i
                while end < n and line[end] == "'":
                    end += 1
                ml_delim = None
                i = end
                continue
            i += 1
            continue
        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i):
            ml_delim = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            ml_delim = "'''"
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            i += 1
            while i < n and line[i] != "'":
                i += 1
            if i < n:
                i += 1
            continue
        if ch in "[{":
            bracket_depth += 1
        elif ch in "]}":
            bracket_depth = max(0, bracket_depth - 1)
        i += 1
    return ml_delim, bracket_depth


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_string(key)


def _codex_config(text, data, entry):
    # Preserve comments, formatting and unrelated tables. Verify the entire parsed
    # document after surgery, including arrays of tables and multiline strings.
    sections = []
    skip = False
    ml_delim: str | None = None
    bracket_depth = 0
    for line in re.findall(r"[^\n]*\n|[^\n]+", text):
        is_header = False
        if ml_delim is None and bracket_depth == 0 and line.lstrip().startswith("["):
            try:
                header = tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                pass
            else:
                is_header = True
                servers_tbl = header.get("mcp_servers")
                skip = isinstance(servers_tbl, dict) and NAME in servers_tbl
        if not is_header:
            ml_delim, bracket_depth = _scan_toml_line(line, ml_delim, bracket_depth)
        if not skip:
            sections.append(line)
    args_literal = "[" + ", ".join(_toml_string(item) for item in entry["args"]) + "]"
    lines = [
        "[mcp_servers.gemini-subagent]",
        f"command = {_toml_string(entry['command'])}",
        f"args = {args_literal}",
        "tool_timeout_sec = 300",
        "",
        "[mcp_servers.gemini-subagent.env]",
    ]
    lines.extend(
        f"{_toml_key(key)} = {_toml_string(value)}" for key, value in entry["env"].items()
    )
    prefix = "".join(sections).rstrip(" \t\r\n")
    block = "\n".join(lines) + "\n"
    result = f"{prefix}\n\n{block}" if prefix else block
    if tomllib.loads(result) != data:
        raise ValueError("Cannot safely update Codex MCP table")
    return result


def _skill():
    for source in (PROJECT / "skills" / NAME / "SKILL.md", PACKAGE / "skills" / NAME / "SKILL.md"):
        if source.is_file():
            return source.read_bytes()
    from .subagent.mcp_server import SUBAGENT_SERVER_INSTRUCTIONS

    return (
        f"---\nname: {NAME}\ndescription: Delegate a project task to Gemini.app via MCP.\n---\n\n"
        "Use dispatch_subagent with an absolute project cwd and a self-contained prompt. "
        "Never dispatch from Gemini.app or a host command.\n\n" + SUBAGENT_SERVER_INSTRUCTIONS
    ).encode()


def _validate_setup_dir(target, home, forbidden):
    if not _contains(home, target) or any(_contains(root, target) for root in forbidden):
        raise ValueError(f"Unsafe installation path {target}")
    # mkdir(parents=True) needs a real directory at the first existing component.
    parent = target
    while not os.path.lexists(parent):
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError(f"Invalid installation directory {parent}")


def _validate_setup_file(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Unsafe installation file {path}")


def _setup_mcp_args(args):
    mcp_args = ["--vm"] if args.vm or args.vm_config is not None else []
    if args.vm_config is not None:
        raw_vm_config = args.vm_config
        if not raw_vm_config.strip() or has_control_chars(raw_vm_config):
            raise ValueError("Invalid --vm-config path")
        raw_vm_config.encode("utf-8")
        expanded = Path(raw_vm_config).expanduser()
        if expanded.is_symlink():
            raise ValueError(f"Refusing symlinked --vm-config: {expanded}")
        resolved = expanded.resolve()
        if has_control_chars(str(resolved)):
            raise ValueError("Invalid --vm-config path")
        if resolved.is_dir():
            raise ValueError(f"--vm-config cannot be a directory: {resolved}")
        mcp_args.extend(["--vm-config", str(resolved)])
    return mcp_args


def _setup(args):
    home = args.home.expanduser().resolve()
    mcp_args = _setup_mcp_args(args)
    shared = home / ".agents/skills" / NAME
    forbidden = [home / ".gemini/skills", home / ".gemini/config/skills"]
    link = home / ".codex/skills" / NAME
    plans = []
    for agent in CONFIGS if args.agent == "all" else [args.agent]:
        path = home / CONFIGS[agent]
        skill = shared if agent in ("antigravity", "codex") else home / f".{agent}/skills" / NAME
        _validate_setup_dir(path.parent, home, forbidden)
        _validate_setup_dir(skill, home, forbidden)
        _validate_setup_file(path)
        _validate_setup_file(skill / "SKILL.md")
        update_link = False
        if agent == "codex":
            _validate_setup_dir(link.parent, home, forbidden)
            if not link.is_symlink() and (link.exists() or _contains(link, shared)):
                raise ValueError(f"Cannot replace existing skill directory {link}")
            update_link = not link.is_symlink() or os.path.realpath(link) != os.path.realpath(shared)
        text, data, servers = _config(path)
        long_wait = agent in ("antigravity", "codex")
        managed_env = {
            "PATH": f"{_bin('mcp').parent}:{home}/.local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:"
            "/usr/local/bin:/usr/local/sbin:/usr/bin:/bin:/usr/sbin:/sbin",
            "SUBAGENT_DEFAULT_WAIT_SECONDS": "120" if long_wait else "45",
            "SUBAGENT_MAX_WAIT_SECONDS": "150" if long_wait else "55",
        }
        existing_entry = servers.get(NAME)
        existing_env = existing_entry.get("env") if isinstance(existing_entry, dict) else None
        settings = {}
        if isinstance(existing_env, dict):
            for k, v in existing_env.items():
                if isinstance(k, str) and isinstance(v, str):
                    settings[k] = v
        settings.update(managed_env)
        if mcp_args:
            settings.pop("GEMINI_BUS_DIR", None)
            settings.pop("SUBAGENT_STATE_DIR", None)
        else:
            settings.pop("SUBAGENT_VM_MODE", None)
            settings.pop("SUBAGENT_VM_CONFIG", None)
            settings["GEMINI_BUS_DIR"] = str(host_db.get_bus_dir() if os.getenv("GEMINI_BUS_DIR") else home / ".local/state/gemini-bus")
            settings["SUBAGENT_STATE_DIR"] = str(
                sub_db.get_state_dir() if os.getenv("SUBAGENT_STATE_DIR") else home / ".local/state" / NAME
            )
        entry = {"command": str(_bin("mcp")), "args": mcp_args, "env": settings}
        if agent == "codex":
            entry["tool_timeout_sec"] = 300
        changed = servers.get(NAME) != entry
        servers[NAME] = entry
        if changed:
            if path.exists():
                _validate_setup_file(path.with_name(path.name + ".bak"))
            text = (
                _codex_config(text, data, entry)
                if agent == "codex"
                else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            )
        plans.append((agent, path, text.encode() if changed else None, skill, update_link, "gemini-app" in servers))

    skill_data = _skill()
    for agent, path, data, skill, update_link, legacy in plans:
        if legacy:
            print(
                f"Warning: legacy gemini-app MCP in {path}. Disable it to prevent competing AX UI actions.",
                file=sys.stderr,
            )
        print(f"{'[dry-run] ' if args.dry_run else ''}{agent}: {path} -> {skill}/SKILL.md")
        if args.dry_run:
            continue
        if data is not None:
            _write(path, data, backup=True)
        _write(skill / "SKILL.md", skill_data)
        if update_link:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink():
                link.unlink()
            link.symlink_to(shared, target_is_directory=True)
    return 0


def _inspect(module, initialize):
    pool = sub_db.EMPTY_POOL.copy()
    quarantined = None
    missing = False

    try:
        if initialize:
            module.init_db()
        # Each DB helper opens one connect_db_readonly snapshot, including
        # the pool counts or quarantine rows used by the readiness checks.
        if module is sub_db:
            directory = sub_db.get_state_dir()
            result = sub_db.readonly_subagent_snapshot(directory)
            if result is None:
                raise FileNotFoundError(sub_db.get_db_path(directory))
            pool = result["pool"]
        else:
            result = host_db.inspect_db_readonly(host_db.get_bus_dir())
            quarantined = mcp_common.validate_quarantined_workspaces(result.get("quarantined"))
        ready = result["schema_ready"] and result.get("journal_mode", "wal") == "wal"
        fields = {"db_ok": True, "schema_ready": ready, "db_error": None}
    except FileNotFoundError as exc:
        missing = True
        fields = {"db_ok": False, "schema_ready": False, "db_error": str(exc)}
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        fields = {"db_ok": False, "schema_ready": False, "db_error": str(exc)}
    return fields, (pool if module is sub_db else quarantined), missing


def _tool_info(server):
    from mcp.types import ListToolsResult

    tools = asyncio.run(server.list_tools())
    wire = ListToolsResult(tools=tools).model_dump(mode="json", exclude_none=True)
    return {
        "mcp_tools": sorted(tool.name for tool in tools),
        "mcp_tools_bytes": len(json.dumps(wire, ensure_ascii=False).encode()),
    }


def _bundle_status(install_dir: Path) -> tuple[Path, bool]:
    bundle = install_dir / "GeminiSubagent.app"
    launcher = bundle / LAUNCHER
    info_path = bundle / "Contents/Info.plist"
    try:
        if (
            bundle.is_symlink()
            or not bundle.is_dir()
            or info_path.parent.is_symlink()
            or launcher.parent.is_symlink()
            or launcher.is_symlink()
            or not launcher.is_file()
            or not os.access(launcher, os.X_OK)
            or info_path.is_symlink()
            or not info_path.is_file()
        ):
            return bundle, False
        info = plistlib.loads(info_path.read_bytes())
        ok = (
            isinstance(info, dict)
            and info.get("CFBundleIdentifier") == _label("subagent")
            and info.get("CFBundleExecutable") == LAUNCHER.name
        )
        return bundle, ok
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return bundle, False


def _read_backup_warning_suppressed(alias: str | None) -> bool | None:
    if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", alias):
        return None
    override = os.getenv("GEMINI_SUBAGENT_PLIST", "").strip()
    try:
        path = Path(override).expanduser() if override else Path.home() / "Library/Preferences/com.google.GeminiMacOS.plist"
        raw, truncated = sub_db.safe_read_regular_file(path)
        if truncated:
            return None
        data = plistlib.loads(raw)
    except (OSError, RuntimeError, ValueError, ExpatError, plistlib.InvalidFileException):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(f"{alias}_backup_warning_suppressed_for_all")
    return bool(value) if isinstance(value, (bool, int)) else False


def _gemini_version() -> str | None:
    limit = 2 * 1024 * 1024
    try:
        with mcp_common._directory_fd(APP / "Contents") as parent:
            fd = os.open("Info.plist", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid not in (0, os.geteuid()):
                return None
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return None
        data = plistlib.loads(raw)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return None
    version = data.get("CFBundleShortVersionString") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def _ax_check_error(check) -> str | None:
    raw = check.get("code")
    if raw is not None and type(raw) is not int and not isinstance(raw, str):
        return "invalid_ax_check_code"
    try:
        code = 0 if raw is None else int(raw)
    except (TypeError, ValueError):
        return "invalid_ax_check_code"
    if code or check.get("ok") is not True:
        return str(check.get("error") or f"ax_check_failed (code {code})")
    return None


def _gemini(info, daemon, daemon_alive, enabled, *, helper_override: str = ""):
    binary = Path(info["helper_bin"])
    external = bool(helper_override) and not ax_client.hash_path(binary).exists()
    ax_error = ax_client.helper_binary_error(info, external=external)
    ax_check = daemon.get("ax_check") if isinstance(daemon, dict) else None
    check = {}
    usable = False
    if ax_error is None and enabled:
        if not daemon_alive:
            ax_error = "daemon_offline"
        elif not isinstance(ax_check, dict):
            ax_error = "ax_check_unavailable"
        else:
            check = ax_check
            ax_error = _ax_check_error(check)
            usable = ax_error is None
    folders = check.get("connected_folders")
    active_alias = check.get("active_user_alias")
    result = {
        "installed": check.get("gemini_installed", check.get("installed", APP.is_dir())),
        "version": check.get("gemini_version", check.get("version", _gemini_version())),
        "running": check.get("gemini_running", check.get("running")),
        "ax_trusted": check.get("trusted", check.get("ax_trusted")),
        "active_user_alias": active_alias,
        "backup_warning_suppressed": _read_backup_warning_suppressed(active_alias),
        "screen_locked": check.get("screen_locked"),
        "password_required": check.get("password_required"),
        "display_asleep": check.get("display_asleep"),
        "main_window_ready": check.get("main_window_ready"),
        "sidebar_ready": check.get("sidebar_ready"),
        "ui_warning": check.get("ui_warning"),
        "connected_folders": sorted(
            {os.path.realpath(p) for p in folders if isinstance(p, str) and p.startswith("/") and "\0" not in p}
        )
        if isinstance(folders, list)
        else [],
        "ax_check_source": "daemon_state",
        "ax_check_at": check.get("checked_at"),
        "ax_check_error": ax_error,
    }
    if isinstance(check.get("landmarks"), dict) and check["landmarks"]:
        result["landmarks"] = check["landmarks"]
    return result, bool(usable)


def _intersection(folders, state, quarantined, *, allow_unrestricted_roots=False):
    roots = sorted(set(policy.parse_allowed_roots(state.get("allowed_roots"))))
    effective = []
    for target in sorted(set(roots + folders)):
        decision = policy.evaluate_dual_allowlist(
            target,
            connected_folders=folders,
            host_state=state,
            quarantined_workspaces=quarantined,
            allow_unrestricted_roots=allow_unrestricted_roots,
        )
        if decision["ok"]:
            effective.append(target)
    return {
        "connected_folders": folders,
        "gemini_bus_allowed_roots": roots,
        "effective_dispatch_roots": effective,
        "connected_only": [f for f in folders if f not in effective and not any(policy.paths_overlap(f, r) for r in roots)],
        "allowed_only": [r for r in roots if not any(policy.paths_overlap(r, f) for f in folders)],
    }


def _agents():
    home = Path.home()
    result = {}
    for agent, relative in CONFIGS.items():
        try:
            servers = _config(home / relative)[2]
        except (OSError, ValueError):
            servers = {}
        result[f"{agent}_mcp"] = NAME in servers
    result["shared_skill_installed"] = (home / ".agents/skills" / NAME / "SKILL.md").is_file()
    result["gemini_recursive_skills_detected"] = policy.detect_recursive_skill_files(home)
    return result


def _is_private_regular(info: os.stat_result, euid: int) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == euid
        and stat.S_IMODE(info.st_mode) == 0o600
    )


def _state_mode(directory):
    try:
        euid = os.geteuid()
        dir_info = os.lstat(directory)
        mode = oct(stat.S_IMODE(dir_info.st_mode))
        if not (
            stat.S_ISDIR(dir_info.st_mode)
            and dir_info.st_uid == euid
            and stat.S_IMODE(dir_info.st_mode) == 0o700
        ):
            return mode, False
        files = (
            "subagent.db",
            "subagent.db-wal",
            "subagent.db-shm",
            "subagent.db-journal",
            "subagent_state.json",
            "ax.lock",
            "subagent.lock",
            "ax_check.request",
        )
        for name in files:
            try:
                info = os.lstat(directory / name)
            except FileNotFoundError:
                continue
            if not _is_private_regular(info, euid):
                return mode, False
        logs_dir = directory / "logs"
        try:
            logs_info = os.lstat(logs_dir)
        except FileNotFoundError:
            return mode, True
        if not (
            stat.S_ISDIR(logs_info.st_mode)
            and logs_info.st_uid == euid
            and stat.S_IMODE(logs_info.st_mode) == 0o700
        ):
            return mode, False
        for name in os.listdir(logs_dir):
            try:
                entry_info = os.lstat(logs_dir / name)
            except FileNotFoundError:
                continue
            if not _is_private_regular(entry_info, euid):
                return mode, False
        return mode, True
    except OSError:
        return None, False


_system_boot_epoch = mcp_common.system_boot_epoch


def _daemon_plist_status(plist):
    if plist.is_symlink() or not plist.is_file():
        return False, {}, os.path.lexists(plist)
    try:
        config = _read_plist(plist)
        if config.get("Label") != _label("subagent"):
            return True, {}, True
        drift = config != _render_service("subagent", config, include_ambient_env=False)
        return True, config, drift
    except (OSError, ValueError):
        return True, {}, True


def _doctor(args):
    from .host.mcp_server import mcp as host_server
    from .subagent import mcp_server as sub_mcp

    north = args.role != "host"
    south = args.role != "subagent"
    system = {
        "os": platform.system(),
        "arch": platform.machine(),
        "macos_version": platform.mac_ver()[0],
        "python_version": platform.python_version(),
        **env.resolve_tools(("swiftc", "clang", "uv")),
    }
    n, pool, _ = _inspect(sub_db, north and not args.read_only)
    s, quarantine, host_missing = _inspect(host_db, south and not args.read_only)
    try:
        directory = sub_db.get_state_dir()
        daemon = sub_db.read_daemon_state() or {}
    except OSError:
        directory = Path(os.getenv("SUBAGENT_STATE_DIR") or "~/.local/state/gemini-subagent").expanduser()
        daemon = {}
    mode, private = _state_mode(directory)
    plist = _plist_path("subagent")
    plist_exists, config, drift = _daemon_plist_status(plist)
    install_dir = _effective_install_dir(config)
    bundle, bundle_ok = _bundle_status(install_dir)
    plist_env = config.get("EnvironmentVariables", {}) if isinstance(config, dict) else {}
    helper_target = _effective_helper_bin(install_dir, config)
    managed = ax_client.is_managed_helper_path(helper_target, env={"GEMINI_SUBAGENT_INSTALL_DIR": str(install_dir)})
    helper_override = "" if managed else str(helper_target)
    helper = ax_client.check_helper_binary_readonly(helper_bin=helper_target)
    boot_epoch = _system_boot_epoch()
    alive, age = mcp_common.compute_service_liveness(daemon, boot_epoch=boot_epoch)
    app, usable = _gemini(helper, daemon, alive, north, helper_override=helper_override)
    n.update(
        state_dir=str(directory),
        state_dir_mode=mode,
        helper_bin=str(helper["helper_bin"]),
        helper_exists=helper["exists"],
        helper_executable=bool(helper.get("executable", helper["exists"] and os.access(helper["helper_bin"], os.X_OK))),
        helper_arch_ok=helper["arch_ok"],
        helper_quarantined=helper["quarantined"],
        helper_stale=helper["stale"],
        bundle_path=str(bundle),
        bundle_ok=bundle_ok,
        daemon_alive=alive,
        daemon_pid=daemon.get("daemon_pid"),
        heartbeat_age_seconds=age,
        version_compatible=mcp_common.is_version_compatible(__version__, daemon.get("daemon_version")),
        ax_latency_median_sec=daemon.get("ax_latency_median_sec"),
        ax_slow_warning=bool(daemon.get("ax_slow_warning")),
        plist_path=str(plist),
        plist_exists=plist_exists,
        plist_drift=drift,
        pool=pool,
        **_tool_info(sub_mcp.mcp),
    )

    worker = host_db.read_host_state() or {}
    live, age = mcp_common.compute_service_liveness(worker, boot_epoch=boot_epoch)
    if host_missing:
        quarantine = mcp_common.validate_quarantined_workspaces(worker.get("quarantined_workspaces", []))
    path = worker.get("path")
    s.update(
        bus_dir=str(host_db.get_bus_dir()),
        worker_alive=live,
        worker_pid=worker.get("worker_pid"),
        worker_version=worker.get("worker_version"),
        worker_degraded=bool(worker.get("degraded")),
        pending_completions=worker.get("pending_completions", 0),
        heartbeat_age_seconds=age,
        allow_host_commands=worker.get("allow_host_commands"),
        env_source=worker.get("env_source"),
        env_degraded=bool(worker.get("env_degraded")),
        quarantined_workspaces=quarantine,
        tools=env.resolve_tools(env_path=path) if isinstance(path, str) and path else {},
        **_tool_info(host_server),
    )
    agents = _agents()
    settings = {**os.environ, **plist_env}
    sec = policy.resolve_daemon_security_state(daemon, daemon_alive=alive, env_map=os.environ if alive else settings)
    unrestricted = (
        daemon["allow_unrestricted_roots"] is True
        if alive and "allow_unrestricted_roots" in daemon
        else settings.get("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS") == "1"
    )
    intersection = _intersection(
        app["connected_folders"], worker, quarantine, allow_unrestricted_roots=unrestricted
    )
    n["allow_fresh_conversation"] = True
    n["allow_unrestricted_roots"] = unrestricted
    host_allow = worker.get("allow_host_commands", True) is True
    security = {
        "dispatch_enabled": sec["allow_dispatch"],
        "host_commands_enabled": live and host_allow,
        "tool_approval_policy": sec["policy"],
        "tool_approval_allowlist": sorted(sec["allowlist"]),
        "dual_allowlist_ok": bool(intersection["effective_dispatch_roots"]),
        "state_perms_ok": private,
        "anti_recursion_ok": not agents["gemini_recursive_skills_detected"]
        and os.getenv("SUBAGENT_ALLOW_NESTED") != "1",
    }
    report = {
        "role": args.role,
        "read_only": args.read_only,
        "platform": system,
        "northbound": n,
        "gemini_app": app,
        "allowlist_intersection": intersection,
        "southbound_host": s,
        "host_agents": agents,
        "security": security,
    }
    report.update(_doctor_checks(report, usable, install_dir, host_allow))
    return _doctor_result(args, report)


def _doctor_checks(report, usable, install_dir, host_allow):
    n, s = report["northbound"], report["southbound_host"]
    app, agents, security = report["gemini_app"], report["host_agents"], report["security"]
    south = report["role"] != "subagent"
    alive = n["daemon_alive"]
    quarantine = s["quarantined_workspaces"]
    issues, hints = [], []
    ok = True
    layers = {"subagent": (n, 5000), "host": (s, 4500)}
    for role in _roles(report["role"]):
        layer, byte_limit = layers[role]
        ok &= layer["db_ok"]
        if not layer["schema_ready"]:
            issues.append(f"{role} database not ready: {layer['db_error'] or 'schema or journal mode'}")
        if len(layer["mcp_tools"]) != 6 or layer["mcp_tools_bytes"] > byte_limit:
            issues.append(f"{role} MCP tool contract mismatch")
    if report["role"] != "host":
        ax_err = app["ax_check_error"]
        checks = [
            (alive, "Subagent daemon offline"),
            (not alive or n["version_compatible"], "Incompatible daemon version"),
            (security["state_perms_ok"], "Unsafe or missing subagent state permissions"),
            (
                usable,
                f"AX helper unavailable or environment check failed: {ax_err}"
                if ax_err
                else "AX helper unavailable or environment check failed",
            ),
            (not n["plist_exists"] or n["bundle_ok"], "GeminiSubagent.app bundle or launcher missing or invalid"),
            (app["installed"], "Gemini.app is not installed"),
            (app["ax_trusted"], "Gemini.app Accessibility permission unavailable"),
            (
                not any(app[k] for k in ("screen_locked", "password_required", "display_asleep")),
                "Screen locked or asleep",
            ),
            (app["connected_folders"], "No connected Gemini.app folders"),
            (not n["plist_drift"], "Daemon LaunchAgent plist drift"),
            (security["dispatch_enabled"], "Dispatch disabled"),
            (security["anti_recursion_ok"], "Recursive Gemini skill detected or recursion protection disabled"),
        ]
        issues.extend(message for passed, message in checks if not passed)
        if south and not security["dual_allowlist_ok"]:
            issues.append("Empty effective dispatch roots in dual allowlist intersection")
        if app["backup_warning_suppressed"] is False and any(
            Path(folder).is_relative_to("/Volumes/My Shared Files") for folder in app["connected_folders"]
        ):
            alias = app["active_user_alias"]
            hints.append(
                f"VirtioFS backup warning is not suppressed for {alias}. Run: "
                f"defaults write com.google.GeminiMacOS {alias}_backup_warning_suppressed_for_all -bool true"
            )
        if n["ax_slow_warning"]:
            hints.append("Slow AX responses")
        if not n["plist_exists"]:
            hints.append("Daemon LaunchAgent not installed")
        if not app["ax_trusted"]:
            try:
                identity = _saved_identity(install_dir / "gemini-subagent-launcher.identity")
            except (OSError, ValueError):
                identity = None
            if identity == "-":
                hints.append(
                    "An upgrade can change the code hash of an ad-hoc signature. Re-enable GeminiSubagent.app "
                    "in System Settings > Privacy & Security > Accessibility or reinstall with --codesign-identity ID."
                )
        if app["running"] is False:
            hints.append("Gemini.app is not running")
        if alive and usable and app.get("ui_warning"):
            hints.append(f"Gemini.app UI warning: {app['ui_warning']}")
        hints.extend(f"Optional {agent} MCP not configured" for agent in CONFIGS if not agents[f"{agent}_mcp"])
    if south:
        if not s["worker_alive"]:
            issues.append("Host worker offline")
        elif not mcp_common.is_version_compatible(host_version, s["worker_version"]):
            issues.append("Incompatible host worker version")
        if s["worker_degraded"] or s["pending_completions"]:
            issues.append("Host worker persistence degraded")
        if quarantine:
            issues.append("Host workspaces quarantined")
        if not host_allow:
            issues.append("Host commands disabled")
        if s["env_degraded"]:
            hints.append("Host login shell environment degraded")
    # Degraded host quarantine snapshots also defer subagent daemon claims.
    if quarantine is None:
        issues.append("Host workspace quarantine status unavailable")
    return {"ok": ok, "ready": not issues, "issues": issues, "hints": hints}


def _vm_doctor(args):
    return _doctor_result(args, vm_bridge.vm_doctor(args.config, read_only=args.read_only))


def _doctor_result(args, report):
    if args.json:
        _print_json(report)
    else:
        print("READY" if report["ready"] else "NOT READY")
        for key, value in report.items():
            if isinstance(value, dict) or key in ("config_path", "mounts", "vm_plist_exists", "vm_plist_drift"):
                print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        for message in report["issues"]:
            print(f"Issue: {message}")
        for message in report["hints"]:
            print(f"Hint: {message}")
    return int(not report["ready" if args.strict else "ok"])


_SUBAGENT_FIELDS = (
    "id", "status", "app_state", "conv_id", "cwd", "result_path", "exit_code", "error",
    "created_at", "updated_at", "finished_at",
)
_HOST_FIELDS = ("id", "status", "cwd", "log_path", "exit_code", "created_at", "updated_at", "finished_at")


def _validated_task_ids(role, task_ids):
    ids = task_ids or []
    for task_id in ids:
        if role != "host" and sub_db.SUBAGENT_TASK_ID_RE.fullmatch(task_id):
            continue
        if role != "subagent" and host_db.validate_task_id(task_id):
            continue
        raise ValueError("Invalid task ID" if role == "all" else f"Invalid {role} task ID")
    return list(dict.fromkeys(ids))


def _attach_result_progress(row):
    status = row.get("status")
    if status == "done":
        return row
    cwd, tid = row.get("cwd"), row.get("id")
    if not isinstance(cwd, str) or not cwd or not isinstance(tid, str):
        return row
    terminal = status in sub_db.TERMINAL_STATUSES
    try:
        size, capped, has_done = sub_db.inspect_task_result(Path(cwd), tid, check_done=terminal)
    except (OSError, ValueError):
        return row
    if capped:
        row["file_truncated"] = True
    else:
        row["result_bytes"] = size
    if terminal:
        row["result_has_done"] = bool(has_done)
    return row


def _maybe_reconcile_status_row(row):
    status = row.get("status")
    if status not in ("timed_out", "interrupted") and not (status == "failed" and row.get("exit_code") != 15):
        return row
    full = sub_db.get_subagent_task(row["id"])
    updated, reconciled = sub_db.maybe_reconcile_subagent_task(full)
    if reconciled and updated is not None:
        row = {key: updated.get(key) for key in _SUBAGENT_FIELDS}
        row["reconciled"] = True
    return row


def _status_snapshot(role, args):
    north = role == "subagent"
    module = sub_db if north else host_db
    ids = _validated_task_ids(args.role, args.task_ids)
    if args.role == "all":
        matches = sub_db.SUBAGENT_TASK_ID_RE.fullmatch if north else host_db.validate_task_id
        ids = [task_id for task_id in ids if matches(task_id)]
    state = (sub_db.read_daemon_state() if north else host_db.read_host_state()) or {}
    service = SERVICES[role]
    snapshot = {
        "role": role, "service": service, "pid": state.get(service + "_pid"),
        "heartbeat_at": state.get("heartbeat_at"), "db_exists": False, "tasks": [],
    }
    try:
        conn = module.connect_db_readonly()
    except FileNotFoundError:
        return snapshot
    snapshot["db_exists"] = True
    with closing(conn):
        if args.task_ids and not ids:
            return snapshot
        table = "subagent_tasks" if north else "tasks"
        fields = _SUBAGENT_FIELDS
        if not north:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            fields = [key if key in columns else f"NULL AS {key}" for key in _HOST_FIELDS]
        query = f"SELECT {', '.join(fields)} FROM {table} "
        cwd = str(args.cwd.expanduser().resolve()) if args.cwd else None
        if ids:
            query += f"WHERE id IN ({','.join('?' for _ in ids)}) AND (? IS NULL OR cwd = ?)"
            rows = conn.execute(query, (*ids, cwd, cwd))
            tasks = {row["id"]: dict(row) for row in rows}
            snapshot["tasks"] = [tasks[key] for key in ids if key in tasks]
        else:
            limit = args.limit if north else min(args.limit, 200)
            query += "WHERE (? IS NULL OR cwd = ?) ORDER BY created_at DESC, rowid DESC LIMIT ?"
            snapshot["tasks"] = [dict(row) for row in conn.execute(query, (cwd, cwd, limit))]
    if north:
        reconcile = getattr(args, "reconcile", False)
        snapshot["tasks"] = [
            _attach_result_progress(_maybe_reconcile_status_row(row) if reconcile else row)
            for row in snapshot["tasks"]
        ]
    return snapshot


def _status(args):
    roles = {role: _status_snapshot(role, args) for role in _roles(args.role)}
    if args.json:
        _print_json({"roles": roles} if args.role == "all" else roles[args.role])
        return
    for role, state in roles.items():
        print(f"{role}: {state['service']} pid={state['pid']} heartbeat={state['heartbeat_at']}")
        if not state["db_exists"]:
            print("No database")
        for task in state["tasks"]:
            print(task["id"], task["status"], task["cwd"], task["created_at"])


def _logs(args):
    north = args.role == "subagent"
    if not north:
        bus_dir = host_db.get_bus_dir()
        if bus_dir.is_symlink():
            raise OSError(f"Refusing symlinked bus directory: {bus_dir}")
        logs_dir = host_db.get_logs_dir()
        if logs_dir.is_symlink():
            raise OSError(f"Refusing symlinked logs directory: {logs_dir}")
    if args.task_id is not None:
        if north:
            if not sub_db.SUBAGENT_TASK_ID_RE.fullmatch(args.task_id):
                raise ValueError("Invalid subagent task ID")
            task = sub_db.get_subagent_task(args.task_id)
            if not task:
                raise ValueError("Unknown subagent task")
            print(task["status"], task["error"] or "")
            source = getattr(args, "source", "result")
            try:
                if source == "log":
                    data, truncated = sub_db.safe_read_regular_file(sub_db.get_task_log_path(args.task_id))
                else:
                    data, truncated = sub_db.safe_read_task_result(Path(task["cwd"]), args.task_id)
                print(data.decode(errors="replace"))
                if truncated:
                    print("[truncated]")
            except FileNotFoundError:
                print("No log yet" if source == "log" else "No result yet")
            return
        paths = [host_db.derive_log_path(args.task_id)]
    else:
        folder = sub_db.get_logs_dir() if north else logs_dir
        names = (
            (
                "subagent_daemon.log",
                "subagent_mcp.log",
                "daemon.launchd.stdout.log",
                "daemon.launchd.stderr.log",
                "vm.launchd.stdout.log",
                "vm.launchd.stderr.log",
            )
            if north
            else output.SERVICE_LOG_FILENAMES
        )
        paths = [folder / name for name in names if os.path.lexists(folder / name)]
    for path in paths:
        with output.open_regular_log_readonly(path, expected_dir=path.parent) as (stream, info):
            stream.seek(max(0, info.st_size - 65536))
            print(f"== {path.name} ==")
            print(stream.read(65536).decode(errors="replace"))


def _guest_status(stdout, mounts):
    payload = vm_bridge.translate_guest_payload(json.loads(stdout or ""), mounts)
    if not isinstance(payload, dict):
        raise ValueError("Invalid guest status response")
    # log_path is specific to host tasks and is not a generic bridge path key.
    roles = payload.get("roles", {"single": payload})
    if not isinstance(roles, dict):
        raise ValueError("Invalid guest status roles")
    for state in roles.values():
        if not isinstance(state, dict) or not isinstance(state.get("tasks"), list):
            raise ValueError("Invalid guest task list")
        for task in state["tasks"]:
            if not isinstance(task, dict):
                raise ValueError("Invalid guest task")
            if isinstance(task.get("log_path"), str):
                task["log_path"] = mounts.translate_guest_path_best_effort(task["log_path"])
    return payload


def _vm_operation(args):
    if args.command == "restart" and args.role == "all":
        # The host LaunchAgent has a fixed label and can restart an offline VM.
        label = vm_bridge.VM_LAUNCHAGENT_LABEL
        explicit_cfg = args.vm_config if args.vm_config is not None else (os.environ.get(vm_bridge.VM_CONFIG_ENV) or None)
        if explicit_cfg is not None:
            config = vm_bridge.load_vm_config(explicit_cfg, validate_ssh_key=False)
            installed = _validate_plist_target(vm_bridge.vm_plist_path(), label)
            arguments = installed.get("ProgramArguments")
            if installed and (not isinstance(arguments, list) or arguments[-1:] != [config.vm_name]):
                raise ValueError(f"The installed VM LaunchAgent does not target {config.vm_name}")
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], check=True)
        return 0

    config = vm_bridge.load_vm_config(args.vm_config)
    mounts = vm_bridge.MountTable(config.mounts)
    argv = [args.command, "--role", args.role]
    if args.command == "status":
        argv.extend(["--limit", str(args.limit)])
        if args.cwd:
            cwd = mounts.host_to_guest(str(args.cwd.expanduser().resolve()), require_exists=False)
            argv.extend(["--cwd", cwd])
        if args.json:
            argv.append("--json")
        if getattr(args, "reconcile", False):
            argv.append("--reconcile")
        for task_id in _validated_task_ids(args.role, args.task_ids):
            argv.extend(["--task-id", task_id])
    elif args.command == "logs":
        if getattr(args, "source", "result") != "result":
            argv.extend(["--source", args.source])
        if args.task_id is not None:
            argv.extend(["--", args.task_id])
    elif args.command == "clean":
        argv.extend(["--keep-days", str(args.keep_days), "--keep-min", str(args.keep_min)])
        if args.dry_run:
            argv.append("--dry-run")
    try:
        result = vm_bridge.run_remote_cli(config, argv)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    if result.stderr:
        sys.stderr.write(mounts.replace_guest_paths_in_text(result.stderr))
    if args.command == "status" and args.json and result.returncode == 0:
        _print_json(_guest_status(result.stdout, mounts))
    elif result.stdout:
        sys.stdout.write(mounts.replace_guest_paths_in_text(result.stdout))
    return result.returncode


def _poll_tasks(ids, config, mounts, remaining):
    if config is None:
        tasks = {}
        for task_id in ids:
            task = sub_db.get_subagent_task(task_id)
            if task is None:
                continue
            task, reconciled = sub_db.maybe_reconcile_subagent_task(task)
            row = {key: task.get(key) for key in _SUBAGENT_FIELDS}
            if reconciled:
                row["reconciled"] = True
            tasks[task_id] = _attach_result_progress(row)
        return tasks

    argv = ["status", "--role", "subagent", "--json", "--reconcile"]
    for task_id in ids:
        argv.extend(["--task-id", task_id])
    # Retain the bridge's normal SSH timeout unless the wait budget is shorter.
    options = {"timeout_sec": remaining} if remaining < 120 else {}
    result = vm_bridge.run_remote_cli(config, argv, **options)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip() or f"Remote status exited with {result.returncode}"
        raise RuntimeError(mounts.replace_guest_paths_in_text(detail))
    rows = _guest_status(result.stdout, mounts).get("tasks")
    if rows is None:
        raise ValueError("Missing guest task list")
    tasks = {}
    for row in rows:
        if row.get("id") not in ids or not isinstance(row.get("status"), str):
            raise ValueError("Invalid guest task status")
        tasks[row["id"]] = row
    return tasks


def _wait(args):
    ids = _validated_task_ids("subagent", args.task_ids)
    config = mounts = None
    if args.vm or args.vm_config is not None:
        config = vm_bridge.load_vm_config(args.vm_config)
        mounts = vm_bridge.MountTable(config.mounts)
    started = time.monotonic()
    deadline = started + min(args.timeout, 7200)
    tasks = {}
    missing = []
    last_error = None
    all_terminal = False
    terminal_ids = []
    any_terminal = False
    satisfied = False
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            tasks = _poll_tasks(ids, config, mounts, remaining)
        except (OSError, RuntimeError, sqlite3.OperationalError, ValueError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
        else:
            last_error = None
            missing = [task_id for task_id in ids if task_id not in tasks]
            terminal_ids = [
                task_id for task_id in ids if task_id in tasks and tasks[task_id]["status"] in sub_db.TERMINAL_STATUSES
            ]
            all_terminal = not missing and len(terminal_ids) == len(ids)
            any_terminal = not missing and bool(terminal_ids)
            satisfied = any_terminal if args.any else all_terminal
            if missing or satisfied:
                break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(args.interval, 60, remaining))

    timed_out = not satisfied and not missing
    if args.json:
        report = {
            "ok": satisfied, "all_terminal": all_terminal, "timed_out": timed_out,
            "missing": missing, "elapsed_seconds": round(time.monotonic() - started, 3), "tasks": tasks,
        }
        if args.any:
            report["any_terminal"] = any_terminal
            report["terminal_task_ids"] = terminal_ids
        if timed_out and last_error:
            report["error"] = last_error
        _print_json(report)
    else:
        for task_id in ids:
            task = tasks.get(task_id, {})
            status = task.get("status", "missing" if task_id in missing else "unknown")
            detail = task.get("result_path") or task.get("error") or ""
            print(f"{task_id} {status} {' '.join(detail.splitlines())}".rstrip())
        if missing:
            print(f"Missing tasks: {', '.join(missing)}", file=sys.stderr)
        if timed_out:
            print("Timed out waiting for tasks" + (f": {last_error}" if last_error else ""), file=sys.stderr)
    return int(not satisfied)


def _read_prompt(args) -> str:
    limit = sub_db.MAX_PROMPT_BYTES
    if args.prompt is not None:
        prompt = args.prompt
        try:
            encoded = prompt.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Prompt must be valid UTF-8.") from exc
        if len(encoded) > limit:
            raise ValueError(f"Prompt exceeds maximum size ({limit} bytes).")
    else:
        if args.prompt_file == "-":
            if hasattr(sys.stdin, "buffer"):
                raw = sys.stdin.buffer.read(limit + 1)
            else:
                raw = sys.stdin.read(limit + 1).encode("utf-8")
        else:
            with open(Path(args.prompt_file).expanduser(), "rb") as stream:
                raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError(f"Prompt exceeds maximum size ({limit} bytes).")
        try:
            prompt = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Prompt must be valid UTF-8: {exc}") from exc
    if not prompt.strip() or "\0" in prompt:
        raise ValueError("Invalid or empty prompt.")
    return prompt


def _unwrap_tool_result(result) -> tuple[dict, bool]:
    text = result.content[0].text if result.content else ""
    payload = json.loads(text) if text else {}
    if not isinstance(payload, dict):
        raise ValueError("Invalid tool response payload")
    return payload, bool(result.isError)


def _parse_guest_json(result, mounts) -> dict:
    raw = (result.stdout or "").strip()
    if not raw:
        detail = (result.stderr or "").strip() or f"Remote command exited with {result.returncode}"
        raise ValueError(mounts.replace_guest_paths_in_text(detail))
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        detail = (result.stderr or raw).strip()
        raise ValueError(mounts.replace_guest_paths_in_text(detail)) from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid guest JSON response")
    return vm_bridge.translate_guest_payload(payload, mounts)


def _emit_cli_payload(payload: dict, is_error: bool, args, summary: str) -> int:
    if args.json:
        _print_json(payload)
    elif is_error:
        print(payload.get("message") or payload.get("error") or "Command failed", file=sys.stderr)
    else:
        print(summary)
    return 1 if is_error else 0


def _forwarded_proxy_env() -> dict[str, str] | None:
    forward = {k: os.environ[k] for k in sorted(vm_bridge.ALLOWLISTED_PROXY_ENV_KEYS) if k in os.environ}
    return forward or None


def _dispatch(args) -> int:
    prompt = _read_prompt(args)
    if not 1 <= args.timeout_minutes <= 120:
        raise ValueError("timeout_minutes must be between 1 and 120.")
    for name, value in (("conv_id", args.conv_id), ("model", args.model)):
        value.encode("utf-8")
        if value != value.strip() or has_control_chars(value):
            raise ValueError(f"Invalid {name}.")
    sub_db.validate_request_id(args.request_id or None)

    if args.vm or args.vm_config is not None:
        config = vm_bridge.load_vm_config(args.vm_config)
        mounts = vm_bridge.MountTable(config.mounts)
        try:
            translated = vm_bridge.translate_tool_arguments("dispatch_subagent", {"cwd": args.cwd}, mounts)
        except vm_bridge.BridgeToolError as exc:
            payload = {"error": exc.error, "message": exc.message, **exc.extra}
            return _emit_cli_payload(payload, True, args, "")
        argv = [
            "dispatch",
            f"--cwd={translated['cwd']}",
            "--prompt-file", "-",
            "--timeout-minutes", str(args.timeout_minutes),
            "--tool-approval-mode", args.tool_approval_mode,
            "--json",
        ]
        if args.conv_id:
            argv.append(f"--conv-id={args.conv_id}")
        if args.model:
            argv.append(f"--model={args.model}")
        if args.request_id:
            argv.append(f"--request-id={args.request_id}")
        if not args.host_commands:
            argv.append("--no-host-commands")
        try:
            result = vm_bridge.run_remote_cli(config, argv, input_text=prompt, env_forward=_forwarded_proxy_env())
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        payload = _parse_guest_json(result, mounts)
        is_error = result.returncode != 0
    else:
        from .subagent import mcp_server as sub_mcp

        result = asyncio.run(
            sub_mcp.dispatch_subagent(
                cwd=args.cwd,
                prompt=prompt,
                conv_id=args.conv_id,
                model=args.model,
                timeout_minutes=args.timeout_minutes,
                request_id=args.request_id,
                tool_approval_mode=args.tool_approval_mode,
                host_commands=args.host_commands,
            )
        )
        payload, is_error = _unwrap_tool_result(result)
    summary = f"{payload.get('task_id', '')} {payload.get('status', '')} {payload.get('cwd', '')}".strip()
    return _emit_cli_payload(payload, is_error, args, summary)


def _cancel(args) -> int:
    if not sub_db.SUBAGENT_TASK_ID_RE.fullmatch(args.task_id):
        raise ValueError("Invalid subagent task ID")
    if args.vm or args.vm_config is not None:
        config = vm_bridge.load_vm_config(args.vm_config)
        mounts = vm_bridge.MountTable(config.mounts)
        argv = ["cancel", "--json"]
        if args.cancel_host_commands:
            argv.append("--cancel-host-commands")
        argv.extend(["--", args.task_id])
        try:
            result = vm_bridge.run_remote_cli(config, argv, env_forward=_forwarded_proxy_env())
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        payload = _parse_guest_json(result, mounts)
        is_error = result.returncode != 0
    else:
        from .subagent import mcp_server as sub_mcp

        result = asyncio.run(
            sub_mcp.cancel_subagent_task(task_id=args.task_id, cancel_host_commands=args.cancel_host_commands)
        )
        payload, is_error = _unwrap_tool_result(result)
    state = "cancelled" if payload.get("cancelled") else "unchanged"
    summary = f"{payload.get('task_id', '')} {payload.get('status', '')} {state}".strip()
    return _emit_cli_payload(payload, is_error, args, summary)


def _operations(args):
    if args.command in ("status", "logs", "clean", "restart") and (args.vm or args.vm_config is not None):
        return _vm_operation(args)
    match args.command:
        case "resolve-mount":
            code, result = ax_client.resolve_mount(str(args.dir.expanduser().resolve()))
            if args.json:
                _print_json(result)
            else:
                print(result.get("mount_dir") or result.get("error") or "No connected folder")
            return int(bool(code or not result.get("ok") or not result.get("mount_dir")))
        case "build-helper":
            print(ax_client.ensure_helper_binary())
        case "refresh-env":
            print(host_db.request_env_refresh())
        case "unlock":
            target = str(args.directory.expanduser().resolve()) if args.directory else None
            _print_json(host_db.unlock_workspace(target, unlock_all=args.all))
        case "logs":
            _logs(args)
        case "status":
            _status(args)
        case _:
            for role in _roles(args.role):
                if args.command == "restart":
                    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{_label(role)}"], check=True)
                elif args.command == "clean":
                    prune = sub_db.prune_subagent_tasks if role == "subagent" else host_db.prune_tasks
                    summary = prune(args.keep_days, args.keep_min, dry_run=args.dry_run)
                    _print_json({"role": role, "dry_run": args.dry_run, **summary})
    return 0


def _nonnegative(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return n


def _positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def _build_parser(entrypoints):
    parser = argparse.ArgumentParser(prog=NAME)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in entrypoints:
        commands.add_parser(name, help=f"Run {name}")
    mcp = commands.add_parser("subagent-mcp", help="Run subagent-mcp")
    doctor = commands.add_parser("doctor", help="Inspect both planes and check dispatch readiness")
    doctor.add_argument("--read-only", action="store_true", help="Do not initialize or migrate databases")
    vm_doctor = commands.add_parser("vm-doctor", help="Check VM mounts, SSH and guest readiness")
    vm_doctor.add_argument("--read-only", action="store_true", default=True, help="Run read-only checks (default)")
    for command in (doctor, vm_doctor):
        command.add_argument("--strict", action="store_true", help="Fail on readiness issues")
    vm_install = commands.add_parser("install-vm-service", help="Install the Tart VM LaunchAgent")
    vm_install.add_argument("--no-load", action="store_true")
    vm_install.add_argument("--tart-bin", metavar="PATH", help="Absolute path to Tart")
    for command in (vm_doctor, vm_install):
        command.add_argument("--config", metavar="PATH", help="VM configuration file")
    install = commands.add_parser("install-service", help="Install macOS LaunchAgents")
    install.add_argument("--no-load", action="store_true")
    install.add_argument("--codesign-identity")
    install.add_argument("--allowed-roots", metavar="PATHS", help="Colon-separated absolute roots for the host worker")
    install.add_argument("--max-concurrent-tasks", type=_positive, metavar="N", help="Daemon task limit")
    install.add_argument("--approval-policy", choices=("deny", "readonly_gemini_bus", "allowlist"))
    install.add_argument("--approval-allowlist", metavar="TOOLS", help="Comma-separated tools for the daemon")
    install.add_argument("--max-workers", type=_positive, metavar="N", help="Host worker limit")
    install.add_argument(
        "--allow-unrestricted-roots", action="store_true",
        help="Allow connected folders when GEMINI_BUS_ALLOWED_ROOTS is empty",
    )
    setup = commands.add_parser("setup-agent", help="Configure MCP and install the delegation skill")
    setup.add_argument("--agent", choices=(*CONFIGS, "all"), required=True)
    setup.add_argument("--home", type=Path, default=Path.home())
    dispatch = commands.add_parser("dispatch", help="Queue a Gemini.app subagent task or followup and return immediately")
    dispatch.add_argument("--cwd", required=True, help="Absolute project directory inside a connected folder")
    prompt_group = dispatch.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt", help="Task brief or followup text")
    prompt_group.add_argument("--prompt-file", metavar="PATH", help="Read UTF-8 prompt from file or '-' for stdin")
    dispatch.add_argument("--conv-id", default="", help="Existing conv_id to continue (empty starts new task)")
    dispatch.add_argument("--model", default="", help="Optional Gemini.app model name")
    dispatch.add_argument("--timeout-minutes", type=_positive, default=15, help="Task timeout in minutes (1..120)")
    dispatch.add_argument("--request-id", default="", help="Optional idempotency key")
    dispatch.add_argument(
        "--no-host-commands", dest="host_commands", action="store_false", default=True,
        help="Disable shell command runner requirement (file-only mode)",
    )
    dispatch.add_argument(
        "--tool-approval-mode", choices=("deny", "readonly_only", "allow_host_commands"), default="deny",
        help="Tool confirmation mode (capped by daemon policy)",
    )
    cancel = commands.add_parser("cancel", help="Request cancellation for a subagent task")
    cancel.add_argument("task_id", metavar="TASK_ID")
    cancel.add_argument(
        "--cancel-host-commands", action="store_true", default=False,
        help="Also cancel overlapping shell commands in the same workspace",
    )
    status = commands.add_parser("status", help="Show heartbeats and recent tasks")
    status.add_argument("--cwd", type=Path)
    status.add_argument("--limit", type=_positive, default=10)
    status.add_argument("--task-id", dest="task_ids", action="append", metavar="ID", help="Look up a task (repeatable)")
    status.add_argument("--reconcile", action="store_true", help="Reconcile late DONE results for eligible terminal tasks")
    wait = commands.add_parser("wait", help="Wait for subagent tasks to reach terminal states")
    wait.add_argument("task_ids", nargs="+", metavar="TASK_ID")
    wait.add_argument("--any", action="store_true", help="Return as soon as any task reaches a terminal state")
    wait.add_argument("--timeout", type=_positive, default=900, help="Seconds to wait (default 900, max 7200)")
    wait.add_argument("--interval", type=_positive, default=10, help="Seconds between polls (default 10, max 60)")
    logs = commands.add_parser("logs", help="Read service logs or task output")
    logs.add_argument("--role", choices=SERVICES, default="subagent")
    logs.add_argument("--source", choices=("result", "log"), default="result", help="Subagent task output: result or event log")
    logs.add_argument("task_id", nargs="?")
    clean = commands.add_parser("clean", help="Prune terminal tasks by age and retention count")
    clean.add_argument("--keep-days", type=_nonnegative, default=14)
    clean.add_argument("--keep-min", type=_nonnegative, default=50)
    restart = commands.add_parser(
        "restart", help="Restart loaded LaunchAgents",
        description="With --vm, restart the Tart VM LaunchAgent, or select --role host/subagent to restart a guest service.",
    )
    for command in (doctor, status, clean, restart, install):
        command.add_argument("--role", choices=(*SERVICES, "all"), default="subagent" if command is install else "all")
    for command in (clean, setup, install, vm_install):
        command.add_argument("--dry-run", action="store_true")
    for command in (mcp, setup, dispatch, cancel, status, wait, logs, clean, restart):
        command.add_argument("--vm", action="store_true", help="Use the configured macOS VM")
        command.add_argument("--vm-config", metavar="PATH", help="VM configuration file (implies --vm)")
    resolve = commands.add_parser("resolve-mount", help="Find the connected folder for a project")
    resolve.add_argument("--dir", type=Path, required=True)
    for command in (doctor, vm_doctor, resolve, dispatch, cancel, status, wait):
        command.add_argument("--json", action="store_true")
    commands.add_parser("build-helper", help="Build the Swift AX helper if needed")
    commands.add_parser("refresh-env", help="Request a worker environment refresh")
    unlock = commands.add_parser("unlock", help="Clear verified workspace quarantines")
    group = unlock.add_mutually_exclusive_group(required=True)
    group.add_argument("directory", nargs="?", type=Path, metavar="DIR")
    group.add_argument("--all", action="store_true")
    return parser


def main(argv=None):
    entrypoints = {
        "host-mcp": "host.mcp_server",
        "daemon": "subagent.daemon",
        "worker": "host.worker",
    }
    parser = _build_parser(entrypoints)
    if argv is None:
        argv = sys.argv[1:]
    args = parser.parse_args(argv)
    if args.command == "subagent-mcp":
        from .subagent import mcp_server

        forwarded = (["--vm"] if args.vm else []) + (
            ["--vm-config", args.vm_config] if args.vm_config is not None else []
        )
        return mcp_server.main(forwarded) or 0
    if args.command in entrypoints:
        from importlib import import_module

        return import_module("." + entrypoints[args.command], __package__).main() or 0
    try:
        handler = {
            "doctor": _doctor,
            "vm-doctor": _vm_doctor,
            "install-service": _install,
            "install-vm-service": _install_vm_service,
            "setup-agent": _setup,
            "dispatch": _dispatch,
            "cancel": _cancel,
            "wait": _wait,
        }.get(args.command, _operations)
        return handler(args)
    except (OSError, ValueError, sqlite3.Error, plistlib.InvalidFileException, subprocess.SubprocessError) as exc:
        message = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
            detail = " ".join(stderr.split())
            if detail:
                message += f": {detail}"
        if getattr(args, "json", False):
            _print_json({"ok": False, "error": message})
        else:
            print(f"{NAME}: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
