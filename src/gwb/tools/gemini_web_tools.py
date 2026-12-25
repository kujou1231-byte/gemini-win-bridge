"""Parallel Gemini Web Agent orchestration (ego-browser TaskSpace by default, Edge CDP on explicit CdpUrl)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

from gwb.context import AppContext
from gwb.tools import browser_tools
from gwb.tools._bg_state import _BG_TASKS, spawn_bg as _spawn_bg  # noqa: F401
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text
from gwb.tools.gemini_auto_continue import (  # noqa: F401
    _AUTO_CONTINUED_REPLY_HASH,
    _DONE_MARKERS,
    _EXPLICIT_CONTINUE_RE,
    _HARD_LIMIT_MARKERS,
    _INCOMPLETE_MARKERS,
    _REPLY_HASH_LOADED,
    _ensure_reply_hashes_loaded,
    _handle_auto_continue,
    _matches_hints,
    _reply_hash,
    _reply_hash_path,
    _resolve_active_main_chat_id,
    _save_reply_hashes,
    _should_auto_continue_reply,
    trigger_auto_continue,
)
_ORIG_TRIGGER_AUTO_CONTINUE = trigger_auto_continue
from gwb.tools.gemini_mailbox import (  # noqa: F401
    _CHAT_ID_RE,
    MAILBOX_LOCK,
    MAIN_CHAT_PREFIX,
    _app_base_url,
    _extract_chat_id,
    _format_child_title,
    _format_main_title,
    _load_sessions,
    _mailbox_path,
    _read_mailbox_unlocked,
    _remove_sessions,
    _save_sessions,
    _sessions_path,
    _upsert_session,
    ack_mailbox_messages,
    bind_chat_cdp_url,
    chat_cdp_registry,
    coalesce_mailbox_messages,
    drain_mailbox_messages,
    enqueue_main_chat_message,
    peek_mailbox_messages,
    resolve_chat_app_base_url,
    resolve_chat_cdp_url,
)

GEMINI_APP_URL = "https://gemini.google.com/app"
MAX_PARALLEL_TASKS = 4
AUTO_CONTINUE_FRESH_CANDIDATES = 4
MCP_CONNECTOR_NAME = "Gemini Win Bridge"
CDP_PAGE_LOCK = browser_tools.CDP_PAGE_LOCK
_STREAMING_GRACE_S = 20.0
_STREAMING_UNTIL: dict[str, float] = {}
_WORKER_TAB_NAME = "__gwb_worker_tab__"
_DRIVER_BUSY_TAB_NAME = "__gwb_driver_busy__"
_RISK_COOLDOWN_UNTIL: float = 0.0
_RISK_COOLDOWN_S = 180.0
_LAST_SIDEBAR_RELOAD_AT: float = 0.0
_SIDEBAR_RELOAD_COOLDOWN_S = 600.0
_LAST_STUCK_RELOAD_AT: float = 0.0
_STUCK_RELOAD_COOLDOWN_S = 120.0
_STUCK_COMPLETE_CONFIRM_TICKS = 15
_LAST_SEND_STAGE_TIMINGS: dict[str, float] = {
    "input_locate_ms": 0.0,
    "mcp_activate_ms": 0.0,
    "send_click_ms": 0.0,
    "response_wait_ms": 0.0,
}
_LAST_SEND_COMPLETED_PERF_TS: float = 0.0


def get_last_send_stage_timings() -> dict[str, float]:
    """Return a shallow copy of the most recent stage timing metrics (in milliseconds)."""
    return dict(_LAST_SEND_STAGE_TIMINGS)


def _is_reusable_blank_url(url: str | None) -> bool:
    low = (url or "").strip().lower()
    return low in ("", "about:blank") or low.startswith(("edge://newtab", "chrome://newtab"))


def _is_gwb_managed_tab_url(url: str | None) -> bool:
    low = (url or "").strip().lower()
    return "gemini.google.com" in low or _is_reusable_blank_url(low)


def _mark_streaming(chat_id: str, duration_s: float) -> None:
    now = time.monotonic()
    for cid in [k for k, exp in _STREAMING_UNTIL.items() if exp <= now]:
        _STREAMING_UNTIL.pop(cid, None)
    _STREAMING_UNTIL[chat_id] = now + duration_s


class _AccountRiskError(ToolError):
    """Account/captcha/login stop signal that must never be swallowed by self-heal reloads."""

_INPUT_SELECTORS = (
    'textarea[aria-label="描述任务"]',
    'textarea[aria-label*="task" i]',
    'div.ql-editor[contenteditable="true"]',
    'rich-textarea [contenteditable="true"]',
    '[role="textbox"][contenteditable="true"]',
    'div[contenteditable="true"]',
)
_SEND_SELECTORS = (
    'button[aria-label*="Send"]',
    'button[aria-label*="发送"]',
    'button[aria-label*="Submit"]',
    'button.send-button',
)
_STOP_SELECTORS = (
    'button[aria-label*="Stop"]',
    'button[aria-label*="停止"]',
)
_TASK_REPLY_SUBSELECTORS = (
    ".markdown",
    "message-content",
    "model-response-content",
    "spark-waiting-for-user-banner",
    ".model-response-text",
)
_RESPONSE_SELECTORS = (
    "model-response .markdown",
    "model-response message-content",
    "model-response model-response-content",
    "model-response spark-waiting-for-user-banner",
    "message-content",
    "model-response-content",
    "spark-waiting-for-user-banner",
    ".model-response-text",
)
_RISK_MARKERS = (
    "account restricted",
    "unusual traffic",
    "disabled in this account",
    "绕过防滥用",
    "无法验证您的信息",
)
_SIDEBAR_OPEN_SELECTORS = (
    'button[aria-label*="Open sidebar"]',
    'button[data-test-id="side-nav-sparkle-button"]',
    'button[aria-label*="打开侧边栏"]',
    'button[aria-label*="展开菜单"]',
    'button[aria-label*="主菜单"]',
    'button[aria-label*="Main menu"]',
)
_RENAME_MENU_SELECTORS = (
    'button[data-test-id="rename-button"]',
    '[role="menuitem"]:has-text("Rename")',
    '[role="menuitem"]:has-text("重命名")',
)
_DELETE_MENU_SELECTORS = (
    'button[data-test-id="delete-button"]',
    '[role="menuitem"]:has-text("Delete")',
    '[role="menuitem"]:has-text("删除")',
)
_CONFIRM_DELETE_SELECTORS = (
    '.cdk-overlay-pane button:has-text("Delete")',
    '.cdk-overlay-pane button:has-text("删除")',
    'button[data-test-id="confirm-button"]',
    '[role="dialog"] button:has-text("Delete")',
    '[role="dialog"] button:has-text("删除")',
    'mat-dialog-container button:has-text("Delete")',
    'mat-dialog-container button:has-text("删除")',
)
_CONFIRM_RENAME_SELECTORS = (
    'button[data-test-id="confirm-button"]',
    '[role="dialog"] button:has-text("Rename")',
    '[role="dialog"] button:has-text("Save")',
    '[role="dialog"] button:has-text("重命名")',
    '[role="dialog"] button:has-text("保存")',
    'mat-dialog-container button:has-text("Rename")',
    'mat-dialog-container button:has-text("保存")',
)


_LOGIN_EXPIRED_MARKERS = (
    "session expired",
    "sign in to continue",
    "please sign in",
    "登录已过期",
    "请先登录",
    "请重新登录",
)
_SECURITY_CHALLENGE_MARKERS = (
    "verify it's you",
    "verify your identity",
    "2-step verification",
    "two-step verification",
    "两步验证",
    "验证您的身份",
)
ALPHA_CDP_PORT = 9223
_ALPHA_LOCAL_CDP_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):9223/?$", re.IGNORECASE)


def _cdp_port_safe(cdp_url: str) -> int:
    return browser_tools._cdp_port(cdp_url)


def _is_alpha_cdp_url(cdp_url: str) -> bool:
    return _cdp_port_safe(cdp_url) == ALPHA_CDP_PORT


def _validate_alpha_cdp_url(cdp_url: str) -> int:
    cleaned = str(cdp_url or "").strip()
    if not _ALPHA_LOCAL_CDP_RE.fullmatch(cleaned):
        raise ToolError(
            f"Alpha supervisor strictly requires local Edge CDP port 9223 (never fallback to 9222), got {cdp_url!r}"
        )
    return ALPHA_CDP_PORT


def _resolve_space_name(
    raw_space_name: Any, default: str = browser_tools.EGO_DEFAULT_SPACE
) -> str:
    cleaned = str(raw_space_name or "").strip()
    return cleaned or default


def _use_ego_backend(raw_cdp_url: str | None = None, *, chat_id: str | None = None) -> bool:
    """Use ego-browser by default unless explicit CdpUrl, Alpha 9223 binding, or CDP mock is active."""
    if str(raw_cdp_url or "").strip():
        return False
    if chat_id:
        bound = resolve_chat_cdp_url(chat_id)
        if bound and _is_alpha_cdp_url(bound):
            return False
    if browser_tools._connect_cdp is not browser_tools._ORIG_CONNECT_CDP:
        return False
    return browser_tools._resolve_ego_browser_exe() is not None


def _resolve_agent_cdp_url(raw_cdp_url: str, *, chat_id: str | None = None) -> str:
    cleaned = str(raw_cdp_url or "").strip()
    bound = resolve_chat_cdp_url(chat_id) if chat_id else None
    if bound and _is_alpha_cdp_url(bound):
        if not cleaned:
            return bound
        if not _is_alpha_cdp_url(cleaned):
            raise ToolError(
                f"Alpha chat {chat_id} is strictly isolated to port 9223; port {_cdp_port_safe(cleaned)} is forbidden"
            )
    if not cleaned:
        return browser_tools.DEFAULT_CDP_URL
    if _is_alpha_cdp_url(cleaned):
        _validate_alpha_cdp_url(cleaned)
    return cleaned


def _resolve_alpha_task_mode(
    cdp_url: str, *, new_chat: bool, task_mode: bool | None
) -> bool | None:
    if _is_alpha_cdp_url(cdp_url):
        if task_mode is False:
            raise ToolError(
                "Alpha 9223 sessions strictly require Task mode; downgrade to regular chat is forbidden"
            )
        return True
    return task_mode


async def _connect_cdp_strict(playwright: Any, cdp_url: str, launch_edge: bool):
    is_alpha = _is_alpha_cdp_url(cdp_url)
    if is_alpha:
        _validate_alpha_cdp_url(cdp_url)
    try:
        return await browser_tools._connect_cdp(playwright, cdp_url, launch_edge)
    except Exception as exc:
        if is_alpha:
            logging.getLogger(__name__).critical(
                "Alpha Edge CDP 9223 connection failed (%s); fallback to 9222 forbidden: %s",
                cdp_url,
                exc,
            )
            raise ToolError(
                f"Isolated Alpha Edge CDP 9223 ({cdp_url}) unreachable (fallback to 9222 forbidden): {exc}"
            ) from exc
        raise


def _detect_login_or_risk(url: str, title: str, body_text: str) -> str | None:
    low_url = (url or "").lower()
    if "accounts.google.com" in low_url or "/servicelogin" in low_url:
        return "not_logged_in"
    captcha = browser_tools._detect_captcha_text(title, url, body_text)
    if captcha:
        return f"captcha:{captcha}"
    hay = f"{title}\n{url}\n{body_text[:2000]}".lower()
    for marker in _SECURITY_CHALLENGE_MARKERS:
        if marker in hay:
            return f"captcha:{marker}"
    for marker in _LOGIN_EXPIRED_MARKERS:
        if marker in hay:
            return "not_logged_in"
    for marker in _RISK_MARKERS:
        if marker in hay:
            return f"risk:{marker}"
    return None


def _validate_tasks(raw_tasks: object) -> list[dict[str, Any]]:
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ToolError("Tasks must be a non-empty list")
    if len(raw_tasks) > MAX_PARALLEL_TASKS:
        raise ToolError(f"Tasks cannot exceed {MAX_PARALLEL_TASKS} concurrent tabs per call")
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise ToolError(f"Tasks[{idx}] must be an object")
        prompt = item.get("Prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolError(f"Tasks[{idx}].Prompt is required")
        role = str(item.get("Role") or f"Agent-{idx + 1}").strip()
        files = item.get("Files")
        clean_files: list[str] = []
        if files is not None:
            if not isinstance(files, list) or not all(isinstance(p, str) for p in files):
                raise ToolError(f"Tasks[{idx}].Files must be a list of file paths")
            for p in files:
                if not Path(p).is_file():
                    raise ToolError(f"Tasks[{idx}].Files missing file: {p}")
                clean_files.append(p)
        use_mcp = item.get("UseMcp")
        task_mode = item.get("TaskMode")
        validated.append(
            {
                "Role": role,
                "Prompt": prompt.strip(),
                "Files": clean_files,
                "UseMcp": bool(use_mcp) if use_mcp is not None else None,
                "TaskMode": bool(task_mode) if task_mode is not None else None,
            }
        )
    return validated


async def _safe_goto(page: Page, url: str, timeout_ms: int = 30000) -> None:
    """Navigate Gemini SPA using wait_until='commit' with one timeout retry so slow scripts never stall domcontentloaded."""
    for attempt in range(2):
        try:
            await page.goto(url, wait_until="commit", timeout=timeout_ms)
            return
        except Exception as exc:
            if attempt == 0 and "timeout" in str(exc).lower():
                continue
            raise


async def _safe_reload(page: Page, timeout_ms: int = 30000) -> None:
    for attempt in range(2):
        try:
            await page.reload(wait_until="commit", timeout=timeout_ms)
            return
        except Exception as exc:
            if attempt == 0 and "timeout" in str(exc).lower():
                continue
            raise


async def _page_state_issue(page: Page) -> str | None:
    try:
        title = await page.title()
        url = page.url
        if hasattr(page, "locator"):
            # Active chat input present: only flag real captcha iframes or login redirects, never chat text words.
            box = await _locate_editor_box(page, timeout_ms=200)
            if box is not None:
                try:
                    iframe_hit = await page.evaluate(
                        """() => Boolean(document.querySelector(
                            'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"]'
                        ))"""
                    )
                except Exception:
                    iframe_hit = False
                if iframe_hit:
                    return "captcha:iframe"
                return _detect_login_or_risk(url, title, "")
        body_text = await page.evaluate(
            "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : '')"
        )
    except Exception:
        return None
    return _detect_login_or_risk(url, title, body_text or "")


def _raise_if_issue(issue: str | None) -> None:
    if not issue:
        return
    if issue == "not_logged_in":
        raise _AccountRiskError("检测到隔离 Edge 未登录 Google 账号；请用户先在 Edge 窗口中手动登录后再试。")
    if issue.startswith("captcha:"):
        raise _AccountRiskError(
            f"检测到人机验证 ({issue.split(':', 1)[1]})；请用户直接在 Edge 窗口中手动完成验证。"
        )
    raise _AccountRiskError(f"检测到账号风控提示 ({issue})；已立即停止操作，请检查账号状态。")


async def _find_first_visible(page: Page, selectors: tuple[str, ...], timeout_ms: int = 800):
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if await loc.is_visible(timeout=timeout_ms):
                return loc
        except Exception:
            continue
    return None


_ORIG_FIND_FIRST_VISIBLE = _find_first_visible


async def _safe_get_attr(locator: Any, name: str, *, timeout_ms: int = 1200) -> str | None:
    """Read an element attribute safely across Playwright Locators, FakeLocators, and MagicMocks."""
    fn = getattr(locator, "get_attribute", None)
    if not callable(fn):
        return None
    try:
        try:
            res = fn(name, timeout=timeout_ms)
        except TypeError:
            res = fn(name)
        if not asyncio.iscoroutine(res) and not hasattr(res, "__await__"):
            return res if isinstance(res, str) else None
        val = await res
        return val if isinstance(val, str) else None
    except Exception:
        return None


async def _safe_is_disabled(locator: Any, *, timeout_ms: int = 800) -> bool:
    """Check disabled state safely across Playwright Locators, FakeLocators, and MagicMocks."""
    fn = getattr(locator, "is_disabled", None)
    if not callable(fn):
        return False
    try:
        try:
            res = fn(timeout=timeout_ms)
        except TypeError:
            res = fn()
        if not asyncio.iscoroutine(res) and not hasattr(res, "__await__"):
            return res if isinstance(res, bool) else False
        val = await res
        return val if isinstance(val, bool) else False
    except Exception:
        return False


async def _safe_eval(target: Any, expr: str) -> tuple[bool, Any]:
    """Run synchronous JS via target.evaluate(expr) when awaitable; return (False, None) on mocks without evaluate."""
    fn = getattr(target, "evaluate", None)
    if not callable(fn):
        return False, None
    try:
        res = fn(expr)
        if not asyncio.iscoroutine(res) and not hasattr(res, "__await__"):
            return False, None
        return True, await res
    except Exception:
        return False, None


async def _safe_focus_no_raf_hang(
    locator: Any,
    *,
    page: Page | None = None,
    timeout_ms: int = 2000,
) -> str:
    """Focus *locator* via short-timeout click, falling back to JS scrollIntoView+focus when rAF=0."""
    if await _safe_is_disabled(locator, timeout_ms=min(800, timeout_ms)):
        raise ToolError("Target editor element is disabled")
    aria_dis = await _safe_get_attr(locator, "aria-disabled", timeout_ms=min(800, timeout_ms))
    if str(aria_dis or "").lower() == "true":
        raise ToolError("Target editor element has aria-disabled=true")

    click_err: Exception | None = None
    click_fn = getattr(locator, "click", None)
    if callable(click_fn):
        try:
            try:
                res = click_fn(timeout=timeout_ms)
            except TypeError:
                res = click_fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                await res
            return "click"
        except (_AccountRiskError, ToolError):
            raise
        except Exception as exc:
            click_err = exc

    if page is not None:
        _raise_if_issue(await _page_state_issue(page))

    ok_eval, js_out = await _safe_eval(
        locator,
        """(el) => {
            if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) {
                return { ok: false, reason: 'missing' };
            }
            if (Boolean(el.disabled) || (typeof el.hasAttribute === 'function' && el.hasAttribute('disabled'))) {
                return { ok: false, reason: 'disabled' };
            }
            const ariaDis = typeof el.getAttribute === 'function' ? el.getAttribute('aria-disabled') : null;
            if (String(ariaDis || '').toLowerCase() === 'true') {
                return { ok: false, reason: 'aria-disabled' };
            }
            if (typeof el.scrollIntoView === 'function') {
                el.scrollIntoView({ block: 'center', inline: 'nearest' });
            }
            if (typeof el.focus === 'function') {
                el.focus();
            }
            if (el.isContentEditable) {
                try {
                    const sel = window.getSelection();
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    range.collapse(false);
                    if (sel) {
                        sel.removeAllRanges();
                        sel.addRange(range);
                    }
                } catch (_e) {}
            }
            return { ok: true };
        }""",
    )
    if ok_eval:
        if isinstance(js_out, dict) and not js_out.get("ok", False):
            raise ToolError(f"JS focus fallback refused: {js_out.get('reason') or 'not_focusable'}")
        if js_out is not False:
            return "js_focus"

    focus_fn = getattr(locator, "focus", None)
    if callable(focus_fn):
        try:
            res = focus_fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                await res
            return "focus"
        except Exception:
            pass

    if click_err is not None:
        raise click_err
    raise ToolError("Unable to focus editor element")


async def _safe_click_no_raf_hang(
    locator: Any,
    *,
    page: Page | None = None,
    timeout_ms: int = 2500,
) -> str:
    """Click *locator* with short timeout; on rAF=0 / ng-animating stall, verify non-risk & enabled then JS click."""
    if await _safe_is_disabled(locator, timeout_ms=min(800, timeout_ms)):
        raise ToolError("Target element is disabled")
    aria_dis = await _safe_get_attr(locator, "aria-disabled", timeout_ms=min(800, timeout_ms))
    if str(aria_dis or "").lower() == "true":
        raise ToolError("Target element has aria-disabled=true")

    click_err: Exception | None = None
    click_fn = getattr(locator, "click", None)
    if callable(click_fn):
        try:
            try:
                res = click_fn(timeout=timeout_ms)
            except TypeError:
                res = click_fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                await res
            return "click"
        except (_AccountRiskError, ToolError):
            raise
        except Exception as exc:
            click_err = exc

    # Security boundary: never run JS el.click() on login/CAPTCHA/account-risk pages.
    if page is not None:
        _raise_if_issue(await _page_state_issue(page))

    if await _safe_is_disabled(locator, timeout_ms=500):
        raise ToolError("Target element is disabled; JS click refused")
    aria_dis = await _safe_get_attr(locator, "aria-disabled", timeout_ms=500)
    if str(aria_dis or "").lower() == "true":
        raise ToolError("Target element has aria-disabled=true; JS click refused")

    eval_fn = getattr(locator, "evaluate", None)
    if not callable(eval_fn):
        if click_err is not None:
            raise click_err
        raise ToolError("Locator supports neither click nor evaluate")

    try:
        res = eval_fn(
            """(el) => {
                if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) {
                    return { ok: false, reason: 'missing' };
                }
                if (Boolean(el.disabled) || (typeof el.hasAttribute === 'function' && el.hasAttribute('disabled'))) {
                    return { ok: false, reason: 'disabled' };
                }
                const ariaDis = typeof el.getAttribute === 'function' ? el.getAttribute('aria-disabled') : null;
                if (String(ariaDis || '').toLowerCase() === 'true') {
                    return { ok: false, reason: 'aria-disabled' };
                }
                const hostBtn = typeof el.closest === 'function' ? el.closest('gem-icon-button') : null;
                if (hostBtn && String(hostBtn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
                    return { ok: false, reason: 'host-aria-disabled' };
                }
                if (typeof el.scrollIntoView === 'function') {
                    el.scrollIntoView({ block: 'center', inline: 'nearest' });
                }
                if (typeof el.focus === 'function') {
                    el.focus();
                }
                el.click();
                return { ok: true };
            }"""
        )
        if not asyncio.iscoroutine(res) and not hasattr(res, "__await__"):
            if click_err is not None:
                raise click_err
            raise ToolError("Locator.evaluate is not awaitable")
        js_out = await res
    except (_AccountRiskError, ToolError):
        raise
    except Exception as exc:
        if click_err is not None:
            raise click_err from exc
        raise

    if isinstance(js_out, dict) and not js_out.get("ok", False):
        raise ToolError(f"JS click fallback refused: {js_out.get('reason') or 'not_clickable'}")
    if js_out is False:
        raise ToolError("JS click fallback refused")
    return "js_click"


async def _iter_locator_candidates(page: Page, sel: str, max_items: int = 3) -> list[Any]:
    if not hasattr(page, "locator"):
        return []
    try:
        group = page.locator(sel)
    except Exception:
        return []
    cnt_fn = getattr(group, "count", None)
    nth_fn = getattr(group, "nth", None)
    if callable(cnt_fn) and callable(nth_fn):
        try:
            res = cnt_fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                cnt = await res
                if isinstance(cnt, int):
                    return [nth_fn(i) for i in range(min(cnt, max_items))]
        except Exception:
            pass
    first = getattr(group, "first", group)
    return [first]


async def _locate_editor_box(page: Page, timeout_ms: int = 1200) -> Any:
    """Locate Gemini editor input, tolerating background rAF=0 and Angular ng-animating opacity:0."""
    box = await _find_first_visible(page, _INPUT_SELECTORS, timeout_ms=timeout_ms)
    if box is not None:
        return box
    if _find_first_visible is not _ORIG_FIND_FIRST_VISIBLE or not hasattr(page, "locator"):
        return None
    for sel in _INPUT_SELECTORS:
        for cand in await _iter_locator_candidates(page, sel, max_items=3):
            ok_eval, info = await _safe_eval(
                cand,
                """(el) => {
                    if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) return { usable: false };
                    if (el.classList && el.classList.contains('ql-clipboard')) return { usable: false };
                    if (Boolean(el.disabled) || (typeof el.hasAttribute === 'function' && el.hasAttribute('disabled'))) {
                        return { usable: false };
                    }
                    const ariaDis = typeof el.getAttribute === 'function' ? el.getAttribute('aria-disabled') : null;
                    if (String(ariaDis || '').toLowerCase() === 'true') return { usable: false };
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden') return { usable: false };
                    const r = el.getBoundingClientRect();
                    if (!r || r.width < 4 || r.height < 4 || r.right <= 0 || r.bottom <= 0) return { usable: false };
                    return { usable: true };
                }""",
            )
            if ok_eval and isinstance(info, dict) and info.get("usable") is True:
                return cand
    return None


async def _locate_enabled_send_button(page: Page, timeout_ms: int = 250) -> Any:
    """Locate an enabled Send button, tolerating parent send-button-container.ng-animating opacity:0."""
    cand = await _find_first_visible(page, _SEND_SELECTORS, timeout_ms=timeout_ms)
    if cand is not None:
        if not await _safe_is_disabled(cand, timeout_ms=min(500, timeout_ms)):
            dis = await _safe_get_attr(cand, "aria-disabled", timeout_ms=min(500, timeout_ms))
            if str(dis or "").lower() != "true":
                return cand
    if _find_first_visible is not _ORIG_FIND_FIRST_VISIBLE or not hasattr(page, "locator"):
        return None
    fallback_selectors = (*_SEND_SELECTORS, "gem-icon-button.send-button button")
    for sel in fallback_selectors:
        for dom_cand in await _iter_locator_candidates(page, sel, max_items=3):
            ok_eval, info = await _safe_eval(
                dom_cand,
                """(el) => {
                    if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) return { usable: false };
                    if (Boolean(el.disabled) || (typeof el.hasAttribute === 'function' && el.hasAttribute('disabled'))) {
                        return { usable: false };
                    }
                    const ariaDis = typeof el.getAttribute === 'function' ? el.getAttribute('aria-disabled') : null;
                    if (String(ariaDis || '').toLowerCase() === 'true') return { usable: false };
                    const hostBtn = typeof el.closest === 'function' ? el.closest('gem-icon-button') : null;
                    if (hostBtn && String(hostBtn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
                        return { usable: false };
                    }
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden') return { usable: false };
                    const r = el.getBoundingClientRect();
                    if (!r || r.width < 4 || r.height < 4 || r.right <= 0 || r.bottom <= 0) return { usable: false };
                    return { usable: true };
                }""",
            )
            if ok_eval and isinstance(info, dict) and info.get("usable") is True:
                return dom_cand
    return None


async def _read_editor_text(box: Any) -> tuple[bool, str]:
    """Read current text inside *box* without blocking on rAF; returns (readable, text)."""
    ok_eval, js_txt = await _safe_eval(
        box,
        "(el) => (el ? String(el.innerText ?? el.value ?? el.textContent ?? '') : '')",
    )
    if ok_eval and isinstance(js_txt, str):
        return True, js_txt
    fn = getattr(box, "inner_text", None)
    if callable(fn):
        try:
            try:
                res = fn(timeout=1200)
            except TypeError:
                res = fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                val = await res
                if isinstance(val, str):
                    return True, val
        except Exception:
            pass
    return False, ""


async def _box_has_valid_mcp_chip(box: Any) -> bool:
    """Return True if *box* currently holds a valid @Gemini Win Bridge inline mention chip."""
    fn = getattr(box, "inner_html", None)
    if callable(fn):
        try:
            try:
                res = fn(timeout=1200)
            except TypeError:
                res = fn()
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                html = await res
                if isinstance(html, str):
                    return (
                        (
                            "data-at-mention-chip" in html
                            or "inline-chip" in html
                            or "query-mention-chip" in html
                        )
                        and MCP_CONNECTOR_NAME in html
                    )
        except Exception:
            pass
    ok_eval, has_chip = await _safe_eval(
        box,
        """(el) => {
            if (!el || typeof el.querySelectorAll !== 'function') return false;
            const chips = Array.from(el.querySelectorAll(
                '[data-at-mention-chip], .inline-chip, .query-mention-chip, [data-chip-raw-text]'
            ));
            return chips.some(c => /Gemini Win Bridge/i.test(
                (c.innerText || '') + ' ' + (c.getAttribute('data-chip-raw-text') || '')
            ));
        }""",
    )
    return bool(ok_eval and has_chip is True)


def _strip_mcp_chip_tokens(raw: str) -> str:
    return re.sub(r"@?\s*Gemini\s+Win\s+Bridge", "", raw or "", flags=re.I).strip()


async def _strip_draft_preserving_single_mcp_chip(page: Page, box: Any) -> bool:
    """Strip all stale draft text from *box* while preserving a single @Gemini Win Bridge inline chip."""
    await _safe_focus_no_raf_hang(box, page=page, timeout_ms=2000)
    ok_eval, js_res = await _safe_eval(
        box,
        """(el) => {
            if (!el || typeof el.querySelectorAll !== 'function') return { ok: false };
            const chips = Array.from(el.querySelectorAll(
                'span.inline-chip, [data-at-mention-chip], .query-mention-chip, [data-chip-raw-text]'
            ));
            const match = chips.find(c => /Gemini Win Bridge/i.test(
                (c.innerText || '') + ' ' + (c.getAttribute('data-chip-raw-text') || '')
            ));
            if (!match) return { ok: false };
            let rootChip = match;
            while (
                rootChip.parentElement &&
                rootChip.parentElement !== el &&
                rootChip.parentElement.tagName !== 'P' &&
                rootChip.parentElement.tagName !== 'DIV'
            ) {
                rootChip = rootChip.parentElement;
            }
            const kept = rootChip.cloneNode(true);
            el.replaceChildren();
            const p = document.createElement('p');
            p.appendChild(kept);
            const trailingSpace = document.createTextNode(' ');
            p.appendChild(trailingSpace);
            el.appendChild(p);
            if (typeof el.focus === 'function') el.focus();
            try {
                const sel = window.getSelection();
                const range = document.createRange();
                range.setStartAfter(trailingSpace);
                range.collapse(true);
                if (sel) {
                    sel.removeAllRanges();
                    sel.addRange(range);
                }
            } catch (_e) {}
            try {
                el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
            } catch (_e2) {
                el.dispatchEvent(new Event('input', { bubbles: true }));
            }
            const txt = String(el.innerText || el.textContent || '');
            return { ok: true, text: txt };
        }""",
    )
    if ok_eval and isinstance(js_res, dict) and js_res.get("ok") is True:
        rem = _strip_mcp_chip_tokens(str(js_res.get("text") or ""))
        if len(rem) == 0:
            return True
        return False

    readable, cur_txt = await _read_editor_text(box)
    if readable and await _box_has_valid_mcp_chip(box):
        if len(_strip_mcp_chip_tokens(cur_txt)) == 0:
            if cur_txt and not cur_txt[-1].isspace():
                await page.keyboard.insert_text(" ")
            return True
    return False


async def _safe_focus_and_clear_editor(
    page: Page,
    box: Any,
    *,
    force_select_all: bool = False,
    preserve_mcp_chip: bool = False,
) -> bool:
    """Idempotently focus *box*, clear stale draft without rAF deadlock, and assert zero residual draft."""
    if preserve_mcp_chip and await _box_has_valid_mcp_chip(box):
        if await _strip_draft_preserving_single_mcp_chip(page, box):
            return True

    await _safe_focus_no_raf_hang(box, page=page, timeout_ms=2000)
    readable, cur_txt = await _read_editor_text(box)
    if not force_select_all and (not readable or not cur_txt.strip()):
        return False

    await page.keyboard.press("Control+A")
    await page.keyboard.press("Backspace")
    await asyncio.sleep(0.1)

    readable2, rem_txt = await _read_editor_text(box)
    if readable2 and rem_txt.strip():
        await _safe_eval(
            box,
            """(el) => {
                if (!el) return 0;
                if (typeof el.focus === 'function') el.focus();
                if ('value' in el && (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT')) {
                    el.value = '';
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    return 0;
                }
                try {
                    const sel = window.getSelection();
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    if (sel) {
                        sel.removeAllRanges();
                        sel.addRange(range);
                    }
                    document.execCommand('delete', false, null);
                } catch (_e) {}
                if (String(el.innerText || el.textContent || '').trim().length > 0) {
                    const _p = document.createElement('p');
                    _p.appendChild(document.createElement('br'));
                    el.replaceChildren(_p);
                }
                try {
                    el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
                } catch (_e2) {
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                }
                return String(el.innerText || el.textContent || '').trim().length;
            }""",
        )
        await asyncio.sleep(0.05)

    readable3, final_txt = await _read_editor_text(box)
    if readable3 and len(final_txt.strip()) != 0:
        raise ToolError(
            f"Failed to clear stale Gemini editor draft before send (remaining={len(final_txt.strip())} chars)"
        )
    return False


async def _merge_hidden_codeblocks(node: Any, visible_txt: str) -> str:
    """Include text from collapsed <pre> blocks or JSON-viewer widgets whose text is missing from innerText."""
    if not hasattr(node, "evaluate"):
        return visible_txt
    try:
        blocks = await node.evaluate(
            """(el) => {
                const seen = new Set();
                const out = [];
                for (const pre of el.querySelectorAll('pre, code-block pre')) {
                    const t = (pre.textContent || '').trim();
                    if (!t || seen.has(t)) continue;
                    seen.add(t);
                    out.push(t);
                }
                return out;
            }"""
        )
    except Exception:
        return visible_txt
    if not isinstance(blocks, list) or not blocks:
        return visible_txt
    norm_vis = "".join(visible_txt.split())
    extras = [
        str(b).strip()
        for b in blocks
        if str(b or "").strip() and "".join(str(b).split()) not in norm_vis
    ]
    if not extras:
        return visible_txt
    joined = "\n\n".join(extras)
    return f"{visible_txt}\n{joined}".strip() if visible_txt else joined


def _touch_response_wait_timing() -> None:
    if _LAST_SEND_COMPLETED_PERF_TS > 0.0:
        _LAST_SEND_STAGE_TIMINGS["response_wait_ms"] = round(
            max(0.0, (time.perf_counter() - _LAST_SEND_COMPLETED_PERF_TS) * 1000.0), 2
        )


async def _extract_last_response(page: Page) -> tuple[int, str]:
    _touch_response_wait_timing()
    mr_loc = page.locator("model-response")
    try:
        mr_count = await mr_loc.count()
    except Exception:
        mr_count = 0
    if mr_count > 0 and hasattr(mr_loc, "nth"):
        last_mr = mr_loc.nth(mr_count - 1)
        if hasattr(last_mr, "locator"):
            for sub_sel in _TASK_REPLY_SUBSELECTORS:
                sub = last_mr.locator(sub_sel)
                try:
                    sub_cnt = await sub.count()
                except Exception:
                    continue
                if sub_cnt > 0:
                    sub_node = sub.nth(sub_cnt - 1)
                    try:
                        txt = (await sub_node.inner_text(timeout=3000)).strip()
                    except Exception:
                        txt = ""
                    txt = await _merge_hidden_codeblocks(sub_node, txt)
                    if txt:
                        return mr_count, txt
            # Never fall back to an earlier turn's markdown when the latest model-response is still empty.
            return mr_count, ""

    first_empty_count = 0
    for sel in _RESPONSE_SELECTORS:
        loc = page.locator(sel)
        try:
            count = await loc.count()
        except Exception:
            continue
        if count > 0:
            if not first_empty_count:
                first_empty_count = count
            resp_node = loc.nth(count - 1)
            try:
                txt = (await resp_node.inner_text(timeout=3000)).strip()
            except Exception:
                txt = ""
            txt = await _merge_hidden_codeblocks(resp_node, txt)
            if txt:
                return max(count, mr_count), txt
    return max(first_empty_count, mr_count), ""


async def _is_generating(page: Page) -> bool:
    for sel in _STOP_SELECTORS:
        try:
            if await page.locator(sel).first.is_visible(timeout=200):
                return True
        except Exception:
            continue
    return False


async def _is_page_busy_streaming(page: Page) -> bool:
    """Return True if *page* just sent a prompt or is actively streaming a Gemini response."""
    cid = _extract_chat_id(getattr(page, "url", "") or "")
    if cid and _STREAMING_UNTIL.get(cid, 0.0) > time.monotonic():
        return True
    return await _is_generating(page)


async def _is_empty_response_still_thinking(page: Page) -> bool:
    """Distinguish an actively thinking empty reply from a dead static shell (e.g. bare 'Gemini said')."""
    if await _is_generating(page):
        return True
    try:
        val = await page.evaluate(
            """() => {
                const mrs = document.querySelectorAll('model-response');
                if (!mrs.length) return true;
                const last = mrs[mrs.length - 1];
                const activeSel = 'mat-progress-spinner, thinking-dots-animation, .thinking-indicator, [aria-label*="Thinking"], [aria-label*="思考"]';
                for (const el of last.querySelectorAll(activeSel)) {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    if (r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden') {
                        return true;
                    }
                }
                const txt = (last.innerText || '').trim();
                return txt.length < 80 && /^(?:thinking|正在深入思考|正在思考|思考中)\\b/i.test(txt);
            }"""
        )
        return bool(val) if isinstance(val, bool) else True
    except Exception:
        return True


async def _has_pending_permission_prompt(page: Page) -> bool:
    """Detect whether Gemini is waiting on a host tool-permission banner on this chat."""
    try:
        loc = page.locator('[data-test-id="gem-banner-description-slot"]').first
        if await loc.is_visible(timeout=200):
            txt = (await loc.inner_text(timeout=500)).lower()
            if "let gemini use" in txt or "允许 gemini 使用" in txt:
                return True
    except Exception:
        pass
    return False


async def _chat_uses_gwb_connector(page: Page) -> bool:
    """Return True if *page* already used Gemini Win Bridge (prevents invading plain-text chats)."""
    try:
        val = await page.evaluate(
            """() => {
                if (document.querySelector('deep-research-immersive-panel')) return false;
                const m = document.querySelector('main') || document.body;
                if (!m) return true;
                if (!m.querySelector('user-query, model-response, message-content')) return true;
                const chips = Array.from(m.querySelectorAll(
                    '[data-at-mention-chip="true"], .query-mention-chip, .inline-chip, [data-mention-tool-name]'
                ));
                if (chips.some(c => /Gemini Win Bridge|custom_mcp__/i.test(
                    (c.innerText || '') + ' ' + (c.getAttribute('data-mention-tool-name') || '')
                ))) {
                    return true;
                }
                return /@Gemini\\s+Win\\s+Bridge|Gemini\\s+Win\\s+Bridge/i.test(m.innerText || '');
            }"""
        )
        return bool(val) if isinstance(val, bool) else True
    except Exception:
        return True


async def _read_chat_context_text(page: Page) -> str:
    """Read visible user queries and earlier responses on *page* without navigating (safe on FakePage)."""
    try:
        val = await page.evaluate(
            """() => {
                const nodes = document.querySelectorAll('user-query, model-response, message-content, model-response-content');
                if (!nodes.length) return '';
                return Array.from(nodes).slice(-6).map(n => n.innerText || '').join('\\n').slice(-4000);
            }"""
        )
        return val.strip() if isinstance(val, str) else ""
    except Exception:
        return ""


async def _wait_idle_before_send(page: Page, timeout_s: float = 45.0) -> bool:
    """Ensure the chat is not currently generating before appending a follow-up message."""
    global _LAST_STUCK_RELOAD_AT
    deadline = time.monotonic() + timeout_s
    stable_idle = 0
    stuck_ticks = 0
    prev_stuck_len = -1
    while time.monotonic() < deadline:
        if not await _is_generating(page):
            stable_idle += 1
            stuck_ticks = 0
            if stable_idle >= 3:
                return True
        else:
            stable_idle = 0
            try:
                stuck_info = await page.evaluate(
                    """() => {
                        const mrs = document.querySelectorAll('model-response');
                        if (!mrs.length) return null;
                        const last = mrs[mrs.length - 1];
                        const uqs = document.querySelectorAll('user-query');
                        if (uqs.length) {
                            const lastUq = uqs[uqs.length - 1];
                            if (!(lastUq.compareDocumentPosition(last) & Node.DOCUMENT_POSITION_FOLLOWING)) {
                                return { stuck: false, len: 0 };
                            }
                        }
                        if (!last.querySelector('.response-footer.complete')) {
                            return { stuck: false, len: (last.innerText || '').length };
                        }
                        const activeSel = 'mat-progress-spinner, thinking-dots-animation, .thinking-indicator, [aria-label*="Thinking"], [aria-label*="思考"], model-thoughts, [class*="thinking"], [class*="loading"], [class*="pending"]';
                        for (const el of last.querySelectorAll(activeSel)) {
                            const r = el.getBoundingClientRect();
                            const st = window.getComputedStyle(el);
                            if (r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden') {
                                return { stuck: false, len: (last.innerText || '').length };
                            }
                        }
                        return { stuck: true, len: (last.innerText || '').length };
                    }"""
                )
            except Exception:
                stuck_info = None
            is_stuck = isinstance(stuck_info, dict) and bool(stuck_info.get("stuck"))
            cur_len = int(stuck_info.get("len") or 0) if isinstance(stuck_info, dict) else -1
            if is_stuck and cur_len == prev_stuck_len:
                stuck_ticks += 1
            else:
                stuck_ticks = 1 if is_stuck else 0
                prev_stuck_len = cur_len
            now_m = time.monotonic()
            can_reload = (
                stuck_ticks >= _STUCK_COMPLETE_CONFIRM_TICKS
                and (_LAST_STUCK_RELOAD_AT == 0.0 or (now_m - _LAST_STUCK_RELOAD_AT) >= _STUCK_RELOAD_COOLDOWN_S)
            )
            if can_reload:
                try:
                    await _safe_reload(page, timeout_ms=25000)
                    _LAST_STUCK_RELOAD_AT = time.monotonic()
                    await asyncio.sleep(1.5)
                except Exception:
                    pass
                return not await _is_generating(page)
        await asyncio.sleep(1.0)
    return not await _is_generating(page)


async def _chat_explicitly_has_gwb_connector_in_dom(page: Page) -> bool:
    """Return True only when real page DOM explicitly contains a prior @Gemini Win Bridge mention chip."""
    ok_eval, val = await _safe_eval(
        page,
        """() => {
            if (document.querySelector('deep-research-immersive-panel')) return false;
            const m = document.querySelector('main') || document.body;
            if (!m) return false;
            if (!m.querySelector('user-query, model-response, message-content')) return false;
            const chips = Array.from(m.querySelectorAll(
                '[data-at-mention-chip="true"], .query-mention-chip, .inline-chip, [data-mention-tool-name], [data-chip-raw-text]'
            ));
            return chips.some(c => /Gemini Win Bridge|custom_mcp__/i.test(
                (c.innerText || '') + ' ' +
                (c.getAttribute('data-mention-tool-name') || '') + ' ' +
                (c.getAttribute('data-chip-raw-text') || '')
            ));
        }""",
    )
    return bool(ok_eval and val is True)


async def _activate_mcp_connector(page: Page, box: Any) -> bool:
    """Clear draft, type @ -> Gemini Win, click connector item, and verify inline chip DOM without rAF deadlock."""
    if await _box_has_valid_mcp_chip(box):
        if await _strip_draft_preserving_single_mcp_chip(page, box):
            return True

    panel_sel = (
        '.at-mentions-v2-panel, [class*="at-mention"], '
        '.cdk-overlay-pane mat-option, .cdk-overlay-pane [role="listbox"], '
        '.cdk-overlay-pane [role="menu"]'
    )
    option_sel = (
        'button.at-mentions-v2-item, .at-mentions-v2-panel [role="menuitem"], '
        '.cdk-overlay-pane [role="menuitem"], mat-option, [role="option"], '
        '.cdk-overlay-pane button, .cdk-overlay-pane [role="listitem"]'
    )
    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            await _safe_focus_and_clear_editor(page, box, force_select_all=True, preserve_mcp_chip=False)
            await asyncio.sleep(0.1)
            if attempt >= 1:
                await _safe_eval(
                    box,
                    """(el) => {
                        if (!el) return false;
                        if (typeof el.focus === 'function') el.focus();
                        try {
                            const target = el.querySelector('p') || el;
                            const sel = window.getSelection();
                            const range = document.createRange();
                            range.selectNodeContents(target);
                            range.collapse(false);
                            if (sel) {
                                sel.removeAllRanges();
                                sel.addRange(range);
                            }
                        } catch (_e) {}
                        return true;
                    }""",
                )
            if attempt == 2:
                await page.keyboard.insert_text("@")
                await _safe_eval(
                    box,
                    """(el) => {
                        if (!el) return false;
                        try {
                            el.dispatchEvent(new InputEvent('input', { bubbles: true, data: '@', inputType: 'insertText' }));
                        } catch (_e) {
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                        }
                        return true;
                    }""",
                )
            else:
                await page.keyboard.type("@", delay=35)
            try:
                await page.locator(panel_sel).first.wait_for(state="visible", timeout=2200)
            except Exception:
                ok_panel, panel_present = await _safe_eval(
                    page,
                    f"() => Boolean(document.querySelector({json.dumps(panel_sel)}))",
                )
                if not (ok_panel and panel_present is True):
                    raise
            await page.keyboard.type("Gemini Win", delay=25)
            await asyncio.sleep(0.25)
            opt = page.locator(option_sel).filter(has_text=MCP_CONNECTOR_NAME).first
            try:
                await opt.wait_for(state="visible", timeout=1800)
            except Exception:
                ok_opt, opt_info = await _safe_eval(
                    opt,
                    """(el) => {
                        if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) return false;
                        const st = window.getComputedStyle(el);
                        if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                        const r = el.getBoundingClientRect();
                        return Boolean(r && r.width > 0 && r.height > 0);
                    }""",
                )
                if not (ok_opt and opt_info is True):
                    raise
            aria_dis = await _safe_get_attr(opt, "aria-disabled", timeout_ms=800)
            if str(aria_dis or "").lower() == "true":
                try:
                    await page.keyboard.press("Escape")
                    await _safe_focus_and_clear_editor(page, box, force_select_all=True, preserve_mcp_chip=False)
                except Exception:
                    pass
                raise ToolError(
                    "Gemini Win Bridge 连接器在 Gemini 端处于未连接或当前模型禁用状态（aria-disabled=true）；"
                    "请打开 https://gemini.google.com/customize/connectors 点击 Gemini Win Bridge -> Connect 重新连接"
                    "（若当前模型为 Neon 请切换为 Carbon/Auto）。"
                )
            await _safe_click_no_raf_hang(opt, page=page, timeout_ms=2000)
            await asyncio.sleep(0.3)

            has_html_probe = callable(getattr(box, "inner_html", None)) or callable(getattr(box, "evaluate", None))
            chip_ok = await _box_has_valid_mcp_chip(box) if has_html_probe else True
            if has_html_probe and not chip_ok:
                for _ in range(3):
                    await asyncio.sleep(0.2)
                    if await _box_has_valid_mcp_chip(box):
                        chip_ok = True
                        break
            if chip_ok:
                readable, cur_txt = await _read_editor_text(box)
                if readable:
                    if cur_txt and not cur_txt[-1].isspace():
                        await page.keyboard.insert_text(" ")
                else:
                    await page.keyboard.insert_text(" ")
                return True
        except (_AccountRiskError, ToolError):
            raise
        except Exception:
            pass

        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        try:
            await _safe_focus_and_clear_editor(page, box, force_select_all=True, preserve_mcp_chip=False)
        except (_AccountRiskError, ToolError):
            raise
        except Exception:
            pass
        if attempt + 1 < max_attempts:
            await asyncio.sleep(0.5)
    return False


async def _is_existing_task_chat(page: Page, *, wait_s: float = 0.0) -> bool:
    """Return True if *page* is already inside an active Task (remy) chat thread."""
    url = getattr(page, "url", None)
    if not isinstance(url, str) or not _extract_chat_id(url):
        return False
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            remy_cnt = await page.locator("chat-window.is-remy-mode").count()
            if remy_cnt > 0:
                return True
        except Exception:
            pass
        try:
            state = await page.evaluate(
                """() => ({
                    isRemy: Boolean(document.querySelector('chat-window.is-remy-mode')),
                    hasWindow: Boolean(document.querySelector('chat-window')),
                    hasMsgs: Boolean(document.querySelector('model-response, user-query'))
                })"""
            )
            if isinstance(state, dict):
                if state.get("isRemy"):
                    return True
                if state.get("hasWindow") and state.get("hasMsgs"):
                    return False
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.25)


async def _require_task_mode(page: Page, *, select: bool) -> None:
    """Only a selected, visible Task tab (or active is-remy-mode Task chat) authorizes sending."""
    if await _is_existing_task_chat(page, wait_s=3.0 if select else 0.0):
        return
    try:
        label = re.compile(r"^(?:任务|任務|Tasks?)$", re.I)
        tab = page.get_by_role("tab", name=label).or_(
            page.get_by_role("button", name=label).and_(page.locator("[aria-pressed]"))
        )
        try:
            await tab.wait_for(state="visible", timeout=12000 if select else 1500)
        except Exception:
            ok_tab, tab_usable = await _safe_eval(
                tab,
                """(el) => {
                    if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) return false;
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return Boolean(r && r.width >= 4 && r.height >= 4);
                }""",
            )
            if not (ok_tab and tab_usable is True):
                raise
        marker = (
            "aria-pressed"
            if await _safe_get_attr(tab, "aria-pressed", timeout_ms=1500) is not None
            else "aria-selected"
        )
        if select and await _safe_get_attr(tab, marker, timeout_ms=1500) != "true":
            await _safe_click_no_raf_hang(tab, page=page, timeout_ms=2500)
        for _ in range(15 if select else 1):
            if await _safe_get_attr(tab, marker, timeout_ms=1200) == "true":
                vis = False
                try:
                    vis = bool(await tab.is_visible())
                except Exception:
                    vis = False
                if not vis:
                    ok_vis, dom_vis = await _safe_eval(
                        tab,
                        """(el) => {
                            if (!el || (typeof el.isConnected === 'boolean' && !el.isConnected)) return false;
                            const st = window.getComputedStyle(el);
                            if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                            const r = el.getBoundingClientRect();
                            return Boolean(r && r.width >= 4 && r.height >= 4);
                        }""",
                    )
                    vis = bool(ok_vis and dom_vis is True)
                if vis:
                    return
            await asyncio.sleep(0.1)
    except _AccountRiskError:
        raise
    except Exception as exc:
        raise ToolError("Gemini Task tab unavailable. New chat blocked.") from exc
    raise ToolError("Gemini Task mode unconfirmed. New chat blocked.")


def _normalize_ws(raw: str) -> str:
    return " ".join((raw or "").split()).strip()


def _prompt_fingerprints(prompt: str) -> tuple[str, ...]:
    norm = _normalize_ws(prompt)
    if not norm:
        return ()
    if len(norm) <= 48:
        return (norm,)
    return (norm[:36], norm[-36:])


async def _snapshot_user_queries(page: Page) -> dict[str, Any]:
    """Capture user-query count and latest normalized text fingerprint before clicking Send."""
    ok_eval, info = await _safe_eval(
        page,
        """() => {
            const uqs = document.querySelectorAll('user-query');
            const cnt = uqs.length;
            const lastRaw = cnt > 0 ? String(uqs[cnt - 1].innerText || uqs[cnt - 1].textContent || '') : '';
            const norm = lastRaw.replace(/\\s+/g, ' ').trim();
            return {
                supported: true,
                count: cnt,
                lastNorm: norm.length <= 400 ? norm : (norm.slice(0, 180) + ' ... ' + norm.slice(-180)),
                tail: norm.slice(-120),
                head: norm.slice(0, 120),
                fullLen: norm.length
            };
        }""",
    )
    if ok_eval and isinstance(info, dict) and info.get("supported") is True:
        return {
            "supported": True,
            "count": int(info.get("count") or 0),
            "lastNorm": str(info.get("lastNorm") or ""),
            "tail": str(info.get("tail") or ""),
            "head": str(info.get("head") or ""),
            "fullLen": int(info.get("fullLen") or 0),
        }
    if hasattr(page, "locator"):
        try:
            uq_loc = page.locator("user-query")
            cnt_fn = getattr(uq_loc, "count", None)
            if callable(cnt_fn):
                res = cnt_fn()
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    cnt = await res
                    if isinstance(cnt, int):
                        last_txt = ""
                        if cnt > 0 and callable(getattr(uq_loc, "nth", None)):
                            last_node = uq_loc.nth(cnt - 1)
                            it_fn = getattr(last_node, "inner_text", None)
                            if callable(it_fn):
                                try:
                                    it_res = it_fn(timeout=800)
                                except TypeError:
                                    it_res = it_fn()
                                if asyncio.iscoroutine(it_res) or hasattr(it_res, "__await__"):
                                    raw_it = await it_res
                                    if isinstance(raw_it, str):
                                        last_txt = _normalize_ws(raw_it)
                        return {
                            "supported": True,
                            "count": cnt,
                            "lastNorm": last_txt,
                            "tail": last_txt[-120:],
                            "head": last_txt[:120],
                            "fullLen": len(last_txt),
                        }
        except Exception:
            pass
    return {"supported": False, "count": 0, "lastNorm": "", "tail": "", "head": "", "fullLen": 0}


async def _is_prompt_already_submitted(
    page: Page,
    pre_snap: dict[str, Any],
    prompt_fps: tuple[str, ...],
) -> bool:
    """Return True if *page* already started generating or appended a user-query matching this turn's prompt."""
    if await _is_generating(page):
        return True
    cur_snap = await _snapshot_user_queries(page)
    if not cur_snap.get("supported") or not pre_snap.get("supported"):
        return False
    if int(cur_snap["count"]) > int(pre_snap["count"]):
        return True
    if int(cur_snap["count"]) > 0 and prompt_fps:
        changed_last = (
            cur_snap["tail"] != pre_snap["tail"]
            or cur_snap["head"] != pre_snap["head"]
            or cur_snap["fullLen"] != pre_snap["fullLen"]
        )
        hay = f"{cur_snap['head']} {cur_snap['lastNorm']} {cur_snap['tail']}"
        if changed_last and any(fp in hay for fp in prompt_fps):
            return True
    return False


async def _editor_still_holds_unsent_prompt(box: Any, prompt_fps: tuple[str, ...]) -> bool:
    if not prompt_fps:
        return False
    readable, cur_txt = await _read_editor_text(box)
    if not readable:
        return False
    norm = _normalize_ws(_strip_mcp_chip_tokens(cur_txt))
    if not norm:
        return False
    return any(fp in norm for fp in prompt_fps)


async def _send_prompt_on_page(
    page: Page, prompt: str, files: list[str] | None, *, enable_mcp: bool = True,
    require_mcp_chip: bool = False, new_chat: bool = False, task_mode: bool | None = None,
) -> tuple[int, str]:
    global _LAST_SEND_COMPLETED_PERF_TS
    _LAST_SEND_COMPLETED_PERF_TS = 0.0
    _LAST_SEND_STAGE_TIMINGS.update(
        {
            "input_locate_ms": 0.0,
            "mcp_activate_ms": 0.0,
            "send_click_ms": 0.0,
            "response_wait_ms": 0.0,
        }
    )

    if hasattr(page, "bring_to_front"):
        try:
            await page.bring_to_front()
        except Exception:
            pass
    _raise_if_issue(await _page_state_issue(page))
    require_task = (new_chat or not _extract_chat_id(page.url)) if task_mode is None else bool(task_mode)
    if require_task:
        # Defense 1 (entry): verify/select Task mode before touching input or files.
        await _require_task_mode(page, select=True)
    prev_count, prev_text = await _extract_last_response(page)

    if files:
        file_input = page.locator('input[type="file"]').first
        await file_input.set_input_files(files, timeout=15000)
        await asyncio.sleep(1.0)

    t_loc0 = time.perf_counter()
    try:
        box = await _locate_editor_box(page, timeout_ms=1200)
    finally:
        _LAST_SEND_STAGE_TIMINGS["input_locate_ms"] = round((time.perf_counter() - t_loc0) * 1000.0, 2)
    if box is None:
        raise ToolError("未在 Gemini 页面找到输入框，可能未登录或前端改版；请先运行 Action=inspect 检查。")

    if enable_mcp:
        t_mcp0 = time.perf_counter()
        try:
            activated = await _activate_mcp_connector(page, box)
            if activated:
                stripped = re.sub(r"^\s*@Gemini\s+Win\s+Bridge[\s:：,，]*", "", prompt, flags=re.I)
                prompt = stripped if stripped.strip() else "继续"
                # Ensure zero residual draft text exists beyond the single activated MCP chip.
                if await _box_has_valid_mcp_chip(box):
                    await _strip_draft_preserving_single_mcp_chip(page, box)
            else:
                logging.getLogger(__name__).warning(
                    "MCP connector %r not activated in @ menu; prompt sent without host tool chip binding",
                    MCP_CONNECTOR_NAME,
                )
                # Root-cause #2 fix: forcibly clear any stale draft (e.g. 102,391 chars) and assert length == 0.
                await _safe_focus_and_clear_editor(page, box, force_select_all=False, preserve_mcp_chip=False)
                if require_mcp_chip:
                    raise ToolError(
                        f"未能激活 @{MCP_CONNECTOR_NAME} 扩展标签 (mcp_chip_missing)，已中止裸发以保留信箱重试"
                    )
        finally:
            _LAST_SEND_STAGE_TIMINGS["mcp_activate_ms"] = round((time.perf_counter() - t_mcp0) * 1000.0, 2)
    else:
        await _safe_focus_and_clear_editor(page, box, force_select_all=False, preserve_mcp_chip=False)

    if require_task:
        # Defense 2 (pre_input): verify Task mode is still active immediately before inserting prompt text.
        await _require_task_mode(page, select=False)

    pre_uq_snap = await _snapshot_user_queries(page)
    prompt_fps = _prompt_fingerprints(prompt)
    await page.keyboard.insert_text(prompt)
    await asyncio.sleep(0.25)

    t_send0 = time.perf_counter()
    try:
        send_btn = None
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            cand = await _locate_enabled_send_button(page, timeout_ms=250)
            if cand is not None:
                send_btn = cand
                break
            await asyncio.sleep(0.2)

        if require_task:
            # Defense 3 (pre_send): verify Task mode is still active immediately before triggering Send.
            await _require_task_mode(page, select=False)

        click_err: Exception | None = None
        if send_btn is not None:
            try:
                await _safe_click_no_raf_hang(send_btn, page=page, timeout_ms=2500)
            except _AccountRiskError:
                raise
            except Exception as exc:
                click_err = exc
        else:
            await page.keyboard.press("Enter")

        # Post-send verification, anti-duplicate submission guard, button relocation & Enter fallback.
        can_verify_dom = bool(pre_uq_snap.get("supported")) or callable(getattr(box, "evaluate", None))
        needs_followup_check = click_err is not None or (
            send_btn is not None
            and can_verify_dom
            and await _editor_still_holds_unsent_prompt(box, prompt_fps)
        )
        if needs_followup_check:
            await asyncio.sleep(0.25)
            if await _is_prompt_already_submitted(page, pre_uq_snap, prompt_fps):
                click_err = None
            elif click_err is not None or await _editor_still_holds_unsent_prompt(box, prompt_fps):
                _raise_if_issue(await _page_state_issue(page))
                if require_task:
                    await _require_task_mode(page, select=False)
                relocated_ok = False
                fresh_btn = await _locate_enabled_send_button(page, timeout_ms=400)
                if fresh_btn is not None and not await _is_prompt_already_submitted(page, pre_uq_snap, prompt_fps):
                    try:
                        await _safe_click_no_raf_hang(fresh_btn, page=page, timeout_ms=2000)
                        await asyncio.sleep(0.25)
                        relocated_ok = (
                            await _is_prompt_already_submitted(page, pre_uq_snap, prompt_fps)
                            or not await _editor_still_holds_unsent_prompt(box, prompt_fps)
                        )
                        if relocated_ok:
                            click_err = None
                    except _AccountRiskError:
                        raise
                    except Exception as exc2:
                        if click_err is None:
                            click_err = exc2

                if not relocated_ok and not await _is_prompt_already_submitted(page, pre_uq_snap, prompt_fps):
                    if click_err is not None or await _editor_still_holds_unsent_prompt(box, prompt_fps):
                        _raise_if_issue(await _page_state_issue(page))
                        if require_task:
                            await _require_task_mode(page, select=False)
                        await _safe_focus_no_raf_hang(box, page=page, timeout_ms=1500)
                        await page.keyboard.press("Enter")
                        click_err = None

        if click_err is not None:
            raise click_err
    finally:
        _LAST_SEND_STAGE_TIMINGS["send_click_ms"] = round((time.perf_counter() - t_send0) * 1000.0, 2)

    _LAST_SEND_COMPLETED_PERF_TS = time.perf_counter()
    return prev_count, prev_text


async def _wait_response_stable(
    page: Page, prev_count: int, prev_text: str, timeout_s: int
) -> str:
    t_wait0 = time.perf_counter()
    deadline = time.monotonic() + timeout_s
    last_text = ""
    stable_ticks = 0

    try:
        while time.monotonic() < deadline:
            _raise_if_issue(await _page_state_issue(page))
            count, cur_text = await _extract_last_response(page)
            generating = await _is_generating(page)

            changed = bool(cur_text) and (count > prev_count or cur_text != prev_text)
            if changed:
                if cur_text == last_text and not generating:
                    stable_ticks += 1
                    if stable_ticks >= 3:
                        return cur_text
                else:
                    last_text = cur_text
                    stable_ticks = 0
            await asyncio.sleep(1.0)

        if last_text:
            return f"{last_text}\n\n[timeout after {timeout_s}s]"
        raise ToolError(f"等待 Gemini 网页回复超时 ({timeout_s}s)")
    finally:
        _LAST_SEND_STAGE_TIMINGS["response_wait_ms"] = round((time.perf_counter() - t_wait0) * 1000.0, 2)


async def _wait_chat_id(page: Page, timeout_s: float = 4.0) -> str | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        cid = _extract_chat_id(page.url)
        if cid:
            return cid
        await asyncio.sleep(0.3)
    return _extract_chat_id(page.url)


def _is_page_closed(page: Any) -> bool:
    if getattr(page, "closed", False) is True:
        return True
    fn = getattr(page, "is_closed", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return True
    return False


async def _rank_gemini_pages(browser: Any) -> list[Page]:
    pages = [pg for pg in browser_tools._all_pages(browser) if not _is_page_closed(pg)]
    gemini_pages = [pg for pg in pages if "gemini.google.com" in (pg.url or "").lower()]
    if len(gemini_pages) <= 1:
        return gemini_pages
    scored: list[tuple[int, int, Page]] = []
    for idx, pg in enumerate(gemini_pages):
        visible = False
        try:
            visible = bool(await pg.evaluate("() => document.visibilityState === 'visible'"))
        except Exception:
            visible = False
        scored.append((1 if visible else 0, idx, pg))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]


async def _get_or_create_primary_page(
    browser: Any, chat_id: str | None = None, *, cdp_port: int | None = None
) -> Page:
    pages = [pg for pg in browser_tools._all_pages(browser) if not _is_page_closed(pg)]
    gemini_pages = await _rank_gemini_pages(browser)
    has_driver_busy = False
    for pg in pages:
        if await _is_driver_busy_page(pg):
            has_driver_busy = True
    if chat_id:
        for pg in gemini_pages:
            if not await _is_driver_busy_page(pg) and _extract_chat_id(pg.url) == chat_id:
                return pg
    for pg in gemini_pages:
        if not await _is_driver_busy_page(pg) and not await _is_page_busy_streaming(pg):
            return pg
    for pg in pages:
        if pg not in gemini_pages and _is_reusable_blank_url(getattr(pg, "url", "")) and not await _is_driver_busy_page(pg):
            return pg
    if has_driver_busy:
        port_label = cdp_port if cdp_port is not None else 9222
        raise ToolError(f"{port_label} Edge 唯一工作标签页正被外部脚本占用（driver_busy），已礼让跳过。")
    contexts = getattr(browser, "contexts", None)
    if contexts:
        return await contexts[0].new_page()
    if hasattr(browser, "new_context"):
        ctx = await browser.new_context()
        return await ctx.new_page()
    return gemini_pages[0] if gemini_pages else pages[0]


async def _is_driver_busy_page(page: Page) -> bool:
    if getattr(page, "_gwb_driver_busy", False) is True:
        return True
    try:
        val = await page.evaluate("() => String(window.name || '')")
    except Exception:
        return False
    if not isinstance(val, str):
        return False
    if val == _DRIVER_BUSY_TAB_NAME:
        return True
    prefix = _DRIVER_BUSY_TAB_NAME + ":"
    if val.startswith(prefix):
        try:
            exp_ms = int(val[len(prefix) :])
            return exp_ms > int(time.time() * 1000)
        except ValueError:
            return False
    return False


async def _is_gwb_worker_page(page: Page) -> bool:
    if await _is_driver_busy_page(page):
        return False
    if getattr(page, "_gwb_worker_tab", False) is True:
        return True
    try:
        val = await page.evaluate("() => String(window.name || '')")
    except Exception:
        return False
    if not isinstance(val, str):
        return False
    # Expired driver-busy lease automatically reverts to a reusable worker tab.
    return val == _WORKER_TAB_NAME or val.startswith(_DRIVER_BUSY_TAB_NAME + ":")


async def _mark_gwb_worker_page(page: Page) -> None:
    try:
        setattr(page, "_gwb_worker_tab", True)
        setattr(page, "_gwb_driver_busy", False)
    except Exception:
        pass
    try:
        await page.evaluate("() => { window.name = '__gwb_worker_tab__'; }")
    except Exception:
        pass


async def _get_or_create_gwb_worker_page(browser: Any) -> Page | None:
    """Hard-cap 9222 Edge to 1 shared worker tab; reuse existing worker tab even if cloud chat is generating."""
    pages = [pg for pg in browser_tools._all_pages(browser) if not _is_page_closed(pg)]
    chosen: Page | None = None
    has_driver_busy = False
    for pg in pages:
        if await _is_driver_busy_page(pg):
            has_driver_busy = True
            continue
        if await _is_gwb_worker_page(pg):
            chosen = pg
            break
    if chosen is None:
        for pg in await _rank_gemini_pages(browser):
            if not await _is_driver_busy_page(pg) and not await _is_page_busy_streaming(pg):
                chosen = pg
                await _mark_gwb_worker_page(chosen)
                break
    if chosen is None:
        for pg in pages:
            if _is_reusable_blank_url(getattr(pg, "url", "")) and not await _is_driver_busy_page(pg):
                chosen = pg
                await _mark_gwb_worker_page(chosen)
                break
    if chosen is None:
        if has_driver_busy:
            return None
        contexts = getattr(browser, "contexts", None)
        if contexts:
            chosen = await contexts[0].new_page()
            await _mark_gwb_worker_page(chosen)
        else:
            chosen = await _get_or_create_primary_page(browser)
    await _close_extra_tabs(browser, chosen)
    return chosen


async def _switch_chat_spa(page: Page, chat_id: str | None) -> None:
    """Switch chats inside the current Gemini SPA tab via clicks, falling back to goto only when needed."""
    url = getattr(page, "url", "") or ""
    base_url = resolve_chat_app_base_url(chat_id, url, GEMINI_APP_URL)
    cur_base = _app_base_url(url, "")
    dest = f"{base_url}/{chat_id}" if chat_id else base_url
    if "gemini.google.com" not in url.lower() or (
        chat_id and cur_base and cur_base.lower() != base_url.lower()
    ):
        await _safe_goto(page, dest, timeout_ms=25000)
        await _mark_gwb_worker_page(page)
        return
    if chat_id:
        if _extract_chat_id(url) == chat_id:
            return
        switched = False
        try:
            await _ensure_sidebar_open(page)
            link = page.locator(f'a[href*="/app/{chat_id}"], [href*="/app/{chat_id}"]').first
            try:
                await link.click(timeout=2000)
            except Exception:
                await page.evaluate(
                    """(cid) => {
                        const els = Array.from(document.querySelectorAll('a[href*="/app/"], [href*="/app/"]'));
                        const hit = els.find(el => (el.getAttribute('href') || '').includes('/app/' + cid));
                        if (!hit) return false;
                        hit.scrollIntoView({block: 'center'});
                        hit.click();
                        return true;
                    }""",
                    chat_id,
                )
            for _ in range(10):
                await asyncio.sleep(0.3)
                if _extract_chat_id(getattr(page, "url", "") or "") == chat_id:
                    switched = True
                    break
        except Exception:
            switched = False
        if not switched:
            await _safe_goto(page, dest, timeout_ms=25000)
            await _mark_gwb_worker_page(page)
        return
    if not _extract_chat_id(url):
        return
    switched = False
    try:
        btn = page.locator(
            'a[href="/app"], a[href$="/app"], [data-test-id="new-chat-button"], '
            'button[aria-label*="New chat"], button[aria-label*="新对话"]'
        ).first
        await btn.click(timeout=2000)
        for _ in range(6):
            await asyncio.sleep(0.3)
            if not _extract_chat_id(getattr(page, "url", "") or ""):
                switched = True
                break
    except Exception:
        switched = False
    if not switched:
        await _safe_goto(page, base_url, timeout_ms=25000)
        await _mark_gwb_worker_page(page)


async def _close_extra_tabs(browser: Any, keep_page: Page) -> int:
    closed = 0
    for pg in list(browser_tools._all_pages(browser)):
        if pg is keep_page or _is_page_closed(pg):
            continue
        if not _is_gwb_managed_tab_url(getattr(pg, "url", "")):
            continue
        if await _is_driver_busy_page(pg):
            continue
        if not await _is_gwb_worker_page(pg) and await _is_page_busy_streaming(pg):
            continue
        try:
            await pg.close()
            closed += 1
        except Exception:
            pass
    return closed


async def _ensure_sidebar_open(page: Page) -> None:
    if not hasattr(page, "locator"):
        return
    sample = page.locator('a[href*="/app/"]').first
    try:
        if await sample.is_visible(timeout=200):
            return
    except Exception:
        pass
    btn = await _find_first_visible(page, _SIDEBAR_OPEN_SELECTORS, timeout_ms=300)
    if btn is not None:
        try:
            aria = (await btn.get_attribute("aria-label") or "").lower()
            txt = (await btn.inner_text(timeout=300) or "").lower()
            if "全部" in aria or "全部" in txt or "toggle all" in aria:
                return
        except Exception:
            pass
        try:
            await btn.click(timeout=2000)
            await asyncio.sleep(0.4)
        except Exception:
            pass


async def _open_chat_menu(page: Page, chat_id: str) -> tuple[Any, str] | None:
    await _ensure_sidebar_open(page)
    conv = page.locator(f'a[href*="/app/{chat_id}"]').first
    try:
        if not await conv.is_visible(timeout=2000):
            return None
    except Exception:
        return None
    try:
        base_title = (await conv.inner_text(timeout=2000)).strip()
    except Exception:
        base_title = ""
    item = page.locator("gem-nav-list-item").filter(has=conv).first
    try:
        if await item.count() == 0:
            item = page.locator('[data-test-id="conversation"]').filter(has=conv).first
        more_btn = item.locator('button[aria-label*="More options"], button').last
        try:
            await more_btn.click(force=True, timeout=3000)
        except Exception:
            await more_btn.evaluate("el => el.click()")
        await asyncio.sleep(0.4)
        return conv, base_title
    except Exception:
        return None


async def _rename_chat_title(page: Page, chat_id: str, title_fn: Any) -> str | None:
    opened = await _open_chat_menu(page, chat_id)
    if opened is None:
        return None
    _, base_title = opened
    new_title = title_fn(base_title)
    if new_title == base_title.strip():
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        return new_title
    try:
        rename_btn = await _find_first_visible(page, _RENAME_MENU_SELECTORS, timeout_ms=1500)
        if rename_btn is None:
            await page.keyboard.press("Escape")
            return None
        await rename_btn.click(timeout=3000)
        await asyncio.sleep(0.4)
        inp = await _find_first_visible(
            page,
            (
                'input[aria-label*="Rename"]',
                'input[aria-label*="重命名"]',
                '.cdk-overlay-pane input[type="text"]',
                '[role="dialog"] input',
                'mat-dialog-container input',
                'input[type="text"]',
            ),
            timeout_ms=2000,
        )
        if inp is not None:
            await inp.click(timeout=2000)
            await inp.fill(new_title, timeout=2000)
            await asyncio.sleep(0.2)
            save_btn = await _find_first_visible(
                page,
                (
                    '.cdk-overlay-pane button:has-text("Rename")',
                    '.cdk-overlay-pane button:has-text("Save")',
                    '.cdk-overlay-pane button:has-text("重命名")',
                    '.cdk-overlay-pane button:has-text("保存")',
                    *_CONFIRM_RENAME_SELECTORS,
                ),
                timeout_ms=1500,
            )
            if save_btn is not None:
                await save_btn.click(timeout=2000)
            else:
                await page.keyboard.press("Enter")
            await asyncio.sleep(0.6)
            return new_title
    except Exception:
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
    return None


async def _rename_chat_in_sidebar(
    page: Page, chat_id: str, parent_session: str, role: str
) -> str | None:
    return await _rename_chat_title(
        page, chat_id, lambda base: _format_child_title(base, parent_session, role)
    )


async def _ensure_main_chat_prefix(page: Page, chat_id: str) -> str | None:
    return await _rename_chat_title(page, chat_id, _format_main_title)


async def _delete_chat_in_sidebar(page: Page, chat_id: str) -> bool:
    opened = await _open_chat_menu(page, chat_id)
    if opened is None:
        return False
    conv, _ = opened
    try:
        del_btn = await _find_first_visible(page, _DELETE_MENU_SELECTORS, timeout_ms=1500)
        if del_btn is None:
            await page.keyboard.press("Escape")
            return False
        await del_btn.click(timeout=3000)
        await asyncio.sleep(0.4)
        confirm = await _find_first_visible(page, _CONFIRM_DELETE_SELECTORS, timeout_ms=2000)
        if confirm is None:
            await page.keyboard.press("Escape")
            return False
        await confirm.click(timeout=3000)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if await page.locator(f'a[href*="/app/{chat_id}"]').count() == 0:
                return True
            await asyncio.sleep(0.25)
        return await page.locator(f'a[href*="/app/{chat_id}"]').count() == 0
    except Exception:
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        return False


async def _read_sidebar_chats_raw(page: Page, limit: int = 30) -> list[dict[str, str]]:
    try:
        items = await page.evaluate(
            f"""() => Array.from(document.querySelectorAll('a[href*="/app/"]')).slice(0, {limit}).map(a => ({{
                title: (a.innerText || '').trim().replace(/\\s+/g, ' '),
                href: a.getAttribute('href') || ''
            }}))"""
        )
    except Exception:
        return []
    base_url = _app_base_url(getattr(page, "url", ""), GEMINI_APP_URL)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items or []:
        cid = _extract_chat_id(item.get("href", ""))
        title = (item.get("title") or "").strip()
        if not cid or not title or cid in seen:
            continue
        seen.add(cid)
        out.append({"chatId": cid, "title": title, "url": f"{base_url}/{cid}"})
    return out


async def _read_sidebar_chats(page: Page, limit: int = 30) -> list[dict[str, str]]:
    await _ensure_sidebar_open(page)
    return await _read_sidebar_chats_raw(page, limit=limit)


_ORIG_READ_SIDEBAR_CHATS = _read_sidebar_chats


async def _wait_sidebar_chats(
    page: Page, *, limit: int = 12, timeout_s: float = 30.0, poll_s: float = 0.6
) -> list[dict[str, str]]:
    # Try opening the sidebar at most once; never spam-click toggles inside the poll loop.
    if _read_sidebar_chats is _ORIG_READ_SIDEBAR_CHATS:
        await _ensure_sidebar_open(page)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _read_sidebar_chats is _ORIG_READ_SIDEBAR_CHATS:
            chats = await _read_sidebar_chats_raw(page, limit=limit)
        else:
            chats = await _read_sidebar_chats(page, limit=limit)
        if chats:
            return chats
        await asyncio.sleep(poll_s)
    return []


async def _wait_last_response_text(
    page: Page,
    *,
    previous_text: str = "",
    timeout_s: float = 12.0,
    poll_s: float = 0.5,
    same_grace_s: float = 2.0,
) -> str:
    prev_norm = (previous_text or "").strip()
    start = time.monotonic()
    deadline = start + timeout_s
    grace_deadline = start + min(same_grace_s, timeout_s)
    polls = 0
    last_seen: tuple[int, str] | None = None
    while time.monotonic() < deadline:
        cnt, txt = await _extract_last_response(page)
        cur_norm = (txt or "").strip()
        if cur_norm and (
            not prev_norm or cur_norm != prev_norm or polls >= 3 or time.monotonic() >= grace_deadline
        ):
            sig = (cnt, cur_norm)
            if sig == last_seen:
                return txt
            last_seen = sig
        else:
            last_seen = None
        polls += 1
        await asyncio.sleep(poll_s)
    return last_seen[1] if last_seen else ""


async def _handle_inspect(
    cdp_url: str, launch_edge: bool, *, space_name: str | None = None
) -> list[dict]:
    if _use_ego_backend(cdp_url):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_inspect(_resolve_space_name(space_name))
    cdp_url = _resolve_agent_cdp_url(cdp_url)
    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                pages = browser_tools._all_pages(browser)
                gemini_pages = [pg for pg in pages if "gemini.google.com" in (pg.url or "").lower()]
                if gemini_pages:
                    target = gemini_pages[0]
                else:
                    target = await _get_or_create_primary_page(browser)
                    await _safe_goto(target, GEMINI_APP_URL, timeout_ms=30000)
                    await asyncio.sleep(1.5)
                    pages = browser_tools._all_pages(browser)

                issue = await _page_state_issue(target)
                box = await _locate_editor_box(target, timeout_ms=800)
                send_btn = await _locate_enabled_send_button(target, timeout_ms=800)
                tab_lines = []
                for idx, pg in enumerate(pages):
                    try:
                        t_title = await pg.title()
                    except Exception:
                        t_title = ""
                    mark = " *" if pg is target else ""
                    tab_lines.append(f"[{idx}]{mark} {t_title or '(untitled)'} — {pg.url}")

                summary = [
                    f"Target URL: {target.url}",
                    f"Login/Risk check: {issue or 'OK'}",
                    f"Input box found: {box is not None}",
                    f"Send button found: {send_btn is not None}",
                    "",
                    f"All tabs ({len(pages)}):",
                    *tab_lines,
                ]
                b64 = await browser_tools._page_jpeg_b64(target)
                return [
                    text("\n".join(summary)),
                    {"type": "image", "data": b64, "mimeType": "image/jpeg"},
                ]
            finally:
                await browser.close()


async def _send_and_wait_with_self_heal(
    page: Page,
    prompt: str,
    files: list[str] | None,
    timeout_s: int,
    *,
    enable_mcp: bool = True,
    require_mcp_chip: bool = False,
    new_chat: bool = False,
    task_mode: bool | None = None,
) -> str:
    prev_count, prev_text = await _send_prompt_on_page(
        page,
        prompt,
        files,
        enable_mcp=enable_mcp,
        require_mcp_chip=require_mcp_chip,
        new_chat=new_chat,
        task_mode=task_mode,
    )
    try:
        return await _wait_response_stable(page, prev_count, prev_text, timeout_s)
    except _AccountRiskError:
        raise
    except ToolError:
        cur_id = _extract_chat_id(page.url)
        if cur_id:
            try:
                await _safe_reload(page, timeout_ms=25000)
                await asyncio.sleep(2.0)
                c2, t2 = await _extract_last_response(page)
                if t2 and (c2 > prev_count or t2 != prev_text):
                    return t2
            except Exception:
                pass
        raise


async def send_and_collect_on_chat(
    prompt: str,
    *,
    chat_id: str | None = None,
    parent_session: str = "GWB",
    role: str = "Agent",
    files: list[str] | None = None,
    timeout_s: int = 180,
    auto_rename: bool = True,
    delete_after: bool = False,
    enable_mcp: bool = True,
    require_mcp_chip: bool = False,
    task_mode: bool | None = None,
    mark_as_main: bool = False,
    close_extra_tabs: bool = False,
    cdp_url: str = "",
    launch_edge: bool = False,
    space_name: str | None = None,
) -> dict[str, Any]:
    """Single-tab send+collect (ego-browser by default; per-port CDP lock when CdpUrl is explicit)."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("prompt is required")
    if _use_ego_backend(cdp_url, chat_id=chat_id):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_send_and_collect_on_chat(
            prompt,
            chat_id=chat_id,
            parent_session=parent_session,
            role=role,
            files=files,
            timeout_s=timeout_s,
            auto_rename=auto_rename,
            delete_after=delete_after,
            enable_mcp=enable_mcp,
            require_mcp_chip=require_mcp_chip,
            task_mode=task_mode,
            mark_as_main=mark_as_main,
            close_extra_tabs=close_extra_tabs,
            space_name=_resolve_space_name(space_name),
        )
    cdp_url = _resolve_agent_cdp_url(cdp_url, chat_id=chat_id)
    effective_task_mode = _resolve_alpha_task_mode(
        cdp_url, new_chat=not chat_id, task_mode=task_mode
    )
    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                if not chat_id:
                    page = await _get_or_create_gwb_worker_page(browser)
                    if page is None:
                        raise ToolError(
                            f"{browser_tools._cdp_port(cdp_url)} Edge 唯一工作标签页正被外部脚本占用，请稍后重试。"
                        )
                else:
                    page = await _get_or_create_primary_page(browser, chat_id=chat_id)
                if close_extra_tabs:
                    await _close_extra_tabs(browser, page)
                if chat_id:
                    if _extract_chat_id(page.url) != chat_id:
                        await _switch_chat_spa(page, chat_id)
                        await asyncio.sleep(0.8)
                    if not await _wait_idle_before_send(page):
                        raise ToolError("Target Gemini chat is still generating after waiting 45s")
                    if mark_as_main:
                        await _ensure_main_chat_prefix(page, chat_id)
                else:
                    await _switch_chat_spa(page, None)
                    await asyncio.sleep(0.8)

                reply = await _send_and_wait_with_self_heal(
                    page,
                    prompt.strip(),
                    files or [],
                    timeout_s,
                    enable_mcp=enable_mcp,
                    require_mcp_chip=require_mcp_chip,
                    new_chat=not chat_id,
                    task_mode=effective_task_mode,
                )

                final_cid = await _wait_chat_id(page, timeout_s=3.5) or chat_id or ""
                final_title = ""
                deleted = False
                if final_cid:
                    if delete_after:
                        deleted = await _delete_chat_in_sidebar(page, final_cid)
                        if deleted:
                            _remove_sessions({final_cid})
                    else:
                        if mark_as_main and not chat_id:
                            final_title = (await _ensure_main_chat_prefix(page, final_cid)) or ""
                        elif auto_rename and not chat_id:
                            renamed = await _rename_chat_in_sidebar(page, final_cid, parent_session, role)
                            final_title = renamed or ""
                        if not chat_id and not mark_as_main:
                            _upsert_session(
                                final_cid,
                                parent_session=parent_session,
                                role=role,
                                title=final_title or role,
                                url=page.url,
                                cdp_url=cdp_url,
                            )
                        else:
                            bind_chat_cdp_url(final_cid, cdp_url, url=page.url)
                return {
                    "chatId": final_cid,
                    "url": page.url,
                    "title": final_title,
                    "reply": reply,
                    "deleted": deleted,
                    "stageTimingsMs": get_last_send_stage_timings(),
                }
            finally:
                await browser.close()


async def _monitor_stream_completion(
    chat_id: str, prev_count: int, prev_text: str, cdp_url: str
) -> None:
    """Keep streaming protection alive while Stop is visible without spawning Playwright per poll."""
    deadline = time.monotonic() + 210.0
    try:
        await asyncio.sleep(15.0)
        lock = browser_tools.cdp_lock_for(cdp_url)
        async with async_playwright() as p:
            while time.monotonic() < deadline:
                if lock.locked():
                    await asyncio.sleep(3.0)
                    continue
                async with lock:
                    browser = await browser_tools._connect_cdp(p, cdp_url, False)
                    try:
                        target_pg = next(
                            (
                                pg
                                for pg in browser_tools._all_pages(browser)
                                if _extract_chat_id(getattr(pg, "url", "") or "") == chat_id
                            ),
                            None,
                        )
                        if target_pg is None:
                            return
                        if await _is_generating(target_pg):
                            _mark_streaming(chat_id, 15.0)
                        else:
                            return
                    finally:
                        await browser.close()
                await asyncio.sleep(10.0)
    except Exception:
        pass
    finally:
        if _STREAMING_UNTIL.get(chat_id, 0.0) <= time.monotonic():
            _STREAMING_UNTIL.pop(chat_id, None)


async def enqueue_and_flush_main_chat(
    chat_id: str,
    sender: str,
    body: str,
    *,
    cdp_url: str = "",
    launch_edge: bool = False,
    space_name: str | None = None,
    mark_as_main: bool = True,
    enable_mcp: bool = True,
    require_mcp_chip: bool | None = None,
    close_extra_tabs: bool = False,
    wait_reply: bool = True,
    timeout_s: int = 180,
) -> dict[str, Any]:
    """Queue a message to MainChatMailbox, wait for main chat idle, coalesce pending items, and append."""
    if not chat_id or not body.strip():
        raise ToolError("chat_id and non-empty body are required")
    must_chip = bool(enable_mcp) if require_mcp_chip is None else (bool(enable_mcp) and bool(require_mcp_chip))
    if _use_ego_backend(cdp_url, chat_id=chat_id):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_enqueue_and_flush_main_chat(
            chat_id,
            sender,
            body,
            space_name=_resolve_space_name(space_name),
            mark_as_main=mark_as_main,
            enable_mcp=enable_mcp,
            require_mcp_chip=must_chip,
            close_extra_tabs=close_extra_tabs,
            wait_reply=wait_reply,
            timeout_s=timeout_s,
        )
    cdp_url = _resolve_agent_cdp_url(cdp_url, chat_id=chat_id)
    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                page = await _get_or_create_primary_page(browser, chat_id=chat_id)
                if close_extra_tabs:
                    await _close_extra_tabs(browser, page)
                if _extract_chat_id(page.url) != chat_id:
                    await _switch_chat_spa(page, chat_id)
                    await asyncio.sleep(0.8)
                if not await _wait_idle_before_send(page):
                    raise ToolError("Target Gemini chat is still generating after waiting 45s")
                if mark_as_main:
                    await _ensure_main_chat_prefix(page, chat_id)
                bind_chat_cdp_url(chat_id, cdp_url, url=page.url)
                queued = enqueue_main_chat_message(chat_id, sender, body)
                items = peek_mailbox_messages(chat_id)
                if not items:
                    return {
                        "chatId": chat_id,
                        "url": page.url,
                        "coalescedCount": 0,
                        "skippedAlreadyFlushed": True,
                        "reply": "",
                    }
                sent_ids = {str(it["id"]) for it in items if it.get("id")}
                merged = coalesce_mailbox_messages(items)
                try:
                    if not wait_reply:
                        prev_uq = 0
                        if hasattr(page, "locator"):
                            try:
                                prev_uq = await page.locator("user-query").count()
                            except Exception:
                                prev_uq = 0
                        prev_count, prev_text = await _send_prompt_on_page(
                            page, merged, [], enable_mcp=enable_mcp, require_mcp_chip=must_chip
                        )
                        _mark_streaming(chat_id, _STREAMING_GRACE_S)
                        body_probe = _strip_mcp_chip_tokens(merged)
                        head = (body_probe or merged).strip()[:12]
                        retried_click = False
                        submitted = not hasattr(page, "locator")
                        for tick in range(10):
                            if submitted:
                                break
                            await asyncio.sleep(0.5)
                            if await _is_generating(page):
                                submitted = True
                                break
                            try:
                                if await page.locator("user-query").count() > prev_uq:
                                    submitted = True
                                    break
                            except Exception:
                                pass
                            rem = ""
                            try:
                                box = await _locate_editor_box(page, timeout_ms=400)
                                if box is not None:
                                    readable_rem, raw_rem = await _read_editor_text(box)
                                    if readable_rem:
                                        rem = raw_rem.strip()
                            except Exception:
                                rem = ""
                            clean_rem = _strip_mcp_chip_tokens(rem).strip()
                            if head and head not in clean_rem and head not in rem:
                                submitted = True
                                break
                            if tick >= 4 and not retried_click:
                                retried_click = True
                                try:
                                    cand = await _locate_enabled_send_button(page, timeout_ms=400)
                                    if cand is not None:
                                        await _safe_click_no_raf_hang(cand, page=page, timeout_ms=2500)
                                except Exception:
                                    pass
                        if not submitted:
                            raise ToolError("Prompt was not submitted in Gemini input box")
                        ack_mailbox_messages(chat_id, sent_ids)
                        _spawn_bg(
                            _monitor_stream_completion(chat_id, prev_count, prev_text, cdp_url)
                        )
                        return {
                            "chatId": chat_id,
                            "url": page.url,
                            "coalescedCount": len(items),
                            "skippedAlreadyFlushed": False,
                            "sentOnly": True,
                            "reply": "",
                            "stageTimingsMs": get_last_send_stage_timings(),
                        }
                    reply = await _send_and_wait_with_self_heal(
                        page, merged, [], timeout_s, enable_mcp=enable_mcp, require_mcp_chip=must_chip
                    )
                    ack_mailbox_messages(chat_id, sent_ids)
                    return {
                        "chatId": chat_id,
                        "url": page.url,
                        "coalescedCount": len(items),
                        "skippedAlreadyFlushed": False,
                        "reply": reply,
                        "stageTimingsMs": get_last_send_stage_timings(),
                    }
                except Exception:
                    if sender == "AutoContinue":
                        ack_mailbox_messages(chat_id, {str(queued["id"])})
                    raise
            finally:
                await browser.close()


async def _handle_run_parallel(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    if _use_ego_backend(cdp_url):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_run_parallel(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url)
    tasks = _validate_tasks(args.get("Tasks"))
    timeout_s = opt_int(args, "TimeoutSec", 180) or 180
    if not 20 <= timeout_s <= 600:
        raise ToolError("TimeoutSec must be between 20 and 600")
    close_after = opt_bool(args, "CloseAfter", True)
    cleanup_extra_tabs = opt_bool(args, "CleanupExtraTabs", False)
    auto_rename = opt_bool(args, "AutoRename", True)
    delete_after = opt_bool(args, "DeleteAfter", False)
    default_use_mcp = opt_bool(args, "EnableMcp", True)
    default_task_mode = opt_bool(args, "TaskMode", False) if args.get("TaskMode") is not None else None
    parent_session = str(args.get("ParentSession") or "GWB").strip() or "GWB"

    # Single-task calls reuse the persistent single worker tab via SPA switching instead of opening/closing a tab.
    if len(tasks) == 1:
        task0 = tasks[0]
        use_mcp = default_use_mcp if task0.get("UseMcp") is None else bool(task0["UseMcp"])
        use_task_mode = _resolve_alpha_task_mode(
            cdp_url,
            new_chat=True,
            task_mode=default_task_mode if task0.get("TaskMode") is None else bool(task0["TaskMode"]),
        )
        res = await send_and_collect_on_chat(
            task0["Prompt"],
            chat_id=None,
            parent_session=parent_session,
            role=task0["Role"],
            files=task0["Files"],
            timeout_s=timeout_s,
            auto_rename=auto_rename,
            delete_after=delete_after,
            enable_mcp=use_mcp,
            task_mode=use_task_mode,
            close_extra_tabs=cleanup_extra_tabs,
            cdp_url=cdp_url,
            launch_edge=launch_edge,
        )
        final_title = "[deleted]" if res.get("deleted") else str(res.get("title") or "")
        meta = (
            f"ChatId: {res.get('chatId') or 'unknown'} | Parent: {parent_session}"
            + (f" | Title: {final_title}" if final_title else "")
            + f" | Tab #0 | {res.get('url') or GEMINI_APP_URL}"
        )
        return [text(f"### [{task0['Role']}] ({meta})\n{res.get('reply') or ''}")]

    for task in tasks:
        raw_tm = default_task_mode if task.get("TaskMode") is None else bool(task["TaskMode"])
        _resolve_alpha_task_mode(cdp_url, new_chat=True, task_mode=raw_tm)

    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            created_pages: list[Page] = []
            primary: Page | None = None
            try:
                primary = await _get_or_create_primary_page(browser)
                if cleanup_extra_tabs:
                    await _close_extra_tabs(browser, primary)
                bctx = primary.context
                has_contexts = bool(getattr(browser, "contexts", None))

                pending: list[tuple[dict[str, Any], Page, int, str]] = []
                for idx, task in enumerate(tasks):
                    if idx == 0 and not has_contexts:
                        page = primary
                    else:
                        if idx > 0:
                            await asyncio.sleep(1.8)
                        page = await bctx.new_page()
                        created_pages.append(page)
                    await _safe_goto(page, GEMINI_APP_URL, timeout_ms=30000)
                    await asyncio.sleep(1.5)
                    use_mcp = default_use_mcp if task.get("UseMcp") is None else bool(task["UseMcp"])
                    use_task_mode = _resolve_alpha_task_mode(
                        cdp_url,
                        new_chat=True,
                        task_mode=default_task_mode if task.get("TaskMode") is None else bool(task["TaskMode"]),
                    )
                    prev_count, prev_text = await _send_prompt_on_page(
                        page,
                        task["Prompt"],
                        task["Files"],
                        enable_mcp=use_mcp,
                        new_chat=True,
                        task_mode=use_task_mode,
                    )
                    pending.append((task, page, prev_count, prev_text))

                async def _collect(entry: tuple[dict[str, Any], Page, int, str]) -> tuple[dict[str, Any], Page, str]:
                    task, pg, p_cnt, p_txt = entry
                    try:
                        reply = await _wait_response_stable(pg, p_cnt, p_txt, timeout_s)
                    except Exception as exc:
                        reply = f"[ERROR: {exc}]"
                    return task, pg, reply

                collected = await asyncio.gather(*(_collect(item) for item in pending))
                sections: list[str] = []
                for task, pg, reply in collected:
                    chat_id = await _wait_chat_id(pg, timeout_s=3.5)
                    final_title = ""
                    if chat_id:
                        if delete_after:
                            deleted = await _delete_chat_in_sidebar(pg, chat_id)
                            if deleted:
                                _remove_sessions({chat_id})
                                final_title = "[deleted]"
                        else:
                            if auto_rename:
                                renamed = await _rename_chat_in_sidebar(
                                    pg, chat_id, parent_session, task["Role"]
                                )
                                final_title = renamed or ""
                            _upsert_session(
                                chat_id,
                                parent_session=parent_session,
                                role=task["Role"],
                                title=final_title or task["Role"],
                                url=pg.url,
                                cdp_url=cdp_url,
                            )
                    all_pages = browser_tools._all_pages(browser)
                    tab_idx = all_pages.index(pg) if pg in all_pages else -1
                    meta = (
                        f"ChatId: {chat_id or 'unknown'} | Parent: {parent_session}"
                        + (f" | Title: {final_title}" if final_title else "")
                        + f" | Tab #{tab_idx} | {pg.url}"
                    )
                    sections.append(f"### [{task['Role']}] ({meta})\n{reply}")
                return [text("\n\n".join(sections))]
            finally:
                if close_after:
                    for pg in created_pages:
                        if pg is primary:
                            continue
                        try:
                            await pg.close()
                        except Exception:
                            pass
                await browser.close()


async def _handle_followup(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip() or None
    target_url = str(args.get("Url") or "").strip() or None
    tab_index = opt_int(args, "TabIndex", None)
    if not chat_id and not target_url and tab_index is None:
        raise ToolError("ChatId, Url, or TabIndex is required for Action=followup")

    prompt = args.get("Prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Prompt is required for Action=followup")
    timeout_s = opt_int(args, "TimeoutSec", 180) or 180
    if not 20 <= timeout_s <= 600:
        raise ToolError("TimeoutSec must be between 20 and 600")
    cleanup_extra_tabs = opt_bool(args, "CleanupExtraTabs", False)
    enable_mcp = opt_bool(args, "EnableMcp", True)
    task_mode = opt_bool(args, "TaskMode", False) if args.get("TaskMode") is not None else None
    if _use_ego_backend(cdp_url, chat_id=chat_id):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_followup(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url, chat_id=chat_id)
    effective_task_mode = _resolve_alpha_task_mode(
        cdp_url, new_chat=False, task_mode=task_mode
    )

    files = args.get("Files")
    clean_files: list[str] = []
    if files is not None:
        if not isinstance(files, list) or not all(isinstance(p, str) for p in files):
            raise ToolError("Files must be a list of file paths")
        for fp in files:
            if not Path(fp).is_file():
                raise ToolError(f"missing file: {fp}")
            clean_files.append(fp)

    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                if chat_id or target_url:
                    page = await _get_or_create_primary_page(browser, chat_id=chat_id)
                    if cleanup_extra_tabs:
                        await _close_extra_tabs(browser, page)
                    base_url = resolve_chat_app_base_url(chat_id, page.url, GEMINI_APP_URL)
                    dest = target_url or f"{base_url}/{chat_id}"
                    if chat_id and not target_url and "gemini.google.com" in (page.url or "").lower():
                        if _extract_chat_id(page.url) != chat_id:
                            await _switch_chat_spa(page, chat_id)
                            await asyncio.sleep(0.8)
                    elif (chat_id and _extract_chat_id(page.url) != chat_id) or (
                        target_url and page.url != target_url
                    ):
                        await _safe_goto(page, dest, timeout_ms=30000)
                        await asyncio.sleep(1.5)
                else:
                    _, page = browser_tools._pick_page(browser, tab_index)

                if not await _wait_idle_before_send(page):
                    raise ToolError("Target Gemini chat is still generating after waiting 45s")
                reply = await _send_and_wait_with_self_heal(
                    page, prompt.strip(), clean_files, timeout_s, enable_mcp=enable_mcp, task_mode=effective_task_mode
                )
                cur_cid = _extract_chat_id(page.url) or chat_id or "unknown"
                if cur_cid != "unknown":
                    bind_chat_cdp_url(cur_cid, cdp_url, url=page.url)
                return [text(f"### [ChatId: {cur_cid} | {page.url}]\n{reply}")]
            finally:
                await browser.close()


async def _handle_switch(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip() or None
    target_url = str(args.get("Url") or "").strip() or None
    new_chat = opt_bool(args, "NewChat", False)
    close_extra = opt_bool(args, "CloseExtraTabs", False)

    if not new_chat and not chat_id and not target_url:
        raise ToolError("Action=switch requires ChatId, Url, or NewChat=true")
    if _use_ego_backend(cdp_url, chat_id=chat_id):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_switch(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url, chat_id=chat_id)

    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                page = await _get_or_create_primary_page(browser, chat_id=chat_id)
                closed = await _close_extra_tabs(browser, page) if close_extra else 0
                base_url = resolve_chat_app_base_url(chat_id, page.url, GEMINI_APP_URL)
                dest = base_url if new_chat else (target_url or f"{base_url}/{chat_id}")
                if not target_url and "gemini.google.com" in (page.url or "").lower():
                    await _switch_chat_spa(page, None if new_chat else chat_id)
                    await asyncio.sleep(0.8)
                else:
                    await _safe_goto(page, dest, timeout_ms=30000)
                    await asyncio.sleep(1.2)
                _raise_if_issue(await _page_state_issue(page))
                cur_cid = _extract_chat_id(page.url) or ""
                return [
                    text(
                        json.dumps(
                            {
                                "ok": True,
                                "url": page.url,
                                "chatId": cur_cid,
                                "closedExtraTabs": closed,
                            },
                            ensure_ascii=False,
                        )
                    )
                ]
            finally:
                await browser.close()


async def _handle_list_sessions(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    if _use_ego_backend(cdp_url):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_list_sessions(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url)
    parent_filter = str(args.get("ParentSession") or "").strip()
    registered = _load_sessions()
    if parent_filter:
        registered = [r for r in registered if r.get("parentSession") == parent_filter]

    tabs_info: list[dict[str, Any]] = []
    sidebar_chats: list[dict[str, str]] = []
    try:
        async with browser_tools.cdp_lock_for(cdp_url):
            async with async_playwright() as p:
                browser = await browser_tools._connect_cdp(p, cdp_url, launch_edge)
                try:
                    pages = browser_tools._all_pages(browser)
                    for idx, pg in enumerate(pages):
                        tabs_info.append(
                            {"tabIndex": idx, "url": pg.url, "chatId": _extract_chat_id(pg.url)}
                        )
                    gpage = next(
                        (pg for pg in pages if "gemini.google.com" in (pg.url or "").lower()),
                        None,
                    )
                    if gpage is not None:
                        sidebar_chats = await _read_sidebar_chats(gpage, limit=25)
                finally:
                    await browser.close()
    except Exception:
        pass

    return [
        text(
            json.dumps(
                {
                    "openTabs": tabs_info,
                    "registeredChildren": registered[-30:],
                    "sidebarChats": sidebar_chats,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    ]


async def _handle_cleanup(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    close_extra = opt_bool(args, "CloseExtraTabs", True)
    delete_chats = opt_bool(args, "DeleteChats", False)
    only_registered = opt_bool(args, "OnlyRegistered", False)
    match_suffix = str(args.get("MatchSuffix") or "").strip()
    parent_filter = str(args.get("ParentSession") or "").strip()
    raw_chat_ids = args.get("ChatIds")
    explicit_ids: list[str] = []
    if raw_chat_ids is not None:
        if not isinstance(raw_chat_ids, list) or not all(isinstance(x, str) for x in raw_chat_ids):
            raise ToolError("ChatIds must be an array of chat ID strings")
        explicit_ids = [x.strip() for x in raw_chat_ids if x.strip()]

    if delete_chats and not explicit_ids and not match_suffix and not only_registered:
        raise ToolError(
            "DeleteChats=true requires ChatIds, MatchSuffix, or OnlyRegistered=true to prevent deleting normal chats"
        )
    if _use_ego_backend(cdp_url):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_cleanup(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url)

    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                primary = await _get_or_create_primary_page(browser)
                closed_tabs = await _close_extra_tabs(browser, primary) if close_extra else 0
                deleted_ids: list[str] = []
                failed_ids: list[str] = []

                if delete_chats:
                    if "gemini.google.com" not in (primary.url or "").lower():
                        await _safe_goto(primary, GEMINI_APP_URL, timeout_ms=30000)
                        await asyncio.sleep(1.5)
                    targets: list[str] = list(explicit_ids)
                    if only_registered:
                        for rec in _load_sessions():
                            if parent_filter and rec.get("parentSession") != parent_filter:
                                continue
                            cid = str(rec.get("chatId") or "").strip()
                            if cid and cid not in targets:
                                targets.append(cid)
                    if match_suffix:
                        for item in await _read_sidebar_chats(primary, limit=50):
                            if match_suffix in item.get("title", "") and item["chatId"] not in targets:
                                targets.append(item["chatId"])

                    for cid in targets:
                        if await _delete_chat_in_sidebar(primary, cid):
                            deleted_ids.append(cid)
                        else:
                            failed_ids.append(cid)
                    _remove_sessions(set(deleted_ids))

                return [
                    text(
                        json.dumps(
                            {
                                "ok": True,
                                "closedExtraTabs": closed_tabs,
                                "remainingTabs": len(browser_tools._all_pages(browser)),
                                "deletedChatIds": deleted_ids,
                                "failedChatIds": failed_ids,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                ]
            finally:
                await browser.close()


async def _handle_tag_main(args: dict, cdp_url: str, launch_edge: bool) -> list[dict]:
    chat_id = str(args.get("ChatId") or "").strip()
    if not chat_id:
        raise ToolError("ChatId is required for Action=tag_main")
    if _use_ego_backend(cdp_url, chat_id=chat_id):
        from gwb.tools import gemini_ego_backend

        return await gemini_ego_backend.ego_tag_main(args, _resolve_space_name(args.get("SpaceName")))
    cdp_url = _resolve_agent_cdp_url(cdp_url, chat_id=chat_id)
    async with browser_tools.cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp_strict(p, cdp_url, launch_edge)
            try:
                page = await _get_or_create_primary_page(browser, chat_id=chat_id)
                base_url = resolve_chat_app_base_url(chat_id, page.url, GEMINI_APP_URL)
                if "gemini.google.com" not in (page.url or "").lower():
                    await _safe_goto(page, f"{base_url}/{chat_id}", timeout_ms=30000)
                    await asyncio.sleep(1.2)
                elif _extract_chat_id(page.url) != chat_id:
                    await _switch_chat_spa(page, chat_id)
                    await asyncio.sleep(0.8)
                title = await _ensure_main_chat_prefix(page, chat_id)
                if title is not None:
                    bind_chat_cdp_url(chat_id, cdp_url, url=page.url)
                return [
                    text(
                        json.dumps(
                            {"ok": title is not None, "chatId": chat_id, "title": title or ""},
                            ensure_ascii=False,
                        )
                    )
                ]
            finally:
                await browser.close()


async def _handle_gemini_web_agents(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "").strip().lower()
    raw_cdp_url = str(args.get("CdpUrl") or "").strip()
    chat_id = str(args.get("ChatId") or "").strip() or None
    space_name = _resolve_space_name(args.get("SpaceName"))
    bound_cdp = resolve_chat_cdp_url(chat_id) if chat_id else None
    if raw_cdp_url or (bound_cdp and _is_alpha_cdp_url(bound_cdp)):
        cdp_url = _resolve_agent_cdp_url(raw_cdp_url, chat_id=chat_id)
    else:
        cdp_url = ""
    launch_edge = opt_bool(args, "LaunchEdge", False)

    if action == "inspect":
        return await _handle_inspect(cdp_url, launch_edge, space_name=space_name)
    if action == "list_sessions":
        return await _handle_list_sessions(args, cdp_url, launch_edge)
    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    if action == "run_parallel":
        return await _handle_run_parallel(args, cdp_url, launch_edge)
    if action == "followup":
        return await _handle_followup(args, cdp_url, launch_edge)
    if action == "switch":
        return await _handle_switch(args, cdp_url, launch_edge)
    if action == "cleanup":
        return await _handle_cleanup(args, cdp_url, launch_edge)
    if action == "tag_main":
        return await _handle_tag_main(args, cdp_url, launch_edge)
    if action == "auto_continue":
        if _use_ego_backend(cdp_url, chat_id=chat_id) and trigger_auto_continue is _ORIG_TRIGGER_AUTO_CONTINUE:
            from gwb.tools import gemini_ego_backend

            return await gemini_ego_backend.ego_handle_auto_continue(ctx, args, space_name)
        return await _handle_auto_continue(ctx, args, cdp_url or None, launch_edge)
    raise ToolError(
        "Action must be one of: inspect, run_parallel, followup, switch, list_sessions, cleanup, tag_main, auto_continue"
    )


def handlers() -> dict[str, Handler]:
    return {"gemini_web_agents": _handle_gemini_web_agents}
