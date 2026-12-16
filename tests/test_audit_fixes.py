"""Regression tests covering all 15 /ponytail-audit fixes."""

from __future__ import annotations

import http.server
import json
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS, ToolError
from gwb.tools import (
    autopilot_tools,
    browser_tools,
    checkpoint_tools,
    desktop_tools,
    gemini_web_tools,
    mcp_bridge_tools,
    schedule_tools,
    swarm_board_tools,
    wake_gemini,
    watcher_tools,
)


def _make_ctx(ws: Path, tmp_path: Path, *, emergency_readonly: bool = False) -> AppContext:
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


def test_pyproject_lists_runtime_dependencies():
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    deps = " ".join(data["project"]["dependencies"]).lower()
    for pkg in ("playwright", "pillow", "pywin32", "mcp", "pypdf", "textual", "uvicorn"):
        assert pkg in deps


def test_desktop_paste_text_restores_clipboard_on_success_and_error(monkeypatch):
    import win32con

    state = {"clip": "original-text", "opened": False}

    class FakeClipboard:
        @staticmethod
        def OpenClipboard():
            state["opened"] = True

        @staticmethod
        def CloseClipboard():
            state["opened"] = False

        @staticmethod
        def IsClipboardFormatAvailable(fmt):
            return fmt == win32con.CF_UNICODETEXT and state["clip"] is not None

        @staticmethod
        def GetClipboardData(_fmt):
            return state["clip"]

        @staticmethod
        def EmptyClipboard():
            state["clip"] = None

        @staticmethod
        def SetClipboardData(_fmt, val):
            state["clip"] = val

    monkeypatch.setitem(sys.modules, "win32clipboard", FakeClipboard)
    monkeypatch.setattr(desktop_tools, "_send_shortcut", lambda _k: None)

    desktop_tools._paste_text("new-text")
    assert state["clip"] == "original-text"

    def _boom(_k):
        raise RuntimeError("key failed")

    monkeypatch.setattr(desktop_tools, "_send_shortcut", _boom)
    with pytest.raises(RuntimeError, match="key failed"):
        desktop_tools._paste_text("new-text")
    assert state["clip"] == "original-text"


async def test_browser_act_stops_on_captcha_and_inspect_blocks_readonly_nav(ws, tmp_path, monkeypatch):
    class FakePage:
        url = "https://example.com/login"

        async def goto(self, *_a, **_kw):
            raise AssertionError("goto must not run in emergency_readonly")

    class FakeBrowser:
        _pages = [FakePage()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    monkeypatch.setattr(browser_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(browser_tools, "_pick_page", lambda b, _idx: (b._pages, b._pages[0]))
    monkeypatch.setattr(browser_tools, "_check_captcha", lambda _pg: asyncio_val("recaptcha"))
    monkeypatch.setattr(browser_tools, "_page_jpeg_b64", lambda _pg: asyncio_val("AA=="))

    async def asyncio_val(v):
        return v

    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("browser_inspect", {"Url": "https://example.com"})
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    rw_disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await rw_disp.call("browser_act", {"Action": "click", "Selector": "#btn"})
    assert not err, blocks
    assert "recaptcha" in blocks[0]["text"]
    assert blocks[1]["type"] == "image"


async def test_mcp_bridge_call_tool_success_error_and_timeout(ws, tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    monkeypatch.setattr(
        mcp_bridge_tools,
        "_load_servers",
        lambda: {"demo": {"command": "echo"}},
    )
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    class OkSession:
        async def call_tool(self, name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text=f"called:{name}:{arguments.get('x')}")],
            )

    @asynccontextmanager
    async def ok_open(_cfg):
        yield OkSession()

    monkeypatch.setattr(mcp_bridge_tools, "_open_session", ok_open)
    blocks, err = await disp.call(
        "mcp_bridge",
        {"Action": "call_tool", "Server": "demo", "Tool": "ping", "Arguments": {"x": 7}},
    )
    assert not err
    assert "called:ping:7" in blocks[0]["text"]

    class ErrSession:
        async def call_tool(self, _name, arguments):
            return SimpleNamespace(
                isError=True,
                content=[SimpleNamespace(type="text", text="downstream rejected")],
            )

    @asynccontextmanager
    async def err_open(_cfg):
        yield ErrSession()

    monkeypatch.setattr(mcp_bridge_tools, "_open_session", err_open)
    blocks, err = await disp.call(
        "mcp_bridge",
        {"Action": "call_tool", "Server": "demo", "Tool": "ping"},
    )
    assert err
    assert "downstream rejected" in blocks[0]["text"]

    class SlowSession:
        async def call_tool(self, _name, arguments):
            import asyncio

            await asyncio.sleep(5)

    @asynccontextmanager
    async def slow_open(_cfg):
        yield SlowSession()

    monkeypatch.setattr(mcp_bridge_tools, "_open_session", slow_open)
    with pytest.raises(ToolError, match="timed out"):
        await mcp_bridge_tools._handle_mcp_bridge(
            _make_ctx(ws, tmp_path),
            {"Action": "call_tool", "Server": "demo", "Tool": "ping", "TimeoutSec": 5},
        )


async def test_wake_gemini_keeps_extra_tabs_and_writes_report(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    jobs_dir = tmp_path / "cfg" / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "reports"
    (jobs_dir / "daily.json").write_text(
        json.dumps({"prompt": "Morning check", "reportDir": str(report_dir), "launchEdge": False}),
        encoding="utf-8",
    )

    seen = {}

    async def fake_parallel(args, _cdp_url, _launch):
        seen.update(args)
        return [{"type": "text", "text": "All systems green."}]

    monkeypatch.setattr(wake_gemini.gemini_web_tools, "_handle_run_parallel", fake_parallel)
    monkeypatch.setattr(wake_gemini, "notify_message", lambda *_a, **_kw: None)

    out = await wake_gemini.run_wake_job("daily")
    assert seen["CleanupExtraTabs"] is False
    assert out.is_file()
    assert "All systems green." in out.read_text(encoding="utf-8")


async def test_auto_continue_spares_streaming_tab_and_uses_worker_tab(ws, tmp_path, monkeypatch):
    import asyncio

    class UserPage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0
            self.navigated = 0
            self.closed = False

        async def reload(self, **_kwargs):
            self.reloaded += 1

        async def goto(self, url: str, **_kwargs):
            self.url = url
            self.navigated += 1

        async def close(self):
            self.closed = True

    class ProbePage(UserPage):
        def __init__(self):
            super().__init__("about:blank")

    user_page = UserPage("https://gemini.google.com/app/user_active_tab")
    probe_page = ProbePage()

    class FakeCtx:
        pages = [user_page]

        async def new_page(self):
            return probe_page

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    async def fake_sidebar(_pg, limit=12, timeout_s=90.0):
        return [{"chatId": "user_active_tab", "title": "Active Work"}]

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [user_page])
    monkeypatch.setattr(
        gemini_web_tools,
        "_is_page_busy_streaming",
        lambda pg: asyncio.sleep(0, result=(pg is user_page)),
    )
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", lambda _pg: asyncio.sleep(0, result=(1, "已完成全部")))
    monkeypatch.setattr(gemini_web_tools, "_wait_last_response_text", lambda *_a, **_kw: asyncio.sleep(0, result="已完成全部"))
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))

    res = await gemini_web_tools.trigger_auto_continue(
        _make_ctx(ws, tmp_path), delay_s=0, require_incomplete_reply=True
    )
    assert res["skipped"] == "still_generating"
    assert user_page.reloaded == 0
    assert user_page.navigated == 0
    assert user_page.closed is False
    assert probe_page.closed is False


async def test_autopilot_aborts_mid_run_when_emergency_readonly_enabled(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _make_ctx(ws, tmp_path)
    p1 = ws / "step1.txt"
    p2 = ws / "step2.txt"

    async def fake_write(_ctx, args):
        Path(args["Path"]).write_text(args["Content"], encoding="utf-8")
        ctx.config.emergency_readonly = True
        return [{"type": "text", "text": "ok"}]

    from gwb.tools import dispatcher as disp_mod

    monkeypatch.setitem(disp_mod.HANDLERS, "write_file", fake_write)
    steps = autopilot_tools.validate_steps(
        [
            {"Tool": "write_file", "Args": {"Path": str(p1), "Content": "1"}},
            {"Tool": "write_file", "Args": {"Path": str(p2), "Content": "2"}},
        ]
    )
    res = await autopilot_tools.execute_steps(ctx, steps, notify_on_done=False)
    assert res["status"] == "cancelled"
    assert p1.exists()
    assert not p2.exists()


async def test_web_fetch_readonly_post_and_oversized_saveto_guard(ws, tmp_path):
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"x" * (2 * 1024 * 1024 + 128)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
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
        ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
        blocks, err = await ro_disp.call(
            "web_fetch", {"Url": f"http://127.0.0.1:{port}/", "Method": "POST"}
        )
        assert err
        assert "read-only" in blocks[0]["text"].lower()

        rw_disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
        out = ws / "big.bin"
        blocks, err = await rw_disp.call(
            "web_fetch", {"Url": f"http://127.0.0.1:{port}/", "SaveTo": str(out)}
        )
        assert err
        assert "2MB" in blocks[0]["text"]
        assert not out.exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_checkpoint_restore_aborts_before_deleting_when_zip_corrupt(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    proj = ws / "proj"
    proj.mkdir()
    (proj / "keep.txt").write_text("v1", encoding="utf-8")
    checkpoint_tools._create_checkpoint_sync(proj, "snap1", 10)

    extra = proj / "new_file.txt"
    extra.write_text("important", encoding="utf-8")
    zip_path = checkpoint_tools._ckpt_root(str(proj)) / "snap1.zip"
    zip_path.write_bytes(b"not-a-valid-zip")

    with pytest.raises(ToolError, match="corrupted"):
        checkpoint_tools._restore_checkpoint_sync(proj, "snap1", 10)
    assert extra.exists()


async def test_notify_and_watcher_reject_non_http_schemes(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cfg" / "notify.json").write_text(
        json.dumps({"webhookUrl": "file:///C:/Windows/win.ini"}), encoding="utf-8"
    )
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "notify_user", {"Title": "t", "Body": "b", "Channel": "webhook"}
    )
    assert err
    assert "http://" in blocks[0]["text"]

    ok, msg = watcher_tools._check_port_or_health("file:///C:/Windows/win.ini", None, None)
    assert ok is False
    assert "http://" in msg


async def test_git_worktree_rejects_flag_like_baseref(ws, tmp_path):
    repo = ws / "repo_ref"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "git_worktree",
        {"Action": "create", "RepoPath": str(repo), "Name": "safe", "BaseRef": "--no-checkout"},
    )
    assert err
    assert "BaseRef" in blocks[0]["text"]


def test_schedule_create_wake_gemini_cleans_json_on_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(schedule_tools, "_create_job", lambda _a: (_ for _ in ()).throw(ToolError("missing StartTime")))
    with pytest.raises(ToolError, match="StartTime"):
        schedule_tools._create_wake_gemini({"Name": "orphan-test", "Prompt": "hi", "Schedule": "DAILY"})
    assert not (tmp_path / "cfg" / "wake-jobs" / "orphan-test.json").exists()


def test_swarm_board_prunes_inactive_cache_over_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    swarm_board_tools._SWARMS.clear()
    for i in range(swarm_board_tools._MAX_SWARMS + 10):
        bdir = tmp_path / "boards" / f"sw_{i}"
        swarm_board_tools._save_swarm(
            {"swarmId": f"sw_{i}", "status": "converged", "boardDir": str(bdir)}
        )
    assert len(swarm_board_tools._SWARMS) <= swarm_board_tools._MAX_SWARMS


async def test_safe_goto_and_reload_use_commit_and_retry_once():
    seen_goto: list[dict] = []
    seen_reload: list[dict] = []

    class FlakyPage:
        async def goto(self, url, **kwargs):
            seen_goto.append({"url": url, **kwargs})
            if len(seen_goto) == 1:
                raise TimeoutError("Page.goto: Timeout exceeded")

        async def reload(self, **kwargs):
            seen_reload.append(dict(kwargs))
            if len(seen_reload) == 1:
                raise TimeoutError("Page.reload: Timeout exceeded")

    pg = FlakyPage()
    await gemini_web_tools._safe_goto(pg, "https://gemini.google.com/app", timeout_ms=15000)
    await gemini_web_tools._safe_reload(pg, timeout_ms=15000)
    assert len(seen_goto) == 2
    assert all(c["wait_until"] == "commit" for c in seen_goto)
    assert len(seen_reload) == 2
    assert all(c["wait_until"] == "commit" for c in seen_reload)


async def test_auto_continue_enforces_single_tab_and_prunes_idle_extra_tabs(ws, tmp_path, monkeypatch):
    import asyncio

    class TabPage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0
            self.navigated = 0
            self.closed = False

        async def reload(self, **_kwargs):
            self.reloaded += 1

        async def goto(self, url: str, **_kwargs):
            self.url = url
            self.navigated += 1

        async def close(self):
            self.closed = True

    tab_a = TabPage("https://gemini.google.com/app/user_active_tab")
    tab_b = TabPage("https://gemini.google.com/app/extra_idle_tab")
    all_pages = [tab_a, tab_b]
    new_page_calls = 0

    class FakeCtx:
        pages = all_pages

        async def new_page(self):
            nonlocal new_page_calls
            new_page_calls += 1
            pg = TabPage("about:blank")
            all_pages.append(pg)
            return pg

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    async def fake_sidebar(_pg, limit=12, timeout_s=90.0):
        return [{"chatId": "user_active_tab", "title": "Active Work"}]

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: list(all_pages))
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", lambda _pg: asyncio.sleep(0, result=(1, "已完成全部")))
    monkeypatch.setattr(gemini_web_tools, "_wait_last_response_text", lambda *_a, **_kw: asyncio.sleep(0, result="已完成全部"))
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))

    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    ctx = _make_ctx(ws, tmp_path)
    res1 = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["Active Work"]
    )
    res2 = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["Active Work"]
    )
    assert res1["skipped"] == "reply_looks_complete"
    assert res2["skipped"] == "reply_looks_complete"
    assert new_page_calls == 0
    alive = [pg for pg in all_pages if not pg.closed]
    assert len(alive) == 1
    assert alive[0].reloaded == 0


async def test_auto_continue_skips_dead_empty_shell_chat_and_continues_next(ws, tmp_path, monkeypatch):
    import asyncio

    class ProbePage:
        def __init__(self, url: str = "about:blank"):
            self.url = url
            self.closed = False

        async def goto(self, url: str, **_kwargs):
            self.url = url

        async def reload(self, **_kwargs):
            return None

        async def close(self):
            self.closed = True

        async def evaluate(self, expr: str):
            # Static dead shell on dead_empty_shell (no spinner / no thinking indicator).
            if "mat-progress-spinner" in expr:
                return False
            return True

    probe_page = ProbePage()
    flushed: list[str] = []

    class FakeCtx:
        pages = []

        async def new_page(self):
            return probe_page

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    replies = {
        "dead_empty_shell": (1, ""),
        "real_unfinished": (2, "本轮工具调用次数已用尽，请回复继续。"),
    }

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    async def fake_sidebar(_pg, limit=12, timeout_s=90.0):
        return [
            {"chatId": "dead_empty_shell", "title": "空壳死会话"},
            {"chatId": "real_unfinished", "title": "真正未完成任务"},
        ]

    async def fake_extract(pg):
        return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))

    async def fake_wait_last(pg, **_kw):
        return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))[1]

    async def fake_flush(chat_id, _sender, _body, **_kw):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [])
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gemini_web_tools, "_wait_last_response_text", fake_wait_last)
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)

    res = await gemini_web_tools.trigger_auto_continue(
        _make_ctx(ws, tmp_path), delay_s=0, require_incomplete_reply=True
    )
    assert res["ok"] is True
    assert res["sent"] is True
    assert res["chatId"] == "real_unfinished"
    assert flushed == ["real_unfinished"]
    assert probe_page.closed is False


async def test_auto_continue_triggers_captcha_cooldown_on_google_sorry(ws, tmp_path, monkeypatch):
    import asyncio

    class SorryPage:
        def __init__(self):
            self.url = "about:blank"
            self.closed = False

        async def goto(self, _url: str, **_kwargs):
            self.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"

        async def title(self):
            return "Sorry..."

    sorry_page = SorryPage()
    connect_calls = 0

    class FakeCtx:
        pages = []

        async def new_page(self):
            return sorry_page

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        nonlocal connect_calls
        connect_calls += 1
        return FakeBrowser()

    gemini_web_tools._RISK_COOLDOWN_UNTIL = 0.0
    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [])
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))

    ctx = _make_ctx(ws, tmp_path)
    try:
        res1 = await gemini_web_tools.trigger_auto_continue(ctx, delay_s=0, require_incomplete_reply=True)
        assert res1["ok"] is False
        assert res1["skipped"] == "captcha:google.com/sorry"
        assert connect_calls == 1

        res2 = await gemini_web_tools.trigger_auto_continue(ctx, delay_s=0, require_incomplete_reply=True)
        assert res2["ok"] is False
        assert res2["skipped"] == "captcha_cooldown"
        assert connect_calls == 1
    finally:
        gemini_web_tools._RISK_COOLDOWN_UNTIL = 0.0


async def test_auto_continue_reuses_single_worker_tab_even_when_cloud_chat_generating(ws, tmp_path, monkeypatch):
    import asyncio

    class WorkerPage:
        def __init__(self, url: str):
            self.url = url
            self._gwb_worker_tab = True
            self.closed = False

        async def goto(self, url: str, **_kwargs):
            self.url = url

        async def reload(self, **_kwargs):
            return None

        async def close(self):
            self.closed = True

    worker_page = WorkerPage("https://gemini.google.com/app/chat_a_generating")
    new_page_calls = 0
    flushed: list[str] = []

    class FakeCtx:
        pages = [worker_page]

        async def new_page(self):
            nonlocal new_page_calls
            new_page_calls += 1
            return WorkerPage("about:blank")

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    replies = {
        "chat_a_generating": (1, ""),
        "chat_b_stopped": (2, "chat_b 任务进度：本轮工具调用次数已用尽，请回复继续。"),
    }

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    async def fake_sidebar(_pg, limit=12, timeout_s=90.0):
        return [
            {"chatId": "chat_a_generating", "title": "项目A"},
            {"chatId": "chat_b_stopped", "title": "项目B chat_b"},
        ]

    async def fake_extract(pg):
        return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))

    async def fake_wait_last(pg, **_kw):
        return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))[1]

    async def fake_flush(chat_id, _sender, _body, **_kw):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [worker_page])
    monkeypatch.setattr(
        gemini_web_tools,
        "_is_page_busy_streaming",
        lambda pg: asyncio.sleep(0, result=(gemini_web_tools._extract_chat_id(pg.url) == "chat_a_generating")),
    )
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gemini_web_tools, "_wait_last_response_text", fake_wait_last)
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)

    res = await gemini_web_tools.trigger_auto_continue(
        _make_ctx(ws, tmp_path), delay_s=0, require_incomplete_reply=True, context_hints=["chat_b"]
    )
    assert res["ok"] is True
    assert res["sent"] is True
    assert res["chatId"] == "chat_b_stopped"
    assert new_page_calls == 0
    assert worker_page.closed is False
    assert flushed == ["chat_b_stopped"]


async def test_auto_continue_yields_without_new_tab_when_driver_busy(ws, tmp_path, monkeypatch):
    import asyncio

    class DriverPage:
        def __init__(self):
            self.url = "https://gemini.google.com/app/neon_job"
            self._gwb_driver_busy = True
            self.closed = False

        async def close(self):
            self.closed = True

    driver_page = DriverPage()
    new_page_calls = 0

    class FakeCtx:
        pages = [driver_page]

        async def new_page(self):
            nonlocal new_page_calls
            new_page_calls += 1
            return DriverPage()

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [driver_page])
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=True))

    res = await gemini_web_tools.trigger_auto_continue(
        _make_ctx(ws, tmp_path), delay_s=0, require_incomplete_reply=True
    )
    assert res["ok"] is False
    assert res["skipped"] == "driver_busy"
    assert new_page_calls == 0
    assert driver_page.closed is False


async def test_driver_busy_lease_expires_and_recovers_worker_tab():
    import time

    class LeasePage:
        def __init__(self, wname: str):
            self.wname = wname

        async def evaluate(self, _expr: str):
            return self.wname

    expired_pg = LeasePage("__gwb_driver_busy__:1000")
    active_pg = LeasePage(f"__gwb_driver_busy__:{int(time.time() * 1000) + 60000}")

    assert await gemini_web_tools._is_driver_busy_page(expired_pg) is False
    assert await gemini_web_tools._is_gwb_worker_page(expired_pg) is True
    assert await gemini_web_tools._is_driver_busy_page(active_pg) is True
    assert await gemini_web_tools._is_gwb_worker_page(active_pg) is False


async def test_enqueue_and_flush_yields_when_only_page_is_driver_busy(ws, tmp_path, monkeypatch):
    import asyncio

    class DriverPage:
        def __init__(self):
            self.url = "https://gemini.google.com/app/neon_job"
            self._gwb_driver_busy = True
            self.navigated = 0

        async def goto(self, url: str, **_kwargs):
            self.url = url
            self.navigated += 1

    driver_page = DriverPage()
    new_page_calls = 0

    class FakeCtx:
        pages = [driver_page]

        async def new_page(self):
            nonlocal new_page_calls
            new_page_calls += 1
            return DriverPage()

    class FakeBrowser:
        contexts = [FakeCtx()]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser()

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda _b: [driver_page])
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))

    with pytest.raises(ToolError, match="driver_busy"):
        await gemini_web_tools.enqueue_and_flush_main_chat("chat_target_1", "Watcher", "done", wait_reply=False)
    assert new_page_calls == 0
    assert driver_page.navigated == 0


async def test_dispatcher_auto_continue_stops_retry_on_captcha_cooldown(ws, tmp_path, monkeypatch):
    import asyncio
    from gwb.tools import dispatcher as disp_mod

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(disp_mod, "TURN_AUTO_CONTINUE_RETRY_DELAYS_S", (0, 0, 0))
    calls = 0

    async def fake_ac(_ctx, **_kwargs):
        nonlocal calls
        calls += 1
        return {"ok": False, "skipped": "captcha_cooldown"}

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    disp._auto_continue_fn = fake_ac
    disp._schedule_auto_continue()
    assert disp._cur.task is not None
    await asyncio.wait_for(disp._cur.task, timeout=5.0)
    assert calls == 1


async def test_wake_gemini_guard_and_readonly_block(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _make_ctx(ws, tmp_path)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(Exception):
        schedule_tools._save_wake_job_config(
            {"Name": "bad-wake", "Prompt": "hi", "Schedule": "DAILY", "StartTime": "09:00", "Files": [str(outside)]},
            ctx=ctx,
        )
    with pytest.raises(Exception):
        schedule_tools._save_wake_job_config(
            {"Name": "bad-wake2", "Prompt": "hi", "Schedule": "DAILY", "StartTime": "09:00", "ReportDir": str(tmp_path / "outside_dir")},
            ctx=ctx,
        )

    monkeypatch.setattr(
        wake_gemini,
        "load_config",
        lambda: Config(connect="local", listen_port=7676, workspace=[str(ws)], emergency_readonly=True),
    )
    with pytest.raises(RuntimeError, match="read-only"):
        await wake_gemini.run_wake_job("any-job")


async def test_goal_loop_requires_write_guard_and_pause_saves_once(ws, tmp_path, monkeypatch):
    import asyncio
    from gwb.tools import goal_loop_tools

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _make_ctx(ws, tmp_path)
    disp = Dispatcher(ctx, HANDLERS)
    outside = tmp_path / "outside_wd"
    outside.mkdir()
    blocks, err = await disp.call(
        "goal_loop",
        {"Action": "start", "Name": "ro-wd", "Goal": "test", "Workdir": str(outside), "Background": False},
    )
    assert err

    saves = 0
    orig_save = goal_loop_tools._save_goal

    def counting_save(st):
        nonlocal saves
        saves += 1
        orig_save(st)

    monkeypatch.setattr(goal_loop_tools, "_save_goal", counting_save)
    stop_ev = asyncio.Event()
    gid = "gl_pausetest"
    goal_loop_tools._PAUSE_FLAGS[gid] = True
    state = {
        "goalId": gid,
        "name": "pause-check",
        "goal": "g",
        "workdir": None,
        "checkCommand": None,
        "successPattern": None,
        "cooldownSec": 40,
        "maxRounds": 2,
        "refreshEveryRounds": 0,
        "stagnationLimit": 2,
        "deleteOldOnRefresh": False,
        "cdpUrl": "http://127.0.0.1:9222",
        "launchEdge": False,
        "notifyOnDone": False,
        "status": "running",
        "rounds": [],
    }

    async def _stop_later():
        await asyncio.sleep(2.3)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_later())
    try:
        res = await goal_loop_tools._execute_goal_loop(ctx, state, stop_ev)
    finally:
        await stopper
        goal_loop_tools._PAUSE_FLAGS.pop(gid, None)
    assert res["status"] == "stopped"
    # Saved once when entering paused + once in finally (not once per second while paused).
    assert saves == 2


def test_bg_state_marks_stale_disk_running_as_interrupted(tmp_path, monkeypatch):
    from gwb.tools._bg_state import JsonStateStore

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    store = JsonStateStore("stale_test", "runId", active_statuses=("running", "watching"))
    (store.dir() / "r_old.json").write_text(
        json.dumps({"runId": "r_old", "status": "running", "startedAt": 1.0}),
        encoding="utf-8",
    )
    loaded = store.load("r_old")
    assert loaded is not None
    assert loaded["status"] == "interrupted"
    recent = store.list_recent(5)
    assert recent and recent[0]["status"] == "interrupted"


async def test_mcp_bridge_blocks_stdio_list_tools_in_readonly_and_bad_url_scheme(ws, tmp_path, monkeypatch):
    monkeypatch.setattr(
        mcp_bridge_tools,
        "_load_servers",
        lambda: {
            "stdio_srv": {"command": "echo", "args": ["hi"]},
            "bad_http": {"url": "file:///C:/Windows/win.ini"},
        },
    )
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("mcp_bridge", {"Action": "list_tools", "Server": "stdio_srv"})
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    rw_disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await rw_disp.call("mcp_bridge", {"Action": "list_tools", "Server": "bad_http"})
    assert err
    assert "http://" in blocks[0]["text"]


async def test_worktree_create_diff_discard_and_rules_and_notify(ws, tmp_path, monkeypatch):
    import subprocess
    from gwb.tools import notify_tools, rules_tools

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = ws / "repo_wt_e2e"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True, capture_output=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("git_worktree", {"Action": "create", "RepoPath": str(repo), "Name": "feat1"})
    assert not err, blocks
    blocks, err = await disp.call("git_worktree", {"Action": "diff", "RepoPath": str(repo), "Name": "feat1"})
    assert not err, blocks
    blocks, err = await disp.call("git_worktree", {"Action": "discard", "RepoPath": str(repo), "Name": "feat1"})
    assert not err, blocks

    # rules_tools: list succeeds and traversal name is rejected
    blocks, err = await disp.call("rules_skills", {"Action": "list"})
    assert not err, blocks
    blocks, err = await disp.call("rules_skills", {"Action": "read", "Kind": "rule", "Name": "../escape"})
    assert err

    # notify_tools: webhook POST to local test server
    received: list[dict] = []

    class _WebhookHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _WebhookHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        (tmp_path / "cfg").mkdir(parents=True, exist_ok=True)
        (tmp_path / "cfg" / "notify.json").write_text(
            json.dumps({"webhookUrl": f"http://127.0.0.1:{port}/hook"}),
            encoding="utf-8",
        )
        blocks, err = await disp.call("notify_user", {"Title": "Hi", "Body": "Body", "Channel": "webhook"})
        assert not err, blocks
        assert len(received) == 1
        assert "Hi" in received[0]["text"]["content"]
    finally:
        srv.shutdown()
        srv.server_close()


async def test_explicit_auto_continue_retries_after_still_generating_and_driver_busy(ws, tmp_path, monkeypatch):
    import asyncio
    from gwb.tools import gemini_auto_continue

    monkeypatch.setattr(gemini_auto_continue, "_EXPLICIT_RETRY_DELAY_S", 0.0)
    spawned: list[asyncio.Task] = []
    orig_spawn = gemini_web_tools._spawn_bg

    def capture_spawn(coro):
        t = orig_spawn(coro)
        spawned.append(t)
        return t

    monkeypatch.setattr(gemini_web_tools, "_spawn_bg", capture_spawn)

    outcomes = [
        {"ok": False, "skipped": "still_generating", "chatId": "c1"},
        {"ok": False, "skipped": "driver_busy"},
        {"ok": True, "sent": True, "chatId": "c1"},
    ]
    seen_delays: list[float] = []

    async def fake_trigger(_ctx, **kwargs):
        seen_delays.append(kwargs["delay_s"])
        return outcomes.pop(0)

    monkeypatch.setattr(gemini_web_tools, "trigger_auto_continue", fake_trigger)
    ctx = _make_ctx(ws, tmp_path)
    await gemini_auto_continue._handle_auto_continue(
        ctx, {"ChatId": "c1", "DelaySec": 6}, "http://127.0.0.1:9222", False
    )
    assert len(spawned) == 1
    await asyncio.wait_for(spawned[0], timeout=5.0)
    assert seen_delays == [6.0, 0.0, 0.0]

    # Risk/cooldown stops immediately without retrying.
    seen_delays.clear()
    outcomes[:] = [{"ok": False, "skipped": "captcha_cooldown"}, {"ok": True, "sent": True}]
    await gemini_auto_continue._handle_auto_continue(
        ctx, {"ChatId": "c1", "DelaySec": 5}, "http://127.0.0.1:9222", False
    )
    await asyncio.wait_for(spawned[-1], timeout=5.0)
    assert seen_delays == [5.0]


async def test_explicit_auto_continue_without_chat_id_blocks_wrong_chat_and_matches_topic(
    ws, tmp_path, monkeypatch
):
    import asyncio

    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def evaluate(self, _expr: str):
            return True

        async def goto(self, url: str, **_kwargs):
            self.url = url

        async def reload(self, **_kwargs):
            return None

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    page = FakePage("https://gemini.google.com/u/1/app/6024f3fb390ccef0")
    sidebar = [{"chatId": "6024f3fb390ccef0", "title": "【主对话】毛选长视频自动化"}]
    contexts = {
        "6024f3fb390ccef0": "正在渲染毛选V11 24章分镜与FFmpeg",
        "692affcd4d258bc8": "Alpha挖矿自动化评估 GBR DEU",
    }
    flushed = []

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser([page])

    async def fake_flush(chat_id, sender, body, **_kw):
        flushed.append((chat_id, body))
        return {"chatId": chat_id, "coalescedCount": 1}

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", lambda _pg, limit=12: asyncio.sleep(0, result=sidebar))
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", lambda _pg, timeout_s=45.0: asyncio.sleep(0, result=True))
    monkeypatch.setattr(
        gemini_web_tools,
        "_read_chat_context_text",
        lambda pg: asyncio.sleep(0, result=contexts.get(gemini_web_tools._extract_chat_id(pg.url) or "", "")),
    )
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)

    ctx = _make_ctx(ws, tmp_path)
    res_block = await gemini_web_tools.trigger_auto_continue(
        ctx,
        chat_id=None,
        prompt="继续执行Alpha挖矿主控首轮闭环",
        delay_s=0,
        require_incomplete_reply=False,
    )
    assert res_block["ok"] is False
    assert res_block["skipped"] == "chat_id_required_unmatched"
    assert flushed == []

    sidebar.append({"chatId": "692affcd4d258bc8", "title": "【主对话】Alpha挖矿自动化评估"})
    res_hit = await gemini_web_tools.trigger_auto_continue(
        ctx,
        chat_id=None,
        prompt="继续执行Alpha挖矿主控首轮闭环",
        delay_s=0,
        require_incomplete_reply=False,
    )
    assert res_hit["sent"] is True
    assert res_hit["chatId"] == "692affcd4d258bc8"
    assert flushed == [("692affcd4d258bc8", "继续执行Alpha挖矿主控首轮闭环")]


async def test_scan_sidebar_blocks_hints_fallback_and_matches_chat_context(ws, tmp_path, monkeypatch):
    import asyncio

    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def evaluate(self, _expr: str):
            return True

        async def goto(self, url: str, **_kwargs):
            self.url = url

        async def reload(self, **_kwargs):
            return None

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    page = FakePage("https://gemini.google.com/u/1/app/6024f3fb390ccef0")
    sidebar = [
        {"chatId": "6024f3fb390ccef0", "title": "【主对话】毛选长视频"},
        {"chatId": "692affcd4d258bc8", "title": "【主对话】量化任务"},
    ]
    replies = {
        "6024f3fb390ccef0": "本轮工具调用已用尽，请回复继续。",
        "692affcd4d258bc8": "已汇总完毕，本轮配额已耗尽。",
    }
    contexts = {
        "6024f3fb390ccef0": "D:\\gemini\\bilibili_maoxuan_longform",
        "692affcd4d258bc8": "D:\\AIWorker\\research_gbr_deu\\miner_24h_daemon.py",
    }
    flushed = []

    async def fake_connect(_p, _cdp_url, _launch):
        return FakeBrowser([page])

    async def fake_flush(chat_id, sender, body, **_kw):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", lambda _pg, limit=12, timeout_s=90.0: asyncio.sleep(0, result=sidebar))
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", lambda _pg, limit=12: asyncio.sleep(0, result=sidebar))
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", lambda _pg: asyncio.sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(
        gemini_web_tools,
        "_wait_last_response_text",
        lambda pg, **_kw: asyncio.sleep(0, result=replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", "")),
    )
    monkeypatch.setattr(
        gemini_web_tools,
        "_read_chat_context_text",
        lambda pg: asyncio.sleep(0, result=contexts.get(gemini_web_tools._extract_chat_id(pg.url) or "", "")),
    )
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)

    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(
        ctx,
        delay_s=0,
        require_incomplete_reply=True,
        context_hints=["AIWorker", "research_gbr_deu"],
        allow_unmatched_fallback=True,
    )
    assert res["sent"] is True
    assert res["chatId"] == "692affcd4d258bc8"
    assert flushed == ["692affcd4d258bc8"]

    flushed.clear()
    contexts["692affcd4d258bc8"] = "completely_unrelated"
    res2 = await gemini_web_tools.trigger_auto_continue(
        ctx,
        delay_s=0,
        require_incomplete_reply=True,
        context_hints=["AIWorker", "research_gbr_deu"],
        allow_unmatched_fallback=True,
    )
    assert res2.get("sent") is not True
    assert flushed == []


async def test_dispatcher_binds_chat_id_cancels_dupes_and_disables_fallback_with_waited(ws, tmp_path, monkeypatch):
    import asyncio
    import types
    from gwb.tools import dispatcher as dispatcher_mod
    from gwb.tools.dispatcher import text

    monkeypatch.setattr(dispatcher_mod, "TURN_AUTO_CONTINUE_RETRY_DELAYS_S", (0.0, 0.0, 0.0))
    monkeypatch.setattr(dispatcher_mod, "TURN_BG_POLL_S", 0.01)

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True
    ex = types.SimpleNamespace(id="e-alpha", status="running")
    ctx.executions = types.SimpleNamespace(get=lambda i: ex if i == "e-alpha" else None)

    async def ok_handler(_ctx, _args):
        return [text("ok")]

    async def exec_handler(_ctx, _args):
        return [text('{"execution_id": "e-alpha", "status": "running"}')]

    disp = Dispatcher(
        ctx,
        {"gemini_web_agents": ok_handler, "execute": exec_handler, "read_file": ok_handler},
    )
    calls = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None, allow_unmatched_fallback=False, chat_id=None, prompt=None):
        calls.append({"chat_id": chat_id, "fallback": allow_unmatched_fallback, "prompt": prompt})
        if prompt and len(calls) < 3:
            return {"ok": False, "skipped": "no_main_chat"}
        return {"ok": True, "sent": True, "chatId": chat_id or "c-fallback"}

    disp._auto_continue_fn = fake_auto

    await disp.call("read_file", {"Path": str(ws / "miner.py")})
    await disp.call("gemini_web_agents", {"Action": "tag_main", "ChatId": "692affcd4d258bc8"})
    await disp.call("execute", {})
    await asyncio.sleep(0.05)
    ex.status = "done"
    await disp._auto_task

    assert calls
    assert all(c["chat_id"] == "692affcd4d258bc8" for c in calls)
    assert all(c["fallback"] is False for c in calls)

    gate = asyncio.Event()

    async def slow_auto(_ctx, **_kw):
        await gate.wait()
        return {"ok": True, "sent": True, "chatId": "692affcd4d258bc8"}

    disp._auto_continue_fn = slow_auto
    await disp.call("read_file", {"Path": str(ws / "miner.py")})
    pending_task = disp._auto_task
    assert pending_task is not None and not pending_task.done()
    await disp.call("gemini_web_agents", {"Action": "auto_continue", "ChatId": "692affcd4d258bc8"})
    await asyncio.sleep(0)
    assert pending_task.cancelled()


async def test_wait_idle_before_send_does_not_reload_on_old_complete_or_brief_busy(monkeypatch):
    import asyncio

    real_sleep = asyncio.sleep

    async def fast_sleep(_sec, result=None):
        return result

    class BusyPage:
        def __init__(self, stuck_result):
            self.url = "https://gemini.google.com/u/1/app/692affcd4d258bc8"
            self.reloaded = 0
            self._stuck_result = stuck_result

        async def evaluate(self, _expr: str):
            return self._stuck_result

        async def reload(self, **_kwargs):
            self.reloaded += 1

    pg = BusyPage({"stuck": False, "len": 120})
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: real_sleep(0, result=True))
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    ok = await gemini_web_tools._wait_idle_before_send(pg, timeout_s=0.05)
    assert ok is False
    assert pg.reloaded == 0

    pg2 = BusyPage({"stuck": True, "len": 120})
    gemini_web_tools._LAST_STUCK_RELOAD_AT = 0.0
    ticks = 0

    async def fake_gen(_pg):
        nonlocal ticks
        ticks += 1
        return ticks <= 3

    monkeypatch.setattr(gemini_web_tools, "_is_generating", fake_gen)
    ok2 = await gemini_web_tools._wait_idle_before_send(pg2, timeout_s=1.0)
    assert ok2 is True
    assert pg2.reloaded == 0


def test_checkpoint_restore_handles_dir_entries_and_skips_reparse(ws, tmp_path, monkeypatch):
    import zipfile

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    proj = ws / "proj_dirs"
    (proj / "sub").mkdir(parents=True)
    (proj / "sub" / "ok.txt").write_text("v1", encoding="utf-8")
    checkpoint_tools._create_checkpoint_sync(proj, "snap_dir", 10)

    # Inject explicit zip directory entry ("sub/") and mutate ok.txt before restore
    zip_path = checkpoint_tools._ckpt_root(str(proj)) / "snap_dir.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("sub/", b"")
        zf.writestr("sub/ok.txt", b"restored_v1")
        zf.writestr("sub/evil.txt", b"should_skip")
    (proj / "sub" / "ok.txt").write_text("dirty", encoding="utf-8")

    # Skip entries whose path traverses a reparse point without touching outside files
    orig_is_reparse = checkpoint_tools._is_reparse
    monkeypatch.setattr(
        checkpoint_tools,
        "_is_reparse",
        lambda p: p.name == "evil.txt" or orig_is_reparse(p),
    )

    res = checkpoint_tools._restore_checkpoint_sync(proj, "snap_dir", 10)
    assert res["ok"] is True
    assert res["restoredFiles"] == 1
    assert (proj / "sub" / "ok.txt").read_text(encoding="utf-8") == "restored_v1"
    assert not (proj / "sub" / "evil.txt").exists()


async def test_task_watcher_subchat_and_push_use_wait_reply_false_and_retry(ws, tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(watcher_tools, "_CALLBACK_RETRY_DELAY_S", 0.01)
    toasts = []
    monkeypatch.setattr(watcher_tools, "notify_message", lambda t, b, *_a, **_kw: toasts.append((t, b)))

    attempts = []

    async def flaky_enqueue(chat_id, sender, body, **kwargs):
        attempts.append({"chat_id": chat_id, "wait_reply": kwargs.get("wait_reply")})
        if len(attempts) == 1:
            raise ToolError("driver_busy: tab occupied")
        return {"chatId": chat_id, "url": "u", "coalescedCount": 1}

    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", flaky_enqueue)

    watch_dir = ws / "w_retry"
    watch_dir.mkdir()
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "task_watcher",
        {
            "Action": "watch",
            "Name": "retry_push",
            "TargetType": "file_watch",
            "WatchPath": str(watch_dir),
            "CallbackMode": "push_main_chat",
            "MainChatId": "main_chat_888",
            "PollIntervalSec": 2,
            "Background": True,
        },
    )
    assert not err, blocks[0]["text"]
    wid = json.loads(blocks[0]["text"])["watcherId"]

    (watch_dir / "done.flag").write_text("ok", encoding="utf-8")
    for _ in range(30):
        await asyncio.sleep(0.1)
        st_blocks, _ = await disp.call("task_watcher", {"Action": "status", "WatcherId": wid})
        st = json.loads(st_blocks[0]["text"])
        if st["status"] != "watching":
            break
    assert st["status"] == "triggered"
    assert st["callbackDelivered"] == "push_main_chat:main_chat_888"
    assert len(attempts) == 2
    assert all(a["wait_reply"] is False for a in attempts)
    assert all(": failed" not in t[0] for t in toasts)


async def test_goal_loop_tolerates_transient_timeout_and_continues(ws, tmp_path, monkeypatch):
    from gwb.tools import goal_loop_tools

    async def _fast_sleep(_s):
        return None

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(goal_loop_tools.asyncio, "sleep", _fast_sleep)
    toasts = []
    monkeypatch.setattr(goal_loop_tools, "notify_message", lambda t, b, *_a, **_kw: toasts.append(t))

    calls = 0

    async def flaky_send(*_a, **_kw):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise ToolError("等待超时 180s")
        return {"chatId": "cid_ok", "url": "u", "title": "", "reply": "GOAL_ACHIEVED", "deleted": False}

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", flaky_send)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "g-transient",
            "Goal": "keep going on timeout",
            "SuccessPattern": "GOAL_ACHIEVED",
            "MaxRounds": 5,
            "CooldownSec": 40,
            "Background": False,
        },
    )
    assert not err, blocks[0]["text"]
    res = json.loads(blocks[0]["text"])
    assert res["status"] == "completed", res
    assert calls == 3
    assert len(res["rounds"]) == 3
    assert "transientError" in res["rounds"][0]
    assert all("failed" not in t for t in toasts)

    # Consecutive transient errors hitting _MAX_CONSECUTIVE_TRANSIENT still fail cleanly
    async def always_busy(*_a, **_kw):
        raise ToolError("driver_busy")

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", always_busy)
    blocks2, err2 = await disp.call(
        "goal_loop",
        {
            "Action": "start",
            "Name": "g-hard-busy",
            "Goal": "all busy",
            "MaxRounds": 5,
            "CooldownSec": 40,
            "Background": False,
        },
    )
    assert not err2
    res2 = json.loads(blocks2[0]["text"])
    assert res2["status"] == "failed"


async def test_autopilot_foreground_default_silent_background_notifies(ws, tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    toasts = []
    monkeypatch.setattr(autopilot_tools, "notify_message", lambda t, b, *_a, **_kw: toasts.append(t))
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # Foreground failing step without NotifyOnDone stays silent (no popup toast)
    blocks, _ = await disp.call(
        "autopilot_run",
        {
            "Action": "run",
            "Background": False,
            "StopOnError": True,
            "Steps": [{"Tool": "read_file", "Args": {"Path": str(ws / "does_not_exist.txt")}}],
        },
    )
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "failed"
    assert toasts == []

    # Background run defaults to NotifyOnDone=True
    target = ws / "ap_bg.txt"
    blocks2, err2 = await disp.call(
        "autopilot_run",
        {
            "Action": "run",
            "Background": True,
            "Steps": [{"Tool": "write_file", "Args": {"Path": str(target), "Content": "ok", "Overwrite": True}}],
        },
    )
    assert not err2
    rid = json.loads(blocks2[0]["text"])["runId"]
    for _ in range(30):
        await asyncio.sleep(0.05)
        st_blocks, _ = await disp.call("autopilot_run", {"Action": "status", "RunId": rid})
        if json.loads(st_blocks[0]["text"])["status"] != "running":
            break
    assert len(toasts) == 1
    assert "completed" in toasts[0]


def test_auto_continue_reply_hash_trimmed_in_memory_and_on_disk(tmp_path, monkeypatch):
    from gwb.tools import gemini_auto_continue

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH.clear()
    monkeypatch.setattr(gemini_auto_continue, "_REPLY_HASH_LOADED", True)
    try:
        for i in range(75):
            gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH[f"chat_{i}"] = f"hash_{i}"
        gemini_auto_continue._save_reply_hashes()

        assert len(gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH) == 50
        assert "chat_0" not in gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH
        assert "chat_74" in gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH
        saved = json.loads(gemini_auto_continue._reply_hash_path().read_text(encoding="utf-8"))
        assert len(saved) == 50
        assert "chat_24" not in saved and "chat_25" in saved
    finally:
        gemini_auto_continue._AUTO_CONTINUED_REPLY_HASH.clear()
