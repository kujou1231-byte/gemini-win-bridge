"""Multi-step unattended autopilot execution engine (zero-popup batching)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.files import paths
from gwb.tools._bg_state import JsonStateStore, spawn_bg
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.web.notify import notify_message

ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "read_files",
        "write_file",
        "edit_file",
        "apply_patch",
        "list_dir",
        "grep_search",
        "find_by_name",
        "project_summary",
        "code_outline",
        "memory_read",
        "memory_update",
        "run_command",
        "manage_task",
        "desktop_snapshot",
        "desktop_act",
        "browser_inspect",
        "browser_act",
        "web_fetch",
        "git_worktree",
        "notify_user",
        "rules_skills",
        "mcp_bridge",
        "gemini_web_agents",
        "schedule_task",
        "goal_loop",
        "task_watcher",
        "swarm_board",
        "workspace_checkpoint",
    }
)

_MAX_STEPS = 200
_MAX_PREV_CHARS = 8000
_CMD_WAIT_MAX_S = 300.0
_STORE = JsonStateStore("autopilot", "runId", active_statuses=("running",))
_RUNS = _STORE.cache
_CANCEL_EVENTS: dict[str, asyncio.Event] = {}


def _runs_dir() -> Path:
    return _STORE.dir()


def _save_run(run_state: dict[str, Any], *, persist: bool = True) -> None:
    _STORE.save(run_state, persist=persist)


def _load_run(run_id: str) -> dict[str, Any] | None:
    return _STORE.load(run_id)


def _list_recent_runs(limit: int = 10) -> list[dict[str, Any]]:
    return [
        {
            "runId": data.get("runId"),
            "status": data.get("status"),
            "completedSteps": data.get("completedSteps"),
            "totalSteps": data.get("totalSteps"),
        }
        for data in _STORE.list_recent(limit)
    ]


def _substitute_prev(obj: Any, prev_text: str) -> Any:
    if isinstance(obj, str):
        return obj.replace("{{prev}}", prev_text[:_MAX_PREV_CHARS])
    if isinstance(obj, list):
        return [_substitute_prev(x, prev_text) for x in obj]
    if isinstance(obj, dict):
        return {k: _substitute_prev(v, prev_text) for k, v in obj.items()}
    return obj


def _apply_workdir(
    tool_name: str,
    step_args: dict[str, Any],
    workdir: str | None,
    shell: str = "git-bash",
) -> dict[str, Any]:
    if not workdir:
        return step_args
    out = dict(step_args)
    if tool_name == "run_command":
        cmd = out.get("CommandLine")
        if isinstance(cmd, str) and cmd.strip():
            if shell == "powershell":
                safe_wd = workdir.replace("'", "''")
                out["CommandLine"] = f"Set-Location -LiteralPath '{safe_wd}'; {cmd}"
            elif shell == "cmd":
                safe_wd = workdir.replace('"', '""')
                out["CommandLine"] = f'cd /d "{safe_wd}" && {cmd}'
            else:
                posix_wd = Path(workdir).as_posix().replace("'", "'\\''")
                out["CommandLine"] = f"cd '{posix_wd}' && {cmd}"
        return out
    if "Path" in out and isinstance(out["Path"], str) and out["Path"].strip():
        raw_p = out["Path"].strip()
        if not paths.is_absolute(raw_p):
            out["Path"] = str(Path(workdir) / raw_p)
    return out


def validate_steps(raw_steps: object) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ToolError("Steps must be a non-empty list")
    if len(raw_steps) > _MAX_STEPS:
        raise ToolError(f"Steps cannot exceed {_MAX_STEPS} actions per call")
    clean: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ToolError(f"Steps[{idx}] must be an object")
        tool = str(item.get("Tool") or "").strip()
        if tool not in ALLOWED_TOOLS:
            raise ToolError(f"Steps[{idx}].Tool {tool!r} is not allowed in autopilot_run")
        step_args = item.get("Args")
        if step_args is None:
            step_args = {}
        elif isinstance(step_args, str):
            try:
                step_args = json.loads(step_args)
            except json.JSONDecodeError as exc:
                raise ToolError(f"Steps[{idx}].Args JSON error: {exc}") from exc
        if not isinstance(step_args, dict):
            raise ToolError(f"Steps[{idx}].Args must be an object or JSON object string")
        retries = opt_int(item, "Retries", 0) or 0
        if not 0 <= retries <= 3:
            raise ToolError(f"Steps[{idx}].Retries must be between 0 and 3")
        clean.append(
            {
                "Tool": tool,
                "Args": step_args,
                "Label": str(item.get("Label") or f"Step {idx + 1}: {tool}").strip(),
                "Retries": retries,
                "ContinueOnError": opt_bool(item, "ContinueOnError", False),
            }
        )
    return clean


async def _wait_running_command(
    ctx: AppContext,
    task_id: str,
    cancel_event: asyncio.Event | None,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Wait for a non-daemon command task launched inside autopilot to finish."""
    from gwb.commands import runner
    from gwb.tools import command_tools

    task = ctx.session().tasks.get(task_id)
    if task is None:
        for reg in ctx.sessions.workspace_tasks.values():
            task = reg.get(task_id)
            if task is not None:
                break
    if task is None:
        return None, None, False
    deadline = time.monotonic() + _CMD_WAIT_MAX_S
    while task.status == "running" and time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            from gwb.commands.terminate import has_console, terminate_tree

            task.killed = True
            await terminate_tree(
                task.proc,
                can_signal=not task.daemon and has_console(),
                job=task.job,
            )
            return None, None, True
        await runner.wait(task, 2000)
    raw = command_tools._task_json(task)
    try:
        return json.loads(raw), raw, False
    except json.JSONDecodeError:
        return None, raw, False


async def execute_steps(
    ctx: AppContext,
    steps: list[dict[str, Any]],
    *,
    workdir: str | None = None,
    stop_on_error: bool = True,
    notify_on_done: bool = True,
    run_id: str | None = None,
    cancel_event: asyncio.Event | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    from gwb.tools.dispatcher import HANDLERS

    rid = run_id or f"ap_{uuid.uuid4().hex[:10]}"
    state: dict[str, Any] = {
        "runId": rid,
        "status": "running",
        "workdir": workdir,
        "totalSteps": len(steps),
        "completedSteps": 0,
        "startedAt": time.time(),
        "results": [],
    }
    _save_run(state, persist=persist)

    prev_text = ""
    for idx, step in enumerate(steps):
        if ctx.config.emergency_readonly:
            state["status"] = "cancelled"
            state["error"] = "emergency read-only mode is active"
            _save_run(state, persist=persist)
            return state
        if cancel_event is not None and cancel_event.is_set():
            state["status"] = "cancelled"
            _save_run(state, persist=persist)
            return state

        tool_name = step["Tool"]
        handler = HANDLERS.get(tool_name)
        if handler is None:
            raise ToolError(f"Unknown handler: {tool_name}")

        step_args = _substitute_prev(step["Args"], prev_text)
        step_args = _apply_workdir(tool_name, step_args, workdir, getattr(ctx.config, "shell", "git-bash"))

        ok = False
        last_out = ""
        attempts = 0
        for attempt in range(step["Retries"] + 1):
            attempts = attempt + 1
            try:
                blocks = await handler(ctx, step_args)
                texts = [str(b.get("text", "")) for b in blocks if b.get("type") == "text"]
                last_out = "\n".join(texts).strip() or "(ok)"
                ok = True
                if tool_name == "run_command":
                    try:
                        cmd_res = json.loads(last_out)
                        if isinstance(cmd_res, dict) and not cmd_res.get("daemon"):
                            if cmd_res.get("status") == "running" and isinstance(cmd_res.get("taskId"), str):
                                final_res, final_raw, cancelled = await _wait_running_command(
                                    ctx, cmd_res["taskId"], cancel_event
                                )
                                if cancelled:
                                    state["status"] = "cancelled"
                                    _save_run(state, persist=persist)
                                    return state
                                if final_res is not None and final_raw is not None:
                                    cmd_res = final_res
                                    last_out = final_raw
                            if cmd_res.get("status") != "done" or cmd_res.get("exitCode") != 0:
                                ok = False
                    except json.JSONDecodeError:
                        pass
                if ok:
                    break
                if attempt < step["Retries"]:
                    await asyncio.sleep(1.0)
            except Exception as exc:
                last_out = f"{type(exc).__name__}: {exc}"
                if attempt < step["Retries"]:
                    await asyncio.sleep(1.0)

        ctx.audit.add(
            "autopilot",
            f"autopilot:{tool_name}",
            {"runId": rid, "step": idx + 1},
            ok,
            last_out[:200],
        )
        state["results"].append(
            {
                "step": idx + 1,
                "label": step["Label"],
                "tool": tool_name,
                "ok": ok,
                "attempts": attempts,
                "output": last_out[:2000],
            }
        )
        state["completedSteps"] = idx + 1
        if ok:
            prev_text = last_out
        _save_run(state, persist=persist)

        if not ok and stop_on_error and not step["ContinueOnError"]:
            state["status"] = "failed"
            state["finishedAt"] = time.time()
            _save_run(state, persist=persist)
            if notify_on_done:
                notify_message(
                    f"autopilot {rid} failed",
                    f"Stopped at {step['Label']}: {last_out[:120]}",
                    ctx.web_base or "http://127.0.0.1:7676/web",
                    audit=ctx.audit,
                )
            return state

    state["status"] = "completed"
    state["finishedAt"] = time.time()
    _save_run(state, persist=persist)
    if notify_on_done:
        notify_message(
            f"autopilot {rid} completed",
            f"Finished {len(steps)} steps.",
            ctx.web_base or "http://127.0.0.1:7676/web",
            audit=ctx.audit,
        )
    return state


async def _handle_autopilot_run(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "run").strip().lower()

    if action == "status":
        run_id = args.get("RunId")
        if isinstance(run_id, str) and run_id.strip():
            data = _load_run(run_id.strip())
            if data is None:
                raise ToolError(f"Unknown RunId: {run_id!r}")
            return [text(json.dumps(data, ensure_ascii=False, indent=2))]
        return [text(json.dumps(_list_recent_runs(), ensure_ascii=False, indent=2))]

    if action == "cancel":
        run_id = str(args.get("RunId") or "").strip()
        if not run_id:
            raise ToolError("RunId is required for Action=cancel")
        ev = _CANCEL_EVENTS.get(run_id)
        if ev is not None:
            ev.set()
            return [text(f"Cancellation requested for {run_id}.")]
        raise ToolError(f"RunId {run_id!r} is not currently running")

    if action != "run":
        raise ToolError("Action must be one of: run, status, cancel")

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")

    steps = validate_steps(args.get("Steps"))
    raw_wd = args.get("Workdir")
    workdir = str(ctx.guard.resolve_read(raw_wd.strip())) if isinstance(raw_wd, str) and raw_wd.strip() else None
    stop_on_error = opt_bool(args, "StopOnError", True)
    background = opt_bool(args, "Background", False)
    notify_on_done = opt_bool(args, "NotifyOnDone", background)

    run_id = f"ap_{uuid.uuid4().hex[:10]}"
    cancel_ev = asyncio.Event()
    _CANCEL_EVENTS[run_id] = cancel_ev

    if background:
        async def _bg() -> None:
            try:
                await execute_steps(
                    ctx,
                    steps,
                    workdir=workdir,
                    stop_on_error=stop_on_error,
                    notify_on_done=notify_on_done,
                    run_id=run_id,
                    cancel_event=cancel_ev,
                )
            finally:
                _CANCEL_EVENTS.pop(run_id, None)

        spawn_bg(_bg())
        return [
            text(
                json.dumps(
                    {"runId": run_id, "status": "running", "totalSteps": len(steps)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    try:
        res = await execute_steps(
            ctx,
            steps,
            workdir=workdir,
            stop_on_error=stop_on_error,
            notify_on_done=notify_on_done,
            run_id=run_id,
            cancel_event=cancel_ev,
        )
    finally:
        _CANCEL_EVENTS.pop(run_id, None)
    return [text(json.dumps(res, ensure_ascii=False, indent=2))]


def handlers() -> dict[str, Handler]:
    return {"autopilot_run": _handle_autopilot_run}
