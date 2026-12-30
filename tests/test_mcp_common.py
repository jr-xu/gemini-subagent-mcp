"""Offline tests for primitives shared by the two service roles."""

import ctypes
import errno
import fcntl
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import dir_snapshot

from gemini_subagent import mcp_common as common


def test_import_is_role_independent():
    code = """
import sys
import gemini_subagent.mcp_common as common
assert common.__file__ == sys.argv[1]
for role in ('host', 'subagent', 'vm_bridge'):
    prefix = 'gemini_subagent.' + role
    assert not any(name == prefix or name.startswith(prefix + '.') for name in sys.modules)
"""
    subprocess.run(
        [sys.executable, "-B", "-c", code, common.__file__],
        env={**os.environ, "PYTHONPATH": str(Path(common.__file__).parents[1])},
        check=True,
    )


def test_path_folding(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert common.fold_path("Café/ß") == "Café/ß"
    assert common.fold_path("Café/ß", darwin_only=False) == "cafe\u0301/ss"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert common.fold_path("Café/ß") == "cafe\u0301/ss"


def test_overlap_components_and_symlinks(tmp_path, monkeypatch):
    parent = tmp_path / "b"
    parent.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(parent)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert common.paths_overlap(str(parent), str(parent))
    assert common.paths_overlap("~/b", str(link / "new" / "child"))
    assert common.paths_overlap(str(link / "new"), str(parent))
    assert not common.paths_overlap(str(parent), str(tmp_path / "bc"))
    assert not common.paths_overlap(str(parent / "missing"), str(tmp_path / "other" / "missing"))


@pytest.mark.parametrize("bad", [None, 1, "", "  ", "/x\0", "/x\n", "/x\t", "/x\x7f"])
def test_overlap_invalid_paths(bad):
    assert not common.paths_overlap(bad, "/")
    assert not common.paths_overlap("/", bad)


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_overlap_resolution_failure(monkeypatch, error):
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", Mock(side_effect=error))
        assert not common.paths_overlap("/a", "/a/b")


def test_overlap_existing_aliases_require_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    root, alias = tmp_path / "Café", tmp_path / "CAFE\u0301"
    root.mkdir()
    alias.mkdir(exist_ok=True)
    same = root.samefile(alias)
    assert common.paths_overlap(str(root), str(alias / "child")) is same
    assert common.paths_overlap(str(alias / "future"), str(root / "FUTURE" / "src")) is same
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "samefile", lambda a, b: False)
        assert not common.paths_overlap(str(root / "future"), str(alias / "Future" / "sub"))


def test_existing_root_cannot_match_missing_case_variant(tmp_path, monkeypatch):
    root, missing = tmp_path / "Repo", tmp_path / "REPO"
    root.mkdir()
    samefile, lexists = os.path.samefile, os.path.lexists

    # Simulate case-sensitive APFS even on a case-insensitive test volume.
    def case_sensitive_samefile(a, b):
        if missing in (a, b):
            raise FileNotFoundError(missing)
        return samefile(a, b)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "samefile", case_sensitive_samefile)
    monkeypatch.setattr(os.path, "lexists", lambda p: p != missing and lexists(p))
    for a, b in ((root, missing), (missing, root)):
        assert not common.same_workspace(str(a), str(b))
        assert not common.paths_overlap(str(a / "Future"), str(b / "future"))
        assert common.relative_to_parent(a / "child", b) is None


def test_overlap_missing_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    path = tmp_path / "Café" / "Docs"
    alias = tmp_path / "CAFE\u0301" / "docs"
    assert common.paths_overlap(str(path), str(alias / "sub"))
    assert common.paths_overlap(str(alias / "sub"), str(path))
    assert not common.paths_overlap(str(path), str(alias.parent / "other"))
    assert not common.paths_overlap(str(path), str(tmp_path / "elsewhere" / alias.name))
    monkeypatch.setattr(sys, "platform", "linux")
    assert not common.paths_overlap(str(path), str(alias / "sub"))


@pytest.mark.parametrize("tail", ["Child", "Child/Sub/Dir", "Child/Sub/Dir/Leaf"])
def test_firmlink_containment_is_independent_of_path_depth(tmp_path, monkeypatch, tail):
    # The volume spelling of the parent can be longer, equal or shorter.
    parent = tmp_path / "System/Volumes/Data/mount"
    alias = tmp_path / "mount"
    parent.mkdir(parents=True)
    alias.mkdir()
    samefile = os.path.samefile
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "samefile", lambda x, y: {x, y} == {parent, alias} or samefile(x, y))

    for root, other in ((parent, alias), (alias, parent)):
        child = other / tail
        assert common.paths_overlap(str(root), str(child))
        assert common.paths_overlap(str(child), str(root))
        assert not common.paths_overlap(str(root / "other"), str(child))
        assert common.relative_to_parent(other, root) == Path(".")
        assert common.relative_to_parent(child, root) == Path(tail)
        assert common.relative_to_parent(root, child) is None
        assert common.relative_to_parent(child, root / "other") is None
        assert common.relative_to_parent(other / "new" / tail, root / "NEW") == Path(tail)
        assert common.paths_overlap(str(other / "new" / tail), str(root / "NEW"))


@pytest.mark.skipif(sys.platform != "darwin", reason="requires a macOS data volume")
def test_real_data_volume_firmlink(tmp_path):
    root = tmp_path.resolve()
    volume = Path("/System/Volumes/Data") / root.relative_to("/")
    if not volume.exists() or not volume.samefile(root):
        pytest.skip("temporary directory has no data volume alias")
    child = root / "Child"
    child.mkdir()
    assert common.paths_overlap(str(volume), str(child))
    assert common.paths_overlap(str(child), str(volume))
    assert common.relative_to_parent(child, volume) == Path("Child")
    assert common.relative_to_parent(volume / child.name, root) == Path("Child")
    assert common.relative_to_parent(volume, root) == Path(".")
    assert not common.paths_overlap(str(volume / "Sibling"), str(child))


def test_relative_to_parent_lexical_fast_path(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "samefile", Mock(side_effect=AssertionError("unexpected filesystem lookup")))
    assert common.relative_to_parent(str(tmp_path), tmp_path) == Path(".")
    assert common.relative_to_parent(tmp_path / "Foo/Bar", str(tmp_path) + "/") == Path("Foo/Bar")
    assert common.relative_to_parent("/Work/Repo", "/") == Path("Work/Repo")


@pytest.mark.parametrize("bad", [None, 1, "", ".", "rel", "~/x", "/a/../b", "/..", "/a\0", "/a\n", "/a\x7f"])
def test_relative_to_parent_rejects_invalid_paths(bad):
    assert common.relative_to_parent(bad, "/") is None
    assert common.relative_to_parent("/a/b", bad) is None
    assert common.relative_to_parent(bad, bad) is None


def test_relative_to_parent_darwin_alias_preserves_tail(tmp_path, monkeypatch):
    root = tmp_path / "Café"
    alias = tmp_path / "CAFE\u0301"
    tail = Path("MiXeD/De\u0301tail")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert common.relative_to_parent(alias / "future" / tail, root / "Future") == tail
    assert common.relative_to_parent(alias, root) == Path(".")
    assert common.relative_to_parent(tmp_path / "Caféteria", root) is None
    root.mkdir()
    alias.mkdir(exist_ok=True)
    expected = tail if root.samefile(alias) else None
    assert common.relative_to_parent(alias / tail, root) == expected
    monkeypatch.setattr(os.path, "samefile", lambda a, b: False)
    assert common.relative_to_parent(alias / tail, root) is None
    monkeypatch.setattr(os.path, "samefile", Mock(side_effect=PermissionError))
    assert common.relative_to_parent(alias / tail, root) is None
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os.path, "samefile", Mock(side_effect=AssertionError("unexpected alias lookup")))
    assert common.relative_to_parent(alias / tail, root) is None
    assert common.relative_to_parent(tmp_path / "Caféteria", root) is None


def test_normalize_roots_preserves_first_occurrence(tmp_path):
    link = tmp_path / "alias"
    root = tmp_path / "project A"
    root.mkdir()
    link.symlink_to(root)
    values = [f" {link} ", str(tmp_path), str(root), f"{root}/."]
    expected = [str(root.resolve()), str(tmp_path.resolve())]
    assert common.normalize_allowed_roots(iter(values)) == (expected, True)
    assert common.normalize_allowed_roots([]) == ([], True)
    assert common.parse_allowed_roots_env(os.pathsep.join(values)) == (expected, True)
    assert common.normalize_allowed_roots(str(root)) == ([], False)
    assert common.parse_allowed_roots_env(str(root)) == (expected[:1], True)


@pytest.mark.parametrize("bad", [None, 1, "", " ", ".", "~/src", "rel", "/a/../b", "/a\0", "/a\n", "/a\ud800"])
def test_one_bad_root_invalidates_entire_list(bad):
    assert common.normalize_allowed_roots(["/ok", bad]) == ([], False)


@pytest.mark.parametrize("bad", [None, 1, {}, "", " ", "/a::/b", "/a:", ":/a", "/a:rel", "/a/..", "/a\t", "/a\x7f"])
def test_invalid_env_and_non_sequence_roots(bad):
    assert common.parse_allowed_roots_env(bad) == ([], False)
    assert common.normalize_allowed_roots(bad) == ([], False)


def test_resolved_env_root_must_round_trip(tmp_path):
    link = tmp_path / "root"
    for target in ("bad:name", "bad\tname"):
        link.symlink_to(tmp_path / target)
        assert common.parse_allowed_roots_env(str(link)) == ([], False)
        link.unlink()


def test_quarantine_preserves_entries_and_deduplicates_keys():
    rows = ({"workspace_key": "/x", "cwd": "/ignored", "pid": 8}, {"cwd": "/y"}, {"workspace_key": "", "cwd": "/x"})
    assert common.validate_quarantined_workspaces(rows) == list(rows)
    assert common.extract_quarantine_keys(iter(rows)) == {"/x", "/y"}
    assert common.extract_quarantine_keys([{"workspace_key": None, "cwd": "/y"}]) == {"/y"}
    assert common.validate_quarantined_workspaces([]) == []
    assert common.extract_quarantine_keys([]) == set()


@pytest.mark.parametrize(
    "bad",
    [None, {}, "", 2, True, [None], [{}], [{"workspace_key": 1}], [{"workspace_key": ["bad"]}], [{"cwd": False}], [{"cwd": 1}]],
)
def test_invalid_quarantine_structure(bad):
    assert common.validate_quarantined_workspaces(bad) is None
    assert common.extract_quarantine_keys(bad) is None


@pytest.mark.parametrize("key", ["", "  ", "/x\0", "/x\n", "/x\t", "/x\x7f", "/x\ud800", "/x\udcff"])
@pytest.mark.parametrize("field", ["workspace_key", "cwd"])
def test_invalid_quarantine_key_invalidates_all_entries(key, field):
    rows = [{"workspace_key": "/ok"}, {field: key}]
    assert common.validate_quarantined_workspaces(rows) is None
    assert common.extract_quarantine_keys(rows) is None


@pytest.mark.parametrize(
    "raw", [None, 20260101, "", "   ", "invalid", "9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]
)
def test_parse_iso_utc_rejects_invalid_or_overflowing_timestamps(raw):
    assert common.parse_iso_utc(raw) is None


@pytest.mark.parametrize(
    "raw", ["2026-01-01T18:04:05", "2026-01-01T18:04:05Z", "  2026-01-02T03:04:05+09:00  ", "2026-01-01T10:04:05-08:00"]
)
def test_parse_iso_utc_normalizes_whitespace_and_timezone(raw):
    parsed = common.parse_iso_utc(raw)
    assert parsed == datetime(2026, 1, 1, 18, 4, 5, tzinfo=timezone.utc)
    assert parsed.tzinfo is timezone.utc


def test_boot_epoch_sysctl(monkeypatch):
    def read_boot(name, value, size, new, length):
        assert (name, new, length) == (b"kern.boottime", None, 0)
        assert size._obj.value == ctypes.sizeof(value._obj)
        value._obj.tv_sec, value._obj.tv_usec = 1234, 567890
        return 0

    sysctl = Mock(side_effect=read_boot)
    cdll = Mock(return_value=SimpleNamespace(sysctlbyname=sysctl))
    monkeypatch.setattr(ctypes, "CDLL", cdll)
    monkeypatch.setattr(sys, "platform", "linux")
    assert common.system_boot_epoch() is None
    cdll.assert_not_called()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert common.system_boot_epoch() == pytest.approx(1234.567890)
    cdll.assert_called_once_with(None)
    assert sysctl.argtypes == [
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    assert sysctl.restype is ctypes.c_int
    sysctl.side_effect = [-1, OSError()]
    assert common.system_boot_epoch() is None
    assert common.system_boot_epoch() is None


NOW = datetime(2026, 4, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("age, fresh", [(-60.01, False), (-60, True), (1.26, True), (90, True), (90.01, False)])
def test_liveness_window_before_rounding(age, fresh):
    state = {"heartbeat_at": (NOW - timedelta(seconds=age)).isoformat()}
    assert common.compute_service_liveness(state, now_utc=NOW, boot_epoch=0) == (fresh, round(age, 1))


@pytest.mark.parametrize(
    "state",
    [
        None,
        {},
        {"unknown": 1},
        {"heartbeat_at": "bad", "heartbeat": NOW.isoformat()},
        {"last_heartbeat_at": NOW.isoformat()},
        {"last_heartbeat": NOW.isoformat()},
        {"heartbeat": NOW.isoformat()},
    ],
)
def test_missing_or_invalid_first_heartbeat(state):
    assert common.compute_service_liveness(state) == (False, None)


def test_liveness_boot_grace_and_custom_limits(monkeypatch):
    state = {"heartbeat_at": (NOW - timedelta(seconds=10)).isoformat()}
    boot = Mock(return_value=NOW.timestamp())
    monkeypatch.setattr(common, "system_boot_epoch", boot)
    assert common.compute_service_liveness(state, now_utc=NOW) == (False, 10)
    assert common.compute_service_liveness(state, now_utc=NOW, boot_epoch=NOW.timestamp() - 5) == (True, 10)
    assert common.compute_service_liveness(state, now_utc=NOW, check_boot=False) == (True, 10)
    assert common.compute_service_liveness(state, now_utc=NOW.replace(tzinfo=None), check_boot=False) == (True, 10)
    assert common.compute_service_liveness(state, now_utc=NOW, check_boot=False, max_age_sec=9) == (False, 10)
    earlier = NOW - timedelta(seconds=15)
    assert common.compute_service_liveness(state, now_utc=earlier, check_boot=False, future_skew_sec=4) == (False, -5)
    boot.assert_called_once_with()


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_private_dirs_and_files_use_descriptor_permissions(tmp_path, monkeypatch):
    existing = tmp_path / "existing"
    existing.mkdir()
    existing.chmod(0o755)
    target = existing / "new" / "state"
    old_umask = os.umask(0)
    try:
        assert common.ensure_private_dir(target) == target
    finally:
        os.umask(old_umask)
    assert _mode(existing) == 0o755
    assert _mode(target.parent) == _mode(target) == 0o700
    path = target / "queue.db"
    common.ensure_private_file(path)
    assert not path.exists()
    common.ensure_private_file(path, create=True)
    assert _mode(path) == 0o600
    path.write_bytes(b"keep")
    target.chmod(0o777)
    path.chmod(0o666)
    with monkeypatch.context() as patch:
        patch.setattr(os, "chmod", Mock(side_effect=AssertionError("path-based chmod")))
        common.ensure_private_dir(target)
        common.ensure_private_file(path)
    assert _mode(target) == 0o700
    assert _mode(path) == 0o600
    assert path.read_bytes() == b"keep"


def test_refuse_foreign_ownership(tmp_path, monkeypatch):
    path = tmp_path / "state"
    path.write_text("{}")
    path.chmod(0o644)
    wrong_uid = os.geteuid() + 1
    with monkeypatch.context() as patch:
        patch.setattr(os, "geteuid", lambda: wrong_uid)
        with pytest.raises(OSError):
            common.ensure_private_dir(tmp_path)
        with pytest.raises(OSError):
            common.ensure_private_file(path)
        assert common.read_private_json(path) is None
    assert _mode(path) == 0o644


@pytest.mark.parametrize("kind", ["symlink", "dangling", "hardlink", "fifo", "directory"])
def test_refuse_unsafe_files_without_touching_target(tmp_path, kind):
    target = tmp_path / "original"
    target.write_text('{"ok": true}')
    target.chmod(0o644)
    path = tmp_path / "state"
    if kind == "symlink":
        path.symlink_to(target)
    elif kind == "dangling":
        path.symlink_to(tmp_path / "missing")
    elif kind == "hardlink":
        path.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    assert common.read_private_json(path) is None
    for create in (True, False):
        with pytest.raises(OSError):
            common.ensure_private_file(path, create=create)
    with pytest.raises(OSError):
        common.write_private_json(path, {"bad": True})
    with pytest.raises(OSError):
        common.acquire_exclusive_lock(path)
    assert target.read_text() == '{"ok": true}'
    assert _mode(target) == 0o644
    assert not (tmp_path / "missing").exists()


def test_symlinked_directory_cannot_redirect_state(tmp_path):
    target, link = tmp_path / "real", tmp_path / "alias"
    target.mkdir()
    target.chmod(0o755)
    link.symlink_to(target)
    path = link / "data"
    (target / "data").write_text("{}")
    for directory in (link, link / "nested"):
        with pytest.raises(OSError):
            common.ensure_private_dir(directory)
    with pytest.raises(OSError):
        common.ensure_private_file(path, create=True)
    with pytest.raises(OSError):
        common.write_private_json(path, {})
    with pytest.raises(OSError):
        common.acquire_exclusive_lock(path)
    assert common.read_private_json(path) is None
    assert _mode(target) == 0o755
    assert not (target / "nested").exists()


@pytest.mark.parametrize(
    "ensure",
    [common.ensure_private_file, lambda p: common.ensure_sqlite_files_private(p, lock=threading.Lock())],
)
def test_private_checks_reject_unsafe_parents_even_for_missing_files(tmp_path, ensure):
    real, alias, dangling = tmp_path / "real", tmp_path / "alias", tmp_path / "dangling"
    (real / "state").mkdir(parents=True)
    alias.symlink_to(real)
    dangling.symlink_to(tmp_path / "absent")
    ensure(tmp_path / "absent/queue.db")
    for parent in (alias, alias / "state", dangling, real / ".."):
        with pytest.raises(OSError) as exc:
            ensure(parent / "queue.db")
        assert not isinstance(exc.value, FileNotFoundError)
    (real / "state/queue.db").touch(mode=0o600)
    with pytest.raises(OSError):
        ensure(alias / "state/queue.db")


def test_sqlite_private_files_and_missing_sidecars_never_opened(tmp_path, monkeypatch):
    db = tmp_path / "queue.db"
    files = [db, tmp_path / "queue.db-wal", tmp_path / "queue.db-shm", tmp_path / "queue.db-journal"]
    for path in files:
        path.touch()
        path.chmod(0o600)
    original_open = os.open

    def directories_only(name, flags, *args, **kwargs):
        assert flags & os.O_DIRECTORY, f"unexpected file open: {name}"
        return original_open(name, flags, *args, **kwargs)

    lock = threading.Lock()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", directories_only)
        common.ensure_sqlite_files_private(db, lock=lock)
        for path in reversed(files):
            path.unlink()
            common.ensure_sqlite_files_private(db, lock=lock)
    assert not list(tmp_path.iterdir())


def test_sqlite_private_check_preserves_process_byte_range_locks(tmp_path):
    db, shm = tmp_path / "queue.db", tmp_path / "queue.db-shm"
    with db.open("wb") as database, shm.open("wb") as index:
        for stream in (database, index):
            os.fchmod(stream.fileno(), 0o600)
            fcntl.lockf(stream, fcntl.LOCK_EX, 1)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(common.ensure_sqlite_files_private, db, lock=threading.Lock()).result(timeout=5)
        # POSIX record locks are process-wide. Only a separate process can probe them.
        code = """
import errno, fcntl, sys
for path in sys.argv[1:]:
    with open(path, "r+b") as stream:
        try:
            fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
        except OSError as exc:
            assert exc.errno in (errno.EAGAIN, errno.EACCES)
        else:
            raise AssertionError(f"lost lock on {path}")
"""
        subprocess.run([sys.executable, "-B", "-c", code, db, shm], check=True, timeout=10)


def test_sqlite_tightens_only_selected_files_under_supplied_lock(tmp_path, monkeypatch):
    db, wal, shm, journal = (tmp_path / f"queue.db{s}" for s in ("", "-wal", "-shm", "-journal"))
    for path in (db, wal, shm, journal):
        path.write_bytes(b"keep")
        path.chmod(0o644)

    lock = threading.Lock()
    lstat = os.lstat
    fchmod = os.fchmod
    repaired = []

    def checked_lstat(name, *, dir_fd):
        assert lock.locked()
        assert os.path.samestat(os.fstat(dir_fd), tmp_path.stat())
        return lstat(name, dir_fd=dir_fd)

    def checked_repair(fd, mode):
        assert lock.locked()
        repaired.append(os.fstat(fd).st_ino)
        fchmod(fd, mode)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", checked_lstat)
        patch.setattr(os, "fchmod", checked_repair)
        common.ensure_sqlite_files_private(db, lock=lock, sidecars=("-wal", "-shm"))
    assert not lock.locked()
    assert repaired == [path.stat().st_ino for path in (db, wal, shm)]
    assert _mode(db) == _mode(wal) == _mode(shm) == 0o600
    assert _mode(journal) == 0o644
    common.ensure_sqlite_files_private(db, lock=threading.RLock())
    assert _mode(journal) == 0o600
    assert all(path.read_bytes() == b"keep" for path in (db, wal, shm, journal))


def test_sqlite_tightening_pins_parent_across_rename(tmp_path, monkeypatch):
    state, moved = tmp_path / "state", tmp_path / "moved"
    state.mkdir()
    db = state / "queue.db"
    for name in (db.name, db.name + "-wal"):
        (state / name).touch()
        (state / name).chmod(0o644)
    lstat = os.lstat

    def swap_parent(name, **kwargs):
        info = lstat(name, **kwargs)
        if Path(name).name == db.name:
            state.rename(moved)
            state.mkdir()
            db.touch()
            db.chmod(0o644)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", swap_parent)
        common.ensure_sqlite_files_private(db, lock=threading.Lock())
    assert _mode(db) == 0o644
    assert _mode(moved / db.name) == _mode(moved / "queue.db-wal") == 0o600


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "foreign"])
def test_sqlite_rejects_unsafe_private_entries(tmp_path, monkeypatch, suffix, kind):
    target = tmp_path / "target"
    target.write_bytes(b"unchanged")
    target.chmod(0o600)
    db = tmp_path / "queue.db"
    entry = Path(f"{db}{suffix}")
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(entry, 0o600)
    else:
        entry.touch(mode=0o600)
        monkeypatch.setattr(os, "geteuid", Mock(return_value=os.geteuid() + 1))
    monkeypatch.setattr(os, "fchmod", Mock(side_effect=AssertionError("unsafe chmod")))
    with pytest.raises(OSError):
        common.ensure_sqlite_files_private(db, lock=threading.Lock())
    assert target.read_bytes() == b"unchanged"
    assert _mode(target) == 0o600


def test_unlink_private_files_counts_only_successful_removals(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    assert common.unlink_private_files_in_dir(logs, ["missing"]) == 0
    logs.mkdir()
    for name in ("one", "two", "gone", "keep"):
        (logs / name).touch()
    unlink = os.unlink

    def checked_unlink(name, *, dir_fd):
        assert os.path.samestat(logs.stat(), os.fstat(dir_fd))
        unlink(name, dir_fd=dir_fd)
        if name == "gone":
            raise FileNotFoundError(name)  # Simulate removal by a competing cleaner.

    monkeypatch.setattr(os, "unlink", checked_unlink)
    names = iter(["missing", "one", "one", "gone", "two"])
    assert common.unlink_private_files_in_dir(logs, names) == 2
    assert list(logs.iterdir()) == [logs / "keep"]


def test_unlink_private_files_pins_directory_across_rename(tmp_path):
    logs, moved, other = tmp_path / "logs", tmp_path / "moved", tmp_path / "other"
    for directory in (logs, other):
        directory.mkdir()
        (directory / "app.log").touch()

    def names():
        logs.rename(moved)
        logs.symlink_to(other)
        yield "app.log"

    assert common.unlink_private_files_in_dir(logs, names()) == 1
    assert not (moved / "app.log").exists()
    with pytest.raises(OSError):
        common.unlink_private_files_in_dir(logs, ["app.log"])
    assert (other / "app.log").exists()


@pytest.mark.parametrize("bad", [None, "", ".", "..", "../outside", "dir/file", "./file", "file/", "a\0b", "a\nb"])
def test_unlink_private_files_rejects_invalid_basename(tmp_path, bad):
    logs = tmp_path / "logs"
    logs.mkdir()
    outside = tmp_path / "outside"
    outside.touch()
    for name in (bad, str(outside)):
        with pytest.raises(ValueError):
            common.unlink_private_files_in_dir(logs, [name])
    assert outside.exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory", "foreign"])
def test_unlink_private_files_rejects_unsafe_entries(tmp_path, monkeypatch, kind):
    target = tmp_path / "original"
    target.write_bytes(b"keep")
    entry = tmp_path / "log"
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(entry)
    elif kind == "directory":
        entry.mkdir()
    else:
        entry.touch()
        info = entry.lstat()
        foreign = SimpleNamespace(st_mode=info.st_mode, st_nlink=1, st_uid=info.st_uid + 1)
        monkeypatch.setattr(os, "lstat", Mock(return_value=foreign))
    with pytest.raises(OSError):
        common.unlink_private_files_in_dir(tmp_path, [entry.name])
    assert entry.exists()
    assert target.read_bytes() == b"keep"


def test_atomic_json_write_and_failed_sync(tmp_path, monkeypatch):
    path = tmp_path / "new" / "state.json"
    assert common.read_private_json(path) is None
    assert not path.parent.exists()
    assert common.write_private_json(path, {"old": True}) == path
    payload = {"test": "雪\ud800"}
    with path.open("rb") as old:
        common.write_private_json(path, payload)
        assert old.read() == b'{"old": true}'
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700
    assert common.read_private_json(path) == payload
    size = path.stat().st_size
    assert common.read_private_json(path, max_bytes=size) == payload
    assert common.read_private_json(path, max_bytes=size - 1) is None
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("sync failed")))
    with pytest.raises(OSError, match="sync failed"):
        common.write_private_json(path, {"new": True})
    assert list(path.parent.iterdir()) == [path]
    assert common.read_private_json(path) == payload


@pytest.mark.parametrize("fail", [False, True])
def test_json_write_pins_parent_through_replace_and_cleanup(tmp_path, monkeypatch, fail):
    parent, moved = tmp_path / "state", tmp_path / "original"
    path = parent / "heartbeat.json"
    common.write_private_json(path, {"old": True})
    lstat = os.lstat

    def swap_after_check(name, **kwargs):
        info = lstat(name, **kwargs)
        if name == path.name and kwargs.get("dir_fd") is not None:
            parent.rename(moved)
            parent.mkdir()
            path.write_bytes(b"untouched")
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", swap_after_check)
        if fail:
            with pytest.raises(TypeError):
                common.write_private_json(path, {"new": object()})
        else:
            common.write_private_json(path, {"new": True})
    assert list(parent.iterdir()) == [path] and path.read_bytes() == b"untouched"
    assert list(moved.iterdir()) == [moved / path.name]
    assert common.read_private_json(moved / path.name) == ({"old": True} if fail else {"new": True})


@pytest.mark.parametrize("data", [b"[]", b"null", b"\xff", b"{", b"[" * 3000 + b"]" * 3000, b"{}" + b" " * (2 * 1024 * 1024)])
def test_read_rejects_bad_or_oversized_json(tmp_path, data):
    path = tmp_path / "state"
    path.write_bytes(data)
    assert common.read_private_json(path) is None


def test_liveness_ignores_legacy_heartbeat_keys():
    state = {"heartbeat_at": None, "last_heartbeat_at": "", "heartbeat": (NOW - timedelta(seconds=5)).isoformat()}
    assert common.compute_service_liveness(state, now_utc=NOW, boot_epoch=0) == (False, None)


def test_darwin_tmp_prefix_and_sentinel_and_request_id(tmp_path, monkeypatch):
    if sys.platform == "darwin":
        root_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            assert common.expand_darwin_system_alias(root_fd, ("tmp", "probe")) == ("private", "tmp", "probe")
            assert common.expand_darwin_system_alias(root_fd, ("var", "folders")) == ("private", "var", "folders")
            assert common.expand_darwin_system_alias(root_fd, ("Users", "probe")) == ("Users", "probe")
        finally:
            os.close(root_fd)
        probe = tmp_path / "probe"
        assert common.ensure_private_dir(probe) == probe
        common.write_private_json(probe / "s.json", {"k": 1}, indent=2)
        assert common.read_private_json(probe / "s.json") == {"k": 1}
    # Hardened root-alias checks reject non-root or group/world-writable symlinks and non-darwin platforms.
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "darwin")
        patch.setattr(os, "readlink", lambda name, *, dir_fd: f"private/{name}")
        patch.setattr(os, "lstat", lambda name, *, dir_fd: SimpleNamespace(st_mode=stat.S_IFLNK | 0o755, st_uid=0))
        assert common.expand_darwin_system_alias(0, ("tmp", "x")) == ("private", "tmp", "x")
        patch.setattr(os, "lstat", lambda name, *, dir_fd: SimpleNamespace(st_mode=stat.S_IFLNK | 0o755, st_uid=501))
        assert common.expand_darwin_system_alias(0, ("tmp", "x")) == ("tmp", "x")
        patch.setattr(os, "lstat", lambda name, *, dir_fd: SimpleNamespace(st_mode=stat.S_IFLNK | 0o775, st_uid=0))
        assert common.expand_darwin_system_alias(0, ("tmp", "x")) == ("tmp", "x")
        patch.setattr(sys, "platform", "linux")
        assert common.expand_darwin_system_alias(0, ("tmp", "x")) == ("tmp", "x")
    # Sentinel checks
    sent = tmp_path / "ax_check.request"
    assert common.consume_private_sentinel(tmp_path, "ax_check.request") is False
    sent.write_text("1")
    assert common.consume_private_sentinel(tmp_path, "ax_check.request") is True
    assert not sent.exists()
    (tmp_path / "dir_sentinel").mkdir()
    assert common.consume_private_sentinel(tmp_path, "dir_sentinel") is False
    link = tmp_path / "sym_sentinel"
    link.symlink_to(tmp_path / "missing")
    assert common.consume_private_sentinel(tmp_path, "sym_sentinel") is False
    # Request id + utf8 + workspace helpers
    assert common.validate_request_id(None) is None
    assert common.validate_request_id("  ", allow_blank_as_none=True) is None
    with pytest.raises(ValueError):
        common.validate_request_id("  ")
    with pytest.raises(ValueError):
        common.validate_request_id("bad\u00a0id")
    with pytest.raises(ValueError):
        common.validate_request_id("bad\tid", allow_blank_as_none=True)
    assert common.validate_request_id("req-123") == "req-123"
    assert common.validate_utf8_text("ok") is None
    assert common.validate_utf8_text("bad\ud800") is not None
    assert common.validate_utf8_text("a\nb", reject_control_chars=False) is None
    assert common.validate_utf8_text("a\nb", reject_control_chars=True) is not None
    assert common.same_workspace(str(tmp_path), str(tmp_path))
    assert common.workspace_mutex_key(str(tmp_path)) == common.fold_path(os.path.realpath(tmp_path))
    assert common.utc_now_iso().endswith("+00:00")


def test_json_read_rejects_growth_after_stat(tmp_path, monkeypatch):
    path = tmp_path / "state"
    path.write_bytes(b"{}")
    fdopen = os.fdopen

    def grow(fd, *args, **kwargs):
        with path.open("ab") as writer:
            writer.write(b" ")
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", grow)
    assert common.read_private_json(path, max_bytes=2) is None


def test_stream_setup_failure_closes_raw_fds_and_removes_partial_files(tmp_path, monkeypatch):
    source = tmp_path / "original"
    source.write_bytes(b"{}")
    dest = tmp_path / "copy"
    failed = Mock(side_effect=OSError("stream setup failed"))
    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", failed)
        patch.setattr(common, "_darwin_clonefileat", lambda: None)
        with pytest.raises(OSError, match="stream setup failed"):
            common.write_private_json(source, {})
        with pytest.raises(OSError, match="stream setup failed"):
            common.copy_sqlite_files(source, dest, busy_timeout_ms=0)
        assert common.read_private_json(source) is None
        with pytest.raises(OSError, match="stream setup failed"):
            common.acquire_exclusive_lock(source)
    assert failed.call_count == 4
    for call in failed.call_args_list:
        with pytest.raises(OSError):
            os.fstat(call.args[0])
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == b"{}"


def test_snapshot_destination_stream_failure_closes_fd_and_removes_copy(tmp_path, monkeypatch):
    source, dest = tmp_path / "db", tmp_path / "copy"
    source.write_bytes(b"content")
    fdopen = os.fdopen
    failed = []

    def fail_writer(fd, mode, **kwargs):
        if mode == "wb":
            failed.append(fd)
            raise OSError("writer failed")
        return fdopen(fd, mode, **kwargs)

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: None)
    monkeypatch.setattr(os, "fdopen", fail_writer)
    with pytest.raises(OSError, match="writer failed"):
        common.copy_sqlite_files(source, dest, busy_timeout_ms=0)
    assert not dest.exists()
    with pytest.raises(OSError) as exc:
        os.fstat(failed[0])
    assert exc.value.errno == errno.EBADF


def test_exclusive_lock_conflict_and_reacquisition(tmp_path):
    path = tmp_path / "service" / "pid.lock"
    with common.acquire_exclusive_lock(path) as held:
        assert _mode(path) == 0o600
        assert path.read_text() == f"{os.getpid()}\n"
        held.write("first holder")
        held.flush()
        with pytest.raises(RuntimeError) as exc:
            common.acquire_exclusive_lock(path, label="worker")
        assert str(exc.value) == f"Another worker holds {path}"
        assert path.read_text().endswith("first holder")
    with common.acquire_exclusive_lock(path):
        assert path.read_text() == f"{os.getpid()}\n"


def test_enable_wal_retries_lock_and_restores_timeout(tmp_path, monkeypatch):
    path = tmp_path / "queue.db"
    with closing(sqlite3.connect(path)) as blocker, closing(sqlite3.connect(path)) as conn:
        blocker.execute("CREATE TABLE queue(id)")
        blocker.execute("BEGIN EXCLUSIVE")
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            common.enable_sqlite_wal(conn, busy_timeout_ms=0)
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
        release = Mock(side_effect=lambda delay: blocker.rollback())
        monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: 0, sleep=release))
        common.enable_sqlite_wal(conn, busy_timeout_ms=100)
        release.assert_called_once()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        statements = []
        conn.set_trace_callback(statements.append)
        common.enable_sqlite_wal(conn, busy_timeout_ms=100)
        assert not any("journal_mode=WAL" in s for s in statements)


def test_wal_mode_refusal_is_not_retried(monkeypatch):
    monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: 0, sleep=Mock(side_effect=AssertionError)))
    with closing(sqlite3.connect(":memory:")) as conn, pytest.raises(sqlite3.OperationalError, match="enable WAL"):
        common.enable_sqlite_wal(conn, busy_timeout_ms=100)


@pytest.mark.parametrize("wal", [True, False])
def test_readonly_snapshot_is_independent_and_does_not_mutate_source(tmp_path, wal):
    path = tmp_path / "queue #?.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        if wal:
            common.enable_sqlite_wal(writer, busy_timeout_ms=100)
            writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE queue(id)")
        writer.execute("INSERT INTO queue VALUES (1)")
        assert Path(f"{path}-wal").exists() is wal
        before = dir_snapshot(tmp_path)
        with closing(common.connect_sqlite_readonly(path, busy_timeout_ms=100, verify_dirs=[tmp_path / "logs"])) as db:
            assert isinstance(db, common.SnapshotConnection)
            assert db.source_journal_mode == ("wal" if wal else "delete")
            assert db.row_factory is sqlite3.Row
            assert db.execute("PRAGMA database_list").fetchone()["file"] == ""
            assert db.execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                db.execute("DELETE FROM queue")
            assert dir_snapshot(tmp_path) == before
            writer.execute("INSERT INTO queue VALUES (2)")
            assert [r["id"] for r in db.execute("SELECT * FROM queue")] == [1]


def test_readonly_checks_ancestors_before_treating_missing_db_as_uninitialized(tmp_path):
    real, alias = tmp_path / "real", tmp_path / "alias"
    (real / "state").mkdir(parents=True)
    alias.symlink_to(real)
    for parent in (alias / "state", real / ".."):
        with pytest.raises(OSError) as exc:
            common.connect_sqlite_readonly(parent / "missing.db", busy_timeout_ms=0)
        assert not isinstance(exc.value, FileNotFoundError)
    db = real / "queue.db"
    db.touch()
    for directory in (alias / "state", alias / "missing", real / ".."):
        with pytest.raises(OSError) as exc:
            common.connect_sqlite_readonly(db, busy_timeout_ms=0, verify_dirs=[tmp_path / "absent", directory])
        assert not isinstance(exc.value, FileNotFoundError)


def test_readonly_snapshot_missing_or_linked_directory(tmp_path):
    directory = tmp_path / "state"
    path = directory / "db"
    for parent_exists in (False, True):
        if parent_exists:
            directory.mkdir()
        with pytest.raises(FileNotFoundError) as exc:
            common.connect_sqlite_readonly(path, busy_timeout_ms=0)
        assert exc.value.args == (path,)
        assert directory.exists() is parent_exists
    path.touch()
    link = tmp_path / "alias"
    link.symlink_to(directory)
    with pytest.raises(OSError):
        common.connect_sqlite_readonly(link / "db", busy_timeout_ms=0)
    with pytest.raises(OSError):
        common.connect_sqlite_readonly(path, busy_timeout_ms=0, verify_dirs=[link])


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_snapshot_rejects_unsafe_database_and_sidecars(tmp_path, suffix, kind):
    path = tmp_path / "queue.db"
    if suffix:
        path.touch()
    target = tmp_path / "target"
    target.write_bytes(b"private")
    entry = Path(f"{path}{suffix}")
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    else:
        os.mkfifo(entry)
    with pytest.raises(OSError):
        common.connect_sqlite_readonly(path, busy_timeout_ms=0)
    assert target.read_bytes() == b"private"


def test_snapshot_retries_rollback_journal_until_deadline(tmp_path, monkeypatch):
    source, dest = tmp_path / "db", tmp_path / "copy"
    source.write_bytes(b"original")
    journal = tmp_path / "db-journal"
    journal.write_bytes(b"active")
    delays = []
    monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append))
    with pytest.raises(sqlite3.OperationalError, match="busy: active rollback journal"):
        common.copy_sqlite_files(source, dest, busy_timeout_ms=35)
    assert sum(delays) == pytest.approx(0.035)
    assert not dest.exists()
    monkeypatch.setattr(common.time, "sleep", lambda _: journal.unlink())
    common.copy_sqlite_files(source, dest, busy_timeout_ms=50)
    assert dest.read_bytes() == b"original"


def test_snapshot_cannot_inherit_a_stale_wal(tmp_path):
    source, dest = tmp_path / "db", tmp_path / "copy"
    source.touch()
    stale = tmp_path / "copy-wal"
    stale.write_bytes(b"unrelated")
    with pytest.raises(FileExistsError):
        common.copy_sqlite_files(source, dest, busy_timeout_ms=0)
    assert not dest.exists()
    assert stale.read_bytes() == b"unrelated"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_snapshot_rechecks_all_signatures_and_retries(tmp_path, monkeypatch, suffix):
    source, dest = tmp_path / "db", tmp_path / "snapshot"
    source.write_bytes(b"old")
    wal = tmp_path / "db-wal"
    wal.write_bytes(b"wal")
    (tmp_path / "db-shm").touch()
    copy = shutil.copyfileobj
    copied = []

    def mutate_once(src, dst):
        copy(src, dst)
        copied.append(os.fstat(src.fileno()).st_ino)
        if len(copied) == 2:
            changed = Path(f"{source}{suffix}")
            if suffix == "-wal":
                changed.unlink()
            else:
                changed.write_bytes(b"" if suffix == "-journal" else b"new value")

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: None)
    monkeypatch.setattr(shutil, "copyfileobj", mutate_once)
    common.copy_sqlite_files(source, dest, busy_timeout_ms=500)
    assert copied.count(source.stat().st_ino) == 2
    assert dest.read_bytes() == source.read_bytes()
    snapshot_wal = tmp_path / "snapshot-wal"
    assert snapshot_wal.exists() == wal.exists()
    if wal.exists():
        assert snapshot_wal.read_bytes() == wal.read_bytes()
    assert not (tmp_path / "snapshot-shm").exists()


def test_snapshot_rejects_inode_swap_between_stat_and_open(tmp_path, monkeypatch):
    source, dest = tmp_path / "db", tmp_path / "snapshot"
    source.write_bytes(b"expected")
    other = tmp_path / "other"
    other.write_bytes(b"swapped!")
    original_open = os.open

    def swap(name, flags, *args, **kwargs):
        if name == source.name and kwargs.get("dir_fd") is not None:
            assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
            other.replace(source)
        return original_open(name, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(common, "_darwin_clonefileat", lambda: None)
        patch.setattr(os, "open", swap)
        patch.setattr(shutil, "copyfileobj", Mock(side_effect=AssertionError("unexpected inode read")))
        with pytest.raises(sqlite3.OperationalError, match="busy"):
            common.copy_sqlite_files(source, dest, busy_timeout_ms=0)
    assert not dest.exists()


def test_snapshot_closes_both_connections_on_base_exception(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE queue(id)")
    connections = []
    connect = sqlite3.connect

    class Interrupted(BaseException):
        pass

    class BrokenSnapshot(common.SnapshotConnection):
        def execute(self, statement, *args):
            if "query_only" in statement:
                raise Interrupted
            return super().execute(statement, *args)

    def track(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track)
    monkeypatch.setattr(common, "SnapshotConnection", BrokenSnapshot)
    with pytest.raises(Interrupted):
        common.connect_sqlite_readonly(path, busy_timeout_ms=0)
    assert len(connections) == 2
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_clamp_env_int(monkeypatch):
    monkeypatch.setenv("CAP", " 12 ")
    assert common.clamp_env_int("CAP", 5, 0, 15) == 12
    assert common.clamp_env_int("CAP", 5, 0, 15, env_map={}) == 5
    for raw, expected in [("-1", 1), ("15", 10), ("2", 2), ("", 5), ("oops", 5)]:
        assert common.clamp_env_int("CAP", 5, 1, 10, env_map={"CAP": raw}) == expected
    assert common.clamp_env_int("CAP", 20, 1, 10, env_map={"CAP": "NaN"}) == 10


def _write_log(handler, message):
    handler.handle(logging.makeLogRecord({"msg": message}))


@pytest.mark.parametrize("existing", [False, True])
def test_log_permissions_and_append_under_permissive_umask(tmp_path, existing):
    parent = tmp_path / "bus"
    logs = parent / "logs"
    log = logs / "app.log"
    tmp_path.chmod(0o755)
    old_umask = os.umask(0)
    try:
        if existing:
            parent.mkdir(mode=0o755)
            logs.mkdir(mode=0o755)
            log.write_text("old\n")
            log.chmod(0o644)
        with closing(common.SafePrivateFileHandler(logs, log.name)) as handler:
            _write_log(handler, "new")
    finally:
        os.umask(old_umask)
    assert log.read_text() == ("old\nnew\n" if existing else "new\n")
    assert _mode(tmp_path) == 0o755
    assert _mode(parent) == _mode(logs) == 0o700
    assert _mode(log) == 0o600


@pytest.mark.parametrize("entry", ["bus", "bus/logs", "bus/logs/app.log"])
@pytest.mark.parametrize("unsafe", ["foreign", 0o020, 0o002, 0o022])
def test_log_rejects_unsafe_owner_or_write_bits_before_chmod(tmp_path, monkeypatch, entry, unsafe):
    logs = tmp_path / "bus/logs"
    logs.mkdir(parents=True)
    (logs / "app.log").touch()
    path = tmp_path / entry
    path.chmod(0o755 if path.is_dir() else 0o644)
    if unsafe == "foreign":
        real_fstat = os.fstat
        original = path.stat()

        def foreign_fstat(fd):
            info = real_fstat(fd)
            if os.path.samestat(info, original):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1, st_nlink=info.st_nlink)
            return info

        monkeypatch.setattr(os, "fstat", foreign_fstat)
        error = "not owned by current user"
    else:
        path.chmod(_mode(path) | unsafe)
        error = "group/world-writable"
    before = _mode(path)
    with pytest.raises(OSError, match=error):
        common.SafePrivateFileHandler(logs, "app.log")
    assert _mode(path) == before


@pytest.mark.parametrize("component", ["outer", "outer/bus", "outer/bus/logs"])
def test_log_rejects_symlink_at_any_directory_depth(tmp_path, component):
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / component
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    with pytest.raises(OSError):
        common.SafePrivateFileHandler(tmp_path / "outer/bus/logs", "app.log")
    assert not list(target.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_log_rejects_unsafe_file(tmp_path, kind):
    logs = tmp_path / "bus/logs"
    logs.mkdir(parents=True)
    log = logs / "app.log"
    outside = tmp_path / "original"
    outside.write_text("keep")
    outside.chmod(0o644)
    if kind == "symlink":
        log.symlink_to(outside)
    elif kind == "hardlink":
        log.hardlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(log)
    else:
        log.mkdir()
    with pytest.raises(OSError, match="hardlink" if kind == "hardlink" else None):
        common.SafePrivateFileHandler(logs, log.name)
    assert outside.read_text() == "keep"
    assert _mode(outside) == 0o644


@pytest.mark.parametrize(
    "options",
    [
        {"filename": "../escape.log"},
        {"filename": "/absolute"},
        {"filename": ".."},
        {"filename": ""},
        {"max_bytes": -1},
        {"max_bytes": True},
        {"backup_count": -1},
        {"backup_count": False},
    ],
)
def test_log_rejects_invalid_arguments(tmp_path, options):
    with pytest.raises(ValueError):
        common.SafePrivateFileHandler(tmp_path / "logs", **{"filename": "app.log", **options})
    assert not (tmp_path / "logs").exists()


def test_log_closes_opened_fd_on_interrupt(tmp_path, monkeypatch):
    log = tmp_path / "logs/app.log"
    opened = []

    def interrupt(fd, *args, **kwargs):
        assert os.path.samestat(os.fstat(fd), log.stat())
        opened.append(fd)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "fdopen", interrupt)
    with pytest.raises(KeyboardInterrupt):
        common.SafePrivateFileHandler(log.parent, log.name)
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.parametrize("kind", ["hardlink", "writable"])
def test_log_revalidates_active_inode_before_append(tmp_path, kind):
    log = tmp_path / "logs/app.log"
    with closing(common.SafePrivateFileHandler(log.parent, log.name, max_bytes=0)) as handler:
        _write_log(handler, "original")
        if kind == "hardlink":
            (tmp_path / "alias").hardlink_to(log)
        else:
            log.chmod(0o620)
        handler.handleError = Mock()
        _write_log(handler, "unsafe")
        handler.handleError.assert_called_once()
    assert log.read_text() == "original\n"


@pytest.mark.parametrize("backups", [0, 2])
def test_log_rotates_by_rename_and_limits_backups(tmp_path, backups):
    log = tmp_path / "logs/app.log"
    records = [str(i) * 12 for i in range(5)] + ["oversized" * 10]
    with closing(common.SafePrivateFileHandler(log.parent, log.name, max_bytes=16, backup_count=backups)) as handler:
        for msg in records:
            before = log.stat()
            _write_log(handler, msg)
            if backups and before.st_size:
                assert os.path.samestat(before, (log.parent / "app.log.1").stat())
    assert len(list(log.parent.iterdir())) == backups + 1
    for index in range(backups + 1):
        entry = log if not index else log.parent / f"app.log.{index}"
        assert entry.read_text() == records[-index - 1] + "\n"
        assert _mode(entry) == 0o600


@pytest.mark.parametrize("backups", [1, 2], ids=["destination", "source"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "writable"])
def test_log_rejects_unsafe_backup_before_rotation(tmp_path, kind, backups):
    log = tmp_path / "logs/app.log"
    backup = log.parent / "app.log.1"
    outside = tmp_path / "original"
    outside.write_text("keep")
    with closing(common.SafePrivateFileHandler(log.parent, log.name, max_bytes=8, backup_count=backups)) as handler:
        _write_log(handler, "oversized")
        if kind == "symlink":
            backup.symlink_to(outside)
        elif kind == "hardlink":
            backup.hardlink_to(outside)
        elif kind == "fifo":
            os.mkfifo(backup)
        else:
            backup.touch()
            backup.chmod(0o622)
        with pytest.raises(OSError):
            handler._rollover()
    assert outside.read_text() == "keep"
    assert log.read_text() == "oversized\n"
    assert backup.exists()
    assert not (log.parent / "app.log.2").exists()


def test_log_handlers_recheck_after_competing_rollovers(tmp_path, monkeypatch):
    logs = tmp_path / "shared" / "logs"
    flock = fcntl.flock
    contenders = threading.Barrier(2, timeout=5)
    attempts = []

    def compete(fd, mode):
        if mode == fcntl.LOCK_EX:
            assert os.path.samestat(os.fstat(fd), logs.stat())
            attempts.append(fd)
            contenders.wait()  # Both writers observed the same full inode.
        return flock(fd, mode)

    with (
        closing(common.SafePrivateFileHandler(logs, "svc.log", max_bytes=32)) as first,
        closing(common.SafePrivateFileHandler(logs, "svc.log", max_bytes=32)) as second,
        closing(common.SafePrivateFileHandler(logs, "svc.log", max_bytes=0)) as observer,
    ):
        _write_log(first, "x" * 31)
        with ThreadPoolExecutor(max_workers=2) as pool:
            monkeypatch.setattr(fcntl, "flock", compete)
            list(pool.map(_write_log, (first, second), ("first", "second")))
        assert len(attempts) == 2
        _write_log(observer, "observer")
        assert (logs / "svc.log.1").read_text() == "x" * 31 + "\n"
        assert not (logs / "svc.log.2").exists()
        assert sorted((logs / "svc.log").read_text().splitlines()) == ["first", "observer", "second"]
        for handler in (first, second, observer):
            assert os.path.samestat(os.fstat(handler.stream.fileno()), (logs / "svc.log").stat())


def test_log_rollover_counts_incoming_utf8_bytes_and_terminator(tmp_path):
    logs = tmp_path / "shared" / "logs"
    with closing(common.SafePrivateFileHandler(logs, "svc.log", max_bytes=10)) as handler:
        _write_log(handler, "start")
        _write_log(handler, "界")
        assert (logs / "svc.log.1").read_bytes() == b"start\n"
        assert (logs / "svc.log").read_bytes() == "界\n".encode()


@pytest.mark.parametrize("change", ["replace", "truncate"])
def test_log_rechecks_inode_and_size_on_lock_upgrade(tmp_path, monkeypatch, change):
    logs = tmp_path / "shared/logs"
    log = logs / "svc.log"
    flock = fcntl.flock

    def change_before_lock(fd, mode):
        if mode == fcntl.LOCK_EX:
            if change == "replace":
                log.rename(logs / "svc.log.1")
                log.write_bytes(b"y" * 32)
            else:
                log.write_bytes(b"kept\n")
        return flock(fd, mode)

    with closing(common.SafePrivateFileHandler(logs, log.name, max_bytes=32)) as handler:
        _write_log(handler, "x" * 32)
        assert not (logs / "svc.log.1").exists()
        monkeypatch.setattr(fcntl, "flock", change_before_lock)
        _write_log(handler, "next")
    if change == "replace":
        assert log.read_bytes() == b"next\n"
        assert (logs / "svc.log.1").read_bytes() == b"y" * 32
        assert (logs / "svc.log.2").read_bytes() == b"x" * 32 + b"\n"
    else:
        assert log.read_bytes() == b"kept\nnext\n"
        assert not (logs / "svc.log.1").exists()


def test_log_handler_follows_rotation_by_another_process(tmp_path):
    logs = tmp_path / "shared/logs"
    code = """
import logging, sys
from pathlib import Path
from gemini_subagent.mcp_common import SafePrivateFileHandler
handler = SafePrivateFileHandler(Path(sys.argv[1]), "svc.log", max_bytes=32)
handler.handle(logging.makeLogRecord({"msg": "child"}))
handler.close()
"""
    with closing(common.SafePrivateFileHandler(logs, "svc.log", max_bytes=32)) as handler:
        _write_log(handler, "x" * 32)
        subprocess.run(
            [sys.executable, "-B", "-c", code, logs],
            check=True,
            timeout=10,
            env={**os.environ, "PYTHONPATH": str(Path(common.__file__).parents[1])},
        )
        _write_log(handler, "parent")
    assert (logs / "svc.log").read_text() == "child\nparent\n"
    assert (logs / "svc.log.1").read_text() == "x" * 32 + "\n"
    assert not (logs / "svc.log.2").exists()


@pytest.mark.parametrize("max_bytes", [0, 10])
def test_surrogate_record_survives_rotation(tmp_path, max_bytes):
    logs = tmp_path / "logs"
    with closing(common.SafePrivateFileHandler(logs, "app.log", max_bytes=max_bytes)) as handler:
        for message in ("first", "雪\ud800"):
            handler.emit(logging.LogRecord("app", logging.INFO, "", 0, message, (), None))
    content = (logs / "app.log").read_text(encoding="utf-8")
    if max_bytes:
        assert content == "雪?\n"
        assert (logs / "app.log.1").read_text() == "first\n"
    else:
        assert content == "first\n雪?\n"


@pytest.mark.parametrize("service, attach", [(True, True), (False, False), (False, True)])
def test_logging_configuration(tmp_path, monkeypatch, service, attach):
    configure = Mock()
    monkeypatch.setattr(logging, "basicConfig", configure)
    loggers = [logging.getLogger(n) for n in ("mcp.server.lowlevel.server", "mcp.server.fastmcp")]
    for logger in loggers:
        monkeypatch.setattr(logger, "level", logging.DEBUG)
    get_logs = Mock(return_value=tmp_path / "logs")
    options = dict(tag="test", logger_name="app", get_logs_dir=get_logs, filename="app.log")
    if service:
        common.configure_service_logging(**options, max_bytes=123, backup_count=4)
    else:
        common.configure_mcp_logging(**options, attach_file=attach)
    config = configure.call_args.kwargs
    handlers = config["handlers"]
    try:
        assert config["level"] == logging.INFO and config["force"]
        assert config["format"] == "%(asctime)s [test] %(levelname)s %(name)s: %(message)s"
        assert len(handlers) == 1 + int(attach)
        assert handlers[0].stream is sys.stderr and handlers[0].level == logging.WARNING
        assert all(logger.level == (logging.DEBUG if service else logging.WARNING) for logger in loggers)
        assert get_logs.call_count == int(attach)
        if attach:
            assert isinstance(handlers[1], common.SafePrivateFileHandler)
            assert handlers[1].level == logging.INFO
        if service:
            assert (handlers[1]._max_bytes, handlers[1]._backup_count) == (123, 4)
    finally:
        for handler in handlers:
            handler.close()


@pytest.mark.parametrize("kind", ["MCP", "service"])
def test_logging_falls_back_to_stderr(monkeypatch, caplog, kind):
    configure = Mock()
    monkeypatch.setattr(logging, "basicConfig", configure)
    for name in ("mcp.server.lowlevel.server", "mcp.server.fastmcp"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    options = dict(tag="test", logger_name="app", get_logs_dir=Mock(side_effect=OSError("unsafe")), filename="app.log")
    if kind == "MCP":
        common.configure_mcp_logging(**options, attach_file=True)
    else:
        common.configure_service_logging(**options)
    (handler,) = configure.call_args.kwargs["handlers"]
    handler.close()
    assert f"Skipping {kind} log file: unsafe" in caplog.messages


def test_has_control_chars_catches_unicode_cc_and_cf_while_preserving_printable_utf8():
    for bad in (
        "\x00",
        "\t",
        "\n",
        "\x0b",
        "\x0c",
        "\r",
        "\x1c",
        "\x1f",
        "\x7f",
        "\x80",
        "\x85",
        "\x9f",
        "\u00ad",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202e",
        "\u2066",
        "\u2069",
        "\ufeff",
    ):
        assert common.has_control_chars(f"abc{bad}def"), repr(bad)
        assert common.validate_utf8_text(f"abc{bad}def", reject_control_chars=True) is not None
        with pytest.raises(ValueError):
            common.validate_request_id(f"req{bad}1")
        assert common.normalize_allowed_roots([f"/tmp/a{bad}b"]) == ([], False)
        assert not common.paths_overlap(f"/tmp/a{bad}b", "/tmp")

    for good in (
        "plain_ascii-123",
        "Café ß",
        "中文测试 列出任务 「工具」？",
        "spaces \u00a0\u3000ok",
        "kelvin_\u212a_sign",
    ):
        assert not common.has_control_chars(good), repr(good)
        assert common.validate_utf8_text(good, reject_control_chars=True) is None


def test_read_private_json_retries_once_on_atomic_replace_race(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    common.write_private_json(path, {"gen": 1})
    original_open = os.open
    opens = 0

    def replace_on_first_open(name, *args, **kwargs):
        nonlocal opens
        fd = original_open(name, *args, **kwargs)
        if name == path.name:
            opens += 1
            if opens == 1:
                common.write_private_json(path, {"gen": 2})
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_on_first_open)
        assert common.read_private_json(path) == {"gen": 2}
    assert opens == 2

    # Bounded to a single retry if every attempt is unlinked before fstat.
    always_opens = 0

    def replace_every_open(name, *args, **kwargs):
        nonlocal always_opens
        fd = original_open(name, *args, **kwargs)
        if name == path.name:
            always_opens += 1
            common.write_private_json(path, {"gen": always_opens + 10})
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_every_open)
        assert common.read_private_json(path) is None
    assert always_opens == 2

    # Permanent unlink between open and fstat does not retry when lexists is False.
    delete_opens = 0

    def delete_on_open(name, *args, **kwargs):
        nonlocal delete_opens
        fd = original_open(name, *args, **kwargs)
        if name == path.name:
            delete_opens += 1
            path.unlink()
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", delete_on_open)
        assert common.read_private_json(path) is None
    assert delete_opens == 1


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_copy_sqlite_files_retries_unlinked_sidecar_st_nlink_zero(tmp_path, monkeypatch, suffix):
    source, dest = tmp_path / "queue.db", tmp_path / "snapshot.db"
    source.write_bytes(b"db-bytes")
    sidecar = tmp_path / f"queue.db{suffix}"
    sidecar.write_bytes(b"" if suffix == "-journal" else b"sidecar-bytes")
    original_stat = os.stat
    seen = 0

    def transient_unlinked_stat(name, *args, **kwargs):
        nonlocal seen
        info = original_stat(name, *args, **kwargs)
        if name == sidecar.name and kwargs.get("dir_fd") is not None:
            seen += 1
            if seen == 1:
                return os.stat_result((*info[:3], 0, *info[4:]))
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", transient_unlinked_stat)
        common.copy_sqlite_files(source, dest, busy_timeout_ms=500)
    assert seen >= 2
    assert dest.read_bytes() == b"db-bytes"

    # Persistent st_nlink == 0 on sidecar exhausts busy timeout as retryable OperationalError, not OSError.
    dest2 = tmp_path / "snapshot2.db"
    delays = []

    def always_unlinked_stat(name, *args, **kwargs):
        info = original_stat(name, *args, **kwargs)
        if name == sidecar.name and kwargs.get("dir_fd") is not None:
            return os.stat_result((*info[:3], 0, *info[4:]))
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", always_unlinked_stat)
        patch.setattr(common, "time", SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append))
        with pytest.raises(sqlite3.OperationalError, match="database is busy") as exc:
            common.copy_sqlite_files(source, dest2, busy_timeout_ms=35)
    assert common.is_db_busy_error(exc.value)
    assert not dest2.exists()

    # Main DB st_nlink == 0 and hardlinked sidecar still raise non-retryable OSError.
    def main_unlinked_stat(name, *args, **kwargs):
        info = original_stat(name, *args, **kwargs)
        if name == source.name and kwargs.get("dir_fd") is not None:
            return os.stat_result((*info[:3], 0, *info[4:]))
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", main_unlinked_stat)
        with pytest.raises(OSError, match="hardlinked or unlinked"):
            common.copy_sqlite_files(source, dest2, busy_timeout_ms=100)


@pytest.mark.parametrize("err", [errno.EXDEV, errno.ENOTSUP, errno.ENOSYS])
def test_copy_sqlite_files_falls_back_when_clonefileat_unsupported(tmp_path, monkeypatch, err):
    source, dest = tmp_path / "queue.db", tmp_path / "snapshot.db"
    source.write_bytes(b"db-content")
    wal = tmp_path / "queue.db-wal"
    wal.write_bytes(b"wal-content")
    calls = []

    def fake_clone(*args):
        calls.append(args)
        ctypes.set_errno(err)
        return -1

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: fake_clone)
    fchmod = os.fchmod

    def check_initial_mode(fd, mode):
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", check_initial_mode)
    old_umask = os.umask(0)
    try:
        common.copy_sqlite_files(source, dest, busy_timeout_ms=200)
    finally:
        os.umask(old_umask)
    assert len(calls) == 1
    assert dest.read_bytes() == b"db-content"
    assert (tmp_path / "snapshot.db-wal").read_bytes() == b"wal-content"
    assert _mode(dest) == _mode(tmp_path / "snapshot.db-wal") == 0o600


def test_sqlite_clone_directory_swap_preserves_error_and_cleans_tree(tmp_path, monkeypatch):
    source, dest = tmp_path / "db", tmp_path / "copy"
    source.write_bytes(b"db")

    def clone_directory(*args):
        source.unlink()
        source.mkdir()
        (source / "nested").write_bytes(b"keep")
        shutil.copytree(source, dest)
        return 0

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: clone_directory)
    with pytest.raises(OSError, match="Unsafe SQLite clone"):
        common.copy_sqlite_files(source, dest, busy_timeout_ms=0)
    assert not dest.exists()
    assert (source / "nested").read_bytes() == b"keep"


@pytest.mark.parametrize("err", [errno.ENOENT, errno.EEXIST, errno.ENOTSUP])
def test_sqlite_clone_wal_error_cleans_partial_pair(tmp_path, monkeypatch, err):
    source, dest = tmp_path / "db", tmp_path / "copy"
    wal, dest_wal = tmp_path / "db-wal", tmp_path / "copy-wal"
    source.write_bytes(b"db")
    wal.write_bytes(b"wal")
    calls = []

    def clone(parent, name, target_parent, target, flags):
        calls.append(os.fsdecode(name))
        if len(calls) == 2:
            if err == errno.EEXIST:
                dest_wal.write_bytes(b"other writer")
            ctypes.set_errno(err)
            return -1
        with Path(os.fsdecode(target)).open("xb") as stream:
            stream.write((tmp_path / os.fsdecode(name)).read_bytes())
        return 0

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: clone)
    if err == errno.EEXIST:
        with pytest.raises(FileExistsError) as exc:
            common.copy_sqlite_files(source, dest, busy_timeout_ms=500)
        assert exc.value.filename == str(dest_wal)
        assert not dest.exists() and dest_wal.read_bytes() == b"other writer"
    else:
        common.copy_sqlite_files(source, dest, busy_timeout_ms=500)
        assert dest.read_bytes() == b"db" and dest_wal.read_bytes() == b"wal"
    assert calls == ["db", "db-wal"] * (2 if err == errno.ENOENT else 1)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires APFS clonefileat")
def test_copy_sqlite_files_apfs_clone_preserves_byte_range_locks_and_never_opens_live_db(tmp_path, monkeypatch):
    source = tmp_path / "queue.db"
    wal = tmp_path / "queue.db-wal"
    shm = tmp_path / "queue.db-shm"
    source.write_bytes(b"main-db")
    wal.write_bytes(b"wal-data")
    shm.write_bytes(b"shm-data")
    source.chmod(0o600)
    wal.chmod(0o600)
    shm.chmod(0o600)

    dest = tmp_path / "snapshot.db"
    original_open = os.open
    opened_files: list[str] = []

    def tracking_open(path, flags, *args, **kwargs):
        if not (flags & os.O_DIRECTORY):
            opened_files.append(os.fspath(path))
        return original_open(path, flags, *args, **kwargs)

    with source.open("r+b") as db_fh, wal.open("r+b") as wal_fh, shm.open("r+b") as shm_fh:
        for stream in (db_fh, wal_fh, shm_fh):
            fcntl.lockf(stream, fcntl.LOCK_EX, 1)
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", tracking_open)
            common.copy_sqlite_files(source, dest, busy_timeout_ms=200)
        assert opened_files == []
        assert dest.read_bytes() == b"main-db"
        assert (tmp_path / "snapshot.db-wal").read_bytes() == b"wal-data"
        assert dest.lstat().st_ino != source.lstat().st_ino
        assert _mode(dest) == _mode(tmp_path / "snapshot.db-wal") == 0o600
        code = """
import errno, fcntl, sys
for path in sys.argv[1:]:
    with open(path, "r+b") as stream:
        try:
            fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
        except OSError as exc:
            assert exc.errno in (errno.EAGAIN, errno.EACCES)
        else:
            raise AssertionError(f"lost lock on {path}")
"""
        subprocess.run([sys.executable, "-B", "-c", code, source, wal, shm], check=True, timeout=10)

    # Non-private source (0644) is cloned without opening source and tightened to 0600 on the clone only.
    source.chmod(0o644)
    dest2 = tmp_path / "snapshot2.db"
    opened_files.clear()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", tracking_open)
        common.copy_sqlite_files(source, dest2, busy_timeout_ms=200)
    assert source.name not in opened_files
    assert _mode(source) == 0o644
    assert _mode(dest2) == 0o600


@pytest.mark.skipif(sys.platform != "darwin", reason="requires APFS clonefileat")
def test_copy_sqlite_files_apfs_clone_retries_mutation_and_rejects_symlink_swap(tmp_path, monkeypatch):
    source = tmp_path / "queue.db"
    source.write_bytes(b"v1")
    dest = tmp_path / "snapshot.db"
    real_clone = common._darwin_clonefileat()
    assert real_clone is not None

    # Concurrent mutation mid-clone triggers retry and succeeds with consistent snapshot.
    clone_calls = 0

    def mutate_during_clone(*args):
        nonlocal clone_calls
        clone_calls += 1
        rc = real_clone(*args)
        if clone_calls == 1:
            source.write_bytes(b"v2-updated")
        return rc

    with monkeypatch.context() as patch:
        patch.setattr(common, "_darwin_clonefileat", lambda: mutate_during_clone)
        common.copy_sqlite_files(source, dest, busy_timeout_ms=500)
    assert clone_calls == 2
    assert dest.read_bytes() == b"v2-updated"

    # Symlink swapped between signatures() and clonefileat fails closed and removes cloned symlink.
    dest2 = tmp_path / "snapshot2.db"
    target = tmp_path / "secret"
    target.write_bytes(b"secret")

    def swap_symlink_before_clone(*args):
        source.unlink()
        source.symlink_to(target)
        return real_clone(*args)

    with monkeypatch.context() as patch:
        patch.setattr(common, "_darwin_clonefileat", lambda: swap_symlink_before_clone)
        with pytest.raises(OSError, match="Unsafe SQLite clone"):
            common.copy_sqlite_files(source, dest2, busy_timeout_ms=0)
    assert not os.path.lexists(dest2)


def test_request_id_conflict_error_existing_task_id_property():
    assert common.RequestIdConflictError("conflict", existing_task={"id": "t_1"}).existing_task_id == "t_1"
    assert common.RequestIdConflictError("conflict", existing_task={}).existing_task_id is None
    assert common.RequestIdConflictError("conflict").existing_task_id is None


def test_mcp_db_busy_timeout_ms():
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", env_map={}) == 2000
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", env_map={"TEST_BUSY": "50"}) == 100
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", env_map={"TEST_BUSY": "99999"}) == 5000
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", 0.5, env_map={"TEST_BUSY": "2000"}) == 500
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", 0.01, env_map={"TEST_BUSY": "2000"}) == 100
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", -3.0, env_map={"TEST_BUSY": "2000"}) == 100
    assert common.mcp_db_busy_timeout_ms("TEST_BUSY", 10.0, env_map={"TEST_BUSY": "1500"}) == 1500


def test_prune_and_unlink_private_files_dry_run_and_skip_unsafe(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    a = logs / "a.log"
    b = logs / "b.log"
    a.write_bytes(b"hello")
    b.write_bytes(b"world!")
    outside = tmp_path / "outside.log"
    outside.write_bytes(b"precious")
    bad = logs / "bad.log"
    bad.symlink_to(outside)

    # dry_run counts safe files and bytes without removing anything; skip_unsafe skips symlinks.
    assert common.prune_private_files_in_dir(logs, ["a.log", "bad.log", "missing.log", "b.log"], dry_run=True) == (2, 11)
    assert common.unlink_private_files_in_dir(logs, ["a.log", "bad.log", "b.log"], dry_run=True, skip_unsafe=True) == 2
    assert a.exists() and b.exists() and bad.is_symlink()

    # Live prune with skip_unsafe=True removes only safe entries and leaves symlink target intact.
    assert common.prune_private_files_in_dir(logs, ["a.log", "bad.log", "missing.log", "b.log"]) == (2, 11)
    assert not a.exists() and not b.exists()
    assert bad.is_symlink() and outside.read_bytes() == b"precious"


def test_open_sqlite_snapshot_readonly_direct_query_and_toctou_checks(tmp_path, monkeypatch):
    path = tmp_path / "queue.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        common.enable_sqlite_wal(writer, busy_timeout_ms=100)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE queue(id)")
        writer.execute("INSERT INTO queue VALUES (1)")
        before = dir_snapshot(tmp_path)

        opened_uris = []
        real_connect = sqlite3.connect

        def spy_connect(target, *args, **kwargs):
            assert target != ":memory:", "direct-query snapshot must not perform :memory: backup"
            opened_uris.append(target)
            return real_connect(target, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", spy_connect)
            with common.open_sqlite_snapshot_readonly(
                path, busy_timeout_ms=150, verify_dirs=[tmp_path / "logs"], verify_subdirs=("logs",)
            ) as conn:
                assert not isinstance(conn, common.SnapshotConnection)
                assert conn.row_factory is sqlite3.Row
                assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
                assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 150
                assert [r["id"] for r in conn.execute("SELECT id FROM queue")] == [1]
                assert dir_snapshot(tmp_path) == before
                writer.execute("INSERT INTO queue VALUES (2)")
                assert [r["id"] for r in conn.execute("SELECT id FROM queue")] == [1]
        assert len(opened_uris) == 1 and opened_uris[0].endswith("?mode=ro")

        # Fallback non-darwin path also uses direct ?mode=ro without :memory: backup.
        opened_uris.clear()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "linux")
            patch.setattr(sqlite3, "connect", spy_connect)
            with common.open_sqlite_snapshot_readonly(path, busy_timeout_ms=100, verify_subdirs=("logs",)) as conn:
                assert [r["id"] for r in conn.execute("SELECT id FROM queue")] == [1, 2]
        assert len(opened_uris) == 1 and opened_uris[0].endswith("?mode=ro")

    # Symlinked parent, verify_dirs, or verify_subdirs are rejected; missing DB raises FileNotFoundError.
    with pytest.raises(FileNotFoundError) as exc:
        with common.open_sqlite_snapshot_readonly(tmp_path / "missing.db", busy_timeout_ms=0):
            pass
    assert exc.value.args == (tmp_path / "missing.db",)

    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    with pytest.raises(OSError):
        with common.open_sqlite_snapshot_readonly(alias / "queue.db", busy_timeout_ms=0):
            pass
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "logs").symlink_to(outside)
    with pytest.raises(OSError, match="symlinked logs directory"):
        with common.open_sqlite_snapshot_readonly(path, busy_timeout_ms=0, verify_subdirs=("logs",)):
            pass
    with pytest.raises(OSError):
        with common.open_sqlite_snapshot_readonly(path, busy_timeout_ms=0, verify_dirs=[tmp_path / "logs"]):
            pass


@pytest.mark.parametrize("err", [errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
def test_clone_sqlite_snapshot_fallback_and_stale_sidecar(tmp_path, monkeypatch, err):
    source, dest = tmp_path / "bus.db", tmp_path / "snap.db"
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

    monkeypatch.setattr(common, "_darwin_clonefileat", lambda: clone)
    assert common.clone_sqlite_snapshot(source, dest, verify_subdirs=("logs",)) is False
    assert calls == [b"bus.db", b"bus.db-wal"]
    assert not dest.exists()

    (tmp_path / "snap.db-wal").write_bytes(b"stale")
    with pytest.raises(FileExistsError):
        common.clone_sqlite_snapshot(source, dest)
