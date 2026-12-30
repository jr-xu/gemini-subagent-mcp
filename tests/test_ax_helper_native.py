"""Offline native checks. Only run the self-test, argument validation, launcher, and bookmark reader."""

import base64
import hashlib
import json
import os
import platform
import plistlib
import select
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import dir_snapshot

from gemini_subagent.subagent import ax_client

NATIVE = Path(ax_client.__file__).parent / "native"
SWIFT_SOURCES = ax_client.HELPER_SOURCE_FILES
SWIFT = NATIVE / "ax_helper.swift"
SWIFT_SELF_TEST = Path(__file__).parent / "native" / "ax_helper_selftest.swift"
LAUNCHER_C = NATIVE / "launcher.c"
MACOS = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS frameworks")


def _compile_launcher(
    tmp_path: Path,
    daemon_bin: str | Path,
    *,
    helper_bin: str | Path | None = None,
    name: str = "gemini-subagent-launcher",
    grace_sec: int | None = None,
    include: Path | None = None,
) -> Path:
    launcher = tmp_path / name
    cmd = [
        "clang",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL={json.dumps(str(daemon_bin))}",
    ]
    if grace_sec is not None:
        cmd.append(f"-DGEMINI_SUBAGENT_SHUTDOWN_GRACE_SEC={grace_sec}")
    if helper_bin is not None:
        cmd.append(f"-DGEMINI_SUBAGENT_HELPER_BIN_LITERAL={json.dumps(str(helper_bin))}")
    if include is not None:
        cmd.extend(["-include", str(include)])
    cmd.extend([str(LAUNCHER_C), "-o", str(launcher)])
    compiled = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stderr == ""
    return launcher


def _fresh_prebuilt_helper() -> Path | None:
    configured = os.environ.get("GEMINI_SUBAGENT_TEST_SWIFT_HELPER")
    if not configured:
        return None
    binary = Path(configured)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    if binary.stat().st_mtime_ns < max(path.stat().st_mtime_ns for path in (*SWIFT_SOURCES, SWIFT_SELF_TEST)):
        return None
    return binary


@pytest.mark.parametrize("newer", ["a.swift", "b.swift", "SWIFT_SELF_TEST"])
def test_prebuilt_helper_freshness(tmp_path, monkeypatch, newer):
    binary = tmp_path / "helper"
    binary.touch(mode=0o755)
    monkeypatch.setenv("GEMINI_SUBAGENT_TEST_SWIFT_HELPER", str(binary))
    sources = []
    for name in ("a.swift", "b.swift"):
        source = tmp_path / name
        source.touch()
        os.utime(source, (1, 1))
        sources.append(source)
    selftest = tmp_path / "SWIFT_SELF_TEST"
    selftest.touch()
    os.utime(selftest, (1, 1))
    monkeypatch.setattr(sys.modules[__name__], "SWIFT_SOURCES", tuple(sources))
    monkeypatch.setattr(sys.modules[__name__], "SWIFT_SELF_TEST", selftest)
    os.utime(binary, (2, 2))
    assert _fresh_prebuilt_helper() == binary
    os.utime(tmp_path / newer, (3, 3))
    assert _fresh_prebuilt_helper() is None


def test_multi_file_helper_source_sha256_and_manifest(tmp_path):
    expected = ("ax_confirm.swift", "ax_core.swift", "ax_helper.swift", "ax_ui.swift")
    assert tuple(path.name for path in ax_client.HELPER_SOURCE_FILES) == expected
    assert tuple(sorted(path.name for path in NATIVE.glob("*.swift"))) == expected

    copies = []
    for path in ax_client.HELPER_SOURCE_FILES:
        dst = tmp_path / path.name
        dst.write_bytes(path.read_bytes())
        copies.append(dst)
    baseline = ax_client.source_sha256(copies)
    assert baseline == ax_client.source_sha256()
    for target in copies:
        original = target.read_bytes()
        target.write_bytes(original + b"\n// bump\n")
        assert ax_client.source_sha256(copies) != baseline
        target.write_bytes(original)
    single = tmp_path / "single.swift"
    single.write_bytes(b"print(1)\n")
    assert ax_client.source_sha256(single) == hashlib.sha256(b"print(1)\n").hexdigest()


@pytest.fixture(scope="session")
def swift_helper(tmp_path_factory):
    if prebuilt := _fresh_prebuilt_helper():
        return prebuilt
    tmp_path = tmp_path_factory.mktemp("swift")
    binary = tmp_path / "gemini-ax-helper"
    compiled = subprocess.run(
        ["swiftc", "-Onone", "-warnings-as-errors", "-D", "AX_HELPER_SELF_TEST", *SWIFT_SOURCES, SWIFT_SELF_TEST, "-o", binary],
        capture_output=True,
        text=True,
        timeout=150,
    )
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stderr == ""
    return binary


@MACOS
def test_swift_production_cli(tmp_path):
    binary = tmp_path / "gemini-ax-helper"
    compiled = subprocess.run(
        ["swiftc", "-Onone", "-warnings-as-errors", "-parse-as-library", *SWIFT_SOURCES, "-o", binary],
        capture_output=True,
        text=True,
        timeout=150,
    )
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stderr == ""
    assert b"self-test-tool-confirmation" not in binary.read_bytes()
    result = subprocess.run([binary, "self-test-tool-confirmation"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"] == "未知子命令 self-test-tool-confirmation"

    # Reject arguments before reaching any desktop actions, even if a removed command returns.
    for name in ("dismiss-backup-prompt", "read-model", "quit-app", "prepare-pool-slot", "dump"):
        result = subprocess.run([binary, name, "--invalid"], capture_output=True, text=True, timeout=10)
        assert result.returncode == 2
        expected = "无效参数 --invalid" if name == "dump" else f"未知子命令 {name}"
        assert json.loads(result.stdout)["error"] == expected


@MACOS
def test_dispatch_flags_before_ax(swift_helper):
    for flag in ("--preferred-conv", "--exclude-conv"):
        result = subprocess.run([swift_helper, "dispatch", flag, "id"], capture_output=True, text=True, timeout=5)
        assert result.returncode == 2
        assert json.loads(result.stdout)["error"] == f"无效参数 {flag}"
    for command in ("dispatch", "continue-conv"):
        result = subprocess.run(
            [swift_helper, command, "--fresh-conversation", "--invalid"], capture_output=True, text=True, timeout=5
        )
        assert result.returncode == 2
        assert json.loads(result.stdout)["error"] == "无效参数 --fresh-conversation"


@MACOS
def test_swift_confirmation_self_test(swift_helper):
    result = subprocess.run([swift_helper, "self-test-tool-confirmation"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(result.stdout.splitlines()) == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["code"] == 0
    message = payload["message"]
    assert message.startswith("all groups passed (") and message.endswith(")")
    groups = dict(item.split("=") for item in message.removeprefix("all groups passed (")[:-1].split(", "))
    assert {
        "badgeParsing",
        "toolConfirmation",
        "scrollAndBisection",
        "sidebarSnapshots",
        "contentScope",
        "folderMenuPress",
        "sidebarVisibility",
        "sidebarCoverage",
        "disabledSidebar",
        "dispatchAndStatus",
        "duplicateBasenameGuard",
        "postClickApprovalAccounting",
        "approvalWire",
        "confirmationLabels",
        "windowSheets",
        "backupLimit",
        "newTaskTransition",
        "submission",
        "stopRetry",
    } <= groups.keys()
    assert all(int(count) > 0 for count in groups.values())
    assert "switch_diag" not in payload
    assert "ambiguous" not in payload


@MACOS
@pytest.mark.parametrize(
    "name",
    [
        "*",
        "get_*",
        "get?",
        "get？",
        "get[0]",
        "get]",
        "",
        "Run Host Command",
        "\tlist_tasks",
        "list\ntasks",
        "list\x1ftasks",
        "\u200blist_tasks",
        "\u202elist_tasks",
    ],
)
def test_reject_inexact_approval_before_ax(swift_helper, name):
    result = subprocess.run(
        [swift_helper, "conv-status", "--conv-id", "fixture", "--approve-tool", name],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "--approve-tool" in json.loads(result.stdout)["error"]

    with_inspect = subprocess.run(
        [
            swift_helper,
            "conv-status",
            "--conv-id",
            "fixture",
            "--inspect-attention",
            "--deny-host-prefixed",
            "--require-host-prefixed",
            "--approve-tool",
            name,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert with_inspect.returncode == 2
    assert "--approve-tool" in json.loads(with_inspect.stdout)["error"]


@pytest.fixture(scope="session")
def foundation_bookmarks(tmp_path_factory):
    root = tmp_path_factory.mktemp("bookmarks")
    paths = [root / name for name in ("parent", "parent/nested", "connected", "wrap/leaf", "workspace", "other")]
    for path in paths:
        path.mkdir(parents=True)
    regular = root / "regular-file"
    regular.write_text("not a directory")
    paths.append(regular)

    # Produce actual Foundation bookmarks, without resolving any live application preferences.
    script = """
        import Foundation
        for path in CommandLine.arguments.dropFirst() {
            let url = URL(fileURLWithPath: path, isDirectory: true)
            let data = try url.bookmarkData(options: .minimalBookmark, includingResourceValuesForKeys: [.pathKey])
            print(data.base64EncodedString())
        }
    """
    bookmarks = subprocess.check_output(["swift", "-e", script, *paths], timeout=90).splitlines()
    return root, {path: base64.b64decode(line) for path, line in zip(paths, bookmarks, strict=True)}


@MACOS
def test_reject_unsafe_prompt_files_before_ax(swift_helper, tmp_path):
    valid = tmp_path / "prompt"
    valid.write_text("hello")
    link = tmp_path / "link"
    link.symlink_to(valid)
    hardlink_src = tmp_path / "hardlink-src"
    hardlink_src.write_text("hello")
    hardlink = tmp_path / "hardlink"
    hardlink.hardlink_to(hardlink_src)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    oversized = tmp_path / "oversized"
    oversized.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    invalid = tmp_path / "invalid"
    invalid.write_bytes(b"\xff")
    # A missing target keeps the test offline even if the prompt validator regresses.
    missing_dir = tmp_path / "missing"
    unsafe_paths = [link, hardlink, fifo, oversized, invalid, tmp_path]
    foreign = Path("/private/etc/hosts")
    if os.geteuid() != 0 and foreign.is_file() and not foreign.is_symlink() and foreign.stat().st_uid != os.geteuid():
        unsafe_paths.append(foreign)
    for path in unsafe_paths:
        result = subprocess.run(
            [swift_helper, "dispatch", "--dir", missing_dir, "--prompt-file", path],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 2, (path, result.stdout, result.stderr)
        assert "--prompt-file" in json.loads(result.stdout)["error"]

    valid.write_bytes(b"x" * (2 * 1024 * 1024))
    result = subprocess.run(
        [swift_helper, "dispatch", "--dir", missing_dir, "--prompt-file", valid],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode in (2, 10, 11)
    payload = json.loads(result.stdout)
    assert "--prompt-file" not in payload["error"]
    assert payload["dispatch_mode"] == "fresh" and "MAYBE_SENT" not in payload["error"]


@MACOS
def test_offline_mount_and_account_isolation(swift_helper, foundation_bookmarks, tmp_path, monkeypatch):
    root, bookmarks = foundation_bookmarks
    parent = root / "parent"
    nested = parent / "nested"
    top, sub = bookmarks[parent], bookmarks[nested]
    prefs = tmp_path / "Gemini.plist"
    prefs.write_bytes(
        plistlib.dumps(
            {
                "first_connected_folders_bookmarks": {"a": top, "b": sub},
                "second_connected_folders_bookmarks": {"a": top},
            }
        )
    )
    config = tmp_path / "account_config"
    config.write_bytes(b"\x08\x81\x01\x12\x03abc\x22\x06second")
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(swift_helper))
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", str(prefs))
    monkeypatch.setenv("GEMINI_SUBAGENT_ACCOUNT_CONFIG", str(config))
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "")
    # Verify the native environment contract without a Python variable translation.
    direct = subprocess.run([swift_helper, "resolve-mount", "--dir", nested], capture_output=True, timeout=5, check=True)
    native = json.loads(direct.stdout)
    assert native["active_user_alias"] == "second" and native["connected_folders"] == [str(parent.resolve())]
    code, result = ax_client.resolve_mount(nested)
    assert code == 0 and result["active_user_alias"] == "second"
    assert result["connected_folders"] == [str(parent.resolve())]
    assert result["mount_dir"] == str(parent.resolve()) and result["folder_mode"] == "parent"

    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "first")
    direct = subprocess.run([swift_helper, "resolve-mount", "--dir", nested], capture_output=True, timeout=5, check=True)
    assert json.loads(direct.stdout)["active_user_alias"] == "first"
    code, result = ax_client.resolve_mount(nested)
    assert code == 0 and result["active_user_alias"] == "first"
    assert result["mount_dir"] == str(nested.resolve()) and result["folder_mode"] == "exact"
    assert ax_client.resolve_mount(root / "parent-other")[1]["folder_mode"] == "unconnected"
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "unknown")
    assert ax_client.resolve_mount(nested)[1]["connected_folders"] == []

    # P2 #8.15: account_config present on disk but empty / signed-out / corrupt must fail closed.
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "")
    for bad_bytes in (b"", b"\x22\x00", b"\xff" * 12, b"\x22\x04\xc3\xa9\x61\x62"):
        config.write_bytes(bad_bytes)
        code, result = ax_client.resolve_mount(nested)
        assert code == 0
        assert result.get("active_user_alias") is None
        assert result["connected_folders"] == []
        assert result["folder_mode"] == "unconnected"

    # Legacy single-account fallback applies ONLY when account_config does not exist.
    missing_cfg = tmp_path / "does_not_exist_account_config"
    monkeypatch.setenv("GEMINI_SUBAGENT_ACCOUNT_CONFIG", str(missing_cfg))
    code, result = ax_client.resolve_mount(nested)
    assert code == 0
    assert result["connected_folders"] == sorted([str(parent.resolve()), str(nested.resolve())])

    # F-14: Non-existent child under a /var symlink path, explicit symlink parent, or APFS
    # case-variant parent must resolve the deepest existing ancestor via realpath before matching.
    resolved_nested = nested.resolve()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(resolved_nested, target_is_directory=True)
    code, result = ax_client.resolve_mount(sym_parent / "future-subdir" / "leaf")
    assert code == 0
    assert result["folder_mode"] == "parent"
    assert result["mount_dir"] == str(resolved_nested)
    assert result["target_dir"] == str(resolved_nested / "future-subdir" / "leaf")
    if str(resolved_nested).startswith("/private/var/"):
        var_alias = Path(str(resolved_nested).removeprefix("/private"))
        code, result = ax_client.resolve_mount(var_alias / "future-subdir" / "leaf")
        assert code == 0
        assert result["folder_mode"] == "parent"
        assert result["mount_dir"] == str(resolved_nested)
        assert result["target_dir"] == str(resolved_nested / "future-subdir" / "leaf")
    upper_nested = resolved_nested.with_name(resolved_nested.name.upper())
    if upper_nested.exists() and upper_nested.resolve() == resolved_nested:
        code, result = ax_client.resolve_mount(upper_nested / "future-case-child")
        assert code == 0
        assert result["folder_mode"] == "parent"
        assert result["mount_dir"] == str(resolved_nested)
        assert result["target_dir"] == str(resolved_nested / "future-case-child")


@MACOS
def test_bookmark_symlink_and_non_directory_fail_closed(swift_helper, foundation_bookmarks, tmp_path, monkeypatch):
    # F-16: Replacing a connected folder (or its ancestor) with a symlink or regular file must
    # NOT pass the .pathKey fast path, and regular-file bookmarks must never be accepted.
    root, bookmarks = foundation_bookmarks
    connected = root / "connected"
    ancestor_wrap = root / "wrap"
    nested_dir = ancestor_wrap / "leaf"
    secret = tmp_path / "secret"
    (secret / "leaf").mkdir(parents=True)
    bm_connected, bm_nested, bm_regular = bookmarks[connected], bookmarks[nested_dir], bookmarks[root / "regular-file"]
    prefs = tmp_path / "Gemini.plist"
    prefs.write_bytes(
        plistlib.dumps(
            {
                "alice_connected_folders_bookmarks": {
                    "connected": bm_connected,
                    "nested": bm_nested,
                    "regular": bm_regular,
                }
            }
        )
    )
    config = tmp_path / "account_config"
    config.write_bytes(b"\x22\x05alice")
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(swift_helper))
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", str(prefs))
    monkeypatch.setenv("GEMINI_SUBAGENT_ACCOUNT_CONFIG", str(config))
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "")

    # Baseline: only the two real directories are returned; the regular-file bookmark is rejected.
    code, result = ax_client.resolve_mount(connected)
    assert code == 0
    assert result["connected_folders"] == sorted([str(connected.resolve()), str(nested_dir.resolve())])

    # Replace leaf directory with a symlink pointing to an unauthorized directory -> fail closed.
    connected.rmdir()
    connected.symlink_to(secret, target_is_directory=True)
    # Replace ancestor directory with a symlink pointing to an unauthorized parent -> fail closed.
    nested_dir.rmdir()
    ancestor_wrap.rmdir()
    ancestor_wrap.symlink_to(secret, target_is_directory=True)
    code, result = ax_client.resolve_mount(secret)
    assert code == 0
    assert result["connected_folders"] == []
    assert result["folder_mode"] == "unconnected"

    # Replace leaf symlink with a regular file -> still fail closed.
    connected.unlink()
    connected.write_text("file")
    code, result = ax_client.resolve_mount(connected)
    assert code == 0
    assert result["connected_folders"] == []

    # F-06: Bookmark created directly for a symlink (both with and without .pathKey) or whose
    # ancestor is later replaced by a symlink must NEVER bypass isUnaliasedExistingDirectory via
    # URL(resolvingBookmarkData:).
    sym_direct = tmp_path / "sym-direct"
    sym_direct.symlink_to(secret, target_is_directory=True)
    real_wrap = tmp_path / "real-wrap"
    real_nested = real_wrap / "leaf"
    real_nested.mkdir(parents=True)
    bm_script = """
        import Foundation
        let args = Array(CommandLine.arguments.dropFirst())
        let withKey = args[0] == "key"
        for path in args.dropFirst() {
            let url = URL(fileURLWithPath: path, isDirectory: true)
            let keys: Set<URLResourceKey> = withKey ? [.pathKey] : []
            let data = try url.bookmarkData(options: .minimalBookmark, includingResourceValuesForKeys: keys)
            print(data.base64EncodedString())
        }
    """
    bm_with_key = [
        base64.b64decode(line)
        for line in subprocess.check_output(["swift", "-e", bm_script, "key", sym_direct, real_nested], timeout=60).splitlines()
    ]
    bm_no_key = [
        base64.b64decode(line)
        for line in subprocess.check_output(["swift", "-e", bm_script, "nokey", sym_direct, real_nested], timeout=60).splitlines()
    ]
    real_nested.rmdir()
    real_wrap.rmdir()
    real_wrap.symlink_to(secret, target_is_directory=True)
    prefs.write_bytes(
        plistlib.dumps(
            {
                "alice_connected_folders_bookmarks": {
                    "sym_key": bm_with_key[0],
                    "nested_key": bm_with_key[1],
                    "sym_nokey": bm_no_key[0],
                    "nested_nokey": bm_no_key[1],
                }
            }
        )
    )
    code, result = ax_client.resolve_mount(secret)
    assert code == 0
    assert result["connected_folders"] == []
    assert result["folder_mode"] == "unconnected"


@MACOS
def test_check_populates_offline_fields(swift_helper, foundation_bookmarks, tmp_path, monkeypatch):
    root, bookmarks = foundation_bookmarks
    folder, other = root / "workspace", root / "other"
    prefs = tmp_path / "Gemini.plist"
    alice, bob = bookmarks[folder], bookmarks[other]
    prefs.write_bytes(
        plistlib.dumps(
            {
                "alice_connected_folders_bookmarks": {"a": alice},
                "bob_connected_folders_bookmarks": {"b": bob},
            }
        )
    )
    config = tmp_path / "account_config"
    config.write_bytes(b"\x22\x05alice")
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(swift_helper))
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", str(prefs))
    monkeypatch.setenv("GEMINI_SUBAGENT_ACCOUNT_CONFIG", str(config))
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "")
    code, payload = ax_client.check_environment()
    # Offline fields must be present regardless of trust/lock/display state.
    for key in (
        "trusted",
        "gemini_installed",
        "gemini_running",
        "active_user_alias",
        "connected_folders",
        "screen_locked",
        "display_asleep",
        "password_required",
    ):
        assert key in payload, f"missing offline field {key}: {payload}"
    assert payload["active_user_alias"] == "alice"
    assert payload["connected_folders"] == [str(folder.resolve())]
    if not payload["trusted"]:
        expected = 10
    elif not payload["gemini_installed"] or payload["screen_locked"] or payload["display_asleep"]:
        expected = 11
    else:
        expected = 0
    assert code == payload["code"] == expected
    assert payload["ok"] is (expected == 0)

    config.write_bytes(b"\x22\x03bob")
    code, payload = ax_client.check_environment()
    assert code == payload["code"] == expected
    assert payload["active_user_alias"] == "bob"
    assert payload["connected_folders"] == [str(other.resolve())]


@MACOS
def test_launcher_strict_build_with_pinned_paths(tmp_path):
    launcher = tmp_path / "launcher"
    compiled = subprocess.run(
        [
            "clang",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            '-DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL="/bin/echo"',
            '-DGEMINI_SUBAGENT_HELPER_BIN_LITERAL="/bin/echo"',
            LAUNCHER_C,
            "-o",
            launcher,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert compiled.returncode == 0, compiled.stderr
    assert compiled.stderr == ""
    assert subprocess.check_output([launcher], text=True, timeout=10) == "subagent-daemon\n"


@MACOS
def test_launcher_requires_compile_time_pin(tmp_path):
    compiled = subprocess.run(
        ["clang", "-O2", "-Wall", "-Wextra", "-Werror", str(LAUNCHER_C), "-o", str(tmp_path / "fail")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert compiled.returncode != 0
    assert "GEMINI_SUBAGENT_DAEMON_BIN_LITERAL" in compiled.stderr


@MACOS
def test_launcher_pinning_env_scrubbing_and_helper_pin(tmp_path):
    pinned = tmp_path / "pinned-daemon"
    pinned.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv, 'env': dict(os.environ)}), flush=True)\n"
        "sys.exit(37)\n"
    )
    pinned.chmod(0o755)

    launcher_no_helper = _compile_launcher(tmp_path, pinned, name="launcher-no-helper")
    launcher_with_helper = _compile_launcher(
        tmp_path, pinned, helper_bin="/opt/pinned/gemini-ax-helper", name="launcher-with-helper"
    )

    scrub_keys = (
        "GEMINI_SUBAGENT_DAEMON_BIN",
        "GEMINI_SUBAGENT_PLIST",
        "GEMINI_SUBAGENT_ACCOUNT_CONFIG",
        "GEMINI_SUBAGENT_USER_ALIAS",
        "DEVELOPER_DIR",
        "TOOLCHAINS",
        "SDKROOT",
        "XCRUN_CACHE_PATH",
        "XCRUN_FUTURE_OPTION",
        "SWIFT_EXEC",
        "SWIFT_FUTURE_OPTION",
        "XCODE_DEVELOPER_DIR_PATH",
        "XCODE_FUTURE_OPTION",
        "OPENSSL_CONF",
        "OPENSSL_MODULES",
        "OPENSSL_ENGINES",
        "OPENSSL_FUTURE_OPTION",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "PYTHONUSERBASE",
        "PYTHONINSPECT",
        "PYTHONBREAKPOINT",
        "PYTHONPLATLIBDIR",
        "PYTHONEXECUTABLE",
        "PYTHON",
        "PYTHON_FUTURE_OPTION",
        "__PYVENV_LAUNCHER__",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "DYLD_VERSIONED_LIBRARY_PATH",
        "DYLD_VERSIONED_FRAMEWORK_PATH",
        "DYLD_FALLBACK_LIBRARY_PATH",
        "DYLD_FALLBACK_FRAMEWORK_PATH",
        "DYLD_IMAGE_SUFFIX",
        "DYLD_ROOT_PATH",
        "DYLD_FORCE_FLAT_NAMESPACE",
        "DYLD_FUTURE_OPTION",
    )
    keep_vars = {
        "SAFE_KEEP_VAR": "kept",
        "PATH_EXTRA": "kept",
        "DEVELOPER_DIR_EXTRA": "kept",
        "TOOLCHAINS_EXTRA": "kept",
        "SDKROOT_EXTRA": "kept",
        "__PYVENV_LAUNCHER__EXTRA": "kept",
        "GEMINI_SUBAGENT_DAEMON_BIN_EXTRA": "kept",
        "GEMINI_SUBAGENT_HELPER_BIN_EXTRA": "kept",
        "GEMINI_SUBAGENT_PLIST_EXTRA": "kept",
        "SUBAGENT_STATE_DIR": "/tmp/subagent-state",
        "GEMINI_BUS_DIR": "/tmp/gemini-bus",
        "SUBAGENT_TOOL_APPROVAL_POLICY": "readonly_gemini_bus",
        "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "list_tasks",
        "SUBAGENT_ALLOW_DISPATCH": "1",
        "SUBAGENT_DEFAULT_MODEL": "Pro",
    }
    poisoned_env = os.environ.copy()
    for key in scrub_keys:
        # Use empty value for DYLD_INSERT_LIBRARIES on an unsigned test binary so dyld
        # lets launcher main() start and exercise launcher.c's own unsetenv() scrub.
        poisoned_env[key] = "" if key == "DYLD_INSERT_LIBRARIES" else "/evil/injected"
    poisoned_env["PATH"] = "/evil/bin:/usr/bin:/bin"
    poisoned_env["GEMINI_SUBAGENT_HELPER_BIN"] = "/evil/helper"
    poisoned_env.update(keep_vars)

    # Arbitrary argv[1..] and GEMINI_SUBAGENT_DAEMON_BIN MUST be ignored.
    res = subprocess.run(
        [str(launcher_no_helper), "/bin/sh", "-c", "exit 99"],
        env=poisoned_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 37, res.stderr
    data = json.loads(res.stdout)
    assert data["argv"] == [str(pinned), "subagent-daemon"]
    for key in scrub_keys:
        assert key not in data["env"], f"{key} was not scrubbed"
    assert "GEMINI_SUBAGENT_HELPER_BIN" not in data["env"]
    assert data["env"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert not any(
        key.startswith(("PYTHON", "DYLD_", "OPENSSL_", "XCRUN_", "SWIFT_", "XCODE_")) for key in data["env"]
    )
    for key, val in keep_vars.items():
        assert data["env"].get(key) == val

    # Pinned helper literal MUST overwrite caller's GEMINI_SUBAGENT_HELPER_BIN.
    res2 = subprocess.run(
        [str(launcher_with_helper), "ignored-arg"],
        env=poisoned_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res2.returncode == 37, res2.stderr
    data2 = json.loads(res2.stdout)
    assert data2["env"].get("GEMINI_SUBAGENT_HELPER_BIN") == "/opt/pinned/gemini-ax-helper"
    assert data2["env"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert not set(scrub_keys).intersection(data2["env"])

    # argc == 0 must not crash or read/write out of bounds.
    zero_invoker_c = tmp_path / "zero_argc.c"
    zero_invoker = tmp_path / "zero_argc"
    zero_invoker_c.write_text(
        "#include <unistd.h>\n"
        "extern char **environ;\n"
        "int main(int argc, char **argv) {\n"
        "    if (argc < 2) return 99;\n"
        "    char *empty[1] = {NULL};\n"
        "    execve(argv[1], empty, environ);\n"
        "    return 98;\n"
        "}\n"
    )
    subprocess.run(["clang", "-O2", str(zero_invoker_c), "-o", str(zero_invoker)], check=True, timeout=60)
    zero_argc = subprocess.run(
        [str(zero_invoker), str(launcher_no_helper)],
        env=poisoned_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert zero_argc.returncode == 37, zero_argc.stderr
    assert json.loads(zero_argc.stdout)["argv"] == [str(pinned), "subagent-daemon"]


@MACOS
def test_launcher_scrubs_duplicate_execve_path_and_toolchain_vars(tmp_path):
    # F-02 & F-01: Duplicate PATH= / DEVELOPER_DIR= entries passed via raw execve() must all be
    # scrubbed before launcher.c sets the single canonical PATH.
    dumper = tmp_path / "env_dumper"
    dumper.write_text(
        f"#!{sys.executable}\n"
        "import ctypes, json, os\n"
        "libc = ctypes.CDLL(None)\n"
        "libc._NSGetEnviron.restype = ctypes.POINTER(ctypes.POINTER(ctypes.c_char_p))\n"
        "envp = libc._NSGetEnviron().contents\n"
        "entries = []\n"
        "i = 0\n"
        "while envp[i] is not None:\n"
        "    entries.append(envp[i].decode('utf-8', 'surrogateescape'))\n"
        "    i += 1\n"
        "print(json.dumps({'entries': entries, 'py_path': os.environ.get('PATH')}))\n"
    )
    dumper.chmod(0o755)
    launcher = _compile_launcher(tmp_path, dumper, name="launcher-dup-path")

    invoker_c = tmp_path / "dup_env_execve.c"
    invoker = tmp_path / "dup_env_execve"
    invoker_c.write_text(
        "#include <unistd.h>\n"
        "int main(int argc, char **argv) {\n"
        "    if (argc < 2) return 99;\n"
        "    char *child_argv[2] = {argv[1], NULL};\n"
        "    char *envp[] = {\n"
        "        \"PATH=/first/evil\",\n"
        "        \"SAFE_KEEP=1\",\n"
        "        \"PATH=/second/evil\",\n"
        "        \"DEVELOPER_DIR=/evil/dev1\",\n"
        "        \"DEVELOPER_DIR=/evil/dev2\",\n"
        "        \"XCRUN_CACHE_PATH=/evil/xcrun\",\n"
        "        \"TOOLCHAINS=evil\",\n"
        "        \"SDKROOT=/evil/sdk\",\n"
        "        \"SWIFT_EXEC=/evil/swift\",\n"
        "        \"XCODE_DEVELOPER_DIR_PATH=/evil/xcode\",\n"
        "        NULL,\n"
        "    };\n"
        "    execve(argv[1], child_argv, envp);\n"
        "    return 98;\n"
        "}\n"
    )
    subprocess.run(["clang", "-O2", "-Wall", "-Wextra", "-Werror", str(invoker_c), "-o", str(invoker)], check=True, timeout=60)
    res = subprocess.run([str(invoker), str(launcher)], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    entries = payload["entries"]
    path_entries = [line for line in entries if line.startswith("PATH=")]
    assert path_entries == ["PATH=/usr/bin:/bin:/usr/sbin:/sbin"]
    assert payload["py_path"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert "SAFE_KEEP=1" in entries
    for forbidden in ("DEVELOPER_DIR=", "TOOLCHAINS=", "SDKROOT=", "XCRUN_", "SWIFT_", "XCODE_"):
        assert not any(line.startswith(forbidden) for line in entries), (forbidden, entries)


@MACOS
def test_launcher_lstat_verification_rejects_unsafe_targets(tmp_path):
    marker = tmp_path / "ran"
    ancestor = tmp_path / "ancestor"
    parent = ancestor / "parent"
    parent.mkdir(parents=True)
    target = parent / "target"
    launcher = _compile_launcher(tmp_path, target)

    def rejected(binary=launcher, code=126):
        assert subprocess.run([binary], cwd=tmp_path, capture_output=True, timeout=5).returncode == code
        assert not marker.exists()

    rejected(code=127)
    target.mkdir()
    rejected()
    target.rmdir()
    os.mkfifo(target)
    rejected()
    target.unlink()

    real = tmp_path / "real-daemon"
    real.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('pwn')\n")
    real.chmod(0o755)
    target.symlink_to(real)
    rejected()
    target.unlink()
    for name, path in (("relative", real.name), ("empty", "")):
        rejected(_compile_launcher(tmp_path, path, name=f"launcher-{name}"))

    real.rename(target)
    unsafe_modes = [0o775, 0o777, 0o644]
    if os.getuid() != 0:
        unsafe_modes.append(0o645)  # Other-execute does not authorize the owner.
    for mode in unsafe_modes:
        target.chmod(mode)
        rejected()
    target.chmod(0o755)
    hardlink = tmp_path / "second-link"
    hardlink.hardlink_to(target)
    rejected()
    hardlink.unlink()

    for mode in (0o775, 0o757, 0o1777):
        ancestor.chmod(mode)
        rejected()
    ancestor.chmod(0o755)
    moved = ancestor.rename(tmp_path / "moved")
    ancestor.symlink_to(moved, target_is_directory=True)
    rejected()


@MACOS
def test_launcher_sticky_tmp_requires_private_subdirectory(tmp_path):
    # Walk the real /tmp alias and root-owned sticky directory. Redirect only
    # lookups below that directory and the final spawn to this test's cwd, so
    # neither executable is ever placed in a shared, world-writable directory.
    redirect = tmp_path / "fixture.h"
    redirect.write_text(
        """#define _DARWIN_UNLIMITED_GETGROUPS
#include <fcntl.h>
#include <spawn.h>
#include <sys/stat.h>
#include <unistd.h>

static int fixture_openat(int dir, const char *part, int flags) {
    struct stat parent, tmp;
    if (fstat(dir, &parent) || stat("/tmp", &tmp)) return -1;
    if (parent.st_dev == tmp.st_dev && parent.st_ino == tmp.st_ino) dir = AT_FDCWD;
    return openat(dir, part, flags);
}
#define openat fixture_openat
#define posix_spawn(pid, path, ...) posix_spawn(pid, (path) + sizeof("/tmp/") - 1, __VA_ARGS__)
"""
    )
    private = tmp_path / "trusted"
    private.mkdir(mode=0o700)
    for directory, expected in [(tmp_path, 126), (private, 0)]:
        target = directory / "daemon"
        target.write_text("#!/bin/sh\necho launched\n")
        target.chmod(0o700)
        pin = Path("/tmp") / target.relative_to(tmp_path)
        launcher = _compile_launcher(tmp_path, pin, name=f"launcher-{expected}", include=redirect)
        result = subprocess.run([launcher], cwd=tmp_path, capture_output=True, text=True, timeout=5)
        assert result.returncode == expected, result.stderr
        assert result.stdout == ("launched\n" if expected == 0 else "")


@MACOS
def test_launcher_signals_wifsignaled_and_wifstopped(tmp_path):
    script = tmp_path / "pinned-signal-daemon"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "mode = os.environ.get('TEST_MODE', 'catch')\n"
        "if mode == 'catch':\n"
        "    sig = int(os.environ['TEST_SIG'])\n"
        "    signal.signal(sig, lambda s, f: sys.exit(40 + s))\n"
        "    print(f'{os.getppid()} {os.getpid()}', flush=True)\n"
        "    signal.alarm(8)\n"
        "    signal.pause()\n"
        "elif mode == 'die_signal':\n"
        "    print(f'{os.getppid()} {os.getpid()}', flush=True)\n"
        "    signal.alarm(8)\n"
        "    signal.pause()\n"
        "elif mode == 'stop_cont':\n"
        "    signal.signal(signal.SIGUSR1, lambda s, f: sys.exit(37))\n"
        "    print(f'{os.getppid()} {os.getpid()}', flush=True)\n"
        "    signal.alarm(8)\n"
        "    while True:\n"
        "        signal.pause()\n"
    )
    script.chmod(0o755)
    launcher = _compile_launcher(tmp_path, script, name="launcher-sig")

    # Block and queue SIGTERM before exec. The launcher must not start a daemon
    # that would inherit the blocked signal and miss it in kqueue.
    pending = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, signal, sys\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
            "os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.execv(sys.argv[1], sys.argv[1:])\n",
            launcher,
        ],
        capture_output=True,
        timeout=5,
    )
    assert pending.returncode == 128 + signal.SIGTERM and not pending.stdout

    # 1. Parent signal forwarding (SIGTERM, SIGHUP, SIGINT).
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        env = os.environ.copy()
        env["TEST_MODE"] = "catch"
        env["TEST_SIG"] = str(int(sig))
        with subprocess.Popen([str(launcher)], env=env, stdout=subprocess.PIPE, text=True) as proc:
            try:
                assert select.select([proc.stdout], [], [], 5)[0], "child did not start"
                ppid, _ = map(int, proc.stdout.readline().split())
                assert ppid == proc.pid
                proc.send_signal(sig)
                assert proc.wait(timeout=5) == 40 + sig
            finally:
                if proc.poll() is None:
                    proc.kill()

    # 1b. F-29: Caller blocking SIGTERM/SIGINT/SIGHUP before exec must not leave forwarded signals blocked in child.
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        env = os.environ.copy()
        env["TEST_MODE"] = "catch"
        env["TEST_SIG"] = str(int(sig))
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os, signal, sys\n"
                "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})\n"
                "os.execv(sys.argv[1], sys.argv[1:])\n",
                str(launcher),
            ],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                assert select.select([proc.stdout], [], [], 5)[0], "child did not start"
                ppid, _ = map(int, proc.stdout.readline().split())
                assert ppid == proc.pid
                proc.send_signal(sig)
                assert proc.wait(timeout=5) == 40 + sig
            finally:
                if proc.poll() is None:
                    proc.kill()

    # 2. WIFSIGNALED propagation (128 + sig).
    env = os.environ.copy()
    env["TEST_MODE"] = "die_signal"
    with subprocess.Popen([str(launcher)], env=env, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 5)[0], "child did not start"
            _, cpid = map(int, proc.stdout.readline().split())
            os.kill(cpid, signal.SIGKILL)
            assert proc.wait(timeout=5) == 128 + int(signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()

    # 3. WIFSTOPPED must NOT exit launcher or orphan child; SIGCONT + normal exit returns 37.
    env = os.environ.copy()
    env["TEST_MODE"] = "stop_cont"
    with subprocess.Popen([str(launcher)], env=env, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 5)[0], "child did not start"
            _, cpid = map(int, proc.stdout.readline().split())
            os.kill(cpid, signal.SIGSTOP)
            time.sleep(0.15)
            assert proc.poll() is None, "launcher exited while child was merely SIGSTOP'd"
            os.kill(cpid, signal.SIGCONT)
            time.sleep(0.05)
            os.kill(cpid, signal.SIGUSR1)
            assert proc.wait(timeout=5) == 37
        finally:
            if proc.poll() is None:
                proc.kill()


@MACOS
@pytest.mark.parametrize("shutdown", [signal.SIGTERM, signal.SIGINT])
def test_launcher_escalates_to_process_group_sigkill(tmp_path, shutdown):
    script = tmp_path / "draining-daemon"
    script.write_text(
        f"#!{sys.executable}\n"
        """import os, signal
for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    assert signal.getsignal(sig) != signal.SIG_IGN
daemon = os.getpid()
def on_shutdown(*_):
    print("draining" if os.getpid() == daemon else "interrupted", flush=True)
signal.signal(signal.SIGTERM, on_shutdown)
signal.signal(signal.SIGINT, on_shutdown)
helper = os.fork()
signal.alarm(10)
if helper:
    print(os.getpid(), helper, flush=True)
while True:
    signal.pause()
"""
    )
    script.chmod(0o755)
    launcher = _compile_launcher(tmp_path, script, grace_sec=1)
    # The launcher must reset inherited ignored dispositions in the daemon.
    invoke = (
        "import os, signal, sys\n"
        "for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(sig, signal.SIG_IGN)\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    with subprocess.Popen([sys.executable, "-c", invoke, launcher], stdout=subprocess.PIPE, bufsize=0) as proc:
        daemon = helper = None
        try:
            assert select.select([proc.stdout], [], [], 5)[0], "daemon did not start"
            daemon, helper = map(int, proc.stdout.readline().split())
            assert os.getpgid(proc.pid) != daemon
            assert os.getpgid(daemon) == os.getpgid(helper) == daemon
            started = time.monotonic()
            proc.send_signal(shutdown)
            assert select.select([proc.stdout], [], [], 2)[0]
            assert proc.stdout.readline() == b"draining\n"
            for _ in range(2):
                time.sleep(0.35)
                assert proc.poll() is None and os.getpgid(helper) == daemon
                proc.send_signal(shutdown)
                assert select.select([proc.stdout], [], [], 2)[0]
                assert proc.stdout.readline() == b"draining\n"
            assert proc.wait(timeout=5) == 128 + signal.SIGKILL
            # Resetting the one-second grace period at the last signal would take at least 1.7s.
            assert 0.9 <= time.monotonic() - started < 1.4
            # A surviving helper would still hold stdout open after the daemon exits.
            assert select.select([proc.stdout], [], [], 2)[0] and proc.stdout.read(1) == b""
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.killpg(daemon, 0)
                except ProcessLookupError:
                    daemon = helper = None
                    break
                time.sleep(0.02)
            else:
                pytest.fail("daemon group survived forced shutdown")
        finally:
            for pid in (helper, daemon):
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if proc.poll() is None:
                proc.kill()


@pytest.fixture
def fake_helper(tmp_path, monkeypatch):
    path = tmp_path / "fake helper"
    path.write_text(
        """#!/usr/bin/env python3
import json, os, sys, time
if sys.argv[1] == "slow":
    time.sleep(5)
if sys.argv[1] == "invalid":
    print("not JSON")
    sys.exit(7)
if sys.argv[1] == "array":
    print("[]")
    sys.exit(0)
if sys.argv[1] == "signal":
    print(json.dumps({"ok": True, "code": 0}), flush=True)
    os.kill(os.getpid(), 9)
if sys.argv[1] == "rejected":
    print(json.dumps({"ok": False, "code": 14}))
    sys.exit(14)
keys = ("PLIST", "ACCOUNT_CONFIG", "USER_ALIAS")
print(json.dumps({"ok": True, "code": 0, "args": sys.argv[1:],
                  "env": [os.getenv("GEMINI_SUBAGENT_" + k) for k in keys]}))
"""
    )
    path.chmod(0o755)
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(path))
    return path


def test_helper_env_and_wrappers(fake_helper, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", "plist path")
    monkeypatch.setenv("GEMINI_SUBAGENT_ACCOUNT_CONFIG", "account path")
    monkeypatch.setenv("GEMINI_SUBAGENT_USER_ALIAS", "alias")
    code, data = ax_client.run_helper_json(["check"], extra_env={"GEMINI_SUBAGENT_USER_ALIAS": "custom"})
    assert code == 0 and data["env"] == ["plist path", "account path", "custom"]
    assert ax_client.check_environment()[1]["env"] == ["plist path", "account path", "alias"]
    assert ax_client.resolve_mount(tmp_path)[1]["args"] == ["resolve-mount", "--dir", str(tmp_path)]
    assert ax_client.conv_status("id")[1]["args"] == ["conv-status", "--conv-id", "id"]
    assert ax_client.conv_status("id", inspect_attention=True)[1]["args"] == [
        "conv-status",
        "--conv-id",
        "id",
        "--inspect-attention",
    ]
    assert ax_client.conv_status("id", ["list_tasks", "get_host_info"], inspect_attention=True)[1]["args"] == [
        "conv-status",
        "--conv-id",
        "id",
        "--inspect-attention",
        "--approve-tool",
        "list_tasks",
        "--approve-tool",
        "get_host_info",
    ]
    assert ax_client.conv_status("id", "list_tasks")[1]["args"][-2:] == ["--approve-tool", "list_tasks"]
    assert ax_client.conv_status("id", ["custom_tool"], inspect_attention=True, deny_host_prefixed=True)[1]["args"] == [
        "conv-status",
        "--conv-id",
        "id",
        "--inspect-attention",
        "--approve-tool",
        "custom_tool",
        "--deny-host-prefixed",
    ]
    assert ax_client.conv_status("id", deny_host_prefixed=True)[1]["args"][-1] == "--deny-host-prefixed"
    assert ax_client.conv_status("id", ["custom_tool"], require_host_prefixed=True)[1]["args"] == [
        "conv-status",
        "--conv-id",
        "id",
        "--approve-tool",
        "custom_tool",
        "--require-host-prefixed",
    ]
    assert ax_client.conv_status("id", require_host_prefixed=True)[1]["args"][-1] == "--require-host-prefixed"
    for bad in ("*", "get_*", "get?", "get？", "get[0]", "get]", ""):
        assert ax_client.conv_status("id", [bad])[0] == 2
    prompt = tmp_path / "prompt file.txt"
    args = ["--dir", str(tmp_path), "--prompt-file", str(prompt), "--model", "Pro", "--skip-post-wait"]
    _, data = ax_client.dispatch_prompt(tmp_path, prompt, model="Pro", skip_post_wait=True)
    assert data["args"] == ["dispatch", *args]
    _, data = ax_client.continue_conversation("id", tmp_path, prompt, model="Pro", skip_post_wait=True)
    assert data["args"] == ["continue-conv", "--conv-id", "id", *args]
    assert ax_client.stop_conversation("id")[1]["args"] == ["stop-conv", "--conv-id", "id"]


def test_helper_binary_error():
    info = dict(exists=True, executable=True, quarantined=False, arch_ok=True, stale=False)
    assert ax_client.helper_binary_error(info) is None
    assert ax_client.helper_binary_error(dict(info, exists=False)) == "helper_missing_or_not_executable"
    assert ax_client.helper_binary_error(dict(info, executable=False)) == "helper_missing_or_not_executable"
    assert ax_client.helper_binary_error(dict(info, stale=True)) == "helper_stale"
    script = dict(info, arch_ok=False, stale=True)
    assert ax_client.helper_binary_error(script) == "helper_arch_mismatch"
    assert ax_client.helper_binary_error(script, external=True) is None
    for external in (False, True):
        assert ax_client.helper_binary_error(dict(script, quarantined=True), external=external) == "helper_quarantined"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 0),
        (0, 0),
        (11, 11),
        (-2, -2),
        ("0", 0),
        ("14", 14),
        (" -3 ", -3),
        (True, None),
        (False, None),
        (0.0, None),
        (0.5, None),
        ("", None),
        ("bad", None),
        ("1.5", None),
        (["bad"], None),
        ({}, None),
    ],
)
def test_parse_ax_check_code(raw, expected):
    assert ax_client.parse_ax_check_code(raw) == expected


def test_resolve_install_dir_and_empty_extra_env_safety(tmp_path, monkeypatch):
    # 1. Explicit GEMINI_SUBAGENT_INSTALL_DIR takes precedence.
    custom = tmp_path / "custom-install"
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(custom))
    assert ax_client.resolve_install_dir() == custom
    assert ax_client.get_helper_binary_path(None) == custom / "gemini-ax-helper"

    # 2. Marker walk from sys.prefix when GEMINI_SUBAGENT_INSTALL_DIR is unset.
    monkeypatch.delenv("GEMINI_SUBAGENT_INSTALL_DIR", raising=False)
    marked = tmp_path / "marked-install"
    fake_venv = marked / ".venv"
    fake_venv.mkdir(parents=True)
    (marked / ".gemini-subagent-install").write_text("")
    monkeypatch.setattr(ax_client, "__file__", str(tmp_path / "ax_client.py"))
    monkeypatch.setattr(sys, "prefix", str(fake_venv))
    assert ax_client.resolve_install_dir() == marked.resolve()

    # Symlinked marker must be ignored -> falls back to default ~/.local/share/gemini-subagent.
    (marked / ".gemini-subagent-install").unlink()
    real_file = tmp_path / "real"
    real_file.write_text("")
    (marked / ".gemini-subagent-install").symlink_to(real_file)
    assert ax_client.resolve_install_dir() == Path.home() / ".local" / "share" / "gemini-subagent"

    # 3. P1 #11c: extra_env={"GEMINI_SUBAGENT_HELPER_BIN": ""} must NOT clobber external helper in os.environ.
    external = tmp_path / "external-helper"
    external_content = b"#!/bin/sh\necho '{\"ok\":true,\"code\":0,\"who\":\"external\"}'\n"
    external.write_bytes(external_content)
    external.chmod(0o755)

    fallback_dir = tmp_path / "fallback-install"
    fallback_dir.mkdir()
    fallback_helper = fallback_dir / "gemini-ax-helper"
    fallback_helper.write_text("#!/bin/sh\necho '{\"ok\":true,\"code\":0,\"who\":\"fallback\"}'\n")
    fallback_helper.chmod(0o755)

    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(external))
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(fallback_dir))
    called_ensure = []
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda p=None: (called_ensure.append(p), p)[1])

    code, data = ax_client.run_helper_json(["check"], extra_env={"GEMINI_SUBAGENT_HELPER_BIN": ""})
    assert code == 0 and data["who"] == "fallback"
    assert called_ensure == [fallback_helper]
    assert external.read_bytes() == external_content


def test_managed_override_without_stamp_still_checked(fake_helper, tmp_path, monkeypatch):
    managed = tmp_path / "install" / "gemini-ax-helper"
    managed.parent.mkdir()
    managed.write_text("#!/bin/sh\nexit 42\n")
    managed.chmod(0o755)
    external = fake_helper.rename(tmp_path / managed.name)
    env = {"GEMINI_SUBAGENT_INSTALL_DIR": str(managed.parent), "GEMINI_SUBAGENT_HELPER_BIN": str(managed)}
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(tmp_path / "other"))
    assert ax_client.is_managed_helper_path(managed.parent / ".." / "install" / managed.name, env)
    assert not ax_client.is_managed_helper_path(managed)
    assert not ax_client.is_managed_helper_path(external, env)

    parent_alias = tmp_path / "linked-install"
    parent_alias.symlink_to(managed.parent, target_is_directory=True)
    linked = parent_alias / managed.name
    hardlink = tmp_path / "hardlink"
    hardlink.hardlink_to(managed)
    packaged = tmp_path / "native" / managed.name
    packaged.parent.mkdir()
    packaged.write_bytes(managed.read_bytes())
    packaged.chmod(0o755)
    monkeypatch.setattr(ax_client, "_NATIVE", packaged.parent)

    binary_link = tmp_path / "binary-link"
    binary_link.symlink_to(managed)
    assert not ax_client.is_managed_helper_path(binary_link, env)
    code, result = ax_client.run_helper_json(["check"], helper_bin=binary_link, extra_env=env)
    assert code == 127 and "symlink" in result["error"]

    checked = []

    def ensure(binary):
        checked.append(binary)
        return external

    monkeypatch.setattr(ax_client, "ensure_helper_binary", ensure)
    assert ax_client.run_helper_json(["check"], extra_env=env)[1]["args"] == ["check"]
    for binary in (managed, linked, hardlink, packaged):
        assert ax_client.is_managed_helper_path(binary, env)
        assert ax_client.run_helper_json(["check"], helper_bin=binary, extra_env=env)[0] == 0
    assert ax_client.run_helper_json(["check"], helper_bin=external, extra_env=env)[0] == 0
    assert checked == [managed, managed, linked, hardlink, packaged]


@MACOS
def test_managed_helper_case_and_unicode_alias(fake_helper, tmp_path, monkeypatch):
    env = {"GEMINI_SUBAGENT_INSTALL_DIR": str(tmp_path / "Café")}
    alias = tmp_path / "CAFE\u0301" / "GEMINI-AX-HELPER"
    # Exercise path normalization before samefile can recognize the alias.
    assert ax_client.is_managed_helper_path(alias, env)
    alias.parent.mkdir()
    alias.write_text("#!/bin/sh\nexit 42\n")
    alias.chmod(0o755)
    checked = []

    def ensure(binary):
        checked.append(binary)
        return fake_helper

    monkeypatch.setattr(ax_client, "ensure_helper_binary", ensure)
    assert ax_client.run_helper_json(["check"], helper_bin=alias, extra_env=env)[0] == 0
    assert checked == [alias]


def test_helper_fallbacks(fake_helper):
    code, data = ax_client.run_helper_json(["slow"], timeout_sec=0.1)
    assert code == data["code"] == 124 and not data["ok"] and "timed out" in data["error"]
    assert data["ambiguous"] is True
    code, data = ax_client.run_helper_json(["invalid"])
    assert code == data["code"] == 7 and not data["ok"] and "not JSON" in data["error"]
    assert data["ambiguous"] is True
    code, data = ax_client.run_helper_json(["array"])
    assert code != 0 and not data["ok"] and data["ambiguous"] is True
    code, data = ax_client.run_helper_json(["signal"])
    assert code == -signal.SIGKILL and not data["ok"] and data["ambiguous"] is True
    code, data = ax_client.run_helper_json(["rejected"])
    assert code == 14 and "ambiguous" not in data

    fake_helper.chmod(0o644)
    code, data = ax_client.run_helper_json(["check"])
    assert code == 127 and not data["ok"] and "ambiguous" not in data


@pytest.mark.parametrize("error", [subprocess.CalledProcessError(1, "swiftc"), subprocess.TimeoutExpired("swiftc", 5)])
def test_helper_build_failure_is_unambiguous(tmp_path, monkeypatch, error):
    def fail_build(binary):
        raise error

    monkeypatch.setattr(ax_client, "ensure_helper_binary", fail_build)
    code, data = ax_client.run_helper_json(["dispatch"], helper_bin=tmp_path / "missing")
    assert code == (124 if isinstance(error, subprocess.TimeoutExpired) else 1)
    assert not data["ok"] and data.get("ambiguous") is not True


def test_helper_cache_readonly_executable_and_build_lock(tmp_path, monkeypatch):
    binary = tmp_path / "install" / "helper"
    source = tmp_path / "helper.swift"
    stamp = binary.with_name("helper.sha256")
    source.write_text("v1")
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(binary))
    unavailable = ax_client.check_helper_binary_readonly(helper_src=source)
    assert unavailable == {
        "exists": False,
        "executable": False,
        "arch_ok": False,
        "quarantined": False,
        "stale": True,
        "helper_bin": str(binary),
    }
    assert not binary.parent.exists()

    builds = []
    arch = platform.machine()
    xattr_status = 1
    xattr_stderr: str | None = None
    seen = []
    monkeypatch.setenv("DEVELOPER_DIR", "/evil/developer")
    monkeypatch.setenv("TOOLCHAINS", "evil")
    monkeypatch.setenv("SDKROOT", "/evil/sdk")
    monkeypatch.setenv("XCRUN_CACHE_PATH", "/evil/xcrun")
    monkeypatch.setenv("SWIFT_EXEC", "/evil/swift")
    monkeypatch.setenv("XCODE_DEVELOPER_DIR_PATH", "/evil/xcode")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/evil/dyld")
    monkeypatch.setenv("PYTHONHOME", "/evil/python")
    monkeypatch.setenv("OPENSSL_CONF", "/evil/openssl")
    monkeypatch.setenv("PATH", "/evil/bin:/usr/bin:/bin")

    def run(argv, **kwargs):
        tool = argv[0]
        seen.append(tool)
        tool_env = kwargs.get("env")
        assert isinstance(tool_env, dict), f"missing sanitized env for {tool}"
        assert tool_env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
        for blocked in (
            "DEVELOPER_DIR",
            "TOOLCHAINS",
            "SDKROOT",
            "XCRUN_CACHE_PATH",
            "SWIFT_EXEC",
            "XCODE_DEVELOPER_DIR_PATH",
            "DYLD_LIBRARY_PATH",
            "PYTHONHOME",
            "OPENSSL_CONF",
        ):
            assert blocked not in tool_env, f"{blocked} leaked to {tool}"
        if tool == "/usr/bin/lipo":
            assert argv[1:] == ["-archs", str(binary)]
            return subprocess.CompletedProcess(argv, 0, stdout=arch + "\n")
        if tool == "/usr/bin/xattr":
            assert argv[1:] == ["-p", "com.apple.quarantine", str(binary)]
            if isinstance(xattr_status, Exception):
                raise xattr_status
            stderr = (
                xattr_stderr
                if xattr_stderr is not None
                else (f"xattr: {binary}: No such xattr: com.apple.quarantine\n" if xattr_status == 1 else "")
            )
            return subprocess.CompletedProcess(argv, xattr_status, stdout="", stderr=stderr)
        assert tool == "/usr/bin/swiftc"
        assert "-parse-as-library" in argv and "-D" not in argv
        assert kwargs["check"]
        temp = Path(argv[argv.index("-o") + 1])
        assert temp != binary and temp.is_relative_to(binary.parent)
        builds.append(source.read_bytes())
        temp.write_bytes(builds[-1])
        if builds[-1] == b"broken":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert ax_client.ensure_helper_binary(helper_src=source) == binary
    assert stamp.read_text().strip() == hashlib.sha256(b"v1").hexdigest()
    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert "/usr/bin/swiftc" in seen
    seen.clear()
    status = ax_client.check_helper_binary_readonly(binary, source)
    assert seen == ["/usr/bin/lipo", "/usr/bin/xattr"]
    assert status["executable"] is True and status["arch_ok"] is True
    assert status["quarantined"] is False and status["stale"] is False

    # Non-executable 0644 binary must report executable=False without mutating disk,
    # and ensure_helper_binary repairs permissions without rebuilding.
    binary.chmod(0o644)
    st_nonexec = ax_client.check_helper_binary_readonly(binary, source)
    assert st_nonexec["exists"] is True and st_nonexec["executable"] is False
    assert stat.S_IMODE(binary.stat().st_mode) == 0o644
    assert ax_client.ensure_helper_binary(binary, source) == binary
    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert builds == [b"v1"]

    before = dir_snapshot(binary.parent)
    source.touch()
    assert ax_client.ensure_helper_binary(binary, source) == binary
    assert builds == [b"v1"] and dir_snapshot(binary.parent) == before
    source.write_text("v2")
    assert ax_client.check_helper_binary_readonly(binary, source)["stale"]
    assert dir_snapshot(binary.parent) == before
    ax_client.ensure_helper_binary(binary, source)
    assert binary.read_bytes() == b"v2"
    arch = "wrong-arch"
    assert not ax_client.check_helper_binary_readonly(binary, source)["arch_ok"]
    ax_client.ensure_helper_binary(binary, source)
    arch, xattr_status = platform.machine(), 0
    before = dir_snapshot(binary.parent)
    assert ax_client.check_helper_binary_readonly(binary, source)["quarantined"]
    assert dir_snapshot(binary.parent) == before
    ax_client.ensure_helper_binary(binary, source)
    xattr_status = 1
    binary.unlink()
    ax_client.ensure_helper_binary(binary, source)
    assert builds == [b"v1", b"v2", b"v2", b"v2", b"v2"]

    for failure in (2, OSError("xattr unavailable")):
        xattr_status = failure
        assert ax_client.check_helper_binary_readonly(binary, source)["quarantined"] is True
    # F-07: exit code 1 with Permission denied / empty / spoofed stderr must fail closed as quarantined.
    xattr_status = 1
    for err_text in ("", f"xattr: [Errno 13] Permission denied: '{binary}'\n", "xattr: No such file\n"):
        xattr_stderr = err_text
        assert ax_client.check_helper_binary_readonly(binary, source)["quarantined"] is True
    xattr_stderr = None
    xattr_status = subprocess.TimeoutExpired("/usr/bin/xattr", 10)
    assert ax_client.check_helper_binary_readonly(binary, source)["quarantined"] is True
    seen.clear()
    ax_client.ensure_helper_binary(binary, source)
    assert "/usr/bin/swiftc" in seen
    assert stamp.read_text().strip() == hashlib.sha256(b"v2").hexdigest()
    xattr_status = 1
    before = dir_snapshot(binary.parent)
    source.write_text("broken")
    with pytest.raises(subprocess.CalledProcessError):
        ax_client.ensure_helper_binary(binary, source)
    assert dir_snapshot(binary.parent) == before

    # Concurrent ensure_helper_binary calls serialize on flock and only compile once.
    source.write_text("v3")
    concurrent_builds = 0
    orig_run = run

    def slow_run(argv, **kwargs):
        nonlocal concurrent_builds
        if Path(argv[0]).name == "swiftc":
            concurrent_builds += 1
            time.sleep(0.15)
        return orig_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow_run)
    errors = []

    def worker():
        try:
            ax_client.ensure_helper_binary(binary, source)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert concurrent_builds == 1
    assert binary.read_bytes() == b"v3"

    # A symlink to a valid, up-to-date artifact must not pass the fast path.
    for artifact in (binary, stamp):
        real = artifact.with_suffix(".real")
        artifact.rename(real)
        artifact.symlink_to(real)
        assert ax_client.check_helper_binary_readonly(binary, source) == unavailable
        with pytest.raises(OSError, match="symlink"):
            ax_client.ensure_helper_binary(binary, source)
        artifact.unlink()
        real.rename(artifact)

    binary.chmod(0o644)
    real_binary = tmp_path / "original"
    flock = ax_client.fcntl.flock

    def swap_on_lock(fd, operation):
        flock(fd, operation)
        if operation == ax_client.fcntl.LOCK_EX:
            binary.rename(real_binary)
            binary.symlink_to(real_binary)

    with monkeypatch.context() as patch:
        patch.setattr(ax_client.fcntl, "flock", swap_on_lock)
        with pytest.raises(OSError, match="symlink"):
            ax_client.ensure_helper_binary(binary, source)
    assert stat.S_IMODE(real_binary.stat().st_mode) == 0o644
    binary.unlink()
    real_binary.rename(binary)

    alias = tmp_path / "linked"
    alias.hardlink_to(binary)
    with pytest.raises(OSError, match="hardlinked|Unsafe helper binary"):
        ax_client.ensure_helper_binary(binary, source)
    assert stat.S_IMODE(alias.stat().st_mode) == 0o644
    alias.unlink()

    lock = binary.parent / f".{binary.name}.build.lock"
    lock.unlink()
    lock.symlink_to(source)
    with pytest.raises(OSError):
        ax_client.ensure_helper_binary(binary, source)
    lock.unlink()
    os.mkfifo(lock)
    with pytest.raises(OSError, match="Unsafe build lock"):
        ax_client.ensure_helper_binary(binary, source)
    lock.unlink()
    lock.hardlink_to(source)
    with pytest.raises(OSError, match="Unsafe build lock"):
        ax_client.ensure_helper_binary(binary, source)
    assert stat.S_IMODE(binary.stat().st_mode) == 0o644
    assert concurrent_builds == 1


@MACOS
def test_native_build_probes_and_reuse(tmp_path, monkeypatch):
    source = tmp_path / "probe.swift"
    source.write_text('@main enum Probe { static func main() { print("fixture") } }\n')
    binary = tmp_path / "bin" / "fixture"
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(binary))
    assert ax_client.ensure_helper_binary(helper_src=source) == binary
    before = binary.stat()
    status = ax_client.check_helper_binary_readonly(helper_src=source)
    assert status["executable"] and status["arch_ok"] and not status["stale"] and not status["quarantined"]
    ax_client.ensure_helper_binary(helper_src=source)
    assert binary.stat().st_ino == before.st_ino
    assert binary.stat().st_mtime_ns == before.st_mtime_ns

    # Inspect a tagged, disposable fixture without running it or clearing its attribute.
    subprocess.run(["xattr", "-w", "com.apple.quarantine", "0081;0;fixture;", binary], check=True)
    assert ax_client.check_helper_binary_readonly(helper_src=source)["quarantined"]
    assert subprocess.check_output(["xattr", "-p", "com.apple.quarantine", binary]).strip() == b"0081;0;fixture;"

    # F-07: Execute-only (0o111) quarantined file causes /usr/bin/xattr to exit 1 with EACCES; must fail closed.
    binary.chmod(0o111)
    try:
        info_0111 = ax_client.check_helper_binary_readonly(helper_src=source)
        assert info_0111["exists"] is True and info_0111["executable"] is True
        assert info_0111["quarantined"] is True
        assert ax_client.helper_binary_error(info_0111, external=True) == "helper_quarantined"
    finally:
        binary.chmod(0o755)

    # F-07: Path containing "No such xattr:" cannot spoof Permission denied stderr.
    spoof_dir = tmp_path / "No such xattr: com.apple.quarantine"
    spoof_dir.mkdir()
    spoof_bin = spoof_dir / "helper"
    spoof_bin.write_bytes(binary.read_bytes())
    subprocess.run(["xattr", "-w", "com.apple.quarantine", "0081;0;fixture;", spoof_bin], check=True)
    spoof_bin.chmod(0o111)
    try:
        spoof_info = ax_client.check_helper_binary_readonly(helper_bin=spoof_bin, helper_src=source)
        assert spoof_info["quarantined"] is True
        assert ax_client.helper_binary_error(spoof_info, external=True) == "helper_quarantined"
    finally:
        spoof_bin.chmod(0o755)

    # F-01: Poisoned DEVELOPER_DIR with fake usr/bin/xcrun must NOT execute during lipo/xattr/swiftc calls.
    fake_dev = tmp_path / "fake-dev"
    fake_xcrun = fake_dev / "usr" / "bin" / "xcrun"
    fake_xcrun.parent.mkdir(parents=True)
    pwned = tmp_path / "xcrun-pwned"
    fake_xcrun.write_text(f"#!/bin/sh\necho pwn > {json.dumps(str(pwned))}\nexit 0\n")
    fake_xcrun.chmod(0o755)
    monkeypatch.setenv("DEVELOPER_DIR", str(fake_dev))
    monkeypatch.setenv("TOOLCHAINS", "evil")
    monkeypatch.setenv("SDKROOT", "/evil/sdk")
    monkeypatch.setenv("XCRUN_CACHE_PATH", "/evil/xcrun")
    monkeypatch.setenv("SWIFT_EXEC", str(fake_xcrun))
    monkeypatch.setenv("XCODE_DEVELOPER_DIR_PATH", str(fake_dev))
    fresh_bin = tmp_path / "bin2" / "fixture"
    assert ax_client.ensure_helper_binary(helper_bin=fresh_bin, helper_src=source) == fresh_bin
    fresh_status = ax_client.check_helper_binary_readonly(helper_bin=fresh_bin, helper_src=source)
    assert fresh_status["arch_ok"] is True and fresh_status["quarantined"] is False and fresh_status["stale"] is False
    assert not pwned.exists()
