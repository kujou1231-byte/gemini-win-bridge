"""Tests for C-03 (workspace memory) and C-05 (instructions & turn protocol)."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
from starlette.testclient import TestClient

from gwb.config import Config
from gwb.constants import INSTRUCTIONS_VERSION, MEMORY_MAX_BYTES
from gwb.context import make_context
from gwb.files.history import list_snapshots
from gwb.server.app import INSTRUCTIONS, READONLY_TOOLS, instructions_for
from gwb.server.http_app import build_http_app
from gwb.tools.dispatcher import Dispatcher, HANDLERS


def test_memory_read_empty_returns_template(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        blocks, err = await disp.call("memory_read", {})
        assert not err
        data = json.loads(blocks[0]["text"])
        assert data["exists"] is False
        assert "## 目标" in data["content"]
        assert "## 已定决策" in data["content"]
        assert "## 已改文件" in data["content"]
        assert "## 下一步" in data["content"]
        assert "## 未决问题" in data["content"]

    anyio.run(_run)
    assert "memory_read" in READONLY_TOOLS


def test_memory_update_replaces_one_section_only(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        _, err1 = await disp.call(
            "memory_update",
            {"Section": "目标", "Content": "Finish UI polish."},
        )
        assert not err1
        _, err2 = await disp.call(
            "memory_update",
            {
                "Section": "下一步",
                "Content": "Edit pages/index.wxml",
                "ChangedFiles": ["pages/index.wxss - adjusted spacing"],
            },
        )
        assert not err2
        blocks, err3 = await disp.call("memory_read", {})
        assert not err3
        data = json.loads(blocks[0]["text"])
        assert data["exists"] is True
        assert "Finish UI polish." in data["content"]
        assert "Edit pages/index.wxml" in data["content"]
        assert "pages/index.wxss - adjusted spacing" in data["content"]
        assert data["next_step"] == "Edit pages/index.wxml"

    anyio.run(_run)


def test_memory_update_snapshots_previous_version(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        await disp.call("memory_update", {"Section": "目标", "Content": "v1 goal"})
        await disp.call("memory_update", {"Section": "目标", "Content": "v2 goal"})

    anyio.run(_run)
    snaps = list_snapshots(limit=10)
    assert any(s.operation == "memory_update" for s in snaps)


def test_memory_rejects_credential_like_content(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        blocks1, err1 = await disp.call(
            "memory_update",
            {"Section": "已定决策", "Content": "token: ghp_1234567890abcdef123456"},
        )
        assert err1
        assert "passwords" in blocks1[0]["text"].lower() or "token" in blocks1[0]["text"].lower()

        blocks2, err2 = await disp.call(
            "memory_update",
            {
                "Section": "目标",
                "Content": "-----BEGIN RSA PRIVATE KEY-----\nABC",
            },
        )
        assert err2

        blocks3, err3 = await disp.call(
            "memory_update",
            {"Section": "目标", "Content": "password = supersecretpass"},
        )
        assert err3

    anyio.run(_run)


def test_memory_size_cap_enforced(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        oversize = "a" * (MEMORY_MAX_BYTES + 100)
        blocks, err = await disp.call(
            "memory_update", {"Section": "已定决策", "Content": oversize}
        )
        assert err
        assert "exceeds" in blocks[0]["text"].lower()

    anyio.run(_run)


def test_memory_isolated_per_workspace(tmp_path: Path) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    ctx = make_context(Config(workspace=[str(ws1), str(ws2)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        _, e1 = await disp.call(
            "memory_update",
            {"Workspace": str(ws1), "Section": "目标", "Content": "Project Alpha"},
        )
        assert not e1
        _, e2 = await disp.call(
            "memory_update",
            {"Workspace": str(ws2), "Section": "目标", "Content": "Project Beta"},
        )
        assert not e2
        b1, _ = await disp.call("memory_read", {"Workspace": str(ws1)})
        b2, _ = await disp.call("memory_read", {"Workspace": str(ws2)})
        assert "Project Alpha" in b1[0]["text"]
        assert "Project Beta" not in b1[0]["text"]
        assert "Project Beta" in b2[0]["text"]
        assert "Project Alpha" not in b2[0]["text"]

    anyio.run(_run)


def test_project_summary_includes_memory(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "main.py").write_text("print('hi')\n", encoding="utf-8")
    ctx = make_context(Config(workspace=[str(ws)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        await disp.call(
            "memory_update",
            {"Workspace": str(ws), "Section": "下一步", "Content": "Run pytest"},
        )
        blocks, err = await disp.call("project_summary", {"Path": str(ws)})
        assert not err
        data = json.loads(blocks[0]["text"])
        assert data["memory"]["exists"] is True
        assert data["memory"]["next_step"] == "Run pytest"

    anyio.run(_run)


def test_instructions_contain_turn_protocol() -> None:
    for lang in ("en", "zh"):
        text = INSTRUCTIONS[lang]
        assert text.startswith(INSTRUCTIONS_VERSION)
        assert "memory_read" in text
        assert "memory_update" in text
        assert "project_summary" in text


def test_instructions_version_logged_on_initialize(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(workspace=[str(ws)])
    ctx = make_context(cfg)
    app = build_http_app(ctx, cfg)

    with TestClient(app, base_url="http://127.0.0.1:7676") as client:
        resp = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "gemini-web", "version": "1.0"},
                },
            },
        )
        assert resp.status_code == 200

    init_entries = [e for e in ctx.audit.recent(50) if e.get("event") == "initialize"]
    assert init_entries
    assert INSTRUCTIONS_VERSION in init_entries[-1]["args"]


def test_instructions_for_unrestricted_paths(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for lang, expected_marker in (
        ("en", "unrestricted"),
        ("zh", "非限制全盘模式"),
    ):
        ctx = make_context(Config(workspace=[str(ws)], language=lang, unrestricted_paths=True))
        text = instructions_for(ctx)
        assert expected_marker in text
        assert "must be absolute" not in text
        assert "路径必须是绝对 Windows 路径" not in text


def test_memory_read_search_scope_without_query_lists_existing_workspaces(tmp_path: Path) -> None:
    ws1 = tmp_path / "empty_ws"
    ws2 = tmp_path / "active_ws"
    ws1.mkdir()
    ws2.mkdir()
    ctx = make_context(Config(workspace=[str(ws1), str(ws2)]))
    disp = Dispatcher(ctx, HANDLERS)

    async def _run() -> None:
        _, err = await disp.call(
            "memory_update",
            {"Workspace": str(ws2), "Section": "目标", "Content": "Cross-scope visible goal"},
        )
        assert not err
        blocks, err2 = await disp.call("memory_read", {"Limit": 20, "SearchScope": "all"})
        assert not err2
        data = json.loads(blocks[0]["text"])
        assert data["exists"] is True
        assert data["count"] == 1
        assert "Cross-scope visible goal" in data["content"]

    anyio.run(_run)
