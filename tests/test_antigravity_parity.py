"""Tests for git_worktree, autopilot_run, wake_gemini scheduling, and dual_pipeline."""

from __future__ import annotations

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
from gwb.tools.dispatcher import Dispatcher, HANDLERS, ToolError
from gwb.tools import dual_pipeline_tools, schedule_tools


def _make_ctx(ws, tmp_path, *, emergency_readonly: bool = False) -> AppContext:
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            emergency_readonly=emergency_readonly,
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


async def test_git_worktree_lifecycle_and_validation(ws, tmp_path):
    repo = ws / "repo1"
    _init_git_repo(repo)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    blocks, err = await disp.call("git_worktree", {"Action": "create", "RepoPath": str(repo), "Name": "../bad"})
    assert err
    assert "Name must match" in blocks[0]["text"]

    blocks, err = await disp.call("git_worktree", {"Action": "create", "RepoPath": str(repo), "Name": "feat-a"})
    assert not err
    wt_dir = repo / ".gwb-worktrees" / "feat-a"
    assert wt_dir.is_dir()
    assert ".gwb-worktrees/" in (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")

    (wt_dir / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    blocks, err = await disp.call("git_worktree", {"Action": "diff", "RepoPath": str(repo), "Name": "feat-a"})
    assert not err
    assert "VALUE = 2" in blocks[0]["text"]

    blocks, err = await disp.call("git_worktree", {"Action": "merge", "RepoPath": str(repo), "Name": "feat-a"})
    assert not err
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert not wt_dir.exists()

    blocks, err = await disp.call("git_worktree", {"Action": "create", "RepoPath": str(repo), "Name": "feat-b"})
    assert not err
    blocks, err = await disp.call("git_worktree", {"Action": "discard", "RepoPath": str(repo), "Name": "feat-b"})
    assert not err
    assert not (repo / ".gwb-worktrees" / "feat-b").exists()


async def test_autopilot_run_batch_prev_and_guards(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "gwb_cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # Disallow recursive autopilot_run
    blocks, err = await disp.call(
        "autopilot_run",
        {"Action": "run", "Steps": [{"Tool": "autopilot_run", "Args": {}}]},
    )
    assert err
    assert "not allowed" in blocks[0]["text"]

    # Batch write -> read -> write with {{prev}}
    target1 = ws / "a.txt"
    target2 = ws / "b.txt"
    blocks, err = await disp.call(
        "autopilot_run",
        {
            "Action": "run",
            "NotifyOnDone": False,
            "Steps": [
                {"Tool": "write_file", "Args": {"Path": str(target1), "Content": "hello autopilot", "Overwrite": True}},
                {"Tool": "read_file", "Args": {"Path": str(target1)}},
                {"Tool": "write_file", "Args": {"Path": str(target2), "Content": "COPY:{{prev}}", "Overwrite": True}},
            ],
        },
    )
    assert not err
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "completed"
    assert data["completedSteps"] == 3
    assert "hello autopilot" in target2.read_text(encoding="utf-8")

    # Query status
    blocks, err = await disp.call("autopilot_run", {"Action": "status", "RunId": data["runId"]})
    assert not err
    assert json.loads(blocks[0]["text"])["runId"] == data["runId"]


async def test_schedule_wake_gemini_guards_and_config(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "gwb_cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    blocks, err = await disp.call(
        "schedule_task",
        {
            "Action": "create_wake_gemini",
            "Name": "too-fast",
            "Prompt": "hi",
            "Schedule": "MINUTE",
        },
    )
    assert err
    assert "MINUTE" in blocks[0]["text"]

    full_name, wake_cmd = schedule_tools._save_wake_job_config(
        {
            "Name": "morning",
            "Prompt": "Summarize status",
            "Schedule": "DAILY",
            "StartTime": "09:00",
            "ContextCommand": "echo ok",
        }
    )
    assert full_name == "gwb-job-morning"
    assert "wake_gemini" in wake_cmd
    cfg_file = tmp_path / "gwb_cfg" / "wake-jobs" / "morning.json"
    assert cfg_file.is_file()
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["prompt"] == "Summarize status"


def test_dual_pipeline_extract_steps_json():
    fenced = 'Here is the plan:\n```json\n{"summary": "ok", "done": true, "steps": [{"Tool": "list_dir", "Args": {"Path": "."}}]}\n```'
    parsed = dual_pipeline_tools._extract_steps_json(fenced)
    assert parsed["done"] is True
    assert len(parsed["steps"]) == 1

    bare = 'Result: {"summary": "s", "done": false, "steps": []}'
    assert dual_pipeline_tools._extract_steps_json(bare)["done"] is False

    with pytest.raises(ToolError):
        dual_pipeline_tools._extract_steps_json("no json here")


async def test_dual_pipeline_limits_and_current_plan_e2e(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "gwb_cfg"))
    repo = ws / "repo_dp"
    _init_git_repo(repo)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    blocks, err = await disp.call(
        "dual_pipeline",
        {
            "Action": "start",
            "RepoPath": str(repo),
            "TaskName": "t1",
            "Goal": "test",
            "MaxRounds": 6,
            "Background": False,
        },
    )
    assert err
    assert "5" in blocks[0]["text"]

    blocks, err = await disp.call(
        "dual_pipeline",
        {
            "Action": "start",
            "RepoPath": str(repo),
            "TaskName": "t2",
            "Goal": "test",
            "MinIntervalSec": 5,
            "Background": False,
        },
    )
    assert err
    assert "10" in blocks[0]["text"]

    # Real current_plan execution in isolated worktree + verification command
    blocks, err = await disp.call(
        "dual_pipeline",
        {
            "Action": "start",
            "RepoPath": str(repo),
            "TaskName": "feat-dp",
            "Goal": "Update app.py to VALUE = 42",
            "ExecutorMode": "current_plan",
            "InitialSteps": [
                {
                    "Tool": "write_file",
                    "Args": {"Path": "app.py", "Content": "VALUE = 42\n", "Overwrite": True},
                    "Label": "update app.py",
                }
            ],
            "VerifyCommand": "python -c \"import app; assert app.VALUE == 42\"",
            "Background": False,
        },
    )
    assert not err
    res = json.loads(blocks[0]["text"])
    assert res["status"] == "completed"
    assert res["rounds"][0]["verifyOk"] is True
    # Main repo still untouched until merge
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Merge via dual_pipeline
    blocks, err = await disp.call("dual_pipeline", {"Action": "merge", "PipelineId": res["pipelineId"]})
    assert not err
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"


async def test_dual_pipeline_mock_new_gemini_tab_iteration(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "gwb_cfg"))
    repo = ws / "repo_mock"
    _init_git_repo(repo)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    async def _fake_run_parallel(args, cdp_url, launch_edge):
        return [
            {
                "type": "text",
                "text": (
                    "### [Executor-mock] (Tab #0 | https://gemini.google.com/app)\n"
                    '```json\n{"summary": "first try", "done": false, "steps": [{"Tool": "write_file", "Args": {"Path": "app.py", "Content": "VALUE = 99\\n", "Overwrite": true}}]}\n```'
                ),
            }
        ]

    async def _fake_followup(args, cdp_url, launch_edge):
        return [
            {
                "type": "text",
                "text": (
                    '```json\n{"summary": "fixed", "done": true, "steps": [{"Tool": "write_file", "Args": {"Path": "app.py", "Content": "VALUE = 100\\n", "Overwrite": true}}]}\n```'
                ),
            }
        ]

    monkeypatch.setattr(dual_pipeline_tools.gemini_web_tools, "_handle_run_parallel", _fake_run_parallel)
    monkeypatch.setattr(dual_pipeline_tools.gemini_web_tools, "_handle_followup", _fake_followup)

    async def _fast_sleep(_s):
        return None

    monkeypatch.setattr(dual_pipeline_tools.asyncio, "sleep", _fast_sleep)

    blocks, err = await disp.call(
        "dual_pipeline",
        {
            "Action": "start",
            "RepoPath": str(repo),
            "TaskName": "iter-dp",
            "Goal": "Set VALUE = 100",
            "ExecutorMode": "new_gemini_tab",
            "VerifyCommand": "python -c \"import app; assert app.VALUE == 100\"",
            "MaxRounds": 3,
            "MinIntervalSec": 10,
            "Background": False,
        },
    )
    assert not err
    res = json.loads(blocks[0]["text"])
    assert res["status"] == "completed"
    assert len(res["rounds"]) == 2
    assert res["rounds"][0]["verifyOk"] is False
    assert res["rounds"][1]["verifyOk"] is True
