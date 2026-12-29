"""Gemini task handoff, prompts and result checks. No Accessibility calls."""

from __future__ import annotations

import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from gemini_subagent.mcp_common import _directory_fd, relative_to_parent

from . import db

_DONE_TRIM = db._DONE_TRIM
MAX_RESULT_BYTES = db.MAX_RESULT_BYTES
ResultSignature = db.ResultSignature
ResultCheck = db.ResultCheck
_done_start = db._done_start
check_result_done = db.check_result_done
check_result_done_stable = db.check_result_done_stable
_GIT_META_MAX_BYTES = 4096
_GIT_EXCLUDE_MAX_BYTES = 256 * 1024
_GIT_EXCLUDE_ENTRY = ".gemini-task/"
_GIT_EXCLUDE_MATCHES = frozenset({".gemini-task", ".gemini-task/", "/.gemini-task", "/.gemini-task/"})


@contextmanager
def _task_directory(task_dir: Path, *, create: bool = False):
    """Pin every ancestor, creating only the handoff directories under the project."""
    if task_dir.parent.name != ".gemini-task" or not db.SUBAGENT_TASK_ID_RE.fullmatch(task_dir.name):
        raise ValueError("Invalid subagent task directory")
    project = task_dir.parent.parent
    with _directory_fd(project) as project_fd:
        with _directory_fd(task_dir.relative_to(project), create=create, dir_fd=project_fd) as directory:
            yield directory


def _write_file(directory: int, name: str, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory), "w", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise OSError(f"Refusing linked, non-regular or foreign {name}")
        os.fchmod(stream.fileno(), 0o600)
        stream.truncate(0)
        stream.write(text)


def _read_small_git_file(directory_fd: int, name: str) -> str | None:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_size > _GIT_META_MAX_BYTES
        ):
            return None
        return os.read(fd, _GIT_META_MAX_BYTES + 1).decode("utf-8", errors="strict")
    finally:
        os.close(fd)


def _is_owned_dir_within(path: Path, bound: Path | None) -> bool:
    if bound is not None and relative_to_parent(path, bound) is None:
        return False
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()


def _find_git_dir(project_dir: Path, *, bound: Path | None) -> Path | None:
    cur = project_dir.resolve()
    while bound is None or relative_to_parent(cur, bound) is not None:
        dot_git = cur / ".git"
        try:
            info = os.lstat(dot_git)
        except FileNotFoundError:
            if cur.parent == cur:
                return None
            cur = cur.parent
            continue
        if stat.S_ISLNK(info.st_mode):
            return None
        if stat.S_ISDIR(info.st_mode):
            return dot_git.resolve() if info.st_uid == os.geteuid() else None
        if not stat.S_ISREG(info.st_mode):
            return None
        with _directory_fd(cur) as cur_fd:
            text = _read_small_git_file(cur_fd, ".git")
        first_line = text.splitlines()[0].strip() if text else ""
        if not first_line.startswith("gitdir:"):
            return None
        raw_target = first_line[len("gitdir:") :].strip()
        if not raw_target or "\0" in raw_target:
            return None
        candidate = Path(raw_target) if os.path.isabs(raw_target) else (cur / raw_target)
        return candidate.resolve()
    return None


def _resolve_git_common_dir(project_dir: Path, *, bound: Path | None) -> Path | None:
    git_dir = _find_git_dir(project_dir, bound=bound)
    if git_dir is None or not _is_owned_dir_within(git_dir, bound):
        return None
    common_dir = git_dir
    with _directory_fd(git_dir) as git_fd:
        try:
            common_info = os.lstat("commondir", dir_fd=git_fd)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(common_info.st_mode) or not stat.S_ISREG(common_info.st_mode):
                return None
            raw_common = _read_small_git_file(git_fd, "commondir")
            rel_or_abs = raw_common.strip() if raw_common else ""
            if not rel_or_abs or "\0" in rel_or_abs:
                return None
            candidate = Path(rel_or_abs) if os.path.isabs(rel_or_abs) else (git_dir / rel_or_abs)
            common_dir = candidate.resolve()

    if not _is_owned_dir_within(common_dir, bound):
        return None
    # Confirm this is a genuine Git metadata directory before touching info/exclude.
    for head_dir in (git_dir, common_dir):
        try:
            head_stat = os.lstat(head_dir / "HEAD")
        except OSError:
            continue
        if stat.S_ISREG(head_stat.st_mode) and not stat.S_ISLNK(head_stat.st_mode):
            return common_dir
    return None


def _ensure_git_exclude(project_dir: Path, *, mount_dir: Path | str | None = None) -> bool:
    """Best-effort add `.gemini-task/` to local `.git/info/exclude` without modifying `.gitignore`."""
    try:
        bound = Path(mount_dir).resolve() if mount_dir is not None else None
        common_dir = _resolve_git_common_dir(project_dir, bound=bound)
        if common_dir is None:
            return False
        with _directory_fd(common_dir) as common_fd, _directory_fd(Path("info"), create=True, dir_fd=common_fd) as info_fd:
            fd = os.open("exclude", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=info_fd)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_uid != os.geteuid()
                    or info.st_size > _GIT_EXCLUDE_MAX_BYTES
                ):
                    return False
                data = os.read(fd, _GIT_EXCLUDE_MAX_BYTES + 1)
                if len(data) > _GIT_EXCLUDE_MAX_BYTES:
                    return False
                text = data.decode("utf-8", errors="replace")
                if any(line.strip() in _GIT_EXCLUDE_MATCHES for line in text.splitlines()):
                    return False
                addition = f"{_GIT_EXCLUDE_ENTRY}\n" if (not text or text.endswith("\n")) else f"\n{_GIT_EXCLUDE_ENTRY}\n"
                os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, addition.encode("utf-8"))
                return True
            finally:
                os.close(fd)
    except (OSError, ValueError):
        return False


def prepare_task_dir(
    project_dir: Path,
    task_id: str,
    prompt_text: str,
    *,
    mount_dir: Path | str | None = None,
) -> tuple[Path, Path, Path]:
    if not isinstance(task_id, str) or not db.SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid subagent task_id")
    task_dir = project_dir / ".gemini-task" / task_id
    with _task_directory(task_dir, create=True) as directory:
        # Do not direct the app to write through a pre-existing link either.
        try:
            info = os.stat("result.md", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise OSError("Refusing linked, non-regular or foreign result.md")
        _write_file(directory, "brief.md", prompt_text)
    _ensure_git_exclude(project_dir, mount_dir=mount_dir)
    return task_dir, task_dir / "brief.md", task_dir / "result.md"


def touch_alive_file(task_dir: Path) -> Path:
    with _task_directory(task_dir) as directory:
        _write_file(directory, ".alive", f"{time.time():.3f}\n")
    return task_dir / ".alive"


def _prompt(project_dir: Path, mount_dir: str, task_id: str, instruction: str, host_commands_ready: bool) -> str:
    project = project_dir.resolve()
    mount = Path(mount_dir).resolve() if mount_dir else project
    relative = relative_to_parent(project, mount)
    if relative is None:
        raise ValueError("Project directory is outside mount_dir")
    task = relative / ".gemini-task" / task_id
    prompt = (
        f"{instruction}Project working directory: {relative} (absolute path: {project}). "
        f"Only access files inside this directory. "
        f"Read {task}/brief.md, complete each requirement, and append progress incrementally to {task}/result.md. "
        "Write current progress before ending a turn, and add a standalone DONE on the final line only after everything is complete."
    )
    if host_commands_ready:
        prompt += (
            " Use native file tools to read/write code and result.md, and run host commands "
            f'(tests, builds, lint, git, CLI) via gemini-bus run_host_command(cwd="{project}").'
        )
    return prompt


_TITLE_PREFIX = re.compile(r"^(?:goal|task|objective|目标|任务)\s*[:：]\s*", re.IGNORECASE)


def extract_task_title(brief: str, *, max_chars: int = 60) -> str:
    """Extract a clean single-line task title so fresh Gemini.app conversations get distinct names."""
    if not isinstance(brief, str):
        return ""
    in_fence = False
    for raw in brief.splitlines():
        line = "".join(ch for ch in raw.replace("\t", " ") if ord(ch) >= 32 and ord(ch) != 127).strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        cleaned = line.lstrip("#*-+> `").strip().strip("*_`")
        cleaned = _TITLE_PREFIX.sub("", cleaned).strip()
        cleaned = " ".join(cleaned.split())
        if not cleaned:
            continue
        return cleaned[:max_chars].rstrip()
    return ""


def build_opening_prompt(
    project_dir: Path,
    mount_dir: str,
    task_id: str,
    *,
    host_commands_ready: bool,
    task_title: str = "",
) -> str:
    title = extract_task_title(task_title) or task_id
    instruction = f"Task: {title}\n"
    return _prompt(project_dir, mount_dir, task_id, instruction, host_commands_ready)


def build_followup_prompt(project_dir: Path, mount_dir: str, task_id: str, *, host_commands_ready: bool) -> str:
    return _prompt(
        project_dir,
        mount_dir,
        task_id,
        "[Follow-up] Continue with this conversation's context and write results to the new task directory. ",
        host_commands_ready,
    )


def build_continue_prompt(project_dir: Path, mount_dir: str, task_id: str, *, host_commands_ready: bool) -> str:
    return _prompt(
        project_dir,
        mount_dir,
        task_id,
        "Continue completing the remaining items and preserve existing progress. ",
        host_commands_ready,
    )
