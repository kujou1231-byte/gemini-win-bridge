"""Session registry, title formatting, and MainChatMailbox queue for Gemini Web."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.files.write import atomic_write
from gwb.tools.dispatcher import ToolError

MAIN_CHAT_PREFIX = "【主对话】"
_CHAT_ID_RE = re.compile(r"/app/([A-Za-z0-9_-]{6,})")
_APP_BASE_RE = re.compile(r"^(https?://gemini\.google\.com(?:/u/\d+)?/app)(?:[/?#]|$)", re.IGNORECASE)
_RESERVED_APP_SEGMENTS = frozenset(
    {
        "download",
        "settings",
        "extensions",
        "gems",
        "mystuff",
        "saved-info",
        "scheduled",
        "updates",
        "help",
        "faq",
        "customize",
        "app",
        "unknown",
    }
)
MAILBOX_LOCK = threading.Lock()


def _sessions_path() -> Path:
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "web_sessions.json"


def _load_sessions() -> list[dict[str, Any]]:
    path = _sessions_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_sessions(records: list[dict[str, Any]]) -> None:
    try:
        atomic_write(
            str(_sessions_path()),
            json.dumps(records[-200:], ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except OSError:
        pass


def _upsert_session(
    chat_id: str,
    *,
    parent_session: str,
    role: str,
    title: str,
    url: str,
    cdp_url: str = "",
    space_name: str = "",
) -> None:
    if not chat_id:
        return
    all_records = _load_sessions()
    prev = next((r for r in all_records if isinstance(r, dict) and r.get("chatId") == chat_id), None)
    clean_space = str(space_name or "").strip()
    raw_cdp = str(cdp_url or "").strip()
    if raw_cdp:
        clean_cdp = raw_cdp
    elif clean_space:
        clean_cdp = ""
    else:
        clean_cdp = str(prev.get("cdpUrl") or "").strip() if isinstance(prev, dict) else ""
    records = [r for r in all_records if not isinstance(r, dict) or r.get("chatId") != chat_id]
    entry: dict[str, Any] = {
        "chatId": chat_id,
        "parentSession": parent_session,
        "role": role,
        "title": title,
        "url": url,
        "updatedAt": time.time(),
    }
    if clean_cdp:
        entry["cdpUrl"] = clean_cdp
    if clean_space:
        entry["spaceName"] = clean_space
    elif not raw_cdp and isinstance(prev, dict) and str(prev.get("spaceName") or "").strip():
        entry["spaceName"] = str(prev.get("spaceName") or "").strip()
    records.append(entry)
    _save_sessions(records)


def bind_chat_cdp_url(chat_id: str, cdp_url: str, *, url: str = "") -> None:
    """Bind *chat_id* to *cdp_url* in web_sessions.json without clobbering existing title/role metadata."""
    cid = str(chat_id or "").strip()
    clean_cdp = str(cdp_url or "").strip()
    if not cid or not clean_cdp:
        return
    all_records = _load_sessions()
    prev = next((r for r in all_records if isinstance(r, dict) and r.get("chatId") == cid), None)
    records = [r for r in all_records if not isinstance(r, dict) or r.get("chatId") != cid]
    entry: dict[str, Any] = (
        dict(prev)
        if isinstance(prev, dict)
        else {
            "chatId": cid,
            "parentSession": "GWB",
            "role": "Main",
            "title": "",
            "url": url or f"https://gemini.google.com/app/{cid}",
        }
    )
    if url and (_APP_BASE_RE.match(url.strip()) or not entry.get("url")):
        entry["url"] = url
    entry["cdpUrl"] = clean_cdp
    entry["updatedAt"] = time.time()
    records.append(entry)
    _save_sessions(records)


def chat_cdp_registry() -> dict[str, str]:
    """Return {chat_id: cdp_url} aggregated from web_sessions.json and wake-jobs/*.json."""
    reg: dict[str, str] = {}
    for rec in _load_sessions():
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("chatId") or "").strip()
        cdp = str(rec.get("cdpUrl") or "").strip()
        if cid and cdp:
            reg[cid] = cdp
    wake_dir = config_dir() / "wake-jobs"
    if wake_dir.is_dir():
        for path in sorted(wake_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            cid = str(data.get("alphaChatId") or "").strip()
            cdp = str(data.get("cdpUrl") or "").strip()
            if cid and cdp:
                reg[cid] = cdp
    return reg


def resolve_chat_app_base_url(
    chat_id: str | None, fallback_url: str | None = None, default: str = "https://gemini.google.com/app"
) -> str:
    """Resolve the registered /u/N/app base URL for *chat_id*, falling back to *fallback_url*."""
    cid = str(chat_id or "").strip()
    if cid:
        for rec in _load_sessions():
            if not isinstance(rec, dict) or rec.get("chatId") != cid:
                continue
            rec_url = str(rec.get("url") or "").strip()
            if rec_url and _APP_BASE_RE.match(rec_url):
                return _app_base_url(rec_url, default)
        wake_dir = config_dir() / "wake-jobs"
        if wake_dir.is_dir():
            for path in sorted(wake_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and str(data.get("alphaChatId") or "").strip() == cid:
                    alpha_base = str(data.get("alphaBase") or "").strip()
                    if alpha_base and _APP_BASE_RE.match(alpha_base):
                        return _app_base_url(alpha_base, default)
    return _app_base_url(fallback_url, default)


def resolve_chat_cdp_url(chat_id: str | None) -> str | None:
    """Resolve the bound CDP URL for *chat_id*, or None if unbound."""
    cid = str(chat_id or "").strip()
    if not cid:
        return None
    return chat_cdp_registry().get(cid)


def _remove_sessions(chat_ids: set[str]) -> None:
    if not chat_ids:
        return
    records = [r for r in _load_sessions() if r.get("chatId") not in chat_ids]
    _save_sessions(records)


def _extract_chat_id(url: str | None) -> str | None:
    if not url:
        return None
    m = _CHAT_ID_RE.search(url)
    if not m:
        return None
    cid = m.group(1)
    if cid.lower() in _RESERVED_APP_SEGMENTS:
        return None
    return cid


def _app_base_url(url: str | None, default: str = "https://gemini.google.com/app") -> str:
    if not url:
        return default
    m = _APP_BASE_RE.match(url.strip())
    return m.group(1) if m else default


def _format_main_title(base_title: str) -> str:
    base = re.sub(r"\s+", " ", (base_title or "").strip())
    if base.startswith(MAIN_CHAT_PREFIX):
        return base[:60]
    if not base:
        return MAIN_CHAT_PREFIX
    max_base = max(4, 60 - len(MAIN_CHAT_PREFIX))
    if len(base) > max_base:
        base = base[: max_base - 1].rstrip() + "…"
    return f"{MAIN_CHAT_PREFIX}{base}"


def _format_child_title(base_title: str, parent_session: str, role: str) -> str:
    clean_parent = re.sub(r"[\[\]|\r\n]+", "", parent_session or "GWB").strip() or "GWB"
    clean_role = re.sub(r"[\[\]|\r\n]+", "", role or "Agent").strip() or "Agent"
    base = re.sub(r"\s+", " ", (base_title or "").strip())
    if base.startswith("↳ [子|") or f"[子|{clean_parent}/" in base:
        return base[:60]
    prefix = f"↳ [子|{clean_parent}/{clean_role}] "
    if len(prefix) >= 52:
        prefix = f"↳ [子|{clean_parent[:16]}/{clean_role[:12]}] "
    max_base = max(4, 60 - len(prefix))
    if not base:
        base = clean_role
    if len(base) > max_base:
        base = base[: max_base - 1].rstrip() + "…"
    return f"{prefix}{base}"


def _mailbox_path(chat_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", (chat_id or "").strip()) or "default"
    return config_dir() / "mailbox" / f"{safe}.jsonl"


def enqueue_main_chat_message(chat_id: str, sender: str, body: str) -> dict[str, Any]:
    """Append a pending callback message to the MainChatMailbox queue (idempotent per sender+body)."""
    if not chat_id or not body.strip():
        raise ToolError("chat_id and non-empty body are required")
    clean_sender = str(sender or "Agent").strip() or "Agent"
    clean_body = body.strip()
    entry = {
        "id": uuid.uuid4().hex[:8],
        "ts": time.time(),
        "sender": clean_sender,
        "body": clean_body,
    }
    path = _mailbox_path(chat_id)
    with MAILBOX_LOCK:
        existing = _read_mailbox_unlocked(path)
        for obj in existing:
            if (
                str(obj.get("sender") or "").strip() == clean_sender
                and str(obj.get("body") or "").strip() == clean_body
            ):
                return obj
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _read_mailbox_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    items: list[dict[str, Any]] = []
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("body"):
                items.append(obj)
        except json.JSONDecodeError:
            continue
    return items


def peek_mailbox_messages(chat_id: str) -> list[dict[str, Any]]:
    """Read queued messages for *chat_id* without removing them from disk."""
    path = _mailbox_path(chat_id)
    with MAILBOX_LOCK:
        return _read_mailbox_unlocked(path)


def ack_mailbox_messages(chat_id: str, sent_ids: set[str]) -> None:
    """Remove only the acknowledged message IDs from *chat_id*'s mailbox."""
    if not sent_ids:
        return
    path = _mailbox_path(chat_id)
    with MAILBOX_LOCK:
        if not path.exists():
            return
        remaining = [
            obj for obj in _read_mailbox_unlocked(path) if obj.get("id") not in sent_ids
        ]
        body = "".join(json.dumps(obj, ensure_ascii=False) + "\n" for obj in remaining)
        atomic_write(str(path), body.encode("utf-8"))


def drain_mailbox_messages(chat_id: str) -> list[dict[str, Any]]:
    """Atomically read and clear all queued messages for a main chat."""
    path = _mailbox_path(chat_id)
    with MAILBOX_LOCK:
        items = _read_mailbox_unlocked(path)
        if path.exists():
            atomic_write(str(path), b"")
    return items


_GWB_PREFIX_RE = re.compile(r"^\s*@Gemini\s+Win\s+Bridge[\s:：,，]*", re.IGNORECASE)


def coalesce_mailbox_messages(items: list[dict[str, Any]]) -> str:
    """Merge 1..N queued messages into a single appended prompt for the main chat."""
    if not items:
        return ""
    if len(items) == 1:
        item = items[0]
        body = str(item.get("body", "")).strip()
        if item.get("sender") == "AutoContinue":
            return body
        cleaned = _GWB_PREFIX_RE.sub("", body).strip() or body
        return f"@Gemini Win Bridge [子任务汇报 · {item.get('sender', 'Agent')}]\n{cleaned}"
    lines = [f"@Gemini Win Bridge [汇总 {len(items)} 条后台汇报 — 统一追加到主对话末尾]"]
    for idx, item in enumerate(items, 1):
        body = str(item.get("body", "")).strip()
        if item.get("sender") == "AutoContinue":
            lines.append(f"{idx}. {body}")
        else:
            cleaned = _GWB_PREFIX_RE.sub("", body).strip() or body
            lines.append(f"{idx}. [{item.get('sender', 'Agent')}] {cleaned}")
    return "\n\n".join(lines)
