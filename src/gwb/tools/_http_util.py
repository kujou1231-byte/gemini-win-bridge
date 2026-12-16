"""Shared HTTP / loopback URL and proxy helpers."""

from __future__ import annotations

import os
import urllib.request

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if *host* refers to the local loopback interface."""
    return (host or "").strip().lower().strip("[]") in _LOOPBACK_HOSTS


def should_bypass_proxy(host: str) -> bool:
    """Return True if *host* is loopback or matched by NO_PROXY/no_proxy."""
    if is_loopback_host(host):
        return True
    low = (host or "").strip().lower().strip("[]")
    raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in raw_no_proxy.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        trimmed = entry.lstrip(".")
        if low == trimmed or low.endswith("." + trimmed):
            return True
    return False


def build_url_opener(
    host: str,
    *,
    bypass_proxy: bool | None = None,
    extra_handlers: tuple[urllib.request.BaseHandler, ...] = (),
) -> urllib.request.OpenerDirector:
    """Build a urllib opener bypassing system proxies for loopback / NO_PROXY hosts."""
    bypass = should_bypass_proxy(host) if bypass_proxy is None else bool(bypass_proxy)
    handlers: list[urllib.request.BaseHandler] = list(extra_handlers)
    if bypass:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)
