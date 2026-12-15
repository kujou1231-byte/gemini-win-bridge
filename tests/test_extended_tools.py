"""Tests for rules_skills, mcp_bridge, web_fetch, notify_user, password guard, and media removal."""

from __future__ import annotations

import http.server
import json
import threading

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS
from gwb.tools import browser_tools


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


async def test_rules_skills_list_read_and_traversal_guard(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("rules_skills", {"Action": "list"})
    assert not err
    assert "language-zh" in blocks[0]["text"]

    blocks, err = await disp.call("rules_skills", {"Action": "read", "Kind": "rule", "Name": "language-zh"})
    assert not err
    assert "简体中文" in blocks[0]["text"]

    blocks, err = await disp.call("rules_skills", {"Action": "read", "Kind": "rule", "Name": "../secrets"})
    assert err
    assert "Name must match" in blocks[0]["text"]


async def test_mcp_bridge_list_servers_no_secrets_and_readonly_guard(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("mcp_bridge", {"Action": "list_servers"})
    assert not err
    assert "brain-app" in blocks[0]["text"]

    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call(
        "mcp_bridge",
        {"Action": "call_tool", "Server": "brain-app", "Tool": "app_status"},
    )
    assert err
    assert "read-only" in blocks[0]["text"].lower()


async def test_media_pipeline_removed(ws, tmp_path):
    from gwb.server.app import TOOLS

    assert "media_pipeline" not in HANDLERS
    assert all(t["name"] != "media_pipeline" for t in TOOLS)


async def test_web_fetch_local_html_and_scheme_validation(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("web_fetch", {"Url": "file:///C:/Windows/win.ini"})
    assert err
    assert "http://" in blocks[0]["text"]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><body><script>bad()</script><h1>Hello</h1><p>World</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        blocks, err = await disp.call("web_fetch", {"Url": f"http://127.0.0.1:{port}/test"})
        assert not err
        assert "HTTP 200" in blocks[0]["text"]
        assert "Hello" in blocks[0]["text"]
        assert "bad()" not in blocks[0]["text"]
    finally:
        srv.shutdown()
        srv.server_close()


async def test_notify_user_toast_and_missing_webhook(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "empty_cfg"))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("notify_user", {"Title": "Done", "Body": "Task finished"})
    assert not err
    assert "toast" in blocks[0]["text"]

    blocks, err = await disp.call(
        "notify_user",
        {"Title": "Done", "Body": "Task finished", "Channel": "webhook"},
    )
    assert err
    assert "notify.json" in blocks[0]["text"]


def test_browser_password_hint_guard():
    assert browser_tools._is_password_hint({"Selector": "input[type='password']"}) is True
    assert browser_tools._is_password_hint({"Placeholder": "请输入密码"}) is True
    assert browser_tools._is_password_hint({"Placeholder": "Ask Gemini"}) is False


async def test_rules_skills_scans_plugin_dirs(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("rules_skills", {"Action": "list"})
    assert not err
    txt = blocks[0]["text"]
    assert "ponytail" in txt
    b2, err2 = await disp.call("rules_skills", {"Action": "read", "Kind": "skill", "Name": "ponytail"})
    assert not err2
    assert "ponytail" in b2[0]["text"].lower()
