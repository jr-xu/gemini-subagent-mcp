"""Offline supervisor E2E. AX commands use a scripted double."""

import fcntl
import inspect
import json
import logging
import os
import plistlib
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import dir_snapshot, quarantine, wait_until

from gemini_subagent.host import db as host
from gemini_subagent.host import env as host_env
from gemini_subagent.host.env import probe_workspace_key
from gemini_subagent.subagent import ax_client, daemon as daemon_mod, db, driver, policy
from gemini_subagent.subagent.ax_client import run_helper_json
from gemini_subagent.subagent.daemon import (
    SubagentDaemon,
    SubagentDaemonConfig,
    _is_ambiguous_send,
    _open_lock,
    _Watch,
    acquire_daemon_lock,
    release_daemon_lock,
)


def fake_ax(root, args):
    """Share the same plan, call log and hold files with the subprocess smoke tests."""
    plan = json.loads((root / "plan.json").read_text())
    cmd = args[0]

    def opt(key, default=None):
        return args[args.index(key) + 1] if key in args else default

    def opts(key):
        return [args[i + 1] for i, item in enumerate(args[:-1]) if item == key]

    def reply(code=0, **fields):
        return code, dict(ok=not code, code=code, **fields)

    mount = Path(opt("--dir", "."))
    conv = opt("--conv-id")
    if cmd == "dispatch":
        marker = root / "dispatch-count"
        count = int(marker.read_text()) + 1 if marker.exists() else 1
        marker.write_text(str(count))
        conv = f"fresh-{count}"
    tools = opts("--approve-tool")
    inspect_attention = "--inspect-attention" in args
    prompt_file = opt("--prompt-file")
    event = dict(
        cmd=cmd,
        args=args,
        conv=conv,
        tool=tools[0] if tools else None,
        tools=tools,
        inspect_attention=inspect_attention,
        require_host_prefixed="--require-host-prefixed" in args,
    )
    card_idx = None
    if cmd == "conv-status":
        mode = plan.get("status", "working")
        seq = plan.get("status_seq")
        if seq:
            marker = root / "status-seq-idx"
            idx = int(marker.read_text()) if marker.exists() else 0
            marker.write_text(str(idx + 1))
            mode = seq[min(idx, len(seq) - 1)]
        cards = plan.get("card_seq")
        if cards:
            card_marker = root / "card-seq-idx"
            card_idx = int(card_marker.read_text()) if card_marker.exists() else 0
            if card_idx < len(cards):
                mode, plan["card"] = "card", cards[card_idx]
            else:
                mode = "working"
        event["mode"] = mode
    if prompt_file:
        prompt = Path(prompt_file).read_text()
        event["prompt"] = prompt
        path = re.search(r"Read (.*?\.gemini-task/sub_[0-9]+_[0-9a-f]{8})/brief.md", prompt)
        task_dir = mount / path[1]
        event["brief"] = (task_dir / "brief.md").read_text()
        database = Path(os.environ["SUBAGENT_STATE_DIR"]) / "subagent.db"
        with closing(sqlite3.connect(database, timeout=0.3)) as conn:
            # Prove the fence is visible and there is no writer transaction across AX.
            conn.execute("BEGIN IMMEDIATE")
            event["fence"], event["status"] = conn.execute(
                "SELECT ax_invoked_at, status FROM subagent_tasks WHERE id=?", (task_dir.name,)
            ).fetchone()
            conn.rollback()
    with (root / "calls.jsonl").open("a") as log:
        log.write(json.dumps(event) + "\n")

    deadline = time.monotonic() + 6
    operation = "approve" if tools or inspect_attention else cmd
    while (root / ("hold-" + operation)).exists() and time.monotonic() < deadline:
        time.sleep(0.002)

    if cmd == "resolve-mount":
        connected = plan.get("mount", str(mount))
        return reply(mount_dir=connected, connected_folders=[connected], target_dir=str(mount))
    if cmd == "check":
        check_plan = plan.get("check_payload")
        if isinstance(check_plan, dict):
            code = int(check_plan.get("code", 0))
            payload = {k: v for k, v in check_plan.items() if k != "code"}
            return reply(code, **payload)
        return reply(
            gemini_running=plan.get("running", True),
            trusted=True,
            gemini_installed=True,
            active_user_alias=plan.get("alias", "default"),
            connected_folders=[plan.get("mount", str(root / "repo"))],
            screen_locked=False,
            display_asleep=False,
            password_required=False,
        )
    if cmd in ("dispatch", "continue-conv"):
        if cmd == "continue-conv" and plan.get("continue_display_asleep"):
            return reply(11, display_asleep=True, error="display_asleep")
        if cmd == "continue-conv" and plan.get("continue_not_idle"):
            marker = root / "continue-count"
            count = int(marker.read_text()) if marker.exists() else 0
            marker.write_text(str(count + 1))
            if count < plan["continue_not_idle"]:
                return reply(
                    conv_id=conv,
                    continued=False,
                    in_progress=True,
                    mount_dir=str(mount),
                    needs_attention=plan.get("needs_attention", False),
                    has_stop_button=True,
                    sidebar_busy=True,
                )
        if cmd == "continue-conv" and plan.get("continue_error"):
            return reply(plan["continue_error"], error="before send", continued=False)
        if plan.get("maybe_sent"):
            return reply(14, error="send unconfirmed (MAYBE_SENT)", conv_id=plan.get("maybe_conv"))
        if plan.get("finish") == cmd:
            (task_dir / "result.md").write_text("offline result\n**DONE**\n")
        if cmd == "dispatch":
            return reply(conv_id=conv, dispatch_mode="fresh", mount_dir=str(mount))
        return reply(conv_id=conv, continued=True, mount_dir=str(mount))
    return fake_conversation_reply(root, plan, event, card_idx, reply)


def fake_conversation_reply(root, plan, event, card_idx, reply):
    cmd, conv = event["cmd"], event["conv"]
    if cmd == "conv-status":
        mode, tools = event["mode"], event["tools"]
        inspect_attention = event["inspect_attention"]
        if tools and plan.get("approval_failure"):
            code, fields = plan["approval_failure"]
            return reply(code, **fields)
        info = dict(gemini_running=True, conv_found=True, conv_id=conv, in_progress=True, needs_attention=False)
        if mode == "closed":
            info.update(gemini_running=False, conv_found=False, in_progress=False)
        elif mode == "missing":
            info.update(conv_found=False, in_progress=False)
        elif mode in ("screen_locked", "password_required", "display_asleep"):
            return reply(11, **{mode: True})
        elif mode == "attention":
            info.update(needs_attention=True, in_progress=False)
        elif mode == "idle":
            info["in_progress"] = False
        elif mode == "card":
            raw = plan["card"]
            # Swift reports the tool name extracted from a confirmation title.
            if title := re.fullmatch(r"Run (.+)[?？]", raw, re.IGNORECASE):
                raw = title[1]
            canonical = policy.canonicalize_tool_name(raw)
            prefixed = policy.is_host_prefixed_tool(raw)
            unselected = bool(plan.get("unselected"))
            selected_marker = root / "selected-conv"
            if plan.get("select_on_inspect") and inspect_attention:
                selected_marker.write_text(conv)
            already_selected = (
                bool(plan.get("select_on_inspect")) and selected_marker.exists() and selected_marker.read_text() == conv
            )
            if unselected and not inspect_attention and not already_selected:
                info.update(
                    is_selected=False,
                    needs_attention=True,
                    sidebar_needs_attention=bool(plan.get("sidebar_needs_attention", True)),
                    in_progress=False,
                )
            elif (
                canonical in tools
                and not ("--deny-host-prefixed" in event["args"] and prefixed)
                and (not event["require_host_prefixed"] or prefixed)
                and not plan.get("click_fails")
            ):
                if card_idx is not None:
                    (root / "card-seq-idx").write_text(str(card_idx + 1))
                info.update(is_selected=True, tool_allowed=raw)
                if plan.get("post_click_error"):
                    return reply(14, error="snapshot failed after Allow", tool_allowed=raw)
            else:
                info.update(is_selected=True, pending_tool_confirmation=raw, needs_attention=True, in_progress=False)
                if plan.get("click_fails") and tools:
                    return reply(int(plan.get("click_fail_code", 0)), **info)
        return reply(**info)
    if cmd == "stop-conv":
        if plan.get("stop_fail"):
            return reply(int(plan.get("stop_fail_code", 14)), stopped=False, conv_id=conv, error=plan["stop_fail"])
        return reply(stopped=True, conv_id=conv)
    return reply(2, error="unexpected command")


def wait_task(tid, **expected):
    def match():
        task = db.get_subagent_task(tid)
        if all(task[k] == v for k, v in expected.items()):
            return task
        if task["status"] in db.TERMINAL_STATUSES:
            pytest.fail(f"Unexpected terminal task while awaiting {expected}: {task}")

    return wait_until(match, timeout=6)


def stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class Offline:
    def __init__(self, root):
        self.root = root
        self.repo = root / "repo"
        self.other = root / "other"
        self.plan()

    def plan(self, **values):
        tmp = self.root / "plan.tmp"
        tmp.write_text(json.dumps(values))
        tmp.replace(self.root / "plan.json")

    def calls(self, command=None):
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        events = [json.loads(line) for line in log.read_text().splitlines()]
        return [e for e in events if not command or e["cmd"] == command]

    def host_state(self, **changes):
        host.write_host_state(
            dict({"heartbeat_at": stamp(), "allowed_roots": [str(self.root)], "allow_host_commands": True}, **changes)
        )

    def enqueue(self, repo=None, **kwargs):
        kwargs.setdefault("host_commands", False)
        task, _ = db.enqueue_subagent_task("do the work", str(repo or self.repo), **kwargs)
        return task["id"]

    def seed_running(self, repo=None, conv="c1", **kwargs):
        repo = repo or self.repo
        tid = self.enqueue(repo, workspace_key=str(repo), mount_dir=str(repo), **kwargs)
        assert db.claim_next_subagent_task()["id"] == tid
        driver.prepare_task_dir(repo, tid, "do the work")
        assert db.mark_subagent_ax_invoked(tid)
        assert db.lease_pool_entry(conv, tid, str(repo))
        db.mark_subagent_running(tid, conv, app_state="working")
        return tid

    def start_shell(self, repo=None):
        cwd = str(repo or self.repo)
        row, _ = host.enqueue_command("test fixture only", cwd, workspace_key=cwd)
        assert host.claim_next_task()["id"] == row["id"]
        return row["id"]

    @contextmanager
    def run(self, **changes):
        config = replace(SubagentDaemonConfig.from_env(), **changes)
        daemon = SubagentDaemon(config)
        # Keep priority ordering and blocking semantics, but poll for shutdown more often.
        get_job = daemon._jobs.get
        daemon._jobs.get = lambda *, timeout: get_job(timeout=min(timeout, 0.005))
        thread = threading.Thread(target=daemon.run_forever)
        thread.start()
        try:
            wait_until(lambda: db.read_daemon_state() and thread.is_alive())
            yield daemon
        finally:
            for path in self.root.glob("hold-*"):
                path.unlink(missing_ok=True)
            daemon.stop()
            thread.join(timeout=7)
            assert not thread.is_alive()


@pytest.fixture
def offline(tmp_path, monkeypatch):
    # Pin all app, worker, helper, Git and SQLite state inside this test's private tree.
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_BUS_DIR", str(tmp_path / "bus"))
    monkeypatch.setenv("SUBAGENT_POLL_INTERVAL", "0.015")
    monkeypatch.setenv("SUBAGENT_ATTENTION_POLL_FAST_SEC", "0.015")
    monkeypatch.setenv("SUBAGENT_ATTENTION_POLL_SLOW_SEC", "0.04")
    monkeypatch.setenv("SUBAGENT_HEARTBEAT_INTERVAL", "0.04")
    rig = Offline(tmp_path)
    rig.repo.mkdir()
    rig.other.mkdir()

    def probe(cwd, env_path=None):
        return host_env.WorkspaceProbeResult(workspace_key=os.path.realpath(cwd), status="git_root")

    monkeypatch.setattr(host_env, "probe_workspace_key", probe)
    monkeypatch.setattr(ax_client, "run_helper_json", lambda argv: fake_ax(tmp_path, argv))
    db.init_db()
    # As in run_forever, keep the WAL open between independent transactions.
    with closing(db.connect_db()):
        yield rig


@pytest.fixture(scope="session")
def ax_executable(tmp_path_factory):
    helper = tmp_path_factory.mktemp("daemon-helper") / "ax_helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, re, sqlite3, sys, time\n"
        "from contextlib import closing\n"
        "from pathlib import Path\n"
        "from gemini_subagent.subagent import policy\n"
        + inspect.getsource(fake_ax)
        + inspect.getsource(fake_conversation_reply)
        + 'code, payload = fake_ax(Path(os.environ["SUBAGENT_STATE_DIR"]).parent, sys.argv[1:])\n'
        "print(json.dumps(payload))\n"
        "sys.exit(code)\n"
    )
    helper.chmod(0o700)
    return helper


@pytest.fixture
def subprocess_ax(offline, ax_executable, monkeypatch):
    monkeypatch.setenv("GEMINI_SUBAGENT_HELPER_BIN", str(ax_executable))
    monkeypatch.setattr(ax_client, "run_helper_json", run_helper_json)


def write_done(tid):
    Path(db.get_subagent_task(tid)["result_path"]).write_text("finished\nDONE\n")


def test_handoff_done_recheck(offline):
    tid = offline.enqueue()
    directory, brief, result = driver.prepare_task_dir(offline.repo, tid, "hello")
    assert brief.read_text() == "hello"
    assert stat.S_IMODE(brief.stat().st_mode) == 0o600
    assert driver.touch_alive_file(directory).read_text().strip()
    assert not driver.check_result_done(offline.repo, tid)[0]
    result.write_text("partial\n **`DONE`** \t\r\n\n")
    done, detail, _ = driver.check_result_done(offline.repo, tid)
    assert done and detail == "DONE"
    result.write_text("DONE\nstill writing")
    assert not driver.check_result_done(offline.repo, tid)[0]
    result.write_bytes(b"a" * (2 * 1024 * 1024 - 5) + b"\nDONE\nmore")
    assert not driver.check_result_done(offline.repo, tid)[0]
    with pytest.raises(ValueError):
        driver.prepare_task_dir(offline.repo, "../../outside", "no")


@pytest.mark.parametrize("link", ["ancestor", ".gemini-task", "task", "brief.md", ".alive", "result.md"])
def test_no_symlink_handoff(offline, link):
    tid = offline.enqueue()
    if link == "ancestor":
        project = offline.other / "project"
        project.mkdir()
        _, brief, result = driver.prepare_task_dir(project, tid, "private")
        result.write_text("private\nDONE")
        alias = offline.root / "alias"
        alias.symlink_to(offline.other)
        redirected = alias / project.name
        with pytest.raises(OSError):
            driver.prepare_task_dir(redirected, tid, "must not write")
        assert brief.read_text() == "private"
        assert not driver.check_result_done(redirected, tid)[0]
        return
    directory = offline.repo / ".gemini-task" / tid
    secret = offline.root / "secret"
    if link in (".gemini-task", "task"):
        secret.mkdir()
        target = directory if link == "task" else directory.parent
    else:
        secret.write_text("private\nDONE")
        target = directory / link
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(secret)
    if link == "result.md":
        done, _, text = driver.check_result_done(offline.repo, tid)
        assert not done and not text
        with pytest.raises(OSError):
            driver.prepare_task_dir(offline.repo, tid, "must not write")
    else:
        with pytest.raises(OSError):
            if link == ".alive":
                driver.touch_alive_file(directory)
            else:
                driver.prepare_task_dir(offline.repo, tid, "must not write")
    if secret.is_dir():
        assert not list(secret.iterdir())
    else:
        assert secret.read_text() == "private\nDONE"


@pytest.mark.parametrize(
    "builder",
    [
        driver.build_opening_prompt,
        driver.build_followup_prompt,
        driver.build_continue_prompt,
    ],
)
def test_prompts_have_mount_markers_and_scoped_route(offline, builder):
    tid = offline.enqueue()
    for mount in (offline.repo, offline.root):
        plain = builder(offline.repo, str(mount), tid, host_commands_ready=False)
        assert f".gemini-task/{tid}/brief.md" in plain and "result.md" in plain and "DONE" in plain
        assert any(str(mount) + suffix in plain for suffix in ("/", ")", "）"))
        assert "gemini-bus" not in plain and "run_host_command" not in plain
        routed = builder(offline.repo, str(mount), tid, host_commands_ready=True)
        assert routed.count("gemini-bus") == 1
        assert routed.count(f'run_host_command(cwd="{offline.repo}")') == 1


def seed_idle_lease(conv, mount):
    assert db.lease_pool_entry(conv, "previous", str(mount))
    assert db.release_pool_entry(conv, task_id="previous")


def test_end_to_end_fresh_and_host_route(offline, subprocess_ax):
    offline.host_state()
    offline.plan(mount=str(offline.root))
    seed_idle_lease("previous", offline.root)
    tid = offline.enqueue(host_commands=True, model="pro")
    with offline.run():
        task = wait_task(tid, status="running")
        assert task["conv_id"] == "fresh-1" and task["mount_dir"] == str(offline.root)
        assert task["dispatch_mode"] == "fresh"
        lease = db.get_pool_entry("fresh-1")
        assert lease["status"] == "busy" and lease["task_id"] == tid
        (call,) = offline.calls("dispatch")
        assert call["fence"] == task["ax_invoked_at"] and call["status"] == "dispatching"
        assert call["brief"] == "do the work"
        assert "--skip-post-wait" in call["args"] and "pro" in call["args"]
        assert call["args"] == [
            "dispatch",
            "--dir",
            str(offline.root),
            "--prompt-file",
            call["args"][4],
            "--model",
            "pro",
            "--skip-post-wait",
        ]
        assert call["prompt"].startswith("Task: do the work\nProject working directory: ")
        assert f"repo/.gemini-task/{tid}/brief.md" in call["prompt"]
        assert f'run_host_command(cwd="{offline.repo}")' in call["prompt"]
        write_done(tid)
        wait_task(tid, status="done", exit_code=0)
    lease = db.get_pool_entry("fresh-1")
    assert lease["status"] == "idle" and lease["task_id"] is None
    assert db.get_pool_entry("previous")["status"] == "idle"
    assert not host.get_db_path().exists()


def test_followup_uses_explicit_conversation_and_fence(offline, subprocess_ax):
    seed_idle_lease("slot", offline.repo)
    offline.host_state()
    offline.plan(finish="continue-conv")
    tid = offline.enqueue(conv_id="slot")
    with offline.run():
        wait_task(tid, status="done", conv_id="slot")
    (call,) = offline.calls("continue-conv")
    assert call["conv"] == "slot" and call["fence"] and call["status"] == "dispatching"
    assert "[Follow-up]" in call["prompt"] and "run_host_command" not in call["prompt"]
    assert not offline.calls("dispatch")


@pytest.mark.parametrize(
    "code,existing,cancel",
    [
        (0, True, True),
        (0, True, False),
        (0, False, True),
        (10, True, True),
        (11, False, True),
        (13, True, False),
        (14, True, True),
        (14, False, False),
        (127, True, False),
        (1, False, False),
    ],
)
def test_unsent_followup_restores_lease_before_handling_cancel(offline, code, existing, cancel):
    if existing:
        seed_idle_lease("slot", offline.repo)
    prior = db.get_pool_entry("slot")
    offline.plan(continue_not_idle=not code, continue_error=code, needs_attention=True)
    hold = offline.root / "hold-continue-conv"
    hold.touch()
    tid = offline.enqueue(conv_id="slot")
    with offline.run():
        (call,) = wait_until(lambda: offline.calls("continue-conv"))
        assert call["fence"] and db.get_pool_entry("slot")["task_id"] == tid
        if cancel:
            assert db.request_cancel_subagent_task(tid)["status"] == "cancelling"
        hold.unlink()
        wait_task(tid, status="cancelled" if cancel else "failed", exit_code=130 if cancel else code or 18)
    assert not offline.calls("stop-conv") and not offline.calls("conv-status")
    restored = db.get_pool_entry("slot")
    if existing:
        assert restored == prior and restored["status"] == "idle"
    else:
        assert restored is None


@pytest.mark.parametrize("operation", ["dispatch", "followup", "continue-conv"])
@pytest.mark.parametrize(
    "code,error,extra",
    [
        (124, "AX helper timed out", {"ambiguous": True}),
        (-9, "AX helper killed by signal 9", {"ambiguous": True}),
        (1, "Invalid AX helper JSON", {"ambiguous": True}),
        (124, "timeout", {"conv_id": "c1"}),
        (-15, "terminated", {"conv_id": "c1"}),
        (14, "MAYBE_SENT", {}),
    ],
)
def test_ambiguous_send_is_never_retried_or_released_while_active(offline, monkeypatch, operation, code, error, extra):
    calls = []
    initial = operation != "continue-conv"
    # A dispatcher may have no conversation ID after a crash. A followup always has its target.
    known = operation != "dispatch" or "conv_id" in extra

    def ambiguous(*args, **kwargs):
        calls.append(args)
        return code, {"ok": False, "error": error, **extra}

    if operation == "dispatch":
        monkeypatch.setattr(ax_client, "dispatch_prompt", ambiguous)
        tid = offline.enqueue()
    else:
        monkeypatch.setattr(ax_client, "continue_conversation", ambiguous)
        tid = offline.enqueue(conv_id="c1") if initial else offline.seed_running()
    offline.plan(status_seq=["working"] if initial else ["idle", "working"])
    with offline.run(continue_check_sec=0):
        if known:
            wait_task(tid, status="running", conv_id="c1", continue_count=int(not initial))
            wait_until(lambda: any(c["mode"] == "working" and c["conv"] == "c1" for c in offline.calls("conv-status")))
            lease = db.get_pool_entry("c1")
            assert (lease["status"], lease["task_id"]) == ("busy", tid)
            write_done(tid)
            wait_task(tid, status="done")
        else:
            wait_task(tid, status="interrupted", app_state="maybe_sent", exit_code=14)
            assert not offline.calls("conv-status")
    assert len(calls) == 1 and not offline.calls("stop-conv")


@pytest.mark.parametrize("code", [1, 127])
def test_dispatch_build_or_spawn_error_is_definitely_unsent(offline, monkeypatch, code):
    monkeypatch.setattr(ax_client, "dispatch_prompt", lambda *a, **kw: (code, {"error": "before spawn"}))
    tid = offline.enqueue()
    with offline.run():
        wait_task(tid, status="failed", exit_code=code, ax_invoked_at=None)
    assert not offline.calls("conv-status") and not db.list_pool_entries()


@pytest.mark.parametrize("code", [0, 10, 11, 13, 14, 124, 127])
def test_cancel_during_confirmed_unsent_fresh_dispatch(offline, monkeypatch, code):
    tid = offline.enqueue()

    def fail_before_send(*args, **kwargs):
        assert db.get_subagent_task(tid)["ax_invoked_at"]
        assert db.request_cancel_subagent_task(tid)["status"] == "cancelling"
        return code, {"ok": False, "error": "before send", "ambiguous": False}

    monkeypatch.setattr(ax_client, "dispatch_prompt", fail_before_send)
    with offline.run():
        wait_task(tid, status="cancelled", exit_code=130, ax_invoked_at=None, redispatch_count=0)
    assert not offline.calls("stop-conv") and not db.list_pool_entries()


@pytest.mark.parametrize(
    "state", [{"heartbeat_at": stamp(-500)}, {"allow_host_commands": False}, {"allowed_roots": []}]
)
def test_required_host_unavailable_fails_closed(offline, state):
    offline.host_state(**state)
    tid = offline.enqueue(host_commands=True)
    with offline.run():
        wait_task(tid, status="failed", ax_invoked_at=None)
    assert not offline.calls("dispatch")


def test_two_lane_mutex_and_distinct_repositories(offline, monkeypatch):
    monkeypatch.setattr(host_env, "probe_workspace_key", probe_workspace_key)
    for project in (offline.repo, offline.other):
        subprocess.run(["git", "init", "--quiet", str(project)], check=True)
    child = offline.repo / "child"
    child.mkdir()
    busy = offline.start_shell()
    first = offline.enqueue(child)
    other = offline.enqueue(offline.other)
    with offline.run():
        wait_task(other, status="running")
        wait_task(first, status="pending", workspace_key=str(offline.repo))
        assert len(offline.calls("dispatch")) == 1
        assert host.complete_task(busy, "done", 0, "ok") == "committed"
        wait_task(first, status="running")
        assert db.get_subagent_task(other)["status"] == "running"
        second = offline.enqueue()
        # A running northbound task can immediately initiate its own southbound work.
        shell = offline.start_shell()
        wait_task(first, app_state="waiting_shell")
        write_done(first)
        wait_task(first, status="done")
        wait_task(second, status="pending", workspace_key=str(offline.repo))
        assert host.complete_task(shell, "done", 0, "ok") == "committed"
        wait_task(second, status="running")
        for tid in (second, other):
            write_done(tid)
            wait_task(tid, status="done")
    assert len(offline.calls("dispatch")) == 3


def test_quarantine_blocking_uses_readonly_snapshot(offline):
    quarantine(offline.repo, task_id="task", pgid=1, reason="offline")
    tid = offline.enqueue()
    path = host.get_db_path()
    before = dir_snapshot(path.parent, "bus.db*")
    with offline.run():
        wait_task(tid, status="pending", workspace_key=str(offline.repo))
        after = dir_snapshot(path.parent, "bus.db*")
        assert before == after and not offline.calls("dispatch")
        host.unlock_workspace(str(offline.repo))
        wait_task(tid, status="running")


def test_null_quarantine_requires_authoritative_bus(offline):
    offline.host_state(quarantined_workspaces=None)
    tid = offline.enqueue(workspace_key=str(offline.repo), host_commands=True)
    daemon = SubagentDaemon()
    assert not host.get_db_path().exists()
    assert daemon._host_snapshot()[3] is True
    daemon.tick()
    assert db.get_subagent_task(tid)["status"] == "pending"

    quarantine(offline.other, task_id="task", pgid=1, reason="offline")
    _, _, blocked, degraded, _ = daemon._host_snapshot()
    assert not degraded and blocked == {str(offline.other)}
    daemon.tick()
    task = db.get_subagent_task(tid)
    assert task["status"] == "dispatching"
    assert daemon._access(task, [str(offline.repo)], require_host=True)["host_commands_ready"]


@pytest.mark.parametrize("raw", ["invalid", ["bad"]])
def test_malformed_quarantine_without_bus_degrades(offline, raw):
    offline.host_state(quarantined_workspaces=raw)
    assert SubagentDaemon()._host_snapshot()[3] is True


def test_tick_shares_one_bus_snapshot_for_shell_progress_and_claims(offline, monkeypatch):
    first = offline.seed_running()
    second = offline.seed_running(offline.other, conv="c2")
    shell = offline.start_shell()
    db.update_subagent_progress(second, no_progress_continue_count=2, last_progress_at=stamp(-30))
    recent = offline.start_shell(offline.other)
    assert host.complete_task(recent, "done", 0, "ok") == "committed"
    blocked = offline.root / "blocked"
    free = offline.root / "free"
    blocked.mkdir()
    free.mkdir()
    quarantine(blocked, task_id="task", pgid=1, reason="offline")
    queued = offline.enqueue(blocked, workspace_key=str(blocked))
    ready = offline.enqueue(free, workspace_key=str(free))
    copies = []
    snapshot = host._readonly_snapshot

    def count_snapshot(path, *args, **kwargs):
        assert host._current_readonly_busy_timeout_ms() == 250
        copies.append(path)
        return snapshot(path, *args, **kwargs)

    monkeypatch.setattr(host, "_readonly_snapshot", count_snapshot)
    daemon = SubagentDaemon()
    daemon.tick()
    assert copies == [host.get_db_path()]
    assert db.get_subagent_task(first)["app_state"] == "waiting_shell"
    assert db.get_subagent_task(second)["no_progress_continue_count"] == 0
    assert db.get_subagent_task(queued)["status"] == "pending"
    assert db.get_subagent_task(ready)["status"] == "dispatching"

    assert host.complete_task(shell, "done", 0, "ok") == "committed"
    host.unlock_workspace(str(blocked))
    daemon.tick()
    assert copies == [host.get_db_path()] * 2
    assert db.get_subagent_task(first)["app_state"] == "working"
    assert db.get_subagent_task(queued)["status"] == "dispatching"


def test_active_tick_honors_bus_unlock_before_next_host_heartbeat(offline):
    offline.seed_running()
    key = str(offline.other)
    quarantine(offline.other, task_id="task", pgid=1, reason="offline")
    offline.host_state(quarantined_workspaces=[{"workspace_key": key}])
    tid = offline.enqueue(offline.other, workspace_key=key, host_commands=True)
    daemon = SubagentDaemon()
    daemon.tick()
    assert db.get_subagent_task(tid)["status"] == "pending"
    assert host.unlock_workspace(key) == [key]
    assert host.read_host_state()["quarantined_workspaces"] == [{"workspace_key": key}]
    daemon.tick()
    task = db.get_subagent_task(tid)
    assert task["status"] == "dispatching"
    assert daemon._access(task, [key], require_host=True)["host_commands_ready"]


def test_active_tick_defers_claim_if_host_tasks_table_is_missing(offline):
    offline.seed_running()
    offline.host_state(quarantined_workspaces=[])
    with closing(sqlite3.connect(host.get_db_path())) as conn:
        conn.execute("CREATE TABLE other (value TEXT)")
    tid = offline.enqueue(offline.other, workspace_key=str(offline.other))
    daemon = SubagentDaemon()
    daemon.tick()
    assert db.get_subagent_task(tid)["status"] == "pending"
    _, _, _, degraded, error = daemon._host_snapshot()
    assert degraded and "tasks" in error


def test_tick_skips_snapshot_while_only_dispatch_is_in_flight(offline, monkeypatch):
    tid = offline.enqueue(workspace_key=str(offline.repo))
    daemon = SubagentDaemon()
    daemon.tick()
    assert daemon._watches[tid].operation == "dispatch"
    monkeypatch.setattr(host, "connect_db_readonly", lambda *_: pytest.fail("Unneeded bus snapshot"))
    daemon.tick()
    assert db.get_subagent_task(tid)["status"] == "dispatching"


def test_active_tick_respects_bus_paths_and_pending_expiry(offline):
    offline.seed_running()
    offline.host_state(quarantined_workspaces=None)
    shell, _ = host.enqueue_command("queued", str(offline.other), workspace_key=str(offline.other))
    queued = offline.enqueue(offline.other, workspace_key=str(offline.other))
    daemon = SubagentDaemon()
    daemon.tick()
    assert db.get_subagent_task(queued)["status"] == "pending"
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET queue_expires_at=? WHERE id=?", (stamp(-1), shell["id"]))
        conn.execute("INSERT INTO workspace_quarantine VALUES (?, 'task', 1, ?, 'offline')", ("bad\0key", stamp()))
    daemon.tick()
    assert db.get_subagent_task(queued)["status"] == "pending"
    with closing(host.connect_db()) as conn:
        conn.execute("DELETE FROM workspace_quarantine WHERE workspace_key=?", ("bad\0key",))
    daemon.tick()
    assert db.get_subagent_task(queued)["status"] == "dispatching"


@pytest.mark.parametrize("entry", [{"cwd": " "}, {"workspace_key": "bad\0key"}])
def test_invalid_quarantine_blocks_claim_and_host_access(offline, entry):
    offline.host_state(quarantined_workspaces=[entry])
    tid = offline.enqueue(workspace_key=str(offline.repo), host_commands=True)
    daemon = SubagentDaemon()
    daemon._claim(1)
    task = db.get_subagent_task(tid)
    assert task["status"] == "pending"
    access = daemon._access(task, [str(offline.repo)], require_host=True)
    assert access["host_db_degraded"] and not access["ok"] and not access["host_commands_ready"]
    offline.host_state(quarantined_workspaces=[{"cwd": str(offline.other)}])
    daemon._claim(1)
    assert db.get_subagent_task(tid)["status"] == "dispatching"


def test_waiting_shell_suppresses_stall_and_extends_deadline(offline):
    offline.plan(status="idle")
    tid = offline.seed_running()
    shell = offline.start_shell()
    db.update_subagent_progress(
        tid,
        no_progress_continue_count=2,
        conv_not_found_since=stamp(-700),
        deadline_at=stamp(-1),
        max_deadline_at=stamp(30),
    )
    with offline.run(continue_check_sec=0.01, extend_step_sec=10):
        task = wait_task(tid, status="running", app_state="waiting_shell", extended_count=1)
        assert task["deadline_at"] > stamp() and task["no_progress_continue_count"] == 0
        assert task["conv_not_found_since"] is None and task["last_progress_at"] >= task["started_at"]
        wait_until(lambda: (Path(task["task_dir"]) / ".alive").exists())
        wait_until(lambda: db.get_subagent_task(tid)["last_progress_at"] > task["last_progress_at"])
        assert not offline.calls("continue-conv")
        write_done(tid)
        wait_task(tid, status="done")
    assert host.get_task(shell)["status"] == "running" and not offline.calls("stop-conv")


@pytest.mark.parametrize("progress", ["result", "recent_shell", "none", "capped"])
def test_startup_deadline_and_activity(offline, progress):
    tid = offline.seed_running()
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET started_at=?, last_progress_at=? WHERE id=?",
            (stamp(-5), stamp(-5), tid),
        )
    if progress == "result":
        Path(db.get_subagent_task(tid)["result_path"]).write_text("ongoing")
    if progress in ("recent_shell", "capped"):
        shell = offline.start_shell()
        host.complete_task(shell, "done", 0, "ok")
    db.update_subagent_progress(tid, deadline_at=stamp(-2), max_deadline_at=stamp(-1 if progress == "capped" else 30))
    with offline.run():
        if progress in ("result", "recent_shell"):
            task = wait_task(tid, status="running", extended_count=1)
            assert task["deadline_at"] == task["max_deadline_at"]
        else:
            wait_task(tid, status="timed_out", exit_code=124)
            assert len(offline.calls("stop-conv")) == 1


def test_passive_deny_audits_once_and_times_out(offline):
    offline.host_state()
    offline.plan(status="card", card="Run Host Command")
    tid = offline.enqueue(host_commands=True, tool_approval_mode="allow_host_commands")
    with offline.run(needs_attention_fail_sec=0.18):
        task = wait_task(tid, app_state="awaiting_approval")
        assert task["needs_attention_since"] and task["auto_approvals_count"] == 0
        wait_task(tid, status="failed", exit_code=17, needs_attention_since=task["needs_attention_since"])
    calls = offline.calls("conv-status")
    assert len(calls) >= 2 and all("--approve-tool" not in event["args"] for event in calls)
    (audit,) = db.list_approval_audit(tid)
    assert (audit["decision"], audit["canonical_tool"], audit["policy"]) == ("deny", "run_host_command", "deny")


def test_approval_progress_survives_stale_deadline_tick(offline, monkeypatch):
    tid = offline.seed_running()
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET started_at=?, last_progress_at=?, deadline_at=?, max_deadline_at=? WHERE id=?",
            (stamp(-900), stamp(-900), stamp(-1), stamp(60), tid),
        )
    stale = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    committed = threading.Event()
    release = threading.Event()
    writers = []
    monkeypatch.setattr(driver, "touch_alive_file", lambda path: writers.append(threading.current_thread()))

    def approve(task_id, operation, arg):
        assert task_id == tid and operation == "approve"
        daemon._record_tool_allowed(db.get_subagent_task(tid), "Get Task Status", "get_task_status")
        committed.set()
        assert release.wait(5)
        return 0, {"ok": True, "tool_allowed_recorded": True}

    monkeypatch.setattr(daemon, "_execute", approve)
    daemon._submit(stale, watch, "approve")
    approval = watch.future
    daemon._thread.start()
    try:
        assert committed.wait(5)
        assert not writers and approval.running()
        daemon._watch(stale)
        assert watch.stopping is None and watch.future is approval
        release.set()
        assert approval.result(timeout=5)[0] == 0
        daemon._watch(stale)
        fresh = db.get_subagent_task(tid)
        assert watch.stopping is None and fresh["extended_count"] == 1
        assert fresh["auto_approvals_count"] == 1 and fresh["last_progress_at"] > fresh["started_at"]
        assert db.list_approval_audit(tid)[0]["decision"] == "allow"
        assert writers == [threading.current_thread()]
    finally:
        release.set()
        daemon.stop()
        daemon._thread.join(timeout=5)


def test_readonly_policy_scoped_approval_then_deny(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    offline.plan(card_seq=["Get Task Status", "Run Host Command"])
    tid = offline.enqueue(tool_approval_mode="allow_host_commands", host_commands=True)
    with offline.run():
        task = wait_task(tid, auto_approvals_count=1, app_state="awaiting_approval")
        assert task["needs_attention_since"] and (Path(task["task_dir"]) / ".alive").exists()
    calls = offline.calls("conv-status")
    assert [e["tool"] for e in calls[:3]] == [None, "get_task_status", None]
    assert not any(e["tool"] for e in calls[3:])
    assert [e["decision"] for e in db.list_approval_audit(tid)] == ["deny", "allow"]


@pytest.mark.parametrize("restriction", ["cap", "quarantine", "host_state", "offline", "request", "app_only"])
def test_allowlist_ceiling_and_live_host_state(offline, monkeypatch, restriction):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "allowlist")
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "run_host_command")
    monkeypatch.setenv("SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN", "2")
    offline.host_state()
    tid = offline.enqueue(
        host_commands=restriction != "app_only",
        tool_approval_mode="readonly_only" if restriction == "request" else "allow_host_commands",
    )
    with offline.run(attention_poll_fast_sec=0.03):
        wait_task(tid, status="running")
        if restriction == "quarantine":
            quarantine(offline.repo, task_id="task", pgid=1, reason="offline")
        if restriction == "host_state":
            offline.host_state(quarantined_workspaces=[{"workspace_key": str(offline.repo)}])
        if restriction == "offline":
            offline.host_state(heartbeat_at=stamp(-500))
        offline.plan(status="card", card="Run Host Command")
        count = 2 if restriction == "cap" else 0
        wait_task(tid, app_state="awaiting_approval", auto_approvals_count=count)
    calls = offline.calls("conv-status")
    assert [e["tool"] for e in calls if e["tool"]] == ["run_host_command"] * count
    for event in calls:
        if event["tool"]:
            assert event["args"][-2:] == ["--approve-tool", "run_host_command"]
    audits = db.list_approval_audit(tid)
    assert [a["decision"] for a in audits] == ["deny"] + ["allow"] * count
    assert (
        audits[0]["reason"]
        == {
            "cap": "approval_limit_reached",
            "quarantine": "workspace_quarantined",
            "host_state": "workspace_quarantined",
            "offline": "host_worker_offline",
            "request": "tool_not_allowed",
            "app_only": "tool_not_allowed",
        }[restriction]
    )


@pytest.mark.parametrize("lost_race", [False, True])
def test_dispatch_recovery_accepts_sidebar_attention_and_handles_lost_race(offline, monkeypatch, lost_race):
    tid = offline.enqueue(workspace_key=str(offline.repo), conv_id="existing")
    task = db.claim_next_subagent_task()
    assert task["id"] == tid and db.mark_subagent_ax_invoked(tid)
    daemon = SubagentDaemon()
    future = Future()
    future.set_result((0, {"conv_found": True, "sidebar_needs_attention": True}, 0))
    daemon._watches[tid] = _Watch(0, 0, operation="conv-status", future=future)
    if lost_race:
        monkeypatch.setattr(db, "mark_subagent_running", lambda *a, **kw: None)
    daemon._watch(db.get_subagent_task(tid))
    task = db.get_subagent_task(tid)
    if lost_race:
        assert task["status"] == "dispatching"
    else:
        assert task["status"] == "running" and task["app_state"] == "needs_attention"


def test_recovery_disk_done_before_cancel_or_deadline(offline):
    tid = offline.seed_running()
    db.update_subagent_progress(tid, deadline_at=stamp(-1))
    db.request_cancel_subagent_task(tid)
    write_done(tid)
    with offline.run():
        wait_task(tid, status="done", exit_code=0)
    assert not [e for e in offline.calls() if e["cmd"] != "check"]
    (lease,) = db.list_pool_entries()
    assert lease["status"] == "idle" and lease["task_id"] is None


def test_recovery_running_adopted_with_persisted_counters(offline, monkeypatch):
    tid = offline.seed_running()
    orig_mono = time.monotonic
    offset = 0.0
    orig_helper = ax_client.run_helper_json

    def timed_helper(argv):
        nonlocal offset
        result = orig_helper(argv)
        if argv and argv[0] == "conv-status":
            offset += 0.05
        return result

    monkeypatch.setattr(ax_client, "run_helper_json", timed_helper)
    monkeypatch.setattr(
        daemon_mod,
        "time",
        SimpleNamespace(time=time.time, sleep=time.sleep, monotonic=lambda: orig_mono() + offset),
    )
    db.update_subagent_progress(tid, continue_count=4, extended_count=1, auto_approvals_count=3)
    with offline.run(attention_poll_fast_sec=0.1):
        wait_until(lambda: db.get_subagent_task(tid)["app_checked_at"])
        wait_until(lambda: db.read_daemon_state()["ax_latency_median_sec"] > 0)
        (adopted,) = db.list_pool_entries()
        assert adopted["task_id"] == tid and adopted["status"] == "busy"
        wait_task(tid, app_state="working", continue_count=4, extended_count=1, auto_approvals_count=3)
        write_done(tid)
        wait_task(tid, status="done")
    assert {e["cmd"] for e in offline.calls() if e["cmd"] != "check"} == {"conv-status"}


@pytest.mark.parametrize("scenario", ["before", "unknown", "missing", "active", "done"])
def test_recovery_dispatch_fence(offline, scenario):
    tid = offline.enqueue(workspace_key=str(offline.repo), mount_dir=str(offline.repo))
    assert db.claim_next_subagent_task()["id"] == tid
    driver.prepare_task_dir(offline.repo, tid, "do the work")
    if scenario != "before":
        assert db.mark_subagent_ax_invoked(tid)
    if scenario in ("missing", "active"):
        db.update_subagent_progress(tid, conv_id="c1")
    if scenario == "done":
        write_done(tid)
    offline.plan(status="missing" if scenario == "missing" else "working", finish="dispatch")
    with offline.run():
        if scenario in ("unknown", "missing"):
            wait_task(tid, status="interrupted", app_state="maybe_sent", exit_code=14)
        else:
            if scenario == "active":
                wait_task(tid, status="running")
                write_done(tid)
            wait_task(tid, status="done")
    assert len(offline.calls("dispatch")) == int(scenario == "before")
    assert not offline.calls("continue-conv")


@pytest.mark.parametrize(
    "outcome,status,exit_code", [("cancel", "cancelled", 130), ("oversized", "failed", 15), ("done", "done", 0)]
)
def test_recover_fenced_followup_with_only_target_id(offline, outcome, status, exit_code):
    tid = offline.enqueue(workspace_key=str(offline.repo), conv_id="target")
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    db.update_subagent_progress(tid, conv_id=None)
    _, _, result = driver.prepare_task_dir(offline.repo, tid, "work")
    if outcome == "cancel":
        db.request_cancel_subagent_task(tid)
    elif outcome == "oversized":
        result.write_bytes(b"x" * (driver.MAX_RESULT_BYTES + 1))
    else:
        write_done(tid)

    daemon = SubagentDaemon()
    daemon.recover_on_startup()
    watch = daemon._watches[tid]
    assert db.get_subagent_task(tid)["conv_id"] == "target"
    assert db.get_pool_entry("target")["task_id"] == tid
    if outcome == "done":
        watch.done_seen_at -= 1
    else:
        assert watch.operation == "stop-conv"
        watch.future.set_result((*daemon._execute(tid, watch.operation, ""), 0))
        assert [event["conv"] for event in offline.calls("stop-conv")] == ["target"]
    daemon._watch(db.get_subagent_task(tid))
    wait_task(tid, status=status, exit_code=exit_code)
    lease = db.get_pool_entry("target")
    assert (lease["status"], lease["task_id"]) == ("idle", None)


@pytest.mark.parametrize("mode", ["screen_locked", "password_required", "display_asleep", "closed", "missing", "attention"])
def test_status_recovery_no_app_restart(offline, mode):
    tid = offline.seed_running()
    offline.plan(status=mode)
    with offline.run(needs_attention_fail_sec=0.1, conv_lost_sec=0.1):
        if mode in ("screen_locked", "password_required", "display_asleep"):
            expected_state = "display_asleep" if mode == "display_asleep" else "screen_locked"
            wait_task(tid, status="running", app_state=expected_state)
            write_done(tid)
            wait_task(tid, status="done")
        elif mode == "closed":
            wait_task(tid, status="interrupted", exit_code=11)
        else:
            wait_task(tid, status="failed", exit_code=19 if mode == "missing" else 17)
    assert {e["cmd"] for e in offline.calls() if e["cmd"] != "check"} == {"conv-status"}


@pytest.mark.parametrize("finish", [True, False])
def test_idle_continue_and_limits(offline, finish):
    offline.plan(status="idle", finish="continue-conv" if finish else None)
    tid = offline.enqueue()
    with offline.run(continue_check_sec=0.07, max_no_progress_continues=1):
        if finish:
            wait_task(tid, status="done")
        else:
            wait_task(tid, status="failed", exit_code=16, continue_count=1, no_progress_continue_count=1)
    (event,) = offline.calls("continue-conv")
    assert event["status"] == "running" and "Continue completing" in event["prompt"]
    assert "gemini-bus" not in event["prompt"]


@pytest.mark.parametrize("mode", ["maybe_sent", "closed"])
def test_unconfirmed_or_closed_dispatch_is_never_retried(offline, mode):
    offline.plan(maybe_sent=mode == "maybe_sent", running=mode != "closed")
    tid = offline.enqueue()
    with offline.run():
        if mode == "maybe_sent":
            wait_task(tid, status="interrupted", app_state="maybe_sent", exit_code=14)
            assert "send unconfirmed (MAYBE_SENT)" in db.get_task_log_path(tid).read_text()
        else:
            wait_task(tid, status="failed", exit_code=11)
    calls = offline.calls("dispatch")
    assert len(calls) == int(mode == "maybe_sent")
    assert all(call["fence"] for call in calls)


@pytest.mark.parametrize("recovers", [True, False])
def test_host_db_degraded_after_claim_retries_only_before_fence(offline, monkeypatch, recovers):
    offline.host_state()
    offline.plan(finish="dispatch")
    tid = offline.enqueue(host_commands=True)
    read_snapshot = db.read_host_workspace_activity
    attempts = []

    def degraded_during_dispatch(bus_dir, **kwargs):
        snap = read_snapshot(bus_dir, **kwargs)
        task = db.get_subagent_task(tid)
        if task["status"] == "dispatching":
            attempts.append((task["redispatch_count"], task["ax_invoked_at"]))
            if not recovers or len(attempts) == 1:
                snap.update(degraded=True, error="snapshot unavailable")
        return snap

    monkeypatch.setattr(db, "read_host_workspace_activity", degraded_during_dispatch)
    monkeypatch.setattr(daemon_mod, "_HOST_RETRIES", 1)
    with offline.run():
        if recovers:
            wait_task(tid, status="done", redispatch_count=1)
        else:
            wait_task(tid, status="failed", redispatch_count=1, exit_code=13, ax_invoked_at=None)
    assert attempts == [(0, None), (1, None)]
    assert len(offline.calls("dispatch")) == int(recovers)


def test_dispatch_conflict_protects_live_lease_and_records_original_error(offline, monkeypatch):
    def conflict(*args, **kwargs):
        assert db.lease_pool_entry("raced", "another-task", str(offline.repo))
        return 14, {"ok": False, "conv_id": "raced", "error": "MAYBE_SENT: original", "switch_diag": ["lost focus"]}

    monkeypatch.setattr(ax_client, "dispatch_prompt", conflict)
    tid = offline.enqueue()
    with offline.run():
        wait_task(tid, status="interrupted", app_state="maybe_sent", exit_code=14, conv_id="raced")
    log = db.get_task_log_path(tid).read_text()
    assert "MAYBE_SENT: original" in log and "lost focus" in log and "raced" in log
    assert db.get_pool_entry("raced")["task_id"] == "another-task"
    assert not offline.calls("stop-conv") and not offline.calls("conv-status")


@pytest.mark.parametrize("stage", ["startup", "startup_running", "poll", "promote", "cancel", "dispatch"])
def test_fenced_dispatch_never_operates_on_another_tasks_lease(offline, stage):
    owner = offline.seed_running()
    lease = db.get_pool_entry("c1")
    tid = offline.enqueue(offline.other, workspace_key=str(offline.other))
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    assert not db.record_fresh_dispatch(tid, "c1", str(offline.other))
    daemon = SubagentDaemon()
    if stage in ("startup", "startup_running"):
        if stage == "startup_running":
            assert db.mark_subagent_running(tid, "c1")
        daemon.recover_on_startup()
        assert set(daemon._watches) == {owner}
        assert daemon._watches[owner].operation == "conv-status"
    else:
        if stage == "cancel":
            db.request_cancel_subagent_task(tid)
        if stage in ("promote", "dispatch"):
            future = Future()
            future.set_result((0, {"ok": True, "conv_found": True, "in_progress": True}, 0))
            operation = "conv-status" if stage == "promote" else "dispatch"
            daemon._watches[tid] = _Watch(0, 0, operation=operation, future=future)
        daemon._watch(db.get_subagent_task(tid))
        assert daemon._jobs.empty()
    conflict = db.get_subagent_task(tid)
    assert (conflict["status"], conflict["app_state"], conflict["exit_code"]) == ("interrupted", "maybe_sent", 14)
    assert db.get_subagent_task(owner)["status"] == "running"
    assert db.get_pool_entry("c1") == lease


@pytest.mark.parametrize(
    "operation,failing_call",
    [
        ("conflict", "get_subagent_task"),
        ("conflict", "complete_subagent_task"),
        ("unsent", "requeue_dispatching_task"),
        ("stop-conv", "complete_subagent_task"),
        ("continue-conv", "update_subagent_progress"),
        ("conv-status", "update_subagent_progress"),
        ("approve", "get_subagent_task"),
    ],
)
def test_completed_ax_reply_survives_transient_db_error(offline, monkeypatch, operation, failing_call):
    daemon = SubagentDaemon()
    future = Future()
    if operation in ("conflict", "unsent"):
        tid = offline.enqueue(workspace_key=str(offline.repo))
        assert db.claim_next_subagent_task()["id"] == tid
        watch = _Watch(0, 0, operation="dispatch", future=future)
        if operation == "conflict":
            assert db.mark_subagent_ax_invoked(tid)
            assert db.lease_pool_entry("c1", "owner", str(offline.repo))
            assert not db.record_fresh_dispatch(tid, "c1", str(offline.repo))
            future.set_result((14, {"lease_conflict": True, "error": "MAYBE_SENT: original"}, 0))
        else:
            future.set_result((12, {"not_sent": True, "transient_fresh_ax": True}, 0))
    else:
        tid = offline.seed_running()
        watch = _Watch(0, 0, operation=operation, future=future)
        if operation == "stop-conv":
            write_done(tid)
            watch.stopping = ("done", 0, "")
            future.set_result((14, {"stopped": False}, 0))
        elif operation == "continue-conv":
            future.set_result((0, {"continued": True}, 0))
        else:
            future.set_result((0, {"needs_attention": True}, 0))
    daemon._watches[tid] = watch
    task = db.get_subagent_task(tid)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, failing_call, locked)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            daemon._watch(task)
    assert watch.future is future
    daemon._watch(db.get_subagent_task(tid))
    assert daemon._jobs.empty()
    assert watch.future is None
    current = db.get_subagent_task(tid)
    if operation == "conflict":
        assert current["status"] == "interrupted" and current["error"] == "MAYBE_SENT: original"
        assert db.get_pool_entry("c1")["task_id"] == "owner"
    elif operation == "unsent":
        assert current["redispatch_count"] == 1 and current["app_state"] == "ax_dispatch_retry"
    elif operation == "stop-conv":
        assert current["status"] == "done" and db.get_pool_entry("c1")["status"] == "unhealthy"
    elif operation == "continue-conv":
        assert current["continue_count"] == current["no_progress_continue_count"] == 1
    else:
        assert current["app_state"] == "needs_attention"
        assert len(daemon._latencies) == 1


def test_followup_lease_conflict_after_claim_is_not_sent(offline):
    hold = offline.root / "hold-resolve-mount"
    hold.touch()
    tid = offline.enqueue(conv_id="slot")
    with offline.run():
        wait_until(lambda: offline.calls("resolve-mount"))
        assert db.lease_pool_entry("slot", "another-task", str(offline.repo))
        hold.unlink()
        wait_task(tid, status="failed", exit_code=18, ax_invoked_at=None)
    assert db.get_pool_entry("slot")["task_id"] == "another-task"
    assert not offline.calls("continue-conv") and not offline.calls("stop-conv")


@pytest.mark.parametrize("mark_unhealthy", [False, True])
def test_finish_rechecks_lease_owner_atomically(offline, mark_unhealthy):
    tid = offline.seed_running()
    assert db.release_pool_entry("c1", task_id=tid)
    assert db.lease_pool_entry("c1", "another-task", str(offline.repo))
    SubagentDaemon()._finish(db.get_subagent_task(tid), "done", 0, mark_unhealthy=mark_unhealthy)
    live = db.get_pool_entry("c1")
    assert (live["task_id"], live["status"]) == ("another-task", "busy")


def test_cancel_overtakes_queued_dispatch_and_releases_lease(offline):
    tid = offline.seed_running()
    hold = offline.root / "hold-conv-status"
    hold.touch()
    with offline.run() as daemon:
        wait_until(lambda: offline.calls("conv-status"))
        other = offline.enqueue(offline.other)
        wait_task(other, status="dispatching", ax_invoked_at=None)
        before = db.read_daemon_state()["heartbeat_at"]
        assert db.request_cancel_subagent_task(tid)["status"] == "cancelling"
        wait_until(lambda: db.read_daemon_state()["heartbeat_at"] > before)
        wait_until(lambda: daemon._watches[tid].operation == "stop-conv")
        hold.unlink()
        wait_task(tid, status="cancelled", exit_code=130)
        wait_task(other, status="running")
    assert [event["cmd"] for event in offline.calls() if event["cmd"] != "check"][:3] == [
        "conv-status",
        "stop-conv",
        "resolve-mount",
    ]
    lease = next(e for e in db.list_pool_entries() if e["conv_id"] == "c1")
    assert lease["status"] == "idle" and lease["task_id"] is None


def test_external_ax_lock_does_not_block_scheduler(offline):
    tid = offline.enqueue()
    with db.get_ax_lock_path().open("r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with offline.run():
            wait_task(tid, status="dispatching", ax_invoked_at=None)
            before = db.read_daemon_state()["heartbeat_at"]
            wait_until(lambda: db.read_daemon_state()["heartbeat_at"] > before)
            assert not offline.calls()
            fcntl.flock(fh, fcntl.LOCK_UN)
            wait_task(tid, status="running")


def test_direct_ax_lock_waits_but_scheduler_can_requeue(offline, monkeypatch):
    path = db.get_ax_lock_path()
    with path.open("r+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            _open_lock(path, blocking=False)

        def release_owner(delay):
            fcntl.flock(owner, fcntl.LOCK_UN)

        monkeypatch.setattr(time, "sleep", release_owner)
        with _open_lock(path) as lock:
            assert path.read_text().strip() == str(os.getpid())
            with pytest.raises(BlockingIOError):
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not lock.closed


def test_lock_exclusive_and_refuses_symlinks(offline):
    lock = acquire_daemon_lock()
    try:
        assert stat.S_IMODE(db.get_daemon_lock_path().stat().st_mode) == 0o600
        with pytest.raises(RuntimeError):
            acquire_daemon_lock()
    finally:
        release_daemon_lock(lock)
    release_daemon_lock(acquire_daemon_lock())
    path = db.get_daemon_lock_path()
    path.unlink()
    path.symlink_to(offline.root / "secret")
    with pytest.raises(OSError):
        acquire_daemon_lock()


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGHUP])
def test_launchagent_and_main_signal(offline, subprocess_ax, stop_signal):
    template = Path(driver.__file__).with_name("daemon.plist.example")
    plist = plistlib.loads(template.read_bytes())
    assert plist["AssociatedBundleIdentifiers"] == [plist["Label"]] == ["com.local.gemini-subagent.daemon"]
    assert plist["LimitLoadToSessionType"] == "Aqua" and plist["RunAtLoad"] and plist["KeepAlive"]
    assert plist["ExitTimeOut"] >= 160
    assert plist["Umask"] == 63
    assert plist["EnvironmentVariables"]["SUBAGENT_TOOL_APPROVAL_POLICY"] == "deny"
    assert plist["EnvironmentVariables"]["SUBAGENT_MAX_CONCURRENT_TASKS"] == "8"
    assert "GEMINI_SUBAGENT_DAEMON_BIN" not in plist["EnvironmentVariables"]
    proc = subprocess.Popen([sys.executable, "-m", "gemini_subagent.subagent.daemon"])
    try:
        state = wait_until(lambda: (s := db.read_daemon_state()) and s.get("ax_check") and s)
        assert state["daemon_pid"] == proc.pid and "ax_latency_median_sec" in state and not state["ax_slow_warning"]
        assert state["tool_approval_allowlist"] == []
        assert state["max_auto_approvals_per_run"] == 20
        assert state["ax_check"]["ok"] is True and state["ax_check"]["trusted"] is True
        daemon_log = db.get_logs_dir() / "subagent_daemon.log"
        assert daemon_log.is_file()
        assert stat.S_IMODE(daemon_log.stat().st_mode) == 0o600
    finally:
        proc.send_signal(stop_signal)
        assert proc.wait(timeout=5) == 0
    release_daemon_lock(acquire_daemon_lock())


def test_sigterm_waits_for_inflight_dispatch_and_recovers_without_replay(offline, subprocess_ax):
    tid = offline.enqueue()
    hold = offline.root / "hold-dispatch"
    hold.touch()
    proc = subprocess.Popen([sys.executable, "-m", "gemini_subagent.subagent.daemon"])
    try:
        (call,) = wait_until(lambda: offline.calls("dispatch"))
        assert call["fence"] and call["status"] == "dispatching"
        proc.send_signal(signal.SIGTERM)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.2)
        hold.unlink()
        assert proc.wait(timeout=5) == 0
    finally:
        hold.unlink(missing_ok=True)
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=7)
    task = db.get_subagent_task(tid)
    assert task["ax_invoked_at"] == call["fence"] and task["conv_id"] == call["conv"]
    assert db.get_pool_entry(call["conv"])["task_id"] == tid
    with offline.run():
        wait_task(tid, status="running", conv_id=call["conv"])
    assert len(offline.calls("dispatch")) == 1


@pytest.mark.parametrize("stage", ["resolve-mount", "check", "inspect"])
@pytest.mark.parametrize("interrupt", ["stop", "cancel", "terminal"])
def test_interrupt_between_ax_calls(offline, monkeypatch, stage, interrupt):
    daemon = SubagentDaemon(
        SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=("gemini-bus:custom_tool",))
    )
    if stage == "inspect":
        offline.host_state()
        tid = offline.seed_running(host_commands=True, tool_approval_mode="allow_host_commands")
        offline.plan(status="card", card="gemini-bus:custom_tool", unselected=True, select_on_inspect=True)
        operation = "approve"
    else:
        tid = offline.enqueue(workspace_key=str(offline.repo))
        assert db.claim_next_subagent_task()["id"] == tid
        operation = "dispatch"

    def interrupt_after_call(argv):
        result = fake_ax(offline.root, argv)
        if argv[0] == stage or (stage == "inspect" and "--inspect-attention" in argv):
            if interrupt == "stop":
                daemon.stop()
            elif interrupt == "cancel":
                db.request_cancel_subagent_task(tid)
            else:
                db.complete_subagent_task(tid, "failed", exit_code=1)
        return result

    monkeypatch.setattr(ax_client, "run_helper_json", interrupt_after_call)
    code, reply = daemon._execute(tid, operation, "")
    assert code == 130
    if stage == "inspect":
        (call,) = offline.calls()
        assert call["inspect_attention"] and not call["tools"]
        assert not db.list_approval_audit(tid)
    else:
        assert reply["not_sent"] and not (offline.repo / ".gemini-task").exists()
        assert [call["cmd"] for call in offline.calls()] == (
            ["resolve-mount"] if stage == "resolve-mount" else ["resolve-mount", "check"]
        )


@pytest.mark.parametrize(
    "operation,reply",
    [("dispatch", {}), ("dispatch", {"not_sent": True}), ("continue-conv", {}), ("conv-status", {})],
)
def test_shutdown_during_ax_reply_preserves_task_and_lease_for_recovery(offline, monkeypatch, operation, reply):
    if operation == "continue-conv":
        tid = offline.seed_running()
    else:
        tid = offline.enqueue(workspace_key=str(offline.repo), conv_id="c1")
        assert db.claim_next_subagent_task()["id"] == tid
        assert db.lease_pool_entry("c1", tid, str(offline.repo))
        if operation == "conv-status":
            assert db.mark_subagent_ax_invoked(tid)
    task = db.get_subagent_task(tid)
    pending = offline.enqueue(offline.other, workspace_key=str(offline.other))
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    daemon._submit(task, watch, operation)
    watch.future.set_result((130, reply, 0))
    result = watch.future.result

    def stop_during_result():
        daemon.stop()
        return result()

    monkeypatch.setattr(watch.future, "result", stop_during_result)
    daemon.tick()
    current = db.get_subagent_task(tid)
    assert current["status"] == task["status"] and current["exit_code"] is None
    assert db.get_pool_entry("c1")["task_id"] == tid
    assert db.get_subagent_task(pending)["status"] == "pending"

    restarted = SubagentDaemon()
    restarted.recover_on_startup()
    if operation == "dispatch":
        assert db.get_subagent_task(tid)["status"] == "pending"
    else:
        assert db.get_pool_entry("c1")["task_id"] == tid
        assert restarted._watches[tid].operation == "conv-status"


def test_shutdown_between_watches_skips_remaining_tasks_and_claim(offline, monkeypatch):
    first = offline.seed_running()
    second = offline.seed_running(offline.other, conv="c2")
    daemon = SubagentDaemon()
    seen = []

    def stop_after_first(task):
        seen.append(task["id"])
        daemon.stop()

    monkeypatch.setattr(daemon, "_watch", stop_after_first)
    monkeypatch.setattr(daemon, "_claim", lambda slots: pytest.fail("Claim after shutdown"))
    daemon.tick()
    assert seen == [first]
    assert db.get_subagent_task(second)["status"] == "running"
    monkeypatch.setattr(db, "list_active_subagent_tasks", lambda *_: pytest.fail("Scan after shutdown"))
    daemon.tick()


def test_shutdown_during_claim_batch_leaves_next_task_pending(offline, monkeypatch):
    first = offline.enqueue(workspace_key=str(offline.repo))
    second = offline.enqueue(offline.other, workspace_key=str(offline.other))
    daemon = SubagentDaemon()
    monkeypatch.setattr(daemon, "_watch", lambda task: daemon.stop())
    daemon.tick()
    assert db.get_subagent_task(first)["status"] == "dispatching"
    assert db.get_subagent_task(second)["status"] == "pending"


def test_recovery_rechecks_attention_before_expiring_it(offline):
    tid = offline.seed_running()
    db.update_subagent_progress(tid, app_state="awaiting_approval", needs_attention_since=stamp(-500))
    with offline.run():
        wait_task(tid, status="running", app_state="working", needs_attention_since=None)
        assert offline.calls("conv-status")


def test_separate_denied_turns_have_separate_audits(offline):
    tid = offline.seed_running()
    offline.plan(status="card", card="Run Host Command")
    with offline.run():
        wait_task(tid, app_state="awaiting_approval")
        offline.plan(status="working")
        wait_task(tid, app_state="working", needs_attention_since=None)
        offline.plan(status="card", card="Run Host Command")
        wait_task(tid, app_state="awaiting_approval")
    assert [row["decision"] for row in db.list_approval_audit(tid)] == ["deny", "deny"]


def test_timed_out_task_revokes_queued_nudge(offline, monkeypatch):
    tid = offline.seed_running()
    offline.plan(status="idle")
    queued = threading.Event()
    stopping = threading.Event()
    submit = SubagentDaemon._submit

    # Acquire the CLI lock precisely between the passive scan and the queued nudge.
    def intercept(self, task, watch, operation, arg=""):
        if operation == "continue-conv":
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            queued.set()
        submit(self, task, watch, operation, arg)
        if operation == "stop-conv":
            stopping.set()

    monkeypatch.setattr(SubagentDaemon, "_submit", intercept)
    with db.get_ax_lock_path().open("r+") as fh, offline.run(continue_check_sec=0):
        assert queued.wait(5)
        db.update_subagent_progress(tid, deadline_at=stamp(-5), max_deadline_at=stamp(-1))
        assert stopping.wait(5)
        fcntl.flock(fh, fcntl.LOCK_UN)
        wait_task(tid, status="timed_out", exit_code=124)
    assert not offline.calls("continue-conv") and len(offline.calls("stop-conv")) == 1


def test_done_while_status_is_blocked_and_symlink_is_never_read(offline):
    tid = offline.seed_running()
    path = Path(db.get_subagent_task(tid)["result_path"])
    secret = offline.root / "secret"
    secret.write_text("sensitive\nDONE")
    path.symlink_to(secret)
    hold = offline.root / "hold-conv-status"
    hold.touch()
    with offline.run():
        wait_until(lambda: offline.calls("conv-status"))
        wait_task(tid, status="running")
        path.unlink()
        write_done(tid)
        wait_task(tid, status="done", exit_code=0)
        assert hold.exists()
    assert not offline.calls("continue-conv")


@pytest.mark.parametrize(
    "operation,plan,stop",
    [
        ("continue-conv", {"status": "idle"}, True),
        ("continue-conv", {"status": "idle", "continue_error": 124}, True),
        ("continue-conv", {"status": "idle", "continue_not_idle": True}, False),
        ("approve", {"status": "card", "card": "Get Task Status"}, True),
        ("approve", {"status": "card", "card": "Get Task Status", "click_fails": True}, False),
    ],
)
def test_done_waits_for_inflight_write_and_keeps_lease_through_stop(offline, monkeypatch, operation, plan, stop):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(**plan)
    hold = offline.root / ("hold-" + operation)
    hold.touch()
    stop_hold = offline.root / "hold-stop-conv"
    if stop:
        stop_hold.touch()
    with offline.run(continue_check_sec=0) as daemon:
        wait_until(lambda: [c for c in offline.calls() if c["cmd"] == "continue-conv" or c["tool"]])
        watch = daemon._watches[tid]
        assert watch.operation == operation and watch.future.running()
        write_done(tid)
        wait_until(lambda: watch.deferred_done)
        assert db.get_subagent_task(tid)["status"] == "running" and db.get_pool_entry("c1")["task_id"] == tid
        hold.unlink()
        if stop:
            wait_until(lambda: offline.calls("stop-conv"))
            assert db.get_subagent_task(tid)["status"] == "running" and db.get_pool_entry("c1")["task_id"] == tid
            stop_hold.unlink()
        wait_task(tid, status="done", exit_code=0)
    assert len(offline.calls("stop-conv")) == int(stop)
    slot = db.get_pool_entry("c1")
    assert slot["status"] == "idle" and slot["task_id"] is None


@pytest.mark.parametrize(
    "operation,code,reply",
    [
        ("continue-conv", 0, {"continued": True}),
        ("continue-conv", 124, {}),
        ("approve", 0, {"tool_allowed_recorded": True}),
        ("approve", 0, {"unexpected_tool_allowed": "unexpected_click_invalid_tool"}),
        ("approve", 124, {}),
        ("approve", 14, {"error": "MAYBE_ALLOWED: unconfirmed"}),
        ("approve", 14, {"ambiguous": True}),
    ],
)
def test_done_and_completed_write_same_tick_stop_before_release(offline, operation, code, reply):
    tid = offline.seed_running()
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    daemon._submit(task, watch, operation)
    watch.future.set_result((code, reply, 0))
    write_done(tid)
    daemon.tick()
    assert watch.done_seen_sig is not None and watch.operation == operation
    watch.done_seen_at -= 0.4
    daemon.tick()
    assert watch.operation == "stop-conv" and not watch.deferred_done
    assert db.get_subagent_task(tid)["status"] == "running"
    assert db.get_pool_entry("c1")["task_id"] == tid
    watch.future.set_result((*daemon._execute(tid, watch.operation, ""), 0))
    assert len(offline.calls("stop-conv")) == 1 and db.get_pool_entry("c1")["task_id"] == tid
    daemon.tick()
    wait_task(tid, status="done", exit_code=0)
    slot = db.get_pool_entry("c1")
    assert slot["status"] == "idle" and slot["task_id"] is None


@pytest.mark.parametrize("operation", ["continue-conv", "approve"])
def test_done_cancels_queued_write_without_stopping(offline, operation):
    tid = offline.seed_running()
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    daemon._submit(task, watch, operation)
    write_done(tid)
    queued = watch.future
    daemon._watch(task)
    assert queued.cancelled() and not watch.stopping
    assert db.get_subagent_task(tid)["status"] == "running"
    watch.done_seen_at -= 0.4
    daemon._watch(task)
    assert db.get_subagent_task(tid)["status"] == "done" and db.get_pool_entry("c1")["status"] == "idle"


def test_deferred_done_rechecks_disk_after_inflight_write(offline):
    tid = offline.seed_running()
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    daemon._submit(task, watch, "continue-conv")
    assert watch.future.set_running_or_notify_cancel()
    write_done(tid)
    daemon._watch(task)
    assert watch.deferred_done
    Path(task["result_path"]).unlink()
    watch.future.set_result((0, {"continued": True}, 0))
    daemon._watch(task)
    assert not watch.deferred_done and not watch.stopping
    wait_task(tid, status="running", continue_count=1)
    assert db.get_pool_entry("c1")["task_id"] == tid


def test_retention_with_dispatch_disabled(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_ALLOW_DISPATCH", "0")
    old = offline.enqueue()
    db.complete_subagent_task(old, "done")
    pending = offline.enqueue()
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET updated_at=? WHERE id=?", (stamp(-86400 * 30), old))
    db.lease_pool_entry("abandoned", "gone", str(offline.repo))
    with offline.run(retention_min=0):
        wait_until(lambda: db.get_subagent_task(old) is None)
        wait_task(pending, status="pending")
        assert not db.read_daemon_state()["allow_dispatch"]
    (entry,) = db.list_pool_entries()
    assert entry["status"] == "idle" and entry["task_id"] is None
    assert not [e for e in offline.calls() if e["cmd"] != "check"]


def test_confirmed_fenced_send_does_not_dispatch_again(offline):
    offline.plan(maybe_sent=True, maybe_conv="sent", status="working")
    tid = offline.enqueue()
    with offline.run():
        wait_task(tid, status="running", conv_id="sent")
        write_done(tid)
        wait_task(tid, status="done")
    assert len(offline.calls("dispatch")) == 1 and not offline.calls("continue-conv")


def test_total_continue_cap_survives_progress_and_restart(offline):
    tid = offline.seed_running()
    db.update_subagent_progress(tid, continue_count=12, no_progress_continue_count=0)
    offline.plan(status="idle")
    with offline.run(continue_check_sec=0):
        wait_task(tid, status="failed", exit_code=16, continue_count=12)
    assert not offline.calls("continue-conv")


def test_attention_returns_to_fast_poll_after_startup_window(offline):
    tid = offline.seed_running()
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET started_at=? WHERE id=?", (stamp(-60), tid))
    offline.plan(status="attention")
    with offline.run(attention_poll_slow_sec=60):
        wait_task(tid, app_state="needs_attention")
        offline.plan(status="working")
        wait_task(tid, app_state="working", needs_attention_since=None)
    assert len(offline.calls("conv-status")) >= 2


def test_heartbeat_filters_programmatic_allowlist_and_preserves_prefixes(offline):
    daemon = SubagentDaemon(
        SubagentDaemonConfig(
            approval_policy="allowlist",
            approval_allowlist=(" local ", "gemini-bus:custom_tool", "local", "glob*", "a?b", "[x]", "bad\0tool", "a\nb"),
        )
    )
    daemon._heartbeat()
    assert db.read_daemon_state()["tool_approval_allowlist"] == ["gemini-bus:custom_tool", "local"]


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo", "unremovable"])
def test_invalid_ax_sentinel_never_queues_check(offline, monkeypatch, kind):
    sentinel = db.get_ax_check_request_path()
    if kind == "directory":
        sentinel.mkdir()
    elif kind == "symlink":
        sentinel.symlink_to(offline.root / "plan.json")
    elif kind == "fifo":
        os.mkfifo(sentinel)
    else:
        sentinel.touch()
        unlink = os.unlink

        def refuse_sentinel(name, **kwargs):
            if Path(name).name == sentinel.name:
                raise PermissionError("sentinel is not removable")
            return unlink(name, **kwargs)

        monkeypatch.setattr(os, "unlink", refuse_sentinel)
    daemon = SubagentDaemon()
    daemon._ax_check_pending = False
    daemon._ax_check_at = 100
    for now in (1, 2, 3):
        daemon._pump_system_jobs(now)
        assert daemon._ax_check_future is None and daemon._jobs.empty()
        assert os.path.lexists(sentinel)


@pytest.mark.parametrize("value", [["bad"], {}, "bad", 0.5, False])
def test_normalize_ax_check_rejects_malformed_code(value):
    for code, reported in ((0, value), (value, 0)):
        check = daemon_mod._normalize_ax_check(code, {"ok": True, "code": reported})
        assert check["ok"] is False and check["code"] != 0 and check["error"]


@pytest.mark.parametrize("value", [None, 0, "0"])
def test_normalize_ax_check_accepts_success_codes(value):
    check = daemon_mod._normalize_ax_check(0, {"ok": True, "code": value})
    assert check["ok"] is True and check["code"] == 0
    assert daemon_mod._normalize_ax_check(11, {"ok": True, "code": value})["code"] == 11


def test_state_ax_check_sentinel(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    monkeypatch.setenv("SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN", "7")
    offline.plan(alias="initial-user")
    with offline.run(ax_check_interval_sec=60.0):
        state = wait_until(lambda: (s := db.read_daemon_state()) and s.get("ax_check") and s)
        assert state["tool_approval_allowlist"] == [
            "get_host_info",
            "get_task_status",
            "list_tasks",
            "read_task_output",
        ]
        assert state["max_auto_approvals_per_run"] == 7
        ax = state["ax_check"]
        assert set(ax) == {
            "checked_at",
            "ok",
            "code",
            "trusted",
            "gemini_installed",
            "gemini_running",
            "active_user_alias",
            "connected_folders",
            "screen_locked",
            "display_asleep",
            "password_required",
            "main_window_ready",
            "sidebar_ready",
            "ui_warning",
            "error",
        }
        assert ax["ok"] and ax["active_user_alias"] == "initial-user"

        # Sentinel ax_check.request triggers immediate refresh and is consumed.
        offline.plan(alias="sentinel-user")
        sentinel = db.get_ax_check_request_path()
        sentinel.write_text("now")
        state2 = wait_until(
            lambda: (s := db.read_daemon_state())
            and s.get("ax_check", {}).get("active_user_alias") == "sentinel-user"
            and s
        )
        assert not sentinel.exists()
        assert state2["ax_check"]["checked_at"] >= ax["checked_at"]


def test_unselected_conv_inspect_attention_approves_and_denies(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    offline.plan(card_seq=["Get Task Status", "Run Host Command"], unselected=True)
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    with offline.run():
        wait_task(tid, auto_approvals_count=1, app_state="awaiting_approval")
    calls = offline.calls("conv-status")
    inspected = [c for c in calls if c["inspect_attention"]]
    assert inspected and "get_task_status" in inspected[0]["tools"]
    assert [a["decision"] for a in db.list_approval_audit(tid)] == ["deny", "allow"]


def test_unselected_limit_stops_inspection_after_denial(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    offline.plan(status="card", card="Get Task Status", unselected=True)
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    with offline.run(max_auto_approvals_per_run=1, attention_poll_slow_sec=0.01):
        task = wait_task(tid, app_state="needs_attention", auto_approvals_count=1)
        wait_until(lambda: len(offline.calls("conv-status")) >= 8)
        wait_task(tid, app_state="needs_attention", needs_attention_since=task["needs_attention_since"])
    inspections = [c for c in offline.calls("conv-status") if c["inspect_attention"]]
    assert len(inspections) == 1 and inspections[0]["tools"]
    assert [a["reason"] for a in db.list_approval_audit(tid)] == ["allowed"]


@pytest.mark.parametrize("unselected", [False, True])
def test_app_only_filters_custom_host_prefix_before_normalizing(offline, monkeypatch, unselected):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "allowlist")
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "gemini-bus:custom_tool,local_tool")
    offline.host_state()
    offline.plan(status="card", card="Custom Tool", unselected=unselected)
    tid = offline.seed_running(host_commands=False, tool_approval_mode="allow_host_commands")
    with offline.run():
        wait_task(tid, app_state="awaiting_approval", auto_approvals_count=0)
        assert db.read_daemon_state()["tool_approval_allowlist"] == ["gemini-bus:custom_tool", "local_tool"]
    inspected = [c for c in offline.calls("conv-status") if c["inspect_attention"]]
    assert bool(inspected) == unselected and all(c["tools"] == ["local_tool"] for c in inspected)
    (audit,) = db.list_approval_audit(tid)
    assert (audit["decision"], audit["reason"]) == ("deny", "tool_not_allowed")


@pytest.mark.parametrize("unselected", [False, True])
@pytest.mark.parametrize("restriction", ["app_only", "offline", "quarantine", "none"])
def test_custom_tool_rechecks_host_prefix_at_click(offline, unselected, restriction):
    offline.host_state(heartbeat_at=stamp(-500 if restriction == "offline" else 0))
    if restriction == "quarantine":
        quarantine(offline.repo, task_id="task", pgid=1, reason="offline")
    tid = offline.seed_running(host_commands=restriction != "app_only", tool_approval_mode="allow_host_commands")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=("custom_tool",)))
    # A selected card may change from a bare tool between the passive scan and the scoped click.
    offline.plan(status="card", card="Run gemini-bus:custom_tool?", unselected=unselected)
    code, reply = daemon._approve(db.get_subagent_task(tid), "" if unselected else "custom_tool")
    (call,) = offline.calls("conv-status")
    assert code == 0 and call["tools"] == ["custom_tool"] and call["inspect_attention"] is unselected
    denied = restriction != "none"
    assert ("--deny-host-prefixed" in call["args"]) is denied
    assert reply.get("denied", False) is denied
    assert ("tool_allowed" in reply) is not denied
    assert db.get_subagent_task(tid)["auto_approvals_count"] == int(not denied)
    (audit,) = db.list_approval_audit(tid)
    assert audit["decision"] == ("deny" if denied else "allow")
    assert audit["raw_title"] == "gemini-bus:custom_tool"
    assert audit["reason"] == {
        "app_only": "tool_not_allowed",
        "offline": "host_worker_offline",
        "quarantine": "workspace_quarantined",
        "none": "allowed",
    }[restriction]


@pytest.mark.parametrize("raw", ["", "custom_tool"])
def test_host_prefixed_receipt_cannot_override_denial(offline, monkeypatch, caplog, raw):
    caplog.set_level(logging.WARNING, logger=daemon_mod.__name__)
    offline.host_state()
    tid = offline.seed_running(host_commands=False, tool_approval_mode="allow_host_commands")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=("custom_tool",)))
    payload = {"ok": True, "tool_allowed": "mcp__gemini_bus__custom_tool", "tool_allowed_recorded": True}
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (0, payload))
    _, reply = daemon._approve(db.get_subagent_task(tid), raw)
    assert not reply.get("tool_allowed_recorded")
    assert reply.get("unexpected_tool_allowed") == "unexpected_click_host_prefixed"
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1
    (audit,) = db.list_approval_audit(tid)
    assert (audit["decision"], audit["reason"], audit["raw_title"]) == (
        "deny",
        "unexpected_click_host_prefixed",
        "mcp__gemini_bus__custom_tool",
    )
    assert any("unvalidated tool_allowed" in rec.getMessage() for rec in caplog.records)


def test_unselected_conv_passes_inspect_attention_kwarg_to_ax_client(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    seen_kwargs = []

    def fake_conv_status(conv_id, approve_tools=(), *, inspect_attention=False, deny_host_prefixed=False):
        assert not deny_host_prefixed
        seen_kwargs.append((conv_id, tuple(approve_tools), inspect_attention))
        if not inspect_attention:
            return 0, {
                "ok": True,
                "code": 0,
                "gemini_running": True,
                "conv_found": True,
                "conv_id": conv_id,
                "is_selected": False,
                "in_progress": False,
                "needs_attention": False,
                "sidebar_needs_attention": True,
            }
        return 0, {
            "ok": True,
            "code": 0,
            "gemini_running": True,
            "conv_found": True,
            "conv_id": conv_id,
            "is_selected": True,
            "in_progress": True,
            "needs_attention": False,
            "tool_allowed": "Get Task Status",
        }

    monkeypatch.setattr(ax_client, "conv_status", fake_conv_status)
    with offline.run(attention_poll_fast_sec=0.05):
        wait_task(tid, auto_approvals_count=1, app_state="working")
    assert any(insp and "get_task_status" in tools for _, tools, insp in seen_kwargs)


def test_waiting_shell_approves_pending_confirmation_without_deadlock(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "allowlist")
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "get_task_status,cancel_task")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="allow_host_commands")
    shell = offline.start_shell()
    offline.plan(card_seq=["Get Task Status", "Cancel Task"])
    with offline.run():
        wait_task(tid, app_state="waiting_shell", auto_approvals_count=2)
        assert host.complete_task(shell, "done", 0, "ok") == "committed"
        write_done(tid)
        wait_task(tid, status="done")
    audits = db.list_approval_audit(tid)
    assert [(a["decision"], a["canonical_tool"]) for a in audits] == [
        ("allow", "cancel_task"),
        ("allow", "get_task_status"),
    ]


def test_app_only_denies_cancel_task_even_when_allowlisted(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "allowlist")
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_ALLOWLIST", "run_host_command,cancel_task,list_tasks")
    offline.host_state()
    tid = offline.seed_running(host_commands=False, tool_approval_mode="allow_host_commands")
    offline.plan(status="card", card="Cancel Task")
    with offline.run(attention_poll_fast_sec=0.05):
        wait_task(tid, app_state="awaiting_approval", auto_approvals_count=0)
    (audit,) = db.list_approval_audit(tid)
    assert (audit["decision"], audit["canonical_tool"], audit["reason"]) == ("deny", "cancel_task", "tool_not_allowed")


def test_continue_conv_display_asleep_is_transient_and_in_progress_preserves_stall_counter(offline):
    # First verify display_asleep during continue-conv does NOT kill the task.
    tid1 = offline.seed_running()
    offline.plan(status="idle", continue_display_asleep=True)
    with offline.run(continue_check_sec=0.02, max_no_progress_continues=2):
        wait_task(tid1, status="running", app_state="display_asleep", continue_count=0)
        write_done(tid1)
        wait_task(tid1, status="done")

    # Next verify in_progress=True after continue-conv does NOT reset no_progress_continue_count.
    start = len(offline.calls())
    tid2 = offline.seed_running()
    offline.plan(status_seq=["idle", "working", "working", "idle"])
    with offline.run(continue_check_sec=0, max_no_progress_continues=1, max_total_continues=5):
        wait_task(tid2, status="failed", exit_code=16, continue_count=1, no_progress_continue_count=1)
    calls = [c for c in offline.calls()[start:] if c["cmd"] in ("conv-status", "continue-conv")]
    assert [c.get("mode", c["cmd"]) for c in calls] == ["idle", "continue-conv", "working", "working", "idle"]


@pytest.mark.parametrize("late_change", ["shell", "done", "oversized"])
def test_continue_rechecks_queued_nudge_before_send(offline, late_change):
    tid = offline.seed_running()
    task = db.get_subagent_task(tid)
    if late_change == "shell":
        offline.start_shell()
    elif late_change == "done":
        write_done(tid)
    else:
        Path(task["result_path"]).write_bytes(b"x" * (driver.MAX_RESULT_BYTES + 1))
    daemon = SubagentDaemon()
    code, reply = daemon._execute(tid, "continue-conv", "")
    assert code == 0 and reply["skipped"] and not offline.calls("continue-conv")
    daemon._continued(task, _Watch(0, 0), code, reply, time.time())
    wait_task(tid, status="running", continue_count=0, no_progress_continue_count=0)


@pytest.mark.parametrize("code", [0, 14])
def test_continue_declined_or_failed_does_not_charge_stall_budget(offline, code):
    tid = offline.seed_running()
    db.update_subagent_progress(tid, app_state="idle", no_progress_continue_count=1)
    offline.plan(continue_not_idle=not code, continue_error=code)
    daemon = SubagentDaemon()
    task = db.get_subagent_task(tid)
    actual, reply = daemon._execute(tid, "continue-conv", "")
    assert actual == code and reply["continued"] is False
    daemon._continued(task, _Watch(0, 0), actual, reply, time.time())
    if code:
        wait_task(tid, status="failed", exit_code=code, continue_count=0, no_progress_continue_count=1)
        assert db.get_pool_entry("c1")["status"] == "idle"
    else:
        wait_task(tid, status="running", app_state="working", continue_count=0, no_progress_continue_count=1)
        assert db.get_pool_entry("c1")["task_id"] == tid


def test_fenced_followup_recovers_after_screen_unlock(offline):
    mount_a = str(offline.repo)
    # Followup crash after ax_invoked_at recovers via conv-status even if conv_id wasn't rewritten after send,
    # and waits through screen_locked / display_asleep during MAYBE_SENT recovery.
    crash_tid = offline.enqueue(offline.repo, workspace_key=mount_a, mount_dir=mount_a, conv_id="c-recover")
    claimed = db.claim_next_subagent_task()
    assert claimed["id"] == crash_tid and claimed["conv_id"] == "c-recover"
    driver.prepare_task_dir(offline.repo, crash_tid, "do the work")
    assert db.mark_subagent_ax_invoked(crash_tid)
    assert db.lease_pool_entry("c-recover", crash_tid, mount_a)
    offline.plan(status_seq=["screen_locked", "display_asleep", "working"])
    with offline.run(attention_poll_fast_sec=0.03):
        wait_task(crash_tid, status="running", conv_id="c-recover")
        write_done(crash_tid)
        wait_task(crash_tid, status="done")


def test_two_lane_pending_host_non_git_overlap_and_degraded_bus_resilience(offline, monkeypatch):
    monkeypatch.setattr(host_env, "probe_workspace_key", probe_workspace_key)
    # Bound real Git discovery to the fixture even when pytest's base directory is inside a checkout.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(offline.root))
    monkeypatch.setattr(
        host_env,
        "_GIT_OVERRIDE_VARS",
        tuple(key for key in host_env._GIT_OVERRIDE_VARS if key != "GIT_CEILING_DIRECTORIES"),
    )
    # Pending non-expired host shell task blocks claiming overlapping subagent task.
    pending_shell, _ = host.enqueue_command("echo queued", str(offline.repo), queue_ttl_seconds=600, workspace_key=str(offline.repo))
    tid = offline.enqueue(offline.repo)
    with offline.run():
        wait_task(tid, status="pending", workspace_key=str(offline.repo))
        assert not offline.calls("dispatch")
        assert host.cancel_task(pending_shell["id"])["cancelled"]
        wait_task(tid, status="running")
        write_done(tid)
        wait_task(tid, status="done")

    # Two non-git parent/child directories serialize instead of running concurrently.
    parent = offline.root / "plain"
    child = parent / "sub"
    child.mkdir(parents=True)
    offline.plan(mount=str(offline.root))
    t_parent = offline.enqueue(parent)
    t_child = offline.enqueue(child)
    with offline.run():
        wait_task(t_parent, status="running")
        assert db.get_subagent_task(t_parent)["workspace_key_conservative"] is True
        wait_task(t_child, status="pending", workspace_key=str(child))
        write_done(t_parent)
        wait_task(t_parent, status="done")
        wait_task(t_child, status="running")
        write_done(t_child)
        wait_task(t_child, status="done")

    # Corrupt bus.db fails closed on claim without crashing the daemon loop, then recovers when fixed.
    bus_path = host.get_db_path()
    backup = bus_path.read_bytes()
    bus_path.write_bytes(b"corrupted-sqlite-header")
    Path(str(bus_path) + "-wal").unlink(missing_ok=True)
    t_degraded = offline.enqueue(offline.other)
    with offline.run():
        before = db.read_daemon_state()["heartbeat_at"]
        wait_until(lambda: db.read_daemon_state()["heartbeat_at"] > before)
        assert db.get_subagent_task(t_degraded)["status"] == "pending"
        bus_path.write_bytes(backup)
        wait_task(t_degraded, status="running")
        write_done(t_degraded)
        wait_task(t_degraded, status="done")


def test_failed_click_does_not_audit_allow_and_per_task_log_written(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(status="card", card="Get Task Status", click_fails=True)
    with offline.run(attention_poll_fast_sec=0.05):
        wait_task(tid, app_state="awaiting_approval", auto_approvals_count=0)
        audits = db.list_approval_audit(tid)
        assert len(audits) == 1
        assert audits[0]["decision"] == "deny" and audits[0]["reason"] == "click_not_performed"
        # Now let click succeed and finish task.
        offline.plan(status="card", card="Get Task Status", click_fails=False)
        wait_task(tid, app_state="working", auto_approvals_count=1)
        write_done(tid)
        wait_task(tid, status="done")
    log_path = db.get_task_log_path(tid)
    assert log_path.is_file() and stat.S_IMODE(log_path.stat().st_mode) == 0o600
    text = log_path.read_text(encoding="utf-8")
    assert "[approval_denied]" in text and "[approval_allowed]" in text and "[completed]" in text


@pytest.mark.parametrize("unselected", [False, True])
def test_nonzero_click_failure_starts_attention_timer_and_deduplicates(offline, monkeypatch, unselected):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    offline.plan(status="card", card="Get Task Status", unselected=unselected, click_fails=True, click_fail_code=14)
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    with offline.run(needs_attention_fail_sec=0.2, attention_poll_slow_sec=0.01):
        task = wait_task(tid, app_state="awaiting_approval", auto_approvals_count=0)
        assert task["needs_attention_since"]
        wait_task(tid, status="failed", exit_code=17, needs_attention_since=task["needs_attention_since"])
    assert len([c for c in offline.calls("conv-status") if c["tools"]]) >= 2
    (audit,) = db.list_approval_audit(tid)
    assert (audit["decision"], audit["reason"]) == ("deny", "click_failed")


@pytest.mark.parametrize("raw", ["Get Task Status", ""])
@pytest.mark.parametrize(
    "code,fields",
    [
        (124, {}),
        (-signal.SIGTERM, {}),
        (1, {"ambiguous": True, "error": "Invalid AX helper JSON"}),
        (14, {"error": "MAYBE_SENT"}),
        (14, {"error": "MAYBE_ALLOWED: unconfirmed"}),
        (10, {"error": "MAYBE_ALLOWED: AX disabled", "ambiguous": True, "pending_tool_confirmation": "Get Task Status"}),
    ],
)
def test_ambiguous_approval_audits_each_attempt_and_exhausts_cap(offline, raw, code, fields):
    offline.host_state()
    offline.plan(approval_failure=(code, fields))
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus", max_auto_approvals_per_run=2))
    task = db.get_subagent_task(tid)
    progress = task["last_progress_at"]
    for count in (1, 2):
        _, reply = daemon._approve(task, raw)
        assert not reply.get("tool_allowed_recorded")
        assert task["auto_approvals_count"] == count
        daemon._status(task, _Watch(0, 0), code, reply, time.time(), approval=True)
        task = db.get_subagent_task(tid)
        assert task["auto_approvals_count"] == count and task["last_progress_at"] == progress
    audits = db.list_approval_audit(tid)
    assert [(a["decision"], a["reason"]) for a in audits] == [("deny", "ambiguous_click")] * 2
    if raw:
        assert all(a["raw_title"] == raw and a["canonical_tool"] == "get_task_status" for a in audits)
    daemon._approve(task, raw)
    attempts = offline.calls("conv-status")
    assert [call["conv"] for call in attempts] == ["c1", "c1"]
    assert all("get_task_status" in call["tools"] and call["inspect_attention"] == (not raw) for call in attempts)


@pytest.mark.parametrize("raw", ["Get Task Status", ""])
@pytest.mark.parametrize("receipt", ["Get Task Status", "Run Host Command", None])
def test_approval_ambiguity_does_not_double_charge_or_override_explicit_false(offline, monkeypatch, raw, receipt):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus"))
    payload = {"error": "MAYBE_ALLOWED", "ambiguous": bool(receipt), "tool_allowed": receipt}
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (124, payload))
    daemon._approve(db.get_subagent_task(tid), raw)
    assert db.get_subagent_task(tid)["auto_approvals_count"] == int(bool(receipt))
    assert all(a["reason"] != "ambiguous_click" for a in db.list_approval_audit(tid))


def test_ambiguous_read_only_inspection_without_approve_tools_does_not_charge(offline, monkeypatch):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="allow_host_commands")
    daemon = SubagentDaemon(
        SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=("gemini-bus:custom_tool",))
    )

    def inspect(conv_id, approve_tools, **kwargs):
        assert kwargs["inspect_attention"] and not approve_tools
        return 124, {"ambiguous": True}

    monkeypatch.setattr(ax_client, "conv_status", inspect)
    daemon._approve(db.get_subagent_task(tid), "")
    assert not db.list_approval_audit(tid)
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 0


@pytest.mark.parametrize("allowed", ["Get\u200b Task Status", "Get Task Status\x07", "Get Task Status\ud800"])
def test_invalid_tool_text_is_audited_and_exhausts_budget(offline, monkeypatch, caplog, allowed):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus", max_auto_approvals_per_run=1))
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (0, {"ok": True, "tool_allowed": allowed}))
    _, reply = daemon._approve(db.get_subagent_task(tid), "Get Task Status")
    assert reply["unexpected_tool_allowed"] == "unexpected_click_invalid_tool"
    assert not reply.get("tool_allowed_recorded")
    (audit,) = db.list_approval_audit(tid)
    assert audit["decision"] == "deny" and audit["reason"] == reply["unexpected_tool_allowed"]
    assert audit["raw_title"] == allowed.encode("utf-8", errors="replace").decode("utf-8")
    assert audit["canonical_tool"] == "" and "unvalidated tool_allowed" in caplog.text
    task = db.get_subagent_task(tid)
    assert task["auto_approvals_count"] == 1
    _, denied = daemon._approve(task, "Get Task Status")
    assert denied["denial_reason"] == "approval_limit_reached"


def test_unexpected_inspection_click_preserves_receipt_before_next_card(offline, monkeypatch):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="allow_host_commands")
    daemon = SubagentDaemon(
        SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=("local_tool", "gemini-bus:custom_tool"))
    )

    def inspect(conv_id, **kwargs):
        assert kwargs["inspect_attention"] and kwargs["approve_tools"] == ("local_tool",)
        return 0, {"ok": True, "tool_allowed": "local_tool\x07", "pending_tool_confirmation": "gemini-bus:custom_tool"}

    monkeypatch.setattr(ax_client, "conv_status", inspect)
    _, reply = daemon._approve(db.get_subagent_task(tid), "")
    assert reply["unexpected_tool_allowed"] == "unexpected_click_invalid_tool"
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1


@pytest.mark.parametrize("raw", ["Get Task Status", ""])
@pytest.mark.parametrize(
    "code,ok,allowed,charged",
    [
        (0, True, "Run Host Command", 1),
        (0, True, {"name": "Get Task Status"}, 0),
        (0, True, "  ", 0),
    ],
)
def test_invalid_approval_receipt_never_records_a_click(offline, monkeypatch, caplog, raw, code, ok, allowed, charged):
    caplog.set_level(logging.WARNING, logger=daemon_mod.__name__)
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    watch = _Watch(0, 0)
    payload = dict(ok=ok, tool_allowed=allowed, tool_allowed_recorded=True, pending_tool_confirmation="Get Task Status")
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (code, payload))
    code, reply = daemon._approve(task, raw)
    assert not reply.get("tool_allowed_recorded")
    daemon._status(task, watch, code, reply, time.time(), approval=True)
    wait_task(tid, app_state="awaiting_approval", auto_approvals_count=charged)
    audits = db.list_approval_audit(tid)
    assert all(a["decision"] == "deny" for a in audits)
    if charged:
        assert any(a["reason"] == "unexpected_click_not_eligible" for a in audits)
        assert any("unvalidated tool_allowed" in rec.getMessage() for rec in caplog.records)
    else:
        assert len(audits) == 1


@pytest.mark.parametrize(
    "code,fields,state,reasons,charged",
    [
        (
            0,
            {"pending_tool_confirmation": "List Tasks"},
            "awaiting_approval",
            ["card_changed"],
            0,
        ),
        (
            0,
            {"pending_tool_confirmation": "List Tasks", "tool_allowed": "List Tasks"},
            "awaiting_approval",
            ["unexpected_click_not_eligible"],
            1,
        ),
        (0, {"in_progress": True, "needs_attention": False}, "working", [], 0),
        (11, {"screen_locked": True}, "screen_locked", [], 0),
        (11, {"display_asleep": True}, "display_asleep", [], 0),
        (11, {"gemini_running": False}, "interrupted", ["click_failed"], 0),
    ],
)
def test_approval_rechecks_card_and_display(offline, monkeypatch, code, fields, state, reasons, charged):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (code, {"ok": not code, **fields}))
    code, reply = daemon._approve(task, "Get Task Status")
    daemon._status(task, _Watch(0, 0), code, reply, time.time(), approval=True)
    current = db.get_subagent_task(tid)
    assert current["app_state"] == state and current["auto_approvals_count"] == charged
    assert [a["reason"] for a in db.list_approval_audit(tid)] == reasons


@pytest.mark.parametrize("bad", [{"name": "List Tasks"}, ["List Tasks"], 42])
def test_malformed_pending_tool_does_not_schedule_or_audit(offline, monkeypatch, bad):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    payload = {"ok": True, "pending_tool_confirmation": bad, "needs_attention": True}
    watch = _Watch(0, 0)
    daemon._status(task, watch, 0, payload, time.time(), approval=False)
    assert watch.future is None
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (0, payload))
    _, reply = daemon._approve(task, "")
    assert not reply.get("denied") and not db.list_approval_audit(tid)


def test_oversized_result_fails_fast(offline):
    tid = "sub_1_12345678"
    _, _, result = driver.prepare_task_dir(offline.repo, tid, "hello")
    # > 2 MiB fails fast before reading full file into memory.
    result.write_bytes(b"a" * (driver.MAX_RESULT_BYTES + 16))
    done, detail, signature = driver.check_result_done(offline.repo, tid)
    assert not done and detail == "result.md exceeds the safe read limit" and signature is None

    # Daemon stops the conversation and fails fast instead of looping continue-conv.
    rtid = offline.seed_running()
    Path(db.get_subagent_task(rtid)["result_path"]).write_bytes(b"b" * (driver.MAX_RESULT_BYTES + 1))
    offline.plan(status="idle")
    with offline.run(continue_check_sec=0.01):
        wait_task(rtid, status="failed", exit_code=15)
    assert not offline.calls("continue-conv") and len(offline.calls("stop-conv")) == 1


def test_daemon_config_env_validation_probe_cap_and_finish_missing_row(offline, monkeypatch):
    for var, bad in (
        ("SUBAGENT_POLL_INTERVAL", "nan"),
        ("SUBAGENT_HEARTBEAT_INTERVAL", "inf"),
        ("SUBAGENT_ATTENTION_POLL_FAST_SEC", "0"),
        ("SUBAGENT_ATTENTION_POLL_SLOW_SEC", "-5"),
        ("SUBAGENT_AX_CHECK_INTERVAL_SEC", "abc"),
        ("SUBAGENT_MAX_CONCURRENT_TASKS", "0"),
        ("SUBAGENT_MAX_TIMEOUT_MULTIPLIER", "0.5"),
        ("SUBAGENT_MAX_WORKSPACE_PROBES_PER_TICK", "0"),
        ("SUBAGENT_RETENTION_DAYS", "-1"),
    ):
        monkeypatch.setenv(var, bad)
    cfg = SubagentDaemonConfig.from_env()
    assert cfg.poll_interval == 0.5
    assert cfg.heartbeat_interval == 20.0
    assert cfg.attention_poll_fast_sec == 2.0
    assert cfg.attention_poll_slow_sec == 5.0
    assert cfg.ax_check_interval_sec == 60.0
    assert cfg.max_concurrent_tasks == daemon_mod.DEFAULT_MAX_CONCURRENT_TASKS == 8
    assert cfg.max_timeout_multiplier == 3.0
    assert cfg.max_workspace_probes_per_tick == 16
    assert cfg.retention_days == 14

    # Probe cap bounds per-tick workspace probes.
    probed = []

    def fake_probe(cwd):
        probed.append(cwd)
        return host_env.WorkspaceProbeResult(workspace_key=cwd, status="not_git")

    monkeypatch.setattr(host_env, "probe_workspace_key", fake_probe)
    for i in range(5):
        d = offline.root / f"dir-{i}"
        d.mkdir()
        offline.enqueue(d)
    daemon = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), max_workspace_probes_per_tick=2, allow_dispatch=True))
    daemon._claim(0)  # no-op when slots=0
    daemon._claim(1)
    assert len(probed) == 2

    # _finish guards against a deleted/missing task row without raising TypeError.
    ghost = {"id": "sub_1_deadbeef", "status": "running", "conv_id": None}
    daemon._finish(ghost, "failed", 14, "gone")


@pytest.mark.parametrize("stage", ["compiler", "build", "spawn"])
@pytest.mark.parametrize("marker", ["MAYBE_SENT", "MAYBE_ALLOWED"])
def test_pre_execution_diagnostic_markers_are_unambiguous(offline, monkeypatch, stage, marker):
    def fail(*args, **kwargs):
        if stage == "compiler":
            raise subprocess.CalledProcessError(1, "swiftc", stderr=f"source line contains {marker}")
        raise OSError(f"cannot access {marker} helper")

    binary = offline.root / "helper"
    if stage == "spawn":
        binary.touch()
        monkeypatch.setattr(
            ax_client,
            "_probe",
            lambda argv: SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"xattr: {argv[-1]}: No such xattr: com.apple.quarantine\n",
            ),
        )
        monkeypatch.setattr(subprocess, "run", fail)
    else:
        monkeypatch.setattr(ax_client, "ensure_helper_binary", fail)
    code, payload = run_helper_json(["dispatch"], helper_bin=binary)
    assert code == (1 if stage == "compiler" else 127)
    assert marker in payload["error"] and payload["ambiguous"] is False
    assert not _is_ambiguous_send(code, payload)


def test_helper_build_timeout_is_unambiguous_end_to_end(offline, monkeypatch):
    def fail_build(binary):
        raise subprocess.TimeoutExpired("/usr/bin/swiftc", 150)

    with monkeypatch.context() as m:
        m.setattr(ax_client, "ensure_helper_binary", fail_build)
        code, payload = run_helper_json(["dispatch"], helper_bin=offline.root / "missing")
        assert code == 124 and payload["ok"] is False and payload["ambiguous"] is False
        assert _is_ambiguous_send(code, payload) is False
        assert _is_ambiguous_send(124, {"ok": False}) is True
        assert _is_ambiguous_send(124, {"ok": False, "ambiguous": True}) is True

    def fail_signal(binary):
        raise subprocess.CalledProcessError(-signal.SIGKILL, "/usr/bin/swiftc", stderr="killed")

    with monkeypatch.context() as m:
        m.setattr(ax_client, "ensure_helper_binary", fail_signal)
        sig_code, sig_payload = run_helper_json(["dispatch"], helper_bin=offline.root / "missing")
        assert sig_code == -signal.SIGKILL and sig_payload["ambiguous"] is False
        assert _is_ambiguous_send(sig_code, sig_payload) is False

    build_timeout = (124, {"ok": False, "code": 124, "error": "AX helper build timed out after 150s", "ambiguous": False})

    # 1. New dispatch fails cleanly instead of maybe_sent.
    with monkeypatch.context() as m:
        m.setattr(ax_client, "dispatch_prompt", lambda *a, **kw: build_timeout)
        tid = offline.enqueue()
        with offline.run():
            wait_task(tid, status="failed", exit_code=124)
        assert db.get_subagent_task(tid)["app_state"] == "failed"

    # 2. Followup restores the prior lease and fails cleanly.
    seed_idle_lease("slot-build-to", offline.repo)
    prior = db.get_pool_entry("slot-build-to")
    with monkeypatch.context() as m:
        m.setattr(ax_client, "continue_conversation", lambda *a, **kw: build_timeout)
        ftid = offline.enqueue(conv_id="slot-build-to")
        with offline.run():
            wait_task(ftid, status="failed", exit_code=124)
        restored = db.get_pool_entry("slot-build-to")
        assert restored == prior

    # 3. continue-conv fails cleanly without charging continue_count / no_progress_continue_count.
    ctid = offline.seed_running(conv="slot-continue-to")
    offline.plan(status="idle")
    with monkeypatch.context() as m:
        m.setattr(ax_client, "continue_conversation", lambda *a, **kw: build_timeout)
        with offline.run(continue_check_sec=0):
            wait_task(ctid, status="failed", exit_code=124, continue_count=0, no_progress_continue_count=0)


def test_followup_recovers_after_post_send_db_error_without_dropping_lease(offline, monkeypatch):
    seed_idle_lease("slot-exc", offline.repo)
    ftid = offline.enqueue(conv_id="slot-exc")
    orig_update = db.update_subagent_progress
    fail_once = {"done": False}

    def fail_post_send(task_id, **changes):
        if task_id == ftid and "dispatch_mode" in changes and not fail_once["done"]:
            fail_once["done"] = True
            raise sqlite3.OperationalError("database is locked")
        return orig_update(task_id, **changes)

    offline.plan(status="working")
    with monkeypatch.context() as m:
        m.setattr(db, "update_subagent_progress", fail_post_send)
        with offline.run():
            wait_task(ftid, status="running", conv_id="slot-exc")
            assert db.get_pool_entry("slot-exc")["task_id"] == ftid
            write_done(ftid)
            wait_task(ftid, status="done")


def test_dispatch_fails_before_fence_on_task_directory_error(offline, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(driver, "prepare_task_dir", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        pre_tid = offline.enqueue()
        with offline.run():
            wait_task(pre_tid, status="failed", exit_code=1, ax_invoked_at=None)


def test_done_after_approval_audit_error_stops_conversation_before_release(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    atid = offline.seed_running(conv="slot-approve-exc", host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(status="card", card="Get Task Status")
    hold = offline.root / "hold-approve"
    hold.touch()
    orig_audit = db.record_approval_audit

    def fail_allow_audit(task_id, *args, **kwargs):
        if task_id == atid:
            raise sqlite3.OperationalError("audit write failed")
        return orig_audit(task_id, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(db, "record_approval_audit", fail_allow_audit)
        with offline.run() as daemon:
            wait_until(lambda: [c for c in offline.calls("conv-status") if c["tool"]])
            watch = daemon._watches[atid]
            write_done(atid)
            wait_until(lambda: watch.deferred_done)
            hold.unlink()
            wait_task(atid, status="done", exit_code=0)
    assert len(offline.calls("stop-conv")) == 1


def test_ax_thread_survives_cancellation_during_lock_failure(offline, monkeypatch):
    daemon = SubagentDaemon()
    watch = _Watch(0, 0)
    daemon._submit({"id": "sub_1_11111111"}, watch, "conv-status")

    def fail_and_cancel(path, **kwargs):
        if not watch.future.cancelled():
            watch.future.cancel()
            raise OSError("transient lock error")
        return _open_lock(path, **kwargs)

    monkeypatch.setattr(daemon_mod, "_open_lock", fail_and_cancel)
    daemon._thread.start()
    try:
        wait_until(watch.future.cancelled)
        # A successful follow-up proves the serial AX thread survived InvalidStateError.
        follow = _Watch(0, 0)
        daemon._submit({"id": "sub_1_22222222"}, follow, "ax-check")
        assert follow.future.result(timeout=5)[0] == 0
        assert daemon._thread.is_alive()
    finally:
        daemon.stop()
        daemon._thread.join(timeout=5)
        assert not daemon._thread.is_alive()


def test_run_forever_exits_when_ax_thread_dies_unexpectedly(offline, monkeypatch):
    daemon = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), poll_interval=5.0))
    monkeypatch.setattr(daemon, "_ax_loop", lambda: daemon._wake.set())
    daemon._thread = threading.Thread(target=daemon._ax_loop, name="serial-ax")
    with pytest.raises(RuntimeError, match="Serial AX worker thread exited unexpectedly"):
        daemon.run_forever()


def test_expired_pending_shell_does_not_pin_running_subagent_in_waiting_shell(offline):
    tid = offline.seed_running()
    db.update_subagent_progress(tid, app_state="waiting_shell")
    shell, _ = host.enqueue_command("queued", str(offline.repo), workspace_key=str(offline.repo))

    daemon = SubagentDaemon()
    daemon.tick()
    assert db.get_subagent_task(tid)["app_state"] == "waiting_shell"

    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET queue_expires_at=? WHERE id=?", (stamp(-1), shell["id"]))

    daemon.tick()
    task = db.get_subagent_task(tid)
    assert task["app_state"] == "working"
    snap = db.read_host_workspace_activity(daemon.config.bus_dir, shell_updates_since=0, busy_timeout_ms=250)
    assert snap["active_workspaces"] == set()
    assert snap["shell_updates"] == []
    assert daemon._activity(task, snapshot=snap)["active"] is False

    # Scheduler schedules continue-conv on idle status instead of staying pinned in waiting_shell.
    watch = daemon._watches[tid]
    watch.next_continue = 0
    watch.future.set_result((0, {"ok": True, "conv_found": True, "in_progress": False}, 0))
    daemon.tick()
    assert watch.operation == "continue-conv"

    # And deadline is no longer extended as waiting_shell once the pending shell expires.
    watch.future.set_result((0, {"skipped": True}, 0))
    db.update_subagent_progress(tid, last_progress_at=stamp(-700), deadline_at=stamp(-1), max_deadline_at=stamp(30))
    daemon.tick()
    assert watch.stopping == ("timed_out", 124, "Timed out waiting for result.md")
    assert db.get_subagent_task(tid)["extended_count"] == 0


@pytest.mark.parametrize("scenario", ["late_done", "cancel"])
def test_stop_conv_failure_marks_pool_unhealthy_and_logs_stop_failed(offline, scenario):
    tid = offline.seed_running(conv="slot-stop-fail")
    offline.plan(
        status="idle",
        stop_fail="stop timed out" if scenario == "late_done" else "screen locked",
        stop_fail_code=14 if scenario == "late_done" else 11,
    )
    if scenario == "late_done":
        hold = offline.root / "hold-continue-conv"
        hold.touch()
        with offline.run(continue_check_sec=0) as daemon:
            wait_until(lambda: offline.calls("continue-conv"))
            watch = daemon._watches[tid]
            write_done(tid)
            wait_until(lambda: watch.deferred_done)
            hold.unlink()
            wait_task(tid, status="done", exit_code=0)
    else:
        with offline.run():
            assert db.request_cancel_subagent_task(tid)["status"] == "cancelling"
            wait_task(tid, status="cancelled", exit_code=130)

    slot = db.get_pool_entry("slot-stop-fail")
    assert slot["status"] == "unhealthy"
    assert slot["task_id"] is None
    assert "[stop_failed]" in db.get_task_log_path(tid).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "fields,expected_state,expected_status",
    [
        ({"conv_found": True, "in_progress": False, "needs_attention": False}, "idle", "running"),
        ({"gemini_running": False, "conv_found": False, "in_progress": False, "needs_attention": False}, "interrupted", "interrupted"),
        ({"conv_found": False, "in_progress": False, "needs_attention": False}, "conv_not_found", "running"),
    ],
)
def test_selected_approve_cleared_card_does_not_audit_spurious_denial(
    offline, monkeypatch, fields, expected_state, expected_status
):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    monkeypatch.setattr(ax_client, "conv_status", lambda *a, **kw: (0, {"ok": True, **fields}))
    code, reply = daemon._approve(task, "Get Task Status")
    assert not reply.get("denied")
    assert db.list_approval_audit(tid) == []
    daemon._status(task, _Watch(0, 0), code, reply, time.time(), approval=True)
    current = db.get_subagent_task(tid)
    assert current["status"] == expected_status and current["app_state"] == expected_state
    assert current["needs_attention_since"] is None


def test_approve_handles_host_scoped_custom_entries(offline, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=daemon_mod.__name__)
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="allow_host_commands")
    raw_allowlist = ("gemini-bus:custom_tool",)
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="allowlist", approval_allowlist=raw_allowlist))
    seen_kwargs: list[dict] = []

    def conv_status_with_require(
        conv_id,
        approve_tools=(),
        *,
        inspect_attention=False,
        deny_host_prefixed=False,
        require_host_prefixed=False,
    ):
        seen_kwargs.append(
            {
                "conv_id": conv_id,
                "approve_tools": tuple(approve_tools),
                "inspect_attention": inspect_attention,
                "deny_host_prefixed": deny_host_prefixed,
                "require_host_prefixed": require_host_prefixed,
            }
        )
        argv = ["conv-status", "--conv-id", conv_id]
        if inspect_attention:
            argv.append("--inspect-attention")
        for name in approve_tools:
            argv.extend(["--approve-tool", name])
        if deny_host_prefixed:
            argv.append("--deny-host-prefixed")
        if require_host_prefixed:
            argv.append("--require-host-prefixed")
        return fake_ax(offline.root, argv)

    monkeypatch.setattr(ax_client, "conv_status", conv_status_with_require)

    # 1. Unselected bare card is NOT blindly clicked and is denied with tool_not_allowed.
    offline.plan(status="card", card="Run Custom Tool?", unselected=True)
    _, reply = daemon._approve(db.get_subagent_task(tid), "")
    assert reply.get("denied") is True and not reply.get("tool_allowed_recorded")
    assert offline.calls("conv-status")[-1]["tools"] == []
    assert db.list_approval_audit(tid)[0]["reason"] == "tool_not_allowed"

    # 2. Unselected host-prefixed card is inspected first, verified raw, then clicked with require_host_prefixed=True.
    calls_before = len(offline.calls("conv-status"))
    seen_kwargs.clear()
    offline.plan(status="card", card="Run gemini-bus:custom_tool?", unselected=True, select_on_inspect=True)
    _, reply2 = daemon._approve(db.get_subagent_task(tid), "")
    assert reply2.get("tool_allowed_recorded") is True
    recent = offline.calls("conv-status")[calls_before:]
    assert len(recent) == 2
    assert recent[0]["inspect_attention"] is True and recent[0]["tools"] == []
    assert recent[1]["inspect_attention"] is False and recent[1]["tools"] == ["custom_tool"]
    assert recent[1]["require_host_prefixed"] is True
    assert seen_kwargs[1]["require_host_prefixed"] is True
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1

    # 2b. TOCTOU swap to bare card is blocked by --require-host-prefixed before any click happens.
    offline.plan(status="card", card="Run Custom Tool?")
    _, reply2b = daemon._approve(db.get_subagent_task(tid), "gemini-bus:custom_tool")
    assert reply2b.get("denied") is True and not reply2b.get("tool_allowed_recorded")
    assert offline.calls("conv-status")[-1]["require_host_prefixed"] is True
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1

    # 3. Defense-in-depth: if an irreversible click receipt morphs to bare Custom Tool and the card disappears,
    # _maybe_record_tool_allowed still audits, logs a warning, and charges auto_approvals_count.
    monkeypatch.setattr(
        ax_client,
        "conv_status",
        lambda *a, **kw: (0, {"ok": True, "tool_allowed": "Custom Tool", "in_progress": True}),
    )
    _, reply3 = daemon._approve(db.get_subagent_task(tid), "gemini-bus:custom_tool")
    assert not reply3.get("tool_allowed_recorded")
    assert reply3.get("unexpected_tool_allowed") == "unexpected_click_tool_not_allowed"
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 2
    latest = db.list_approval_audit(tid, limit=1)[0]
    assert (latest["decision"], latest["reason"], latest["raw_title"]) == (
        "deny",
        "unexpected_click_tool_not_allowed",
        "Custom Tool",
    )
    assert any("unvalidated tool_allowed" in rec.getMessage() for rec in caplog.records)


def test_check_result_done_reads_pinned_dir_fd_and_rejects_links_and_fifos(offline, monkeypatch):
    tid = offline.enqueue()
    task_dir, _, result = driver.prepare_task_dir(offline.repo, tid, "hello")
    result.write_text("pinned output\nDONE\n", encoding="utf-8")

    # Must not reopen via db.safe_read_task_result.
    with monkeypatch.context() as m:
        m.setattr(db, "safe_read_task_result", lambda *a, **kw: pytest.fail("must read via pinned dir_fd"))
        done, detail, signature = driver.check_result_done(offline.repo, tid)
    assert (
        done
        and detail == "DONE"
        and signature == (result.stat().st_ino, result.stat().st_size, result.stat().st_mtime_ns)
    )

    # Hardlinked result.md is rejected.
    alias = offline.root / "hardlink.md"
    alias.hardlink_to(result)
    try:
        done, detail, signature = driver.check_result_done(offline.repo, tid)
        assert not done and "linked" in detail and signature is None
    finally:
        alias.unlink()

    # FIFO result.md is rejected without blocking.
    result.unlink()
    os.mkfifo(result)
    done, detail, signature = driver.check_result_done(offline.repo, tid)
    assert not done and "non-regular" in detail and signature is None
    result.unlink()

    # Oversized result.md fails fast via fstat without calling os.read.
    result.write_bytes(b"z" * (driver.MAX_RESULT_BYTES + 8))
    with monkeypatch.context() as m:
        m.setattr(driver.os, "read", lambda *a, **kw: pytest.fail("should fail fast via fstat"))
        done, detail, signature = driver.check_result_done(offline.repo, tid)
    assert not done and detail == "result.md exceeds the safe read limit" and signature is None
    assert task_dir.is_dir()


def test_daemon_rejects_removed_ax_operations(offline):
    tid = offline.seed_running()
    daemon = SubagentDaemon()
    for dead_op in ("dismiss-backup-prompt", "prepare-pool-slot"):
        with pytest.raises(ValueError, match="Unknown AX operation"):
            daemon._execute(tid, dead_op, "")


# Daemon unit tests use only the state database.
@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(state))
    return SubagentDaemon(SubagentDaemonConfig(state_dir=state, bus_dir=tmp_path / "bus"))


@pytest.fixture
def task(supervisor, tmp_path):
    db.enqueue_subagent_task("work", str(tmp_path), workspace_key=str(tmp_path))
    return db.claim_next_subagent_task()


def test_periodic_maintenance_and_read_only_idle_ticks(supervisor, monkeypatch):
    seed_idle_lease("old", supervisor.state_dir)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE conv_pool SET updated_at='2000-01-01'")
    supervisor.tick()
    assert db.get_pool_entry("old") is None
    monkeypatch.setattr(db, "_transaction", lambda *a, **kw: pytest.fail("write transaction during idle tick"))
    for _ in range(5):
        supervisor.tick()


@pytest.mark.parametrize("operation,not_sent", [("dispatch", True), ("dispatch", False), ("continue", False)])
def test_send_failure_diagnostics(supervisor, task, caplog, operation, not_sent):
    caplog.set_level(logging.INFO, logger=daemon_mod.__name__)
    diag = {
        "switch_diag": ["switch failed"],
        "dispatch_mode": "fresh",
        "conv_id": "slot",
        "window_unavailable_reason": "no_main_window",
    }
    reply = {**diag, "not_sent": not_sent, "error": "send failed", "prompt": "private"}
    watch = _Watch(0, 0)
    tid = task["id"]
    if operation == "dispatch":
        supervisor._dispatch_result(task, watch, 14, reply, 0)
    else:
        assert db.mark_subagent_ax_invoked(tid)
        task = db.mark_subagent_running(tid, "slot")
        supervisor._continued(task, watch, 14, reply, 0)

    event = f"{operation}_error"
    log = db.get_task_log_path(tid).read_text()
    line = next(line for line in log.splitlines() if f"[{event}]" in line)
    assert json.loads(line[line.index("{"):]) == {"code": 14, **diag}
    warning, = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert f"Task {tid} {event} (code=14): send failed" in warning
    assert all(key in warning for key in diag)
    assert "private" not in log + warning
    assert f"Task {tid} completed status=failed code=14" in caplog.messages


def test_reply_diag_fields_bounded():
    reply = {"switch_diag": ["x" * 500] * 10, "conv_id": "", "prompt": "private"}
    assert daemon_mod._reply_diag_fields(reply) == {"switch_diag": ["x" * 256] * 8}


def test_startup_logging(supervisor, caplog):
    caplog.set_level(logging.INFO, logger=daemon_mod.__name__)
    supervisor.recover_on_startup()
    assert "Subagent daemon starting" in caplog.text


def test_fresh_dispatch_ignores_obsolete_mode_switch(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_ALLOW_FRESH_CONVERSATION", "0")
    monkeypatch.setenv("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS", "1")
    monkeypatch.setenv("SUBAGENT_MAX_CONCURRENT_TASKS", "6")
    assert SubagentDaemonConfig.from_env().max_concurrent_tasks == 6

    # Title extraction strips markdown / Goal prefixes and control chars.
    assert driver.extract_task_title("## Goal: Audit `host/db.py` WAL\x07\nDetails") == "Audit `host/db.py` WAL"
    opening = driver.build_opening_prompt(
        offline.repo, str(offline.root), "sub_1_deadbeef", host_commands_ready=False, task_title="Goal: Check auth"
    )
    assert opening.startswith("Task: Check auth\nProject working directory: ")
    assert "忽略本对话此前所有历史消息" not in opening

    assert db.list_pool_entries() == []
    seen = {}

    def fake_dispatch(mount_dir, prompt_file, **kwargs):
        seen["mount_dir"] = mount_dir
        seen["prompt"] = Path(prompt_file).read_text(encoding="utf-8")
        seen["kwargs"] = kwargs
        return 0, {"ok": True, "code": 0, "conv_id": "sidebar.conversation.c_fresh01", "dispatch_mode": "fresh"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", fake_dispatch)
    daemon = SubagentDaemon()
    daemon._heartbeat()
    assert db.read_subagent_state()["allow_fresh_conversation"] is True
    assert db.read_subagent_state()["allow_unrestricted_roots"] is True

    tid = db.enqueue_subagent_task(
        "Goal: Inspect fresh conversation title\nDo work",
        str(offline.repo),
        workspace_key=str(offline.repo),
        host_commands=False,
    )[0]["task_id"]
    task = db.claim_next_subagent_task()
    code, reply = daemon._send(task, initial=True)
    assert code == 0 and reply["dispatch_mode"] == "fresh"
    assert seen["kwargs"] == {"skip_post_wait": True, "model": None}
    assert seen["prompt"].startswith("Task: Inspect fresh conversation title\nProject working directory: ")
    updated = db.get_subagent_task(tid)
    assert updated["conv_id"] == "sidebar.conversation.c_fresh01"
    assert updated["dispatch_mode"] == "fresh"
    assert db.get_pool_entry("sidebar.conversation.c_fresh01")["status"] == "busy"


def test_done_followup_retries_only_after_busy_grace_and_new_task_is_fresh(offline, monkeypatch):
    assert daemon_mod._FOLLOWUP_RETRY_SECONDS == 2.5
    monkeypatch.setattr(daemon_mod, "_FOLLOWUP_RETRY_SECONDS", 60.0)
    offline.plan(finish="dispatch")
    first = offline.enqueue()
    with offline.run() as daemon:
        original = wait_task(first, status="done", dispatch_mode="fresh")
        conv = original["conv_id"]
        offline.plan(continue_not_idle=1, finish="continue-conv")
        before = time.time()
        followup = offline.enqueue(conv_id=conv)
        waiting = wait_task(followup, status="dispatching", redispatch_count=1, ax_invoked_at=None)
        assert waiting["conv_id"] == conv and waiting["app_state"] == "followup_busy"
        assert db.get_pool_entry(conv)["status"] == "idle"
        due = wait_until(lambda: daemon._watches[followup].next_poll)
        assert before + 60.0 <= due <= time.time() + 60.0
        # Other work continues during the retry backoff without waiting on wall clock.
        other = offline.enqueue(offline.other)
        other_task = wait_task(other, status="running")
        assert other_task["conv_id"] != conv and len(offline.calls("continue-conv")) == 1
        write_done(other)
        wait_task(other, status="done")
        assert len(offline.calls("continue-conv")) == 1
        released_at = time.time()
        daemon._watches[followup].next_poll = released_at
        daemon._wake.set()
        final = wait_task(followup, status="done", exit_code=0, redispatch_count=1, dispatch_mode="followup")
        assert final["conv_id"] == conv and final["result_path"] != original["result_path"]
        assert final["started_at"] >= daemon_mod._iso(released_at)
        offline.plan(finish="dispatch")
        third = wait_task(offline.enqueue(), status="done")
        assert third["conv_id"] not in (conv, other_task["conv_id"])
    attempts = offline.calls("continue-conv")
    assert len(attempts) == 2 and all(call["conv"] == conv for call in attempts)
    assert attempts[0]["fence"] < attempts[1]["fence"] == final["ax_invoked_at"]
    assert all(entry["status"] == "idle" and entry["task_id"] is None for entry in db.list_pool_entries())


def test_followup_retry_budget_preserves_helper_state_and_stops_at_18(offline):
    tid = offline.enqueue(conv_id="busy", workspace_key=str(offline.repo))
    task = db.claim_next_subagent_task()
    offline.plan(continue_not_idle=99)
    daemon = SubagentDaemon()
    watch = daemon._watches[tid] = _Watch(0, 0)
    for attempt in range(9):
        code, reply = daemon._send(task, initial=True)
        assert code == reply["code"] == 18 and reply["not_sent"] and reply["ok"] is False
        assert (
            reply["in_progress"] and not reply["needs_attention"] and reply["has_stop_button"] and reply["sidebar_busy"]
        )
        task = db.get_subagent_task(tid)
        assert not task["ax_invoked_at"] and task["redispatch_count"] == attempt
        assert daemon._dispatch_result(task, watch, code, reply, now=attempt * 2.5) is None
        task = db.get_subagent_task(tid)
        if attempt < 8:
            assert task["status"] == "dispatching" and not task["ax_invoked_at"]
            assert watch.next_poll == (attempt + 1) * 2.5
    assert task["status"] == "failed" and task["exit_code"] == 18 and task["redispatch_count"] == 8
    assert not db.list_pool_entries() and len(offline.calls("continue-conv")) == 9


def test_cancel_during_followup_backoff_does_not_stop_prior_turn(offline):
    seed_idle_lease("target", offline.repo)
    offline.plan(continue_not_idle=5)
    tid = offline.enqueue(conv_id="target")
    with offline.run():
        wait_task(tid, redispatch_count=1, ax_invoked_at=None)
        assert db.request_cancel_subagent_task(tid)["cancelled"]
        wait_task(tid, status="cancelled")
    assert db.get_pool_entry("target")["status"] == "idle"
    assert len(offline.calls("continue-conv")) == 1 and not offline.calls("stop-conv")


@pytest.mark.parametrize("unselected", [False, True])
def test_post_click_snapshot_error_charges_approval_cap(offline, unselected):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(status="card", card="Get Task Status", unselected=unselected, post_click_error=True)
    expected_state = "needs_attention" if unselected else "awaiting_approval"
    with offline.run(approval_policy="readonly_gemini_bus", max_auto_approvals_per_run=1):
        wait_task(tid, app_state=expected_state, auto_approvals_count=1)
        wait_until(lambda: len(offline.calls("conv-status")) >= 8)
    assert len([call for call in offline.calls("conv-status") if call["tools"]]) == 1
    if unselected:
        assert len([call for call in offline.calls("conv-status") if call["inspect_attention"]]) == 1
        assert [(entry["decision"], entry["reason"]) for entry in db.list_approval_audit(tid)] == [
            ("allow", "allowed"),
        ]
    else:
        assert [(entry["decision"], entry["reason"]) for entry in db.list_approval_audit(tid)] == [
            ("deny", "approval_limit_reached"),
            ("allow", "allowed"),
        ]
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1


@pytest.mark.parametrize("ok,code", [(False, 0), (True, 14), (False, 14)])
def test_receipt_survives_inconsistent_post_click_snapshot(offline, monkeypatch, ok, code):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus"))
    payload = {"ok": ok, "tool_allowed": "Get Task Status", "error": "post-click snapshot failed"}
    monkeypatch.setattr(ax_client, "conv_status", lambda *args, **kw: (code, payload))
    _, reply = daemon._approve(db.get_subagent_task(tid), "Get Task Status")
    assert reply["tool_allowed_recorded"] and not reply.get("denied")
    assert db.get_subagent_task(tid)["auto_approvals_count"] == 1
    (audit,) = db.list_approval_audit(tid)
    assert audit["decision"] == "allow" and audit["canonical_tool"] == "get_task_status"


@pytest.mark.parametrize(
    "unselected,shell,deny_all",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, True, True),
        (False, False, True),
    ],
)
def test_denial_suppression_and_timeout(offline, monkeypatch, unselected, shell, deny_all):
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    if shell:
        offline.start_shell()
    offline.plan(status="card", card="Run Host Command", unselected=unselected)
    submissions = []
    submit = SubagentDaemon._submit

    def count(self, task, watch, operation, arg=""):
        if operation == "approve":
            submissions.append(arg)
        submit(self, task, watch, operation, arg)

    monkeypatch.setattr(SubagentDaemon, "_submit", count)
    with offline.run(approval_policy="deny" if deny_all else "readonly_gemini_bus", needs_attention_fail_sec=0.25):
        task = wait_task(tid, app_state="awaiting_approval")
        wait_task(tid, status="failed", exit_code=17, needs_attention_since=task["needs_attention_since"])
    calls = offline.calls("conv-status")
    assert len(calls) >= 3
    assert sum(call["inspect_attention"] for call in calls) == int(unselected)
    assert len(submissions) == int(not deny_all)
    (audit,) = db.list_approval_audit(tid)
    assert audit["decision"] == "deny" and audit["reason"] == "tool_not_allowed"


@pytest.mark.parametrize("reason", ["host_worker_offline", "workspace_quarantined"])
@pytest.mark.parametrize("selected", [True, False])
def test_transient_denial_cools_down_then_allows_reinspection(offline, reason, selected):
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus"))
    watch = _Watch(0, 0)
    pending = {"pending_tool_confirmation": "Get Task Status", "needs_attention": True}
    passive = pending if selected else {"is_selected": False, "sidebar_needs_attention": True}
    now = time.time()
    daemon._status(task, watch, 0, {**pending, "denied": True, "denial_reason": reason}, now, approval=True)
    assert watch.denied_cards[("c1", "Get Task Status")] == (reason, now + 30)
    daemon._status(task, watch, 0, passive, now + 29, approval=False)
    assert watch.future is None and task["app_state"] == "awaiting_approval"
    daemon._status(task, watch, 0, passive, now + 31, approval=False)
    assert watch.operation == "approve" and watch.future is not None


def test_eight_way_scheduling_and_ninth_waits_for_capacity(offline):
    ids = []
    for i in range(9):
        project = offline.root / f"project-{i}"
        project.mkdir()
        ids.append(offline.enqueue(project))
    with offline.run() as daemon:
        active = [wait_task(tid, status="running") for tid in ids[:8]]
        assert db.get_subagent_task(ids[8])["status"] == "pending"
        assert len({task["conv_id"] for task in active}) == len(daemon._watches) == 8
        assert len(offline.calls("dispatch")) == 8
        assert daemon._fast_poll_interval() == pytest.approx(0.015 * 2.05)
        wait_until(lambda: db.read_subagent_state()["active_tasks"] == 8)
        write_done(ids[0])
        wait_task(ids[0], status="done")
        wait_task(ids[8], status="running")
        assert len(db.list_active_subagent_tasks()) == 8
        for tid in ids[1:]:
            write_done(tid)
        for tid in ids[1:]:
            wait_task(tid, status="done")
    assert len({call["conv"] for call in offline.calls("dispatch")}) == 9
    assert all(entry["status"] == "idle" for entry in db.list_pool_entries())


@pytest.mark.parametrize("overdue", [False, True])
def test_serial_ax_priorities_and_overdue_maintenance(offline, monkeypatch, overdue):
    daemon = SubagentDaemon()
    seen = []

    def execute(tid, operation, arg):
        seen.append((operation, threading.current_thread().name))
        return 0, {"ok": True}

    monkeypatch.setattr(daemon, "_execute", execute)
    daemon._pump_system_jobs(100)
    if overdue:
        daemon._pump_system_jobs(120)
    operations = ["conv-status", "dispatch", "approve", "continue-conv", "stop-conv"]
    for index, operation in enumerate(operations):
        daemon._submit({"id": str(index)}, _Watch(0, 0), operation)
    daemon._thread.start()
    try:
        wait_until(lambda: len(seen) == len(operations) + 1)
        daemon._jobs.join()
    finally:
        daemon.stop()
        daemon._thread.join(timeout=5)
    expected = ["stop-conv", "dispatch", "approve", "continue-conv", "conv-status"]
    expected.insert(1 if overdue else len(expected), "ax-check")
    assert seen == [(operation, "serial-ax") for operation in expected]


def test_changed_done_signature_restarts_nonblocking_stability_window(offline, monkeypatch):
    tid = offline.seed_running()
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    now = [10.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(driver.time, "sleep", lambda *_: pytest.fail("blocking result check"))
    write_done(tid)
    daemon._watch(task)
    watch = daemon._watches[tid]
    initial = watch.done_seen_sig
    now[0] += 0.4
    result = Path(task["result_path"])
    new = result.with_suffix(".new")
    new.write_text(result.read_text())
    new.replace(result)
    daemon._watch(task)
    assert watch.done_seen_sig != initial and watch.done_seen_at == now[0]
    now[0] += 0.29
    daemon._watch(task)
    assert db.get_subagent_task(tid)["status"] == "running"
    now[0] += 0.02
    daemon._watch(task)
    assert db.get_subagent_task(tid)["status"] == "done"


def test_tail_only_and_unchanged_result_short_circuit(offline, monkeypatch):
    tid = offline.seed_running()
    result = Path(db.get_subagent_task(tid)["result_path"])
    result.write_bytes(b"x" * (driver.MAX_RESULT_BYTES - 6) + b"\nDONE\n")
    reads = []
    read = os.read

    def bounded(fd, n):
        reads.append((os.lseek(fd, 0, os.SEEK_CUR), n))
        return read(fd, n)

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", bounded)
        first = driver.check_result_done(offline.repo, tid)
        assert first[0] and driver.check_result_done(offline.repo, tid, previous=first) == first
    assert reads == [(driver.MAX_RESULT_BYTES - 4096, 4096)]
    result.write_bytes(b"prefixDONE" + b" " * 4092)
    assert not driver.check_result_done(offline.repo, tid, previous=first)[0]


def test_unlinked_pinned_result_and_owner_check(offline, monkeypatch):
    tid = offline.seed_running()
    write_done(tid)
    result = Path(db.get_subagent_task(tid)["result_path"])
    original_open = os.open

    def replace_after_open(name, *args, **kwargs):
        fd = original_open(name, *args, **kwargs)
        if name == "result.md":
            result.unlink()
            result.write_text("incomplete")
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_after_open)
        assert driver.check_result_done(offline.repo, tid)[0]
    assert not driver.check_result_done(offline.repo, tid)[0]
    write_done(tid)
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    assert not driver.check_result_done(offline.repo, tid)[0]


def test_opening_title_skips_fenced_code_and_mount_boundaries(offline):
    brief = "```python\nfirst_line = 'ignored'\n```\n## Goal: audit\tqueue\x07"
    assert driver.extract_task_title(brief) == "audit queue"
    title = driver.build_opening_prompt(
        offline.repo, str(offline.root), "id", host_commands_ready=False, task_title=brief
    )
    assert title.startswith("Task: audit queue\nProject working directory: repo")
    with pytest.raises(ValueError, match="Project directory is outside mount_dir"):
        driver.build_opening_prompt(offline.repo, str(offline.other), "id", host_commands_ready=False)


@pytest.mark.parametrize("tool", [" ", "x\0y", "x\ny", "-xf", "  --flag", "x\x7f", None])
def test_approve_tool_rejects_invalid_arguments_before_invoking_helper(offline, tool):
    code, reply = ax_client.conv_status("c", approve_tools=[tool])
    assert code == 2 and not reply["ok"] and not offline.calls()


def test_helper_value_error_is_definitely_unsent(offline):
    binary = offline.root / "helper"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    code, reply = run_helper_json(["dispatch", "\0"], helper_bin=binary)
    assert code and reply["ambiguous"] is False and not reply["ok"]


@pytest.mark.parametrize("linked", ["binary", "hash"])
def test_helper_hardlinks_fail_readonly_and_install_fast_path(offline, monkeypatch, linked):
    binary = offline.root / "helper"
    binary.write_text("private")
    binary.chmod(0o700)
    stamp_path = ax_client.hash_path(binary)
    stamp_path.write_text(ax_client.source_sha256())
    os.link(binary if linked == "binary" else stamp_path, offline.root / "other-link")
    monkeypatch.setattr(ax_client, "_probe", lambda argv: pytest.fail("unsafe helper probe"))
    info = ax_client.check_helper_binary_readonly(binary)
    assert ax_client.helper_binary_error(info)
    with pytest.raises(OSError, match="hardlinked"):
        ax_client.ensure_helper_binary(binary)


def test_completed_shell_does_not_clear_needs_attention_since_or_app_state(offline):
    tid = offline.seed_running()
    attention_since = stamp(-100)
    db.update_subagent_progress(
        tid,
        app_state="awaiting_approval",
        needs_attention_since=attention_since,
        last_progress_at=stamp(-200),
    )
    shell = offline.start_shell()
    assert host.complete_task(shell, "done", 0, "ok") == "committed"
    daemon = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), needs_attention_fail_sec=90.0))
    daemon.tick()
    current = db.get_subagent_task(tid)
    assert current["app_state"] == "awaiting_approval"
    assert current["needs_attention_since"] == attention_since
    # Next status poll confirming pending card expires on the original needs_attention_since.
    watch = daemon._watches[tid]
    watch.future.set_result(
        (0, {"ok": True, "conv_found": True, "needs_attention": True, "pending_tool_confirmation": "Run Host Command"}, 0)
    )
    daemon.tick()
    finished = db.get_subagent_task(tid)
    assert finished["status"] == "failed" and finished["exit_code"] == 17


@pytest.mark.parametrize("startup", [False, True])
def test_degraded_host_snapshot_preserves_waiting_shell_and_skips_continue(offline, monkeypatch, startup):
    offline.host_state()
    tid = offline.seed_running(host_commands=True)
    db.update_subagent_progress(
        tid,
        app_state="waiting_shell",
        last_progress_at=stamp(-700),
        deadline_at=stamp(-1),
        max_deadline_at=stamp(60),
    )
    host.init_db()
    host.get_db_path().write_bytes(b"corrupted-sqlite")
    Path(str(host.get_db_path()) + "-wal").unlink(missing_ok=True)
    daemon = SubagentDaemon()
    if startup:
        daemon.recover_on_startup()
    else:
        daemon.tick()
    assert daemon._tick_host_snapshot is None
    task = db.get_subagent_task(tid)
    assert task["status"] == "running" and task["app_state"] == "waiting_shell"
    assert task["extended_count"] == 1 and task["deadline_at"] > stamp()

    # _send(initial=False) skips continue-conv when host_commands=True and host snapshot is degraded.
    code, reply = daemon._send(task, initial=False)
    assert code == 0 and reply == {"skipped": True}
    assert not offline.calls("continue-conv")

    # Also skip if activity explicitly reports available=False.
    monkeypatch.setattr(
        daemon, "_access", lambda *a, **kw: {"ok": True, "host_commands_ready": True, "host_db_degraded": False}
    )
    monkeypatch.setattr(daemon, "_activity", lambda *a, **kw: {"active": False, "available": False, "latest_shell_at": None})
    code2, reply2 = daemon._send(task, initial=False)
    assert code2 == 0 and reply2 == {"skipped": True}
    assert not offline.calls("continue-conv")


def test_followup_not_sent_clears_fence_atomically_for_crash_recovery(offline):
    seed_idle_lease("slot-f13", offline.repo)
    prior = db.get_pool_entry("slot-f13")
    tid = offline.enqueue(conv_id="slot-f13", workspace_key=str(offline.repo))
    task = db.claim_next_subagent_task()
    offline.plan(continue_not_idle=1)
    daemon = SubagentDaemon()
    code, reply = daemon._send(task, initial=True)
    assert code == 18 and reply["not_sent"] is True
    # Simulate crash/SIGTERM before _dispatch_result() runs on the scheduler thread.
    crashed = db.get_subagent_task(tid)
    assert crashed["status"] == "dispatching" and crashed["ax_invoked_at"] is None
    assert db.get_pool_entry("slot-f13") == prior

    # Startup recovery resets the unsent task to pending instead of promoting it to running.
    recovered = SubagentDaemon()
    recovered.recover_on_startup()
    assert db.get_subagent_task(tid)["status"] == "pending"
    assert db.get_pool_entry("slot-f13") == prior
    assert not offline.calls("conv-status")


def test_cancelled_fenced_fresh_dispatch_without_conv_id_finishes_maybe_sent(offline):
    tid = offline.enqueue(workspace_key=str(offline.repo))
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    assert db.request_cancel_subagent_task(tid)["status"] == "cancelling"
    daemon = SubagentDaemon()
    daemon._watch(db.get_subagent_task(tid))
    finished = db.get_subagent_task(tid)
    assert finished["status"] == "interrupted"
    assert finished["exit_code"] == 14
    assert finished["app_state"] == "maybe_sent"
    assert "unknown conversation" in finished["error"]
    assert not offline.calls("stop-conv")


def test_read_host_workspace_activity_expires_null_queue_expires_at(offline):
    host.init_db()
    # Production default: queue_ttl_seconds=None -> queue_expires_at IS NULL.
    p_default, _ = host.enqueue_command("echo null-exp", str(offline.repo), workspace_key=str(offline.repo))
    assert p_default["queue_expires_at"] is None
    snap = db.read_host_workspace_activity(host.get_bus_dir(), shell_updates_since=0)
    assert str(offline.repo) in snap["active_workspaces"] and snap["shell_updates"]

    # Backdate created_at beyond default 300s fallback TTL.
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (stamp(-305), p_default["id"]))
    snap_expired = db.read_host_workspace_activity(host.get_bus_dir(), shell_updates_since=0)
    assert snap_expired["active_workspaces"] == set() and snap_expired["shell_updates"] == []

    # Daemon can now claim a queued subagent task in the same workspace.
    tid = offline.enqueue(offline.repo, workspace_key=str(offline.repo))
    daemon = SubagentDaemon()
    daemon.tick()
    assert db.get_subagent_task(tid)["status"] == "dispatching"

    # Custom positive queue_ttl from host_state.json governs NULL queue_expires_at.
    offline.host_state(queue_ttl=60)
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (stamp(-70), p_default["id"]))
    assert db.read_host_workspace_activity(host.get_bus_dir())["active_workspaces"] == set()
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (stamp(-30), p_default["id"]))
    assert db.read_host_workspace_activity(host.get_bus_dir())["active_workspaces"] == {str(offline.repo)}

    # Non-positive or bool queue_ttl falls back to 300s.
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (stamp(-120), p_default["id"]))
    for bad_ttl in (True, False, 0, -10, "60"):
        offline.host_state(queue_ttl=bad_ttl)
        assert db.read_host_workspace_activity(host.get_bus_dir())["active_workspaces"] == {str(offline.repo)}

    # Malformed created_at or queue_expires_at on pending rows are skipped.
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at='not-a-date' WHERE id=?", (p_default["id"],))
    assert db.read_host_workspace_activity(host.get_bus_dir())["active_workspaces"] == set()
    with closing(host.connect_db()) as conn:
        conn.execute("UPDATE tasks SET created_at=?, queue_expires_at='bad-exp' WHERE id=?", (stamp(), p_default["id"]))
    assert db.read_host_workspace_activity(host.get_bus_dir())["active_workspaces"] == set()


def test_lost_attention_timeout_and_fenced_probe_failure_mark_pool_unhealthy(offline):
    # 1. Confirmation timeout marks pool unhealthy.
    t_att = offline.seed_running(conv="conv-att")
    db.update_subagent_progress(t_att, app_state="needs_attention", needs_attention_since=stamp(-400))
    daemon = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), needs_attention_fail_sec=300.0))
    daemon._status(
        db.get_subagent_task(t_att), _Watch(0, 0), 0, {"ok": True, "conv_found": True, "needs_attention": True}, time.time(), approval=False
    )
    assert db.get_subagent_task(t_att)["exit_code"] == 17
    assert db.get_pool_entry("conv-att")["status"] == "unhealthy"

    # 2. Conversation lost marks pool unhealthy.
    t_lost = offline.seed_running(offline.other, conv="conv-lost")
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET last_progress_at=?, conv_not_found_since=? WHERE id=?",
            (stamp(-700), stamp(-700), t_lost),
        )
    daemon._status(
        db.get_subagent_task(t_lost), _Watch(0, 0), 0, {"ok": True, "conv_found": False}, time.time(), approval=False
    )
    assert db.get_subagent_task(t_lost)["exit_code"] == 19
    assert db.get_pool_entry("conv-lost")["status"] == "unhealthy"

    # 3. Fenced dispatching probe failures: code!=0 or conv_found=False -> unhealthy; conv_found=True idle -> idle.
    for idx, (code, reply, expected_pool) in enumerate(
        [
            (14, {"ok": False, "conv_found": True, "in_progress": True}, "unhealthy"),
            (0, {"ok": True, "conv_found": False, "in_progress": False}, "unhealthy"),
            (0, {"ok": True, "conv_found": True, "in_progress": False}, "idle"),
        ]
    ):
        proj = offline.root / f"probe-{idx}"
        proj.mkdir()
        cid = f"conv-probe-{idx}"
        tid = offline.enqueue(proj, workspace_key=str(proj), mount_dir=str(proj), conv_id=cid)
        assert db.claim_next_subagent_task()["id"] == tid
        assert db.mark_subagent_ax_invoked(tid)
        assert db.lease_pool_entry(cid, tid, str(proj))
        future = Future()
        future.set_result((code, reply, 0))
        daemon._watches[tid] = _Watch(0, 0, operation="conv-status", future=future)
        daemon._watch(db.get_subagent_task(tid))
        assert db.get_subagent_task(tid)["status"] == "interrupted"
        assert db.get_pool_entry(cid)["status"] == expected_pool


def test_result_progress_tracks_signature_on_guest_clock_immune_to_skew(offline, monkeypatch):
    # 1. Live task (watch created while dispatching -> recovered=False): lagging & leading VirtioFS mtimes use guest clock.
    tid = offline.enqueue(workspace_key=str(offline.repo), mount_dir=str(offline.repo))
    assert db.claim_next_subagent_task()["id"] == tid
    driver.prepare_task_dir(offline.repo, tid, "work")
    assert db.mark_subagent_ax_invoked(tid)
    assert db.lease_pool_entry("c-skew", tid, str(offline.repo))
    daemon = SubagentDaemon()
    daemon._watches[tid] = _Watch(0, 0, recovered=False)
    task = db.mark_subagent_running(tid, "c-skew", app_state="working")
    db.update_subagent_progress(tid, no_progress_continue_count=2)
    result = Path(task["result_path"])

    guest_now = [time.time() + 10.0]
    monkeypatch.setattr(daemon_mod.time, "time", lambda: guest_now[0])
    # Lagging host mtime (600s behind guest clock) still registers progress on guest clock.
    result.write_text("chunk 1\n", encoding="utf-8")
    os.utime(result, (guest_now[0] - 600, guest_now[0] - 600))
    daemon._watch(db.get_subagent_task(tid))
    after1 = db.get_subagent_task(tid)
    assert after1["no_progress_continue_count"] == 0
    assert abs(daemon_mod._timestamp(after1["last_progress_at"]) - guest_now[0]) < 0.01

    # Unchanged signature on next tick does NOT advance last_progress_at.
    guest_now[0] += 5.0
    daemon._watch(db.get_subagent_task(tid))
    assert db.get_subagent_task(tid)["last_progress_at"] == after1["last_progress_at"]

    # Leading host mtime (600s ahead of guest clock) records guest_now, NOT future host mtime.
    result.write_text("chunk 1\nchunk 2\n", encoding="utf-8")
    os.utime(result, (guest_now[0] + 600, guest_now[0] + 600))
    daemon._watch(db.get_subagent_task(tid))
    after2 = db.get_subagent_task(tid)
    assert abs(daemon_mod._timestamp(after2["last_progress_at"]) - guest_now[0]) < 0.01

    # 2. Post-restart recovery (new daemon -> recovered=True): stale file does NOT refresh; future mtime clamps to now.
    stale_tid = offline.seed_running(offline.other, conv="c-stale")
    stale_result = Path(db.get_subagent_task(stale_tid)["result_path"])
    stale_result.write_text("old work\n", encoding="utf-8")
    old_ts = guest_now[0] - 3600
    os.utime(stale_result, (old_ts, old_ts))
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET started_at=?, last_progress_at=?, deadline_at=?, max_deadline_at=? WHERE id=?",
            (daemon_mod._iso(old_ts), daemon_mod._iso(old_ts), daemon_mod._iso(guest_now[0] - 10), daemon_mod._iso(guest_now[0] + 300), stale_tid),
        )
    restarted = SubagentDaemon()
    restarted._watch(db.get_subagent_task(stale_tid))
    assert restarted._watches[stale_tid].stopping == ("timed_out", 124, "Timed out waiting for result.md")

    future_proj = offline.root / "future-proj"
    future_proj.mkdir()
    future_tid = offline.seed_running(future_proj, conv="c-future")
    future_result = Path(db.get_subagent_task(future_tid)["result_path"])
    future_result.write_text("ahead\n", encoding="utf-8")
    os.utime(future_result, (guest_now[0] + 600, guest_now[0] + 600))
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET started_at=?, last_progress_at=? WHERE id=?",
            (daemon_mod._iso(guest_now[0] - 10), daemon_mod._iso(guest_now[0] - 10), future_tid),
        )
    restarted2 = SubagentDaemon()
    restarted2._watch(db.get_subagent_task(future_tid))
    clamped = db.get_subagent_task(future_tid)
    assert daemon_mod._timestamp(clamped["last_progress_at"]) <= guest_now[0] + 0.01


def test_zero_approval_cap_skips_unselected_inspect_but_audits_selected(offline):
    offline.host_state()
    # Unselected with cap=0: zero inspect_attention focus switches.
    t_un = offline.seed_running(conv="c-cap0-un", host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(status="card", card="Get Task Status", unselected=True)
    with offline.run(approval_policy="readonly_gemini_bus", max_auto_approvals_per_run=0):
        wait_task(t_un, app_state="needs_attention")
        wait_until(lambda: len(offline.calls("conv-status")) >= 4)
    assert not [c for c in offline.calls("conv-status") if c["inspect_attention"]]
    assert db.list_approval_audit(t_un) == []

    # Selected with cap=0: still audits approval_limit_reached.
    t_sel = offline.seed_running(offline.other, conv="c-cap0-sel", host_commands=True, tool_approval_mode="readonly_only")
    offline.plan(status="card", card="Get Task Status", unselected=False)
    daemon = SubagentDaemon(SubagentDaemonConfig(approval_policy="readonly_gemini_bus", max_auto_approvals_per_run=0))
    watch = _Watch(0, 0)
    daemon._status(
        db.get_subagent_task(t_sel),
        watch,
        0,
        {"ok": True, "conv_found": True, "needs_attention": True, "pending_tool_confirmation": "Get Task Status"},
        time.time(),
        approval=False,
    )
    assert watch.operation == "approve"
    code, reply = daemon._approve(db.get_subagent_task(t_sel), "Get Task Status")
    assert reply["denied"] is True and reply["denial_reason"] == "approval_limit_reached"
    (audit,) = db.list_approval_audit(t_sel)
    assert (audit["decision"], audit["reason"]) == ("deny", "approval_limit_reached")


def test_tick_prunes_pool_using_configured_retention_days(offline):
    seed_idle_lease("aged-3d", offline.repo)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE conv_pool SET updated_at=? WHERE conv_id='aged-3d'", (stamp(-3 * 86400),))
    daemon_keep = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), retention_days=7))
    daemon_keep.tick()
    assert db.get_pool_entry("aged-3d") is not None

    daemon_prune = SubagentDaemon(replace(SubagentDaemonConfig.from_env(), retention_days=2))
    daemon_prune.tick()
    assert db.get_pool_entry("aged-3d") is None


def test_driver_rejects_unicode_digit_task_ids(offline):
    bad = "sub_\u0661\u0662_deadbeef"
    with pytest.raises(ValueError, match="Invalid subagent task_id"):
        driver.prepare_task_dir(offline.repo, bad, "work")
    done, detail, sig = driver.check_result_done(offline.repo, bad)
    assert not done and "Invalid subagent task_id" in detail and sig is None


@pytest.mark.parametrize(
    "first_result",
    [
        (12, {"ok": False, "code": 12, "dispatch_mode": "fresh", "error": "task mode failed"}),
        (13, {"ok": False, "folder_mode": "parent", "error": "mount failed"}),
        (13, {"ok": False, "code": 13, "dispatch_mode": "fresh", "folder_mode": "exact", "switch_diag": ["sidebar:toggle"], "error": "sidebar"}),
    ],
)
def test_transient_fresh_ax_failure_retries_once_then_succeeds(offline, monkeypatch, first_result):
    monkeypatch.setattr(daemon_mod, "_FRESH_AX_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(daemon_mod, "_FRESH_DISPATCH_SETTLE_SECONDS", 0.0)
    attempts = []

    def fake_dispatch(mount, prompt_file, model=None, skip_post_wait=False):
        attempts.append((mount, skip_post_wait))
        if len(attempts) == 1:
            return first_result
        return 0, {"ok": True, "code": 0, "conv_id": "fresh-retry-ok", "dispatch_mode": "fresh"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", fake_dispatch)
    tid = offline.enqueue()
    with offline.run():
        task = wait_task(tid, status="running", conv_id="fresh-retry-ok")
    assert len(attempts) == 2 and task["redispatch_count"] == 1
    log_text = db.get_task_log_path(tid).read_text(encoding="utf-8")
    assert "[ax_dispatch_retry]" in log_text


def test_transient_fresh_ax_failure_stops_after_retry_budget_and_skips_unconnected(offline, monkeypatch):
    monkeypatch.setattr(daemon_mod, "_FRESH_AX_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(daemon_mod, "_FRESH_DISPATCH_SETTLE_SECONDS", 0.0)
    calls = []

    def always_code12(mount, prompt_file, model=None, skip_post_wait=False):
        calls.append(12)
        return 12, {"ok": False, "code": 12, "dispatch_mode": "fresh", "error": "still failing"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", always_code12)
    tid = offline.enqueue()
    with offline.run():
        task = wait_task(tid, status="failed", exit_code=12)
    assert len(calls) == 2 and task["redispatch_count"] == 1 and task["ax_invoked_at"] is None

    # Pre-dispatch directory config error (folder_mode="unconnected") must not retry.
    unconnected_calls = []

    def unconnected(mount, prompt_file, model=None, skip_post_wait=False):
        unconnected_calls.append(13)
        return 13, {"ok": False, "code": 13, "folder_mode": "unconnected", "error": "not connected"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", unconnected)
    tid2 = offline.enqueue(offline.other)
    with offline.run():
        task2 = wait_task(tid2, status="failed", exit_code=13)
    assert len(unconnected_calls) == 1 and task2["redispatch_count"] == 0


def test_duplicate_folder_basename_fails_before_ui_without_retry(offline, monkeypatch):
    monkeypatch.setattr(daemon_mod, "_FRESH_AX_RETRY_SECONDS", 0.01)
    calls = []

    def duplicate_basename(mount, prompt_file, **kwargs):
        calls.append(mount)
        return 13, {
            "ok": False,
            "folder_mode": "exact",
            "connected_folders": [mount, str(offline.other / Path(mount).name)],
            "error": "duplicate folder basename",
        }

    monkeypatch.setattr(ax_client, "dispatch_prompt", duplicate_basename)
    tid = offline.enqueue()
    with offline.run():
        wait_task(tid, status="failed", exit_code=13, redispatch_count=0, ax_invoked_at=None)
    assert calls == [str(offline.repo)]


def test_fresh_dispatch_settle_gap_serializes_burst(offline, monkeypatch):
    monkeypatch.setattr(daemon_mod, "_FRESH_DISPATCH_SETTLE_SECONDS", 0.15)
    started_at = []

    def fake_dispatch(mount, prompt_file, model=None, skip_post_wait=False):
        started_at.append(time.monotonic())
        return 0, {"ok": True, "code": 0, "conv_id": f"burst-{len(started_at)}", "dispatch_mode": "fresh"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", fake_dispatch)
    t1 = offline.enqueue(offline.repo)
    t2 = offline.enqueue(offline.other)
    with offline.run():
        wait_task(t1, status="running")
        wait_task(t2, status="running")
    assert len(started_at) == 2 and started_at[1] - started_at[0] >= 0.14


def test_run_helper_json_refuses_quarantined_or_unreadable_external_helper(offline, monkeypatch):
    marker = offline.root / "ran"
    binary = offline.root / "external-helper"
    binary.write_text(
        f"#!{sys.executable}\n"
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran')\n"
        f"print('{{\"ok\": true, \"code\": 0}}')\n"
    )
    binary.chmod(0o755)
    probed = []

    for reply in (
        SimpleNamespace(returncode=0, stdout="0081;0;fixture;\n", stderr=""),
        SimpleNamespace(returncode=2, stdout="", stderr="xattr failed\n"),
        SimpleNamespace(returncode=1, stdout="", stderr=""),
        SimpleNamespace(returncode=1, stdout="", stderr=f"xattr: [Errno 13] Permission denied: '{binary}'\n"),
        None,
    ):
        probed.clear()
        monkeypatch.setattr(ax_client, "_probe", lambda argv, r=reply: (probed.append(argv), r)[1])
        code, payload = run_helper_json(["check"], helper_bin=binary)
        assert code == 127 and payload["ok"] is False
        assert "quarantined" in payload["error"]
        assert probed == [["/usr/bin/xattr", "-p", "com.apple.quarantine", str(binary)]]
        assert not marker.exists()

    # Verify real /usr/bin/xattr path on macOS with sanitized tool env, quarantine tag, and 0o111 fail-closed.
    if sys.platform == "darwin":
        monkeypatch.undo()
        monkeypatch.setenv("PATH", "/nonexistent")
        monkeypatch.setenv("DEVELOPER_DIR", "/evil/developer")
        subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine", "0081;0;fixture;", str(binary)], check=True)
        code, payload = run_helper_json(["check"], helper_bin=binary)
        assert code == 127 and payload["ok"] is False and "quarantined" in payload["error"]
        assert not marker.exists()

        binary.chmod(0o111)
        try:
            code_exec_only, payload_exec_only = run_helper_json(["check"], helper_bin=binary)
            assert code_exec_only == 127 and payload_exec_only["ok"] is False
            assert "quarantined" in payload_exec_only["error"]
            assert not marker.exists()
        finally:
            binary.chmod(0o755)

        subprocess.run(["/usr/bin/xattr", "-d", "com.apple.quarantine", str(binary)], check=True)
        code_ok, payload_ok = run_helper_json(["check"], helper_bin=binary)
        assert code_ok == 0 and payload_ok == {"ok": True, "code": 0}
        assert marker.exists()


def test_driver_rejects_foreign_owned_handoff_files(offline, monkeypatch):
    tid = offline.enqueue()
    task_dir, brief, result = driver.prepare_task_dir(offline.repo, tid, "original brief")
    result.write_text("original result")
    alive = driver.touch_alive_file(task_dir)
    alive_before = alive.read_text()
    foreign_uid = os.geteuid() + 1

    with monkeypatch.context() as patch:
        patch.setattr(os, "geteuid", lambda: foreign_uid)
        with pytest.raises(OSError, match="foreign result.md"):
            driver.prepare_task_dir(offline.repo, tid, "must not overwrite")
        assert brief.read_text() == "original brief"

        result.unlink()
        with pytest.raises(OSError, match="foreign brief.md"):
            driver.prepare_task_dir(offline.repo, tid, "must not overwrite")
        assert brief.read_text() == "original brief"

        with pytest.raises(OSError, match="foreign \\.alive"):
            driver.touch_alive_file(task_dir)
        assert alive.read_text() == alive_before


def test_selected_approve_unexpected_click_with_next_card_emits_single_audit(offline, monkeypatch):
    monkeypatch.setenv("SUBAGENT_TOOL_APPROVAL_POLICY", "readonly_gemini_bus")
    offline.host_state()
    tid = offline.seed_running(host_commands=True, tool_approval_mode="readonly_only")
    task = db.get_subagent_task(tid)
    daemon = SubagentDaemon()
    monkeypatch.setattr(
        ax_client,
        "conv_status",
        lambda *a, **kw: (
            0,
            {
                "ok": True,
                "tool_allowed": "Run Host Command",
                "pending_tool_confirmation": "List Tasks",
                "needs_attention": True,
            },
        ),
    )
    code, reply = daemon._approve(task, "Get Task Status")
    assert code == 0 and not reply.get("denied")
    assert reply["unexpected_tool_allowed"] == "unexpected_click_not_eligible"
    audits = db.list_approval_audit(tid)
    assert len(audits) == 1
    assert (audits[0]["decision"], audits[0]["reason"], audits[0]["raw_title"]) == (
        "deny",
        "unexpected_click_not_eligible",
        "Run Host Command",
    )
    daemon._status(task, _Watch(0, 0), code, reply, time.time(), approval=True)
    current = db.get_subagent_task(tid)
    assert current["app_state"] == "awaiting_approval" and current["auto_approvals_count"] == 1


@pytest.mark.parametrize("interrupt", ["cancel", "stop", "terminal"])
def test_continue_rechecks_cancel_before_ax(offline, monkeypatch, interrupt):
    tid = offline.seed_running()
    daemon = SubagentDaemon()
    orig_check = driver.check_result_done

    def interrupt_before_send(*args, **kwargs):
        res = orig_check(*args, **kwargs)
        if interrupt == "cancel":
            db.request_cancel_subagent_task(tid)
        elif interrupt == "stop":
            daemon.stop()
        else:
            db.complete_subagent_task(tid, "done", exit_code=0)
        return res

    monkeypatch.setattr(driver, "check_result_done", interrupt_before_send)
    monkeypatch.setattr(ax_client, "continue_conversation", lambda *a, **kw: pytest.fail("must not send continue"))
    code, reply = daemon._execute(tid, "continue-conv", "")
    assert code == 130 and reply == {"error": "Continue cancelled", "skipped": True}
    assert db.get_subagent_task(tid)["continue_count"] == 0


@pytest.mark.parametrize(
    "ax_reply",
    [
        (0, {"ok": True, "continued": True, "conv_id": "c1"}),
        (124, {"ok": False, "ambiguous": True, "error": "AX helper timed out"}),
    ],
)
def test_continue_persists_count_immediately_and_never_double_increments(offline, monkeypatch, ax_reply):
    tid = offline.seed_running()
    daemon = SubagentDaemon()
    monkeypatch.setattr(ax_client, "continue_conversation", lambda *a, **kw: ax_reply)
    stale_task = db.get_subagent_task(tid)
    code, reply = daemon._execute(tid, "continue-conv", "")
    assert reply.get("continue_persisted") is True

    # Even if SIGTERM kills the daemon before _continued() runs, SQLite already persisted the count.
    persisted = db.get_subagent_task(tid)
    assert (persisted["continue_count"], persisted["no_progress_continue_count"], persisted["app_state"]) == (
        1,
        1,
        "working",
    )

    # Calling _continued afterwards must NOT double-increment or duplicate continue_sent logs.
    watch = _Watch(0, 0)
    daemon._continued(stale_task, watch, code, reply, time.time())
    after = db.get_subagent_task(tid)
    assert (after["continue_count"], after["no_progress_continue_count"]) == (1, 1)
    assert watch.fast_until > 0 and watch.next_continue > 0
    assert db.get_task_log_path(tid).read_text().count("[continue_sent]") == 1


def test_continue_strips_spoofed_persisted_flag_and_recovers_db_error(offline, monkeypatch):
    tid = offline.seed_running()
    daemon = SubagentDaemon()
    monkeypatch.setattr(
        ax_client,
        "continue_conversation",
        lambda *a, **kw: (0, {"ok": True, "continued": True, "continue_persisted": True}),
    )
    monkeypatch.setattr(
        db, "record_subagent_continue", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("locked"))
    )
    code, reply = daemon._execute(tid, "continue-conv", "")
    assert code == 0 and "continue_persisted" not in reply
    assert db.get_subagent_task(tid)["continue_count"] == 0
    daemon._continued(db.get_subagent_task(tid), _Watch(0, 0), code, reply, time.time())
    after = db.get_subagent_task(tid)
    assert (after["continue_count"], after["no_progress_continue_count"]) == (1, 1)


def test_fenced_dispatch_ok_without_conv_id_finishes_interrupted_maybe_sent(offline, monkeypatch):
    calls = []

    def missing_conv_id(*args, **kwargs):
        calls.append(args)
        return 0, {"ok": True, "code": 0, "dispatch_mode": "fresh"}

    monkeypatch.setattr(ax_client, "dispatch_prompt", missing_conv_id)
    tid = offline.enqueue()
    with offline.run():
        finished = wait_task(tid, status="interrupted", exit_code=14, app_state="maybe_sent")
    assert len(calls) == 1
    assert finished["ax_invoked_at"] is not None and finished["conv_id"] is None
    assert "missing conversation ID" in finished["error"]
    assert "[dispatch_error]" in db.get_task_log_path(tid).read_text()


def test_prepare_task_dir_manages_git_info_exclude_safely(tmp_path):
    # 1. Standard Git repo: adds .gemini-task/ idempotently without modifying .gitignore.
    mount = tmp_path / "mount"
    repo = mount / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    gitignore = repo / ".gitignore"
    gitignore.write_text("*.pyc\n", encoding="utf-8")

    tid1 = "sub_1_11111111"
    driver.prepare_task_dir(repo, tid1, "hello", mount_dir=mount)
    exclude = repo / ".git" / "info" / "exclude"
    first_content = exclude.read_text(encoding="utf-8")
    assert ".gemini-task/" in first_content.splitlines()
    assert gitignore.read_text(encoding="utf-8") == "*.pyc\n"
    porcelain = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
    assert ".gemini-task" not in porcelain

    # Second call is idempotent (exact bytes preserved).
    driver.prepare_task_dir(repo, "sub_2_22222222", "again", mount_dir=mount)
    assert exclude.read_text(encoding="utf-8") == first_content

    # 2. Git worktree under same mount writes into main repo commondir/info/exclude.
    main_repo = mount / "main_repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=main_repo, check=True)
    (main_repo / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)
    wt = mount / "wt_branch"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt", str(wt)], cwd=main_repo, check=True)
    driver.prepare_task_dir(wt, "sub_3_33333333", "wt task", mount_dir=mount)
    assert ".gemini-task/" in (main_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()

    # 3. Malicious gitdir pointing outside mount_dir is silently skipped.
    outside = tmp_path / "outside_git"
    outside.mkdir()
    (outside / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    evil = mount / "evil"
    evil.mkdir()
    (evil / ".git").write_text(f"gitdir: {outside}\n", encoding="utf-8")
    driver.prepare_task_dir(evil, "sub_4_44444444", "evil task", mount_dir=mount)
    assert not (outside / "info" / "exclude").exists()

    # 4. Symlinked .git/info/exclude is safely skipped without modifying target.
    sym_repo = mount / "sym_repo"
    sym_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=sym_repo, check=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched\n", encoding="utf-8")
    sym_exclude = sym_repo / ".git" / "info" / "exclude"
    sym_exclude.unlink()
    sym_exclude.symlink_to(victim)
    driver.prepare_task_dir(sym_repo, "sub_5_55555555", "sym task", mount_dir=mount)
    assert victim.read_text(encoding="utf-8") == "untouched\n"

    # 5. Non-Git directory succeeds cleanly.
    plain = mount / "plain_dir"
    plain.mkdir()
    task_dir, brief, _ = driver.prepare_task_dir(plain, "sub_6_66666666", "plain", mount_dir=mount)
    assert brief.read_text(encoding="utf-8") == "plain" and task_dir.is_dir()


def test_check_result_done_stable_and_normalize_ax_landmarks(tmp_path, monkeypatch):
    tid = "sub_7_77777777"
    _, _, result_path = driver.prepare_task_dir(tmp_path, tid, "prompt")
    result_path.write_text("first\nDONE\n", encoding="utf-8")

    # Changing result.md during settle window is rejected as unstable.
    def mutate_during_sleep(_sec):
        result_path.write_text("first\nmore content\nDONE\n", encoding="utf-8")

    monkeypatch.setattr(db.time, "sleep", mutate_during_sleep)
    ok, msg, _ = driver.check_result_done_stable(tmp_path, tid, settle_seconds=0.01)
    assert ok is False and "changing" in msg

    # Unchanged file across settle window succeeds.
    monkeypatch.setattr(db.time, "sleep", lambda _sec: None)
    ok2, msg2, sig2 = driver.check_result_done_stable(tmp_path, tid, settle_seconds=0.01)
    assert ok2 is True and msg2 == "DONE" and sig2 is not None

    # _normalize_ax_check retains valid landmarks and filters invalid entries.
    from gemini_subagent.subagent.daemon import _normalize_ax_check

    norm = _normalize_ax_check(
        0,
        {
            "ok": True,
            "code": 0,
            "landmarks": {
                "sidebar_list": {"found": True, "count": 5},
                "bad_count": {"found": True, "count": -1},
                "bad_bool": {"found": "yes", "count": 1},
            },
        },
    )
    assert norm["landmarks"] == {"sidebar_list": {"found": True, "count": 5}}
    assert "landmarks" not in _normalize_ax_check(0, {"ok": True, "code": 0})
