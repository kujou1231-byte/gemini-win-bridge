"""HTTP/HTTPS fetch tool for public web pages, APIs, and local loopback services."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

from gwb.context import AppContext
from gwb.files.write import atomic_write
from gwb.runtime.session import current_session_id
from gwb.tools._http_util import build_url_opener, is_loopback_host
from gwb.tools.dispatcher import Handler, ToolError, opt_int, text
from gwb.tools.file_tools import check_confinement, claim_or_raise, record_write_claim


_MAX_FETCH_BYTES = 2 * 1024 * 1024


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript") and self._skip > 0:
            self._skip -= 1
        elif low in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        joined = html.unescape("".join(self._chunks))
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def _blocked_ip_reason(ip_str: str) -> str | None:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
        or ip.is_multicast
    ):
        return f"non-public IP address ({ip})"
    return None


def _validate_target_url(ctx: AppContext, parsed) -> None:
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ToolError("Url must be a valid http:// or https:// URL")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if 9222 <= port <= 9299 or port == int(ctx.config.listen_port):
        raise ToolError(f"web_fetch refuses internal control port {port}")
    if getattr(ctx.config, "connect", "local") != "local":
        host = parsed.hostname.strip().lower().strip("[]")
        if is_loopback_host(host):
            raise ToolError(f"web_fetch refuses loopback target {host} outside connect='local' mode")
        if (reason := _blocked_ip_reason(host)) is not None:
            raise ToolError(f"web_fetch refuses {reason}")
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            ip_str = str(info[4][0]).split("%")[0]
            if (reason := _blocked_ip_reason(ip_str)) is not None:
                raise ToolError(f"web_fetch refuses {host} resolving to {reason}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_target_url(self._ctx, urlparse(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_sync(ctx: AppContext, args: dict) -> str:
    raw_url = str(args.get("Url") or "").strip()
    parsed = urlparse(raw_url)
    _validate_target_url(ctx, parsed)

    method = str(args.get("Method") or "GET").strip().upper()
    if method not in ("GET", "POST", "HEAD"):
        raise ToolError("Method must be GET, POST, or HEAD")

    save_to = args.get("SaveTo")
    has_save_to = isinstance(save_to, str) and bool(save_to.strip())
    if ctx.config.emergency_readonly and (method == "POST" or has_save_to):
        raise ToolError("emergency read-only mode is active")

    real_save: str | None = None
    sid: str | None = None
    if has_save_to:
        real_save = ctx.guard.resolve_write(save_to.strip())
        check_confinement(ctx, real_save, write=True)
        sid = current_session_id()
        claim_or_raise(ctx, real_save, sid)

    max_chars = opt_int(args, "MaxChars", 12000) or 12000
    if not 200 <= max_chars <= 40000:
        raise ToolError("MaxChars must be between 200 and 40000")
    timeout_s = opt_int(args, "TimeoutSec", 20) or 20
    if not 2 <= timeout_s <= 60:
        raise ToolError("TimeoutSec must be between 2 and 60")

    headers = {"User-Agent": "gemini-win-bridge/web_fetch"}
    raw_headers = args.get("Headers")
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            headers[str(k)] = str(v)

    body_bytes: bytes | None = None
    if args.get("Body") is not None:
        body_bytes = str(args["Body"]).encode("utf-8")

    bypass = args.get("BypassProxy")
    opener = build_url_opener(
        parsed.hostname or "",
        bypass_proxy=None if bypass is None else bool(bypass),
        extra_handlers=(_SafeRedirectHandler(ctx),),
    )
    req = urllib.request.Request(raw_url, data=body_bytes, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            raw = b"" if method == "HEAD" else resp.read(_MAX_FETCH_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = exc.code
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        raw = exc.read(64 * 1024)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"web_fetch failed: {exc}") from exc

    oversized = len(raw) > _MAX_FETCH_BYTES
    if oversized:
        if has_save_to:
            raise ToolError("web_fetch response exceeded 2MB SaveTo limit; refusing to write truncated file")
        raw = raw[:_MAX_FETCH_BYTES]

    if real_save is not None:
        Path(real_save).parent.mkdir(parents=True, exist_ok=True)
        atomic_write(real_save, raw)
        record_write_claim(ctx, real_save, sid or "")

    decoded = raw.decode("utf-8", errors="replace")
    if "html" in ctype.lower():
        extractor = _TextExtractor()
        extractor.feed(decoded)
        body_text = extractor.get_text()
    else:
        body_text = decoded

    truncated = len(body_text) > max_chars
    snippet = body_text[:max_chars]
    if truncated:
        snippet += f"\n\n...(truncated, total {len(body_text)} chars)"
    return f"HTTP {status} ({ctype or 'unknown'})\n\n{snippet}"


async def _handle_web_fetch(ctx: AppContext, args: dict) -> list[dict]:
    return [text(await asyncio.to_thread(_fetch_sync, ctx, args))]


def handlers() -> dict[str, Handler]:
    return {"web_fetch": _handle_web_fetch}
