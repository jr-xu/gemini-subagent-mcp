"""Shared test isolation, including host-only installations."""

import os
import sys
import time
from contextlib import closing

import pytest


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    prefixes = ("GEMINI_BUS_", "SUBAGENT_", "GEMINI_SUBAGENT_", "APP_SANDBOX_CONTAINER_ID")
    for key in tuple(os.environ):
        if key.startswith(prefixes) and key != "GEMINI_SUBAGENT_TEST_SWIFT_HELPER":
            monkeypatch.delenv(key)


def wait_until(predicate, *, timeout=5.0, interval=0.01):
    """Return the first truthy result or fail with the condition that timed out."""
    deadline = time.monotonic() + timeout
    while True:
        if value := predicate():
            return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail(f"Condition not met within {timeout}s: {predicate}")
        time.sleep(min(interval, remaining))


SHARED_PATHS = (
    ".local", ".local/share", ".local/bin", ".local/state", ".local/state/gemini-subagent",
    "Library", "Library/LaunchAgents", "custom", "custom/data/child",
)
APFS_PATHS = (".LOCAL/share", ".local/STATE", "Café")


def snapshot(root):
    return {
        str(p.relative_to(root)): (s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_mode, s.st_size)
        for p in root.rglob("*")
        if (s := p.lstat())
    }


@pytest.fixture
def anyio_backend():
    return "asyncio"


def dir_snapshot(root, pattern="*"):
    """Include contents and metadata for each matching file in one directory."""
    return {
        p.name: (s.st_mode, s.st_mtime_ns, p.read_bytes(), s.st_ino, s.st_ctime_ns)
        for p in root.glob(pattern)
        if p.is_file() and (s := p.stat())
    }


def quarantine(path, *, task_id="task_1_deadbeef", pgid=12345, reason="orphan"):
    from gemini_subagent.host import db

    bus = db.init_db()
    with closing(db.connect_db()) as conn:
        conn.execute(
            """INSERT INTO workspace_quarantine(workspace_key, task_id, pgid, quarantined_at, reason)
               VALUES (?, ?, ?, ?, ?)""",
            (str(path), task_id, pgid, db.utc_now_iso(), reason),
        )
    return bus


def list_pool_entries(mount_dir=None, state_dir=None):
    from gemini_subagent.mcp_common import same_workspace
    from gemini_subagent.subagent import db

    mount_dir = db._absolute(mount_dir, "mount_dir") if mount_dir is not None else None
    darwin_filter = sys.platform == "darwin" and mount_dir is not None
    params = () if mount_dir is None or darwin_filter else (mount_dir,)
    where = "WHERE mount_dir=?" if params else ""
    if db._regular_info(db.get_db_path(state_dir)) is None:
        return []
    with closing(db.connect_db(state_dir)) as conn:
        return [
            dict(row)
            for row in conn.execute(f"SELECT * FROM conv_pool {where} ORDER BY updated_at DESC, rowid DESC", params)
            if not darwin_filter or same_workspace(row["mount_dir"], mount_dir)
        ]
