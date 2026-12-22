"""Tests for desktop, browser, and scheduled-task automation tools."""

from __future__ import annotations

import pytest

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


async def test_desktop_snapshot_returns_jpeg_and_windows(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("desktop_snapshot", {"MaxWidth": 640, "Quality": 60})
    assert not err
    assert blocks[0]["type"] == "text"
    assert "Screen resolution:" in blocks[0]["text"]
    assert blocks[1]["type"] == "image"
    assert blocks[1]["mimeType"] == "image/jpeg"
    assert len(blocks[1]["data"]) > 100


async def test_desktop_act_readonly_and_validation(ws, tmp_path):
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("desktop_act", {"Action": "wait", "WaitMs": 10})
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("desktop_act", {"Action": "click", "CaptureAfter": False})
    assert err
    assert "X and Y" in blocks[0]["text"]


def test_captcha_marker_detection():
    assert browser_tools._detect_captcha_text("Just a moment", "https://x", "cf-turnstile") == "cf-turnstile"
    assert browser_tools._detect_captcha_text("Verify you are human", "https://x", "") == "verify you are human"
    assert browser_tools._detect_captcha_text("Google Flow", "https://labs.google/fx", "Create video") is None


async def test_browser_act_readonly_and_missing_upload_file(ws, tmp_path):
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("browser_act", {"Action": "wait", "WaitMs": 10})
    assert err
    assert "read-only" in blocks[0]["text"].lower()


async def test_schedule_task_namespace_guard_and_list(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "schedule_task",
        {"Action": "delete", "Name": "gwb-serve"},
    )
    assert err
    # Even if gwb-serve matches regex, it is prefixed with gwb-job- and cannot touch gwb-serve.
    assert "gwb-job-gwb-serve" in blocks[0]["text"] or "not found" in blocks[0]["text"].lower() or "error" in blocks[0]["text"].lower()

    blocks, err = await disp.call(
        "schedule_task",
        {"Action": "create", "Name": "bad name!", "Command": "echo 1", "Schedule": "ONLOGON"},
    )
    assert err
    assert "Name must match" in blocks[0]["text"]

    blocks, err = await disp.call("schedule_task", {"Action": "list"})
    assert not err
    assert "gwb-job-" in blocks[0]["text"]


async def test_browser_default_routes_to_ego_and_cdp_override_preserved(ws, tmp_path, monkeypatch):
    from gwb.tools.dispatcher import ToolError

    ego_calls = []

    async def fake_run_ego(js_body, payload, timeout_s=90):
        ego_calls.append({"js": js_body, "payload": payload, "timeout_s": timeout_s})
        if "list_spaces" in js_body:
            return {
                "ok": True,
                "mode": "list_spaces",
                "spaces": [{"id": 1, "name": "demo", "ownership": "agent", "recentTabTitles": ["Tab A"]}],
            }
        return {
            "ok": True,
            "logs": ["finished TaskSpace (keep: [])"],
            "finished": True,
            "handedOff": False,
            "captchaHit": None,
            "shotSaved": False,
        }

    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "_run_ego_script", fake_run_ego)

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("browser_inspect", {"Screenshot": False})
    assert not err, blocks
    assert "Ego TaskSpaces (1)" in blocks[0]["text"]
    assert ego_calls[-1]["payload"]["spaceName"] == browser_tools.EGO_DEFAULT_SPACE

    blocks2, err2 = await disp.call(
        "browser_act",
        {"SpaceName": "custom-space", "Action": "finish", "CaptureAfter": False},
    )
    assert not err2, blocks2
    assert ego_calls[-1]["payload"]["spaceName"] == "custom-space"
    assert ego_calls[-1]["payload"]["steps"] == [{"action": "finish"}]

    # hand_off routes cleanly through Ego as well
    blocks3, err3 = await disp.call(
        "browser_act",
        {"SpaceName": "login-space", "Action": "hand_off", "CaptureAfter": False},
    )
    assert not err3, blocks3
    assert ego_calls[-1]["payload"]["spaceName"] == "login-space"
    assert ego_calls[-1]["payload"]["steps"] == [{"action": "hand_off"}]

    # Explicit CdpUrl bypasses Ego backend
    assert browser_tools._use_ego_backend({"CdpUrl": "http://127.0.0.1:9222"}) is False
    assert browser_tools._use_ego_backend({"LaunchEdge": True}) is False
    assert browser_tools._use_ego_backend({}) is True

    # Missing upload file still rejected before calling Ego
    with_err, is_err = await disp.call(
        "browser_act",
        {"Action": "upload_file", "FilePaths": [str(tmp_path / "missing.png")]},
    )
    assert is_err and "does not exist" in with_err[0]["text"]


async def test_connect_cdp_refuses_launching_edge_on_non_9223_when_ego_installed(monkeypatch):
    from gwb.tools.dispatcher import ToolError

    class FailChromium:
        async def connect_over_cdp(self, *_a, **_kw):
            raise RuntimeError("connection refused")

    class FakePW:
        chromium = FailChromium()

    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "_evict_hung_zombie_pages", lambda _u: [])
    with pytest.raises(ToolError, match="ego lite"):
        await browser_tools._connect_cdp(FakePW(), "http://127.0.0.1:9222", True)


def test_instructions_enforce_ego_browser_rules(ws, tmp_path):
    from gwb.server.app import instructions_for

    for lang in ("en", "zh"):
        ctx = AppContext(
            config=Config(connect="local", listen_port=7676, workspace=[str(ws)], language=lang),
            guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
            sessions=SessionStore(7200),
            audit=AuditLog(200),
            approvals=Approvals(),
            lang=lang,
        )
        txt = instructions_for(ctx)
        assert "ego-browser" in txt
        assert "ego-browser skill" in txt
        assert "task.finish({ keep: [] })" in txt
        assert "task.handOff()" in txt
        assert "Network.clearBrowserCookies" in txt
        assert "Network.clearBrowserCache" in txt
        assert "Storage.clearCookies" in txt
        assert "Storage.clearDataForOrigin" in txt
        assert "Network.deleteCookies" in txt


async def test_run_ego_script_parses_result_from_stderr(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")

    class FakeProc:
        returncode = 0

        async def communicate(self):
            payload = browser_tools._EGO_RESULT_MARKER + json.dumps({"ok": True, "mode": "list_spaces", "spaces": []})
            return b"", (payload + "\r\n").encode("utf-8")

    async def fake_exec(*_a, **_kw):
        return FakeProc()

    monkeypatch.setattr(browser_tools.asyncio, "create_subprocess_exec", fake_exec)
    res = await browser_tools._run_ego_script('_emit({ ok: true });', {})
    assert res["ok"] is True
    assert res["mode"] == "list_spaces"


async def test_ego_browser_act_batches_steps_in_single_subprocess_and_single_eval_captcha(ws, tmp_path, monkeypatch):
    ego_calls = []

    async def fake_run_ego(js_body, payload, timeout_s=90):
        ego_calls.append({"js": js_body, "payload": payload, "timeout_s": timeout_s})
        return {
            "ok": True,
            "logs": ["navigated", "filled", "clicked", "read_text"],
            "finished": False,
            "handedOff": False,
            "captchaHit": None,
            "shotSaved": False,
        }

    monkeypatch.setattr(browser_tools, "_resolve_ego_browser_exe", lambda: r"C:\fake\ego-browser.exe")
    monkeypatch.setattr(browser_tools, "_run_ego_script", fake_run_ego)

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "browser_act",
        {
            "SpaceName": "batch-demo",
            "CaptureAfter": False,
            "Steps": [
                {"Action": "goto", "Url": "https://example.com"},
                {"Action": "fill", "Selector": "#q", "Text": "hello"},
                {"Action": "click", "Selector": "button[type=submit]"},
                {"Action": "read_text", "Selector": "main"},
            ],
        },
    )
    assert not err, blocks
    assert len(ego_calls) == 1
    assert [s["action"] for s in ego_calls[0]["payload"]["steps"]] == ["goto", "fill", "click", "read_text"]
    js = ego_calls[0]["js"]
    assert "document.title" in js and "location.href" in js
    assert "await pg.title()" not in js
    assert "await pg.url()" not in js
    assert 'st.action === "fill" && st.pressEnter' in js


async def test_cdp_probe_cooldown_stops_auto_continue_polling_without_playwright(ws, tmp_path, monkeypatch):
    from gwb.tools import gemini_web_tools

    browser_tools.reset_cdp_probe_cache()
    pw_calls = 0

    def fake_pw():
        nonlocal pw_calls
        pw_calls += 1
        raise AssertionError("async_playwright must not be started when CDP port is closed")

    monkeypatch.setattr(browser_tools, "is_cdp_port_open", lambda _u, timeout_s=0.25: False)
    monkeypatch.setattr(gemini_web_tools, "async_playwright", fake_pw)

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True
    audit = ctx.audit

    async def dummy_handler(_ctx, _args):
        return [browser_tools.text("ok")]

    disp = Dispatcher(ctx, {"dummy": dummy_handler})
    try:
        _, err = await disp.call("dummy", {})
        assert not err
        assert disp._auto_task is not None
        await disp._auto_task
        assert pw_calls == 0

        entries = [e for e in audit.recent() if e.get("event") == "auto_continue_skip"]
        assert len(entries) == 1
        assert entries[0].get("result") == "cdp_unavailable"

        # During cooldown, subsequent tool calls skip scheduling _auto_task altogether.
        prev_task = disp._auto_task
        _, err2 = await disp.call("dummy", {})
        assert not err2
        assert disp._auto_task is prev_task
        assert len([e for e in audit.recent() if e.get("event") == "auto_continue_skip"]) == 1
    finally:
        browser_tools.reset_cdp_probe_cache()
