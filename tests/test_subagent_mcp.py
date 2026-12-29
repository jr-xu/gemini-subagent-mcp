"""Exercise the northbound bridge over a single in-memory MCP connection."""

import asyncio
import json
import os
import platform
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import quarantine
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ToolAnnotations

from gemini_subagent import __version__, mcp_common, vm_bridge
from gemini_subagent.host import db as host_db
from gemini_subagent.subagent import ax_client, db, mcp_server, policy

pytestmark = pytest.mark.anyio
MISSING = "sub_1_deadbeef"


@pytest.fixture(scope="session")
def ax_helper(tmp_path_factory):
    helper = tmp_path_factory.mktemp("mcp-helper") / "ax_helper"
    helper.write_text("""#!/bin/sh
case "$1" in
    resolve-mount)
        [ "$2" = "--dir" ] && [ "$3" = "$TEST_PROJECT" ] || exit 2
        printf '%s\\n' "$TEST_MOUNT"
        exit "${TEST_EXIT:-0}" ;;
    check)
        echo '{"ok":false,"code":10,"trusted":false,"error":"untrusted_mcp_process"}'
        exit 10 ;;
    *) exit 99 ;;
esac
""")
    helper.chmod(0o700)
    return helper


@pytest.fixture
def private_helper(project, tmp_path, ax_helper, monkeypatch):
    # Boundary tests move, chmod or unlink their own executable.
    helper = tmp_path / "ax_helper"
    helper.write_bytes(ax_helper.read_bytes())
    helper.chmod(0o700)
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(helper))


@pytest.fixture
def project(tmp_path, monkeypatch, ax_helper):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(tmp_path / "north"))
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "south"))
    monkeypatch.setenv("SUBAGENT_DEFAULT_WAIT_SECONDS", "0")
    monkeypatch.setattr(policy, "_ancestor_commands", lambda: ())
    # The fixture helper is an unstamped shell script without a quarantine attribute.
    monkeypatch.setattr(
        ax_client,
        "_probe",
        lambda argv: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=f"xattr: {argv[-1]}: No such xattr: com.apple.quarantine\n",
        ),
    )
    root = tmp_path / "connected folder"
    project = root / "project"
    project.mkdir(parents=True)
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(ax_helper))
    monkeypatch.setenv("TEST_PROJECT", str(project))
    monkeypatch.setenv("TEST_EXIT", "0")
    monkeypatch.setenv(
        "TEST_MOUNT",
        json.dumps(
            {
                "ok": True,
                "code": 0,
                "connected_folders": [str(root)],
                "mount_dir": str(root),
                "folder_mode": "parent",
            }
        ),
    )
    db.write_daemon_state(
        {
            "heartbeat_at": db.utc_now_iso(),
            "daemon_pid": 123,
            "allow_dispatch": True,
            "tool_approval_policy": "deny",
            "tool_approval_allowlist": [],
            "max_auto_approvals_per_run": 20,
            "ax_check": {
                "checked_at": db.utc_now_iso(),
                "ok": True,
                "code": 0,
                "trusted": True,
                "gemini_installed": True,
                "gemini_running": True,
                "connected_folders": [str(root)],
                "screen_locked": False,
                "display_asleep": False,
                "password_required": False,
                "error": None,
            },
        }
    )
    host_db.write_host_state(
        {
            "heartbeat_at": host_db.utc_now_iso(),
            "allowed_roots": [str(project)],
            "allow_host_commands": True,
        }
    )
    return project


@pytest.fixture
async def session(project):
    async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as client:
        yield client


async def call(session, name, args, error=None):
    result = await session.call_tool(name, args)
    assert result.isError is (error is not None), result.content
    assert len(result.content) == 1
    payload = json.loads(result.content[0].text)
    if error:
        assert payload["error"] == error
    return payload


async def dispatch(session, project, error=None, **kwargs):
    args = {"cwd": str(project), "prompt": "review changes", **kwargs}
    return await call(session, "dispatch_subagent", args, error)


@pytest.mark.parametrize(
    ("argv", "mode", "config"),
    [(["--vm"], "", None), (["--vm-config", "my vm.json"], "", "my vm.json"), ([], " 1 ", None)],
)
def test_vm_entrypoint(argv, mode, config, monkeypatch, capsys):
    monkeypatch.setenv("SUBAGENT_VM_MODE", mode)
    proxy = Mock(return_value=17)
    monkeypatch.setattr(vm_bridge, "run_vm_mcp_proxy", proxy)
    monkeypatch.setattr(mcp_server, "configure_mcp_logging", Mock(side_effect=AssertionError))
    monkeypatch.setattr(mcp_server.mcp, "run", Mock(side_effect=AssertionError))
    assert mcp_server.main(argv) == 17
    proxy.assert_called_once_with(config)
    assert capsys.readouterr().out == ""


def test_local_entrypoint(monkeypatch):
    monkeypatch.setenv("SUBAGENT_VM_CONFIG", "does-not-enable-vm.json")
    monkeypatch.setattr(vm_bridge, "run_vm_mcp_proxy", Mock(side_effect=AssertionError))
    monkeypatch.setattr(mcp_server, "configure_mcp_logging", Mock())
    run = Mock()
    monkeypatch.setattr(mcp_server.mcp, "run", run)
    assert mcp_server.main([]) is None
    run.assert_called_once_with(transport="stdio")


async def test_preboot_heartbeats_are_offline_for_health_and_dispatch(session, project, monkeypatch):
    boot = time.time()
    monkeypatch.setattr(mcp_common, "system_boot_epoch", lambda: boot)
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(boot - 20))
    db.write_daemon_state({**db.read_daemon_state(), "heartbeat_at": old})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert not health["daemon_alive"] and not health["dispatch_allowed"]
    assert health["host"]["worker_alive"]
    await dispatch(session, project, "daemon_offline")

    db.write_daemon_state({**db.read_daemon_state(), "heartbeat_at": db.utc_now_iso()})
    host_db.write_host_state({**host_db.read_host_state(), "heartbeat_at": old})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["daemon_alive"] and not health["host"]["worker_alive"]
    assert health["dual_allowlist"]["error"] == "host_worker_offline"
    await dispatch(session, project, "host_worker_offline")
    assert not db.get_db_path().exists()


async def test_wire_contract(session):
    init = await session.initialize()
    assert (init.serverInfo.name, init.serverInfo.version) == ("gemini-subagent", __version__)
    assert init.instructions == mcp_server.SUBAGENT_SERVER_INSTRUCTIONS
    assert not (await session.list_resources()).resources
    assert not (await session.list_prompts()).prompts
    response = await session.list_tools()
    wire = json.dumps(response.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
    assert len(wire.encode("utf-8")) <= 5000
    assert "anyOf" not in wire
    assert len(response.tools) == 6
    assert all(t.outputSchema is None for t in response.tools)
    readonly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    assert {t.name: t.annotations for t in response.tools} == {
        "dispatch_subagent": ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
        ),
        "get_subagent_status": readonly,
        "read_subagent_result": readonly,
        "cancel_subagent_task": ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
        ),
        "list_subagent_tasks": readonly,
        "get_subagent_health": readonly,
    }
    schemas = {t.name: t.inputSchema for t in response.tools}
    assert schemas["dispatch_subagent"]["required"] == ["cwd", "prompt"]
    assert {
        name: {k: v.get("default") for k, v in schema["properties"].items()} for name, schema in schemas.items()
    } == {
        "dispatch_subagent": dict(
            cwd=None,
            prompt=None,
            conv_id="",
            model="",
            timeout_minutes=15,
            request_id="",
            tool_approval_mode="deny",
            host_commands=True,
        ),
        "get_subagent_status": dict(task_id=None, wait_seconds=0),
        "read_subagent_result": dict(
            task_id=None, source="result", start_line=0, end_line=0, search="", max_chars=6000, cursor=""
        ),
        "cancel_subagent_task": dict(task_id=None, cancel_host_commands=False),
        "list_subagent_tasks": dict(limit=10, status="", cwd=""),
        "get_subagent_health": dict(cwd=""),
    }


async def test_explicit_nulls(session, project):
    result = await dispatch(
        session,
        project,
        conv_id=None,
        model=None,
        timeout_minutes=None,
        request_id=None,
        tool_approval_mode=None,
        host_commands=None,
    )
    key = {"task_id": result["task_id"]}
    task = db.get_subagent_task(**key)
    assert task["mode"] == "new" and task["timeout_seconds"] == 900
    assert task["host_commands"] is True and task["tool_approval_mode"] == "deny"
    assert task["request_id"] is task["target_conv_id"] is task["model"] is None
    assert task["mount_dir"] == str(project.parent)
    assert (await call(session, "get_subagent_status", {**key, "wait_seconds": None}))["status"] == "pending"
    assert (await call(session, "list_subagent_tasks", dict(limit=None, status=None, cwd=None)))["task_id"] == task[
        "id"
    ]
    assert (await call(session, "get_subagent_health", {"cwd": None}))["daemon_alive"]
    Path(task["task_dir"]).mkdir(parents=True)
    Path(task["result_path"]).write_text("ok")
    args = dict(source=None, start_line=None, end_line=None, search=None, max_chars=None, cursor=None)
    assert (await call(session, "read_subagent_result", {**key, **args}))["content"] == "ok"
    assert (await call(session, "cancel_subagent_task", {**key, "cancel_host_commands": None}))["cancelled"]


@pytest.mark.parametrize(
    "override",
    [
        {"cwd": "relative"},
        {"cwd": "bad\npath"},
        {"prompt": "  "},
        {"prompt": "x" * (db.MAX_PROMPT_BYTES + 1)},
        {"conv_id": "bad\n"},
        {"model": "\t"},
        {"request_id": " "},
        {"request_id": "two words"},
        {"request_id": "x" * (db.REQUEST_ID_MAX_LEN + 1)},
        {"timeout_minutes": 0},
        {"timeout_minutes": 121},
    ],
    ids=["relative", "control", "empty", "oversize", "conv", "model", "request", "space", "length", "short", "long"],
)
async def test_invalid_before_probe(session, project, monkeypatch, override):
    monkeypatch.setattr(mcp_server, "_probe", lambda cwd: pytest.fail("Unexpected mount probe"))
    await dispatch(session, project, "invalid_parameters", **override)
    assert not db.get_db_path().exists()


@pytest.mark.parametrize("bad", ["\ud800", "\udfff"])
async def test_lone_surrogate_rejected_before_io(session, project, monkeypatch, bad):
    monkeypatch.setattr(mcp_server, "_probe", lambda cwd: pytest.fail("Unexpected mount probe"))
    cwd = f"{project}/{bad}"
    for field in ("cwd", "prompt", "conv_id", "model", "request_id"):
        await dispatch(session, project, "invalid_parameters", **{field: cwd if field == "cwd" else bad})
    for tool in ("get_subagent_status", "cancel_subagent_task", "read_subagent_result"):
        await call(session, tool, {"task_id": bad}, "invalid_parameters")
    for field in ("search", "cursor"):
        await call(session, "read_subagent_result", {"task_id": MISSING, field: bad}, "invalid_parameters")
    for tool in ("get_subagent_health", "list_subagent_tasks"):
        await call(session, tool, {"cwd": cwd}, "invalid_parameters")
    assert not db.get_db_path().exists()


async def test_recursion_and_kill_switch(session, project, monkeypatch):
    monkeypatch.setenv("GEMINI_BUS_IN_HOST_COMMAND", "1")
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "0")
    await dispatch(session, project, "dispatch_disabled")
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "1")
    await dispatch(session, project, "recursion_blocked")
    monkeypatch.delenv("GEMINI_BUS_IN_HOST_COMMAND")
    monkeypatch.setenv("APP_SANDBOX_CONTAINER_ID", "com.google.GeminiMacOS.helper")
    blocked = await dispatch(session, project, "recursion_blocked")
    assert blocked["reason"] == "Gemini.app sandbox"
    monkeypatch.delenv("APP_SANDBOX_CONTAINER_ID")
    nested = project / ".gemini-task"
    nested.mkdir()
    await dispatch(session, nested, "recursion_blocked")
    assert not db.get_db_path().exists()


@pytest.mark.parametrize(
    "error",
    [
        "host_worker_offline",
        "host_commands_disabled",
        "allowed_roots_unconfigured",
        "dir_outside_allowed_roots",
        "workspace_quarantined",
        "dir_not_connected",
        "daemon_offline",
    ],
)
async def test_preflight_closed(session, project, monkeypatch, error):
    state = host_db.read_host_state()
    if error == "host_worker_offline":
        state["heartbeat_at"] = "2020-01-01T00:00:00Z"
    elif error == "host_commands_disabled":
        state["allow_host_commands"] = False
    elif error == "allowed_roots_unconfigured":
        state["allowed_roots"] = []
    elif error == "dir_outside_allowed_roots":
        state["allowed_roots"] = [str(project.parent / "other")]
    elif error == "workspace_quarantined":
        state["quarantined_workspaces"] = [{"workspace_key": str(project.parent)}]
    elif error == "dir_not_connected":
        monkeypatch.setenv("TEST_MOUNT", json.dumps({"ok": True, "mount_dir": "", "connected_folders": []}))
    elif error == "daemon_offline":
        db.get_daemon_state_path().unlink()
    host_db.write_host_state(state)
    await dispatch(session, project, error)
    assert not db.get_db_path().exists() and not host_db.get_db_path().exists()


async def test_preflight_uses_host_readonly_busy_budget(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "375")
    observed = []

    def busy_snapshot():
        observed.append(host_db._current_readonly_busy_timeout_ms())
        raise sqlite3.OperationalError("database is busy")

    monkeypatch.setattr(host_db, "inspect_db_readonly", busy_snapshot)
    assert (await dispatch(session, project, "db_busy"))["retryable"]
    assert observed == [375]
    assert not db.get_db_path().exists()


@pytest.mark.parametrize("raw", [None, [{"workspace_key": "a\0b"}]])
async def test_missing_bus_rejects_invalid_quarantine_state(session, project, raw):
    host_db.write_host_state({**host_db.read_host_state(), "quarantined_workspaces": raw})
    await dispatch(session, project, "host_quarantine_unavailable")
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["host"]["quarantined_workspaces"] is None
    assert health["dual_allowlist"]["error"] == "host_quarantine_unavailable"
    assert not health["dual_allowlist"]["host_commands_ready"]
    assert not db.get_db_path().exists() and not host_db.get_db_path().exists()


async def test_incomplete_bus_schema_cannot_clear_quarantine(session, project):
    host_db.write_host_state(
        {**host_db.read_host_state(), "quarantined_workspaces": [{"workspace_key": str(project)}]}
    )
    bus = host_db.get_db_path()
    with closing(sqlite3.connect(bus)) as conn:
        conn.execute("PRAGMA user_version=1")
        conn.execute("CREATE TABLE tasks (status TEXT)")
    before = bus.read_bytes()
    await dispatch(session, project, "host_quarantine_unavailable", host_commands=True)
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["host"]["worker_alive"] and health["host"]["quarantined_workspaces"] is None
    assert health["dual_allowlist"]["error"] == "host_quarantine_unavailable"
    assert not health["dual_allowlist"]["ok"] and not health["dual_allowlist"]["host_commands_ready"]
    assert not db.get_db_path().exists() and bus.read_bytes() == before


@pytest.mark.parametrize("fault", ["corrupt", "symlink"])
async def test_missing_bus_and_unsafe_host_state(session, project, fault):
    path = host_db.get_host_state_path()
    if fault == "corrupt":
        path.write_text("{")
    else:
        path.unlink()
        path.symlink_to(path.with_name("missing"))
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["host"]["quarantined_workspaces"] is None
    assert health["dual_allowlist"]["error"] == "host_worker_offline"
    await dispatch(session, project, "host_worker_offline")
    assert not db.get_db_path().exists() and not host_db.get_db_path().exists()


async def test_readonly_quarantine_snapshot(session, project):
    bus = quarantine(project, pgid=10, reason="test")
    before = bus.read_bytes()
    await dispatch(session, project, "workspace_quarantined")
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["dual_allowlist"]["error"] == "workspace_quarantined"
    assert health["host"]["quarantined_workspaces"][0]["workspace_key"] == str(project)
    assert not db.list_subagent_tasks()
    assert bus.read_bytes() == before


async def test_unavailable_helper(private_helper, session, project, monkeypatch):
    for code in (10, 11):
        monkeypatch.setenv("TEST_EXIT", str(code))
        await dispatch(session, project, "ax_helper_unavailable")
    monkeypatch.setenv(
        "TEST_MOUNT",
        json.dumps({"ok": False, "code": 14, "error": "bookmark_plist_unreadable"}),
    )
    monkeypatch.setenv("TEST_EXIT", "14")
    err = await dispatch(session, project, "ax_helper_unavailable")
    assert err["helper_error"] == "bookmark_plist_unreadable" and err["message"] == "bookmark_plist_unreadable"
    Path(os.environ["GEMINI_SUBAGENT_HELPER_BIN"]).unlink()
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda *a: pytest.fail("Unexpected rebuild"))
    await dispatch(session, project, "ax_helper_unavailable")
    assert not db.get_db_path().exists()
    # Daemon-reported ax_check remains healthy even when MCP server cannot run helper check,
    # while cwd resolve-mount fails cleanly with ax_helper_unavailable.
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["ax"]["ok"] and health["ax"]["source"] == "daemon_state"
    assert health["dual_allowlist"]["error"] == "ax_helper_unavailable"
    assert "missing or not executable" in health["dual_allowlist"]["message"]


@pytest.mark.parametrize("override", [False, True], ids=["install_dir", "stamped_override"])
@pytest.mark.parametrize(
    "fault, message",
    [
        ("missing", "missing or not executable"),
        ("nonexecutable", "missing or not executable"),
        ("quarantine", "quarantined"),
        ("architecture", "architecture mismatch"),
        ("stale", "stale"),
    ],
)
async def test_probe_rejects_unusable_managed_helper(private_helper, session, project, tmp_path, monkeypatch, override, fault, message):
    install = tmp_path / "install"
    install.mkdir()
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(install))
    binary = Path(os.environ["GEMINI_SUBAGENT_HELPER_BIN"])
    if not override:
        monkeypatch.delenv("GEMINI_SUBAGENT_HELPER_BIN")
        binary = binary.rename(install / "gemini-ax-helper")
    digest = ax_client.source_sha256()
    binary.with_name(binary.name + ".sha256").write_text("outdated" if fault == "stale" else digest)
    if fault == "missing":
        binary.unlink()
    elif fault == "nonexecutable":
        binary.chmod(0o600)

    def probe(argv):
        assert argv[-1] == str(binary)
        if Path(argv[0]).name == "lipo":
            return SimpleNamespace(returncode=0, stdout="other" if fault == "architecture" else platform.machine(), stderr="")
        assert Path(argv[0]).name == "xattr"
        return SimpleNamespace(
            returncode=0 if fault == "quarantine" else 1,
            stdout="",
            stderr="" if fault == "quarantine" else f"xattr: {binary}: No such xattr: com.apple.quarantine\n",
        )

    monkeypatch.setattr(ax_client, "_probe", probe)
    monkeypatch.setattr(ax_client, "ensure_helper_binary", lambda *a, **kw: pytest.fail("Unexpected helper rebuild"))
    monkeypatch.setattr(ax_client, "resolve_mount", lambda cwd: pytest.fail("Unexpected helper execution"))
    result = await dispatch(session, project, "ax_helper_unavailable")
    assert message in result["message"] and str(binary) in result["message"]
    assert not db.get_db_path().exists()


async def test_probe_checks_unstamped_managed_override_readonly(private_helper, session, project, tmp_path, monkeypatch):
    binary = Path(os.environ["GEMINI_SUBAGENT_HELPER_BIN"]).rename(tmp_path / "gemini-ax-helper")
    monkeypatch.setenv("GEMINI_SUBAGENT_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(binary))
    checked = []
    inspect = ax_client.check_helper_binary_readonly

    def readonly(helper_bin):
        checked.append(helper_bin)
        return inspect(helper_bin)

    monkeypatch.setattr(ax_client, "check_helper_binary_readonly", readonly)
    monkeypatch.setattr(
        ax_client,
        "_probe",
        lambda argv: SimpleNamespace(
            returncode=int(Path(argv[0]).name != "lipo"),
            stdout=platform.machine(),
            stderr=""
            if Path(argv[0]).name == "lipo"
            else f"xattr: {argv[-1]}: No such xattr: com.apple.quarantine\n",
        ),
    )
    monkeypatch.setattr(ax_client, "resolve_mount", lambda cwd: pytest.fail("Unexpected helper execution"))
    result = await dispatch(session, project, "ax_helper_unavailable")
    assert checked == [binary] and "stale" in result["message"]
    assert not ax_client.hash_path(binary).exists() and not db.get_db_path().exists()


@pytest.mark.parametrize("artifact", ["binary", "stamp"])
async def test_probe_rejects_symlinked_artifact_before_execution(private_helper, session, project, tmp_path, monkeypatch, artifact):
    binary = Path(os.environ["GEMINI_SUBAGENT_HELPER_BIN"])
    if artifact == "binary":
        target = binary.rename(tmp_path / "target")
        binary.symlink_to(target)
    else:
        ax_client.hash_path(binary).symlink_to(tmp_path / "missing-stamp")
    monkeypatch.setattr(ax_client, "resolve_mount", lambda cwd: pytest.fail("Unexpected helper execution"))
    result = await dispatch(session, project, "ax_helper_unavailable")
    assert "symlink" in result["message"].lower()
    assert not db.get_db_path().exists()


async def test_followup_filters_and_idempotency(session, project, monkeypatch):
    host_db.get_host_state_path().unlink()
    monkeypatch.setenv("SUBAGENT_DEFAULT_MODEL", "custom")
    args = dict(
        conv_id="existing",
        request_id="repeat",
        timeout_minutes=120,
        host_commands=False,
        tool_approval_mode="deny",
        prompt="review\n" + "项" * 180,
    )
    task = await dispatch(session, project, **args)
    tid = task["task_id"]
    row = db.get_subagent_task(tid)
    assert row["mode"] == "followup" and row["target_conv_id"] == "existing"
    assert row["timeout_seconds"] == 7200 and row["tool_approval_mode"] == "deny"
    assert not row["host_commands"] and row["model"] == "custom"
    again = await dispatch(session, project, **args)
    assert again["deduplicated"] and again["task_id"] == tid
    conflict = await dispatch(session, project, "request_id_conflict", **{**args, "prompt": "changed"})
    assert conflict["existing_task_id"] == tid
    item = await call(session, "list_subagent_tasks", {"status": "pending", "cwd": str(project)})
    assert item["prompt_preview"] == "review " + "项" * 113 and "prompt" not in item
    empty = await session.call_tool("list_subagent_tasks", {"status": "running"})
    assert not empty.isError and not empty.content


async def test_wait_budget_and_busy_settings(project, monkeypatch):
    monkeypatch.delenv("SUBAGENT_DEFAULT_WAIT_SECONDS")
    for raw, expected in [
        (None, (45, 55, 2000)),
        ("bad", (45, 55, 2000)),
        ("-1", (0, 5, 100)),
        ("9999", (165, 165, 5000)),
    ]:
        if raw:
            for name in (
                "SUBAGENT_DEFAULT_WAIT_SECONDS",
                "SUBAGENT_MAX_WAIT_SECONDS",
                "SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS",
            ):
                monkeypatch.setenv(name, raw)
        assert (
            mcp_server._default_wait_seconds(),
            mcp_server._max_wait_seconds(),
            mcp_server._mcp_db_busy_timeout_ms(),
        ) == expected


async def test_run_db_min_remaining_and_expired_deadline(project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "1750")
    monkeypatch.setattr(mcp_server, "time", SimpleNamespace(monotonic=lambda: 10.0))

    def budgets():
        return db._BUSY_MS.get(), host_db._current_readonly_busy_timeout_ms()

    assert await mcp_server._run_db(budgets, deadline=10.05, min_remaining=0.5) == (500, 500)
    assert await mcp_server._run_db(budgets, deadline=10.75, min_remaining=0.5) == (750, 750)
    assert await mcp_server._run_db(budgets, deadline=9, min_remaining=0.5) == (500, 500)
    assert await mcp_server._run_db(budgets, deadline=9) == (1750, 1750)


async def test_dispatch_returns_immediately_and_status_wait_honors_budget(session, project, monkeypatch):
    now = 0.0
    sleeps = []

    async def sleep(delay):
        nonlocal now
        sleeps.append(delay)
        now += delay

    monkeypatch.setattr(mcp_server, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(mcp_server, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep))
    queued = await dispatch(session, project)
    assert sleeps == []
    assert queued["status"] == "pending" and "Do NOT re-dispatch" in queued["hint"]

    status = await call(session, "get_subagent_status", {"task_id": queued["task_id"], "wait_seconds": 2})
    assert sum(sleeps) == pytest.approx(2.0)
    assert now == pytest.approx(2.0)
    assert status["status"] == "pending" and "Do NOT re-dispatch" in status["hint"]
    assert not db.get_subagent_task(queued["task_id"])["cancel_requested"]


async def test_wait_allows_concurrent_tools_and_ping(session, project):
    queued = await dispatch(session, project)
    key = {"task_id": queued["task_id"]}
    waiting = asyncio.create_task(call(session, "get_subagent_status", {**key, "wait_seconds": 5}))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    status, item, _ = await asyncio.gather(
        call(session, "get_subagent_status", key),
        call(session, "list_subagent_tasks", {}),
        session.send_ping(),
    )
    assert not waiting.done()
    assert status["status"] == item["status"] == "pending"
    assert (await call(session, "cancel_subagent_task", key))["cancelled"]
    assert (await asyncio.wait_for(waiting, 5.0))["status"] == "cancelled"


async def test_busy_and_poll_errors(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "100")
    with closing(db.connect_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert (await dispatch(session, project, "db_busy"))["retryable"]
        conn.rollback()
    assert not db.list_subagent_tasks()

    first = await dispatch(session, project, request_id="stable")
    assert first["status"] == "pending"

    def locked(task_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "get_subagent_task", locked)
    await call(session, "get_subagent_status", {"task_id": MISSING}, "db_busy")
    accepted = await dispatch(session, project, request_id="stable")
    assert accepted["accepted"] and accepted["deduplicated"] and accepted["status"] == "unknown"
    assert accepted["poll_error"] == "db_busy"
    assert "Do NOT re-dispatch" in accepted["hint"] and "retryable" not in accepted

    def broken(task_id):
        raise OSError("unavailable")

    monkeypatch.setattr(db, "get_subagent_task", broken)
    again = await dispatch(session, project, request_id="stable")
    assert again["poll_error"] == "OSError" and again["deduplicated"] and again["accepted"]
    assert again["task_id"] == accepted["task_id"] == first["task_id"] == db.list_subagent_tasks()[0]["id"]


@pytest.mark.parametrize("terminal", db.TERMINAL_STATUSES)
async def test_terminal_states_are_results(session, project, terminal):
    task, _ = db.enqueue_subagent_task("test", str(project), workspace_key=str(project))
    tid = task["id"]
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    db.mark_subagent_running(tid, "conversation", app_state="working")
    code, error = (0, None) if terminal == "done" else (1, "diagnostic")
    db.complete_subagent_task(tid, terminal, exit_code=code, error=error)
    result = await call(session, "get_subagent_status", {"task_id": tid, "wait_seconds": 2})
    assert result["found"] and result["status"] == terminal and result["exit_code"] == code
    assert result.get("error") == error
    assert result["conv_id"] == "conversation" and result["elapsed_seconds"] >= 0
    assert result["app_state"] == "working" and result["started_at"]
    assert "host_activity" not in result and not host_db.get_db_path().exists()


async def test_invalid_and_missing_tasks(session):
    for name in ("get_subagent_status", "read_subagent_result", "cancel_subagent_task"):
        await call(session, name, {"task_id": "../bad"}, "invalid_parameters")
        await call(session, name, {"task_id": MISSING}, "task_not_found")


async def test_cancel_missing_task_does_not_create_state(session, tmp_path, monkeypatch):
    state = tmp_path / "uninitialized"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(state))
    result = await call(session, "cancel_subagent_task", {"task_id": MISSING}, "task_not_found")
    assert not result["cancelled"] and result["status"] is None and result["message"] == "Task not found."
    assert not state.exists()


@pytest.mark.parametrize("cancel_host", [False, True])
async def test_workspace_activity_and_opt_in_cancel(session, project, cancel_host):
    key = {"task_id": (await dispatch(session, project))["task_id"]}
    assert "host_activity" not in await call(session, "get_subagent_status", key)
    assert not host_db.get_db_path().exists()
    other = host_db.enqueue_command("other", str(project.parent / "sibling"))[0]["id"]
    assert "host_activity" not in await call(session, "get_subagent_status", key)
    tids = [host_db.enqueue_command("打印" * 60, str(project), workspace_key=str(project))[0]["id"] for _ in range(7)]
    running = host_db.claim_next_task()["id"]
    activity = (await call(session, "get_subagent_status", key))["host_activity"]
    assert activity["correlation"] == "workspace" and activity["active"]
    assert {a["task_id"] for a in activity["active"]} <= set(tids)
    assert len(json.dumps(activity, ensure_ascii=False).encode("utf-8")) <= 600
    cancelled = await call(session, "cancel_subagent_task", {**key, "cancel_host_commands": cancel_host})
    assert cancelled["cancelled"] and cancelled["status"] == "cancelled"
    assert set(cancelled.get("cancelled_host_task_ids", [])) == (set(tids) if cancel_host else set())
    for tid in tids:
        assert host_db.is_cancel_requested(tid) is cancel_host
        if tid != running:
            assert host_db.get_task(tid)["status"] == ("cancelled" if cancel_host else "pending")
    assert not host_db.is_cancel_requested(other)


async def test_cancel_committed_with_locked_host_db(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "100")
    tid = (await dispatch(session, project))["task_id"]
    host_tid = host_db.enqueue_command("build", str(project))[0]["id"]
    args = {"task_id": tid, "cancel_host_commands": True}
    with closing(host_db.connect_db()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = await call(session, "cancel_subagent_task", args)
        writer.rollback()
    assert result["cancelled"] and result["status"] == "cancelled"
    assert result["host_activity_unavailable"] and result["cancelled_host_task_ids"] == []
    assert "retryable" not in result and db.get_subagent_task(tid)["cancel_requested"]
    assert not (await call(session, "cancel_subagent_task", args))["cancelled"]
    assert not host_db.is_cancel_requested(host_tid)


@pytest.mark.parametrize("failure", [sqlite3.OperationalError("database is locked"), OSError("unavailable")])
async def test_cancel_continues_after_partial_host_failure(session, project, monkeypatch, failure):
    tid = (await dispatch(session, project))["task_id"]
    host_ids = {host_db.enqueue_command(f"build {i}", str(project))[0]["id"] for i in range(3)}
    cancel = host_db.cancel_task
    attempts = []

    def fail_second(host_tid):
        attempts.append(host_tid)
        if len(attempts) == 2:
            raise failure
        return cancel(host_tid)

    monkeypatch.setattr(host_db, "cancel_task", fail_second)
    result = await call(session, "cancel_subagent_task", {"task_id": tid, "cancel_host_commands": True})
    assert result["cancelled"] and result["host_activity_unavailable"]
    assert set(attempts) == host_ids
    assert result["cancelled_host_task_ids"] == [attempts[0], attempts[2]]
    assert {t for t in host_ids if host_db.is_cancel_requested(t)} == set(result["cancelled_host_task_ids"])


async def test_cancel_committed_before_task_reread_failure(session, project, monkeypatch):
    tid = (await dispatch(session, project))["task_id"]

    def unavailable(task_id):
        raise sqlite3.DatabaseError("read failed")

    with monkeypatch.context() as patch:
        patch.setattr(db, "get_subagent_task", unavailable)
        result = await call(session, "cancel_subagent_task", {"task_id": tid, "cancel_host_commands": True})
    assert result["cancelled"] and result["host_activity_unavailable"] and result["cancelled_host_task_ids"] == []
    assert db.get_subagent_task(tid)["status"] == "cancelled"


async def test_completed_host_activity(session, project):
    key = {"task_id": (await dispatch(session, project))["task_id"]}
    tid = host_db.enqueue_command("failed check", str(project), workspace_key=str(project))[0]["id"]
    assert host_db.claim_next_task()["id"] == tid
    host_db.complete_task(tid, "failed", 7, "failure")
    activity = (await call(session, "get_subagent_status", key))["host_activity"]
    assert activity["recent_completed_count"] == 1 and not activity["active"]
    assert activity["last_failure"]["task_id"] == tid and activity["last_failure"]["exit_code"] == 7


@pytest.mark.parametrize("active", ["pending", "dispatching", "running"])
async def test_active_status_omits_draft_summary(session, project, active):
    task, _ = db.enqueue_subagent_task("test", str(project), workspace_key=str(project))
    tid = task["id"]
    if active != "pending":
        assert db.claim_next_subagent_task()["id"] == tid
    if active == "running":
        assert db.mark_subagent_ax_invoked(tid)
        db.mark_subagent_running(tid, "conversation")
    path = Path(task["result_path"])
    path.parent.mkdir(parents=True)
    draft = "草稿\n" + "x" * 3500
    path.write_text(draft, encoding="utf-8")
    key = {"task_id": tid}
    result = await call(session, "get_subagent_status", key)
    assert result["status"] == active and result["result_path"] == str(path)
    assert result["result_bytes"] == len(draft.encode())
    assert not {"result_lines", "summary", "truncated", "next_read", "file_truncated"}.intersection(result)
    assert "get_subagent_status" in result["hint"] and tid in result["hint"]
    assert (await call(session, "read_subagent_result", key))["content"] == draft


@pytest.mark.parametrize("terminal", ["done", "failed", "timed_out"])
async def test_result_summary_and_pages(session, project, terminal):
    task, _ = db.enqueue_subagent_task("test", str(project))
    key = {"task_id": task["id"]}
    path = Path(task["result_path"])
    path.parent.mkdir(parents=True)
    lines = ["first\n", "项" * 600 + "\n", "before\n", "literal .*\n", "after\n", "six\n", "end" * 5000]
    text = "".join(lines)
    path.write_text(text)
    db.complete_subagent_task(task["id"], terminal, exit_code=0 if terminal == "done" else 1)
    result = await call(session, "get_subagent_status", key)
    assert result["status"] == terminal
    assert result["result_bytes"] == len(text.encode()) and result["result_lines"] == len(lines)
    assert result["truncated"] and result["summary"] == text[:3500]
    name = "read_subagent_result"
    page = await call(session, name, result["next_read"])
    assert result["summary"] + page["content"] == text[:9500]
    assert len((await call(session, name, {**key, "max_chars": 99999}))["content"]) == 12000
    window = {**key, "start_line": 2, "end_line": 5, "max_chars": 1}
    first = await call(session, name, window)
    assert first["has_more"] and len(first["content"]) == 256
    cursor = first["next_cursor"]
    second = await call(session, name, {**key, "cursor": cursor})
    assert first["content"] + second["content"] == "".join(lines[1:5])
    assert not second["has_more"] and "next_cursor" not in second
    found = await call(session, name, {**key, "search": ".*"})
    assert found["content"] == "".join(lines[1:6])
    assert not (await call(session, name, {**key, "search": "absent"}))["content"]
    await call(session, name, {**key, "start_line": 3, "end_line": 1}, "invalid_parameters")
    for bad in (
        {"cursor": "??"},
        {"cursor": "e30="},
        {"cursor": cursor, "search": "other"},
        {"cursor": cursor, "source": "log"},
        {"cursor": cursor, "task_id": MISSING},
    ):
        await call(session, name, {**key, **bad}, "invalid_cursor")


async def test_log_pagination_and_boundaries(session, project):
    tid = db.enqueue_subagent_task("test", str(project))[0]["id"]
    args = {"task_id": tid, "source": "log"}
    log = db.get_task_log_path(tid)
    name = "read_subagent_result"
    lines = ["before\n", "项" * 255 + "\n", "🙂" * 256 + "\n", "after\n"]
    log.write_text("".join(lines))
    window = {**args, "start_line": 2, "end_line": 3, "max_chars": 256}
    first = await call(session, name, window)
    assert first["source"] == "log" and first["content"] == lines[1] and first["has_more"]
    cursor = first["next_cursor"]
    second = await call(session, name, {**args, "cursor": cursor})
    assert second["content"] == lines[2] and not second["truncated"]
    assert not second["has_more"] and "next_cursor" not in second
    exact = await call(session, name, {**window, "end_line": 2})
    assert exact["content"] == lines[1] and not exact["has_more"] and not exact["truncated"]
    assert (await call(session, name, {**args, "start_line": 5}))["content"] == ""
    await call(session, name, {**args, "cursor": cursor, "source": "result"}, "invalid_cursor")
    await call(session, name, {**args, "cursor": cursor, "end_line": 4}, "invalid_cursor")
    await call(session, name, {**args, "start_line": -1}, "invalid_parameters")
    log.write_text("before\n" + lines[1])
    await call(session, name, {**args, "cursor": cursor}, "invalid_cursor")
    log.write_bytes(b"x" * (2 * 1024 * 1024) + b"hidden")
    capped = await call(session, name, {**args, "search": "hidden"})
    assert capped["file_truncated"] and capped["truncated"] and not capped["content"] and not capped["has_more"]


async def test_safe_results_and_logs(session, project):
    task, _ = db.enqueue_subagent_task("test", str(project))
    key = {"task_id": task["id"]}
    log_args = {**key, "source": "log"}
    log_path = db.get_logs_dir() / f"{task['id']}.log"
    result_path = Path(task["result_path"])
    result_path.parent.mkdir(parents=True)
    name = "read_subagent_result"
    await call(session, name, key, "file_unavailable")
    await call(session, name, log_args, "file_unavailable")
    log_path.write_bytes(b"line 1\nline 2\n")
    assert (await call(session, name, {**log_args, "start_line": 2}))["content"] == "line 2\n"
    secret = project / "secret"
    secret.write_text("must not be read")
    db.complete_subagent_task(task["id"], "done", result_path=str(secret))
    result_path.symlink_to(secret)
    await call(session, name, key, "file_unavailable")
    assert "summary" not in await call(session, "get_subagent_status", key)
    log_path.unlink()
    log_path.symlink_to(secret)
    await call(session, name, log_args, "file_unavailable")
    log_path.unlink()
    os.mkfifo(log_path)
    await call(session, name, log_args, "file_unavailable")


async def test_health_intersection_pool_and_approvals(session, project, monkeypatch):
    # Daemon-published approval policy in subagent_state.json takes precedence over MCP env.
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "deny")
    root = str(project.parent)
    db.write_daemon_state(
        {
            **db.read_daemon_state(),
            "allow_dispatch": True,
            "tool_approval_policy": "allowlist",
            "tool_approval_allowlist": ["get_task_status"],
            "max_auto_approvals_per_run": 12,
        }
    )
    task, _ = db.enqueue_subagent_task("active", str(project), workspace_key=str(project))
    assert db.claim_next_subagent_task()["id"] == task["id"]
    db.enqueue_subagent_task("queued", str(project))
    for cid, mount in (("idle", root), ("other", str(project))):
        assert db.lease_pool_entry(cid, "finished", mount)
        assert db.release_pool_entry(cid, task_id="finished")
    assert db.lease_pool_entry("busy", task["id"], root)
    host_db.write_host_state({**host_db.read_host_state(), "degraded": True})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["daemon_alive"] and health["daemon_pid"] == 123 and health["active_tasks"] == 1
    assert health["db_ok"] and "db_error" not in health
    assert health["pool"] == {"idle": 2, "available": 2, "reserved": 0, "busy": 1, "unhealthy": 0}
    assert health["mount_pool"] == {"idle": 1, "available": 1, "reserved": 0, "busy": 1, "unhealthy": 0}
    assert health["ax"]["ok"] and health["ax"]["trusted"] and health["ax"]["gemini_running"]
    assert health["ax"]["source"] == "daemon_state"
    assert health["dispatch_allowed"] and health["approval_policy"] == {
        "policy": "allowlist",
        "allowlist": ["get_task_status"],
        "max_approvals": 12,
    }
    host = health["host"]
    assert host["worker_alive"] and host["allow_host_commands"] and host["degraded"]
    checked = health["dual_allowlist"]
    assert checked["ok"] and checked["host_commands_ready"]
    assert checked["mount_dir"] == root and checked["matched_allowed_root"] == str(project)
    db.write_daemon_state({"heartbeat_at": "invalid"})
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "0")
    host_db.get_host_state_path().unlink()
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert not health["daemon_alive"] and not health["dispatch_allowed"] and not health["host"]["worker_alive"]
    assert health["host"]["quarantined_workspaces"] == []
    assert not health["ax"]["ok"] and health["ax"]["error"] == "daemon_offline"
    assert health["dual_allowlist"]["error"] == "host_worker_offline"
    assert not host_db.get_db_path().exists()


async def test_unreadable_bus_cannot_authorize_commands(session, project):
    bus = host_db.get_db_path()
    bus.write_bytes(b"invalid sqlite")
    await dispatch(session, project, "host_quarantine_unavailable")
    assert not db.get_db_path().exists()
    checked = (await call(session, "get_subagent_health", {"cwd": str(project)}))["dual_allowlist"]
    assert not checked["ok"] and not checked["host_commands_ready"]
    assert (await dispatch(session, project, host_commands=False))["status"] == "pending"
    assert bus.read_bytes() == b"invalid sqlite"


async def test_safe_read_cap_is_visible(session, project, monkeypatch):
    task, _ = db.enqueue_subagent_task("test", str(project))
    key = {"task_id": task["id"]}
    path = Path(task["result_path"])
    path.parent.mkdir(parents=True)
    oversized = b"x" * (2 * 1024 * 1024) + b"hidden"
    path.write_bytes(oversized)
    orig_read = db.safe_read_task_result
    monkeypatch.setattr(
        db, "safe_read_task_result", lambda *a, **kw: pytest.fail("active status must use O(1) fstat, not full read")
    )
    active = await call(session, "get_subagent_status", key)
    assert active["file_truncated"] and active["result_bytes"] == len(oversized)
    assert not {"result_lines", "summary", "truncated", "next_read"}.intersection(active)
    monkeypatch.setattr(db, "safe_read_task_result", orig_read)
    db.complete_subagent_task(task["id"], "done", exit_code=0)
    result = await call(session, "get_subagent_status", key)
    assert result["truncated"] and result["file_truncated"] and len(result["summary"]) == 3500
    assert result["result_lines"] == 1 and result["result_bytes"] == 2 * 1024 * 1024
    page = await call(session, "read_subagent_result", {**key, "search": "hidden"})
    assert page["file_truncated"] and not page["content"] and not page["has_more"]


async def test_status_wait_observes_runner_completion(session, project, monkeypatch):
    task, _ = db.enqueue_subagent_task("test", str(project), workspace_key=str(project))
    tid = task["id"]
    assert db.claim_next_subagent_task()["id"] == tid
    key = {"task_id": tid}
    dispatching = await call(session, "get_subagent_status", key)
    assert dispatching["status"] == "dispatching" and "Do NOT re-dispatch" in dispatching["hint"]
    assert db.mark_subagent_ax_invoked(tid)
    db.mark_subagent_running(tid, "running-conv")
    entered_wait = asyncio.Event()
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        entered_wait.set()
        await real_sleep(min(delay, 0.02))

    monkeypatch.setattr(mcp_server, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=fast_sleep))
    waiting = asyncio.create_task(call(session, "get_subagent_status", {**key, "wait_seconds": 5}))
    await asyncio.wait_for(entered_wait.wait(), 5.0)
    assert not waiting.done()
    assert (await call(session, "cancel_subagent_task", key))["status"] == "cancelling"
    assert db.get_subagent_task(tid)["cancel_requested"]
    db.complete_subagent_task(tid, "cancelled")
    assert (await asyncio.wait_for(waiting, 5.0))["status"] == "cancelled"


@pytest.mark.parametrize("pending", [False, True])
async def test_health_followup_leases(session, project, pending):
    assert db.lease_pool_entry("target", "old", str(project.parent))
    assert db.release_pool_entry("target", task_id="old")
    if pending:
        db.enqueue_subagent_task("queued", str(project), mode="followup", target_conv_id="target")
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert (
        health["pool"]
        == health["mount_pool"]
        == {"idle": 1, "available": int(not pending), "reserved": 0, "busy": 0, "unhealthy": 0}
    )


async def test_health_zero_disk_mutation_when_uninitialized(session, project, tmp_path, monkeypatch):
    fresh_state = tmp_path / "never_created_north"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(fresh_state))
    assert not fresh_state.exists()
    health = await call(session, "get_subagent_health", {})
    assert not fresh_state.exists()
    assert not health["daemon_alive"] and not health["dispatch_allowed"]
    assert health["db_ok"] and "db_error" not in health
    assert health["active_tasks"] == 0
    assert health["pool"] == {"idle": 0, "available": 0, "reserved": 0, "busy": 0, "unhealthy": 0}
    assert not health["ax"]["ok"] and health["ax"]["error"] == "daemon_offline"
    health_cwd = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert not fresh_state.exists()
    assert health_cwd["dual_allowlist"]["ok"]
    assert health_cwd["mount_pool"] == {"idle": 0, "available": 0, "reserved": 0, "busy": 0, "unhealthy": 0}


async def test_health_snapshot_busy_is_retryable(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "100")
    path = db.init_db()
    journal = path.with_name(path.name + "-journal")
    journal.write_bytes(b"active")
    result = await call(session, "get_subagent_health", {}, "db_busy")
    assert result["retryable"] and journal.read_bytes() == b"active"


@pytest.mark.parametrize("fault", ["corrupt", "unreadable"])
async def test_health_snapshot_failure_visible(session, project, fault):
    path = db.get_db_path()
    if fault == "corrupt":
        path.write_bytes(b"not a sqlite database")
    else:
        path.symlink_to(project)
    health = await call(session, "get_subagent_health", {})
    assert health["db_ok"] is False and 0 < len(health["db_error"]) <= 200
    assert health["daemon_alive"] and health["host"]["worker_alive"]
    if fault == "corrupt":
        assert path.read_bytes() == b"not a sqlite database"
    else:
        assert path.is_symlink()


async def test_health_degrades_when_daemon_ax_check_missing(session, project):
    state = db.read_daemon_state()
    state.pop("ax_check", None)
    db.write_daemon_state(state)
    health = await call(session, "get_subagent_health", {})
    assert health["daemon_alive"]
    assert not health["ax"]["ok"] and health["ax"]["error"] == "ax_check_unavailable"


@pytest.mark.parametrize("value", [["bad"], {}, "bad", 0.5, False])
async def test_health_rejects_malformed_ax_check_code(session, value):
    state = db.read_daemon_state()
    state["ax_check"]["code"] = value
    db.write_daemon_state(state)
    health = await call(session, "get_subagent_health", {})
    ax = health["ax"]
    assert health["daemon_alive"] and ax["ok"] is False
    assert ax["code"] != 0 and ax["error"]


@pytest.mark.parametrize("value", [None, 0, "0"])
def test_daemon_ax_status_accepts_success_codes(value):
    ax = mcp_server._daemon_ax_status({"ax_check": {"ok": True, "code": value}}, daemon_alive=True)
    assert ax["ok"] is True and ax["code"] == 0


@pytest.mark.parametrize("flag", ["0", "true", 0, 1, None])
async def test_dispatch_flag_requires_boolean_true(session, project, flag):
    db.write_daemon_state({**db.read_daemon_state(), "allow_dispatch": flag})
    assert (await call(session, "get_subagent_health", {}))["dispatch_allowed"] is False
    await dispatch(session, project, "dispatch_disabled")
    assert not db.get_db_path().exists()


async def test_dispatch_missing_flag_requires_live_daemon(session, project):
    state = db.read_daemon_state()
    del state["allow_dispatch"]
    db.write_daemon_state({**state, "heartbeat_at": "2020-01-01T00:00:00Z"})
    assert (await call(session, "get_subagent_health", {}))["dispatch_allowed"] is False
    await dispatch(session, project, "daemon_offline")
    db.write_daemon_state(state)
    assert (await call(session, "get_subagent_health", {}))["dispatch_allowed"] is True
    assert (await dispatch(session, project))["status"] == "pending"


async def test_health_and_preflight_use_resolved_daemon_security(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "cancel_task")
    state = db.read_daemon_state()
    del state["tool_approval_policy"]
    db.write_daemon_state(state)
    sec = policy.resolve_daemon_security_state(state, daemon_alive=True)
    health = await call(session, "get_subagent_health", {})
    assert health["approval_policy"] == {
        "policy": sec["policy"],
        "allowlist": sorted(sec["allowlist"]),
        "max_approvals": sec["max_approvals"],
    }
    assert health["dispatch_allowed"] is sec["allow_dispatch"]
    monkeypatch.setattr(policy, "resolve_daemon_security_state", lambda *a, **kw: {**sec, "allow_dispatch": False})
    assert not (await call(session, "get_subagent_health", {}))["dispatch_allowed"]
    await dispatch(session, project, "dispatch_disabled")
    assert not db.get_db_path().exists()


async def test_daemon_readonly_allowlist_and_invalid_approval_cap(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN", "7")
    base = {
        **db.read_daemon_state(),
        "tool_approval_policy": "readonly_gemini_bus",
        "tool_approval_allowlist": ["cancel_task"],
    }
    del base["max_auto_approvals_per_run"]
    db.write_daemon_state(base)
    approval = (await call(session, "get_subagent_health", {}))["approval_policy"]
    assert approval == {
        "policy": "readonly_gemini_bus",
        "allowlist": sorted(policy.READONLY_GEMINI_BUS_TOOLS),
        "max_approvals": 7,
    }
    for cap in (-1, "bad", "2", 1.5, None, True, False):
        db.write_daemon_state({**base, "max_auto_approvals_per_run": cap})
        approval = (await call(session, "get_subagent_health", {}))["approval_policy"]
        assert type(approval["max_approvals"]) is int and approval["max_approvals"] == 0
        await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="readonly_only")
    assert not db.get_db_path().exists()


async def test_app_only_preflight_preserves_host_prefix(session, project):
    db.write_daemon_state(
        {
            **db.read_daemon_state(),
            "tool_approval_policy": "allowlist",
            "tool_approval_allowlist": ["gemini-bus:custom_tool"],
        }
    )
    args = {"tool_approval_mode": "allow_host_commands", "host_commands": False}
    await dispatch(session, project, "approval_policy_exceeded", **args)
    assert not db.get_db_path().exists()
    db.write_daemon_state({**db.read_daemon_state(), "tool_approval_allowlist": ["custom_tool"]})
    assert (await dispatch(session, project, **args))["status"] == "pending"


async def test_preflight_daemon_allow_dispatch_and_approval_ceiling(session, project):
    # Daemon allow_dispatch=False must fail closed even when MCP env allows dispatch.
    base = db.read_daemon_state()
    db.write_daemon_state({**base, "allow_dispatch": False})
    await dispatch(session, project, "dispatch_disabled")
    assert not db.get_db_path().exists()
    health = await call(session, "get_subagent_health", {})
    assert health["daemon_alive"] and not health["dispatch_allowed"]

    # Daemon policy=deny rejects readonly_only and allow_host_commands.
    db.write_daemon_state({**base, "allow_dispatch": True, "tool_approval_policy": "deny", "tool_approval_allowlist": []})
    await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="readonly_only")
    await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="allow_host_commands")
    assert not db.get_db_path().exists()

    # Daemon policy=readonly_gemini_bus permits readonly_only (host_commands=True), rejects allow_host_commands and app-only readonly.
    db.write_daemon_state(
        {
            **base,
            "allow_dispatch": True,
            "tool_approval_policy": "readonly_gemini_bus",
            "tool_approval_allowlist": sorted(policy.READONLY_GEMINI_BUS_TOOLS),
            "max_auto_approvals_per_run": 10,
        }
    )
    await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="allow_host_commands")
    await dispatch(
        session, project, "approval_policy_exceeded", tool_approval_mode="readonly_only", host_commands=False
    )
    ok_ro = await dispatch(session, project, tool_approval_mode="readonly_only")
    assert db.get_subagent_task(ok_ro["task_id"])["tool_approval_mode"] == "readonly_only"

    # Daemon policy=allowlist with only readonly tools rejects allow_host_commands.
    db.write_daemon_state(
        {
            **base,
            "allow_dispatch": True,
            "tool_approval_policy": "allowlist",
            "tool_approval_allowlist": ["get_task_status"],
            "max_auto_approvals_per_run": 5,
        }
    )
    await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="allow_host_commands")
    assert (await dispatch(session, project, tool_approval_mode="readonly_only"))["status"] == "pending"

    # Daemon policy=allowlist with run_host_command allows allow_host_commands unless max_approvals == 0.
    db.write_daemon_state(
        {
            **base,
            "allow_dispatch": True,
            "tool_approval_policy": "allowlist",
            "tool_approval_allowlist": ["get_task_status", "run_host_command"],
            "max_auto_approvals_per_run": 0,
        }
    )
    await dispatch(session, project, "approval_policy_exceeded", tool_approval_mode="allow_host_commands")
    db.write_daemon_state({**db.read_daemon_state(), "max_auto_approvals_per_run": 5})
    ok_host = await dispatch(session, project, tool_approval_mode="allow_host_commands")
    assert db.get_subagent_task(ok_host["task_id"])["tool_approval_mode"] == "allow_host_commands"


@pytest.mark.parametrize("terminal", ["done", "failed", "cancelled"])
async def test_cancel_terminal_task_never_kills_host_commands(session, project, terminal):
    task, _ = db.enqueue_subagent_task("finished", str(project), workspace_key=str(project))
    tid = task["id"]
    db.complete_subagent_task(tid, terminal, exit_code=0 if terminal == "done" else 1)
    host_tid = host_db.enqueue_command("long build", str(project), workspace_key=str(project))[0]["id"]
    assert host_db.claim_next_task()["id"] == host_tid
    res = await call(session, "cancel_subagent_task", {"task_id": tid, "cancel_host_commands": True})
    assert not res["cancelled"] and res["status"] == terminal
    assert res["cancelled_host_task_ids"] == []
    assert not host_db.is_cancel_requested(host_tid)
    assert host_db.get_task(host_tid)["status"] == "running"


async def test_recursion_guard_apfs_casefold_and_process_cwd(session, project, monkeypatch):
    upper_task = project / ".GEMINI-TASK" / "sub_1_aaaaaaaa"
    upper_task.mkdir(parents=True)
    await dispatch(session, upper_task, "recursion_blocked")
    # Even when target cwd is normal, a process running inside .GEMINI-TASK must be blocked.
    monkeypatch.chdir(upper_task)
    await dispatch(session, project, "recursion_blocked")
    assert not db.get_db_path().exists()


async def test_zero_wait_status_and_enqueue_honor_busy_timeout_ms(session, project, monkeypatch):
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "3500")
    observed_get: list[int] = []
    observed_enq: list[int] = []
    orig_get = db.get_subagent_task
    orig_enq = db.enqueue_subagent_task

    def spy_get(task_id, *args, **kwargs):
        observed_get.append(db._BUSY_MS.get())
        return orig_get(task_id, *args, **kwargs)

    def spy_enq(*args, **kwargs):
        observed_enq.append(db._BUSY_MS.get())
        return orig_enq(*args, **kwargs)

    monkeypatch.setattr(db, "get_subagent_task", spy_get)
    monkeypatch.setattr(db, "enqueue_subagent_task", spy_enq)

    first = await dispatch(session, project, request_id="busy-test")
    assert observed_enq[-1] == 3500
    await call(session, "get_subagent_status", {"task_id": first["task_id"], "wait_seconds": 0})
    assert observed_get[-1] == 3500
    # Deduplicated dispatch must also honor full busy_timeout_ms.
    observed_get.clear()
    dup = await dispatch(session, project, request_id="busy-test")
    assert dup["deduplicated"] and observed_get[-1] == 3500

    # Waiting status calls clamp DB busy_timeout_ms to remaining wait budget with min_remaining=500ms floor.
    now = 0.0
    monkeypatch.setattr(mcp_server, "time", SimpleNamespace(monotonic=lambda: now))
    db.complete_subagent_task(first["task_id"], "done", exit_code=0)
    observed_get.clear()
    res = await call(session, "get_subagent_status", {"task_id": first["task_id"], "wait_seconds": 1})
    assert res["status"] == "done" and observed_get == [1000]


async def test_app_only_dispatch_skips_host_quarantine_busy_check(session, project, monkeypatch):
    calls = []

    def busy_snapshot():
        calls.append("called")
        raise sqlite3.OperationalError("database is busy")

    monkeypatch.setattr(host_db, "inspect_db_readonly", busy_snapshot)
    app_only = await dispatch(session, project, host_commands=False)
    assert app_only["status"] == "pending"
    assert calls == []
    assert (await dispatch(session, project, host_commands=True, error="db_busy"))["retryable"]
    assert calls == ["called"]


async def test_health_exposes_allow_fresh_conversation(session, project):
    state = db.read_daemon_state() or {}
    db.write_daemon_state({**state, "allow_fresh_conversation": True})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["allow_fresh_conversation"] is True
    db.write_daemon_state({**state, "allow_fresh_conversation": False})
    health_off = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health_off["allow_fresh_conversation"] is True
    db.write_daemon_state({**state, "heartbeat_at": "invalid"})
    assert (await call(session, "get_subagent_health", {}))["allow_fresh_conversation"] is False



@pytest.mark.parametrize("case", ["broken_db_symlink", "broken_bus_dir_symlink", "bus_dir_file", "corrupt_bus", "missing_bus"])
async def test_cancel_surfaces_host_activity_unavailable_on_broken_bus_paths(session, project, tmp_path, monkeypatch, case):
    tid = (await dispatch(session, project, host_commands=False))["task_id"]
    bus_dir = tmp_path / f"bus_{case}"
    monkeypatch.setenv("GEMINI_BUS_DIR", str(bus_dir))
    if case == "broken_db_symlink":
        bus_dir.mkdir()
        (bus_dir / "bus.db").symlink_to(tmp_path / "nonexistent_bus.db")
    elif case == "broken_bus_dir_symlink":
        bus_dir.symlink_to(tmp_path / "nonexistent_bus_dir")
    elif case == "bus_dir_file":
        bus_dir.write_text("not a dir")
    elif case == "corrupt_bus":
        bus_dir.mkdir()
        host_db.get_db_path().write_bytes(b"corrupt sqlite")
    res = await call(session, "cancel_subagent_task", {"task_id": tid, "cancel_host_commands": True})
    assert res["cancelled"] and res["cancelled_host_task_ids"] == []
    if case == "missing_bus":
        assert "host_activity_unavailable" not in res
    else:
        assert res["host_activity_unavailable"] is True


async def test_offline_host_telemetry_and_invalid_online_roots(session, project):
    state = {**host_db.read_host_state(), "degraded": True, "heartbeat_at": "2000-01-01"}
    host_db.write_host_state(state)
    host = (await call(session, "get_subagent_health", {}))["host"]
    assert not host["worker_alive"] and host["degraded"] is False
    assert host["allow_host_commands"] is None and host["allowed_roots"] is None
    for raw, expected in (([str(project), "relative"], None), ([str(project), str(project)], [str(project)])):
        host_db.write_host_state({**state, "heartbeat_at": db.utc_now_iso(), "allowed_roots": raw})
        host = (await call(session, "get_subagent_health", {}))["host"]
        assert host["worker_alive"] and host["allowed_roots"] == expected


async def test_health_string_allowed_roots_match_directory_policy(session, project):
    roots = [str(project.parent), str(project)]
    host_db.write_host_state({**host_db.read_host_state(), "allowed_roots": os.pathsep.join(roots)})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["host"]["allowed_roots"] == roots
    assert health["dual_allowlist"]["ok"] and health["dual_allowlist"]["matched_allowed_root"] == str(project)


async def test_external_unstamped_quarantine_blocks_probe(session, project, monkeypatch):
    monkeypatch.setattr(ax_client, "_probe", lambda argv: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(ax_client, "resolve_mount", lambda cwd: pytest.fail("quarantined helper executed"))
    error = await dispatch(session, project, "ax_helper_unavailable")
    assert "quarantined" in error["message"]
    assert not db.get_db_path().exists()


@pytest.mark.parametrize("name", ["conv_id", "model"])
async def test_surrounding_spaces_and_control_cwd_rejected(session, project, monkeypatch, name):
    monkeypatch.setattr(mcp_server, "_probe", lambda cwd: pytest.fail("unexpected probe"))
    for value in (" leading", "trailing "):
        await dispatch(session, project, "invalid_parameters", **{name: value})
    await call(session, "list_subagent_tasks", {"cwd": str(project) + "\n"}, "invalid_parameters")
    assert not db.get_db_path().exists()


async def test_readonly_mcp_lookups_zero_mutation_and_missing_db(session, project, tmp_path, monkeypatch):
    fresh_state = tmp_path / "never_created_lookup"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(fresh_state))
    await call(session, "get_subagent_status", {"task_id": MISSING}, "task_not_found")
    await call(session, "read_subagent_result", {"task_id": MISSING}, "task_not_found")
    listed = await session.call_tool("list_subagent_tasks", {})
    assert not listed.isError and not listed.content
    assert not fresh_state.exists()

    # Build a pre-migration non-WAL DB with relaxed permissions and verify _READ_ONLY tools mutate nothing.
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(tmp_path / "legacy_north"))
    task, _ = db.enqueue_subagent_task("pre-migration check", str(project))
    tid = task["id"]
    Path(task["task_dir"]).mkdir(parents=True)
    Path(task["result_path"]).write_text("legacy output\n", encoding="utf-8")
    db.append_task_log(tid, "claimed", "legacy log line")
    db_path = db.get_db_path()
    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA user_version=2")
    for suffix in ("-wal", "-shm", "-journal"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    db_path.chmod(0o644)
    db_path.parent.chmod(0o750)

    def tree_meta(root: Path):
        return {
            p.name: (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            for p in [root, *root.iterdir()]
            if (st := p.lstat())
        }

    before = tree_meta(db_path.parent)
    status = await call(session, "get_subagent_status", {"task_id": tid})
    assert status["found"] and status["result_bytes"] == len(b"legacy output\n") and "result_lines" not in status and "summary" not in status
    res_body = await call(session, "read_subagent_result", {"task_id": tid})
    assert res_body["content"] == "legacy output\n"
    log_body = await call(session, "read_subagent_result", {"task_id": tid, "source": "log"})
    assert "legacy log line" in log_body["content"]
    listed_item = await call(session, "list_subagent_tasks", {})
    assert listed_item["task_id"] == tid
    assert tree_meta(db_path.parent) == before
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"

    # Active rollback journal surfaces retryable db_busy without touching live files.
    monkeypatch.setenv("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", "100")
    journal = db_path.with_name(db_path.name + "-journal")
    journal.write_bytes(b"active")
    for tool, args in (
        ("get_subagent_status", {"task_id": tid}),
        ("read_subagent_result", {"task_id": tid}),
        ("list_subagent_tasks", {}),
    ):
        assert (await call(session, tool, args, "db_busy"))["retryable"]
    assert journal.read_bytes() == b"active"


@pytest.mark.parametrize("bad_id", ["sub_\u0661\u0662_deadbeef", "sub_\uff11\uff12_deadbeef"])
async def test_unicode_digit_task_ids_rejected(session, project, bad_id):
    assert db.SUBAGENT_TASK_ID_RE.fullmatch(bad_id) is None
    with pytest.raises(ValueError):
        db.get_task_log_path(bad_id)
    with pytest.raises(ValueError):
        db.safe_read_task_result(project, bad_id)
    with pytest.raises(ValueError):
        db.append_task_log(bad_id, "evt")
    for tool in ("get_subagent_status", "read_subagent_result", "cancel_subagent_task"):
        await call(session, tool, {"task_id": bad_id}, "invalid_parameters")


async def test_future_schema_version_and_wal_schema_ready(project):
    db_path = db.init_db()
    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    inspected = db.inspect_db_readonly()
    snap = db.readonly_subagent_snapshot()
    assert inspected["schema_version"] == snap["schema_version"] == 3
    assert inspected["schema_ready"] is False and snap["schema_ready"] is False

    # Case-insensitive WAL check on supplied snapshot.
    mem = sqlite3.connect(":memory:", factory=db.SnapshotConnection)
    mem.source_journal_mode = "WAL"
    db._install_schema(mem)
    assert db.inspect_db_readonly(connect_fn=lambda _: mem)["schema_ready"] is True

    # Future schema version (user_version = 4) is rejected on writable open and never downgraded.
    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA user_version = 4")
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported subagent schema version 4"):
        db.connect_db()
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported subagent schema version 4"):
        db.init_db()
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as future_mem:
        future_mem.execute("PRAGMA user_version = 4")
        with pytest.raises(sqlite3.DatabaseError, match="Cannot downgrade"):
            db._install_schema(future_mem)
    assert db.inspect_db_readonly()["schema_version"] == 4
    assert db.inspect_db_readonly()["schema_ready"] is False
    assert db.readonly_subagent_snapshot()["schema_version"] == 4
    assert db.readonly_subagent_snapshot()["schema_ready"] is False


async def test_unrestricted_roots_allows_empty_but_rejects_invalid(session, project, monkeypatch):
    base_host = host_db.read_host_state()
    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "0")
    host_db.write_host_state({**base_host, "allowed_roots": []})
    await dispatch(session, project, "allowed_roots_unconfigured")
    assert not db.get_db_path().exists()

    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "1")
    for empty_roots in ([], "", None):
        state = {**base_host}
        if empty_roots is None:
            state.pop("allowed_roots", None)
        else:
            state["allowed_roots"] = empty_roots
        host_db.write_host_state(state)
        health = await call(session, "get_subagent_health", {"cwd": str(project)})
        assert health["host"]["allowed_roots"] == []
        assert health["dual_allowlist"]["ok"] is True and health["dual_allowlist"]["host_commands_ready"] is True
        queued = await dispatch(session, project, host_commands=True)
        assert queued["status"] == "pending"

    for invalid_roots in (["relative"], [str(project), "relative"], "/ok:\n", 123):
        host_db.write_host_state({**base_host, "allowed_roots": invalid_roots})
        health = await call(session, "get_subagent_health", {"cwd": str(project)})
        assert health["dual_allowlist"]["ok"] is False
        assert health["dual_allowlist"]["error"] == "allowed_roots_unconfigured"
        assert health["dual_allowlist"]["host_commands_ready"] is False
        await dispatch(session, project, "allowed_roots_unconfigured", host_commands=True)


async def test_open_regular_rejects_foreign_owner_and_ancestor_symlink(session, project, tmp_path, monkeypatch):
    task, _ = db.enqueue_subagent_task("owner check", str(project))
    tid = task["id"]
    Path(task["task_dir"]).mkdir(parents=True)
    result_path = Path(task["result_path"])
    result_path.write_text("owned output\n", encoding="utf-8")

    # Foreign-owned result.md is refused by _open_regular and unavailable via MCP.
    result_ino = result_path.stat().st_ino
    real_fstat = os.fstat

    def foreign_result_fstat(fd):
        st = real_fstat(fd)
        if st.st_ino == result_ino:
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
            )
        return st

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", foreign_result_fstat)
        with pytest.raises(OSError, match="foreign"):
            db.safe_read_regular_file(result_path)
        with pytest.raises(OSError, match="foreign"):
            db.safe_read_task_result(project, tid)
        status = await call(session, "get_subagent_status", {"task_id": tid})
        assert "summary" not in status and "result_bytes" not in status
        await call(session, "read_subagent_result", {"task_id": tid}, "file_unavailable")

    # Non-.gemini-task file under a symlinked ancestor directory is refused via _directory_fd pinning.
    real_dir = tmp_path / "real_logs"
    (real_dir / "nested").mkdir(parents=True)
    target_file = real_dir / "nested" / "entry.log"
    target_file.write_bytes(b"secret")
    link_dir = tmp_path / "link_logs"
    link_dir.symlink_to(real_dir)
    with pytest.raises(OSError):
        db.safe_read_regular_file(link_dir / "nested" / "entry.log")


async def test_health_mount_pool_matches_via_same_workspace_and_db_rejects_nul_prompt(session, project, monkeypatch):
    with pytest.raises(ValueError, match="NUL"):
        db.enqueue_subagent_task("bad\0prompt", str(project))

    root = str(project.parent)
    alias_mount = str(project.parent.with_name(project.parent.name.upper()))
    assert db.lease_pool_entry("c-exact", "old", root)
    assert db.release_pool_entry("c-exact", task_id="old")
    assert db.lease_pool_entry("c-alias", "live", alias_mount)
    orig_same = mcp_server.same_workspace
    monkeypatch.setattr(
        mcp_server,
        "same_workspace",
        lambda a, b: {a, b} == {root, alias_mount} or orig_same(a, b),
    )
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["mount_pool"] == {"idle": 1, "available": 1, "reserved": 0, "busy": 1, "unhealthy": 0}


@pytest.mark.parametrize(
    ("terminal_status", "exit_code", "ax_invoked"),
    [
        ("timed_out", 124, False),
        ("interrupted", 14, False),
        ("failed", 16, False),
        ("failed", 17, False),
        ("failed", 13, True),
        ("failed", None, True),
    ],
)
async def test_late_result_reconciles_eligible_terminal_tasks(
    session, project, monkeypatch, terminal_status, exit_code, ax_invoked
):
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    tid = (await dispatch(session, project, host_commands=False))["task_id"]
    conv_id = f"c-reconcile-{terminal_status}-{exit_code}"
    assert db.lease_pool_entry(conv_id, tid, str(project.parent))
    with db._transaction(None) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET status='running', conv_id=?, ax_invoked_at=? WHERE id=?",
            (conv_id, db.utc_now_iso() if ax_invoked else None, tid),
        )
    db.complete_subagent_task(tid, terminal_status, exit_code=exit_code, error="stopped early")
    # Simulate a lingering pool lease still bound to this task so reconciliation proves lease release.
    with db._transaction(None) as conn:
        conn.execute("UPDATE conv_pool SET status='busy', task_id=? WHERE conv_id=?", (tid, conv_id))

    result_path = project / ".gemini-task" / tid / "result.md"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text("Late finished findings\nDONE\n", encoding="utf-8")

    status = await call(session, "get_subagent_status", {"task_id": tid})
    assert status["status"] == "done" and status["exit_code"] == 0 and status.get("reconciled") is True
    assert "error" not in status and "result_has_done" not in status
    assert db.get_subagent_task(tid)["status"] == "done"
    assert db.get_pool_entry(conv_id)["status"] == "idle"
    assert "[reconciled_done]" in db.get_task_log_path(tid).read_text(encoding="utf-8")


async def test_late_result_reconciliation_rejects_cancelled_other_failures_and_unsafe_files(
    session, project, tmp_path, monkeypatch
):
    monkeypatch.setattr(db.time, "sleep", lambda _: None)
    # 1. Cancelled, cancelled-interrupted, pre-UI failed (ax_invoked_at NULL), and oversized failed(15) never reconcile.
    for status_name, code, mark_cancel, ax_invoked in (
        ("cancelled", 130, True, True),
        ("interrupted", 14, True, True),
        ("failed", 13, False, False),
        ("failed", 15, False, True),
    ):
        tid = (await dispatch(session, project, host_commands=False))["task_id"]
        if mark_cancel:
            db.request_cancel_subagent_task(tid)
        if status_name != "cancelled":
            with db._transaction(None) as conn:
                conn.execute(
                    "UPDATE subagent_tasks SET status=?, exit_code=?, ax_invoked_at=?, error='err' WHERE id=?",
                    (status_name, code, db.utc_now_iso() if ax_invoked else None, tid),
                )
        result_path = project / ".gemini-task" / tid / "result.md"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text("Body\nDONE\n", encoding="utf-8")
        res = await call(session, "get_subagent_status", {"task_id": tid})
        assert res["status"] == status_name and "reconciled" not in res
        assert res["result_has_done"] is True

    # 2. Incomplete result.md reports result_has_done=False and stays timed_out.
    tid_inc = (await dispatch(session, project, host_commands=False))["task_id"]
    db.complete_subagent_task(tid_inc, "timed_out", exit_code=124, error="timeout")
    p_inc = project / ".gemini-task" / tid_inc / "result.md"
    p_inc.parent.mkdir(parents=True, exist_ok=True)
    p_inc.write_text("Still writing without marker\n", encoding="utf-8")
    res_inc = await call(session, "get_subagent_status", {"task_id": tid_inc})
    assert res_inc["status"] == "timed_out" and res_inc["result_has_done"] is False

    # 3. Oversized (> 2 MiB) result.md refuses reconciliation and reports result_has_done=False.
    tid_big = (await dispatch(session, project, host_commands=False))["task_id"]
    db.complete_subagent_task(tid_big, "timed_out", exit_code=124, error="timeout")
    p_big = project / ".gemini-task" / tid_big / "result.md"
    p_big.parent.mkdir(parents=True, exist_ok=True)
    p_big.write_bytes(b"a" * (db.MAX_RESULT_BYTES + 10) + b"\nDONE\n")
    res_big = await call(session, "get_subagent_status", {"task_id": tid_big})
    assert res_big["status"] == "timed_out" and res_big["file_truncated"] is True and res_big["result_has_done"] is False

    # 4. Symlinked and hardlinked result.md refuse reconciliation.
    for link_kind in ("symlink", "hardlink"):
        tid_lnk = (await dispatch(session, project, host_commands=False))["task_id"]
        db.complete_subagent_task(tid_lnk, "timed_out", exit_code=124, error="timeout")
        target = tmp_path / f"target_{link_kind}.md"
        target.write_text("sneaky\nDONE\n", encoding="utf-8")
        p_lnk = project / ".gemini-task" / tid_lnk / "result.md"
        p_lnk.parent.mkdir(parents=True, exist_ok=True)
        if link_kind == "symlink":
            p_lnk.symlink_to(target)
        else:
            os.link(target, p_lnk)
        res_lnk = await call(session, "get_subagent_status", {"task_id": tid_lnk})
        assert res_lnk["status"] == "timed_out" and "reconciled" not in res_lnk


async def test_health_omits_landmarks_from_daemon_ax_check(session, project):
    state = db.read_daemon_state() or {}
    ax_check = dict(state.get("ax_check") or {"ok": True, "code": 0, "trusted": True, "gemini_running": True})
    ax_check["landmarks"] = {"sidebar_list": {"found": True, "count": 3}, "input_field": {"found": True, "count": 1}}
    db.write_daemon_state({**state, "ax_check": ax_check})
    health = await call(session, "get_subagent_health", {"cwd": str(project)})
    assert health["ax"]["ok"] is True and "landmarks" not in health["ax"]
