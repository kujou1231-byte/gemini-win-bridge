"""Tests for breakthrough tools (goal_loop, task_watcher, swarm_board) and 5 Antigravity-parity enhancements."""

from __future__ import annotations

import json
import subprocess
import shutil
from pathlib import Path

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.files.read import read_file
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS
from gwb.tools import (
    autopilot_tools,
    gemini_web_tools,
    goal_loop_tools,
    swarm_board_tools,
    watcher_tools,
)


def _make_ctx(ws, tmp_path, *, emergency_readonly: bool = False) -> AppContext:
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            permission_mode="auto",
            emergency_readonly=emergency_readonly,
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )


async def test_goal_loop_cooldown_guard_and_check_success(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # Cooldown < 40 must be rejected (doubled floor)
    blocks, err = await disp.call(
        "goal_loop",
        {"Action": "start", "Name": "g1", "Goal": "pass", "CooldownSec": 25},
    )
    assert err
    assert "40" in blocks[0]["text"]

    # Local check passes immediately -> completed without touching browser
    blocks, err = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "g-pass",
            "Goal": "verify echo",
            "Workdir": str(ws),
            "CheckCommand": "echo GOAL_DONE",
            "SuccessPattern": "GOAL_DONE",
            "Background": False,
        },
    )
    assert not err, blocks[0]["text"]
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "completed"
    assert len(data["rounds"]) == 1


async def test_goal_loop_refresh_and_stagnation_fuse(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    calls = []

    async def fake_send(prompt, **kwargs):
        calls.append({"prompt": prompt, "chat_id": kwargs.get("chat_id"), "role": kwargs.get("role")})
        return {"chatId": f"cid_{len(calls)}", "url": "https://gemini.google.com/app/cid", "title": "", "reply": "same reply", "deleted": False}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send)
    monkeypatch.setattr(goal_loop_tools.asyncio, "sleep", lambda _s: _noop_coro())

    blocks, err = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "g-stag",
            "Goal": "never finishes",
            "CooldownSec": 40,
            "MaxRounds": 5,
            "RefreshEveryRounds": 2,
            "StagnationLimit": 2,
            "Background": False,
        },
    )
    assert not err, blocks[0]["text"]
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "stagnated"
    assert len(calls) == 3
    # Round 1 creates chat cid_1; Round 2 reuses cid_1; Round 3 refreshes (chat_id=None)
    assert calls[0]["chat_id"] is None
    assert calls[1]["chat_id"] == "cid_1"
    assert calls[2]["chat_id"] is None


async def _noop_coro():
    return None


async def test_task_watcher_file_watch_and_push_main_chat(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    pushed = []

    async def fake_send(prompt, **kwargs):
        pushed.append({"prompt": prompt, "chat_id": kwargs.get("chat_id"), "delete_after": kwargs.get("delete_after")})
        return {"chatId": kwargs.get("chat_id") or "sub1", "url": "u", "title": "", "reply": "summary", "deleted": bool(kwargs.get("delete_after"))}

    async def fake_enqueue(chat_id, sender, body, **kwargs):
        pushed.append(
            {
                "prompt": body,
                "chat_id": chat_id,
                "sender": sender,
                "delete_after": False,
                "enable_mcp": kwargs.get("enable_mcp"),
            }
        )
        return {"chatId": chat_id, "url": "u", "coalescedCount": 1, "skippedAlreadyFlushed": False, "reply": "ok"}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_enqueue)
    watch_dir = ws / "watched"
    watch_dir.mkdir()

    blocks, err = await disp.call(
        "task_watcher",
        {
            "Action": "watch",
            "Name": "fw",
            "TargetType": "file_watch",
            "WatchPath": str(watch_dir),
            "CallbackMode": "subchat_then_main",
            "MainChatId": "main123456",
            "PollIntervalSec": 2,
            "Background": True,
        },
    )
    assert not err, blocks[0]["text"]
    wid = json.loads(blocks[0]["text"])["watcherId"]

    # Trigger file creation
    (watch_dir / "new.txt").write_text("hello", encoding="utf-8")
    for _ in range(25):
        await __import__("asyncio").sleep(0.2)
        st_blocks, _ = await disp.call("task_watcher", {"Action": "status", "WatcherId": wid})
        st = json.loads(st_blocks[0]["text"])
        if st["status"] != "watching":
            break
    assert st["status"] == "triggered"
    assert st["payload"]["outcome"] == "file_changed"
    assert len(pushed) == 2
    assert pushed[0]["delete_after"] is True
    assert pushed[1]["chat_id"] == "main123456"
    assert pushed[1]["enable_mcp"] is True


async def test_swarm_board_mentions_delta_and_consensus(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # Doubled interval floor (< 30 must fail)
    blocks, err = await disp.call(
        "swarm_board",
        {
            "Action": "create",
            "SwarmId": "swbad",
            "Goal": "test",
            "Members": [{"Name": "arch"}, {"Name": "rev"}],
            "MinIntervalSec": 20,
        },
    )
    assert err
    assert "30" in blocks[0]["text"]

    # Valid creation
    blocks, err = await disp.call(
        "swarm_board",
        {
            "Action": "create",
            "SwarmId": "sw1",
            "Goal": "Design cache",
            "WorkDir": str(ws),
            "Members": [{"Name": "arch", "Role": "Architect", "UseMcp": True}, {"Name": "rev", "Role": "Reviewer"}],
            "Message": "@arch please propose design (do not @arch yourself)",
            "MainChatId": "main_sw",
            "MinIntervalSec": 30,
        },
    )
    assert not err, blocks[0]["text"]

    seen_prompts = []
    seen_mcp = []
    main_pushes = []

    async def fake_send(prompt, **kwargs):
        seen_prompts.append(prompt)
        seen_mcp.append(bool(kwargs.get("enable_mcp")))
        if len(seen_prompts) == 1:
            return {"chatId": "c_arch", "url": "u1", "title": "", "reply": "Use Redis. @rev please review @arch", "deleted": False}
        return {"chatId": "c_rev", "url": "u2", "title": "", "reply": "Looks solid. [CONSENSUS] @coordinator", "deleted": False}

    async def fake_enqueue_main(chat_id, sender, body, **kwargs):
        main_pushes.append({"chat_id": chat_id, "sender": sender, "enable_mcp": kwargs.get("enable_mcp")})
        return {"chatId": chat_id, "coalescedCount": 1}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_enqueue_main)
    monkeypatch.setattr(swarm_board_tools.asyncio, "sleep", lambda _s: _noop_coro())

    blocks, err = await disp.call("swarm_board", {"Action": "run", "SwarmId": "sw1", "Background": False})
    assert not err, blocks[0]["text"]
    res = json.loads(blocks[0]["text"])
    assert res["status"] == "consensus"
    assert res["turns"] == 2
    assert seen_mcp == [True, False]
    assert len(main_pushes) == 1
    assert main_pushes[0]["chat_id"] == "main_sw"
    assert main_pushes[0]["enable_mcp"] is True
    assert (ws / ".gwb-swarm" / "sw1" / "board.md").is_file()
    assert "Use Redis" in (ws / ".gwb-swarm" / "sw1" / "board.md").read_text(encoding="utf-8")


async def test_workspace_checkpoint_and_memory_cross_search(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    proj = ws / "plain_dir"
    proj.mkdir()
    (proj / "a.txt").write_text("v1", encoding="utf-8")

    b, err = await disp.call("workspace_checkpoint", {"Action": "create", "Path": str(proj), "Name": "snap1"})
    assert not err, b[0]["text"]

    (proj / "a.txt").write_text("v2", encoding="utf-8")
    (proj / "extra.txt").write_text("extra", encoding="utf-8")

    b, err = await disp.call("workspace_checkpoint", {"Action": "diff", "Path": str(proj), "Name": "snap1"})
    assert not err
    diff = json.loads(b[0]["text"])
    assert diff["modified"] == ["a.txt"]
    assert diff["added"] == ["extra.txt"]

    b, err = await disp.call("workspace_checkpoint", {"Action": "restore", "Path": str(proj), "Name": "snap1"})
    assert not err
    assert (proj / "a.txt").read_text(encoding="utf-8") == "v1"
    assert not (proj / "extra.txt").exists()

    # Cross-project memory_read search
    await disp.call("memory_update", {"Workspace": str(ws), "Section": "已定决策", "Content": "unique_token_xyz_999"})
    b, err = await disp.call("memory_read", {"Query": "unique_token_xyz_999", "SearchScope": "memory"})
    assert not err
    sr = json.loads(b[0]["text"])
    assert sr["count"] >= 1


def test_read_file_video_frames(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    vid = tmp_path / "sample.mp4"
    proc = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=2.5", "-pix_fmt", "yuv420p", str(vid)],
        capture_output=True,
        timeout=20,
    )
    assert proc.returncode == 0
    blocks = read_file(str(vid))
    assert blocks[0]["type"] == "text"
    assert "video file" in blocks[0]["text"]
    images = [b for b in blocks if b.get("type") == "image"]
    assert len(images) == 4


async def test_autopilot_waits_long_command_and_persist_false(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _make_ctx(ws, tmp_path)
    steps = autopilot_tools.validate_steps(
        [
            {
                "Tool": "run_command",
                "Args": {
                    "CommandLine": "python -c \"import time; time.sleep(1.3); exit(2)\"",
                    "toolSummary": "long fail",
                },
                "Label": "wait-fail",
            }
        ]
    )
    res = await autopilot_tools.execute_steps(
        ctx,
        steps,
        workdir=str(ws),
        stop_on_error=True,
        notify_on_done=False,
        persist=False,
    )
    assert res["status"] == "failed"
    assert res["results"][0]["ok"] is False
    assert not list((tmp_path / "cfg" / "autopilot").glob("*.json"))


async def test_schedule_task_enforces_command_approval(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            permission_mode="default",
            skip_command_approval=False,
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )
    disp = Dispatcher(ctx, HANDLERS)
    blocks, err = await disp.call(
        "schedule_task",
        {
            "Action": "create",
            "Name": "danger_job",
            "Schedule": "ONCE",
            "StartTime": "23:59",
            "Command": "Remove-Item -Recurse -Force C:\\Windows\\System32",
        },
    )
    assert err
    assert "http://127.0.0.1:7676/web" in blocks[0]["text"]


async def test_workspace_checkpoint_skips_junction_and_siblings(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    proj = ws / "proj"
    sibling = ws / "proj2"
    proj.mkdir()
    sibling.mkdir()
    (proj / "keep.txt").write_text("v1", encoding="utf-8")
    (sibling / "secret.txt").write_text("untouched", encoding="utf-8")
    junc = proj / "link_to_sib"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc), str(sibling)],
        capture_output=True,
    )
    if proc.returncode != 0:
        pytest.skip("junction creation unavailable")
    b, err = await disp.call(
        "workspace_checkpoint", {"Action": "create", "Path": str(proj), "Name": "junc1"}
    )
    assert not err, b[0]["text"]
    diff_b, err = await disp.call(
        "workspace_checkpoint", {"Action": "diff", "Path": str(proj), "Name": "junc1"}
    )
    assert not err
    diff = json.loads(diff_b[0]["text"])
    assert diff["clean"] is True
    assert (sibling / "secret.txt").read_text(encoding="utf-8") == "untouched"


def test_dual_pipeline_extract_unknown_chat_id_and_nested_fences():
    from gwb.tools import dual_pipeline_tools

    assert dual_pipeline_tools._extract_chat_id("### [Agent] (ChatId: unknown | Tab #0 | https://gemini.google.com/app)") is None
    assert dual_pipeline_tools._extract_chat_id("### [Agent] (ChatId: abc12345 | Tab #0)") == "abc12345"

    reply = (
        "Here is the plan:\n```json\n"
        '{"summary": "write doc", "done": true, "steps": [{"Tool": "write_file", "Args": '
        '{"Path": "a.md", "Content": "Example:\\n```bash\\necho hi\\n```\\n}\\n"}, "Label": "w"}]}\n'
        "```"
    )
    parsed = dual_pipeline_tools._extract_steps_json(reply)
    assert parsed["done"] is True
    assert len(parsed["steps"]) == 1
    assert parsed["steps"][0]["Tool"] == "write_file"


async def test_git_worktree_blocks_dirty_staged_merge_and_reuses_orphan_branch(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = ws / "wt_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Create orphan branch gwb/feat1
    subprocess.run(["git", "branch", "gwb/feat1"], cwd=repo, check=True, capture_output=True)

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    b, err = await disp.call("git_worktree", {"Action": "create", "RepoPath": str(repo), "Name": "feat1"})
    assert not err, b[0]["text"]

    # Stage unrelated change in main repo -> merge must refuse
    (repo / "dirty.txt").write_text("staged\n", encoding="utf-8")
    subprocess.run(["git", "add", "dirty.txt"], cwd=repo, check=True, capture_output=True)
    b2, err2 = await disp.call("git_worktree", {"Action": "merge", "RepoPath": str(repo), "Name": "feat1"})
    assert err2
    assert "staged changes" in b2[0]["text"].lower()


async def test_task_watcher_missing_command_task_returns_immediately(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "task_watcher",
        {
            "Action": "watch",
            "TargetType": "command_task",
            "TargetId": "t-does-not-exist",
            "CallbackMode": "toast_only",
            "Background": False,
        },
    )
    assert not err, blocks[0]["text"]
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "triggered"
    assert data["payload"]["outcome"] == "missing"


async def test_goal_loop_rechecks_after_last_round_web_reply(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    flag = ws / "fixed.txt"

    async def fake_send(_prompt, **_kwargs):
        flag.write_text("ok", encoding="utf-8")
        return {"chatId": "c_fix", "url": "u", "title": "", "reply": "fixed it", "deleted": False}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send)
    blocks, err = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "recheck1",
            "Goal": "create fixed.txt",
            "Workdir": str(ws),
            "CheckCommand": "python -c \"import pathlib,sys; sys.exit(0 if pathlib.Path('fixed.txt').exists() else 1)\"",
            "MaxRounds": 1,
            "Background": False,
        },
    )
    assert not err, blocks[0]["text"]
    res = json.loads(blocks[0]["text"])
    assert res["status"] == "completed"
    assert res["rounds"][0]["checkOk"] is True


async def test_autopilot_cancel_terminates_running_subprocess(ws, tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _make_ctx(ws, tmp_path)
    steps = autopilot_tools.validate_steps(
        [
            {
                "Tool": "run_command",
                "Args": {"CommandLine": "python -c \"import time; time.sleep(30)\"", "toolSummary": "sleep"},
                "Label": "sleep",
            }
        ]
    )
    cancel_ev = asyncio.Event()

    async def _cancel_soon():
        await asyncio.sleep(1.5)
        cancel_ev.set()

    t = asyncio.create_task(_cancel_soon())
    res = await autopilot_tools.execute_steps(
        ctx, steps, workdir=str(ws), notify_on_done=False, cancel_event=cancel_ev, persist=False
    )
    await t
    assert res["status"] == "cancelled"
    assert all(task.status != "running" for task in ctx.session().tasks.all())
