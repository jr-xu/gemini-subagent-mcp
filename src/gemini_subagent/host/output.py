"""Bounded streaming log writer, generic error-anchor summaries, and safe log reader."""

from __future__ import annotations

import base64
import codecs
import json
import os
import re
import stat
import threading
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from gemini_subagent.host import db
from gemini_subagent.mcp_common import _directory_fd, ensure_private_dir

DEFAULT_MAX_LOG_BYTES = 10 * 1024 * 1024
SERVICE_LOG_FILENAMES: tuple[str, ...] = (
    "mcp_server.log",
    "worker.log",
    "worker.launchd.stdout.log",
    "worker.launchd.stderr.log",
)
MAX_LINE_PARSE_BYTES = 16 * 1024
SUCCESS_SUMMARY_CHARS = 1500
FAILURE_SUMMARY_CHARS = 3800
SCAN_BYTES = 1024 * 1024

HEAD_LINE_LIMIT = 20
TAIL_LINE_LIMIT = 80
LINE_CHAR_CAP = 400
ANCHOR_BEFORE = 3
ANCHOR_AFTER = 10
MAX_RECENT_ANCHORS = 5
MAX_WINDOWS_IN_SUMMARY = 3

ANSI = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
HEADER_COMMAND_PREVIEW_CHARS = 4096
ANCHOR_RE = re.compile(
    r"(?:"
    r"AssertionError"
    r"|\b\w*Error:"
    r"|\bException\b"
    r"|\bFAIL\b"
    r"|^\s*(?:✖|not ok)\s"
    r"|^\s*\d+:\d+\s+error\b"
    r"|Traceback \(most recent call last\)"
    r"|\bpanic:"
    r"|\berror\[E\d+\]"
    r"|\bERR_[A-Z_]+"
    r"|^\s*fatal:"
    r"|^\s*error:"
    r")"
)
FOOTER = re.compile(
    rb"\n--- RESULT ---\n"
    rb"finished_at: [^\n]+\n"
    rb"status: \w+\n"
    rb"exit_code: (?:-?\d+|None)\n"
    rb"(?:note: [^\n]+\n)?"
    rb"(?:output_lines: \d+\n)?"
    rb"(?:log_bytes: \d+\n)?"
    rb"(?:log_capped: (?:true|false)\n)?"
    rb"\Z"
)


def _sanitize_header_value(value: str, limit: int | None = None) -> str:
    cleaned = CONTROL_CHARS_RE.sub(" ", value.replace("\r", " ").replace("\n", " ").replace("\t", " "))
    if limit is not None and len(cleaned) > limit:
        return cleaned[: max(0, limit - 1)] + "…"
    return cleaned


def _sanitize_summary_text(text: str) -> str:
    return CONTROL_CHARS_RE.sub("", ANSI.sub("", text))


def _cap_line(text: str, limit: int = LINE_CHAR_CAP) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _format_window(win: dict[str, Any]) -> str:
    header = f"[lines {win['start_line']}-{win['end_line']}]"
    body = [line for _, line in win["lines"]]
    return "\n".join([header, *body])


class BoundedLogWriter:
    """Thread-safe streaming writer enforcing a disk cap while maintaining bounded evidence buffers."""

    def __init__(
        self,
        task_id: str,
        log_path: Path,
        cwd: str,
        workspace_key: str,
        command: str,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    ) -> None:
        self.task_id = task_id
        self.log_path = log_path
        self.max_log_bytes = max(0, int(max_log_bytes))
        self.log_bytes = 0
        self.log_capped = False
        self.log_failed = False
        self.output_lines = 0
        self._disk_lines = 0
        self._disk_partial = False
        self._lock = threading.Lock()
        self._closed = False
        self._fh: BinaryIO | None = None

        self._pending_line = bytearray()
        self._pending_has_data = False
        self._pending_overflow = False

        self._full_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._full_chunks: list[str] = []
        self._full_chars = 0
        self._full_overflow = False

        self._head_lines: list[tuple[int, str]] = []
        self._tail_lines: deque[tuple[int, str]] = deque(maxlen=TAIL_LINE_LIMIT)
        self._prev_lines: deque[tuple[int, str]] = deque(maxlen=ANCHOR_BEFORE)
        self._first_anchor: dict[str, Any] | None = None
        self._recent_anchors: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT_ANCHORS)

        self._open_and_write_header(cwd=cwd, workspace_key=workspace_key, command=command)

    def _open_and_write_header(self, cwd: str, workspace_key: str, command: str) -> None:
        fd: int | None = None
        try:
            parent = ensure_private_dir(self.log_path.parent)
            with _directory_fd(parent) as dir_fd:
                fd = os.open(
                    self.log_path.name,
                    os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                    dir_fd=dir_fd,
                )
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                raise OSError(f"Refusing unsafe task log: {self.log_path}")
            os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            self._fh = os.fdopen(fd, "wb")
            fd = None
            safe_tid = _sanitize_header_value(self.task_id)
            safe_cwd = _sanitize_header_value(cwd)
            safe_ws = _sanitize_header_value(workspace_key)
            safe_cmd = _sanitize_header_value(command, limit=HEADER_COMMAND_PREVIEW_CHARS)
            header = "\n".join(
                [
                    f"=== gemini-bus task: {safe_tid} ===",
                    f"started_at: {db.utc_now_iso()}",
                    f"cwd: {safe_cwd}",
                    f"workspace_key: {safe_ws}",
                    f"command: {safe_cmd}",
                    "",
                    "--- STREAM OUTPUT ---",
                    "",
                ]
            ).encode("utf-8", errors="replace")
            self._fh.write(header)
            self._fh.flush()
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.log_failed = True
            self._close_fh_locked()

    def _close_fh_locked(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                self.log_failed = True
            finally:
                self._fh = None

    def _record_disk_lines_locked(self, chunk: bytes) -> None:
        if not chunk:
            return
        newlines = chunk.count(b"\n")
        if newlines:
            self._disk_lines += newlines
            self._disk_partial = not chunk.endswith(b"\n")
        else:
            self._disk_partial = True

    def _feed_verbatim_locked(self, data: bytes) -> None:
        if self._full_overflow:
            return
        if self.log_capped:
            self._full_overflow = True
            self._full_chunks.clear()
            return
        decoded = self._full_decoder.decode(data, final=False)
        if not decoded:
            return
        if self._full_chars + len(decoded) > FAILURE_SUMMARY_CHARS:
            self._full_overflow = True
            self._full_chunks.clear()
            return
        self._full_chunks.append(decoded)
        self._full_chars += len(decoded)

    def _flush_verbatim_decoder_locked(self) -> None:
        if self._full_overflow:
            return
        tail = self._full_decoder.decode(b"", final=True)
        if not tail:
            return
        if self._full_chars + len(tail) > FAILURE_SUMMARY_CHARS:
            self._full_overflow = True
            self._full_chunks.clear()
            return
        self._full_chunks.append(tail)
        self._full_chars += len(tail)

    def _feed_analysis_bytes_locked(self, data: bytes) -> None:
        start = 0
        total = len(data)
        while start < total:
            nl_idx = data.find(b"\n", start)
            if nl_idx < 0:
                piece = data[start:]
                if piece:
                    self._pending_has_data = True
                    if not self._pending_overflow:
                        room = MAX_LINE_PARSE_BYTES - len(self._pending_line)
                        if room > 0:
                            self._pending_line.extend(piece[:room])
                        if len(piece) > room:
                            self._pending_overflow = True
                break

            piece = data[start:nl_idx]
            if piece and not self._pending_overflow:
                room = MAX_LINE_PARSE_BYTES - len(self._pending_line)
                if room > 0:
                    self._pending_line.extend(piece[:room])
                if len(piece) > room:
                    self._pending_overflow = True
            self._finish_line_locked(bytes(self._pending_line), truncated_line=self._pending_overflow)
            self._pending_line.clear()
            self._pending_has_data = False
            self._pending_overflow = False
            start = nl_idx + 1

    def _finish_line_locked(self, raw_line: bytes, truncated_line: bool = False) -> None:
        self.output_lines += 1
        lineno = self.output_lines
        decoded = raw_line.decode("utf-8", "replace")
        if decoded.endswith("\r"):
            decoded = decoded[:-1]
        clean_for_display = _sanitize_summary_text(decoded)
        display = _cap_line(clean_for_display + ("…" if truncated_line and len(clean_for_display) < LINE_CHAR_CAP else ""))

        if len(self._head_lines) < HEAD_LINE_LIMIT:
            self._head_lines.append((lineno, display))
        self._tail_lines.append((lineno, display))

        # Feed open trailing context for preserved windows.
        seen_ids: set[int] = set()
        if self._first_anchor is not None:
            seen_ids.add(id(self._first_anchor))
            if lineno <= self._first_anchor["target_end"] and lineno > self._first_anchor["end_line"]:
                self._first_anchor["lines"].append((lineno, display))
                self._first_anchor["end_line"] = lineno
        for win in self._recent_anchors:
            if id(win) in seen_ids:
                continue
            if lineno <= win["target_end"] and lineno > win["end_line"]:
                win["lines"].append((lineno, display))
                win["end_line"] = lineno

        clean_for_match = ANSI.sub("", decoded)
        if ANCHOR_RE.search(clean_for_match):
            last_target = self._recent_anchors[-1]["target_end"] if self._recent_anchors else 0
            if lineno > last_target:
                context_before = list(self._prev_lines)
                start_line = context_before[0][0] if context_before else lineno
                win: dict[str, Any] = {
                    "anchor_line": lineno,
                    "start_line": start_line,
                    "end_line": lineno,
                    "target_end": lineno + ANCHOR_AFTER,
                    "lines": [*context_before, (lineno, display)],
                }
                if self._first_anchor is None:
                    self._first_anchor = win
                self._recent_anchors.append(win)

        self._prev_lines.append((lineno, display))

    def write_bytes(self, data: bytes) -> None:
        """Persist body bytes up to max_log_bytes and feed bounded in-memory line analyzers."""
        if not data:
            return
        with self._lock:
            if self._closed:
                return
            if self._fh is not None and not self.log_failed and not self.log_capped:
                remaining = self.max_log_bytes - self.log_bytes
                if remaining <= 0:
                    self.log_capped = True
                else:
                    chunk = data[:remaining]
                    try:
                        self._fh.write(chunk)
                        self._fh.flush()
                        self.log_bytes += len(chunk)
                        self._record_disk_lines_locked(chunk)
                    except OSError:
                        self.log_failed = True
                    if len(chunk) < len(data):
                        self.log_capped = True

            self._feed_verbatim_locked(data)
            self._feed_analysis_bytes_locked(data)

    def persisted_lines(self) -> int:
        with self._lock:
            return self._disk_lines + (1 if self._disk_partial else 0)

    def finalize(
        self,
        status: str,
        exit_code: int | None,
        note: str | None = None,
    ) -> None:
        """Flush unterminated trailing line, append RESULT footer, and close log file."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._flush_verbatim_decoder_locked()
            if self._pending_has_data:
                self._finish_line_locked(bytes(self._pending_line), truncated_line=self._pending_overflow)
                self._pending_line.clear()
                self._pending_has_data = False
                self._pending_overflow = False

            if self._fh is not None and not self.log_failed:
                footer_lines = [
                    "",
                    "--- RESULT ---",
                    f"finished_at: {db.utc_now_iso()}",
                    f"status: {status}",
                    f"exit_code: {exit_code}",
                ]
                if note:
                    footer_lines.append(f"note: {_sanitize_header_value(note)}")
                footer_lines.append(f"output_lines: {self.output_lines}")
                footer_lines.append(f"log_bytes: {self.log_bytes}")
                footer_lines.append(f"log_capped: {'true' if self.log_capped else 'false'}")
                footer_lines.append("")
                try:
                    self._fh.write("\n".join(footer_lines).encode("utf-8", errors="replace"))
                    self._fh.flush()
                except OSError:
                    self.log_failed = True
            self._close_fh_locked()

    def _select_windows_locked(self) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        seen_starts: set[int] = set()
        ordered: list[dict[str, Any]] = []
        if self._first_anchor is not None:
            ordered.append(self._first_anchor)
        ordered.extend(self._recent_anchors)
        for win in ordered:
            start = win["start_line"]
            if start in seen_starts:
                continue
            seen_starts.add(start)
            candidates.append(win)
        if len(candidates) <= MAX_WINDOWS_IN_SUMMARY:
            return candidates
        # Preserve first anchor for root cause plus the latest distinct anchors.
        return [candidates[0], *candidates[-(MAX_WINDOWS_IN_SUMMARY - 1) :]]

    def _head_tail_text(self, room: int) -> tuple[str, str]:
        if room <= 0:
            return "", ""
        head_budget = int(room * 0.3)
        tail_budget = room - head_budget

        head_parts: list[str] = []
        used_head = 0
        for _, line in self._head_lines:
            piece = line + "\n"
            if head_parts and used_head + len(piece) > head_budget:
                break
            if not head_parts and len(piece) > head_budget:
                head_parts.append(line[:head_budget])
                used_head = len(head_parts[0])
                break
            head_parts.append(piece)
            used_head += len(piece)

        tail_rev: list[str] = []
        used_tail = 0
        for _, line in reversed(self._tail_lines):
            piece = line + "\n"
            if tail_rev and used_tail + len(piece) > tail_budget:
                break
            if not tail_rev and len(piece) > tail_budget:
                tail_rev.append(line[-tail_budget:])
                used_tail = len(tail_rev[0])
                break
            tail_rev.append(piece)
            used_tail += len(piece)
        tail_parts = list(reversed(tail_rev))
        return "".join(head_parts).rstrip("\n"), "".join(tail_parts).rstrip("\n")

    def _tail_next_read(self, readable_lines: int) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "start_line": max(1, readable_lines - 60),
            "end_line": readable_lines,
        }

    def build_summary(
        self,
        status: str,
        reason: str = "",
    ) -> tuple[str, bool, dict[str, Any] | None]:
        """Build a bounded character-budgeted summary with optional structured evidence."""
        budget = SUCCESS_SUMMARY_CHARS if status == "done" else FAILURE_SUMMARY_CHARS
        with self._lock:
            log_warn = "Log unavailable or incomplete.\n" if self.log_failed else ""
            cap_warn = (
                f"[log capped at {self.log_bytes} bytes; {self._disk_lines + (1 if self._disk_partial else 0)} readable lines on disk]\n"
                if self.log_capped
                else ""
            )
            prefix = log_warn + cap_warn + (f"{reason}\n" if reason else "")
            readable_lines = self._disk_lines + (1 if self._disk_partial else 0)
            can_read_back = not self.log_failed and readable_lines > 0

            if not self.log_capped and not self._full_overflow:
                verbatim = _sanitize_summary_text("".join(self._full_chunks))
                if not verbatim and not prefix:
                    return "(no output)", False, None
                if not verbatim:
                    return prefix.rstrip("\n")[:budget], False, None
                combined = prefix + verbatim
                if len(combined) <= budget:
                    return combined, False, None

            marker = (
                "\n...[truncated; use read_task_output]\n"
                if can_read_back
                else "\n...[truncated]\n"
            )
            if len(prefix) + len(marker) >= budget:
                trimmed_marker = marker.strip("\n")
                head_room = max(0, budget - len(trimmed_marker))
                text = (prefix[:head_room].rstrip() + trimmed_marker)[:budget]
                return text, True, None

            room = budget - len(prefix) - len(marker)

            windows = [] if status == "done" else self._select_windows_locked()
            evidence = {"next_read": self._tail_next_read(readable_lines)} if can_read_back else None
            if not windows:
                head_text, tail_text = self._head_tail_text(room)
                summary = (prefix + head_text + marker + tail_text)[:budget]
                return summary, True, evidence

            body, selected_meta = self._render_windows_locked(windows, room, marker)
            summary = (prefix + body)[:budget]
            if can_read_back and selected_meta:
                in_disk_meta = [m for m in selected_meta if m["start_line"] <= readable_lines]
                if in_disk_meta:
                    clamped_meta = [
                        {
                            "start_line": m["start_line"],
                            "end_line": min(m["end_line"], readable_lines),
                            "anchor_line": min(m["anchor_line"], readable_lines),
                        }
                        for m in in_disk_meta
                    ]
                    primary = clamped_meta[0]
                    next_start = max(1, primary["start_line"] - 10)
                    next_end = max(next_start, min(primary["end_line"] + 40, readable_lines))
                    evidence = {
                        "windows": clamped_meta,
                        "next_read": {
                            "task_id": self.task_id,
                            "start_line": next_start,
                            "end_line": next_end,
                        },
                    }
            return summary, True, evidence

    def _render_windows_locked(
        self, windows: list[dict[str, Any]], room: int, marker: str,
    ) -> tuple[str, list[dict[str, int]]]:
        # Reserve space for trailing tail lines if they do not overlap the last anchor window.
        last_win_end = max(w["end_line"] for w in windows)
        extra_tail_lines = [(ln, txt) for ln, txt in self._tail_lines if ln > last_win_end][-12:]
        tail_block = ""
        if extra_tail_lines:
            tail_budget = min(700, room // 4)
            chosen: list[str] = []
            used = 0
            for _, txt in reversed(extra_tail_lines):
                cost = len(txt) + 1
                if chosen and used + cost > tail_budget:
                    break
                if not chosen and cost > tail_budget:
                    chosen.append(txt[-tail_budget:])
                    break
                chosen.append(txt)
                used += cost
            tail_block = "\n".join(reversed(chosen))

        tail_cost = len(tail_block) + (1 if tail_block else 0)
        windows_budget = max(0, room - tail_cost)
        rendered_windows: list[str] = []
        used_windows = 0
        selected_meta: list[dict[str, int]] = []
        for win in windows:
            block = _format_window(win)
            sep = 2 if rendered_windows else 0
            if used_windows + sep + len(block) <= windows_budget:
                rendered_windows.append(block)
                used_windows += sep + len(block)
                selected_meta.append(
                    {
                        "start_line": win["start_line"],
                        "end_line": win["end_line"],
                        "anchor_line": win["anchor_line"],
                    }
                )
            elif not rendered_windows:
                clipped = block[: max(0, windows_budget)].rstrip("\n")
                if clipped:
                    rendered_windows.append(clipped)
                    selected_meta.append(
                        {
                            "start_line": win["start_line"],
                            "end_line": win["end_line"],
                            "anchor_line": win["anchor_line"],
                        }
                    )
                break

        body_parts: list[str] = []
        if rendered_windows:
            body_parts.append("\n\n".join(rendered_windows))
        if tail_block:
            body_parts.append(tail_block)
        body = marker.join(body_parts) if len(body_parts) == 2 else "".join(body_parts) + marker
        return body, selected_meta


def _bounds(fh: BinaryIO, task_id: str, size: int, live: bool) -> tuple[int, int, bool]:
    if fh.readline(256) != f"=== gemini-bus task: {task_id} ===\n".encode():
        raise ValueError
    for _ in range(6):
        if fh.readline(SCAN_BYTES) == b"--- STREAM OUTPUT ---\n":
            break
    else:
        raise ValueError
    start = fh.tell()
    if start > size:
        raise ValueError
    fh.seek(max(start, size - 65536))
    base = fh.tell()
    tail = fh.read(size - base)
    # The writer finalizes the file before the terminal database update commits.
    marker = tail.rfind(b"\n--- RESULT ---\n")
    if marker >= 0 and FOOTER.match(tail, marker):
        return start, base + marker, False
    if not live:
        return start, size, False
    while b"\n" not in tail and base > start:
        previous = max(start, base - 65536)
        fh.seek(previous)
        tail = fh.read(base - previous)
        base = previous
    nl_pos = tail.rfind(b"\n")
    if nl_pos < 0:
        # Live task has output bytes but no newline yet; surface partial bytes safely.
        return start, size, size > start
    return start, base + nl_pos + 1, False


def _byte_offset_for_chars(raw: bytes, char_count: int) -> int:
    """Find the byte boundary after char_count UTF-8 characters, including replacement spans."""
    if char_count <= 0:
        return 0
    prefix = raw.decode("utf-8", "replace")[:char_count]
    if "\ufffd" not in prefix:
        return len(prefix.encode("utf-8"))

    # A partial multibyte sequence decodes as one replacement until its last byte.
    # The longest prefix with this character count consumes the entire span.
    low, high = char_count, len(raw)
    while low < high:
        mid = (low + high + 1) // 2
        if len(raw[:mid].decode("utf-8", "replace")) <= char_count:
            low = mid
        else:
            high = mid - 1
    return min(low, len(raw))


@contextmanager
def open_regular_log_readonly(
    path: Path,
    *,
    mode: str = "rb",
    expected_dir: Path | None = None,
    encoding: str | None = None,
    errors: str | None = None,
) -> Iterator[tuple[Any, os.stat_result]]:
    """Open a regular log file safely with O_NOFOLLOW | O_NONBLOCK and S_ISREG fstat verification."""
    if mode not in ("r", "rb"):
        raise ValueError(f"open_regular_log_readonly only supports 'r' or 'rb', got: {mode!r}")
    name = path.name
    if not name or name in (".", ".."):
        raise ValueError(f"Invalid log filename: {path!r}")
    if expected_dir is not None:
        if path.parent != expected_dir:
            raise OSError(f"Log path {path} is outside expected directory {expected_dir}")
        target_dir = expected_dir
    else:
        target_dir = path.parent

    with _directory_fd(target_dir) as dir_fd:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink > 1:
            raise OSError(f"Refusing unsafe log file: {path}")
        fdopen_kwargs: dict[str, Any] = {}
        if "b" not in mode:
            fdopen_kwargs["encoding"] = encoding or "utf-8"
            fdopen_kwargs["errors"] = errors or "replace"
        fh = os.fdopen(fd, mode, **fdopen_kwargs)
        fd = -1
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise

    with fh:
        yield fh, info


_MAX_CURSOR_CHARS = 4096


def _encode_cursor(state: dict[str, Any]) -> str:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    if len(encoded) > _MAX_CURSOR_CHARS:
        raise ValueError("Cursor too large")
    return encoded


def _decode_cursor(cursor: str, query: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    if len(cursor) > _MAX_CURSOR_CHARS or not cursor.isascii():
        raise ValueError
    raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
    state = json.loads(raw.decode("utf-8"))
    fields = ("first", "last", "limit", "pos", "line", "col", "through")
    if not isinstance(state, dict) or state.keys() != {"query", "mode", *fields}:
        raise ValueError
    if state["query"] != query or any(type(state[key]) is not int for key in fields):
        raise ValueError
    # Reject noncanonical encodings and numeric aliases (true, 1.0) of integer fields.
    if _encode_cursor({**state, "query": query}) != cursor:
        raise ValueError
    first, last, limit, pos, line, col, through = (state[key] for key in fields)
    start_line, end_line, search = query["start"], query["end"], query["search"]
    if (
        first < 1 or (last and last < first)
        or not start <= pos < limit <= end
        or not 1 <= line <= pos - start + 1
        or not 0 <= col <= pos - start
        or not 0 <= through <= limit + 11
        or (last and line > last)
    ):
        raise ValueError
    if state["mode"] == "evidence_window":
        if start_line or end_line or search:
            raise ValueError
    elif (
        state["mode"] != ("search" if search else "range")
        or first != (start_line or 1) or last != end_line
    ):
        raise ValueError
    return state


def _initial_cursor(task: dict[str, Any], query: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    first, last = query["start"] or 1, query["end"]
    mode = "search" if query["search"] else "range"
    if not query["start"] and not last and mode == "range" and task["status"] in ("failed", "timed_out", "cancelled"):
        nr = (task.get("evidence") or {}).get("next_read")
        if isinstance(nr, dict) and isinstance(nr.get("start_line"), int) and nr["start_line"] >= 1:
            first = nr["start_line"]
            if isinstance(nr.get("end_line"), int) and nr["end_line"] >= first:
                last = nr["end_line"]
            mode = "evidence_window"
    return {
        "query": query, "mode": mode, "first": first, "last": last,
        "limit": end, "pos": start, "line": 1, "col": 0, "through": 0,
    }


def _read_page(
    fh: BinaryIO, state: dict[str, Any], max_chars: int, current_end: int, is_partial: bool,
) -> tuple[str, bool]:
    first, last, end = state["first"], state["last"], state["limit"]
    pos, line, col, through = state["pos"], state["line"], state["col"], state["through"]
    search, context = state["query"]["search"], state["query"]["context"]
    prefix, newline, rest = search.partition("\n")
    needle = prefix + newline
    continuation = rest.encode("utf-8")
    extra = search[:-1].count("\n")
    recent: deque[tuple[int, int, int]] = deque(maxlen=context)
    line_start = (pos, line, col)
    pieces: list[str] = []
    stop = min(pos + SCAN_BYTES, end)
    read_pos = fh.tell()
    cache_base, cache = 0, b""

    def matches_continuation(offset: int, lineno: int) -> bool:
        # A leading newline can require this check on every line. Reuse one block
        # without moving the sequential reader or crossing the frozen stream end.
        nonlocal cache_base, cache
        if not continuation:
            return True
        if (last and lineno + extra > last) or offset + len(continuation) > end:
            return False
        if offset < cache_base or offset + len(continuation) > cache_base + len(cache):
            cache_base = offset
            cache = os.pread(fh.fileno(), min(65536, end - offset), offset)
        return cache.startswith(continuation, offset - cache_base)

    while pos < stop and (not last or line <= last):
        if read_pos != pos:
            fh.seek(pos)
        raw = fh.readline(min(65536, end - pos))
        if not raw:
            raise OSError
        read_pos = pos + len(raw)
        complete = raw.endswith(b"\n") or (not is_partial and read_pos == end == current_end)
        text, used = codecs.utf_8_decode(raw, "replace", complete)
        if not used:
            # The only bytes left in the live snapshot are an incomplete UTF-8 sequence.
            return "".join(pieces), False
        raw = raw[:used]
        skip = 0
        omitted = ""
        if search and line >= first and needle in text and matches_continuation(read_pos, line):
            through = line + extra + context
            if recent:
                # Only revisit lines actually needed as before-context. A cursor
                # inside this window carries 'through' across output pages.
                pos, line, col = recent[0]
                recent.clear()
                continue
            if len(text) > max_chars:
                skip = max(0, text.index(needle) - 80)
                if skip:
                    omitted = f"...[omitted {col}..{col + skip - 1}] "

        emit = line >= first and (not search or line <= through)
        if emit:
            label = f"{line}:{col + skip} {omitted}"
            room = max_chars - len(label)
            if room < 1:
                break
            chunk = text[skip:skip + room]
            pieces.append(label + chunk)
            max_chars -= len(label) + len(chunk)
            if skip + len(chunk) < len(text):
                pos += _byte_offset_for_chars(raw, skip + len(chunk))
                col += skip + len(chunk)
                break
        elif line >= first and search:
            if complete:
                recent.append(line_start)
            elif read_pos < end:
                # Retain a possible prefix split across 64 KiB reads.
                keep = max(1, len(text) - len(needle) + 1)
                pos += _byte_offset_for_chars(raw, keep)
                col += keep
                continue

        pos += used
        if complete:
            line, col = line + 1, 0
            line_start = (pos, line, col)
        else:
            col += len(text)
            if read_pos == end:
                return "".join(pieces), False
            if emit:
                break

    if stop <= pos < end and (not last or line <= last):
        # Preserve unprinted context at the scan boundary, always making progress.
        for offset, lineno, column in recent:
            if offset > state["pos"]:
                pos, line, col = offset, lineno, column
                break
    state.update(pos=pos, line=line, col=col, through=through)
    return "".join(pieces), pos < end and (not last or line <= last)


def read_output(
    task_id: str,
    start_line: int = 0,
    end_line: int = 0,
    search: str = "",
    context_lines: int = 3,
    max_chars: int = 4000,
    cursor: str = "",
) -> dict[str, Any]:
    """Read bounded slices of a task's persisted stream output without spawning a shell."""
    if (
        not db.validate_task_id(task_id)
        or any(not isinstance(v, int) or isinstance(v, bool) for v in (start_line, end_line, context_lines, max_chars))
        or start_line < 0
        or end_line < 0
        or (start_line > 0 and end_line and end_line < start_line)
        or not isinstance(search, str)
        or len(search) > 256
        or not 0 <= context_lines <= 10
        or not 256 <= max_chars <= 8000
        or not isinstance(cursor, str)
    ):
        return {"error": "invalid_parameters"}
    try:
        search.encode("utf-8")
    except UnicodeEncodeError:
        return {"error": "invalid_parameters"}

    task = db.get_task(task_id)
    if not task:
        return {"error": "task_not_found"}

    live = task["status"] in ("pending", "running")
    logs = db.get_logs_dir()
    if logs.is_symlink():
        return {"error": "log_unavailable"}
    try:
        path = db.derive_log_path(task_id)
    except ValueError:
        return {"error": "invalid_parameters"}

    try:
        with open_regular_log_readonly(path, mode="rb", expected_dir=logs) as (fh, info):
            start, end, is_partial = _bounds(fh, task_id, info.st_size, live)
            query = {
                "task": task_id, "file": [info.st_dev, info.st_ino], "start": start_line,
                "end": end_line, "search": search, "context": context_lines,
            }
            if cursor:
                try:
                    state = _decode_cursor(cursor, query, start, end)
                except (ValueError, RecursionError):
                    return {"error": "invalid_cursor"}
            else:
                state = _initial_cursor(task, query, start, end)

            result: dict[str, Any] = {
                "task_id": task_id, "status": task["status"], "live": live,
                "view_mode": state["mode"], "start_line": state["first"],
            }
            if is_partial:
                result["partial"] = True
                if state["first"] > 1:
                    return {**result, "content": "", "has_more": False}

            content, more = _read_page(fh, state, max_chars, end, is_partial)
            if more:
                try:
                    result["next_cursor"] = _encode_cursor(state)
                except ValueError:
                    return {"error": "invalid_parameters"}
            return {**result, "content": content, "has_more": more}
    except FileNotFoundError:
        return {"error": "log_not_ready" if live else "log_unavailable"}
    except (OSError, ValueError):
        return {"error": "log_unavailable"}
