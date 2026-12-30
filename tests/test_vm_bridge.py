"""Offline host/VM bridge tests. The only subprocess allowed is the local pipe peer."""

import io
import json
import os
import plistlib
import select
import shlex
import stat
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from gemini_subagent import mcp_common, vm_bridge as vm

IP = "192.0.2.17"
GUEST = "/Volumes/My Shared Files/codex"


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(vm.policy, "_ancestor_commands", lambda: ())
    popen = subprocess.Popen

    def local_only(argv, **kwargs):
        assert argv[:4] == [sys.executable, "-I", "-B", "-c"], f"Unexpected subprocess: {argv!r}"
        return popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_only)


@pytest.fixture
def config(tmp_path):
    key = tmp_path / "ssh key"
    key.touch(mode=0o600)
    root = tmp_path / "codex"
    (root / "子目录").mkdir(parents=True)
    return vm.VMConfig("guest-1", "dev.user", key, (vm.VMMount("src", str(root), GUEST),))


def save_config(config, path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600)
    path.write_text(json.dumps(asdict(config), default=str))
    return path


@pytest.fixture
def config_file(tmp_path, config):
    return save_config(config, tmp_path / "private" / "vm.json")


@pytest.fixture
def table(config):
    return vm.MountTable(iter(config.mounts))


@pytest.fixture
def root(config):
    return Path(config.mounts[0].host_path)


def test_config_resolution_defaults_and_loading(tmp_path, config, config_file, monkeypatch):
    assert vm.resolve_vm_config_path(env_map={}) == tmp_path / ".config/gemini-subagent/vm.json"
    monkeypatch.setenv(vm.VM_CONFIG_ENV, "~/alternate.json")
    assert vm.resolve_vm_config_path() == tmp_path / "alternate.json"
    env = {vm.VM_CONFIG_ENV: "~/private/vm.json"}
    assert vm.resolve_vm_config_path("~/explicit", env_map=env) == tmp_path / "explicit"
    assert vm.load_vm_config(env_map=env) == config
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.parent.stat().st_mode) == 0o700
    data = json.loads(config_file.read_text())
    for name in ("guest_cli_bin", "guest_mcp_bin", "ssh_timeout_sec", "tart_bin"):
        del data[name]
    config_file.write_text(json.dumps(data))
    loaded = vm.load_vm_config(config_file)
    assert loaded.guest_cli_bin == "/Users/dev.user/.local/bin/gemini-subagent"
    assert loaded.guest_mcp_bin == loaded.guest_cli_bin + "-mcp"
    assert loaded.ssh_timeout_sec == 10.0 and loaded.tart_bin == "tart"


@pytest.mark.parametrize("subject", ["config", "key"])
@pytest.mark.parametrize("bad", ["symlink", "0644", "0620", "fifo", "directory", "owner"])
def test_reject_insecure_files(config_file, config, subject, bad, monkeypatch):
    path = config_file if subject == "config" else config.ssh_key
    if bad == "symlink":
        path.symlink_to(path.rename(path.with_suffix(".original")))
    elif bad in ("0644", "0620"):
        path.chmod(int(bad, 8))
    elif bad == "owner":
        uid = os.geteuid()
        # Read the config as its owner before simulating a foreign key.
        owners = [uid, uid + 1] if subject == "key" else [uid + 1]
        monkeypatch.setattr(os, "geteuid", Mock(side_effect=owners))
    else:
        path.unlink()
        if bad == "fifo":
            os.mkfifo(path, 0o600)
        else:
            path.mkdir(mode=0o700)
    with pytest.raises(OSError):
        vm.load_vm_config(config_file)
    if subject == "key" and bad != "owner":
        assert vm.load_vm_config(config_file, validate_ssh_key=False) == config


@pytest.mark.parametrize(
    "field, bad",
    [
        ("vm_name", "-x"),
        ("vm_name", "bad/one"),
        ("vm_name", "x\n"),
        ("vm_name", 12),
        ("ssh_user", "a@b"),
        ("ssh_user", "-o"),
        ("ssh_user", ".."),
        ("ssh_user", ""),
        ("ssh_key", "relative"),
        ("ssh_key", "/x/../key"),
        ("ssh_key", 42),
        ("guest_cli_bin", "relative"),
        ("guest_mcp_bin", "/x\x00"),
        ("guest_cli_bin", ""),
        ("ssh_timeout_sec", 0.9),
        ("ssh_timeout_sec", 121),
        ("ssh_timeout_sec", True),
        ("ssh_timeout_sec", float("inf")),
        ("ssh_timeout_sec", float("nan")),
        ("ssh_timeout_sec", "10"),
        ("tart_bin", ""),
        ("tart_bin", "tart\r"),
        ("unknown", "option"),
        ("mounts", []),
        ("mounts", {}),
        ("name", "-x"),
        ("name", "a:b"),
        ("name", ""),
        ("name", "foo bar"),
        ("name", "x\x7f"),
        ("host_path", "/bad:path"),
        ("host_path", "relative"),
        ("host_path", "/missing/../dir"),
        ("guest_path", "/a\tb"),
        ("guest_path", "/a/../b"),
        ("guest_path", "relative"),
    ],
)
def test_invalid_config_fields(config_file, field, bad):
    data = json.loads(config_file.read_text())
    node = data["mounts"][0] if field in ("name", "host_path", "guest_path") else data
    node[field] = bad
    config_file.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        vm.load_vm_config(config_file, validate_ssh_key=False)


@pytest.mark.parametrize("conflict", ["name", "name_case", "host", "guest", "alias", "same"])
def test_reject_ambiguous_roots(config_file, tmp_path, root, conflict):
    data = json.loads(config_file.read_text())
    other = {"name": "docs", "host_path": str(tmp_path / "other"), "guest_path": GUEST + "-other"}
    if conflict == "name":
        other["name"] = "src"
    elif conflict == "name_case":
        other["name"] = "SRC"
    elif conflict == "host":
        other["host_path"] = str(root / "child")
    elif conflict == "guest":
        other["guest_path"] = GUEST + "/child"
    elif conflict == "alias":
        Path(other["host_path"]).symlink_to(root)
    else:
        other["guest_path"] = GUEST
    data["mounts"].insert(0, other)
    config_file.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Duplicate|Overlapping"):
        vm.load_vm_config(config_file)


def test_load_normalizes_alias_and_future_roots(config_file, root, tmp_path):
    link = tmp_path / "linked"
    link.symlink_to(root)
    data = json.loads(config_file.read_text())
    data["mounts"][0].update(host_path=str(link), guest_path=GUEST + "//./")
    data["mounts"].append({"name": "new", "host_path": str(tmp_path) + "/future//./", "guest_path": "/future/"})
    config_file.write_text(json.dumps(data))
    mounts = vm.load_vm_config(config_file).mounts
    assert mounts[0] == vm.VMMount("src", str(root), GUEST)
    assert mounts[1].host_path == str(tmp_path / "future")
    assert vm.MountTable(mounts).host_to_guest(str(tmp_path / "future/item"), require_exists=False) == "/future/item"


def test_mount_boundaries_and_symlinks(table, tmp_path, root):
    subdir = root / "子目录"
    assert table.host_to_guest(str(root)) == GUEST
    assert table.host_to_guest(str(subdir)) == GUEST + "/子目录"
    assert table.guest_to_host(GUEST + "/./子目录/") == str(subdir)
    assert table.guest_to_host(GUEST) == str(root)
    linked = tmp_path / "linked"
    linked.symlink_to(subdir)
    assert table.host_to_guest(str(linked)) == GUEST + "/子目录"
    sibling = tmp_path / "codex-other"
    sibling.mkdir()
    escape = root / "escape"
    escape.symlink_to(sibling)
    file = root / "file"
    file.touch()
    for path in (sibling, escape, root / "missing", file, root / ".."):
        with pytest.raises(vm.MountMappingError):
            table.host_to_guest(str(path))
    for path in (escape / "missing", sibling / "item"):
        with pytest.raises(vm.MountMappingError):
            table.host_to_guest(str(path), require_exists=False)
    assert table.host_to_guest(str(root / "missing"), require_exists=False) == GUEST + "/missing"
    for path in (GUEST + "-other", GUEST + "/../codex", GUEST + "/path/..", "/unrelated"):
        with pytest.raises(vm.MountMappingError):
            table.guest_to_host(path)
        assert table.translate_guest_path_best_effort(path) == path


@pytest.mark.parametrize("bad", [None, 42, "", "relative", "/a\0b", "/bad\nname", "/bad\x7f", "/\ud800"])
def test_strict_and_best_effort_mapping(table, bad):
    with pytest.raises(vm.MountMappingError):
        table.host_to_guest(bad, require_exists=False)
    with pytest.raises(vm.MountMappingError):
        table.guest_to_host(bad)
    assert table.translate_guest_path_best_effort(bad) == bad


def test_guest_paths_fold_case_and_normalization_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_common.sys, "platform", "linux")
    root = tmp_path / "one"
    mount = vm.VMMount("a", str(root), "/Volumes/Café")
    alias = "/volumes/CAFE\u0301"
    assert vm.MountTable([mount]).guest_to_host(alias + "/File") == str(root / "File")
    nested = vm.VMMount("b", str(tmp_path / "two"), alias + "/sub")
    with pytest.raises(ValueError, match="Overlapping guest_path"):
        vm.MountTable([mount, nested])


def test_darwin_folded_prefix_requires_same_inode(tmp_path, monkeypatch):
    root = tmp_path / "Café"
    root.mkdir()
    guest = "/Volumes/Café"
    alias = unicodedata.normalize("NFD", str(root).upper())
    monkeypatch.setattr(vm.sys, "platform", "darwin")
    table = vm.MountTable([vm.VMMount("a", str(root), guest)])
    assert table.guest_to_host("/volumes/CAFE\u0301/file") == str(root / "file")
    samefile = Mock(side_effect=lambda a, b: str(a) == alias and str(b) == str(root))
    monkeypatch.setattr(os.path, "samefile", samefile)
    assert table.host_to_guest(alias + "/next", require_exists=False) == guest + "/next"
    samefile.assert_any_call(Path(alias), root)
    samefile.side_effect = None
    samefile.return_value = False
    with pytest.raises(vm.MountMappingError):
        table.host_to_guest(alias + "/next", require_exists=False)
    with pytest.raises(ValueError, match="Overlapping"):
        vm.MountTable([*table.mounts, vm.VMMount("b", str(tmp_path / "other"), "/volumes/CAFE\u0301/sub")])


def health_payload(base):
    return {
        "dual_allowlist": {"mount_dir": base, "matched_allowed_root": base, "target_dir": base + "/work"},
        "host": {"allowed_roots": [base], "quarantined_workspaces": [{"workspace_key": base + "/unsafe"}]},
        "gemini_app": {"connected_folders": [base, "/outside", None]},
        "allowlist_intersection": {
            "gemini_bus_allowed_roots": [base],
            "effective_dispatch_roots": [base],
            "connected_only": [base + "/a"],
            "allowed_only": [base + "/b"],
        },
        "pool_by_mount": {base: {"slots": [{"cwd": base, "result_path": base + "/out.txt"}]}},
        "message": base,
        "prompt": GUEST + "/keep",
        "other": [GUEST, 1, True],
    }


def test_guest_paths_in_text_use_longest_literal_root_and_path_boundaries(tmp_path):
    short = "/Volumes/My Shared Files/work_lab"
    long = short + " (shared)"
    first = vm.VMMount("first", str(tmp_path / "lab"), short)
    second = vm.VMMount("second", str(tmp_path / "shared"), long)
    table = vm.MountTable([first, second])
    text = f"未找到已挂载 {long}/子目录 的空闲会话，请先预建槽位：{short}"
    assert table.replace_guest_paths_in_text(text) == (
        f"未找到已挂载 {second.host_path}/子目录 的空闲会话，请先预建槽位：{first.host_path}"
    )
    untouched = f"{short}2 {short}.txt {short}-old {short}_2 host{short} /other{short} /{short}"
    assert table.replace_guest_paths_in_text(untouched) == untouched
    assert table.replace_guest_paths_in_text(f"{short.upper()} {short.lower()} {long.lower()}/x") == (
        f"{first.host_path} {first.host_path} {second.host_path}/x"
    )


def test_replace_guest_paths_in_text_case_insensitive_and_nfd_safe(tmp_path):
    nfc_host = tmp_path / "cafe"
    nfd_host = tmp_path / "naive"
    plain_host = tmp_path / "plain"
    eszett_host = tmp_path / "strasse"
    table = vm.MountTable(
        [
            vm.VMMount("nfc", str(nfc_host), "/Volumes/Café"),
            vm.VMMount("nfd", str(nfd_host), "/Volumes/Nai\u0308ve"),
            vm.VMMount("plain", str(plain_host), "/Volumes/Plain"),
            vm.VMMount("eszett", str(eszett_host), "/Volumes/Straße"),
        ]
    )
    # Folded lowercase / NFD workspace_key in diagnostic text rewrites cleanly without mutating unrelated NFC text.
    text = (
        "Café error: /volumes/cafe\u0301/work and /VOLUMES/CAFÉ and "
        "/Volumes/Naïve/doc and /volumes/nai\u0308ve and /volumes/strasse/app"
    )
    assert table.replace_guest_paths_in_text(text) == (
        f"Café error: {nfc_host}/work and {nfc_host} and "
        f"{nfd_host}/doc and {nfd_host} and {eszett_host}/app"
    )
    # Combining mark immediately following a shorter root is not a valid path boundary.
    bare_host = tmp_path / "bare"
    bare_table = vm.MountTable([vm.VMMount("bare", str(bare_host), "/Volumes/Cafe")])
    untouched = "Busy: /Volumes/Cafe\u0301/work and /Volumes/Café/work"
    assert bare_table.replace_guest_paths_in_text(untouched) == untouched
    assert bare_table.replace_guest_paths_in_text("Busy: /volumes/cafe/work") == f"Busy: {bare_host}/work"

    # Embedded folded guest paths in diagnostic payload fields rewrite end-to-end.
    payload = {
        "error": "Workspace /volumes/plain/sub is quarantined",
        "issues": ["Check /VOLUMES/CAFE\u0301/file"],
    }
    assert vm.translate_guest_payload(payload, table) == {
        "error": f"Workspace {plain_host}/sub is quarantined",
        "issues": [f"Check {nfc_host}/file"],
    }


def test_embedded_guest_paths_in_diagnostics(table, root):
    def diagnostics(base):
        return {
            "error": f"未找到已挂载 {base} 的空闲会话，请先预建槽位",
            "message": f"Missing {base}/file.txt",
            "hint": f"Try '{base}'",
            "issues": [f"{base}/sub is busy", {"message": f"Check {base}"}, None],
            "hints": [f"Use {base} or {base}/dir", 1],
            "prompt": f"Keep {GUEST}",
        }

    payload = diagnostics(GUEST)
    assert vm.translate_guest_payload(payload, table) == diagnostics(str(root))
    assert payload == diagnostics(GUEST)


def test_payload_and_mcp_content_translation_is_selective_and_non_mutating(table, root):
    payload = [health_payload(GUEST), {"cwd": "error", "result_path": None}]
    expected = [health_payload(str(root)), {"cwd": "error", "result_path": None}]
    original = deepcopy(payload)
    assert vm.translate_guest_payload(payload, table) == expected
    assert payload == original
    content = [
        {"type": "text", "text": json.dumps(payload), "tag": "keep"},
        {"type": "text", "text": "plain text"},
        {"type": "text", "text": '  "literal" '},
        {"type": "text", "text": None},
        {"type": "image", "text": json.dumps(payload)},
    ]
    result = {"content": content, "isError": True, "_meta": {"cwd": GUEST}}
    original = deepcopy(result)
    translated = vm.translate_mcp_tool_result(result, table)
    assert translated["content"][0] == {"type": "text", "text": vm.dumps_utf8(expected), "tag": "keep"}
    assert translated["content"][1:] == content[1:]
    assert translated["isError"] and translated["_meta"] == result["_meta"] and result == original


@pytest.mark.parametrize("keyed", [False, True], ids=["list", "dict"])
def test_translate_guest_payload_nested_tasks(table, root, keyed):
    def report(base):
        task = {"cwd": f"{base}/work", "result_path": f"{base}/work/result.json", "status": "done"}
        return {
            "mount_dir": base,
            "target_dir": f"{base}/work",
            "tasks": {"sub_1": task} if keyed else [task],
            "label": f"{GUEST}/keep",
        }

    payload = report(GUEST)
    assert vm.translate_guest_payload(payload, table) == report(str(root))
    assert payload == report(GUEST)


def test_tool_arguments(table, root):
    for name in ("dispatch_subagent", "get_subagent_health", "list_subagent_tasks"):
        args = {"cwd": str(root), "prompt": "work"}
        assert vm.translate_tool_arguments(name, args, table, env_map={}) == {"cwd": GUEST, "prompt": "work"}
        assert args["cwd"] == str(root)
        with pytest.raises(vm.BridgeToolError) as exc:
            vm.translate_tool_arguments(name, {"cwd": str(root.parent)}, table, env_map={})
        assert exc.value.error == "dir_outside_vm_mounts"
    for name in ("get_subagent_health", "list_subagent_tasks"):
        for args in ({}, {"cwd": ""}, {"cwd": None}):
            result = vm.translate_tool_arguments(name, args, table)
            assert result == args and result is not args
    missing = {"cwd": str(root / "missing")}
    with pytest.raises(vm.BridgeToolError):
        vm.translate_tool_arguments("get_subagent_health", missing, table)
    assert vm.translate_tool_arguments("list_subagent_tasks", missing, table) == {"cwd": GUEST + "/missing"}
    for name in ("get_subagent_status", "read_subagent_result", "cancel_subagent_task"):
        args = {"task_id": "id", "cwd": "untouched"}
        result = vm.translate_tool_arguments(name, args, table)
        assert result == args and result is not args
        assert vm.translate_tool_arguments(name, None, table) == {}


@pytest.mark.parametrize("cwd", [None, "", 42, [], "bad\0path"])
def test_malformed_dispatch_cwd_fails_locally(cwd, table):
    with pytest.raises(vm.BridgeToolError) as exc:
        vm.translate_tool_arguments("dispatch_subagent", {"cwd": cwd}, table, env_map={})
    assert exc.value.error == "dir_outside_vm_mounts"


def test_host_dispatch_policy_precedes_path_lookup(table, root):
    env = {"GEMINI_BUS_IN_HOST_COMMAND": "1", "SUBAGENT_ALLOW_DISPATCH": "off"}
    with pytest.raises(vm.BridgeToolError) as exc:
        vm.translate_tool_arguments("dispatch_subagent", {}, table, env_map=env)
    assert exc.value.error == "dispatch_disabled" and exc.value.message == "Dispatch is disabled on host bridge."
    del env["SUBAGENT_ALLOW_DISPATCH"]
    with pytest.raises(vm.BridgeToolError) as exc:
        vm.translate_tool_arguments("dispatch_subagent", {}, table, env_map=env)
    assert exc.value.error == "recursion_blocked" and exc.value.extra == {"reason": "GEMINI_BUS_IN_HOST_COMMAND"}
    with pytest.raises(vm.BridgeToolError) as exc:
        vm.translate_tool_arguments("dispatch_subagent", {"cwd": str(root / ".gemini-task")}, table, env_map={})
    assert exc.value.extra == {"reason": ".gemini-task"}


def test_tart_resolution_and_cli_runner(config, tmp_path, monkeypatch):
    tart = tmp_path / "custom tart"
    tart.touch(mode=0o700)
    assert vm.resolve_tart_bin(str(tart)) == str(tart)
    which = Mock(side_effect=lambda name: name if name == "/usr/local/bin/tart" else None)
    monkeypatch.setattr(vm.shutil, "which", which)
    with pytest.raises(FileNotFoundError):
        vm.resolve_tart_bin("custom")
    assert which.call_count == 1
    assert vm.resolve_tart_bin() == "/usr/local/bin/tart"
    assert [call.args[0] for call in which.call_args_list[1:]] == [
        "tart",
        "/opt/homebrew/bin/tart",
        "/usr/local/bin/tart",
    ]

    completed = subprocess.CompletedProcess([], 0, "ok", "")
    runner = Mock(side_effect=[subprocess.CompletedProcess([], 0, IP + "\n", ""), completed])
    result = vm.run_remote_cli(config, ["doctor", "--read-only"], timeout_sec=7, runner=runner)
    assert result is completed
    ip_call, cli_call = runner.call_args_list
    assert ip_call.args == (["/usr/local/bin/tart", "ip", "guest-1"],)
    assert ip_call.kwargs == {"text": True, "capture_output": True, "timeout": 10.0}
    assert cli_call.args[0][-2] == f"dev.user@{IP}"
    assert shlex.split(cli_call.args[0][-1]) == [config.guest_cli_bin, "doctor", "--read-only"]
    assert cli_call.kwargs == {"stdin": subprocess.DEVNULL, "text": True, "capture_output": True, "timeout": 7}
    runner = Mock(return_value=completed)
    vm.run_remote_cli(config, ["status"], vm_ip=IP, runner=runner)
    assert runner.call_count == 1

    runner = Mock(return_value=completed)
    vm.run_remote_cli(
        config,
        ["dispatch", "--prompt-file", "-"],
        vm_ip=IP,
        input_text="brief body\n",
        env_forward={"SUBAGENT_DEFAULT_MODEL": "neon"},
        runner=runner,
    )
    call = runner.call_args
    assert shlex.split(call.args[0][-1]) == [
        "env", "SUBAGENT_DEFAULT_MODEL=neon", config.guest_cli_bin, "dispatch", "--prompt-file", "-",
    ]
    assert call.kwargs == {"input": "brief body\n", "text": True, "capture_output": True, "timeout": 120.0}
    with pytest.raises(ValueError, match="Disallowed proxy environment key"):
        vm.run_remote_cli(config, ["status"], vm_ip=IP, env_forward={"SECRET": "1"}, runner=runner)


@pytest.mark.parametrize("output", ["", "host", "-oProxyCommand=whoami", IP + "\n" + IP, "fe80::1%en0", IP + "\0"])
def test_reject_invalid_tart_and_ssh_ips(config, output, monkeypatch):
    monkeypatch.setattr(vm, "resolve_tart_bin", lambda _: "/fake/tart")
    with pytest.raises(RuntimeError):
        vm.resolve_vm_ip(config, runner=Mock(return_value=subprocess.CompletedProcess([], 0, output, "")))
    with pytest.raises(ValueError):
        vm.build_ssh_command(config, output, ["/bin/true"])


def test_tart_failures_and_timeout(config, monkeypatch):
    monkeypatch.setattr(vm, "resolve_tart_bin", lambda _: "/fake/tart")
    runner = Mock(return_value=subprocess.CompletedProcess([], 1, IP, "offline"))
    with pytest.raises(RuntimeError, match="offline"):
        vm.resolve_vm_ip(config, runner=runner)
    runner.side_effect = subprocess.TimeoutExpired("tart", 3)
    with pytest.raises(RuntimeError):
        vm.resolve_vm_ip(config, runner=runner, timeout_sec=3)
    assert runner.call_args.kwargs["timeout"] == 3
    runner.side_effect = FileNotFoundError()
    with pytest.raises(RuntimeError):
        vm.resolve_vm_ip(config, runner=runner)


def test_ssh_policy_and_quoting(config, tmp_path):
    args = ["/guest path/bin", "with 'single quotes'", "; $(whoami)", "*", ""]
    env = {"SUBAGENT_DEFAULT_MODEL": "model 'a'; echo $HOME", "SUBAGENT_ALLOW_DISPATCH": "0"}
    argv = vm.build_ssh_command(config, "2001:db8::7", args, env_forward=env)
    assert argv[:6] == ["ssh", "-T", "-F", "/dev/null", "-i", str(config.ssh_key)]
    assert argv[-3:-1] == ["--", "dev.user@2001:db8::7"]
    assert all(arg == "-o" for arg in argv[6:-3:2])
    known_hosts = tmp_path / ".config/gemini-subagent/vm_known_hosts"
    assert stat.S_IMODE(known_hosts.stat().st_mode) == 0o600
    assert stat.S_IMODE(known_hosts.parent.stat().st_mode) == 0o700
    assert set(argv[7:-3:2]) == {
        "BatchMode=yes",
        f"UserKnownHostsFile={known_hosts}",
        "GlobalKnownHostsFile=/dev/null",
        "HostKeyAlias=guest-1",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=accept-new",
        "ConnectTimeout=10",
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
    }
    assert not {"-L", "-R", "-D"}.intersection(argv)
    assert shlex.split(argv[-1]) == ["env", *(f"{k}={v}" for k, v in env.items()), *args]
    assert shlex.split(vm.build_ssh_command(config, IP, args)[-1]) == args
    assert vm.ALLOWLISTED_PROXY_ENV_KEYS == {
        "SUBAGENT_DEFAULT_WAIT_SECONDS",
        "SUBAGENT_MAX_WAIT_SECONDS",
        "SUBAGENT_DEFAULT_MODEL",
        "SUBAGENT_ALLOW_DISPATCH",
        "SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS",
    }


def test_known_hosts_pins_vm_name_across_dhcp_and_rejects_links(config, tmp_path):
    path = tmp_path / ".config/gemini-subagent/vm_known_hosts"
    regular = tmp_path / ".ssh/known_hosts"
    regular.parent.mkdir()
    regular.write_text("do not touch")
    first = vm.build_ssh_command(config, IP, ["cmd"])
    path.write_text("guest-1 pinned key")
    path.chmod(0o644)
    second = vm.build_ssh_command(config, "192.0.2.18", ["cmd"])
    assert first[:-2] == second[:-2] and first[-2] != second[-2]
    assert "HostKeyAlias=guest-1" in second and f"UserKnownHostsFile={path}" in second
    assert "GlobalKnownHostsFile=/dev/null" in second
    assert path.read_text() == "guest-1 pinned key" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "HostKeyAlias=guest-2" in vm.build_ssh_command(replace(config, vm_name="guest-2"), IP, ["cmd"])
    path.unlink()
    path.symlink_to(regular)
    before = regular.stat()
    with pytest.raises(OSError):
        vm.build_ssh_command(config, IP, ["cmd"])
    assert regular.stat().st_ctime_ns == before.st_ctime_ns and regular.read_text() == "do not touch"


@pytest.mark.parametrize(("component", "mode"), [(".", 0o775), (".config", 0o777), (".config/gemini-subagent", 0o775)])
def test_known_hosts_rejects_writable_directories_before_creation(config, tmp_path, component, mode):
    directory = tmp_path / component
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(mode)
    try:
        with pytest.raises(PermissionError):
            vm.build_ssh_command(config, IP, ["cmd"])
        assert not (tmp_path / ".config/gemini-subagent/vm_known_hosts").exists()
    finally:
        directory.chmod(0o700)


def test_known_hosts_rejects_symlinked_ancestor(config, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / ".config").symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        vm.build_ssh_command(config, IP, ["cmd"])
    assert not (target / "gemini-subagent").exists()


def test_known_hosts_rejects_hardlink_before_chmod(config, tmp_path):
    path = tmp_path / ".config/gemini-subagent/vm_known_hosts"
    path.parent.mkdir(parents=True)
    original = tmp_path / "original"
    original.write_text("untouched")
    original.chmod(0o644)
    path.hardlink_to(original)
    with pytest.raises(OSError):
        vm.build_ssh_command(config, IP, ["cmd"])
    assert stat.S_IMODE(original.stat().st_mode) == 0o644
    assert original.read_text() == "untouched"


def test_known_hosts_rejects_relative_home(config, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", "relative")
    with pytest.raises(ValueError, match="VM known_hosts path"):
        vm.build_ssh_command(config, IP, ["cmd"])
    assert not (tmp_path / "relative").exists()


@pytest.mark.parametrize("args", [[], "string", [""], ["/x", "\0"], ["/x\r"], ["/x", 123]])
def test_reject_bad_commands(config, args):
    with pytest.raises(ValueError):
        vm.build_ssh_command(config, IP, args)


@pytest.mark.parametrize(
    "env",
    [
        {"PATH": "x"},
        {"SUBAGENT_ALLOW_NESTED": "1"},
        {"SUBAGENT_DEFAULT_MODEL": "x\ny"},
        {"SUBAGENT_ALLOW_DISPATCH": "\0"},
    ],
)
def test_reject_unsafe_forwarding(config, env):
    with pytest.raises(ValueError):
        vm.build_ssh_command(config, IP, ["/bin/true"], env_forward=env)


def wire(msg):
    return (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def call(req_id, name, **args):
    return wire({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": args}, "id": req_id})


def tool_result(req_id, payload):
    content = [{"type": "text", "text": json.dumps(payload)}]
    return wire({"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}})


def local_peer(script):
    def spawn(argv, **kwargs):
        assert argv[0] == "ssh"
        return subprocess.Popen([sys.executable, "-I", "-B", "-c", "import sys, json\n" + script], **kwargs)

    return spawn


def proxy(path, requests, spawn, env=None):
    out = io.BytesIO()
    code = vm.run_vm_mcp_proxy(
        path, env_map=env or {}, stdin=io.BytesIO(requests), stdout=out, resolve_ip=lambda cfg: IP, spawn_proc=spawn
    )
    return code, out.getvalue().splitlines(keepends=True)


def payload(line):
    result = json.loads(line)["result"]
    return json.loads(result["content"][0]["text"])


def test_proxy_round_trip_and_verbatim_non_tool_traffic(config_file, root, config):
    initialize = b' { "jsonrpc":"2.0", "id":0, "method":"initialize", "params":{} }\r\n'
    notify = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
    tools = b'{"jsonrpc":"2.0","id":1, "method": "tools/list"}\n'
    ping = b'{"jsonrpc":"2.0", "method":"ping","id":"p"}\n'
    expected = initialize + notify + tools + ping
    request = b" \n" + initialize + notify + b"\t\r\n" + tools + ping
    request += call(2, "dispatch_subagent", cwd=str(root / "子目录"), prompt="请检查")
    request += call("health", "get_subagent_health", cwd=str(root))
    schema = [{"name": f"tool_{i}", "description": "d" * 750} for i in range(6)]
    replies = b'{"jsonrpc":"2.0", "id":0,"result":{}}\n' + wire(
        {"jsonrpc": "2.0", "id": 1, "result": {"tools": schema}}
    )
    replies += b'{"jsonrpc":"2.0","id":"p","result":{}}\n'
    replies += b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    replies += b'{"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n'
    dispatch = {"cwd": GUEST + "/子目录", "mount_dir": GUEST, "result_path": GUEST + "/result.txt"}
    script = f"""
stream = sys.stdin.buffer
assert b''.join(stream.readline() for _ in range(4)) == {expected!r}
dispatch = json.loads(stream.readline())
health = json.loads(stream.readline())
assert dispatch["params"]["arguments"] == {{"cwd": {GUEST!r} + "/子目录", "prompt": "请检查"}}
assert health["params"]["arguments"] == {{"cwd": {GUEST!r}}}
sys.stdout.buffer.write({replies!r})
sys.stdout.buffer.write({tool_result("health", health_payload(GUEST))!r})
sys.stdout.buffer.write({tool_result(2, dispatch)!r})
"""
    spawn = Mock(side_effect=local_peer(script))
    env = {"SUBAGENT_DEFAULT_MODEL": "my model", "SUBAGENT_ALLOW_NESTED": "1", "SECRET": "hidden"}
    code, lines = proxy(config_file, request, spawn, env)
    assert code == 0 and len(lines) == 7
    assert b"".join(lines[:5]) == replies
    assert len(lines[1]) <= 5000
    assert payload(lines[5]) == health_payload(str(root))
    assert payload(lines[6]) == {
        "cwd": str(root / "子目录"),
        "mount_dir": str(root),
        "result_path": str(root / "result.txt"),
    }
    assert shlex.split(spawn.call_args.args[0][-1]) == ["env", "SUBAGENT_DEFAULT_MODEL=my model", config.guest_mcp_bin]


@pytest.mark.parametrize(
    "env,error",
    [
        ({}, "dir_outside_vm_mounts"),
        ({"SUBAGENT_ALLOW_DISPATCH": "0"}, "dispatch_disabled"),
        ({"GEMINI_BUS_IN_HOST_COMMAND": "1"}, "recursion_blocked"),
    ],
)
def test_proxy_rejected_dispatch_never_reaches_guest(config_file, root, env, error):
    # Echo any unexpected input, so even a single leaked request fails the test.
    spawn = local_peer("sys.stdout.buffer.write(sys.stdin.buffer.read())")
    code, lines = proxy(config_file, call(4, "dispatch_subagent", cwd=str(root.parent)), spawn, env)
    assert code == 0 and len(lines) == 1
    msg = json.loads(lines[0])
    assert msg["jsonrpc"] == "2.0" and msg["id"] == 4 and msg["result"]["isError"] is True
    assert payload(lines[0])["error"] == error
    if error == "recursion_blocked":
        assert payload(lines[0])["reason"] == "GEMINI_BUS_IN_HOST_COMMAND"


def test_proxy_crash_fails_only_outstanding_ids(config_file):
    requests = wire({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    requests += call(2, "get_subagent_status", task_id="x")
    requests += wire({"jsonrpc": "2.0", "id": "ping", "method": "ping"})
    requests += wire({"jsonrpc": "2.0", "method": "notifications/initialized"})
    reply = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    script = f"""
for _ in range(4): sys.stdin.buffer.readline()
sys.stdout.buffer.write({reply!r})
sys.exit(27)
"""
    code, lines = proxy(config_file, requests, local_peer(script))
    assert code != 0 and lines[0] == reply
    assert [(r["id"], r["error"]["code"]) for r in map(json.loads, lines[1:])] == [(2, -32000), ("ping", -32000)]


@pytest.mark.parametrize("scenario", ["idle", "during-dispatch", "handshake-error", "handshake-timeout"])
def test_proxy_reconnects_without_repeating_calls(config, config_file, root, scenario):
    mid_flight = scenario == "during-dispatch"
    bad_handshake = scenario.startswith("handshake-")
    if bad_handshake:
        save_config(replace(config, ssh_timeout_sec=1), config_file)
    initialize = wire({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "test"}})
    notify = wire({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    reply = wire({"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "test"}})
    handshake = f"""
import signal
signal.alarm(6)
stream = sys.stdin.buffer
assert stream.readline() == {initialize!r}
sys.stdout.buffer.write({reply!r})
sys.stdout.buffer.flush()
assert stream.readline() == {notify!r}
"""
    first = handshake + f"""
request = json.loads(stream.readline())
assert request["id"] == "one"
assert request["params"]["arguments"]["cwd"] == {GUEST!r}
if not {mid_flight!r}:
    sys.stdout.buffer.write({tool_result("one", {"ok": True})!r})
    sys.stdout.buffer.flush()
sys.stderr.write("old diagnostic " + "x" * 200000 + "\\nConnection reset by peer\\n")
sys.exit(255)
"""
    second = handshake + f"""
request = json.loads(stream.readline())
assert request["id"] == 0 and request["params"]["name"] == "get_subagent_health"
sys.stdout.buffer.write({tool_result(0, {"cwd": GUEST})!r})
sys.stdout.buffer.flush()
assert not stream.read()
"""
    if bad_handshake:
        second = f"""
stream = sys.stdin.buffer
assert stream.readline() == {initialize!r}
if {scenario == "handshake-error"!r}:
    print(json.dumps({{"jsonrpc": "2.0", "id": 0, "error": {{"code": -32602, "message": "rejected"}}}}), flush=True)
assert not stream.read(), "leaked client request before initialize succeeded"
"""
    children = []
    resolve = Mock(side_effect=[IP, "192.0.2.18"])

    def spawn(argv, **kwargs):
        assert kwargs["stderr"] == subprocess.PIPE
        assert argv[-2] == "dev.user@" + ("192.0.2.18" if children else IP)
        proc = local_peer(second if children else first)(argv, **kwargs)
        children.append(proc)
        return proc

    read_fd, write_fd = os.pipe()
    result_fd, output_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb") as source,
        os.fdopen(output_fd, "wb") as output,
        os.fdopen(result_fd, "rb", buffering=0) as reader,
        ThreadPoolExecutor(max_workers=1) as executor,
        os.fdopen(write_fd, "wb", buffering=0) as client,
    ):
        def response():
            assert select.select([reader], [], [], 5)[0], "proxy did not return a response"
            return json.loads(reader.readline())

        run = executor.submit(
            vm.run_vm_mcp_proxy, config_file, stdin=source, stdout=output,
            env_map={}, resolve_ip=resolve, spawn_proc=spawn, eof_wait_sec=5,
        )
        client.write(initialize)
        assert response() == json.loads(reply)
        client.write(notify + call("one", "dispatch_subagent", cwd=str(root), prompt="run once"))
        msg = response()
        assert msg["id"] == "one"
        if mid_flight:
            assert msg["error"]["code"] == -32000
            detail = msg["error"]["message"]
            assert "Connection reset by peer" in detail and "old diagnostic" not in detail and len(detail) < 650
        else:
            assert "result" in msg
        assert children[0].wait(timeout=5) == 255
        # Reuse the original initialize ID. The internal handshake must stay invisible.
        client.write(call(0, "get_subagent_health"))
        result = response()
        assert result["id"] == 0
        if bad_handshake:
            assert result["error"]["code"] == -32000
            reason = "deadline" if scenario == "handshake-timeout" else "reinitialization failed"
            assert reason in result["error"]["message"]
        else:
            assert json.loads(result["result"]["content"][0]["text"]) == {"cwd": str(root)}
        client.close()
        assert run.result(timeout=5) == int(bad_handshake)
        assert len(children) == resolve.call_count == 2
        assert children[1].returncode == 0
        assert not select.select([reader], [], [], 0)[0]


def test_proxy_retries_startup_before_sending(config_file):
    spawn = local_peer("""
request = json.loads(sys.stdin.buffer.readline())
print(json.dumps({"jsonrpc":"2.0", "id":request["id"], "result":{}}))
""")
    resolve = Mock(side_effect=[RuntimeError("VM booting"), IP])
    out = io.BytesIO()
    code = vm.run_vm_mcp_proxy(config_file, stdin=io.BytesIO(call(7, "get_subagent_health")), stdout=out,
                               resolve_ip=resolve, spawn_proc=spawn)
    assert code == 0 and json.loads(out.getvalue())["id"] == 7
    assert resolve.call_count == 2


def test_proxy_stdin_eof_waits_past_two_seconds_for_pending_response(config_file, monkeypatch):
    reply = tool_result(5, {"ok": True})
    gate_r, gate_w = os.pipe()
    orig_select = select.select
    released = False

    def waiting_select(rlist, wlist, xlist, timeout=None):
        nonlocal released
        # After host stdin reaches EOF, pump() waits on guest pipes with eof_wait_sec (> 2s).
        if not released and timeout is not None and timeout > 2.0:
            released = True
            os.close(gate_w)
        return orig_select(rlist, wlist, xlist, timeout)

    monkeypatch.setattr(vm.select, "select", waiting_select)
    script = f"""
import os, select
assert json.loads(sys.stdin.buffer.readline())["id"] == 5
os.read({gate_r}, 1)
assert not select.select([sys.stdin], [], [], 0.05)[0], "SSH stdin closed with a pending request"
sys.stdout.buffer.write({reply!r})
sys.stdout.buffer.flush()
assert not sys.stdin.buffer.read()
"""

    def spawn(argv, **kwargs):
        return local_peer(script)(argv, pass_fds=(gate_r,), **kwargs)

    try:
        code, lines = proxy(config_file, call(5, "read_subagent_result"), spawn)
    finally:
        os.close(gate_r)
        if not released:
            os.close(gate_w)
    assert released
    assert code == 0 and payload(lines[0]) == {"ok": True}


def test_proxy_eof_wait_is_bounded(config_file):
    output = io.BytesIO()
    code = vm.run_vm_mcp_proxy(
        config_file, stdin=io.BytesIO(call("slow", "read_subagent_result")), stdout=output,
        resolve_ip=lambda cfg: IP, spawn_proc=local_peer("sys.stdin.buffer.read()"), eof_wait_sec=0.2,
    )
    msg = json.loads(output.getvalue())
    assert code == 1 and msg["id"] == "slow" and msg["error"]["code"] == -32000
    assert "deadline" in msg["error"]["message"]


def test_proxy_reports_invalid_lines(config_file):
    code, lines = proxy(config_file, b"\n \nxxx\n[]\n", local_peer("print('guest log')"))
    assert code == 0 and [json.loads(line)["error"]["code"] for line in lines] == [-32700, -32600]


def test_proxy_fragmented_large_tool_response_and_guest_error(config_file, root):
    raw = wire({"jsonrpc": "2.0", "id": "err", "error": {"code": -32001, "message": GUEST}})
    script = f"""
for _ in range(2): sys.stdin.buffer.readline()
sys.stdout.buffer.write({raw!r})
text = json.dumps({{"cwd": {GUEST!r}, "body": "x" * 180000}})
print(json.dumps({{"jsonrpc": "2.0", "id": 1, "result": {{"content": [{{"type":"text", "text": text}}]}}}}))
"""
    code, lines = proxy(
        config_file, call(1, "read_subagent_result") + call("err", "get_subagent_status"), local_peer(script)
    )
    assert code == 0 and lines[0] == raw
    assert payload(lines[1]) == {"cwd": str(root), "body": "x" * 180000}


def doctor_result(guest, code=0, stderr=""):
    return subprocess.CompletedProcess([], code, json.dumps(guest), stderr)


def guest_report(config_file, guest):
    return vm.vm_doctor(config_file, resolve_ip=lambda cfg: IP, run_cli=Mock(return_value=doctor_result(guest)))


@pytest.mark.parametrize("read_only", [True, False])
def test_doctor_healthy_translates_paths_and_preserves_raw_mounts(config_file, config, root, read_only):
    guest = {"ok": True, "ready": True, **health_payload(GUEST)}
    cli = Mock(return_value=doctor_result(guest))
    report = vm.vm_doctor(
        env_map={vm.VM_CONFIG_ENV: str(config_file)}, read_only=read_only, resolve_ip=lambda cfg: IP, run_cli=cli
    )
    expected = ["doctor", "--role", "all"] + (["--read-only"] if read_only else []) + ["--json"]
    cli.assert_called_once_with(config, expected, vm_ip=IP)
    assert report["ready"] and report["ok"] and not report["issues"]
    assert report["config_path"] == str(config_file) and report["vm"]["ip"] == IP
    assert report["mounts"] == [asdict(config.mounts[0])]
    assert report["guest_effective_roots"] == [GUEST]
    assert report["guest_doctor"] == {"ok": True, "ready": True, **health_payload(str(root))}
    assert json.loads(json.dumps(report)) == report


@pytest.mark.parametrize(("alias", "expected"), [("dev.1-a", "dev.1-a"), (None, "user1"), ("bad; echo", "<alias>")])
def test_vm_doctor_requires_backup_warning_suppression(config_file, alias, expected):
    guest = {"ok": True, "ready": True, **health_payload(GUEST)}
    guest["gemini_app"].update(backup_warning_suppressed=False, active_user_alias=alias)
    report = guest_report(config_file, guest)
    assert report["ok"] and not report["ready"]
    assert report["issues"] == ["Guest Gemini.app VirtioFS backup warning is not suppressed"]
    assert report["hints"] == [
        f"In the VM, run: defaults write com.google.GeminiMacOS {expected}_backup_warning_suppressed_for_all -bool true"
    ]


@pytest.mark.parametrize("pool", [{"idle": 0}, {"idle": 2, "available": 0}])
def test_vm_doctor_plan_a_does_not_require_idle_slots(config_file, pool):
    guest = {"ok": True, "ready": True, "northbound": {"pool": pool}, **health_payload(GUEST)}
    report = guest_report(config_file, guest)
    assert report["ok"] and report["ready"] and not report["hints"]
    assert not report["vm_plist_exists"] and not report["vm_plist_drift"]


@pytest.mark.parametrize("kind", ["matching", "drift", "invalid", "symlink"])
def test_vm_doctor_plist_drift_readonly(config_file, config, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(vm, "resolve_tart_bin", lambda _: "/test/tart")
    path = tmp_path / "Library/LaunchAgents/com.local.gemini-subagent.vm.plist"
    if kind == "invalid":
        path = tmp_path / "custom.plist"
        monkeypatch.setenv("SUBAGENT_VM_PLIST_PATH", str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    data = vm.render_vm_launchagent(config)
    if kind == "drift":
        data["ProgramArguments"][-1] = "other-vm"
    path.write_bytes(b"invalid" if kind == "invalid" else plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
    if kind == "symlink":
        path.symlink_to(path.rename(tmp_path / "elsewhere"))
    before = path.lstat()
    report = guest_report(config_file, {"ok": True, "ready": True, **health_payload(GUEST)})
    assert report["vm_plist_exists"] is True
    assert report["vm_plist_drift"] == (kind != "matching")
    assert report["ok"] is True
    assert report["ready"] == (kind == "matching")
    if kind != "matching":
        assert "plist drift" in str(report["issues"]) and "install-vm-service" in str(report["hints"])
    assert path.lstat().st_ctime_ns == before.st_ctime_ns


def test_doctor_missing_or_unsafe_config_and_vm_offline(tmp_path, config_file):
    resolve = Mock(side_effect=RuntimeError("offline"))
    cli = Mock(side_effect=AssertionError("SSH must not run"))
    report = vm.vm_doctor(tmp_path / "missing", resolve_ip=resolve, run_cli=cli)
    assert not report["ok"] and not report["ready"] and report["guest_doctor"] is None
    assert report["issues"] and report["hints"]
    config_file.chmod(0o644)
    report = vm.vm_doctor(config_file, resolve_ip=resolve, run_cli=cli)
    assert not report["ready"] and "0600" in str(report["issues"])
    resolve.assert_not_called()
    config_file.chmod(0o600)
    report = vm.vm_doctor(config_file, resolve_ip=resolve, run_cli=cli)
    assert not report["ok"] and not report["ready"] and "offline" in str(report["issues"])
    cli.assert_not_called()


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess([], 255, "", "permission denied"),
        subprocess.CompletedProcess([], 0, "oops", ""),
        subprocess.TimeoutExpired("ssh", 5),
        doctor_result(["wrong"]),
        doctor_result({"ready": True}, 1, "failed"),
        doctor_result({"ok": True, "ready": True}, 1, "failed"),
    ],
)
def test_doctor_ssh_and_invalid_guest_output(config_file, result):
    cli = Mock(side_effect=[result])
    report = vm.vm_doctor(config_file, resolve_ip=lambda cfg: IP, run_cli=cli)
    assert not report["ready"] and not report["ok"]
    assert "SSH" in str(report["issues"])
    assert json.loads(json.dumps(report)) == report


@pytest.mark.parametrize("problem", ["not ready", "connected_folders", "effective_dispatch_roots", "host mount"])
def test_doctor_checks_every_root(config_file, config, tmp_path, problem):
    other = tmp_path / "other"
    if problem != "host mount":
        other.mkdir()
    extra = vm.VMMount("second", str(other), "/Volumes/second")
    save_config(replace(config, mounts=(*config.mounts, extra)), config_file)
    guest = {"ready": problem != "not ready", "ok": True, **health_payload(GUEST)}
    for section, key in [("allowlist_intersection", "effective_dispatch_roots"), ("gemini_app", "connected_folders")]:
        guest[section][key].append(extra.guest_path + ("/subdir" if problem == key else ""))
    report = guest_report(config_file, guest)
    assert report["ok"] is True
    assert not report["ready"] and problem in str(report["issues"])
    assert report["guest_doctor"]["ready"] == guest["ready"]


def test_launchagent_plist(config, root, tmp_path, monkeypatch):
    other = vm.VMMount("docs", str(tmp_path / "my docs"), "/Volumes/docs")
    config = replace(config, mounts=(*config.mounts, other))
    logs = tmp_path / "logs"
    monkeypatch.setattr(vm, "resolve_tart_bin", lambda _: "/test/tart")
    data = vm.render_vm_launchagent(config, log_dir=logs)
    assert plistlib.loads(plistlib.dumps(data)) == data
    assert data["Label"] == "com.local.gemini-subagent.vm"
    assert data["LimitLoadToSessionType"] == "Aqua" and data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["Umask"] == 63
    assert data["ProgramArguments"] == [
        "/usr/bin/caffeinate",
        "-i",
        "/test/tart",
        "run",
        "--no-graphics",
        "--no-audio",
        "--no-clipboard",
        f"--dir=src:{root}",
        f"--dir=docs:{other.host_path}",
        config.vm_name,
    ]
    assert Path(data["StandardOutPath"]).parent == Path(data["StandardErrorPath"]).parent == logs
    assert data["StandardOutPath"] != data["StandardErrorPath"] and not logs.exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"caffeinate_bin": "relative"},
        {"tart_bin": "relative"},
        {"log_dir": Path("relative")},
        {"tart_bin": "/bin/a\n"},
        {"log_dir": Path("/bad\tlogs")},
    ],
)
def test_launchagent_invalid_paths(config, bad):
    with pytest.raises(ValueError):
        vm.render_vm_launchagent(config, **{"tart_bin": "/test/tart", **bad})


@pytest.mark.parametrize("field,bad", [("host_path", "/dir:ro"), ("name", "tag:extra"), ("host_path", "/dir\n")])
def test_launchagent_rechecks_mount_syntax(config, field, bad):
    # Bypass the dataclass constructor to exercise the renderer boundary itself.
    object.__setattr__(config.mounts[0], field, bad)
    with pytest.raises(ValueError):
        vm.render_vm_launchagent(config, tart_bin="/test/tart")


def test_uncreated_root_with_symlinked_parent(tmp_path, root, config):
    alias = tmp_path / "link"
    alias.symlink_to(root)
    future = vm.VMMount("new", str(alias / "future"), "/new")
    table = vm.MountTable([future])
    assert table.host_to_guest(str(alias / "future" / "file"), require_exists=False) == "/new/file"
    with pytest.raises(ValueError, match="Overlapping"):
        vm.MountTable([config.mounts[0], future])


def test_proxy_drains_guest_while_sending_a_large_request(config_file):
    # Both messages exceed a pipe buffer. Neither peer can finish a blocking
    # write before the bridge starts reading in the other direction.
    requests = call(1, "read_subagent_result") + call(2, "read_subagent_result", data="a" * 500000)
    script = """
import signal
signal.alarm(5)
assert json.loads(sys.stdin.buffer.readline())["id"] == 1
print(json.dumps({"jsonrpc":"2.0", "id":1, "result":{"body": "b" * 500000}}), flush=True)
assert len(json.loads(sys.stdin.buffer.readline())["params"]["arguments"]["data"]) == 500000
print(json.dumps({"jsonrpc":"2.0", "id":2, "result":{}}))
"""
    code, lines = proxy(config_file, requests, local_peer(script))
    assert code == 0 and [json.loads(line)["id"] for line in lines] == [1, 2]
    assert json.loads(lines[0])["result"]["body"] == "b" * 500000


@pytest.mark.parametrize("raw", ["[]", "{", '{"mounts": [null]}', '{"mounts":[],"mounts":[]}'])
def test_invalid_config_json(config_file, raw):
    config_file.write_text(raw)
    with pytest.raises(ValueError, match="Duplicate field" if raw.count("mounts") > 1 else None):
        vm.load_vm_config(config_file)


def test_proxy_unterminated_single_message_and_shutdown(config_file, root):
    proc = Mock(stdin=io.BytesIO(), stderr=io.BytesIO(), stdout=io.BytesIO(tool_result(1, {"cwd": GUEST}).rstrip()))
    proc.wait.side_effect = [subprocess.TimeoutExpired("ssh", 1), subprocess.TimeoutExpired("ssh", 1), -9]
    request = call(1, "get_subagent_health").rstrip()
    code, lines = proxy(config_file, request, Mock(return_value=proc))
    assert code == 0 and payload(lines[0]) == {"cwd": str(root)}
    assert proc.stdin.closed and proc.stdout.closed
    proc.terminate.assert_called_once_with()
    proc.kill.assert_called_once_with()


def test_doctor_checks_guest_identity_before_translating(config_file, root, monkeypatch):
    monkeypatch.setattr(vm.sys, "platform", "darwin")
    guest = {"ready": True, "ok": True, **health_payload(GUEST.upper())}
    report = guest_report(config_file, guest)
    assert report["ready"]
    # A string which already equals a host path is not an advertised guest mount.
    guest["gemini_app"]["connected_folders"] = [str(root)]
    report = guest_report(config_file, guest)
    assert not report["ready"] and "connected_folders" in str(report["issues"])


def test_proxy_drains_buffered_guest_responses_on_broken_stdin_pipe(config_file, root):
    # Real-pipe peer: replies to request 1 then exits while a large request 2 is queued.
    requests = wire({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + call(2, "read_subagent_result", data="x" * 300000)
    script = """
req1 = json.loads(sys.stdin.buffer.readline())
sys.stdout.buffer.write(json.dumps({"jsonrpc": "2.0", "id": req1["id"], "result": {"pong": True}}).encode() + b"\\n")
sys.stdout.buffer.flush()
sys.exit(1)
"""
    code, lines = proxy(config_file, requests, local_peer(script))
    assert code == 1
    parsed = [json.loads(line) for line in lines]
    assert parsed[0] == {"jsonrpc": "2.0", "id": 1, "result": {"pong": True}}
    assert parsed[1]["id"] == 2 and parsed[1]["error"]["code"] == -32000

    # In-memory stream: BrokenPipeError on proc.stdin still drains buffered proc.stdout.
    broken_stdin = Mock(write=Mock(side_effect=BrokenPipeError("broken")), close=Mock())
    proc = Mock(stdin=broken_stdin, stderr=io.BytesIO(), stdout=io.BytesIO(tool_result(1, {"cwd": GUEST})))
    proc.wait.return_value = 1
    code, lines = proxy(config_file, call(1, "get_subagent_health"), Mock(return_value=proc))
    assert code == 1 and len(lines) == 1
    assert payload(lines[0]) == {"cwd": str(root)}


def test_private_file_rejects_hardlink_and_insecure_parents(config_file, tmp_path):
    hardlink = config_file.parent / "hardlink.json"
    os.link(config_file, hardlink)
    try:
        with pytest.raises(PermissionError):
            vm.load_vm_config(hardlink, validate_ssh_key=False)
    finally:
        hardlink.unlink()

    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(config_file.parent, target_is_directory=True)
    with pytest.raises(PermissionError):
        vm.load_vm_config(sym_parent / config_file.name, validate_ssh_key=False)

    writable_dir = tmp_path / "writable_parent"
    writable_dir.mkdir(mode=0o700)
    cfg = writable_dir / "vm.json"
    cfg.write_bytes(config_file.read_bytes())
    cfg.chmod(0o600)
    writable_dir.chmod(0o770)
    try:
        with pytest.raises(PermissionError):
            vm.load_vm_config(cfg, validate_ssh_key=False)
    finally:
        writable_dir.chmod(0o700)


def test_proxy_id_validation_nonfinite_json_and_duplicate_inflight_ids(config_file, root):
    requests = (
        b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":Infinity,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":1.0,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":null,"method":"ping"}\n'
        + wire({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + call(1, "get_subagent_health", cwd=str(root))
        + wire({"jsonrpc": "2.0", "id": "1", "method": "ping"})
        + wire({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    )
    guest_err = wire({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "guest err"}})
    guest_tool = tool_result(1, {"cwd": GUEST})
    guest_ping = wire({"jsonrpc": "2.0", "id": "1", "result": {}})
    script = f"""
lines = [json.loads(sys.stdin.buffer.readline()) for _ in range(3)]
assert [m.get("id") for m in lines] == [None, 1, "1"]
sys.stdout.buffer.write({guest_err!r})
sys.stdout.buffer.write({guest_tool!r})
sys.stdout.buffer.write({guest_ping!r})
"""
    code, lines = proxy(config_file, requests, local_peer(script))
    assert code == 0
    parsed = [json.loads(line) for line in lines]
    # First 5 are parse/invalid errors; duplicate id=1 error is emitted before guest replies.
    assert [(m["id"], m["error"]["code"]) for m in parsed[:5]] == [
        (None, -32700),
        (None, -32700),
        (None, -32600),
        (None, -32600),
        (None, -32600),
    ]
    dup_errors = [m for m in parsed if m.get("error", {}).get("message") == "Duplicate request id"]
    assert len(dup_errors) == 1 and dup_errors[0]["id"] == 1 and dup_errors[0]["error"]["code"] == -32600
    null_errors = [m for m in parsed if m.get("id") is None and m.get("error", {}).get("message") == "guest err"]
    assert len(null_errors) == 1
    tool_replies = [m for m in parsed if m.get("id") == 1 and "result" in m]
    assert len(tool_replies) == 1
    assert json.loads(tool_replies[0]["result"]["content"][0]["text"]) == {"cwd": str(root)}
    assert any(m == {"jsonrpc": "2.0", "id": "1", "result": {}} for m in parsed)


def test_doctor_requires_explicit_guest_ok_true(config_file):
    guest = {"ready": True, **health_payload(GUEST)}
    report = guest_report(config_file, guest)
    assert not report["ok"] and not report["ready"]
    assert "Guest doctor is not ready" in report["issues"]

    guest["ok"] = False
    report = guest_report(config_file, guest)
    assert not report["ok"] and not report["ready"]


def test_doctor_accepts_non_broad_guest_ancestor_and_rejects_broad_mounts(config_file):
    guest = {"ok": True, "ready": True, **health_payload(GUEST)}
    guest["gemini_app"]["connected_folders"] = ["/Volumes/My Shared Files"]
    guest["allowlist_intersection"]["effective_dispatch_roots"] = ["/Volumes/My Shared Files"]
    report = guest_report(config_file, guest)
    assert report["ok"] and report["ready"] and not report["issues"]

    for broad in ("/", "/Volumes", "/Users", "/tmp", "/private/tmp"):
        guest["gemini_app"]["connected_folders"] = [broad]
        report = guest_report(config_file, guest)
        assert not report["ready"] and "connected_folders" in str(report["issues"])


def test_darwin_rejects_overlapping_uncreated_host_roots_by_case_and_nfd(tmp_path, monkeypatch):
    monkeypatch.setattr(vm.sys, "platform", "darwin")
    a = vm.VMMount("a", str(tmp_path / "Café" / "work"), "/Volumes/a")
    b = vm.VMMount("b", str(tmp_path / "CAFE\u0301" / "work" / "sub"), "/Volumes/b")
    with pytest.raises(ValueError, match="Overlapping host_path"):
        vm.MountTable([a, b])
    c = vm.VMMount("c", str(tmp_path / "other"), "/Volumes/c")
    assert len(vm.MountTable([a, c]).mounts) == 2


def test_darwin_rejects_missing_mounts_under_firmlink_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(vm.sys, "platform", "darwin")
    root = tmp_path / "Users"
    alias = tmp_path / "System/Volumes/Data/Users"
    root.mkdir()
    alias.mkdir(parents=True)
    samefile = os.path.samefile

    def firmlink_samefile(a, b):
        return {Path(a), Path(b)} == {root, alias} or samefile(a, b)

    monkeypatch.setattr(os.path, "samefile", firmlink_samefile)
    a = vm.VMMount("a", str(root / "Project"), "/Volumes/a")
    b = vm.VMMount("b", str(alias / "project/sub"), "/Volumes/b")
    with pytest.raises(ValueError, match="Overlapping host_path"):
        vm.MountTable([a, b])


def test_build_ssh_command_rejects_equals_in_command_with_env_forward(config):
    with pytest.raises(ValueError):
        vm.build_ssh_command(config, IP, ["/usr/bin/a=b"], env_forward={"SUBAGENT_ALLOW_DISPATCH": "1"})
    argv = vm.build_ssh_command(config, IP, ["/usr/bin/a=b"])
    assert shlex.split(argv[-1]) == ["/usr/bin/a=b"]


@pytest.mark.parametrize(
    "requests, expected_id",
    [
        (b"\n" + call(0, "get_subagent_health"), 0),
        (
            b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            b'{"jsonrpc":"1.0","id":2,"method":"ping"}\n'
            b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n'
            b'{"jsonrpc":"2.0","id":1.5,"method":"ping"}\n'
            b'{"jsonrpc":"2.0","id":null,"method":"ping"}\n'
            b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n',
            1,
        ),
    ],
    ids=["blank-line-and-zero-id", "invalid-rpc-ids"],
)
def test_proxy_startup_failure_responds_only_to_valid_ids(config_file, capsys, requests, expected_id):
    requests += wire({"jsonrpc": "2.0", "method": "notifications/initialized"})
    spawn = Mock(side_effect=OSError("spawn failure"))
    code, lines = proxy(config_file, requests, spawn)
    assert spawn.call_count == 2
    assert code == 1 and len(lines) == 1
    msg = json.loads(lines[0])
    assert msg["id"] == expected_id and msg["error"]["code"] == -32000
    captured = capsys.readouterr()
    assert "spawn failure" in captured.err and not captured.out

    broken_out = Mock(write=Mock(side_effect=BrokenPipeError("closed")), flush=Mock())
    code = vm.run_vm_mcp_proxy(
        config_file,
        env_map={},
        stdin=io.BytesIO(requests),
        stdout=broken_out,
        resolve_ip=lambda cfg: IP,
        spawn_proc=Mock(side_effect=OSError("spawn failure")),
    )
    assert code == 1


def test_tart_bin_rejects_unsafe_names_and_paths(config):
    for bad in ("./tart", "bin/tart", "/usr/local/../bin/tart", "-tart", "bad name"):
        with pytest.raises(ValueError):
            replace(config, tart_bin=bad)
        with pytest.raises(ValueError):
            vm.resolve_tart_bin(bad)


def test_launchagent_sets_path_and_normalizes_log_directory(config, tmp_path):
    logs = Path(str(tmp_path) + "//logs/.")
    data = vm.render_vm_launchagent(config, tart_bin="/opt/homebrew/bin/tart", log_dir=logs)
    assert data["EnvironmentVariables"] == {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
    assert data["StandardOutPath"] == str(tmp_path / "logs" / "vm.launchd.stdout.log")


def test_launchagent_revalidates_vm_name(config):
    bad_cfg = replace(config)
    object.__setattr__(bad_cfg, "vm_name", "-bad")
    with pytest.raises(ValueError):
        vm.render_vm_launchagent(bad_cfg, tart_bin="/opt/homebrew/bin/tart")


def test_private_file_rejects_symlinked_ancestors_and_dotdot_traversal(config_file, config, tmp_path):
    raw_cfg = config_file.read_bytes()

    # 1. <0777>/link/sub/vm.json where link -> <0700> trusted dir.
    trusted = tmp_path / "trusted"
    trusted.mkdir(mode=0o700)
    sub = trusted / "sub"
    sub.mkdir(mode=0o700)
    nested_cfg = sub / "vm.json"
    nested_cfg.write_bytes(raw_cfg)
    nested_cfg.chmod(0o600)

    untrusted = tmp_path / "untrusted"
    untrusted.mkdir(mode=0o700)
    (untrusted / "link").symlink_to(trusted, target_is_directory=True)
    untrusted.chmod(0o777)
    try:
        with pytest.raises(PermissionError):
            vm.load_vm_config(untrusted / "link" / "sub" / "vm.json", validate_ssh_key=False)
    finally:
        untrusted.chmod(0o700)

    # Even when the outer ancestor is 0700, an intermediate symlink must be refused.
    trusted_outer = tmp_path / "trusted_outer"
    trusted_outer.mkdir(mode=0o700)
    (trusted_outer / "link").symlink_to(trusted, target_is_directory=True)
    with pytest.raises(PermissionError):
        vm.load_vm_config(trusted_outer / "link" / "sub" / "vm.json", validate_ssh_key=False)

    # 2. <0700>/link2/../vm.json where link2 -> <0777>/deep and <0777>/vm.json exists.
    deep = untrusted / "deep"
    deep.mkdir(mode=0o700)
    untrusted_cfg = untrusted / "vm.json"
    untrusted_cfg.write_bytes(raw_cfg)
    untrusted_cfg.chmod(0o600)
    (trusted / "link2").symlink_to(deep, target_is_directory=True)
    untrusted.chmod(0o777)
    try:
        with pytest.raises(PermissionError):
            vm.load_vm_config(trusted / "link2" / ".." / "vm.json", validate_ssh_key=False)
    finally:
        untrusted.chmod(0o700)

    # 3. config.ssh_key cannot sneak through an untrusted or symlinked ancestor.
    nested_key = sub / "id_ed25519"
    nested_key.write_bytes(b"secret")
    nested_key.chmod(0o600)
    for bad_key in (untrusted / "link" / "sub" / "id_ed25519", trusted_outer / "link" / "sub" / "id_ed25519"):
        if bad_key.is_relative_to(untrusted):
            untrusted.chmod(0o777)
        try:
            data = json.loads(raw_cfg)
            data["ssh_key"] = str(bad_key)
            nested_cfg.write_text(json.dumps(data))
            with pytest.raises(PermissionError):
                vm.load_vm_config(nested_cfg, validate_ssh_key=True)
        finally:
            untrusted.chmod(0o700)

    # 4. macOS top-level system alias (/var -> private/var) remains accepted.
    if sys.platform == "darwin" and str(config_file).startswith("/private/var/"):
        aliased = Path("/var/" + str(config_file).removeprefix("/private/var/"))
        assert vm.load_vm_config(aliased) == config


@pytest.mark.parametrize(
    ("home_name", "quoted", "escaped_fragment"),
    [
        ("my home", True, "my home"),
        ("home%100", False, "home%%100"),
        ("O'Connor", True, "O'Connor"),
        ("O'C 50%", True, "O'C 50%%"),
        (r"one\slash", True, r"one\\slash"),
        (r"two\\slashes", True, r"two\\\\slashes"),
        ('double"quote', True, r'double\"quote'),
        ("home#tag", True, "home#tag"),
    ],
)
def test_build_ssh_command_quotes_known_hosts_special_chars(config, tmp_path, monkeypatch, home_name, quoted, escaped_fragment):
    custom_home = tmp_path / home_name
    custom_home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(custom_home))
    argv = vm.build_ssh_command(config, IP, ["/bin/true"])
    options = argv[7:-3:2]
    assert "GlobalKnownHostsFile=/dev/null" in options
    kh_opt = next(opt for opt in options if opt.startswith("UserKnownHostsFile="))
    value = kh_opt.removeprefix("UserKnownHostsFile=")
    raw_expected = str(custom_home / ".config/gemini-subagent/vm_known_hosts").replace("%", "%%")
    assert escaped_fragment in value
    expected = json.dumps(raw_expected, ensure_ascii=False) if quoted else raw_expected
    assert value == expected


def test_proxy_malformed_tools_call_returns_32602(config_file):
    # Echo any guest stdin so any forwarded malformed request fails the test.
    spawn = local_peer("sys.stdout.buffer.write(sys.stdin.buffer.read())")
    requests = (
        wire({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": None})
        + wire({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": ["bad"]})
        + wire({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "dispatch_subagent", "arguments": "bad"}})
        + wire({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "dispatch_subagent", "arguments": []}})
        + wire({"jsonrpc": "2.0", "method": "tools/call", "params": "notification"})
    )
    code, lines = proxy(config_file, requests, spawn)
    assert code == 0
    parsed = [json.loads(line) for line in lines]
    assert [(m["id"], m["error"]["code"], m["error"]["message"]) for m in parsed] == [
        (1, -32602, "Invalid tool parameters"),
        (2, -32602, "Invalid tool parameters"),
        (3, -32602, "Invalid tool parameters"),
        (4, -32602, "Invalid tool parameters"),
    ]


def test_proxy_broken_client_stdout_reaps_active_session(config_file):
    reply = wire({"jsonrpc": "2.0", "id": 1, "result": {}})
    proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(reply), stderr=None, returncode=0)
    proc.poll.return_value = None
    output = Mock(write=Mock(side_effect=BrokenPipeError("client closed")))
    code = vm.run_vm_mcp_proxy(
        config_file,
        env_map={},
        stdin=io.BytesIO(wire({"jsonrpc": "2.0", "id": 1, "method": "ping"})),
        stdout=output,
        resolve_ip=lambda cfg: IP,
        spawn_proc=Mock(return_value=proc),
    )
    assert code == 1
    output.write.assert_called_once_with(reply)
    assert proc.stdin.closed and proc.stdout.closed
    proc.wait.assert_called_once()


@pytest.mark.parametrize("first_after_exit", ["notification", "response", "request"])
def test_proxy_idle_poll_exit_drops_stale_messages(config_file, first_after_exit):
    first = wire({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    next_request = wire({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    notification = wire({"jsonrpc": "2.0", "method": "notifications/cancelled"})
    response = wire({"jsonrpc": "2.0", "id": "server", "result": {}})
    stale = {"notification": notification + response, "response": response + notification, "request": b""}
    replies = [wire({"jsonrpc": "2.0", "id": i, "result": {}}) for i in (1, 2)]
    old, new = [
        Mock(stdin=Mock(wraps=io.BytesIO()), stdout=io.BytesIO(reply), stderr=None, returncode=0)
        for reply in replies
    ]
    old.poll.side_effect = [None, 0]
    new.poll.return_value = None
    spawn = Mock(side_effect=[old, new])

    def host_chunks():
        yield first
        if stale[first_after_exit]:
            yield stale[first_after_exit]
        assert spawn.call_count == 1  # Only a new request may reconnect.
        yield next_request
        yield b""

    source = io.BytesIO()
    source.read1 = Mock(side_effect=host_chunks())
    output = io.BytesIO()
    code = vm.run_vm_mcp_proxy(
        config_file, env_map={}, stdin=source, stdout=output, resolve_ip=lambda cfg: IP, spawn_proc=spawn
    )
    assert code == 0 and output.getvalue() == b"".join(replies)
    assert spawn.call_count == 2
    old.stdin.write.assert_called_once_with(first)
    old.wait.assert_called_once()
    new.stdin.write.assert_called_once_with(next_request)


def test_proxy_ssh_reconnect_failure_returns_32000(config_file):
    first_script = f"""
req = json.loads(sys.stdin.buffer.readline())
assert req["id"] == 1
sys.stdout.buffer.write({tool_result(1, {"ok": True})!r})
sys.stdout.buffer.flush()
sys.exit(255)
"""
    children = []
    resolve = Mock(side_effect=[IP, RuntimeError("VM stopped"), RuntimeError("VM stopped")])

    def spawn(argv, **kwargs):
        proc = local_peer(first_script)(argv, **kwargs)
        children.append(proc)
        return proc

    read_fd, write_fd = os.pipe()
    result_fd, output_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb") as source,
        os.fdopen(output_fd, "wb") as output,
        os.fdopen(result_fd, "rb", buffering=0) as reader,
        ThreadPoolExecutor(max_workers=1) as executor,
        os.fdopen(write_fd, "wb", buffering=0) as client,
    ):
        def response():
            assert select.select([reader], [], [], 5)[0], "proxy did not return a response"
            return json.loads(reader.readline())

        run = executor.submit(
            vm.run_vm_mcp_proxy,
            config_file,
            stdin=source,
            stdout=output,
            env_map={},
            resolve_ip=resolve,
            spawn_proc=spawn,
            eof_wait_sec=5,
        )
        client.write(call(1, "get_subagent_health"))
        assert response()["id"] == 1
        assert children[0].wait(timeout=5) == 255
        client.write(call(2, "get_subagent_health"))
        err = response()
        assert err["id"] == 2 and err["error"]["code"] == -32000
        assert "VM SSH reconnect failed" in err["error"]["message"]
        assert "VM stopped" in err["error"]["message"]
        client.close()
        assert run.result(timeout=5) == 1
        assert len(children) == 1 and resolve.call_count == 3


def test_vm_doctor_derives_log_dir_from_env_map(config_file, config, tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "resolve_tart_bin", lambda _: "/test/tart")
    ambient_state = tmp_path / "ambient_state"
    env_state = tmp_path / "env_state"
    plist = tmp_path / "custom.vm.plist"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(ambient_state))
    expected_logs = env_state / "logs"
    plist.write_bytes(plistlib.dumps(vm.render_vm_launchagent(config, log_dir=expected_logs)))

    guest = {"ok": True, "ready": True, **health_payload(GUEST)}
    env = {
        vm.VM_CONFIG_ENV: str(config_file),
        "SUBAGENT_VM_PLIST_PATH": str(plist),
        "SUBAGENT_STATE_DIR": str(env_state),
    }
    report = vm.vm_doctor(env_map=env, resolve_ip=lambda cfg: IP, run_cli=Mock(return_value=doctor_result(guest)))
    assert report["ok"] is True and report["ready"] is True and report["vm_plist_drift"] is False

    # Changing SUBAGENT_STATE_DIR in env_map causes drift against the plist built for env_state.
    other_env = {**env, "SUBAGENT_STATE_DIR": str(tmp_path / "other_state")}
    drifted = vm.vm_doctor(env_map=other_env, resolve_ip=lambda cfg: IP, run_cli=Mock(return_value=doctor_result(guest)))
    assert drifted["ok"] is True and drifted["ready"] is False and drifted["vm_plist_drift"] is True
