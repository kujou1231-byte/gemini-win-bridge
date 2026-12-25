"""Regression tests for migrating orchestration tools to default ego-browser TaskSpaces."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools import (
    browser_tools,
    dual_pipeline_tools,
    gemini_web_tools,
    goal_loop_tools,
    schedule_tools,
    swarm_board_tools,
    watcher_tools,
)
from gwb.tools.dispatcher import Dispatcher, HANDLERS


def _make_ctx(ws, tmp_path) -> AppContext:
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            permission_mode="auto",
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


async def test_gemini_web_agents_defaults_to_ego_and_explicit_cdp_falls_back(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "is_cdp_port_open", lambda _u, timeout_s=0.25: False)
    browser_tools.reset_cdp_probe_cache()

    ego_calls: list[dict] = []

    async def fake_run_ego(js_body, payload, timeout_s=90):
        ego_calls.append({"js": js_body, "payload": payload})
        if "egoSpaces" in js_body:
            return {
                "ok": True,
                "egoSpaces": [{"name": "gwb-browser", "ownership": "agent"}],
                "spaceExists": True,
                "spaceOwnership": "agent",
                "openTabs": [{"tabIndex": 0, "url": "https://gemini.google.com/app/cid123456", "chatId": "cid123456"}],
                "sidebarChats": [],
            }
        if "inputFound" in js_body:
            return {
                "ok": True,
                "spaceName": payload["spaceName"],
                "url": "https://gemini.google.com/app",
                "issue": None,
                "inputFound": True,
                "sendFound": True,
                "tabs": [{"index": 0, "title": "Gemini", "url": "https://gemini.google.com/app", "openedBy": "agent", "active": True}],
                "shotSaved": False,
            }
        if "results" in js_body and "createdPages" in js_body:
            return {
                "ok": True,
                "results": [
                    {
                        "role": t["role"],
                        "issue": None,
                        "reply": f"reply-{t['role']}",
                        "chatId": f"cid_{i}_123456",
                        "url": f"https://gemini.google.com/app/cid_{i}_123456",
                        "title": t["childTitle"],
                        "deleted": False,
                        "tabIndex": i,
                    }
                    for i, t in enumerate(payload["tasks"])
                ],
            }
        if "closedExtraTabs" in js_body and "remainingTabs" in js_body:
            return {
                "ok": True,
                "closedExtraTabs": 1,
                "remainingTabs": 1,
                "deletedChatIds": [],
                "failedChatIds": [],
                "finished": False,
                "spaceExisted": True,
            }
        if "closedExtraTabs" in js_body:
            return {
                "ok": True,
                "issue": None,
                "url": "https://gemini.google.com/app/cid123456",
                "chatId": "cid123456",
                "closedExtraTabs": 0,
                "spaceName": payload["spaceName"],
            }
        if "mainPrefix" in js_body:
            return {"ok": True, "chatId": payload["chatId"], "title": "【主对话】Test", "url": "https://gemini.google.com/app/cid123456"}
        return {
            "ok": True,
            "issue": None,
            "chatId": payload.get("chatId") or "cid_single_123",
            "url": "https://gemini.google.com/app/cid_single_123",
            "title": "child",
            "reply": "ego-ok",
            "deleted": False,
            "sentOnly": not payload.get("waitReply", True),
        }

    monkeypatch.setattr(browser_tools, "_run_ego_script", fake_run_ego)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # inspect
    b, err = await disp.call("gemini_web_agents", {"Action": "inspect"})
    assert not err, b
    assert "Backend: ego-browser" in b[0]["text"]
    assert "cdp_unavailable" not in b[0]["text"]

    # list_sessions
    b, err = await disp.call("gemini_web_agents", {"Action": "list_sessions"})
    assert not err, b
    assert json.loads(b[0]["text"])["backend"] == "ego-browser"

    # run_parallel (1 task)
    b, err = await disp.call("gemini_web_agents", {"Action": "run_parallel", "Tasks": [{"Role": "R1", "Prompt": "hi"}]})
    assert not err, b
    assert "ego-ok" in b[0]["text"]
    assert "Space: gwb-browser" in b[0]["text"]

    # run_parallel (2 tasks)
    b, err = await disp.call(
        "gemini_web_agents",
        {"Action": "run_parallel", "SpaceName": "multi-space", "Tasks": [{"Role": "A", "Prompt": "p1"}, {"Role": "B", "Prompt": "p2"}]},
    )
    assert not err, b
    assert "reply-A" in b[0]["text"] and "reply-B" in b[0]["text"]
    assert ego_calls[-1]["payload"]["spaceName"] == "multi-space"

    # followup
    b, err = await disp.call("gemini_web_agents", {"Action": "followup", "ChatId": "cid123456", "Prompt": "more"})
    assert not err, b
    assert "ego-ok" in b[0]["text"]

    # switch
    b, err = await disp.call("gemini_web_agents", {"Action": "switch", "ChatId": "cid123456"})
    assert not err, b
    assert json.loads(b[0]["text"])["backend"] == "ego-browser"

    # cleanup
    b, err = await disp.call("gemini_web_agents", {"Action": "cleanup", "CloseExtraTabs": True})
    assert not err, b
    assert json.loads(b[0]["text"])["backend"] == "ego-browser"

    # tag_main
    b, err = await disp.call("gemini_web_agents", {"Action": "tag_main", "ChatId": "cid123456"})
    assert not err, b
    assert json.loads(b[0]["text"])["backend"] == "ego-browser"

    # auto_continue
    b, err = await disp.call("gemini_web_agents", {"Action": "auto_continue", "ChatId": "cid123456", "DelaySec": 1})
    assert not err, b
    assert json.loads(b[0]["text"])["backend"] == "ego-browser"

    # Explicit CdpUrl falls back to Edge CDP and reports cdp_unavailable when port 9222 is closed
    b_cdp, err_cdp = await disp.call(
        "gemini_web_agents",
        {"Action": "inspect", "CdpUrl": "http://127.0.0.1:9222"},
    )
    assert err_cdp
    assert "cdp_unavailable" in b_cdp[0]["text"]
    browser_tools.reset_cdp_probe_cache()


async def test_swarm_board_defaults_to_ego_and_run_step_persist_overrides(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "is_cdp_port_open", lambda _u, timeout_s=0.25: False)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # create -> post -> status defaults to empty cdpUrl & gwb-swarm-<id>
    b, err = await disp.call(
        "swarm_board",
        {
            "Action": "create",
            "SwarmId": "ego_sw1",
            "Goal": "Test ego swarm",
            "WorkDir": str(ws),
            "Members": [{"Name": "arch"}, {"Name": "rev"}],
        },
    )
    assert not err, b
    created = json.loads(b[0]["text"])
    assert created["cdpUrl"] == ""
    assert created["spaceName"] == "gwb-swarm-ego_sw1"
    assert created["launchEdge"] is False

    b_post, err_post = await disp.call(
        "swarm_board",
        {"Action": "post", "SwarmId": "ego_sw1", "Message": "@arch start"},
    )
    assert not err_post, b_post

    b_status, err_status = await disp.call("swarm_board", {"Action": "status", "SwarmId": "ego_sw1"})
    assert not err_status, b_status
    st_json = json.loads(b_status[0]["text"])
    assert st_json["cdpUrl"] == ""
    assert st_json["spaceName"] == "gwb-swarm-ego_sw1"

    captured_calls: list[dict] = []

    async def fake_send(prompt, **kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            return {"chatId": "c1", "url": "u1", "title": "", "reply": "proposal @rev", "deleted": False}
        return {"chatId": "c2", "url": "u2", "title": "", "reply": "done [CONSENSUS]", "deleted": False}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send)
    monkeypatch.setattr(swarm_board_tools.asyncio, "sleep", lambda _s: asyncio.sleep(0))

    # Action=run overrides LaunchEdge / SpaceName / CdpUrl and persists to roster.json
    b_run, err_run = await disp.call(
        "swarm_board",
        {
            "Action": "run",
            "SwarmId": "ego_sw1",
            "LaunchEdge": True,
            "SpaceName": "custom-swarm-space",
            "CdpUrl": "http://127.0.0.1:9225",
            "Background": False,
        },
    )
    assert not err_run, b_run
    run_res = json.loads(b_run[0]["text"])
    assert run_res["launchEdge"] is True
    assert run_res["spaceName"] == "custom-swarm-space"
    assert run_res["cdpUrl"] == "http://127.0.0.1:9225"
    assert captured_calls[0]["space_name"] == "custom-swarm-space"
    assert captured_calls[0]["cdp_url"] == "http://127.0.0.1:9225"
    assert captured_calls[0]["launch_edge"] is True

    roster = json.loads((ws / ".gwb-swarm" / "ego_sw1" / "roster.json").read_text(encoding="utf-8"))
    assert roster["launchEdge"] is True
    assert roster["spaceName"] == "custom-swarm-space"
    assert roster["cdpUrl"] == "http://127.0.0.1:9225"

    # Action=step can switch back to ego mode (CdpUrl="") and persist
    await disp.call("swarm_board", {"Action": "post", "SwarmId": "ego_sw1", "Message": "@arch recheck"})
    b_step, err_step = await disp.call(
        "swarm_board",
        {
            "Action": "step",
            "SwarmId": "ego_sw1",
            "CdpUrl": "",
            "LaunchEdge": False,
            "SpaceName": "back-to-ego",
        },
    )
    assert not err_step, b_step
    assert captured_calls[-1]["cdp_url"] == ""
    assert captured_calls[-1]["launch_edge"] is False
    assert captured_calls[-1]["space_name"] == "back-to-ego"
    roster2 = json.loads((ws / ".gwb-swarm" / "ego_sw1" / "roster.json").read_text(encoding="utf-8"))
    assert roster2["cdpUrl"] == ""
    assert roster2["launchEdge"] is False
    assert roster2["spaceName"] == "back-to-ego"


async def test_other_orchestration_tools_default_to_ego_space_and_empty_cdp(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "is_cdp_port_open", lambda _u, timeout_s=0.25: False)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # schedule_task create_wake_gemini config
    full_name, _ = schedule_tools._save_wake_job_config(
        {"Name": "ego-wake", "Prompt": "hello", "Schedule": "DAILY", "StartTime": "09:00"}
    )
    assert full_name == "gwb-job-ego-wake"
    wake_cfg = json.loads((tmp_path / "cfg" / "wake-jobs" / "ego-wake.json").read_text(encoding="utf-8"))
    assert wake_cfg["cdpUrl"] == ""
    assert wake_cfg["spaceName"] is None

    # dual_pipeline start -> passes SpaceName and empty cdp_url
    repo = ws / "dp_repo"
    _init_git_repo(repo)
    seen_dp: list[tuple[dict, str, bool]] = []

    async def fake_dp_parallel(args, cdp_url, launch_edge):
        seen_dp.append((args, cdp_url, launch_edge))
        return [
            {
                "type": "text",
                "text": (
                    "### [Executor] (ChatId: dpchat123 | Tab #0)\n"
                    '```json\n{"summary": "done", "done": true, "steps": [{"Tool": "write_file", "Args": {"Path": "app.py", "Content": "VALUE = 7\\n", "Overwrite": true}}]}\n```'
                ),
            }
        ]

    monkeypatch.setattr(dual_pipeline_tools.gemini_web_tools, "_handle_run_parallel", fake_dp_parallel)
    b_dp, err_dp = await disp.call(
        "dual_pipeline",
        {
            "Action": "start",
            "RepoPath": str(repo),
            "TaskName": "dp-ego",
            "Goal": "set VALUE = 7",
            "ExecutorMode": "new_gemini_tab",
            "SpaceName": "dp-space",
            "Background": False,
        },
    )
    assert not err_dp, b_dp
    dp_res = json.loads(b_dp[0]["text"])
    assert dp_res["cdpUrl"] == ""
    assert dp_res["spaceName"] == "dp-space"
    assert seen_dp[0][1] == ""
    assert seen_dp[0][0]["SpaceName"] == "dp-space"

    # goal_loop start -> passes empty cdp_url and SpaceName
    seen_gl: list[dict] = []

    async def fake_gl_send(prompt, **kwargs):
        seen_gl.append(kwargs)
        return {"chatId": "gl1", "url": "u", "title": "", "reply": "DONE_TOKEN", "deleted": False}

    monkeypatch.setattr(goal_loop_tools.gemini_web_tools, "send_and_collect_on_chat", fake_gl_send)
    b_gl, err_gl = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "gl-ego",
            "Goal": "emit DONE_TOKEN",
            "SuccessPattern": "DONE_TOKEN",
            "SpaceName": "gl-space",
            "MaxRounds": 1,
            "Background": False,
        },
    )
    assert not err_gl, b_gl
    assert seen_gl[0]["cdp_url"] == ""
    assert seen_gl[0]["space_name"] == "gl-space"

    # task_watcher watch -> persists empty cdpUrl and SpaceName, passes to callback
    seen_wt: list[dict] = []

    async def fake_wt_enqueue(chat_id, sender, body, **kwargs):
        seen_wt.append(kwargs)
        return {"chatId": chat_id, "coalescedCount": 1}

    monkeypatch.setattr(watcher_tools.gemini_web_tools, "enqueue_and_flush_main_chat", fake_wt_enqueue)
    b_wt, err_wt = await disp.call(
        "task_watcher",
        {
            "Action": "watch",
            "Name": "wt-ego",
            "TargetType": "command_task",
            "TargetId": "missing-id",
            "CallbackMode": "push_main_chat",
            "MainChatId": "main_wt_1",
            "SpaceName": "wt-space",
            "Background": False,
        },
    )
    assert not err_wt, b_wt
    wt_res = json.loads(b_wt[0]["text"])
    assert wt_res["cdpUrl"] == ""
    assert wt_res["spaceName"] == "wt-space"
    assert seen_wt[0]["cdp_url"] == ""
    assert seen_wt[0]["space_name"] == "wt-space"


def test_ego_send_fail_fast_and_no_editor_innerhtml():
    root = Path(__file__).resolve().parent.parent
    ego_src = (root / "src" / "gwb" / "tools" / "gemini_ego_backend.py").read_text(encoding="utf-8")
    assert 'press("Control+Enter")' in ego_src
    assert ego_src.count("!sent.submitted") >= 3
    assert "!item.sent.submitted" in ego_src

    for rel in ("src/gwb/tools/gemini_web_tools.py", "src/gwb/tools/wake_gemini.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "el.innerHTML =" not in src, f"Unexpected el.innerHTML assignment left in {rel}"
