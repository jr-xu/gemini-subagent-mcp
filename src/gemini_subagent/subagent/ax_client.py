"""Build and invoke the macOS Accessibility helper."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..mcp_common import fold_path, validate_utf8_text

_NATIVE = Path(__file__).parent / "native"
HELPER_SOURCE_FILES: tuple[Path, ...] = (
    _NATIVE / "ax_confirm.swift",
    _NATIVE / "ax_core.swift",
    _NATIVE / "ax_helper.swift",
    _NATIVE / "ax_ui.swift",
)
HELPER_BINARY_NAME = "gemini-ax-helper"
INSTALL_MARKER_NAME = ".gemini-subagent-install"
_INVALID_TOOL_CHARS = frozenset("*?？[]")
_TOOL_ENV_SCRUB_EXACT = frozenset({"DEVELOPER_DIR", "TOOLCHAINS", "SDKROOT", "__PYVENV_LAUNCHER__"})
_TOOL_ENV_SCRUB_PREFIXES = ("XCRUN_", "SWIFT_", "XCODE_", "DYLD_", "PYTHON", "OPENSSL_")
_SAFE_TOOL_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
HelperResult = tuple[int, dict[str, Any]]


def resolve_install_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the managed install directory from env, install marker, or default."""
    environ = os.environ if env is None else env
    configured = (environ.get("GEMINI_SUBAGENT_INSTALL_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    seen: set[Path] = set()
    anchors = (
        Path(__file__).absolute().parent,
        Path(__file__).resolve().parent,
        Path(sys.prefix).absolute(),
        Path(sys.prefix).resolve(),
    )
    for anchor in anchors:
        for candidate in (anchor, *anchor.parents):
            if candidate in seen:
                continue
            seen.add(candidate)
            marker = candidate / INSTALL_MARKER_NAME
            try:
                if not marker.is_symlink() and marker.is_file():
                    return candidate
            except OSError:
                continue
    return Path.home() / ".local" / "share" / "gemini-subagent"


def is_managed_helper_path(binary: Path, env: Mapping[str, str] | None = None) -> bool:
    # Resolve parent aliases only. The artifact check rejects a symlink at the leaf.
    if binary.is_symlink():
        return False

    def normalized(path: Path) -> str:
        name = os.path.join(os.path.realpath(path.parent), path.name)
        return fold_path(name)

    target = normalized(binary)
    for candidate in (resolve_install_dir(env) / HELPER_BINARY_NAME, _NATIVE / HELPER_BINARY_NAME):
        if target == normalized(candidate):
            return True
        try:
            if os.path.samefile(binary, candidate):
                return True
        except OSError:
            # Either helper may not have been built yet.
            continue
    return False


def get_helper_binary_path(helper_bin: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    override = helper_bin if helper_bin is not None else (environ.get("GEMINI_SUBAGENT_HELPER_BIN") or "").strip()
    if override:
        return Path(override).expanduser().absolute()
    if (environ.get("GEMINI_SUBAGENT_INSTALL_DIR") or "").strip():
        return resolve_install_dir(environ) / HELPER_BINARY_NAME
    local = _NATIVE / HELPER_BINARY_NAME
    if local.is_symlink() or local.is_file():
        return local
    return resolve_install_dir(environ) / HELPER_BINARY_NAME


def hash_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def has_symlinked_artifact(path: Path) -> bool:
    return path.is_symlink() or hash_path(path).is_symlink()


def _resolve_helper_sources(helper_src: Path | Iterable[Path] | None = None) -> tuple[Path, ...]:
    if helper_src is None:
        return HELPER_SOURCE_FILES
    if isinstance(helper_src, (Path, str, os.PathLike)):
        return (Path(helper_src),)
    sources = tuple(Path(path) for path in helper_src)
    if not sources:
        raise ValueError("helper_src must contain at least one Swift source file")
    return sources


def source_sha256(helper_src: Path | Iterable[Path] | None = None) -> str:
    sources = _resolve_helper_sources(helper_src)
    if len(sources) == 1:
        return hashlib.sha256(sources[0].read_bytes()).hexdigest()
    hasher = hashlib.sha256()
    for path in sorted(sources, key=lambda item: item.name):
        data = path.read_bytes()
        hasher.update(f"{path.name}\0{len(data)}\0".encode("utf-8"))
        hasher.update(data)
    return hasher.hexdigest()


def _check_artifact_links(binary: Path) -> None:
    for artifact in (binary, hash_path(binary)):
        try:
            info = artifact.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise OSError(f"Refusing symlinked helper artifact: {artifact}")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Refusing hardlinked or non-regular helper artifact: {artifact}")


def _sanitized_tool_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if env is None else env
    cleaned = {
        key: value
        for key, value in source.items()
        if key not in _TOOL_ENV_SCRUB_EXACT and not key.startswith(_TOOL_ENV_SCRUB_PREFIXES)
    }
    cleaned["PATH"] = _SAFE_TOOL_PATH
    return cleaned


def _probe(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv,
            env=_sanitized_tool_env(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _is_missing_quarantine_xattr(attr: Any, binary: Path) -> bool:
    if attr is None or attr.returncode != 1:
        return False
    stderr = getattr(attr, "stderr", None)
    if not isinstance(stderr, str):
        return False
    return stderr.strip() == f"xattr: {binary}: No such xattr: com.apple.quarantine"


def check_helper_binary_readonly(
    helper_bin: Path | None = None, helper_src: Path | Iterable[Path] | None = None
) -> dict[str, Any]:
    """Inspect a helper without installing, repairing, or executing it."""
    binary = get_helper_binary_path(helper_bin)
    try:
        _check_artifact_links(binary)
        exists = binary.is_file()
    except OSError:
        exists = False
    executable = exists and os.access(binary, os.X_OK)
    arch_ok = quarantined = False
    stale = True
    if exists:
        archs = _probe(["/usr/bin/lipo", "-archs", str(binary)])
        arch_ok = archs is not None and archs.returncode == 0 and platform.machine() in archs.stdout.split()
        attr = _probe(["/usr/bin/xattr", "-p", "com.apple.quarantine", str(binary)])
        quarantined = not _is_missing_quarantine_xattr(attr, binary)
        try:
            digest = source_sha256(helper_src)
            fd = os.open(hash_path(binary), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    # Allow a trailing CRLF, and read one more byte to reject a longer stamp.
                    stamp = os.read(fd, len(digest) + 3)
                    stale = len(stamp) > len(digest) + 2 or stamp.decode("ascii").strip() != digest
            finally:
                os.close(fd)
        except (OSError, UnicodeError):
            pass
    return {
        "helper_bin": str(binary),
        "exists": exists,
        "executable": executable,
        "arch_ok": arch_ok,
        "quarantined": quarantined,
        "stale": stale,
    }


def parse_ax_check_code(raw: Any) -> int | None:
    """Strictly parse an ax_check code (None -> 0, int/numeric str -> int, rejecting bool/invalid)."""
    if raw is None:
        return 0
    if type(raw) is int:
        return raw
    if type(raw) is str:
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def helper_binary_error(info: dict[str, Any], *, external: bool = False) -> str | None:
    """Return the first usability error. Unstamped external helpers may be scripts."""
    if not info["exists"] or not info["executable"]:
        return "helper_missing_or_not_executable"
    if info["quarantined"]:
        return "helper_quarantined"
    if not external:
        if not info["arch_ok"]:
            return "helper_arch_mismatch"
        if info["stale"]:
            return "helper_stale"
    return None


@contextmanager
def _build_lock(binary: Path):
    lock_path = binary.parent / f".{binary.name}.build.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(lock_path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Unsafe build lock file: {lock_path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ensure_helper_binary(
    helper_bin: Path | None = None, helper_src: Path | Iterable[Path] | None = None
) -> Path:
    """Only replace the executable when the source or usability checks require it."""
    binary = get_helper_binary_path(helper_bin)
    sources = _resolve_helper_sources(helper_src)
    _check_artifact_links(binary)
    status = check_helper_binary_readonly(binary, sources)
    if helper_binary_error(status) is None:
        return binary

    binary.parent.mkdir(parents=True, exist_ok=True)
    with _build_lock(binary):
        _check_artifact_links(binary)
        status = check_helper_binary_readonly(binary, sources)
        if status["arch_ok"] and not status["quarantined"] and not status["stale"]:
            if not status["executable"]:
                fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise OSError(f"Unsafe helper binary: {binary}")
                    os.fchmod(fd, 0o755)
                finally:
                    os.close(fd)
            return binary

        digest = source_sha256(sources)
        with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
            built = Path(tmp) / HELPER_BINARY_NAME
            subprocess.run(
                [
                    "/usr/bin/swiftc",
                    "-O",
                    "-parse-as-library",
                    "-framework",
                    "Cocoa",
                    "-framework",
                    "ApplicationServices",
                    *(str(path) for path in sources),
                    "-o",
                    str(built),
                ],
                env=_sanitized_tool_env(),
                capture_output=True,
                text=True,
                check=True,
                timeout=150,
            )
            os.chmod(built, 0o755)
            stamp = hash_path(built)
            stamp.write_text(digest + "\n", encoding="ascii")
            os.replace(built, binary)
            os.replace(stamp, hash_path(binary))
    return binary


def _failure(code: int, message: str, *, ambiguous: bool | None = None) -> HelperResult:
    payload: dict[str, Any] = {"ok": False, "code": code, "error": message}
    if ambiguous is not None:
        payload["ambiguous"] = ambiguous
    return code, payload


def _pre_execution_failure(code: int, message: str) -> HelperResult:
    # Compiler diagnostics and executable paths can quote the helper's wire markers.
    misleading = code == 124 or code < 0 or "MAYBE_SENT" in message or "MAYBE_ALLOWED" in message
    return _failure(code, message, ambiguous=False if misleading else None)


def run_helper_json(
    argv: list[str],
    *,
    timeout_sec: float = 150.0,
    helper_bin: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> HelperResult:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    try:
        override_raw = helper_bin if helper_bin is not None else (env.get("GEMINI_SUBAGENT_HELPER_BIN") or "").strip()
        override = Path(override_raw).expanduser().absolute() if override_raw else None
        # Only external overrides (including test doubles) can run without a build stamp.
        binary = override if override is not None else get_helper_binary_path(None, env=env)
        if (
            override is None
            or is_managed_helper_path(binary, env)
            or has_symlinked_artifact(binary)
            or not binary.is_file()
            or hash_path(binary).exists()
        ):
            binary = ensure_helper_binary(binary)
        else:
            _check_artifact_links(binary)
            attr = _probe(["/usr/bin/xattr", "-p", "com.apple.quarantine", str(binary)])
            if not _is_missing_quarantine_xattr(attr, binary):
                raise OSError(f"Refusing quarantined external helper: {binary}")
    except ValueError as exc:
        return _failure(2, str(exc), ambiguous=False)
    except subprocess.TimeoutExpired as exc:
        return _failure(124, f"AX helper build timed out after {exc.timeout}s", ambiguous=False)
    except subprocess.CalledProcessError as exc:
        return _pre_execution_failure(exc.returncode, str(exc.stderr or exc))
    except OSError as exc:
        return _pre_execution_failure(127, str(exc))

    try:
        completed = subprocess.run(
            [str(binary), *argv],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except ValueError as exc:
        return _failure(2, str(exc), ambiguous=False)
    except subprocess.TimeoutExpired as exc:
        return _failure(124, f"AX helper timed out after {exc.timeout}s", ambiguous=True)
    except OSError as exc:
        return _pre_execution_failure(127, str(exc))

    if completed.returncode < 0:
        return _failure(completed.returncode, f"AX helper killed by signal {-completed.returncode}", ambiguous=True)
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        detail = completed.stderr.strip() or completed.stdout.strip()
        return _failure(completed.returncode or 1, f"Invalid AX helper JSON: {detail[:1024]}", ambiguous=True)
    return completed.returncode, result


def resolve_mount(cwd: str | Path) -> HelperResult:
    return run_helper_json(["resolve-mount", "--dir", str(cwd)])


def check_environment() -> HelperResult:
    return run_helper_json(["check"])


def conv_status(
    conv_id: str,
    approve_tools: Iterable[str] = (),
    *,
    inspect_attention: bool = False,
    deny_host_prefixed: bool = False,
    require_host_prefixed: bool = False,
) -> HelperResult:
    argv = ["conv-status", "--conv-id", conv_id]
    if inspect_attention:
        argv.append("--inspect-attention")
    if isinstance(approve_tools, str):
        approve_tools = (approve_tools,)
    for name in approve_tools:
        if (
            validate_utf8_text(name)
            or not name.strip()
            or name.lstrip().startswith("-")
            or any(ch in _INVALID_TOOL_CHARS for ch in name)
        ):
            return _failure(2, "--approve-tool requires an exact tool name")
        argv.extend(["--approve-tool", name])
    if deny_host_prefixed:
        argv.append("--deny-host-prefixed")
    if require_host_prefixed:
        argv.append("--require-host-prefixed")
    return run_helper_json(argv)


def _prompt_args(mount_dir: str | Path, prompt_file: str | Path, model: str | None, skip_post_wait: bool) -> list[str]:
    args = ["--dir", str(mount_dir), "--prompt-file", str(prompt_file)]
    if model:
        args.extend(["--model", model])
    if skip_post_wait:
        args.append("--skip-post-wait")
    return args


def dispatch_prompt(
    mount_dir: str | Path,
    prompt_file: str | Path,
    *,
    model: str | None = None,
    skip_post_wait: bool = False,
) -> HelperResult:
    return run_helper_json(["dispatch", *_prompt_args(mount_dir, prompt_file, model, skip_post_wait)])


def continue_conversation(
    conv_id: str,
    mount_dir: str | Path,
    prompt_file: str | Path,
    *,
    model: str | None = None,
    skip_post_wait: bool = False,
) -> HelperResult:
    return run_helper_json(
        ["continue-conv", "--conv-id", conv_id, *_prompt_args(mount_dir, prompt_file, model, skip_post_wait)]
    )


def stop_conversation(conv_id: str) -> HelperResult:
    return run_helper_json(["stop-conv", "--conv-id", conv_id])
