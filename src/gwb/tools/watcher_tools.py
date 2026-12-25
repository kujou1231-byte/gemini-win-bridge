"""Zero-token background task & event watcher with proactive main-chat wakeup."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools import (
    autopilot_tools,
    browser_tools,
    dual_pipeline_tools,
    gemini_web_tools,
    goal_loop_tools,
    swarm_board_tools,
)
from gwb.tools._bg_state import JsonStateStore, is_transient_web_error, spawn_bg
from gwb.tools._http_util import build_url_opener
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.web.notify import notify_message

_VALID_TYPES = frozenset(
    {
        "autopilot",
        "dual_pipeline",
        "goal_loop",
        "swarm",
        "command_task",
        "command_condition",
        "file_watch",
        "port_down",
    }
)
_VALID_MODES = frozenset({"push_main_chat", "subchat_then_main", "wake_new_chat", "toast_only"})

_STORE = JsonStateStore("watchers", "watcherId", active_statuses=("watching",))
_WATCHERS = _STORE.cache
_CANCEL_EVENTS: dict[str, asyncio.Event] = {}


def _watchers_dir() -> Path:
    return _STORE.dir()


def _save_watcher(state: dict[str, Any]) -> None:
    _STORE.save(state)


def _load_watcher(wid: str) -> dict[str, Any] | None:
    return _STORE.load(wid)


def _list_watchers(limit: int = 15) -> list[dict[str, Any]]:
    return [
        {
            "watcherId": d.get("watcherId"),
            "name": d.get("name"),
            "targetType": d.get("targetType"),
            "callbackMode": d.get("callbackMode"),
            "status": d.get("status"),
        }
        for d in _STORE.list_recent(limit)
    ]


def _snapshot_tree(path: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if path.is_file():
        st = path.stat()
        snap[str(path)] = (int(st.st_mtime_ns), int(st.st_size))
        return snap
    if path.is_dir():
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".venv", "node_modules")]
            for f in files:
                fp = Path(root) / f
                try:
                    st = fp.stat()
                    snap[str(fp)] = (int(st.st_mtime_ns), int(st.st_size))
                except OSError:
                    continue
                if len(snap) >= 2000:
                    return snap
    return snap


def _diff_snapshots(old: dict[str, tuple[int, int]], new: dict[str, tuple[int, int]]) -> dict[str, list[str]]:
    added = [k for k in new if k not in old][:20]
    removed = [k for k in old if k not in new][:20]
    modified = [k for k in new if k in old and new[k] != old[k]][:20]
    return {"added": added, "removed": removed, "modified": modified}


def _check_port_or_health(health_url: str | None, host: str | None, port: int | None) -> tuple[bool, str]:
    if health_url:
        parsed = urlparse(health_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, "HealthUrl must be a valid http:// or https:// URL"
        try:
            req = urllib.request.Request(health_url, method="GET")
            opener = build_url_opener(parsed.hostname or "")
            with opener.open(req, timeout=5) as resp:
                if 200 <= resp.status < 400:
                    return True, f"HTTP {resp.status}"
                return False, f"HTTP {resp.status}"
        except Exception as exc:
            return False, f"HTTP error: {exc}"
    if host and port:
        try:
            with socket.create_connection((host, int(port)), timeout=4):
                return True, f"TCP {host}:{port} reachable"
        except OSError as exc:
            return False, f"TCP error: {exc}"
    return False, "No HealthUrl or Host/Port"


async def _poll_once(
    ctx: AppContext, state: dict[str, Any], baseline: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    ttype = state["targetType"]
    tid = state.get("targetId") or ""

    if ttype == "autopilot":
        rec = autopilot_tools._load_run(tid)
        if rec is None:
            return True, {"outcome": "missing", "error": f"Unknown runId {tid}"}
        if rec.get("status") != "running":
            return True, {"outcome": rec.get("status"), "detail": rec}
        return False, {}

    if ttype == "dual_pipeline":
        rec = dual_pipeline_tools._load_pipeline(tid)
        if rec is None:
            return True, {"outcome": "missing", "error": f"Unknown pipelineId {tid}"}
        if rec.get("status") != "running":
            return True, {"outcome": rec.get("status"), "detail": rec}
        return False, {}

    if ttype == "goal_loop":
        rec = goal_loop_tools._load_goal(tid)
        if rec is None:
            return True, {"outcome": "missing", "error": f"Unknown goalId {tid}"}
        if rec.get("status") not in ("running", "paused"):
            return True, {"outcome": rec.get("status"), "detail": rec}
        return False, {}

    if ttype == "swarm":
        rec = swarm_board_tools._load_swarm(tid)
        if rec is None:
            return True, {"outcome": "missing", "error": f"Unknown swarmId {tid}"}
        if rec.get("status") not in ("running", "ready"):
            return True, {"outcome": rec.get("status"), "detail": rec}
        return False, {}

    if ttype == "command_task":
        task = None
        for sess in ctx.sessions.all():
            task = sess.tasks.get(tid)
            if task is not None:
                break
        if task is None:
            for reg in ctx.sessions.workspace_tasks.values():
                task = reg.get(tid)
                if task is not None:
                    break
        if task is not None:
            if task.status != "running":
                return True, {
                    "outcome": task.status,
                    "exitCode": task.exit_code,
                    "outputTail": (task.output or "")[-2000:],
                }
            return False, {}
        return True, {"outcome": "missing", "error": f"Unknown or evicted command taskId {tid}"}

    if ttype == "command_condition":
        cmd = str(state.get("checkCommand") or "").strip()
        steps = autopilot_tools.validate_steps(
            [{"Tool": "run_command", "Args": {"CommandLine": cmd, "toolSummary": "Watcher condition check"}, "Label": "watch"}]
        )
        res = await autopilot_tools.execute_steps(
            ctx,
            steps,
            workdir=state.get("workdir"),
            stop_on_error=False,
            notify_on_done=False,
            persist=False,
        )
        item = (res.get("results") or [{}])[-1]
        if item.get("ok"):
            return True, {"outcome": "condition_met", "output": str(item.get("output") or "")[:2000]}
        return False, {}

    if ttype == "file_watch":
        wp = Path(str(state.get("watchPath") or ""))
        cur = _snapshot_tree(wp)
        diff = _diff_snapshots(baseline.get("fileSnap") or {}, cur)
        if diff["added"] or diff["removed"] or diff["modified"]:
            return True, {"outcome": "file_changed", "diff": diff}
        return False, {}

    if ttype == "port_down":
        ok, msg = await asyncio.to_thread(
            _check_port_or_health,
            state.get("healthUrl"),
            state.get("host"),
            state.get("port"),
        )
        if ok:
            baseline["consecutiveFails"] = 0
            return False, {}
        baseline["consecutiveFails"] = int(baseline.get("consecutiveFails") or 0) + 1
        threshold = int(state.get("failThreshold") or 2)
        if baseline["consecutiveFails"] >= threshold:
            return True, {"outcome": "port_down", "reason": msg, "failures": baseline["consecutiveFails"]}
        return False, {}

    return True, {"outcome": "error", "error": f"unsupported targetType: {ttype}"}


def _build_callback_message(state: dict[str, Any], payload: dict[str, Any]) -> str:
    summary = json.dumps(payload, ensure_ascii=False, indent=2)[:3500]
    next_inst = state.get("nextInstruction") or "Review the callback payload and proceed with the next step."
    return (
        f"@Gemini Win Bridge [Task Watcher Callback: `{state['name']}` (`{state['watcherId']}`)]\n"
        f"- TargetType: `{state['targetType']}` | TargetId: `{state.get('targetId') or '-'}`\n"
        f"- Triggered: `{payload.get('outcome')}`\n"
        f"- Payload:\n```json\n{summary}\n```\n"
        f"NextInstruction: {next_inst}"
    )


_CALLBACK_RETRY_DELAY_S: float = 15.0
_CALLBACK_MAX_ATTEMPTS: int = 6


async def _sleep_cancelable(seconds: float, cancel_ev: asyncio.Event | None) -> None:
    if seconds <= 1.0:
        await asyncio.sleep(seconds)
        return
    steps = max(1, int(round(seconds)))
    for _ in range(steps):
        if cancel_ev is not None and cancel_ev.is_set():
            return
        await asyncio.sleep(1.0)


async def _deliver_with_retry(
    coro_factory: Any, cancel_ev: asyncio.Event | None = None
) -> Any:
    for attempt in range(_CALLBACK_MAX_ATTEMPTS):
        try:
            return await coro_factory()
        except Exception as exc:
            if attempt + 1 >= _CALLBACK_MAX_ATTEMPTS or not is_transient_web_error(exc):
                raise
            if cancel_ev is not None and cancel_ev.is_set():
                raise
            await _sleep_cancelable(_CALLBACK_RETRY_DELAY_S, cancel_ev)
    return None


async def _deliver_callback(
    ctx: AppContext,
    state: dict[str, Any],
    payload: dict[str, Any],
    cancel_ev: asyncio.Event | None = None,
) -> None:
    mode = state["callbackMode"]
    msg = _build_callback_message(state, payload)
    cdp_url = str(state.get("cdpUrl") or "").strip()
    launch_edge = bool(state.get("launchEdge", False))
    space_name = str(state.get("spaceName") or browser_tools.EGO_DEFAULT_SPACE).strip() or browser_tools.EGO_DEFAULT_SPACE
    main_cid = state.get("mainChatId")

    if mode == "toast_only":
        state["callbackDelivered"] = "toast_only"
        return

    if mode == "wake_new_chat":
        res = await _deliver_with_retry(
            lambda: gemini_web_tools.send_and_collect_on_chat(
                msg,
                chat_id=None,
                parent_session=f"Watch/{state['name']}",
                role="Alert",
                timeout_s=180,
                auto_rename=True,
                delete_after=False,
                enable_mcp=True,
                require_mcp_chip=True,
                cdp_url=cdp_url,
                launch_edge=launch_edge,
                space_name=space_name,
            ),
            cancel_ev,
        )
        state["callbackDelivered"] = f"wake_new_chat:{res.get('chatId')}"
        return

    if mode == "subchat_then_main":
        sub_prompt = (
            "Summarize this background event into 3 concise bullet points (outcome, key metrics/errors, recommended next action):\n\n"
            + msg
        )
        sub_res = await _deliver_with_retry(
            lambda: gemini_web_tools.send_and_collect_on_chat(
                sub_prompt,
                chat_id=None,
                parent_session=f"Watch/{state['name']}",
                role="Digest",
                timeout_s=180,
                auto_rename=False,
                delete_after=True,
                enable_mcp=False,
                cdp_url=cdp_url,
                launch_edge=launch_edge,
                space_name=space_name,
            ),
            cancel_ev,
        )
        digest = str(sub_res.get("reply") or msg)[:2500]
        if main_cid:
            push_msg = f"@Gemini Win Bridge [Watcher `{state['name']}` Sub-Chat Digest]\n{digest}\n\nNextInstruction: {state.get('nextInstruction') or 'Continue.'}"
            await _deliver_with_retry(
                lambda: gemini_web_tools.enqueue_and_flush_main_chat(
                    main_cid,
                    f"Watch/{state['name']}",
                    push_msg,
                    cdp_url=cdp_url,
                    launch_edge=launch_edge,
                    space_name=space_name,
                    mark_as_main=True,
                    enable_mcp=True,
                    require_mcp_chip=True,
                    wait_reply=False,
                    timeout_s=180,
                ),
                cancel_ev,
            )
            state["callbackDelivered"] = f"subchat_then_main:{main_cid}"
        else:
            state["callbackDelivered"] = "subchat_digest_only"
            state["digest"] = digest
        return

    if mode == "push_main_chat":
        if not main_cid:
            raise ToolError("MainChatId is required for CallbackMode=push_main_chat")
        await _deliver_with_retry(
            lambda: gemini_web_tools.enqueue_and_flush_main_chat(
                main_cid,
                f"Watch/{state['name']}",
                msg,
                cdp_url=cdp_url,
                launch_edge=launch_edge,
                space_name=space_name,
                mark_as_main=True,
                enable_mcp=True,
                require_mcp_chip=True,
                wait_reply=False,
                timeout_s=180,
            ),
            cancel_ev,
        )
        state["callbackDelivered"] = f"push_main_chat:{main_cid}"


async def _run_watcher_loop(
    ctx: AppContext, state: dict[str, Any], cancel_ev: asyncio.Event, baseline: dict[str, Any]
) -> dict[str, Any]:
    wid = state["watcherId"]
    poll_s = int(state["pollIntervalSec"])
    deadline = time.monotonic() + int(state["timeoutSec"])

    try:
        while time.monotonic() < deadline:
            if cancel_ev.is_set():
                state["status"] = "cancelled"
                return state
            done, payload = await _poll_once(ctx, state, baseline)
            if done:
                state["payload"] = payload
                state["status"] = "triggered"
                await _deliver_callback(ctx, state, payload, cancel_ev)
                return state
            for _ in range(poll_s):
                if cancel_ev.is_set():
                    state["status"] = "cancelled"
                    return state
                await asyncio.sleep(1.0)
        state["status"] = "timed_out"
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        state["finishedAt"] = time.time()
        _save_watcher(state)
        notify_message(
            f"task_watcher {state['name']}: {state['status']}",
            f"Target={state['targetType']} ({state.get('targetId') or state.get('watchPath') or state.get('healthUrl') or '-'})",
            None,
            audit=ctx.audit,
        )
    return state


async def _handle_task_watcher(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "status").strip().lower()

    if action == "status":
        wid = args.get("WatcherId")
        if isinstance(wid, str) and wid.strip():
            data = _load_watcher(wid.strip())
            if data is None:
                raise ToolError(f"Unknown WatcherId: {wid!r}")
            return [text(json.dumps(data, ensure_ascii=False, indent=2))]
        return [text(json.dumps(_list_watchers(), ensure_ascii=False, indent=2))]

    if action == "cancel":
        wid = str(args.get("WatcherId") or "").strip()
        ev = _CANCEL_EVENTS.get(wid)
        if ev is not None:
            ev.set()
            return [text(f"Cancellation requested for watcher {wid}.")]
        raise ToolError(f"WatcherId {wid!r} is not currently running")

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    if action != "watch":
        raise ToolError("Action must be one of: watch, status, cancel")

    ttype = str(args.get("TargetType") or "").strip().lower()
    if ttype not in _VALID_TYPES:
        raise ToolError(f"TargetType must be one of: {', '.join(sorted(_VALID_TYPES))}")
    cb_mode = str(args.get("CallbackMode") or "push_main_chat").strip().lower()
    if cb_mode not in _VALID_MODES:
        raise ToolError(f"CallbackMode must be one of: {', '.join(sorted(_VALID_MODES))}")

    main_cid = str(args.get("MainChatId") or "").strip() or None
    if cb_mode == "push_main_chat" and not main_cid:
        raise ToolError("MainChatId is required when CallbackMode=push_main_chat")

    target_id = str(args.get("TargetId") or "").strip() or None
    if ttype in ("autopilot", "dual_pipeline", "goal_loop", "swarm", "command_task") and not target_id:
        raise ToolError(f"TargetId is required for TargetType={ttype}")

    check_cmd = str(args.get("CheckCommand") or "").strip() or None
    if ttype == "command_condition" and not check_cmd:
        raise ToolError("CheckCommand is required for TargetType=command_condition")

    watch_path = args.get("WatchPath")
    resolved_wp: str | None = None
    baseline: dict[str, Any] = {}
    if ttype == "file_watch":
        if not isinstance(watch_path, str) or not watch_path.strip():
            raise ToolError("WatchPath is required for TargetType=file_watch")
        resolved_wp = ctx.guard.resolve_read(watch_path.strip())
        if not Path(resolved_wp).exists():
            raise ToolError(f"WatchPath does not exist: {resolved_wp}")
        baseline["fileSnap"] = _snapshot_tree(Path(resolved_wp))

    health_url = str(args.get("HealthUrl") or "").strip() or None
    host = str(args.get("Host") or "").strip() or None
    port = opt_int(args, "Port", None)
    if ttype == "port_down" and not health_url and not (host and port):
        raise ToolError("HealthUrl or Host+Port is required for TargetType=port_down")

    workdir = args.get("Workdir")
    resolved_wd = ctx.guard.resolve_read(workdir.strip()) if isinstance(workdir, str) and workdir.strip() else None

    poll_s = opt_int(args, "PollIntervalSec", 5) or 5
    if not 2 <= poll_s <= 300:
        raise ToolError("PollIntervalSec must be between 2 and 300")
    timeout_s = opt_int(args, "TimeoutSec", 1800) or 1800
    if not 10 <= timeout_s <= 14400:
        raise ToolError("TimeoutSec must be between 10 and 14400")
    fail_threshold = opt_int(args, "FailThreshold", 2) or 2

    wid = f"wt_{uuid.uuid4().hex[:10]}"
    name = str(args.get("Name") or f"{ttype}-{wid[-4:]}").strip()
    state: dict[str, Any] = {
        "watcherId": wid,
        "name": name,
        "targetType": ttype,
        "targetId": target_id,
        "callbackMode": cb_mode,
        "mainChatId": main_cid,
        "nextInstruction": str(args.get("NextInstruction") or "").strip() or None,
        "checkCommand": check_cmd,
        "workdir": resolved_wd,
        "watchPath": resolved_wp,
        "healthUrl": health_url,
        "host": host,
        "port": port,
        "failThreshold": fail_threshold,
        "pollIntervalSec": poll_s,
        "timeoutSec": timeout_s,
        "spaceName": str(args.get("SpaceName") or browser_tools.EGO_DEFAULT_SPACE).strip() or browser_tools.EGO_DEFAULT_SPACE,
        "cdpUrl": str(args.get("CdpUrl") or "").strip(),
        "launchEdge": opt_bool(args, "LaunchEdge", False),
        "status": "watching",
        "startedAt": time.time(),
    }
    _save_watcher(state)
    cancel_ev = asyncio.Event()
    _CANCEL_EVENTS[wid] = cancel_ev

    if opt_bool(args, "Background", True):
        async def _bg() -> None:
            try:
                await _run_watcher_loop(ctx, state, cancel_ev, baseline)
            finally:
                _CANCEL_EVENTS.pop(wid, None)

        spawn_bg(_bg())
        return [
            text(
                json.dumps(
                    {
                        "watcherId": wid,
                        "name": name,
                        "targetType": ttype,
                        "callbackMode": cb_mode,
                        "status": "watching",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    try:
        res = await _run_watcher_loop(ctx, state, cancel_ev, baseline)
    finally:
        _CANCEL_EVENTS.pop(wid, None)
    return [text(json.dumps(res, ensure_ascii=False, indent=2))]


def handlers() -> dict[str, Handler]:
    return {"task_watcher": _handle_task_watcher}
