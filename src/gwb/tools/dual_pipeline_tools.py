"""Dual-model web-only plan/execute/review orchestration (zero external API keys)."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools import autopilot_tools, browser_tools, gemini_web_tools, worktree_tools
from gwb.tools._bg_state import JsonStateStore, spawn_bg
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.web.notify import notify_message

MAX_ROUNDS_LIMIT = 5
MIN_INTERVAL_FLOOR_S = 10

_STORE = JsonStateStore("pipelines", "pipelineId", active_statuses=("running",))
_PIPELINES = _STORE.cache
_CANCEL_EVENTS: dict[str, asyncio.Event] = {}
_CODE_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S | re.I)


def _pipelines_dir() -> Path:
    return _STORE.dir()


def _save_pipeline(state: dict[str, Any]) -> None:
    _STORE.save(state)


def _load_pipeline(pid: str) -> dict[str, Any] | None:
    return _STORE.load(pid)


def _list_recent_pipelines(limit: int = 10) -> list[dict[str, Any]]:
    return [
        {
            "pipelineId": d.get("pipelineId"),
            "taskName": d.get("taskName"),
            "status": d.get("status"),
            "executorMode": d.get("executorMode"),
            "roundsRun": len(d.get("rounds") or []),
        }
        for d in _STORE.list_recent(limit)
    ]


def _extract_steps_json(reply_text: str) -> dict[str, Any]:
    txt = reply_text or ""
    candidates: list[str] = _CODE_BLOCK_RE.findall(txt)
    for raw in reversed(candidates):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            return {
                "steps": data["steps"],
                "done": bool(data.get("done", False)),
                "summary": str(data.get("summary") or "").strip(),
            }

    # Fallback: scan balanced JSON objects (handles nested markdown fences inside file Content).
    decoder = json.JSONDecoder()
    idx = 0
    found: dict[str, Any] | None = None
    while idx < len(txt):
        pos = txt.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = decoder.raw_decode(txt, pos)
            if isinstance(obj, dict) and isinstance(obj.get("steps"), list):
                found = {
                    "steps": obj["steps"],
                    "done": bool(obj.get("done", False)),
                    "summary": str(obj.get("summary") or "").strip(),
                }
            idx = max(pos + 1, end)
        except json.JSONDecodeError:
            idx = pos + 1
    if found is not None:
        return found
    raise ToolError("Executor reply did not contain valid JSON with a 'steps' list")


def _extract_tab_index(section_text: str) -> int | None:
    m = re.search(r"\bTab #(\d+)\b", section_text)
    return int(m.group(1)) if m else None


def _extract_chat_id(section_text: str) -> str | None:
    m = re.search(r"\bChatId:\s*([A-Za-z0-9_-]{6,})\b", section_text)
    if m and m.group(1).lower() != "unknown":
        return m.group(1)
    m2 = re.search(r"/app/([A-Za-z0-9_-]{6,})", section_text)
    if m2 and m2.group(1).lower() != "unknown":
        return m2.group(1)
    return None


def _build_executor_prompt(goal: str, wt_dir: Path, verify_cmd: str | None) -> str:
    verify_note = f"\nVerification command that will run after your steps: `{verify_cmd}`" if verify_cmd else ""
    return (
        "You are the Executor Agent working inside an isolated Git worktree.\n"
        f"Worktree directory: `{wt_dir}`\n"
        f"Goal: {goal}{verify_note}\n\n"
        "Respond with ONLY one ```json``` block containing:\n"
        '{"summary": "brief note", "done": true, "steps": [\n'
        '  {"Tool": "write_file|edit_file|read_file|list_dir|run_command", "Args": {...}, "Label": "..."}\n'
        "]}\n"
        "Use relative paths inside Args.Path or commands inside the worktree."
    )


async def _run_verify(ctx: AppContext, wt_dir: Path, verify_cmd: str) -> tuple[bool, str]:
    res = await autopilot_tools.execute_steps(
        ctx,
        autopilot_tools.validate_steps(
            [{"Tool": "run_command", "Args": {"CommandLine": verify_cmd, "toolSummary": "Verify worktree changes"}, "Label": "verify"}]
        ),
        workdir=str(wt_dir),
        stop_on_error=True,
        notify_on_done=False,
    )
    ok = res.get("status") == "completed"
    out = ""
    if res.get("results"):
        out = str(res["results"][-1].get("output") or "")
    return ok, out


async def _review_diff_with_web(
    ctx: AppContext,
    repo_path: str,
    task_name: str,
    goal: str,
    verify_summary: str,
    cdp_url: str,
    launch_edge: bool,
    space_name: str = browser_tools.EGO_DEFAULT_SPACE,
) -> str:
    diff_text = await asyncio.to_thread(
        worktree_tools._diff_worktree,
        ctx,
        {"RepoPath": repo_path, "Name": task_name},
    )
    prompt = (
        "You are an independent Code Reviewer. Review the isolated worktree diff and verification result.\n"
        f"Goal: {goal}\n"
        f"Verification: {verify_summary}\n\n"
        f"Diff:\n```\n{diff_text[:12000]}\n```\n\n"
        "Give a concise verdict (PASS or NEEDS_FIX) and list any concrete bugs or risks."
    )
    blocks = await gemini_web_tools._handle_run_parallel(
        {
            "SpaceName": space_name,
            "Tasks": [{"Role": "Reviewer", "Prompt": prompt}],
            "ParentSession": task_name,
            "TimeoutSec": 180,
            "CloseAfter": True,
            "CleanupExtraTabs": False,
            "EnableMcp": False,
        },
        cdp_url,
        launch_edge,
    )
    return "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")


async def _run_pipeline(
    ctx: AppContext,
    state: dict[str, Any],
    *,
    initial_steps: list[dict[str, Any]] | None,
    verify_cmd: str | None,
    max_rounds: int,
    min_interval_s: int,
    review_with_new_tab: bool,
    cdp_url: str,
    launch_edge: bool,
    cancel_ev: asyncio.Event,
    space_name: str = browser_tools.EGO_DEFAULT_SPACE,
) -> dict[str, Any]:
    repo_path = state["repoPath"]
    task_name = state["taskName"]
    goal = state["goal"]
    pid = state["pipelineId"]

    try:
        wt_info = await asyncio.to_thread(
            worktree_tools._create_worktree,
            ctx,
            {"RepoPath": repo_path, "Name": task_name},
        )
        m = re.search(r"WorktreePath:\s*(.+)", wt_info)
        wt_dir = Path(m.group(1).strip()) if m else worktree_tools._wt_path(Path(repo_path), task_name)
        state["worktreePath"] = str(wt_dir)
        state["branch"] = worktree_tools._branch_name(task_name)
        _save_pipeline(state)

        if state["executorMode"] == "current_plan":
            ap_res = await autopilot_tools.execute_steps(
                ctx,
                initial_steps or [],
                workdir=str(wt_dir),
                stop_on_error=True,
                notify_on_done=False,
                cancel_event=cancel_ev,
            )
            verify_ok = True
            verify_out = "(no VerifyCommand)"
            if ap_res.get("status") == "completed" and verify_cmd:
                verify_ok, verify_out = await _run_verify(ctx, wt_dir, verify_cmd)
            state["rounds"].append(
                {
                    "round": 1,
                    "autopilotStatus": ap_res.get("status"),
                    "verifyOk": verify_ok,
                    "verifyOutput": verify_out[:2000],
                }
            )
            state["status"] = "completed" if (ap_res.get("status") == "completed" and verify_ok) else "failed"
        else:
            exec_tab: int | None = None
            exec_chat_id: str | None = None
            for rnd in range(1, max_rounds + 1):
                if cancel_ev.is_set():
                    state["status"] = "cancelled"
                    break
                if rnd == 1:
                    prompt = _build_executor_prompt(goal, wt_dir, verify_cmd)
                    blocks = await gemini_web_tools._handle_run_parallel(
                        {
                            "SpaceName": space_name,
                            "Tasks": [{"Role": f"Executor-{task_name}", "Prompt": prompt}],
                            "ParentSession": task_name,
                            "TimeoutSec": 180,
                            "CloseAfter": True,
                            "CleanupExtraTabs": False,
                            "EnableMcp": False,
                        },
                        cdp_url,
                        launch_edge,
                    )
                    reply = "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
                    exec_chat_id = _extract_chat_id(reply)
                    exec_tab = _extract_tab_index(reply)
                    state["executorChatId"] = exec_chat_id
                    state["executorTabIndex"] = exec_tab
                else:
                    await asyncio.sleep(min_interval_s)
                    last_round = state["rounds"][-1]
                    followup_prompt = (
                        f"Round {rnd - 1} result:\n"
                        f"- Autopilot: {last_round['autopilotStatus']}\n"
                        f"- Verify OK: {last_round['verifyOk']}\n"
                        f"- Output/Error:\n```\n{last_round['verifyOutput'][:3000]}\n```\n"
                        "Please return a corrected ```json``` block with the next {\"summary\", \"done\", \"steps\"}."
                    )
                    if exec_chat_id:
                        followup_args: dict[str, Any] = {
                            "SpaceName": space_name,
                            "ChatId": exec_chat_id,
                            "Prompt": followup_prompt,
                            "TimeoutSec": 180,
                            "EnableMcp": False,
                        }
                    elif exec_tab is not None:
                        followup_args = {
                            "SpaceName": space_name,
                            "TabIndex": exec_tab,
                            "Prompt": followup_prompt,
                            "TimeoutSec": 180,
                            "EnableMcp": False,
                        }
                    else:
                        raise ToolError("Lost executor ChatId/TabIndex for followup")
                    blocks = await gemini_web_tools._handle_followup(
                        followup_args,
                        cdp_url,
                        launch_edge,
                    )
                    reply = "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")

                parsed = _extract_steps_json(reply)
                validated = autopilot_tools.validate_steps(parsed["steps"])
                ap_res = await autopilot_tools.execute_steps(
                    ctx,
                    validated,
                    workdir=str(wt_dir),
                    stop_on_error=True,
                    notify_on_done=False,
                    cancel_event=cancel_ev,
                )
                verify_ok = ap_res.get("status") == "completed"
                verify_out = ""
                if not verify_ok and ap_res.get("results"):
                    verify_out = str(ap_res["results"][-1].get("output") or "")
                elif verify_ok and verify_cmd:
                    verify_ok, verify_out = await _run_verify(ctx, wt_dir, verify_cmd)

                state["rounds"].append(
                    {
                        "round": rnd,
                        "summary": parsed["summary"],
                        "doneFlag": parsed["done"],
                        "autopilotStatus": ap_res.get("status"),
                        "verifyOk": verify_ok,
                        "verifyOutput": verify_out[:2000],
                    }
                )
                _save_pipeline(state)
                if ap_res.get("status") == "completed" and verify_ok and parsed["done"]:
                    state["status"] = "completed"
                    break
            else:
                state["status"] = "needs_attention"

        if state["status"] == "completed" and review_with_new_tab:
            if state["executorMode"] == "new_gemini_tab":
                await asyncio.sleep(min_interval_s)
            last_v = state["rounds"][-1]["verifyOutput"] if state["rounds"] else ""
            state["review"] = await _review_diff_with_web(
                ctx, repo_path, task_name, goal, last_v, cdp_url, launch_edge, space_name=space_name
            )
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        state["finishedAt"] = time.time()
        _save_pipeline(state)
        notify_message(
            f"dual_pipeline {pid}: {state['status']}",
            f"Task {task_name} finished with status={state['status']}",
            ctx.web_base or "http://127.0.0.1:7676/web",
            audit=ctx.audit,
        )
    return state


async def _handle_dual_pipeline(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "status").strip().lower()

    if action == "status":
        pid = args.get("PipelineId")
        if isinstance(pid, str) and pid.strip():
            data = _load_pipeline(pid.strip())
            if data is None:
                raise ToolError(f"Unknown PipelineId: {pid!r}")
            return [text(json.dumps(data, ensure_ascii=False, indent=2))]
        return [text(json.dumps(_list_recent_pipelines(), ensure_ascii=False, indent=2))]

    if action == "cancel":
        pid = str(args.get("PipelineId") or "").strip()
        ev = _CANCEL_EVENTS.get(pid)
        if ev is not None:
            ev.set()
            return [text(f"Cancellation requested for {pid}.")]
        raise ToolError(f"PipelineId {pid!r} is not currently running")

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")

    if action in ("merge", "discard"):
        pid = str(args.get("PipelineId") or "").strip()
        data = _load_pipeline(pid)
        if data is None:
            raise ToolError(f"Unknown PipelineId: {pid!r}")
        wt_args = {"RepoPath": data["repoPath"], "Name": data["taskName"]}
        if action == "merge":
            if isinstance(args.get("CommitMessage"), str):
                wt_args["CommitMessage"] = args["CommitMessage"]
            msg = await asyncio.to_thread(worktree_tools._merge_worktree, ctx, wt_args)
            data["status"] = "merged"
        else:
            msg = await asyncio.to_thread(worktree_tools._discard_worktree, ctx, wt_args)
            data["status"] = "discarded"
        _save_pipeline(data)
        return [text(msg)]

    if action == "review":
        pid = str(args.get("PipelineId") or "").strip()
        data = _load_pipeline(pid)
        if data is None:
            raise ToolError(f"Unknown PipelineId: {pid!r}")
        cdp_url = (
            str(args.get("CdpUrl") or "").strip()
            if "CdpUrl" in args and args.get("CdpUrl") is not None
            else str(data.get("cdpUrl") or "").strip()
        )
        launch_edge = (
            opt_bool(args, "LaunchEdge", False)
            if "LaunchEdge" in args and args.get("LaunchEdge") is not None
            else bool(data.get("launchEdge", False))
        )
        space_name = (
            str(args.get("SpaceName") or "").strip() or browser_tools.EGO_DEFAULT_SPACE
            if "SpaceName" in args and args.get("SpaceName") is not None
            else str(data.get("spaceName") or browser_tools.EGO_DEFAULT_SPACE).strip()
        )
        last_v = data["rounds"][-1]["verifyOutput"] if data.get("rounds") else ""
        verdict = await _review_diff_with_web(
            ctx,
            data["repoPath"],
            data["taskName"],
            data["goal"],
            last_v,
            cdp_url,
            launch_edge,
            space_name=space_name,
        )
        data["review"] = verdict
        _save_pipeline(data)
        return [text(verdict)]

    if action != "start":
        raise ToolError("Action must be one of: start, status, review, merge, discard, cancel")

    repo_path = str(worktree_tools._resolve_repo(ctx, args.get("RepoPath")))
    task_name = worktree_tools._valid_name(args.get("TaskName"))
    goal = str(args.get("Goal") or "").strip()
    if not goal:
        raise ToolError("Goal is required for Action=start")
    mode = str(args.get("ExecutorMode") or "new_gemini_tab").strip().lower()
    if mode not in ("new_gemini_tab", "current_plan"):
        raise ToolError("ExecutorMode must be 'new_gemini_tab' or 'current_plan'")

    initial_steps = None
    if mode == "current_plan":
        initial_steps = autopilot_tools.validate_steps(args.get("InitialSteps"))
    elif args.get("InitialSteps") is not None:
        initial_steps = autopilot_tools.validate_steps(args.get("InitialSteps"))

    max_rounds = opt_int(args, "MaxRounds", 3) or 3
    if not 1 <= max_rounds <= MAX_ROUNDS_LIMIT:
        raise ToolError(f"MaxRounds must be between 1 and {MAX_ROUNDS_LIMIT}")
    min_interval_s = opt_int(args, "MinIntervalSec", 15) or 15
    if min_interval_s < MIN_INTERVAL_FLOOR_S:
        raise ToolError(f"MinIntervalSec must be >= {MIN_INTERVAL_FLOOR_S} to avoid web rate limits")

    verify_cmd = str(args.get("VerifyCommand") or "").strip() or None
    review_new_tab = opt_bool(args, "ReviewWithNewTab", False)
    background = opt_bool(args, "Background", True)
    space_name = str(args.get("SpaceName") or browser_tools.EGO_DEFAULT_SPACE).strip() or browser_tools.EGO_DEFAULT_SPACE
    cdp_url = str(args.get("CdpUrl") or "").strip()
    launch_edge = opt_bool(args, "LaunchEdge", False)

    pid = f"dp_{uuid.uuid4().hex[:10]}"
    state: dict[str, Any] = {
        "pipelineId": pid,
        "repoPath": repo_path,
        "taskName": task_name,
        "goal": goal,
        "executorMode": mode,
        "spaceName": space_name,
        "cdpUrl": cdp_url,
        "launchEdge": launch_edge,
        "status": "running",
        "startedAt": time.time(),
        "rounds": [],
    }
    _save_pipeline(state)
    cancel_ev = asyncio.Event()
    _CANCEL_EVENTS[pid] = cancel_ev

    if background:
        async def _bg() -> None:
            try:
                await _run_pipeline(
                    ctx,
                    state,
                    initial_steps=initial_steps,
                    verify_cmd=verify_cmd,
                    max_rounds=max_rounds,
                    min_interval_s=min_interval_s,
                    review_with_new_tab=review_new_tab,
                    cdp_url=cdp_url,
                    launch_edge=launch_edge,
                    cancel_ev=cancel_ev,
                    space_name=space_name,
                )
            finally:
                _CANCEL_EVENTS.pop(pid, None)

        spawn_bg(_bg())
        return [
            text(
                json.dumps(
                    {
                        "pipelineId": pid,
                        "status": "running",
                        "executorMode": mode,
                        "spaceName": space_name,
                        "cdpUrl": cdp_url,
                        "branch": worktree_tools._branch_name(task_name),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    try:
        res = await _run_pipeline(
            ctx,
            state,
            initial_steps=initial_steps,
            verify_cmd=verify_cmd,
            max_rounds=max_rounds,
            min_interval_s=min_interval_s,
            review_with_new_tab=review_new_tab,
            cdp_url=cdp_url,
            launch_edge=launch_edge,
            cancel_ev=cancel_ev,
            space_name=space_name,
        )
    finally:
        _CANCEL_EVENTS.pop(pid, None)
    return [text(json.dumps(res, ensure_ascii=False, indent=2))]


def handlers() -> dict[str, Handler]:
    return {"dual_pipeline": _handle_dual_pipeline}
