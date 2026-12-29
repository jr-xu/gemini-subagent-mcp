"""Integration checks for the v2 host command queue, worker, and wire protocol."""

import asyncio
import base64
import ctypes
import errno
import hashlib
import json
import os
import plistlib
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import dir_snapshot, quarantine, wait_until
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ToolAnnotations

from gemini_subagent.host import db, env, mcp_server, output, worker
from gemini_subagent import mcp_common


LEGACY_COLUMNS = {
    "mode", "use_sandbox", "conversation_id", "model", "effort", "agent", "add_dirs", "json_schema",
    "continue_latest", "disable_slash_commands", "settings", "project", "remote_agent", "skip_permissions",
    "git_diff_stat", "token_usage", "denied_actions",
}


@pytest.fixture(autouse=True)
def bus(tmp_path, monkeypatch):
    directory = tmp_path / "bus #1?"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GEMINI_BUS_DIR", str(directory))
    return directory


def test_paths_and_launch_agent(tmp_path, bus, monkeypatch):
    assert db.get_bus_dir() == bus
    assert db.get_bus_dir(tmp_path) == tmp_path
    monkeypatch.delenv("GEMINI_BUS_DIR")
    assert db.get_bus_dir() == tmp_path / ".local/state/gemini-bus"
    assert not db.get_bus_dir().exists()
    template = Path(worker.__file__).with_name("worker.plist.example").read_bytes()
    plist = plistlib.loads(template)
    assert plist["Label"] == "com.local.gemini-subagent.worker"
    assert plist["ProgramArguments"] == ["__WORKER_BIN__"]
    assert plist["EnvironmentVariables"]["GEMINI_BUS_MAX_WORKERS"] == "4"
    assert plist["ExitTimeOut"] >= int(plist["EnvironmentVariables"]["GEMINI_BUS_TASK_TIMEOUT"]) + 10
    assert plist["Umask"] == 0o077
    assert b".gemini_bus" not in template


def test_v3_schema_permissions_and_lock(bus):
    path = db.init_db()
    assert path == bus / "bus.db"
    for directory in (bus, db.get_logs_dir()):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    with closing(worker.acquire_worker_lock()):
        with pytest.raises(RuntimeError, match="already holds lock"):
            worker.acquire_worker_lock()
        for file in (path, db.write_host_state({}), db.request_env_refresh(), db.get_worker_lock_path()):
            assert stat.S_IMODE(file.stat().st_mode) == 0o600
    with closing(db.connect_db()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        indexes = {r["name"]: r for r in conn.execute("PRAGMA index_list(tasks)")}
        assert indexes["idx_tasks_request_id"]["unique"] == indexes["idx_tasks_request_id"]["partial"] == 1
    assert db.inspect_db_readonly()["schema_ready"]
    with pytest.raises(ValueError):
        db.derive_log_path("../unsafe")


def test_init_cache_rechecks_log_directory_and_db_identity(bus):
    path = db.init_db()
    logs = db.get_logs_dir()
    saved = logs.rename(bus / "saved")
    logs.symlink_to(saved)
    for connect in (db.init_db, db.connect_db):
        with pytest.raises(OSError):
            connect()
    logs.unlink()
    saved.rename(logs)

    old = path.rename(bus / "old.db")
    path.touch()
    assert not path.samefile(old)
    assert db.init_db() == path
    assert db.inspect_db_readonly()["schema_ready"]


def test_init_cache_refuses_replacement_during_open(bus, monkeypatch):
    path = db.get_db_path()
    connect = sqlite3.connect

    def replace_after_open(*args, **kwargs):
        conn = connect(*args, **kwargs)
        path.rename(bus / "opened.db")
        path.touch()
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", replace_after_open)
        with pytest.raises(OSError, match="changed during initialization"):
            db.init_db()
    db.init_db()
    assert db.inspect_db_readonly()["schema_ready"]


def test_connect_db_closes_on_setup_failure(monkeypatch):
    db.init_db()
    conn = sqlite3.connect(":memory:")
    conn.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: conn)
    with pytest.raises(sqlite3.DatabaseError, match="authorized"):
        db.connect_db()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


@pytest.mark.parametrize("kind", ["fifo", "symlink", "hardlink"])
def test_writable_rejects_unsafe_journal_before_sqlite_open(bus, tmp_path, monkeypatch, kind):
    db.init_db()
    journal = bus / "bus.db-journal"
    target = tmp_path / "target"
    target.write_bytes(b"keep")
    if kind == "fifo":
        os.mkfifo(journal)
    elif kind == "symlink":
        journal.symlink_to(target)
    else:
        journal.hardlink_to(target)

    # Never let a regression block the test process in SQLite's journal open.
    monkeypatch.setattr(db, "_open_db", lambda path: pytest.fail("unsafe journal reached SQLite"))
    # init_db clears the identity cache, so the two connects exercise both paths.
    for operation in (db.connect_db, db.init_db, db.connect_db):
        with pytest.raises(OSError):
            operation()
    assert target.read_bytes() == b"keep"


def test_writable_tightens_journal_before_sqlite_open(bus, monkeypatch):
    db.init_db()
    journal = bus / "bus.db-journal"
    journal.touch()
    journal.chmod(0o644)
    open_db = db._open_db

    def checked_open(path):
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        return open_db(path)

    monkeypatch.setattr(db, "_open_db", checked_open)
    with closing(db.connect_db()):
        pass


def test_inspect_db_readonly_custom_connector(tmp_path):
    db.init_db()
    snapshot = db.connect_db_readonly()
    other = tmp_path / "not-created"

    def connect(bus_dir):
        assert bus_dir == other
        return snapshot

    result = db.inspect_db_readonly(other, connect_fn=connect)
    assert result["schema_ready"] and result["db_path"] == other / "bus.db"
    assert not other.exists()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        snapshot.execute("SELECT 1")


def test_request_id_race_and_fingerprint(tmp_path):
    command = "echo 测试"
    cwd = str(tmp_path)

    def submit(_):
        return db.enqueue_command(command, cwd + "/.", timeout_seconds=0, request_id="repeat")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(8)))
    task = results[0][0]
    assert {row["id"] for row, _ in results} == {task["task_id"]}
    assert sum(not duplicate for _, duplicate in results) == 1
    fingerprint = json.dumps([command, cwd, 0], ensure_ascii=False, separators=(",", ":"))
    assert task["request_fingerprint"] == hashlib.sha256(fingerprint.encode()).hexdigest()
    for args in ((command, cwd, 120), (command, cwd + "/other", 0), ("echo other", cwd, 0)):
        with pytest.raises(db.RequestIdConflictError) as exc:
            db.enqueue_command(*args, request_id="repeat")
        assert exc.value.existing_task_id == exc.value.existing_task["id"] == task["id"]

    assert db.enqueue_command(command, cwd, request_id="  ")[0]["request_id"] is None
    for invalid in ("\trepeat", "repeat\n", "re\u00a0peat"):
        with pytest.raises(ValueError, match="request_id"):
            db.enqueue_command(command, cwd, request_id=invalid)


def test_live_v2_reads_preserve_wal_and_v3_upgrade_preserves_queue(bus, tmp_path):
    # Build a legacy file outside the initialization cache, then keep a v2 writer open.
    original = tmp_path / "v2"
    cwd = str(tmp_path)
    first, _ = db.enqueue_command("echo old", cwd, request_id="v2", workspace_key=cwd, bus_dir=original)
    second, _ = db.enqueue_command("echo new", cwd, workspace_key=cwd, bus_dir=original)
    original.rename(bus)
    path = db.get_db_path()
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        for name in LEGACY_COLUMNS:
            writer.execute(f"ALTER TABLE tasks ADD COLUMN {name} TEXT")
        writer.execute("CREATE INDEX idx_task_summary ON tasks(summary)")
        writer.execute("PRAGMA user_version=2")
        writer.execute("UPDATE tasks SET mode = 'shell', use_sandbox = 0")
        writer.execute("UPDATE tasks SET rowid = 42, status = 'done', summary = 'wal' WHERE id = ?", (second["id"],))
        writer.execute(
            "INSERT INTO workspace_quarantine VALUES (?, ?, 12345, ?, 'test')",
            (cwd, second["id"], db.utc_now_iso()),
        )
        before = dir_snapshot(bus)
        assert before["bus.db-wal"][2]
        info = db.inspect_db_readonly()
        assert info["schema_ready"] and info["schema_version"] == 2
        assert db.list_quarantined_workspaces_readonly() == info["quarantined"]
        assert info["quarantined"][0]["workspace_key"] == cwd
        assert db.get_task(second["id"])["summary"] == "wal"
        tasks = db.list_tasks()
        assert len(tasks) == 2 and all(not t.keys() & LEGACY_COLUMNS for t in tasks)
        activity = db.query_workspace_host_activity(cwd)
        assert activity["active"][0]["task_id"] == first["id"] and activity["recent_completed_count"] == 1
        with closing(db.connect_db_readonly()) as snapshot:
            assert snapshot.execute("PRAGMA user_version").fetchone()[0] == 2
            legacy = {r["name"] for r in snapshot.execute("PRAGMA table_info(tasks)")}
            indexes = {r["name"] for r in snapshot.execute("PRAGMA index_list(tasks)")}
        assert LEGACY_COLUMNS <= legacy and before == dir_snapshot(bus)

    db.init_db()
    assert db.inspect_db_readonly() == {**info, "schema_version": 3}
    assert db.list_tasks() == tasks and db.get_task(first["id"])["status"] == "pending"
    assert db.enqueue_command("echo old", cwd, request_id="v2")[1]
    with closing(db.connect_db()) as conn:
        assert {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")} == legacy - LEGACY_COLUMNS
        assert {r["name"] for r in conn.execute("PRAGMA index_list(tasks)")} == indexes
        assert conn.execute("SELECT rowid FROM tasks WHERE id = ?", (second["id"],)).fetchone()[0] == 42
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_v2_missing_required_column_fails_readonly_schema_check(bus, tmp_path):
    path = db.init_db()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE tasks RENAME COLUMN evidence_json TO legacy_evidence")
        conn.execute("PRAGMA user_version=2")
    before = dir_snapshot(bus)
    assert not db.inspect_db_readonly()["schema_ready"]
    assert db.list_quarantined_workspaces_readonly() is None
    assert dir_snapshot(bus) == before


@pytest.mark.parametrize("version", [2, db.CURRENT_SCHEMA_VERSION])
@pytest.mark.parametrize("change", [
    "PRAGMA journal_mode=DELETE",
    "DROP INDEX idx_tasks_request_id",
    "ALTER TABLE tasks RENAME COLUMN evidence_json TO old_evidence",
    "ALTER TABLE tasks RENAME TO old_tasks",
    "ALTER TABLE workspace_quarantine RENAME TO old_quarantine",
])
def test_cancel_and_unlock_refuse_incomplete_schema(tmp_path, version, change):
    task, _ = db.enqueue_command("true", str(tmp_path))
    quarantine(tmp_path)
    with closing(db.connect_db()) as conn:
        conn.execute(f"PRAGMA user_version={version}")
        conn.execute(change).fetchall()
    with pytest.raises(sqlite3.OperationalError):
        db.cancel_task(task["id"])
    with pytest.raises(sqlite3.OperationalError):
        db.unlock_workspace(unlock_all=True)
    with closing(db.connect_db_readonly()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version
        tasks = "old_tasks" if change.endswith("old_tasks") else "tasks"
        locked = "old_quarantine" if change.endswith("old_quarantine") else "workspace_quarantine"
        assert conn.execute(f"SELECT status FROM {tasks}").fetchone()[0] == "pending"
        assert conn.execute(f"SELECT workspace_key FROM {locked}").fetchone()[0] == str(tmp_path)


def test_private_sqlite_files_never_reopened_by_permission_checks(bus, tmp_path, monkeypatch):
    path = db.init_db(tmp_path / "cold")
    path.parent.rename(bus)
    path = db.get_db_path()
    files = {path.name + suffix for suffix in ("", "-wal", "-shm")}
    original_open = os.open

    def checked_open(name, *args, **kwargs):
        assert Path(name).name not in files, f"extra open would drop POSIX locks: {name}"
        return original_open(name, *args, **kwargs)

    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert all(stat.S_IMODE((bus / name).stat().st_mode) == 0o600 for name in files)
        monkeypatch.setattr(os, "open", checked_open)

        def connect():
            with closing(db.connect_db()) as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
            db.init_db()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: connect(), range(4)))
        assert writer.in_transaction


def test_readonly_snapshot_sees_wal_without_mutation(bus, tmp_path):
    db.init_db()
    with closing(db.connect_db()) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        task, _ = db.enqueue_command("echo wal", str(tmp_path))
        before = dir_snapshot(bus)
        assert before["bus.db-wal"][2]
        with closing(db.connect_db_readonly()) as snap:
            assert snap.execute("SELECT id FROM tasks").fetchone()[0] == task["id"]
            with pytest.raises(sqlite3.OperationalError):
                snap.execute("DELETE FROM tasks")
        assert db.query_workspace_host_activity(str(tmp_path))["active"][0]["task_id"] == task["id"]
        assert dir_snapshot(bus) == before
    before = dir_snapshot(bus)
    assert db.query_workspace_host_activity(str(tmp_path))["available"]
    assert dir_snapshot(bus) == before


UNAVAILABLE = {
    "available": False,
    "active": [],
    "recent_completed_count": 0,
    "last_failure": None,
    "latest_shell_at": None,
}


@pytest.mark.parametrize("err", [errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
def test_clone_snapshot_falls_back_and_removes_partial_pair(tmp_path, monkeypatch, err):
    source, dest = tmp_path / "bus.db", tmp_path / "snapshot.db"
    source.write_bytes(b"db")
    (tmp_path / "bus.db-wal").write_bytes(b"wal")
    calls = []

    def clone(parent, name, dest_fd, target, flags):
        calls.append(name)
        if name == b"bus.db":
            Path(os.fsdecode(target)).write_bytes(b"db")
            return 0
        ctypes.set_errno(err)
        return -1

    monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: clone)
    assert db._clone_snapshot(source, dest) is False
    assert calls == [b"bus.db", b"bus.db-wal"]
    assert not dest.exists()


@pytest.mark.parametrize("kind", ["regular", "hardlink", "symlink"])
def test_clone_snapshot_validates_before_tightening_permissions(tmp_path, monkeypatch, kind):
    source, dest = tmp_path / "bus.db", tmp_path / "snapshot.db"
    source.write_bytes(b"db")
    other = tmp_path / "other"
    other.write_bytes(b"db")
    other.chmod(0o644)

    def clone(*args):
        if kind == "hardlink":
            dest.hardlink_to(other)
        elif kind == "symlink":
            dest.symlink_to(other)
        else:
            dest.write_bytes(b"db")
            dest.chmod(0o644)
        return 0

    monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: clone)
    if kind == "regular":
        assert db._clone_snapshot(source, dest)
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    else:
        with pytest.raises(OSError, match="Unsafe SQLite clone"):
            db._clone_snapshot(source, dest)
        assert not os.path.lexists(dest)
    assert stat.S_IMODE(other.stat().st_mode) == 0o644


@pytest.mark.parametrize("foreign", ["parent", "bus.db", "bus.db-wal", "bus.db-shm", "bus.db-journal"])
def test_clone_snapshot_rejects_foreign_owner_before_cloning(tmp_path, monkeypatch, foreign):
    source, dest = tmp_path / "bus.db", tmp_path / "snapshot.db"
    source.touch()
    if foreign != "parent":
        (tmp_path / foreign).touch()
    real_stat, real_fstat = os.stat, os.fstat

    def foreign_owner(info):
        return os.stat_result((*info[:4], os.geteuid() + 1, *info[5:]))

    def lookup(name, *args, **kwargs):
        info = real_stat(name, *args, **kwargs)
        return foreign_owner(info) if name == foreign and "dir_fd" in kwargs else info

    monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: lambda *a: pytest.fail("unsafe clone"))
    if foreign == "parent":
        monkeypatch.setattr(os, "fstat", lambda fd: foreign_owner(real_fstat(fd)))
    else:
        monkeypatch.setattr(os, "stat", lookup)
    with pytest.raises(OSError, match="unsafe bus directory|not owned"):
        db._clone_snapshot(source, dest)
    assert not dest.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS copy-on-write snapshot")
def test_hot_reads_retry_concurrent_commit_without_copying_db(tmp_path, monkeypatch):
    task, _ = db.enqueue_command("before", str(tmp_path))
    path = db.get_db_path()
    with closing(db.connect_db()) as writer:
        writer.execute("UPDATE tasks SET prompt = 'first'")
        if not db._clone_snapshot(path, tmp_path / "bus.db"):
            pytest.skip("volume cannot clone the SQLite DB and WAL")
        original_stat = os.stat
        wal_stats = 0

        def commit_during_clone(name, *args, **kwargs):
            nonlocal wal_stats
            if name == "bus.db-wal" and kwargs.get("dir_fd") is not None:
                wal_stats += 1
                if wal_stats == 2:
                    writer.execute("UPDATE tasks SET prompt = 'second'")
            return original_stat(name, *args, **kwargs)

        monkeypatch.setattr(os, "stat", commit_during_clone)
        monkeypatch.setattr(mcp_common, "copy_sqlite_files", lambda *a, **kw: pytest.fail("full DB copy"))
        assert db.get_task(task["id"])["prompt"] == "second" and wal_stats >= 4
        assert db.list_tasks()[0]["prompt"] == "second"
        assert db.list_quarantined_workspaces_readonly() == []
        assert db.query_workspace_host_activity(str(tmp_path))["active"][0]["command_preview"] == "second"


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS sidecar lookup during close")
def test_hot_read_retries_disappearing_wal_index(tmp_path, monkeypatch):
    task, _ = db.enqueue_command("true", str(tmp_path))
    original_stat = os.stat
    observed = []

    def unlink_during_lookup(name, *args, **kwargs):
        info = original_stat(name, *args, **kwargs)
        if name == "bus.db-shm" and kwargs.get("dir_fd") is not None:
            observed.append(name)
            if len(observed) == 1:
                return os.stat_result((*info[:3], 0, *info[4:]))
        return info

    with closing(db.connect_db()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(os, "stat", unlink_during_lookup)
        assert db.get_task(task["id"])["status"] == "pending"
        assert len(observed) >= 2


def test_readonly_does_not_create_or_migrate(bus, tmp_path):
    with pytest.raises(FileNotFoundError):
        db.connect_db_readonly()
    assert db.query_workspace_host_activity(str(tmp_path)) == UNAVAILABLE
    assert db.get_task("missing") is None and db.list_tasks() == []
    assert db.list_quarantined_workspaces_readonly() == []
    assert not bus.exists()
    bus.mkdir()
    with closing(sqlite3.connect(db.get_db_path())) as conn:
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, kind TEXT, prompt TEXT, cwd TEXT, status TEXT, "
            "exit_code INTEGER, summary TEXT, log_path TEXT, created_at TEXT, updated_at TEXT)"
        )
        conn.executemany(
            "INSERT INTO tasks VALUES (?, 'shell', 'echo old', ?, ?, NULL, NULL, '', '', '')",
            [("old", str(tmp_path), "pending"), ("history", str(tmp_path), "done")],
        )
        conn.commit()
    before = dir_snapshot(bus)
    assert db.query_workspace_host_activity(str(tmp_path)) == UNAVAILABLE
    assert not db.inspect_db_readonly()["schema_ready"]
    assert not db.get_logs_dir().exists()
    assert dir_snapshot(bus) == before
    db.init_db()
    assert db.get_task("old")["status"] == "cancelled"
    assert db.get_task("history")["status"] == "done"
    assert db.inspect_db_readonly()["schema_version"] == 3


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_activity_refuses_unsafe_db_before_connect(bus, tmp_path, monkeypatch, kind):
    bus.mkdir()
    path = db.get_db_path()
    if kind == "symlink":
        path.symlink_to(db.init_db(tmp_path / "other"))
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("unsafe database opened"))
    assert db.query_workspace_host_activity(str(tmp_path)) == UNAVAILABLE
    assert list(bus.iterdir()) == [path]


def test_activity_readonly_uri_and_busy_timeout(tmp_path, monkeypatch):
    db.init_db()
    connect = sqlite3.connect
    statements = []

    def traced(path, **kwargs):
        if path == ":memory:":
            assert kwargs["factory"] is mcp_common.SnapshotConnection
            return connect(path, **kwargs)
        assert path.startswith("file:") and path.endswith("?mode=ro") and kwargs["uri"]
        conn = connect(path, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert db.query_workspace_host_activity(str(tmp_path), busy_timeout_ms=31)["available"]
    assert "PRAGMA query_only = ON" in statements
    assert "PRAGMA busy_timeout = 31" in statements

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    assert db.query_workspace_host_activity(str(tmp_path)) == UNAVAILABLE


def test_activity_busy_snapshot_does_not_wait_with_zero_budget(tmp_path, monkeypatch):
    db.init_db()
    attempts = []

    original_open = os.open

    def checkpoint(name, flags, *args, **kwargs):
        if name == "bus.db" and kwargs.get("dir_fd") is not None:
            attempts.append(name)
            raise FileNotFoundError("DB disappeared during checkpoint")
        return original_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(db, "_clone_snapshot", lambda *_: False)
    monkeypatch.setattr(os, "open", checkpoint)
    assert db.query_workspace_host_activity(str(tmp_path), busy_timeout_ms=0) == UNAVAILABLE
    assert attempts == ["bus.db"]


def test_activity_filters_before_overlap_and_uses_offline_queue_ttl(tmp_path, monkeypatch, fixed_now):
    cwd = str(tmp_path)
    db.init_db()
    recent = "2026-01-02T23:59:00Z"
    old = "2026-01-02T23:50:00Z"
    with closing(db.connect_db()) as conn:
        conn.executemany(
            """INSERT INTO tasks(id, prompt, cwd, status, created_at, updated_at, log_path)
               VALUES (?, 'true', ?, ?, ?, ?, '')""",
            [
                ("recent", cwd, "pending", recent, recent),
                ("stale", cwd + "/expired", "pending", old, old),
                ("old", cwd + "/history", "done", old, old),
                ("done", cwd, "done", recent, recent),
                ("running", cwd, "running", old, old),
            ],
        )
    calls = []
    def overlap(row, target):
        calls.append(row)
        return True

    monkeypatch.setattr(db, "paths_overlap", overlap)
    result = db.query_workspace_host_activity(cwd, since_iso=recent)
    assert [t["task_id"] for t in result["active"]] == ["running", "recent"]
    assert result["recent_completed_count"] == 1 and calls == [cwd]
    db.write_host_state({"queue_ttl": 60, "heartbeat_at": old})
    result = db.query_workspace_host_activity(cwd, since_iso=recent)
    assert [t["task_id"] for t in result["active"]] == ["running"]
    assert calls == [cwd, cwd]


def test_activity_window_overlap_and_limits(tmp_path):
    db.init_db()
    root = str(tmp_path / "repo")
    sub = root + "/src"
    other = root + "-other"
    old = "2026-01-01T00:00:00.000+00:00"
    since = "2026-01-02T00:00:00.000+00:00"

    def at(second):
        return f"2026-01-02T00:00:{second:02d}.000+00:00"

    with closing(db.connect_db()) as conn:
        conn.executemany(
            """INSERT INTO tasks(id, kind, prompt, cwd, workspace_key, status, created_at, started_at, updated_at,
                                 exit_code, log_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
            [
                ("old", "shell", "old", sub, None, "failed", old, old, at(50), 1),
                ("foreign", "shell", "other", sub, other, "failed", since, since, at(59), 1),
                ("legacy", "legacy", "other", sub, None, "running", since, since, at(58), None),
                ("one", "shell", "true", sub, None, "done", since, since, at(1), 0),
                ("two", "shell", "false", sub, root, "failed", at(2), at(2), at(3), 1),
                ("three", "shell", "sleep\t 10", sub, root, "timed_out", since, at(1), at(4), 124),
                ("four", "shell", "stop", sub, None, "cancelled", since, None, at(5), -15),
                ("run", "shell", "echo\n  " + "长" * 110, root + "/tests", root, "running", old, old, at(7), None),
                ("queued", "shell", "pwd", sub, None, "pending", old, None, at(6), None),
            ],
        )
        conn.execute("UPDATE tasks SET queue_expires_at = '2099-01-01' WHERE status = 'pending'")
    started = time.monotonic()
    result = db.query_workspace_host_activity(sub, since_iso=since)
    assert result["available"] and result["correlation"] == "workspace"
    assert result["recent_completed_count"] == 4
    assert result["latest_shell_at"] == at(7)
    assert result["last_failure"] == {
        "task_id": "three",
        "status": "timed_out",
        "exit_code": 124,
        "command_preview": "sleep 10",
        "elapsed_seconds": 3.0,
    }
    running, pending = result["active"]
    assert running["task_id"] == "run" and running["status"] == "running"
    assert running["command_preview"] == "echo " + "长" * 95
    assert running["elapsed_seconds"] >= 0
    assert pending == {
        "task_id": "queued",
        "status": "pending",
        "command_preview": "pwd",
        "cwd": sub,
        "workspace_key": None,
        "elapsed_seconds": None,
    }
    second = db.query_workspace_host_activity(other, workspace_key=root, since_iso=since, max_active=1)
    elapsed = second["active"][0]["elapsed_seconds"]
    assert 0 <= elapsed - running["elapsed_seconds"] <= time.monotonic() - started + 0.11
    assert second == {
        **result,
        "active": [{**running, "elapsed_seconds": elapsed}],
    }
    assert db.query_workspace_host_activity(root, since_iso=at(8), max_active=0) == {
        **result,
        "active": [],
        "recent_completed_count": 0,
        "last_failure": None,
        "latest_shell_at": None,
    }
    assert db.query_workspace_host_activity(sub)["last_failure"]["task_id"] == "old"
    assert db.query_workspace_host_activity(str(tmp_path / "unrelated")) == {
        **UNAVAILABLE,
        "available": True,
        "correlation": "workspace",
    }


def test_git_workspace_mutex_and_quarantine(tmp_path, bus, monkeypatch):
    repo = tmp_path / "work"
    sub = repo / "src"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    first, _ = db.enqueue_command("true", str(repo))
    second, _ = db.enqueue_command("true", str(sub))
    assert db.claim_next_task() is None
    runner = worker.HostCommandWorker(worker.WorkerConfig(bus))
    runner._sync_pending_workspace_keys()
    assert db.get_task(second["id"])["workspace_key"] == str(repo)
    assert db.claim_next_task()["id"] == first["id"]
    assert db.claim_next_task() is None
    db.set_task_pid(first["id"], 12345)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    assert db.recover_stale_tasks()[0]["quarantined"]
    assert db.get_task(first["id"])["status"] == "interrupted"
    assert db.query_workspace_host_activity(str(sub))["last_failure"]["status"] == "interrupted"
    assert db.list_quarantined_workspaces()[0]["workspace_key"] == str(repo)
    assert db.claim_next_task() is None
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: False)
    assert db.refresh_quarantined_workspaces()[0]["task_id"] == first["id"]
    assert db.claim_next_task()["id"] == second["id"]


def test_preboot_groups_skip_permission_denied_probes(tmp_path, monkeypatch):
    boot = 1_800_000_000
    monkeypatch.setattr(mcp_common, "system_boot_epoch", lambda: boot)
    probes = []

    def denied(pgid, sig):
        probes.append(pgid)
        raise PermissionError

    monkeypatch.setattr(os, "killpg", denied)
    old = datetime.fromtimestamp(boot - 6, timezone.utc).isoformat()
    recent = datetime.fromtimestamp(boot - 5, timezone.utc).isoformat()
    for pid, (start, updated) in enumerate([(old, old), (recent, old), (old, recent)], 101):
        cwd = str(tmp_path / str(pid))
        task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
        with closing(db.connect_db()) as conn:
            conn.execute("UPDATE tasks SET status='running', started_at=?, updated_at=?, pid=? WHERE id=?",
                         (start, updated, pid, task["id"]))
    results = {row["pid"]: row for row in db.recover_stale_tasks()}
    assert not results[101]["quarantined"] and not results[101]["pgid_alive"]
    assert results[102]["quarantined"] and results[103]["quarantined"]
    assert sorted(probes) == [102, 103]
    probes.clear()
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE workspace_quarantine SET quarantined_at = CASE pgid WHEN 102 THEN ? ELSE ? END",
                     (old, recent))
    assert [row["pgid"] for row in db.refresh_quarantined_workspaces()] == [102]
    assert probes == [103] and [row["pgid"] for row in db.list_quarantined_workspaces()] == [103]


def test_apfs_workspace_mutex_quarantine_and_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    root = tmp_path / "Café"
    alias = tmp_path / "cafe\u0301"
    root.mkdir()
    first, _ = db.enqueue_command("true", str(root), workspace_key=str(root))
    second, _ = db.enqueue_command("true", str(alias), workspace_key=str(alias))
    assert db.claim_next_task(busy_workspaces=[str(alias)]) is None
    assert db.claim_next_task()["id"] == first["id"]
    assert db.claim_next_task() is None
    db.set_task_pid(first["id"], 12345)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    assert db.recover_stale_tasks()[0]["quarantined"]
    assert db.claim_next_task() is None
    assert db.unlock_workspace(str(alias)) == [str(root)]
    assert db.claim_next_task()["id"] == second["id"]

    # A removed directory no longer has an inode to compare.
    root.rmdir()
    quarantine(root)
    child = str(alias / "src")
    db.enqueue_command("true", child, workspace_key=child)
    assert db.claim_next_task() is None
    assert db.unlock_workspace(str(alias)) == [str(root)]


def test_claim_darwin_mutex_matches_distinct_realpaths_by_inode(tmp_path, monkeypatch):
    root, alias, other = (str(tmp_path / name) for name in ("root", "alias", "other"))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert env.workspace_mutex_key(root) != env.workspace_mutex_key(alias)
    monkeypatch.setattr(os.path, "samefile", lambda a, b: {str(a), str(b)} == {root, alias})
    first, second = [db.enqueue_command("true", path, workspace_key=path)[0] for path in (root, alias)]
    assert db.claim_next_task(busy_workspaces=[root]) is None
    assert db.claim_next_task()["id"] == first["id"]
    unrelated, _ = db.enqueue_command("true", other, workspace_key=other)
    assert db.claim_next_task()["id"] == unrelated["id"]
    assert db.get_task(second["id"])["status"] == "pending"


def test_runtime_quarantine_replaces_persists_blocks_and_unlocks(tmp_path, bus):
    root = tmp_path / "work"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    cwd = str(root / "child")
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    snapshot = db.list_quarantined_workspaces()
    record = db.quarantine_workspace(str(alias), "first", 1234, "still running", bus_dir=bus)
    assert record == {
        "workspace_key": str(root), "task_id": "first", "pgid": 1234,
        "reason": "still running", "quarantined_at": record["quarantined_at"],
    }
    assert db.parse_iso_utc(record["quarantined_at"]) is not None
    assert db.list_quarantined_workspaces_readonly() == [record]
    assert db.claim_next_task(quarantined=snapshot) is None
    replacement = db.quarantine_workspace(str(root), "second", None, "group unknown")
    assert replacement["task_id"] == "second" and replacement["reason"] == "group unknown"
    assert replacement["pgid"] == 0
    assert db.refresh_quarantined_workspaces(return_active=True) == [replacement]
    assert db.list_quarantined_workspaces() == [replacement]
    assert db.claim_next_task() is None
    assert db.unlock_workspace(str(alias)) == [str(root)]
    assert db.list_quarantined_workspaces_readonly() == []
    assert db.claim_next_task()["id"] == task["id"]


@pytest.mark.parametrize("field", ["workspace_key", "task_id", "reason"])
@pytest.mark.parametrize("value", [None, "  ", "bad\x00key", "bad\n", "bad\u202e", "\ud800"])
def test_runtime_quarantine_rejects_invalid_text_before_writing(bus, tmp_path, field, value):
    args = dict(workspace_key=str(tmp_path), task_id="task", pgid=None, reason="unknown")
    args[field] = value
    with pytest.raises(ValueError):
        db.quarantine_workspace(**args)
    assert not bus.exists()


@pytest.mark.parametrize("pgid", [True, 0, -1, db.MAX_VALID_PID + 1])
def test_runtime_quarantine_rejects_invalid_process_groups(tmp_path, pgid):
    with pytest.raises(ValueError, match="pgid"):
        db.quarantine_workspace(str(tmp_path), "task", pgid, "unknown")


def test_non_git_quarantine_blocks_ancestors_and_children(bus, tmp_path, monkeypatch):
    parent = tmp_path / "workspace"
    root = parent / "locked"
    child = root / "src"
    sibling = parent / "locked-other"
    child.mkdir(parents=True)
    sibling.mkdir()
    quarantine(root)
    monkeypatch.setattr(env, "probe_workspace_key", lambda cwd, **kw: env.WorkspaceProbeResult(cwd, "not_git"))
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    instance._sync_quarantine_workspace_probes()
    assert str(root) in instance._quarantine_conservative_workspaces
    for path in (child, parent, sibling):
        db.enqueue_command("true", str(path))
    instance._sync_pending_workspace_keys()
    assert db.claim_next_task()["cwd"] == str(sibling)
    assert db.claim_next_task() is None
    assert db.unlock_workspace(str(parent)) == db.unlock_workspace(str(child)) == []
    assert db.unlock_workspace(str(root)) == [str(root)]
    instance._sync_quarantine_workspace_probes()
    assert not instance._quarantine_conservative_workspaces
    assert db.claim_next_task()["cwd"] == str(child)


def test_quarantine_probe_blocks_nested_git_sibling(bus, tmp_path):
    root = tmp_path / "repo"
    sub = root / "src"
    nested = root / "nested"
    sub.mkdir(parents=True)
    nested.mkdir()
    for repo in (root, nested):
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    quarantine(sub)
    task, _ = db.enqueue_command("true", str(nested))
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    instance._sync_pending_workspace_keys()
    assert db.get_task(task["id"])["workspace_key"] == str(nested)
    instance._sync_quarantine_workspace_probes()
    assert str(root) in instance._quarantine_conservative_workspaces
    assert db.claim_next_task(conservative_busy_workspaces=instance._quarantine_conservative_workspaces) is None
    assert db.unlock_workspace(str(sub)) == [str(sub)]
    quarantine(root)
    assert db.claim_next_task() is None
    assert db.unlock_workspace(unlock_all=True) == [str(root)]
    assert db.claim_next_task()["id"] == task["id"]


@pytest.mark.parametrize("bad", ["bad\x00key", "bad\nkey", "bad\t", "  ", None])
def test_claim_fails_closed_for_invalid_busy_and_quarantined_workspaces(tmp_path, bad):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    assert db.claim_next_task(busy_workspaces=[bad]) is None
    assert db.claim_next_task(conservative_busy_workspaces=[bad]) is None
    assert db.claim_next_task(quarantined=[{"workspace_key": bad}]) is None
    quarantine(tmp_path)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE workspace_quarantine SET workspace_key = ?", (bad,))
    assert db.claim_next_task() is None
    assert db.get_task(task["id"])["status"] == "pending"


def test_claim_falls_back_to_running_cwd_or_stops_when_both_invalid(tmp_path):
    cwd, other = str(tmp_path), str(tmp_path / "other")
    running, blocked = [db.enqueue_command("true", cwd, workspace_key=cwd)[0] for _ in range(2)]
    assert db.claim_next_task()["id"] == running["id"]
    free, _ = db.enqueue_command("true", other, workspace_key=other)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET workspace_key=?, cwd=? WHERE status='running'", ("bad\x00key", "bad\ncwd"))
        assert db.claim_next_task() is None
        conn.execute("UPDATE tasks SET cwd=? WHERE status='running'", (cwd,))
    assert db.claim_next_task()["id"] == free["id"]
    assert db.get_task(blocked["id"])["status"] == "pending"


def test_claim_handles_path_resolution_errors(tmp_path, monkeypatch):
    broken, free = str(tmp_path / "broken"), str(tmp_path / "free")
    for path in (broken, free):
        db.enqueue_command("true", path, workspace_key=path)
    quarantine(broken)
    canonicalize = db.canonicalize_cwd

    def resolve(path):
        if path == broken:
            raise OSError("unavailable workspace")
        return canonicalize(path)

    monkeypatch.setattr(db, "canonicalize_cwd", resolve)
    assert db.claim_next_task() is None
    assert db.unlock_workspace(unlock_all=True) == [broken]
    assert db.claim_next_task(busy_workspaces=[broken]) is None
    assert db.claim_next_task(conservative_busy_workspaces=[broken]) is None
    assert db.claim_next_task()["cwd"] == free


def test_claim_and_runtime_quarantine_reject_control_chars_after_realpath(tmp_path):
    alias = tmp_path / "alias"
    db.enqueue_command("true", str(tmp_path), workspace_key=str(alias))
    alias.symlink_to(tmp_path / "bad\npath")
    with pytest.raises(ValueError):
        db.quarantine_workspace(str(alias), "task", None, "unknown")
    good, _ = db.enqueue_command("true", str(tmp_path), workspace_key=str(tmp_path))
    assert db.claim_next_task(conservative_busy_workspaces=[str(alias)]) is None
    assert db.claim_next_task()["id"] == good["id"]


@pytest.mark.parametrize("suffix", ["\x00bad", "\nbad", "\t"])
def test_claim_skips_corrupt_pending_workspace_key(tmp_path, suffix):
    cwd = str(tmp_path)
    bad, good = [db.enqueue_command("true", cwd, workspace_key=cwd)[0]["id"] for _ in range(2)]
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET workspace_key = ? WHERE id = ?", (cwd + suffix, bad))
    assert db.claim_next_task()["id"] == good
    assert db.get_task(bad)["status"] == "pending"


def test_set_task_pid_ignores_terminal_task(tmp_path):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    tid = task["id"]
    assert db.claim_next_task()["id"] == tid
    db.set_task_pid(tid, 123)
    assert db.get_task(tid)["pid"] == 123
    assert db.complete_task(tid, "done", 0, "ok") == "committed"
    terminal = db.get_task(tid)
    db.set_task_pid(tid, 456)
    assert db.get_task(tid) == terminal


def test_idle_poll_skips_write_transactions_and_rejects_only_pending_legacy(tmp_path, monkeypatch):
    db.init_db()
    statements = []
    connect = db.connect_db

    def traced(bus_dir=None):
        conn = connect(bus_dir)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "connect_db", traced)
    assert db.refresh_quarantined_workspaces() == []
    assert db.expire_queued_tasks() == db.reject_legacy_tasks() == 0
    assert db.claim_next_task() is None
    assert not any("BEGIN" in statement.upper() for statement in statements)

    legacy, running, shell = [db.enqueue_command("true", str(tmp_path))[0]["id"] for _ in range(3)]
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET kind = 'legacy' WHERE id IN (?, ?)", (legacy, running))
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (running,))
    statements.clear()
    assert db.reject_legacy_tasks() == 1
    assert "BEGIN IMMEDIATE;" in statements
    rejected = db.get_task(legacy)
    assert rejected["status"] == "failed" and rejected["exit_code"] == -4
    assert "legacy non-shell" in rejected["summary"]
    assert db.get_task(running)["status"] == "running"
    assert db.get_task(shell)["status"] == "pending"


def test_prune_retention_and_safe_post_commit_unlink(bus, tmp_path, monkeypatch):
    db.init_db()
    old = "2020-01-01T00:00:00.000+00:00"
    logs = db.get_logs_dir()
    outside = tmp_path / "keep"
    outside.write_bytes(b"keep")
    ids = {key: f"task_{i}_deadbeef" for i, key in enumerate(
        ("regular", "symlink", "hardlink", "denied", "pending", "running", "recent", "newest")
    )}
    with closing(db.connect_db()) as conn:
        for key, tid in ids.items():
            status = key if key in ("pending", "running") else "done"
            updated = db.utc_now_iso() if key == "recent" else old
            conn.execute(
                """INSERT INTO tasks(id, prompt, cwd, status, created_at, updated_at, log_path)
                   VALUES (?, 'true', ?, ?, ?, ?, ?)""",
                (tid, str(tmp_path), status, old, updated, str(outside)),
            )
            path = db.derive_log_path(tid)
            if key == "symlink":
                path.symlink_to(outside)
            elif key == "hardlink":
                path.hardlink_to(outside)
            else:
                path.write_bytes(key.encode())

    before = dir_snapshot(bus), dir_snapshot(logs)
    preview = db.prune_tasks(keep_days=7, keep_min=1, dry_run=True)
    assert (preview["deleted_tasks"], preview["deleted_logs"], preview["freed_bytes"]) == (4, 2, 13)
    assert (dir_snapshot(bus), dir_snapshot(logs)) == before

    unlink = os.unlink

    def checked_unlink(name, *, dir_fd=None):
        if not str(name).endswith(".log"):
            return unlink(name, dir_fd=dir_fd)
        assert dir_fd is not None and os.path.samestat(os.fstat(dir_fd), logs.stat())
        # A separate connection must see the deletion before any unlink is attempted.
        assert db.get_task(Path(name).stem) is None
        if name == f"{ids['denied']}.log":
            raise PermissionError("denied")
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", checked_unlink)
        result = db.prune_tasks(keep_days=7, keep_min=1)
    assert (result["deleted_tasks"], result["deleted_logs"], result["freed_bytes"]) == (4, 1, 7)
    assert {row["id"] for row in db.list_tasks()} == {ids[k] for k in ("pending", "running", "recent", "newest")}
    assert not db.derive_log_path(ids["regular"]).exists()
    assert db.derive_log_path(ids["denied"]).read_bytes() == b"denied"
    assert db.derive_log_path(ids["symlink"]).is_symlink()
    assert db.derive_log_path(ids["hardlink"]).samefile(outside)
    assert outside.read_bytes() == b"keep"


@pytest.fixture
def fixed_now(monkeypatch):
    now = datetime(2026, 1, 3, 0, 0, 0, 500000, tzinfo=timezone.utc)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(db, "datetime", FixedTime)
    monkeypatch.setattr(worker, "datetime", FixedTime)
    return now.isoformat(timespec="milliseconds")


def test_prune_uses_chronological_cutoff(fixed_now):
    stamps = {
        "offset": "2026-01-02T09:00:00+09:00",
        "zulu": "2026-01-02T00:00:00Z",
        "whole": "2026-01-02T00:00:00+00:00",
        "boundary": "2026-01-02T00:00:00.500Z",
        "new": "2026-01-01T19:00:01-05:00",
        "invalid": "",
    }
    db.init_db()
    with closing(db.connect_db()) as conn:
        conn.executemany(
            """INSERT INTO tasks(id, prompt, cwd, status, created_at, updated_at, log_path)
               VALUES (?, 'true', '/', 'done', '', ?, '')""",
            stamps.items(),
        )
    for dry_run in (True, False):
        assert db.prune_tasks(keep_days=1, keep_min=0, dry_run=dry_run)["deleted_tasks"] == 3
    assert {t["id"] for t in db.list_tasks()} == {"boundary", "new", "invalid"}


def test_queue_expiry_includes_deadline(bus, tmp_path, fixed_now):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET queue_expires_at = ?", (fixed_now,))
    assert db.claim_next_task() is None
    assert db.expire_queued_tasks(now_iso=fixed_now) == 1
    assert db.get_task(task["id"])["status"] == "cancelled"

    db.enqueue_command("true", cwd, workspace_key=cwd)
    claimed = db.claim_next_task()
    claimed["queue_expires_at"] = fixed_now
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, skip_shell_probe=True, notify=False))
    instance.execute_task(claimed)
    assert db.get_task(claimed["id"])["status"] == "cancelled"


def test_prune_preserves_quarantined_task_and_log_until_unlock(tmp_path, monkeypatch):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    assert db.claim_next_task()["id"] == task["id"]
    db.set_task_pid(task["id"], 1234)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    assert db.recover_stale_tasks()[0]["quarantined"]
    log = db.derive_log_path(task["id"])
    log.write_bytes(b"evidence")
    other, _ = db.enqueue_command("true", cwd)
    db.cancel_task(other["id"])
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET updated_at='2020-01-01'")
    for dry_run in (True, False):
        result = db.prune_tasks(keep_days=0, keep_min=0, dry_run=dry_run)
        assert result["deleted_tasks"] == 1 and result["deleted_logs"] == result["freed_bytes"] == 0
        assert db.get_task(task["id"])["status"] == "interrupted"
        assert log.read_bytes() == b"evidence"
    assert db.get_task(other["id"]) is None
    assert db.unlock_workspace(cwd) == [cwd]
    result = db.prune_tasks(keep_days=0, keep_min=0)
    assert result["deleted_tasks"] == result["deleted_logs"] == 1
    assert db.get_task(task["id"]) is None and not log.exists()


def test_prune_dry_run_on_legacy_db_without_quarantine(tmp_path):
    task, _ = db.enqueue_command("true", str(tmp_path))
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET status='done', updated_at='2020-01-01'")
        conn.execute("DROP TABLE workspace_quarantine")
        conn.execute("PRAGMA user_version=1")
    assert db.prune_tasks(keep_min=0, dry_run=True)["deleted_tasks"] == 1
    assert db.get_task(task["id"])["status"] == "done"


def test_prune_rollback_preserves_task_and_log(tmp_path):
    task, _ = db.enqueue_command("true", str(tmp_path))
    log = db.derive_log_path(task["id"])
    log.write_bytes(b"evidence")
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET status = 'failed', updated_at = '2020-01-01'")
        conn.execute("CREATE TRIGGER fail_prune BEFORE DELETE ON tasks BEGIN SELECT RAISE(ABORT, 'abort prune'); END")
    with pytest.raises(sqlite3.IntegrityError, match="abort prune"):
        db.prune_tasks(keep_min=0)
    assert db.get_task(task["id"])["status"] == "failed"
    assert log.read_bytes() == b"evidence"


def _finished(task_id):
    def terminal():
        task = db.get_task(task_id)
        return task if task["status"] in db.TERMINAL_STATUSES else None

    return wait_until(terminal, timeout=8)


@pytest.fixture
def runner(bus, tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_BUS_IN_HOST_COMMAND", "0")
    monkeypatch.setenv("GEMINI_BUS_HOST_TASK_ID", "parent")
    config = worker.WorkerConfig(
        bus_dir=bus,
        allowed_roots=[str(tmp_path)],
        poll_interval=0.05,
        skip_shell_probe=True,
        notify=False,
        max_log_bytes=4096,
    )
    instance = worker.HostCommandWorker(config)
    thread = threading.Thread(target=instance.run_forever, daemon=True)
    thread.start()
    try:
        wait_until(db.read_host_state)
        yield instance
    finally:
        instance.stop()
        thread.join(timeout=8)
        assert not thread.is_alive()


def test_worker_tick_shares_one_connection_and_one_quarantine_scan(bus, tmp_path, monkeypatch):
    db.init_db()
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, allow_host_commands=False))
    quarantine(tmp_path)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    monkeypatch.setattr(env, "probe_workspace_key", lambda cwd, **kw: env.WorkspaceProbeResult(cwd, "not_git"))
    db.enqueue_command("echo test", str(tmp_path))
    connections, queries = [], []
    connect = db.connect_db

    def traced(bus_dir=None):
        conn = connect(bus_dir)
        conn.set_trace_callback(queries.append)
        connections.append(conn)
        return conn

    monkeypatch.setattr(db, "connect_db", traced)
    monkeypatch.setattr(db, "reject_legacy_tasks", lambda **kw: pytest.fail("startup-only check"))
    # The quarantine blocks the claim after resolving the pending workspace.
    with ThreadPoolExecutor(max_workers=1) as pool:
        instance._tick(pool)
    assert len(connections) == 1
    assert sum("FROM workspace_quarantine" in sql for sql in queries) == 1
    assert any("UPDATE tasks" in sql for sql in queries)
    assert any("FROM tasks WHERE status = 'running'" in sql for sql in queries)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


def test_submit_failure_rolls_back_all_reservations(bus, tmp_path, monkeypatch):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    instance._conservative_pending_tasks.add(task["id"])

    def fail_submit(fn, claimed, *, ws_key):
        assert ws_key == cwd and claimed["id"] == task["id"]
        assert instance._conservative_running_workspaces[ws_key] == {task["id"]}
        raise RuntimeError("executor unavailable")

    with ThreadPoolExecutor() as pool:
        monkeypatch.setattr(pool, "submit", fail_submit)
        assert instance._poll_and_dispatch(pool) == 0
    failed = db.get_task(task["id"])
    assert failed["status"] == "failed" and "executor unavailable" in failed["summary"]
    assert not instance._busy_workspaces and not instance._running_task_ids and not instance._cancel_events
    assert not instance._conservative_running_workspaces and not instance._active_futures


def test_running_cancel_uses_main_loop_batch_and_events(runner, tmp_path, monkeypatch):
    ids = []
    for name in ("first", "second"):
        root = tmp_path / name
        root.mkdir()
        task, _ = db.enqueue_command("sleep 10", str(root), workspace_key=str(root), timeout_seconds=8)
        ids.append(task["id"])
    for tid in ids:
        wait_until(lambda tid=tid: db.get_task(tid)["pid"])

    with runner._lock:
        events = {tid: runner._cancel_events[tid] for tid in ids}
    batches = []
    read_batch = db.list_cancel_requested_running_ids

    def batch(*args, **kwargs):
        assert kwargs["conn"] is not None
        assert not threading.current_thread().name.startswith("gemini-bus-worker")
        requested = read_batch(*args, **kwargs)
        batches.append(requested)
        return requested

    monkeypatch.setattr(db, "is_cancel_requested", lambda *a, **kw: pytest.fail("thread polled SQLite"))
    monkeypatch.setattr(db, "list_cancel_requested_running_ids", batch)
    with closing(db.connect_db()) as conn:
        conn.execute("UPDATE tasks SET cancel_requested = 1 WHERE status = 'running'")
    assert all(event.wait(timeout=3) for event in events.values())
    assert set(ids) in batches
    for tid in ids:
        assert _finished(tid)["status"] == "cancelled"
    wait_until(lambda: not runner._cancel_events)


@pytest.mark.parametrize("continuous", [False, True])
def test_exit_drain_accepts_bursts_until_idle_or_total_cap(bus, tmp_path, monkeypatch, continuous, caplog):
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    stop = threading.Event()
    stop.set()
    chunks = []
    now = [0.0]
    closed = []

    class FakeSelector:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(True)

        def register(self, fd, events):
            self.fd = fd
            assert events == worker.selectors.EVENT_READ

        def select(self, timeout=None):
            if not continuous and len(chunks) == 8:
                assert timeout == pytest.approx(0.2)
                return []
            assert timeout >= 0.125
            now[0] += 0.125
            return [(SimpleNamespace(fileobj=self.fd), worker.selectors.EVENT_READ)]

    with (tmp_path / "pipe").open("w+b") as stdout:
        proc = SimpleNamespace(stdout=stdout)
        writer = SimpleNamespace(write_bytes=chunks.append, task_id="task_1_deadbeef")
        monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(worker.selectors, "DefaultSelector", FakeSelector)
        monkeypatch.setattr(os, "read", lambda *_: b"burst")
        instance._drain_stream(proc, writer, stop)
    assert closed == [True]
    assert chunks == [b"burst"] * (16 if continuous else 8)
    assert ("drain limit" in caplog.text) == continuous


def test_worker_child_permissions_under_private_umask(bus, tmp_path):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("mkdir project && touch project/file", cwd, workspace_key=cwd)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    previous_mask = os.umask(0o077)
    try:
        instance.execute_task(db.claim_next_task())
    finally:
        os.umask(previous_mask)
    assert db.get_task(task["id"])["status"] == "done"
    assert stat.S_IMODE((tmp_path / "project").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "project/file").stat().st_mode) == 0o644
    assert stat.S_IMODE(db.derive_log_path(task["id"]).stat().st_mode) == 0o600


def test_worker_child_env_and_log_reading(runner, tmp_path):
    command = """printf '%s %s\\n' "$GEMINI_BUS_IN_HOST_COMMAND" "$GEMINI_BUS_HOST_TASK_ID"; echo 中文 >&2"""
    assert env.build_shell_command(command) == ["/bin/bash", "-c", command]
    for _ in range(2):
        task, _ = db.enqueue_command(command, str(tmp_path))
        tid = task["id"]
        assert _finished(tid)["status"] == "done"
        assert output.read_output(tid, end_line=1)["content"] == f"1:0 1 {tid}\n"
        assert output.read_output(tid, search="中文", context_lines=0)["content"] == "2:0 中文\n"
        assert stat.S_IMODE(db.derive_log_path(tid).stat().st_mode) == 0o600
    assert runner._exec_env["GEMINI_BUS_HOST_TASK_ID"] == "parent"
    assert runner._exec_env["GEMINI_BUS_IN_HOST_COMMAND"] == "0"


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_terminates_process_group(runner, tmp_path, cancel):
    task, _ = db.enqueue_command("sleep 10 & wait", str(tmp_path), timeout_seconds=6 if cancel else 1)
    tid = task["id"]
    pgid = wait_until(lambda: db.get_task(tid)["pid"])
    if cancel:
        assert db.cancel_task(tid)["status"] == "cancelling"
    result = _finished(tid)
    assert result["status"] == ("cancelled" if cancel else "timed_out")
    if not cancel:
        assert result["exit_code"] == 124
    wait_until(lambda: not db._is_pgid_alive(pgid))


def test_worker_drains_beyond_log_cap_and_paginates(runner, tmp_path):
    assert output.DEFAULT_MAX_LOG_BYTES == 10 * 1024 * 1024
    task, _ = db.enqueue_command("printf 'line-%05d %080d\\n' {1..10000}", str(tmp_path))
    tid = task["id"]
    result = _finished(tid)
    assert result["status"] == "done"
    assert result["log_capped"] and result["log_bytes"] == runner.config.max_log_bytes
    assert result["output_lines"] == 5000 > result["readable_lines"]
    page = output.read_output(tid, max_chars=256)
    assert page["has_more"] and page["content"].startswith("1:0 line-00001 ")
    more = output.read_output(tid, max_chars=256, cursor=page["next_cursor"])
    assert "line-00007" in more["content"]
    assert output.read_output(tid, search="other", cursor=page["next_cursor"])["error"] == "invalid_cursor"


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_unsafe_logs_rejected(tmp_path, kind):
    task, _ = db.enqueue_command("echo hello", str(tmp_path))
    tid = task["id"]
    target = tmp_path / "private"
    target.write_text("secret")
    log = db.derive_log_path(tid)
    if kind == "symlink":
        log.symlink_to(target)
    else:
        os.mkfifo(log)
    writer = output.BoundedLogWriter(tid, log, str(tmp_path), str(tmp_path), "echo hello")
    assert writer.log_failed
    assert output.read_output(tid) == {"error": "log_unavailable"}
    assert target.read_text() == "secret"


@pytest.mark.parametrize("kind", ["hardlink", "foreign_owner"])
def test_log_reader_and_writer_refuse_unsafe_target_before_chmod_or_truncate(tmp_path, monkeypatch, kind):
    tid = "task_1_deadbeef"
    log = tmp_path / f"{tid}.log"
    log.write_bytes(b"preserve")
    log.chmod(0o644)
    if kind == "hardlink":
        (tmp_path / "other").hardlink_to(log)
    else:
        original_fstat = os.fstat

        def foreign_file(fd):
            info = original_fstat(fd)
            if stat.S_ISREG(info.st_mode):
                return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
            return info

        monkeypatch.setattr(os, "fstat", foreign_file)
    with pytest.raises(OSError, match="unsafe log"):
        with output.open_regular_log_readonly(log):
            pytest.fail("unsafe log opened")
    writer = output.BoundedLogWriter(tid, log, str(tmp_path), str(tmp_path), "echo hello")
    assert writer.log_failed
    assert log.read_bytes() == b"preserve"
    assert stat.S_IMODE(log.stat().st_mode) == 0o644


def test_log_reader_accepts_open_file_unlinked_by_rotation(tmp_path, monkeypatch):
    log = tmp_path / "rotated.log"
    log.write_bytes(b"existing handle")
    original = os.open

    def rotate(name, *args, **kwargs):
        fd = original(name, *args, **kwargs)
        if name == log.name:
            log.unlink()
        return fd

    monkeypatch.setattr(os, "open", rotate)
    with output.open_regular_log_readonly(log) as (stream, info):
        assert info.st_nlink == 0 and stream.read() == b"existing handle"


@pytest.fixture
def live_log(tmp_path):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("test", cwd, workspace_key=cwd)
    tid = task["id"]
    assert db.claim_next_task()["id"] == tid
    writer = output.BoundedLogWriter(tid, db.derive_log_path(tid), cwd, cwd, "test")
    try:
        yield writer
    finally:
        writer.finalize("done", 0)


def test_finalize_sanitizes_footer_note(live_log):
    controls = "".join(map(chr, range(32))) + "\x7f"
    live_log.finalize("failed", 1, note=f"before{controls}after")
    log = live_log.log_path.read_bytes()
    assert b"\nnote: before" + b" " * len(controls) + b"after\n" in log
    assert output.FOOTER.search(log)


def test_finalized_running_log_keeps_cursor_and_hides_footer(live_log):
    tid = live_log.task_id
    live_log.write_bytes(b"x" * 300 + b"\nlast line")
    live_log.finalize("done", 0)
    page = output.read_output(tid, max_chars=256)
    assert page["live"] and page["has_more"]
    assert output.read_output(tid, search="finished_at")["content"] == ""
    assert output.read_output(tid, start_line=2)["content"] == "2:0 last line"
    assert db.complete_task(tid, "done", 0, "") == "committed"
    rest = output.read_output(tid, cursor=page["next_cursor"])
    assert not rest["live"] and not rest["has_more"]
    assert rest["content"] == "1:252 " + "x" * 48 + "\n2:0 last line"


def test_failure_summary_keeps_first_and_latest_distinct_anchors(live_log):
    for idx in range(5):
        live_log.write_bytes(f"error: failure-{idx}\n".encode() + b"ordinary line\n" * 60)
    live_log.finalize("failed", 1)
    summary, truncated, evidence = live_log.build_summary("failed")
    assert truncated and len(summary) <= output.FAILURE_SUMMARY_CHARS
    assert [w["anchor_line"] for w in evidence["windows"]] == [1, 184, 245]
    assert [idx for idx in range(5) if f"failure-{idx}" in summary] == [0, 3, 4]


@pytest.mark.parametrize("gap", [0, 5])
def test_failure_summary_clamps_or_omits_windows_past_disk_cap(live_log, gap):
    readable = b"line\n" * 100
    live_log.max_log_bytes = len(readable)
    live_log.write_bytes(readable + b"extra\n" * gap + b"error: beyond cap\n")
    live_log.finalize("failed", 1)
    summary, truncated, evidence = live_log.build_summary("failed")
    assert truncated and "error: beyond cap" in summary and live_log.persisted_lines() == 100
    if gap:
        assert "windows" not in evidence
    else:
        assert evidence["windows"] == [{"start_line": 98, "end_line": 100, "anchor_line": 100}]
    assert evidence["next_read"] == {"task_id": live_log.task_id, "start_line": 40 if gap else 88, "end_line": 100}


def test_failure_evidence_and_explicit_end_line(live_log):
    for anchor in ("AssertionError", "TypeError: bad", "not ok 2", "panic: bad", "error[E001]:", "fatal: stop"):
        assert output.ANCHOR_RE.search(anchor)
    assert not output.ANCHOR_RE.search("0 errors, 0 warnings")
    tid = live_log.task_id
    lines = [f"line-{n} " + "x" * 40 for n in range(1, 141)]
    lines[50] = "\x1b[31merror:\x1b[0m broken"
    live_log.write_bytes(("\n".join(lines) + "\n").encode())
    live_log.finalize("failed", 1)
    summary, truncated, evidence = live_log.build_summary("failed")
    assert truncated and "error: broken" in summary
    assert evidence["windows"] == [{"start_line": 48, "end_line": 61, "anchor_line": 51}]
    assert evidence["next_read"] == {"task_id": tid, "start_line": 38, "end_line": 101}
    assert db.complete_task(tid, "failed", 1, summary, truncated=True, evidence=evidence) == "committed"

    auto = output.read_output(tid, max_chars=256)
    assert auto["view_mode"] == "evidence_window" and auto["content"].startswith("38:0 line-38 ")
    assert output.read_output(tid, cursor=auto["next_cursor"])["view_mode"] == "evidence_window"
    assert output.read_output(tid, end_line=101, cursor=auto["next_cursor"]) == {"error": "invalid_cursor"}
    explicit = output.read_output(tid, start_line=0, end_line=2)
    assert explicit["view_mode"] == "range" and not explicit["has_more"]
    assert explicit["content"] == f"1:0 {lines[0]}\n2:0 {lines[1]}\n"


def test_search_across_64k_boundary_and_merge_context(live_log):
    live_log.write_bytes(b"x" * (65536 - 3) + b"needle\nskip\nbefore\nhit one\nmiddle\nhit two\nafter\nskip\n")
    across = output.read_output(live_log.task_id, search="needle", context_lines=0)
    assert across["content"].endswith("needle\n") and not across["has_more"]
    merged = output.read_output(live_log.task_id, start_line=2, search="hit", context_lines=1)
    assert merged["content"] == "3:0 before\n4:0 hit one\n5:0 middle\n6:0 hit two\n7:0 after\n"


def test_search_multiline_literal_stays_within_range(live_log):
    live_log.write_bytes(b"before\nfirst\tline\nsecond\nend\nfirst\tline\nother\n")
    tid = live_log.task_id
    literal = "\tline\nsecond"
    result = output.read_output(tid, search=literal, context_lines=0)
    assert result["content"] == "2:0 first\tline\n3:0 second\n"
    assert output.read_output(tid, search=literal, context_lines=1)["content"] == (
        "1:0 before\n2:0 first\tline\n3:0 second\n4:0 end\n"
    )
    assert not output.read_output(tid, search=literal, end_line=2)["content"]


@pytest.mark.parametrize("search", ["ERROR", "\nERROR"])
def test_search_scans_blank_lines_once(live_log, monkeypatch, search):
    line_count = 70000
    live_log.write_bytes(b"\n" * line_count)
    reads = seeks = probes = 0
    open_log = output.open_regular_log_readonly
    pread = os.pread

    @contextmanager
    def counted_log(*args, **kwargs):
        with open_log(*args, **kwargs) as (fh, info):
            def readline(size):
                nonlocal reads
                reads += 1
                return fh.readline(size)

            def seek(offset):
                nonlocal seeks
                seeks += 1
                return fh.seek(offset)

            yield SimpleNamespace(
                readline=readline, seek=seek, read=fh.read, tell=fh.tell, fileno=fh.fileno,
            ), info

    def counted_pread(*args):
        nonlocal probes
        probes += 1
        return pread(*args)

    monkeypatch.setattr(output, "open_regular_log_readonly", counted_log)
    monkeypatch.setattr(os, "pread", counted_pread)
    page = output.read_output(live_log.task_id, search=search, context_lines=10)
    assert not page["content"] and not page["has_more"]
    assert reads <= line_count + 10 and seeks <= 3 and probes <= 3


def test_search_context_across_scan_boundary(live_log, monkeypatch):
    monkeypatch.setattr(output, "SCAN_BYTES", 256)
    live_log.write_bytes(b"skip\n" * 50 + b"prev1\nprev2\nERROR\nafter\n")
    opts = {"search": "\nERROR", "context_lines": 1}
    page = output.read_output(live_log.task_id, **opts)
    assert page["has_more"] and not page["content"]
    rest = output.read_output(live_log.task_id, **opts, cursor=page["next_cursor"])
    assert not rest["has_more"]
    assert rest["content"] == "51:0 prev1\n52:0 prev2\n53:0 ERROR\n54:0 after\n"


def test_live_partial_line_and_incomplete_utf8(live_log):
    tid = live_log.task_id
    raw = "partial 中".encode()
    live_log.write_bytes(raw[:-1])
    page = output.read_output(tid)
    assert page["live"] and page["partial"] and not page["has_more"]
    assert page["content"] == "1:0 partial "
    assert output.read_output(tid, start_line=2)["content"] == ""
    live_log.write_bytes(raw[-1:] + b"\nunfinished")
    complete = output.read_output(tid)
    assert not complete.get("partial") and complete["content"] == "1:0 partial 中\n"


def test_json_cursor_is_bounded_and_bound_to_query_and_file(live_log):
    tid = live_log.task_id
    live_log.write_bytes(b"hit " + b"x" * 700 + b"\n")
    opts = {"search": "hit", "context_lines": 1, "max_chars": 256}
    page = output.read_output(tid, **opts)
    cursor = page["next_cursor"]
    state = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    assert state["line"] == 1 and state["col"] == 252
    live_log.write_bytes(b"hit later\n")
    resumed = output.read_output(tid, cursor=cursor, search="hit", context_lines=1)
    assert resumed["content"] == "1:252 " + "x" * 452 + "\n" and not resumed["has_more"]
    for invalid in ("!" * 20, cursor + "=", "a" * 4097, "W10", "e30", "old:r:1:0:2:1:1:0:0"):
        assert output.read_output(tid, **opts, cursor=invalid) == {"error": "invalid_cursor"}
    for patch in ({"pos": -1}, {"line": True}, {"limit": 10**9}, {"through": -2}, {"mode": "range"}):
        bad_cursor = output._encode_cursor({**state, **patch})
        assert output.read_output(tid, **opts, cursor=bad_cursor) == {"error": "invalid_cursor"}
    for patch in ({"start_line": 1}, {"end_line": 2}, {"context_lines": 0}, {"search": "x"}):
        assert output.read_output(tid, cursor=cursor, **{**opts, **patch}) == {"error": "invalid_cursor"}
    path = db.derive_log_path(tid)
    moved = path.rename(path.with_suffix(".old"))
    path.write_bytes(moved.read_bytes())
    assert output.read_output(tid, cursor=cursor, **opts) == {"error": "invalid_cursor"}


def test_multibyte_and_invalid_utf8_page_offsets(live_log):
    raw = ("中文🙂".encode() + b"\xff\xe2\x82!") * 150 + b"\n"
    live_log.write_bytes(raw)
    cursor = content = ""
    for _ in range(10):
        page = output.read_output(live_log.task_id, max_chars=256, cursor=cursor)
        label, chunk = page["content"].split(" ", 1)
        assert label == f"1:{len(content)}" and chunk
        content += chunk
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert cursor and not page["has_more"]
    assert content == raw.decode("utf-8", "replace")


def test_host_import_is_isolated():
    # A fresh process keeps this check valid even if other test modules imported the northbound plane.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, gemini_subagent.host.mcp_server, gemini_subagent.host.worker; "
            "assert 'gemini_subagent.subagent' not in sys.modules; "
            "assert 'gemini_subagent.vm_bridge' not in sys.modules",
        ],
        check=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )


def mcp_call(tool, *args, error=False, **kwargs):
    result = asyncio.run(tool(*args, **kwargs))
    assert result.isError is error, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
async def mcp_session():
    async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as session:
        yield session


@pytest.mark.anyio
async def test_mcp_stdio_jsonrpc_and_private_log(bus):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "gemini_subagent.host.mcp_server",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )

    def send(method, **fields):
        message = {"jsonrpc": "2.0", "method": method, **fields}
        proc.stdin.write(json.dumps(message).encode() + b"\n")

    async def response(request_id):
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
        reply = json.loads(line)
        assert reply["jsonrpc"] == "2.0" and reply["id"] == request_id
        return reply["result"]

    try:
        send("initialize", id=1, params={
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
        })
        assert (await response(1))["serverInfo"]["name"] == "gemini-bus"
        send("notifications/initialized")
        send("tools/list", id=2, params={})
        assert "run_host_command" in {tool["name"] for tool in (await response(2))["tools"]}
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), timeout=10) == 0
        assert await proc.stdout.read() == b""
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert stat.S_IMODE((bus / "logs/mcp_server.log").stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_mcp_inherits_worker_timeout_and_rejects_out_of_range(runner, tmp_path, mcp_session):
    runner.config.task_timeout = 1
    args = {"command": "sleep 4", "cwd": str(tmp_path), "wait_seconds": 6}
    for timeout in (-1, 3601):
        reply = await mcp_session.call_tool("run_host_command", {**args, "timeout_seconds": timeout})
        assert reply.isError and json.loads(reply.content[0].text)["error"] == "invalid_parameters"
    assert not db.list_tasks()
    reply = await mcp_session.call_tool("run_host_command", {**args, "timeout_seconds": 0})
    assert not reply.isError
    result = json.loads(reply.content[0].text)
    assert db.get_task(result["task_id"])["timeout_seconds"] == 0
    assert result["status"] == "timed_out" and result["exit_code"] == 124
    assert "timed out after 1s" in result["summary"]


@pytest.mark.anyio
async def test_mcp_output_parameter_boundaries(live_log, mcp_session):
    live_log.write_bytes(b"x" * 300 + b"\n")
    key = {"task_id": live_log.task_id}
    for invalid in (
        {"max_chars": 255}, {"max_chars": 8001}, {"context_lines": -1}, {"context_lines": 11},
        {"search": "x" * 257}, {"start_line": -1}, {"start_line": 2, "end_line": 1},
        {"task_id": "../" + live_log.task_id},
    ):
        reply = await mcp_session.call_tool("read_task_output", {**key, **invalid})
        assert reply.isError and json.loads(reply.content[0].text)["error"] == "invalid_parameters"
    for budget, context in ((256, 0), (8000, 10)):
        reply = await mcp_session.call_tool("read_task_output", {
            **key, "max_chars": budget, "context_lines": context, "search": "x" * 256,
        })
        assert not reply.isError
        result = json.loads(reply.content[0].text)
        assert len(result["content"]) == min(budget, 305)
        assert result["has_more"] is (budget == 256)


@pytest.mark.anyio
async def test_mcp_list_tasks_clamps_limit(tmp_path, mcp_session):
    for _ in range(201):
        latest, _ = db.enqueue_command("true", str(tmp_path))
    for limit, expected in ((0, 1), (-1, 1), (201, 200)):
        reply = await mcp_session.call_tool("list_tasks", {"limit": limit})
        assert not reply.isError and len(reply.content) == expected
        assert json.loads(reply.content[0].text)["task_id"] == latest["id"]


@pytest.mark.anyio
async def test_mcp_wire_contract(mcp_session):
    init = await mcp_session.initialize()
    assert init.serverInfo.name == "gemini-bus" and init.serverInfo.version == "2.1.0"
    assert (await mcp_session.list_prompts()).prompts == []
    assert (await mcp_session.list_resources()).resources == []
    response = await mcp_session.list_tools()
    wire = json.dumps(response.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
    assert len(wire.encode("utf-8")) <= 4500
    assert "anyOf" not in wire
    readonly = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    expected = {
        "run_host_command": ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
        "cancel_task": ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
        "list_tasks": readonly,
        "get_task_status": readonly,
        "read_task_output": readonly,
        "get_host_info": readonly,
    }
    assert len(response.tools) == 6
    assert {t.name: t.annotations for t in response.tools} == expected
    assert all(t.outputSchema is None for t in response.tools)


@pytest.mark.anyio
async def test_mcp_null_defaults_on_all_optional_parameters(runner, tmp_path, mcp_session):
    tools = (await mcp_session.list_tools()).tools
    nulls = {
        t.name: {k: None for k, v in t.inputSchema["properties"].items() if "default" in v}
        for t in tools
    }
    assert sum(map(len, nulls.values())) == 16

    async def call(name, **args):
        reply = await mcp_session.call_tool(name, {**nulls[name], **args})
        assert not reply.isError, reply.content
        return json.loads(reply.content[0].text)

    result = await call("run_host_command", command=r"printf 'a\tb\n'", cwd=str(tmp_path))
    tid = result["task_id"]
    assert result["status"] == "done" and db.get_task(tid)["timeout_seconds"] == 120
    assert (await call("get_task_status", task_id=tid))["found"]
    assert (await call("read_task_output", task_id=tid))["content"] == "1:0 a\tb\n"
    assert (await call("read_task_output", task_id=tid, search="\tb\n"))["content"] == "1:0 a\tb\n"
    assert (await call("list_tasks"))["task_id"] == tid
    info = await call("get_host_info")
    assert info["worker_alive"] and "path" not in info and "cwd" not in info


def test_host_info_quarantine_uses_readonly_wal_snapshot(bus, tmp_path, monkeypatch):
    db.init_db()
    db.write_host_state({"heartbeat_at": db.utc_now_iso(), "quarantined_workspaces": []})
    monkeypatch.setattr(db, "inspect_db_readonly", lambda *_: pytest.fail("full task scan"))
    with closing(db.connect_db()) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        quarantine(tmp_path)
        before = dir_snapshot(bus)
        assert before["bus.db-wal"][2]
        monkeypatch.setattr(db, "list_quarantined_workspaces", lambda: pytest.fail("writable quarantine query"))
        monkeypatch.setattr(db, "connect_db", lambda *args: pytest.fail("writable database opened"))
        info, error = mcp_server._get_host_info_sync(str(tmp_path), False)
        assert not error and info["cwd_quarantined"] and "quarantine_unknown" not in info
        assert info["quarantined_workspaces"][0]["workspace_key"] == str(tmp_path)
        task = {"id": "task_1_deadbeef", "status": "pending", "cwd": str(tmp_path)}
        assert "quarantined" in mcp_server._build_hint(task, None)
        assert dir_snapshot(bus) == before


def test_quarantine_reads_metadata_without_scanning_tasks(bus, tmp_path, monkeypatch):
    quarantine(tmp_path)
    queries = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert db.list_quarantined_workspaces_readonly()[0]["workspace_key"] == str(tmp_path)
    assert sum("FROM workspace_quarantine" in sql for sql in queries) == 1
    assert not any("FROM tasks" in sql for sql in queries)


def test_host_info_quarantine_fallback_requires_missing_db(tmp_path):
    cached = [{"workspace_key": str(tmp_path)}]
    db.write_host_state({"quarantined_workspaces": cached})
    assert mcp_server._read_quarantined_workspaces() == (cached, False)
    assert not db.get_db_path().exists()
    assert mcp_server._read_quarantined_workspaces({"quarantined_workspaces": [*cached, {}]}) == ([], True)


@pytest.mark.parametrize("failure", ["symlink", "corrupt", "busy"])
def test_host_info_quarantine_unknown_on_db_error(tmp_path, monkeypatch, failure):
    db.write_host_state({"quarantined_workspaces": [{"workspace_key": str(tmp_path)}]})
    if failure == "symlink":
        db.get_db_path().symlink_to(db.init_db(tmp_path / "other"))
    elif failure == "corrupt":
        db.get_db_path().write_bytes(b"not a SQLite database")
    else:
        db.init_db()
        monkeypatch.setenv("GEMINI_BUS_MCP_DB_BUSY_TIMEOUT_MS", "100")
        Path(f"{db.get_db_path()}-journal").write_bytes(b"active")
    info = mcp_call(mcp_server.get_host_info, cwd=str(tmp_path))
    assert info["quarantine_unknown"] is True
    assert "quarantined_workspaces" not in info and "cwd_quarantined" not in info


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["corrupt", "future", "symlink"])
async def test_non_health_tools_reject_unsafe_database(tmp_path, mcp_session, failure, caplog):
    task, _ = db.enqueue_command("echo original", str(tmp_path))
    path = db.get_db_path()
    if failure == "corrupt":
        path.write_bytes(b"not a SQLite database")
    elif failure == "future":
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(f"PRAGMA user_version = {db.CURRENT_SCHEMA_VERSION + 1}")
    else:
        target = path.rename(tmp_path / "other.db")
        path.symlink_to(target)
    before = path.read_bytes()
    key = {"task_id": task["id"]}
    expected_exc = "OSError" if failure == "symlink" else "DatabaseError"
    for name, args in (
        ("run_host_command", {"command": "true", "cwd": str(tmp_path), "wait_seconds": 0}),
        ("get_task_status", key),
        ("read_task_output", key),
        ("cancel_task", key),
        ("list_tasks", {}),
    ):
        caplog.clear()
        with caplog.at_level("ERROR", logger=mcp_server.__name__):
            reply = await mcp_session.call_tool(name, args)
        assert reply.isError, (name, reply.content)
        payload = json.loads(reply.content[0].text)
        assert payload == {
            "error": "db_error",
            "message": f"Database error during {name}: {expected_exc}",
        }
        assert str(path) not in reply.content[0].text
        logged = caplog.text.lower()
        if failure == "future":
            assert "unsupported host schema version" in logged
        elif failure == "corrupt":
            assert "not a database" in logged
        else:
            assert "unsafe" in logged or "non-regular" in logged
        assert path.read_bytes() == before


def test_host_info_validates_all_roots_and_checks_boot(tmp_path, monkeypatch):
    state = {"heartbeat_at": db.utc_now_iso(), "quarantined_workspaces": []}
    for raw in (None, str(tmp_path), [str(tmp_path), "relative"], [f"{tmp_path}\t"]):
        db.write_host_state({**state, "allowed_roots": raw})
        info, error = mcp_server._get_host_info_sync(str(tmp_path), False)
        assert not error and info["allowed_roots_invalid"] and info["cwd_allowed_unknown"]
        assert "allowed_roots" not in info and "cwd_allowed" not in info
    db.write_host_state({**state, "allowed_roots": [f" {tmp_path} "]})
    info, _ = mcp_server._get_host_info_sync(str(tmp_path), False)
    assert info["allowed_roots"] == [str(tmp_path)] and info["cwd_allowed"]
    monkeypatch.setattr("gemini_subagent.mcp_common.system_boot_epoch", lambda: time.time() + 10)
    info, _ = mcp_server._get_host_info_sync(str(tmp_path), False)
    assert not info["worker_alive"] and info["cwd_allowed_unknown"]


@pytest.mark.anyio
async def test_mcp_results_and_errors(runner, tmp_path, mcp_session):
    async def call(name, args, error=None):
        result = await mcp_session.call_tool(name, args)
        assert result.isError is (error is not None)
        assert len(result.content) == 1
        data = json.loads(result.content[0].text)
        if error:
            assert data["error"] == error
        return data

    empty = await mcp_session.call_tool("list_tasks", {})
    assert not empty.isError and empty.content == []
    info = await call("get_host_info", {"cwd": str(tmp_path)})
    assert info["worker_alive"] and info["version_compatible"] and info["cwd_allowed"]
    assert (info["default_wait_seconds"], info["max_wait_seconds"]) == (15, 17)
    for name in ("get_task_status", "read_task_output", "cancel_task"):
        await call(name, {"task_id": "task_1_deadbeef"}, "task_not_found")
    args = {"command": "echo 好", "cwd": str(tmp_path), "request_id": "proto", "wait_seconds": 6}
    await call("run_host_command", {**args, "cwd": "relative"}, "invalid_parameters")
    await call("list_tasks", {"cwd": "bad\npath"}, "invalid_parameters")
    await call("get_host_info", {"cwd": "relative"}, "invalid_parameters")
    ok = await call("run_host_command", args)
    assert ok["status"] == "done" and ok["exit_code"] == 0
    key = {"task_id": ok["task_id"]}
    assert (await call("run_host_command", args))["deduplicated"]
    conflict = await call("run_host_command", {**args, "command": "false"}, "request_id_conflict")
    assert conflict["existing_task_id"] == ok["task_id"]
    assert (await call("read_task_output", key))["content"] == "1:0 好\n"
    assert (await call("get_task_status", key))["found"]
    assert not (await call("cancel_task", key))["cancelled"]
    failed = await call("run_host_command", {**args, "request_id": "fail", "command": "exit 7"})
    assert failed["status"] == "failed" and failed["exit_code"] == 7
    listed = await mcp_session.call_tool("list_tasks", {"cwd": str(tmp_path)})
    assert not listed.isError
    assert {json.loads(block.text)["task_id"] for block in listed.content} == {ok["task_id"], failed["task_id"]}


@pytest.mark.parametrize("configured, expected", [(None, 2000), ("3400", 3400)])
def test_mcp_single_status_read_uses_full_busy_timeout(tmp_path, monkeypatch, configured, expected):
    if configured is not None:
        monkeypatch.setenv("GEMINI_BUS_MCP_DB_BUSY_TIMEOUT_MS", configured)
    task, _ = db.enqueue_command("true", str(tmp_path), request_id="repeat")
    get_task = db.get_task
    budgets = []

    def record_budget(tid):
        budgets.append(db._current_busy_timeout_ms())
        return get_task(tid)

    monkeypatch.setattr(db, "get_task", record_budget)
    mcp_call(mcp_server.get_task_status, task["id"], wait_seconds=0)
    assert budgets == [expected]
    for wait in (0, 1):
        if wait:
            db.cancel_task(task["id"])
        budgets.clear()
        result = mcp_call(mcp_server.run_host_command, "true", str(tmp_path), request_id="repeat", wait_seconds=wait)
        assert result["deduplicated"]
        assert budgets == [expected]


def test_mcp_busy_before_and_after_enqueue(tmp_path, monkeypatch):
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "get_task", locked)
    payload = mcp_call(mcp_server.run_host_command, "true", str(tmp_path), wait_seconds=1)
    assert payload["accepted"] and payload["poll_error"] == "db_busy"
    assert db.list_tasks()[0]["id"] == payload["task_id"]
    monkeypatch.setattr(db, "enqueue_command", locked)
    rejected = mcp_call(mcp_server.run_host_command, "true", str(tmp_path), error=True)
    assert rejected["retryable"]


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_readonly_refuses_unsafe_wal_and_journal(bus, tmp_path, suffix, kind):
    db.init_db()
    target = tmp_path / "outside"
    target.write_text("secret")
    sidecar = Path(str(db.get_db_path()) + suffix)
    sidecar.unlink(missing_ok=True)
    if kind == "symlink":
        sidecar.symlink_to(target)
    elif kind == "directory":
        sidecar.mkdir()
    else:
        os.mkfifo(sidecar)
    assert db.query_workspace_host_activity(str(tmp_path), busy_timeout_ms=100) == UNAVAILABLE
    with pytest.raises(OSError):
        db.connect_db_readonly()


def test_symlinked_bus_dir_rejected_everywhere(tmp_path, monkeypatch):
    real_bus = tmp_path / "real-bus"
    db.init_db(real_bus)
    db.write_host_state({"worker_pid": 1}, bus_dir=real_bus)
    sym_bus = tmp_path / "sym-bus"
    sym_bus.symlink_to(real_bus)

    assert db.get_bus_dir(sym_bus) == sym_bus
    monkeypatch.setenv("GEMINI_BUS_DIR", str(sym_bus))
    assert db.get_bus_dir() == sym_bus

    with pytest.raises(OSError):
        db.init_db(sym_bus)
    with pytest.raises(OSError):
        db.connect_db(sym_bus)
    with pytest.raises(OSError):
        db.connect_db_readonly(sym_bus)
    with pytest.raises(OSError):
        worker.acquire_worker_lock(sym_bus)
    assert db.read_host_state(sym_bus) is None
    assert db.query_workspace_host_activity(str(tmp_path), bus_dir=sym_bus) == UNAVAILABLE


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_readonly_snapshot_copy_toctou_symlink_and_fifo_no_hang(bus, tmp_path, monkeypatch, kind):
    path = db.init_db()
    target = tmp_path / "secret"
    target.write_text("do-not-read")
    original_open = os.open

    def swap_before_open(name, flags, *args, **kwargs):
        if name == path.name and kwargs.get("dir_fd") is not None:
            assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK
            path.rename(bus / "original.db")
            if kind == "symlink":
                path.symlink_to(target)
            else:
                os.mkfifo(path)
        return original_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "open", swap_before_open)
    started = time.monotonic()
    with pytest.raises(OSError):
        db.connect_db_readonly()
    assert time.monotonic() - started < 1.0
    assert target.read_text() == "do-not-read"


def test_readonly_snapshot_deadline_contextvar_and_real_wal_contention(bus, tmp_path, monkeypatch):
    from gemini_subagent.mcp_common import is_db_busy_error

    db.init_db()
    journal = Path(str(db.get_db_path()) + "-journal")
    journal.write_bytes(b"active-journal-bytes")

    # 1. ContextVar db_busy_timeout bounds connect_db_readonly instead of waiting 5000ms.
    fake_now = [0.0]
    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: fake_now[0])
        patch.setattr(time, "sleep", lambda secs: fake_now.__setitem__(0, fake_now[0] + max(0.0, secs)))
        with db.db_busy_timeout(120):
            with pytest.raises(sqlite3.OperationalError) as exc_info:
                db.connect_db_readonly()
    assert is_db_busy_error(exc_info.value)
    assert fake_now[0] == pytest.approx(0.12)

    # 2. Retry loop honors busy_timeout_ms > 250ms (old ~250ms cap would fail here).
    fake_now[0] = 0.0

    def advance_and_clear_journal(secs):
        fake_now[0] += max(0.0, secs)
        if fake_now[0] >= 0.32:
            journal.unlink(missing_ok=True)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(time, "monotonic", lambda: fake_now[0])
            patch.setattr(time, "sleep", advance_and_clear_journal)
            activity = db.query_workspace_host_activity(str(tmp_path), busy_timeout_ms=1000)
        assert activity["available"]
        assert 0.32 <= fake_now[0] < 1.0
    finally:
        journal.unlink(missing_ok=True)

    # 3. Real concurrent WAL writes while taking read-only snapshots.
    stop = threading.Event()
    wrote = threading.Event()
    errors: list[Exception] = []

    def writer_loop():
        try:
            idx = 0
            with closing(db.connect_db()):  # Keep the WAL open between commits.
                while not stop.is_set():
                    db.enqueue_command(f"echo wal-{idx}", str(tmp_path))
                    wrote.set()
                    idx += 1
                    stop.wait(0.005)
        except Exception as exc:
            errors.append(exc)

    wt = threading.Thread(target=writer_loop, daemon=True)
    wt.start()
    try:
        assert wrote.wait(timeout=5)
        for _ in range(8):
            res = db.query_workspace_host_activity(str(tmp_path), busy_timeout_ms=1000)
            if res["available"] and res["active"]:
                break
        else:
            pytest.fail("No snapshot succeeded during WAL writes")
        # Bound the successful snapshot by two commits, one on each side.
        wrote.clear()
        assert wrote.wait(timeout=5)
    finally:
        stop.set()
        wt.join(timeout=5)
    assert not wt.is_alive() and not errors


def test_multiprocess_readonly_snapshots_during_wal_checkpoints(bus, tmp_path, monkeypatch):
    task, _ = db.enqueue_command("0", str(tmp_path), workspace_key=str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1] / "src"))
    common = """
import sqlite3, sys, time
from contextlib import closing
from pathlib import Path
from gemini_subagent.host import db

root, task_id = Path(sys.argv[1]), sys.argv[2]
"""
    writer_code = common + """
with closing(db.connect_db()) as conn:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.execute("PRAGMA wal_autocheckpoint=0")
    version = 0
    while not (root / "stop").exists():
        version += 1
        conn.execute("UPDATE tasks SET prompt=? WHERE id=?", (str(version), task_id))
        if version % 4 == 0:
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert not busy
        if version == 4:
            (root / "writing").touch()
        time.sleep(0.003)
    print(version)
"""
    reader_code = common + """
def snapshot():
    activity = db.query_workspace_host_activity(str(root), busy_timeout_ms=2000)
    assert activity["available"] and [item["task_id"] for item in activity["active"]] == [task_id]
    preview = int(activity["active"][0]["command_preview"])
    with closing(db.connect_db_readonly()) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        version = int(conn.execute("SELECT prompt FROM tasks WHERE id=?", (task_id,)).fetchone()[0])
        assert version >= preview
        try:
            conn.execute("DELETE FROM tasks")
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_READONLY
        else:
            raise AssertionError("read-only snapshot accepted a write")
    return version

initial = snapshot()
assert initial == 0
(root / sys.argv[3]).touch()
while not (root / "writing").exists():
    time.sleep(0.005)
first = last = snapshot()
reads = 1
while reads < 8 or last < first + 4:
    current = snapshot()
    assert current >= last
    last = current
    reads += 1
"""
    children = []

    def start(code, *args):
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path), task["id"], *args], stdout=subprocess.PIPE, text=True
        )
        children.append(proc)
        return proc

    before = dir_snapshot(bus)
    with closing(db.connect_db_readonly()) as conn:
        original = dict(conn.execute("SELECT * FROM tasks").fetchone())
    try:
        # Both readers must finish a read-only pass before the writer changes any files.
        markers = ["reader-1", "reader-2"]
        readers = [start(reader_code, name) for name in markers]
        wait_until(lambda: all((tmp_path / name).exists() for name in markers))
        assert dir_snapshot(bus) == before
        writer = start(writer_code)
        for reader in readers:
            assert reader.wait(timeout=15) == 0
        (tmp_path / "stop").touch()
        version, _ = writer.communicate(timeout=5)
        assert writer.returncode == 0 and int(version) >= 8
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate()

    after = dir_snapshot(bus)
    assert after.keys() == before.keys()
    assert after["bus.db"][0] == before["bus.db"][0]
    with closing(db.connect_db_readonly()) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert [dict(row) for row in conn.execute("SELECT * FROM tasks")] == [{**original, "prompt": version.strip()}]
    assert dir_snapshot(bus) == after


def test_activity_since_iso_formats_no_leak_and_running_priority(tmp_path):
    db.init_db()
    root = str(tmp_path / "repo")
    old = "2026-01-01T00:00:00.000+00:00"

    def at_s(sec):
        return f"2026-01-02T00:00:{sec:02d}.000+00:00"

    rows = [
        ("done_exact", "shell", "echo ok", root, root, "done", at_s(0), at_s(0), at_s(1), 0),
        ("fail_ms", "shell", "false", root, root, "failed", "2026-01-02T00:00:00.600+00:00", at_s(1), at_s(2), 1),
        ("running_old", "shell", "sleep 99", root, root, "running", old, old, at_s(3), None),
    ]
    for i in range(6):
        rows.append((f"pending_{i}", "shell", f"echo p{i}", root, root, "pending", at_s(1), None, at_s(10 + i), None))

    with closing(db.connect_db()) as conn:
        conn.executemany(
            """INSERT INTO tasks(id, kind, prompt, cwd, workspace_key, status, created_at, started_at, updated_at,
                                 exit_code, log_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
            rows,
        )

        conn.execute("UPDATE tasks SET queue_expires_at = '2099-01-01' WHERE status = 'pending'")
    # ISO-8601 Z, microsecond, and non-UTC offset formats all match accurately.
    for since_variant in (
        "2026-01-02T00:00:00Z",
        "2026-01-02T08:00:00+08:00",
        "2026-01-02T00:00:00.000000+00:00",
    ):
        act = db.query_workspace_host_activity(root, since_iso=since_variant, max_active=5)
        assert act["available"]
        assert act["recent_completed_count"] == 2
        assert act["last_failure"]["task_id"] == "fail_ms"
        # Running task must never be evicted by >= max_active newer pending tasks.
        assert len(act["active"]) == 5
        assert act["active"][0]["task_id"] == "running_old"
        assert act["active"][0]["status"] == "running"
        assert act["latest_shell_at"] == at_s(15)

    # Microsecond cutoff after done_exact (00.000) but before fail_ms (00.600).
    mid = db.query_workspace_host_activity(root, since_iso="2026-01-02T00:00:00.500000+00:00", max_active=5)
    assert mid["recent_completed_count"] == 1
    assert mid["last_failure"]["task_id"] == "fail_ms"

    # Pre-since_iso active rows must NOT leak latest_shell_at < since_iso.
    future = db.query_workspace_host_activity(root, since_iso="2026-01-02T00:01:00Z", max_active=5)
    assert future["available"]
    assert future["active"][0]["task_id"] == "running_old"
    assert future["recent_completed_count"] == 0
    assert future["last_failure"] is None
    assert future["latest_shell_at"] is None

    # Malformed since_iso fails safely.
    assert db.query_workspace_host_activity(root, since_iso="not-a-timestamp") == UNAVAILABLE


def test_sanitization_whitespace_workspace_key_none_prompt_and_nul_cwd(tmp_path, monkeypatch):
    db.init_db()
    (tmp_path / "other").mkdir()
    monkeypatch.chdir(tmp_path / "other")
    cwd_now = os.getcwd()
    repo = str(tmp_path / "isolated-repo")
    Path(repo).mkdir()

    with pytest.raises(ValueError):
        db.canonicalize_cwd("")
    with pytest.raises(ValueError):
        db.canonicalize_cwd("   ")
    with pytest.raises(ValueError):
        db.canonicalize_cwd(f"{repo}\x00bad")

    assert not env.paths_overlap("   ", cwd_now)
    assert not env.paths_overlap(cwd_now, "   ")
    assert not env.paths_overlap("/tmp\x00a", "/tmp\x00a")
    assert not env.is_cwd_allowed(f"{repo}\x00bad", [str(tmp_path)])

    with pytest.raises(ValueError):
        db.enqueue_command("echo hi", repo, workspace_key="   ")
    with pytest.raises(ValueError):
        db.enqueue_command(None, repo)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        db.enqueue_command("echo hi", f"{repo}\x00bad")

    # Insert a task under os.getcwd() and a corrupt row under repo with NULL prompt and whitespace workspace_key.
    now = db.utc_now_iso()
    tid = "task_1700000000_deadbeef"
    with closing(db.connect_db()) as conn:
        conn.execute(
            """INSERT INTO tasks(id, kind, prompt, cwd, workspace_key, status, created_at, updated_at, log_path)
               VALUES ('in_cwd', 'shell', 'echo hostcwd', ?, ?, 'running', ?, ?, '')""",
            (cwd_now, cwd_now, now, now),
        )
        # Drop the NOT NULL constraint to mirror a migrated DB with a corrupt prompt.
        conn.execute("CREATE TABLE tasks_tmp AS SELECT * FROM tasks;")
        conn.execute("DROP TABLE tasks;")
        conn.execute("ALTER TABLE tasks_tmp RENAME TO tasks;")
        conn.execute(
            """INSERT INTO tasks(id, kind, prompt, cwd, workspace_key, status, created_at, updated_at, log_path)
               VALUES (?, 'shell', NULL, ?, '   ', 'running', ?, ?, '')""",
            (tid, repo, now, now),
        )

    # Whitespace workspace_key argument and row must fall back to repo, NOT os.getcwd().
    act = db.query_workspace_host_activity(repo, workspace_key="   ")
    assert act["available"]
    assert [item["task_id"] for item in act["active"]] == [tid]
    assert act["active"][0]["command_preview"] == ""

    # NUL byte in cwd must return UNAVAILABLE cleanly (even if workspace_key is set).
    assert db.query_workspace_host_activity(f"{repo}\x00x") == UNAVAILABLE
    assert db.query_workspace_host_activity(f"{repo}\x00x", workspace_key=repo) == UNAVAILABLE

    # Worker execute_task rejects corrupt row with None prompt safely without crashing.
    bad_task = db.get_task(tid)
    assert bad_task["status"] == "running" and bad_task["prompt"] is None
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned corrupt task"))
    w = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=db.get_bus_dir(), skip_shell_probe=True, notify=False))
    w.execute_task(bad_task)
    failed = db.get_task(tid)
    assert failed["status"] == "failed" and failed["exit_code"] == -4
    assert "missing or empty command" in failed["summary"]


def test_worker_survives_transient_sqlite_busy_during_execution(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    sentinel = tmp_path / "sqlite-recovered"
    command = f"until [ -f {sentinel.name} ]; do sleep 0.02; done; echo survived-busy"
    task, _ = db.enqueue_command(command, str(tmp_path), workspace_key=str(tmp_path), timeout_seconds=10)
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None and claimed["id"] == task["id"]

    real_set_pid = db.set_task_pid
    pid_calls = {"n": 0}

    def flaky_set_pid(task_id, pid, bus_dir=None):
        pid_calls["n"] += 1
        if pid_calls["n"] <= 3:
            raise sqlite3.OperationalError("database is locked")
        result = real_set_pid(task_id, pid, bus_dir=bus_dir)
        sentinel.touch()
        return result

    monkeypatch.setattr(db, "set_task_pid", flaky_set_pid)

    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path)], skip_shell_probe=True, notify=False)
    )
    instance.execute_task(claimed)
    finished = db.get_task(task["id"], bus_dir=bus)
    assert finished is not None
    assert finished["status"] == "done"
    assert finished["exit_code"] == 0
    assert "survived-busy" in output.read_output(task["id"])["content"]
    assert pid_calls["n"] >= 4


def test_worker_skips_stdout_close_while_reader_alive(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    task, _ = db.enqueue_command("echo race-check", str(tmp_path), workspace_key=str(tmp_path))
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None

    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path)], skip_shell_probe=True, notify=False)
    )
    reader_started = threading.Event()
    release_reader = threading.Event()
    reader_exited = threading.Event()
    stdout_ref: list[object] = []

    def slow_drain(proc, writer, stop_reading):
        stdout_ref.append(proc.stdout)
        reader_started.set()
        try:
            release_reader.wait()
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            reader_exited.set()

    # Keep reader alive past execute_task's join by making Thread.join return immediately once.
    real_join = threading.Thread.join

    def fast_join(self, timeout=None):
        if getattr(self, "_target", None) is slow_drain:
            assert timeout == 2.5
            assert reader_started.wait(timeout=5)
            return
        return real_join(self, timeout=timeout)

    monkeypatch.setattr(instance, "_drain_stream", slow_drain)
    monkeypatch.setattr(threading.Thread, "join", fast_join)

    try:
        instance.execute_task(claimed)
        assert reader_started.is_set()
        # execute_task must NOT have closed proc.stdout while reader is still alive.
        assert not stdout_ref[0].closed
    finally:
        release_reader.set()
    assert reader_exited.wait(timeout=3.0)
    assert stdout_ref[0].closed


@pytest.mark.anyio
async def test_mcp_lone_surrogates_and_none_to_contract(tmp_path, mcp_session):
    from typing import Annotated

    from pydantic import TypeAdapter

    from gemini_subagent.mcp_common import dumps_utf8, none_to

    # dumps_utf8 safely escapes lone surrogates into valid UTF-8 JSON.
    encoded = dumps_utf8({"bad": "\ud800"})
    encoded.encode("utf-8")
    assert json.loads(encoded) == {"bad": "\ud800"}

    # none_to coerces JSON null without emitting anyOf in schema.
    adapter = TypeAdapter(Annotated[int, none_to(7)])
    assert adapter.validate_python(None) == 7
    assert "anyOf" not in adapter.json_schema()

    bad = "\ud800"

    cases = [
        ("get_task_status", {"task_id": bad}),
        ("cancel_task", {"task_id": bad}),
        ("read_task_output", {"task_id": bad}),
        ("read_task_output", {"task_id": "task_1_deadbeef", "search": bad}),
        ("read_task_output", {"task_id": "task_1_deadbeef", "cursor": bad}),
        ("list_tasks", {"cwd": bad}),
        ("list_tasks", {"workspace": bad}),
        ("get_host_info", {"cwd": bad}),
        ("run_host_command", {"command": bad, "cwd": str(tmp_path)}),
        ("run_host_command", {"command": "echo ok", "cwd": f"{tmp_path}/{bad}"}),
        ("run_host_command", {"command": "echo ok", "cwd": str(tmp_path), "request_id": bad}),
    ]
    for name, args in cases:
        res = await mcp_session.call_tool(name, args)
        assert res.isError, f"{name}({args}) should fail with invalid_parameters"
        data = json.loads(res.content[0].text)
        assert data["error"] == "invalid_parameters", f"{name} returned {data}"


def test_find_matching_quarantine_ancestor_and_apfs_case(tmp_path, monkeypatch):
    repo = tmp_path / "MyRepo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    quarantined_sub = [{"workspace_key": str(sub), "task_id": "task_1_deadbeef", "pgid": 42}]
    quarantined_root = [{"workspace_key": str(repo), "task_id": "task_2_deadbeef", "pgid": 43}]

    # Ancestor query matches quarantined subdirectory (conservative exclusion).
    assert mcp_server._find_matching_quarantine(str(repo), quarantined_sub) == quarantined_sub[0]

    # Case-variant APFS query matches quarantined root on case-insensitive filesystems.
    lower_sub = tmp_path / "myrepo" / "sub"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "samefile", lambda a, b: str(a).casefold() == str(b).casefold())
    assert mcp_server._find_matching_quarantine(str(lower_sub), quarantined_root) == quarantined_root[0]


def test_cli_hints_use_current_doctor_and_unlock_commands(bus, tmp_path, monkeypatch):
    # CLI hint strings reference gemini-subagent, not gemini-bus.
    offline_hint = mcp_server._build_hint({"id": "task_1_deadbeef", "status": "pending", "cwd": str(tmp_path)}, None)
    assert offline_hint and "gemini-subagent doctor" in offline_hint and "gemini-bus" not in offline_hint

    db.init_db(bus)
    db.write_host_state({"heartbeat_at": db.utc_now_iso()}, bus_dir=bus)
    t, _ = db.enqueue_command("echo q", str(tmp_path), workspace_key=str(tmp_path))
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None
    db.set_task_pid(claimed["id"], 99999, bus_dir=bus)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    rec = db.recover_stale_tasks(bus_dir=bus)
    assert "gemini-subagent unlock" in rec[0]["summary"] and "gemini-bus unlock" not in rec[0]["summary"]
    q_hint = mcp_server._build_hint({"id": t["id"], "status": "pending", "cwd": str(tmp_path)}, None)
    assert q_hint and "gemini-subagent unlock" in q_hint and "gemini-bus unlock" not in q_hint


def test_worker_lock_rejects_fifos_and_symlinks(bus, tmp_path):
    # acquire_worker_lock rejects FIFO without hanging and rejects symlinks.
    db.init_db(bus)
    lock_path = db.get_worker_lock_path(bus)
    lock_path.unlink(missing_ok=True)
    os.mkfifo(lock_path)
    t0 = time.monotonic()
    with pytest.raises(OSError, match="non-regular"):
        worker.acquire_worker_lock(bus)
    assert time.monotonic() - t0 < 1.0
    lock_path.unlink()
    target = tmp_path / "lock-target"
    target.write_text("x")
    lock_path.symlink_to(target)
    with pytest.raises(OSError):
        worker.acquire_worker_lock(bus)
    lock_path.unlink()


def test_worker_refreshes_base_environment_without_shell(bus):
    # _refresh_env updates _exec_env and _env_meta atomically under _lock.
    w = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    w._refresh_env()
    assert w._env_meta["env_source"] == "base"


def test_worker_signal_handler_stops_without_logging_or_event_locks(bus, monkeypatch):
    captured_handlers: dict[int, object] = {}
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    monkeypatch.setattr(worker, "_configure_logging", lambda: None)
    monkeypatch.setattr(worker.signal, "signal", lambda sig, fn: captured_handlers.__setitem__(sig, fn))
    monkeypatch.setattr(worker, "HostCommandWorker", lambda: instance)
    monkeypatch.setattr(instance, "run_forever", lambda: None)
    log_records: list[object] = []

    class CaptureHandler(worker.logging.Handler):
        def emit(self, record):
            log_records.append(record)

    cap = CaptureHandler()
    worker.logger.addHandler(cap)
    try:
        worker.main()
        with monkeypatch.context() as patch:
            patch.setattr(threading.Event, "set", lambda self: pytest.fail("signal handler acquired an Event lock"))
            for sig in (worker.signal.SIGINT, worker.signal.SIGTERM):
                captured_handlers[sig](sig, None)
                assert instance._shutdown_requested
        assert log_records == []
        assert not instance._wake.is_set()
        instance.stop()
        assert instance._wake.is_set()
    finally:
        worker.logger.removeHandler(cap)


def test_worker_prunes_at_boot_and_retries_after_failure(bus, monkeypatch):
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    calls = []

    def prune(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return {"deleted_tasks": 0}

    monkeypatch.setattr(worker.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(db, "prune_tasks", prune)
    instance._prune_if_needed()
    instance._prune_if_needed()
    instance._prune_if_needed()
    assert len(calls) == 2 and instance._last_prune_ts == 5.0


@pytest.mark.parametrize("previous", [None, "bad", [{}], [{"workspace_key": "bad\nkey"}]])
def test_host_state_retries_unknown_quarantine_on_next_tick(bus, tmp_path, monkeypatch, previous):
    quarantine(tmp_path)
    if previous is not None:
        db.write_host_state({"quarantined_workspaces": previous})
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, heartbeat_interval=20))
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)

    def locked(**kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "list_quarantined_workspaces", locked)
        instance._write_host_state(force=True)
        assert db.read_host_state()["quarantined_workspaces"] is None
        assert instance._last_quarantined_workspaces is None
    instance._write_host_state()
    assert db.read_host_state()["quarantined_workspaces"] == db.list_quarantined_workspaces()
    assert instance._last_heartbeat_ts == 5.0


@pytest.mark.parametrize("changed", [False, True])
def test_host_state_retries_failed_publication_before_heartbeat(bus, tmp_path, monkeypatch, changed):
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)
    instance._write_host_state(force=True, quarantined=[])
    snapshot = [{"workspace_key": str(tmp_path)}] if changed else []
    instance._running_task_ids.add("task_1_deadbeef")

    def unavailable(*args, **kwargs):
        raise OSError("temporarily unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(db, "write_host_state", unavailable)
        instance._write_host_state(force=not changed, quarantined=snapshot)
    assert instance._host_state_write_failures == 1
    assert instance._last_quarantined_workspaces == []
    assert db.read_host_state()["active_tasks"] == 0
    instance._write_host_state(quarantined=snapshot)
    state = db.read_host_state()
    assert state["quarantined_workspaces"] == snapshot == instance._last_quarantined_workspaces
    assert state["active_tasks"] == 1 and instance._host_state_write_failures == 0


def test_host_state_retains_quarantine_during_db_errors(bus, tmp_path, monkeypatch):
    quarantine(tmp_path)
    expected = db.list_quarantined_workspaces()
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus))
    instance._write_host_state(force=True)
    assert db.read_host_state()["quarantined_workspaces"] == expected
    budgets = []

    def locked(**kwargs):
        budgets.append(db._current_busy_timeout_ms())
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "list_quarantined_workspaces", locked)
        # A fresh worker must preserve the previous worker's snapshot.
        worker.HostCommandWorker(worker.WorkerConfig(bus))._write_host_state(force=True)
        assert db.read_host_state()["quarantined_workspaces"] == expected
        db.write_host_state({})
        with db.db_busy_timeout(3200):
            instance._write_host_state(force=True)
            assert db._current_busy_timeout_ms() == 3200
        assert db.read_host_state()["quarantined_workspaces"] == expected
        assert budgets == [worker.HOST_STATE_BUSY_TIMEOUT_MS] * 2
    db.unlock_workspace(unlock_all=True)
    instance._write_host_state(force=True)
    assert db.read_host_state()["quarantined_workspaces"] == []


def test_worker_tuning_fallbacks_and_allowed_roots(bus, monkeypatch, caplog):
    invalid = {
        "GEMINI_BUS_POLL_INTERVAL": "NaN",
        "GEMINI_BUS_MAX_WORKERS": "",
        "GEMINI_BUS_MAX_WORKSPACE_PROBES_PER_TICK": "many",
        "GEMINI_BUS_TASK_TIMEOUT": "1.5",
        "GEMINI_BUS_QUEUE_TTL": "bad",
        "GEMINI_BUS_MAX_LOG_BYTES": " ",
        "GEMINI_BUS_NOTIFY_MIN_SECONDS": "-inf",
        "GEMINI_BUS_HEARTBEAT_INTERVAL": "Inf",
        "GEMINI_BUS_RETENTION_DAYS": "none",
        "GEMINI_BUS_RETENTION_MIN": "NaN",
    }
    monkeypatch.delenv("GEMINI_BUS_ALLOWED_ROOTS", raising=False)
    for name, value in invalid.items():
        monkeypatch.setenv(name, value)
    config = worker.WorkerConfig.from_env()
    defaults = worker.WorkerConfig(bus)
    for name in invalid:
        field = name.removeprefix("GEMINI_BUS_").lower()
        assert getattr(config, field) == getattr(defaults, field)
        assert f"Invalid {name}=" in caplog.text

    monkeypatch.setenv("GEMINI_BUS_POLL_INTERVAL", "0.001")
    monkeypatch.setenv("GEMINI_BUS_MAX_WORKERS", "0")
    monkeypatch.setenv("GEMINI_BUS_MAX_LOG_BYTES", "2048")
    config = worker.WorkerConfig.from_env()
    assert (config.poll_interval, config.max_workers, config.max_log_bytes) == (0.05, 1, 2048)
    monkeypatch.setenv("GEMINI_BUS_ALLOWED_ROOTS", "relative/only")
    with pytest.raises(ValueError, match="no valid absolute paths"):
        worker.WorkerConfig.from_env()


def test_notification_passes_literal_argv(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args))
    message = '--"\\\r\n'.ljust(179, "长") + "\\discard"
    worker.send_notification('a"b\\c\rd\ne', message)
    assert calls == [[
        "/usr/bin/osascript", "-e", "on run argv",
        "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
        "-e", "end run", "--", '--"\\  '.ljust(179, "长") + "\\", 'a"b\\c d e',
    ]]


def test_execution_env_and_allowed_root_boundaries(tmp_path):
    polluted = dict.fromkeys(env.POLLUTING_ENV_VARS, "unsafe")
    base = {**polluted, "HOME": str(tmp_path), "PATH": "/usr/bin:/base"}
    probed = {**polluted, "HOME": "/override", "PATH": "/probe:/usr/bin", "SECRET": "ignored", "GOPATH": "/go"}
    clean = env.build_execution_env(base, probed)
    assert not set(env.POLLUTING_ENV_VARS).intersection(clean)
    assert "BASH_ENV" not in clean and "SECRET" not in clean
    assert clean["HOME"] == str(tmp_path) and clean["GOPATH"] == "/go"
    path = clean["PATH"].split(os.pathsep)
    assert path[0] == "/probe" and path.index("/base") < path.index("/usr/bin")
    assert len(path) == len(set(path))

    allowed = tmp_path / "allowed"
    outside = tmp_path / "allowed-other"
    (allowed / "src").mkdir(parents=True)
    outside.mkdir()
    (allowed / "escape").symlink_to(outside)
    roots = [str(allowed)]
    assert env.is_cwd_allowed(str(allowed / "src"), roots)
    assert not env.is_cwd_allowed(str(outside), roots)
    assert not env.is_cwd_allowed(str(allowed / "escape"), roots)


@pytest.mark.parametrize("cwd", [None, 42, "", "  ", "bad\x00path", "bad\npath", "path\t"])
def test_probe_rejects_invalid_cwd_before_git(cwd, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("git invoked for invalid cwd"))
    assert env.probe_workspace_key(cwd) == env.WorkspaceProbeResult("", "probe_failed", "invalid cwd")


def test_probe_rejects_controls_in_resolved_cwd_and_git_root(tmp_path, monkeypatch):
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "bad\npath")
    assert env.probe_workspace_key(str(alias)) == env.WorkspaceProbeResult("", "probe_failed", "invalid cwd")
    monkeypatch.setattr(env.shutil, "which", lambda *a, **kw: "git")
    result = SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: result)
    for top in (str(alias), "bad\x00root", "bad\nroot", "root\n"):
        result.stdout = top + "\n"
        probe = env.probe_workspace_key(str(tmp_path))
        assert probe.status == "probe_failed" and probe.workspace_key == str(tmp_path)


def test_probe_distinct_worktree_without_git_overrides(tmp_path, monkeypatch):
    repo, linked = tmp_path / "repo", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "worktree", "add", "-q", "--orphan", str(linked)], cwd=repo, check=True)
    (linked / "src").mkdir()
    run = subprocess.run
    for key in env._GIT_OVERRIDE_VARS:
        monkeypatch.setenv(key, str(repo / ".git"))

    def check_probe(*args, **kwargs):
        assert not set(env._GIT_OVERRIDE_VARS).intersection(kwargs["env"])
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_probe)
    assert env.probe_workspace_key(str(repo)) == env.WorkspaceProbeResult(str(repo), "git_root")
    assert env.probe_workspace_key(str(linked / "src")) == env.WorkspaceProbeResult(str(linked), "git_root")
    failure = env.probe_workspace_key(str(linked), env_path=str(tmp_path / "empty"))
    assert failure.status == "probe_failed" and failure.workspace_key == str(linked)
    assert "not found" in failure.reason


def test_worker_security_controls_ttl_env_and_wait_clamping(bus, tmp_path, monkeypatch):
    assert env.parse_allowed_roots(None) == []
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "bad\nroot")
    for raw in (
        "", "   ", "relative/only:another/rel", f"{tmp_path}:relative", f"{tmp_path}:",
        f"{tmp_path}\t", f"{tmp_path}\ud800", str(link),
    ):
        with pytest.raises(ValueError, match="no valid absolute paths"):
            env.parse_allowed_roots(raw)
    assert env.parse_allowed_roots(f"{tmp_path}:{tmp_path}") == [str(tmp_path)]

    # probe_login_shell_env handles valid shell and failing shell cleanly.
    probed, degraded, reason = env.probe_login_shell_env(shell="/bin/sh", timeout=2.0)
    assert not degraded and reason is None and isinstance(probed, dict)
    probed_bad, degraded_bad, reason_bad = env.probe_login_shell_env(shell="/nonexistent/shell", timeout=0.5)
    assert probed_bad == {} and degraded_bad and reason_bad

    # GEMINI_BUS_MAX_WAIT_SECONDS / GEMINI_BUS_DEFAULT_WAIT_SECONDS clamping.
    monkeypatch.setenv("GEMINI_BUS_MAX_WAIT_SECONDS", "5")
    assert mcp_server._max_wait_seconds() == 15
    monkeypatch.setenv("GEMINI_BUS_MAX_WAIT_SECONDS", "999")
    assert mcp_server._max_wait_seconds() == 120
    monkeypatch.setenv("GEMINI_BUS_DEFAULT_WAIT_SECONDS", "500")
    assert mcp_server._default_wait_seconds() == 120

    # allow_host_commands=False rejects without spawning.
    db.init_db(bus)
    t1, _ = db.enqueue_command("echo forbidden", str(tmp_path), workspace_key=str(tmp_path))
    c1 = db.claim_next_task(bus_dir=bus)
    assert c1 is not None
    w_disabled = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allow_host_commands=False, skip_shell_probe=True, notify=False)
    )
    w_disabled.execute_task(c1)
    r1 = db.get_task(t1["id"], bus_dir=bus)
    assert r1["status"] == "failed" and r1["exit_code"] == -3

    # allowed_roots denial rejects outside root.
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    t2, _ = db.enqueue_command("echo outside", str(outside), workspace_key=str(outside))
    c2 = db.claim_next_task(bus_dir=bus)
    assert c2 is not None
    w_roots = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(allowed)], skip_shell_probe=True, notify=False)
    )
    w_roots.execute_task(c2)
    r2 = db.get_task(t2["id"], bus_dir=bus)
    assert r2["status"] == "failed" and r2["exit_code"] == -3

    # queue_ttl expiry cancels stale pending tasks.
    t3, _ = db.enqueue_command("echo stale", str(allowed), queue_ttl_seconds=1, workspace_key=str(allowed))
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET queue_expires_at = '2020-01-01T00:00:00.000+00:00' WHERE id = ?;", (t3["id"],))
    assert db.expire_queued_tasks(bus_dir=bus) == 1
    assert db.get_task(t3["id"], bus_dir=bus)["status"] == "cancelled"


@pytest.mark.parametrize("failures", [2, 5])
def test_completion_retries_are_bounded_and_release_workspace(bus, tmp_path, monkeypatch, caplog, failures):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    instance._busy_workspaces.add(cwd)
    complete = db.complete_task
    budgets = []

    def transient_busy(**kwargs):
        assert cwd in instance._busy_workspaces
        budgets.append(db._current_busy_timeout_ms())
        if len(budgets) <= failures:
            raise sqlite3.OperationalError("database is locked")
        return complete(**kwargs)

    assert len(worker.COMPLETE_RETRY_DELAYS) == 4
    monkeypatch.setattr(worker, "COMPLETE_RETRY_DELAYS", (0, 0, 0, 0))
    monkeypatch.setattr(db, "complete_task", transient_busy)
    instance.execute_task(db.claim_next_task())
    assert budgets == [worker.COMPLETE_RETRY_BUSY_TIMEOUT_MS] * min(failures + 1, 5)
    assert cwd not in instance._busy_workspaces
    state = db.read_host_state()
    if failures == 5:
        assert state["degraded"] is True and state["pending_completions"] == 1
        assert "database is locked" in state["last_persistence_error"]
        info, err = mcp_server._get_host_info_sync("", False)
        assert not err and info["degraded"] is True and info["pending_completions"] == 1
        assert "database is locked" in info["last_persistence_error"]
        assert "after 5 attempts" in caplog.text and task["id"] in caplog.text
        assert db.get_task(task["id"])["status"] == "running"
        # Once SQLite recovers, the next worker tick flushes the queued completion idempotently.
        monkeypatch.setattr(db, "complete_task", complete)
        with ThreadPoolExecutor(max_workers=1) as pool:
            instance._tick(pool)
        assert db.get_task(task["id"])["status"] == "done"
        recovered_state = db.read_host_state()
        assert recovered_state["degraded"] is False and recovered_state["pending_completions"] == 0
        assert "last_persistence_error" not in recovered_state
    else:
        assert state["degraded"] is False and state["pending_completions"] == 0
        assert "last_persistence_error" not in state
        assert db.get_task(task["id"])["status"] == "done"


def test_deferred_completion_drops_conflict_and_bounds_queue(bus, tmp_path):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    claimed = db.claim_next_task()
    assert claimed is not None
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    instance._queue_pending_completion(
        task["id"],
        {"status": "done", "exit_code": 0, "summary": "ok"},
        "database is locked",
    )
    # If recovery already marked the task interrupted, flush sees conflict and clears degraded state.
    assert db.recover_stale_tasks()[0]["task_id"] == task["id"]
    assert instance._flush_pending_completions() is True
    assert not instance._pending_completions and instance._last_persistence_error is None

    # Bounded queue evicts oldest entries at MAX_PENDING_COMPLETIONS.
    for idx in range(worker.MAX_PENDING_COMPLETIONS + 3):
        instance._queue_pending_completion(f"task_{idx}_deadbeef", {"status": "done", "exit_code": 0, "summary": ""}, "err")
    assert len(instance._pending_completions) == worker.MAX_PENDING_COMPLETIONS
    assert "task_0_deadbeef" not in instance._pending_completions
    assert f"task_{worker.MAX_PENDING_COMPLETIONS + 2}_deadbeef" in instance._pending_completions


@pytest.mark.parametrize("still_busy", [False, True])
def test_worker_stop_flushes_last_deferred_completion(bus, tmp_path, monkeypatch, still_busy):
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, skip_shell_probe=True, notify=False))
    task, _ = db.enqueue_command("echo finished", str(tmp_path))
    tick, complete = instance._tick, db.complete_task
    attempts = []

    def busy_then_retry(**kwargs):
        attempts.append(kwargs["task_id"])
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        if still_busy:
            raise sqlite3.OperationalError("database is busy")
        return complete(**kwargs)

    def dispatch_and_drain(executor):
        # Ensure the last future has exited before the loop can run another ordinary tick.
        try:
            delay = tick(executor)
        finally:
            instance.stop()
        wait_until(lambda: not instance._active_futures)
        return delay

    monkeypatch.setattr(worker, "COMPLETE_RETRY_DELAYS", ())
    monkeypatch.setattr(db, "complete_task", busy_then_retry)
    monkeypatch.setattr(instance, "_tick", dispatch_and_drain)
    instance.run_forever()
    assert attempts == [task["id"], task["id"]]
    assert db.get_task(task["id"])["status"] == ("running" if still_busy else "done")
    state = db.read_host_state()
    assert state["active_tasks"] == 0 and state["degraded"] is still_busy
    assert state["pending_completions"] == len(instance._pending_completions) == int(still_busy)
    assert state.get("last_persistence_error") == ("database is busy" if still_busy else None)


@pytest.mark.parametrize("survivor", ["leader", "grandchild", "background"])
def test_worker_quarantines_surviving_process_group(bus, tmp_path, monkeypatch, survivor):
    cwd = str(tmp_path)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    claimed = db.claim_next_task()
    tid = task["id"]
    following, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    instance._busy_workspaces.add(cwd)
    instance._write_host_state(force=True, quarantined=[])
    proc = SimpleNamespace(pid=4242, stdout=None, returncode=0 if survivor == "background" else None)
    proc.poll = lambda: proc.returncode
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: proc)
    signals = []

    def killpg(pgid, sig):
        assert pgid == proc.pid
        signals.append(sig)
        if sig == worker.signal.SIGTERM and survivor == "grandchild":
            proc.returncode = -15
        if sig == 0 and survivor == "leader":
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(worker, "_leader_exited_no_reap", lambda proc: proc.returncode is not None)
    if survivor != "background":
        # Request cancellation only after the prelaunch check.
        cancel_event = threading.Event()
        instance._cancel_events[tid] = cancel_event
        persist_pid = db.set_task_pid

        def cancel_after_pid(*args, **kwargs):
            persist_pid(*args, **kwargs)
            cancel_event.set()

        monkeypatch.setattr(db, "set_task_pid", cancel_after_pid)
    now = [0.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(worker.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    release = instance._release_workspace_locked

    def check_release(key, task_id):
        assert key in instance._busy_workspaces and key in instance._quarantine_conservative_workspaces
        release(key, task_id)

    monkeypatch.setattr(instance, "_release_workspace_locked", check_release)
    instance.execute_task(claimed)
    assert worker.signal.SIGKILL in signals
    assert cwd not in instance._busy_workspaces
    completed = db.get_task(tid)
    assert completed["status"] == ("done" if survivor == "background" else "cancelled")
    assert "quarantined" in completed["summary"] and "quarantined" in db.derive_log_path(tid).read_text()
    rows = db.list_quarantined_workspaces()
    assert len(rows) == 1 and rows[0]["workspace_key"] == cwd
    assert rows[0]["pgid"] == proc.pid and rows[0]["task_id"] == tid
    assert db.read_host_state()["quarantined_workspaces"] == rows
    # A poll that began before completion must not undo the new exclusion or publish stale state.
    instance._sync_quarantine_workspace_probes([])
    instance._write_host_state(force=True, quarantined=[])
    assert cwd in instance._quarantine_conservative_workspaces
    assert db.read_host_state()["quarantined_workspaces"] == rows
    with ThreadPoolExecutor() as pool:
        assert instance._poll_and_dispatch(pool, quarantined=[]) == 0
    assert db.claim_next_task(quarantined=[]) is None
    assert db.get_task(following["id"])["status"] == "pending"


def test_quarantine_write_retries_before_completion(bus, tmp_path, monkeypatch):
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd)
    tid = task["id"]
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    monkeypatch.setattr(worker, "_process_group_survived", lambda proc: True)
    monkeypatch.setattr(worker, "COMPLETE_RETRY_DELAYS", ())

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "quarantine_workspace", busy)
        instance.execute_task(db.claim_next_task())
    running = db.get_task(tid)
    assert running["status"] == "running" and running["pid"]
    assert cwd in instance._quarantine_conservative_workspaces
    assert db.read_host_state()["degraded"]
    assert instance._flush_pending_completions()
    assert db.list_quarantined_workspaces()[0]["pgid"] == running["pid"]
    assert db.get_task(tid)["status"] == "done"


def test_runtime_quarantine_can_expire_before_next_probe(bus, tmp_path, monkeypatch):
    other, cwd = str(tmp_path / "other"), str(tmp_path / "cwd")
    Path(cwd).mkdir()
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus, notify=False))
    db.quarantine_workspace(other, "task_1_deadbeef", None, "unresolved group")
    instance._sync_quarantine_workspace_probes()
    db.enqueue_command("true", cwd, workspace_key=cwd)
    monkeypatch.setattr(worker, "_process_group_survived", lambda proc: True)
    instance.execute_task(db.claim_next_task())
    assert instance._quarantine_conservative_workspaces == {other, cwd}
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pgid: False)
    with ThreadPoolExecutor() as pool:
        instance._tick(pool)
    assert instance._quarantine_conservative_workspaces == {other}
    assert [row["workspace_key"] for row in db.read_host_state()["quarantined_workspaces"]] == [other]


def test_worker_lingering_child_cleanup(bus, tmp_path):
    w = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path)], skip_shell_probe=True, notify=False)
    )
    pid_file = tmp_path / "bg.pid"
    cmd = "sleep 30 >/dev/null 2>&1 & echo $! > bg.pid; echo done-leader"
    t2, _ = db.enqueue_command(cmd, str(tmp_path), workspace_key=str(tmp_path))
    c2 = db.claim_next_task(bus_dir=bus)
    assert c2 is not None
    w.execute_task(c2)
    r2 = db.get_task(t2["id"], bus_dir=bus)
    assert r2["status"] == "done"
    bg_pid = int(pid_file.read_text().strip())

    def child_alive():
        try:
            os.kill(bg_pid, 0)
        except ProcessLookupError:
            return False
        return True

    wait_until(lambda: not child_alive(), timeout=3)
    assert "done-leader" in r2["summary"] and "Cleaned up lingering background child" in r2["summary"]


def test_workspace_probe_budget_defers_distinct_cwds_across_ticks(bus, tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for cwd in (first, second, first):
        db.enqueue_command("true", str(cwd))
    probed = []

    def probe(cwd, env_path=None):
        probed.append(cwd)
        return env.WorkspaceProbeResult(cwd, "not_git")

    monkeypatch.setattr(env, "probe_workspace_key", probe)
    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus, allowed_roots=[str(tmp_path)], max_workspace_probes_per_tick=1)
    )
    assert instance._sync_pending_workspace_keys() is True
    assert probed == [str(first)]
    assert [key for _, _, key in db.list_pending_shell_cwds()] == [str(first), None, str(first)]
    assert instance._sync_pending_workspace_keys() is False
    assert probed == [str(first), str(second)]
    assert all(key == cwd for _, cwd, key in db.list_pending_shell_cwds())


def test_disallowed_paths_skip_git_probe_and_hide_existence(bus, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    db.init_db(bus)

    probed: list[str] = []

    def fake_probe(cwd, env_path=None):
        probed.append(cwd)
        return env.WorkspaceProbeResult(cwd, "not_git")

    monkeypatch.setattr(env, "probe_workspace_key", fake_probe)

    # 1. Disallowed cwd does not invoke probe_workspace_key or consume probe_budget.
    t_out, _ = db.enqueue_command("echo out", str(outside), bus_dir=bus)
    t_in, _ = db.enqueue_command("echo in", str(allowed), bus_dir=bus)
    w_roots = worker.HostCommandWorker(
        worker.WorkerConfig(
            bus_dir=bus,
            allowed_roots=[str(allowed)],
            max_workspace_probes_per_tick=1,
            skip_shell_probe=True,
            notify=False,
        )
    )
    assert not w_roots._sync_pending_workspace_keys()
    assert probed == [str(allowed)]
    assert db.get_task(t_out["id"], bus_dir=bus)["workspace_key"] == str(outside)
    assert db.get_task(t_in["id"], bus_dir=bus)["workspace_key"] == str(allowed)

    # 2. allow_host_commands=False never invokes probe_workspace_key.
    probed.clear()
    t_dis, _ = db.enqueue_command("echo disabled", str(allowed), bus_dir=bus)
    w_disabled = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allow_host_commands=False, skip_shell_probe=True, notify=False)
    )
    assert not w_disabled._sync_pending_workspace_keys()
    assert probed == []
    assert db.get_task(t_dis["id"], bus_dir=bus)["workspace_key"] == str(allowed)

    # 3. Nonexistent path outside allowed_roots returns exit_code=-3 (no existence oracle).
    missing_outside = outside / "secret-nonexistent"
    t_missing_out, _ = db.enqueue_command("echo oracle", str(missing_outside), bus_dir=bus)
    missing_inside = allowed / "missing-sub"
    t_missing_in, _ = db.enqueue_command("echo missing", str(missing_inside), bus_dir=bus)
    w_roots._sync_pending_workspace_keys()
    for tid in (t_out["id"], t_in["id"], t_dis["id"]):
        db.cancel_task(tid, bus_dir=bus)
    c_out = db.claim_next_task(bus_dir=bus)
    assert c_out is not None and c_out["id"] == t_missing_out["id"]
    w_roots.execute_task(c_out)
    r_out = db.get_task(t_missing_out["id"], bus_dir=bus)
    assert r_out["status"] == "failed" and r_out["exit_code"] == -3
    assert "GEMINI_BUS_ALLOWED_ROOTS" in r_out["summary"]

    # 4. Nonexistent path inside allowed_roots returns exit_code=-2.
    c_in = db.claim_next_task(bus_dir=bus)
    assert c_in is not None and c_in["id"] == t_missing_in["id"]
    w_roots.execute_task(c_in)
    r_in = db.get_task(t_missing_in["id"], bus_dir=bus)
    assert r_in["status"] == "failed" and r_in["exit_code"] == -2
    assert "does not exist" in r_in["summary"]


def test_activity_excludes_expired_pending_and_handles_legacy_schema(bus, tmp_path):
    db.init_db(bus)
    repo = str(tmp_path / "repo")
    Path(repo).mkdir()
    t_live, _ = db.enqueue_command("echo live", repo, queue_ttl_seconds=600, bus_dir=bus)
    t_exp, _ = db.enqueue_command("echo expired", repo, queue_ttl_seconds=1, bus_dir=bus)
    future_updated = "2099-01-01T00:00:00.000+00:00"
    with closing(db.connect_db(bus)) as conn:
        conn.execute(
            "UPDATE tasks SET queue_expires_at = ?, updated_at = ? WHERE id = ?;",
            ("2020-01-01T00:00:00.000+00:00", future_updated, t_exp["id"]),
        )
    activity = db.query_workspace_host_activity(repo, bus_dir=bus)
    assert activity["available"]
    assert [item["task_id"] for item in activity["active"]] == [t_live["id"]]
    assert activity["latest_shell_at"] != future_updated

    # Legacy tasks table without queue_expires_at still works read-only.
    legacy_bus = tmp_path / "legacy-bus"
    legacy_bus.mkdir()
    with closing(sqlite3.connect(legacy_bus / "bus.db")) as conn:
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, kind TEXT, prompt TEXT, cwd TEXT, workspace_key TEXT, "
            "status TEXT, exit_code INTEGER, summary TEXT, log_path TEXT, created_at TEXT, started_at TEXT, updated_at TEXT)"
        )
        now = db.utc_now_iso()
        conn.execute(
            "INSERT INTO tasks VALUES ('task_1_deadbeef', 'shell', 'echo old', ?, ?, 'pending', NULL, NULL, '', ?, NULL, ?)",
            (repo, repo, now, now),
        )
        conn.commit()
    legacy_act = db.query_workspace_host_activity(repo, bus_dir=legacy_bus)
    assert legacy_act["available"]
    assert [item["task_id"] for item in legacy_act["active"]] == ["task_1_deadbeef"]


def test_startup_recover_stale_tasks_retries_busy_and_propagates(bus, monkeypatch):
    db.init_db(bus)
    sleeps: list[float] = []
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)

    # 1. Transient SQLite busy retries and succeeds on attempt 3.
    attempts = {"n": 0}

    def flaky_recover(bus_dir=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return []

    class _StopAfterRecovery(Exception):
        pass

    monkeypatch.setattr(db, "recover_stale_tasks", flaky_recover)
    monkeypatch.setattr(db, "reset_pending_workspace_keys", lambda bus_dir=None: (_ for _ in ()).throw(_StopAfterRecovery()))
    w1 = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    with pytest.raises(_StopAfterRecovery):
        w1.run_forever()
    assert attempts["n"] == 3 and len(sleeps) == 2

    # 2. Persistent busy propagates after 5 attempts and releases worker.lock.
    attempts["n"] = 0
    sleeps.clear()

    def always_busy(bus_dir=None):
        attempts["n"] += 1
        raise sqlite3.OperationalError("database is busy")

    monkeypatch.setattr(db, "recover_stale_tasks", always_busy)
    w2 = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    with pytest.raises(sqlite3.OperationalError, match="busy"):
        w2.run_forever()
    assert attempts["n"] == 5 and len(sleeps) == 4
    with closing(worker.acquire_worker_lock(bus)):
        pass

    # 3. Non-busy errors propagate immediately without retrying.
    attempts["n"] = 0
    sleeps.clear()

    def fatal_recover(bus_dir=None):
        attempts["n"] += 1
        raise RuntimeError("fatal recovery failure")

    monkeypatch.setattr(db, "recover_stale_tasks", fatal_recover)
    w3 = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    with pytest.raises(RuntimeError, match="fatal recovery failure"):
        w3.run_forever()
    assert attempts["n"] == 1 and sleeps == []


def test_readonly_log_rejects_symlinked_bus_and_wrong_directory(tmp_path):
    real_bus = tmp_path / "real-bus"
    logs = real_bus / "logs"
    logs.mkdir(parents=True)
    log_file = logs / "worker.log"
    log_file.write_text("hello\n", encoding="utf-8")
    sym_bus = tmp_path / "sym-bus"
    sym_bus.symlink_to(real_bus)

    ancestor = tmp_path / "ancestor"
    ancestor.symlink_to(tmp_path)
    with pytest.raises(OSError):
        with output.open_regular_log_readonly(ancestor / "real-bus" / "logs" / "worker.log"):
            pytest.fail("opened log through symlinked ancestor")
    with pytest.raises(OSError):
        with output.open_regular_log_readonly(sym_bus / "logs" / "worker.log", expected_dir=sym_bus / "logs"):
            pass
    with pytest.raises(OSError):
        with output.open_regular_log_readonly(sym_bus / "logs" / "worker.log"):
            pass
    with pytest.raises(ValueError, match="only supports"):
        with output.open_regular_log_readonly(log_file, mode="wb", expected_dir=logs):
            pass
    with pytest.raises(OSError, match="outside expected directory"):
        with output.open_regular_log_readonly(log_file, expected_dir=tmp_path):
            pass
    with output.open_regular_log_readonly(log_file, mode="r", expected_dir=logs) as (fh, info):
        assert fh.read() == "hello\n" and stat.S_ISREG(info.st_mode)


def test_is_cwd_allowed_apfs_case_insensitive(tmp_path, monkeypatch):
    allowed = tmp_path / "MyRoot"
    (allowed / "sub").mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    real_samefile = os.path.samefile

    def fake_samefile(a, b):
        if str(a).lower() == str(allowed).lower() and str(b).lower() == str(allowed).lower():
            return True
        return real_samefile(a, b)

    monkeypatch.setattr(os.path, "samefile", fake_samefile)
    assert env.is_cwd_allowed(str(tmp_path / "myroot" / "sub"), [str(allowed)])
    assert not env.is_cwd_allowed(str(tmp_path / "myroot-other" / "sub"), [str(allowed)])


def test_stdout_reader_starts_before_set_task_pid(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    task, _ = db.enqueue_command("echo early-drain", str(tmp_path), workspace_key=str(tmp_path), bus_dir=bus)
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None

    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path)], skip_shell_probe=True, notify=False)
    )
    drain_started = threading.Event()
    real_drain = instance._drain_stream
    real_set_pid = db.set_task_pid

    def spy_drain(proc, writer, stop_reading):
        drain_started.set()
        return real_drain(proc, writer, stop_reading)

    def checked_set_pid(task_id, pid, bus_dir=None):
        assert drain_started.wait(timeout=2.0), "reader thread did not start before set_task_pid"
        return real_set_pid(task_id, pid, bus_dir=bus_dir)

    monkeypatch.setattr(instance, "_drain_stream", spy_drain)
    monkeypatch.setattr(db, "set_task_pid", checked_set_pid)
    instance.execute_task(claimed)
    finished = db.get_task(task["id"], bus_dir=bus)
    assert finished["status"] == "done" and "early-drain" in output.read_output(task["id"])["content"]


def test_quarantine_probe_failed_retries_after_backoff(bus, tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sub = root / "src"
    sub.mkdir(parents=True)
    quarantine(sub)

    now = [100.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    calls = {"n": 0}

    def flaky_probe(cwd, env_path=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return env.WorkspaceProbeResult(cwd, "probe_failed", "transient git timeout")
        return env.WorkspaceProbeResult(str(root), "git_root")

    monkeypatch.setattr(env, "probe_workspace_key", flaky_probe)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))

    instance._sync_quarantine_workspace_probes()
    assert calls["n"] == 1
    assert str(root) not in instance._quarantine_conservative_workspaces
    assert str(sub) in instance._quarantine_probe_retry_at

    now[0] = 105.0
    instance._sync_quarantine_workspace_probes()
    assert calls["n"] == 1

    now[0] = 100.0 + worker.QUARANTINE_PROBE_FAILED_RETRY_SECONDS + 1.0
    instance._sync_quarantine_workspace_probes()
    assert calls["n"] == 2
    assert str(root) in instance._quarantine_conservative_workspaces
    assert str(sub) not in instance._quarantine_probe_retry_at

    now[0] = 200.0
    instance._sync_quarantine_workspace_probes()
    assert calls["n"] == 2


def test_migrate_v1_without_kind_keeps_legacy_tasks_out_of_shell_queue(bus, tmp_path):
    bus.mkdir()
    with closing(sqlite3.connect(db.get_db_path(bus))) as conn:
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, cwd TEXT NOT NULL, "
            "status TEXT NOT NULL, exit_code INTEGER, summary TEXT, log_path TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO tasks VALUES ('old', 'legacy', '/', 'pending', NULL, NULL, '', '', '')")
        conn.execute("PRAGMA user_version = 1;")
        conn.commit()
    assert not db.inspect_db_readonly(bus)["schema_ready"]
    db.init_db(bus)
    assert db.inspect_db_readonly(bus)["schema_ready"]
    with closing(db.connect_db(bus)) as conn:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks);").fetchall()}
    assert not cols.intersection(LEGACY_COLUMNS)
    assert db.get_task("old")["kind"] != "shell" and db.reject_legacy_tasks() == 1
    task, dedup = db.enqueue_command("echo migrated", str(tmp_path), bus_dir=bus)
    assert not dedup and task["kind"] == "shell" and not task.keys() & LEGACY_COLUMNS


def test_commands_reject_nul_and_task_ids_require_ascii_digits(tmp_path):
    with pytest.raises(ValueError, match="NUL"):
        db.enqueue_command("echo hi\x00there", str(tmp_path))
    assert db.validate_task_id("task_1700000000_deadbeef")
    assert not db.validate_task_id("task_\u0661\u0662_deadbeef")
    assert not db.validate_task_id("task_\uff11\uff12_deadbeef")


def test_cleanup_permission_error_and_env_refresh_marker_safety(bus, tmp_path, monkeypatch):
    def deny_killpg(_pgid, _sig):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(os, "killpg", deny_killpg)
    assert worker._cleanup_lingering_process_group(12345) is False
    assert not worker._process_group_survived(SimpleNamespace(pid=12345, poll=lambda: 0))

    db.init_db(bus)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    refreshes = {"n": 0}
    monkeypatch.setattr(instance, "_refresh_env", lambda *_: refreshes.__setitem__("n", refreshes["n"] + 1))

    marker = db.get_env_refresh_marker_path(bus)
    target = tmp_path / "outside-marker"
    target.write_text("keep", encoding="utf-8")
    marker.symlink_to(target)
    instance._check_env_refresh_marker([])
    assert refreshes["n"] == 0 and target.read_text(encoding="utf-8") == "keep"
    marker.unlink()

    marker.write_text("trigger", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))
        instance._check_env_refresh_marker([])
    assert refreshes["n"] == 0 and marker.exists()

    instance._check_env_refresh_marker([])
    assert refreshes["n"] == 1 and not marker.exists()


def test_cancel_and_unlock_preserve_v2_schema_and_skip_missing_bus(bus, tmp_path):
    # Missing bus must return immediately without creating directories or bus.db.
    missing_cancel = db.cancel_task("task_1_deadbeef", bus_dir=bus)
    assert missing_cancel["status"] is None and missing_cancel["cancelled"] is False
    assert db.unlock_workspace(str(tmp_path), bus_dir=bus) == []
    assert db.unlock_workspace(unlock_all=True, bus_dir=bus) == []
    assert not bus.exists()

    # Symlinked bus directory must be rejected.
    real_bus = tmp_path / "real-v2-bus"
    cwd = str(tmp_path)
    pending, _ = db.enqueue_command("echo pending", cwd, workspace_key=cwd, bus_dir=real_bus)
    running, _ = db.enqueue_command("echo running", cwd, workspace_key=cwd, bus_dir=real_bus)
    sym_bus = tmp_path / "sym-v2-bus"
    sym_bus.symlink_to(real_bus)
    with pytest.raises(OSError):
        db.cancel_task(pending["id"], bus_dir=sym_bus)
    with pytest.raises(OSError):
        db.unlock_workspace(cwd, bus_dir=sym_bus)

    # Downgrade real_bus to a live schema-v2 database with legacy columns and quarantine row.
    real_bus.rename(bus)
    db_path = db.get_db_path(bus)
    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        for col in LEGACY_COLUMNS:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (running["id"],))
        conn.execute(
            "INSERT INTO workspace_quarantine VALUES (?, ?, 4242, ?, 'live v2 test')",
            (cwd, running["id"], db.utc_now_iso()),
        )
        conn.execute("PRAGMA user_version = 2;")

    res_pending = db.cancel_task(pending["id"], bus_dir=bus)
    assert res_pending["cancelled"] is True and res_pending["status"] == "cancelled"
    res_running = db.cancel_task(running["id"], bus_dir=bus)
    assert res_running["cancelled"] is True and res_running["status"] == "cancelling"
    assert db.unlock_workspace(cwd, bus_dir=bus) == [cwd]

    # Schema version and legacy v2 columns must remain untouched (no v2 -> v3 upgrade).
    with closing(db.connect_db_readonly(bus)) as snap:
        assert snap.execute("PRAGMA user_version").fetchone()[0] == 2
        cols = {row["name"] for row in snap.execute("PRAGMA table_info(tasks)")}
        assert LEGACY_COLUMNS <= cols
        assert snap.execute("SELECT status FROM tasks WHERE id = ?", (pending["id"],)).fetchone()[0] == "cancelled"
        assert snap.execute("SELECT cancel_requested FROM tasks WHERE id = ?", (running["id"],)).fetchone()[0] == 1
        assert snap.execute("SELECT COUNT(*) FROM workspace_quarantine").fetchone()[0] == 0


def test_migrate_schema_drops_legacy_indexes_rebuilds_required_and_coalesces_nulls(bus, tmp_path):
    bus.mkdir()
    db_path = db.get_db_path(bus)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                kind TEXT,
                prompt TEXT,
                cwd TEXT,
                timeout_seconds INTEGER,
                status TEXT,
                exit_code INTEGER,
                summary TEXT,
                log_path TEXT,
                started_at TEXT,
                pid INTEGER,
                cancel_requested INTEGER,
                workspace_key TEXT,
                request_id TEXT,
                request_fingerprint TEXT,
                queue_expires_at TEXT,
                output_lines INTEGER,
                log_bytes INTEGER,
                log_capped INTEGER,
                readable_lines INTEGER,
                truncated INTEGER,
                evidence_json TEXT,
                created_at TEXT,
                updated_at TEXT,
                conversation_id TEXT,
                mode TEXT
            )
            """
        )
        # Non-unique legacy index shadowing required unique idx_tasks_request_id.
        conn.execute("CREATE INDEX idx_tasks_request_id ON tasks (request_id)")
        # Indexes referencing dropped columns directly and via partial WHERE clause.
        conn.execute("CREATE INDEX idx_legacy_conv ON tasks (conversation_id)")
        conn.execute("CREATE INDEX idx_legacy_combo ON tasks (status, conversation_id)")
        conn.execute("CREATE INDEX idx_partial_mode ON tasks (status) WHERE mode = 'shell'")
        # Valid custom index over a surviving column should be preserved.
        conn.execute("CREATE INDEX idx_custom_summary ON tasks (summary)")
        # Legacy row with NULLs in newly NOT NULL columns.
        conn.execute(
            """
            INSERT INTO tasks (id, kind, prompt, cwd, status, log_path, cancel_requested,
                               log_capped, truncated, created_at, updated_at, request_id, conversation_id, mode)
            VALUES ('task_1_deadbeef', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'r1', 'c1', 'shell')
            """
        )
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()

    db.init_db(bus)
    assert db.inspect_db_readonly(bus)["schema_ready"]
    with closing(db.connect_db(bus)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        indexes = {r["name"]: r for r in conn.execute("PRAGMA index_list(tasks)")}
        assert indexes["idx_tasks_request_id"]["unique"] == 1
        assert indexes["idx_tasks_request_id"]["partial"] == 1
        assert "idx_custom_summary" in indexes
        assert not {"idx_legacy_conv", "idx_legacy_combo", "idx_partial_mode"} & indexes.keys()

    row = db.get_task("task_1_deadbeef", bus_dir=bus)
    assert row is not None
    assert row["kind"] == "legacy" and row["status"] == "failed"
    assert row["prompt"] == "" and row["cwd"] == "" and row["log_path"] == ""
    assert row["cancel_requested"] is False and row["log_capped"] is False and row["truncated"] is False
    assert row["created_at"] == "" and row["updated_at"] == ""


def test_future_schema_version_rejected(bus, tmp_path):
    db_path = db.init_db(bus)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()

    info = db.inspect_db_readonly(bus)
    assert info["schema_version"] == 4 and info["schema_ready"] is False
    assert db.query_workspace_host_activity(str(tmp_path), bus_dir=bus) == UNAVAILABLE
    for dry_run in (True, False):
        with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
            db.prune_tasks(dry_run=dry_run, bus_dir=bus)
    with closing(db.connect_db(bus)) as conn, pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.prune_tasks(conn=conn, bus_dir=bus)
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.quarantine_workspace(str(tmp_path), "task", None, "unknown", bus_dir=bus)
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.init_db(bus)
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.cancel_task("task_1_deadbeef", bus_dir=bus)
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.unlock_workspace(unlock_all=True, bus_dir=bus)

    # Fresh uncached bus path must also reject future schema on enqueue_command.
    future_bus = tmp_path / "future-bus"
    bus.rename(future_bus)
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
        db.enqueue_command("echo hi", str(tmp_path), bus_dir=future_bus)


def test_subagent_allow_nested_stripped_from_worker_and_build_env(bus, tmp_path, monkeypatch):
    assert "SUBAGENT_ALLOW_NESTED" in env.POLLUTING_ENV_VARS
    clean = env.build_execution_env({"SUBAGENT_ALLOW_NESTED": "1", "PATH": "/usr/bin"})
    assert "SUBAGENT_ALLOW_NESTED" not in clean

    monkeypatch.setenv("SUBAGENT_ALLOW_NESTED", "1")
    db.init_db(bus)
    task, _ = db.enqueue_command(
        'printf "%s|%s\\n" "${SUBAGENT_ALLOW_NESTED-unset}" "$GEMINI_BUS_IN_HOST_COMMAND"',
        str(tmp_path),
        workspace_key=str(tmp_path),
        bus_dir=bus,
    )
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None
    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path)], skip_shell_probe=True, notify=False)
    )
    # Even if mutated directly into _exec_env, _execute_task must pop SUBAGENT_ALLOW_NESTED.
    instance._exec_env["SUBAGENT_ALLOW_NESTED"] = "1"
    instance.execute_task(claimed)
    assert db.get_task(task["id"], bus_dir=bus)["status"] == "done"
    assert output.read_output(task["id"])["content"] == "1:0 unset|1\n"


def test_is_cwd_allowed_unconditional_validation_and_worker_canonical_popen_cwd(bus, tmp_path, monkeypatch):
    # Unconditional validation even when allowed_roots is empty.
    for invalid in ("", "   ", "relative/dir", ".", f"{tmp_path}\x00bad", f"{tmp_path}\nbad", None):
        assert not env.is_cwd_allowed(invalid, [])  # type: ignore[arg-type]
    assert env.is_cwd_allowed(str(tmp_path), [])

    real_dir = tmp_path / "allowed" / "real"
    real_dir.mkdir(parents=True)
    link_dir = tmp_path / "allowed" / "link"
    link_dir.symlink_to(real_dir)

    db.init_db(bus)
    task, _ = db.enqueue_command("pwd", str(real_dir), workspace_key=str(real_dir), bus_dir=bus)
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET cwd = ? WHERE id = ?", (str(link_dir), task["id"]))
    claimed = db.claim_next_task(bus_dir=bus)
    assert claimed is not None and claimed["cwd"] == str(link_dir)

    seen_cwds: list[str] = []
    real_popen = subprocess.Popen

    def spy_popen(cmd, **kwargs):
        seen_cwds.append(kwargs["cwd"])
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(tmp_path / "allowed")], skip_shell_probe=True, notify=False)
    )
    instance.execute_task(claimed)
    assert seen_cwds == [os.path.realpath(str(real_dir))]
    assert db.get_task(task["id"], bus_dir=bus)["status"] == "done"

    # Relative cwd row in DB must be rejected without spawning even when allowed_roots is empty.
    rel_task, _ = db.enqueue_command("echo rel", str(real_dir), workspace_key=str(real_dir), bus_dir=bus)
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET cwd = 'relative/subdir' WHERE id = ?", (rel_task["id"],))
    rel_claimed = db.claim_next_task(bus_dir=bus)
    assert rel_claimed is not None
    seen_cwds.clear()
    unrestricted = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[], skip_shell_probe=True, notify=False)
    )
    unrestricted.execute_task(rel_claimed)
    assert seen_cwds == []
    rel_done = db.get_task(rel_task["id"], bus_dir=bus)
    assert rel_done["status"] == "failed" and rel_done["exit_code"] == -3


def test_recover_stale_tasks_quarantines_live_pgid_despite_malformed_workspace_key(bus, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    db.init_db(bus)
    t1, _ = db.enqueue_command("sleep 10", str(repo), workspace_key=str(repo), bus_dir=bus)
    t2, _ = db.enqueue_command("sleep 10", str(other), workspace_key=str(other), bus_dir=bus)
    now = db.utc_now_iso()
    with closing(db.connect_db(bus)) as conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', pid = 11111, workspace_key = ?, started_at = ? WHERE id = ?",
            (f"{repo}\x00corrupt", now, t1["id"]),
        )
        conn.execute(
            "UPDATE tasks SET status = 'running', pid = 22222, workspace_key = ?, cwd = ?, started_at = ? WHERE id = ?",
            ("/bad\x00ws", f"{other}\x00dir", now, t2["id"]),
        )
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: True)
    recovered = {item["task_id"]: item for item in db.recover_stale_tasks(bus_dir=bus)}
    assert recovered[t1["id"]]["quarantined"] is True
    assert recovered[t1["id"]]["workspace_key"] == os.path.realpath(str(repo))
    assert recovered[t2["id"]]["quarantined"] is True
    assert recovered[t2["id"]]["workspace_key"] == f"{other}dir"
    assert db.get_task(t1["id"], bus_dir=bus)["pid"] is None
    assert db.get_task(t2["id"], bus_dir=bus)["pid"] is None
    quarantined = {row["task_id"]: row for row in db.list_quarantined_workspaces(bus_dir=bus)}
    assert quarantined[t1["id"]]["workspace_key"] == os.path.realpath(str(repo))
    assert quarantined[t1["id"]]["pgid"] == 11111
    assert quarantined[t2["id"]]["workspace_key"] == f"{other}dir"
    assert quarantined[t2["id"]]["pgid"] == 22222


def test_write_host_state_cached_quarantine_avoids_worker_thread_race(bus, tmp_path):
    db.init_db(bus)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    stale = [{"workspace_key": str(tmp_path), "task_id": "task_1_deadbeef", "pgid": 4242}]
    instance._write_host_state(force=True, quarantined=stale)
    assert db.read_host_state(bus_dir=bus)["quarantined_workspaces"] == stale

    # Hold _host_state_lock while a worker thread calls _write_host_state(quarantined=_CACHED_QUARANTINE).
    worker_started = threading.Event()
    worker_done = threading.Event()

    def finish_task_heartbeat():
        worker_started.set()
        instance._write_host_state(force=True, quarantined=worker._CACHED_QUARANTINE)
        worker_done.set()

    with instance._host_state_lock:
        t = threading.Thread(target=finish_task_heartbeat, daemon=True)
        t.start()
        assert worker_started.wait(timeout=2)
        # Main thread clears quarantine while holding the lock.
        instance._last_quarantined_workspaces = []
    assert worker_done.wait(timeout=2)
    t.join(timeout=2)
    assert db.read_host_state(bus_dir=bus)["quarantined_workspaces"] == []
    assert instance._last_quarantined_workspaces == []


def test_list_tasks_rejects_relative_filters_and_matches_darwin_aliases_before_limit(bus, tmp_path, monkeypatch):
    # MCP list_tasks rejects non-absolute cwd and workspace.
    for kwargs in ({"cwd": "relative/path"}, {"workspace": "./rel-ws"}):
        res = mcp_call(mcp_server.list_tasks, error=True, **kwargs)
        assert res["error"] == "invalid_parameters"

    # Darwin APFS case/NFD alias matching happens before applying LIMIT.
    monkeypatch.setattr(sys, "platform", "darwin")
    repo = tmp_path / "Café"
    alias = tmp_path / "cafe\u0301"
    other = tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    monkeypatch.setattr(
        os.path,
        "samefile",
        lambda a, b: mcp_common.fold_path(str(a)) == mcp_common.fold_path(str(b)),
    )
    t1, _ = db.enqueue_command("echo first", str(repo), workspace_key=str(repo), bus_dir=bus)
    t2, _ = db.enqueue_command("echo second", str(repo), workspace_key=str(repo), bus_dir=bus)
    for idx in range(5):
        db.enqueue_command(f"echo other-{idx}", str(other), workspace_key=str(other), bus_dir=bus)

    by_cwd = db.list_tasks(limit=2, cwd=str(alias), bus_dir=bus)
    assert {item["id"] for item in by_cwd} == {t1["id"], t2["id"]}
    by_ws = db.list_tasks(limit=2, workspace=str(alias), bus_dir=bus)
    assert {item["id"] for item in by_ws} == {t1["id"], t2["id"]}


def test_worker_concurrent_multi_workspace_and_same_workspace_serialization(bus, tmp_path):
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()

    cfg = worker.WorkerConfig(
        bus_dir=bus,
        allowed_roots=[str(tmp_path)],
        max_workers=2,
        poll_interval=0.05,
        skip_shell_probe=True,
        notify=False,
    )
    instance = worker.HostCommandWorker(cfg)
    thread = threading.Thread(target=instance.run_forever, daemon=True)
    thread.start()
    try:
        wait_until(db.read_host_state, timeout=5)
        cmd_a1 = (
            "touch a1.started; "
            "for i in $(seq 1 200); do [ -f release_a1 ] && break; sleep 0.02; done; "
            "touch a1.done"
        )
        cmd_a2 = "[ -f a1.done ] && touch a2.started"
        cmd_b1 = (
            "touch b1.started; "
            "for i in $(seq 1 200); do [ -f release_b1 ] && break; sleep 0.02; done; "
            "touch b1.done"
        )
        t_a1, _ = db.enqueue_command(cmd_a1, str(ws_a), workspace_key=str(ws_a), bus_dir=bus)
        t_a2, _ = db.enqueue_command(cmd_a2, str(ws_a), workspace_key=str(ws_a), bus_dir=bus)
        t_b1, _ = db.enqueue_command(cmd_b1, str(ws_b), workspace_key=str(ws_b), bus_dir=bus)

        # Both distinct workspaces execute concurrently.
        wait_until(lambda: (ws_a / "a1.started").exists() and (ws_b / "b1.started").exists(), timeout=8)
        assert db.get_task(t_a1["id"], bus_dir=bus)["status"] == "running"
        assert db.get_task(t_b1["id"], bus_dir=bus)["status"] == "running"
        assert db.get_task(t_a2["id"], bus_dir=bus)["status"] == "pending"
        assert not (ws_a / "a2.started").exists()

        # Releasing ws_b frees a worker slot, yet ws_a's second task must remain serialized behind a1.
        (ws_b / "release_b1").touch()
        assert _finished(t_b1["id"])["status"] == "done"
        wait_until(lambda: (db.read_host_state(bus_dir=bus) or {}).get("active_tasks") == 1, timeout=5)
        assert db.get_task(t_a2["id"], bus_dir=bus)["status"] == "pending"
        assert not (ws_a / "a2.started").exists()

        # Releasing ws_a allows a1 to complete, then a2 runs and verifies a1.done already exists.
        (ws_a / "release_a1").touch()
        assert _finished(t_a1["id"])["status"] == "done"
        done_a2 = _finished(t_a2["id"])
        assert done_a2["status"] == "done" and done_a2["exit_code"] == 0
        assert (ws_a / "a2.started").exists()
    finally:
        (ws_a / "release_a1").touch()
        (ws_b / "release_b1").touch()
        instance.stop()
        thread.join(timeout=8)
        assert not thread.is_alive()


def test_read_output_lookahead_scans_over_64k_intermediate_lines(live_log):
    tid = live_log.task_id
    long_match = b"a" * 70000 + b"after-64k-needle\n"
    split_match = b"b" * (65536 - 4) + b"split-hit\n"
    long_plain = b"c" * 70000 + b"\n"
    live_log.write_bytes(
        b"before-1\n"
        b"before-2\n"
        + long_match
        + split_match
        + b"ctx-before-long\n"
        + long_plain
        + b"target-after-long\n"
        + b"tail-prefix\n"
        + b"d" * 70000
        + b"multi-end\nmulti-next\n"
    )

    # Match past 64 KiB on line 3 retains before-context on line 2.
    past_64k = output.read_output(tid, search="after-64k-needle", context_lines=1)
    assert past_64k["content"].startswith("2:0 before-2\n")

    # Match straddling 64 KiB boundary on line 4 retains before-context from line 2 (context_lines=2).
    straddle = output.read_output(tid, search="split-hit", context_lines=2)
    assert straddle["content"].startswith("2:0 before-2\n")

    # Match on line 7 retains before-context from line 5 across >64 KiB intermediate line 6.
    after_long = output.read_output(tid, start_line=5, search="target-after-long", context_lines=2)
    assert after_long["content"].startswith("5:0 ctx-before-long\n")

    # Multiline literal ending a >64 KiB line retains before-context on line 8.
    multi = output.read_output(tid, start_line=8, search="multi-end\nmulti-next", context_lines=1)
    assert multi["content"].startswith("8:0 tail-prefix\n")


def test_host_info_preserves_empty_allowed_roots_vs_unknown(bus):
    now = db.utc_now_iso()
    db.write_host_state({"heartbeat_at": now, "allowed_roots": [], "quarantined_workspaces": []}, bus_dir=bus)
    info_unrestricted, err = mcp_server._get_host_info_sync("", False)
    assert not err and info_unrestricted["worker_alive"]
    assert "allowed_roots" in info_unrestricted and info_unrestricted["allowed_roots"] == []

    db.write_host_state({"heartbeat_at": now, "quarantined_workspaces": []}, bus_dir=bus)
    info_unknown, err = mcp_server._get_host_info_sync("", False)
    assert not err and info_unknown["worker_alive"]
    assert "allowed_roots" not in info_unknown


def test_get_login_shell_restricts_to_posix_shells(tmp_path, monkeypatch):
    for name in ("fish", "tcsh", "nu", "bash"):
        bin_path = tmp_path / name
        bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
        bin_path.chmod(0o755)

    for non_posix in ("fish", "tcsh", "nu"):
        monkeypatch.setenv("SHELL", str(tmp_path / non_posix))
        assert env.get_login_shell() in ("/bin/zsh", "/bin/sh")

    monkeypatch.setenv("SHELL", str(tmp_path / "bash"))
    assert env.get_login_shell() == str(tmp_path / "bash")


def test_probe_login_shell_env_strips_polluting_vars_and_skips_killpg_after_reap(tmp_path, monkeypatch):
    for var in env.POLLUTING_ENV_VARS:
        monkeypatch.setenv(var, "polluted")

    seen_envs: list[dict[str, str]] = []
    real_popen = subprocess.Popen

    def spy_popen(*args, **kwargs):
        seen_envs.append(dict(kwargs.get("env") or {}))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    probed, degraded, reason = env.probe_login_shell_env(shell="/bin/sh", timeout=2.0)
    assert not degraded and reason is None and isinstance(probed, dict)
    assert seen_envs and not (set(env.POLLUTING_ENV_VARS) & set(seen_envs[0]))

    # Failing shell that exits before end_marker is reaped by proc.wait(); killpg must not run on reaped PID.
    failing_shell = tmp_path / "fail.sh"
    failing_shell.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    failing_shell.chmod(0o755)
    killpg_calls: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy_killpg(pgid, sig):
        killpg_calls.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", spy_killpg)
    probed_fail, degraded_fail, reason_fail = env.probe_login_shell_env(shell=str(failing_shell), timeout=2.0)
    assert probed_fail == {} and degraded_fail is True and reason_fail == "exit_code_3"
    assert killpg_calls == []


def test_request_id_fallback_fingerprint_ws_key_control_chars_and_server_version(bus, tmp_path):
    cwd = str(tmp_path)
    task, dedup = db.enqueue_command("echo legacy-fp", cwd, timeout_seconds=30, request_id="legacy-fp", bus_dir=bus)
    assert not dedup
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET request_fingerprint = NULL WHERE id = ?", (task["id"],))

    # Matching payload deduplicates via fallback fingerprint; differing payload raises conflict.
    same, dedup2 = db.enqueue_command("echo legacy-fp", cwd, timeout_seconds=30, request_id="legacy-fp", bus_dir=bus)
    assert dedup2 and same["id"] == task["id"]
    with pytest.raises(db.RequestIdConflictError):
        db.enqueue_command("echo different", cwd, timeout_seconds=30, request_id="legacy-fp", bus_dir=bus)

    # Symlinked workspace_key targeting a path with control chars is rejected after canonicalization.
    ws_link = tmp_path / "ws-link"
    ws_link.symlink_to(tmp_path / "bad\nws")
    with pytest.raises(ValueError, match="workspace_key must not contain control characters"):
        db.enqueue_command("echo hi", cwd, workspace_key=str(ws_link), bus_dir=bus)

    assert "gemini-bus v2.1.0" in mcp_server.SERVER_INSTRUCTIONS
    assert "gemini-bus v2.0" not in mcp_server.SERVER_INSTRUCTIONS


def test_refresh_quarantine_fails_closed_on_corrupt_non_zero_pgids(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    now = db.utc_now_iso()
    monkeypatch.setattr(mcp_common, "system_boot_epoch", lambda: 1_000_000.0)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: False)
    rows = [
        (str(tmp_path / "neg"), "task_1_deadbeef", -1, now, "corrupt negative"),
        (str(tmp_path / "huge"), "task_2_deadbeef", db.MAX_VALID_PID + 1, now, "corrupt huge"),
        (str(tmp_path / "str"), "task_3_deadbeef", "corrupt", now, "corrupt non-int"),
        (str(tmp_path / "zero"), "task_4_deadbeef", 0, now, "unknown group"),
        (str(tmp_path / "dead"), "task_5_deadbeef", 12345, now, "exited group"),
    ]
    with closing(db.connect_db(bus)) as conn:
        conn.executemany(
            "INSERT INTO workspace_quarantine (workspace_key, task_id, pgid, quarantined_at, reason) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
    released = db.refresh_quarantined_workspaces(bus_dir=bus)
    assert [r["task_id"] for r in released] == ["task_5_deadbeef"]
    remaining = {r["task_id"]: r["pgid"] for r in db.list_quarantined_workspaces(bus_dir=bus)}
    assert remaining == {
        "task_1_deadbeef": -1,
        "task_2_deadbeef": db.MAX_VALID_PID + 1,
        "task_3_deadbeef": "corrupt",
        "task_4_deadbeef": 0,
    }


def test_write_host_state_refreshes_immediately_when_quarantine_invalidated_during_tick(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    now = [10.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, heartbeat_interval=20.0, skip_shell_probe=True, notify=False))
    instance._write_host_state(force=True, quarantined=[])
    assert db.read_host_state(bus_dir=bus)["quarantined_workspaces"] == []

    record = db.quarantine_workspace(str(tmp_path), "task_1_deadbeef", 4242, "survived SIGKILL", bus_dir=bus)
    with instance._lock:
        instance._quarantine_changed_during_tick = True
    now[0] = 10.1
    instance._write_host_state(force=False, quarantined=[])
    state = db.read_host_state(bus_dir=bus)
    assert state["quarantined_workspaces"] == [record]


def test_pending_completion_eviction_preserves_quarantines_and_flushes_orphans(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    fields = {"status": "done", "exit_code": 0, "summary": "ok"}

    # 1. Prefer evicting oldest task NOT present in _pending_quarantines.
    ws0 = str(tmp_path / "ws0")
    instance._pending_quarantines["task_0_deadbeef"] = (ws0, 5000, "survived")
    for idx in range(worker.MAX_PENDING_COMPLETIONS):
        instance._queue_pending_completion(f"task_{idx}_deadbeef", fields, "locked")
    instance._queue_pending_completion("task_new_deadbeef", fields, "locked")
    assert len(instance._pending_completions) == worker.MAX_PENDING_COMPLETIONS
    assert "task_0_deadbeef" in instance._pending_completions
    assert "task_1_deadbeef" not in instance._pending_completions
    assert "task_new_deadbeef" in instance._pending_completions

    # 2. When all pending completions carry quarantines and one must be evicted,
    # _flush_pending_completions flushes the orphaned quarantine durably and pops it.
    instance._pending_completions.clear()
    instance._pending_quarantines.clear()
    for idx in range(worker.MAX_PENDING_COMPLETIONS):
        tid = f"task_{idx}_deadbeef"
        instance._pending_quarantines[tid] = (str(tmp_path / f"q-{idx}"), 6000 + idx, f"reason-{idx}")
        instance._queue_pending_completion(tid, fields, "locked")
    extra_tid = f"task_{worker.MAX_PENDING_COMPLETIONS}_deadbeef"
    instance._pending_quarantines[extra_tid] = (str(tmp_path / "q-extra"), 7000, "reason-extra")
    instance._queue_pending_completion(extra_tid, fields, "locked")
    assert "task_0_deadbeef" not in instance._pending_completions
    assert "task_0_deadbeef" in instance._pending_quarantines

    # Transient failure during orphan flush preserves the entry for retry.
    with monkeypatch.context() as patch:
        patch.setattr(db, "quarantine_workspace", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
        assert instance._flush_pending_completions() is False
    assert "task_0_deadbeef" in instance._pending_quarantines
    assert instance._last_persistence_error == "database is locked"

    # Once SQLite recovers, the orphaned quarantine is persisted and removed from memory.
    assert instance._flush_pending_completions() is True
    assert not instance._pending_quarantines
    assert not instance._pending_completions
    assert instance._last_persistence_error is None
    assert instance._quarantine_changed_during_tick is True
    persisted = {row["task_id"]: row for row in db.list_quarantined_workspaces(bus_dir=bus)}
    assert "task_0_deadbeef" in persisted
    assert persisted["task_0_deadbeef"]["pgid"] == 6000
    assert extra_tid in persisted


def test_all_write_paths_reject_in_place_future_schema_when_cache_warm(bus, tmp_path, monkeypatch):
    assert not hasattr(db, "_db_transaction")
    db_path = db.init_db(bus)
    cwd = str(tmp_path)
    pending, _ = db.enqueue_command("echo pending", cwd, workspace_key=cwd, bus_dir=bus)
    running, _ = db.enqueue_command("echo running", cwd, workspace_key=cwd, bus_dir=bus)
    legacy, _ = db.enqueue_command("echo legacy", cwd, workspace_key=cwd, bus_dir=bus)
    db.claim_next_task(bus_dir=bus)  # claims pending -> running
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET kind = 'legacy' WHERE id = ?", (legacy["id"],))
        conn.execute("UPDATE tasks SET queue_expires_at = '2020-01-01T00:00:00Z' WHERE id = ?", (running["id"],))
    db.quarantine_workspace(str(tmp_path / "q"), "task_1_deadbeef", 12345, "test", bus_dir=bus)
    monkeypatch.setattr(db, "_is_pgid_alive", lambda pid: False)

    # Confirm cache is warm, keep a borrowed connection, and upgrade schema in place on the same inode.
    assert db._is_initialized(db_path)
    with closing(db.connect_db(bus)) as borrowed:
        with closing(sqlite3.connect(db_path)) as raw:
            raw.execute("PRAGMA user_version = 4;")
            raw.commit()
        assert db._is_initialized(db_path)

        write_ops = [
            lambda: db.enqueue_command("echo blocked", cwd, bus_dir=bus),
            lambda: db.update_task_workspace_keys({running["id"]: cwd}, bus_dir=bus),
            lambda: db.update_task_workspace_keys({running["id"]: cwd}, bus_dir=bus, conn=borrowed),
            lambda: db.reset_pending_workspace_keys(bus_dir=bus),
            lambda: db.reject_legacy_tasks(bus_dir=bus),
            lambda: db.expire_queued_tasks(bus_dir=bus),
            lambda: db.claim_next_task(bus_dir=bus),
            lambda: db.claim_next_task(bus_dir=bus, conn=borrowed),
            lambda: db.set_task_pid(pending["id"], 9999, bus_dir=bus),
            lambda: db.complete_task(pending["id"], "done", 0, "ok", bus_dir=bus),
            lambda: db.recover_stale_tasks(bus_dir=bus),
            lambda: db.quarantine_workspace(cwd, "task_2_deadbeef", None, "test", bus_dir=bus),
            lambda: db.refresh_quarantined_workspaces(bus_dir=bus),
            lambda: db.refresh_quarantined_workspaces(bus_dir=bus, conn=borrowed),
            lambda: db.prune_tasks(keep_days=0, keep_min=0, bus_dir=bus),
        ]
        for op in write_ops:
            with pytest.raises(sqlite3.DatabaseError, match="Unsupported host schema version 4"):
                op()


def test_existing_db_transaction_exist_only_race_never_creates_empty_db(bus, tmp_path, monkeypatch):
    missing = tmp_path / "does-not-exist.db"
    with pytest.raises(sqlite3.OperationalError):
        db._open_db(missing, exist_only=True)
    assert not os.path.lexists(missing)

    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, workspace_key=cwd, bus_dir=bus)
    db.quarantine_workspace(cwd, task["id"], None, "test", bus_dir=bus)
    db_path = db.get_db_path(bus)
    real_ensure = mcp_common.ensure_sqlite_files_private

    def unlink_before_open(path, **kwargs):
        real_ensure(path, **kwargs)
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)

    monkeypatch.setattr(mcp_common, "ensure_sqlite_files_private", unlink_before_open)
    res = db.cancel_task(task["id"], bus_dir=bus)
    assert res["status"] is None and res["cancelled"] is False
    assert not os.path.lexists(db_path)

    # Recreate and verify unlock_workspace also handles the race without creating a 0-byte DB.
    monkeypatch.setattr(mcp_common, "ensure_sqlite_files_private", real_ensure)
    db.quarantine_workspace(cwd, task["id"], None, "test", bus_dir=bus)
    monkeypatch.setattr(mcp_common, "ensure_sqlite_files_private", unlink_before_open)
    assert db.unlock_workspace(cwd, bus_dir=bus) == []
    assert not os.path.lexists(db_path)

    # Non-missing OperationalError still propagates when bus.db exists.
    monkeypatch.setattr(mcp_common, "ensure_sqlite_files_private", real_ensure)
    db.init_db(bus)
    monkeypatch.setattr(db, "_open_db", lambda path, *, exist_only=False: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db.cancel_task(task["id"], bus_dir=bus)


def test_selector_based_probe_and_drain_stream_error_logging(bus, tmp_path, monkeypatch, caplog):
    assert not hasattr(env, "select")
    assert not hasattr(worker, "select")

    # probe_login_shell_env uses selectors.DefaultSelector and closes it cleanly.
    selector_events: list[str] = []
    real_selector_cls = env.selectors.DefaultSelector

    class TrackingSelector:
        def __init__(self):
            self._inner = real_selector_cls()

        def __enter__(self):
            selector_events.append("enter")
            return self

        def __exit__(self, *args):
            selector_events.append("exit")
            self._inner.close()

        def register(self, fileobj, events):
            selector_events.append("register")
            return self._inner.register(fileobj, events)

        def select(self, timeout=None):
            return self._inner.select(timeout=timeout)

    monkeypatch.setattr(env.selectors, "DefaultSelector", TrackingSelector)
    probed, degraded, reason = env.probe_login_shell_env(shell="/bin/sh", timeout=2.0)
    assert not degraded and reason is None and isinstance(probed, dict)
    assert selector_events == ["enter", "register", "exit"]

    # _drain_stream logs selector errors at WARNING level and closes the selector + stdout.
    instance = worker.HostCommandWorker(worker.WorkerConfig(bus_dir=bus, skip_shell_probe=True, notify=False))
    drain_closed = []

    class FailingSelector:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            drain_closed.append(True)

        def register(self, fd, events):
            pass

        def select(self, timeout=None):
            raise OSError(errno.EINVAL, "simulated selector failure")

    monkeypatch.setattr(worker.selectors, "DefaultSelector", FailingSelector)
    r_fd, w_fd = os.pipe()
    os.close(w_fd)
    stdout = os.fdopen(r_fd, "rb")
    proc = SimpleNamespace(stdout=stdout)
    writer = SimpleNamespace(write_bytes=lambda _: None, task_id="task_9_deadbeef")
    with caplog.at_level("WARNING", logger=worker.__name__):
        instance._drain_stream(proc, writer, threading.Event())
    assert drain_closed == [True]
    assert stdout.closed
    assert "Stream selector error for task task_9_deadbeef" in caplog.text


def test_update_task_workspace_keys_validates_paths_and_worker_skips_corrupt_rows(bus, tmp_path):
    db.init_db(bus)
    cwd = str(tmp_path)
    task, _ = db.enqueue_command("true", cwd, bus_dir=bus)
    tid = task["id"]
    bad_link = tmp_path / "bad-link"
    bad_link.symlink_to(tmp_path / "bad\nws")

    for invalid in ("", "   ", "relative/dir", f"{cwd}\x00bad", f"{cwd}\nbad", f"{cwd}/\ud800", str(bad_link)):
        with pytest.raises(ValueError):
            db.update_task_workspace_keys({tid: invalid}, bus_dir=bus)
        assert db.get_task(tid, bus_dir=bus)["workspace_key"] is None

    db.update_task_workspace_keys({tid: cwd}, bus_dir=bus)
    assert db.get_task(tid, bus_dir=bus)["workspace_key"] == os.path.realpath(cwd)

    # Worker _sync_pending_workspace_keys skips corrupt relative cwd rows instead of crashing the batch.
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    t_corrupt, _ = db.enqueue_command("true", str(outside), bus_dir=bus)
    t_outside, _ = db.enqueue_command("true", str(outside), bus_dir=bus)
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET cwd = 'relative/corrupt' WHERE id = ?", (t_corrupt["id"],))
    instance = worker.HostCommandWorker(
        worker.WorkerConfig(bus_dir=bus, allowed_roots=[str(allowed)], skip_shell_probe=True, notify=False)
    )
    instance._sync_pending_workspace_keys()
    assert db.get_task(t_corrupt["id"], bus_dir=bus)["workspace_key"] is None
    assert db.get_task(t_outside["id"], bus_dir=bus)["workspace_key"] == os.path.realpath(str(outside))


def test_prune_tasks_and_clone_snapshot_pin_logs_dir_fd(bus, tmp_path, monkeypatch):
    db.init_db(bus)
    task, _ = db.enqueue_command("true", str(tmp_path), bus_dir=bus)
    tid = task["id"]
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET status = 'done', updated_at = '2020-01-01T00:00:00Z' WHERE id = ?", (tid,))

    # Symlinked logs_dir swapped after DB open must be refused identically in dry_run=True and dry_run=False.
    outside_logs = tmp_path / "outside-logs"
    outside_logs.mkdir()
    outside_log = outside_logs / f"{tid}.log"
    outside_log.write_bytes(b"precious-log")
    logs_dir = db.get_logs_dir(bus)

    real_connect_ro = db.connect_db_readonly

    def swap_logs_after_ro(bus_dir=None):
        snap = real_connect_ro(bus_dir)
        logs_dir.rmdir()
        logs_dir.symlink_to(outside_logs)
        return snap

    with monkeypatch.context() as patch:
        patch.setattr(db, "connect_db_readonly", swap_logs_after_ro)
        res_dry = db.prune_tasks(keep_days=0, keep_min=0, dry_run=True, bus_dir=bus)
    assert res_dry["deleted_tasks"] == 1
    assert res_dry["deleted_logs"] == 0 and res_dry["freed_bytes"] == 0
    assert outside_log.read_bytes() == b"precious-log"

    with closing(sqlite3.connect(db.get_db_path(bus), isolation_level=None)) as borrowed:
        borrowed.row_factory = sqlite3.Row
        res_live = db.prune_tasks(keep_days=0, keep_min=0, dry_run=False, bus_dir=bus, conn=borrowed)
    assert res_live["deleted_tasks"] == 1
    assert res_live["deleted_logs"] == 0 and res_live["freed_bytes"] == 0
    assert outside_log.read_bytes() == b"precious-log"

    # Missing logs_dir succeeds cleanly with zero deleted logs for both dry_run=True and dry_run=False.
    logs_dir.unlink()
    logs_dir.mkdir(mode=0o700)
    t2, _ = db.enqueue_command("true", str(tmp_path), bus_dir=bus)
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET status = 'done', updated_at = '2020-01-01T00:00:00Z' WHERE id = ?", (t2["id"],))
        logs_dir.rmdir()
        res_missing_dry = db.prune_tasks(keep_days=0, keep_min=0, dry_run=True, bus_dir=bus)
        res_missing_live = db.prune_tasks(keep_days=0, keep_min=0, dry_run=False, bus_dir=bus, conn=conn)
    assert res_missing_dry["deleted_tasks"] == 1 and res_missing_dry["deleted_logs"] == 0 and res_missing_dry["freed_bytes"] == 0
    assert res_missing_live["deleted_tasks"] == 1 and res_missing_live["deleted_logs"] == 0 and res_missing_live["freed_bytes"] == 0

    # Normal prune uses pinned dir_fd in os.lstat for both dry_run=True and dry_run=False.
    logs_dir.mkdir(mode=0o700)
    t3, _ = db.enqueue_command("true", str(tmp_path), bus_dir=bus)
    log3 = db.derive_log_path(t3["id"], bus)
    log3.write_bytes(b"hello")
    with closing(db.connect_db(bus)) as conn:
        conn.execute("UPDATE tasks SET status = 'done', updated_at = '2020-01-01T00:00:00Z' WHERE id = ?", (t3["id"],))
    lstat_fds: list[int | None] = []
    real_lstat = os.lstat

    def spy_log_lstat(name, *, dir_fd=None):
        if name == log3.name:
            lstat_fds.append(dir_fd)
        return real_lstat(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", spy_log_lstat)
        assert db.prune_tasks(keep_days=0, keep_min=0, dry_run=True, bus_dir=bus)["deleted_logs"] == 1
        assert db.prune_tasks(keep_days=0, keep_min=0, dry_run=False, bus_dir=bus)["deleted_logs"] == 1
    assert len(lstat_fds) == 2 and all(fd is not None for fd in lstat_fds)
    assert not log3.exists()

    # _clone_snapshot checks logs via os.lstat("logs", dir_fd=parent) inside the pinned directory block.
    source, dest = tmp_path / "snap-bus" / "bus.db", tmp_path / "snap.db"
    source.parent.mkdir()
    source.write_bytes(b"db")
    seen_lstat_dir_fds: list[int | None] = []

    def spy_lstat(name, *, dir_fd=None):
        if name == "logs":
            seen_lstat_dir_fds.append(dir_fd)
        return real_lstat(name, dir_fd=dir_fd)

    monkeypatch.setattr(mcp_common, "_darwin_clonefileat", lambda: lambda *a: 0 if dest.write_bytes(b"db") else 0)
    monkeypatch.setattr(os, "lstat", spy_lstat)
    assert db._clone_snapshot(source, dest) is True
    assert len(seen_lstat_dir_fds) == 1 and seen_lstat_dir_fds[0] is not None
    dest.unlink()

    (source.parent / "logs").symlink_to(outside_logs)
    with pytest.raises(OSError, match="symlinked logs directory"):
        db._clone_snapshot(source, dest)
    assert len(seen_lstat_dir_fds) == 2 and seen_lstat_dir_fds[1] is not None


def test_is_cwd_allowed_handles_realpath_error_on_allowed_root(tmp_path, monkeypatch):
    valid_root = tmp_path / "valid"
    valid_root.mkdir()
    broken_root = tmp_path / "broken"
    real_realpath = os.path.realpath

    def flaky_realpath(path):
        if str(path) == str(broken_root):
            raise OSError(errno.ELOOP, "too many levels of symbolic links")
        return real_realpath(path)

    monkeypatch.setattr(os.path, "realpath", flaky_realpath)
    assert env.is_cwd_allowed(str(valid_root), [str(broken_root), str(valid_root)]) is True
    assert env.is_cwd_allowed(str(valid_root), [str(broken_root)]) is False


def test_worker_shutdown_grace_period_cancels_inflight_tasks(bus, tmp_path, caplog):
    assert 0 < worker.DEFAULT_SHUTDOWN_GRACE_SECONDS < 150.0
    cfg = worker.WorkerConfig(
        bus_dir=bus,
        allowed_roots=[str(tmp_path)],
        poll_interval=0.05,
        skip_shell_probe=True,
        notify=False,
        shutdown_grace_seconds=0.25,
    )
    instance = worker.HostCommandWorker(cfg)
    thread = threading.Thread(target=instance.run_forever, daemon=True)
    thread.start()
    try:
        wait_until(db.read_host_state, timeout=5)
        task, _ = db.enqueue_command("sleep 30 & wait", str(tmp_path), timeout_seconds=60, bus_dir=bus)
        tid = task["id"]
        pgid = wait_until(lambda: (db.get_task(tid, bus_dir=bus) or {}).get("pid"), timeout=5)

        started = time.monotonic()
        with caplog.at_level("WARNING", logger=worker.__name__):
            instance.stop()
            thread.join(timeout=8)
        assert not thread.is_alive()
        assert time.monotonic() - started < 6.0
        assert "Shutdown drain grace period" in caplog.text
        finished = db.get_task(tid, bus_dir=bus)
        assert finished["status"] == "cancelled"
        wait_until(lambda: not db._is_pgid_alive(pgid), timeout=3)
    finally:
        instance.stop()
        thread.join(timeout=5)


def test_mcp_post_enqueue_db_error_preserves_task_id_and_read_output_rejects_non_int(tmp_path, monkeypatch):
    # Post-enqueue non-busy DB error during run_host_command returns accepted=True with task_id.
    def corrupt_read(task_id):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(db, "get_task", corrupt_read)
    payload = mcp_call(mcp_server.run_host_command, "echo once", str(tmp_path), wait_seconds=1)
    assert payload["accepted"] is True
    assert payload["status"] == "unknown"
    assert payload["poll_error"] == "db_error"
    assert db.validate_task_id(payload["task_id"])

    # Direct read_output calls with non-int or bool numeric parameters return invalid_parameters, never TypeError.
    tid = payload["task_id"]
    for param in ("start_line", "end_line", "context_lines", "max_chars"):
        for bad_val in (None, "1", 1.5, True, False, []):
            assert output.read_output(tid, **{param: bad_val}) == {"error": "invalid_parameters"}
