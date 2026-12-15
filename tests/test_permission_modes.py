"""Tests for permissionMode completion: review files, auto parser, turbo TTL/audit (B-05)."""

from __future__ import annotations

import time

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from gwb import cli
from gwb.auth.owner import hash_token
from gwb.config import Config
from gwb.context import make_context
from gwb.runtime.session import bind_session, reset_session
from gwb.tools import command_tools, file_tools
from gwb.tools.dispatcher import ToolError
from gwb.web.pages import web_routes


@pytest.fixture
def ctx_ws(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(workspace=[str(ws)], shell="git-bash", permission_mode="default")
    ctx = make_context(cfg, dangerous_ok=True)
    return ctx, ws


@pytest.mark.asyncio
async def test_review_mode_write_file_requires_approval_and_confirm(ctx_ws):
    ctx, ws = ctx_ws
    ctx.config.permission_mode = "review"
    target = str(ws / "hello.txt")

    tok = bind_session("s1")
    try:
        # Unapproved Confirm=true fails.
        with pytest.raises(ToolError, match="No valid approval"):
            await file_tools._write_file(
                ctx, {"Path": target, "Content": "hi", "Confirm": True}
            )

        # First call without Confirm creates pending approval.
        with pytest.raises(ToolError) as exc_info:
            await file_tools._write_file(ctx, {"Path": target, "Content": "hi"})
        assert "review" in str(exc_info.value).lower()
        pending = ctx.approvals.pending(time.time())
        assert len(pending) == 1
        assert ctx.approvals.approve(pending[0].id)

        # Retry with Confirm=true succeeds.
        res = await file_tools._write_file(
            ctx, {"Path": target, "Content": "hi", "Confirm": True}
        )
        assert "wrote" in res[0]["text"]
        assert (ws / "hello.txt").read_text(encoding="utf-8") == "hi"
    finally:
        reset_session(tok)


@pytest.mark.asyncio
async def test_review_mode_edit_file_requires_approval(ctx_ws):
    ctx, ws = ctx_ws
    target = ws / "app.py"
    target.write_text("a = 1\n", encoding="utf-8")
    ctx.config.permission_mode = "review"

    tok = bind_session("s1")
    try:
        with pytest.raises(ToolError):
            await file_tools._edit_file(
                ctx, {"Path": str(target), "Target": "a = 1", "Replacement": "a = 2"}
            )
        pending = ctx.approvals.pending(time.time())
        assert len(pending) == 1
        ctx.approvals.approve(pending[0].id)
        await file_tools._edit_file(
            ctx,
            {
                "Path": str(target),
                "Target": "a = 1",
                "Replacement": "a = 2",
                "Confirm": True,
            },
        )
        assert target.read_text(encoding="utf-8") == "a = 2\n"
    finally:
        reset_session(tok)


@pytest.mark.parametrize(
    "shell,cmd",
    [
        ("git-bash", "rm -rf sub"),
        ("powershell", "Remove-Item -Recurse -Force sub"),
        ("cmd", "del /s /q sub"),
        ("cmd", "rd /s /q sub"),
    ],
)
def test_auto_mode_allows_bounded_delete_in_all_shells(ctx_ws, shell, cmd):
    ctx, ws = ctx_ws
    (ws / "sub").mkdir()
    ctx.config.shell = shell
    ctx.config.permission_mode = "auto"
    assert command_tools._authorize(ctx, cmd, False, "s1") is None


@pytest.mark.parametrize(
    "shell,cmd",
    [
        ("git-bash", "rm -rf ../outside"),
        ("git-bash", "rm -rf ."),
        ("git-bash", "rm -rf sub/*"),
        ("git-bash", "rm -rf sub && echo done"),
        ("powershell", "Remove-Item -Recurse -Force *.tmp"),
        ("powershell", "Remove-Item -Recurse sub; Write-Host hi"),
        ("cmd", "del /s /q *.log"),
        ("cmd", "rd /s /q sub & echo hi"),
    ],
)
def test_auto_mode_falls_back_to_approval_for_unsafe_or_chained(ctx_ws, shell, cmd):
    ctx, ws = ctx_ws
    (ws / "sub").mkdir(exist_ok=True)
    ctx.config.shell = shell
    ctx.config.permission_mode = "auto"
    msg = command_tools._authorize(ctx, cmd, False, "s1")
    assert msg is not None


def test_turbo_bypass_audited_and_expires_to_default(ctx_ws):
    ctx, _ = ctx_ws
    ctx.config.permission_mode = "turbo"
    ctx.turbo_expires_at = time.time() + 60.0

    # Active turbo bypasses dangerous command but logs turbo-bypass in audit.
    assert command_tools._authorize(ctx, "rm -rf foo", False, "s1") is None
    last = ctx.audit.recent(5)[-1]
    assert last["tool"] == "run_command_turbo_bypass"
    assert last["result"] == "turbo-bypass"

    # Once expired, turbo automatically reverts to default and blocks dangerous command.
    ctx.turbo_expires_at = time.time() - 1.0
    msg = command_tools._authorize(ctx, "rm -rf foo", False, "s1")
    assert msg is not None
    assert ctx.config.permission_mode == "default"
    assert ctx.turbo_expired_notice is True
    assert any(e["result"] == "turbo-expired-fallback" for e in ctx.audit.recent(10))


def test_stdio_ignores_turbo_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)], permission_mode="turbo"), dangerous_ok=False)
    msg = command_tools._authorize(ctx, "rm -rf foo", False, "s1")
    assert msg is not None
    assert "serve" in msg.lower() or "stdio" in msg.lower()


def test_default_mode_regression(ctx_ws):
    ctx, _ = ctx_ws
    ctx.config.permission_mode = "default"
    assert command_tools._authorize(ctx, "git status", False, "s1") is None
    assert command_tools._authorize(ctx, "rm -rf foo", False, "s1") is not None


def test_cli_config_set_turbo_requires_yes_when_non_interactive(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    assert cli.main(["init", "--workspace", str(ws), "--yes"]) == 0
    assert cli.main(["config", "set", "permissionMode=turbo"]) == 1
    assert cli.main(["config", "set", "--yes", "permissionMode=turbo"]) == 0


def test_web_turbo_two_step_confirm_and_history_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(workspace=[str(ws)], permission_mode="default")
    ctx = make_context(cfg)
    app = Starlette(routes=web_routes(ctx, cfg, owner_hash=hash_token("secret123")))
    client = TestClient(app)

    r = client.post("/web/login", data={"password": "secret123", "next": "/web"}, follow_redirects=True)
    assert r.status_code == 200
    csrf = client.cookies.get("gwb_csrf")

    # Step 1: selecting turbo without confirm_turbo renders confirmation page.
    r1 = client.post(
        "/web/permission",
        data={"permission_mode": "turbo", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r1.status_code == 200
    assert "Confirm Enable Turbo" in r1.text
    assert ctx.config.permission_mode == "default"

    # Step 2: submitting confirm_turbo=1 activates turbo with 30-min expiry.
    r2 = client.post(
        "/web/permission",
        data={"permission_mode": "turbo", "confirm_turbo": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert ctx.config.permission_mode == "turbo"
    assert ctx.turbo_expires_at is not None

    # /web/history/restore restores a recorded snapshot.
    from gwb.files.history import record_snapshot

    f = ws / "snap.txt"
    f.write_text("before", encoding="utf-8")
    snap = record_snapshot(str(f), "s1", "write_file")
    f.write_text("after", encoding="utf-8")
    r3 = client.post(
        "/web/history/restore",
        data={"entry_id": snap.id, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r3.status_code == 303
    assert f.read_text(encoding="utf-8") == "before"


def test_skip_command_approval_permanent_bypass_and_emergency_guard(ctx_ws, tmp_path, monkeypatch):
    from gwb.config import load_config, set_config_value

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx, _ws = ctx_ws
    ctx.config.permission_mode = "auto"
    ctx.config.skip_command_approval = True

    # Commands normally rejected (e.g. variable command name / rm -rf) pass without pending approvals.
    assert command_tools._authorize(ctx, "if ($LASTEXITCODE -eq 0) { echo ok }", False, "s1") is None
    assert command_tools._authorize(ctx, "rm -rf /tmp/nonexistent", False, "s1") is None
    assert ctx.approvals.pending(time.time()) == []
    assert any(
        e.get("tool") == "run_command_permanent_bypass" and e.get("result") == "permanent-bypass"
        for e in ctx.audit.recent(10)
    )

    # Emergency read-only still blocks all commands even when skip_command_approval=True.
    ctx.config.emergency_readonly = True
    rejected = command_tools._authorize(ctx, "echo ok", False, "s1")
    assert rejected is not None and "read-only" in rejected.lower()

    # Persistence check
    saved = set_config_value("skipCommandApproval", "true")
    assert saved.skip_command_approval is True
    assert load_config().skip_command_approval is True
