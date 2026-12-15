"""Tests for the low-level MCP server assembly."""

from __future__ import annotations

import json

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.server.app import (
    INSTRUCTIONS,
    build_server,
    call_tool,
    instructions_for,
    list_tools,
    session_id_of,
    version,
)

TOOL_NAMES = {
    "read_file",
    "write_file",
    "edit_file",
    "list_dir",
    "grep_search",
    "find_by_name",
    "run_command",
    "manage_task",
    "execute",
    "poll_execution",
    "cancel_execution",
    "server_info",
    "read_files",
    "project_summary",
    "code_outline",
    "apply_patch",
    "memory_read",
    "memory_update",
    "desktop_snapshot",
    "desktop_act",
    "browser_inspect",
    "browser_act",
    "schedule_task",
    "rules_skills",
    "mcp_bridge",
    "web_fetch",
    "notify_user",
    "gemini_web_agents",
    "git_worktree",
    "autopilot_run",
    "dual_pipeline",
    "goal_loop",
    "task_watcher",
    "swarm_board",
    "workspace_checkpoint",
}


def make_ctx(ws, tmp_path, lang="en"):
    """An AppContext rooted at *ws* (same shape as the Task 18 fixture)."""
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language=lang,
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg"), str(ws / ".ssh")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang=lang,
    )


@pytest.fixture
def ctx(ws, tmp_path):
    return make_ctx(ws, tmp_path)


@pytest.fixture
def built(ctx):
    return build_server(ctx)


async def test_list_tools_returns_the_twelve_tools(built):
    _, dispatcher = built
    tools = (await list_tools()).tools
    assert len(tools) == 35
    assert {t.name for t in tools} == TOOL_NAMES
    assert dispatcher.tool_names()  # handlers registered
    by_name = {t.name: t for t in tools}
    for name in (
        "read_file",
        "list_dir",
        "grep_search",
        "find_by_name",
        "server_info",
        "poll_execution",
        "read_files",
        "project_summary",
    ):
        assert by_name[name].annotations is not None
        assert by_name[name].annotations.read_only_hint is True
    for name in ("write_file", "edit_file", "run_command", "manage_task", "execute", "cancel_execution"):
        assert by_name[name].annotations is not None
        assert by_name[name].annotations.read_only_hint is False


async def test_server_info_call(built):
    _, dispatcher = built
    res = await call_tool(dispatcher, "server_info", {}, None)
    assert not res.is_error
    data = json.loads(res.content[0].text)
    assert "connect" in data


async def test_unknown_tool_is_an_error(built):
    _, dispatcher = built
    res = await call_tool(dispatcher, "nope", {}, None)
    assert res.is_error
    assert "Unknown tool" in res.content[0].text


async def test_read_file_and_write_outside(built, ws):
    _, dispatcher = built
    (ws / "a.txt").write_text("hello\nfoo\n", encoding="utf-8")
    res = await call_tool(dispatcher, "read_file", {"Path": str(ws / "a.txt")}, None)
    assert not res.is_error
    assert res.content[0].text.startswith("1\t")
    res = await call_tool(
        dispatcher, "write_file", {"Path": "/outside.txt", "Content": "x"}, None
    )
    assert res.is_error


async def test_session_id_reaches_the_audit_log(built, ctx):
    _, dispatcher = built
    await call_tool(dispatcher, "server_info", {}, "sess-http")
    assert ctx.audit.recent()[-1]["session"] == "sess-http"


def test_server_identity(built, ctx, ws):
    server, _ = built
    assert server.server_info.name == "gemini-win-bridge"
    assert server.server_info.version == version()
    assert server.instructions == instructions_for(ctx)
    assert str(ws) in server.instructions
    assert set(INSTRUCTIONS) == {"en", "zh"}


def test_instructions_follow_the_language(ws, tmp_path):
    ctx = make_ctx(ws, tmp_path, lang="zh")
    server, _ = build_server(ctx)
    assert server.instructions == INSTRUCTIONS["zh"].format(
        workspace="\n".join(f"- {root}" for root in ctx.config.workspace)
    )
    assert str(ws) in server.instructions


def test_session_id_of_reads_header_and_none():
    class Request:
        headers = {"mcp-session-id": "sess-1"}

    assert session_id_of(Request()) == "sess-1"
    assert session_id_of(None) is None


def test_version_is_a_string():
    assert isinstance(version(), str) and version()
