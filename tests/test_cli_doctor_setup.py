"""Offline CLI integration tests. All state, launch agents and app probes are test-local."""

import hashlib
import io
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import APFS_PATHS, SHARED_PATHS, snapshot

from gemini_subagent import __version__, cli, mcp_common, vm_bridge
from gemini_subagent.host import __version__ as worker_version
from gemini_subagent.host import db as host
from gemini_subagent.subagent import ax_client, daemon as sub_daemon, db


def forbidden(*args, **kwargs):
    pytest.fail(f"Unexpected side effect {args!r} {kwargs!r}")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "bus"))
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(tmp_path / "helper"))
    monkeypatch.setattr(cli, "APP", tmp_path / "Gemini.app")
    monkeypatch.setattr(ax_client, "ensure_helper_binary", forbidden)

    def local_install_dir(env=None):
        configured = (os.environ if env is None else env).get("GEMINI_SUBAGENT_INSTALL_DIR", "").strip()
        return Path(configured).expanduser().absolute() if configured else tmp_path / ".local/share/gemini-subagent"

    monkeypatch.setattr(ax_client, "resolve_install_dir", local_install_dir)
    run = subprocess.run

    def local_only(argv, **kwargs):
        if (
            argv
            and Path(argv[0]).name in ("launchctl", "swiftc")
            or argv
            and argv[0] == str(tmp_path / "helper")
            and argv[1] != "check"
        ):
            forbidden(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", local_only)


def test_isolated_ignores_install_marker_above_source(tmp_path, monkeypatch):
    checkout = tmp_path / "installed"
    source = checkout / "src/gemini_subagent/subagent/ax_client.py"
    source.parent.mkdir(parents=True)
    source.touch()
    (checkout / ".gemini-subagent-install").touch()
    (checkout / "GeminiSubagent.app").mkdir()
    monkeypatch.setattr(ax_client, "__file__", str(source))
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: None)
    monkeypatch.setattr(cli, "_build_launcher", lambda *args, **kw: None)
    before = snapshot(checkout)
    assert cli.main(["install-service", "--no-load"]) == 0
    assert (tmp_path / ".local/share/gemini-subagent/.gemini-subagent-install").is_file()
    assert snapshot(checkout) == before


def doctor(capsys, *args, code=0):
    assert cli.main(["doctor", "--read-only", "--json", *args]) == code
    captured = capsys.readouterr()
    assert not captured.err
    report = json.loads(captured.out)
    assert captured.out == json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    return report


LAYERS = {
    "platform": "os arch macos_version python_version swiftc clang uv",
    "northbound": """state_dir state_dir_mode db_ok schema_ready db_error helper_bin
        helper_exists helper_executable helper_arch_ok helper_quarantined helper_stale bundle_path bundle_ok
        daemon_alive daemon_pid heartbeat_age_seconds version_compatible ax_latency_median_sec ax_slow_warning
        allow_fresh_conversation allow_unrestricted_roots
        plist_path plist_exists plist_drift mcp_tools mcp_tools_bytes pool""",
    "gemini_app": """installed version running ax_trusted active_user_alias backup_warning_suppressed screen_locked password_required
        display_asleep main_window_ready sidebar_ready ui_warning connected_folders ax_check_source ax_check_at ax_check_error""",
    "allowlist_intersection": "connected_folders gemini_bus_allowed_roots effective_dispatch_roots connected_only allowed_only",
    "southbound_host": """bus_dir db_ok schema_ready db_error worker_alive worker_pid worker_version worker_degraded
        pending_completions heartbeat_age_seconds allow_host_commands env_source env_degraded quarantined_workspaces
        tools mcp_tools mcp_tools_bytes""",
    "host_agents": """antigravity_mcp codex_mcp claude_mcp cursor_mcp shared_skill_installed
        gemini_recursive_skills_detected""",
    "security": """dispatch_enabled host_commands_enabled tool_approval_policy tool_approval_allowlist
        dual_allowlist_ok state_perms_ok anti_recursion_ok""",
}


def test_doctor_missing_no_writes_and_schema(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ax_client, "check_environment", forbidden)
    monkeypatch.setattr(tempfile, "TemporaryDirectory", forbidden)
    report = doctor(capsys, code=1)
    assert not list(tmp_path.iterdir())
    assert set(report) == {*LAYERS, "ok", "ready", "issues", "hints", "role", "read_only"}
    for key, fields in LAYERS.items():
        assert set(report[key]) == set(fields.split())
    assert report["role"] == "all" and report["read_only"] and not report["ok"] and not report["ready"]
    for layer, limit in (("northbound", 5000), ("southbound_host", 4500)):
        assert not report[layer]["db_ok"] and report[layer]["db_error"]
        assert len(report[layer]["mcp_tools"]) == 6
        assert 0 < report[layer]["mcp_tools_bytes"] <= limit
    assert "dispatch_subagent" in report["northbound"]["mcp_tools"]
    assert "run_host_command" in report["southbound_host"]["mcp_tools"]
    assert report["northbound"]["pool"] == {"idle": 0, "available": 0, "reserved": 0, "busy": 0, "unhealthy": 0}
    assert report["gemini_app"]["backup_warning_suppressed"] is None


@pytest.fixture
def healthy(tmp_path, monkeypatch):
    db.init_db()
    host.init_db()
    folder = tmp_path / "project"
    child = folder / "nested"
    child.mkdir(parents=True)
    ax_check = dict(
        checked_at=db.utc_now_iso(),
        ok=True,
        code=0,
        gemini_installed=True,
        gemini_running=True,
        trusted=True,
        active_user_alias="fake",
        connected_folders=[str(folder)],
        screen_locked=False,
        password_required=False,
        display_asleep=False,
        error=None,
    )
    db.write_daemon_state(
        dict(
            heartbeat_at=db.utc_now_iso(),
            daemon_pid=100,
            daemon_version=__version__,
            ax_latency_median_sec=16,
            ax_slow_warning=True,
            allow_dispatch=True,
            tool_approval_policy="deny",
            tool_approval_allowlist=[],
            max_auto_approvals_per_run=20,
            ax_check=ax_check,
        )
    )
    host.write_host_state(
        dict(
            heartbeat_at=host.utc_now_iso(),
            worker_version=worker_version,
            worker_pid=101,
            allowed_roots=[str(child)],
            allow_host_commands=True,
            path="/usr/bin:/bin",
        )
    )
    binary = tmp_path / "helper"
    # Fail with exit 10 if doctor ever executes `ax_helper check` inside Terminal/IDE.
    binary.write_text('#!/bin/sh\necho \'{"ok":false,"code":10,"trusted":false,"error":"terminal_untrusted"}\'\nexit 10\n')
    binary.chmod(0o700)
    monkeypatch.setattr(
        ax_client,
        "check_helper_binary_readonly",
        lambda *a, **kw: dict(
            helper_bin=str(kw.get("helper_bin") or binary),
            exists=True,
            executable=True,
            arch_ok=True,
            stale=False,
            quarantined=False,
        ),
    )
    return child


def test_doctor_healthy_only_hints_no_writes(tmp_path, healthy, monkeypatch, capsys):
    before = snapshot(tmp_path)
    for module in (db, host):
        monkeypatch.setattr(module, "connect_db", forbidden)
        monkeypatch.setattr(module, "init_db", forbidden)
    report = doctor(capsys, "--strict")
    assert report["ready"] and report["ok"] and not report["issues"]
    assert report["northbound"]["state_dir_mode"] == "0o700"
    assert report["northbound"]["allow_fresh_conversation"] is True
    assert report["northbound"]["ax_slow_warning"]
    assert report["gemini_app"]["active_user_alias"] == "fake"
    assert report["allowlist_intersection"]["effective_dispatch_roots"] == [str(healthy)]
    assert report["security"]["dual_allowlist_ok"]
    assert len(report["hints"]) >= 4
    assert before == snapshot(tmp_path)


@pytest.mark.parametrize("code", [["bad"], "bad", False, 0.0, {}, ""])
def test_doctor_rejects_invalid_ax_code(healthy, capsys, code):
    state = db.read_daemon_state()
    state["ax_check"]["code"] = code
    db.write_daemon_state(state)
    report = doctor(capsys, "--strict", code=1)
    assert report["ok"] and not report["ready"]
    assert report["gemini_app"]["ax_check_error"] == "invalid_ax_check_code"


@pytest.mark.parametrize("code", [None, "0"])
def test_doctor_accepts_legacy_ax_code(healthy, capsys, code):
    state = db.read_daemon_state()
    state["ax_check"]["code"] = code
    db.write_daemon_state(state)
    assert doctor(capsys, "--strict")["gemini_app"]["ax_check_error"] is None


def test_doctor_reads_root_owned_app_version(healthy, monkeypatch, capsys):
    path = cli.APP / "Contents/Info.plist"
    cli._write(path, plistlib.dumps({"CFBundleShortVersionString": "1.2", "EnvironmentVariables": 42}))
    original = os.fstat
    target = path.stat()

    def root_owned(fd):
        info = original(fd)
        if os.path.samestat(info, target):
            return os.stat_result((*info[:4], 0, *info[5:]))
        return info

    monkeypatch.setattr(os, "fstat", root_owned)
    assert doctor(capsys)["gemini_app"]["version"] == "1.2"


def test_doctor_rejects_fresh_pre_boot_heartbeats(healthy, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_system_boot_epoch", lambda: time.time() + 30)
    report = doctor(capsys, "--strict", code=1)
    assert not report["northbound"]["daemon_alive"]
    assert not report["southbound_host"]["worker_alive"]
    assert report["gemini_app"]["ax_check_error"] == "daemon_offline"
    assert "Subagent daemon offline" in report["issues"]
    assert "Host worker offline" in report["issues"]


@pytest.mark.parametrize("key", ["heartbeat_at", "last_heartbeat_at", "last_heartbeat", "heartbeat"])
def test_boot_clock_tolerance(key):
    state = {key: "1970-01-01T00:01:00Z"}
    now = datetime.fromtimestamp(60, UTC)
    assert mcp_common.compute_service_liveness(state, check_boot=False, now_utc=now)[0]
    assert mcp_common.compute_service_liveness(state, boot_epoch=65, now_utc=now)[0]
    assert not mcp_common.compute_service_liveness(state, boot_epoch=65.1, now_utc=now)[0]
    assert not mcp_common.compute_service_liveness(state, boot_epoch=60, now_utc=datetime.fromtimestamp(151, UTC))[0]


def test_backup_warning_plist_override(tmp_path, monkeypatch):
    override = tmp_path / "override.plist"
    override.write_bytes(plistlib.dumps({"dev_backup_warning_suppressed_for_all": True}))
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", f" {override} ")
    assert cli._read_backup_warning_suppressed("dev") is True
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", " ")
    assert cli._read_backup_warning_suppressed("dev") is None


def test_backup_warning_plist_read_only(tmp_path, monkeypatch):
    path = tmp_path / "preferences.plist"
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", str(path))
    assert cli._read_backup_warning_suppressed("dev") is None
    path.write_bytes(b"invalid plist")
    assert cli._read_backup_warning_suppressed("dev") is None
    for value, expected in [(True, True), (1, True), (False, False), (0, False), ("true", False)]:
        path.write_bytes(plistlib.dumps({"dev_backup_warning_suppressed_for_all": value}, fmt=plistlib.FMT_BINARY))
        assert cli._read_backup_warning_suppressed("dev") is expected
    assert cli._read_backup_warning_suppressed("other") is False
    assert cli._read_backup_warning_suppressed("unsafe;") is None
    assert cli._read_backup_warning_suppressed(None) is None
    link = tmp_path / "link.plist"
    link.symlink_to(path)
    monkeypatch.setenv("GEMINI_SUBAGENT_PLIST", str(link))
    assert cli._read_backup_warning_suppressed("dev") is None


@pytest.mark.parametrize(
    ("folder", "suppressed", "warn"),
    [
        ("/Volumes/My Shared Files/work_lab", False, True),
        ("/Volumes/My Shared Files/work_lab", True, False),
        ("/Volumes/My Shared Files2/work_lab", False, False),
    ],
)
def test_doctor_virtiofs_backup_hint(tmp_path, healthy, capsys, folder, suppressed, warn):
    path = tmp_path / "Library/Preferences/com.google.GeminiMacOS.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(plistlib.dumps({"fake_backup_warning_suppressed_for_all": suppressed}))
    state = db.read_daemon_state()
    state["ax_check"]["connected_folders"].append(folder)
    db.write_daemon_state(state)
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict")
    assert report["gemini_app"]["backup_warning_suppressed"] is suppressed
    hint = (
        "VirtioFS backup warning is not suppressed for fake. Run: "
        "defaults write com.google.GeminiMacOS fake_backup_warning_suppressed_for_all -bool true"
    )
    assert (hint in report["hints"]) is warn
    assert hint not in doctor(capsys, "--role", "host")["hints"]
    assert snapshot(tmp_path) == before


@pytest.fixture
def daemon_plist(healthy, monkeypatch):
    monkeypatch.delenv("GEMINI_SUBAGENT_HELPER_BIN")
    config = cli._render_service("subagent", {})
    path = cli._plist_path("subagent")
    cli._write(path, plistlib.dumps(config))
    binary = Path(config["ProgramArguments"][0])
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o700)
    (binary.parents[1] / "Info.plist").write_bytes(cli._launcher_info_plist())
    return path


@pytest.mark.parametrize("arch_ok, error", [(True, "helper_stale"), (False, "helper_arch_mismatch")])
def test_doctor_requires_managed_helper_stamp(tmp_path, daemon_plist, monkeypatch, capsys, arch_ok, error):
    helper = Path(plistlib.loads(daemon_plist.read_bytes())["EnvironmentVariables"]["GEMINI_SUBAGENT_HELPER_BIN"])
    helper.touch(mode=0o700)
    assert not helper.with_suffix(".sha256").exists()

    def inspect(*, helper_bin):
        return dict(helper_bin=str(helper_bin), exists=True, executable=True, arch_ok=arch_ok, stale=True, quarantined=False)

    monkeypatch.setattr(ax_client, "check_helper_binary_readonly", inspect)
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", code=1)
    assert report["northbound"]["helper_bin"] == str(helper)
    assert report["gemini_app"]["ax_check_error"] == error
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(helper.parent / "Contents" / ".." / helper.name))
    assert doctor(capsys, "--strict", code=1)["gemini_app"]["ax_check_error"] == error
    # An explicitly supplied external executable without a build stamp remains usable.
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(tmp_path / "helper"))
    assert doctor(capsys, "--strict")["ready"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("problem", ["extra_key", "symlink", "dangling"])
def test_doctor_rejects_redirected_or_extended_plist(tmp_path, daemon_plist, problem, capsys):
    config = plistlib.loads(daemon_plist.read_bytes())
    if problem == "extra_key":
        daemon_plist.write_bytes(plistlib.dumps({**config, "Program": "/bin/sh"}))
    else:
        other = tmp_path / "other.plist"
        daemon_plist.rename(other)
        daemon_plist.symlink_to(other if problem == "symlink" else tmp_path / "missing")
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", code=1)
    assert report["northbound"]["plist_drift"]
    assert report["northbound"]["plist_exists"] == (problem == "extra_key")
    assert snapshot(tmp_path) == before


def test_doctor_plist_ignores_optional_shell_settings(daemon_plist, monkeypatch, capsys):
    monkeypatch.setenv("SUBAGENT_DEFAULT_MODEL", "shell-only")
    monkeypatch.setenv("SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN", "4")
    assert not doctor(capsys, "--strict")["northbound"]["plist_drift"]
    template = plistlib.loads((cli.PACKAGE / "subagent/daemon.plist.example").read_bytes())["EnvironmentVariables"]
    assert template["GEMINI_SUBAGENT_INSTALL_DIR"] == "__INSTALL_DIR__"
    assert template["GEMINI_SUBAGENT_HELPER_BIN"] == "__HELPER_BIN__"


@pytest.mark.parametrize("source", ["env", "plist", "heartbeat"])
def test_doctor_unrestricted_roots(daemon_plist, healthy, monkeypatch, capsys, source):
    host.write_host_state({**host.read_host_state(), "allowed_roots": []})
    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "1" if source == "env" else "0")
    if source == "plist":
        plist = cli._read_plist(daemon_plist)
        plist["EnvironmentVariables"]["SUBAGENT_ALLOW_UNRESTRICTED_ROOTS"] = "1"
        daemon_plist.write_bytes(plistlib.dumps(plist))
    if source == "heartbeat":
        db.write_daemon_state({**db.read_daemon_state(), "allow_unrestricted_roots": True})
    report = doctor(capsys, "--strict")
    assert report["ready"] and report["northbound"]["allow_unrestricted_roots"] is True
    assert report["allowlist_intersection"]["effective_dispatch_roots"] == [str(healthy.parent)]
    assert not report["allowlist_intersection"]["connected_only"]
    # A live denial overrides saved settings, even with an opt-in in the shell.
    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "1")
    db.write_daemon_state({**db.read_daemon_state(), "allow_unrestricted_roots": False})
    assert not doctor(capsys, "--strict", code=1)["security"]["dual_allowlist_ok"]
    # Even an explicit opt-in cannot bypass a non-empty host allowlist.
    db.write_daemon_state({**db.read_daemon_state(), "allow_unrestricted_roots": True})
    host.write_host_state({**host.read_host_state(), "allowed_roots": [str(healthy.parent.parent / "other")]})
    assert not doctor(capsys, "--strict", code=1)["security"]["dual_allowlist_ok"]


def test_offline_doctor_ignores_foreign_plist(daemon_plist, tmp_path, monkeypatch, capsys):
    config = plistlib.loads(daemon_plist.read_bytes())
    config["Label"] = "com.other.service"
    config["EnvironmentVariables"].update(
        SUBAGENT_ALLOW_DISPATCH="1", SUBAGENT_TOOL_APPROVAL_POLICY="readonly_gemini_bus",
        SUBAGENT_ALLOW_UNRESTRICTED_ROOTS="1", GEMINI_SUBAGENT_INSTALL_DIR=str(tmp_path / "foreign"),
        GEMINI_SUBAGENT_HELPER_BIN=str(tmp_path / "foreign-helper"),
    )
    daemon_plist.write_bytes(plistlib.dumps(config))
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "0")
    monkeypatch.setattr(db, "read_daemon_state", lambda: {})
    report = doctor(capsys)
    north = report["northbound"]
    assert north["plist_drift"] and not north["allow_unrestricted_roots"]
    assert Path(north["bundle_path"]).parent == cli._effective_install_dir()
    assert Path(north["helper_bin"]) == cli._effective_install_dir() / ax_client.HELPER_BINARY_NAME
    assert not report["security"]["dispatch_enabled"]
    assert report["security"]["tool_approval_policy"] == "deny"


def test_doctor_security_uses_live_daemon_or_plist(daemon_plist, capsys):
    config = plistlib.loads(daemon_plist.read_bytes())
    config["EnvironmentVariables"].update(
        SUBAGENT_ALLOW_DISPATCH="1", SUBAGENT_TOOL_APPROVAL_POLICY="allowlist",
        SUBAGENT_TOOL_APPROVAL_ALLOWLIST="list_tasks",
    )
    daemon_plist.write_bytes(plistlib.dumps(config))
    state = db.read_daemon_state()
    state["allow_dispatch"] = "true"
    db.write_daemon_state(state)
    live = doctor(capsys, "--strict", code=1)["security"]
    assert live["dispatch_enabled"] is False and live["tool_approval_policy"] == "deny"
    state.update(heartbeat_at="2020-01-01T00:00:00Z", allow_dispatch=False)
    db.write_daemon_state(state)
    offline = doctor(capsys, "--strict", code=1)["security"]
    assert offline["dispatch_enabled"] is True and offline["tool_approval_policy"] == "allowlist"
    assert offline["tool_approval_allowlist"] == ["list_tasks"]


@pytest.mark.parametrize("alive", [True, False])
@pytest.mark.parametrize("policy, expected", [
    ("invalid", []), ("deny", []),
    ("readonly_gemini_bus", ["get_host_info", "get_task_status", "list_tasks", "read_task_output"]),
    ("allowlist", ["get_host_info", "list_tasks"]),
])
def test_doctor_approval_ceiling(daemon_plist, capsys, monkeypatch, alive, policy, expected):
    from gemini_subagent.subagent import mcp_server

    names = [" gemini-bus:List Tasks ", "mcp__gemini_bus__get-host-info", "list_tasks", "wild*", "bad?"]
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "unrelated")
    state = db.read_daemon_state()
    state.pop("allow_dispatch")
    if alive:
        state.update(tool_approval_policy=policy, tool_approval_allowlist=[*names, None])
    else:
        state.update(heartbeat_at="2020-01-01T00:00:00Z", allow_dispatch=False, tool_approval_policy="allowlist")
        config = plistlib.loads(daemon_plist.read_bytes())
        config["EnvironmentVariables"].update(
            SUBAGENT_TOOL_APPROVAL_POLICY=policy, SUBAGENT_TOOL_APPROVAL_ALLOWLIST=",".join(names),
        )
        daemon_plist.write_bytes(plistlib.dumps(config))
    db.write_daemon_state(state)
    security = doctor(capsys, "--role", "subagent")["security"]
    assert security["dispatch_enabled"] is True
    assert security["tool_approval_policy"] == ("deny" if policy == "invalid" else policy)
    assert security["tool_approval_allowlist"] == expected
    if not alive:
        # Compare the prediction with MCP once the saved settings have actually taken effect.
        assert mcp_server._health("")["dispatch_allowed"] is False
        with monkeypatch.context() as launch_env:
            for key, value in config["EnvironmentVariables"].items():
                launch_env.setenv(key, value)
            sub_daemon.SubagentDaemon()._heartbeat()
    health = mcp_server._health("")
    assert security["dispatch_enabled"] == health["dispatch_allowed"]
    assert security["tool_approval_policy"] == health["approval_policy"]["policy"]
    assert security["tool_approval_allowlist"] == health["approval_policy"]["allowlist"]


@pytest.mark.parametrize("identity", [None, "-\r\n", "Local Cert\n"])
def test_doctor_untrusted_ad_hoc_hint(tmp_path, daemon_plist, capsys, identity):
    state = db.read_daemon_state()
    state["ax_check"].update(trusted=False, ok=False, code=10)
    db.write_daemon_state(state)
    if identity is not None:
        (cli._effective_install_dir() / "gemini-subagent-launcher.identity").write_bytes(identity.encode())
    before = snapshot(tmp_path)
    report = doctor(capsys, "--role", "subagent", "--strict", code=1)
    assert report["gemini_app"]["ax_trusted"] is False
    assert any(
        all(word in hint for word in ("ad-hoc", "code hash", "Accessibility", "GeminiSubagent.app", "--codesign-identity"))
        for hint in report["hints"]
    ) == (identity != "Local Cert\n")
    assert snapshot(tmp_path) == before


def test_doctor_zero_committed_frames_after_rollback(tmp_path, healthy, capsys):
    with closing(db.connect_db()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE spill (data BLOB)")
        conn.execute("INSERT INTO spill VALUES (zeroblob(262144))")
        conn.rollback()
        # Cache spill leaves physical frames, but the WAL index publishes no commit.
        wal = Path(str(db.get_db_path()) + "-wal")
        index = Path(str(db.get_db_path()) + "-shm").read_bytes()
        assert wal.stat().st_size > 32 and int.from_bytes(index[16:20], sys.byteorder) == 0
        before = snapshot(tmp_path)
        report = doctor(capsys, "--strict")
        assert report["northbound"]["db_ok"] and report["northbound"]["schema_ready"]
        assert snapshot(tmp_path) == before


def test_doctor_live_wal_sees_only_commits(tmp_path, healthy, capsys):
    with closing(db.connect_db()) as north, closing(host.connect_db()) as south:
        assert db.lease_pool_entry("committed", "sub_wal_1", str(healthy))
        db.release_pool_entry("committed", task_id="sub_wal_1")
        north.execute("BEGIN IMMEDIATE")
        north.execute("UPDATE conv_pool SET status='busy'")
        south.execute(
            "INSERT INTO workspace_quarantine VALUES (?,?,?,?,?)",
            (str(healthy), "test", 12, host.utc_now_iso(), "test"),
        )
        south.commit()
        before = snapshot(tmp_path)
        report = doctor(capsys, "--strict", code=1)
        assert report["northbound"]["pool"] == {"idle": 1, "available": 1, "reserved": 0, "busy": 0, "unhealthy": 0}
        assert report["southbound_host"]["quarantined_workspaces"][0]["workspace_key"] == str(healthy)
        assert not report["security"]["dual_allowlist_ok"]
        assert snapshot(tmp_path) == before


def test_doctor_counts_only_reusable_idle_slots(tmp_path, healthy, capsys):
    mount = str(healthy)
    assert db.lease_pool_entry("idle_one", "sub_1", mount)
    db.release_pool_entry("idle_one", task_id="sub_1")
    assert db.lease_pool_entry("busy", "sub_2", mount)
    assert db.lease_pool_entry("unhealthy", "sub_3", mount)
    db.mark_pool_entry_unhealthy("unhealthy", task_id="sub_3")
    assert db.lease_pool_entry("target", "sub_4", mount)
    db.release_pool_entry("target", task_id="sub_4")
    assert db.lease_pool_entry("active", "sub_5", mount)
    db.release_pool_entry("active", task_id="sub_5")
    db.enqueue_subagent_task("follow up", mount, target_conv_id="target")
    running, _ = db.enqueue_subagent_task("run", mount)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET status='running', conv_id='active' WHERE id=?", (running["id"],))
        conn.commit()
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict")
    assert report["northbound"]["pool"] == {"idle": 3, "available": 1, "reserved": 0, "busy": 1, "unhealthy": 1}
    assert not any("pool" in h.lower() for h in report["hints"])
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("problem", ["recursive", "offline", "roots", "permission", "quarantine", "drift"])
def test_strict_issues_vs_db_health(tmp_path, healthy, problem, capsys, monkeypatch):
    if problem == "recursive":
        skill = tmp_path / ".gemini/config/skills/other/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("dispatch_subagent")
    elif problem == "offline":
        db.write_daemon_state({"heartbeat_at": "2020-01-01", "daemon_version": __version__})
    elif problem == "roots":
        host.write_host_state({**host.read_host_state(), "allowed_roots": [str(tmp_path / "other")]})
    elif problem == "permission":
        db.get_state_dir().chmod(0o755)
    elif problem == "drift":
        path = tmp_path / "old.plist"
        path.write_bytes(plistlib.dumps({"Label": "old"}))
        monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(path))
    else:
        info = ax_client.check_helper_binary_readonly()
        monkeypatch.setattr(
            ax_client, "check_helper_binary_readonly", lambda *a, **kw: dict(info, quarantined=True)
        )
        monkeypatch.setattr(ax_client, "check_environment", forbidden)
    before = snapshot(tmp_path)
    strict = doctor(capsys, "--strict", code=1)
    assert strict["ok"] and strict["issues"] and not strict["ready"]
    assert not doctor(capsys)["ready"]
    assert doctor(capsys, "--role", "host", "--strict")["ready"]
    assert snapshot(tmp_path) == before


def test_doctor_does_not_migrate_old_schema(tmp_path, capsys):
    db.get_state_dir().mkdir(mode=0o700)
    with closing(sqlite3.connect(db.get_db_path())) as conn:
        conn.execute("CREATE TABLE conv_pool (conv_id TEXT, status TEXT)")
        conn.execute("INSERT INTO conv_pool VALUES ('old', 'idle')")
        conn.commit()
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", "--role", "subagent", code=1)
    assert not report["northbound"]["schema_ready"]
    assert report["northbound"]["db_ok"]
    assert report["northbound"]["pool"] == {"idle": 1, "available": 1, "reserved": 0, "busy": 0, "unhealthy": 0}
    assert snapshot(tmp_path) == before


def test_doctor_normal_only_initializes_selected_role(capsys):
    assert cli.main(["doctor", "--role", "host", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["southbound_host"]["schema_ready"]
    assert not db.get_state_dir().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS codesign")
def test_install_real_launcher_idempotent(tmp_path, monkeypatch):
    target = tmp_path / "LaunchAgents/custom.plist"
    monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(target))
    other = tmp_path / "Library/LaunchAgents/com.local.other.worker.plist"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"old worker")
    before = other.stat()
    builds = []
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: builds.append(kw))
    command = ["install-service", "--role", "subagent", "--no-load"]
    assert cli.main(command) == 0
    install_dir = tmp_path / ".local/share/gemini-subagent"
    bundle = install_dir / "GeminiSubagent.app"
    assert (install_dir / ".gemini-subagent-install").is_file()
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    label = "com.local.gemini-subagent.daemon"
    assert info["CFBundleIdentifier"] == label and info["LSUIElement"] is True
    binary = bundle / "Contents/MacOS/gemini-subagent-launcher"
    assert os.access(binary, os.X_OK)
    subprocess.run(["codesign", "--verify", "--strict", str(bundle)], check=True)
    details = subprocess.run(["codesign", "-dv", str(bundle)], text=True, capture_output=True, check=True)
    assert "runtime" in details.stderr
    installed = snapshot(bundle)
    plist = plistlib.loads(target.read_bytes())
    assert plist["Label"] == label and plist["AssociatedBundleIdentifiers"] == [label]
    assert plist["LimitLoadToSessionType"] == "Aqua" and plist["ProgramArguments"] == [str(binary)]
    assert plist["Umask"] == 63
    assert "GEMINI_SUBAGENT_DAEMON_BIN" not in plist["EnvironmentVariables"]
    assert plist["EnvironmentVariables"]["GEMINI_SUBAGENT_INSTALL_DIR"] == str(install_dir)
    assert plist["EnvironmentVariables"]["GEMINI_SUBAGENT_HELPER_BIN"] == str(tmp_path / "helper")
    overrides = dict(
        SUBAGENT_STATE_DIR=str(tmp_path / "changed & state"),
        GEMINI_BUS_DIR=str(tmp_path / "new bus"),
        SUBAGENT_DEFAULT_MODEL="pro",
        SUBAGENT_TOOL_APPROVAL_POLICY="allowlist",
        SUBAGENT_TOOL_APPROVAL_ALLOWLIST="list_tasks",
        SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN="2",
    )
    plist["EnvironmentVariables"].update(overrides)
    target.write_bytes(plistlib.dumps(plist))
    monkeypatch.setattr(subprocess, "run", forbidden)
    assert cli.main(command) == 0
    assert snapshot(bundle) == installed and len(builds) == 2
    rendered = plistlib.loads(target.read_bytes())
    assert overrides.items() <= rendered["EnvironmentVariables"].items()
    assert "GEMINI_SUBAGENT_DAEMON_BIN" not in rendered["EnvironmentVariables"]
    assert rendered["StandardErrorPath"].startswith(overrides["SUBAGENT_STATE_DIR"])
    assert other.read_bytes() == b"old worker" and other.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS codesign")
def test_built_launcher_enforces_pinned_daemon_and_helper(tmp_path):
    install_dir = tmp_path / "pinned dir"
    fake_daemon = tmp_path / "fake-daemon"
    fake_helper = install_dir / "gemini-ax-helper"
    fake_daemon.write_text(
        '#!/bin/sh\nprintf "args=%s|helper=%s|daemon_env=%s\\n" "$*" "$GEMINI_SUBAGENT_HELPER_BIN" "$GEMINI_SUBAGENT_DAEMON_BIN"\n'
    )
    fake_daemon.chmod(0o755)
    cli._build_launcher("-", install_dir=install_dir, daemon_bin=fake_daemon, helper_bin=fake_helper)
    launcher = install_dir / "GeminiSubagent.app/Contents/MacOS/gemini-subagent-launcher"
    env = {
        **os.environ,
        "GEMINI_SUBAGENT_DAEMON_BIN": "/bin/sh",
        "GEMINI_SUBAGENT_HELPER_BIN": "/tmp/attacker-helper",
    }
    res = subprocess.run([str(launcher), "/bin/echo", "pwned"], env=env, capture_output=True, text=True, check=True)
    assert res.stdout.strip() == f"args=subagent-daemon|helper={fake_helper}|daemon_env="


def test_host_install_preserves_worker_env_and_foreign_plist(tmp_path, monkeypatch, capsys):
    target = tmp_path / "agent.plist"
    foreign = tmp_path / "com.local.other.worker.plist"
    foreign.write_bytes(plistlib.dumps({"Label": "com.local.other.worker"}))
    foreign_bytes = foreign.read_bytes()
    monkeypatch.setenv("GEMINI_BUS_PLIST_PATH", str(target))
    monkeypatch.setenv("GEMINI_BUS_ALLOWED_ROOTS", str(tmp_path))
    command = ["install-service", "--role", "host", "--no-load"]
    assert cli.main(command) == 0
    assert "Gemini Desktop Local MCP Description" in capsys.readouterr().out
    plist = plistlib.loads(target.read_bytes())
    assert plist["Label"] == "com.local.gemini-subagent.worker"
    assert plist["Umask"] == 63
    assert plist["ExitTimeOut"] == 150
    assert plist["ProgramArguments"][0].endswith("/gemini-subagent-worker")
    assert plist["EnvironmentVariables"]["GEMINI_BUS_ALLOWED_ROOTS"] == str(tmp_path)
    plist["EnvironmentVariables"].update(GEMINI_BUS_TASK_TIMEOUT="216", GEMINI_BUS_ALLOWED_ROOTS="/custom")
    target.write_bytes(plistlib.dumps(plist))
    assert cli.main(command) == 0
    assert plistlib.loads(target.read_bytes()) == plist
    monkeypatch.setenv("GEMINI_BUS_PLIST_PATH", str(foreign))
    assert cli.main(command) == 1
    assert foreign.read_bytes() == foreign_bytes


def test_install_service_explicit_overrides_and_env(monkeypatch):
    monkeypatch.setattr(cli, "_build_launcher", lambda *a, **kw: None)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: None)
    monkeypatch.setenv("SUBAGENT_MAX_CONCURRENT_TASKS", "3")
    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "0")
    monkeypatch.setenv("GEMINI_BUS_MAX_WORKERS", "5")
    args = ["install-service", "--role", "all", "--no-load"]
    assert cli.main(args) == 0
    daemon, worker = cli._plist_path("subagent"), cli._plist_path("host")
    saved = cli._read_plist(daemon)
    settings = saved["EnvironmentVariables"]
    assert settings["SUBAGENT_MAX_CONCURRENT_TASKS"] == "3"
    assert settings["SUBAGENT_ALLOW_UNRESTRICTED_ROOTS"] == "0"
    assert cli._read_plist(worker)["EnvironmentVariables"]["GEMINI_BUS_MAX_WORKERS"] == "5"
    settings.update(CUSTOM="preserved", SUBAGENT_TOOL_APPROVAL_ALLOWLIST="old")
    daemon.write_bytes(plistlib.dumps(saved))
    monkeypatch.setenv("SUBAGENT_MAX_CONCURRENT_TASKS", "6")
    monkeypatch.setenv("GEMINI_BUS_MAX_WORKERS", "7")
    assert cli.main(args) == 0
    assert cli._read_plist(daemon) == saved
    assert cli._read_plist(worker)["EnvironmentVariables"]["GEMINI_BUS_MAX_WORKERS"] == "5"
    assert cli.main([
        *args, "--max-concurrent-tasks", "8", "--approval-policy", "allowlist",
        "--approval-allowlist", "list_tasks,read_task", "--allow-unrestricted-roots", "--max-workers", "9",
    ]) == 0
    updated = cli._read_plist(daemon)["EnvironmentVariables"]
    assert updated == {
        **settings, "SUBAGENT_MAX_CONCURRENT_TASKS": "8", "SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist",
        "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "list_tasks,read_task", "SUBAGENT_ALLOW_UNRESTRICTED_ROOTS": "1",
    }
    host_settings = cli._read_plist(worker)["EnvironmentVariables"]
    assert host_settings["GEMINI_BUS_MAX_WORKERS"] == "9" and not any(k.startswith("SUBAGENT_") for k in host_settings)
    assert cli.main([*args, "--approval-allowlist", ""]) == 0
    assert cli._read_plist(daemon)["EnvironmentVariables"]["SUBAGENT_TOOL_APPROVAL_ALLOWLIST"] == ""


def test_install_service_allowed_roots(tmp_path, monkeypatch):
    worker = cli._plist_path("host")
    command = ["install-service", "--role", "host", "--no-load"]
    assert cli.main(command) == 0
    assert "GEMINI_BUS_ALLOWED_ROOTS" not in cli._read_plist(worker)["EnvironmentVariables"]
    worker.chmod(0o644)
    assert cli.main(command) == 0
    assert worker.stat().st_mode & 0o777 == 0o600
    root = tmp_path / "project A"
    other = tmp_path / "other"
    assert cli.main([*command, "--allowed-roots", f"{root}:{root}/.:{other}"]) == 0
    assert cli._read_plist(worker)["EnvironmentVariables"]["GEMINI_BUS_ALLOWED_ROOTS"] == f"{root}:{other}"
    monkeypatch.setattr(cli, "_build_launcher", lambda *args, **kwargs: None)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kwargs: None)
    assert cli.main(["install-service", "--role", "all", "--no-load", "--allowed-roots", str(other)]) == 0
    assert cli._read_plist(worker)["EnvironmentVariables"]["GEMINI_BUS_ALLOWED_ROOTS"] == str(other)
    assert "GEMINI_BUS_ALLOWED_ROOTS" not in cli._read_plist(cli._plist_path("subagent"))["EnvironmentVariables"]
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "has:separator")
    ctrl_alias = tmp_path / "ctrl_alias"
    ctrl_alias.symlink_to(tmp_path / "has\ttab")
    before = snapshot(tmp_path)
    for invalid in (
        "relative",
        "",
        f"{root}:relative",
        str(alias),
        str(ctrl_alias),
        f"{root}\n/extra",
        f"{root}\t",
        f"{root}\r",
        f"{root}\x7f",
    ):
        assert cli.main([*command, "--allowed-roots", invalid]) == 1
    assert cli.main(["install-service", "--role", "subagent", "--no-load", "--allowed-roots", str(root)]) == 1
    assert snapshot(tmp_path) == before


def test_launchctl_and_custom_identity(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "clang":
            assert any(path.endswith("/native/launcher.c") for path in argv)
            assert any(arg.startswith("-DGEMINI_SUBAGENT_DAEMON_BIN_LITERAL=") for arg in argv)
            assert any(arg.startswith("-DGEMINI_SUBAGENT_HELPER_BIN_LITERAL=") for arg in argv)
            Path(argv[-1]).touch(mode=0o700)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: None)
    assert cli.main(["install-service", "--codesign-identity", "local"]) == 0
    assert calls[1][:-1] == ["codesign", "--force", "--sign", "local", "--options", "runtime"]
    assert calls[2][1] == "bootout" and calls[3][1:3] == ["bootstrap", f"gui/{os.getuid()}"]
    install_dir = tmp_path / ".local/share/gemini-subagent"
    identity = install_dir / "gemini-subagent-launcher.identity"
    assert identity.read_text() == "local" and identity.stat().st_mode & 0o777 == 0o600
    calls.clear()
    identity.chmod(0o644)
    old_inode = identity.stat().st_ino
    assert cli.main(["install-service", "--no-load"]) == 0
    assert not calls
    assert identity.stat().st_ino != old_inode
    assert identity.read_text() == "local" and identity.stat().st_mode & 0o777 == 0o600

    # Neither corrupt stamp bytes nor a broken Info.plist should lose the saved certificate.
    stamp = install_dir / "gemini-subagent-launcher.sha256"
    info = install_dir / "GeminiSubagent.app/Contents/Info.plist"
    for artifact in (stamp, info):
        artifact.write_bytes(b"\xff")
        assert cli.main(["install-service", "--no-load"]) == 0
        assert calls[1][:-1] == ["codesign", "--force", "--sign", "local", "--options", "runtime"]
        assert len(stamp.read_text().strip()) == 64 and info.read_bytes() == cli._launcher_info_plist()
        calls.clear()

    for cert in ("new-cert", "-"):
        assert cli.main(["install-service", "--codesign-identity", cert, "--no-load"]) == 0
        assert calls[0][0] == "clang"
        assert calls[1][:-1] == ["codesign", "--force", "--sign", cert, "--options", "runtime"]
        assert identity.read_text() == cert
        calls.clear()
    # A pre-runtime, digest-only ad-hoc cache must be re-signed on upgrade.
    identity.unlink()
    old_parts = [
        (cli.PACKAGE / "subagent/native/launcher.c").read_bytes(),
        str(cli._bin("daemon")).encode(), str(tmp_path / "helper").encode(), b"-",
    ]
    stamp.write_text(hashlib.sha256(b"\0".join(old_parts)).hexdigest() + "\n")
    assert cli.main(["install-service", "--no-load"]) == 0
    assert calls[1][:-1] == ["codesign", "--force", "--sign", "-", "--options", "runtime"]
    assert cli.main(["restart", "--role", "all"]) == 0
    assert all(argv[:3] == ["launchctl", "kickstart", "-k"] for argv in calls[-2:])


def test_launcher_identity_recovery_and_cache_links(tmp_path, monkeypatch, capsys):
    signed = []

    def build(argv, **kwargs):
        if argv[0] == "clang":
            Path(argv[-1]).touch(mode=0o700)
        else:
            assert argv[0] == "codesign"
            signed.append(argv[argv.index("--sign") + 1])

    monkeypatch.setattr(subprocess, "run", build)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kwargs: None)
    command = ["install-service", "--no-load"]
    directory = cli._effective_install_dir()
    directory.mkdir(parents=True)
    identity = directory / "gemini-subagent-launcher.identity"
    stamp = identity.with_suffix(".sha256")
    bundle = directory / "GeminiSubagent.app"
    for ending in (b"\n", b"\r\n"):
        identity.write_bytes(b"Local" + ending)
        assert cli.main(command) == 0
        assert signed == ["Local"]
    for invalid in (b"Local\nextra", b"Local\n\n", b"Local\r"):
        identity.write_bytes(invalid)
        assert cli.main(command) == 1
    assert cli.main([*command, "--codesign-identity", "Local\n"]) == 1
    assert capsys.readouterr().err.count("Invalid codesign identity") == 4
    prior_stamp = stamp.read_bytes()
    for _ in range(2):  # Force a rebuild, then exercise an otherwise valid cache hit.
        identity.chmod(0)
        old_inode = identity.stat().st_ino
        assert cli.main([*command, "--codesign-identity", "Replacement"]) == 0
        assert identity.stat().st_ino != old_inode and identity.stat().st_mode & 0o777 == 0o600
        assert identity.read_text() == "Replacement"
        assert stamp.read_bytes() != prior_stamp
    assert signed == ["Local", "Replacement"]
    for artifact in (bundle / cli.LAUNCHER, bundle / "Contents/Info.plist", bundle / "Contents/MacOS"):
        external = tmp_path / artifact.name
        artifact.rename(external)
        artifact.symlink_to(external)
        assert not cli._bundle_status(directory)[1]
        signed.clear()
        assert cli.main(command) == 0 and signed == ["Replacement"]
        assert cli._bundle_status(directory)[1] and not artifact.is_symlink() and external.exists()


@pytest.mark.parametrize("kind", ["relative", "saved_relative", "home", "bus", "file", "nonempty", "link", "ancestor", "marker"])
def test_install_service_rejects_unsafe_dir(tmp_path, kind, monkeypatch):
    target = tmp_path / "destination"
    if kind == "saved_relative":
        path = tmp_path / "agent.plist"
        path.write_bytes(
            plistlib.dumps(
                {
                    "Label": "com.local.gemini-subagent.daemon",
                    "EnvironmentVariables": {"GEMINI_SUBAGENT_INSTALL_DIR": "relative"},
                }
            )
        )
        monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(path))
    else:
        if kind == "relative":
            target = Path("relative")
        elif kind == "home":
            target = tmp_path
        elif kind == "bus":
            target = tmp_path / "GEMINI-BUS" / "nested"
        elif kind == "file":
            target.touch()
        elif kind == "nonempty":
            target.mkdir()
            (target / "notes").touch()
        elif kind == "marker":
            target.mkdir()
            (target / ".gemini-subagent-install").symlink_to(tmp_path / "missing")
        else:
            real = tmp_path / "real"
            real.mkdir()
            target.symlink_to(real)
            if kind == "ancestor":
                target = target / "nested"
        monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(target))
    monkeypatch.setattr(cli, "_build_launcher", forbidden)
    before = snapshot(tmp_path)
    assert cli.main(["install-service", "--no-load"]) == 1
    assert snapshot(tmp_path) == before


def test_install_service_accepts_legacy_build_artifacts(tmp_path, monkeypatch):
    target = tmp_path / "legacy"
    (target / "GeminiSubagent.app").mkdir(parents=True)
    for name in ("gemini-ax-helper", "gemini-ax-helper.sha256", ".gemini-ax-helper.build.lock", "gemini-subagent-launcher.sha256"):
        (target / name).touch()
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(target))
    monkeypatch.setattr(cli, "_build_launcher", lambda *args, **kw: None)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: None)
    assert cli.main(["install-service", "--no-load"]) == 0
    assert (target / ".gemini-subagent-install").is_file()


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
@pytest.mark.parametrize("problem", ["foreign", "same_target", "unserializable"])
def test_install_all_validates_host_before_writes(tmp_path, monkeypatch, capsys, flags, problem):
    if problem == "foreign":
        cli._write(cli._plist_path("host"), plistlib.dumps({"Label": "com.other.service"}))
    elif problem == "same_target":
        monkeypatch.setenv("GEMINI_BUS_PLIST_PATH", str(cli._plist_path("subagent")))
    else:
        monkeypatch.setenv("GEMINI_BUS_POLL_INTERVAL", "bad\x01value")
    monkeypatch.setattr(cli, "_build_launcher", forbidden)
    monkeypatch.setattr(cli, "_launchctl_reload", forbidden)
    before = snapshot(tmp_path)
    assert cli.main(["install-service", "--role", "all", *flags]) == 1
    assert not capsys.readouterr().out
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("relative", [".", ".config/gemini-subagent"])
def test_install_dry_run_rejects_unsafe_directory(tmp_path, monkeypatch, relative):
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(tmp_path / relative))
    assert cli.main(["install-service", "--dry-run"]) == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("identity", [" ", "Local\nextra", None])
def test_install_dry_run_validates_signing_identity(tmp_path, capsys, identity):
    flags = []
    if identity is None:
        cli._write(cli._effective_install_dir() / "gemini-subagent-launcher.identity", b"Local\nextra")
    else:
        flags = ["--codesign-identity", identity]
    before = snapshot(tmp_path)
    assert cli.main(["install-service", "--dry-run", *flags]) == 1
    assert "Invalid codesign identity" in capsys.readouterr().err
    assert snapshot(tmp_path) == before


def test_dry_run_no_files(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", forbidden)
    assert cli.main(["install-service", "--role", "all", "--dry-run"]) == 0
    assert cli.main(["setup-agent", "--agent", "all", "--home", str(tmp_path / "fresh"), "--dry-run"]) == 0
    assert cli.main(["clean", "--dry-run"]) == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("empty", "flags"),
    [(b"", []), (b"  \n\t", []), (b"", ["--vm"]), (b"", ["--vm-config", "~/项目 vm.json"])],
)
def test_setup_all_preserves_servers_and_skills(tmp_path, monkeypatch, capsys, empty, flags):
    home = tmp_path / "other user"
    for key in ("GEMINI_BUS_DIR", "SUBAGENT_STATE_DIR"):
        monkeypatch.delenv(key)
    paths = {agent: home / rel for agent, rel in cli.CONFIGS.items()}
    old = {
        "antigravity": empty,
        "codex": b"""# custom configuration
[mcp_servers.computer-use]
command = "control"
[mcp_servers."gemini-subagent"]
command = "obsolete"
[mcp_servers."gemini-subagent".env]
OLD = "1"
PATH = "/obsolete"
GEMINI_BUS_DIR = "/obsolete"
SUBAGENT_STATE_DIR = "/obsolete"
SUBAGENT_DEFAULT_WAIT_SECONDS = "1"
SUBAGENT_MAX_WAIT_SECONDS = "2"
[mcp_servers.node_repl]
args = [
    "js",
]
[projects."/work"]
trust_level = "trusted"
""",
        "claude": b'{"projects": {}, "mcpServers":{"gemini-app":{"command":"old"}}}',
        "cursor": b'{"mcpServers":{"keep":{"command":"leave alone"}}}',
    }
    for agent, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(old[agent])
    args = ["setup-agent", "--agent", "all", "--home", str(home), *flags]
    expected_args = ["--vm"] if flags else []
    if "--vm-config" in flags:
        expected_args.extend(["--vm-config", str(tmp_path / "项目 vm.json")])
    before = snapshot(tmp_path)
    assert cli.main([*args, "--dry-run"]) == 0
    assert before == snapshot(tmp_path)
    assert "legacy gemini-app" in capsys.readouterr().err
    assert cli.main(args) == 0
    assert "legacy gemini-app" in capsys.readouterr().err
    for agent, path in paths.items():
        assert Path(str(path) + ".bak").read_bytes() == old[agent]
        if agent == "codex":
            document = tomllib.loads(path.read_text())
            assert path.read_text().startswith("# custom configuration")
            assert document["projects"]["/work"]["trust_level"] == "trusted"
            servers = document["mcp_servers"]
            assert servers["computer-use"] == {"command": "control"}
            assert servers["node_repl"] == {"args": ["js"]}
            assert servers["gemini-subagent"]["tool_timeout_sec"] == 300
            assert servers["gemini-subagent"]["env"]["OLD"] == "1"
        else:
            servers = json.loads(path.read_text())["mcpServers"]
        if agent == "cursor":
            assert servers["keep"] == {"command": "leave alone"}
        if agent == "claude":
            assert servers["gemini-app"] == {"command": "old"}
        entry = servers["gemini-subagent"]
        assert Path(entry["command"]) == Path(sys.executable).parent / "gemini-subagent-mcp"
        assert entry["args"] == expected_args
        config = entry["env"]
        assert {"/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"} <= set(
            config["PATH"].split(":")
        )
        if flags:
            assert "GEMINI_BUS_DIR" not in config and "SUBAGENT_STATE_DIR" not in config
        else:
            assert config["GEMINI_BUS_DIR"] == str(home / ".local/state/gemini-bus")
            assert config["SUBAGENT_STATE_DIR"] == str(home / ".local/state/gemini-subagent")
        waits = ("120", "150") if agent in ("codex", "antigravity") else ("45", "55")
        assert (config["SUBAGENT_DEFAULT_WAIT_SECONDS"], config["SUBAGENT_MAX_WAIT_SECONDS"]) == waits
    for client in (".agents", ".codex", ".claude", ".cursor"):
        assert "dispatch_subagent" in (home / client / "skills/gemini-subagent/SKILL.md").read_text()
    link = home / ".codex/skills/gemini-subagent"
    assert link.is_symlink() and link.resolve() == home / ".agents/skills/gemini-subagent"
    assert not (home / ".gemini/config/skills").exists() and not (home / ".gemini/skills").exists()
    before = snapshot(tmp_path)
    assert cli.main(args) == 0 and before == snapshot(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    capsys.readouterr()
    agents = doctor(capsys, code=1)["host_agents"]
    assert agents["shared_skill_installed"]
    assert all(agents[f"{agent}_mcp"] for agent in paths)
    assert not agents["gemini_recursive_skills_detected"]


@pytest.mark.parametrize(
    ("agent", "bad"), [("codex", "[invalid"), ("cursor", "not json"), ("claude", '{"mcpServers":2}')]
)
def test_setup_preserves_invalid_files(tmp_path, agent, bad):
    path = tmp_path / cli.CONFIGS[agent]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(bad)
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", agent]) == 1
    assert before == snapshot(tmp_path)


def test_no_skill_writes_through_recursive_symlink(tmp_path):
    banned = tmp_path / ".gemini/skills"
    banned.mkdir(parents=True)
    root = tmp_path / ".agents"
    root.mkdir()
    (root / "skills").symlink_to(banned, target_is_directory=True)
    assert cli.main(["setup-agent", "--agent", "antigravity"]) == 1
    assert not list(banned.iterdir())


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS case aliases")
@pytest.mark.parametrize("alias", [".GEMINI/skills", ".gemini/CONFIG/skills"])
@pytest.mark.parametrize("agent, redirect", [
    ("antigravity", ".agents/skills"), ("codex", ".codex/skills"),
    ("claude", ".claude/skills"), ("cursor", ".cursor/skills"), ("cursor", ".cursor"),
])
def test_setup_rejects_apfs_skill_aliases(tmp_path, agent, redirect, alias):
    (tmp_path / alias.lower()).mkdir(parents=True)
    link = tmp_path / redirect
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(tmp_path / alias, target_is_directory=True)
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", agent]) == 1
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("problem", ["toml", "inline", "json", "config_link", "codex_dir", "skill_parent"])
def test_setup_all_validates_before_writes(tmp_path, capsys, problem):
    first = tmp_path / cli.CONFIGS["antigravity"]
    first.parent.mkdir(parents=True)
    first.write_text('{"mcpServers":{"gemini-app":{}}}')
    first.with_suffix(".json.bak").write_text("old backup")
    codex = tmp_path / cli.CONFIGS["codex"]
    codex.parent.mkdir()
    cursor = tmp_path / cli.CONFIGS["cursor"]
    cursor.parent.mkdir()
    if problem == "toml":
        codex.write_text("[broken")
    elif problem == "inline":
        codex.write_text("mcp_servers = {}")
    elif problem == "json":
        cursor.write_text("{")
    elif problem == "config_link":
        cursor.symlink_to(first)
    elif problem == "codex_dir":
        (codex.parent / "skills" / cli.NAME).mkdir(parents=True)
    else:
        (cursor.parent / "skills").touch()
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", "all"]) == 1
    result = capsys.readouterr()
    assert not result.out and "legacy gemini-app" not in result.err
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
@pytest.mark.parametrize("target", [".claude/skills/gemini-subagent/SKILL.md", ".claude.json.bak"])
@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_setup_preflights_skill_and_backup(tmp_path, flags, target, kind):
    config = tmp_path / ".claude.json"
    config.write_text("{}")
    path = tmp_path / target
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        path.symlink_to(config)
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", "claude", *flags]) == 1
    assert snapshot(tmp_path) == before


def test_setup_skips_unused_backup(tmp_path):
    args = ["setup-agent", "--agent", "claude"]
    (tmp_path / ".claude.json.bak").mkdir()
    assert cli.main(args) == 0
    assert cli.main(args) == 0


def test_setup_agent_switch_back_to_local(tmp_path):
    path = tmp_path / ".claude.json"
    args = ["setup-agent", "--agent", "claude"]
    assert cli.main([*args, "--vm-config", "~/custom.json"]) == 0
    doc = json.loads(path.read_text())
    env = doc["mcpServers"][cli.NAME]["env"]
    assert "GEMINI_BUS_DIR" not in env and "SUBAGENT_STATE_DIR" not in env
    env.update(SUBAGENT_VM_MODE="1", SUBAGENT_VM_CONFIG="old.json", CUSTOM="keep")
    path.write_text(json.dumps(doc))
    assert cli.main(args) == 0
    entry = json.loads(path.read_text())["mcpServers"][cli.NAME]
    assert entry["args"] == []
    env = entry["env"]
    assert "SUBAGENT_VM_MODE" not in env and "SUBAGENT_VM_CONFIG" not in env
    assert env["GEMINI_BUS_DIR"] == str(host.get_bus_dir()) and env["SUBAGENT_STATE_DIR"] == str(db.get_state_dir())
    assert env["CUSTOM"] == "keep"


@pytest.mark.parametrize("argv", [["doctor", "--read-only"], ["status"], ["clean", "--dry-run"]])
def test_cli_readonly_connections(healthy, tmp_path, monkeypatch, argv):
    before = snapshot(tmp_path)
    for module in (db, host):
        monkeypatch.setattr(module, "connect_db_readonly", Mock(wraps=module.connect_db_readonly))
        monkeypatch.setattr(module, "connect_db", forbidden)
        monkeypatch.setattr(module, "init_db", forbidden)
    assert cli.main(argv) == 0
    db.connect_db_readonly.assert_called_once()
    host.connect_db_readonly.assert_called_once()
    assert snapshot(tmp_path) == before


def test_status_logs_and_clean(tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    host.init_db()
    db.init_db()
    north = db.enqueue_subagent_task("hello", str(project))[0]["id"]
    south = host.enqueue_command("echo hi", str(project), workspace_key=str(project))[0]["id"]
    assert host.claim_next_task()["id"] == south
    host.complete_task(south, "done", 0, "hi")
    db.complete_subagent_task(north, "done")
    pending = db.enqueue_subagent_task("leave alone", str(tmp_path))[0]["id"]
    assert cli.main(["status", "--role", "all", "--cwd", str(project), "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert north in out and south in out and pending not in out
    task_dir = project / ".gemini-task" / north
    task_dir.mkdir(parents=True)
    result = task_dir / "result.md"
    result.write_text("output\nDONE")
    log = host.derive_log_path(south)
    log.write_text("host output")
    assert cli.main(["logs", "--role", "host", south]) == 0
    assert cli.main(["logs", north]) == 0
    out = capsys.readouterr().out
    assert "host output" in out and "DONE" in out
    assert cli.main(["logs", "--role", "host", "../escape"]) == 1
    capsys.readouterr()
    args = ["clean", "--keep-days", "0", "--keep-min", "0"]
    before = snapshot(tmp_path)
    assert cli.main([*args, "--dry-run"]) == 0
    plans = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(plans) == 2 and all(p["dry_run"] and p["deleted_tasks"] == 1 for p in plans)
    assert before == snapshot(tmp_path)
    assert cli.main(args) == 0
    assert not host.get_task(south) and not db.get_subagent_task(north)
    assert db.get_subagent_task(pending) and result.exists() and not log.exists()


def test_status_json_batch_and_heartbeats(tmp_path, capsys):
    db.init_db()
    host.init_db()
    db.write_daemon_state({"daemon_pid": 42, "heartbeat_at": "a"})
    host.write_host_state({"worker_pid": 43, "heartbeat_at": "b"})
    first, second, other = [db.enqueue_subagent_task(prompt, str(tmp_path))[0]["id"] for prompt in ("a", "b", "c")]
    db.complete_subagent_task(first, "failed", exit_code=1, error="stopped")
    command = host.enqueue_command("echo test", str(tmp_path), workspace_key=str(tmp_path))[0]
    before = snapshot(tmp_path)
    query = ["status", "--json", "--limit", "1", "--task-id", first, "--task-id", second]
    assert cli.main([*query, "--role", "subagent", "--task-id", "sub_0_aaaaaaaa"]) == 0
    state = json.loads(capsys.readouterr().out)
    tasks = state.pop("tasks")
    assert state == {"role": "subagent", "service": "daemon", "pid": 42, "heartbeat_at": "a", "db_exists": True}
    assert [task["id"] for task in tasks] == [first, second]
    assert set(tasks[0]) == {
        "id", "status", "app_state", "conv_id", "cwd", "result_path", "exit_code",
        "error", "created_at", "updated_at", "finished_at",
    }
    assert tasks[0]["error"] == "stopped" and tasks[0]["exit_code"] == 1 and tasks[0]["finished_at"]
    assert cli.main([*query, "--role", "all", "--task-id", command["id"]]) == 0
    roles = json.loads(capsys.readouterr().out)["roles"]
    assert roles["subagent"]["tasks"] == tasks
    worker = roles["host"]
    assert worker["pid"] == 43 and worker["heartbeat_at"] == "b" and worker["service"] == "worker"
    assert worker["tasks"] == [{key: command.get(key) for key in (
        "id", "status", "cwd", "log_path", "exit_code", "created_at", "updated_at", "finished_at",
    )}]
    assert cli.main(["status", "--task-id", second]) == 0
    out = capsys.readouterr().out
    assert second in out and other not in out and command["id"] not in out
    assert snapshot(tmp_path) == before


def test_status_json_missing_databases(tmp_path, capsys):
    before = snapshot(tmp_path)
    assert cli.main(["status", "--json"]) == 0
    roles = json.loads(capsys.readouterr().out)["roles"]
    assert set(roles) == {"host", "subagent"}
    for state in roles.values():
        assert state["db_exists"] is False and state["tasks"] == []
    assert snapshot(tmp_path) == before


def test_status_legacy_host_readonly(tmp_path, capsys):
    host.get_bus_dir().mkdir(mode=0o700)
    task_id = "task_1_1234abcd"
    with closing(sqlite3.connect(host.get_db_path())) as conn:
        conn.execute("PRAGMA user_version=2")
        conn.execute("CREATE TABLE tasks(id TEXT, status TEXT, cwd TEXT, created_at TEXT)")
        conn.execute("INSERT INTO tasks VALUES (?, 'done', ?, 'then')", (task_id, str(tmp_path)))
        conn.commit()
    host.get_db_path().chmod(0o600)
    before = snapshot(tmp_path)
    assert cli.main(["status", "--role", "host", "--json", "--task-id", task_id]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"] == [{
        "id": task_id, "status": "done", "cwd": str(tmp_path), "created_at": "then",
        "log_path": None, "exit_code": None, "updated_at": None, "finished_at": None,
    }]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("args", [
    ["status", "--role", "host", "--task-id", "sub_1_01234567"],
    ["status", "--role", "subagent", "--task-id", "task_1_01234567"],
    ["status", "--task-id", "../bad"], ["wait", "bad"], ["wait", "--vm", "sub_1_12345678", "bad"],
])
def test_invalid_query_id(args, monkeypatch, capsys):
    monkeypatch.setattr(db, "get_subagent_task", forbidden)
    monkeypatch.setattr(vm_bridge, "load_vm_config", forbidden)
    assert cli.main([*args, "--json"]) == 1
    assert "task ID" in json.loads(capsys.readouterr().out)["error"]


@pytest.fixture
def wait_clock(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = lambda: sum(call.args[0] for call in clock.sleep.call_args_list)
    monkeypatch.setattr(cli, "time", clock)
    return clock


def test_wait_local_terminal_and_missing(tmp_path, wait_clock, capsys):
    db.init_db()
    first, second = [db.enqueue_subagent_task(prompt, str(tmp_path))[0]["id"] for prompt in ("hello", "world")]
    db.complete_subagent_task(first, "done")
    db.complete_subagent_task(second, "failed", error="stopped")
    before = snapshot(tmp_path)
    assert cli.main(["wait", "--json", first, second, first]) == 0
    result = json.loads(capsys.readouterr().out)
    tasks = result.pop("tasks")
    assert result == {"ok": True, "all_terminal": True, "timed_out": False, "missing": [], "elapsed_seconds": 0}
    assert tasks[first]["status"] == "done" and tasks[second]["error"] == "stopped"
    assert "prompt" not in tasks[first]
    missing = "sub_0_00000000"
    assert cli.main(["wait", second, first, second, missing]) == 1
    output = capsys.readouterr()
    assert [line.split()[0] for line in output.out.splitlines()] == [second, first, missing]
    assert missing in output.err and "Missing" in output.err
    wait_clock.sleep.assert_not_called()
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("terminal", [True, False])
def test_wait_local_busy_then_running(monkeypatch, wait_clock, capsys, terminal):
    task_id = "sub_1_12345678"
    active = {"id": task_id, "status": "running"}
    end = {"id": task_id, "status": "cancelled"} if terminal else active
    read = Mock(side_effect=[sqlite3.OperationalError("busy"), active, end])
    monkeypatch.setattr(db, "get_subagent_task", read)
    assert cli.main(["wait", task_id, "--json", "--timeout", "5", "--interval", "2"]) == int(not terminal)
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is terminal and result["all_terminal"] is terminal
    assert result["timed_out"] is not terminal and not result["missing"] and "error" not in result
    assert result["elapsed_seconds"] == (4 if terminal else 5)
    assert result["tasks"][task_id]["status"] == end["status"]
    assert read.call_count == 3


@pytest.fixture
def vm_config(tmp_path, monkeypatch):
    key = tmp_path / "ssh key"
    key.touch(mode=0o600)
    root = tmp_path / "shared projects"
    (root / "子目录").mkdir(parents=True)
    mount = vm_bridge.VMMount("projects", str(root), "/Volumes/Shared Projects")
    config = vm_bridge.VMConfig("mac-vm", "dev", key, (mount,))
    path = tmp_path / "vm.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(asdict(config), default=str))
    monkeypatch.setenv("SUBAGENT_VM_CONFIG", str(path))
    monkeypatch.setattr(vm_bridge, "resolve_vm_ip", forbidden)
    monkeypatch.setattr(vm_bridge, "run_remote_cli", forbidden)
    return config


@pytest.mark.parametrize(("ready", "ok"), [(True, True), (False, True), (False, False)])
def test_vm_doctor(vm_config, ready, ok, monkeypatch, capsys):
    mount = vm_config.mounts[0]
    guest = {
        "ok": ok,
        "ready": ready,
        "allowlist_intersection": {"effective_dispatch_roots": [mount.guest_path]},
        "gemini_app": {"connected_folders": [mount.guest_path]},
    }
    monkeypatch.setattr(vm_bridge, "resolve_vm_ip", lambda config: "192.0.2.1")
    remote = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(guest), ""))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    args = ["vm-doctor", "--config", "~/vm.json"]
    monkeypatch.delenv("SUBAGENT_VM_CONFIG")
    assert cli.main([*args, "--json"]) == int(not ok)
    remote.assert_called_once_with(vm_config, ["doctor", "--role", "all", "--read-only", "--json"], vm_ip="192.0.2.1")
    out = capsys.readouterr().out
    report = json.loads(out)
    assert out == json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    assert (report["ok"], report["ready"]) == (ok, ready)
    assert report["guest_doctor"]["gemini_app"]["connected_folders"] == [mount.host_path]
    assert cli.main([*args, "--read-only", "--strict", "--json"]) == int(not ready)
    assert json.loads(capsys.readouterr().out) == report
    assert cli.main(args) == int(not ok)
    text = capsys.readouterr().out
    assert text.startswith("READY\n" if ready else "NOT READY\n")
    assert "vm: " in text and "mounts: " in text and "guest_doctor: " in text
    assert ("Issue: " in text) == (not ready)


def test_vm_doctor_missing_config(capsys):
    assert cli.main(["vm-doctor"]) == 1
    text = capsys.readouterr().out
    assert text.startswith("NOT READY\n") and "Issue: " in text and "Hint: " in text


def test_install_vm_service(tmp_path, vm_config, monkeypatch, capsys):
    label = vm_bridge.VM_LAUNCHAGENT_LABEL
    path = tmp_path / "Library/LaunchAgents" / f"{label}.plist"
    args = ["install-vm-service", "--config", "~/vm.json", "--tart-bin", "/opt/homebrew/bin/tart"]
    monkeypatch.delenv("SUBAGENT_VM_CONFIG")
    reload = Mock()
    monkeypatch.setattr(cli, "_launchctl_reload", reload)
    before = snapshot(tmp_path)
    assert cli.main([*args, "--dry-run"]) == 0
    assert capsys.readouterr().out == f"[dry-run] {label} -> {path}\n"
    assert snapshot(tmp_path) == before
    assert cli.main([*args, "--no-load"]) == 0
    reload.assert_not_called()
    assert capsys.readouterr().out == f"{label} -> {path}\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert db.get_logs_dir().stat().st_mode & 0o777 == 0o700
    assert path.read_bytes().startswith(b"<?xml")
    plist = plistlib.loads(path.read_bytes())
    assert plist["Label"] == label
    assert plist["ProgramArguments"] == [
        "/usr/bin/caffeinate", "-i", "/opt/homebrew/bin/tart", "run",
        "--no-graphics", "--no-audio", "--no-clipboard",
        f"--dir=projects:{vm_config.mounts[0].host_path}", vm_config.vm_name,
    ]
    assert Path(plist["StandardOutPath"]).parent == db.get_logs_dir()
    path.chmod(0o644)
    db.get_state_dir().chmod(0o755)
    db.get_logs_dir().chmod(0o755)
    assert cli.main(args) == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert db.get_state_dir().stat().st_mode & 0o777 == 0o700
    assert db.get_logs_dir().stat().st_mode & 0o777 == 0o700
    reload.assert_called_once_with(f"gui/{os.getuid()}", label, path)


@pytest.mark.parametrize("kind", ["symlink", "other", "missing"])
def test_install_vm_service_refuses_unsafe_target(tmp_path, vm_config, monkeypatch, kind):
    path = tmp_path / "custom.plist"
    monkeypatch.setenv("SUBAGENT_VM_PLIST_PATH", str(path))
    if kind == "symlink":
        path.symlink_to(tmp_path / "target")
    else:
        label = "other.service" if kind == "other" else vm_bridge.VM_LAUNCHAGENT_LABEL
        path.write_bytes(plistlib.dumps({} if kind == "missing" else {"Label": label}))
    before = snapshot(tmp_path)
    assert cli.main(["install-vm-service", "--no-load", "--tart-bin", "/test/tart"]) == 1
    assert snapshot(tmp_path) == before


def test_vm_status_json_maps_nested_tasks(vm_config, monkeypatch, capsys):
    mount = vm_config.mounts[0]
    guest = f"{mount.guest_path}/子目录"
    project = f"{mount.host_path}/子目录"
    north, south = "sub_1_01234567", "task_2_12345678"
    payload = {"roles": {
        "subagent": {"tasks": [{"id": north, "cwd": guest, "result_path": f"{guest}/result.md"}]},
        "host": {"tasks": [{"id": south, "cwd": guest, "log_path": f"{guest}/command.log"}]},
    }}
    remote = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), f"info: {guest}\n"))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    flags = ["--json", "--task-id", north, "--task-id", south]
    assert cli.main(["status", "--vm", "--limit", "1", "--cwd", project, *flags]) == 0
    remote.assert_called_once_with(vm_config, ["status", "--role", "all", "--limit", "1", "--cwd", guest, *flags])
    output = capsys.readouterr()
    assert output.err == f"info: {project}\n"
    roles = json.loads(output.out)["roles"]
    assert roles["subagent"]["tasks"] == [{"id": north, "cwd": project, "result_path": f"{project}/result.md"}]
    assert roles["host"]["tasks"] == [{"id": south, "cwd": project, "log_path": f"{project}/command.log"}]


def test_wait_vm_retry_batch_and_translate(vm_config, monkeypatch, wait_clock, capsys):
    mount = vm_config.mounts[0]
    first, second = "sub_2_12345678", "sub_1_12345678"

    def poll(status):
        rows = [
            {"id": second, "status": "interrupted"},
            {"id": first, "status": status, "cwd": mount.guest_path, "result_path": f"{mount.guest_path}/result.md"},
        ]
        return subprocess.CompletedProcess([], 0, json.dumps({"tasks": rows}), "")

    remote = Mock(side_effect=[
        RuntimeError("offline"), subprocess.CompletedProcess([], 255, "", "SSH failed"),
        subprocess.CompletedProcess([], 0, "{", ""), poll("running"), poll("done"),
    ])
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["wait", "--vm-config", "~/vm.json", "--json", first, second, first]) == 0
    expected = ["status", "--role", "subagent", "--json", "--reconcile", "--task-id", first, "--task-id", second]
    assert remote.call_count == 5
    assert all(call.args == (vm_config, expected) for call in remote.call_args_list)
    output = capsys.readouterr()
    assert not output.err
    result = json.loads(output.out)
    assert result["ok"] and result["all_terminal"] and not result["timed_out"]
    assert result["elapsed_seconds"] == 40 and "error" not in result
    assert result["tasks"][first]["result_path"] == f"{mount.host_path}/result.md"
    assert result["tasks"][first]["cwd"] == mount.host_path
    assert result["tasks"][second]["status"] == "interrupted"


def test_wait_vm_missing_after_retry(vm_config, monkeypatch, wait_clock, capsys):
    task_id = "sub_1_12345678"
    remote = Mock(side_effect=[RuntimeError("offline"), subprocess.CompletedProcess([], 0, '{"tasks":[]}', "")])
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["wait", "--vm", "--json", task_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "ok": False, "all_terminal": False, "timed_out": False, "missing": [task_id],
        "elapsed_seconds": 10, "tasks": {},
    }
    wait_clock.sleep.assert_called_once_with(10)


def test_wait_vm_poll_timeout(vm_config, monkeypatch, wait_clock, capsys):
    task_id = "sub_1_12345678"
    remote = Mock(return_value=subprocess.CompletedProcess([], 255, "", "SSH connection lost"))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    args = ["wait", "--vm", task_id, "--timeout", "3", "--interval", "2"]
    assert cli.main([*args, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "ok": False, "all_terminal": False, "timed_out": True, "missing": [], "elapsed_seconds": 3,
        "tasks": {}, "error": "SSH connection lost",
    }
    assert [call.kwargs["timeout_sec"] for call in remote.call_args_list] == [3, 1]
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert output.out.strip() == f"{task_id} unknown"
    assert "Timed out" in output.err and "SSH connection lost" in output.err


def test_wait_any_local_early_return_timeout_and_missing(tmp_path, monkeypatch, wait_clock, capsys):
    db.init_db()
    first, second = [db.enqueue_subagent_task(prompt, str(tmp_path))[0]["id"] for prompt in ("one", "two")]
    db.complete_subagent_task(second, "done")
    assert cli.main(["wait", "--any", "--json", first, second, first]) == 0
    result = json.loads(capsys.readouterr().out)
    tasks = result.pop("tasks")
    assert result == {
        "ok": True, "all_terminal": False, "any_terminal": True,
        "terminal_task_ids": [second], "timed_out": False, "missing": [], "elapsed_seconds": 0,
    }
    assert tasks[first]["status"] == "pending" and tasks[second]["status"] == "done"
    wait_clock.sleep.assert_not_called()

    # Missing IDs still fail closed even when another task is already terminal.
    missing = "sub_0_00000000"
    assert cli.main(["wait", "--any", "--json", second, missing]) == 1
    miss_result = json.loads(capsys.readouterr().out)
    assert miss_result["ok"] is False and miss_result["any_terminal"] is False
    assert miss_result["timed_out"] is False and miss_result["missing"] == [missing]
    assert miss_result["terminal_task_ids"] == [second]

    # All-active tasks time out cleanly under --any.
    third = db.enqueue_subagent_task("three", str(tmp_path))[0]["id"]
    assert cli.main(["wait", "--any", "--json", first, third, "--timeout", "3", "--interval", "2"]) == 1
    to_result = json.loads(capsys.readouterr().out)
    assert to_result["ok"] is False and to_result["any_terminal"] is False and to_result["all_terminal"] is False
    assert to_result["timed_out"] is True and to_result["terminal_task_ids"] == []
    assert to_result["elapsed_seconds"] == 3


def test_wait_vm_any_returns_on_first_terminal_and_maps_paths(vm_config, monkeypatch, wait_clock, capsys):
    mount = vm_config.mounts[0]
    first, second = "sub_1_12345678", "sub_2_12345678"

    def poll(s1, s2):
        rows = [
            {"id": first, "status": s1, "cwd": mount.guest_path, "result_path": f"{mount.guest_path}/r1.md"},
            {"id": second, "status": s2, "cwd": mount.guest_path, "result_path": f"{mount.guest_path}/r2.md"},
        ]
        return subprocess.CompletedProcess([], 0, json.dumps({"tasks": rows}), "")

    remote = Mock(side_effect=[poll("running", "running"), poll("running", "done")])
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["wait", "--vm", "--any", "--json", first, second]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True and result["any_terminal"] is True and result["all_terminal"] is False
    assert result["timed_out"] is False and result["terminal_task_ids"] == [second]
    assert result["elapsed_seconds"] == 10
    assert result["tasks"][second]["result_path"] == f"{mount.host_path}/r2.md"
    assert result["tasks"][first]["status"] == "running"
    assert remote.call_count == 2


@pytest.mark.parametrize("flags", [["--vm"], ["--vm-config", "~/vm.json"]])
def test_vm_status_maps_cwd_and_diagnostics(vm_config, tmp_path, monkeypatch, capsys, flags):
    mount = vm_config.mounts[0]
    cwd = f"{mount.host_path}/子目录"
    guest = f"{mount.guest_path}/子目录"
    remote = Mock(return_value=subprocess.CompletedProcess([], 0, f"task done {guest} now\n", f"info: {guest}\n"))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["status", *flags, "--role", "host", "--limit", "3", "--cwd", cwd]) == 0
    remote.assert_called_once_with(vm_config, ["status", "--role", "host", "--limit", "3", "--cwd", guest])
    result = capsys.readouterr()
    assert result.out == f"task done {cwd} now\n" and result.err == f"info: {cwd}\n"
    assert cli.main(["status", *flags, "--cwd", str(tmp_path)]) == 1
    assert "outside VM mounts" in capsys.readouterr().err and remote.call_count == 1


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["logs", "--vm", "sub_123_12345678"], ["logs", "--role", "subagent", "--", "sub_123_12345678"]),
        (["logs", "--vm-config", "~/vm.json", "--role", "host"], ["logs", "--role", "host"]),
        (["clean", "--vm", "--keep-min", "0", "--keep-days", "1", "--dry-run"],
         ["clean", "--role", "all", "--keep-days", "1", "--keep-min", "0", "--dry-run"]),
        (["clean", "--vm-config", "~/vm.json", "--role", "subagent"],
         ["clean", "--role", "subagent", "--keep-days", "14", "--keep-min", "50"]),
        (["restart", "--vm", "--role", "host"], ["restart", "--role", "host"]),
    ],
)
def test_guest_operations(vm_config, tmp_path, monkeypatch, capsys, argv, expected):
    remote = Mock(return_value=subprocess.CompletedProcess([], 0, "  guest output\n", ""))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    before = snapshot(tmp_path)
    assert cli.main(argv) == 0
    remote.assert_called_once_with(vm_config, expected)
    assert capsys.readouterr().out == "  guest output\n"
    assert snapshot(tmp_path) == before


def test_logs_rejects_empty_task_id_locally_and_in_guest(vm_config, monkeypatch, capsys):
    assert cli.main(["logs", ""]) == 1
    assert "Invalid subagent task ID" in capsys.readouterr().err
    remote = Mock(return_value=subprocess.CompletedProcess([], 1, "", "Invalid subagent task ID\n"))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["logs", "--vm", ""]) == 1
    remote.assert_called_once_with(vm_config, ["logs", "--role", "subagent", "--", ""])
    assert not capsys.readouterr().out


def test_guest_operation_failure(vm_config, monkeypatch, capsys):
    remote = Mock(side_effect=[subprocess.CompletedProcess([], 255, "", "connection lost\n"), RuntimeError("offline")])
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main(["clean", "--vm"]) == 255
    assert capsys.readouterr().err == "connection lost\n"
    assert cli.main(["logs", "--vm"]) == 1
    assert "offline" in capsys.readouterr().err
    assert remote.call_count == 2


@pytest.mark.parametrize("flags", [["--vm"], ["--vm-config", "~/vm.json"]])
def test_restart_vm_launchagent(vm_config, monkeypatch, flags):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main(["restart", *flags]) == 0
    run.assert_called_once_with(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.local.gemini-subagent.vm"], check=True)


def test_restart_vm_without_config(monkeypatch):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(vm_bridge, "load_vm_config", forbidden)
    assert cli.main(["restart", "--vm"]) == 0
    run.assert_called_once()


@pytest.mark.parametrize("flags", [["--vm"], ["--vm-config", "~/vm.json"]])
def test_restart_explicit_vm_config_rejects_wrong_vm(vm_config, monkeypatch, capsys, flags):
    plist = vm_bridge.render_vm_launchagent(vm_config, tart_bin="/test/tart")
    plist["ProgramArguments"][-1] = "other-vm"
    cli._write(vm_bridge.vm_plist_path(), plistlib.dumps(plist))
    monkeypatch.setattr(subprocess, "run", forbidden)
    assert cli.main(["restart", *flags]) == 1
    assert "does not target" in capsys.readouterr().err


def test_clean_missing_subagent_db_dry_run(capsys):
    assert cli.main(["clean", "--role", "subagent", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "role": "subagent", "dry_run": True, "deleted_tasks": 0, "deleted_audits": 0, "deleted_logs": 0,
    }
    assert not db.get_db_path().exists()


def test_resolve_mount(tmp_path, capsys, monkeypatch):
    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.setattr(
        ax_client, "resolve_mount", lambda path: (0, dict(ok=True, mount_dir=str(tmp_path), target_dir=path))
    )
    assert cli.main(["resolve-mount", "--dir", str(child), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["target_dir"] == str(child)


def test_refresh_unlock_and_build(tmp_path, monkeypatch, capsys):
    host.init_db()
    assert cli.main(["refresh-env"]) == 0
    assert host.get_env_refresh_marker_path().is_file()
    with closing(host.connect_db()) as conn:
        conn.executemany(
            "INSERT INTO workspace_quarantine VALUES (?,?,?,?,?)",
            [(str(tmp_path / name), name, 123, host.utc_now_iso(), "test") for name in ("one", "two")],
        )
        conn.commit()
    assert cli.main(["unlock", str(tmp_path / "one")]) == 0
    assert len(host.list_quarantined_workspaces()) == 1
    assert cli.main(["unlock", "--all"]) == 0
    assert not host.list_quarantined_workspaces()
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda: tmp_path / "built")
    assert cli.main(["build-helper"]) == 0
    assert str(tmp_path / "built") in capsys.readouterr().out


@pytest.mark.parametrize(
    ("command", "module"),
    [
        ("worker", "host.worker"),
        ("daemon", "subagent.daemon"),
        ("host-mcp", "host.mcp_server"),
    ],
)
def test_entrypoints(command, module, monkeypatch):
    monkeypatch.setattr(f"gemini_subagent.{module}.main", lambda: 17)
    assert cli.main([command]) == 17


@pytest.mark.parametrize("prefix", [[], ["--"]])
@pytest.mark.parametrize("flags", [[], ["--vm"], ["--vm-config", "path with spaces.json"]])
def test_subagent_mcp_forwarding(prefix, flags, monkeypatch):
    main = Mock(return_value=17)
    monkeypatch.setattr("gemini_subagent.subagent.mcp_server.main", main)
    monkeypatch.setattr(sys, "argv", ["gemini-subagent", *prefix, "subagent-mcp", *flags])
    assert cli.main() == 17
    main.assert_called_once_with(flags)


@pytest.mark.parametrize(
    "args",
    [
        ["doctor", "--role", "other"],
        ["prepare-pool", "--dir", "."],
        ["pool-status"],
        ["install-service", "--max-concurrent-tasks", "0"],
        ["install-service", "--max-workers", "-1"],
        ["install-service", "--approval-policy", "invalid"],
        ["unlock"],
        ["unlock", "/dir", "--all"],
        ["clean", "--keep-min", "-1"],
    ],
)
def test_invalid_args(args):
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize(
    "raw",
    [b"<?xml version='1.0'?><plist><dict>", plistlib.dumps({"EnvironmentVariables": {"SUBAGENT_ALLOW_DISPATCH": 3}})],
)
def test_bad_daemon_plist_is_diagnostic_only(tmp_path, healthy, raw, monkeypatch, capsys):
    path = tmp_path / "bad.plist"
    monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(path))
    path.write_bytes(raw)
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", code=1)
    assert report["northbound"]["plist_drift"] and report["southbound_host"]["worker_alive"]
    assert cli.main(["install-service", "--no-load"]) == 1
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("agent", ["cursor", "antigravity", "codex"])
def test_config_parent_cannot_redirect_into_gemini_skills(tmp_path, agent):
    banned = tmp_path / ".gemini/skills"
    banned.mkdir(parents=True)
    (tmp_path / cli.CONFIGS[agent]).parent.symlink_to(banned, target_is_directory=True)
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", agent]) == 1
    assert before == snapshot(tmp_path)


def test_doctor_never_repairs_stamped_helper(tmp_path, healthy, capsys, monkeypatch):
    stamp = tmp_path / "helper.sha256"
    stamp.write_text("old")
    info = ax_client.check_helper_binary_readonly()
    monkeypatch.setattr(ax_client, "check_helper_binary_readonly", lambda *a, **kw: dict(info, stale=True))
    monkeypatch.setattr(ax_client, "check_environment", forbidden)
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", code=1)
    assert report["northbound"]["helper_stale"]
    assert report["gemini_app"]["ax_trusted"] is None
    assert report["gemini_app"]["ax_check_error"] == "helper_stale"
    assert snapshot(tmp_path) == before


def test_custom_dir_install_and_doctor_strict_no_drift(tmp_path, healthy, monkeypatch, capsys):
    custom_dir = tmp_path / "custom install"
    plist_path = tmp_path / "LaunchAgents/subagent.plist"
    monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(plist_path))
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(custom_dir))
    monkeypatch.delenv("GEMINI_SUBAGENT_HELPER_BIN", raising=False)
    built_helpers = []

    def fake_build_helper(*, helper_bin=None, helper_src=None):
        built_helpers.append(helper_bin)
        helper_bin.parent.mkdir(parents=True, exist_ok=True)
        helper_bin.write_text("#!/bin/sh\nexit 0\n")
        helper_bin.chmod(0o755)
        return helper_bin

    def fake_build_launcher(identity, *, install_dir, daemon_bin, helper_bin):
        assert install_dir == custom_dir and helper_bin == custom_dir / "gemini-ax-helper"
        bundle = install_dir / "GeminiSubagent.app"
        launcher = bundle / cli.LAUNCHER
        if not launcher.exists():
            launcher.parent.mkdir(parents=True)
            launcher.touch(mode=0o700)
            (bundle / "Contents/Info.plist").write_bytes(cli._launcher_info_plist())

    monkeypatch.setattr(cli, "_build_launcher", fake_build_launcher)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", fake_build_helper)
    assert cli.main(["install-service", "--role", "subagent", "--no-load"]) == 0
    assert (custom_dir / ".gemini-subagent-install").is_file()
    assert (custom_dir / "GeminiSubagent.app/Contents/MacOS/gemini-subagent-launcher").is_file()
    assert built_helpers == [custom_dir / "gemini-ax-helper"]
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["EnvironmentVariables"]["GEMINI_SUBAGENT_INSTALL_DIR"] == str(custom_dir)
    assert plist["EnvironmentVariables"]["GEMINI_SUBAGENT_HELPER_BIN"] == str(custom_dir / "gemini-ax-helper")

    # Unset transient shell env vars and verify doctor --strict has zero plist_drift and honors plist helper path.
    monkeypatch.delenv("GEMINI_SUBAGENT_INSTALL_DIR", raising=False)
    monkeypatch.delenv("GEMINI_SUBAGENT_HELPER_BIN", raising=False)
    seen_helper_args = []

    def inspect_helper(*, helper_bin=None, helper_src=None):
        seen_helper_args.append(helper_bin)
        return dict(
            helper_bin=str(helper_bin),
            exists=True,
            executable=True,
            arch_ok=True,
            stale=False,
            quarantined=False,
        )

    monkeypatch.setattr(ax_client, "check_helper_binary_readonly", inspect_helper)
    capsys.readouterr()
    report = doctor(capsys, "--strict")
    assert report["ready"] and not report["northbound"]["plist_drift"]
    assert report["northbound"]["bundle_ok"]
    assert report["northbound"]["bundle_path"] == str(custom_dir / "GeminiSubagent.app")
    assert report["northbound"]["helper_bin"] == str(custom_dir / "gemini-ax-helper")
    assert seen_helper_args == [custom_dir / "gemini-ax-helper"]

    # Subsequent install-service without env var preserves the custom bundle and never creates default bundle.
    before_bundle = snapshot(custom_dir / "GeminiSubagent.app")
    assert cli.main(["install-service", "--role", "subagent", "--no-load"]) == 0
    assert snapshot(custom_dir / "GeminiSubagent.app") == before_bundle
    assert not (tmp_path / ".local/share/gemini-subagent/GeminiSubagent.app").exists()

    # Removing the launcher binary causes doctor --strict to fail on bundle_ok.
    (custom_dir / "GeminiSubagent.app/Contents/MacOS/gemini-subagent-launcher").unlink()
    capsys.readouterr()
    broken = doctor(capsys, "--strict", code=1)
    assert not broken["northbound"]["bundle_ok"]
    assert any("GeminiSubagent.app" in issue for issue in broken["issues"])


def test_doctor_wal_without_shm(tmp_path, healthy, capsys):
    wal = Path(str(db.get_db_path()) + "-wal")
    shm = Path(str(db.get_db_path()) + "-shm")
    # Force non-empty WAL by opening connection, writing with autocheckpoint=0, copying wal before close.
    with closing(sqlite3.connect(db.get_db_path(), isolation_level=None)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR REPLACE INTO conv_pool (conv_id, mount_dir, status, updated_at) VALUES (?,?,?,?)",
            ("wal-survives", str(healthy), "idle", db.utc_now_iso()),
        )
        conn.execute("COMMIT")
        wal_bytes = wal.read_bytes()
        assert len(wal_bytes) > 32
        db_bytes = db.get_db_path().read_bytes()
        assert b"wal-survives" in wal_bytes and b"wal-survives" not in db_bytes
    # Replace on-disk files with main DB + WAL only (no -shm).
    db.get_db_path().write_bytes(db_bytes)
    wal.write_bytes(wal_bytes)
    wal.chmod(0o600)
    shm.unlink(missing_ok=True)
    assert wal.stat().st_size > 32 and not shm.exists()

    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict")
    assert report["northbound"]["db_ok"] and report["northbound"]["schema_ready"]
    assert report["northbound"]["pool"]["idle"] == 1
    assert snapshot(tmp_path) == before


def test_launchctl_bootstrap_retries_transient_errors(tmp_path, monkeypatch, capsys):
    attempts = []
    delays = []

    def run(argv, **kwargs):
        if argv[0] == "clang":
            Path(argv[-1]).touch(mode=0o700)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["launchctl", "bootstrap"]:
            attempts.append(argv)
            rc = (5, 37)[len(attempts) % 2] if sum(delays) < 8 else 0
            return subprocess.CompletedProcess(argv, rc, "", "transient" if rc else "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda **kw: None)
    monkeypatch.setattr(time, "sleep", delays.append)
    assert cli.main(["install-service", "--role", "subagent"]) == 0
    assert 8 <= sum(delays) <= 10 and len(attempts) == len(delays) + 1

    # Non-transient exit code 1 fails immediately without retrying.
    attempts.clear()

    def run_fail(argv, **kwargs):
        if argv[:2] == ["launchctl", "bootstrap"]:
            attempts.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "fatal")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run_fail)
    assert cli.main(["install-service", "--role", "subagent"]) == 1
    assert len(attempts) == 1
    assert "fatal" in capsys.readouterr().err


def test_cli_includes_binary_compiler_stderr(monkeypatch, capsys):
    def fail():
        raise subprocess.CalledProcessError(1, ["swiftc"], stderr=b"  compile failed\n  bad input\xff\n")

    monkeypatch.setattr(ax_client, "ensure_helper_binary", fail)
    assert cli.main(["build-helper"]) == 1
    assert "compile failed bad input" in capsys.readouterr().err


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_codex_preserves_unicode_separators(tmp_path, separator):
    path = tmp_path / ".codex/config.toml"
    prefix = (
        f"# keep{separator}[mcp_servers.gemini-subagent]\r\n"
        f"note = 'keep{separator}\"\"\"'\r\n"
        f"[other]\r\nvalue = 42\r\n# trailing{separator}\r\n"
    )
    cli._write(path, (prefix + '[mcp_servers.gemini-subagent]\r\ncommand = "old"').encode())
    assert cli.main(["setup-agent", "--agent", "codex"]) == 0
    text = path.read_bytes().decode()
    assert text.startswith(prefix.rstrip("\r\n"))
    assert tomllib.loads(text)["mcp_servers"][cli.NAME]["command"] != "old"


def test_setup_agent_preserves_custom_env_and_multiline_toml(tmp_path, monkeypatch):
    home = tmp_path / "custom_home"
    codex_path = home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text(
        '''developer_instructions = """
Example block that must never be stripped:
[mcp_servers.gemini-subagent]
command = "decoy"
"""
literal_note = \'\'\'
[mcp_servers.gemini-subagent.env]
DECOY = "yes"
\'\'\'

[mcp_servers.gemini-subagent]
command = "old"
args = []

[mcp_servers.gemini-subagent.env]
SUBAGENT_ALLOW_DISPATCH = "0"
SUBAGENT_DEFAULT_MODEL = "gemini-2.5-pro"

[mcp_servers.keep]
command = "keep-bin"
''',
        encoding="utf-8",
    )
    claude_path = home / ".claude.json"
    claude_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "gemini-subagent": {
                        "command": "old",
                        "args": [],
                        "env": {"SUBAGENT_ALLOW_DISPATCH": "0", "CUSTOM_KEY": "preserved"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["setup-agent", "--agent", "all", "--home", str(home)]) == 0
    codex_doc = tomllib.loads(codex_path.read_text(encoding="utf-8"))
    assert "[mcp_servers.gemini-subagent]" in codex_doc["developer_instructions"]
    assert "[mcp_servers.gemini-subagent.env]" in codex_doc["literal_note"]
    assert codex_doc["mcp_servers"]["keep"] == {"command": "keep-bin"}
    codex_env = codex_doc["mcp_servers"]["gemini-subagent"]["env"]
    assert codex_env["SUBAGENT_ALLOW_DISPATCH"] == "0"
    assert codex_env["SUBAGENT_DEFAULT_MODEL"] == "gemini-2.5-pro"

    claude_doc = json.loads(claude_path.read_text(encoding="utf-8"))
    claude_env = claude_doc["mcpServers"]["gemini-subagent"]["env"]
    assert claude_env["SUBAGENT_ALLOW_DISPATCH"] == "0"
    assert claude_env["CUSTOM_KEY"] == "preserved"

    # Fresh Codex config must not start with leading blank lines.
    fresh_home = tmp_path / "fresh_codex"
    assert cli.main(["setup-agent", "--agent", "codex", "--home", str(fresh_home)]) == 0
    assert (fresh_home / ".codex/config.toml").read_text(encoding="utf-8").startswith("[mcp_servers.gemini-subagent]\n")


def test_cli_logs_includes_rotating_subagent_daemon_log(capsys):
    logs_dir = db.get_logs_dir()
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    daemon_log = logs_dir / "subagent_daemon.log"
    daemon_log.write_text("2026-12-27 [gemini-subagent-daemon] INFO started\n", encoding="utf-8")
    daemon_log.chmod(0o600)
    vm_out = logs_dir / "vm.launchd.stdout.log"
    vm_err = logs_dir / "vm.launchd.stderr.log"
    vm_out.write_text("vm stdout ready\n", encoding="utf-8")
    vm_err.write_text("vm stderr note\n", encoding="utf-8")
    vm_out.chmod(0o600)
    vm_err.chmod(0o600)
    assert cli.main(["logs", "--role", "subagent"]) == 0
    out = capsys.readouterr().out
    assert "== subagent_daemon.log ==" in out
    assert "started" in out
    assert "== vm.launchd.stdout.log ==" in out and "vm stdout ready" in out
    assert "== vm.launchd.stderr.log ==" in out and "vm stderr note" in out


def test_doctor_fail_closed_quarantine(tmp_path, healthy, capsys, monkeypatch):
    # 1. Corrupt bus.db must never fall back to host_state.json, even under --role subagent.
    bus_db = host.get_db_path()
    bus_db.write_bytes(b"corrupt sqlite")
    host.write_host_state({**host.read_host_state(), "quarantined_workspaces": []})
    before = snapshot(tmp_path)
    for role in ("subagent", "all", "host"):
        report = doctor(capsys, "--role", role, "--strict", code=1)
        assert report["southbound_host"]["quarantined_workspaces"] is None
        assert report["allowlist_intersection"]["effective_dispatch_roots"] == []
        assert report["security"]["dual_allowlist_ok"] is False
        assert not report["ready"]
        assert "Host workspace quarantine status unavailable" in report["issues"]
    assert snapshot(tmp_path) == before

    # 2. Missing bus.db falls back to host_state.json with strict fail-closed validation.
    for suffix in ("", "-wal", "-shm"):
        Path(str(bus_db) + suffix).unlink(missing_ok=True)
    for bad in (None, [{"workspace_key": "/a\0b"}]):
        host.write_host_state({**host.read_host_state(), "quarantined_workspaces": bad})
        report = doctor(capsys, "--role", "subagent", "--strict", code=1)
        assert report["southbound_host"]["quarantined_workspaces"] is None
        assert report["allowlist_intersection"]["effective_dispatch_roots"] == []
        assert report["security"]["dual_allowlist_ok"] is False
        assert not report["ready"]
        assert "Host workspace quarantine status unavailable" in report["issues"]

    # Valid fallback list works when bus.db is missing.
    host.write_host_state({**host.read_host_state(), "quarantined_workspaces": [{"workspace_key": str(healthy)}]})
    blocked = doctor(capsys, "--role", "subagent", "--strict")
    assert blocked["southbound_host"]["quarantined_workspaces"] == [{"workspace_key": str(healthy)}]
    assert blocked["security"]["dual_allowlist_ok"] is False
    host.write_host_state({**host.read_host_state(), "quarantined_workspaces": []})
    clean = doctor(capsys, "--role", "subagent", "--strict")
    assert clean["ready"] and clean["security"]["dual_allowlist_ok"] is True

    # 3. Symlinked GEMINI_BUS_DIR must fail closed rather than looking like a missing bus.db.
    real_bus = tmp_path / "real_bus"
    real_bus.mkdir()
    link_bus = tmp_path / "link_bus"
    link_bus.symlink_to(real_bus)
    monkeypatch.setenv("GEMINI_BUS_DIR", str(link_bus))
    sym_report = doctor(capsys, "--role", "subagent", "--strict", code=1)
    assert sym_report["southbound_host"]["quarantined_workspaces"] is None
    assert sym_report["security"]["dual_allowlist_ok"] is False
    assert "Host workspace quarantine status unavailable" in sym_report["issues"]

    # 4. NULL workspace_key row inside workspace_quarantine fails closed.
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "bus_null"))
    host.init_db()
    host.write_host_state(
        {**(host.read_host_state() or {}), "heartbeat_at": host.utc_now_iso(), "allowed_roots": [str(healthy)]}
    )
    with closing(host.connect_db()) as conn:
        conn.execute(
            "INSERT INTO workspace_quarantine (workspace_key, task_id, pgid, quarantined_at, reason) VALUES (NULL, 't1', 1, ?, 'bad')",
            (host.utc_now_iso(),),
        )
        conn.commit()
    null_report = doctor(capsys, "--role", "subagent", "--strict", code=1)
    assert null_report["southbound_host"]["quarantined_workspaces"] is None
    assert null_report["security"]["dual_allowlist_ok"] is False
    assert "Host workspace quarantine status unavailable" in null_report["issues"]


def test_cli_logs_rejects_symlinked_bus_and_logs_dir(tmp_path, monkeypatch, capsys):
    real_bus = tmp_path / "real_bus"
    (real_bus / "logs").mkdir(parents=True)
    (real_bus / "logs/worker.log").write_text("secret\n", encoding="utf-8")
    (real_bus / "logs/task_1_deadbeef.log").write_text("task secret\n", encoding="utf-8")
    link_bus = tmp_path / "link_bus"
    link_bus.symlink_to(real_bus)
    monkeypatch.setenv("GEMINI_BUS_DIR", str(link_bus))
    assert cli.main(["logs", "--role", "host"]) == 1
    assert "symlinked bus directory" in capsys.readouterr().err
    assert cli.main(["logs", "--role", "host", "task_1_deadbeef"]) == 1
    assert "symlinked bus directory" in capsys.readouterr().err

    normal_bus = tmp_path / "normal_bus"
    normal_bus.mkdir()
    (normal_bus / "logs").symlink_to(real_bus / "logs")
    monkeypatch.setenv("GEMINI_BUS_DIR", str(normal_bus))
    assert cli.main(["logs", "--role", "host"]) == 1
    assert "symlinked logs directory" in capsys.readouterr().err
    assert cli.main(["logs", "--role", "host", "task_1_deadbeef"]) == 1
    assert "symlinked logs directory" in capsys.readouterr().err

    # Symlinked log file inside a normal logs directory (including dangling) is rejected.
    file_bus = tmp_path / "file_bus"
    (file_bus / "logs").mkdir(parents=True)
    (file_bus / "logs/worker.log").symlink_to(tmp_path / "missing_target")
    monkeypatch.setenv("GEMINI_BUS_DIR", str(file_bus))
    assert cli.main(["logs", "--role", "host"]) == 1


@pytest.mark.parametrize("role", ["subagent", "host"])
@pytest.mark.parametrize("kind", ["missing_label", "other_label", "directory", "symlink", "parent_symlink", "ancestor_symlink"])
def test_install_service_rejects_unsafe_plist_target(tmp_path, monkeypatch, role, kind):
    env_key = "GEMINI_BUS_PLIST_PATH" if role == "host" else "SUBAGENT_PLIST_PATH"
    if kind == "parent_symlink":
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        link_dir = tmp_path / "link_dir"
        link_dir.symlink_to(real_dir)
        path = link_dir / "target.plist"
    elif kind == "ancestor_symlink":
        real_dir = tmp_path / "real_anc"
        (real_dir / "sub").mkdir(parents=True)
        link_dir = tmp_path / "link_anc"
        link_dir.symlink_to(real_dir)
        path = link_dir / "sub/target.plist"
    else:
        path = tmp_path / "target.plist"
        if kind == "missing_label":
            path.write_bytes(plistlib.dumps({}))
        elif kind == "other_label":
            path.write_bytes(plistlib.dumps({"Label": "com.other.service"}))
        elif kind == "directory":
            path.mkdir()
        elif kind == "symlink":
            path.symlink_to(tmp_path / "other.plist")
    monkeypatch.setenv(env_key, str(path))
    monkeypatch.setattr(cli, "_build_launcher", forbidden)
    before = snapshot(tmp_path)
    assert cli.main(["install-service", "--role", role, "--no-load"]) == 1
    assert snapshot(tmp_path) == before


def test_setup_agent_vm_config_validation_and_toml_del_escape(tmp_path, capsys):
    home = tmp_path / "home"
    home.mkdir()
    existing_dir = tmp_path / "a_dir"
    existing_dir.mkdir()
    real_cfg = tmp_path / "real_vm.json"
    real_cfg.write_text("{}", encoding="utf-8")
    link_cfg = tmp_path / "link_vm.json"
    link_cfg.symlink_to(real_cfg)

    before = snapshot(tmp_path)
    for bad in ("", "   ", "bad\npath.json", "bad\tpath.json", "bad\x7fpath.json", str(existing_dir), str(link_cfg)):
        assert cli.main(["setup-agent", "--agent", "all", "--home", str(home), "--vm-config", bad]) == 1
        assert capsys.readouterr().err
    # No agent config (not even antigravity) may be touched on validation failure.
    assert snapshot(tmp_path) == before

    # Codex TOML serializer escapes \x7f (DEL) cleanly when preserving custom env values.
    codex_path = home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text(
        '[mcp_servers.gemini-subagent]\ncommand = "old"\nargs = []\n'
        '[mcp_servers.gemini-subagent.env]\nDEL_VAL = "a\\u007fb"\n"key\\u007f" = "v\\u007f"\n',
        encoding="utf-8",
    )
    assert cli.main(["setup-agent", "--agent", "codex", "--home", str(home)]) == 0
    raw_toml = codex_path.read_text(encoding="utf-8")
    assert "\x7f" not in raw_toml and "\\u007f" in raw_toml
    parsed = tomllib.loads(raw_toml)
    env_tbl = parsed["mcp_servers"]["gemini-subagent"]["env"]
    assert env_tbl["DEL_VAL"] == "a\x7fb" and env_tbl["key\x7f"] == "v\x7f"


@pytest.mark.parametrize("relative", (*SHARED_PATHS, ".config", ".config/gemini-subagent", ".codex", ".agents/skills"))
def test_mark_install_dir_rejects_shared_and_bus_paths(tmp_path, monkeypatch, relative):
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "custom/data"))
    target = tmp_path / relative
    target.mkdir(parents=True)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="Unsafe installation directory"):
        cli._mark_install_dir(target)
    assert snapshot(tmp_path) == before


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS case and normalization aliases")
@pytest.mark.parametrize("relative", APFS_PATHS)
def test_mark_install_dir_rejects_apfs_aliases(tmp_path, monkeypatch, relative):
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "CAFE\u0301/data"))
    target = tmp_path / relative
    target.mkdir(parents=True)
    with pytest.raises(ValueError, match="Unsafe installation directory"):
        cli._mark_install_dir(target)
    assert not list(target.iterdir())


def test_pyproject_wheel_packaging_includes_skill_and_native_assets():
    pyproject = tomllib.loads((cli.PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["force-include"]["skills/gemini-subagent/SKILL.md"] == "gemini_subagent/skills/gemini-subagent/SKILL.md"
    artifacts = set(wheel["artifacts"])
    assert {
        "src/gemini_subagent/subagent/native/ax_confirm.swift",
        "src/gemini_subagent/subagent/native/ax_core.swift",
        "src/gemini_subagent/subagent/native/ax_helper.swift",
        "src/gemini_subagent/subagent/native/ax_ui.swift",
        "src/gemini_subagent/subagent/native/launcher.c",
        "src/gemini_subagent/subagent/daemon.plist.example",
        "src/gemini_subagent/host/worker.plist.example",
    } <= artifacts


@pytest.mark.parametrize("alive", [True, False])
def test_doctor_plan_a_never_requires_idle_slots(healthy, capsys, alive):
    state = db.read_daemon_state()
    state["allow_fresh_conversation"] = False
    if not alive:
        state["heartbeat_at"] = "2020-01-01T00:00:00Z"
    db.write_daemon_state(state)
    report = doctor(capsys)
    assert report["northbound"]["allow_fresh_conversation"] is True
    assert not any("pool" in hint.lower() for hint in report["hints"])


def test_read_plist_and_doctor_do_not_hang_on_fifo_or_oversized(tmp_path, healthy, monkeypatch, capsys):
    fifo = tmp_path / "daemon.plist"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(OSError):
        cli._read_plist(fifo)

    monkeypatch.setenv("SUBAGENT_PLIST_PATH", str(fifo))
    before = snapshot(tmp_path)
    report = doctor(capsys, "--strict", code=1)
    assert report["ok"] is True and report["ready"] is False
    assert report["northbound"]["plist_exists"] is False
    assert report["northbound"]["plist_drift"] is True
    assert "Daemon LaunchAgent plist drift" in report["issues"]
    assert snapshot(tmp_path) == before

    oversized = tmp_path / "oversized.plist"
    oversized.write_bytes(b"x" * (2 * 1024 * 1024 + 16))
    with pytest.raises(ValueError, match="Invalid plist"):
        cli._read_plist(oversized)


@pytest.mark.parametrize("bad_value", [None, False, 0, 1, "true", "false", "0", []])
def test_doctor_strict_allow_host_commands_boolean(healthy, capsys, bad_value):
    state = host.read_host_state()
    state["allow_host_commands"] = bad_value
    host.write_host_state(state)
    report = doctor(capsys, "--role", "host", "--strict", code=1)
    assert report["security"]["host_commands_enabled"] is False
    assert report["ready"] is False
    assert "Host commands disabled" in report["issues"]


def test_doctor_omitted_allow_host_commands_defaults_enabled(healthy, capsys):
    state = host.read_host_state()
    state.pop("allow_host_commands", None)
    host.write_host_state(state)
    report = doctor(capsys, "--role", "host", "--strict")
    assert report["security"]["host_commands_enabled"] is True
    assert report["ready"] is True
    assert "Host commands disabled" not in report["issues"]


@pytest.mark.parametrize("identity", ["-", "Local Cert", ""])
def test_install_service_rejects_codesign_identity_for_host(tmp_path, capsys, identity):
    before = snapshot(tmp_path)
    assert cli.main(["install-service", "--role", "host", "--no-load", "--codesign-identity", identity]) == 1
    assert "--codesign-identity" in capsys.readouterr().err
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "name",
    ["subagent.db-wal", "subagent.db-shm", "subagent.db-journal", "ax_check.request", "logs/sub_1_12345678.log"],
)
def test_state_mode_verifies_sidecars_sentinels_and_logs(tmp_path, healthy, capsys, name):
    state_dir = db.get_state_dir()
    target = state_dir / name
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.parent.chmod(0o700)
    target.write_bytes(b"data")
    target.chmod(0o600)
    assert cli._state_mode(state_dir) == ("0o700", True)

    target.chmod(0o644)
    assert cli._state_mode(state_dir) == ("0o700", False)
    report = doctor(capsys, "--role", "subagent", "--strict", code=1)
    assert report["security"]["state_perms_ok"] is False
    assert "Unsafe or missing subagent state permissions" in report["issues"]

    target.chmod(0o600)
    link = tmp_path / "hardlink"
    os.link(target, link)
    try:
        assert cli._state_mode(state_dir) == ("0o700", False)
    finally:
        link.unlink()
    assert cli._state_mode(state_dir) == ("0o700", True)


def test_state_mode_rejects_non_dir_logs_subdir_and_foreign_uid(tmp_path, monkeypatch):
    state_dir = tmp_path / "priv_state"
    state_dir.mkdir(mode=0o700)
    assert cli._state_mode(state_dir) == ("0o700", True)

    # logs as regular file with mode 0700 must fail S_ISDIR check.
    logs = state_dir / "logs"
    logs.write_bytes(b"not a dir")
    logs.chmod(0o700)
    assert cli._state_mode(state_dir) == ("0o700", False)

    # logs as symlink must fail.
    real_logs = tmp_path / "real_logs"
    real_logs.mkdir(mode=0o700)
    logs.unlink()
    logs.symlink_to(real_logs)
    assert cli._state_mode(state_dir) == ("0o700", False)

    # logs as directory with non-regular entry (subdirectory) must fail.
    logs.unlink()
    logs.mkdir(mode=0o700)
    (logs / "nested").mkdir(mode=0o700)
    assert cli._state_mode(state_dir) == ("0o700", False)
    (logs / "nested").rmdir()
    assert cli._state_mode(state_dir) == ("0o700", True)

    # Foreign st_uid must fail.
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    assert cli._state_mode(state_dir) == ("0o700", False)


def test_doctor_surfaces_gemini_ui_warning_hint(healthy, capsys):
    state = db.read_daemon_state()
    state["ax_check"]["main_window_ready"] = True
    state["ax_check"]["sidebar_ready"] = False
    state["ax_check"]["ui_warning"] = "sidebar_unreadable"
    db.write_daemon_state(state)

    report = doctor(capsys, "--role", "subagent", "--strict", code=0)
    assert report["gemini_app"]["main_window_ready"] is True
    assert report["gemini_app"]["sidebar_ready"] is False
    assert report["gemini_app"]["ui_warning"] == "sidebar_unreadable"
    assert "Gemini.app UI warning: sidebar_unreadable" in report["hints"]


@pytest.mark.parametrize("kind", ["dangling_inside", "dangling_outside", "stale_outside"])
def test_setup_codex_repairs_dangling_and_external_symlink(tmp_path, kind):
    home = tmp_path / "home"
    skills_dir = home / ".codex/skills"
    skills_dir.mkdir(parents=True)
    link = skills_dir / cli.NAME
    external_dir = tmp_path / "external_skill"
    sentinel = external_dir / "keep.txt"
    if kind == "dangling_inside":
        target = home / "missing_skill"
    elif kind == "dangling_outside":
        target = tmp_path / "missing_external_skill"
    else:
        external_dir.mkdir()
        sentinel.write_text("do not touch", encoding="utf-8")
        target = external_dir
    link.symlink_to(target, target_is_directory=True)

    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", "codex", "--home", str(home), "--dry-run"]) == 0
    assert snapshot(tmp_path) == before

    assert cli.main(["setup-agent", "--agent", "codex", "--home", str(home)]) == 0
    shared = home / ".agents/skills" / cli.NAME
    assert link.is_symlink() and link.resolve() == shared.resolve()
    assert (shared / "SKILL.md").is_file()
    if kind == "stale_outside":
        assert sentinel.read_text(encoding="utf-8") == "do not touch"


def test_setup_codex_rejects_redirected_skills_parent_outside_home(tmp_path):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    outside = tmp_path / "outside_skills"
    outside.mkdir()
    (home / ".codex/skills").symlink_to(outside, target_is_directory=True)
    before = snapshot(tmp_path)
    assert cli.main(["setup-agent", "--agent", "codex", "--home", str(home)]) == 1
    assert snapshot(tmp_path) == before


def test_status_deduplicates_task_ids_preserving_order(tmp_path, vm_config, monkeypatch, capsys):
    db.init_db()
    host.init_db()
    first, second = [db.enqueue_subagent_task(prompt, str(tmp_path))[0]["id"] for prompt in ("first", "second")]
    cmd = host.enqueue_command("echo hi", str(tmp_path), workspace_key=str(tmp_path))[0]["id"]

    # Local status --json deduplicates repeated --task-id values in first-seen order.
    assert cli.main([
        "status", "--role", "subagent", "--json",
        "--task-id", second, "--task-id", first, "--task-id", second, "--task-id", first,
    ]) == 0
    sub_tasks = json.loads(capsys.readouterr().out)["tasks"]
    assert [task["id"] for task in sub_tasks] == [second, first]

    assert cli.main([
        "status", "--role", "all", "--json",
        "--task-id", second, "--task-id", cmd, "--task-id", first, "--task-id", second, "--task-id", cmd,
    ]) == 0
    roles = json.loads(capsys.readouterr().out)["roles"]
    assert [task["id"] for task in roles["subagent"]["tasks"]] == [second, first]
    assert [task["id"] for task in roles["host"]["tasks"]] == [cmd]

    # VM status forwards deduplicated --task-id flags in first-seen order.
    payload = {"roles": {"subagent": {"tasks": [{"id": second}, {"id": first}]}, "host": {"tasks": [{"id": cmd}]}}}
    remote = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""))
    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    assert cli.main([
        "status", "--vm", "--role", "all", "--json",
        "--task-id", second, "--task-id", cmd, "--task-id", first, "--task-id", second, "--task-id", cmd,
    ]) == 0
    remote.assert_called_once_with(
        vm_config,
        [
            "status", "--role", "all", "--limit", "10", "--json",
            "--task-id", second, "--task-id", cmd, "--task-id", first,
        ],
    )
    capsys.readouterr()

    # Invalid ID after a duplicate still fails validation before any remote call.
    assert cli.main(["status", "--vm", "--json", "--task-id", first, "--task-id", first, "--task-id", "bad"]) == 1
    assert "task ID" in json.loads(capsys.readouterr().out)["error"]
    assert remote.call_count == 1


def test_doctor_subagent_strict_passes_when_host_bus_absent(tmp_path, healthy, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "absent_bus"))
    before = snapshot(tmp_path)
    report = doctor(capsys, "--role", "subagent", "--strict")
    assert report["ok"] is True and report["ready"] is True
    assert report["issues"] == []
    assert report["southbound_host"]["quarantined_workspaces"] == []
    assert snapshot(tmp_path) == before


def test_wait_reconciles_late_done_while_readonly_status_and_doctor_do_not(tmp_path, healthy, wait_clock, monkeypatch, capsys):
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    project = healthy
    tid = db.enqueue_subagent_task("late done", str(project))[0]["id"]
    db.complete_subagent_task(tid, "timed_out", exit_code=124, error="timeout")
    cancelled_id = db.enqueue_subagent_task("cancelled", str(project))[0]["id"]
    db.request_cancel_subagent_task(cancelled_id)
    for task_id in (tid, cancelled_id):
        p = project / ".gemini-task" / task_id / "result.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("complete output\nDONE\n", encoding="utf-8")

    # Plain status and doctor --read-only never reconcile or mutate the DB.
    assert cli.main(["status", "--role", "subagent", "--json", "--task-id", tid]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"][0]["status"] == "timed_out"
    doctor(capsys, "--role", "subagent", "--read-only")
    assert db.get_subagent_task(tid)["status"] == "timed_out"

    # Local wait reconciles timed_out with stable DONE, while keeping cancelled untouched.
    assert cli.main(["wait", "--json", tid, cancelled_id]) == 0
    wait_out = json.loads(capsys.readouterr().out)
    assert wait_out["ok"] is True
    assert wait_out["tasks"][tid]["status"] == "done" and wait_out["tasks"][tid].get("reconciled") is True
    assert wait_out["tasks"][cancelled_id]["status"] == "cancelled" and "reconciled" not in wait_out["tasks"][cancelled_id]
    assert db.get_subagent_task(tid)["status"] == "done"


def test_doctor_and_vm_doctor_expose_landmarks_without_changing_readiness(tmp_path, healthy, vm_config, monkeypatch, capsys):
    marks = {"sidebar_list": {"found": True, "count": 3}, "input_field": {"found": True, "count": 1}}
    state = db.read_daemon_state() or {}
    ax_check = dict(state.get("ax_check") or {})
    ax_check["landmarks"] = marks
    db.write_daemon_state({**state, "ax_check": ax_check})

    rep = doctor(capsys, "--role", "subagent", "--strict")
    assert rep["ok"] is True and rep["ready"] is True
    assert rep["gemini_app"]["landmarks"] == marks

    mount = vm_config.mounts[0]
    guest = {
        "ok": True,
        "ready": True,
        "allowlist_intersection": {"effective_dispatch_roots": [mount.guest_path]},
        "gemini_app": {"connected_folders": [mount.guest_path], "landmarks": marks},
    }
    monkeypatch.setattr(vm_bridge, "resolve_vm_ip", lambda config: "192.0.2.1")
    monkeypatch.setattr(
        vm_bridge,
        "run_remote_cli",
        Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(guest), "")),
    )
    assert cli.main(["vm-doctor", "--config", "~/vm.json", "--strict", "--json"]) == 0
    vm_rep = json.loads(capsys.readouterr().out)
    assert vm_rep["ok"] is True and vm_rep["ready"] is True
    assert vm_rep["guest_doctor"]["gemini_app"]["landmarks"] == marks


def test_cli_status_and_wait_attach_safe_result_bytes_and_reconcile_failed_ui_tasks(
    tmp_path, healthy, wait_clock, monkeypatch, capsys
):
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    project = healthy
    # 1. Active running task shows growing O(1) result_bytes in status --json and wait --json.
    running_id = db.enqueue_subagent_task("active", str(project))[0]["id"]
    with db._transaction(None) as conn:
        conn.execute("UPDATE subagent_tasks SET status='running' WHERE id=?", (running_id,))
    run_result = project / ".gemini-task" / running_id / "result.md"
    run_result.parent.mkdir(parents=True, exist_ok=True)
    run_result.write_bytes(b"progress 1\n")

    assert cli.main(["status", "--role", "subagent", "--json", "--task-id", running_id]) == 0
    row1 = json.loads(capsys.readouterr().out)["tasks"][0]
    assert row1["result_bytes"] == len(b"progress 1\n")
    assert "result_has_done" not in row1 and "file_truncated" not in row1

    # Symlinked and hardlinked result.md are safely ignored; oversized sets file_truncated without result_bytes.
    sym_id = db.enqueue_subagent_task("sym", str(project))[0]["id"]
    hl_id = db.enqueue_subagent_task("hl", str(project))[0]["id"]
    big_id = db.enqueue_subagent_task("big", str(project))[0]["id"]
    target = tmp_path / "secret.md"
    target.write_bytes(b"secret")
    for tid_k, mode in ((sym_id, "sym"), (hl_id, "hl"), (big_id, "big")):
        p = project / ".gemini-task" / tid_k / "result.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        if mode == "sym":
            p.symlink_to(target)
        elif mode == "hl":
            os.link(target, p)
        else:
            p.write_bytes(b"x" * (db.MAX_RESULT_BYTES + 1))
    assert cli.main(["status", "--role", "subagent", "--json", "--task-id", sym_id, "--task-id", hl_id, "--task-id", big_id]) == 0
    safety_by_id = {row["id"]: row for row in json.loads(capsys.readouterr().out)["tasks"]}
    for tid_k in (sym_id, hl_id):
        assert "result_bytes" not in safety_by_id[tid_k]
        assert "file_truncated" not in safety_by_id[tid_k]
        assert "result_has_done" not in safety_by_id[tid_k]
    assert "result_bytes" not in safety_by_id[big_id]
    assert safety_by_id[big_id]["file_truncated"] is True
    assert "result_has_done" not in safety_by_id[big_id]

    # 2. status --reconcile promotes failed(ax_invoked_at!=NULL) and failed(17), skips failed(15) & pre-UI failed.
    ui_fail = db.enqueue_subagent_task("ui fail", str(project))[0]["id"]
    attn_fail = db.enqueue_subagent_task("attn fail", str(project))[0]["id"]
    big_fail = db.enqueue_subagent_task("big fail", str(project))[0]["id"]
    pre_fail = db.enqueue_subagent_task("pre fail", str(project))[0]["id"]
    with db._transaction(None) as conn:
        conn.execute("UPDATE subagent_tasks SET status='failed', exit_code=13, ax_invoked_at=? WHERE id=?", (db.utc_now_iso(), ui_fail))
        conn.execute("UPDATE subagent_tasks SET status='failed', exit_code=17 WHERE id=?", (attn_fail,))
        conn.execute("UPDATE subagent_tasks SET status='failed', exit_code=15, ax_invoked_at=? WHERE id=?", (db.utc_now_iso(), big_fail))
        conn.execute("UPDATE subagent_tasks SET status='failed', exit_code=13, ax_invoked_at=NULL WHERE id=?", (pre_fail,))
    for tid_k in (ui_fail, attn_fail, big_fail, pre_fail):
        p = project / ".gemini-task" / tid_k / "result.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("finished\nDONE\n", encoding="utf-8")

    assert cli.main([
        "status", "--role", "subagent", "--json", "--reconcile",
        "--task-id", ui_fail, "--task-id", attn_fail, "--task-id", big_fail, "--task-id", pre_fail,
    ]) == 0
    by_id = {row["id"]: row for row in json.loads(capsys.readouterr().out)["tasks"]}
    assert by_id[ui_fail]["status"] == "done" and by_id[ui_fail].get("reconciled") is True
    assert "result_bytes" not in by_id[ui_fail] and "result_has_done" not in by_id[ui_fail]
    assert by_id[attn_fail]["status"] == "done" and by_id[attn_fail].get("reconciled") is True
    assert "result_bytes" not in by_id[attn_fail] and "result_has_done" not in by_id[attn_fail]
    assert by_id[big_fail]["status"] == "failed" and by_id[big_fail]["result_bytes"] == len(b"finished\nDONE\n")
    assert by_id[big_fail]["result_has_done"] is True
    assert by_id[pre_fail]["status"] == "failed" and by_id[pre_fail]["result_bytes"] == len(b"finished\nDONE\n")
    assert by_id[pre_fail]["result_has_done"] is True


def test_cli_status_and_wait_attach_tail_result_has_done(tmp_path, healthy, wait_clock, monkeypatch, capsys):
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    project = healthy

    def _make_task(label, status, payload, *, cancel_requested=0):
        tid = db.enqueue_subagent_task(label, str(project))[0]["id"]
        with db._transaction(None) as conn:
            conn.execute(
                "UPDATE subagent_tasks SET status=?, cancel_requested=? WHERE id=?",
                (status, cancel_requested, tid),
            )
        p = project / ".gemini-task" / tid / "result.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
        return tid

    running_id = _make_task("running", "running", b"working...\nDONE\n")
    done_id = _make_task("done", "done", b"complete\nDONE\n")
    to_no_done = _make_task("timed out incomplete", "timed_out", b"partial body\n")
    fail_no_done = _make_task("failed long tail", "failed", b"a" * 5000 + b"DONE")
    cancel_done = _make_task("cancelled done", "cancelled", b"body\n" * 1000 + b"DONE\n", cancel_requested=1)
    cancel_bom_done = _make_task("cancelled bom done", "cancelled", b"\xef\xbb\xbfDONE\n", cancel_requested=1)
    to_big = _make_task("timed out oversized", "timed_out", b"x" * db.MAX_RESULT_BYTES + b"\nDONE\n")

    assert db.check_result_done(project, cancel_bom_done)[0] is True

    all_ids = [running_id, done_id, to_no_done, fail_no_done, cancel_done, cancel_bom_done, to_big]
    args = ["status", "--role", "subagent", "--json"]
    for tid in all_ids:
        args.extend(["--task-id", tid])
    assert cli.main(args) == 0
    st = {row["id"]: row for row in json.loads(capsys.readouterr().out)["tasks"]}

    assert st[running_id]["result_bytes"] == len(b"working...\nDONE\n")
    assert "result_has_done" not in st[running_id] and "file_truncated" not in st[running_id]

    assert "result_bytes" not in st[done_id] and "result_has_done" not in st[done_id] and "file_truncated" not in st[done_id]

    assert st[to_no_done]["result_bytes"] == len(b"partial body\n") and st[to_no_done]["result_has_done"] is False
    assert st[fail_no_done]["result_bytes"] == 5004 and st[fail_no_done]["result_has_done"] is False
    assert st[cancel_done]["result_bytes"] == len(b"body\n" * 1000 + b"DONE\n") and st[cancel_done]["result_has_done"] is True
    assert st[cancel_bom_done]["result_bytes"] == len(b"\xef\xbb\xbfDONE\n") and st[cancel_bom_done]["result_has_done"] is True
    assert "result_bytes" not in st[to_big] and st[to_big]["file_truncated"] is True and st[to_big]["result_has_done"] is False

    # wait --json on terminal tasks (all non-reconcilable or already done) returns identical progress metadata.
    terminal_ids = [done_id, to_no_done, fail_no_done, cancel_done, cancel_bom_done, to_big]
    assert cli.main(["wait", "--json", "--timeout", "2", "--interval", "1", *terminal_ids]) == 0
    wt = json.loads(capsys.readouterr().out)["tasks"]
    assert "result_bytes" not in wt[done_id] and "result_has_done" not in wt[done_id] and "file_truncated" not in wt[done_id]
    assert wt[to_no_done]["result_bytes"] == len(b"partial body\n") and wt[to_no_done]["result_has_done"] is False
    assert wt[fail_no_done]["result_bytes"] == 5004 and wt[fail_no_done]["result_has_done"] is False
    assert wt[cancel_done]["result_bytes"] == len(b"body\n" * 1000 + b"DONE\n") and wt[cancel_done]["result_has_done"] is True
    assert wt[cancel_bom_done]["result_bytes"] == len(b"\xef\xbb\xbfDONE\n") and wt[cancel_bom_done]["result_has_done"] is True
    assert "result_bytes" not in wt[to_big] and wt[to_big]["file_truncated"] is True and wt[to_big]["result_has_done"] is False

    # wait --json timing out on a running task includes result_bytes only (no result_has_done).
    assert cli.main(["wait", "--json", "--timeout", "2", "--interval", "1", running_id]) == 1
    wt_run = json.loads(capsys.readouterr().out)["tasks"][running_id]
    assert wt_run["result_bytes"] == len(b"working...\nDONE\n")
    assert "result_has_done" not in wt_run and "file_truncated" not in wt_run


def test_cli_dispatch_cancel_and_event_logs_local(tmp_path, healthy, monkeypatch, capsys):
    from gemini_subagent.subagent import mcp_server as sub_mcp

    project = healthy
    monkeypatch.setattr(
        sub_mcp,
        "_probe",
        lambda cwd: {"ok": True, "mount_dir": str(project), "connected_folders": [str(project)]},
    )

    # 1. Dispatch via --prompt-file - (stdin) with file-only options.
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Review parser\nCheck edge cases\n"), encoding="utf-8"))
    assert cli.main([
        "dispatch", "--cwd", str(project), "--prompt-file", "-", "--request-id", "req-cli-1",
        "--no-host-commands", "--tool-approval-mode", "deny", "--timeout-minutes", "20", "--json",
    ]) == 0
    queued = json.loads(capsys.readouterr().out)
    tid = queued["task_id"]
    assert queued["status"] == "pending" and queued["cwd"] == str(project)
    row = db.get_subagent_task(tid)
    assert row["prompt"] == "Review parser\nCheck edge cases\n" and row["host_commands"] == 0 and row["timeout_seconds"] == 1200

    # 2. Deduplicated replay even after task failed still exits 0 (matches MCP isError=False).
    db.complete_subagent_task(tid, "failed", exit_code=16, error="Continue limit reached without DONE")
    monkeypatch.setattr(sys, "stdin", io.StringIO("Review parser\nCheck edge cases\n"))
    assert cli.main([
        "dispatch", "--cwd", str(project), "--prompt-file", "-", "--request-id", "req-cli-1",
        "--no-host-commands", "--tool-approval-mode", "deny", "--timeout-minutes", "20", "--json",
    ]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["deduplicated"] is True and replay["status"] == "failed" and replay["error"]

    # 3. Conflicting request_id fails with exit 1 and structured error.
    assert cli.main([
        "dispatch", "--cwd", str(project), "--prompt", "Different prompt", "--request-id", "req-cli-1",
        "--no-host-commands", "--json",
    ]) == 1
    conflict = json.loads(capsys.readouterr().out)
    assert conflict["error"] == "request_id_conflict" and conflict["existing_task_id"] == tid

    # 4. File prompt + validation errors (oversized, invalid UTF-8, blank, NUL, timeout out of range).
    brief = tmp_path / "brief.md"
    brief.write_text("Followup title\nDo work\n", encoding="utf-8")
    assert cli.main(["dispatch", "--cwd", str(project), "--prompt-file", str(brief), "--no-host-commands", "--json"]) == 0
    tid2 = json.loads(capsys.readouterr().out)["task_id"]
    assert tid2 != tid

    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe")
    oversized = tmp_path / "big.md"
    oversized.write_bytes(b"a" * (db.MAX_PROMPT_BYTES + 1))
    for bad_args in (
        ["dispatch", "--cwd", str(project), "--prompt-file", str(bad_utf8), "--json"],
        ["dispatch", "--cwd", str(project), "--prompt-file", str(oversized), "--json"],
        ["dispatch", "--cwd", str(project), "--prompt", "   ", "--json"],
        ["dispatch", "--cwd", str(project), "--prompt", "bad\x00prompt", "--json"],
        ["dispatch", "--cwd", str(project), "--prompt", "ok", "--timeout-minutes", "121", "--json"],
    ):
        assert cli.main(bad_args) == 1
        assert json.loads(capsys.readouterr().out).get("error")

    # 5. logs --source log reads per-task event log; default reads result.md.
    db.append_task_log(tid2, "dispatched", "submitted cleanly", data={"mode": "fresh"})
    assert cli.main(["logs", "--role", "subagent", "--source", "log", tid2]) == 0
    log_out = capsys.readouterr().out
    assert "[dispatched]" in log_out and "submitted cleanly" in log_out
    assert cli.main(["logs", "--role", "subagent", tid2]) == 0
    assert "No result yet" in capsys.readouterr().out

    # 6. cancel active task & unknown task.
    assert cli.main(["cancel", tid2, "--json"]) == 0
    cancelled = json.loads(capsys.readouterr().out)
    assert cancelled["task_id"] == tid2 and cancelled["cancelled"] is True
    assert cli.main(["cancel", "sub_0_00000000", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "task_not_found"


def test_cli_dispatch_cancel_and_event_logs_vm(tmp_path, vm_config, monkeypatch, capsys):
    cfg_path = tmp_path / "vm.json"
    root = Path(vm_config.mounts[0].host_path)
    host_dir = root / "子目录"
    guest_dir = "/Volumes/Shared Projects/子目录"
    calls = []

    def remote(config, cli_args, *, input_text=None, env_forward=None, **kwargs):
        calls.append((cli_args, input_text, env_forward))
        if cli_args[0] == "dispatch":
            body = {
                "task_id": "sub_1_abcdef12",
                "status": "pending",
                "cwd": guest_dir,
                "result_path": f"{guest_dir}/.gemini-task/sub_1_abcdef12/result.md",
            }
            return subprocess.CompletedProcess([], 0, json.dumps(body) + "\n", "")
        if cli_args[0] == "cancel":
            body = {"task_id": "sub_1_abcdef12", "cancelled": True, "status": "cancelled"}
            return subprocess.CompletedProcess([], 0, json.dumps(body) + "\n", "")
        return subprocess.CompletedProcess([], 0, f"failed timeout\n[error] failed in {guest_dir}\n", "")

    monkeypatch.setattr(vm_bridge, "run_remote_cli", remote)
    monkeypatch.setenv("SUBAGENT_DEFAULT_MODEL", "custom-model")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")

    # 1. --vm dispatch sends prompt ONLY over stdin (input_text), translates paths, forwards allowlisted env.
    prompt_body = "Title line\nSecret-free multi-line brief\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(prompt_body))
    assert cli.main([
        "dispatch", "--vm-config", str(cfg_path), "--cwd", str(host_dir), "--prompt-file", "-",
        "--conv-id", "c_123", "--model", "m1", "--request-id=-dash-req", "--timeout-minutes", "25",
        "--no-host-commands", "--tool-approval-mode", "deny", "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "sub_1_abcdef12"
    assert out["cwd"] == str(host_dir)
    assert out["result_path"] == str(host_dir / ".gemini-task/sub_1_abcdef12/result.md")
    argv, stdin_text, env_fwd = calls.pop()
    assert stdin_text == prompt_body
    assert prompt_body not in " ".join(argv)
    assert f"--cwd={guest_dir}" in argv and "--prompt-file" in argv and "--no-host-commands" in argv
    assert "--request-id=-dash-req" in argv and "--conv-id=c_123" in argv and "--model=m1" in argv
    assert env_fwd == {"SUBAGENT_DEFAULT_MODEL": "custom-model"}

    # 2. Host-side guards block before SSH (zero remote calls).
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "0")
    assert cli.main(["dispatch", "--vm-config", str(cfg_path), "--cwd", str(host_dir), "--prompt", "hi", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "dispatch_disabled"
    assert not calls
    monkeypatch.delenv("SUBAGENT_ALLOW_DISPATCH")

    monkeypatch.setenv("GEMINI_BUS_IN_HOST_COMMAND", "1")
    assert cli.main(["dispatch", "--vm-config", str(cfg_path), "--cwd", str(host_dir), "--prompt", "hi", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "recursion_blocked"
    assert not calls
    monkeypatch.delenv("GEMINI_BUS_IN_HOST_COMMAND")

    outside = tmp_path / "outside"
    outside.mkdir()
    assert cli.main(["dispatch", "--vm-config", str(cfg_path), "--cwd", str(outside), "--prompt", "hi", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "dir_outside_vm_mounts"
    assert not calls

    # 3. --vm cancel forwards flags and rejects malformed task IDs before SSH.
    assert cli.main(["cancel", "--vm-config", str(cfg_path), "--cancel-host-commands", "sub_1_abcdef12", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cancelled"] is True
    assert calls.pop()[0] == ["cancel", "--json", "--cancel-host-commands", "--", "sub_1_abcdef12"]
    assert cli.main(["cancel", "--vm-config", str(cfg_path), "bad-id", "--json"]) == 1
    assert "Invalid subagent task ID" in json.loads(capsys.readouterr().out)["error"]
    assert not calls

    # 4. --vm logs --source log forwards --source log and translates guest paths in output.
    assert cli.main(["logs", "--vm-config", str(cfg_path), "--source", "log", "sub_1_abcdef12"]) == 0
    assert str(host_dir) in capsys.readouterr().out
    assert calls.pop()[0] == ["logs", "--role", "subagent", "--source", "log", "--", "sub_1_abcdef12"]
