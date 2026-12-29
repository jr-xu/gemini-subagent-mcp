"""Stateless stdio bridge to the Gemini.app subagent queue."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, TypeVar

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from gemini_subagent import __version__
from gemini_subagent.host import db as host_db
from gemini_subagent.mcp_common import (
    add_optional_fields,
    clamp_env_int,
    compute_service_liveness,
    configure_mcp_logging,
    db_busy_response,
    dumps_utf8,
    has_control_chars,
    is_db_busy_error,
    json_list_result,
    json_result,
    none_to,
    same_workspace,
    validate_quarantined_workspaces,
    validate_utf8_text,
)
from gemini_subagent.subagent import ax_client, db, policy

SUBAGENT_SERVER_INSTRUCTIONS = """\
Delegate project tasks to Gemini.app inside a connected folder.
- Check get_subagent_health for the daemon, host worker and directory policy.
- Keep the task_id. A wait timeout leaves the task active. Do NOT re-dispatch.
- Poll get_subagent_status and pass next_read to read_subagent_result for more.
- After reconnecting, check list_subagent_tasks before retrying side effects.
- Host activity is correlated by workspace. Cancelling it can affect other work.
"""
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_SUMMARY_CHARS = 3500
_T = TypeVar("_T")
logger = logging.getLogger(__name__)

mcp = FastMCP("gemini-subagent", instructions=SUBAGENT_SERVER_INSTRUCTIONS)
mcp._mcp_server.version = __version__


def _max_wait_seconds() -> int:
    return clamp_env_int("SUBAGENT_MAX_WAIT_SECONDS", 55, 5, 165)


def _default_wait_seconds() -> int:
    return clamp_env_int("SUBAGENT_DEFAULT_WAIT_SECONDS", 45, 0, _max_wait_seconds())


def _mcp_db_busy_timeout_ms(remaining_seconds: float | None = None) -> int:
    ms = clamp_env_int("SUBAGENT_MCP_DB_BUSY_TIMEOUT_MS", 2000, 100, 5000)
    return ms if remaining_seconds is None else max(100, min(ms, int(remaining_seconds * 1000)))


async def _run_db(
    fn: Callable[..., _T],
    *args: Any,
    deadline: float | None = None,
    min_remaining: float | None = None,
    **kwargs: Any,
) -> _T:
    def call() -> _T:
        if deadline is None:
            remaining = None
        else:
            remaining = deadline - time.monotonic()
            if min_remaining is not None:
                remaining = max(remaining, min_remaining)
            elif remaining <= 0:
                remaining = None
        ms = _mcp_db_busy_timeout_ms(remaining)
        with db.db_busy_timeout(ms), host_db.db_busy_timeout(ms):
            return fn(*args, **kwargs)

    return await asyncio.to_thread(call)


def _error(code: str, **fields: Any) -> CallToolResult:
    return json_result({"error": code, **fields}, is_error=True)


def _failure(action: str, exc: ValueError | sqlite3.OperationalError) -> CallToolResult:
    if isinstance(exc, ValueError):
        return _error("invalid_parameters", message=str(exc))
    if is_db_busy_error(exc):
        return json_result(db_busy_response(action, "list_subagent_tasks"), is_error=True)
    raise exc


def _check_cwd(cwd: str) -> None:
    cwd.encode("utf-8")
    if has_control_chars(cwd) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise ValueError("cwd must be an absolute, existing directory without control characters.")


def _probe(cwd: str) -> dict:
    """Avoid ax_client's automatic build/repair path for missing or stale installations."""
    try:
        override = (os.environ.get("GEMINI_SUBAGENT_HELPER_BIN") or "").strip()
        binary = Path(override).expanduser() if override else None
        if binary is not None and ax_client.has_symlinked_artifact(binary):
            raise OSError(f"Refusing symlinked helper artifact: {binary}")
        external = (
            binary is not None
            and not ax_client.is_managed_helper_path(binary)
            and not ax_client.hash_path(binary).exists()
        )
        info = ax_client.check_helper_binary_readonly(helper_bin=binary)
        err = ax_client.helper_binary_error(info, external=external)
        if err is not None:
            messages = {
                "helper_missing_or_not_executable": "is missing or not executable",
                "helper_quarantined": "is quarantined",
                "helper_arch_mismatch": "architecture mismatch",
                "helper_stale": "is stale",
            }
            raise OSError(f"AX helper binary {messages.get(err, 'is unusable')}: {info['helper_bin']}")
        code, payload = ax_client.resolve_mount(cwd)
    except OSError as exc:
        return {"ok": False, "error": "ax_helper_unavailable", "message": str(exc)}
    if code or payload.get("ok") is not True or payload.get("code", 0):
        raw_error = payload.get("error")
        error = "dir_not_connected" if raw_error == "dir_not_connected" else "ax_helper_unavailable"
        result = {**payload, "ok": False, "code": code or payload.get("code"), "error": error}
        if raw_error and raw_error != error:
            result["helper_error"] = str(raw_error)
            result["message"] = str(raw_error)
        return result
    return payload


def _daemon_ax_status(daemon: dict, daemon_alive: bool) -> dict:
    ax_check = daemon.get("ax_check") if isinstance(daemon, dict) else None
    if not daemon_alive:
        result: dict[str, Any] = {
            "ok": False,
            "source": "daemon_state",
            "error": "daemon_offline",
            "trusted": None,
            "gemini_running": None,
            "connected_folders": [],
        }
        if isinstance(ax_check, dict) and ax_check.get("checked_at"):
            result["last_checked_at"] = ax_check["checked_at"]
        return result
    if not isinstance(ax_check, dict):
        return {
            "ok": False,
            "source": "daemon_state",
            "error": "ax_check_unavailable",
            "trusted": None,
            "gemini_running": None,
            "connected_folders": [],
        }
    value = ax_check.get("code")
    try:
        if value is not None and type(value) not in (int, str):
            raise TypeError
        code = 0 if value is None else int(value)
    except (TypeError, ValueError):
        code = 1
    ok = bool(not code and ax_check.get("ok") is True)
    result = {
        "source": "daemon_state",
        **{k: v for k, v in ax_check.items() if k != "landmarks"},
        "ok": ok,
        "code": code,
        "trusted": ax_check.get("trusted"),
        "gemini_running": ax_check.get("gemini_running"),
        "connected_folders": ax_check["connected_folders"]
        if isinstance(ax_check.get("connected_folders"), list)
        else [],
    }
    if not ok and not result.get("error"):
        result["error"] = "ax_check_failed"
    return result


def _check_approval_ceiling(approval: dict, request_mode: str, host_commands: bool) -> dict | None:
    if request_mode == "deny":
        return None
    d_policy = approval["policy"]
    d_allowlist = approval["raw_allowlist"]
    d_cap = approval["max_approvals"]
    if d_policy == "deny" or d_cap <= 0:
        return {
            "error": "approval_policy_exceeded",
            "message": f"Requested tool_approval_mode={request_mode!r} exceeds daemon policy {d_policy!r} (max_approvals={d_cap}).",
            "daemon_policy": d_policy,
        }
    if request_mode == "allow_host_commands" and d_policy == "readonly_gemini_bus":
        return {
            "error": "approval_policy_exceeded",
            "message": "Requested tool_approval_mode='allow_host_commands' exceeds daemon policy 'readonly_gemini_bus'.",
            "daemon_policy": d_policy,
        }
    effective_tools, _ = policy.compute_effective_approval_tools(
        d_policy, d_allowlist, request_mode, host_commands=host_commands
    )
    if not effective_tools:
        return {
            "error": "approval_policy_exceeded",
            "message": f"Requested tool_approval_mode={request_mode!r} permits no tools under daemon policy {d_policy!r}.",
            "daemon_policy": d_policy,
        }
    if (
        request_mode == "allow_host_commands"
        and d_policy == "allowlist"
        and effective_tools <= policy.READONLY_GEMINI_BUS_TOOLS
    ):
        return {
            "error": "approval_policy_exceeded",
            "message": "Requested tool_approval_mode='allow_host_commands' exceeds daemon allowlist (only read-only tools are permitted).",
            "daemon_policy": d_policy,
        }
    return None


def _quarantines(raw_state: dict | None) -> list[dict] | None:
    # list_quarantined_workspaces opens a writable connection and migrates old buses.
    try:
        with host_db.db_busy_timeout(_mcp_db_busy_timeout_ms()):
            info = host_db.inspect_db_readonly()
        if not info.get("schema_ready"):
            return None
        raw = info["quarantined"]
    except FileNotFoundError:
        if raw_state is None and os.path.lexists(host_db.get_host_state_path()):
            return None
        raw = raw_state.get("quarantined_workspaces", []) if raw_state is not None else []
    except (OSError, sqlite3.DatabaseError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            raise
        logger.warning("Cannot verify workspace quarantine: %s", exc)
        return None
    return validate_quarantined_workspaces(raw)


def _directory_policy(cwd: str, mount: dict, state: dict, quarantined: list[dict] | None, host_commands: bool) -> dict:
    if not mount["ok"]:
        result = {"ok": False, "error": mount["error"], "host_commands_ready": False}
        if mount.get("message"):
            result["message"] = mount["message"]
        return result
    folders = mount.get("connected_folders", [mount.get("mount_dir")])
    return policy.evaluate_dual_allowlist(
        cwd,
        connected_folders=folders if isinstance(folders, list) else [],
        host_state=state,
        host_commands=host_commands,
        allow_unrestricted_roots=os.environ.get("SUBAGENT_ALLOW_UNRESTRICTED_ROOTS") == "1",
        quarantined_workspaces=quarantined,
    )


def _preflight(
    cwd: str,
    prompt: str,
    conv_id: str,
    model: str,
    timeout_minutes: int,
    request_id: str,
    host_commands: bool,
    tool_approval_mode: str = "deny",
) -> dict:
    if not policy.is_dispatch_allowed():
        return {"error": "dispatch_disabled"}
    blocked, reason = policy.check_recursion_guard(cwd=cwd)
    if blocked:
        return {"error": "recursion_blocked", "reason": reason}
    _check_cwd(cwd)
    if not prompt.strip() or "\0" in prompt or len(prompt.encode("utf-8")) > db.MAX_PROMPT_BYTES:
        raise ValueError("Invalid or oversized prompt.")
    for name, value in (("conv_id", conv_id), ("model", model)):
        value.encode("utf-8")
        if value != value.strip() or has_control_chars(value):
            raise ValueError(f"Invalid {name}.")
    db.validate_request_id(request_id or None)
    if not 1 <= timeout_minutes <= 120:
        raise ValueError("timeout_minutes must be between 1 and 120.")
    if tool_approval_mode not in policy.REQUEST_MODES:
        raise ValueError(f"Invalid tool_approval_mode: {tool_approval_mode!r}")
    mount = _probe(cwd)
    if not mount["ok"]:
        return mount
    raw_state = host_db.read_host_state()
    quarantined = _quarantines(raw_state) if host_commands else None
    checked = _directory_policy(cwd, mount, raw_state or {}, quarantined, host_commands)
    if not checked["ok"]:
        return checked
    daemon = db.read_daemon_state()
    if not compute_service_liveness(daemon)[0]:
        return {"error": "daemon_offline", "message": "Daemon heartbeat is missing or stale."}
    sec = policy.resolve_daemon_security_state(daemon, daemon_alive=True)
    if not sec["allow_dispatch"]:
        return {"error": "dispatch_disabled", "message": "Dispatch is disabled on the subagent daemon."}
    ceiling_error = _check_approval_ceiling(sec, tool_approval_mode, host_commands)
    if ceiling_error:
        return ceiling_error
    return checked


def _poll_hint(task_id: str) -> str:
    return f"Do NOT re-dispatch; poll get_subagent_status(task_id='{task_id}')."


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
)
async def dispatch_subagent(
    cwd: Annotated[str, Field(description="Absolute project directory inside a connected folder.")],
    prompt: Annotated[str, Field(description="Task brief or followup instruction.")],
    conv_id: Annotated[
        str, none_to(""), Field(description="Existing conv_id to continue (empty starts new task).")
    ] = "",
    model: Annotated[str, none_to(""), Field(description="Optional Gemini.app model name.")] = "",
    timeout_minutes: Annotated[int, none_to(15), Field(description="Task timeout in minutes (1..120).")] = 15,
    wait_seconds: Annotated[int, none_to(-1), Field(description="Wait seconds (0..max_wait; -1 default).")] = -1,
    request_id: Annotated[str, none_to(""), Field(description="Optional idempotency key.")] = "",
    tool_approval_mode: Annotated[
        Literal["deny", "readonly_only", "allow_host_commands"],
        none_to("deny"),
        Field(description="Tool confirmation mode (capped by daemon policy)."),
    ] = "deny",
    host_commands: Annotated[
        bool, none_to(True), Field(description="Require shell command runner readiness.")
    ] = True,
) -> CallToolResult:
    """Queue a Gemini.app task or followup and wait briefly."""
    started = time.monotonic()
    wait = _default_wait_seconds() if wait_seconds < 0 else min(wait_seconds, _max_wait_seconds())
    deadline = started + wait if wait > 0 else None
    model = model or os.environ.get("SUBAGENT_DEFAULT_MODEL", "")
    try:
        check = await asyncio.to_thread(
            _preflight, cwd, prompt, conv_id, model, timeout_minutes, request_id, host_commands, tool_approval_mode
        )
        if check.get("error"):
            return json_result(check, is_error=True)
        task, deduplicated = await _run_db(
            db.enqueue_subagent_task,
            prompt=prompt,
            cwd=check["target_dir"],
            mount_dir=check["mount_dir"],
            conv_id=conv_id or None,
            model=model or None,
            timeout_seconds=timeout_minutes * 60,
            request_id=request_id or None,
            tool_approval_mode=tool_approval_mode,
            host_commands=host_commands,
            deadline=None,
        )
    except db.RequestIdConflictError as exc:
        return _error("request_id_conflict", existing_task_id=exc.existing_task_id, message=str(exc))
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("dispatch_subagent", exc)

    tid = task["task_id"]
    logger.info("Queued %s (deduplicated=%s, wait=%ds)", tid, deduplicated, wait)
    response = {"task_id": tid, "status": task["status"], "cwd": task["cwd"], "hint": _poll_hint(tid)}
    if deduplicated or wait:
        try:
            response = await _get_subagent_status_until(tid, deadline=deadline)
            if not response["found"]:
                response = {"poll_error": response["error"]}
        except Exception as exc:
            logger.exception("Status poll failed after enqueue for %s", tid)
            busy = isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc)
            response = {"poll_error": "db_busy" if busy else type(exc).__name__}
        if "poll_error" in response:
            response.update(accepted=True, task_id=tid, status="unknown", hint=_poll_hint(tid))
    if deduplicated:
        response["deduplicated"] = True
    return json_result(response)


def _overview(task: dict) -> dict:
    result = {key: task[key] for key in ("task_id", "status", "cwd", "created_at", "updated_at")}
    return add_optional_fields(
        result,
        {
            "conv_id": task["conv_id"] or task["target_conv_id"],
            "app_state": task["app_state"],
            "model": task["model"],
            "elapsed_seconds": host_db.task_elapsed_seconds(task),
            "exit_code": task["exit_code"],
            "error": task["error"],
        },
    )


def _host_activity(task: dict) -> dict | None:
    activity = host_db.query_workspace_host_activity(
        task["cwd"], workspace_key=task["workspace_key"], since_iso=task["created_at"]
    )
    if not activity["available"] or not (activity["active"] or activity["recent_completed_count"]):
        return None
    compact = {"correlation": "workspace", "active": [], "recent_completed_count": activity["recent_completed_count"]}
    add_optional_fields(
        compact, {"latest_shell_at": activity["latest_shell_at"], "last_failure": activity["last_failure"]}
    )
    for item in activity["active"]:
        compact["active"].append({k: v for k, v in item.items() if k not in ("cwd", "workspace_key")})

    # Keep task IDs ahead of previews, which can cost several UTF-8 bytes per character.
    def fits() -> bool:
        return len(dumps_utf8(compact).encode()) <= 600

    for entry in [*reversed(compact["active"]), compact.get("last_failure")]:
        if fits():
            return compact
        if entry:
            entry.pop("command_preview", None)
    while compact["active"] and not fits():
        compact["active"].pop()
    return compact if fits() else None


def _cursor(task_id: str, source: str, start: int, end: int, search: str, offset: int) -> str:
    raw = json.dumps([task_id, source, start, end, search, offset], ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _status(task: dict, *, reconciled: bool = False) -> dict:
    tid = task["task_id"]
    terminal = task["status"] in db.TERMINAL_STATUSES
    result = {"found": True, **_overview(task)}
    if reconciled:
        result["reconciled"] = True
    add_optional_fields(
        result,
        {
            "started_at": task["started_at"],
            "mount_dir": task["mount_dir"],
            "result_path": task["result_path"],
            "cancel_requested": task["cancel_requested"],
            "host_activity": _host_activity(task),
        },
    )
    try:
        data, capped = db.safe_read_task_result(Path(task["cwd"]), tid)
    except (OSError, ValueError):
        pass
    else:
        text = data.decode("utf-8", errors="replace")
        result.update(result_lines=len(text.splitlines()), result_bytes=len(data))
        if capped:
            result["file_truncated"] = True
        if terminal:
            if task["status"] != "done":
                result["result_has_done"] = (not capped) and (db._done_start(text) is not None)
            result["summary"] = text[:_SUMMARY_CHARS]
            result["truncated"] = capped or len(text) > _SUMMARY_CHARS
            if result["truncated"]:
                result["next_read"] = {"task_id": tid, "cursor": _cursor(tid, "result", 0, 0, "", _SUMMARY_CHARS)}
    if not terminal:
        result["hint"] = _poll_hint(tid)
    elif result.get("truncated"):
        result["hint"] = "Pass next_read to read_subagent_result."
    elif task["status"] != "done":
        result["hint"] = "Inspect read_subagent_result(source='log') before retrying."
    return result


async def _get_subagent_status_until(task_id: str, *, deadline: float | None) -> dict:
    interval = 0.25
    while True:
        task = await _run_db(
            db.get_subagent_task,
            task_id,
            deadline=deadline,
            min_remaining=0.5 if deadline is not None else None,
        )
        if task is None:
            return {"found": False, "task_id": task_id, "error": "task_not_found"}
        remaining = 0.0 if deadline is None else deadline - time.monotonic()
        if task["status"] in db.TERMINAL_STATUSES or remaining <= 0:
            reconciled = False
            if db.is_reconcilable_terminal_task(task):
                updated, reconciled = await _run_db(
                    db.maybe_reconcile_subagent_task,
                    task,
                    deadline=deadline,
                    min_remaining=0.5 if deadline is not None else None,
                )
                if updated is not None:
                    task = updated
            return await asyncio.to_thread(_status, task, reconciled=reconciled)
        await asyncio.sleep(min(interval, remaining))
        interval = min(1.0, interval * 2)


@mcp.tool(structured_output=False, annotations=_READ_ONLY)
async def get_subagent_status(
    task_id: str,
    wait_seconds: Annotated[int, none_to(0), Field(description="Wait seconds (0..max_wait).")] = 0,
) -> CallToolResult:
    """Poll status and terminal result summary."""
    if not db.SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        return _error("invalid_parameters")
    wait = max(0, min(wait_seconds, _max_wait_seconds()))
    deadline = time.monotonic() + wait if wait > 0 else None
    try:
        response = await _get_subagent_status_until(task_id, deadline=deadline)
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("get_subagent_status", exc)
    return json_result(response, is_error=not response["found"])


def _slice(text: str, start: int, end: int, search: str) -> str:
    if not (start or end or search):
        return text
    lines = text.splitlines(keepends=True)[max(0, start - 1) : end or None]
    if not search:
        return "".join(lines)
    # Merge overlapping two-line context windows without duplicating matching lines.
    pieces = []
    through = 0
    for index, line in enumerate(lines):
        if search in line:
            pieces.extend(lines[max(through, index - 2) : index + 3])
            through = index + 3
    return "".join(pieces)


def _read_result(task_id: str, source: str, start: int, end: int, search: str, max_chars: int, cursor: str) -> dict:
    if not db.SUBAGENT_TASK_ID_RE.fullmatch(task_id) or start < 0 or end < 0 or (end and end < start):
        raise ValueError("Invalid task_id or line range.")
    search.encode("utf-8")
    cursor.encode("utf-8")
    offset = 0
    if cursor:
        try:
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            tid, src, first, last, query, offset = json.loads(raw)
            if (
                tid != task_id
                or src != source
                or not isinstance(query, str)
                or any(type(n) is not int or n < 0 for n in (first, last, offset))
                or (last and last < first)
                or (start and first != start)
                or (end and last != end)
                or (search and query != search)
                or offset == 0
            ):
                return {"error": "invalid_cursor"}
            start, end, search = first, last, query
        except (ValueError, TypeError, RecursionError):
            return {"error": "invalid_cursor"}
    task = db.get_subagent_task(task_id)
    if task is None:
        return {"error": "task_not_found"}
    try:
        if source == "log":
            data, capped = db.safe_read_regular_file(db.get_task_log_path(task_id))
        else:
            data, capped = db.safe_read_task_result(Path(task["cwd"]), task_id)
    except (OSError, ValueError):
        return {"error": "file_unavailable"}
    text = _slice(data.decode("utf-8", errors="replace"), start, end, search)
    if cursor and offset >= len(text):
        return {"error": "invalid_cursor"}
    stop = offset + max(256, min(max_chars, 12000))
    result = {
        "task_id": task_id,
        "source": source,
        "content": text[offset:stop],
        "has_more": stop < len(text),
        "truncated": capped or stop < len(text),
    }
    if capped:
        result["file_truncated"] = True
    if result["has_more"]:
        result["next_cursor"] = _cursor(task_id, source, start, end, search, stop)
    return result


@mcp.tool(structured_output=False, annotations=_READ_ONLY)
async def read_subagent_result(
    task_id: str,
    source: Annotated[Literal["result", "log"], none_to("result")] = "result",
    start_line: Annotated[int, none_to(0), Field(description="1-based (0 first).")] = 0,
    end_line: Annotated[int, none_to(0), Field(description="Inclusive (0 EOF).")] = 0,
    search: Annotated[str, none_to(""), Field(description="Literal match with context.")] = "",
    max_chars: Annotated[int, none_to(6000), Field(description="256..12000.")] = 6000,
    cursor: Annotated[str, none_to(""), Field(description="Previous next_cursor.")] = "",
) -> CallToolResult:
    """Page through result.md or the runner log."""
    try:
        response = await _run_db(_read_result, task_id, source, start_line, end_line, search, max_chars, cursor)
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("read_subagent_result", exc)
    return json_result(response, is_error="error" in response)


def _cancel(task_id: str, cancel_host_commands: bool) -> dict:
    if not db.SUBAGENT_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid task_id.")
    result = db.request_cancel_subagent_task(task_id)
    if result["status"] is None:
        return {**result, "error": "task_not_found"}
    if not cancel_host_commands:
        return result
    result["cancelled_host_task_ids"] = []
    if not result["cancelled"]:
        return result

    # The northbound cancellation is committed. Report host failures separately.
    try:
        task = db.get_subagent_task(task_id)
        if task is None:
            result["host_activity_unavailable"] = True
            return result
        activity = host_db.query_workspace_host_activity(
            task["cwd"],
            workspace_key=task["workspace_key"],
            since_iso=task["created_at"],
            max_active=sys.maxsize,
            busy_timeout_ms=_mcp_db_busy_timeout_ms(),
        )
        if not activity["available"]:
            bus_dir = host_db.get_bus_dir()
            db_path = host_db.get_db_path(bus_dir)
            if os.path.lexists(db_path) or os.path.islink(bus_dir) or (os.path.lexists(bus_dir) and not os.path.isdir(bus_dir)):
                result["host_activity_unavailable"] = True
            return result
    except (sqlite3.DatabaseError, OSError):
        result["host_activity_unavailable"] = True
        return result
    for item in activity["active"]:
        tid = item["task_id"]
        try:
            if host_db.cancel_task(tid)["cancelled"]:
                result["cancelled_host_task_ids"].append(tid)
        except (sqlite3.DatabaseError, OSError):
            result["host_activity_unavailable"] = True
    return result


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
)
async def cancel_subagent_task(
    task_id: str,
    cancel_host_commands: Annotated[
        bool, none_to(False), Field(description="Also cancel overlapping shell tasks.")
    ] = False,
) -> CallToolResult:
    """Request cancellation."""
    try:
        result = await _run_db(_cancel, task_id, cancel_host_commands)
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("cancel_subagent_task", exc)
    return json_result(result, is_error="error" in result)


def _list_tasks(limit: int, status: str, cwd: str) -> list[dict]:
    if error := validate_utf8_text(cwd, field="cwd"):
        raise ValueError(error)
    tasks = db.list_subagent_tasks(limit=max(1, min(limit, 200)), status=status or None, cwd=cwd or None)
    return [{**_overview(task), "prompt_preview": " ".join(task["prompt"].split())[:120]} for task in tasks]


@mcp.tool(structured_output=False, annotations=_READ_ONLY)
async def list_subagent_tasks(
    limit: Annotated[int, none_to(10), Field(description="1..200.")] = 10,
    status: Annotated[
        Literal["", "pending", "dispatching", "running", "done", "failed", "cancelled", "timed_out", "interrupted"],
        none_to(""),
    ] = "",
    cwd: Annotated[str, none_to("")] = "",
) -> CallToolResult:
    """List recent tasks."""
    try:
        tasks = await _run_db(_list_tasks, limit, status, cwd)
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("list_subagent_tasks", exc)
    return json_list_result(tasks)


def _health(cwd: str) -> dict:
    if cwd:
        _check_cwd(cwd)
    daemon = db.read_daemon_state() or {}
    daemon_alive, _ = compute_service_liveness(daemon)
    empty_pool = db.EMPTY_POOL
    db_error = None
    try:
        snapshot = db.readonly_subagent_snapshot()
    except (OSError, sqlite3.DatabaseError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            raise
        logger.warning("Cannot read subagent DB snapshot: %s", exc)
        db_error = f"{type(exc).__name__}: {exc}"[:200]
        snapshot = None
    raw_state = host_db.read_host_state()
    state = raw_state or {}
    worker_alive = compute_service_liveness(state)[0]
    roots, valid_roots = policy.parse_allowed_roots_checked(state.get("allowed_roots")) if worker_alive else ([], False)
    quarantined = _quarantines(raw_state)
    sec = policy.resolve_daemon_security_state(daemon, daemon_alive=daemon_alive)
    approval = {
        "policy": sec["policy"],
        "allowlist": sorted(sec["allowlist"]),
        "max_approvals": sec["max_approvals"],
    }
    pool = dict(snapshot["pool"]) if snapshot else dict(empty_pool)
    pool_by_mount = snapshot["pool_by_mount"] if snapshot else {}
    info = {
        "bridge_version": __version__,
        "daemon_alive": daemon_alive,
        "daemon_pid": daemon.get("daemon_pid"),
        "heartbeat_at": daemon.get("heartbeat_at"),
        "db_ok": db_error is None,
        "active_tasks": snapshot["active_tasks"] if snapshot else 0,
        "pool": pool,
        "ax": _daemon_ax_status(daemon, daemon_alive),
        "approval_policy": approval,
        "dispatch_allowed": daemon_alive and sec["allow_dispatch"],
        "allow_fresh_conversation": daemon_alive,
        "max_wait_seconds": _max_wait_seconds(),
        "default_wait_seconds": _default_wait_seconds(),
        "host": {
            "worker_alive": worker_alive,
            "degraded": worker_alive and bool(state.get("degraded")),
            "allow_host_commands": state.get("allow_host_commands") if worker_alive else None,
            "allowed_roots": roots if valid_roots else None,
            "quarantined_workspaces": quarantined,
        },
    }
    if db_error:
        info["db_error"] = db_error
    if cwd:
        checked = _directory_policy(cwd, _probe(cwd), state, quarantined, True)
        info["dual_allowlist"] = checked
        if mount := checked.get("mount_dir"):
            mount_pool = dict(empty_pool)
            for candidate, counts in pool_by_mount.items():
                if same_workspace(candidate, mount):
                    for key in mount_pool:
                        mount_pool[key] += counts[key]
            info["mount_pool"] = mount_pool
    return info


@mcp.tool(structured_output=False, annotations=_READ_ONLY)
async def get_subagent_health(cwd: Annotated[str, none_to("")] = "") -> CallToolResult:
    """Check daemon, pool, Gemini.app, host and directory policy."""
    try:
        return json_result(await _run_db(_health, cwd))
    except (ValueError, sqlite3.OperationalError) as exc:
        return _failure("get_subagent_health", exc)


def main(argv: list[str] | None = None) -> int | None:
    parser = argparse.ArgumentParser(prog="gemini-subagent-mcp")
    parser.add_argument("--vm", action="store_true", help="Proxy stdio to the configured macOS VM")
    parser.add_argument("--vm-config", metavar="PATH", help="VM configuration file (implies --vm)")
    args = parser.parse_args(argv)
    if args.vm or args.vm_config is not None or os.environ.get("SUBAGENT_VM_MODE", "").strip() == "1":
        from gemini_subagent import vm_bridge

        return vm_bridge.run_vm_mcp_proxy(args.vm_config)

    configure_mcp_logging(
        tag="gemini-subagent-mcp",
        logger_name=__name__,
        get_logs_dir=db.get_logs_dir,
        filename="subagent_mcp.log",
        attach_file=True,
    )
    logger.info("Starting gemini-subagent-mcp v%s", __version__)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    sys.exit(main())
