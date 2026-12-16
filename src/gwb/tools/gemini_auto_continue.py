"""Turn-limit auto-continue state machine for Gemini Web."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from playwright.async_api import Page

from gwb.config import config_dir
from gwb.constants import TURN_AUTO_CONTINUE_DEBOUNCE_S
from gwb.context import AppContext
from gwb.tools import browser_tools
from gwb.tools.dispatcher import ToolError, opt_int, text

_INCOMPLETE_MARKERS = (
    "用尽",
    "耗尽",
    "配额",
    "上限",
    "未完成",
    "已就绪",
    "下一步",
    "下一轮",
    "中断",
    "继续",
    "limit",
    "remaining",
    "next step",
    "paused",
)
_DONE_MARKERS = ("全部完成", "已完成全部", "all done")
_HARD_LIMIT_MARKERS = ("用尽", "耗尽", "配额", "上限", "未完成", "中断", "limit")
_EXPLICIT_CONTINUE_RE = re.compile(r"请\s*(?:直接\s*)?(?:回复|输入|发送)[^\n]{0,50}继续", re.IGNORECASE)
_CHAT_ID_IN_PROMPT_RE = re.compile(r"(?:ChatId|chat_id|MainChatId)\s*[:=]\s*([A-Za-z0-9_-]{6,})")
_PROMPT_STOPWORDS = frozenset(
    {
        "继续",
        "继续执行",
        "执行",
        "确认",
        "已完成",
        "主对话",
        "已绑定",
        "本轮",
        "注意",
        "工具",
        "调用",
        "步骤",
        "检查",
        "请",
        "处理",
        "查看",
        "开始",
        "完成",
        "autocontinue",
        "chatid",
        "delaysec",
        "prompt",
        "action",
        "auto_continue",
        "execute",
        "autopilot_run",
        "run_command",
        "read_file",
        "write_file",
    }
)
_AUTO_CONTINUED_REPLY_HASH: dict[str, str] = {}
_REPLY_HASH_LOADED = False


def _reply_hash_path() -> Path:
    return config_dir() / "auto_continue_hashes.json"


def _ensure_reply_hashes_loaded() -> None:
    # Persisted so a restart cannot re-send "continue" for a stop that was already answered.
    global _REPLY_HASH_LOADED
    if _REPLY_HASH_LOADED:
        return
    _REPLY_HASH_LOADED = True
    try:
        data = json.loads(_reply_hash_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        for k, v in data.items():
            _AUTO_CONTINUED_REPLY_HASH.setdefault(str(k), str(v))


def _save_reply_hashes() -> None:
    try:
        if len(_AUTO_CONTINUED_REPLY_HASH) > 50:
            keep = dict(list(_AUTO_CONTINUED_REPLY_HASH.items())[-50:])
            _AUTO_CONTINUED_REPLY_HASH.clear()
            _AUTO_CONTINUED_REPLY_HASH.update(keep)
        path = _reply_hash_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(_AUTO_CONTINUED_REPLY_HASH)), encoding="utf-8")
    except OSError:
        pass


def _reply_hash(reply_text: str) -> str:
    return hashlib.sha256((reply_text or "").strip().encode("utf-8")).hexdigest()[:16]


def _matches_hints(reply_text: str, hints: list[str]) -> bool:
    if not hints or not (reply_text or "").strip():
        return False
    low = reply_text.lower()
    return any(h.lower() in low for h in hints if h and len(h) >= 3)


def _extract_chat_id_from_prompt(prompt: str | None) -> str | None:
    if not prompt:
        return None
    m = _CHAT_ID_IN_PROMPT_RE.search(prompt)
    return m.group(1) if m else None


def _prompt_match_terms(prompt: str | None, context_hints: list[str] | None) -> list[str]:
    """Build non-generic matching terms from *context_hints* and a custom *prompt*."""
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip(" \t\r\n`'\".,:;!?()[]{}-_=+*/\\|<>")
        low = t.lower()
        if len(t) < 3 or low in _PROMPT_STOPWORDS or low in seen or t.isdigit():
            return
        seen.add(low)
        terms.append(t)

    for h in context_hints or []:
        if isinstance(h, str):
            _add(h)
    txt = (prompt or "").strip()
    if txt and txt != "继续":
        for seg in re.findall(r"[A-Za-z0-9_.\-]{4,}|[\u4e00-\u9fff]{3,16}", txt):
            _add(seg)
    return terms[:16]


def _should_auto_continue_reply(reply_text: str) -> bool:
    """True when the latest web reply indicates turn-limit stop or unfinished steps."""
    txt = (reply_text or "").strip()
    if not txt:
        return False
    tail = txt[-600:]
    low_tail = tail.lower()
    if _EXPLICIT_CONTINUE_RE.search(tail):
        return True
    if any(
        m in low_tail
        for m in ("工具调用", "单轮", "已用尽", "已耗尽", "耗尽了", "耗尽配额", "达上限", "达到上限", "turn limit")
    ):
        return True
    if any(m in low_tail for m in _DONE_MARKERS):
        return False
    stripped = txt.rstrip()
    is_closed_deliverable = stripped.endswith(("```", "</html>", "</HTML>")) or (
        txt.lstrip().startswith(("{", "[")) and stripped.endswith(("}", "]"))
    )
    if is_closed_deliverable:
        return False
    cleaned = low_tail.replace("下一步建议", "")
    return any(m in cleaned for m in _INCOMPLETE_MARKERS)


def _is_other_port_chat(cid: str | None, cur_port: int, registry: dict[str, str]) -> bool:
    if not cid:
        return False
    bound = registry.get(cid)
    return bool(bound and browser_tools._cdp_port(bound) != cur_port)


async def _resolve_active_main_chat_id(
    page: Page,
    explicit_chat_id: str | None = None,
    *,
    cur_port: int | None = None,
    registry: dict[str, str] | None = None,
) -> str | None:
    from gwb.tools import gemini_web_tools as gwt

    if explicit_chat_id and explicit_chat_id.strip():
        return explicit_chat_id.strip()
    reg = registry if registry is not None else {}
    cur = gwt._extract_chat_id(page.url)
    if cur and (cur_port is None or not _is_other_port_chat(cur, cur_port, reg)):
        return cur
    for item in await gwt._read_sidebar_chats(page, limit=10):
        cid = item.get("chatId")
        title = item.get("title") or ""
        if cur_port is not None and _is_other_port_chat(cid, cur_port, reg):
            continue
        if not title.startswith("↳ [子|") and "· [" not in title:
            return cid
    return None


async def _check_page_risk(ctx: AppContext, page: Page, gwt: Any, *, url_only: bool = False) -> dict[str, Any] | None:
    """Return a skip result and trigger risk cooldown if *page* shows CAPTCHA, login redirect, or risk."""
    cur_url = getattr(page, "url", "") or ""
    issue = gwt._detect_login_or_risk(cur_url, "", "")
    if not issue and not url_only:
        issue = await gwt._page_state_issue(page)
    if not issue:
        return None
    gwt._RISK_COOLDOWN_UNTIL = gwt.time.monotonic() + gwt._RISK_COOLDOWN_S
    ctx.audit.add(
        "auto_continue",
        "auto_continue_skip",
        {"url": cur_url},
        False,
        issue,
        event="auto_continue_skip",
    )
    return {"ok": False, "skipped": issue}


async def _scan_sidebar_for_incomplete(
    ctx: AppContext,
    browser: Any,
    hints: list[str],
    allow_unmatched_fallback: bool,
    gwt: Any,
    cdp_url: str = browser_tools.DEFAULT_CDP_URL,
) -> tuple[str | None, str, dict[str, Any] | None]:
    """Scan recent sidebar chats on the single persistent worker tab for an unfinished GWB reply."""
    cur_port = browser_tools._cdp_port(cdp_url)
    registry = gwt.chat_cdp_registry()
    checked_cids: list[str] = []
    ranked = await gwt._rank_gemini_pages(browser)
    busy_map: dict[str, Page] = {}
    for pg in ranked:
        if await gwt._is_page_busy_streaming(pg):
            bcid = gwt._extract_chat_id(pg.url)
            if bcid:
                busy_map[bcid] = pg
    page = await gwt._get_or_create_gwb_worker_page(browser)
    if page is None:
        ctx.audit.add("auto_continue", "auto_continue_skip", {}, True, "driver_busy", event="auto_continue_skip")
        return None, "", {"ok": False, "skipped": "driver_busy"}
    if (risk := await _check_page_risk(ctx, page, gwt, url_only=True)) is not None:
        return None, "", risk
    did_fresh_load = False
    if "gemini.google.com" not in (getattr(page, "url", "") or "").lower():
        await gwt._safe_goto(page, gwt.GEMINI_APP_URL, timeout_ms=25000)
        await gwt._mark_gwb_worker_page(page)
        did_fresh_load = True
    else:
        await gwt._ensure_sidebar_open(page)
    if (risk := await _check_page_risk(ctx, page, gwt)) is not None:
        return None, "", risk

    target_cid: str | None = None
    matched_txt = ""
    fallback_hit: tuple[str, str] | None = None
    cur_page_cid = gwt._extract_chat_id(getattr(page, "url", "") or "")
    for scan_round in range(2):
        checked_cids = []
        fallback_hit = None
        matched_hint_in_round = False
        sidebar = await gwt._wait_sidebar_chats(page, limit=12, timeout_s=90.0)
        candidates = [
            (item["chatId"], (item.get("title") or "").strip())
            for item in sidebar
            if item.get("chatId")
            and not _is_other_port_chat(item.get("chatId"), cur_port, registry)
            and (item.get("title") or "").strip()
            and not (item.get("title") or "").startswith("↳ [子|")
            and "· [" not in (item.get("title") or "")
        ][: gwt.AUTO_CONTINUE_FRESH_CANDIDATES]
        if cur_page_cid and cur_page_cid in busy_map and not _is_other_port_chat(cur_page_cid, cur_port, registry):
            busy_pg = busy_map[cur_page_cid]
            if await gwt._chat_uses_gwb_connector(busy_pg):
                cur_title = next((t for c, t in candidates if c == cur_page_cid), "")
                busy_ctx = await gwt._read_chat_context_text(busy_pg)
                if not hints or (cur_title and _matches_hints(cur_title, hints)) or (busy_ctx and _matches_hints(busy_ctx, hints)):
                    ctx.audit.add(
                        "auto_continue", "auto_continue_skip", {"chatId": cur_page_cid}, False, "still_generating",
                        event="auto_continue_skip",
                    )
                    return None, "", {"ok": False, "skipped": "still_generating", "chatId": cur_page_cid}
        for idx, (cand_cid, cand_title) in enumerate(candidates):
            checked_cids.append(cand_cid)
            if cand_cid in busy_map:
                if not await gwt._chat_uses_gwb_connector(busy_map[cand_cid]):
                    continue
                busy_ctx = await gwt._read_chat_context_text(busy_map[cand_cid])
                if not hints or _matches_hints(cand_title, hints) or (busy_ctx and _matches_hints(busy_ctx, hints)):
                    ctx.audit.add(
                        "auto_continue", "auto_continue_skip", {"chatId": cand_cid}, False, "still_generating",
                        event="auto_continue_skip",
                    )
                    return None, "", {"ok": False, "skipped": "still_generating", "chatId": cand_cid}
                continue
            prev_txt = ""
            if gwt._extract_chat_id(page.url) != cand_cid:
                try:
                    _, prev_txt = await gwt._extract_last_response(page)
                except Exception:
                    prev_txt = ""
                await gwt._switch_chat_spa(page, cand_cid)
            if not await gwt._chat_uses_gwb_connector(page):
                continue
            if await gwt._has_pending_permission_prompt(page):
                chat_ctx = await gwt._read_chat_context_text(page)
                if (
                    not hints
                    or _matches_hints(cand_title, hints)
                    or (chat_ctx and _matches_hints(chat_ctx, hints))
                    or (not chat_ctx and idx == 0)
                ):
                    ctx.audit.add(
                        "auto_continue", "auto_continue_skip", {"chatId": cand_cid}, True, "awaiting_user_permission",
                        event="auto_continue_skip",
                    )
                    return None, "", {"ok": True, "skipped": "awaiting_user_permission", "chatId": cand_cid}
                continue
            if await gwt._is_generating(page):
                await gwt._wait_idle_before_send(page, timeout_s=10.0)
                if await gwt._is_generating(page):
                    chat_ctx = await gwt._read_chat_context_text(page)
                    if (
                        not hints
                        or _matches_hints(cand_title, hints)
                        or (chat_ctx and _matches_hints(chat_ctx, hints))
                        or (not chat_ctx and idx == 0)
                    ):
                        ctx.audit.add(
                            "auto_continue", "auto_continue_skip", {"chatId": cand_cid}, False, "still_generating",
                            event="auto_continue_skip",
                        )
                        return None, "", {"ok": False, "skipped": "still_generating", "chatId": cand_cid}
                    continue
            last_txt = await gwt._wait_last_response_text(page, previous_text=prev_txt, timeout_s=15.0)
            if not await gwt._chat_uses_gwb_connector(page):
                continue
            if not last_txt.strip():
                resp_count, _ = await gwt._extract_last_response(page)
                if resp_count >= 1 and await gwt._is_empty_response_still_thinking(page):
                    chat_ctx = await gwt._read_chat_context_text(page)
                    if (
                        not hints
                        or _matches_hints(cand_title, hints)
                        or (chat_ctx and _matches_hints(chat_ctx, hints))
                        or (not chat_ctx and idx == 0)
                    ):
                        ctx.audit.add(
                            "auto_continue", "auto_continue_skip", {"chatId": cand_cid}, False, "still_generating",
                            event="auto_continue_skip",
                        )
                        return None, "", {"ok": False, "skipped": "still_generating", "chatId": cand_cid}
                continue

            hint_matched = (not hints) or _matches_hints(last_txt, hints) or _matches_hints(cand_title, hints)
            if not hint_matched:
                chat_ctx = await gwt._read_chat_context_text(page)
                if chat_ctx and _matches_hints(chat_ctx, hints):
                    hint_matched = True
            if not hint_matched:
                if (
                    allow_unmatched_fallback
                    and not hints
                    and idx == 0
                    and last_txt.strip()
                    and gwt._AUTO_CONTINUED_REPLY_HASH.get(cand_cid) != _reply_hash(last_txt)
                    and gwt._should_auto_continue_reply(last_txt)
                    and any(m in last_txt.lower() for m in _HARD_LIMIT_MARKERS)
                ):
                    fallback_hit = (cand_cid, last_txt)
                continue
            if hints:
                matched_hint_in_round = True

            already_continued = bool(last_txt.strip()) and (
                gwt._AUTO_CONTINUED_REPLY_HASH.get(cand_cid) == _reply_hash(last_txt)
            )
            if not already_continued and gwt._should_auto_continue_reply(last_txt):
                target_cid, matched_txt = cand_cid, last_txt
                break
            if hints:
                break
        if target_cid:
            break
        now_m = gwt.time.monotonic()
        can_reload = (
            scan_round == 0
            and not busy_map
            and not did_fresh_load
            and not matched_hint_in_round
            and (
                gwt._LAST_SIDEBAR_RELOAD_AT == 0.0
                or (now_m - gwt._LAST_SIDEBAR_RELOAD_AT) >= gwt._SIDEBAR_RELOAD_COOLDOWN_S
            )
        )
        if not can_reload:
            break
        await gwt._safe_reload(page, timeout_ms=25000)
        await gwt._mark_gwb_worker_page(page)
        gwt._LAST_SIDEBAR_RELOAD_AT = gwt.time.monotonic()
        if (risk := await _check_page_risk(ctx, page, gwt)) is not None:
            return None, "", risk

    if not target_cid and fallback_hit is not None:
        target_cid, matched_txt = fallback_hit
    if not target_cid:
        if not checked_cids:
            ctx.audit.add("auto_continue", "auto_continue_skip", {}, False, "no_main_chat", event="auto_continue_skip")
            return None, "", {"ok": False, "skipped": "no_main_chat"}
        first_cid = checked_cids[0]
        ctx.audit.add(
            "auto_continue",
            "auto_continue_skip",
            {"chatId": first_cid, "checkedChatIds": checked_cids},
            True,
            "reply_looks_complete",
            event="auto_continue_skip",
        )
        return None, "", {
            "ok": True,
            "skipped": "reply_looks_complete",
            "chatId": first_cid,
            "checkedChatIds": checked_cids,
        }
    return target_cid, matched_txt, None


async def _prepare_explicit_chat(
    ctx: AppContext,
    browser: Any,
    chat_id: str | None,
    require_incomplete_reply: bool,
    gwt: Any,
    *,
    context_hints: list[str] | None = None,
    prompt: str | None = None,
    cdp_url: str = browser_tools.DEFAULT_CDP_URL,
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate an explicit (or non-incomplete-check) target chat before flushing the continue prompt."""
    if not chat_id:
        chat_id = _extract_chat_id_from_prompt(prompt)
    cur_port = browser_tools._cdp_port(cdp_url)
    registry = gwt.chat_cdp_registry()
    if chat_id and _is_other_port_chat(chat_id, cur_port, registry):
        ctx.audit.add(
            "auto_continue",
            "auto_continue_skip",
            {"chatId": chat_id, "cdpUrl": cdp_url, "boundCdpUrl": registry.get(chat_id)},
            True,
            "cdp_port_mismatch",
            event="auto_continue_skip",
        )
        return None, {"ok": False, "skipped": "cdp_port_mismatch", "chatId": chat_id}
    for pg in await gwt._rank_gemini_pages(browser):
        if chat_id and gwt._extract_chat_id(pg.url) == chat_id and await gwt._is_page_busy_streaming(pg):
            ctx.audit.add(
                "auto_continue", "auto_continue_skip", {"chatId": chat_id}, False, "still_generating",
                event="auto_continue_skip",
            )
            return None, {"ok": False, "skipped": "still_generating", "chatId": chat_id}
    try:
        page = await gwt._get_or_create_primary_page(browser, chat_id=chat_id)
    except ToolError as exc:
        if "driver_busy" in str(exc):
            ctx.audit.add(
                "auto_continue", "auto_continue_skip", {"chatId": chat_id}, True, "driver_busy",
                event="auto_continue_skip",
            )
            return None, {"ok": False, "skipped": "driver_busy"}
        raise
    if "gemini.google.com" not in (getattr(page, "url", "") or "").lower():
        if (risk := await _check_page_risk(ctx, page, gwt, url_only=True)) is not None:
            return None, risk
        await gwt._safe_goto(page, gwt.GEMINI_APP_URL, timeout_ms=25000)
        await gwt._mark_gwb_worker_page(page)
        await gwt.asyncio.sleep(1.2)
    if (risk := await _check_page_risk(ctx, page, gwt)) is not None:
        return None, risk

    target_cid: str | None = None
    prompt_clean = (prompt or "").strip()
    match_terms = _prompt_match_terms(prompt_clean, context_hints)
    strict_match = bool(context_hints) or bool(prompt_clean and prompt_clean != "继续")
    if not chat_id:
        sidebar = await gwt._read_sidebar_chats(page, limit=12)
        registered_cids = {str(rec.get("chatId") or "") for rec in gwt._load_sessions() if rec.get("chatId")}
        cur_cid = gwt._extract_chat_id(getattr(page, "url", "") or "")
        ordered_sidebar = list(sidebar)
        if cur_cid:
            for i, it in enumerate(ordered_sidebar):
                if it.get("chatId") == cur_cid and i > 0:
                    ordered_sidebar.insert(0, ordered_sidebar.pop(i))
                    break
        for item in ordered_sidebar:
            cand_cid = item.get("chatId") or ""
            cand_title = (item.get("title") or "").strip()
            if (
                not cand_cid
                or cand_cid in registered_cids
                or _is_other_port_chat(cand_cid, cur_port, registry)
                or cand_title.startswith("↳ [子|")
                or "· [" in cand_title
            ):
                continue
            if strict_match and match_terms and _matches_hints(cand_title, match_terms):
                if gwt._extract_chat_id(page.url) != cand_cid:
                    await gwt._switch_chat_spa(page, cand_cid)
                    await gwt.asyncio.sleep(0.8)
                if not await gwt._chat_uses_gwb_connector(page):
                    continue
                if await gwt._is_page_busy_streaming(page) or await gwt._has_pending_permission_prompt(page):
                    continue
                target_cid = cand_cid
                break
            if gwt._extract_chat_id(page.url) != cand_cid:
                await gwt._switch_chat_spa(page, cand_cid)
                await gwt.asyncio.sleep(0.8)
            if not await gwt._chat_uses_gwb_connector(page):
                continue
            if await gwt._is_page_busy_streaming(page) or await gwt._has_pending_permission_prompt(page):
                continue
            if strict_match:
                chat_ctx = await gwt._read_chat_context_text(page)
                if not match_terms or not (
                    _matches_hints(cand_title, match_terms) or (chat_ctx and _matches_hints(chat_ctx, match_terms))
                ):
                    continue
            target_cid = cand_cid
            break
    if not target_cid and not chat_id and strict_match:
        ctx.audit.add(
            "auto_continue",
            "auto_continue_skip",
            {"terms": match_terms},
            False,
            "chat_id_required_unmatched",
            event="auto_continue_skip",
        )
        return None, {"ok": False, "skipped": "chat_id_required_unmatched"}
    if not target_cid:
        target_cid = await _resolve_active_main_chat_id(page, chat_id, cur_port=cur_port, registry=registry)
    if not target_cid:
        ctx.audit.add("auto_continue", "auto_continue_skip", {}, False, "no_main_chat", event="auto_continue_skip")
        return None, {"ok": False, "skipped": "no_main_chat"}
    if gwt._extract_chat_id(page.url) != target_cid:
        await gwt._switch_chat_spa(page, target_cid)
        await gwt.asyncio.sleep(0.8)
    if not await gwt._wait_idle_before_send(page):
        ctx.audit.add(
            "auto_continue", "auto_continue_skip", {"chatId": target_cid}, False, "still_generating",
            event="auto_continue_skip",
        )
        return None, {"ok": False, "skipped": "still_generating", "chatId": target_cid}
    if not chat_id and not await gwt._chat_uses_gwb_connector(page):
        ctx.audit.add(
            "auto_continue", "auto_continue_skip", {"chatId": target_cid}, True, "plain_text_chat",
            event="auto_continue_skip",
        )
        return None, {"ok": True, "skipped": "plain_text_chat", "chatId": target_cid}
    if require_incomplete_reply:
        _, last_txt = await gwt._extract_last_response(page)
        if not gwt._should_auto_continue_reply(last_txt):
            ctx.audit.add(
                "auto_continue", "auto_continue_skip", {"chatId": target_cid}, True, "reply_looks_complete",
                event="auto_continue_skip",
            )
            return None, {"ok": True, "skipped": "reply_looks_complete", "chatId": target_cid}
    return target_cid, None


async def trigger_auto_continue(
    ctx: AppContext,
    *,
    chat_id: str | None = None,
    prompt: str | None = None,
    delay_s: float = TURN_AUTO_CONTINUE_DEBOUNCE_S,
    require_incomplete_reply: bool = True,
    context_hints: list[str] | None = None,
    allow_unmatched_fallback: bool = False,
    cdp_url: str | None = None,
    launch_edge: bool = False,
) -> dict[str, Any]:
    """Wait *delay_s*, verify main chat is idle (and incomplete if required), then append continue prompt."""
    from gwb.tools import gemini_web_tools as gwt

    if ctx.config.emergency_readonly:
        return {"ok": False, "skipped": "emergency_readonly"}
    if gwt.time.monotonic() < gwt._RISK_COOLDOWN_UNTIL:
        return {"ok": False, "skipped": "captcha_cooldown"}

    bound_cdp = gwt.resolve_chat_cdp_url(chat_id) if chat_id else None
    if cdp_url is None:
        resolved_cdp_url = bound_cdp or browser_tools.DEFAULT_CDP_URL
    else:
        resolved_cdp_url = str(cdp_url).strip() or browser_tools.DEFAULT_CDP_URL
        if bound_cdp and browser_tools._cdp_port(bound_cdp) != browser_tools._cdp_port(resolved_cdp_url):
            ctx.audit.add(
                "auto_continue",
                "auto_continue_skip",
                {"chatId": chat_id, "cdpUrl": resolved_cdp_url, "boundCdpUrl": bound_cdp},
                True,
                "cdp_port_mismatch",
                event="auto_continue_skip",
            )
            return {"ok": False, "skipped": "cdp_port_mismatch", "chatId": chat_id}

    if delay_s > 0:
        await gwt.asyncio.sleep(delay_s)

    hints = [h.strip() for h in (context_hints or []) if isinstance(h, str) and len(h.strip()) >= 3]
    _ensure_reply_hashes_loaded()
    target_cid: str | None = None
    matched_txt: str = ""
    try:
        async with gwt.browser_tools.cdp_lock_for(resolved_cdp_url):
            async with gwt.async_playwright() as p:
                browser = await gwt.browser_tools._connect_cdp(p, resolved_cdp_url, launch_edge)
                try:
                    if not chat_id and require_incomplete_reply:
                        target_cid, matched_txt, early = await _scan_sidebar_for_incomplete(
                            ctx, browser, hints, allow_unmatched_fallback, gwt, cdp_url=resolved_cdp_url
                        )
                    else:
                        target_cid, early = await _prepare_explicit_chat(
                            ctx,
                            browser,
                            chat_id,
                            require_incomplete_reply,
                            gwt,
                            context_hints=hints,
                            prompt=prompt,
                            cdp_url=resolved_cdp_url,
                        )
                    if early is not None:
                        return early
                finally:
                    await browser.close()
    except Exception as exc:
        ctx.audit.add(
            "auto_continue",
            "auto_continue_skip",
            {"chatId": target_cid or chat_id},
            False,
            f"{type(exc).__name__}: {exc}",
            event="auto_continue_skip",
        )
        return {"ok": False, "skipped": f"{type(exc).__name__}"}

    assert target_cid is not None
    final_prompt = (prompt or "").strip() or "继续"
    try:
        res = await gwt.enqueue_and_flush_main_chat(
            target_cid,
            "AutoContinue",
            final_prompt,
            cdp_url=resolved_cdp_url,
            launch_edge=launch_edge,
            mark_as_main=False,
            enable_mcp=True,
            close_extra_tabs=False,
            wait_reply=False,
            timeout_s=180,
        )
        if matched_txt.strip():
            gwt._AUTO_CONTINUED_REPLY_HASH[target_cid] = _reply_hash(matched_txt)
            _save_reply_hashes()
        ctx.audit.add(
            "auto_continue",
            "auto_continue_sent",
            {"chatId": target_cid},
            True,
            "sent",
            event="auto_continue_sent",
        )
        return {"ok": True, "sent": True, "chatId": target_cid, "result": res}
    except Exception as exc:
        ctx.audit.add(
            "auto_continue",
            "auto_continue_skip",
            {"chatId": target_cid},
            False,
            f"{type(exc).__name__}: {exc}",
            event="auto_continue_skip",
        )
        return {"ok": False, "skipped": f"{type(exc).__name__}", "chatId": target_cid}


_EXPLICIT_RETRY_DELAY_S = 12.0
_EXPLICIT_MAX_RETRIES = 5


async def _handle_auto_continue(
    ctx: AppContext, args: dict, cdp_url: str | None, launch_edge: bool
) -> list[dict]:
    from gwb.tools import gemini_web_tools as gwt

    delay_s = opt_int(args, "DelaySec", 8)
    if delay_s is None:
        delay_s = 8
    if not 1 <= delay_s <= 120:
        raise ToolError("DelaySec must be between 1 and 120")
    chat_id = str(args.get("ChatId") or "").strip() or None
    prompt = str(args.get("Prompt") or "").strip() or None
    if not chat_id:
        chat_id = _extract_chat_id_from_prompt(prompt)
    if not chat_id:
        bound_cid = getattr(ctx, "_last_bound_chat_id", None)
        bound_ts = float(getattr(ctx, "_last_bound_chat_ts", 0.0) or 0.0)
        if isinstance(bound_cid, str) and bound_cid.strip() and (gwt.time.monotonic() - bound_ts) <= 600.0:
            chat_id = bound_cid.strip()
    effective_cdp = cdp_url if cdp_url is not None else (None if chat_id else getattr(ctx, "_last_cdp_url", None))

    async def _run() -> None:
        cur_delay = float(delay_s)
        for attempt in range(_EXPLICIT_MAX_RETRIES + 1):
            res = await gwt.trigger_auto_continue(
                ctx,
                chat_id=chat_id,
                prompt=prompt,
                delay_s=cur_delay,
                require_incomplete_reply=False,
                cdp_url=effective_cdp,
                launch_edge=launch_edge,
            )
            if not (isinstance(res, dict) and res.get("skipped") in ("still_generating", "driver_busy")):
                return
            if attempt >= _EXPLICIT_MAX_RETRIES:
                return
            cur_delay = _EXPLICIT_RETRY_DELAY_S

    gwt._spawn_bg(_run())
    return [
        text(
            json.dumps(
                {"ok": True, "scheduled": True, "delaySec": delay_s, "chatId": chat_id},
                ensure_ascii=False,
            )
        )
    ]
