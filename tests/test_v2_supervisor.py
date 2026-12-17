"""Tests for V2.0 P1-03 Gemini Task Research Supervisor & strict 9223 isolation."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS, ToolError
from gwb.tools import browser_tools, gemini_web_tools as gw, wake_gemini


def _make_ctx(ws: Path, tmp_path: Path) -> AppContext:
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            emergency_readonly=False,
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )


@pytest.mark.asyncio
async def test_strict_9223_rejects_9222_and_never_falls_back(tmp_path, monkeypatch):
    for bad_cdp in (
        "http://127.0.0.1:9222",
        "http://localhost:9222/",
        "http://127.0.0.1:9224",
        "http://192.168.1.5:9223",
        "",
    ):
        with pytest.raises(ValueError, match="9223"):
            wake_gemini._validate_local_cdp_url(bad_cdp)

    cfg_dir = tmp_path / "cfg"
    jobs_dir = cfg_dir / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "research"
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "cdpUrl": "http://127.0.0.1:9222",
                "prompt": "Check alpha",
                "reportDir": str(report_dir),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    alpha_called = False

    async def should_not_call(*_a, **_kw):
        nonlocal alpha_called
        alpha_called = True
        return '{"region":"DEU","focus":"cost"}'

    with monkeypatch.context() as m:
        m.setattr(wake_gemini, "_alpha_task", should_not_call)
        with pytest.raises(ValueError, match="9223"):
            await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert alpha_called is False
    alerts = (report_dir / "alpha_supervisor_alerts.jsonl").read_text(encoding="utf-8")
    assert "invalid_alpha_cdp_port" in alerts

    # Missing cdpUrl on alpha-24h-watchdog must default strictly to 9223 (never 9222)
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "prompt": "Check alpha",
                "reportDir": str(report_dir),
            }
        ),
        encoding="utf-8",
    )
    seen_cdp: list[str] = []

    async def fake_alpha(_prompt, cdp_url, _launch, _timeout, _cfg):
        seen_cdp.append(cdp_url)
        return '{"schema_version":2,"region":"DEU","focus":"cost"}'

    with monkeypatch.context() as m:
        m.setattr(wake_gemini, "_alpha_task", fake_alpha)
        await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert seen_cdp == ["http://127.0.0.1:9223"]

    # Unreachable 9223 must raise explicit alert/error and NEVER retry on 9222
    connect_attempts: list[str] = []

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    async def unreachable_connect(_pw, cdp_url, _launch):
        connect_attempts.append(cdp_url)
        raise ToolError(f"cannot connect {cdp_url}")

    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", unreachable_connect)

    with pytest.raises(RuntimeError, match="9223.*9222"):
        await wake_gemini._alpha_task(
            "mine",
            "http://127.0.0.1:9223",
            False,
            30,
            {"alphaBase": "https://gemini.google.com/u/1/app", "reportDir": str(report_dir)},
        )
    assert connect_attempts == ["http://127.0.0.1:9223"]
    assert "cdp_9223_unreachable" in (report_dir / "alpha_supervisor_alerts.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_gemini_web_agents_9223_isolation_and_no_task_downgrade(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    gw.bind_chat_cdp_url("alpha_bound_9223", "http://127.0.0.1:9223")

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)

    # Cross-port access to a 9223-bound Alpha chat via 9222 must be blocked
    blocks, err = await disp.call(
        "gemini_web_agents",
        {
            "Action": "followup",
            "ChatId": "alpha_bound_9223",
            "CdpUrl": "http://127.0.0.1:9222",
            "Prompt": "status",
        },
    )
    assert err
    assert "9223" in blocks[0]["text"]

    # New chat on 9223 with TaskMode=False must be rejected (never downgrade)
    blocks_dg, err_dg = await disp.call(
        "gemini_web_agents",
        {
            "Action": "run_parallel",
            "CdpUrl": "http://127.0.0.1:9223",
            "TaskMode": False,
            "Tasks": [{"Role": "Alpha", "Prompt": "check"}],
        },
    )
    assert err_dg
    assert "downgrade" in blocks_dg[0]["text"].lower()

    # Unspecified CdpUrl for 9223-bound chat auto-routes to 9223 without touching 9222
    connect_urls: list[str] = []

    class FakePage:
        url = "https://gemini.google.com/u/1/app/alpha_bound_9223"

        async def bring_to_front(self):
            return None

    class FakeBrowser:
        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())

    async def fake_connect(_pw, cdp_url, _launch):
        connect_urls.append(cdp_url)
        return FakeBrowser()

    monkeypatch.setattr(gw.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(gw, "_get_or_create_primary_page", AsyncMock(return_value=FakePage()))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_send_and_wait_with_self_heal", AsyncMock(return_value="ok"))

    blocks_ok, err_ok = await disp.call(
        "gemini_web_agents",
        {"Action": "followup", "ChatId": "alpha_bound_9223", "Prompt": "check"},
    )
    assert not err_ok, blocks_ok
    assert connect_urls == ["http://127.0.0.1:9223"]


@pytest.mark.asyncio
async def test_alpha_session_halts_cleanly_on_login_expired_captcha_or_account_mismatch(tmp_path, monkeypatch):
    assert gw._detect_login_or_risk("https://gemini.google.com/app", "Gemini", "Session expired, please sign in") == "not_logged_in"
    assert gw._detect_login_or_risk("https://gemini.google.com/app", "Google", "Verify it's you") == "captcha:verify it's you"

    class RiskPage:
        def __init__(self, url: str, issue: str | None, acct_hint: str = ""):
            self.url = url
            self._issue = issue
            self._acct = acct_hint
            self.closed = False
            self.clicked = False

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

        async def add_init_script(self, _s):
            return None

        async def evaluate(self, expr: str, arg=None):
            if "window.name === owner" in expr:
                return True
            if "data-email" in expr:
                return self._acct
            return ""

    class FakeContext:
        def __init__(self, pages_list):
            self._pages = pages_list

        async def new_page(self):
            pg = self._pages[0]
            return pg

    class FakeBrowser:
        def __init__(self, pg):
            self.pages_list = [pg]
            self.contexts = [FakeContext(self.pages_list)]
            self.closed = False

        async def close(self):
            self.closed = True

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)

    report_dir = tmp_path / "alpha_reports"

    # Case 1: CAPTCHA / login challenge -> halt cleanly without bypassing, close temp page, log critical alert
    risk_pg = RiskPage("https://gemini.google.com/u/1/app", "captcha:recaptcha")
    browser1 = FakeBrowser(risk_pg)

    async def fake_goto1(pg, url, timeout_ms=30000):
        pg.url = url

    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser1))
    monkeypatch.setattr(gw, "_safe_goto", fake_goto1)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value="captcha:recaptcha"))

    with pytest.raises(gw._AccountRiskError, match="人机验证"):
        await wake_gemini._alpha_task(
            "mine",
            "http://127.0.0.1:9223",
            False,
            30,
            {"alphaBase": "https://gemini.google.com/u/1/app", "reportDir": str(report_dir)},
        )
    assert risk_pg.closed is True
    assert browser1.closed is True
    events_log = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "[CRITICAL] alpha_session_risk" in events_log

    # Case 2: Expected Google account mismatch -> halt cleanly without bypassing
    mismatch_pg = RiskPage("https://gemini.google.com/u/1/app", None, acct_hint="wrong@example.com")
    browser2 = FakeBrowser(mismatch_pg)
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser2))
    monkeypatch.setattr(gw, "_safe_goto", fake_goto1)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))

    with pytest.raises(gw._AccountRiskError, match="account mismatch"):
        await wake_gemini._alpha_task(
            "mine",
            "http://127.0.0.1:9223",
            False,
            30,
            {
                "alphaBase": "https://gemini.google.com/u/1/app",
                "expectedAccount": "alpha@example.com",
                "reportDir": str(report_dir),
            },
        )
    assert mismatch_pg.closed is True
    assert browser2.closed is True


@pytest.mark.asyncio
async def test_alpha_task_bounded_wait_on_busy_tab_and_lock_without_preemption(tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.win_name = "__gwb_worker_tab__"
            self.closed = False
            self.reloaded = False

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

        async def reload(self, **_kw):
            self.reloaded = True

        async def evaluate(self, expr: str, arg=None):
            if "window.name = owner" in expr or "window.name = n" in expr:
                self.win_name = str(arg or "")
                return self.win_name
            if "window.name === owner" in expr:
                return self.win_name == arg
            if "String(window.name" in expr:
                return self.win_name
            return None

    class FakeBrowser:
        def __init__(self, pg):
            self.pages_list = [pg]
            self.contexts = []

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    async def fast_sleep(_s):
        return None

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))

    main_pg = FakePage("https://gemini.google.com/u/1/app/alpha_task_chat1")
    browser = FakeBrowser(main_pg)
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))

    seen_timeouts: list[float] = []

    async def busy_idle_wait(_pg, timeout_s: float = 45.0):
        seen_timeouts.append(timeout_s)
        return False

    send_mock = AsyncMock()
    monkeypatch.setattr(gw, "_wait_idle_before_send", busy_idle_wait)
    monkeypatch.setattr(gw, "_send_prompt_on_page", send_mock)

    report_dir = tmp_path / "alpha_reports"
    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "alpha_task_chat1",
        "persistentTaskChat": True,
        "busyWaitTimeoutSec": 6,
        "reportDir": str(report_dir),
    }

    with pytest.raises(RuntimeError, match="still generating after bounded wait"):
        await wake_gemini._alpha_task("mine", "http://127.0.0.1:9223", False, 120, cfg)
    assert seen_timeouts == [6.0]
    send_mock.assert_not_awaited()
    assert main_pg.closed is False
    assert main_pg.reloaded is False
    assert main_pg.win_name == "__gwb_worker_tab__"

    # Held 9223 CDP lock waits boundedly and aborts cleanly without preemption
    lock_9223 = browser_tools.cdp_lock_for("http://127.0.0.1:9223")
    await lock_9223.acquire()
    try:
        cfg_short = dict(cfg, busyWaitTimeoutSec=0.05)
        # Note: _resolve_busy_wait_sec clamps lower bound to 2.0s; test with monkeypatched timeout via lock
        monkeypatch.setattr(wake_gemini, "_resolve_busy_wait_sec", lambda *_a, **_k: 0.05)
        with pytest.raises(RuntimeError, match="busy with another active job"):
            await wake_gemini._alpha_task("mine", "http://127.0.0.1:9223", False, 30, cfg_short)
    finally:
        lock_9223.release()
    assert "cdp_9223_busy_timeout" in (report_dir / "alpha_supervisor_alerts.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_send_prompt_double_verifies_task_mode_pre_input_and_pre_send(monkeypatch):
    events: list[str] = []

    class FakeKeyboard:
        async def insert_text(self, text: str):
            events.append(f"insert_text:{text}")

        async def press(self, key: str):
            events.append(f"press:{key}")

    class FakeBox:
        async def click(self, **_kw):
            events.append("box_click")

        async def inner_text(self):
            return ""

    class FakeSendBtn:
        async def get_attribute(self, name: str):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            events.append("send_click")

    class FakePage:
        url = "https://gemini.google.com/u/1/app"
        keyboard = FakeKeyboard()

        async def bring_to_front(self):
            return None

    box = FakeBox()
    send_btn = FakeSendBtn()

    async def fake_find_first(_pg, selectors, timeout_ms=800):
        if selectors is gw._INPUT_SELECTORS:
            return box
        if selectors is gw._SEND_SELECTORS:
            return send_btn
        return None

    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(0, "")))
    monkeypatch.setattr(gw, "_find_first_visible", fake_find_first)
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))

    # Case 1: Happy path confirms select=True -> pre_input(select=False) -> insert_text -> pre_send(select=False) -> send_click
    async def req_ok(_pg, *, select: bool):
        events.append(f"require_task:{select}")

    monkeypatch.setattr(gw, "_require_task_mode", req_ok)
    await gw._send_prompt_on_page(FakePage(), "hello alpha", None, enable_mcp=False, new_chat=True, task_mode=True)
    assert events == [
        "require_task:True",
        "box_click",
        "require_task:False",
        "insert_text:hello alpha",
        "require_task:False",
        "send_click",
    ]

    # Case 2: Task mode lost right before text input (pre_input fails) -> aborts without typing or sending
    events.clear()
    calls_2 = 0

    async def fail_pre_input(_pg, *, select: bool):
        nonlocal calls_2
        calls_2 += 1
        events.append(f"require_task:{select}")
        if calls_2 == 2:
            raise ToolError("Gemini Task mode unconfirmed. New chat blocked.")

    monkeypatch.setattr(gw, "_require_task_mode", fail_pre_input)
    with pytest.raises(ToolError, match="unconfirmed"):
        await gw._send_prompt_on_page(FakePage(), "hello alpha", None, enable_mcp=False, new_chat=True, task_mode=True)
    assert not any(e.startswith("insert_text:") or e in ("send_click", "press:Enter") for e in events)

    # Case 3: Task mode lost right before clicking Send (pre_send fails) -> aborts without clicking Send or pressing Enter
    events.clear()
    calls_3 = 0

    async def fail_pre_send(_pg, *, select: bool):
        nonlocal calls_3
        calls_3 += 1
        events.append(f"require_task:{select}")
        if calls_3 == 3:
            raise ToolError("Gemini Task mode unconfirmed. New chat blocked.")

    monkeypatch.setattr(gw, "_require_task_mode", fail_pre_send)
    with pytest.raises(ToolError, match="unconfirmed"):
        await gw._send_prompt_on_page(FakePage(), "hello alpha", None, enable_mcp=False, new_chat=True, task_mode=True)
    assert "insert_text:hello alpha" in events
    assert "send_click" not in events
    assert "press:Enter" not in events


def test_schema_v2_validation_and_prompt_contract():
    v2_payload = {
        "schema_version": 2,
        "decision_id": "dec-20261217-1930-01",
        "valid_until": "2026-12-17T21:30:00Z",
        "priority": "high",
        "region": "DEU",
        "universe": "TOP500",
        "focus": "orthogonal",
        "target_datasets": [
            "DEU|TOP500:model25",
            {"region": "GBR", "universe": "TOP700", "dataset": "analyst7", "limit": 24, "priority": "high"},
        ],
        "stop_datasets": ["GBR|TOP700:pv29"],
        "priority_remedy_ids": ["le5Z9ALA", "akQXW0ZO"],
        "kb_sync_requested": True,
        "expected_improvement": {"sharpe_delta": 0.18, "fitness_delta": 0.25, "summary": "Lift Fit>2.0"},
        "evidence": [
            "le5Z9ALA Sh=1.61 Fit=1.49 SC=0.0952",
            {"metric": "paid_room", "value": 223},
        ],
        "bug_reports": [{"component": "gwb", "severity": "low", "title": "minor warning"}],
        "distilled_learnings": ["Avoid decay > 8 when turnover <= 12.5%"],
    }
    parsed = wake_gemini._parse_alpha_advice(json.dumps(v2_payload))
    assert parsed == v2_payload
    assert json.loads(wake_gemini._serialize_alpha_advice(parsed)) == v2_payload

    # Invalid v2 fields must be rejected
    bad_variants = [
        {"schema_version": 3, "region": "DEU", "focus": "cost"},
        {"schema_version": True, "region": "DEU", "focus": "cost"},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "decision_id": ""},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "decision_id": "bad\nid"},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "valid_until": "not-a-timestamp"},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "valid_until": False},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "priority": "bogus"},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "priority": 99},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "target_datasets": [{"dataset": "m", "extra": 1}]},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "target_datasets": [""]},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "expected_improvement": {}},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "expected_improvement": True},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "evidence": [123]},
        {"schema_version": 2, "region": "DEU", "focus": "cost", "exec": "rm -rf /"},
    ]
    for bad in bad_variants:
        assert wake_gemini._validate_alpha_advice(bad) is None

    prompt = wake_gemini._build_alpha_prompt("Analyze current alpha pipeline")
    assert "schema_version" in prompt
    assert "decision_id" in prompt
    assert "expected_improvement" in prompt
    # Idempotent when schema_version already mentioned
    assert wake_gemini._build_alpha_prompt(prompt) == prompt


@pytest.mark.asyncio
async def test_parse_failure_preserves_raw_verbatim_repairs_once_and_records_backoff_without_exec(tmp_path, monkeypatch):
    raw_dir = tmp_path / "raw_replies"

    # Case 1: Markdown fences + chatter + trailing commas + truncated bracket/brace + commas inside strings preserved
    malformed_repairable = (
        "已完成分析 {无关说明}，输出如下：\n"
        "```json\n"
        '{\n'
        '  "schema_version": 2,\n'
        '  "decision_id": "dec-repair-1",\n'
        '  "valid_until": "2026-12-18T00:00:00Z",\n'
        '  "priority": "high",\n'
        '  "region": "DEU",\n'
        '  "focus": "orthogonal",\n'
        '  "notes": "keep, ] } inside string",\n'
        '  "target_datasets": ["DEU|TOP500:model25", "GBR|TOP700:analyst7",\n'
    )
    meta_ok: dict[str, object] = {}
    repaired = wake_gemini._parse_alpha_advice(
        malformed_repairable, allow_repair=True, raw_dump_dir=raw_dir, meta_out=meta_ok
    )
    assert repaired is not None
    assert meta_ok["repaired"] is True
    assert repaired["schema_version"] == 2
    assert repaired["notes"] == "keep, ] } inside string"
    assert repaired["target_datasets"] == ["DEU|TOP500:model25", "GBR|TOP700:analyst7"]
    raw_saved_path = Path(str(meta_ok["raw_path"]))
    assert raw_saved_path.is_file()
    assert raw_saved_path.read_text(encoding="utf-8") == malformed_repairable

    # Case 2: Unrepairable text / script payload inside _alpha_task -> raw preserved verbatim, 1 repair fails,
    # backoff recorded, and NEVER executed as script!
    exec_calls: list[object] = []
    monkeypatch.setattr(
        wake_gemini.subprocess,
        "run",
        lambda *a, **kw: exec_calls.append((a, kw)),
    )

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.closed = False

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

        async def add_init_script(self, _s):
            return None

        async def evaluate(self, expr: str, arg=None):
            if "window.name === owner" in expr:
                return True
            return ""

    class FakeContext:
        def __init__(self, pg):
            self._pg = pg

        async def new_page(self):
            return self._pg

    class FakeBrowser:
        def __init__(self, pg):
            self.pages_list = [pg]
            self.contexts = [FakeContext(pg)]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    bad_script_reply = "```python\nimport os\nos.system('echo PWNED')\n```\n{\"region\":\"CHN\",\"focus\":\"cost\",}"
    pg_bad = FakePage("https://gemini.google.com/u/1/app")
    browser_bad = FakeBrowser(pg_bad)

    async def fake_goto(pg, url, timeout_ms=30000):
        pg.url = url

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser_bad))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_safe_goto", fake_goto)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_send_prompt_on_page", AsyncMock(return_value=(0, "")))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_is_empty_response_still_thinking", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(1, bad_script_reply)))

    report_dir = tmp_path / "watchdog_reports"
    with pytest.raises(RuntimeError, match="invalid alpha advice"):
        await wake_gemini._alpha_task(
            "mine",
            "http://127.0.0.1:9223",
            False,
            10,
            {"alphaBase": "https://gemini.google.com/u/1/app", "reportDir": str(report_dir)},
        )

    assert exec_calls == []
    dumped = list((report_dir / "raw_replies").glob("alpha-raw-*.txt"))
    assert len(dumped) == 1
    assert dumped[0].read_text(encoding="utf-8") == bad_script_reply
    backoff = wake_gemini._load_alpha_backoff(report_dir)
    assert backoff["consecutive_failures"] == 1
    assert backoff["next_allowed_at"] > time.time()
    assert backoff["raw_reply_path"] == str(dumped[0])


@pytest.mark.asyncio
async def test_alpha_watchdog_honors_and_clears_backoff(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    jobs_dir = cfg_dir / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "research"
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "cdpUrl": "http://127.0.0.1:9223",
                "prompt": "Run alpha",
                "reportDir": str(report_dir),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    st1 = wake_gemini._record_alpha_backoff(report_dir, reason="invalid alpha advice", base_sec=60)
    assert st1["consecutive_failures"] == 1
    assert st1["backoff_seconds"] == 60
    st2 = wake_gemini._record_alpha_backoff(report_dir, reason="invalid alpha advice", base_sec=60)
    assert st2["consecutive_failures"] == 2
    assert st2["backoff_seconds"] == 120

    called = 0

    async def fake_alpha(*_a, **_kw):
        nonlocal called
        called += 1
        return '{"schema_version":2,"decision_id":"d1","region":"DEU","focus":"cost"}'

    monkeypatch.setattr(wake_gemini, "_alpha_task", fake_alpha)

    # While backoff is active, run_wake_job skips without calling _alpha_task
    res_skip = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert res_skip == report_dir
    assert called == 0
    assert "skipped: backoff active" in (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")

    # Expire backoff and verify next run executes & clears backoff state
    expired = wake_gemini._load_alpha_backoff(report_dir)
    expired["next_allowed_at"] = time.time() - 5
    wake_gemini._atomic_write_text(
        wake_gemini._backoff_state_path(report_dir),
        json.dumps(expired),
    )
    out = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert called == 1
    assert out.is_file()
    cleared = wake_gemini._load_alpha_backoff(report_dir)
    assert cleared["consecutive_failures"] == 0
    assert cleared["next_allowed_at"] == 0.0
