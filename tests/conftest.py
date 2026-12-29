"""Shared test isolation, including host-only installations."""

import os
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
