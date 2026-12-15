"""Proactive user notifications via Windows Toast and optional webhooks."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools.dispatcher import Handler, ToolError, text
from gwb.web.notify import notify_message


def _load_webhook_url() -> str | None:
    cfg_file = config_dir() / "notify.json"
    if not cfg_file.is_file():
        return None
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    url = data.get("webhookUrl")
    return url.strip() if isinstance(url, str) and url.strip() else None


def _send_webhook(webhook_url: str, title: str, body: str) -> str:
    parsed = urlparse(webhook_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ToolError("Webhook URL must be a valid http:// or https:// URL")
    low = webhook_url.lower()
    full_text = f"{title}\n{body}".strip()
    if "feishu" in low or "larksuite" in low:
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": full_text}}
    else:
        payload = {"msgtype": "text", "text": {"content": full_text}}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    host = (parsed.hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=15) as resp:
            return f"webhook HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise ToolError(f"Webhook HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise ToolError(f"Webhook failed: {exc}") from exc


async def _handle_notify_user(ctx: AppContext, args: dict) -> list[dict]:
    title = str(args.get("Title") or "").strip()
    body = str(args.get("Body") or "").strip()
    if not title or not body:
        raise ToolError("Title and Body are required")
    channel = str(args.get("Channel") or "toast").strip().lower()
    if channel not in ("toast", "webhook", "all"):
        raise ToolError("Channel must be one of: toast, webhook, all")
    url = str(args.get("Url") or ctx.web_base or "http://127.0.0.1:7676/web").strip()

    sent: list[str] = []
    if channel in ("toast", "all"):
        notify_message(title, body, url, audit=ctx.audit)
        sent.append("toast")
    if channel in ("webhook", "all"):
        webhook_url = _load_webhook_url()
        if not webhook_url:
            raise ToolError(
                f"未配置 Webhook：请创建 {config_dir() / 'notify.json'} "
                '({"webhookUrl": "https://..."})。'
            )
        res = await asyncio.to_thread(_send_webhook, webhook_url, title, body)
        sent.append(res)
    return [text("Notification dispatched: " + ", ".join(sent))]


def handlers() -> dict[str, Handler]:
    return {"notify_user": _handle_notify_user}
