"""Condition-driven goal loop with automatic Gemini Web session refresh."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools import autopilot_tools, browser_tools, gemini_web_tools
from gwb.tools._bg_state import JsonStateStore, is_transient_web_error, spawn_bg
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.web.notify import notify_message

MIN_COOLDOWN_S = 40
DEFAULT_COOLDOWN_S = 90
DEFAULT_MAX_ROUNDS = 15
MAX_ROUNDS_LIMIT = 50
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")

_MAX_CONSECUTIVE_TRANSIENT = 3
_STORE = JsonStateStore("goals", "goalId", active_statuses=("running", "paused"))
_GOALS = _STORE.cache
_STOP_EVENTS: dict[str, asyncio.Event] = {}
_PAUSE_FLAGS: dict[str, bool] = {}


def _goals_dir() -> Path:
    return _STORE.dir()


def _save_goal(state: dict[str, Any]) -> None:
    _STORE.save(state)


def _load_goal(goal_id: str) -> dict[str, Any] | None:
    return _STORE.load(goal_id)


def _list_goals(limit: int = 15) -> list[dict[str, Any]]:
    return [
        {
            "goalId": d.get("goalId"),
            "name": d.get("name"),
            "status": d.get("status"),
            "roundsRun": len(d.get("rounds") or []),
            "activeChatId": d.get("activeChatId"),
        }
        for d in _STORE.list_recent(limit)
    ]


def _progress_file(state: dict[str, Any]) -> Path:
    wd = state.get("workdir")
    if isinstance(wd, str) and wd.strip():
        p = Path(wd.strip())
        if p.is_dir():
            return p / f"goal_progress_{state['goalId']}.md"
    return _goals_dir() / f"{state['goalId']}.md"


def _write_progress_md(state: dict[str, Any]) -> None:
    lines = [
        f"# Goal Loop: {state['name']} ({state['goalId']})",
        f"- Status: {state['status']}",
        f"- Goal: {state['goal']}",
        f"- ActiveChatId: {state.get('activeChatId') or '(none)'}",
        "",
        "## Rounds",
    ]
    for r in state.get("rounds") or []:
        lines.append(
            f"- Round {r['round']}: checkOk={r.get('checkOk')} | chatId={r.get('chatId')} | summary={r.get('replyPreview', '')[:160]}"
        )
    try:
        _progress_file(state).write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


async def _run_check(ctx: AppContext, workdir: str | None, cmd: str) -> tuple[bool, int, str]:
    steps = autopilot_tools.validate_steps(
        [{"Tool": "run_command", "Args": {"CommandLine": cmd, "toolSummary": "Check goal condition"}, "Label": "check"}]
    )
    res = await autopilot_tools.execute_steps(
        ctx,
        steps,
        workdir=workdir,
        stop_on_error=False,
        notify_on_done=False,
        persist=False,
    )
    item = (res.get("results") or [{}])[-1]
    ok = bool(item.get("ok"))
    output = str(item.get("output") or "")
    code = 0 if ok else 1
    try:
        parsed = json.loads(output)
        if isinstance(parsed, dict) and isinstance(parsed.get("exitCode"), int):
            code = parsed["exitCode"]
    except (json.JSONDecodeError, TypeError):
        pass
    return ok, code, output


def _render_prompt(
    template: str | None,
    *,
    goal: str,
    rnd: int,
    check_exit: int | None,
    check_out: str,
    refreshed_note: str,
) -> str:
    if template:
        rendered = (
            template.replace("{{goal}}", goal)
            .replace("{{round}}", str(rnd))
            .replace("{{check_exit}}", str(check_exit if check_exit is not None else ""))
            .replace("{{check_output}}", check_out[:3000])
            .replace("{{refreshed_note}}", refreshed_note)
        )
        if refreshed_note and "{{refreshed_note}}" not in template:
            rendered = f"{refreshed_note}\n\n{rendered}"
        return rendered
    parts = [
        f"[Goal Loop Round {rnd}]",
        f"Goal: {goal}",
    ]
    if refreshed_note:
        parts.append(refreshed_note)
    if check_exit is not None:
        parts.append(f"Local check exitCode={check_exit}:\n```\n{check_out[:3000]}\n```")
    parts.append("Continue advancing toward the goal and report concrete next actions or completion.")
    return "\n\n".join(parts)


async def _execute_goal_loop(
    ctx: AppContext,
    state: dict[str, Any],
    stop_ev: asyncio.Event,
) -> dict[str, Any]:
    gid = state["goalId"]
    name = state["name"]
    workdir = state.get("workdir")
    check_cmd = state.get("checkCommand")
    success_pat = state.get("successPattern")
    cooldown_s = int(state["cooldownSec"])
    max_rounds = int(state["maxRounds"])
    refresh_every = int(state["refreshEveryRounds"])
    stagnation_limit = int(state["stagnationLimit"])
    delete_old = bool(state["deleteOldOnRefresh"])
    cdp_url = str(state.get("cdpUrl") or "").strip()
    launch_edge = bool(state.get("launchEdge", False))
    space_name = str(state.get("spaceName") or browser_tools.EGO_DEFAULT_SPACE).strip() or browser_tools.EGO_DEFAULT_SPACE

    last_fp = ""
    stagnant = 0
    consecutive_transient = 0
    pending_check: tuple[bool, int, str] | None = None

    try:
        start_round = len(state.get("rounds") or []) + 1
        for rnd in range(start_round, max_rounds + 1):
            while _PAUSE_FLAGS.get(gid) and not stop_ev.is_set():
                if state["status"] != "paused":
                    state["status"] = "paused"
                    _save_goal(state)
                await asyncio.sleep(1.0)
            if stop_ev.is_set():
                state["status"] = "stopped"
                break
            if ctx.config.emergency_readonly:
                state["status"] = "stopped"
                state["error"] = "emergency read-only mode is active"
                break
            state["status"] = "running"

            check_ok = False
            check_exit: int | None = None
            check_out = ""
            if check_cmd:
                if pending_check is not None:
                    check_ok, check_exit, check_out = pending_check
                    pending_check = None
                else:
                    check_ok, check_exit, check_out = await _run_check(ctx, workdir, check_cmd)
                pat_ok = (not success_pat) or (success_pat in check_out)
                if check_ok and pat_ok:
                    state["rounds"].append(
                        {
                            "round": rnd,
                            "checkOk": True,
                            "checkExit": check_exit,
                            "chatId": state.get("activeChatId"),
                            "replyPreview": "(local check satisfied before web prompt)",
                        }
                    )
                    state["status"] = "completed"
                    break

            refreshed_note = ""
            if refresh_every > 0 and rnd > 1 and (rnd - 1) % refresh_every == 0:
                old_cid = state.get("activeChatId")
                _write_progress_md(state)
                if delete_old and old_cid:
                    try:
                        await gemini_web_tools._handle_cleanup(
                            {
                                "SpaceName": space_name,
                                "CloseExtraTabs": True,
                                "DeleteChats": True,
                                "ChatIds": [old_cid],
                            },
                            cdp_url,
                            launch_edge,
                        )
                    except Exception:
                        pass
                state["activeChatId"] = None
                refreshed_note = (
                    f"[Session Refreshed at Round {rnd}] Previous progress saved to {_progress_file(state)}."
                )

            prompt = _render_prompt(
                state.get("continuePrompt"),
                goal=state["goal"],
                rnd=rnd,
                check_exit=check_exit,
                check_out=check_out,
                refreshed_note=refreshed_note,
            )
            try:
                res = await gemini_web_tools.send_and_collect_on_chat(
                    prompt,
                    chat_id=state.get("activeChatId") or None,
                    parent_session=f"Goal/{name}",
                    role=f"R{rnd}",
                    timeout_s=180,
                    auto_rename=True,
                    delete_after=False,
                    enable_mcp=bool(state.get("enableMcp", True)),
                    mark_as_main=bool(state.get("isMainChat") and state.get("activeChatId") == state.get("targetChatId")),
                    cdp_url=cdp_url,
                    launch_edge=launch_edge,
                    space_name=space_name,
                )
            except Exception as exc:
                if is_transient_web_error(exc):
                    consecutive_transient += 1
                    if consecutive_transient >= _MAX_CONSECUTIVE_TRANSIENT:
                        raise
                    state["rounds"].append(
                        {
                            "round": rnd,
                            "checkOk": False,
                            "checkExit": check_exit,
                            "chatId": state.get("activeChatId"),
                            "transientError": f"{type(exc).__name__}: {str(exc)[:220]}",
                            "replyPreview": "",
                        }
                    )
                    _write_progress_md(state)
                    _save_goal(state)
                    if rnd < max_rounds and not stop_ev.is_set():
                        for _ in range(cooldown_s):
                            if stop_ev.is_set():
                                break
                            await asyncio.sleep(1.0)
                    continue
                raise
            consecutive_transient = 0
            state["activeChatId"] = res.get("chatId") or state.get("activeChatId")
            reply = str(res.get("reply") or "")

            post_ok = False
            if check_cmd:
                c_ok2, c_exit2, c_out2 = await _run_check(ctx, workdir, check_cmd)
                pat_ok2 = (not success_pat) or (success_pat in c_out2)
                if c_ok2 and pat_ok2:
                    post_ok = True
                    check_ok, check_exit, check_out = c_ok2, c_exit2, c_out2
                else:
                    pending_check = (c_ok2, c_exit2, c_out2)
                    check_ok, check_exit, check_out = False, c_exit2, c_out2

            pat_in_reply = bool(success_pat and not check_cmd and success_pat in reply)
            fp = hashlib.sha256(f"{check_exit}|{check_out[:500]}|{reply[:500]}".encode("utf-8", "ignore")).hexdigest()
            if fp == last_fp:
                stagnant += 1
            else:
                stagnant = 0
                last_fp = fp

            state["rounds"].append(
                {
                    "round": rnd,
                    "checkOk": post_ok or pat_in_reply,
                    "checkExit": check_exit,
                    "chatId": state.get("activeChatId"),
                    "replyPreview": reply[:300],
                }
            )
            _write_progress_md(state)
            _save_goal(state)

            if post_ok or pat_in_reply:
                state["status"] = "completed"
                break
            if stagnant >= stagnation_limit:
                state["status"] = "stagnated"
                break
            if rnd < max_rounds and not stop_ev.is_set():
                for _ in range(cooldown_s):
                    if stop_ev.is_set():
                        break
                    await asyncio.sleep(1.0)
        else:
            if state["status"] == "running":
                state["status"] = "max_rounds_reached"
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        state["finishedAt"] = time.time()
        _write_progress_md(state)
        _save_goal(state)
        if state.get("notifyOnDone", True):
            notify_message(
                f"goal_loop {name}: {state['status']}",
                f"Goal {gid} finished after {len(state.get('rounds') or [])} rounds (status={state['status']}).",
                None,
                audit=ctx.audit,
            )
    return state


async def _handle_goal_loop(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "status").strip().lower()

    if action == "status":
        gid = args.get("GoalId")
        if isinstance(gid, str) and gid.strip():
            data = _load_goal(gid.strip())
            if data is None:
                raise ToolError(f"Unknown GoalId: {gid!r}")
            return [text(json.dumps(data, ensure_ascii=False, indent=2))]
        return [text(json.dumps(_list_goals(), ensure_ascii=False, indent=2))]

    if action in ("pause", "resume", "stop"):
        gid = str(args.get("GoalId") or "").strip()
        if not gid:
            raise ToolError(f"GoalId is required for Action={action}")
        data = _load_goal(gid)
        if data is None:
            raise ToolError(f"Unknown GoalId: {gid!r}")
        if action == "pause":
            _PAUSE_FLAGS[gid] = True
            data["status"] = "paused"
            _save_goal(data)
            return [text(f"Paused goal_loop {gid}.")]
        if action == "resume":
            _PAUSE_FLAGS[gid] = False
            data["status"] = "running"
            _save_goal(data)
            return [text(f"Resumed goal_loop {gid}.")]
        ev = _STOP_EVENTS.get(gid)
        if ev is not None:
            ev.set()
        data["status"] = "stopped"
        _save_goal(data)
        return [text(f"Stopped goal_loop {gid}.")]

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    if action != "start":
        raise ToolError("Action must be one of: start, status, pause, resume, stop")

    name = str(args.get("Name") or "").strip()
    if not _NAME_RE.match(name):
        raise ToolError("Name must match ^[A-Za-z0-9._-]{1,40}$")
    goal = str(args.get("Goal") or "").strip()
    if not goal:
        raise ToolError("Goal is required for Action=start")

    cooldown_s = opt_int(args, "CooldownSec", DEFAULT_COOLDOWN_S) or DEFAULT_COOLDOWN_S
    if cooldown_s < MIN_COOLDOWN_S:
        raise ToolError(f"CooldownSec must be >= {MIN_COOLDOWN_S} to protect account rate limits")
    max_rounds = opt_int(args, "MaxRounds", DEFAULT_MAX_ROUNDS) or DEFAULT_MAX_ROUNDS
    if not 1 <= max_rounds <= MAX_ROUNDS_LIMIT:
        raise ToolError(f"MaxRounds must be between 1 and {MAX_ROUNDS_LIMIT}")
    refresh_every = opt_int(args, "RefreshEveryRounds", 6)
    if refresh_every is None or refresh_every < 0:
        raise ToolError("RefreshEveryRounds must be >= 0")
    stagnation_limit = opt_int(args, "StagnationLimit", 3) or 3
    if stagnation_limit < 1:
        raise ToolError("StagnationLimit must be >= 1")

    workdir = args.get("Workdir")
    if isinstance(workdir, str) and workdir.strip():
        workdir = ctx.guard.resolve_write(workdir.strip())
    else:
        workdir = None

    gid = f"gl_{uuid.uuid4().hex[:10]}"
    state: dict[str, Any] = {
        "goalId": gid,
        "name": name,
        "goal": goal,
        "workdir": workdir,
        "checkCommand": str(args.get("CheckCommand") or "").strip() or None,
        "successPattern": str(args.get("SuccessPattern") or "").strip() or None,
        "activeChatId": str(args.get("TargetChatId") or "").strip() or None,
        "targetChatId": str(args.get("TargetChatId") or "").strip() or None,
        "isMainChat": bool(str(args.get("TargetChatId") or "").strip()),
        "enableMcp": opt_bool(args, "EnableMcp", True),
        "continuePrompt": str(args.get("ContinuePrompt") or "").strip() or None,
        "cooldownSec": cooldown_s,
        "maxRounds": max_rounds,
        "refreshEveryRounds": refresh_every,
        "stagnationLimit": stagnation_limit,
        "deleteOldOnRefresh": opt_bool(args, "DeleteOldOnRefresh", False),
        "notifyOnDone": opt_bool(args, "NotifyOnDone", True),
        "spaceName": str(args.get("SpaceName") or browser_tools.EGO_DEFAULT_SPACE).strip() or browser_tools.EGO_DEFAULT_SPACE,
        "cdpUrl": str(args.get("CdpUrl") or "").strip(),
        "launchEdge": opt_bool(args, "LaunchEdge", False),
        "status": "running",
        "startedAt": time.time(),
        "rounds": [],
    }
    _save_goal(state)
    stop_ev = asyncio.Event()
    _STOP_EVENTS[gid] = stop_ev
    _PAUSE_FLAGS[gid] = False

    if opt_bool(args, "Background", True):
        async def _bg() -> None:
            try:
                await _execute_goal_loop(ctx, state, stop_ev)
            finally:
                _STOP_EVENTS.pop(gid, None)
                _PAUSE_FLAGS.pop(gid, None)

        spawn_bg(_bg())
        return [
            text(
                json.dumps(
                    {
                        "goalId": gid,
                        "name": name,
                        "status": "running",
                        "cooldownSec": cooldown_s,
                        "maxRounds": max_rounds,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    try:
        res = await _execute_goal_loop(ctx, state, stop_ev)
    finally:
        _STOP_EVENTS.pop(gid, None)
        _PAUSE_FLAGS.pop(gid, None)
    return [text(json.dumps(res, ensure_ascii=False, indent=2))]


def handlers() -> dict[str, Handler]:
    return {"goal_loop": _handle_goal_loop}
