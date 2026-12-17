"""V2.1 regression tests for Gemini Task rAF=0 self-heal, 100k draft purge, anti-dup send, Task guards, and timings."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from gwb.tools.dispatcher import ToolError
from gwb.tools import gemini_web_tools as gw


@pytest.mark.asyncio
async def test_raf_zero_click_timeout_heals_via_js_focus_and_click_with_ng_animating_opacity_zero(monkeypatch):
    """Simulate Edge 9223 occluded window (rAF=0 + ng-animating opacity:0) where Playwright click/is_visible fail."""
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))

    state = {
        "task_selected": False,
        "editor_focused": False,
        "editor_html": "",
        "editor_text": "",
        "panel_open": False,
        "opt_js_clicks": 0,
        "send_js_clicks": 0,
        "user_queries": ["earlier turn 1"],
    }

    class RafZeroTab:
        async def wait_for(self, **_kw):
            raise TimeoutError("Locator.wait_for: Timeout 1500ms exceeded (ng-animating opacity:0)")

        async def get_attribute(self, name: str, **_kw):
            if name == "aria-pressed":
                return "true" if state["task_selected"] else "false"
            if name == "aria-disabled":
                return "false"
            return None

        async def is_visible(self, **_kw):
            return False

        async def click(self, **_kw):
            raise TimeoutError("Locator.click: Timeout 2500ms exceeded waiting for 2 rAF frames")

        async def evaluate(self, expr: str):
            if "el.click()" in expr:
                state["task_selected"] = True
                return {"ok": True}
            if "getBoundingClientRect" in expr:
                return True
            return None

    class RafZeroEditor:
        @property
        def first(self):
            return self

        async def is_visible(self, **_kw):
            # Simulate timeout/false under 0 FPS + animating container
            return False

        async def click(self, **_kw):
            raise TimeoutError("Locator.click: Timeout 2000ms exceeded (rAF=0)")

        async def inner_html(self, **_kw):
            return state["editor_html"]

        async def inner_text(self, **_kw):
            return state["editor_text"]

        async def evaluate(self, expr: str):
            if "usable: true" in expr:
                return {"usable": True}
            if "el.innerText ?? el.value" in expr:
                return state["editor_text"]
            if "el.focus()" in expr and "el.click()" not in expr and "cloneNode" not in expr and "execCommand" not in expr:
                state["editor_focused"] = True
                return {"ok": True}
            if "cloneNode" in expr:
                if "Gemini Win Bridge" in state["editor_html"]:
                    state["editor_html"] = (
                        '<p><span class="inline-chip" data-chip-raw-text="@Gemini Win Bridge">'
                        "Gemini Win Bridge</span> </p>"
                    )
                    state["editor_text"] = "@Gemini Win Bridge "
                    return {"ok": True, "text": state["editor_text"]}
                return {"ok": False}
            if "execCommand('delete'" in expr:
                state["editor_html"] = "<p><br></p>"
                state["editor_text"] = ""
                return 0
            return None

    class RafZeroOption:
        @property
        def first(self):
            return self

        def filter(self, **_kw):
            return self

        async def wait_for(self, **_kw):
            raise TimeoutError("Locator.wait_for: Timeout 1800ms exceeded (rAF=0)")

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            raise TimeoutError("Locator.click: Timeout 2000ms exceeded (rAF=0)")

        async def evaluate(self, expr: str):
            if "getBoundingClientRect" in expr and "el.click()" not in expr:
                return True
            if "el.click()" in expr:
                state["opt_js_clicks"] += 1
                state["panel_open"] = False
                state["editor_html"] = (
                    '<p><span class="inline-chip" data-at-mention-chip="true">'
                    "Gemini Win Bridge</span> </p>"
                )
                state["editor_text"] = "Gemini Win Bridge "
                return {"ok": True}
            return None

    class RafZeroSendBtn:
        @property
        def first(self):
            return self

        async def is_visible(self, **_kw):
            # Parent div[data-test-id="send-button-container"].ng-animating stuck at opacity: 0
            return False

        async def is_disabled(self, **_kw):
            return False

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            raise TimeoutError("Locator.click: Timeout 2500ms exceeded (rAF=0 + ng-animating)")

        async def evaluate(self, expr: str):
            if "usable: true" in expr:
                return {"usable": True}
            if "el.click()" in expr:
                state["send_js_clicks"] += 1
                state["user_queries"].append(state["editor_text"].strip())
                state["editor_text"] = ""
                state["editor_html"] = "<p><br></p>"
                return {"ok": True}
            return None

    class EmptyLocator:
        @property
        def first(self):
            return self

        async def count(self):
            return 0

        async def is_visible(self, **_kw):
            return False

        async def wait_for(self, **_kw):
            raise TimeoutError("not present")

    class RafZeroKeyboard:
        async def press(self, key: str):
            if key == "Backspace":
                state["editor_text"] = ""
                state["editor_html"] = ""
            elif key == "Escape":
                state["panel_open"] = False

        async def type(self, txt: str, delay: int = 0):
            state["editor_text"] += txt
            if "@" in txt:
                state["panel_open"] = True

        async def insert_text(self, txt: str):
            state["editor_text"] += txt

    editor = RafZeroEditor()
    opt = RafZeroOption()
    send_btn = RafZeroSendBtn()
    tab = RafZeroTab()

    class RafZeroPage:
        url = "https://gemini.google.com/u/1/app"
        keyboard = RafZeroKeyboard()

        async def title(self):
            return "Google Gemini"

        async def bring_to_front(self):
            return None

        def get_by_role(self, *_a, **_kw):
            class RoleWrap:
                def or_(self, _other):
                    return tab

                def and_(self, _other):
                    return tab

            return RoleWrap()

        def locator(self, sel: str):
            if sel == 'div.ql-editor[contenteditable="true"]':
                return editor
            if sel == 'button[aria-label*="发送"]':
                return send_btn
            if "at-mentions-v2" in sel:
                return opt
            return EmptyLocator()

        async def evaluate(self, expr: str):
            if "iframe" in expr:
                return False
            if "at-mentions-v2-panel" in expr:
                return state["panel_open"]
            if "querySelectorAll('user-query')" in expr:
                uqs = state["user_queries"]
                last = uqs[-1] if uqs else ""
                return {
                    "supported": True,
                    "count": len(uqs),
                    "lastNorm": last,
                    "tail": last[-120:],
                    "head": last[:120],
                    "fullLen": len(last),
                }
            return ""

    page = RafZeroPage()
    await gw._send_prompt_on_page(
        page,
        "@Gemini Win Bridge 执行 Alpha 4h 巡检",
        None,
        enable_mcp=True,
        new_chat=True,
        task_mode=True,
    )

    assert state["task_selected"] is True
    assert state["editor_focused"] is True
    assert state["opt_js_clicks"] == 1
    assert state["send_js_clicks"] == 1
    assert len(state["user_queries"]) == 2
    assert state["user_queries"][-1] == "@Gemini Win Bridge 执行 Alpha 4h 巡检"


@pytest.mark.asyncio
async def test_js_click_fallback_refuses_disabled_elements_and_halts_on_account_risk():
    """JS el.click() fallback must never click disabled controls or bypass CAPTCHA/login risk pages."""
    js_clicked = False

    class DisabledOnDomBtn:
        async def is_disabled(self, **_kw):
            return False

        async def get_attribute(self, name: str, **_kw):
            return "false"

        async def click(self, **_kw):
            raise TimeoutError("rAF=0 timeout")

        async def evaluate(self, _expr: str):
            # Simulate DOM-level aria-disabled / disabled discovered inside synchronous JS check
            return {"ok": False, "reason": "aria-disabled"}

    with pytest.raises(ToolError, match="aria-disabled"):
        await gw._safe_click_no_raf_hang(DisabledOnDomBtn(), timeout_ms=200)

    class CaptchaPage:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"

        async def title(self):
            return "Verify it's you - Google"

        async def evaluate(self, _expr: str):
            return "Verify it's you before continuing"

    class BtnOnCaptchaPage:
        async def click(self, **_kw):
            raise TimeoutError("rAF=0 timeout")

        async def evaluate(self, _expr: str):
            nonlocal js_clicked
            js_clicked = True
            return {"ok": True}

    with pytest.raises(gw._AccountRiskError, match="人机验证"):
        await gw._safe_click_no_raf_hang(BtnOnCaptchaPage(), page=CaptchaPage(), timeout_ms=200)
    assert js_clicked is False


@pytest.mark.asyncio
async def test_100k_stale_draft_cleared_idempotently_without_accumulation(monkeypatch):
    """Verify 102,391-char 7x repeated stale draft is 100% purged before inserting new prompt."""
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(11, "prev_reply")))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))

    chunk = "你是 Brain App 24 小时持续研究主管 " + ("A" * 14550) + " [Alpha Advice Schema v2 Contract]\n"
    stale_102k = chunk * 7
    assert len(stale_102k) >= 102000

    # Case A: enable_mcp=True, _activate_mcp_connector returns False, and Backspace fails to clear all 102k chars ->
    # DOM range/selection purge must clear residual draft to 0 chars before insert_text!
    state_a = {
        "text": stale_102k,
        "html": f"<p>{stale_102k}</p>",
        "dom_purges": 0,
        "sent_payload": "",
    }

    class StubbornDraftBox:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            raise TimeoutError("box.click rAF=0 timeout")

        async def inner_html(self, **_kw):
            return state_a["html"]

        async def inner_text(self, **_kw):
            return state_a["text"]

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return state_a["text"]
            if "execCommand('delete'" in expr:
                state_a["dom_purges"] += 1
                state_a["text"] = ""
                state_a["html"] = "<p><br></p>"
                return 0
            if "el.focus()" in expr:
                return {"ok": True}
            return None

    class SendBtnA:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            state_a["sent_payload"] = state_a["text"]
            state_a["text"] = ""

    class KeyboardA:
        async def press(self, key: str):
            # Simulate Control+A + Backspace leaving 80,000 chars behind in sluggish Quill DOM
            if key == "Backspace" and len(state_a["text"]) > 50000:
                state_a["text"] = state_a["text"][:80000]

        async def insert_text(self, txt: str):
            state_a["text"] += txt

    class PageA:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"
        keyboard = KeyboardA()

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(StubbornDraftBox())
            if sel in gw._SEND_SELECTORS:
                return Wrap(SendBtnA())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

    monkeypatch.setattr(gw, "_activate_mcp_connector", AsyncMock(return_value=False))
    fresh_prompt = "请输出本轮最新 Schema v2 JSON 决策 [round-8]"
    await gw._send_prompt_on_page(
        PageA(), fresh_prompt, None, enable_mcp=True, new_chat=False, task_mode=True
    )
    assert state_a["dom_purges"] == 1
    assert state_a["sent_payload"] == fresh_prompt
    assert len(state_a["sent_payload"]) == len(fresh_prompt)

    # Case B: Existing @Gemini Win Bridge inline-chip + 102,391-char stale draft in editor ->
    # _activate_mcp_connector must preserve single chip, strip all 102k stale text in 0 menu retries!
    monkeypatch.undo()
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(11, "prev_reply")))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))

    state_b = {
        "html": (
            '<p><span class="inline-chip" data-chip-raw-text="@Gemini Win Bridge">'
            f"Gemini Win Bridge</span> {stale_102k}</p>"
        ),
        "text": f"@Gemini Win Bridge {stale_102k}",
        "typed_at_menu": 0,
        "sent_payload": "",
    }

    class ChipPlus100kBox:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            raise TimeoutError("rAF=0 timeout")

        async def inner_html(self, **_kw):
            return state_b["html"]

        async def inner_text(self, **_kw):
            return state_b["text"]

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return state_b["text"]
            if "cloneNode" in expr:
                state_b["html"] = (
                    '<p><span class="inline-chip" data-chip-raw-text="@Gemini Win Bridge">'
                    "Gemini Win Bridge</span> </p>"
                )
                state_b["text"] = "@Gemini Win Bridge "
                return {"ok": True, "text": state_b["text"]}
            if "el.focus()" in expr:
                return {"ok": True}
            return None

    class SendBtnB:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            state_b["sent_payload"] = state_b["text"]
            state_b["text"] = ""

    class KeyboardB:
        async def press(self, _key: str):
            return None

        async def type(self, txt: str, delay: int = 0):
            if "@" in txt:
                state_b["typed_at_menu"] += 1

        async def insert_text(self, txt: str):
            state_b["text"] += txt

    class PageB:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"
        keyboard = KeyboardB()

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(ChipPlus100kBox())
            if sel in gw._SEND_SELECTORS:
                return Wrap(SendBtnB())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

    await gw._send_prompt_on_page(
        PageB(),
        "@Gemini Win Bridge 仅发送本轮短提示词",
        None,
        enable_mcp=True,
        new_chat=False,
        task_mode=True,
    )
    assert state_b["typed_at_menu"] == 0
    assert state_b["sent_payload"] == "@Gemini Win Bridge 仅发送本轮短提示词"
    assert stale_102k[:30] not in state_b["sent_payload"]

    # Case C: If DOM is wedged and stale draft cannot be reduced to 0 chars, length==0 assertion must block insert_text!
    inserted_c: list[str] = []

    class WedgedDraftBox:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return "wedged stale draft that refuses deletion"
            if "execCommand('delete'" in expr:
                return 40
            return {"ok": True}

    class PageC:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"

        class keyboard:
            @staticmethod
            async def press(_key: str):
                return None

            @staticmethod
            async def insert_text(txt: str):
                inserted_c.append(txt)

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(WedgedDraftBox())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

    with pytest.raises(ToolError, match="Failed to clear stale Gemini editor draft"):
        await gw._send_prompt_on_page(
            PageC(), "must not append", None, enable_mcp=False, new_chat=False, task_mode=True
        )
    assert inserted_c == []


@pytest.mark.asyncio
async def test_ambiguous_send_prevents_duplicate_when_user_query_landed_and_relocates_when_unsent(monkeypatch):
    """If send click errors/stalls, check user-query count/fingerprint & _is_generating before retrying."""
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(5, "old_resp")))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))

    # Scenario 1: First send click throws an exception AFTER actually submitting the user-query onto the DOM ->
    # MUST NOT click Send a second time or press Enter!
    state1 = {
        "editor_text": "",
        "uqs": [f"old query {i}" for i in range(11)],
        "send_clicks": 0,
        "enter_presses": 0,
    }

    class Box1:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return state1["editor_text"]
            return {"ok": True}

    class AmbiguousSendBtn:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            state1["send_clicks"] += 1
            # Simulate message landing on page right as Playwright click raises detached/timeout error
            state1["uqs"].append(state1["editor_text"])
            state1["editor_text"] = ""
            raise TimeoutError("Element detached during click after submission")

    class Keyboard1:
        async def press(self, key: str):
            if key == "Enter":
                state1["enter_presses"] += 1

        async def insert_text(self, txt: str):
            state1["editor_text"] += txt

    class Page1:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"
        keyboard = Keyboard1()

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(Box1())
            if sel in gw._SEND_SELECTORS:
                return Wrap(AmbiguousSendBtn())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

        async def evaluate(self, expr: str):
            if "querySelectorAll('user-query')" in expr:
                uqs = state1["uqs"]
                last = uqs[-1] if uqs else ""
                return {
                    "supported": True,
                    "count": len(uqs),
                    "lastNorm": last,
                    "tail": last[-120:],
                    "head": last[:120],
                    "fullLen": len(last),
                }
            return ""

    await gw._send_prompt_on_page(
        Page1(),
        "Alpha patrol prompt fingerprint #unique-9223-turn12",
        None,
        enable_mcp=False,
        new_chat=False,
        task_mode=True,
    )
    assert state1["send_clicks"] == 1
    assert state1["enter_presses"] == 0
    assert len(state1["uqs"]) == 12

    # Scenario 2: First send click silently fails (editor still holds prompt, user-query unchanged, not generating) ->
    # Relocates fresh send button and submits exactly once!
    state2 = {
        "editor_text": "",
        "uqs": ["old query 1"],
        "send_clicks": 0,
        "enter_presses": 0,
    }

    class Box2:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return state2["editor_text"]
            return {"ok": True}

    class FlakyThenWorkingSendBtn:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            state2["send_clicks"] += 1
            if state2["send_clicks"] == 1:
                # 1st click swallowed by stale Angular animation wrapper; draft remains unsent
                return None
            # 2nd relocated click succeeds
            state2["uqs"].append(state2["editor_text"])
            state2["editor_text"] = ""

    class Keyboard2:
        async def press(self, key: str):
            if key == "Enter":
                state2["enter_presses"] += 1

        async def insert_text(self, txt: str):
            state2["editor_text"] += txt

    class Page2:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"
        keyboard = Keyboard2()

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(Box2())
            if sel in gw._SEND_SELECTORS:
                return Wrap(FlakyThenWorkingSendBtn())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

        async def evaluate(self, expr: str):
            if "querySelectorAll('user-query')" in expr:
                uqs = state2["uqs"]
                last = uqs[-1] if uqs else ""
                return {
                    "supported": True,
                    "count": len(uqs),
                    "lastNorm": last,
                    "tail": last[-120:],
                    "head": last[:120],
                    "fullLen": len(last),
                }
            return ""

    await gw._send_prompt_on_page(
        Page2(),
        "Relocate send button test payload #turn2",
        None,
        enable_mcp=False,
        new_chat=False,
        task_mode=True,
    )
    assert state2["send_clicks"] == 2
    assert state2["enter_presses"] == 0
    assert len(state2["uqs"]) == 2

    # Scenario 3: Both initial and relocated send button clicks leave draft unsent -> falls back to focus + Enter!
    state3 = {
        "editor_text": "",
        "uqs": ["old query 1"],
        "send_clicks": 0,
        "enter_presses": 0,
    }

    class Box3:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def evaluate(self, expr: str):
            if "el.innerText ?? el.value" in expr:
                return state3["editor_text"]
            return {"ok": True}

    class DeadSendBtn:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            state3["send_clicks"] += 1

    class Keyboard3:
        async def press(self, key: str):
            if key == "Enter":
                state3["enter_presses"] += 1
                state3["uqs"].append(state3["editor_text"])
                state3["editor_text"] = ""

        async def insert_text(self, txt: str):
            state3["editor_text"] += txt

    class Page3:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"
        keyboard = Keyboard3()

        def locator(self, sel: str):
            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(Box3())
            if sel in gw._SEND_SELECTORS:
                return Wrap(DeadSendBtn())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

        async def evaluate(self, expr: str):
            if "querySelectorAll('user-query')" in expr:
                uqs = state3["uqs"]
                last = uqs[-1] if uqs else ""
                return {
                    "supported": True,
                    "count": len(uqs),
                    "lastNorm": last,
                    "tail": last[-120:],
                    "head": last[:120],
                    "fullLen": len(last),
                }
            return ""

    await gw._send_prompt_on_page(
        Page3(),
        "Enter fallback test payload #turn3",
        None,
        enable_mcp=False,
        new_chat=False,
        task_mode=True,
    )
    assert state3["send_clicks"] == 2
    assert state3["enter_presses"] == 1
    assert state3["uqs"][-1] == "Enter fallback test payload #turn3"


@pytest.mark.asyncio
async def test_pre_input_and_pre_send_task_mode_loss_blocks_immediately_and_9223_forbids_downgrade(monkeypatch):
    """Three Task defenses: losing is-remy-mode at pre_input or pre_send blocks immediately; 9223 forbids 9222/regular."""
    monkeypatch.setattr(gw.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_extract_last_response", AsyncMock(return_value=(1, "prev")))

    # Verify 9223 task mode resolution enforces Task=True for both new_chat=True and new_chat=False (followup)
    assert gw._resolve_alpha_task_mode("http://127.0.0.1:9223", new_chat=True, task_mode=None) is True
    assert gw._resolve_alpha_task_mode("http://127.0.0.1:9223", new_chat=False, task_mode=None) is True
    with pytest.raises(ToolError, match="downgrade to regular chat is forbidden"):
        gw._resolve_alpha_task_mode("http://127.0.0.1:9223", new_chat=False, task_mode=False)
    with pytest.raises(ToolError, match="9223"):
        gw._validate_alpha_cdp_url("http://127.0.0.1:9222")

    remy_state = {"active": True, "inserted": [], "sent_clicks": 0, "keys": []}

    class RemyPage:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"

        class keyboard:
            @staticmethod
            async def insert_text(txt: str):
                remy_state["inserted"].append(txt)

            @staticmethod
            async def press(key: str):
                remy_state["keys"].append(key)

        def get_by_role(self, *_a, **_kw):
            raise RuntimeError("No landing Task tab inside thread")

        def locator(self, sel: str):
            if sel == "chat-window.is-remy-mode":
                class RemyLoc:
                    async def count(self):
                        return 1 if remy_state["active"] else 0

                return RemyLoc()
            if sel in gw._INPUT_SELECTORS:
                class BoxWrap:
                    class first:
                        @staticmethod
                        async def is_visible(**_kw):
                            return True

                        @staticmethod
                        async def click(**_kw):
                            # Simulate chat dropping out of is-remy-mode right before pre_input check
                            if remy_state.get("drop_at") == "pre_input":
                                remy_state["active"] = False

                        @staticmethod
                        async def inner_text(**_kw):
                            return ""

                return BoxWrap()
            if sel in gw._SEND_SELECTORS:
                class SendWrap:
                    class first:
                        @staticmethod
                        async def is_visible(**_kw):
                            if remy_state.get("drop_at") == "pre_send":
                                remy_state["active"] = False
                            return True

                        @staticmethod
                        async def get_attribute(name: str, **_kw):
                            return "false" if name == "aria-disabled" else None

                        @staticmethod
                        async def click(**_kw):
                            remy_state["sent_clicks"] += 1

                return SendWrap()
            return AsyncMock(first=AsyncMock(is_visible=AsyncMock(return_value=False)))

        async def evaluate(self, _expr: str):
            return {"isRemy": remy_state["active"], "hasWindow": True, "hasMsgs": True}

    # Drop Task mode at pre_input -> must block before insert_text
    remy_state.update({"active": True, "drop_at": "pre_input", "inserted": [], "sent_clicks": 0, "keys": []})
    with pytest.raises(ToolError, match="blocked"):
        await gw._send_prompt_on_page(RemyPage(), "should not type", None, enable_mcp=False, task_mode=True)
    assert remy_state["inserted"] == []
    assert remy_state["sent_clicks"] == 0

    # Drop Task mode at pre_send -> must block before clicking Send or pressing Enter
    remy_state.update({"active": True, "drop_at": "pre_send", "inserted": [], "sent_clicks": 0, "keys": []})
    with pytest.raises(ToolError, match="blocked"):
        await gw._send_prompt_on_page(RemyPage(), "typed but blocked before send", None, enable_mcp=False, task_mode=True)
    assert remy_state["inserted"] == ["typed but blocked before send"]
    assert remy_state["sent_clicks"] == 0
    assert "Enter" not in remy_state["keys"]


@pytest.mark.asyncio
async def test_stage_timings_recorded_completely(monkeypatch):
    """Verify input_locate_ms, mcp_activate_ms, send_click_ms, and response_wait_ms are recorded accurately."""
    orig_sleep = asyncio.sleep

    async def tiny_sleep(_s):
        await orig_sleep(0)

    monkeypatch.setattr(gw.asyncio, "sleep", tiny_sleep)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_require_task_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_activate_mcp_connector", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_is_generating", AsyncMock(return_value=False))

    class TimedBox:
        async def is_visible(self, **_kw):
            return True

        async def click(self, **_kw):
            return None

        async def inner_html(self, **_kw):
            return '<p><span class="inline-chip">Gemini Win Bridge</span> </p>'

        async def inner_text(self, **_kw):
            return "Gemini Win Bridge "

    class TimedSendBtn:
        async def is_visible(self, **_kw):
            return True

        async def get_attribute(self, name: str, **_kw):
            return "false" if name == "aria-disabled" else None

        async def click(self, **_kw):
            return None

    replies = [(1, "old"), (2, '{"schema_version":2,"region":"DEU","focus":"cost"}')]
    call_idx = {"n": 0}

    async def fake_mr_count():
        return replies[min(call_idx["n"], len(replies) - 1)][0]

    class FakeReplySubNode:
        async def inner_text(self, **_kw):
            txt = replies[min(call_idx["n"], len(replies) - 1)][1]
            call_idx["n"] += 1
            return txt

    class FakeReplySubList:
        async def count(self):
            return 1

        def nth(self, _i: int):
            return FakeReplySubNode()

    class FakeMrNode:
        def locator(self, sel: str):
            if sel == ".markdown":
                return FakeReplySubList()
            return AsyncMock(count=AsyncMock(return_value=0))

    class FakeMrList:
        async def count(self):
            return await fake_mr_count()

        def nth(self, _i: int):
            return FakeMrNode()

    class TimedPage:
        url = "https://gemini.google.com/u/1/app/f4d02279fca5d4ae"

        class keyboard:
            @staticmethod
            async def insert_text(_txt: str):
                return None

            @staticmethod
            async def press(_key: str):
                return None

        def locator(self, sel: str):
            if sel == "model-response":
                return FakeMrList()

            class Wrap:
                def __init__(self, target):
                    self.first = target

            if sel in gw._INPUT_SELECTORS:
                return Wrap(TimedBox())
            if sel in gw._SEND_SELECTORS:
                return Wrap(TimedSendBtn())
            return Wrap(AsyncMock(is_visible=AsyncMock(return_value=False)))

    page = TimedPage()
    reply = await gw._send_and_wait_with_self_heal(
        page, "Run timed patrol", None, 30, enable_mcp=True, new_chat=False, task_mode=True
    )
    assert '"schema_version":2' in reply

    timings = gw.get_last_send_stage_timings()
    expected_keys = {"input_locate_ms", "mcp_activate_ms", "send_click_ms", "response_wait_ms"}
    assert set(timings.keys()) == expected_keys
    assert gw._LAST_SEND_STAGE_TIMINGS == timings
    for k in expected_keys:
        assert isinstance(timings[k], float)
        assert timings[k] >= 0.0
