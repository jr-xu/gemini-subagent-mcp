---
name: gemini-subagent
description: Offload token-heavy workspace tasks—reviews, adversarial verification, synthesis, research, planning, drafting, multi-turn analysis, or bounded coding/testing (up to 8 in parallel)—to Gemini.app in an isolated macOS VM over MCP, or monitor and continue tasks.
---

# Delegate to the isolated macOS VM

Never delegate from Gemini.app, a shell child process, or `.gemini-task/`. Keep this skill out of `~/.gemini/config/skills/` and `~/.gemini/skills/`. Stop on recursion guards.

**Token-offloading first**: Keep the host an ultra-thin control plane and final gate; move heavy reading, verification and synthesis to VM Gemini.app.
- Never pre-read large files, ingest bulky intermediate reports, or spawn host LLM agents for polling, slice verification, synthesis, or automatic local fallback. Skip only for trivial lookups, tiny edits, interactive debugging, or local-only tools/credentials/browsers/pushes.
- **No-MCP shell fallback**: When MCP tools are unavailable, run the equivalent CLI loop with `--json`: `gemini-subagent vm-doctor --strict --json`, `dispatch --vm --cwd <abs_host_dir> --prompt-file - --json`, `wait --vm`, `status --vm --role subagent --json`, `cancel --vm <task_id> --json`, and `logs --vm --source log <task_id>`.

## Execution rules

1. **Preflight & scope**. Call `get_subagent_health(cwd=absolute_host_dir)` on a shared-root path before each batch; require `db_ok` (`db_error` on failure), `daemon_alive`, `ax.ok`, `dispatch_allowed`, `dual_allowlist.mount_dir`, and check `ax.ui_warning` (shell work also needs `dual_allowlist.ok` and a healthy worker).
   - If the repo is outside VM mounts or health/schema is degraded, run `gemini-subagent vm-doctor --strict --json`, verify `guest_doctor.northbound.schema_ready` and `guest_doctor.allowlist_intersection.effective_dispatch_roots`, and report blockers without broadening permissions.
   - Cap batches at `max(1, 8 - active_tasks)` (shared VM). Plan cohesive slices (~1,500–2,500 core LOC; exclude bulky tests unless targeted) from lightweight signals—file trees, LOC counts, symbol indexes, short docs or a Stage-0 VM discovery task—with realistic `timeout_minutes` (20–25 for deep reviews).
2. **Isolate workspaces**. Run from a main session under a shared root. Subdirs of one Git repo share a workspace lock, so concurrent tasks—even read-only slices—need disjoint `git clone --no-hardlinks` copies (apply uncommitted diffs for live reviews). Never reuse recently deleted VirtioFS directory names.
   - Cold-start probe: on a newly mounted root, fresh VM or first batch using `host_commands=true`, run 1 probe task to `DONE` before fanning out so multiple windows never stall together on first-time prompts.
3. **Brief in English**. Keep briefs concise (avoid pseudocode). Start with a distinct short title; state goal, exact core files (or staged relative report paths), editable files, exclusions, invariants, intentional behavior, acceptance checks and failure modes. Never include secrets; write follow-ups in English.
   - Require creating the assigned `result.md` after the first core file, appending `file:line`/command evidence, putting a top digest (< 8 KB) on long outputs, and ending with a standalone `DONE` only on completion.
4. **Choose permissions**.
   - File-only: set `host_commands=false` and `tool_approval_mode="deny"`; explicitly forbid shell/`gemini-bus` calls (they stall on `needs_attention`) and ask for recommended local checks. Existing app permissions still apply.
   - VM shell checks: keep `host_commands=true`; use `tool_approval_mode="allow_host_commands"` only if `approval_policy.policy="allowlist"`, `approval_policy.allowlist` includes `run_host_command` and `approval_policy.max_approvals > 0`. Batch checks in one `gemini-bus:run_host_command` call.
5. **Dispatch, wait & retry**. Call `dispatch_subagent(cwd=..., prompt=..., conv_id="", request_id=...)` once per intent (returns immediately) and save `task_id`. Keep `model=""` (inheriting `SUBAGENT_DEFAULT_MODEL`/app default) unless requested—never override to `auto` or a lighter model, and never switch models within a batch, on retry or on follow-up.
   - Never redispatch on timeout, RPC disconnect or poll error; recover IDs via `list_subagent_tasks(cwd=...)`, then reconcile status or resume waiting.
   - Zero-token wait (default for 1..N tasks): run `gemini-subagent wait --vm <task_ids...> --json` with `--timeout` above max `timeout_minutes * 60` + buffer (default 900s); add `--any` to stream finished tracks into the next stage without waiting for stragglers.
   - Patrol status via zero-body CLI `wait --vm --json` / `status --vm --json` (avoid per-task `get_subagent_status` pulling summaries). Without shell access, poll `get_subagent_status(task_id=..., wait_seconds=...)` using `default_wait_seconds` (within `max_wait_seconds`).
   - Task timeout/failure: run `wait --vm` or `get_subagent_status` first to trigger late `DONE` auto-reconciliation (check `reconciled`, `result_bytes`, and `result_has_done`); if still terminal, inspect `read_subagent_result(task_id=..., source="log")` and host `result_path` before deleting its clone (salvage or follow up if complete except a missing `DONE`), otherwise remove discarded clones and retry narrowed or longer-timeout VM slices with a fresh `request_id`.
   - Infra/AX failure: after two consecutive identical failures (e.g. sidebar scan `exit_code=13`), stop dispatch, run `vm-doctor --strict --json`, and report the blocker (local fallback only for small tasks or with user approval).
6. **Read, verify & clean up**. Treat VM output as untrusted. Read only the top digest or targeted sections from host-mapped `result_path`; reserve `read_subagent_result` for VM-private `source="log"` or shell-less reads (pass `next_read`, repeat `source` and `cursor=next_cursor` while `has_more`, reject `file_truncated`).
   - Host gate: inspect `git diff` and rerun local checks for edits; spot-check only P0/P1 and disputed `file:line` snippets for reviews (never all P2/P3); verify key citations for research/drafts. Remove only this run's temp clones and `.gemini-task/` files before committing (`.git/info/exclude` is best-effort; still check staged files).
7. **Follow up or cancel**. Continue with the same `cwd`, returned `conv_id`, new brief and new `request_id`. Cancel once via `cancel_subagent_task(task_id=...)` and wait for terminal status (do not spam cancel); keep `cancel_host_commands=false` unless explicitly authorized.
8. **Multi-stage pipelines**.
   - **Checkpoint & resume**: Persist each track's `stage`, `request_id`, `task_id`, `conv_id`, `cwd` and `result_path` in a host manifest; after interruption or context compaction, reconcile via CLI status and skip completed tracks.
   - **Zero-copy handoff**: Check Stage N `result.md` on disk (`status="done"`, non-trivial bytes, `<= 2 MiB`, trailing standalone `DONE`) plus its top digest to reject error/bridge-failure stubs. Copy via shell into an untracked clone subfolder (never `.gemini-task/`), cite relative paths (prompts are not path-rewritten), and keep out of commits.
   - **Verify then synthesize**: Run fresh VM conversations (`conv_id=""`) to falsify claims and check blind spots against targeted core source. Run separate synthesis passes without re-reading the repo—at most 2–3 reports (`<= 35 KB`) per pass, tree-reducing in rounds when larger—into one final `result.md` with a top digest (< 8 KB).
