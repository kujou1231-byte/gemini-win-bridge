"""Local shared-board multi-agent collaboration (free @mention routing over ego-browser TaskSpace or explicit Edge CDP)."""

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
from gwb.tools import browser_tools, gemini_web_tools
from gwb.tools._bg_state import spawn_bg
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.web.notify import notify_message

MAX_MEMBERS = 4
MIN_INTERVAL_FLOOR_S = 30
DEFAULT_INTERVAL_S = 40
DEFAULT_MAX_TURNS = 8
MAX_TURNS_LIMIT = 20
_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_MENTION_RE = re.compile(r"@([A-Za-z0-9_-]{1,32})")
_CONSENSUS_RE = re.compile(r"(?im)^\s*\[CONSENSUS\]\s*(?:$|[。！!.,:：\s-].*$)")


def _has_consensus_marker(reply: str) -> bool:
    """Match [CONSENSUS] only as a line-leading or standalone marker."""
    return bool(_CONSENSUS_RE.search(reply or ""))

_SWARMS: dict[str, dict[str, Any]] = {}
_STOP_EVENTS: dict[str, asyncio.Event] = {}


def _default_swarm_space(swarm_id: str) -> str:
    return f"gwb-swarm-{swarm_id}"


def _apply_runtime_browser_overrides(state: dict[str, Any], args: dict) -> None:
    """Apply explicit runtime browser overrides (LaunchEdge / CdpUrl / SpaceName) onto *state*."""
    default_space = _default_swarm_space(state["swarmId"])
    state.setdefault("spaceName", default_space)
    state.setdefault("cdpUrl", "")
    state.setdefault("launchEdge", False)
    if "LaunchEdge" in args and args.get("LaunchEdge") is not None:
        state["launchEdge"] = opt_bool(args, "LaunchEdge", False)
    if "CdpUrl" in args and args.get("CdpUrl") is not None:
        state["cdpUrl"] = str(args.get("CdpUrl") or "").strip()
    if "SpaceName" in args and args.get("SpaceName") is not None:
        state["spaceName"] = str(args.get("SpaceName") or "").strip() or default_space


def _default_swarms_root() -> Path:
    d = config_dir() / "swarms"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _swarm_dir(swarm_id: str, work_dir: str | None = None) -> Path:
    if work_dir:
        d = Path(work_dir) / ".gwb-swarm" / swarm_id
    else:
        d = _default_swarms_root() / swarm_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "artifacts").mkdir(parents=True, exist_ok=True)
    return d


def _locate_swarm_dir(swarm_id: str) -> Path | None:
    if swarm_id in _SWARMS:
        p = Path(_SWARMS[swarm_id]["boardDir"])
        if p.is_dir():
            return p
    idx_file = _default_swarms_root() / f"{swarm_id}.dir"
    if idx_file.is_file():
        p = Path(idx_file.read_text(encoding="utf-8").strip())
        if p.is_dir():
            return p
    cand = _default_swarms_root() / swarm_id
    if (cand / "roster.json").is_file():
        return cand
    return None


_MAX_SWARMS = 50


def _prune_swarms() -> None:
    if len(_SWARMS) > _MAX_SWARMS:
        inactive = [k for k, v in _SWARMS.items() if v.get("status") not in ("running", "ready")]
        for k in inactive[: max(0, len(_SWARMS) - _MAX_SWARMS)]:
            _SWARMS.pop(k, None)
    try:
        idx_files = sorted(_default_swarms_root().glob("*.dir"), key=lambda p: p.stat().st_mtime)
        if len(idx_files) > _MAX_SWARMS:
            for p in idx_files[: len(idx_files) - _MAX_SWARMS]:
                st = _SWARMS.get(p.stem)
                if st and st.get("status") in ("running", "ready"):
                    continue
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _save_swarm(state: dict[str, Any]) -> None:
    _SWARMS[state["swarmId"]] = state
    bdir = Path(state["boardDir"])
    bdir.mkdir(parents=True, exist_ok=True)
    try:
        (bdir / "roster.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (_default_swarms_root() / f"{state['swarmId']}.dir").write_text(
            str(bdir), encoding="utf-8"
        )
    except OSError:
        pass
    _prune_swarms()


def _load_swarm(swarm_id: str) -> dict[str, Any] | None:
    if swarm_id in _SWARMS:
        return _SWARMS[swarm_id]
    bdir = _locate_swarm_dir(swarm_id)
    if bdir is None:
        return None
    rp = bdir / "roster.json"
    if not rp.is_file():
        return None
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
        _SWARMS[swarm_id] = data
        return data
    except (OSError, json.JSONDecodeError):
        return None


def _list_swarms(limit: int = 12) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx in sorted(_default_swarms_root().glob("*.dir"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        sid = idx.stem
        st = _load_swarm(sid)
        if st:
            out.append(
                {
                    "swarmId": sid,
                    "status": st.get("status"),
                    "turns": st.get("turns", 0),
                    "members": [m["name"] for m in st.get("members") or []],
                    "boardDir": st.get("boardDir"),
                }
            )
    return out


def _read_board_messages(bdir: Path) -> list[dict[str, Any]]:
    bp = bdir / "board.jsonl"
    if not bp.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in bp.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _render_board_md(state: dict[str, Any], msgs: list[dict[str, Any]]) -> None:
    bdir = Path(state["boardDir"])
    lines = [
        f"# Swarm Shared Board: {state['swarmId']}",
        f"- Goal: {state['goal']}",
        f"- Status: {state['status']} (turns={state.get('turns', 0)})",
        "- Members: " + ", ".join(f"`@{m['name']}` ({m['role']})" for m in state.get("members") or []),
        "",
        "## Messages",
        "",
    ]
    for m in msgs:
        mentions_s = " ".join(f"@{x}" for x in (m.get("mentions") or []))
        lines.append(f"### #{m['id']} `{m['sender']}` ({m.get('iso', '')}) {mentions_s}".strip())
        lines.append(str(m.get("text") or "").strip())
        lines.append("")
    try:
        (bdir / "board.md").write_text("\n".join(lines), encoding="utf-8")
    except OSError:
        pass


def _parse_mentions(body: str, valid_names: list[str], sender: str) -> list[str]:
    lower_map = {n.lower(): n for n in valid_names}
    found: list[str] = []
    for raw in _MENTION_RE.findall(body or ""):
        low = raw.lower()
        if low == "all":
            for n in valid_names:
                if n != sender and n not in found:
                    found.append(n)
            continue
        if low == "coordinator":
            if "coordinator" not in found:
                found.append("coordinator")
            continue
        real = lower_map.get(low)
        if real and real != sender and real not in found:
            found.append(real)
    return found


def _append_board_message(
    state: dict[str, Any], sender: str, body: str
) -> dict[str, Any]:
    bdir = Path(state["boardDir"])
    msgs = _read_board_messages(bdir)
    next_id = (msgs[-1]["id"] + 1) if msgs else 1
    valid_names = [m["name"] for m in state.get("members") or []]
    mentions = _parse_mentions(body, valid_names, sender)
    rec = {
        "id": next_id,
        "ts": time.time(),
        "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sender": sender,
        "mentions": mentions,
        "text": body.strip(),
    }
    with (bdir / "board.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    msgs.append(rec)
    _render_board_md(state, msgs)
    return rec


def _enqueue_mentions(state: dict[str, Any], mentions: list[str]) -> None:
    q: list[str] = list(state.get("queue") or [])
    valid = {m["name"] for m in state.get("members") or []}
    for name in mentions:
        if name in valid and name not in q:
            q.append(name)
    state["queue"] = q


def _build_member_prompt(state: dict[str, Any], member: dict[str, Any], delta_msgs: list[dict[str, Any]]) -> str:
    peers = ", ".join(
        f"@{m['name']} ({m['role']})"
        for m in state.get("members") or []
        if m["name"] != member["name"]
    )
    delta_lines = []
    for m in delta_msgs:
        delta_lines.append(f"[#{m['id']} {m['sender']}]: {m['text']}")
    delta_block = "\n\n".join(delta_lines) if delta_lines else "(No new messages)"
    return (
        f"[Swarm Board `{state['swarmId']}`] You are `@{member['name']}` ({member['role']}).\n"
        f"Shared Goal: {state['goal']}\n"
        f"Other members: {peers}\n"
        f"Shared artifacts dir: {Path(state['boardDir']) / 'artifacts'}\n\n"
        f"New messages since your last turn:\n{delta_block}\n\n"
        "Collaboration Rules:\n"
        "1. Reply concisely with your concrete analysis/proposal.\n"
        "2. To ask or hand off to another member, mention them explicitly with `@member_name` (e.g. `@reviewer`).\n"
        "3. When consensus is reached or you are ready to report back to the coordinator, include `[CONSENSUS]` or `@coordinator`."
    )


async def _step_once(ctx: AppContext, state: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    q: list[str] = list(state.get("queue") or [])
    if not q:
        state["status"] = "converged"
        _save_swarm(state)
        return False, None
    target_name = q.pop(0)
    state["queue"] = q

    member = next((m for m in state["members"] if m["name"] == target_name), None)
    if member is None:
        _save_swarm(state)
        return bool(q), None

    bdir = Path(state["boardDir"])
    msgs = _read_board_messages(bdir)
    last_read = int(member.get("lastReadMsgId") or 0)
    delta = [m for m in msgs if int(m["id"]) > last_read]
    if not delta and msgs:
        delta = [msgs[-1]]

    use_mcp = bool(state.get("enableMcp", False)) if member.get("useMcp") is None else bool(member.get("useMcp"))
    prompt = _build_member_prompt(state, member, delta)
    res = await gemini_web_tools.send_and_collect_on_chat(
        prompt,
        chat_id=member.get("chatId") or None,
        parent_session=f"Swarm:{state['swarmId']}",
        role=member["name"],
        timeout_s=180,
        auto_rename=True,
        delete_after=False,
        enable_mcp=use_mcp,
        cdp_url=str(state.get("cdpUrl") or "").strip(),
        launch_edge=bool(state.get("launchEdge", False)),
        space_name=str(state.get("spaceName") or _default_swarm_space(state["swarmId"])).strip(),
    )
    if res.get("chatId"):
        member["chatId"] = res["chatId"]
    reply = str(res.get("reply") or "").strip()
    posted = _append_board_message(state, member["name"], reply)
    member["lastReadMsgId"] = posted["id"]
    member["turns"] = int(member.get("turns") or 0) + 1
    state["turns"] = int(state.get("turns") or 0) + 1

    consensus = _has_consensus_marker(reply) or "coordinator" in (posted.get("mentions") or [])
    if not consensus:
        _enqueue_mentions(state, posted.get("mentions") or [])
    else:
        state["status"] = "consensus"
    _save_swarm(state)
    return (not consensus) and bool(state.get("queue")), posted


async def _run_swarm_loop(ctx: AppContext, state: dict[str, Any], stop_ev: asyncio.Event) -> dict[str, Any]:
    sid = state["swarmId"]
    max_turns = int(state["maxTurns"])
    interval_s = int(state["minIntervalSec"])
    try:
        while int(state.get("turns") or 0) < max_turns:
            if stop_ev.is_set() or (_load_swarm(sid) or {}).get("status") == "stopped":
                state["status"] = "stopped"
                break
            if ctx.config.emergency_readonly:
                state["status"] = "stopped"
                state["error"] = "emergency read-only mode is active"
                break
            keep_going, _ = await _step_once(ctx, state)
            if not keep_going:
                break
            if int(state.get("turns") or 0) < max_turns and not stop_ev.is_set():
                for _ in range(interval_s):
                    if stop_ev.is_set():
                        break
                    await asyncio.sleep(1.0)
        else:
            if state["status"] == "running":
                state["status"] = "max_turns_reached"
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        state["finishedAt"] = time.time()
        msgs = _read_board_messages(Path(state["boardDir"]))
        _render_board_md(state, msgs)
        _save_swarm(state)

        main_cid = state.get("mainChatId")
        if main_cid and msgs:
            last_msg = msgs[-1]
            summary_prompt = (
                f"@Gemini Win Bridge [Swarm `{sid}` finished: status={state['status']}, turns={state.get('turns', 0)}]\n"
                f"Board file: {Path(state['boardDir']) / 'board.md'}\n"
                f"Latest message (#{last_msg['id']} by {last_msg['sender']}):\n"
                f"{str(last_msg.get('text') or '')[:2000]}\n\n"
                "Please review this swarm result and continue."
            )
            try:
                await gemini_web_tools.enqueue_and_flush_main_chat(
                    main_cid,
                    f"Swarm:{sid}",
                    summary_prompt,
                    cdp_url=str(state.get("cdpUrl") or "").strip(),
                    launch_edge=bool(state.get("launchEdge", False)),
                    space_name=str(state.get("spaceName") or _default_swarm_space(state["swarmId"])).strip(),
                    mark_as_main=True,
                    enable_mcp=True,
                    require_mcp_chip=True,
                    timeout_s=180,
                )
            except Exception:
                pass

        notify_message(
            f"swarm_board {sid}: {state['status']}",
            f"Turns={state.get('turns', 0)} | Board={Path(state['boardDir']) / 'board.md'}",
            ctx.web_base or "http://127.0.0.1:7676/web",
            audit=ctx.audit,
        )
    return state


async def _handle_swarm_board(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "status").strip().lower()

    if action == "status":
        sid = args.get("SwarmId")
        if isinstance(sid, str) and sid.strip():
            st = _load_swarm(sid.strip())
            if st is None:
                raise ToolError(f"Unknown SwarmId: {sid!r}")
            return [text(json.dumps(st, ensure_ascii=False, indent=2))]
        return [text(json.dumps(_list_swarms(), ensure_ascii=False, indent=2))]

    if action == "read":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        msgs = _read_board_messages(Path(st["boardDir"]))
        limit = opt_int(args, "Limit", 20) or 20
        return [text(json.dumps({"swarmId": sid, "status": st["status"], "messages": msgs[-limit:]}, ensure_ascii=False, indent=2))]

    if action == "stop":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        ev = _STOP_EVENTS.get(sid)
        if ev is not None:
            ev.set()
        st["status"] = "stopped"
        _save_swarm(st)
        return [text(f"Stopped swarm {sid}.")]

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")

    if action == "create":
        raw_sid = str(args.get("SwarmId") or f"sw_{uuid.uuid4().hex[:8]}").strip()
        if not _ID_RE.match(raw_sid):
            raise ToolError("SwarmId must match ^[A-Za-z0-9._-]{1,40}$")
        goal = str(args.get("Goal") or "").strip()
        if not goal:
            raise ToolError("Goal is required for Action=create")
        raw_members = args.get("Members")
        if not isinstance(raw_members, list) or not 2 <= len(raw_members) <= MAX_MEMBERS:
            raise ToolError(f"Members must be a list of 2 to {MAX_MEMBERS} members")
        members: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for idx, item in enumerate(raw_members):
            if not isinstance(item, dict):
                raise ToolError(f"Members[{idx}] must be an object")
            mname = str(item.get("Name") or "").strip()
            mrole = str(item.get("Role") or mname).strip()
            if not _ID_RE.match(mname) or mname.lower() in ("all", "coordinator"):
                raise ToolError(f"Invalid member Name: {mname!r}")
            if mname.lower() in seen_names:
                raise ToolError(f"Duplicate member Name: {mname!r}")
            seen_names.add(mname.lower())
            members.append(
                {
                    "name": mname,
                    "role": mrole,
                    "useMcp": bool(item.get("UseMcp")) if item.get("UseMcp") is not None else None,
                    "chatId": None,
                    "lastReadMsgId": 0,
                    "turns": 0,
                }
            )

        interval_s = opt_int(args, "MinIntervalSec", DEFAULT_INTERVAL_S) or DEFAULT_INTERVAL_S
        if interval_s < MIN_INTERVAL_FLOOR_S:
            raise ToolError(f"MinIntervalSec must be >= {MIN_INTERVAL_FLOOR_S} to protect web rate limits")
        max_turns = opt_int(args, "MaxTurns", DEFAULT_MAX_TURNS) or DEFAULT_MAX_TURNS
        if not 1 <= max_turns <= MAX_TURNS_LIMIT:
            raise ToolError(f"MaxTurns must be between 1 and {MAX_TURNS_LIMIT}")

        work_dir = args.get("WorkDir")
        resolved_wd: str | None = None
        if isinstance(work_dir, str) and work_dir.strip():
            resolved_wd = ctx.guard.resolve_write(work_dir.strip())
        bdir = _swarm_dir(raw_sid, resolved_wd)

        state: dict[str, Any] = {
            "swarmId": raw_sid,
            "goal": goal,
            "workDir": resolved_wd,
            "boardDir": str(bdir),
            "members": members,
            "queue": [],
            "turns": 0,
            "minIntervalSec": interval_s,
            "maxTurns": max_turns,
            "mainChatId": str(args.get("MainChatId") or "").strip() or None,
            "enableMcp": opt_bool(args, "EnableMcp", False),
            "spaceName": str(args.get("SpaceName") or _default_swarm_space(raw_sid)).strip() or _default_swarm_space(raw_sid),
            "cdpUrl": str(args.get("CdpUrl") or "").strip(),
            "launchEdge": opt_bool(args, "LaunchEdge", False),
            "status": "ready",
            "createdAt": time.time(),
        }
        _save_swarm(state)
        _render_board_md(state, [])

        init_msg = str(args.get("Message") or "").strip()
        if init_msg:
            rec = _append_board_message(state, str(args.get("Sender") or "coordinator"), init_msg)
            _enqueue_mentions(state, rec["mentions"] or [members[0]["name"]])
            _save_swarm(state)

        return [text(json.dumps(state, ensure_ascii=False, indent=2))]

    if action == "post":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        msg = str(args.get("Message") or "").strip()
        if not msg:
            raise ToolError("Message is required for Action=post")
        sender = str(args.get("Sender") or "coordinator").strip() or "coordinator"
        rec = _append_board_message(st, sender, msg)
        _enqueue_mentions(st, rec["mentions"])
        _save_swarm(st)
        return [text(json.dumps({"posted": rec, "queue": st["queue"]}, ensure_ascii=False, indent=2))]

    if action == "step":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        if not st.get("queue"):
            return [text(json.dumps({"ok": True, "status": st["status"], "note": "queue is empty"}, ensure_ascii=False))]
        existing_ev = _STOP_EVENTS.get(sid)
        if existing_ev is not None and not existing_ev.is_set():
            raise ToolError(f"Swarm {sid} already has an active run loop")
        _apply_runtime_browser_overrides(st, args)
        st["status"] = "running"
        _save_swarm(st)
        keep_going, posted = await _step_once(ctx, st)
        return [
            text(
                json.dumps(
                    {
                        "ok": True,
                        "keepGoing": keep_going,
                        "status": st["status"],
                        "queue": st["queue"],
                        "posted": posted,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    if action == "run":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        if not st.get("queue"):
            raise ToolError("Swarm queue is empty; post a message with @member first")
        existing_ev = _STOP_EVENTS.get(sid)
        if existing_ev is not None and not existing_ev.is_set():
            raise ToolError(f"Swarm {sid} already has an active run loop")
        _apply_runtime_browser_overrides(st, args)
        st["status"] = "running"
        _save_swarm(st)
        stop_ev = asyncio.Event()
        _STOP_EVENTS[sid] = stop_ev

        if opt_bool(args, "Background", True):
            async def _bg() -> None:
                try:
                    await _run_swarm_loop(ctx, st, stop_ev)
                finally:
                    if _STOP_EVENTS.get(sid) is stop_ev:
                        _STOP_EVENTS.pop(sid, None)

            spawn_bg(_bg())
            return [
                text(
                    json.dumps(
                        {
                            "swarmId": sid,
                            "status": "running",
                            "spaceName": st["spaceName"],
                            "cdpUrl": st["cdpUrl"],
                            "launchEdge": st["launchEdge"],
                            "queue": st["queue"],
                            "boardFile": str(Path(st["boardDir"]) / "board.md"),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            ]

        try:
            res = await _run_swarm_loop(ctx, st, stop_ev)
        finally:
            if _STOP_EVENTS.get(sid) is stop_ev:
                _STOP_EVENTS.pop(sid, None)
        return [text(json.dumps(res, ensure_ascii=False, indent=2))]

    if action == "cleanup":
        sid = str(args.get("SwarmId") or "").strip()
        st = _load_swarm(sid)
        if st is None:
            raise ToolError(f"Unknown SwarmId: {sid!r}")
        close_extra = opt_bool(args, "CloseExtraTabs", True)
        delete_chats = opt_bool(args, "DeleteChats", False)
        chat_ids = [m["chatId"] for m in st.get("members") or [] if m.get("chatId")]
        eff_cdp = (
            str(args.get("CdpUrl") or "").strip()
            if "CdpUrl" in args and args.get("CdpUrl") is not None
            else str(st.get("cdpUrl") or "").strip()
        )
        eff_space = (
            str(args.get("SpaceName") or "").strip() or _default_swarm_space(sid)
            if "SpaceName" in args and args.get("SpaceName") is not None
            else str(st.get("spaceName") or _default_swarm_space(sid)).strip()
        )
        eff_launch = (
            opt_bool(args, "LaunchEdge", False)
            if "LaunchEdge" in args and args.get("LaunchEdge") is not None
            else bool(st.get("launchEdge", False))
        )
        res = await gemini_web_tools._handle_cleanup(
            {
                "SpaceName": eff_space,
                "CloseExtraTabs": close_extra,
                "DeleteChats": delete_chats and bool(chat_ids),
                "ChatIds": chat_ids,
            },
            eff_cdp,
            eff_launch,
        )
        return [
            text(
                json.dumps(
                    {
                        "swarmId": sid,
                        "boardPreserved": str(Path(st["boardDir"]) / "board.md"),
                        "cleanup": json.loads(res[0]["text"]),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        ]

    raise ToolError("Action must be one of: create, post, step, run, read, status, stop, cleanup")


def handlers() -> dict[str, Handler]:
    return {"swarm_board": _handle_swarm_board}
