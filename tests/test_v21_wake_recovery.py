"""V2.1 regression tests for wake_gemini session recovery, graded backoff/degraded state machine,
orphan __gwb_driver_busy__ lock cleanup, Task double-verification, stage timings, and 9223 isolation.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gwb.tools.dispatcher import ToolError
from gwb.tools import browser_tools, gemini_web_tools as gw, wake_gemini


class PlaywrightLikeTimeoutError(Exception):
    """Mimics playwright._impl._errors.TimeoutError (subclass of Exception, not builtins.TimeoutError)."""


class RichFakePage:
    """ controllable mock Page for 9223 Gemini Task recovery tests."""

    def __init__(
        self,
        url: str,
        *,
        win_name: str = "",
        draft_text: str = "",
        uq_texts: list[str] | None = None,
        fail_first_owner_check_in_finally: bool = False,
    ):
        self.url = url
        self.win_name = win_name
        self.draft_text = draft_text
        self.uq_texts: list[str] = list(uq_texts or [])
        self.closed = False
        self.reload_count = 0
        self.gotos: list[str] = []
        self.init_scripts: list[str] = []
        self.draft_clear_calls = 0
        self.evaluate_calls = 0
        self._fail_owner_check_once = fail_first_owner_check_in_finally
        self.ready_for_owner_glitch = False

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    async def reload(self, **_kwargs) -> None:
        self.reload_count += 1

    async def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    async def evaluate(self, expr: str, arg=None):
        self.evaluate_calls += 1
        if "window.name = owner" in expr or "window.name = n" in expr:
            self.win_name = str(arg or "")
            return self.win_name
        if "window.name === owner" in expr:
            if self.ready_for_owner_glitch and self._fail_owner_check_once:
                self._fail_owner_check_once = False
                raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
            return self.win_name == arg
        if "String(window.name" in expr:
            return self.win_name
        if "deleteContentBackward" in expr and "ql-editor" in expr:
            self.draft_clear_calls += 1
            removed = len(self.draft_text.strip())
            self.draft_text = ""
            return removed
        if "querySelectorAll('user-query')" in expr:
            fp = str(arg or "")
            last_txt = self.uq_texts[-1] if self.uq_texts else ""
            norm_last = " ".join(last_txt.split())
            return {"uqCount": len(self.uq_texts), "hasFp": bool(fp and fp in norm_last)}
        return ""


class UntouchableNotebookPage:
    """Represents the co-hosted 9223 NotebookLM tab that wake_gemini must never touch."""

    url = "https://notebook.google.com/notebook/88a7ea71-f668-4a78-bd42-91fd04adf07e?authuser=1"

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, *_a, **_kw):  # pragma: no cover
        raise AssertionError("NotebookLM page on 9223 must never be evaluated or modified by wake_gemini")

    async def reload(self, **_kw):  # pragma: no cover
        raise AssertionError("NotebookLM page on 9223 must never be reloaded by wake_gemini")

    async def close(self):  # pragma: no cover
        raise AssertionError("NotebookLM page on 9223 must never be closed by wake_gemini")


class FakeContext:
    def __init__(self, pages_list: list):
        self._pages = pages_list

    async def new_page(self) -> RichFakePage:
        pg = RichFakePage("about:blank")
        self._pages.append(pg)
        return pg


class FakeBrowser:
    def __init__(self, pages_list: list):
        self.pages_list = pages_list
        self.contexts = [FakeContext(pages_list)]
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakePW:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


def _write_watchdog_job(cfg_dir: Path, report_dir: Path, **extra) -> None:
    jobs_dir = cfg_dir / "wake-jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "name": "alpha-24h-watchdog",
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "f4d02279fca5d4ae",
        "persistentTaskChat": True,
        "enableMcp": True,
        "timeoutSec": 30,
        "prompt": "你是 Brain App 24 小时持续研究监督员",
        "reportDir": str(report_dir),
        "cdpUrl": "http://127.0.0.1:9223",
        "launchEdge": False,
    }
    doc.update(extra)
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(doc, ensure_ascii=False), encoding="utf-8"
    )


async def _fake_safe_reload(pg, **_kw) -> None:
    await pg.reload(**_kw)


def _expire_backoff_window(report_dir: Path) -> None:
    st = wake_gemini._load_alpha_backoff(report_dir)
    st["next_allowed_at"] = time.time() - 1.0
    wake_gemini._atomic_write_text(
        wake_gemini._backoff_state_path(report_dir),
        json.dumps(st, ensure_ascii=False, indent=2) + "\n",
    )


@pytest.mark.asyncio
async def test_timeout_and_tool_error_record_backoff_without_double_counting(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    report_dir = tmp_path / "research_gbr_deu"
    _write_watchdog_job(cfg_dir, report_dir)
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    notebook_pg = UntouchableNotebookPage()
    gemini_pg = RichFakePage("https://gemini.google.com/u/1/app/f4d02279fca5d4ae")
    browser = FakeBrowser([notebook_pg, gemini_pg])

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(11, "old_resp")))

    # Failure 1: Playwright Locator.click TimeoutError -> must write alpha_supervisor_backoff.json (count == 1)
    monkeypatch.setattr(
        gw,
        "_send_prompt_on_page",
        AsyncMock(side_effect=PlaywrightLikeTimeoutError("Locator.click: Timeout 10000ms exceeded.")),
    )
    with pytest.raises(PlaywrightLikeTimeoutError, match="Timeout 10000ms exceeded"):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")

    backoff_path = report_dir / "alpha_supervisor_backoff.json"
    assert backoff_path.is_file()
    b1 = wake_gemini._load_alpha_backoff(report_dir)
    assert b1["consecutive_failures"] == 1
    assert b1["degraded"] is False
    assert b1["recovery_required"] is False
    assert "Timeout 10000ms exceeded" in b1["last_error"]
    assert gemini_pg.win_name == ""

    # Failure 2 (after expiring wait window): ToolError ("未在 Gemini 页面找到输入框") -> count == 2 (not 3 or 4)
    _expire_backoff_window(report_dir)
    monkeypatch.setattr(
        gw,
        "_send_prompt_on_page",
        AsyncMock(side_effect=ToolError("未在 Gemini 页面找到输入框，可能未登录或前端改版")),
    )
    monkeypatch.setattr(gw, "_safe_reload", _fake_safe_reload)

    with pytest.raises(ToolError, match="未在 Gemini 页面找到输入框"):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")

    b2 = wake_gemini._load_alpha_backoff(report_dir)
    assert b2["consecutive_failures"] == 2
    assert b2["recovery_required"] is True
    assert b2["degraded"] is False
    assert "ToolError" in b2["last_error"]
    # Tier-2 recovery (_safe_reload) already triggered on the 2nd consecutive failure!
    assert gemini_pg.reload_count == 1
    assert gemini_pg.win_name == ""


@pytest.mark.asyncio
async def test_graded_recovery_2_failures_heal_3_failures_degraded_alert_and_reset_on_success(
    tmp_path, monkeypatch
):
    cfg_dir = tmp_path / "cfg"
    report_dir = tmp_path / "research_gbr_deu"
    _write_watchdog_job(cfg_dir, report_dir)
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    oversized_draft = ("你是 Brain App 24 小时持续研究 " + ("X" * 14500)) * 7  # >100,000 chars
    assert len(oversized_draft) > 100_000
    gemini_pg = RichFakePage(
        "https://gemini.google.com/u/1/app/f4d02279fca5d4ae",
        draft_text=oversized_draft,
    )
    browser = FakeBrowser([UntouchableNotebookPage(), gemini_pg])

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(5, "prev")))
    monkeypatch.setattr(gw, "_safe_reload", _fake_safe_reload)

    # Round 1 fails -> consecutive_failures = 1, no full reload yet
    monkeypatch.setattr(
        gw,
        "_send_prompt_on_page",
        AsyncMock(side_effect=TimeoutError("Locator.click: Timeout 10000ms exceeded.")),
    )
    with pytest.raises(TimeoutError):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")
    st1 = wake_gemini._load_alpha_backoff(report_dir)
    assert st1["consecutive_failures"] == 1
    assert st1["degraded"] is False
    assert gemini_pg.reload_count == 0

    # Re-inject 102k draft to verify Tier-2 session recovery clears it after _safe_reload on Round 2
    gemini_pg.draft_text = oversized_draft
    _expire_backoff_window(report_dir)

    # Round 2 also fails -> triggers _safe_reload + 102k draft cleanup + remy check; records consecutive_failures = 2
    with pytest.raises(TimeoutError):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")
    st2 = wake_gemini._load_alpha_backoff(report_dir)
    assert st2["consecutive_failures"] == 2
    assert st2["recovery_required"] is True
    assert st2["degraded"] is False
    assert gemini_pg.reload_count == 1
    assert gemini_pg.draft_text == ""
    assert gemini_pg.draft_clear_calls >= 1

    # Round 3 fails -> consecutive_failures = 3 -> degraded: true + critical alert alpha_supervisor_degraded
    _expire_backoff_window(report_dir)
    with pytest.raises(TimeoutError):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")
    st3 = wake_gemini._load_alpha_backoff(report_dir)
    assert st3["consecutive_failures"] == 3
    assert st3["degraded"] is True
    assert st3["stage"] == "degraded"
    assert st3["backoff_seconds"] >= 240

    alerts_file = report_dir / "alpha_supervisor_alerts.jsonl"
    assert alerts_file.is_file()
    alert_records = [json.loads(line) for line in alerts_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r["kind"] == "alpha_supervisor_degraded" and r["cdp_port"] == 9223 for r in alert_records)
    events_text = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "[CRITICAL] alpha_supervisor_degraded" in events_text

    # While degraded backoff is active, run_wake_job skips safely without hitting CDP
    skip_res = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert skip_res == report_dir
    assert "[degraded=true]" in (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")

    # Round 4 (after degraded backoff expires) recovers and returns valid V2 Alpha advice -> clears degraded & backoff!
    _expire_backoff_window(report_dir)
    valid_reply = json.dumps(
        {
            "schema_version": 2,
            "decision_id": "adv-recovered-v21",
            "valid_until": "2026-12-18T06:00:00Z",
            "priority": "high",
            "region": "DEU",
            "focus": "orthogonal",
            "target_datasets": ["DEU|TOP500:model25"],
        }
    )
    monkeypatch.setattr(gw, "_send_prompt_on_page", AsyncMock(return_value=(5, "prev")))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(6, valid_reply)))

    report_path = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert report_path.is_file()
    assert "adv-recovered-v21" in report_path.read_text(encoding="utf-8")

    st_recovered = wake_gemini._load_alpha_backoff(report_dir)
    assert st_recovered["consecutive_failures"] == 0
    assert st_recovered["degraded"] is False
    assert st_recovered["recovery_required"] is False
    assert st_recovered["next_allowed_at"] == 0.0
    assert st_recovered["stage"] == "healthy"


@pytest.mark.asyncio
async def test_in_round_anti_duplicate_send_and_account_risk_never_reloads(tmp_path, monkeypatch):
    report_dir = tmp_path / "research_anti_dup"
    gemini_pg = RichFakePage(
        "https://gemini.google.com/u/1/app/f4d02279fca5d4ae",
        uq_texts=["earlier query"],
    )
    browser = FakeBrowser([gemini_pg])

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))

    send_attempts = 0

    async def send_actually_landed_then_timed_out(pg, prompt, *_a, **_kw):
        nonlocal send_attempts
        send_attempts += 1
        # Simulate prompt already appearing in user-query DOM before Locator.click timed out
        pg.uq_texts.append(prompt)
        raise PlaywrightLikeTimeoutError("Locator.click: Timeout 10000ms exceeded.")

    resp_calls = 0

    async def fake_extract(_pg):
        nonlocal resp_calls
        resp_calls += 1
        if resp_calls == 1:
            return (1, "old")
        return (2, '{"schema_version":2,"region":"DEU","focus":"cost"}')

    monkeypatch.setattr(gw, "_send_prompt_on_page", send_actually_landed_then_timed_out)
    monkeypatch.setattr(gw, "_extract_last_response", fake_extract)

    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "f4d02279fca5d4ae",
        "persistentTaskChat": True,
        "enableMcp": True,
        "reportDir": str(report_dir),
    }
    res = await wake_gemini._alpha_task("Check anti duplicate send", "http://127.0.0.1:9223", False, 10, cfg)
    assert json.loads(res)["region"] == "DEU"
    # Must NOT call _send_prompt_on_page a second time once user-query count increased!
    assert send_attempts == 1

    # AccountRiskError (login expired / CAPTCHA) even on 2nd consecutive failure must NEVER trigger _safe_reload
    wake_gemini._record_alpha_backoff(report_dir, reason="prev timeout")
    reload_mock = AsyncMock()
    monkeypatch.setattr(gw, "_safe_reload", reload_mock)
    monkeypatch.setattr(
        gw,
        "_send_prompt_on_page",
        AsyncMock(side_effect=gw._AccountRiskError("检测到人机验证 (recaptcha)")),
    )
    with pytest.raises(gw._AccountRiskError, match="人机验证"):
        await wake_gemini._alpha_task("Check risk stop", "http://127.0.0.1:9223", False, 10, cfg)
    reload_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_orphan_and_expired_driver_busy_window_name_reclaimed_and_finally_cleaned(
    tmp_path, monkeypatch
):
    cfg_dir = tmp_path / "cfg"
    report_dir = tmp_path / "research_locks"
    _write_watchdog_job(cfg_dir, report_dir, ignoreBackoff=True)
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_send_prompt_on_page", AsyncMock(return_value=(0, "")))
    monkeypatch.setattr(
        gw,
        "_extract_last_response",
        AsyncMock(return_value=(1, '{"schema_version":2,"region":"GBR","focus":"cost"}')),
    )

    # Case 1: Expired __gwb_driver_busy__:<past_ts> is cleaned on entry and NEVER restored back in finally
    expired_ts = int((time.time() - 300) * 1000)
    pg_expired = RichFakePage(
        "https://gemini.google.com/u/1/app/f4d02279fca5d4ae",
        win_name=f"__gwb_driver_busy__:{expired_ts}",
    )
    browser_1 = FakeBrowser([UntouchableNotebookPage(), pg_expired])
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser_1))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)

    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "f4d02279fca5d4ae",
        "persistentTaskChat": True,
        "reportDir": str(report_dir),
    }
    await wake_gemini._alpha_task("mine", "http://127.0.0.1:9223", False, 10, cfg)
    assert pg_expired.win_name == ""

    # Case 2: Unexpired orphan __gwb_driver_busy__:1797514750974 from crashed run is reclaimed when holding
    # _try_job_lock + cdp_lock and page is NOT generating, and cleaned even if an exception is raised & first
    # finally evaluate glitches!
    future_orphan = f"__gwb_driver_busy__:{int((time.time() + 900) * 1000)}"
    pg_orphan = RichFakePage(
        "https://gemini.google.com/u/1/app/f4d02279fca5d4ae",
        win_name=future_orphan,
        fail_first_owner_check_in_finally=True,
    )
    browser_2 = FakeBrowser([UntouchableNotebookPage(), pg_orphan])
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser_2))

    async def boom_after_owner(*_a, **_kw):
        # Confirm our fresh owner lease replaced the stale orphan lock while running
        assert pg_orphan.win_name.startswith("__gwb_driver_busy__:")
        assert pg_orphan.win_name != future_orphan
        pg_orphan.ready_for_owner_glitch = True
        raise PlaywrightLikeTimeoutError("Locator.click: Timeout 10000ms exceeded.")

    monkeypatch.setattr(gw, "_send_prompt_on_page", boom_after_owner)

    with pytest.raises(PlaywrightLikeTimeoutError):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")

    # Even after exception + transient finally evaluate glitch, window.name MUST be cleaned to ""!
    assert pg_orphan.win_name == ""
    events_log = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "reclaimed orphan_with_job_and_cdp_lock driver_busy" in events_log

    # Case 3: If page IS actively generating, even with _try_job_lock held, do NOT clobber active busy lease
    active_busy = f"__gwb_driver_busy__:{int((time.time() + 300) * 1000)}"
    pg_generating = RichFakePage(
        "https://gemini.google.com/u/1/app/f4d02279fca5d4ae",
        win_name=active_busy,
    )
    browser_3 = FakeBrowser([pg_generating])
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser_3))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=True))

    with pytest.raises(RuntimeError, match="owned by another active run"):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert pg_generating.win_name == active_busy


@pytest.mark.asyncio
async def test_persistent_session_detached_recreates_with_task_double_verification_zero_downgrade(
    tmp_path, monkeypatch
):
    report_dir = tmp_path / "research_task_recreate"
    # Seed 1 prior failure so next failure triggers Tier-2 session recovery
    wake_gemini._record_alpha_backoff(report_dir, reason="prior failure")

    gemini_pg = RichFakePage("https://gemini.google.com/u/1/app/f4d02279fca5d4ae")
    browser = FakeBrowser([UntouchableNotebookPage(), gemini_pg])

    async def fake_goto(pg, url, timeout_ms=30000):
        pg.gotos.append(url)
        pg.url = url

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_safe_goto", fake_goto)
    monkeypatch.setattr(gw, "_safe_reload", _fake_safe_reload)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(
        gw,
        "_extract_last_response",
        AsyncMock(return_value=(1, '{"schema_version":2,"region":"DEU","focus":"coverage"}')),
    )

    # Persistent session lost Task/remy mode after reload!
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=False))

    require_task_calls: list[tuple[str, bool]] = []

    async def track_require_task(pg, *, select: bool):
        require_task_calls.append((pg.url, select))

    sent_payloads: list[dict] = []

    async def fake_send(pg, _prompt, _files, *, enable_mcp=True, new_chat=False, task_mode=None):
        sent_payloads.append({"url": pg.url, "new_chat": new_chat, "task_mode": task_mode, "enable_mcp": enable_mcp})
        return (0, "")

    monkeypatch.setattr(gw, "_require_task_mode", track_require_task)
    monkeypatch.setattr(gw, "_send_prompt_on_page", fake_send)

    # Trigger startup recovery (2 prior failures -> recovery_required=True)
    wake_gemini._record_alpha_backoff(report_dir, reason="second failure")
    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "f4d02279fca5d4ae",
        "persistentTaskChat": True,
        "enableMcp": True,
        "reportDir": str(report_dir),
    }
    out = await wake_gemini._alpha_task("mine", "http://127.0.0.1:9223", False, 15, cfg)
    assert json.loads(out)["focus"] == "coverage"

    # Must have cleanly navigated to alphaBase and executed select=True + select=False double check!
    assert "https://gemini.google.com/u/1/app" in gemini_pg.gotos
    assert require_task_calls == [
        ("https://gemini.google.com/u/1/app", True),
        ("https://gemini.google.com/u/1/app", False),
    ]
    assert sent_payloads == [
        {
            "url": "https://gemini.google.com/u/1/app",
            "new_chat": True,
            "task_mode": True,
            "enable_mcp": True,
        }
    ]

    # If the 2nd Task verification check (select=False) fails, sending MUST be blocked (0 downgrade to regular chat)
    wake_gemini._record_alpha_backoff(report_dir, reason="f1")
    wake_gemini._record_alpha_backoff(report_dir, reason="f2")
    sent_payloads.clear()

    async def fail_second_task_check(_pg, *, select: bool):
        if not select:
            raise ToolError("Gemini Task mode unconfirmed. New chat blocked.")

    monkeypatch.setattr(gw, "_require_task_mode", fail_second_task_check)
    with pytest.raises(ToolError, match="unconfirmed"):
        await wake_gemini._alpha_task("mine", "http://127.0.0.1:9223", False, 15, cfg)
    assert sent_payloads == []


@pytest.mark.asyncio
async def test_stage_timings_logged_and_strict_9223_isolation_under_recovery(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    report_dir = tmp_path / "research_timings"
    _write_watchdog_job(cfg_dir, report_dir, ignoreBackoff=True)
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    gemini_pg = RichFakePage("https://gemini.google.com/u/1/app/f4d02279fca5d4ae")
    browser = FakeBrowser([gemini_pg])
    seen_cdp_urls: list[str] = []

    async def track_connect(_pw, cdp_url, _launch):
        seen_cdp_urls.append(cdp_url)
        return browser

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", track_connect)
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_send_prompt_on_page", AsyncMock(return_value=(0, "")))
    monkeypatch.setattr(
        gw,
        "_extract_last_response",
        AsyncMock(return_value=(1, '{"schema_version":2,"region":"DEU","focus":"cost"}')),
    )
    monkeypatch.setattr(
        gw,
        "_LAST_SEND_STAGE_TIMINGS",
        {"input_locate_ms": 14, "mcp_activate_ms": 58, "send_click_ms": 21},
        raising=False,
    )

    out_path = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert out_path.is_file()
    log_content = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "timings=" in log_content
    assert '"input_locate_ms":14' in log_content
    assert '"mcp_activate_ms":58' in log_content
    assert '"send_click_ms":21' in log_content
    assert '"response_wait_ms":' in log_content

    # Strict 9223 isolation: 9222 rejected immediately and unreachable 9223 never falls back to 9222 even when degraded
    _write_watchdog_job(cfg_dir, report_dir, cdpUrl="http://127.0.0.1:9222", ignoreBackoff=True)
    with pytest.raises(ValueError, match="9223"):
        await wake_gemini.run_wake_job("alpha-24h-watchdog")

    _write_watchdog_job(cfg_dir, report_dir, cdpUrl="http://127.0.0.1:9223", ignoreBackoff=True)

    async def fail_9223(_pw, cdp_url, _launch):
        seen_cdp_urls.append(cdp_url)
        raise ToolError("ECONNREFUSED 127.0.0.1:9223")

    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", fail_9223)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="9223.*9222"):
            await wake_gemini.run_wake_job("alpha-24h-watchdog")

    assert all(browser_tools._cdp_port(u) == 9223 for u in seen_cdp_urls)
    assert not any(browser_tools._cdp_port(u) == 9222 for u in seen_cdp_urls)
    assert wake_gemini._load_alpha_backoff(report_dir)["degraded"] is True
