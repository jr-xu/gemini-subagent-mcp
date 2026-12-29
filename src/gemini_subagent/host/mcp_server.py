"""Stdio MCP bridge for gemini-bus · Host Command MCP.

Pure SQLite + read-only log/state access; never spawns subprocesses.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from typing import Annotated, Any, Callable, Literal, TypeVar

from pydantic import Field

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ToolAnnotations

from gemini_subagent.host import __version__, db, env, output
from gemini_subagent.mcp_common import (
    add_optional_fields,
    clamp_env_int,
    compute_service_liveness,
    configure_mcp_logging,
    db_busy_response,
    is_db_busy_error,
    is_version_compatible,
    json_list_result,
    json_result,
    none_to,
    normalize_allowed_roots,
    validate_quarantined_workspaces,
    validate_utf8_text,
)

SERVER_INSTRUCTIONS = """\
Host macOS shell command runner (gemini-bus v2.1.0).
- Use run_host_command for host tests, builds, linters, package managers, gh CLI, and host scripts.
- Keep native file tools for reading/editing files and official MCPs for what they cover.
- When output is truncated or fails, call read_task_output with next_read instead of re-running.
- After reconnects, call list_tasks(cwd=...) before re-running commands with side effects.
- Never blindly retry tasks in 'interrupted' state.
"""

PROMPT_PREVIEW_CHARS = 120
DEFAULT_MCP_DB_BUSY_TIMEOUT_MS = 2000

_T = TypeVar("_T")


def _mcp_db_busy_timeout_ms(remaining_seconds: float | None = None) -> int:
    base_ms = clamp_env_int("GEMINI_BUS_MCP_DB_BUSY_TIMEOUT_MS", DEFAULT_MCP_DB_BUSY_TIMEOUT_MS, 100, 5000)
    if remaining_seconds is not None:
        return max(100, min(base_ms, int(max(0.1, remaining_seconds) * 1000)))
    return base_ms


async def _run_db(
    fn: Callable[..., _T],
    *args: Any,
    busy_timeout_ms: int | None = None,
    **kwargs: Any,
) -> _T:
    """Run a blocking SQLite operation off the asyncio event loop with bounded busy_timeout."""
    ms = busy_timeout_ms if busy_timeout_ms is not None else _mcp_db_busy_timeout_ms()

    def _call() -> _T:
        with db.db_busy_timeout(ms):
            return fn(*args, **kwargs)

    return await asyncio.to_thread(_call)


def _max_wait_seconds() -> int:
    # Gemini Desktop v1.159 enforces a hard 20s Local MCP tool call timeout;
    # default cap 17s leaves safe headroom for enqueue/stdio overhead.
    return clamp_env_int("GEMINI_BUS_MAX_WAIT_SECONDS", 17, 15, 120)


def _default_wait_seconds() -> int:
    return clamp_env_int("GEMINI_BUS_DEFAULT_WAIT_SECONDS", 15, 0, _max_wait_seconds())


def _explicit_queue_ttl() -> int | None:
    """Return explicit bridge-side GEMINI_BUS_QUEUE_TTL override, or None to defer to Worker config."""
    raw = os.environ.get("GEMINI_BUS_QUEUE_TTL")
    if raw is None or not raw.strip():
        return None
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        return None


def _configure_logging(*, attach_file: bool = False) -> None:
    configure_mcp_logging(
        tag="gemini-bus-mcp",
        logger_name=__name__,
        get_logs_dir=db.get_logs_dir,
        filename="mcp_server.log",
        attach_file=attach_file,
    )


logger = logging.getLogger(__name__)
mcp = FastMCP("gemini-bus", instructions=SERVER_INSTRUCTIONS)
mcp._mcp_server.version = __version__
_compute_worker_liveness = compute_service_liveness


def _db_error_response(op: str, exc: Exception) -> dict[str, Any]:
    logger.exception("Database error during %s", op)
    return {
        "error": "db_error",
        "message": f"Database error during {op}: {type(exc).__name__}",
    }


def _accepted_unknown_response(task_id: str, poll_error: str, *, deduplicated: bool) -> dict[str, Any]:
    """Build a non-error post-enqueue response when subsequent status polling fails."""
    unknown_res: dict[str, Any] = {
        "accepted": True,
        "task_id": task_id,
        "status": "unknown",
        "poll_error": poll_error,
        "hint": "Command was enqueued. Poll get_task_status with this task_id. Do NOT re-run.",
    }
    if deduplicated:
        unknown_res["deduplicated"] = True
    return unknown_res


def _find_matching_quarantine(
    path: str,
    quarantined: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not isinstance(path, str) or not path.strip() or not quarantined:
        return None
    try:
        canon = db.canonicalize_cwd(path)
    except (ValueError, OSError, UnicodeError):
        return None
    for item in quarantined:
        ws = item.get("workspace_key") or item.get("cwd")
        if not isinstance(ws, str) or not ws.strip():
            continue
        try:
            canon_ws = db.canonicalize_cwd(ws)
            if env.paths_overlap(canon_ws, canon):
                return item
        except (ValueError, OSError, UnicodeError):
            continue
    return None


def _read_quarantined_workspaces(
    state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return quarantine entries and whether the current state is unknown."""
    with db.db_busy_timeout(_mcp_db_busy_timeout_ms(0.5)):
        raw = db.list_quarantined_workspaces_readonly()
    if raw == [] and not os.path.lexists(db.get_db_path()):
        cached = db.read_host_state() if state is None else state
        raw = validate_quarantined_workspaces(cached.get("quarantined_workspaces")) if cached else None
    return ([], True) if raw is None else (raw, False)


def _build_hint(task: dict[str, Any], next_read: dict[str, Any] | None) -> str | None:
    status = task["status"]
    tid = task["id"]
    default_wait = _default_wait_seconds()
    if status == "pending":
        state = db.read_host_state()
        worker_alive, _ = _compute_worker_liveness(state)
        if not worker_alive:
            return "Worker appears offline or stale. Run `gemini-subagent doctor` or `gemini-subagent restart`."
        raw_ws = task.get("workspace_key")
        ws_candidate = raw_ws.strip() if isinstance(raw_ws, str) and raw_ws.strip() else (task.get("cwd") or "")
        quarantined, _ = _read_quarantined_workspaces(state)
        q = _find_matching_quarantine(ws_candidate, quarantined)
        if q is not None:
            workspace = q.get("workspace_key") or q["cwd"]
            return (
                f"Workspace {workspace} is quarantined because interrupted task "
                f"{q.get('task_id', 'unknown')} (pgid={q.get('pgid', 'unknown')}) may still be running. Wait for it to exit, "
                f"or run `gemini-subagent unlock {workspace}` after verifying."
            )
        return f"Queued. Poll with get_task_status(task_id, wait_seconds={default_wait})."
    if status == "running":
        if task.get("cancel_requested"):
            return "Cancellation requested; Worker is terminating the process group."
        return f"Running. Call get_task_status(task_id, wait_seconds={default_wait}) or cancel_task(task_id)."
    if status == "interrupted":
        return "Outcome unknown after Worker restart; inspect logs or list_tasks before retrying."
    if status in ("failed", "timed_out", "cancelled"):
        if next_read:
            return (
                f"Call read_task_output(task_id='{tid}', "
                f"start_line={next_read['start_line']}, end_line={next_read['end_line']})."
            )
        return f"Call read_task_output(task_id='{tid}') to inspect output."
    if status == "done" and task.get("truncated"):
        if next_read:
            return (
                f"Output truncated. Call read_task_output(task_id='{tid}', "
                f"start_line={next_read['start_line']}, end_line={next_read['end_line']})."
            )
        return f"Output truncated. Call read_task_output(task_id='{tid}')."
    return None


async def _run_host_command_impl(
    command: str,
    cwd: str,
    timeout_seconds: int = 120,
    wait_seconds: int = -1,
    request_id: str = "",
) -> tuple[dict[str, Any], bool]:
    call_started = time.monotonic()
    max_wait = _max_wait_seconds()
    raw_wait = _default_wait_seconds() if wait_seconds < 0 else wait_seconds
    safe_wait = max(0, min(int(raw_wait), max_wait))
    deadline = call_started + safe_wait if safe_wait > 0 else None

    try:
        task, deduplicated = await _run_db(
            db.enqueue_command,
            command=command,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            queue_ttl_seconds=_explicit_queue_ttl(),
            request_id=request_id or None,
            busy_timeout_ms=_mcp_db_busy_timeout_ms(safe_wait if safe_wait > 0 else None),
        )
    except db.RequestIdConflictError as exc:
        return (
            {
                "error": "request_id_conflict",
                "existing_task_id": (exc.existing_task or {}).get("id"),
                "message": str(exc),
            },
            True,
        )
    except ValueError as exc:
        return (
            {
                "error": "invalid_parameters",
                "message": str(exc),
            },
            True,
        )
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            return db_busy_response("run_host_command"), True
        return _db_error_response("run_host_command", exc), True

    logger.info(
        "Command %s (cwd=%s, deduplicated=%s, wait=%ds)",
        task["task_id"],
        task["cwd"],
        deduplicated,
        safe_wait,
    )
    if deduplicated or safe_wait > 0:
        status_deadline = deadline if task["status"] in ("pending", "running") else None
        try:
            res, status_is_error = await _get_task_status_until(task["task_id"], deadline=status_deadline)
        except Exception as exc:
            logger.exception(
                "Post-enqueue status poll failed for %s (deduplicated=%s)",
                task["task_id"],
                deduplicated,
            )
            poll_error = (
                "db_busy"
                if (isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc))
                else type(exc).__name__
            )
            return _accepted_unknown_response(task["task_id"], poll_error, deduplicated=deduplicated), False
        if status_is_error and res.get("error") in ("db_busy", "db_error"):
            # Command is already committed in SQLite; keep task_id and never return
            # isError=True or top-level retryable=True that could trigger re-execution.
            poll_err = str(res["error"])
            logger.warning(
                "Post-enqueue status poll hit %s for %s (deduplicated=%s)",
                poll_err,
                task["task_id"],
                deduplicated,
            )
            return _accepted_unknown_response(task["task_id"], poll_err, deduplicated=deduplicated), False
        if deduplicated:
            res["deduplicated"] = True
        return res, status_is_error
    response: dict[str, Any] = {
        "task_id": task["task_id"],
        "status": task["status"],
        "cwd": task["cwd"],
        "log_path": task["log_path"],
    }
    if task.get("workspace_key"):
        response["workspace_key"] = task["workspace_key"]
    return response, False


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
)
async def run_host_command(
    command: Annotated[str, Field(description="Shell command run via /bin/bash -c.")],
    cwd: Annotated[str, Field(description="Absolute working directory.")],
    timeout_seconds: Annotated[int, none_to(120), Field(description="Timeout in seconds (0 inherits Worker default; 1..3600 explicit).")] = 120,
    wait_seconds: Annotated[int, none_to(-1), Field(description="Wait seconds (0..max_wait; -1 default).")] = -1,
    request_id: Annotated[str, none_to(""), Field(description="Optional idempotency key.")] = "",
) -> CallToolResult:
    """Run a shell command on the host Worker and wait briefly for its result."""
    payload, is_error = await _run_host_command_impl(
        command=command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        wait_seconds=wait_seconds,
        request_id=request_id,
    )
    return json_result(payload, is_error=is_error)


def _validate_task_id_param(task_id: Any) -> str | None:
    if not isinstance(task_id, str) or not task_id.strip():
        return "task_id must be a non-empty string"
    return validate_utf8_text(task_id, field="task_id")


async def _get_task_status_until(task_id: str, *, deadline: float | None) -> tuple[dict[str, Any], bool]:
    task_id_err = _validate_task_id_param(task_id)
    if task_id_err is not None:
        return ({"error": "invalid_parameters", "message": task_id_err}, True)

    loop_started = time.monotonic()
    try:
        remaining = max(0.5, deadline - loop_started) if deadline is not None else None
        task = await _run_db(
            db.get_task,
            task_id,
            busy_timeout_ms=_mcp_db_busy_timeout_ms(remaining),
        )
        while deadline is not None and task is not None and task["status"] in ("pending", "running"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            elapsed = time.monotonic() - loop_started
            interval = 0.05 if elapsed < 1.0 else 0.1 if elapsed < 3.0 else 0.25
            await asyncio.sleep(min(interval, remaining))
            rem_after_sleep = max(0.25, deadline - time.monotonic())
            task = await _run_db(
                db.get_task,
                task_id,
                busy_timeout_ms=_mcp_db_busy_timeout_ms(rem_after_sleep),
            )
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            return db_busy_response("get_task_status"), True
        return _db_error_response("get_task_status", exc), True

    if task is None:
        return (
            {
                "found": False,
                "task_id": task_id,
                "error": "task_not_found",
                "message": f"Task not found: {task_id}",
            },
            True,
        )

    evidence = task.get("evidence") if isinstance(task.get("evidence"), dict) else None
    next_read = evidence.get("next_read") if evidence and isinstance(evidence.get("next_read"), dict) else None
    try:
        hint = await _run_db(_build_hint, task, next_read, busy_timeout_ms=_mcp_db_busy_timeout_ms(0.5))
    except Exception as exc:
        logger.warning("Failed building hint for task %s: %s", task["id"], exc)
        hint = None

    response: dict[str, Any] = {
        "found": True,
        "task_id": task["id"],
        "status": task["status"],
        "cwd": task["cwd"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
    }
    add_optional_fields(
        response,
        {
            "workspace_key": task.get("workspace_key"),
            "exit_code": task["exit_code"],
            "elapsed_seconds": db.task_elapsed_seconds(task),
            "output_lines": task.get("output_lines"),
            "log_bytes": task.get("log_bytes"),
            "log_capped": task.get("log_capped", False),
            "readable_lines": task.get("readable_lines") if task.get("log_capped") else None,
            "truncated": task.get("truncated", False),
            "cancel_requested": task.get("cancel_requested", False),
            "summary": task.get("summary"),
            "next_read": next_read,
            "log_path": task.get("log_path"),
            "started_at": task.get("started_at"),
            "hint": hint,
        },
    )
    return response, False


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def get_task_status(
    task_id: Annotated[str, Field(description="Task ID.")],
    wait_seconds: Annotated[int, none_to(0), Field(description="Wait seconds (0..max_wait).")] = 0,
) -> CallToolResult:
    """Check task status, exit code, bounded summary, and next_read range."""
    call_started = time.monotonic()
    safe_wait = max(0, min(int(wait_seconds), _max_wait_seconds()))
    deadline = call_started + safe_wait if safe_wait > 0 else None
    payload, is_error = await _get_task_status_until(task_id, deadline=deadline)
    return json_result(payload, is_error=is_error)


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def read_task_output(
    task_id: Annotated[str, Field(description="Task ID.")],
    start_line: Annotated[int, none_to(0), Field(description="1-based start line (0 auto).")] = 0,
    end_line: Annotated[int, none_to(0), Field(description="1-based end line (0 EOF).")] = 0,
    search: Annotated[str, none_to(""), Field(description="Literal search text.")] = "",
    context_lines: Annotated[int, none_to(3), Field(description="Context lines (0..10).")] = 3,
    max_chars: Annotated[int, none_to(4000), Field(description="Max chars (256..8000).")] = 4000,
    cursor: Annotated[str, none_to(""), Field(description="Next-page cursor.")] = "",
) -> CallToolResult:
    """Read bounded slices or literal search matches from a task log."""
    for field_name, val in (("task_id", task_id), ("search", search), ("cursor", cursor)):
        error = validate_utf8_text(val, field=field_name, reject_control_chars=field_name != "search")
        if error:
            return json_result({"error": "invalid_parameters", "message": error}, is_error=True)
    try:
        result = await _run_db(
            output.read_output,
            task_id,
            start_line,
            end_line,
            search,
            context_lines,
            max_chars,
            cursor,
        )
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            return json_result(db_busy_response("read_task_output"), is_error=True)
        return json_result(_db_error_response("read_task_output", exc), is_error=True)
    return json_result(result, is_error=bool(isinstance(result, dict) and result.get("error")))


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
)
async def cancel_task(
    task_id: Annotated[str, Field(description="Task ID to cancel.")],
) -> CallToolResult:
    """Cancel a pending task or terminate a running task's process group."""
    task_id_err = _validate_task_id_param(task_id)
    if task_id_err is not None:
        return json_result({"error": "invalid_parameters", "message": task_id_err}, is_error=True)
    try:
        result = await _run_db(db.cancel_task, task_id)
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            return json_result(db_busy_response("cancel_task"), is_error=True)
        return json_result(_db_error_response("cancel_task", exc), is_error=True)
    logger.info("Cancel request for %s -> %s", task_id, result["status"])
    if result.get("status") is None:
        return json_result({**result, "error": "task_not_found"}, is_error=True)
    return json_result(result, is_error=False)


def _list_tasks_sync(limit: int, status: str, cwd: str, workspace: str = "") -> list[dict[str, Any]]:
    for field, value in (("cwd", cwd), ("workspace", workspace)):
        if error := validate_utf8_text(value, field=field):
            raise ValueError(error)
        cleaned = value.strip()
        if cleaned and not os.path.isabs(os.path.expanduser(cleaned)):
            raise ValueError(f"{field} must be an absolute path, got: {value!r}")
    tasks = db.list_tasks(
        limit=limit,
        status=status or None,
        cwd=cwd.strip() or None,
        workspace=workspace.strip() or None,
    )
    overview: list[dict[str, Any]] = []
    for t in tasks:
        raw_prompt = " ".join((t.get("prompt") or "").split())
        preview = (
            raw_prompt
            if len(raw_prompt) <= PROMPT_PREVIEW_CHARS
            else raw_prompt[: PROMPT_PREVIEW_CHARS - 1] + "…"
        )
        item: dict[str, Any] = {
            "task_id": t["id"],
            "status": t["status"],
            "cwd": t["cwd"],
            "command_preview": preview,
            "created_at": t["created_at"],
            "updated_at": t["updated_at"],
        }
        add_optional_fields(
            item,
            {
                "kind": t.get("kind") if t.get("kind") not in (None, "shell") else None,
                "exit_code": t.get("exit_code"),
                "elapsed_seconds": db.task_elapsed_seconds(t),
                "output_lines": t.get("output_lines"),
                "truncated": t.get("truncated", False),
                "workspace_key": t.get("workspace_key"),
            },
        )
        overview.append(item)
    return overview


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def list_tasks(
    limit: Annotated[int, none_to(10), Field(description="Max tasks (1..200).")] = 10,
    status: Annotated[
        Literal["", "pending", "running", "done", "failed", "cancelled", "timed_out", "interrupted"],
        none_to(""),
        Field(description="Status filter."),
    ] = "",
    cwd: Annotated[str, none_to(""), Field(description="Directory filter.")] = "",
    workspace: Annotated[str, none_to(""), Field(description="Workspace root filter.")] = "",
) -> CallToolResult:
    """List recent tasks with optional status, cwd, and workspace filters."""
    try:
        overview = await _run_db(_list_tasks_sync, limit, status, cwd, workspace)
    except ValueError as exc:
        return json_result({"error": "invalid_parameters", "message": str(exc)}, is_error=True)
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_db_busy_error(exc):
            return json_result(db_busy_response("list_tasks"), is_error=True)
        return json_result(_db_error_response("list_tasks", exc), is_error=True)
    return json_list_result(overview)


def _get_host_info_sync(cwd: str, include_path: bool) -> tuple[dict[str, Any], bool]:
    if error := validate_utf8_text(cwd, field="cwd"):
        return {"error": "invalid_parameters", "message": error}, True
    has_cwd = bool(cwd.strip())
    if has_cwd and not os.path.isabs(os.path.expanduser(cwd.strip())):
        return {"error": "invalid_parameters", "message": f"cwd must be an absolute path, got: {cwd!r}"}, True

    state = db.read_host_state()
    state_valid = isinstance(state, dict)
    worker_alive, hb_age = _compute_worker_liveness(state if state_valid else None)
    host_path = state.get("path") if state_valid and isinstance(state.get("path"), str) else None
    worker_version = state.get("worker_version") if state_valid else None
    raw_roots = state.get("allowed_roots") if state_valid else None
    allowed_roots, valid_roots = normalize_allowed_roots(raw_roots) if isinstance(raw_roots, list) else ([], False)
    allowed_roots_invalid = state_valid and "allowed_roots" in state and not valid_roots
    allowed_roots_known = worker_alive and valid_roots

    if worker_alive and host_path and host_path.strip():
        tools: dict[str, str | None] = env.resolve_tools(env_path=host_path)
        tools_unknown = False
    else:
        tools = {}
        tools_unknown = True

    quarantined, quarantine_unknown = _read_quarantined_workspaces(state)
    info: dict[str, Any] = {
        "worker_alive": worker_alive,
        "bridge_version": __version__,
        "version_compatible": is_version_compatible(__version__, worker_version),
        "bus_dir": str(db.get_bus_dir()),
        "max_wait_seconds": _max_wait_seconds(),
        "default_wait_seconds": _default_wait_seconds(),
        "tools": tools,
    }
    if tools_unknown:
        info["tools_unknown"] = True
    raw_allow = state.get("allow_host_commands") if (worker_alive and state_valid) else None
    if isinstance(raw_allow, bool):
        info["allow_host_commands"] = raw_allow

    is_degraded = bool(state.get("degraded")) if (worker_alive and state_valid) else False
    raw_pending = state.get("pending_completions") if (worker_alive and state_valid) else None
    pending_completions = (
        raw_pending
        if isinstance(raw_pending, int) and not isinstance(raw_pending, bool) and raw_pending > 0
        else None
    )
    add_optional_fields(
        info,
        {
            "worker_version": worker_version,
            "worker_pid": state.get("worker_pid") if state_valid else None,
            "heartbeat_age_seconds": hb_age,
            "shell": state.get("shell") if state_valid else None,
            "env_source": state.get("env_source") if state_valid else None,
            "env_degraded": state.get("env_degraded") if state_valid else None,
            "env_degraded_reason": state.get("env_degraded_reason") if state_valid else None,
            "env_refreshed_at": state.get("env_refreshed_at") if state_valid else None,
            "active_tasks": state.get("active_tasks") if state_valid else None,
            "default_task_timeout": state.get("default_task_timeout") if (worker_alive and state_valid) else None,
            "queue_ttl": state.get("queue_ttl") if (worker_alive and state_valid) else None,
            "degraded": is_degraded,
            "pending_completions": pending_completions,
            "last_persistence_error": state.get("last_persistence_error") if is_degraded else None,
            "quarantined_workspaces": quarantined or None,
            "quarantine_unknown": quarantine_unknown,
            "allowed_roots_invalid": allowed_roots_invalid or None,
        },
    )
    if allowed_roots_known:
        info["allowed_roots"] = allowed_roots
    if has_cwd:
        info["cwd"] = db.canonicalize_cwd(cwd)
        if allowed_roots_known:
            info["cwd_allowed"] = env.is_cwd_allowed(cwd, allowed_roots)
        else:
            info["cwd_allowed_unknown"] = True
        if _find_matching_quarantine(cwd, quarantined) is not None:
            info["cwd_quarantined"] = True
    if include_path and host_path:
        info["path"] = host_path
    return info, False


@mcp.tool(
    structured_output=False,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def get_host_info(
    cwd: Annotated[str, none_to(""), Field(description="Optional cwd to check.")] = "",
    include_path: Annotated[bool, none_to(False), Field(description="Include Worker PATH.")] = False,
) -> CallToolResult:
    """Inspect Worker health, env source, version compatibility, and tool paths."""
    info, is_error = await asyncio.to_thread(_get_host_info_sync, cwd, include_path)
    return json_result(info, is_error=is_error)


def main() -> None:
    """Entry point for stdio MCP server."""
    _configure_logging(attach_file=True)
    logger.info("Starting gemini-bus-mcp v%s (pid=%s, bus_dir=%s)", __version__, os.getpid(), db.get_bus_dir())
    try:
        # A read-only MCP session must not upgrade a live legacy worker's database.
        # The first queue write initializes or migrates it transactionally.
        mcp.run(transport="stdio")
    except Exception:
        logger.exception("Fatal error in gemini-bus-mcp")
        raise
    finally:
        logger.info("gemini-bus-mcp exiting")


if __name__ == "__main__":
    main()
