"""Offline northbound state and policy tests. No host worker, AX or live state."""

import fcntl
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from gemini_subagent import mcp_common
from gemini_subagent.subagent import db, policy


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SUBAGENT_STATE_DIR", str(root))
    return root


def test_layout_schema_and_private_modes(tmp_path, state, monkeypatch):
    monkeypatch.delenv("SUBAGENT_STATE_DIR")
    assert db.get_state_dir() == tmp_path / ".local/state/gemini-subagent"
    monkeypatch.setenv("SUBAGENT_STATE_DIR", "~/state")
    state.mkdir(mode=0o755)
    (state / "logs").mkdir(mode=0o755)
    for name in ("subagent.db", "subagent_state.json", "subagent.lock", "ax.lock"):
        (state / name).touch(mode=0o644)
    assert db.init_db() == state / "subagent.db"
    assert db.get_logs_dir() == state / "logs"
    assert db.get_ax_lock_path() == state / "ax.lock"
    assert db.get_daemon_lock_path() == state / "subagent.lock"
    assert db.get_daemon_state_path() == state / "subagent_state.json"
    assert db.read_daemon_state() is None
    assert db.write_daemon_state({"id": "试验"}) == db.get_daemon_state_path()
    assert db.read_daemon_state() == {"id": "试验"}
    with closing(db.connect_db()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.CURRENT_SCHEMA_VERSION == 3
        assert {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        } == {"subagent_tasks", "conv_pool", "approval_audit"}
        assert {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
        } == {
            "idx_subagent_tasks_status_created",
            "idx_subagent_tasks_request_id",
            "idx_subagent_tasks_cwd_created",
            "idx_conv_pool_mount_status",
            "idx_approval_audit_task_created",
        }
        for path in (state, db.get_logs_dir()):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700
        for name in (
            "subagent.db",
            "subagent.db-wal",
            "subagent.db-shm",
            "subagent_state.json",
            "subagent.lock",
            "ax.lock",
        ):
            assert stat.S_IMODE((state / name).stat().st_mode) == 0o600


def test_daemon_state_replaced_between_open_and_validation(monkeypatch):
    path = db.write_daemon_state({"generation": 1})
    original_open = os.open
    replaced = False

    def replace_after_open(name, *args, **kwargs):
        nonlocal replaced
        fd = original_open(name, *args, **kwargs)
        if name == path.name and not replaced:
            replaced = True
            db.write_daemon_state({"generation": 2})
        return fd

    monkeypatch.setattr(os, "open", replace_after_open)
    assert db.read_daemon_state() == {"generation": 2}
    assert replaced


def test_atomic_state_write_preserves_previous_on_error(state):
    db.write_daemon_state({"generation": 1})
    with pytest.raises(TypeError):
        db.write_daemon_state({"generation": object()})
    assert db.read_daemon_state() == {"generation": 1}
    assert list(state.iterdir()) == [db.get_daemon_state_path()]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "logs",
        "subagent.db",
        "subagent.db-shm",
        "subagent.db-wal",
        "subagent.db-journal",
        "subagent_state.json",
        "subagent.lock",
        "ax.lock",
    ],
)
def test_refuse_linked_state_targets(tmp_path, state, name):
    target = tmp_path / "private"
    if name in ("", "logs"):
        target.mkdir()
    else:
        target.write_bytes(b"private")
    if name:
        state.mkdir()
    (state / name).symlink_to(target)
    before = target.stat()
    with pytest.raises(OSError):
        db.init_db()
    if name == "subagent_state.json":
        with pytest.raises(OSError):
            db.write_daemon_state({})
        assert db.read_daemon_state() is None
    if name in ("", "logs", "subagent.db"):
        with pytest.raises(OSError):
            db.connect_db_readonly()
    assert before.st_mode == target.stat().st_mode
    if target.is_dir():
        assert not list(target.iterdir())
    else:
        assert target.read_bytes() == b"private"


@pytest.mark.parametrize("when", ["before_open", "after_open", "hardlink"])
def test_private_file_sidecar_race(tmp_path, monkeypatch, when):
    path = tmp_path / "subagent.db-wal"
    path.touch()
    path.chmod(0o644)
    original_open = os.open

    def racing_open(file, flags, mode=0o777, *, dir_fd=None):
        if file != path.name:
            return original_open(file, flags, mode, dir_fd=dir_fd)
        assert dir_fd is not None and os.path.samestat(os.fstat(dir_fd), path.parent.stat())
        if when == "before_open":
            path.unlink()
        fd = original_open(file, flags, mode, dir_fd=dir_fd)
        if when == "after_open":
            path.unlink()
        elif when == "hardlink":
            os.link(path, tmp_path / "alias")
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", racing_open)
        patch.setattr(os, "fchmod", lambda *_: pytest.fail("Unsafe sidecar chmod"))
        if when == "hardlink":
            with pytest.raises(OSError, match="linked"):
                mcp_common.ensure_private_file(path)
        else:
            mcp_common.ensure_private_file(path, create=False)
            assert not path.exists()


def test_safe_read_capping_and_fifo(tmp_path, state):
    path = tmp_path / "file"
    path.write_bytes(b"1234")
    assert db.safe_read_regular_file(path, max_bytes=4) == (b"1234", False)
    assert db.safe_read_regular_file(path, max_bytes=2) == (b"12", True)
    assert db.safe_read_regular_file(path, max_bytes=0) == (b"", True)
    for invalid in (-1, True, False):
        with pytest.raises(ValueError):
            db.safe_read_regular_file(path, max_bytes=invalid)
    with pytest.raises(OSError):
        db.safe_read_regular_file(tmp_path)
    state.mkdir()
    os.mkfifo(db.get_db_path())
    with pytest.raises(OSError):
        db.safe_read_regular_file(db.get_db_path())
    with pytest.raises(OSError):
        db.init_db()
    with pytest.raises(OSError):
        db.connect_db_readonly()


@pytest.mark.parametrize("link", [".gemini-task", "task", "result", "nested"])
def test_task_result_pins_directories(tmp_path, link):
    task_id = "sub_123_abcdef01"
    root = tmp_path / ".gemini-task"
    task_dir = root / task_id
    task_dir.mkdir(parents=True)
    result = task_dir / "result.md"
    result.write_bytes(b"secret")
    assert db.safe_read_task_result(tmp_path, task_id, max_bytes=3) == (b"sec", True)
    with pytest.raises(ValueError):
        db.safe_read_task_result(tmp_path, "../" + task_id)
    target = tmp_path / "other"
    original = {".gemini-task": root, "task": task_dir, "result": result, "nested": task_dir}[link]
    if link == "nested":
        result = task_dir / "nested" / "output"
        result.parent.mkdir()
        result.write_bytes(b"secret")
    original.rename(target)
    original.symlink_to(target)
    with pytest.raises(OSError):
        db.safe_read_regular_file(result)
    with pytest.raises(OSError):
        db.safe_read_task_result(tmp_path, task_id)


def _tree_metadata(state):
    return {
        p.name: (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        for p in [state, *state.iterdir()]
        if (info := p.stat())
    }


def test_readonly_never_initializes(state):
    with pytest.raises(FileNotFoundError):
        db.connect_db_readonly()
    report = db.inspect_db_readonly()
    assert not report["db_ok"] and not report["schema_ready"] and report["db_error"]
    assert report["pool"] == db.EMPTY_POOL and not state.exists()
    state.mkdir()
    with pytest.raises(FileNotFoundError):
        db.connect_db_readonly()
    assert not list(state.iterdir())


@pytest.mark.parametrize("live_wal", [False, True])
def test_readonly_snapshot_zero_mutation(state, live_wal):
    path = db.init_db()
    with closing(db.connect_db()) as writer:
        task, _ = db.enqueue_subagent_task("pending", str(state))
        if not live_wal:
            writer.close()
        assert (state / "subagent.db-wal").exists() == live_wal
        path.chmod(0o644)
        state.chmod(0o750)
        before = _tree_metadata(state)
        with closing(db.connect_db_readonly()) as snapshot:
            assert snapshot.execute("PRAGMA database_list").fetchone()["file"] == ""
            assert snapshot.execute("PRAGMA query_only").fetchone()[0] == 1
            assert snapshot.execute("SELECT id FROM subagent_tasks").fetchone()["id"] == task["id"]
            with pytest.raises(sqlite3.OperationalError):
                snapshot.execute("DELETE FROM subagent_tasks")
        report = db.inspect_db_readonly()
        assert report["schema_ready"] and report["schema_version"] == 3 and report["journal_mode"] == "wal"
        assert before == _tree_metadata(state)


def test_readonly_snapshots_reject_foreign_db_and_sidecars(monkeypatch):
    path = db.init_db()
    foreign_uid = os.geteuid() + 1
    with monkeypatch.context() as patch:
        patch.setattr(os, "geteuid", lambda: foreign_uid)
        with pytest.raises(OSError, match="not owned"):
            db.connect_db_readonly()

    wal = path.with_name(path.name + "-wal")
    wal.touch()
    original_stat = os.stat

    def foreign_wal(name, *args, **kwargs):
        info = original_stat(name, *args, **kwargs)
        if name == wal.name and kwargs.get("dir_fd") is not None:
            return os.stat_result((*info[:4], foreign_uid, *info[5:]))
        return info

    monkeypatch.setattr(os, "stat", foreign_wal)
    with pytest.raises(OSError, match="not owned"):
        db.list_subagent_tasks()
    with pytest.raises(OSError, match="not owned"):
        db.connect_db_readonly()


def test_snapshot_retries_if_wal_changes_mid_copy(tmp_path, monkeypatch):
    original_copy = shutil.copyfileobj
    copied = []
    with closing(db.connect_db()) as writer:
        db.enqueue_subagent_task("original", str(tmp_path))
        database = db.get_db_path()
        pair = [database.stat().st_ino, Path(f"{database}-wal").stat().st_ino]

        def copy_with_commit(source, destination):
            original_copy(source, destination)
            copied.append(os.fstat(source.fileno()).st_ino)
            if copied == pair:
                writer.execute("UPDATE subagent_tasks SET app_state='changed'")

        monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: None)
        monkeypatch.setattr(shutil, "copyfileobj", copy_with_commit)
        with closing(db.connect_db_readonly()) as snapshot:
            assert snapshot.execute("SELECT app_state FROM subagent_tasks").fetchone()[0] == "changed"
            writer.execute("UPDATE subagent_tasks SET app_state='later'")
            assert snapshot.execute("SELECT app_state FROM subagent_tasks").fetchone()[0] == "changed"
    assert copied.count(database.stat().st_ino) == 2


@pytest.mark.parametrize("conflict", ["journal", "changed"])
def test_snapshot_conflicts_consume_busy_budget(tmp_path, monkeypatch, conflict):
    source = tmp_path / "subagent.db"
    source.write_bytes(b"original")
    snapshot = tmp_path / "copy" / source.name
    snapshot.parent.mkdir()
    if conflict == "journal":
        (tmp_path / "subagent.db-journal").write_bytes(b"active")
    else:
        copy = shutil.copyfileobj

        def changing_copy(src, dst):
            copy(src, dst)
            with source.open("ab") as writer:
                writer.write(b"x")

        monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: None)
        monkeypatch.setattr(shutil, "copyfileobj", changing_copy)

    delays = []
    monkeypatch.setattr(mcp_common, "time", SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append))
    with db.db_busy_timeout(35), pytest.raises(sqlite3.OperationalError, match="database is busy") as exc:
        mcp_common.copy_sqlite_files(source, snapshot, busy_timeout_ms=35)
    assert mcp_common.is_db_busy_error(exc.value)
    assert len(delays) > 1 and sum(delays) == pytest.approx(0.035)


def test_snapshot_retries_transient_rollback_journal(tmp_path, monkeypatch):
    source = db.init_db()
    journal = source.with_name(source.name + "-journal")
    journal.write_bytes(b"active")
    monkeypatch.setattr(mcp_common, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: journal.unlink()))
    with db.db_busy_timeout(100):
        assert db.readonly_subagent_snapshot()["schema_ready"]
    assert not journal.exists()


def test_inspection_uses_supplied_snapshot(state):
    snapshot = sqlite3.connect(":memory:", factory=db.SnapshotConnection)
    snapshot.source_journal_mode = "delete"
    snapshot.execute("PRAGMA user_version=1")

    def connect(directory):
        assert directory == state
        return snapshot

    report = db.inspect_db_readonly(state, connect_fn=connect)
    assert report["schema_version"] == 1 and report["journal_mode"] == "delete"
    assert not report["schema_ready"] and not state.exists()
    with pytest.raises(sqlite3.ProgrammingError):
        snapshot.execute("SELECT 1")


def test_inspection_does_not_repair_missing_index(state):
    with closing(db.connect_db()) as conn:
        conn.execute("DROP INDEX idx_subagent_tasks_request_id")
    before = _tree_metadata(state)
    assert not db.inspect_db_readonly()["schema_ready"]
    assert _tree_metadata(state) == before
    db.init_db()
    assert db.inspect_db_readonly()["schema_ready"]


def test_busy_timeout_is_scoped():
    with db.db_busy_timeout(85), closing(db.connect_db()) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 85
    with closing(db.connect_db()) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] != 85


@pytest.mark.parametrize(
    "invalid",
    [
        {"cwd": "relative"},
        {"cwd": "/repo\n"},
        {"prompt": ""},
        {"prompt": " \t"},
        {"prompt": "界" * (256 * 1024 // 3 + 1)},
        {"conv_id": "conv\r"},
        {"model": "mo\x7fdel"},
        {"request_id": "\tid"},
        {"request_id": ""},
        {"request_id": "   "},
        {"request_id": "has space"},
        {"request_id": "x" * (db.REQUEST_ID_MAX_LEN + 1)},
        {"tool_approval_mode": "allowlist"},
        {"timeout_seconds": 59},
        {"timeout_seconds": 7201},
        {"timeout_seconds": True},
        {"timeout_seconds": 60.0},
        {"conv_id": " c"},
        {"conv_id": "c "},
        {"model": " model"},
        {"model": "model "},
        {"host_commands": "false"},
        {"mode": "followup"},
        {"mode": "new", "conv_id": "other"},
        {"mode": "unknown"},
    ],
)
def test_validate_before_enqueue(tmp_path, state, invalid):
    with pytest.raises(ValueError):
        db.enqueue_subagent_task(**{"prompt": "test", "cwd": str(tmp_path), **invalid})
    assert not state.exists()


@pytest.mark.parametrize("field", ["cwd", "conv_id", "target_conv_id", "model", "workspace_key", "mount_dir"])
def test_enqueue_rejects_surrogates_before_creating_state(tmp_path, state, field):
    args = {"cwd": str(tmp_path), field: str(tmp_path / "bad\udcff")}
    with pytest.raises(ValueError, match="UTF-8"):
        db.enqueue_subagent_task("test", **args)
    assert not state.exists()


def test_request_id_exact_dedup_and_conflict(tmp_path):
    args = dict(prompt="a" * (256 * 1024), cwd=str(tmp_path), request_id="id", timeout_seconds=60)
    task, duplicate = db.enqueue_subagent_task(**args)
    assert not duplicate and db.SUBAGENT_TASK_ID_RE.fullmatch(task["task_id"])
    assert len(task["request_fingerprint"]) == 64
    assert db.enqueue_subagent_task(**{**args, "cwd": str(tmp_path) + "/."}) == (task, True)
    for changed in (
        {"prompt": "b"},
        {"cwd": str(tmp_path / "other")},
        {"model": "model"},
        {"conv_id": "c"},
        {"host_commands": False},
        {"timeout_seconds": 7200},
        {"tool_approval_mode": "allow_host_commands"},
    ):
        with pytest.raises(db.RequestIdConflictError) as exc:
            db.enqueue_subagent_task(**{**args, **changed})
        assert exc.value.existing_task_id == task["id"]
        assert exc.value.existing_task == task
    assert db.list_subagent_tasks() == [task]


def _enqueue(path, **kwargs):
    task, _ = db.enqueue_subagent_task("do work", str(path), workspace_key=str(path), **kwargs)
    return task["id"]


@pytest.mark.parametrize("variant", ["case", "nfd", "firmlink"])
def test_darwin_task_and_pool_filters_match_aliases_before_limit(tmp_path, monkeypatch, variant):
    repo = tmp_path / "Café"
    if variant == "firmlink":
        repo.mkdir()
        alias = Path("/System/Volumes/Data") / repo.relative_to("/")
        if not alias.exists() or not alias.samefile(repo):
            pytest.skip("temporary directory has no data volume alias")
    else:
        # A removed workspace can still be listed under another spelling.
        alias = tmp_path / ("CAFÉ" if variant == "case" else "Cafe\u0301")
    monkeypatch.setattr(sys, "platform", "darwin")
    first, second = _enqueue(repo), _enqueue(repo)
    done = _enqueue(repo)
    db.complete_subagent_task(done, "done")
    other = _enqueue(tmp_path / "other")
    for cid, tid, mount in (("one", first, repo), ("two", second, repo), ("other", other, tmp_path / "other")):
        assert db.lease_pool_entry(cid, tid, str(mount))

    for readonly in (True, False):
        rows = db.list_subagent_tasks(limit=1, cwd=str(alias), status="pending", readonly=readonly)
        assert [row["id"] for row in rows] == [second]
        assert db.list_subagent_tasks(limit=0, cwd=str(alias), readonly=readonly) == []
    assert [row["conv_id"] for row in db.list_pool_entries(str(alias))] == ["two", "one"]


@pytest.mark.parametrize("key", ["", "   "])
def test_claim_uses_cwd_for_blank_active_workspace(tmp_path, key):
    first = _enqueue(tmp_path)
    assert db.claim_next_subagent_task()["id"] == first
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET workspace_key=? WHERE id=?", (key, first))
    _enqueue(tmp_path)
    assert db.claim_next_subagent_task() is None


def test_claim_fifo_external_busy_and_crash_fence(tmp_path):
    repo = tmp_path / "repo"
    first = _enqueue(repo)
    second = _enqueue(repo)
    third = _enqueue(tmp_path / "repo-2")
    assert db.claim_next_subagent_task([str(repo)], [])["id"] == third
    claimed = db.claim_next_subagent_task([], [])
    assert claimed["id"] == first and claimed["status"] == "dispatching" and claimed["ax_invoked_at"] is None
    assert db.claim_next_subagent_task() is None
    assert db.mark_subagent_running(first, "conv") is None
    assert db.mark_subagent_ax_invoked(first)
    fence = db.get_subagent_task(first)["ax_invoked_at"]
    assert fence and not db.mark_subagent_ax_invoked(first)
    running = db.mark_subagent_running(first, "conv", dispatch_mode="fresh", mount_dir=str(repo))
    assert running["status"] == "running" and running["ax_invoked_at"] == fence
    assert running["deadline_at"] > running["started_at"]
    assert db.claim_next_subagent_task() is None
    assert {t["id"] for t in db.list_active_subagent_tasks()} == {first, third}
    assert db.list_subagent_tasks(cwd=str(repo), status="pending")[0]["id"] == second
    progress = db.update_subagent_progress(first, app_state="working", continue_count=1, needs_attention_since=fence)
    assert progress["continue_count"] == 1 and progress["app_state"] == "working"
    assert db.update_subagent_progress(first, needs_attention_since=None)["needs_attention_since"] is None
    with pytest.raises(ValueError):
        db.update_subagent_progress(first, status="done")
    done = db.complete_subagent_task(first, "done", exit_code=0)
    assert done["finished_at"] and "diag" not in done
    assert db.complete_subagent_task(first, "failed") is None
    assert db.update_subagent_progress(first, app_state="late") is None
    assert db.get_subagent_task(first) == done
    assert db.claim_next_subagent_task()["id"] == second


def test_concurrent_enqueue_on_empty_database(tmp_path):
    barrier = Barrier(6)

    def enqueue():
        barrier.wait(timeout=5)
        return db.enqueue_subagent_task("same", str(tmp_path), request_id="retry")

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(enqueue) for _ in range(6)]
        results = [f.result() for f in futures]
    assert len({task["id"] for task, _ in results}) == 1
    assert sum(duplicate for _, duplicate in results) == 5
    assert len(db.list_subagent_tasks()) == 1


def test_second_connection_preserves_cross_process_writer_lock():
    # Closing a separately opened SHM descriptor can release every lock on
    # that inode for this process, even though SQLite still sees a writer.
    check = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=0)
try:
    conn.execute("BEGIN IMMEDIATE")
except sqlite3.OperationalError as exc:
    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
else:
    raise AssertionError("Second process acquired an active write transaction")
finally:
    conn.close()
"""
    with closing(db.connect_db()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with closing(db.connect_db()):
            subprocess.run([sys.executable, "-B", "-c", check, str(db.get_db_path())], check=True, timeout=5)


def test_simultaneous_claims_serialize(tmp_path):
    _enqueue(tmp_path)
    _enqueue(tmp_path)
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return db.claim_next_subagent_task()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(claim) for _ in range(2)]
        assert sum(f.result() is not None for f in futures) == 1
    assert len(db.list_subagent_tasks(status="pending")) == 1


@pytest.mark.parametrize("candidate,blocker", [(True, False), (False, True), (True, True), (False, False)])
@pytest.mark.parametrize("external", [False, True])
def test_conservative_mutex_in_either_direction(tmp_path, candidate, blocker, external):
    parent = tmp_path / "repo"
    blocked, conservative = [], []
    if external:
        (conservative if blocker else blocked).append(str(parent))
    else:
        _enqueue(parent, workspace_key_conservative=blocker)
        assert db.claim_next_subagent_task()
    child = _enqueue(parent / "sub", workspace_key_conservative=candidate)
    sibling = _enqueue(tmp_path / "repo-2")
    expected = sibling if candidate or blocker else child
    assert db.claim_next_subagent_task(blocked, conservative)["id"] == expected


def test_resolution_reset_and_cancel(tmp_path):
    cwd = str(tmp_path)
    pending, _ = db.enqueue_subagent_task("unresolved", cwd)
    task_id = pending["id"]
    assert db.list_pending_subagent_cwds(only_unresolved=True) == [(task_id, cwd, None)]
    assert db.claim_next_subagent_task() is None
    assert db.update_subagent_workspace_keys({task_id: (cwd, True)}) == 1
    assert not db.list_pending_subagent_cwds(only_unresolved=True)
    assert db.reset_pending_workspace_keys() == 1
    assert not db.get_subagent_task(task_id)["workspace_key_conservative"]
    db.update_subagent_workspace_keys({task_id: cwd})
    assert db.request_cancel_subagent_task(task_id)["status"] == "cancelled"
    assert not db.request_cancel_subagent_task(task_id)["cancelled"]
    assert db.claim_next_subagent_task() is None
    active = _enqueue(tmp_path)
    assert db.claim_next_subagent_task()["id"] == active
    assert db.request_cancel_subagent_task(active)["cancelled"]
    assert not db.mark_subagent_ax_invoked(active)
    assert db.get_subagent_task(active)["cancel_requested"]
    assert db.update_subagent_workspace_keys({active: cwd}) == 0
    assert db.complete_subagent_task(active, "cancelled")["finished_at"]
    assert db.get_subagent_task("unknown") is None


def test_followup_waits_for_busy_conversation_even_across_workspaces(tmp_path):
    assert db.lease_pool_entry("c", "owner", str(tmp_path))
    first = _enqueue(tmp_path / "a", mode="followup", target_conv_id="c")
    _enqueue(tmp_path / "b", conv_id="c")
    assert db.claim_next_subagent_task() is None
    assert db.release_pool_entry("c", task_id="owner")
    assert db.claim_next_subagent_task()["id"] == first
    assert db.claim_next_subagent_task() is None


def test_pool_lease_guards_preserve_new_owner(tmp_path):
    mount = str(tmp_path)
    assert db.lease_pool_entry("c", "first", mount)
    assert not db.lease_pool_entry("c", "intruder", mount)
    assert db.release_pool_entry("c", task_id="first")
    assert not db.lease_pool_entry("c", "next", str(tmp_path / "other"))
    assert db.lease_pool_entry("c", "next", mount)
    leased = db.get_pool_entry("c")
    assert not db.release_pool_entry("c", task_id="first")
    assert not db.mark_pool_entry_unhealthy("c", task_id="first")
    assert not db.restore_pool_entry("c", "first", None)
    assert db.get_pool_entry("c") == leased
    assert db.mark_pool_entry_unhealthy("c", task_id="next")
    entry = db.get_pool_entry("c")
    assert entry["status"] == "unhealthy" and entry["task_id"] is None
    assert not db.lease_pool_entry("c", "next", mount)


@pytest.mark.parametrize("mark_unhealthy", [False, True])
def test_terminal_outcome_and_lease_release_rollback_together(tmp_path, mark_unhealthy):
    tid = _enqueue(tmp_path)
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    assert db.record_fresh_dispatch(tid, "new", str(tmp_path))
    assert db.mark_subagent_running(tid, "new", dispatch_mode="fresh")
    with closing(db.connect_db()) as conn:
        conn.execute("""CREATE TRIGGER refuse_release BEFORE UPDATE ON conv_pool
                        BEGIN SELECT RAISE(ABORT, 'release failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="release failure"):
            db.complete_subagent_task(tid, "done", mark_unhealthy=mark_unhealthy)
        assert db.get_subagent_task(tid)["status"] == "running"
        assert db.get_pool_entry("new")["task_id"] == tid
        conn.execute("DROP TRIGGER refuse_release")
    assert db.complete_subagent_task(tid, "done", mark_unhealthy=mark_unhealthy)
    entry = db.get_pool_entry("new")
    assert entry["status"] == ("unhealthy" if mark_unhealthy else "idle")
    assert entry["task_id"] is None


def test_fresh_dispatch_rejects_existing_idle_conversation(tmp_path):
    assert db.lease_pool_entry("existing", "prior", str(tmp_path))
    assert db.release_pool_entry("existing", task_id="prior")
    before = db.get_pool_entry("existing")
    tid = _enqueue(tmp_path)
    assert db.claim_next_subagent_task()["id"] == tid and db.mark_subagent_ax_invoked(tid)
    assert not db.record_fresh_dispatch(tid, "existing", str(tmp_path))
    assert db.get_subagent_task(tid)["conv_id"] == "existing"
    assert db.get_pool_entry("existing") == before


def test_pool_lease_recovery(tmp_path):
    mount = str(tmp_path)
    assert db.lease_pool_entry("c", "owner", mount)
    assert db.lease_pool_entry("d", "live", mount)
    assert db.reconcile_pool_leases({"owner", "live"}) == 0
    assert db.reconcile_pool_leases({"live"}) == 1
    assert db.get_pool_entry("c")["status"] == "idle" and db.get_pool_entry("c")["task_id"] is None
    assert db.get_pool_entry("d")["task_id"] == "live"


@pytest.mark.parametrize("status", ["pending", "dispatching", "done"])
def test_charge_cap_records_audit_without_changing_non_running_task(tmp_path, status):
    tid = _enqueue(tmp_path)
    if status == "dispatching":
        db.claim_next_subagent_task()
    elif status == "done":
        db.complete_subagent_task(tid, "done")
    before = db.get_subagent_task(tid)
    assert before["status"] == status
    audit = db.record_approval_audit(tid, None, "raw", "tool", "deny", "deny", "unverified", charge_cap=True)
    assert db.get_subagent_task(tid) == before
    assert [row["id"] for row in db.list_approval_audit(tid)] == [audit]


def test_approval_audit_and_retention_protect_live_and_recent_tasks(tmp_path):
    old, active, kept = [_enqueue(tmp_path) for _ in range(3)]
    for task_id in (old, kept):
        db.complete_subagent_task(task_id, "failed", error="dispatch failed")
        for decision in ("allow", "deny"):
            db.record_approval_audit(task_id, "c", "List Tasks?", "list_tasks", "allowlist", decision, "reason")
    assert db.list_approval_audit(old, limit=1)[0]["decision"] == "deny"
    assert db.prune_subagent_tasks(keep_min=0)["deleted_tasks"] == 0
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET created_at='2000-01-01', updated_at='2000-01-01'")
    assert db.prune_subagent_tasks(keep_min=1) == {"deleted_tasks": 1, "deleted_audits": 2, "deleted_logs": 0}
    assert not db.list_approval_audit(old) and db.get_subagent_task(old) is None
    assert [row["task_id"] for row in db.list_approval_audit()] == [kept, kept]
    assert db.get_subagent_task(active)["status"] == "pending"


@pytest.mark.parametrize(
    "name",
    [
        "Run Host Command",
        "gemini-bus: run_host_command",
        "run_host_command",
        " GEMINI-BUS/Run--Host Command? ",
        "gemini bus: Run Host Command",
        '"mcp__gemini-bus__Run Host Command"？',
        "‘gemini-bus: 'Run Host Command'?’",
        "「gemini-bus: 『Run Host Command』?」",
        "『mcp__gemini_bus__run-host-command』？",
    ],
)
def test_canonical_tool_name(name):
    assert policy.canonicalize_tool_name(name) == "run_host_command"


def test_dispatch_switch_and_fail_closed_config():
    assert policy.is_dispatch_allowed({})
    for flag in ("0", "False", "no", " OFF ", ""):
        assert not policy.is_dispatch_allowed({"SUBAGENT_ALLOW_DISPATCH": flag})
    assert policy.get_approval_policy_config({}) == {
        "policy": "deny",
        "allowlist": frozenset(),
        "raw_allowlist": (),
        "max_approvals": 20,
    }
    env = {
        "SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist",
        "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": ", *, run_*, get_??, [x], Run Host Command, gemini-bus/list-tasks, ''",
        "SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN": "4",
    }
    config = policy.get_approval_policy_config(env)
    assert config == {
        "policy": "allowlist",
        "allowlist": {"run_host_command", "list_tasks"},
        "raw_allowlist": ("Run Host Command", "gemini-bus/list-tasks"),
        "max_approvals": 4,
    }
    env["SUBAGENT_TOOL_APPROVAL_POLICY"] = "allow_all"
    assert policy.get_approval_policy_config(env)["policy"] == "deny"
    for invalid in ("-1", "n/a", "0"):
        env["SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN"] = invalid
        assert policy.get_approval_policy_config(env)["max_approvals"] == 0
    for invalid in ("", "  ", '""', "gemini-bus: ？"):
        with pytest.raises(ValueError):
            policy.canonicalize_tool_name(invalid)


@pytest.mark.parametrize("name", ["gemini-bus:Custom Tool", "「GEMINI_BUS/Custom Tool」", "mcp__gemini_bus__custom-tool"])
def test_host_prefix_filtered_before_normalization(name):
    assert policy.is_host_prefixed_tool(f"\u3000{name}？")
    assert not policy.is_host_prefixed_tool("mcp__other__custom_tool")
    cfg = policy.get_approval_policy_config(
        {
            "SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist",
            "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": f" {name}, gemini-bus:*, gemini-bus:, list_tasks ",
        }
    )
    assert cfg["raw_allowlist"] == (name, "list_tasks")
    assert cfg["allowlist"] == {"custom_tool", "list_tasks"}
    assert policy.compute_effective_approval_tools(
        cfg["policy"], cfg["raw_allowlist"], "allow_host_commands", host_commands=False
    ) == (frozenset(), "deny")
    # A separately listed app tool may have the same canonical name.
    assert policy.compute_effective_approval_tools(
        "allowlist", [name, "custom_tool"], "allow_host_commands", host_commands=False
    ) == ({"custom_tool"}, "allowlist")


READONLY = frozenset({"get_task_status", "read_task_output", "list_tasks", "get_host_info"})
EXPLICIT = frozenset({"list_tasks", "run_host_command", "other"})


@pytest.mark.parametrize(
    "daemon,alive",
    [
        (None, False),
        (None, True),
        ({"tool_approval_allowlist": ["ignored"]}, True),
        ({"allow_dispatch": False, "tool_approval_policy": "deny", "max_auto_approvals_per_run": 0}, False),
    ],
)
def test_daemon_security_state_environment_fallback(daemon, alive):
    env = {
        "SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist",
        "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "gemini-bus:Run Host Command,*,bad\0name,Local Tool",
        "SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN": "7",
    }
    assert policy.resolve_daemon_security_state(daemon, daemon_alive=alive, env_map=env) == {
        "allow_dispatch": True,
        "policy": "allowlist",
        "allowlist": frozenset({"run_host_command", "local_tool"}),
        "raw_allowlist": ("gemini-bus:Run Host Command", "Local Tool"),
        "max_approvals": 7,
    }


@pytest.mark.parametrize("flag,allowed", [(True, True), (False, False), (1, False), ("true", False), (None, False)])
def test_daemon_dispatch_requires_both_switches(flag, allowed):
    daemon = {"allow_dispatch": flag}
    assert policy.resolve_daemon_security_state(daemon, daemon_alive=True, env_map={})["allow_dispatch"] is allowed
    for alive in (True, False):
        state = policy.resolve_daemon_security_state(
            daemon, daemon_alive=alive, env_map={"SUBAGENT_ALLOW_DISPATCH": "off"}
        )
        assert state["allow_dispatch"] is False


@pytest.mark.parametrize(
    "raw,expected,tools",
    [
        ("deny", "deny", frozenset()),
        ("readonly_gemini_bus", "readonly_gemini_bus", READONLY),
        ("allow_all", "deny", frozenset()),
        (None, "deny", frozenset()),
        (["allowlist"], "deny", frozenset()),
    ],
)
def test_daemon_security_state_clips_allowlist_to_policy(raw, expected, tools):
    env = {"SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist", "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "env_tool"}
    daemon = {"tool_approval_policy": raw, "tool_approval_allowlist": ["run_host_command"]}
    state = policy.resolve_daemon_security_state(daemon, daemon_alive=True, env_map=env)
    assert state == {
        "allow_dispatch": True,
        "policy": expected,
        "allowlist": tools,
        "raw_allowlist": tuple(sorted(tools)),
        "max_approvals": 20,
    }
    assert isinstance(state["allowlist"], frozenset)


@pytest.mark.parametrize("name,tools", [("deny", frozenset()), ("readonly_gemini_bus", READONLY)])
def test_offline_policy_clips_tools_without_changing_environment_config(name, tools):
    env = {"SUBAGENT_TOOL_APPROVAL_POLICY": name, "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "run_host_command"}
    assert policy.get_approval_policy_config(env)["raw_allowlist"] == ("run_host_command",)
    state = policy.resolve_daemon_security_state(None, daemon_alive=False, env_map=env)
    assert state["policy"] == name and state["allowlist"] == tools
    assert state["raw_allowlist"] == tuple(sorted(tools))


def test_daemon_allowlist_preserves_prefix_and_filters_invalid_entries():
    env = {"SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist", "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": "env_tool"}
    daemon = {"tool_approval_policy": "allowlist", "max_auto_approvals_per_run": 3}
    for invalid in ({}, {"tool_approval_allowlist": None}, {"tool_approval_allowlist": "env_tool"}):
        state = policy.resolve_daemon_security_state({**daemon, **invalid}, daemon_alive=True, env_map=env)
        assert state["allowlist"] == frozenset() and state["raw_allowlist"] == ()
    daemon["tool_approval_allowlist"] = [
        " gemini-bus:Run Host Command ", "Local Tool", "get_*", "bad?", "[abc]", "a\nb", "x\x7fy", None,
    ]
    state = policy.resolve_daemon_security_state(daemon, daemon_alive=True, env_map=env)
    assert state == {
        "allow_dispatch": True,
        "policy": "allowlist",
        "allowlist": frozenset({"run_host_command", "local_tool"}),
        "raw_allowlist": ("gemini-bus:Run Host Command", "Local Tool"),
        "max_approvals": 3,
    }
    assert isinstance(state["allowlist"], frozenset)


@pytest.mark.parametrize(
    "cap,expected", [(True, 0), (False, 0), (-1, 0), ("bad", 0), ("5", 0), (None, 0), (2.5, 0), (0, 0), (4, 4)]
)
def test_daemon_approval_cap_is_independent_of_policy_field(cap, expected):
    state = policy.resolve_daemon_security_state(
        {"max_auto_approvals_per_run": cap},
        daemon_alive=True,
        env_map={"SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN": "9"},
    )
    assert type(state["max_approvals"]) is int
    assert state["max_approvals"] == expected


@pytest.mark.parametrize("ceiling", ["deny", "readonly_gemini_bus", "allowlist", "unknown"])
@pytest.mark.parametrize("request_mode", ["deny", "readonly_only", "allow_host_commands", "unknown"])
def test_approval_matrix(ceiling, request_mode):
    expected = {
        ("readonly_gemini_bus", "readonly_only"): READONLY,
        ("readonly_gemini_bus", "allow_host_commands"): READONLY,
        ("allowlist", "readonly_only"): {"list_tasks"},
        ("allowlist", "allow_host_commands"): EXPLICIT,
    }.get((ceiling, request_mode), frozenset())
    assert policy.READONLY_GEMINI_BUS_TOOLS == READONLY
    tools, label = policy.compute_effective_approval_tools(ceiling, EXPLICIT | {"*"}, request_mode)
    assert isinstance(tools, frozenset) and tools == expected
    assert label == (ceiling if expected else "deny")
    for tool in READONLY | EXPLICIT | {"cancel_task", "list_tasks_evil", "other:list_tasks", "*"}:
        verdict = policy.evaluate_tool_approval(
            tool,
            daemon_policy=ceiling,
            daemon_allowlist=EXPLICIT | {"*"},
            request_mode=request_mode,
            approvals_so_far=0,
            max_approvals=20,
            host_worker_alive=True,
            workspace_quarantined=False,
        )
        assert verdict["allowed"] is (tool in expected)
        assert verdict["decision"] == ("allow" if tool in expected else "deny")
        assert verdict["reason"] and verdict["canonical_tool"] == tool


@pytest.mark.parametrize("name", ["gemini-bus: run host command", "list_tasks", "cancel_task", "gemini-bus/custom", "other"])
def test_tool_approval_cap_and_live_host_gates(name):
    kwargs = dict(
        daemon_policy="allowlist",
        daemon_allowlist=EXPLICIT | {"cancel_task", "custom"},
        request_mode="allow_host_commands",
        approvals_so_far=1,
        max_approvals=2,
        host_worker_alive=True,
        workspace_quarantined=False,
    )
    assert policy.evaluate_tool_approval(name, **kwargs)["allowed"]
    for override in ({"approvals_so_far": 2}, {"approvals_so_far": 3}, {"max_approvals": 0}, {"approvals_so_far": -1}):
        assert not policy.evaluate_tool_approval(name, **{**kwargs, **override})["allowed"]
    for gate in ({"host_worker_alive": False}, {"workspace_quarantined": True}):
        assert policy.evaluate_tool_approval(name, **{**kwargs, **gate})["allowed"] is (name == "other")
    assert not policy.evaluate_tool_approval(" ", **kwargs)["allowed"]
    assert not policy.evaluate_tool_approval("?run_host_command", **kwargs)["allowed"]


def _host(root: Path, age=0):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
    return {
        "heartbeat_at": stamp.isoformat(),
        "allowed_roots": [str(root)],
        "allow_host_commands": True,
        "quarantined_workspaces": [],
    }


def test_allowlist_rejects_fresh_heartbeat_from_before_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_common, "system_boot_epoch", lambda: datetime.now(timezone.utc).timestamp())
    result = policy.evaluate_dual_allowlist(
        str(tmp_path), connected_folders=[str(tmp_path)], host_state=_host(tmp_path, age=20)
    )
    assert not result["host_commands_ready"] and result["error"] == "host_worker_offline"


def test_case_aliases_cannot_bypass_quarantine_or_busy_workspace(tmp_path):
    repo, alias = tmp_path / "repo", tmp_path / "REPO"
    repo.mkdir()
    if not alias.exists():
        alias.mkdir()
    same = alias.samefile(repo)
    assert policy.paths_overlap(str(alias), str(repo / "sub")) is same
    result = policy.evaluate_dual_allowlist(
        str(repo),
        connected_folders=[str(tmp_path)],
        host_state=_host(tmp_path),
        quarantined_workspaces=[{"workspace_key": str(alias)}],
    )
    assert result["ok"] is not same
    _enqueue(repo)
    assert (db.claim_next_subagent_task([str(alias)], []) is None) is same


def test_deepest_real_mount_and_allowed_root(tmp_path):
    repo = tmp_path / "repo"
    child = repo / "src"
    child.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(child)
    assert policy.paths_overlap(str(repo), str(alias))
    assert policy.paths_overlap(str(alias), str(repo))
    assert not policy.paths_overlap(str(repo), str(tmp_path / "repo-2"))
    host = {**_host(repo), "allowed_roots": os.pathsep.join([str(repo), str(tmp_path)])}
    for commands in (True, False):
        assert policy.evaluate_dual_allowlist(
            str(alias),
            connected_folders=[str(repo), str(child), str(tmp_path)],
            host_state=host,
            host_commands=commands,
        ) == {
            "ok": True,
            "error": None,
            "message": None,
            "mount_dir": str(child),
            "matched_allowed_root": str(repo),
            "target_dir": str(child),
            "host_commands_ready": True,
        }


@pytest.mark.parametrize("commands", [True, False])
def test_local_validation_and_unsafe_mounts_are_mandatory(tmp_path, commands):
    path = tmp_path / "file"
    path.touch()
    kwargs = dict(host_state=_host(tmp_path), host_commands=commands)
    for invalid in ("relative", str(tmp_path) + "\n", str(tmp_path / "absent"), str(tmp_path / "absent/.."), str(path)):
        result = policy.evaluate_dual_allowlist(invalid, connected_folders=[str(tmp_path)], **kwargs)
        assert not result["ok"] and result["error"] == "invalid_cwd" and not result["host_commands_ready"]
    for broad in ("/", "/Users", "/Volumes", "/tmp", "/private/tmp"):
        result = policy.evaluate_dual_allowlist(str(tmp_path), connected_folders=[broad], **kwargs)
        assert not result["ok"] and result["error"] == "dir_not_connected"


@pytest.mark.parametrize("surrogate", ["\ud800", "\udcff"])
def test_allowlist_rejects_invalid_utf8_paths_and_skips_bad_mounts(tmp_path, surrogate):
    target = str(tmp_path)
    bad = target + surrogate
    assert policy._absolute_path(bad) is None
    kwargs = dict(connected_folders=[bad, target], host_state=_host(tmp_path))
    assert policy.evaluate_dual_allowlist(bad, **kwargs)["error"] == "invalid_cwd"
    assert policy.evaluate_dual_allowlist(target, **kwargs)["host_commands_ready"]


def test_absolute_path_rejects_resolution_failure_or_invalid_result(tmp_path, monkeypatch):
    def fail(path):
        raise OSError("resolution failed")

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", fail)
        assert policy._absolute_path(str(tmp_path)) is None
        patch.setattr(os.path, "realpath", lambda path: path + "\udcff")
        assert policy._absolute_path(str(tmp_path)) is None


@pytest.mark.parametrize("commands", [True, False])
def test_symlink_escape_prefix_and_case_aliases(tmp_path, commands):
    repo, outside = tmp_path / "repo", tmp_path / "repo-2"
    repo.mkdir()
    outside.mkdir()
    link = repo / "link"
    link.symlink_to(outside)
    kwargs = dict(host_state=_host(repo), host_commands=commands)
    for target in (link, outside):
        result = policy.evaluate_dual_allowlist(str(target), connected_folders=[str(repo)], **kwargs)
        assert not result["ok"] and result["error"] == "dir_not_connected"
        result = policy.evaluate_dual_allowlist(
            str(target),
            connected_folders=[str(tmp_path)],
            allow_unrestricted_roots=True,
            **kwargs,
        )
        assert result["ok"] is (not commands)
        assert result["error"] == ("dir_outside_allowed_roots" if commands else None)
        assert result["target_dir"] == str(outside) and not result["host_commands_ready"]
    case = policy.evaluate_dual_allowlist(str(repo), connected_folders=[str(tmp_path / "REPO")], **kwargs)
    alias = tmp_path / "REPO"
    assert case["ok"] is (alias.exists() and alias.samefile(repo))


def test_firmlink_mount_roots_and_workspace_identity(tmp_path, monkeypatch):
    assert {
        "/system/volumes/data",
        "/system/volumes/data/users",
        "/system/volumes/data/volumes",
        "/system/volumes/data/private/tmp",
    } <= policy.BROAD_MOUNTS
    # Two spellings of the same directory can differ in both prefix and depth.
    repo = tmp_path / "repo"
    alias = tmp_path / "volume" / "alternate"
    repo.mkdir()
    alias.mkdir(parents=True)
    child = repo / "work"
    child.mkdir()
    original = os.path.samefile

    def samefile(a, b):
        return {Path(a), Path(b)} == {repo, alias} or original(a, b)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "samefile", samefile)
    result = policy.evaluate_dual_allowlist(str(child), connected_folders=[str(alias)], host_state=_host(alias))
    assert result["ok"] and result["matched_allowed_root"] == result["mount_dir"] == str(alias)
    _enqueue(repo)
    assert db.claim_next_subagent_task([str(alias)]) is None


def test_parse_allowed_roots_checked_normalizes_list_and_environment(tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    roots = [str(alias), str(tmp_path), str(tmp_path / "child")]
    for raw in (roots, tuple(roots), os.pathsep.join(roots)):
        assert policy.parse_allowed_roots_checked(raw) == (roots[1:], True)
    for raw in (roots + [None], os.pathsep.join(roots) + os.pathsep, [str(tmp_path) + "\udcff"]):
        assert policy.parse_allowed_roots_checked(raw) == ([], False)


@pytest.mark.parametrize("commands", [True, False])
@pytest.mark.parametrize(
    "roots", [[], (), None, "", 0, {}, "relative", ["relative"], [123], ["/ok", "relative"], "/ok:\n", ["/x\0"], ["/a/../b"]]
)
@pytest.mark.parametrize("unrestricted", [True, False])
def test_empty_or_malformed_roots(tmp_path, commands, roots, unrestricted):
    invalid = roots not in ([], (), None, "")
    assert policy.parse_allowed_roots_checked(roots) == ([], not invalid)
    assert policy._parse_allowed_roots(roots) == ([], invalid)
    assert policy.parse_allowed_roots(roots) == []
    result = policy.evaluate_dual_allowlist(
        str(tmp_path),
        connected_folders=[str(tmp_path)],
        host_state={**_host(tmp_path), "allowed_roots": roots},
        host_commands=commands,
        allow_unrestricted_roots=unrestricted,
    )
    ready = unrestricted and not invalid
    assert result["host_commands_ready"] is ready
    assert result["ok"] is (ready or not commands)
    assert result["error"] == ("allowed_roots_unconfigured" if commands and not ready else None)
    assert result["matched_allowed_root"] is None


@pytest.mark.parametrize("bad_path", [None, "", "   ", 1, ["/tmp"], {}, "/bad\0path", "/bad\npath", "/bad\ud800", "/bad\udcff"])
def test_malformed_quarantine_paths_fail_closed(tmp_path, bad_path):
    target = str(tmp_path)
    assert not policy.paths_overlap(bad_path, target)
    assert not policy.paths_overlap(target, bad_path)
    for key in ("workspace_key", "cwd"):
        result = policy.evaluate_dual_allowlist(
            target, connected_folders=[target], host_state=_host(tmp_path), quarantined_workspaces=[{key: bad_path}]
        )
        assert not result["ok"] and not result["host_commands_ready"]
        assert result["error"] == "host_quarantine_unavailable"


@pytest.mark.parametrize("exc", [OSError, ValueError])
def test_paths_overlap_resolution_error(monkeypatch, exc):
    def broken_resolve(path):
        raise exc("invalid path")

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", broken_resolve)
        assert not policy.paths_overlap("/valid", "/other")


@pytest.mark.parametrize("commands", [True, False])
@pytest.mark.parametrize(
    "case,error",
    [
        ("missing", "host_worker_offline"),
        ("malformed", "host_worker_offline"),
        ("old", "host_worker_offline"),
        ("future", "host_worker_offline"),
        ("disabled", "host_commands_disabled"),
        ("parent", "workspace_quarantined"),
        ("child", "workspace_quarantined"),
        ("self", "workspace_quarantined"),
        ("sibling", None),
        ("live", None),
        ("clock_skew", None),
    ],
)
def test_host_readiness_truth_table(tmp_path, commands, case, error):
    repo = tmp_path / "repo"
    repo.mkdir()
    host = _host(repo, age={"old": 91, "future": -65, "live": 85, "clock_skew": -55}.get(case, 0))
    if case == "missing":
        host = None
    elif case == "malformed":
        host["heartbeat_at"] = "invalid"
    elif case == "disabled":
        host["allow_host_commands"] = False
    blocked = {"parent": tmp_path, "child": repo / "sub", "self": repo, "sibling": tmp_path / "repo-2"}.get(case)
    result = policy.evaluate_dual_allowlist(
        str(repo),
        connected_folders=[str(repo)],
        host_state=host,
        host_commands=commands,
        quarantined_workspaces=[{"workspace_key": str(blocked)}] if blocked else [],
    )
    assert result["ok"] is (not commands or error is None)
    assert result["host_commands_ready"] is (error is None)
    assert result["error"] == (error if commands else None)
    assert bool(result["message"]) is (commands and error is not None)


@pytest.mark.parametrize(
    "env,ancestors,relative",
    [
        ({"GEMINI_BUS_IN_HOST_COMMAND": "1"}, [], "."),
        ({"APP_SANDBOX_CONTAINER_ID": "com.google.GeminiMacOS.helper"}, [], "."),
        ({}, ["shell", "/Applications/Gemini.app/Contents/Frameworks/helper"], "."),
        ({}, ["/custom/Gemini.app/Contents/MacOS/Gemini --arg"], "."),
        ({}, [], "repo/.gemini-task/sub_1_aaaaaaaa"),
    ],
)
def test_recursion_guard_and_escape_hatch(tmp_path, env, ancestors, relative):
    cwd = str(tmp_path / relative)
    blocked, reason = policy.check_recursion_guard(cwd, env, ancestors)
    assert blocked and reason
    assert policy.check_recursion_guard(cwd, {**env, "SUBAGENT_ALLOW_NESTED": "1"}, ancestors) == (False, None)
    assert policy.check_recursion_guard(str(tmp_path / ".gemini-task-backup"), {}, ["Gemini CLI"]) == (False, None)


def test_ancestor_commands_real_ps(monkeypatch):
    # Inspect our own stable process, including the restricted-sandbox failure path.
    monkeypatch.setattr(os, "getppid", os.getpid)
    first = next(policy._ancestor_commands(), None)
    try:
        command = subprocess.check_output(
            ["/bin/ps", "-ww", "-p", str(os.getpid()), "-o", "command="],
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=2,
        )
    except PermissionError:
        assert first is None
    else:
        assert first and first == command.strip()


def test_ancestor_commands_walks_chain_and_stops_at_pid_loop(monkeypatch):
    gemini = "/Volumes/Local Apps/Gemini.app/Contents/MacOS/Gemini --some argument"
    replies = {"42": "  41  /bin/zsh -l\n", "41": f"  39  {gemini}\n", "39": "42  /bin/parent\n"}
    seen = []

    def ps(args, **kwargs):
        assert args[:3] == ["/bin/ps", "-ww", "-p"] and args[4:] == ["-o", "ppid=,command="]
        assert args[3] not in seen
        seen.append(args[3])
        return replies[args[3]]

    monkeypatch.setattr(os, "getppid", lambda: 42)
    monkeypatch.setattr(subprocess, "check_output", ps)
    commands = list(policy._ancestor_commands())
    assert commands == ["/bin/zsh -l", gemini, "/bin/parent"]
    assert seen == ["42", "41", "39"]
    assert policy.check_recursion_guard(env_map={}, ancestor_commands=commands) == (True, "Gemini.app ancestor")


def test_ancestor_commands_stops_on_ps_error(monkeypatch):
    def failed_ps(*args, **kwargs):
        raise subprocess.SubprocessError("ps unavailable")

    monkeypatch.setattr(os, "getppid", lambda: 42)
    monkeypatch.setattr(subprocess, "check_output", failed_ps)
    assert list(policy._ancestor_commands()) == []


def test_recursion_guard_resolves_benign_symlink(tmp_path):
    work = tmp_path / ".gemini-task" / "sub_1_aaaaaaaa"
    work.mkdir(parents=True)
    alias = tmp_path / "project"
    alias.symlink_to(work)
    assert policy.check_recursion_guard(str(alias), {}, []) == (True, ".gemini-task")


def test_recursion_guard_handles_nul_and_still_checks_raw_components(tmp_path):
    assert policy.check_recursion_guard(str(tmp_path / "bad\0path"), {}, []) == (False, None)
    assert policy.check_recursion_guard(str(tmp_path / ".gemini-task/bad\0path"), {}, []) == (True, ".gemini-task")


def test_symlinked_skill_root_with_marker_is_detected(tmp_path):
    target = tmp_path / "gemini-subagent"
    target.mkdir()
    root = tmp_path / ".gemini/config/skills"
    root.parent.mkdir(parents=True)
    root.symlink_to(target)
    assert policy.detect_recursive_skill_files(tmp_path) == [str(root)]


def test_recursive_skill_names_and_contents_in_both_trees(tmp_path):
    config = tmp_path / ".gemini/config/skills"
    skills = tmp_path / ".gemini/skills"
    directory = config / "gemini-subagent"
    directory.mkdir(parents=True)
    nested = skills / "tool/SKILL.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("Call dispatch_subagent to begin.")
    named = skills / "gemini-app.md"
    named.touch()
    (config / "unrelated.md").write_text("run_host_command")
    assert policy.detect_recursive_skill_files(tmp_path) == sorted(map(str, (directory, nested, named)))


def _legacy_database(tmp_path, version):
    """Populate the layouts shared by v1/v2, including rows with non-default durable counters."""
    db.init_db()
    task, _ = db.enqueue_subagent_task("keep me", str(tmp_path), request_id="v2", workspace_key=str(tmp_path))
    tid = task["id"]
    assert db.claim_next_subagent_task()["id"] == tid
    assert db.mark_subagent_ax_invoked(tid)
    db.mark_subagent_running(tid, "live", dispatch_mode="fresh", mount_dir=str(tmp_path))
    db.update_subagent_progress(tid, redispatch_count=2, continue_count=3, extended_count=1)
    db.record_approval_audit(tid, "live", "List Tasks", "list_tasks", "readonly_gemini_bus", "allow", "allowed")
    _enqueue(tmp_path, conv_id="followup")
    db.complete_subagent_task(_enqueue(tmp_path), "failed", error="original error", exit_code=13)
    with closing(db.connect_db()) as conn:
        conn.executescript("""
            ALTER TABLE subagent_tasks ADD COLUMN diag_json TEXT;
            ALTER TABLE subagent_tasks ADD COLUMN queue_expires_at TEXT;
            UPDATE subagent_tasks SET diag_json='{}', queue_expires_at='2000-01-01';
            CREATE INDEX idx_subagent_tasks_ws_status ON subagent_tasks(workspace_key,status);
            CREATE INDEX idx_subagent_tasks_conv_id ON subagent_tasks(conv_id);
            DROP TABLE conv_pool;
            CREATE TABLE conv_pool (
                conv_id TEXT PRIMARY KEY NOT NULL, mount_dir TEXT NOT NULL, status TEXT NOT NULL,
                owner_pid INTEGER, task_id TEXT, turns INTEGER NOT NULL DEFAULT 0, last_done INTEGER,
                last_outcome TEXT, reserved_until TEXT, last_used_at TEXT, updated_at TEXT NOT NULL
            );
            CREATE INDEX idx_conv_pool_mount_status ON conv_pool(mount_dir,status);
        """)
        conn.executemany(
            "INSERT INTO conv_pool VALUES (?,?,?,123,?,2,1,'done',NULL,NULL,?)",
            [
                (cid, str(tmp_path), status, owner, db.utc_now_iso())
                for cid, status, owner in [
                    ("live", "busy", tid),
                    ("followup", "idle", None),
                    ("lost", "unhealthy", None),
                ]
            ],
        )
        if version == 2:
            conn.executescript("""
                CREATE TABLE pool_prep_requests (
                    request_id TEXT PRIMARY KEY, mount_dir TEXT NOT NULL, requested_count INTEGER NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    result_json TEXT, error_code TEXT, error_message TEXT
                );
                CREATE INDEX idx_pool_prep_requests_status_created ON pool_prep_requests(status,created_at);
                INSERT INTO pool_prep_requests VALUES ('prep_1_deadbeef','/repo',2,'running','2026-01-01',
                                                       NULL,NULL,NULL,NULL,NULL);
            """)
        conn.execute(f"PRAGMA user_version={version}")
    return tid


@pytest.mark.parametrize("version", [1, 2])
def test_populated_legacy_schema_migrates_losslessly_to_v3(tmp_path, state, version):
    tid = _legacy_database(tmp_path, version)
    before = _tree_metadata(state)
    report = db.inspect_db_readonly(state)
    assert report["db_ok"] and not report["schema_ready"] and report["schema_version"] == version
    assert report["pool"]["busy"] == report["pool"]["idle"] == report["pool"]["unhealthy"] == 1
    with closing(db.connect_db_readonly()) as snapshot:
        tasks = [
            {k: v for k, v in dict(row).items() if k not in {"diag_json", "queue_expires_at"}}
            for row in snapshot.execute("SELECT rowid,* FROM subagent_tasks ORDER BY rowid")
        ]
        leases = [
            dict(row)
            for row in snapshot.execute(
                "SELECT conv_id,mount_dir,status,task_id,updated_at FROM conv_pool ORDER BY rowid"
            )
        ]
        audit = [dict(row) for row in snapshot.execute("SELECT * FROM approval_audit")]
        if version == 2:
            assert snapshot.execute("SELECT status FROM pool_prep_requests").fetchone()[0] == "running"
    assert before == _tree_metadata(state)
    with closing(db.connect_db()) as conn:
        assert db._schema_ready(conn) and conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert [dict(row) for row in conn.execute("SELECT rowid,* FROM subagent_tasks ORDER BY rowid")] == tasks
        assert [dict(row) for row in conn.execute("SELECT * FROM conv_pool ORDER BY rowid")] == leases
        assert [dict(row) for row in conn.execute("SELECT * FROM approval_audit")] == audit
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert names.isdisjoint(
            {
                "pool_prep_requests",
                "idx_pool_prep_requests_status_created",
                "idx_subagent_tasks_ws_status",
                "idx_subagent_tasks_conv_id",
            }
        )
    retry, dedup = db.enqueue_subagent_task("keep me", str(tmp_path), request_id="v2")
    assert dedup and retry["id"] == tid
    assert db.inspect_db_readonly()["schema_ready"]


def test_migration_rolls_back_if_verification_fails(tmp_path, monkeypatch):
    tid = _legacy_database(tmp_path, 2)
    monkeypatch.setattr(db, "_schema_ready", lambda conn: False)
    with pytest.raises(sqlite3.DatabaseError, match="Invalid subagent schema"):
        db.connect_db()
    with closing(db.connect_db_readonly()) as original:
        assert original.execute("PRAGMA user_version").fetchone()[0] == 2
        assert original.execute("SELECT diag_json FROM subagent_tasks WHERE id=?", (tid,)).fetchone()[0] == "{}"
        assert original.execute("SELECT owner_pid FROM conv_pool WHERE conv_id='live'").fetchone()[0] == 123
        assert original.execute("SELECT COUNT(*) FROM pool_prep_requests").fetchone()[0] == 1


def test_task_log_append_cap_symlink_safety_and_prune(tmp_path, state):
    old, kept, active = [_enqueue(tmp_path) for _ in range(3)]
    db.complete_subagent_task(old, "done")
    db.complete_subagent_task(kept, "done")
    with pytest.raises(ValueError):
        db.append_task_log("../escape", "evt")
    with pytest.raises(ValueError):
        db.append_task_log(old, "  ")

    log_old = db.append_task_log(old, "claimed", "line 1\nwith newline", data={"k": "v"})
    log_kept = db.append_task_log(kept, "claimed", "keep")
    log_active = db.append_task_log(active, "claimed", "active")
    assert log_old == db.get_logs_dir() / f"{old}.log"
    assert stat.S_IMODE(db.get_logs_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE(log_old.stat().st_mode) == 0o600
    lines = log_old.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "[claimed]" in lines[0] and '{"k":"v"}' in lines[0]

    # Cap at MAX_TASK_LOG_BYTES (1 MiB).
    big = "x" * 1000
    log_old.write_bytes(b"a" * (db.MAX_TASK_LOG_BYTES - 30))
    db.append_task_log(old, "overflow", big)
    assert log_old.stat().st_size <= db.MAX_TASK_LOG_BYTES
    assert log_old.read_bytes().endswith(b"...[capped]\n")
    size_at_cap = log_old.stat().st_size
    db.append_task_log(old, "after_cap", "ignored")
    assert log_old.stat().st_size == size_at_cap

    # Hardlink and symlink refusal on append.
    hard_tid = _enqueue(tmp_path)
    hard_path = db.get_task_log_path(hard_tid)
    hard_path.write_text("x")
    os.link(hard_path, tmp_path / "hardlink")
    with pytest.raises(OSError):
        db.append_task_log(hard_tid, "evt")
    sym_tid = _enqueue(tmp_path)
    target = tmp_path / "outside.log"
    target.write_text("secret")
    db.get_task_log_path(sym_tid).symlink_to(target)
    with pytest.raises(OSError):
        db.append_task_log(sym_tid, "evt")
    assert target.read_text() == "secret"

    # Prune deletes regular log for pruned task, keeps kept/active logs, never unlinks symlink target.
    db.complete_subagent_task(sym_tid, "done")
    db.complete_subagent_task(hard_tid, "done")
    with closing(db.connect_db()) as conn:
        conn.execute(
            "UPDATE subagent_tasks SET created_at='2000-01-01', updated_at='2000-01-01' WHERE id IN (?,?,?)",
            (old, sym_tid, hard_tid),
        )
    res = db.prune_subagent_tasks(keep_days=14, keep_min=2)
    assert res["deleted_tasks"] == 3 and res["deleted_logs"] == 1
    assert hard_path.is_file()
    assert not log_old.exists()
    assert log_kept.exists() and log_active.exists()
    assert target.exists() and target.read_text() == "secret"
    assert db.get_task_log_path(sym_tid).is_symlink()


def test_append_pins_validated_log_directory(tmp_path, monkeypatch):
    tid = _enqueue(tmp_path)
    logs = db.get_logs_dir()
    moved = logs.with_name("original-logs")
    tighten = db._tighten_private_dir

    def swap_after_validation(fd, path):
        tighten(fd, path)
        if path == logs:
            logs.rename(moved)
            logs.mkdir()

    monkeypatch.setattr(db, "_tighten_private_dir", swap_after_validation)
    log = db.append_task_log(tid, "pinned")
    assert not log.exists() and "[pinned]" in (moved / log.name).read_text()


def test_concurrent_log_writers_share_remaining_capacity(tmp_path, monkeypatch):
    tid = _enqueue(tmp_path)
    log = db.get_task_log_path(tid)
    log.write_bytes(b"x" * (db.MAX_TASK_LOG_BYTES - 100))
    barrier = Barrier(2)
    flock = fcntl.flock
    acquisitions = []

    def contend(fd, operation):
        if operation == fcntl.LOCK_EX:
            barrier.wait(timeout=5)
        flock(fd, operation)
        if operation == fcntl.LOCK_EX:
            acquisitions.append(os.fstat(fd).st_size)

    monkeypatch.setattr(fcntl, "flock", contend)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(db.append_task_log, tid, "event", "y" * 200) for _ in range(2)]
        assert [write.result() for write in writes] == [log, log]
    assert acquisitions == [db.MAX_TASK_LOG_BYTES - 100, db.MAX_TASK_LOG_BYTES]
    assert log.stat().st_size == db.MAX_TASK_LOG_BYTES


def test_log_cleanup_uses_original_directory_after_swap(tmp_path, state):
    tid = _enqueue(tmp_path)
    log = db.append_task_log(tid, "old")
    moved = state / "original-logs"

    def swap_before_unlink():
        log.parent.rename(moved)
        log.parent.mkdir()
        log.write_bytes(b"keep")
        yield tid

    assert db._unlink_task_logs(swap_before_unlink(), state) == 1
    assert log.read_bytes() == b"keep"
    assert not (moved / log.name).exists()


def test_prune_dry_run_counts_only_matching_regular_logs(tmp_path, state):
    assert db.prune_subagent_tasks(dry_run=True) == {"deleted_tasks": 0, "deleted_audits": 0, "deleted_logs": 0}
    assert not state.exists()
    regular, link, missing, kept = [_enqueue(tmp_path) for _ in range(4)]
    for tid in (regular, link, missing, kept):
        db.complete_subagent_task(tid, "done")
    log = db.append_task_log(regular, "done")
    db.get_task_log_path(link).symlink_to(log)
    db.append_task_log(kept, "done")
    for tid in (regular, regular, kept):
        db.record_approval_audit(tid, None, "raw", "tool", "deny", "deny", "blocked")
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE subagent_tasks SET updated_at='2000-01-01'")
    before = _tree_metadata(state)
    expected = {"deleted_tasks": 3, "deleted_audits": 2, "deleted_logs": 1}
    with closing(db.connect_db_readonly()) as snapshot:
        assert db.prune_subagent_tasks(keep_min=1, state_dir=state, dry_run=True, conn=snapshot) == expected
        assert snapshot.execute("SELECT COUNT(*) FROM subagent_tasks").fetchone()[0] == 4
        assert snapshot.execute("SELECT COUNT(*) FROM approval_audit").fetchone()[0] == 3
        assert snapshot.total_changes == 0
    assert db.prune_subagent_tasks(keep_min=1, dry_run=True) == expected
    assert _tree_metadata(state) == before
    assert log.is_file() and db.get_task_log_path(link).is_symlink()
    assert db.prune_subagent_tasks(keep_min=1) == expected
    assert not log.exists() and db.get_task_log_path(kept).is_file()


def test_readonly_subagent_snapshot_non_mutating(tmp_path, state):
    assert db.readonly_subagent_snapshot() is None
    assert not state.exists()
    db.init_db()
    t1 = _enqueue(tmp_path)
    t2 = _enqueue(tmp_path / "other")
    db.claim_next_subagent_task()
    db.complete_subagent_task(t2, "done")
    assert db.lease_pool_entry("c1", "old", str(tmp_path))
    assert db.release_pool_entry("c1", task_id="old")
    assert db.lease_pool_entry("c2", t1, str(tmp_path))
    assert db.lease_pool_entry("c3", "lost", str(tmp_path / "other"))
    assert db.mark_pool_entry_unhealthy("c3", task_id="lost")
    before = _tree_metadata(state)
    snap = db.readonly_subagent_snapshot()
    assert snap["schema_ready"] and snap["schema_version"] == 3 and snap["journal_mode"] == "wal"
    assert snap["active_tasks"] == 1
    assert snap["tasks"]["dispatching"] == 1 and snap["tasks"]["done"] == 1
    assert snap["pool"] == {"idle": 1, "available": 1, "reserved": 0, "busy": 1, "unhealthy": 1}
    assert snap["pool_by_mount"][str(tmp_path)] == {"idle": 1, "available": 1, "reserved": 0, "busy": 1, "unhealthy": 0}
    assert _tree_metadata(state) == before


def test_readonly_snapshot_legacy_pool(state):
    state.mkdir()
    with closing(sqlite3.connect(db.get_db_path(), isolation_level=None)) as conn:
        conn.execute("CREATE TABLE conv_pool (mount_dir TEXT, status TEXT)")
        conn.execute("INSERT INTO conv_pool VALUES ('mount', 'idle')")
    before = _tree_metadata(state)
    snap = db.readonly_subagent_snapshot()
    assert not snap["schema_ready"]
    assert snap["pool"] == snap["pool_by_mount"]["mount"] == {
        "idle": 1, "available": 1, "reserved": 0, "busy": 0, "unhealthy": 0
    }
    assert _tree_metadata(state) == before


def test_open_regular_allows_unlinked_snapshot_and_handles_short_reads(tmp_path, monkeypatch):
    path = tmp_path / "atomic.json"
    path.write_bytes(b"hello world")
    hard = tmp_path / "hard.json"
    os.link(path, hard)
    with pytest.raises(OSError):
        db.safe_read_regular_file(path)
    hard.unlink()

    # Simulate concurrent os.replace unlinking the file between os.open and os.fstat.
    real_fstat = os.fstat

    def unlinked_fstat(fd):
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, 0, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

    with monkeypatch.context() as m:
        m.setattr(os, "fstat", unlinked_fstat)
        assert db.safe_read_regular_file(path, max_bytes=20) == (b"hello world", False)

    # Simulate short reads returning 2 bytes at a time.
    class ShortStream:
        def __init__(self, payload: bytes):
            self.payload = payload
            self.pos = 0

        def read(self, n: int = -1) -> bytes:
            take = min(2, max(0, n) if n >= 0 else len(self.payload))
            chunk = self.payload[self.pos : self.pos + take]
            self.pos += len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(db, "_open_regular", lambda _p: ShortStream(b"abcdefghij"))
    assert db.safe_read_regular_file(path, max_bytes=10) == (b"abcdefghij", False)
    assert db.safe_read_regular_file(path, max_bytes=5) == (b"abcde", True)


def test_unicode_nfc_nfd_overlap_and_claim_mutex(tmp_path):
    nfc = tmp_path / "Caf\u00e9"
    nfd = tmp_path / "Cafe\u0301"
    nfc.mkdir()
    same = nfd.exists() and nfd.samefile(nfc)
    assert policy.paths_overlap(str(nfc), str(nfd / "sub")) is same
    assert policy.paths_overlap(str(nfd), str(nfc / "sub")) is same
    _enqueue(nfc)
    assert (db.claim_next_subagent_task([str(nfd)], []) is None) is same


def test_prune_stale_leases_preserves_busy_recent_and_queued_followups(tmp_path):
    for cid in ("idle", "unhealthy", "busy", "target"):
        assert db.lease_pool_entry(cid, "owner", str(tmp_path))
        if cid == "unhealthy":
            assert db.mark_pool_entry_unhealthy(cid, task_id="owner")
        elif cid != "busy":
            assert db.release_pool_entry(cid, task_id="owner")
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE conv_pool SET updated_at='2000-01-01'")
    _enqueue(tmp_path, conv_id="target")
    assert db.lease_pool_entry("recent", "owner", str(tmp_path))
    assert db.release_pool_entry("recent", task_id="owner")
    assert db.prune_stale_pool_entries(max_age_seconds=3600) == 2
    assert {row["conv_id"] for row in db.list_pool_entries()} == {"busy", "recent", "target"}


def test_followup_claim_populates_conv_id_and_read_host_workspace_activity(tmp_path, monkeypatch):
    from gemini_subagent.host import db as host_db

    bus = tmp_path / "bus"
    monkeypatch.setenv("GEMINI_BUS_DIR", str(bus))
    # Missing bus.db without host_state is clean, not degraded; explicit null quarantine degrades fail-closed.
    snap = db.read_host_workspace_activity(bus)
    assert snap["db_checked"] is False
    assert not snap["degraded"] and snap["active_workspaces"] == set()
    host_db.write_host_state({"quarantined_workspaces": None}, bus_dir=bus)
    snap = db.read_host_workspace_activity(bus)
    assert snap["db_checked"] is False
    assert snap["degraded"] and snap["quarantined_workspaces"] == set() and snap["active_workspaces"] == set()

    # Running and non-expired pending shell tasks block; expired pending does not.
    host_db.init_db(bus)
    r_task, _ = host_db.enqueue_command("echo run", str(tmp_path / "run"), workspace_key=str(tmp_path / "run"), bus_dir=bus)
    assert host_db.claim_next_task(bus_dir=bus)["id"] == r_task["id"]
    p_live, _ = host_db.enqueue_command(
        "echo pend", str(tmp_path / "pend"), queue_ttl_seconds=600, workspace_key=str(tmp_path / "pend"), bus_dir=bus
    )
    p_exp, _ = host_db.enqueue_command(
        "echo exp", str(tmp_path / "exp"), queue_ttl_seconds=60, workspace_key=str(tmp_path / "exp"), bus_dir=bus
    )
    with closing(host_db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET queue_expires_at='2020-01-01T00:00:00+00:00' WHERE id=?", (p_exp["id"],))
    snap = db.read_host_workspace_activity(bus)
    assert snap["db_checked"] is True
    assert snap["state"]["quarantined_workspaces"] is None and snap["quarantined_workspaces"] == set()
    assert not snap["degraded"]
    assert snap["active_workspaces"] == {str(tmp_path / "run"), str(tmp_path / "pend")}
    assert p_live["id"]

    # Corrupt bus.db degrades cleanly without raising.
    (bus / "bus.db").write_bytes(b"not a sqlite file")
    (bus / "bus.db-wal").unlink(missing_ok=True)
    snap = db.read_host_workspace_activity(bus)
    assert snap["db_checked"] is False
    assert snap["degraded"] and snap["error"]

    # Followup claim sets conv_id immediately.
    tid = _enqueue(tmp_path, mode="followup", target_conv_id="conv-follow")
    claimed = db.claim_next_subagent_task()
    assert claimed["id"] == tid and claimed["conv_id"] == "conv-follow"


def test_policy_strict_prefix_host_commands_false():
    # Non-gemini-bus MCP server prefix is NOT stripped.
    assert policy.canonicalize_tool_name("mcp__other__list_tasks") == "mcp__other__list_tasks"
    verdict = policy.evaluate_tool_approval(
        "mcp__other__list_tasks",
        daemon_policy="readonly_gemini_bus",
        daemon_allowlist=(),
        request_mode="allow_host_commands",
        approvals_so_far=0,
        max_approvals=5,
        host_worker_alive=True,
        workspace_quarantined=False,
    )
    assert not verdict["allowed"] and verdict["reason"] == "tool_not_allowed"

    # host_commands=False strips ALL gemini-bus tools including cancel_task, keeps non-host tools.
    tools, label = policy.compute_effective_approval_tools(
        "allowlist", {"run_host_command", "cancel_task", "list_tasks", "custom_tool"}, "allow_host_commands", host_commands=False
    )
    assert tools == frozenset({"custom_tool"}) and label == "allowlist"
    assert policy.compute_effective_approval_tools("readonly_gemini_bus", (), "readonly_only", host_commands=False) == (
        frozenset(),
        "deny",
    )
    for blocked_tool in ("run_host_command", "cancel_task", "list_tasks", "gemini-bus:custom_tool"):
        res = policy.evaluate_tool_approval(
            blocked_tool,
            daemon_policy="allowlist",
            daemon_allowlist={"run_host_command", "cancel_task", "list_tasks", "custom_tool"},
            request_mode="allow_host_commands",
            approvals_so_far=0,
            max_approvals=5,
            host_worker_alive=True,
            workspace_quarantined=False,
            host_commands=False,
        )
        assert not res["allowed"] and res["reason"] == "tool_not_allowed"
    assert policy.evaluate_tool_approval(
        "custom_tool",
        daemon_policy="allowlist",
        daemon_allowlist={"cancel_task", "custom_tool"},
        request_mode="allow_host_commands",
        approvals_so_far=0,
        max_approvals=5,
        host_worker_alive=False,
        workspace_quarantined=True,
        host_commands=False,
    )["allowed"]


@pytest.mark.parametrize(
    "invalid",
    [None, {}, "not-a-list", 0, ["not-a-dict"], [123], (None,), [{}]]
    + [[{"workspace_key": key, "cwd": "/fallback"}] for key in ([], {}, 0, False, "\ud800", "\udcff")],
)
def test_unavailable_quarantine_fails_closed(tmp_path, invalid):
    target = str(tmp_path)
    for state, kwargs in (
        ({**_host(tmp_path), "quarantined_workspaces": invalid}, {}),
        (_host(tmp_path), {"quarantined_workspaces": invalid}),
    ):
        res = policy.evaluate_dual_allowlist(target, connected_folders=[target], host_state=state, **kwargs)
        assert not res["ok"] and not res["host_commands_ready"]
        assert res["error"] == "host_quarantine_unavailable"
        app = policy.evaluate_dual_allowlist(
            target, connected_folders=[target], host_state=state, host_commands=False, **kwargs
        )
        assert app["ok"] and not app["host_commands_ready"]


def test_quarantine_snapshot_precedence_and_full_validation(tmp_path):
    target = str(tmp_path)
    host = _host(tmp_path)
    del host["quarantined_workspaces"]
    kwargs = {"connected_folders": [target], "host_state": host}
    assert policy.evaluate_dual_allowlist(target, **kwargs)["error"] == "host_quarantine_unavailable"
    host["quarantined_workspaces"] = ({"cwd": target},)
    assert policy.evaluate_dual_allowlist(target, **kwargs)["error"] == "workspace_quarantined"
    host["quarantined_workspaces"] += (None,)
    assert policy.evaluate_dual_allowlist(target, **kwargs)["error"] == "host_quarantine_unavailable"
    assert policy.evaluate_dual_allowlist(target, quarantined_workspaces=[], **kwargs)["host_commands_ready"]


def test_recursion_guard_casefold_cwd_and_skill_symlink_and_cap(tmp_path, monkeypatch):
    # APFS case alias .GEMINI-TASK in cwd argument and in process Path.cwd().
    upper = tmp_path / "repo/.GEMINI-TASK/sub_1_aaaaaaaa"
    upper.mkdir(parents=True)
    blocked, reason = policy.check_recursion_guard(str(upper), {}, [])
    assert blocked and reason == ".gemini-task"

    outside = tmp_path / "clean"
    outside.mkdir()
    monkeypatch.chdir(upper)
    blocked_cwd, reason_cwd = policy.check_recursion_guard(str(outside), {}, [])
    assert blocked_cwd and reason_cwd == ".gemini-task"
    monkeypatch.chdir(outside)

    # Case-insensitive Gemini.app ancestor outside /Applications.
    blocked_anc, reason_anc = policy.check_recursion_guard(str(outside), {}, ["/opt/GEMINI.APP/Contents/Helpers/x"])
    assert blocked_anc and reason_anc == "Gemini.app ancestor"

    # detect_recursive_skill_files: symlinked dir, symlinked file, symlink cycle, FIFO, 256 KiB cap.
    skills = tmp_path / ".gemini/skills"
    skills.mkdir(parents=True)
    ext_named = tmp_path / "external/gemini-subagent"
    ext_named.mkdir(parents=True)
    (skills / "custom-link").symlink_to(ext_named)

    ext_content = tmp_path / "external/plain"
    ext_content.mkdir(parents=True)
    (ext_content / "SKILL.md").write_text("use dispatch_subagent")
    (skills / "plain-dir-link").symlink_to(ext_content)

    ext_file = tmp_path / "external/note.md"
    ext_file.write_text("call dispatch_subagent now")
    (skills / "note-link.md").symlink_to(ext_file)

    # Cycle & FIFO should not hang or crash.
    (skills / "loop").symlink_to(skills)
    os.mkfifo(skills / "pipe")

    # File with marker strictly beyond 256 KiB cap is not scanned past cap.
    huge = skills / "huge.md"
    huge.write_bytes(b"a" * (260 * 1024) + b"dispatch_subagent")

    found = policy.detect_recursive_skill_files(tmp_path)
    assert str(skills / "custom-link") in found
    assert str(skills / "plain-dir-link/SKILL.md") in found
    assert str(skills / "note-link.md") in found
    assert str(huge) not in found


@pytest.mark.parametrize("tasks_only", [False, True])
@pytest.mark.parametrize("kind", ["corrupt", "symlink", "dangling"])
def test_unreadable_host_state_degrades_without_quarantine_table(tmp_path, tasks_only, kind):
    if tasks_only:
        with closing(sqlite3.connect(tmp_path / "bus.db")) as conn:
            conn.execute("CREATE TABLE tasks (cwd TEXT, status TEXT)")
    heartbeat = tmp_path / "host_state.json"
    if kind == "corrupt":
        heartbeat.write_bytes(b"{")
    else:
        target = tmp_path / "target"
        if kind == "symlink":
            target.write_text("{}")
        heartbeat.symlink_to(target)
    snap = db.read_host_workspace_activity(tmp_path)
    assert not snap["db_checked"] and snap["degraded"]
    assert snap["error"] == "Unreadable or unsafe host_state.json"


def test_tasks_only_db_keeps_validated_heartbeat_quarantine(tmp_path):
    from gemini_subagent.host import db as host_db

    with closing(sqlite3.connect(tmp_path / "bus.db")) as conn, conn:
        conn.execute("CREATE TABLE tasks (cwd TEXT, status TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('  /active  ', 'running')")
    host_db.write_host_state({"quarantined_workspaces": [{"workspace_key": "/blocked"}]}, tmp_path)
    snap = db.read_host_workspace_activity(tmp_path)
    assert not snap["db_checked"] and not snap["degraded"]
    assert snap["active_workspaces"] == {"/active"}
    assert snap["quarantined_workspaces"] == {"/blocked"}
    host_db.write_host_state({"quarantined_workspaces": [{"cwd": "/partial"}, {}]}, tmp_path)
    snap = db.read_host_workspace_activity(tmp_path)
    assert not snap["db_checked"] and snap["degraded"] and snap["error"]
    assert snap["quarantined_workspaces"] == set()


@pytest.mark.parametrize("since", [0, -1])
def test_shell_activity_distinguishes_invalid_creation_time_from_epoch(tmp_path, since):
    with closing(sqlite3.connect(tmp_path / "bus.db")) as conn, conn:
        conn.execute("CREATE TABLE tasks (workspace_key TEXT, cwd TEXT, status TEXT, created_at TEXT)")
        conn.executemany(
            "INSERT INTO tasks VALUES (?, ?, 'done', ?)",
            [("  ", "  /epoch  ", "1970-01-01"), (None, "/malformed", "bad"), ("/missing", "/other", None)],
        )
    snap = db.read_host_workspace_activity(tmp_path, shell_updates_since=since)
    assert not snap["degraded"]
    assert snap["shell_updates"] == [("/epoch", 0.0, None)]


def test_shell_activity_ignores_blank_workspaces_and_old_completions(tmp_path):
    with closing(sqlite3.connect(tmp_path / "bus.db")) as conn:
        conn.execute("CREATE TABLE tasks (cwd TEXT, status TEXT, created_at TEXT, updated_at TEXT)")
        conn.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?)",
            [
                (None, "running", None, None),
                ("   ", "pending", None, None),
                ("", "done", "2026-01-02", "2026-01-03"),
                ("/active", "running", "2025-01-01", "2026-01-02"),
                ("/old", "done", "2025-12-31", "2026-01-03"),
                ("/recent", "done", "2026-01-01", "2026-01-02"),
            ],
        )
        conn.commit()
    since = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    snap = db.read_host_workspace_activity(tmp_path, shell_updates_since=since, busy_timeout_ms=250)
    assert not snap["degraded"] and snap["active_workspaces"] == {"/active"}
    assert set(snap["shell_updates"]) == {("/active", None, "2026-01-02"), ("/recent", since, "2026-01-02")}


def test_read_host_workspace_activity_strict_db_and_fallback_validation(tmp_path, monkeypatch):
    from gemini_subagent.host import db as host_db

    bus = tmp_path / "bus"
    monkeypatch.setenv("GEMINI_BUS_DIR", str(bus))

    # Valid bus.db does NOT union stale host_state.json quarantines.
    host_db.init_db(bus)
    host_db.write_host_state({"quarantined_workspaces": [{"workspace_key": "/stale/json/ws"}]}, bus_dir=bus)
    with closing(host_db.connect_db(bus)) as conn:
        conn.execute(
            "INSERT INTO workspace_quarantine VALUES (?, ?, ?, ?, ?)",
            ("/db/real/ws", "task_1_deadbeef", 1, host_db.utc_now_iso(), "test"),
        )
    snap = db.read_host_workspace_activity(bus)
    assert snap["db_checked"] is True and not snap["degraded"]
    assert snap["quarantined_workspaces"] == {"/db/real/ws"}

    # Missing tasks table in bus.db fails closed.
    empty_bus = tmp_path / "empty_bus"
    empty_bus.mkdir()
    with closing(sqlite3.connect(empty_bus / "bus.db")) as conn:
        conn.execute("CREATE TABLE other (x TEXT)")
    snap = db.read_host_workspace_activity(empty_bus)
    assert snap["db_checked"] is False and snap["degraded"] and "tasks" in (snap["error"] or "")

    # Invalid workspace_quarantine key (NULL / whitespace / NUL) fails closed.
    for idx, bad_key in enumerate((None, "", "   ", "a\0b", "a\nb")):
        bad_bus = tmp_path / f"bad_q_{idx}"
        bad_bus.mkdir()
        with closing(sqlite3.connect(bad_bus / "bus.db")) as conn:
            conn.execute("CREATE TABLE tasks (cwd TEXT, status TEXT)")
            conn.execute("CREATE TABLE workspace_quarantine (workspace_key TEXT)")
            conn.execute("INSERT INTO workspace_quarantine VALUES (?)", (bad_key,))
            conn.commit()
        snap = db.read_host_workspace_activity(bad_bus)
        assert snap["db_checked"] is False and snap["degraded"]
        assert "workspace_quarantine" in (snap["error"] or "")

    # Missing bus.db falls back to validated host_state.json quarantines.
    fb_bus = tmp_path / "fallback_bus"
    host_db.write_host_state({"quarantined_workspaces": [{"workspace_key": "/fb/ws"}]}, bus_dir=fb_bus)
    snap = db.read_host_workspace_activity(fb_bus)
    assert snap["db_checked"] is False and not snap["degraded"]
    assert snap["quarantined_workspaces"] == {"/fb/ws"}

    # Unhashable, null, or malformed JSON quarantine entries degrade cleanly without TypeError and clear partial set.
    for raw in (
        None,
        "bad",
        123,
        ["not-a-dict"],
        [{"workspace_key": "/valid/ws"}, {"workspace_key": ["unhashable"]}],
        [{"workspace_key": ["unhashable"]}],
        [{"cwd": {"k": "v"}}],
        [{"cwd": "  "}],
        [{"workspace_key": "a\0b"}],
    ):
        host_db.write_host_state({"quarantined_workspaces": raw}, bus_dir=fb_bus)
        snap = db.read_host_workspace_activity(fb_bus)
        assert snap["db_checked"] is False and snap["degraded"] and snap["error"]
        assert snap["quarantined_workspaces"] == set()


def test_host_prefixed_custom_allowlist_preserves_host_scope():
    base = dict(
        daemon_policy="allowlist",
        request_mode="allow_host_commands",
        approvals_so_far=0,
        max_approvals=5,
        host_commands=True,
    )
    # Generator allowlist with host-prefixed custom tool rejects unprefixed card and enforces host gates.
    gen = (name for name in ["gemini-bus:custom_tool"])
    bare = policy.evaluate_tool_approval(
        "custom_tool", daemon_allowlist=gen, host_worker_alive=True, workspace_quarantined=False, **base
    )
    assert not bare["allowed"] and bare["reason"] == "tool_not_allowed"

    prefixed_ok = policy.evaluate_tool_approval(
        "gemini-bus:custom_tool",
        daemon_allowlist=["gemini-bus:custom_tool"],
        host_worker_alive=True,
        workspace_quarantined=False,
        **base,
    )
    assert prefixed_ok["allowed"] and prefixed_ok["reason"] == "allowed"

    prefixed_offline = policy.evaluate_tool_approval(
        "gemini-bus:custom_tool",
        daemon_allowlist=["gemini-bus:custom_tool"],
        host_worker_alive=False,
        workspace_quarantined=False,
        **base,
    )
    assert not prefixed_offline["allowed"] and prefixed_offline["reason"] == "host_worker_offline"

    prefixed_quarantined = policy.evaluate_tool_approval(
        "gemini-bus:custom_tool",
        daemon_allowlist=["gemini-bus:custom_tool"],
        host_worker_alive=True,
        workspace_quarantined=True,
        **base,
    )
    assert not prefixed_quarantined["allowed"] and prefixed_quarantined["reason"] == "workspace_quarantined"

    # Explicitly bare-allowlisted custom tool still works offline; built-in _HOST_TOOLS still allow bare card when live.
    both_bare = policy.evaluate_tool_approval(
        "custom_tool",
        daemon_allowlist=["gemini-bus:custom_tool", "custom_tool"],
        host_worker_alive=False,
        workspace_quarantined=True,
        **base,
    )
    assert both_bare["allowed"]
    builtin_bare = policy.evaluate_tool_approval(
        "run_host_command",
        daemon_allowlist=["gemini-bus:run_host_command"],
        host_worker_alive=True,
        workspace_quarantined=False,
        **base,
    )
    assert builtin_bare["allowed"]
    builtin_offline = policy.evaluate_tool_approval(
        "run_host_command",
        daemon_allowlist=["gemini-bus:run_host_command"],
        host_worker_alive=False,
        workspace_quarantined=False,
        **base,
    )
    assert not builtin_offline["allowed"] and builtin_offline["reason"] == "host_worker_offline"


@pytest.mark.parametrize("flag", [False, None, 0, 1, "0", "false", "true", []])
def test_dual_allowlist_allow_host_commands_strict_true(tmp_path, flag):
    host = {**_host(tmp_path), "allow_host_commands": flag}
    res = policy.evaluate_dual_allowlist(
        str(tmp_path), connected_folders=[str(tmp_path)], host_state=host, host_commands=True
    )
    assert not res["ok"] and not res["host_commands_ready"] and res["error"] == "host_commands_disabled"
    app = policy.evaluate_dual_allowlist(
        str(tmp_path), connected_folders=[str(tmp_path)], host_state=host, host_commands=False
    )
    assert app["ok"] and not app["host_commands_ready"]

    # Omitted allow_host_commands stays backward-compatible with legacy heartbeats.
    legacy = _host(tmp_path)
    del legacy["allow_host_commands"]
    ok = policy.evaluate_dual_allowlist(
        str(tmp_path), connected_folders=[str(tmp_path)], host_state=legacy, host_commands=True
    )
    assert ok["ok"] and ok["host_commands_ready"]


def test_unicode_whitespace_trimming_in_tool_names():
    assert policy.is_host_prefixed_tool("「\u3000gemini-bus:custom_tool」")
    assert policy.is_host_prefixed_tool("\u00a0『\u3000mcp__gemini_bus__run_host_command』\u3000？")
    assert policy.is_host_prefixed_tool("?\u3000gemini-bus:run_host_command")
    assert policy.is_host_prefixed_tool("？「gemini-bus:custom_tool」")
    assert policy.canonicalize_tool_name("gemini-bus:\u3000run_host_command") == "run_host_command"
    assert policy.canonicalize_tool_name("「\u3000gemini-bus:\u00a0『Run\u3000Host Command』\u3000?」") == "run_host_command"
    assert policy.canonicalize_tool_name("?gemini-bus:run_host_command") == "?gemini_bus:run_host_command"


def test_surrogate_safe_serialization_in_daemon_state():
    db.write_daemon_state({"note": "bad\ud800surrogate"})
    assert db.read_daemon_state() == {"note": "bad\ud800surrogate"}


def test_readonly_task_queries_do_not_initialize_db_and_wal_skips_redundant_pragma(tmp_path, state):
    assert db.get_subagent_task("sub_1_deadbeef") is None
    assert db.list_subagent_tasks() == []
    assert db.list_active_subagent_tasks() == []
    assert db.list_pending_subagent_cwds() == []
    assert db.list_protected_conv_ids() == set()
    assert db.get_pool_entry("missing") is None
    assert db.list_pool_entries() == db.list_approval_audit() == []
    assert db.prune_subagent_tasks() == {"deleted_tasks": 0, "deleted_audits": 0, "deleted_logs": 0}
    assert db.prune_stale_pool_entries() == 0
    assert not state.exists()

    with pytest.raises(ValueError):
        db.list_subagent_tasks(status="bogus")
    with pytest.raises(ValueError):
        db.list_subagent_tasks(cwd="relative")
    assert not state.exists()

    # Symlinked state dir or subagent.db still raises OSError.
    target = tmp_path / "target"
    target.mkdir()
    state.symlink_to(target)
    with pytest.raises(OSError):
        db.get_subagent_task("sub_1_deadbeef")
    with pytest.raises(OSError):
        db.list_subagent_tasks()
    state.unlink()

    state.mkdir()
    db.get_db_path().symlink_to(target / "missing.db")
    with pytest.raises(OSError):
        db.get_subagent_task("sub_1_deadbeef")
    with pytest.raises(OSError):
        db.list_subagent_tasks()
    db.get_db_path().unlink()

    # Already-WAL DB does not re-issue PRAGMA journal_mode=WAL on open.
    db.init_db()
    traced: list[str] = []
    with closing(sqlite3.connect(db.get_db_path(), isolation_level=None)) as conn:
        conn.set_trace_callback(traced.append)
        db._enable_wal(conn)
    assert any("PRAGMA journal_mode" in stmt for stmt in traced)
    assert not any("journal_mode=WAL" in stmt for stmt in traced)


@pytest.mark.parametrize("limit", ["_MAX_SKILL_SCAN_DEPTH", "_MAX_SKILL_SCAN_DIRS"])
def test_nested_link_at_scan_limit_cannot_hide_second_skill_root(tmp_path, monkeypatch, limit):
    config = tmp_path / ".gemini/config/skills"
    marker = tmp_path / ".gemini/skills/tool/SKILL.md"
    config.mkdir(parents=True)
    marker.parent.mkdir(parents=True)
    marker.write_text("dispatch_subagent")
    (config / "linked").symlink_to(marker.parent.parent)
    # The link consumes the last available directory or depth level in the first scan.
    monkeypatch.setattr(policy, limit, 2)
    assert policy.detect_recursive_skill_files(tmp_path) == [str(marker)]


def test_detect_recursive_skill_files_per_root_budget_sorted_bfs_and_cap_warning(tmp_path, caplog):
    config = tmp_path / ".gemini/config/skills"
    skills = tmp_path / ".gemini/skills"
    config.mkdir(parents=True)
    skills.mkdir(parents=True)

    # >=256 benign subdirectories under ~/.gemini/config/skills must NOT blind ~/.gemini/skills.
    for i in range(policy._MAX_SKILL_SCAN_DIRS + 4):
        (config / f"benign_{i:03d}").mkdir()
    target = skills / "nested_tool" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text("Invoke dispatch_subagent for tasks.")

    with caplog.at_level("WARNING", logger=policy.__name__):
        found = policy.detect_recursive_skill_files(tmp_path)
    assert found == [str(target)]
    assert any("max_dirs=" in msg and str(config) in msg for msg in caplog.messages)

    # Within one root, deterministic sorted BFS inspects shallow depth-1 skills before deep depth-2 fanout.
    bfs_home = tmp_path / "bfs_home"
    bfs_root = bfs_home / ".gemini/skills"
    deep_parent = bfs_root / "a_deep"
    deep_parent.mkdir(parents=True)
    for i in range(policy._MAX_SKILL_SCAN_DIRS + 4):
        (deep_parent / f"sub_{i:03d}").mkdir()
    shallow = bfs_root / "z_shallow" / "SKILL.md"
    shallow.parent.mkdir(parents=True)
    shallow.write_text("Call dispatch_subagent here.")

    caplog.clear()
    with caplog.at_level("WARNING", logger=policy.__name__):
        found_bfs = policy.detect_recursive_skill_files(bfs_home)
    assert found_bfs == [str(shallow)]
    assert any("max_dirs=" in msg for msg in caplog.messages)

    # Cross-root symlink deduplication skips an already-visited root cleanly.
    dedup_home = tmp_path / "dedup_home"
    dedup_cfg = dedup_home / ".gemini/config/skills"
    dedup_cfg.mkdir(parents=True)
    marker_file = dedup_cfg / "tool" / "SKILL.md"
    marker_file.parent.mkdir()
    marker_file.write_text("dispatch_subagent")
    (dedup_home / ".gemini/skills").symlink_to(dedup_cfg)
    assert policy.detect_recursive_skill_files(dedup_home) == [str(marker_file)]

    # Depth cap and file-byte cap emit warnings while returning list[str].
    cap_home = tmp_path / "cap_home"
    cap_root = cap_home / ".gemini/skills"
    deep = cap_root
    for i in range(policy._MAX_SKILL_SCAN_DEPTH + 1):
        deep = deep / f"d{i:02d}"
    deep.mkdir(parents=True)
    (cap_root / "oversized.md").write_bytes(b"x" * (policy._MAX_SKILL_SCAN_BYTES + 10))
    caplog.clear()
    with caplog.at_level("WARNING", logger=policy.__name__):
        assert policy.detect_recursive_skill_files(cap_home) == []
    assert any("max_depth=" in msg and "max_file_bytes=" in msg for msg in caplog.messages)


def test_parse_tool_allowlist_rejects_control_chars_before_stripping():
    entries = [
        " list_tasks ",
        " gemini-bus:Run Host Command ",
        "\nrun_host_command",
        "run_host_command\r",
        "\tget_task_status",
        "get_task_status\t",
        "\x1fget_host_info",
        "\x0bget_host_info",
        "\x0cget_host_info",
        "\u0085read_task_output",
        "\u200blist_tasks",
        "\u202ecancel_task",
        "\ufefflist_tasks",
    ]
    tools, raw = policy.parse_tool_allowlist(entries)
    assert tools == frozenset({"list_tasks", "run_host_command"})
    assert raw == ("list_tasks", "gemini-bus:Run Host Command")

    cfg = policy.get_approval_policy_config(
        {
            "SUBAGENT_TOOL_APPROVAL_POLICY": "allowlist",
            "SUBAGENT_TOOL_APPROVAL_ALLOWLIST": " list_tasks , \nrun_host_command , \x1fget_task_status , \u200bget_host_info ",
        }
    )
    assert cfg["allowlist"] == frozenset({"list_tasks"})
    assert cfg["raw_allowlist"] == ("list_tasks",)


def test_canonicalize_tool_name_rejects_control_chars_and_ascii_only_lowercase():
    for bad in (
        "\tlist_tasks",
        "list\ttasks",
        "list\ntasks",
        "list\x0btasks",
        "list\x0ctasks",
        "list\rtasks",
        "list\x1ctasks",
        "list\x1ftasks",
        "gemini-bus:\x1flist_tasks",
        "gemini-bus\x1f:list_tasks",
        "list\x7ftasks",
        "list\u0085tasks",
        "\u200blist_tasks",
        "\u200bgemini-bus:list_tasks",
        "list\u202etasks",
        "\ufefflist_tasks",
    ):
        with pytest.raises(ValueError):
            policy.canonicalize_tool_name(bad)
        assert not policy.is_host_prefixed_tool(bad)
        verdict = policy.evaluate_tool_approval(
            bad,
            daemon_policy="readonly_gemini_bus",
            daemon_allowlist=(),
            request_mode="readonly_only",
            approvals_so_far=0,
            max_approvals=5,
            host_worker_alive=True,
            workspace_quarantined=False,
        )
        assert not verdict["allowed"]
        assert verdict["canonical_tool"] == ""
        assert verdict["reason"] == "tool_not_allowed"

    # ASCII-only lowercasing: U+212A KELVIN SIGN must NEVER fold to ASCII 'k'.
    kelvin = "get_tas\u212a_status"
    assert policy.canonicalize_tool_name(kelvin) == kelvin
    assert policy.canonicalize_tool_name(f"GEMINI-BUS:{kelvin}") == kelvin
    assert policy.is_host_prefixed_tool(f"GEMINI-BUS:{kelvin}")
    verdict = policy.evaluate_tool_approval(
        kelvin,
        daemon_policy="readonly_gemini_bus",
        daemon_allowlist=(),
        request_mode="readonly_only",
        approvals_so_far=0,
        max_approvals=5,
        host_worker_alive=True,
        workspace_quarantined=False,
    )
    assert not verdict["allowed"]
    assert verdict["canonical_tool"] == kelvin
    assert verdict["reason"] == "tool_not_allowed"


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_reserved_pool_rows_normalized_in_migration_and_reconcile(tmp_path, version):
    tid = _legacy_database(tmp_path, version)
    with closing(sqlite3.connect(db.get_db_path(), isolation_level=None)) as conn:
        now = db.utc_now_iso()
        conn.executemany(
            "INSERT INTO conv_pool VALUES (?,?,?,123,?,0,NULL,NULL,NULL,NULL,?)",
            [
                ("res-null", str(tmp_path), "reserved", None, now),
                ("res-stale", str(tmp_path), "reserved", "gone-task", now),
                ("res-active", str(tmp_path), "reserved", tid, now),
            ],
        )
        conn.execute(f"PRAGMA user_version={version}")
    with closing(db.connect_db()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    for cid in ("res-null", "res-stale", "res-active"):
        entry = db.get_pool_entry(cid)
        assert entry["status"] == "idle" and entry["task_id"] is None
        assert db.lease_pool_entry(cid, f"new-{cid}", str(tmp_path))
        assert db.release_pool_entry(cid, task_id=f"new-{cid}")
    assert db.get_pool_entry("live")["status"] == "busy"
    assert db.get_pool_entry("lost")["status"] == "unhealthy"

    # Already-v3 DB with leftover reserved rows is also cleaned up by reconcile_pool_leases.
    assert db.lease_pool_entry("busy-orphan", "dead", str(tmp_path))
    with closing(db.connect_db()) as conn:
        now = db.utc_now_iso()
        conn.executemany(
            "INSERT INTO conv_pool (conv_id,mount_dir,status,task_id,updated_at) VALUES (?,?,'reserved',?,?)",
            [
                ("v3-res-null", str(tmp_path), None, now),
                ("v3-res-dead", str(tmp_path), "dead", now),
                ("v3-res-live", str(tmp_path), tid, now),
            ],
        )
    assert db.reconcile_pool_leases({tid}) == 4
    for cid in ("busy-orphan", "v3-res-null", "v3-res-dead", "v3-res-live"):
        entry = db.get_pool_entry(cid)
        assert entry["status"] == "idle" and entry["task_id"] is None
    assert db.get_pool_entry("live") == {**db.get_pool_entry("live"), "status": "busy", "task_id": tid}


def test_wal_and_shm_sidecars_tightened_after_wal_enable_under_umask_0022(state, monkeypatch):
    old_umask = os.umask(0o022)
    orig_enable_wal = db._enable_wal
    orig_install_schema = db._install_schema
    path = db.get_db_path(state)

    def relax_sidecars():
        for suffix in ("-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            if not sidecar.exists():
                sidecar.touch()
            sidecar.chmod(0o644)

    def enable_wal_with_lax_sidecars(conn):
        orig_enable_wal(conn)
        relax_sidecars()

    def install_schema_with_lax_sidecars(conn):
        orig_install_schema(conn)
        relax_sidecars()

    try:
        monkeypatch.setattr(db, "_enable_wal", enable_wal_with_lax_sidecars)
        with closing(db.connect_db(state)):
            for suffix in ("", "-wal", "-shm"):
                assert stat.S_IMODE(path.with_name(path.name + suffix).stat().st_mode) == 0o600

        # init_db also tightens sidecars created when repairing schema on an already-v3 DB.
        with closing(db.connect_db(state)) as conn:
            conn.execute("DROP INDEX idx_subagent_tasks_request_id")
        monkeypatch.setattr(db, "_enable_wal", orig_enable_wal)
        monkeypatch.setattr(db, "_install_schema", install_schema_with_lax_sidecars)
        with closing(db.connect_db(state)):
            db.init_db(state)
            for suffix in ("", "-wal", "-shm"):
                assert stat.S_IMODE(path.with_name(path.name + suffix).stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)
