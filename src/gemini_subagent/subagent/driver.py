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

_DONE_TRIM = "`*_ \t\r"
MAX_RESULT_BYTES = 2 * 1024 * 1024
ResultSignature = tuple[int, int, int]
ResultCheck = tuple[bool, str, ResultSignature | None]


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


def prepare_task_dir(project_dir: Path, task_id: str, prompt_text: str) -> tuple[Path, Path, Path]:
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
    return task_dir, task_dir / "brief.md", task_dir / "result.md"


def touch_alive_file(task_dir: Path) -> Path:
    with _task_directory(task_dir) as directory:
        _write_file(directory, ".alive", f"{time.time():.3f}\n")
    return task_dir / ".alive"


def _done_start(text: str) -> int | None:
    text = text.rstrip()
    start = max(text.rfind("\n"), text.rfind("\r")) + 1
    return start if text[start:].strip(_DONE_TRIM) == "DONE" else None


def check_result_done(project_dir: Path, task_id: str, *, previous: ResultCheck | None = None) -> ResultCheck:
    """Inspect only a changed tail. Return the pinned file signature for cross-tick stability."""
    if not isinstance(task_id, str) or not db.SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        return False, "Cannot read result.md: Invalid subagent task_id", None
    task_dir = Path(project_dir) / ".gemini-task" / task_id
    try:
        with _task_directory(task_dir) as directory:
            fd = os.open("result.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_uid != os.geteuid():
                    raise OSError("Refusing linked, non-regular or foreign result.md")
                if info.st_size > MAX_RESULT_BYTES:
                    return False, "result.md exceeds the safe read limit", None
                signature = info.st_ino, info.st_size, info.st_mtime_ns
                if previous and previous[2] == signature:
                    return previous
                start = max(0, info.st_size - 4096)
                os.lseek(fd, start, os.SEEK_SET)
                data = os.read(fd, info.st_size - start)
                if len(data) != info.st_size - start:
                    return False, "result.md is still changing", None
            finally:
                os.close(fd)
    except FileNotFoundError:
        return False, "result.md not found", None
    except (OSError, ValueError) as exc:
        return False, f"Cannot read result.md: {exc}", None
    marker = _done_start(data.decode("utf-8", errors="replace"))
    # A truncated first line might only end in DONE. Require a visible line boundary.
    if marker is None or (start and not marker):
        return False, "result.md is incomplete", signature
    return True, "DONE", signature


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
