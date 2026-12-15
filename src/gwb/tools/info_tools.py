"""Handler for the ``server_info`` tool."""

from __future__ import annotations

import json

from gwb.context import AppContext
from gwb.runtime.session import is_readonly_endpoint
from gwb.tools.dispatcher import Handler, text


async def _server_info(ctx: AppContext, args: dict) -> list[dict]:
    port = ctx.port if ctx.port is not None else ctx.config.listen_port
    readonly = is_readonly_endpoint()
    suffix = "/mcp/readonly" if readonly else "/mcp"
    info: dict = {
        "connect": ctx.config.connect,
        "local_url": f"http://127.0.0.1:{port}{suffix}",
        "public_url": (
            f"{ctx.public_url.rstrip('/')}/readonly"
            if readonly and ctx.public_url
            else ctx.public_url
        ),
        "workspace": list(ctx.config.workspace),
    }
    if readonly:
        info["readonly"] = True
    if getattr(ctx.config, "unrestricted_paths", False):
        info["unrestricted_paths"] = True
    return [text(json.dumps(info, ensure_ascii=False))]


def handlers() -> dict[str, Handler]:
    """The info tool handlers, keyed by tool name."""
    return {"server_info": _server_info}
