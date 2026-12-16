"""Tests for unified CDP browser FIFO queue and multi-bucket autopilot auto-continue."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.server.http_app import build_http_app
from gwb.tools import browser_tools, command_tools
from gwb.tools.dispatcher import Dispatcher, text


def _make_ctx(workspaces: list[Path], tmp_path: Path) -> AppContext:
    roots = [str(w) for w in workspaces]
    cfg = Config(
        workspace=roots,
        connect="local",
        listen_port=7676,
        language="zh",
        auto_continue_on_turn_limit=True,
        skip_command_approval=True,
        permission_mode="auto",
    )
    return AppContext(
        config=cfg,
        guard=PathGuard(roots, [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )


async def test_cdp_lease_fifo_and_ttl_expiry():
    order: list[str] = []
    l1 = await browser_tools.acquire_cdp_lease(owner="job-a", ttl_s=10.0, wait_timeout_s=2.0)
    assert l1["ok"] is True
    assert browser_tools.CDP_PAGE_LOCK.locked() is True
    st = browser_tools.cdp_queue_status()
    assert st["locked"] is True
    assert st["lease"]["owner"] == "job-a"

    async def _waiter_b():
        l2 = await browser_tools.acquire_cdp_lease(owner="job-b", ttl_s=0.12, wait_timeout_s=2.0)
        order.append("b-acquired")
        return l2

    t_b = asyncio.create_task(_waiter_b())
    await asyncio.sleep(0.05)
    assert order == []
    assert browser_tools.cdp_queue_status()["waiting"] == 1

    rel = await browser_tools.release_cdp_lease(l1["ticket"])
    assert rel["released"] is True
    l2 = await t_b
    assert l2["owner"] == "job-b"
    assert order == ["b-acquired"]

    # TTL auto-expires without manual release (prevents deadlock when external script crashes).
    await asyncio.sleep(0.25)
    assert browser_tools.CDP_PAGE_LOCK.locked() is False
    assert browser_tools.cdp_queue_status()["lease"] is None


async def test_cdp_lease_wait_timeout_cleans_up():
    l1 = await browser_tools.acquire_cdp_lease(owner="holder", ttl_s=10.0, wait_timeout_s=2.0)
    try:
        with pytest.raises(TimeoutError, match="cdp_queue_timeout"):
            await browser_tools.acquire_cdp_lease(owner="impatient", ttl_s=5.0, wait_timeout_s=0.08)
        assert browser_tools.cdp_queue_status()["waiting"] == 0
    finally:
        await browser_tools.release_cdp_lease(l1["ticket"])
    assert browser_tools.CDP_PAGE_LOCK.locked() is False


async def test_command_touches_cdp_and_queues_sync_run_command(tmp_path: Path, monkeypatch):
    assert browser_tools.command_touches_cdp("curl http://127.0.0.1:9222/json/list") is True
    assert browser_tools.command_touches_cdp("python a.py --url http://localhost:9222") is True
    assert browser_tools.command_touches_cdp("python a.py connect_over_cdp") is True
    assert browser_tools.command_touches_cdp("echo hello world") is False

    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _make_ctx([ws], tmp_path)
    ctx.config.shell = "powershell"
    events: list[str] = []

    async def fake_start(_tasks, sid, cmd, shell, is_daemon, cwd, summary, extra_registry=None):
        events.append("cmd-started")
        return SimpleNamespace(
            id="t-1",
            status="done",
            exit_code=0,
            output="ok",
            truncated=False,
            daemon=is_daemon,
            finished=1.0,
        )

    async def fake_wait(_task, _wait_ms):
        events.append("cmd-waited")

    monkeypatch.setattr(command_tools.runner, "resolve_shell", lambda _s: "powershell")
    monkeypatch.setattr(command_tools.runner, "start", fake_start)
    monkeypatch.setattr(command_tools.runner, "wait", fake_wait)

    lease = await browser_tools.acquire_cdp_lease(owner="other-job", ttl_s=10.0, wait_timeout_s=2.0)
    cmd_task = asyncio.create_task(
        command_tools._run_command(
            ctx,
            {
                "CommandLine": "Invoke-RestMethod http://127.0.0.1:9222/json/list",
                "toolSummary": "Check CDP tabs",
            },
        )
    )
    await asyncio.sleep(0.06)
    assert events == []
    await browser_tools.release_cdp_lease(lease["ticket"])
    blocks = await cmd_task
    assert json.loads(blocks[0]["text"])["status"] == "done"
    assert events == ["cmd-started", "cmd-waited"]


def test_http_cdp_queue_loopback_only(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _make_ctx([ws], tmp_path)
    app = build_http_app(ctx, ctx.config)
    with TestClient(app) as client:
        r_status = client.get("/cdp-queue/status")
        assert r_status.status_code == 200
        assert r_status.json()["locked"] is False

        r_acq = client.post("/cdp-queue/acquire", json={"owner": "local-script", "ttlSec": 10})
        assert r_acq.status_code == 200
        ticket = r_acq.json()["ticket"]
        assert client.get("/cdp-queue/status").json()["lease"]["ticket"] == ticket

        r_rel = client.post("/cdp-queue/release", json={"ticket": ticket})
        assert r_rel.status_code == 200
        assert r_rel.json()["released"] is True

        # Proxied / public Host requests must be rejected with 403.
        assert client.get("/cdp-queue/status", headers={"Host": "bridge.example.com"}).status_code == 403
        assert client.get("/cdp-queue/status", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 403
        assert (
            client.post(
                "/cdp-queue/acquire",
                headers={"X-Real-IP": "198.51.100.7"},
                json={"owner": "evil"},
            ).status_code
            == 403
        )


async def test_autopilot_steps_bucket_and_multi_bucket_resume(tmp_path: Path, monkeypatch):
    proj_a = tmp_path / "proj_alpha"
    proj_b = tmp_path / "proj_video"
    proj_a.mkdir()
    proj_b.mkdir()
    ctx = _make_ctx([proj_a, proj_b], tmp_path)
    state_dir = tmp_path / "cfg"
    monkeypatch.setattr("gwb.tools.dispatcher.config_dir", lambda: state_dir)

    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"run_command": dummy, "autopilot_run": dummy})
    scheduled_hints: list[list[str]] = []

    async def fake_auto(_ctx, *, delay_s=0.0, context_hints=None, **_kw):
        scheduled_hints.append(list(context_hints or []))
        await asyncio.sleep(0.05)
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto

    # Project A calls run_command, then Project B calls autopilot_run with JSON-string Args in Steps.
    await disp.call("run_command", {"CommandLine": f"python {proj_a / 'alpha_worker.py'}"})
    await disp.call(
        "autopilot_run",
        {
            "Action": "run",
            "Steps": [
                {
                    "Tool": "write_file",
                    "Args": json.dumps({"Path": str(proj_b / "video_pipeline.py"), "Content": "x"}),
                }
            ],
        },
    )
    key_a = os.path.normcase(str(proj_a.resolve()))
    key_b = os.path.normcase(str(proj_b.resolve()))
    assert key_a in disp._turns and key_b in disp._turns
    assert any("alpha_worker.py" in h for h in disp._turns[key_a].hints)
    assert any("video_pipeline.py" in h for h in disp._turns[key_b].hints)
    assert not any("alpha_worker.py" in h for h in disp._turns[key_b].hints)

    # Multi-bucket persistence & startup resume.
    disp._save_pending(True, ["alpha_worker.py"], bucket_key=key_a)
    disp._save_pending(True, ["video_pipeline.py"], bucket_key=key_b)
    saved = json.loads((state_dir / "auto_continue_state.json").read_text(encoding="utf-8"))
    assert set(saved["buckets"].keys()) == {key_a, key_b}

    disp2 = Dispatcher(ctx, {"run_command": dummy})
    resumed_calls: list[list[str]] = []

    async def fake_resume(_ctx, *, delay_s=0.0, context_hints=None, **_kw):
        resumed_calls.append(list(context_hints or []))
        return {"ok": True, "sent": True, "chatId": "c2"}

    disp2._auto_continue_fn = fake_resume
    assert disp2.resume_pending_auto_continue(max_age_s=600.0) is True
    for st in disp2._turns.values():
        if st.task is not None:
            await st.task
    flat = {h for group in resumed_calls for h in group}
    assert {"alpha_worker.py", "video_pipeline.py"} <= flat


async def test_driver_busy_retries_do_not_consume_normal_attempts(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _make_ctx([ws], tmp_path)
    monkeypatch.setattr("gwb.tools.dispatcher.config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr("gwb.tools.dispatcher.TURN_AUTO_CONTINUE_RETRY_DELAYS_S", (0.0, 0.0))

    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"read_file": dummy})
    seen: list[float] = []

    async def fake_auto(_ctx, *, delay_s=0.0, **_kw):
        seen.append(delay_s)
        # First 2 calls hit driver_busy, then 1 reply_looks_complete, then sent.
        if len(seen) <= 2:
            return {"ok": False, "skipped": "driver_busy"}
        if len(seen) == 3:
            return {"ok": True, "skipped": "reply_looks_complete"}
        return {"ok": True, "sent": True, "chatId": "c-ok"}

    disp._auto_continue_fn = fake_auto
    disp._schedule_auto_continue(bucket_key="b1")
    await disp._turns["b1"].task
    assert seen == [0.0, 15.0, 15.0, 0.0]
    assert disp._turns["b1"].hops == 1
