"""Handlers for ``run_command`` and ``manage_task`` (design §5.3, §5.6).

``run_command`` is the only entrance to arbitrary shell execution, so
it funnels every call through the dangerous-command gate first: safe
commands run right away, a dangerous command in serve mode creates an
approval for the owner at the ``/web`` page (a retry of the exact same
command with ``Confirm=true`` consumes it exactly once), and in stdio
mode — where no approval page exists — dangerous commands are never
available at all.  Rejections are raised as :class:`ToolError` so the
model sees ``isError=true`` and reacts (request approval, retry, or
give up) instead of mistaking the text for a normal result.

Started tasks belong to the caller's session; ``manage_task`` follows
up on them (list, status, send_input, kill) under the same session
binding, so one session can never see or touch another's tasks.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import AsyncExitStack

from gwb.commands import runner
from gwb.commands.tasks import Task
from gwb.commands.terminate import has_console, terminate_tree
from gwb.config import save_config
from gwb.constants import TASK_FIELD_CHARS, WAIT_MS_DEFAULT, WAIT_MS_MAX, WAIT_MS_MIN
from gwb.context import AppContext
from gwb.i18n import t
from gwb.security import rules
from gwb.security.guard import ParseContext, check_command
from gwb.security.lexer_posix import LexError
from gwb.security.wrappers import TooDeep, head_name
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, req, text
from gwb.web.notify import notify_approval, notify_message

TURBO_TTL_S = 30 * 60

#: Hint attached to the JSON of a task that is still running.
_HINT = "still running; call manage_task with Action=status"
#: Bounded time (ms) the kill path gives the drain coroutine to record
#: the final ``"killed"`` status before the task JSON is built.
_KILL_DRAIN_MS = 5000
#: manage_task's accepted actions, in error-message order.
_ACTIONS = ("list", "status", "send_input", "kill")


def _is_bounded_workspace_delete(ctx: AppContext, command: str) -> bool:
    """True when *command* is a single shell delete strictly inside workspace roots."""
    shell = ctx.config.shell
    try:
        cmds = ParseContext().parse(shell, command)
    except (LexError, TooDeep):
        return False
    if len(cmds) != 1:
        return False
    cmd = cmds[0]
    if cmd.suspicious or cmd.redirects or cmd.assigns or not cmd.argv:
        return False
    if any(tok.has_var or not tok.text for tok in cmd.argv):
        return False

    name = rules.base_name(head_name(cmd.argv[0]))
    delete_names = {
        "git-bash": {"rm", "unlink"},
        "powershell": rules.PS_REMOVE,
        "cmd": rules.CMD_DELETE | rules.CMD_RMDIR,
    }.get(shell, set())
    if name not in delete_names:
        return False

    targets: list[str] = []
    after_double_dash = False
    for raw in [tok.text for tok in cmd.argv[1:]]:
        if shell == "git-bash" and not after_double_dash:
            if raw == "--":
                after_double_dash = True
                continue
            if raw.startswith("-"):
                continue
        elif shell == "powershell":
            low = raw.lower()
            if low.startswith("-path:") or low.startswith("-literalpath:"):
                val = raw.split(":", 1)[1]
                if val:
                    targets.append(val)
                continue
            if raw.startswith("-"):
                continue
        elif shell == "cmd":
            if raw.startswith("/") or raw.startswith("-"):
                continue
        targets.append(raw)

    if not targets:
        return False
    roots = {os.path.normcase(os.path.realpath(r)) for r in ctx.config.workspace}
    for target in targets:
        if any(ch in target for ch in ("*", "?", "~")):
            return False
        if not os.path.isabs(target):
            target = os.path.join(_cwd(ctx), target)
        try:
            real = ctx.guard.resolve_write(target)
        except Exception:
            return False
        if os.path.normcase(real) in roots:
            return False
    return True


def _check_turbo_expiry(ctx: AppContext, now: float | None = None) -> str:
    """Return active permission_mode; auto-revert expired ``turbo`` to ``default``."""
    mode = getattr(ctx.config, "permission_mode", "default")
    if mode != "turbo":
        return mode
    if not ctx.dangerous_ok:
        # stdio mode never honors turbo.
        return "default"
    cur = time.time() if now is None else now
    if ctx.turbo_expires_at is None:
        ctx.turbo_expires_at = cur + TURBO_TTL_S
        return "turbo"
    if cur >= ctx.turbo_expires_at:
        ctx.config.permission_mode = "default"
        ctx.turbo_expires_at = None
        ctx.turbo_expired_notice = True
        try:
            save_config(ctx.config)
        except OSError:
            pass
        ctx.audit.add(
            "system",
            "permission_mode",
            {"mode": "default"},
            True,
            "turbo-expired-fallback",
        )
        notify_message(
            "gwb: Turbo mode expired",
            "Reverted permissionMode to default after 30 minutes.",
            ctx.web_base,
            audit=ctx.audit,
        )
        return "default"
    return "turbo"


def _authorize(
    ctx: AppContext,
    command: str,
    confirm: bool,
    sid: str,
    *,
    shell: str | None = None,
) -> str | None:
    """The rejection text for *command*, or ``None`` when it may run.

    Permission modes:
    - ``turbo``: skips dangerous-command approval prompts (30-min TTL, audited, disabled in stdio).
    - ``auto``: auto-allows bounded deletes strictly inside workspace roots.
    - ``default``: safe commands pass; dangerous commands require ``/web`` approval.
    - ``review``: every command requires ``/web`` approval.
    """
    mode = _check_turbo_expiry(ctx)
    if getattr(ctx.config, "emergency_readonly", False):
        return "Emergency read-only stop is active; all command executions are disabled."
    verdict = check_command(command, shell or ctx.config.shell)
    if getattr(ctx.config, "skip_command_approval", False) and ctx.dangerous_ok:
        if not verdict.allowed:
            ctx.audit.add(
                sid,
                "run_command_permanent_bypass",
                {"command": command, "reason": verdict.reason},
                True,
                "permanent-bypass",
            )
        return None
    if mode == "turbo" and ctx.dangerous_ok:
        if not verdict.allowed:
            ctx.audit.add(
                sid,
                "run_command_turbo_bypass",
                {"command": command, "reason": verdict.reason},
                True,
                "turbo-bypass",
            )
        return None
    if verdict.allowed and mode != "review":
        return None
    if not verdict.allowed and mode == "auto" and verdict.category == "delete":
        if _is_bounded_workspace_delete(ctx, command):
            return None
    if not ctx.dangerous_ok:
        return t("tool.no_approval", ctx.lang)
    ws = ctx.guard.workspace_for(_cwd(ctx))
    logical_key = (
        ctx.sessions.logical_key_for(ws)
        if ws and getattr(ctx.config, "logical_session", True)
        else None
    )
    allow_ws = getattr(ctx.config, "session_claims", "workspace") == "workspace"
    if confirm:
        if (
            ctx.approvals.consume(
                command, sid, workspace=ws, allow_workspace_match=allow_ws
            )
            is None
        ):
            return (
                "No valid approval for this exact command. "
                "Run it again without Confirm to request a new approval."
            )
        return None
    reason = verdict.reason if not verdict.allowed else "review mode requires approval"
    category = verdict.category if not verdict.allowed else "review"
    approval = ctx.approvals.create(
        sid,
        command,
        f"{category}: {reason}",
        workspace=ws,
        logical_session=logical_key,
    )
    notify_approval(approval.id, command, ctx.web_base, audit=ctx.audit)
    return t(
        "tool.dangerous",
        ctx.lang,
        reason=reason,
        url=ctx.web_base,
        id=approval.id,
    )


def _cwd(ctx: AppContext) -> str:
    """Working directory for spawned commands.

    Under ``write_fence`` or ``full_jail``, uses the session's
    ``bound_root`` when it exists; otherwise picks the first workspace
    root that exists on this machine.
    """
    session = ctx.session()
    if (
        session.confinement in ("write_fence", "full_jail")
        and session.bound_root
        and os.path.isdir(session.bound_root)
    ):
        return session.bound_root
    last_ws = ctx.sessions.last_active_workspace
    if last_ws and os.path.isdir(last_ws):
        return last_ws
    for root in ctx.config.workspace:
        if os.path.isdir(root):
            return root
    raise ToolError("no workspace root exists")


def _task_json(task: Task) -> str:
    """One task as JSON text; a task that has not finished carries the hint."""
    data = {
        "taskId": task.id,
        "status": task.status,
        "exitCode": task.exit_code,
        "output": task.output,
        "truncated": task.truncated,
        "daemon": task.daemon,
    }
    if task.finished is None:
        data["hint"] = _HINT
    return json.dumps(data, ensure_ascii=False)


def _required(args: dict, key: str) -> str:
    """*key* as a required, non-empty string."""
    value = req(args, key)
    if not value:
        raise ToolError(f"{key} is required")
    return value


def _task_of(ctx: AppContext, sid: str, task_id: str) -> Task:
    """The task *task_id* of session *sid*, or its workspace in workspace mode."""
    task = ctx.session().tasks.get(task_id)
    if task is not None and task.session_id == sid:
        return task
    if getattr(ctx.config, "session_claims", "workspace") != "strict":
        for reg in ctx.sessions.workspace_tasks.values():
            candidate = reg.get(task_id)
            if candidate is not None:
                return candidate
    raise ToolError("unknown taskId")


def _list_json(ctx: AppContext) -> str:
    """The session's (or workspace's) whole task table: running first, newest start first."""
    seen: dict[str, tuple[Task, str | None]] = {}
    if getattr(ctx.config, "session_claims", "workspace") != "strict":
        for ws, reg in ctx.sessions.workspace_tasks.items():
            for task in reg.all():
                seen[task.id] = (task, ws)
    for task in ctx.session().tasks.all():
        if task.id not in seen:
            seen[task.id] = (task, None)
    items = list(seen.values())
    running = sorted(
        ((task, ws) for task, ws in items if task.status == "running"),
        key=lambda pair: pair[0].started,
        reverse=True,
    )
    finished = sorted(
        ((task, ws) for task, ws in items if task.status != "running"),
        key=lambda pair: pair[0].started,
        reverse=True,
    )
    return json.dumps(
        [
            {
                "taskId": task.id,
                "status": task.status,
                "daemon": task.daemon,
                "summary": task.summary,
                "command": task.command[:TASK_FIELD_CHARS],
                **({"workspace": ws} if ws else {}),
            }
            for task, ws in running + finished
        ],
        ensure_ascii=False,
    )


async def _run_command(ctx: AppContext, args: dict) -> list[dict]:
    command = _required(args, "CommandLine")
    summary = _required(args, "toolSummary")[:TASK_FIELD_CHARS]
    wait_ms = opt_int(args, "WaitMsBeforeAsync", WAIT_MS_DEFAULT)
    is_daemon = opt_bool(args, "IsDaemon", False)
    confirm = opt_bool(args, "Confirm", False)
    sid = ctx.session().id
    denied = _authorize(ctx, command, confirm, sid)
    if denied is not None:
        # An error return, not a normal result: the dispatcher turns
        # this into isError=true so the model reacts to the rejection.
        raise ToolError(denied)
    shell = ctx.config.shell
    if runner.resolve_shell(shell) is None:
        raise ToolError(f"shell {shell} is not installed")
    wait_ms = max(WAIT_MS_MIN, min(WAIT_MS_MAX, wait_ms))
    cwd = _cwd(ctx)
    ws = ctx.guard.workspace_for(cwd)
    ws_reg = ctx.sessions.tasks_for_workspace(ws) if ws is not None else None
    from gwb.tools import browser_tools

    cdp_ports = [] if is_daemon else browser_tools.cdp_ports_touched(command)

    async def _launch_and_wait() -> Task:
        started = await runner.start(
            ctx.session().tasks,
            sid,
            command,
            shell,
            is_daemon,
            cwd,
            summary,
            extra_registry=ws_reg,
        )
        if ws is not None:
            ctx.sessions.record_workspace_activity(ws)
        if not is_daemon:
            await runner.wait(started, wait_ms)
        return started

    if cdp_ports:
        async with AsyncExitStack() as stack:
            for port in cdp_ports:
                await stack.enter_async_context(
                    browser_tools.cdp_lock_for(f"http://127.0.0.1:{port}")
                )
            task = await _launch_and_wait()
    else:
        task = await _launch_and_wait()
    return [text(_task_json(task))]


async def _manage_task(ctx: AppContext, args: dict) -> list[dict]:
    action = req(args, "Action")
    if action not in _ACTIONS:
        raise ToolError(f"Action must be one of {list(_ACTIONS)}, got {action!r}")
    sid = ctx.session().id
    if action == "list":
        return [text(_list_json(ctx))]
    task = _task_of(ctx, sid, req(args, "TaskId"))
    if action == "status":
        if task.status == "running":
            await runner.wait(task, ctx.config.hold_ms)
        return [text(_task_json(task))]
    if task.status != "running":
        raise ToolError("task is not running")
    if action == "send_input":
        runner.send_input(task, req(args, "Input"))
        return [text(json.dumps({"ok": True}))]
    # kill: mark first so the drain records "killed" whatever happens,
    # then take the whole tree down (graceful event only when the task
    # shares a console with us; the job covers MSYS grandchildren that
    # taskkill cannot see).
    task.killed = True
    await terminate_tree(
        task.proc, can_signal=not task.daemon and has_console(), job=task.job
    )
    # Give the drain a last bounded moment to observe the exit, so the
    # JSON below says "killed" rather than a stale "running".
    await runner.wait(task, _KILL_DRAIN_MS)
    return [text(_task_json(task))]


def handlers() -> dict[str, Handler]:
    """The command tool handlers, keyed by tool name."""
    return {
        "run_command": _run_command,
        "manage_task": _manage_task,
    }
