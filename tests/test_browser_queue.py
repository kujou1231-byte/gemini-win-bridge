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


def test_extract_chat_id_and_app_base_url_with_account_prefix():
    from gwb.tools.gemini_mailbox import _app_base_url, _extract_chat_id

    assert _extract_chat_id("/u/1/app/aaaa1111bbbb2222?pageId=none&pli=1") == "aaaa1111bbbb2222"
    assert _extract_chat_id("https://gemini.google.com/u/1/app/aaaa1111bbbb2222") == "aaaa1111bbbb2222"
    assert _extract_chat_id("/app/download") is None
    assert _extract_chat_id("/u/1/app/settings") is None
    assert _app_base_url("https://gemini.google.com/u/1/app?pageId=none&pli=1") == "https://gemini.google.com/u/1/app"
    assert _app_base_url("https://gemini.google.com/u/1/app/aaaa1111bbbb2222") == "https://gemini.google.com/u/1/app"
    assert _app_base_url("https://gemini.google.com/app/aaaa1111bbbb2222") == "https://gemini.google.com/app"


async def test_wait_sidebar_chats_no_toggle_all_spam_and_supports_u1(monkeypatch):
    from gwb.tools import gemini_web_tools as gwt

    clicks: list[str] = []

    class FakeBtn:
        def __init__(self, aria: str, text_val: str):
            self._aria = aria
            self._text = text_val

        async def get_attribute(self, name: str):
            return self._aria if name == "aria-label" else None

        async def inner_text(self, timeout: int = 300):
            return self._text

        async def click(self, timeout: int = 2000):
            clicks.append(self._aria)

    class FakeLoc:
        def __init__(self, visible: bool):
            self._visible = visible
            self.first = self

        async def is_visible(self, timeout: int = 200):
            return self._visible

    class FakePage:
        url = "https://gemini.google.com/u/1/app?pageId=none&pli=1"

        def __init__(self, items, link_visible=False):
            self._items = items
            self._link_visible = link_visible

        def locator(self, _sel: str):
            return FakeLoc(self._link_visible)

        async def evaluate(self, _js: str):
            return self._items

    # 1. Even if sidebar is empty, Toggle All button ("展开/收起“全部”") must never be clicked,
    #    and normal menu button is clicked at most once across the entire poll loop.
    toggle_all = FakeBtn("展开/收起“全部”", "全部")
    monkeypatch.setattr(gwt, "_find_first_visible", lambda *_a, **_k: asyncio.sleep(0, result=toggle_all))
    empty_page = FakePage([], link_visible=False)
    assert await gwt._wait_sidebar_chats(empty_page, timeout_s=0.15, poll_s=0.03) == []
    assert clicks == []

    open_btn = FakeBtn("Open sidebar", "")
    monkeypatch.setattr(gwt, "_find_first_visible", lambda *_a, **_k: asyncio.sleep(0, result=open_btn))
    assert await gwt._wait_sidebar_chats(empty_page, timeout_s=0.15, poll_s=0.03) == []
    assert clicks == ["Open sidebar"]

    # 2. /u/1/app links are parsed and keep /u/1/app base URL, while /app/download is filtered out.
    pg_u1 = FakePage(
        [
            {"href": "/u/1/app/cccc3333dddd4444?pageId=none&pli=1", "title": "Project Chat"},
            {"href": "/u/1/app/download", "title": "Download"},
        ],
        link_visible=True,
    )
    chats = await gwt._wait_sidebar_chats(pg_u1, timeout_s=0.2, poll_s=0.05)
    assert chats == [
        {
            "chatId": "cccc3333dddd4444",
            "title": "Project Chat",
            "url": "https://gemini.google.com/u/1/app/cccc3333dddd4444",
        }
    ]


def test_turn_bucket_skips_interpreters_and_handles_quoted_spaces(tmp_path: Path):
    proj = tmp_path / "My Project" / "sub"
    proj.mkdir(parents=True)
    ctx = _make_ctx([tmp_path], tmp_path)
    disp = Dispatcher(ctx, {})

    b1 = disp._turn_bucket_for_args(
        "run_command",
        {
            "CommandLine": (
                r"& 'C:\Users\alice\AppData\Local\Programs\Python\Python314\python.exe' "
                f"'{proj / 'run_worker.py'}'"
            )
        },
    )
    assert b1 is not None
    assert "alice" not in b1.lower()
    assert "python" not in b1.lower()
    assert os.path.normcase(str(tmp_path.resolve())) in b1


async def test_non_gemini_tabs_never_closed_or_hijacked(monkeypatch):
    from gwb.tools import gemini_web_tools as gwt

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.closed = False

        def is_closed(self) -> bool:
            return self.closed

        async def close(self) -> None:
            self.closed = True

        async def evaluate(self, _expr: str):
            return ""

    class FakeCtx:
        def __init__(self, pages: list[FakePage]):
            self._pages = pages
            self.created: list[FakePage] = []

        async def new_page(self) -> FakePage:
            pg = FakePage("about:blank")
            self._pages.append(pg)
            self.created.append(pg)
            return pg

    class FakeBrowser:
        def __init__(self, pages: list[FakePage]):
            self._pages = pages
            self.contexts = [FakeCtx(pages)]

    monkeypatch.setattr(gwt.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gwt, "_is_page_busy_streaming", lambda _pg: asyncio.sleep(0, result=False))

    keep_gem = FakePage("https://gemini.google.com/u/1/app/aaaa1111bbbb2222")
    extra_gem = FakePage("https://gemini.google.com/u/1/app/cccc3333dddd4444")
    blank = FakePage("about:blank")
    flow_pg = FakePage("https://flow.google.com/project/p1")
    nb_pg = FakePage("https://notebook.google.com/notebook/n1")
    browser = FakeBrowser([keep_gem, extra_gem, blank, flow_pg, nb_pg])

    closed = await gwt._close_extra_tabs(browser, keep_gem)
    assert closed == 2
    assert extra_gem.closed is True
    assert blank.closed is True
    assert flow_pg.closed is False
    assert nb_pg.closed is False

    # When only non-Gemini tabs exist, neither primary nor worker page hijacks Flow/Notebook.
    only_ext = FakeBrowser([flow_pg, nb_pg])
    primary = await gwt._get_or_create_primary_page(only_ext)
    assert primary not in (flow_pg, nb_pg)
    assert flow_pg.closed is False and nb_pg.closed is False

    only_ext2 = FakeBrowser([flow_pg, nb_pg])
    worker = await gwt._get_or_create_gwb_worker_page(only_ext2)
    assert worker is not None and worker not in (flow_pg, nb_pg)
    assert flow_pg.closed is False and nb_pg.closed is False


async def test_per_port_cdp_locks_and_leases_are_isolated():
    lock_9222 = browser_tools.cdp_lock_for("http://127.0.0.1:9222")
    lock_9223 = browser_tools.cdp_lock_for("http://127.0.0.1:9223")
    assert lock_9222 is browser_tools.CDP_PAGE_LOCK
    assert lock_9223 is not lock_9222

    # Concurrent acquisition on 9222 and 9223 must not block each other.
    l_9222 = await browser_tools.acquire_cdp_lease(
        owner="douyin-9222", ttl_s=10.0, wait_timeout_s=1.0, cdp_url="http://127.0.0.1:9222"
    )
    l_9223 = await browser_tools.acquire_cdp_lease(
        owner="alpha-9223", ttl_s=10.0, wait_timeout_s=0.3, cdp_url="http://127.0.0.1:9223"
    )
    try:
        assert lock_9222.locked() is True
        assert lock_9223.locked() is True
        st_9222 = browser_tools.cdp_queue_status("http://127.0.0.1:9222")
        st_9223 = browser_tools.cdp_queue_status("http://127.0.0.1:9223")
        assert st_9222["lease"]["owner"] == "douyin-9222"
        assert st_9223["lease"]["owner"] == "alpha-9223"

        # Passing mismatched cdp_url must not release the other port's ticket.
        mismatch = await browser_tools.release_cdp_lease(l_9223["ticket"], cdp_url="http://127.0.0.1:9222")
        assert mismatch["released"] is False
        assert lock_9223.locked() is True
    finally:
        rel_9222 = await browser_tools.release_cdp_lease(l_9222["ticket"])
        rel_9223 = await browser_tools.release_cdp_lease(l_9223["ticket"])
        assert rel_9222["released"] is True
        assert rel_9223["released"] is True
    assert lock_9222.locked() is False
    assert lock_9223.locked() is False


async def test_profile_dir_for_port_isolation(monkeypatch):
    from gwb.tools.dispatcher import ToolError

    p_9223 = browser_tools._profile_dir_for_port(9223)
    assert p_9223 == r"D:\gemini\edge_alpha_9223_profile"

    p_9222 = browser_tools._profile_dir_for_port(9222)
    assert p_9222 != p_9223

    orig_exists = Path.exists

    def fake_exists(self: Path) -> bool:
        if os.path.normcase(str(self)) == os.path.normcase(r"D:\gemini\edge_test_profile"):
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    assert browser_tools._profile_dir_for_port(9222) == browser_tools._default_profile_dir()

    p_9224 = browser_tools._profile_dir_for_port(9224)
    assert p_9224 == str(Path(browser_tools._default_profile_dir()).parent / "edge_profile_9224")
    assert len({p_9223, browser_tools._default_profile_dir(), p_9224}) == 3

    class FailChromium:
        async def connect_over_cdp(self, _url, timeout=None):
            raise ConnectionRefusedError("ECONNREFUSED")

    class FailPW:
        chromium = FailChromium()

    monkeypatch.setattr(browser_tools, "_evict_hung_zombie_pages", lambda _u: [])
    with pytest.raises(ToolError, match="--remote-debugging-port=9223"):
        await browser_tools._connect_cdp(FailPW(), "http://127.0.0.1:9223", False)


async def test_cdp_ports_touched_and_per_port_command_locking(tmp_path: Path, monkeypatch):
    assert browser_tools.cdp_ports_touched("curl http://127.0.0.1:9222/json/list") == [9222]
    assert browser_tools.cdp_ports_touched("curl http://127.0.0.1:9223/json/list") == [9223]
    assert browser_tools.cdp_ports_touched("python a.py --url http://localhost:9223") == [9223]
    assert browser_tools.cdp_ports_touched("msedge.exe --remote-debugging-port = 9223") == [9223]
    assert browser_tools.cdp_ports_touched("python a.py connect_over_cdp") == [9222]
    assert browser_tools.cdp_ports_touched("pw.chromium.connect_over_cdp('http://127.0.0.1:9223')") == [9223]
    assert browser_tools.cdp_ports_touched(
        "curl http://127.0.0.1:9223/json && curl http://localhost:9222/json"
    ) == [9222, 9223]
    assert browser_tools.cdp_ports_touched("echo hello world") == []

    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _make_ctx([ws], tmp_path)
    ctx.config.shell = "powershell"
    started_cmds: list[str] = []

    async def fake_start(_tasks, sid, cmd, shell, is_daemon, cwd, summary, extra_registry=None):
        started_cmds.append(cmd)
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
        return None

    monkeypatch.setattr(command_tools.runner, "resolve_shell", lambda _s: "powershell")
    monkeypatch.setattr(command_tools.runner, "start", fake_start)
    monkeypatch.setattr(command_tools.runner, "wait", fake_wait)

    lease_9222 = await browser_tools.acquire_cdp_lease(
        owner="hold-9222", ttl_s=10.0, wait_timeout_s=2.0, cdp_url="http://127.0.0.1:9222"
    )
    try:
        # 9223 command must not wait on 9222 lock.
        blocks = await asyncio.wait_for(
            command_tools._run_command(
                ctx,
                {
                    "CommandLine": "Invoke-RestMethod http://127.0.0.1:9223/json/list",
                    "toolSummary": "Check 9223 CDP",
                },
            ),
            timeout=1.0,
        )
        assert json.loads(blocks[0]["text"])["status"] == "done"
        assert len(started_cmds) == 1

        # Multi-port command touching both 9222 and 9223 must wait until 9222 is released.
        both_task = asyncio.create_task(
            command_tools._run_command(
                ctx,
                {
                    "CommandLine": "curl http://127.0.0.1:9222/json && curl http://127.0.0.1:9223/json",
                    "toolSummary": "Check both CDP",
                },
            )
        )
        await asyncio.sleep(0.06)
        assert len(started_cmds) == 1
    finally:
        await browser_tools.release_cdp_lease(lease_9222["ticket"])
    await asyncio.wait_for(both_task, timeout=1.0)
    assert len(started_cmds) == 2


def test_http_cdp_queue_port_and_cdp_url_passthrough(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _make_ctx([ws], tmp_path)
    app = build_http_app(ctx, ctx.config)
    with TestClient(app) as client:
        r_acq = client.post(
            "/cdp-queue/acquire",
            json={"owner": "alpha-9223", "ttlSec": 10, "port": 9223},
        )
        assert r_acq.status_code == 200
        data = r_acq.json()
        assert data["port"] == 9223
        ticket = data["ticket"]

        # 9222 stays unlocked while 9223 holds a lease.
        assert client.get("/cdp-queue/status").json()["locked"] is False
        st_9223 = client.get("/cdp-queue/status?port=9223").json()
        assert st_9223["locked"] is True
        assert st_9223["lease"]["ticket"] == ticket

        # Ticket-only release works across ports.
        r_rel = client.post("/cdp-queue/release", json={"ticket": ticket})
        assert r_rel.status_code == 200
        assert r_rel.json()["released"] is True
        assert client.get("/cdp-queue/status?cdpUrl=http://127.0.0.1:9223").json()["locked"] is False


async def test_gemini_web_tools_9223_not_blocked_by_9222_lock(monkeypatch):
    from gwb.tools import gemini_web_tools as gwt

    class FakePage:
        url = "https://gemini.google.com/app"

        async def title(self):
            return "Gemini"

    class FakeBrowser:
        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(gwt, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gwt.browser_tools, "_connect_cdp", lambda *_a: asyncio.sleep(0, result=FakeBrowser()))
    monkeypatch.setattr(gwt.browser_tools, "_all_pages", lambda _b: [FakePage()])
    monkeypatch.setattr(gwt.browser_tools, "_page_jpeg_b64", lambda _p: asyncio.sleep(0, result="aW1n"))
    monkeypatch.setattr(gwt, "_page_state_issue", lambda _p: asyncio.sleep(0, result=None))
    monkeypatch.setattr(gwt, "_find_first_visible", lambda *_a, **_k: asyncio.sleep(0, result=object()))

    lease_9222 = await browser_tools.acquire_cdp_lease(
        owner="hold-9222", ttl_s=10.0, wait_timeout_s=2.0, cdp_url="http://127.0.0.1:9222"
    )
    try:
        blocks = await asyncio.wait_for(
            gwt._handle_inspect("http://127.0.0.1:9223", False),
            timeout=1.0,
        )
        assert "Target URL: https://gemini.google.com/app" in blocks[0]["text"]
    finally:
        await browser_tools.release_cdp_lease(lease_9222["ticket"])


async def test_auto_continue_chat_cdp_registry_routing_and_sidebar_isolation(ws, tmp_path, monkeypatch):
    from gwb.tools import gemini_mailbox as gm
    from gwb.tools import gemini_web_tools as gwt

    cfg_dir = tmp_path / "gwb_cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))

    # 1. Registry merges web_sessions.json and wake-jobs/*.json, preserving cdpUrl on metadata updates.
    gm._upsert_session(
        "douyin_chat_9222",
        parent_session="Douyin",
        role="Main",
        title="【主对话】抖音项目",
        url="https://gemini.google.com/app/douyin_chat_9222",
        cdp_url="http://127.0.0.1:9222",
    )
    gm._upsert_session(
        "douyin_chat_9222",
        parent_session="Douyin",
        role="Main",
        title="【主对话】抖音项目",
        url="https://gemini.google.com/app/douyin_chat_9222",
    )
    gm.bind_chat_cdp_url("alpha_chat_9223_sub", "http://127.0.0.1:9223")
    wake_dir = cfg_dir / "wake-jobs"
    wake_dir.mkdir(parents=True, exist_ok=True)
    (wake_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps({"alphaChatId": "alpha_chat_9223", "cdpUrl": "http://127.0.0.1:9223"}),
        encoding="utf-8",
    )

    reg = gm.chat_cdp_registry()
    assert reg["douyin_chat_9222"] == "http://127.0.0.1:9222"
    assert reg["alpha_chat_9223_sub"] == "http://127.0.0.1:9223"
    assert reg["alpha_chat_9223"] == "http://127.0.0.1:9223"
    assert gm.resolve_chat_cdp_url("alpha_chat_9223") == "http://127.0.0.1:9223"
    assert gm.resolve_chat_cdp_url("unbound_chat") is None

    # 2. trigger_auto_continue auto-routes alpha_chat_9223 to 9223, rejects mismatch,
    #    and on 9222 sidebar scan skips 9223 chats without switching into them!
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.visited: list[str] = []

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            return None

        async def goto(self, url: str, **_kwargs):
            self.visited.append(url)
            self.url = url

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

    page_9222 = FakePage("https://gemini.google.com/app/douyin_chat_9222")
    page_9223 = FakePage("https://gemini.google.com/app/alpha_chat_9223")
    connect_calls: list[str] = []
    switched_cids: list[str] = []
    flushed: list[tuple[str, str]] = []

    async def fake_connect(_p, cdp_url, _launch):
        connect_calls.append(cdp_url)
        return FakeBrowser([page_9223 if ":9223" in cdp_url else page_9222])

    async def fake_switch(pg, cid):
        if cid:
            switched_cids.append(cid)
            pg.url = f"https://gemini.google.com/app/{cid}"

    async def fake_sidebar(_pg, limit=12):
        # Shared Google sidebar has 9223 Alpha chat at the very top!
        return [
            {"chatId": "alpha_chat_9223", "title": "Alpha Mining"},
            {"chatId": "douyin_chat_9222", "title": "抖音剪辑"},
        ]

    replies = {
        "alpha_chat_9223": "Alpha 本轮配额已耗尽，请继续。",
        "douyin_chat_9222": "抖音剪辑步骤未完成，请回复继续。",
    }

    async def fake_extract(pg):
        cid = gwt._extract_chat_id(pg.url) or ""
        return (1, replies.get(cid, ""))

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append((chat_id, kwargs.get("cdp_url", "")))
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_s, result=None):
        return result

    async def _ret_true(*_a, **_k):
        return True

    async def _ret_false(*_a, **_k):
        return False

    monkeypatch.setattr(gwt, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gwt.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gwt.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gwt, "_switch_chat_spa", fake_switch)
    monkeypatch.setattr(gwt, "_read_sidebar_chats", fake_sidebar)
    monkeypatch.setattr(gwt, "_wait_idle_before_send", _ret_true)
    monkeypatch.setattr(gwt, "_chat_uses_gwb_connector", _ret_true)
    monkeypatch.setattr(gwt, "_has_pending_permission_prompt", _ret_false)
    monkeypatch.setattr(gwt, "_is_generating", _ret_false)
    monkeypatch.setattr(gwt, "_is_page_busy_streaming", _ret_false)
    monkeypatch.setattr(gwt, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gwt, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gwt.asyncio, "sleep", fast_sleep)
    gwt._AUTO_CONTINUED_REPLY_HASH.clear()

    ctx = _make_ctx([ws], tmp_path)

    # (a) Unspecified cdp_url + explicit alpha_chat_9223 auto-routes to 9223.
    res_auto = await gwt.trigger_auto_continue(
        ctx, chat_id="alpha_chat_9223", delay_s=0, require_incomplete_reply=False
    )
    assert res_auto["sent"] is True
    assert connect_calls == ["http://127.0.0.1:9223"]
    assert flushed == [("alpha_chat_9223", "http://127.0.0.1:9223")]

    # (b) Explicit mismatched cdp_url=9222 for alpha_chat_9223 must skip safely without touching 9222.
    connect_calls.clear()
    flushed.clear()
    res_mismatch = await gwt.trigger_auto_continue(
        ctx,
        chat_id="alpha_chat_9223",
        delay_s=0,
        require_incomplete_reply=False,
        cdp_url="http://127.0.0.1:9222",
    )
    assert res_mismatch["skipped"] == "cdp_port_mismatch"
    assert connect_calls == []

    # (c) Sidebar scan on 9222 skips alpha_chat_9223 even though it sits at top of shared sidebar.
    switched_cids.clear()
    gwt._AUTO_CONTINUED_REPLY_HASH.clear()
    res_scan_9222 = await gwt.trigger_auto_continue(
        ctx,
        delay_s=0,
        require_incomplete_reply=True,
        cdp_url="http://127.0.0.1:9222",
    )
    assert res_scan_9222["sent"] is True
    assert res_scan_9222["chatId"] == "douyin_chat_9222"
    assert "alpha_chat_9223" not in switched_cids
    assert flushed == [("douyin_chat_9222", "http://127.0.0.1:9222")]

    # 3. Dispatcher records per-bucket CdpUrl and passes it to trigger_auto_continue.
    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"gemini_web_agents": dummy, "read_file": dummy})
    seen_disp: list[dict] = []

    async def fake_disp_auto(_ctx, *, delay_s=0.0, **kw):
        seen_disp.append(dict(kw))
        return {"ok": True, "sent": True, "chatId": "alpha_chat_9223"}

    disp._auto_continue_fn = fake_disp_auto
    await disp.call(
        "gemini_web_agents",
        {"Action": "followup", "ChatId": "alpha_chat_9223", "CdpUrl": "http://127.0.0.1:9223", "Path": str(ws / "a.py")},
    )
    assert getattr(ctx, "_last_cdp_url", None) == "http://127.0.0.1:9223"
    disp._schedule_auto_continue()
    await disp._cur.task
    assert seen_disp and seen_disp[0]["cdp_url"] == "http://127.0.0.1:9223"
    assert seen_disp[0]["chat_id"] == "alpha_chat_9223"




