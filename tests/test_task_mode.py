import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gwb.tools.dispatcher import ToolError
from gwb.tools import gemini_web_tools as gw
from gwb.tools import wake_gemini


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["aria-selected", "aria-pressed"])
async def test_enter_then_recheck_task(marker):
    page = MagicMock()
    tab = page.get_by_role.return_value.or_.return_value
    selected = False
    async def attr(key, **kwargs):
        return str(selected).lower() if key == marker else None
    async def click(**kwargs):
        nonlocal selected
        selected = True
    tab.get_attribute = attr
    tab.wait_for = AsyncMock()
    tab.click = AsyncMock(side_effect=click)
    tab.is_visible = AsyncMock(return_value=True)
    await gw._require_task_mode(page, select=True)
    await gw._require_task_mode(page, select=False)
    tab.click.assert_awaited_once()
    selected = False
    with pytest.raises(ToolError,match="unconfirmed"):
        await gw._require_task_mode(page, select=False)
    tab.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_tab_no_prompt(monkeypatch):
    page = MagicMock(url="https://gemini.google.com/u/1/app")
    page.bring_to_front = AsyncMock()
    page.get_by_role.return_value.or_.return_value.wait_for = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    with pytest.raises(ToolError,match="blocked"):
        await gw._send_prompt_on_page(page,"test",[],enable_mcp=False)
    page.keyboard.insert_text.assert_not_called()
    page.keyboard.press.assert_not_called()


@pytest.mark.asyncio
async def test_require_task_mode_accepts_existing_remy_chat():
    class FakeLocator:
        async def count(self):
            return 1

    class ExistingTaskPage:
        url = "https://gemini.google.com/u/1/app/692affcd4d258bc8"

        def locator(self, sel: str):
            assert sel == "chat-window.is-remy-mode"
            return FakeLocator()

    await gw._require_task_mode(ExistingTaskPage(), select=True)
    await gw._require_task_mode(ExistingTaskPage(), select=False)


def test_alpha_advice_parsing_simple_and_enriched():
    simple = wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"cost"}')
    assert simple == {"region": "DEU", "focus": "cost"}

    enriched_text = (
        "已完成 4 小时指标核验。\n```json\n"
        '{"region":"GLB","universe":"TOP3000","focus":"orthogonal",'
        '"priority_remedy_ids":["rem_1","rem_2"],"stop_datasets":["fundamental6"]}\n```'
    )
    enriched = wake_gemini._parse_alpha_advice(enriched_text)
    assert enriched is not None
    assert enriched["region"] == "GLB"
    assert enriched["universe"] == "TOP3000"
    assert enriched["focus"] == "orthogonal"
    assert enriched["priority_remedy_ids"] == ["rem_1", "rem_2"]
    assert enriched["stop_datasets"] == ["fundamental6"]

    serialized = wake_gemini._serialize_alpha_advice(enriched)
    assert json.loads(serialized) == enriched

    # Reject unknown fields or disallowed enum values
    assert wake_gemini._parse_alpha_advice('{"region":"CHN","focus":"cost"}') is None
    assert wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"command"}') is None
    assert wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"cost","exec":"rm"}') is None
    assert wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"cost","universe":""}') is None
    assert wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"cost","stop_datasets":[123]}') is None


def test_resolve_timeout_sec_with_mcp():
    assert wake_gemini._resolve_timeout_sec({"timeoutSec": 240}, 240, enable_mcp=False) == 240
    assert wake_gemini._resolve_timeout_sec({"timeoutSec": 240}, 240, enable_mcp=True) == 480
    assert wake_gemini._resolve_timeout_sec({"TimeoutSec": 600}, 240, enable_mcp=True) == 600
    assert wake_gemini._resolve_timeout_sec({}, 180, enable_mcp=True) == 480


@pytest.mark.asyncio
async def test_alpha_task_persistent_chat_reuse_and_fallback_recreate(tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str, *, remy: bool = True):
            self.url = url
            self.remy = remy
            self.win_name = "__gwb_worker_tab__"
            self.closed = False
            self.init_scripts: list[str] = []
            self.gotos: list[str] = []

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

        async def add_init_script(self, script: str):
            self.init_scripts.append(script)

        async def evaluate(self, expr: str, arg=None):
            if "window.name = owner" in expr or "window.name = n" in expr:
                self.win_name = str(arg or "")
                return self.win_name
            if "window.name === owner" in expr:
                return self.win_name == arg
            if "String(window.name" in expr:
                return self.win_name
            return None

    class FakeContext:
        def __init__(self, pages_list):
            self.pages_list = pages_list

        async def new_page(self):
            pg = FakePage("about:blank", remy=False)
            self.pages_list.append(pg)
            return pg

    class FakeBrowser:
        def __init__(self, pages_list):
            self.pages_list = pages_list
            self.contexts = [FakeContext(pages_list)]

        async def close(self):
            return None

    class FakePW:
        def __init__(self, browser):
            self._browser = browser

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_wait_idle_before_send", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))

    # Case 1: Reuse existing persistent Task chat with MCP enabled + enriched tactical JSON
    main_page = FakePage("https://gemini.google.com/u/1/app/692affcd4d258bc8", remy=True)
    browser1 = FakeBrowser([main_page])
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW(browser1))
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser1))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=True))

    sent_calls = []

    async def fake_send(pg, prompt, files, *, enable_mcp=True, new_chat=False, task_mode=None):
        sent_calls.append(
            {"url": pg.url, "enable_mcp": enable_mcp, "new_chat": new_chat, "task_mode": task_mode}
        )
        return (1, "old")

    enriched_reply = (
        '{"region":"DEU","universe":"TOP500","focus":"coverage",'
        '"priority_remedy_ids":["rem_42"],"stop_datasets":["model25"]}'
    )
    monkeypatch.setattr(gw, "_send_prompt_on_page", fake_send)
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(2, enriched_reply)))

    cfg1 = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "692affcd4d258bc8",
        "persistentTaskChat": True,
        "enableMcp": True,
        "timeoutSec": 240,
    }
    res1 = await wake_gemini._alpha_task("mine alpha", "http://127.0.0.1:9223", False, 480, cfg1)
    assert json.loads(res1)["priority_remedy_ids"] == ["rem_42"]
    assert json.loads(res1)["stop_datasets"] == ["model25"]
    assert sent_calls == [
        {
            "url": "https://gemini.google.com/u/1/app/692affcd4d258bc8",
            "enable_mcp": True,
            "new_chat": False,
            "task_mode": True,
        }
    ]
    assert main_page.closed is False
    assert main_page.win_name == "__gwb_worker_tab__"

    # Case 2: Old persistent chat ID gone (redirected back to /app) -> fallback to recreate Task chat
    browser2 = FakeBrowser([])
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW(browser2))
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser2))

    async def fake_goto(pg, url, timeout_ms=30000):
        pg.gotos.append(url)
        # Simulate Gemini redirecting missing chatId back to /u/1/app
        pg.url = "https://gemini.google.com/u/1/app" if "gone_cid_999" in url else url

    req_task_calls = []

    async def fake_require_task(pg, *, select: bool):
        req_task_calls.append(select)

    sent_calls.clear()
    monkeypatch.setattr(gw, "_safe_goto", fake_goto)
    monkeypatch.setattr(gw, "_is_existing_task_chat", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_require_task_mode", fake_require_task)
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(1, '{"region":"GBR","focus":"cost"}')))

    cfg2 = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "gone_cid_999",
        "persistentTaskChat": True,
        "enableMcp": True,
        "timeoutSec": 240,
    }
    res2 = await wake_gemini._alpha_task("mine alpha", "http://127.0.0.1:9223", False, 480, cfg2)
    assert json.loads(res2) == {"region": "GBR", "focus": "cost"}
    assert req_task_calls == [True]
    assert sent_calls == [
        {
            "url": "https://gemini.google.com/u/1/app",
            "enable_mcp": True,
            "new_chat": True,
            "task_mode": True,
        }
    ]
    assert browser2.pages_list[0].closed is True
    assert browser2.pages_list[0].init_scripts


@pytest.mark.asyncio
async def test_alpha_watchdog_run_wake_job_writes_verified_report_and_scales_mcp_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    jobs_dir = tmp_path / "cfg" / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "research_gbr_deu"
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "alphaChatId": "692affcd4d258bc8",
                "persistentTaskChat": True,
                "enableMcp": True,
                "timeoutSec": 240,
                "prompt": "Run alpha check",
                "reportDir": str(report_dir),
                "cdpUrl": "http://127.0.0.1:9223",
                "launchEdge": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    seen = {}

    async def fake_alpha(prompt, cdp_url, launch, timeout, cfg):
        seen["timeout"] = timeout
        seen["persistent"] = cfg.get("persistentTaskChat")
        return '{"region":"DEU","universe":"TOP500","focus":"coverage","priority_remedy_ids":["r1"],"stop_datasets":["d1"]}'

    monkeypatch.setattr(wake_gemini, "_alpha_task", fake_alpha)
    out = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert seen["timeout"] == 480
    assert seen["persistent"] is True
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Gemini Task verified\n\n")
    payload = json.loads(text.split("\n\n", 1)[1])
    assert payload["region"] == "DEU"
    assert payload["priority_remedy_ids"] == ["r1"]
    assert payload["stop_datasets"] == ["d1"]


def test_collect_context_preserves_up_to_16000_chars(monkeypatch):
    payload_9k = json.dumps({"data": ["x" * 100 for _ in range(85)]})
    assert 6000 < len(payload_9k) < 16000

    class FakeProc:
        def __init__(self, out_bytes: bytes):
            self.returncode = 0
            self.stdout = out_bytes

    monkeypatch.setattr(wake_gemini.subprocess, "run", lambda *_a, **_kw: FakeProc(payload_9k.encode("utf-8")))
    got = wake_gemini._collect_context("echo ok")
    assert got == payload_9k
    assert json.loads(got) == json.loads(payload_9k)

    over_16k = ("y" * 17500).encode("utf-8")
    monkeypatch.setattr(wake_gemini.subprocess, "run", lambda *_a, **_kw: FakeProc(over_16k))
    assert len(wake_gemini._collect_context("echo big")) == 16000


@pytest.mark.asyncio
async def test_wake_gemini_allows_local_9223_and_rejects_non_local(monkeypatch):
    gw = wake_gemini.gemini_web_tools

    for bad_url in (
        "http://192.168.1.10:9223",
        "https://127.0.0.1:9223",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:9222",
        "http://localhost:9222",
        "http://evil.example:9222",
        "http://127.0.0.1:9223@evil.example",
        "",
    ):
        with pytest.raises(ValueError):
            await wake_gemini._alpha_task(
                "mine alpha",
                bad_url,
                False,
                30,
                {"alphaBase": "https://gemini.google.com/u/1/app"},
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

        async def evaluate(self, expr, arg=None):
            if "window.name === owner" in expr:
                return True
            return ""

    class FakeContext:
        def __init__(self, pages_list):
            self._pages = pages_list

        async def new_page(self):
            pg = FakePage("about:blank")
            self._pages.append(pg)
            return pg

    class FakeBrowser:
        def __init__(self, pages_list):
            self.pages_list = pages_list
            self.contexts = [FakeContext(pages_list)]

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    async def fast_sleep(_sec):
        return None

    seen_urls: list[str] = []
    browser = FakeBrowser([])

    async def fake_connect(_pw, cdp_url, _launch):
        seen_urls.append(cdp_url)
        return browser

    async def fake_goto(pg, url, timeout_ms=30000):
        pg.url = url

    monkeypatch.setattr(wake_gemini.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", fake_connect)
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages_list)
    monkeypatch.setattr(gw, "_safe_goto", fake_goto)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_find_first_visible", AsyncMock(return_value=object()))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))
    monkeypatch.setattr(gw, "_send_prompt_on_page", AsyncMock(return_value=(1, "old")))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(2, '{"region":"DEU","focus":"cost"}')))

    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "persistentTaskChat": False,
        "enableMcp": True,
    }
    res_9223 = await wake_gemini._alpha_task("mine alpha", "http://127.0.0.1:9223", False, 30, cfg)
    res_localhost = await wake_gemini._alpha_task("mine alpha", "http://localhost:9223/", False, 30, cfg)
    assert json.loads(res_9223) == {"region": "DEU", "focus": "cost"}
    assert json.loads(res_localhost) == {"region": "DEU", "focus": "cost"}
    assert seen_urls == ["http://127.0.0.1:9223", "http://localhost:9223/"]


def test_alpha_advice_bug_reports_validation():
    ok_payload = json.dumps(
        {
            "region": "DEU",
            "focus": "cost",
            "bug_reports": [
                "Bridge socket stalled during polling",
                {
                    "component": "gwb",
                    "severity": "high",
                    "title": "Watchdog timeout",
                    "symptom": "480s exceeded",
                    "evidence": "alpha_task_events.log line 42",
                    "files": ["wake_gemini.py"],
                },
                {
                    "component": "nb-bridge",
                    "symptom": "agy_ops status missing key",
                    "suspected_files": ["agy_ops.py"],
                },
            ],
        }
    )
    parsed = wake_gemini._parse_alpha_advice(ok_payload)
    assert parsed is not None
    assert len(parsed["bug_reports"]) == 3

    empty_ok = wake_gemini._parse_alpha_advice('{"region":"DEU","focus":"cost","bug_reports":[]}')
    assert empty_ok == {"region": "DEU", "focus": "cost", "bug_reports": []}

    bad_cases = [
        {"region": "DEU", "focus": "cost", "bug_reports": "not-a-list"},
        {"region": "DEU", "focus": "cost", "bug_reports": ["x"] * 11},
        {"region": "DEU", "focus": "cost", "bug_reports": ["   "]},
        {"region": "DEU", "focus": "cost", "bug_reports": ["x" * 401]},
        {"region": "DEU", "focus": "cost", "bug_reports": [123]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"title": "x", "exec": "rm"}]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"component": "gwb"}]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"title": "  ", "symptom": ""}]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"title": "x", "severity": 2}]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"title": "x", "files": [""]}]},
        {"region": "DEU", "focus": "cost", "bug_reports": [{"title": "x", "suspected_files": "a.py"}]},
    ]
    for bad in bad_cases:
        assert wake_gemini._validate_alpha_advice(bad) is None


@pytest.mark.asyncio
async def test_alpha_watchdog_persists_and_deduplicates_bug_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    jobs_dir = tmp_path / "cfg" / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "research_gbr_deu"
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "alphaChatId": "692affcd4d258bc8",
                "persistentTaskChat": True,
                "enableMcp": True,
                "timeoutSec": 480,
                "prompt": "Run alpha check",
                "reportDir": str(report_dir),
                "cdpUrl": "http://127.0.0.1:9223",
                "launchEdge": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    bridge_dir = tmp_path / "notebook_alpha_bridge"
    bridge_dir.mkdir(parents=True)
    jsonl_path = bridge_dir / "gemini_bug_reports.jsonl"
    # Pre-seed a resolved bug with a fingerprint that later recurs, plus a non-JSON line to preserve.
    jsonl_path.write_text(
        json.dumps(
            {
                "bug_id": "BUG-20261215-000001-aaaa",
                "fingerprint": "aiworker:old resolved issue",
                "component": "aiworker",
                "severity": "low",
                "title": "Old resolved issue",
                "symptom": "fixed earlier",
                "evidence": "",
                "suspected_files": [],
                "reporter": "gemini-watchdog",
                "status": "resolved",
                "occurrences": 1,
                "first_seen_at": "2026-12-15 00:00:01",
                "last_seen_at": "2026-12-15 00:00:01",
                "resolved_at": "2026-12-15 01:00:00",
                "resolution": "patched",
                "commit": "abc123",
            }
        )
        + "\n# keep-existing-raw-line\n",
        encoding="utf-8",
    )

    replies = iter(
        [
            json.dumps(
                {
                    "region": "DEU",
                    "focus": "cost",
                    "bug_reports": [
                        {
                            "component": "GWB",
                            "severity": "UNKNOWN_SEV",
                            "title": "Task timeout  on  9223",
                            "symptom": "hung at idle",
                            "evidence": "run 1",
                            "files": ["wake_gemini.py"],
                        },
                        "Bridge   socket reset",
                    ],
                }
            ),
            json.dumps(
                {
                    "region": "DEU",
                    "focus": "cost",
                    "bug_reports": [
                        {
                            "component": "gwb",
                            "severity": "HIGH",
                            "title": "task timeout on 9223",
                            "evidence": "run 2",
                            "suspected_files": ["gemini_web_tools.py"],
                        },
                        {
                            "component": "aiworker",
                            "title": "Old resolved issue",
                            "symptom": "regressed",
                            "evidence": "run 2 regression",
                        },
                    ],
                }
            ),
        ]
    )

    async def fake_alpha(*_args, **_kwargs):
        return next(replies)

    monkeypatch.setattr(wake_gemini, "_alpha_task", fake_alpha)

    await wake_gemini.run_wake_job("alpha-24h-watchdog")
    raw_lines_1 = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert raw_lines_1[1] == "# keep-existing-raw-line"
    recs_1 = [json.loads(raw_lines_1[0]), json.loads(raw_lines_1[2]), json.loads(raw_lines_1[3])]
    gwb_rec = recs_1[1]
    str_rec = recs_1[2]
    assert gwb_rec["bug_id"].startswith("BUG-")
    assert gwb_rec["fingerprint"] == "gwb:task timeout on 9223"
    assert gwb_rec["component"] == "gwb"
    assert gwb_rec["severity"] == "medium"
    assert gwb_rec["suspected_files"] == ["wake_gemini.py"]
    assert gwb_rec["reporter"] == "gemini-watchdog"
    assert gwb_rec["status"] == "open"
    assert gwb_rec["occurrences"] == 1
    assert gwb_rec["resolved_at"] == ""
    assert gwb_rec["resolution"] == ""
    assert gwb_rec["commit"] == ""
    assert str_rec["fingerprint"] == "unknown:bridge socket reset"
    assert str_rec["component"] == "unknown"
    assert str_rec["severity"] == "medium"

    await wake_gemini.run_wake_job("alpha-24h-watchdog")
    raw_lines_2 = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines_2) == 5
    assert raw_lines_2[1] == "# keep-existing-raw-line"
    resolved_kept = json.loads(raw_lines_2[0])
    gwb_updated = json.loads(raw_lines_2[2])
    regressed_new = json.loads(raw_lines_2[4])
    assert resolved_kept["status"] == "resolved"
    assert resolved_kept["occurrences"] == 1
    assert gwb_updated["occurrences"] == 2
    assert gwb_updated["bug_id"] == gwb_rec["bug_id"]
    assert gwb_updated["first_seen_at"] == gwb_rec["first_seen_at"]
    assert gwb_updated["evidence"] == "run 2"
    assert gwb_updated["symptom"] == "hung at idle"
    assert gwb_updated["severity"] == "high"
    assert gwb_updated["suspected_files"] == ["wake_gemini.py", "gemini_web_tools.py"]
    assert regressed_new["fingerprint"] == "aiworker:old resolved issue"
    assert regressed_new["status"] == "open"
    assert regressed_new["occurrences"] == 1

    log_text = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "persisted 2 bug_report(s)" in log_text


@pytest.mark.asyncio
async def test_alpha_task_refuses_to_clobber_active_busy_tab_lease(monkeypatch):
    import time as _time

    active_lease = f"{gw._DRIVER_BUSY_TAB_NAME}:{int((_time.time() + 120) * 1000)}"

    class BusyPage:
        def __init__(self):
            self.url = "https://gemini.google.com/u/1/app/692affcd4d258bc8"
            self.win_name = active_lease

        def is_closed(self):
            return False

        async def evaluate(self, expr: str, arg=None):
            if "window.name = owner" in expr or "window.name = n" in expr:
                self.win_name = str(arg or "")
                return self.win_name
            if "String(window.name" in expr:
                return self.win_name
            return None

    class FakeBrowser:
        def __init__(self, pages):
            self.pages = pages

        async def close(self):
            return None

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    busy_page = BusyPage()
    browser = FakeBrowser([busy_page])
    monkeypatch.setattr(gw, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(wake_gemini.browser_tools, "_connect_cdp", AsyncMock(return_value=browser))
    monkeypatch.setattr(wake_gemini.browser_tools, "_all_pages", lambda b: b.pages)

    cfg = {
        "alphaBase": "https://gemini.google.com/u/1/app",
        "alphaChatId": "692affcd4d258bc8",
        "persistentTaskChat": True,
        "enableMcp": True,
        "timeoutSec": 240,
    }
    with pytest.raises(RuntimeError, match="owned by another active run"):
        await wake_gemini._alpha_task("ping", "http://127.0.0.1:9223", False, 240, cfg)
    assert busy_page.win_name == active_lease


@pytest.mark.asyncio
async def test_run_wake_job_skips_when_job_lock_is_already_held(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "gwb_cfg"
    report_dir = tmp_path / "research"
    (cfg_dir / "wake-jobs").mkdir(parents=True)
    (cfg_dir / "wake-jobs" / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "prompt": "check",
                "cdpUrl": "http://127.0.0.1:9223",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "reportDir": str(report_dir),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(wake_gemini, "config_dir", lambda: cfg_dir)
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    called = False

    async def should_not_run(*_a, **_kw):
        nonlocal called
        called = True
        return '{"region":"DEU","focus":"cost"}'

    monkeypatch.setattr(wake_gemini, "_alpha_task", should_not_run)

    with wake_gemini._try_job_lock("alpha-24h-watchdog") as held_by_first:
        assert held_by_first is True
        res = await wake_gemini.run_wake_job("alpha-24h-watchdog")
        assert res == report_dir
        assert called is False

    assert "skipped: active wake run already holds lock" in (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    res_after = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    assert called is True
    assert res_after.is_file()


