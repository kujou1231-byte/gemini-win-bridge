"""Tests for gemini_web_agents validation, risk guards, and readonly enforcement."""

from __future__ import annotations

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS, ToolError
from gwb.tools import gemini_web_tools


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


def test_validate_tasks_bounds_and_defaults(tmp_path):
    with pytest.raises(ToolError):
        gemini_web_tools._validate_tasks([])

    too_many = [{"Prompt": f"task {i}"} for i in range(5)]
    with pytest.raises(ToolError, match="4"):
        gemini_web_tools._validate_tasks(too_many)

    with pytest.raises(ToolError, match="missing file"):
        gemini_web_tools._validate_tasks([{"Prompt": "hi", "Files": [str(tmp_path / "nope.txt")]}])

    f = tmp_path / "doc.txt"
    f.write_text("ok", encoding="utf-8")
    tasks = gemini_web_tools._validate_tasks(
        [{"Prompt": "plan", "Files": [str(f)]}, {"Role": "Reviewer", "Prompt": "review"}]
    )
    assert tasks[0]["Role"] == "Agent-1"
    assert tasks[1]["Role"] == "Reviewer"


def test_detect_login_or_risk():
    assert (
        gemini_web_tools._detect_login_or_risk("https://accounts.google.com/v3/signin", "Sign in", "")
        == "not_logged_in"
    )
    assert (
        gemini_web_tools._detect_login_or_risk("https://gemini.google.com/app", "Verify you are human", "")
        == "captcha:verify you are human"
    )
    assert (
        gemini_web_tools._detect_login_or_risk("https://gemini.google.com/app", "Gemini", "Account Restricted")
        == "risk:account restricted"
    )
    assert gemini_web_tools._detect_login_or_risk("https://gemini.google.com/app", "Gemini", "Hello") is None


async def test_gemini_web_agents_readonly_and_invalid_action(ws, tmp_path):
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call(
        "gemini_web_agents",
        {"Action": "run_parallel", "Tasks": [{"Prompt": "hi"}]},
    )
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    blocks, err = await ro_disp.call(
        "gemini_web_agents",
        {"Action": "followup", "TabIndex": 0, "Prompt": "more"},
    )
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("gemini_web_agents", {"Action": "bogus"})
    assert err
    assert "Action must be one of" in blocks[0]["text"]


def test_chat_id_and_title_suffix_and_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    assert gemini_web_tools._extract_chat_id("https://gemini.google.com/app/aaaa1111bbbb2222") == "aaaa1111bbbb2222"
    assert gemini_web_tools._extract_chat_id("https://gemini.google.com/app") is None

    titled = gemini_web_tools._format_child_title("架构分析", "AuthRefactor", "Reviewer")
    assert titled == "↳ [子|AuthRefactor/Reviewer] 架构分析"
    # Idempotent if prefix already present
    assert gemini_web_tools._format_child_title(titled, "AuthRefactor", "Reviewer") == titled

    main_titled = gemini_web_tools._format_main_title("架构分析")
    assert main_titled == "【主对话】架构分析"
    assert gemini_web_tools._format_main_title(main_titled) == main_titled

    gemini_web_tools._upsert_session(
        "cid123456",
        parent_session="AuthRefactor",
        role="Reviewer",
        title=titled,
        url="https://gemini.google.com/app/cid123456",
    )
    rows = gemini_web_tools._load_sessions()
    assert len(rows) == 1
    assert rows[0]["parentSession"] == "AuthRefactor"
    gemini_web_tools._remove_sessions({"cid123456"})
    assert gemini_web_tools._load_sessions() == []


async def test_cleanup_and_switch_guards(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    # DeleteChats=true without scope must fail safely
    blocks, err = await disp.call("gemini_web_agents", {"Action": "cleanup", "DeleteChats": True})
    assert err
    assert "prevent deleting normal chats" in blocks[0]["text"]

    # switch without target must fail
    blocks, err = await disp.call("gemini_web_agents", {"Action": "switch"})
    assert err
    assert "requires ChatId, Url, or NewChat=true" in blocks[0]["text"]

    # list_sessions works without CDP running (returns empty openTabs)
    blocks, err = await disp.call("gemini_web_agents", {"Action": "list_sessions", "CdpUrl": "http://127.0.0.1:19999"})
    assert not err
    assert "registeredChildren" in blocks[0]["text"]


def test_main_chat_mailbox_coalescing_and_use_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    gemini_web_tools.enqueue_main_chat_message("main_cid_1", "Swarm:sw1", "任务1完成")
    gemini_web_tools.enqueue_main_chat_message("main_cid_1", "Watch/build", "测试全部通过")
    drained = gemini_web_tools.drain_mailbox_messages("main_cid_1")
    assert len(drained) == 2
    assert gemini_web_tools.drain_mailbox_messages("main_cid_1") == []

    merged = gemini_web_tools.coalesce_mailbox_messages(drained)
    assert "汇总 2 条后台汇报" in merged
    assert "Swarm:sw1" in merged
    assert "Watch/build" in merged

    tasks = gemini_web_tools._validate_tasks(
        [{"Role": "Worker", "Prompt": "check files", "UseMcp": True}]
    )
    assert tasks[0]["UseMcp"] is True


def test_should_auto_continue_reply():
    assert (
        gemini_web_tools._should_auto_continue_reply(
            r"只读诊断脚本 C:\workspace\demo_app\_diag_cdp.py 已就绪，但本轮工具调用次数已用尽。"
        )
        is True
    )
    assert (
        gemini_web_tools._should_auto_continue_reply(
            "本轮因系统侧单轮工具调用次数上限中断在 e-000001 等待阶段，下一轮将直接拉取探测结果并一次性完成代码修改、编译与线上热更。"
        )
        is True
    )
    assert (
        gemini_web_tools._should_auto_continue_reply(
            "本轮耗尽了工具调用配额，请直接回复继续。"
        )
        is True
    )
    assert gemini_web_tools._should_auto_continue_reply("下一步将执行回归测试。") is True
    assert gemini_web_tools._should_auto_continue_reply("任务已全部完成，无需继续。") is False
    assert gemini_web_tools._should_auto_continue_reply("") is False


async def test_action_auto_continue_and_readonly_guard(ws, tmp_path, monkeypatch):
    import asyncio
    import json

    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("gemini_web_agents", {"Action": "auto_continue"})
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    called = []

    async def fake_trigger(ctx, **kwargs):
        called.append(kwargs)
        return {"ok": True, "sent": True, "chatId": "main1"}

    monkeypatch.setattr(gemini_web_tools, "trigger_auto_continue", fake_trigger)
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "gemini_web_agents", {"Action": "auto_continue", "DelaySec": 1, "ChatId": "main1"}
    )
    assert not err
    data = json.loads(blocks[0]["text"])
    assert data["scheduled"] is True
    assert data["delaySec"] == 1
    await asyncio.sleep(0.05)
    assert len(called) == 1
    assert called[0]["require_incomplete_reply"] is False


async def test_dispatcher_turn_warn_debounce_hops_and_count_turn(ws, tmp_path):
    import asyncio
    from gwb.constants import TURN_AUTO_CONTINUE_AT, TURN_CALL_WARN_AT
    from gwb.tools.dispatcher import text

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True

    async def dummy_handler(_ctx, _args):
        return [text("ok")]

    async def exec_running_handler(_ctx, _args):
        return [text('{"execution_id": "e-000001", "status": "running"}')]

    disp = Dispatcher(ctx, {"dummy": dummy_handler, "execute": exec_running_handler})
    triggered = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True):
        await asyncio.sleep(0.01)
        triggered.append((delay_s, require_incomplete_reply))
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto

    # count_turn=False must not increment turn counter
    for _ in range(15):
        b, err = await disp.call("dummy", {}, count_turn=False)
        assert not err
        assert len(b) == 1
    assert disp._turn_calls == 0

    # 1..(WARN-1): normal
    for _ in range(TURN_CALL_WARN_AT - 1):
        b, err = await disp.call("dummy", {})
        assert not err
        assert len(b) == 1

    # WARN call appends warning block (and schedules auto_continue since WARN == AUTO_CONTINUE_AT)
    b_warn, err = await disp.call("dummy", {})
    assert not err
    assert len(b_warn) == 2
    assert f"连续调用 {TURN_CALL_WARN_AT} 次" in b_warn[1]["text"]
    assert disp._auto_task is not None

    # Quick follow-up call cancels previous debounce task, only last runs
    await disp.call("dummy", {})
    assert disp._auto_task is not None
    await disp._auto_task
    assert len(triggered) == 1
    assert disp._auto_hops == 1
    assert disp._turn_calls == 0

    # Even on 1st call, execute returning status=running schedules auto-continue guard
    b_run, err = await disp.call("execute", {})
    assert not err
    assert disp._turn_calls == 1
    assert disp._auto_task is not None
    await disp._auto_task
    assert len(triggered) == 2
    assert disp._auto_hops == 2
    assert disp._turn_calls == 0

    # Advance near MAX_HOPS=30, verify 30th hop succeeds and 31st is blocked
    disp._auto_hops = 29
    for _ in range(TURN_AUTO_CONTINUE_AT):
        await disp.call("dummy", {})
    await disp._auto_task
    assert disp._auto_hops == 30
    assert len(triggered) == 3

    for _ in range(TURN_AUTO_CONTINUE_AT):
        await disp.call("dummy", {})
    assert len(triggered) == 3


async def test_trigger_auto_continue_ignores_stale_tab_uses_fresh_sidebar(ws, tmp_path, monkeypatch):
    # Regression (19:43): the 9222 tab sat on an old handoff chat that mentions the same paths and "继续";
    # the real working chat only shows up first in a freshly reloaded sidebar.
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            self.reloaded += 1

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    page = FakePage("https://gemini.google.com/app/handoff51")
    fake_browser = FakeBrowser([page])
    replies = {
        "handoff51": "交接：C:\\workspace\\demo_app share_client.rs 修复，请回复继续。",
        "work_aeb5": "share_client.rs 编译中，本轮工具调用次数已达上限，回复继续。",
    }

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_page, timeout_s=45):
        return None

    async def fake_read_sidebar(_pg, limit=12):
        return [
            {"chatId": "work_aeb5", "title": "消息推送修复与编译"},
            {"chatId": "handoff51", "title": "DEMO_APP 交接报告"},
        ]

    async def fake_extract_last_response(pg):
        return (1, replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", ""))

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append((chat_id, sender, body, kwargs))
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["share_client.rs"]
    )
    assert res["sent"] is True
    assert res["chatId"] == "work_aeb5"
    assert page.reloaded == 0
    assert flushed[0][0] == "work_aeb5"
    assert flushed[0][3]["close_extra_tabs"] is False


async def test_trigger_auto_continue_falls_back_to_latest_sidebar_chat(ws, tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0
            self.visited: list[str] = []

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            self.reloaded += 1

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

        async def __aexit__(self, *_args):
            return False

    page = FakePage("https://gemini.google.com/app/old_chat1")
    fake_browser = FakeBrowser([page])

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return None

    sidebar_reads = 0

    async def fake_read_sidebar(_pg, limit=12):
        nonlocal sidebar_reads
        if page.reloaded == 0:
            return [{"chatId": "old_chat1", "title": "Gemini 桥接测试"}]
        sidebar_reads += 1
        if sidebar_reads < 3:
            return []
        return [
            {"chatId": "child_chat9", "title": "↳ [子|主/审查]"},
            {"chatId": "done_chat1", "title": "普通已完成对话1"},
            {"chatId": "done_chat2", "title": "普通已完成对话2"},
            {"chatId": "demo_plan3", "title": "示例文档核验"},
        ]

    replies = {
        "old_chat1": "任务已全部完成。",
        "child_chat9": "子会话不应被检查",
        "done_chat1": "任务已全部完成。",
        "done_chat2": "已完成全部任务。",
    }
    demo_plan_reads = 0

    async def fake_extract_last_response(pg):
        nonlocal demo_plan_reads
        cid = gemini_web_tools._extract_chat_id(pg.url) or ""
        if cid == "demo_plan3":
            demo_plan_reads += 1
            if demo_plan_reads == 1:
                return (0, "")
            return (1, "已完成探查；本轮触发网页端单轮工具调用次数上限，请回复继续。")
        return (1, replies.get(cid, ""))

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append((chat_id, sender, body, kwargs))
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(ctx, delay_s=0, require_incomplete_reply=True)
    assert res["ok"] is True
    assert res["sent"] is True
    assert res["chatId"] == "demo_plan3"
    assert page.reloaded == 1
    assert sidebar_reads == 3
    assert demo_plan_reads == 3
    assert page.visited == [
        "https://gemini.google.com/app/done_chat1",
        "https://gemini.google.com/app/done_chat2",
        "https://gemini.google.com/app/demo_plan3",
    ]
    assert len(flushed) == 1
    assert flushed[0][0] == "demo_plan3"
    assert flushed[0][3]["close_extra_tabs"] is False


async def test_dispatcher_redacts_outbound_secrets_only(ws, tmp_path):
    from gwb.tools.dispatcher import ToolError, suppress_turn_count, text

    ctx = _make_ctx(ws, tmp_path)
    secret_payload = "\n".join(
        [
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA123456\n-----END RSA PRIVATE KEY-----",
            "Cookie: sessionid=abc1234567890xyz; other=1",
            "sid_tt=supersecret_sid_tt_value_999 ttwid=supersecret_ttwid_value_888",
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            '{"cookie": "sessionid=very_long_cookie_value_123456"}',
            "sk-1234567890abcdefghijklmnop",
            "ghp_1234567890abcdefghijklmnop",
            "AIzaSyD1234567890abcdefghijklmnopqr",
            'cookie = req.cookies; status = "done"',
        ]
    )

    async def leak_handler(_ctx, _args):
        return [text(secret_payload)]

    async def err_handler(_ctx, _args):
        raise ToolError("failed with Authorization: Bearer secret_token_1234567890")

    disp = Dispatcher(ctx, {"leak": leak_handler, "err": err_handler})

    blocks, is_err = await disp.call("leak", {})
    assert not is_err
    out = blocks[0]["text"]
    assert "MIIEowIBAAKCAQEA123456" not in out
    assert "[REDACTED_PRIVATE_KEY]" in out
    assert "[REDACTED_COOKIE]" in out
    assert "supersecret_sid_tt_value_999" not in out
    assert "supersecret_ttwid_value_888" not in out
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in out
    assert "very_long_cookie_value_123456" not in out
    assert "sk-1234567890abcdefghijklmnop" not in out
    assert "ghp_1234567890abcdefghijklmnop" not in out
    assert "AIzaSyD1234567890abcdefghijklmnopqr" not in out
    assert 'cookie = req.cookies; status = "done"' in out

    err_blocks, is_err2 = await disp.call("err", {})
    assert is_err2
    assert "secret_token_1234567890" not in err_blocks[0]["text"]
    assert "[REDACTED_TOKEN]" in err_blocks[0]["text"]

    with suppress_turn_count():
        inner_blocks, inner_err = await disp.call("leak", {})
    assert not inner_err
    assert inner_blocks[0]["text"] == secret_payload


async def test_trigger_auto_continue_never_digs_deep_old_chats(ws, tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0
            self.visited: list[str] = []

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            self.reloaded += 1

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

        async def __aexit__(self, *_args):
            return False

    page = FakePage("https://gemini.google.com/app/old_chat1")
    fake_browser = FakeBrowser([page])

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return None

    async def fake_read_sidebar(_pg, limit=30):
        return [
            {"chatId": "done_a1", "title": "已完成1"},
            {"chatId": "done_b2", "title": "已完成2"},
            {"chatId": "done_c3", "title": "已完成3"},
            {"chatId": "done_d4", "title": "已完成4"},
            {"chatId": "done_e5", "title": "已完成5"},
            {"chatId": "demo_plan6", "title": "示例文档核验"},
            {"chatId": "old_chat1", "title": "Gemini 桥接测试"},
        ]

    replies = {
        "old_chat1": "任务已全部完成。",
        "done_a1": "任务已全部完成。",
        "done_b2": "任务已全部完成。",
        "done_c3": "任务已全部完成。",
        "done_d4": "任务已全部完成。",
        "done_e5": "任务已全部完成。",
        "demo_plan6": "本轮触发网页端单轮工具调用次数上限，请回复继续。",
    }

    async def fake_extract_last_response(pg):
        cid = gemini_web_tools._extract_chat_id(pg.url) or ""
        return (1, replies.get(cid, ""))

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append((chat_id, sender, body, kwargs))
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(ctx, delay_s=0, require_incomplete_reply=True)
    # An old stopped chat buried at #6 of the fresh sidebar is history, not the chat that just stopped.
    assert res.get("sent") is not True
    assert res["skipped"] == "reply_looks_complete"
    assert page.reloaded == 1
    assert flushed == []


async def test_wait_last_response_text_ignores_stale_previous_dom(monkeypatch):
    calls = 0

    async def fake_extract(_pg):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return (1, "上一页残留文本")
        return (2, "目标新会话完整回复")

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    got = await gemini_web_tools._wait_last_response_text(
        object(), previous_text="上一页残留文本", timeout_s=5.0, poll_s=0.01
    )
    assert got == "目标新会话完整回复"
    assert calls == 4


async def test_trigger_auto_continue_hints_reject_zombie_and_dedup_hash(ws, tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            self.reloaded += 1

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._LAST_SIDEBAR_RELOAD_AT = 0.0
    page = FakePage("https://gemini.google.com/app/zombie_old")
    fake_browser = FakeBrowser([page])

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return None

    async def fake_read_sidebar(_pg, limit=30):
        if page.reloaded == 0:
            # Fast cache still only has zombie_old
            return [{"chatId": "zombie_old", "title": "2小时前僵尸对话"}]
        # After reload, fresh session cccc3333dddd4444 appears
        return [
            {"chatId": "cccc3333dddd4444", "title": "处理 DEMO_APP feed_worker"},
            {"chatId": "zombie_old", "title": "2小时前僵尸对话"},
        ]

    replies = {
        "zombie_old": "无关旧任务，请回复继续。",
        "cccc3333dddd4444": "正在用 D:\\DemoToolchain\\rust 编译 share_client.rs，本轮耗尽了工具调用配额，请回复继续。",
    }

    async def fake_extract_last_response(pg):
        cid = gemini_web_tools._extract_chat_id(pg.url) or ""
        return (1, replies.get(cid, ""))

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    ctx = _make_ctx(ws, tmp_path)
    # 1st trigger: fast path rejects zombie_old because hints don't match, reloads and hits cccc3333dddd4444
    res1 = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["DemoToolchain", "share_client"]
    )
    assert res1["ok"] is True
    assert res1["sent"] is True
    assert res1["chatId"] == "cccc3333dddd4444"
    assert page.reloaded == 1
    assert flushed == ["cccc3333dddd4444"]

    # 2nd trigger with identical reply text: deduped by reply hash, must not double-send
    res2 = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["DemoToolchain", "share_client"]
    )
    assert res2.get("sent") is not True
    assert flushed == ["cccc3333dddd4444"]


async def test_auto_continue_retries_until_reply_synced(ws, tmp_path):
    import asyncio
    from gwb.constants import TURN_AUTO_CONTINUE_AT
    from gwb.tools.dispatcher import text

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True

    async def dummy_handler(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"dummy": dummy_handler})
    seen_delays = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None):
        seen_delays.append(delay_s)
        await asyncio.sleep(0)
        # First look: stopped reply not synced yet -> looks complete; second look: incomplete -> sent.
        if len(seen_delays) == 1:
            return {"ok": True, "skipped": "reply_looks_complete"}
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto
    for _ in range(TURN_AUTO_CONTINUE_AT):
        await disp.call("dummy", {"Path": r"C:\workspace\demo_app\demo-service\crates\share_client.rs"})
    await disp._auto_task
    assert len(seen_delays) == 2
    assert disp._auto_hops == 1


def test_extract_turn_hints_paths_only():
    from gwb.tools.dispatcher import _extract_turn_hints

    hints = _extract_turn_hints(
        {
            "CommandLine": r"python D:\tmp\find_and_check.py --x 1",
            "code": "import os\nprint(tools.read_file({'Path': 'C:\\\\workspace\\\\demo_app\\\\share_client.rs'}))",
        }
    )
    low = [h.lower() for h in hints]
    assert "find_and_check.py" in low
    assert "share_client.rs" in low
    assert "import" not in low and "print" not in low and "python" not in low


async def test_pending_auto_continue_survives_restart(ws, tmp_path):
    import json
    import time
    from gwb.config import config_dir

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True
    state = config_dir() / "auto_continue_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)

    calls = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None):
        calls.append(context_hints)
        return {"ok": True, "sent": True, "chatId": "c1"}

    # Stale pending (older than max age) is dropped, not resumed.
    state.write_text(json.dumps({"pending": True, "last_call_wall": time.time() - 3600, "hints": ["x.rs"]}), encoding="utf-8")
    old = Dispatcher(ctx, {})
    old._auto_continue_fn = fake_auto
    assert old.resume_pending_auto_continue() is False

    # Fresh pending left by a killed process is resumed with its hints, then cleared.
    state.write_text(json.dumps({"pending": True, "last_call_wall": time.time() - 30, "hints": ["share_client.rs"]}), encoding="utf-8")
    fresh = Dispatcher(ctx, {})
    fresh._auto_continue_fn = fake_auto
    assert fresh.resume_pending_auto_continue() is True
    await fresh._auto_task
    assert calls == [["share_client.rs"]]
    assert json.loads(state.read_text(encoding="utf-8"))["pending"] is False


async def test_background_execution_finish_wakes_chat_with_outcome(ws, tmp_path, monkeypatch):
    import asyncio
    import types
    from gwb.tools import dispatcher as dispatcher_mod
    from gwb.tools.dispatcher import text

    monkeypatch.setattr(dispatcher_mod, "TURN_BG_POLL_S", 0.01)
    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True
    ex = types.SimpleNamespace(id="e-1", status="running")
    ctx.executions = types.SimpleNamespace(get=lambda i: ex if i == "e-1" else None)

    async def exec_handler(_ctx, _args):
        return [text('{"execution_id": "e-1", "status": "running"}')]

    disp = Dispatcher(ctx, {"execute": exec_handler})
    prompts = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None, prompt=None):
        prompts.append(prompt)
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto
    await disp.call("execute", {})
    await asyncio.sleep(0.05)
    assert prompts == []  # still running: must not wake yet
    ex.status = "done"
    await disp._auto_task
    assert len(prompts) == 1
    assert "e-1 done" in prompts[0]
    assert disp._waiting == []


async def test_parallel_workspaces_keep_separate_continue_checks(tmp_path):
    import asyncio
    from gwb.constants import TURN_AUTO_CONTINUE_AT
    from gwb.tools.dispatcher import text

    ws_a, ws_b = tmp_path / "demo-app", tmp_path / "demo_plan"
    ws_a.mkdir()
    ws_b.mkdir()
    ctx = AppContext(
        config=Config(connect="local", listen_port=7676, workspace=[str(ws_a), str(ws_b)], language="zh"),
        guard=PathGuard([str(ws_a), str(ws_b)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )
    ctx.config.auto_continue_on_turn_limit = True

    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"dummy": dummy})
    gate = asyncio.Event()
    hints_seen = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None):
        await gate.wait()
        hints_seen.append(context_hints)
        return {"ok": True, "sent": True, "chatId": "c"}

    disp._auto_continue_fn = fake_auto
    for _ in range(TURN_AUTO_CONTINUE_AT):
        await disp.call("dummy", {"Path": str(ws_a / "share_client.rs")})
    task_a = disp._auto_task
    # The other chat (other project) keeps working: must not cancel chat A's pending check.
    await disp.call("dummy", {"Path": str(ws_b / "plan.md")})
    assert not task_a.cancelled()
    gate.set()
    await task_a
    assert hints_seen and "share_client.rs" in hints_seen[0]
    assert "plan.md" not in hints_seen[0]


def test_coalesce_auto_continue_plain_and_next_step_suggestion_ignored():
    assert gemini_web_tools.coalesce_mailbox_messages([{"sender": "AutoContinue", "body": "继续"}]) == "继续"
    assert gemini_web_tools._should_auto_continue_reply("4. 下一步建议：在 QQ 触发一次测试。") is False
    assert gemini_web_tools._should_auto_continue_reply("下一步将执行回归测试。") is True


async def test_trigger_auto_continue_sends_plain_continue_no_rename_and_respects_fallback_flag(
    ws, tmp_path, monkeypatch
):
    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            return None

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    page = FakePage("https://gemini.google.com/app/demo_plan_top")
    fake_browser = FakeBrowser([page])
    replies = {
        "demo_plan_top": "示例索引已就绪，请回复继续。",
        "demo-app_second": "正在处理 C:\\workspace\\demo_app\\share_client.rs，本轮耗尽配额。",
    }

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return None

    async def fake_read_sidebar(_pg, limit=12):
        return [
            {"chatId": "demo_plan_top", "title": "示例多Agent项目接管"},
            {"chatId": "demo-app_second", "title": "DEMO_APP feed_worker"},
        ]

    async def fake_extract_last_response(pg):
        return (1, replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", ""))

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append((chat_id, sender, body, kwargs))
        return {"chatId": chat_id, "coalescedCount": 1, "sentOnly": True}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    ctx = _make_ctx(ws, tmp_path)
    # Remove demo-app_second to test allow_unmatched_fallback=False rejecting demo_plan_top
    replies["demo-app_second"] = "已完成全部任务。"
    res_skip = await gemini_web_tools.trigger_auto_continue(
        ctx,
        delay_s=0,
        require_incomplete_reply=True,
        context_hints=["DEMO_APP", "share_client.rs"],
        allow_unmatched_fallback=False,
    )
    assert res_skip.get("sent") is not True
    assert flushed == []

    # Restore demo-app_second: hits demo-app_second with plain "继续", mark_as_main=False, wait_reply=False
    replies["demo-app_second"] = "正在处理 C:\\workspace\\demo_app\\share_client.rs，本轮耗尽配额。"
    res_ok = await gemini_web_tools.trigger_auto_continue(
        ctx,
        delay_s=0,
        require_incomplete_reply=True,
        context_hints=["DEMO_APP", "share_client.rs"],
        allow_unmatched_fallback=False,
    )
    assert res_ok["sent"] is True
    assert res_ok["chatId"] == "demo-app_second"
    assert flushed[0][2] == "继续"
    assert flushed[0][3]["mark_as_main"] is False
    assert flushed[0][3]["enable_mcp"] is True
    assert flushed[0][3]["wait_reply"] is False


async def test_dispatcher_retries_after_transient_tool_error(ws, tmp_path):
    from gwb.constants import TURN_AUTO_CONTINUE_AT
    from gwb.tools.dispatcher import text

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True

    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"dummy": dummy})
    calls = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None, allow_unmatched_fallback=False):
        calls.append(allow_unmatched_fallback)
        if len(calls) == 1:
            return {"ok": False, "skipped": "ToolError"}
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto
    for _ in range(TURN_AUTO_CONTINUE_AT):
        await disp.call("dummy", {"Path": str(ws / "share_client.rs")})
    await disp._auto_task
    assert calls == [False, False]
    assert disp._auto_hops == 1


async def test_two_calls_with_120s_gap_keep_hints_and_auto_continue(ws, tmp_path, monkeypatch):
    from gwb.tools import dispatcher as dispatcher_mod
    from gwb.tools.dispatcher import text

    fake_now = [1000.0]
    monkeypatch.setattr(dispatcher_mod.time, "monotonic", lambda: fake_now[0])

    ctx = _make_ctx(ws, tmp_path)
    ctx.config.auto_continue_on_turn_limit = True

    async def dummy(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"dummy": dummy})
    seen_hints = []

    async def fake_auto(_ctx, *, delay_s=0.0, require_incomplete_reply=True, context_hints=None, allow_unmatched_fallback=False):
        seen_hints.append(list(context_hints or []))
        return {"ok": True, "sent": True, "chatId": "c1"}

    disp._auto_continue_fn = fake_auto

    await disp.call("dummy", {"Path": str(ws / "run_stage1_item4.py")})
    fake_now[0] += 120.0
    await disp.call("dummy", {"Path": str(ws / "EXECUTION_CHECKLIST.md")})
    await disp._auto_task
    assert len(seen_hints) == 1
    assert "run_stage1_item4.py" in seen_hints[0]
    assert "EXECUTION_CHECKLIST.md" in seen_hints[0]


def test_explicit_continue_phrase_overrides_done_markers():
    txt = "上一阶段已全部完成。\n请回复 `@Gemini Win Bridge 继续` 即可立即启动运行。"
    assert gemini_web_tools._should_auto_continue_reply(txt) is True


async def test_activate_mcp_connector_and_strip_duplicate_prefix(monkeypatch):
    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    class FakeKeyboard:
        def __init__(self, state):
            self.state = state

        async def press(self, key: str):
            self.state["keys"].append(key)
            if key == "Backspace":
                self.state["text"] = ""
                self.state["html"] = ""

        async def type(self, txt: str, delay: int = 0):
            self.state["typed"].append(txt)
            self.state["text"] += txt

        async def insert_text(self, txt: str):
            self.state["inserted"].append(txt)
            self.state["text"] += txt

    class FakeLocator:
        def __init__(self, state, is_opt: bool = False):
            self.state = state
            self.is_opt = is_opt

        @property
        def first(self):
            return self

        def filter(self, **_kwargs):
            return FakeLocator(self.state, is_opt=True)

        async def wait_for(self, **_kwargs):
            return None

        async def click(self, **_kwargs):
            self.state["clicks"] += 1
            if self.is_opt and self.state["clicks"] >= 2:
                self.state["html"] = (
                    '<p><span class="inline-chip">'
                    '<span data-at-mention-chip="true">Gemini Win Bridge</span>'
                    "</span> </p>"
                )
                self.state["text"] = "Gemini Win Bridge "

    class FakeBox:
        def __init__(self, state):
            self.state = state

        async def click(self, **_kwargs):
            return None

        async def inner_html(self):
            return self.state["html"]

        async def inner_text(self):
            return self.state["text"]

    class FakePage:
        def __init__(self, state):
            self.url = "https://gemini.google.com/app/abcdef1234567890"
            self.state = state
            self.keyboard = FakeKeyboard(state)

        def locator(self, _sel: str):
            return FakeLocator(self.state)

        async def title(self):
            return "Gemini"

        async def evaluate(self, _expr: str):
            return ""

    state = {"keys": [], "typed": [], "inserted": [], "clicks": 0, "html": "", "text": ""}
    page = FakePage(state)
    box = FakeBox(state)

    ok = await gemini_web_tools._activate_mcp_connector(page, box)
    assert ok is True
    assert state["clicks"] == 2
    assert state["inserted"] == []

    # Verify _send_prompt_on_page strips duplicate @Gemini Win Bridge prefix after chip activation
    state2 = {"keys": [], "typed": [], "inserted": [], "clicks": 1, "html": "", "text": ""}
    page2 = FakePage(state2)
    box2 = FakeBox(state2)

    async def fake_page_issue(_pg):
        return None

    async def fake_extract(_pg):
        return (1, "prev")

    async def fake_find_first(_pg, selectors, timeout_ms=800):
        if selectors is gemini_web_tools._INPUT_SELECTORS:
            return box2
        return None

    monkeypatch.setattr(gemini_web_tools, "_page_state_issue", fake_page_issue)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gemini_web_tools, "_find_first_visible", fake_find_first)

    await gemini_web_tools._send_prompt_on_page(page2, "@Gemini Win Bridge 继续", None, enable_mcp=True)
    assert state2["inserted"] == ["继续"]

    state3 = {"keys": [], "typed": [], "inserted": [], "clicks": 1, "html": "", "text": ""}
    page3 = FakePage(state3)
    box3 = FakeBox(state3)

    async def fake_find_first3(_pg, selectors, timeout_ms=800):
        if selectors is gemini_web_tools._INPUT_SELECTORS:
            return box3
        return None

    monkeypatch.setattr(gemini_web_tools, "_find_first_visible", fake_find_first3)
    await gemini_web_tools._send_prompt_on_page(page3, "正常正文不删", None, enable_mcp=True)
    assert state3["inserted"] == ["正常正文不删"]


async def test_trigger_auto_continue_blocks_older_same_project_chat_when_top_generating_or_done(
    ws, tmp_path, monkeypatch
):
    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            return None

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    page = FakePage("https://gemini.google.com/app/aeb5_active")
    fake_browser = FakeBrowser([page])
    replies = {
        "aeb5_active": (3, ""),
        "a6e4_older": (2, "C:\\workspace\\demo_app\\share_client.rs 诊断未完，本轮工具调用次数已用尽，请回复继续。"),
    }

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_read_sidebar(_pg, limit=12):
        return [
            {"chatId": "aeb5_active", "title": "消息推送修复与编译"},
            {"chatId": "a6e4_older", "title": "消息推送故障排查"},
        ]

    async def fake_extract_last_response(pg):
        return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))

    async def fake_is_generating(_pg):
        return False

    async def fake_has_perm(_pg):
        return False

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "_is_generating", fake_is_generating)
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", fake_has_perm)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    ctx = _make_ctx(ws, tmp_path)
    # 1) #1 active chat has empty response while Neon is thinking -> must return still_generating and NOT touch #2
    res_think = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["DEMO_APP", "share_client.rs"]
    )
    assert res_think["ok"] is False
    assert res_think["skipped"] == "still_generating"
    assert res_think["chatId"] == "aeb5_active"
    assert flushed == []

    # 2) #1 active chat finished with same hints -> must break and NOT dig into #2 older unfinished chat
    replies["aeb5_active"] = (3, "C:\\workspace\\demo_app\\share_client.rs 已全部修复完成。")
    res_done = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True, context_hints=["DEMO_APP", "share_client.rs"]
    )
    assert res_done["ok"] is True
    assert res_done["skipped"] == "reply_looks_complete"
    assert flushed == []


async def test_streaming_tab_never_reloaded_or_navigated_by_parallel_auto_continue(
    ws, tmp_path, monkeypatch
):
    import time

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.reloaded = 0
            self.closed = False

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            self.reloaded += 1

        async def goto(self, url: str, **_kwargs):
            self.url = url

        async def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self, browser):
            self._browser = browser

        async def new_page(self):
            pg = FakePage("about:blank")
            self._browser._pages.append(pg)
            self._browser.probe_pages.append(pg)
            return pg

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = list(pages)
            self.probe_pages: list[FakePage] = []
            self.contexts = [FakeContext(self)]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    gemini_web_tools._STREAMING_UNTIL.clear()
    try:
        gemini_web_tools._STREAMING_UNTIL["demo_plan_live"] = time.monotonic() + 60.0
        tab0 = FakePage("https://gemini.google.com/app/demo_plan_live")
        fake_browser = FakeBrowser([tab0])
        replies = {
            "demo_plan_live": (2, ""),
            "demo-app_stopped": (2, "正在处理 C:\\workspace\\demo_app\\share_client.rs，本轮工具调用次数已用尽，请回复继续。"),
        }

        async def fake_connect(_p, _cdp_url, _launch_edge):
            return fake_browser

        async def fake_read_sidebar(_pg, limit=12):
            return [
                {"chatId": "demo_plan_live", "title": "【主对话】示例媒体项目接管"},
                {"chatId": "demo-app_stopped", "title": "消息推送修复与编译"},
            ]

        async def fake_extract_last_response(pg):
            return replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", (0, ""))

        async def fake_is_generating(_pg):
            return False

        async def fake_has_perm(_pg):
            return False

        async def fake_wait_idle(_pg, timeout_s=45):
            return None

        flushed = []

        async def fake_flush(chat_id, sender, body, **kwargs):
            flushed.append(chat_id)
            return {"chatId": chat_id, "coalescedCount": 1}

        async def fast_sleep(_sec):
            return None

        monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
        monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
        monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
        monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
        monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
        monkeypatch.setattr(gemini_web_tools, "_is_generating", fake_is_generating)
        monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", fake_has_perm)
        monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
        monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
        monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

        ctx = _make_ctx(ws, tmp_path)
        # Scenario A: demo_plan workspace checks itself while tab0 is streaming -> opens 1 persistent worker tab, leaves tab0 untouched
        res_a = await gemini_web_tools.trigger_auto_continue(
            ctx, delay_s=0, require_incomplete_reply=True, context_hints=["示例媒体"]
        )
        assert res_a["skipped"] == "still_generating"
        assert res_a["chatId"] == "demo_plan_live"
        assert tab0.reloaded == 0
        assert tab0.url == "https://gemini.google.com/app/demo_plan_live"
        assert len(fake_browser.probe_pages) == 1
        assert fake_browser.probe_pages[0].closed is False
        assert flushed == []

        # Scenario B: parallel DEMO_APP workspace reuses the same persistent worker tab -> no new tab opened, tab0 untouched
        res_b = await gemini_web_tools.trigger_auto_continue(
            ctx, delay_s=0, require_incomplete_reply=True, context_hints=["DEMO_APP", "share_client.rs"]
        )
        assert res_b["sent"] is True
        assert res_b["chatId"] == "demo-app_stopped"
        assert tab0.reloaded == 0
        assert tab0.url == "https://gemini.google.com/app/demo_plan_live"
        assert len(fake_browser.probe_pages) == 1
        assert fake_browser.probe_pages[0].closed is False
        assert flushed == ["demo-app_stopped"]
    finally:
        gemini_web_tools._STREAMING_UNTIL.clear()


def test_should_auto_continue_ignores_closed_html_and_json_deliverables():
    html_reply = "```html\n<!doctype html><html><body><script>const timeout = 500; // 下一步</script></body></html>\n```"
    raw_html_reply = "<!doctype html><html><body><div>limit timeout 下一步</div></body></html>"
    json_reply = '[\n  {"step": "按自己步子走下一步", "limit": 10}\n]'
    assert gemini_web_tools._should_auto_continue_reply(html_reply) is False
    assert gemini_web_tools._should_auto_continue_reply(raw_html_reply) is False
    assert gemini_web_tools._should_auto_continue_reply(json_reply) is False
    assert gemini_web_tools._should_auto_continue_reply("本轮耗尽配额，待续。") is True
    assert gemini_web_tools._should_auto_continue_reply("下一步将执行回归测试。") is True


async def test_trigger_auto_continue_skips_plain_text_chat_without_gwb_chip(
    ws, tmp_path, monkeypatch
):
    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def evaluate(self, _expr: str):
            return True

        async def reload(self, **_kwargs):
            return None

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gemini_web_tools._AUTO_CONTINUED_REPLY_HASH.clear()
    page = FakePage("https://gemini.google.com/app/plain_child")
    fake_browser = FakeBrowser([page])
    replies = {
        "plain_child": "请按照下一步继续处理。",
        "gwb_work": "正在处理 C:\\workspace\\demo_app\\share_client.rs，本轮耗尽配额。",
    }

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return None

    async def fake_read_sidebar(_pg, limit=12):
        return [
            {"chatId": "plain_child", "title": "辩证选题生成"},
            {"chatId": "gwb_work", "title": "DEMO_APP feed_worker"},
        ]

    async def fake_extract_last_response(pg):
        return (1, replies.get(gemini_web_tools._extract_chat_id(pg.url) or "", ""))

    async def fake_uses_gwb(pg):
        return gemini_web_tools._extract_chat_id(pg.url) == "gwb_work"

    flushed = []

    async def fake_flush(chat_id, sender, body, **kwargs):
        flushed.append(chat_id)
        return {"chatId": chat_id, "coalescedCount": 1}

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", fake_uses_gwb)
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(
        ctx, delay_s=0, require_incomplete_reply=True
    )
    assert res["ok"] is True
    assert res["sent"] is True
    assert res["chatId"] == "gwb_work"
    assert flushed == ["gwb_work"]


async def test_enqueue_and_flush_preserves_child_reports_on_send_error(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))

    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def goto(self, url: str, **_kwargs):
            self.url = url

    class FakeBrowser:
        def __init__(self, pages):
            self._pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    page = FakePage("https://gemini.google.com/app/main_keep_01")
    fake_browser = FakeBrowser([page])

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return True

    async def boom_send(*_args, **_kwargs):
        raise gemini_web_tools.ToolError("network glitch")

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_send_prompt_on_page", boom_send)

    gemini_web_tools.enqueue_main_chat_message("main_keep_01", "SubAgent-1", "important report")
    with pytest.raises(gemini_web_tools.ToolError, match="network glitch"):
        await gemini_web_tools.enqueue_and_flush_main_chat(
            "main_keep_01",
            "AutoContinue",
            "继续",
            mark_as_main=False,
            close_extra_tabs=False,
            wait_reply=False,
        )
    remaining = gemini_web_tools.peek_mailbox_messages("main_keep_01")
    assert len(remaining) == 1
    assert remaining[0]["sender"] == "SubAgent-1"


async def test_page_state_issue_ignores_captcha_text_when_input_box_visible():
    class FakeBox:
        async def is_visible(self, **_kwargs):
            return True

    class FakeLocator:
        @property
        def first(self):
            return FakeBox()

    class FakeChatPage:
        url = "https://gemini.google.com/app/abc12345"

        async def title(self):
            return "Gemini"

        def locator(self, _sel: str):
            return FakeLocator()

        async def evaluate(self, expr: str):
            if "iframe" in expr:
                return False
            return "讨论 reCAPTCHA 与人机验证原理"

    assert await gemini_web_tools._page_state_issue(FakeChatPage()) is None


async def test_dispatcher_buckets_same_drive_projects_and_waits_manage_task(tmp_path, monkeypatch):
    import asyncio
    import json
    from gwb.config import Config
    from gwb.files.access import PathGuard
    from gwb.runtime.audit import AuditLog
    from gwb.runtime.session import SessionStore
    from gwb.security.approvals import Approvals
    from gwb.tools.dispatcher import text

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    drive_root = str(tmp_path.drive + "\\") if tmp_path.drive else str(tmp_path)
    ctx = AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[drive_root],
            language="zh",
            auto_continue_on_turn_limit=True,
        ),
        guard=PathGuard([drive_root], [str(tmp_path / "cfg")], unrestricted=True),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )

    class FakeTask:
        id = "t-bg-1"
        status = "running"
        daemon = False
        exit_code = None

    fake_task = FakeTask()
    ws_reg = ctx.sessions.tasks_for_workspace(drive_root)
    ws_reg._tasks[fake_task.id] = fake_task

    async def fake_manage(_ctx, _args):
        return [text(json.dumps({"taskId": "t-bg-1", "status": "running"}))]

    async def fake_read(_ctx, _args):
        return [text("ok")]

    disp = Dispatcher(ctx, {"manage_task": fake_manage, "read_file": fake_read})
    b1 = disp._turn_bucket_for_args("read_file", {"Path": f"{drive_root}proj_a\\a.py"})
    b2 = disp._turn_bucket_for_args("read_file", {"Path": f"{drive_root}proj_b\\b.py"})
    assert b1 != b2

    res_b, res_err = await disp.call("manage_task", {"Action": "status", "TaskId": "t-bg-1"})
    assert not res_err, res_b
    assert fake_task in disp._waiting
    if disp._auto_task is not None:
        disp._auto_task.cancel()
        try:
            await disp._auto_task
        except asyncio.CancelledError:
            pass


async def test_chat_uses_gwb_connector_skips_deep_research():
    class FakeDRPage:
        async def evaluate(self, expr: str):
            return False if "deep-research-immersive-panel" in expr else True

    assert await gemini_web_tools._chat_uses_gwb_connector(FakeDRPage()) is False


def test_is_safe_zombie_page_protects_chat_tabs():
    from gwb.tools import browser_tools

    assert browser_tools._is_safe_zombie_page(
        {"type": "page", "title": "about:blank", "url": "https://gemini.google.com/app"}
    ) is True
    assert browser_tools._is_safe_zombie_page(
        {"type": "page", "title": "Gemini", "url": "https://gemini.google.com/app?gwb_worker=1"}
    ) is True
    assert browser_tools._is_safe_zombie_page(
        {"type": "page", "title": "about:blank", "url": "https://gemini.google.com/app/eeee5555ffff6666"}
    ) is False
    assert browser_tools._is_safe_zombie_page(
        {"type": "page", "title": "Example", "url": "https://example.com"}
    ) is False
    assert browser_tools._is_safe_zombie_page(
        {"type": "service_worker", "title": "about:blank", "url": "https://gemini.google.com/app"}
    ) is False


async def test_connect_cdp_evicts_hung_zombie_page_and_retries(monkeypatch):
    import pytest
    from gwb.tools import browser_tools
    from gwb.tools.dispatcher import ToolError

    calls = []

    class FakeChromium:
        async def connect_over_cdp(self, cdp_url, timeout=None):
            calls.append((cdp_url, timeout))
            if len(calls) == 1:
                raise TimeoutError("BrowserType.connect_over_cdp: Timeout 15000ms exceeded. <ws connected>")
            return "ok_browser"

    class FakePW:
        chromium = FakeChromium()

    monkeypatch.setattr(browser_tools, "is_cdp_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(browser_tools, "_evict_hung_zombie_pages", lambda _url: ["zombie-1"])
    res = await browser_tools._connect_cdp(FakePW(), "http://127.0.0.1:9222", False)
    assert res == "ok_browser"
    assert len(calls) == 2

    calls.clear()

    class AlwaysFailChromium:
        async def connect_over_cdp(self, cdp_url, timeout=None):
            calls.append((cdp_url, timeout))
            raise TimeoutError("BrowserType.connect_over_cdp: Timeout 15000ms exceeded. <ws connected>")

    class FailPW:
        chromium = AlwaysFailChromium()

    monkeypatch.setattr(browser_tools, "_evict_hung_zombie_pages", lambda _url: [])
    with pytest.raises(ToolError):
        await browser_tools._connect_cdp(FailPW(), "http://127.0.0.1:9222", False)


async def test_auto_continue_ignores_busy_deep_research_tab(ws, tmp_path, monkeypatch):
    import asyncio

    class FakePage:
        def __init__(self, url: str):
            self.url = url

        async def reload(self, **_kwargs):
            return None

        async def goto(self, url: str, **_kwargs):
            self.url = url

    dr_page = FakePage("https://gemini.google.com/app/dr_chat_1")
    gwb_page = FakePage("https://gemini.google.com/app/gwb_chat_2")

    class FakeBrowser:
        _pages = [dr_page, gwb_page]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    async def fake_connect(_p, _cdp_url, _launch_edge):
        return FakeBrowser()

    async def fake_is_busy(pg):
        return pg is dr_page

    async def fake_uses_gwb(pg):
        return pg is gwb_page

    async def fake_wait_sidebar(_pg, limit=12, timeout_s=90.0):
        return [
            {"chatId": "dr_chat_1", "title": "Deep Research"},
            {"chatId": "gwb_chat_2", "title": "GWB Work"},
        ]

    async def fake_read_sidebar(_pg, limit=12):
        return await fake_wait_sidebar(_pg, limit=limit)

    async def fake_extract_last_response(_pg):
        return (1, "进度已保存，请回复继续。")

    async def fake_flush(chat_id, sender, body, **kwargs):
        return {"chatId": chat_id, "coalescedCount": 1}

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_is_page_busy_streaming", fake_is_busy)
    monkeypatch.setattr(gemini_web_tools, "_chat_uses_gwb_connector", fake_uses_gwb)
    monkeypatch.setattr(gemini_web_tools, "_wait_sidebar_chats", fake_wait_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_read_sidebar_chats", fake_read_sidebar)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract_last_response)
    monkeypatch.setattr(gemini_web_tools, "_wait_last_response_text", lambda *_a, **_kw: asyncio.sleep(0, result="进度已保存，请回复继续。"))
    monkeypatch.setattr(gemini_web_tools, "_is_generating", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "_has_pending_permission_prompt", lambda _pg: asyncio.sleep(0, result=False))
    monkeypatch.setattr(gemini_web_tools, "enqueue_and_flush_main_chat", fake_flush)

    ctx = _make_ctx(ws, tmp_path)
    res = await gemini_web_tools.trigger_auto_continue(ctx, delay_s=0, require_incomplete_reply=True)
    assert res.get("sent") is True, res
    assert res["chatId"] == "gwb_chat_2"


def test_extract_turn_hints_filters_interpreter_and_generic_stopwords(monkeypatch):
    from gwb.tools.dispatcher import _extract_turn_hints

    monkeypatch.setenv("USERNAME", "AliceDev")
    args = {
        "CommandLine": (
            r'C:\Users\AliceDev\AppData\Local\Programs\Python\Python314\python.exe '
            r'D:\gemini\demo_video_plan\scripts\run_preflight.py'
        ),
        "Workdir": r"D:\gemini\demo_video_plan\artifacts",
    }
    hints = _extract_turn_hints(args)
    low = {h.lower() for h in hints}
    assert "demo_video_plan" in low
    assert "run_preflight.py" in low
    for noisy in ("python.exe", "python314", "alicedev", "gemini", "scripts", "artifacts", "programs"):
        assert noisy not in low, f"noisy hint leaked: {noisy} in {hints}"


async def test_extract_last_response_task_containers_and_no_stale_fallback():
    class FakeNode:
        def __init__(self, txt: str = "", children: dict | None = None):
            self._txt = txt
            self._children = children or {}

        async def inner_text(self, **_kwargs):
            return self._txt

        def locator(self, sel: str):
            return FakeNodeList(self._children.get(sel, []))

    class FakeNodeList:
        def __init__(self, items):
            self._items = list(items)

        async def count(self):
            return len(self._items)

        def nth(self, idx: int):
            return self._items[idx]

    class FakeDOMPage:
        def __init__(self, mapping):
            self._mapping = mapping

        def locator(self, sel: str):
            return FakeNodeList(self._mapping.get(sel, []))

    # Case 1: Latest model-response has empty markdown/message-content -> never return turn-1 markdown
    old_mr = FakeNode(children={".markdown": [FakeNode("上一轮旧回复")]})
    new_empty_mr = FakeNode(children={".markdown": [], "message-content": [FakeNode("")]})
    pg_multi = FakeDOMPage(
        {
            "model-response": [old_mr, new_empty_mr],
            "model-response .markdown": [FakeNode("上一轮旧回复")],
        }
    )
    assert await gemini_web_tools._extract_last_response(pg_multi) == (2, "")

    # Case 2: Task reply rendered inside model-response-content or spark-waiting-for-user-banner
    task_mr = FakeNode(
        children={
            ".markdown": [],
            "message-content": [FakeNode("")],
            "model-response-content": [FakeNode("Task plan output")],
        }
    )
    pg_task = FakeDOMPage({"model-response": [old_mr, task_mr]})
    assert await gemini_web_tools._extract_last_response(pg_task) == (2, "Task plan output")

    # Case 3: Standalone Task banner without model-response wrapper
    pg_standalone = FakeDOMPage(
        {
            "model-response": [],
            "spark-waiting-for-user-banner": [FakeNode("等待用户确认继续")],
        }
    )
    assert await gemini_web_tools._extract_last_response(pg_standalone) == (1, "等待用户确认继续")

    # Case 4: Collapsed luminous <code-block><pre style="display:none"> merges hidden JSON
    class HiddenCodeNode(FakeNode):
        def __init__(self, txt: str, hidden_blocks: list[str]):
            super().__init__(txt=txt)
            self._hidden_blocks = hidden_blocks

        async def evaluate(self, _expr: str):
            return self._hidden_blocks

    collapsed_mr = FakeNode(
        children={
            ".markdown": [HiddenCodeNode("分析完成\n\nJSON", ['{"region":"DEU","focus":"coverage"}'])]
        }
    )
    pg_collapsed = FakeDOMPage({"model-response": [collapsed_mr]})
    cnt4, txt4 = await gemini_web_tools._extract_last_response(pg_collapsed)
    assert cnt4 == 1
    assert '{"region":"DEU","focus":"coverage"}' in txt4

    # Case 5: JSON viewer <pre class="only-show-to-message-actions"> with 0x0 rect & model-thoughts shell not treated as still-thinking
    class ViewerPage(FakeDOMPage):
        async def evaluate(self, expr: str):
            if "only-show-to-message-actions" in expr or "model-thoughts" in expr:
                return False
            return False

    json_viewer_node = HiddenCodeNode("分析完成\n\nJSON", ['{\n  "region": "GBR",\n  "focus": "cost"\n}'])
    viewer_mr = FakeNode(children={".markdown": [json_viewer_node]})
    pg_viewer = ViewerPage({"model-response": [viewer_mr]})
    cnt5, txt5 = await gemini_web_tools._extract_last_response(pg_viewer)
    assert cnt5 == 1
    assert '"region": "GBR"' in txt5
    assert await gemini_web_tools._is_empty_response_still_thinking(pg_viewer) is False


async def test_task_mode_flag_in_run_parallel_and_followup(ws, tmp_path, monkeypatch):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    captured = []

    async def fake_send_and_collect(prompt, **kwargs):
        captured.append((prompt, kwargs))
        return {
            "chatId": "task_c1",
            "url": "https://gemini.google.com/u/1/app/task_c1",
            "title": "Task",
            "reply": "ok",
            "deleted": False,
        }

    monkeypatch.setattr(gemini_web_tools, "send_and_collect_on_chat", fake_send_and_collect)
    blocks, err = await disp.call(
        "gemini_web_agents",
        {
            "Action": "run_parallel",
            "TaskMode": True,
            "TimeoutSec": 480,
            "Tasks": [{"Role": "Miner", "Prompt": "check"}],
        },
    )
    assert not err, blocks
    assert captured[0][1]["task_mode"] is True
    assert captured[0][1]["timeout_s"] == 480

    # Verify followup with TaskMode=True enforces _require_task_mode on existing chat_id
    class FakePage:
        url = "https://gemini.google.com/u/1/app/existing123"

        async def bring_to_front(self):
            return None

    class FakeBrowser:
        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    fake_pg = FakePage()
    req_calls = []

    async def fake_connect(_p, _cdp, _launch):
        return FakeBrowser()

    async def fake_primary(_b, chat_id=None):
        return fake_pg

    async def fake_idle(_pg):
        return True

    async def fake_require(pg, *, select: bool):
        req_calls.append((pg.url, select))

    async def fake_send_wait(pg, prompt, files, timeout_s, *, enable_mcp=True, new_chat=False, task_mode=None):
        if task_mode:
            await gemini_web_tools._require_task_mode(pg, select=True)
        assert timeout_s == 480
        return "followup-ok"

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools, "_get_or_create_primary_page", fake_primary)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_idle)
    monkeypatch.setattr(gemini_web_tools, "_require_task_mode", fake_require)
    monkeypatch.setattr(gemini_web_tools, "_send_and_wait_with_self_heal", fake_send_wait)

    blocks2, err2 = await disp.call(
        "gemini_web_agents",
        {
            "Action": "followup",
            "ChatId": "existing123",
            "Prompt": "continue",
            "TaskMode": True,
            "TimeoutSec": 480,
        },
    )
    assert not err2, blocks2
    assert req_calls == [("https://gemini.google.com/u/1/app/existing123", True)]
    assert "followup-ok" in blocks2[0]["text"]


def test_subtask_callback_prefixes_gwb_and_dedups_mailbox(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    e1 = gemini_web_tools.enqueue_main_chat_message("main_dedup", "Watch/build", "构建完成")
    e2 = gemini_web_tools.enqueue_main_chat_message("main_dedup", "Watch/build", "构建完成")
    assert e1["id"] == e2["id"]
    assert len(gemini_web_tools.peek_mailbox_messages("main_dedup")) == 1

    single = gemini_web_tools.coalesce_mailbox_messages(
        [{"sender": "Watch/build", "body": "[Task Watcher Callback] ok"}]
    )
    assert single.startswith("@Gemini Win Bridge [子任务汇报 · Watch/build]\n")

    single_prefixed = gemini_web_tools.coalesce_mailbox_messages(
        [{"sender": "Swarm:sw1", "body": "@Gemini Win Bridge 已有前缀"}]
    )
    assert single_prefixed == "@Gemini Win Bridge [子任务汇报 · Swarm:sw1]\n已有前缀"

    multi = gemini_web_tools.coalesce_mailbox_messages(
        [
            {"sender": "Swarm:sw1", "body": "任务1"},
            {"sender": "Watch/build", "body": "@Gemini Win Bridge 任务2"},
        ]
    )
    assert multi.startswith("@Gemini Win Bridge [汇总 2 条后台汇报")
    assert "2. [Watch/build] 任务2" in multi
    assert gemini_web_tools.coalesce_mailbox_messages([{"sender": "AutoContinue", "body": "继续"}]) == "继续"


async def test_enqueue_and_flush_aborts_when_mcp_chip_missing_and_preserves_mailbox(tmp_path, monkeypatch):
    from gwb.tools._bg_state import is_transient_web_error

    async def fast_sleep(_sec):
        return None

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    class FakeBox:
        def __init__(self, state):
            self.state = state

        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def inner_html(self):
            return self.state["html"]

        async def inner_text(self):
            return self.state["text"]

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return self.state["text"]
            if "cloneNode" in expr:
                self.state["html"] = '<p><span data-at-mention-chip="true">Gemini Win Bridge</span> </p>'
                self.state["text"] = "Gemini Win Bridge "
                return {"ok": True, "text": self.state["text"]}
            return {"ok": True}

    class FakeSendBtn:
        def __init__(self, state):
            self.state = state

        async def is_visible(self, **_kw):
            return True

        async def is_disabled(self, **_kw):
            return False

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            self.state["sent"].append((self.state["html"], self.state["text"]))
            self.state["html"] = "<p><br></p>"
            self.state["text"] = ""

    class FakeKeyboard:
        def __init__(self, state):
            self.state = state

        async def press(self, key: str):
            if key == "Backspace":
                self.state["text"] = ""
                self.state["html"] = ""

        async def insert_text(self, txt: str):
            self.state["text"] += txt

    class FakePage:
        def __init__(self, state):
            self.url = "https://gemini.google.com/u/1/app/main_chip_01"
            self.state = state
            self.keyboard = FakeKeyboard(state)

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gemini_web_tools._INPUT_SELECTORS:
                return Wrap(FakeBox(self.state))
            if sel in gemini_web_tools._SEND_SELECTORS:
                return Wrap(FakeSendBtn(self.state))
            return Wrap(type("E", (), {"count": staticmethod(lambda: __import__("asyncio").sleep(0, result=0)), "is_visible": staticmethod(lambda **_k: __import__("asyncio").sleep(0, result=False))})())

        async def title(self):
            return "Gemini"

        async def evaluate(self, _expr: str):
            return ""

    class FakeBrowser:
        def __init__(self, page):
            self._pages = [page]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    state = {"html": "", "text": "", "sent": []}
    page = FakePage(state)
    fake_browser = FakeBrowser(page)

    async def fake_connect(_p, _cdp_url, _launch):
        return fake_browser

    async def fake_wait_idle(_pg, timeout_s=45):
        return True

    async def fake_page_issue(_pg):
        return None

    async def fake_extract(_pg):
        return (1, "prev")

    activate_flag = [False]

    async def fake_activate(_pg, _bx):
        if activate_flag[0]:
            state["html"] = '<p><span data-at-mention-chip="true">Gemini Win Bridge</span> </p>'
            state["text"] = "Gemini Win Bridge "
            return True
        return False

    monkeypatch.setattr(gemini_web_tools, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gemini_web_tools.browser_tools, "_all_pages", lambda b: b._pages)
    monkeypatch.setattr(gemini_web_tools, "_wait_idle_before_send", fake_wait_idle)
    monkeypatch.setattr(gemini_web_tools, "_page_state_issue", fake_page_issue)
    monkeypatch.setattr(gemini_web_tools, "_extract_last_response", fake_extract)
    monkeypatch.setattr(gemini_web_tools, "_ensure_main_chat_prefix", lambda _p, _c: __import__("asyncio").sleep(0, result=None))
    monkeypatch.setattr(gemini_web_tools, "_activate_mcp_connector", fake_activate)
    monkeypatch.setattr(gemini_web_tools, "_spawn_bg", lambda coro: coro.close() if hasattr(coro, "close") else None)

    with pytest.raises(ToolError, match="mcp_chip_missing") as exc_info:
        await gemini_web_tools.enqueue_and_flush_main_chat(
            "main_chip_01",
            "Watch/build",
            "构建已通过",
            mark_as_main=False,
            close_extra_tabs=False,
            wait_reply=False,
        )
    assert is_transient_web_error(exc_info.value) is True
    assert state["sent"] == []
    assert len(gemini_web_tools.peek_mailbox_messages("main_chip_01")) == 1

    activate_flag[0] = True
    res = await gemini_web_tools.enqueue_and_flush_main_chat(
        "main_chip_01",
        "Watch/build",
        "构建已通过",
        mark_as_main=False,
        close_extra_tabs=False,
        wait_reply=False,
    )
    assert res["sentOnly"] is True
    assert res["coalescedCount"] == 1
    assert len(state["sent"]) == 1
    assert "@Gemini Win Bridge" not in state["sent"][0][1]
    assert "[子任务汇报 · Watch/build]" in state["sent"][0][1]
    assert gemini_web_tools.peek_mailbox_messages("main_chip_01") == []


async def test_activate_mcp_connector_retries_even_when_chat_already_has_historical_chip(monkeypatch):
    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(gemini_web_tools.asyncio, "sleep", fast_sleep)

    state = {"attempts": 0, "html": "", "text": ""}

    class FakeKeyboard:
        async def press(self, key: str):
            if key == "Backspace":
                state["html"] = ""
                state["text"] = ""

        async def type(self, txt: str, delay: int = 0):
            if "@" in txt:
                state["attempts"] += 1
            state["text"] += txt

        async def insert_text(self, txt: str):
            state["text"] += txt

    class FakeOpt:
        @property
        def first(self):
            return self

        def filter(self, **_kw):
            return self

        async def wait_for(self, **_kw):
            if state["attempts"] == 1:
                raise TimeoutError("first @ menu open missed")
            return None

        async def click(self, **_kw):
            state["html"] = '<p><span data-at-mention-chip="true">Gemini Win Bridge</span> </p>'
            state["text"] = "Gemini Win Bridge "

    class FakeBox:
        async def click(self, **_kw):
            return None

        async def inner_html(self):
            return state["html"]

        async def inner_text(self):
            return state["text"]

        async def evaluate(self, _expr: str):
            return {"ok": True}

    class FakePage:
        url = "https://gemini.google.com/u/1/app/hist_chip_1"
        keyboard = FakeKeyboard()

        def locator(self, _sel: str):
            return FakeOpt()

        async def title(self):
            return "Gemini"

        async def evaluate(self, expr: str):
            if "data-at-mention-chip" in expr:
                return True
            return ""

    ok = await gemini_web_tools._activate_mcp_connector(FakePage(), FakeBox())
    assert ok is True
    assert state["attempts"] == 2


async def test_switch_chat_spa_preserves_registered_account_route_u1(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    gemini_web_tools.bind_chat_cdp_url(
        "target_u1_cid",
        "http://127.0.0.1:9222",
        url="https://gemini.google.com/u/1/app/target_u1_cid",
    )

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.goto_urls: list[str] = []

        async def goto(self, url: str, **_kw):
            self.goto_urls.append(url)
            self.url = url

        async def evaluate(self, _expr: str):
            return None

    pg_u0 = FakePage("https://gemini.google.com/app/other_u0_cid")
    await gemini_web_tools._switch_chat_spa(pg_u0, "target_u1_cid")
    assert pg_u0.goto_urls == ["https://gemini.google.com/u/1/app/target_u1_cid"]

    pg_newtab = FakePage("edge://newtab/")
    await gemini_web_tools._switch_chat_spa(pg_newtab, "target_u1_cid")
    assert pg_newtab.goto_urls == ["https://gemini.google.com/u/1/app/target_u1_cid"]
