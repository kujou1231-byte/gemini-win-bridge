"""Bridge local configured MCP servers (stdio / Streamable HTTP) into gwb."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools.dispatcher import Handler, ToolError, opt_int, text

ANTIGRAVITY_MCP_CONFIG = Path.home() / ".gemini" / "antigravity" / "mcp_config.json"


def _load_servers() -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for path in (ANTIGRAVITY_MCP_CONFIG, config_dir() / "mcp_servers.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            for name, cfg in servers.items():
                if isinstance(name, str) and isinstance(cfg, dict):
                    merged[name] = cfg
    return merged


@asynccontextmanager
async def _open_session(cfg: dict[str, Any]):
    url = cfg.get("serverUrl") or cfg.get("url")
    if isinstance(url, str) and url.strip():
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ToolError("MCP server URL must be a valid http:// or https:// URL")
        async with streamable_http_client(url.strip()) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
        return

    command = cfg.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("MCP server config must specify 'command' or 'serverUrl'/'url'")
    raw_args = cfg.get("args") or []
    args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
    env = dict(os.environ)
    raw_env = cfg.get("env")
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            env[str(k)] = str(v)
    cwd = cfg.get("cwd") if isinstance(cfg.get("cwd"), str) else None
    params = StdioServerParameters(command=command.strip(), args=args, env=env, cwd=cwd)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def _format_servers(servers: dict[str, dict[str, Any]]) -> str:
    if not servers:
        return "No MCP servers configured."
    lines = [f"Configured MCP servers ({len(servers)}):"]
    for name, cfg in sorted(servers.items()):
        url = cfg.get("serverUrl") or cfg.get("url")
        if url:
            lines.append(f"- {name} [http]: {url}")
        else:
            cmd = cfg.get("command", "")
            args = " ".join(str(a) for a in (cfg.get("args") or [])[:4])
            lines.append(f"- {name} [stdio]: {cmd} {args}".rstrip())
    return "\n".join(lines)


def _convert_blocks(result: Any) -> list[dict]:
    blocks: list[dict] = []
    for item in getattr(result, "content", []) or []:
        ctype = getattr(item, "type", "")
        if ctype == "image":
            blocks.append(
                {
                    "type": "image",
                    "data": str(getattr(item, "data", "")),
                    "mimeType": str(getattr(item, "mimeType", "image/png")),
                }
            )
        elif ctype == "text":
            blocks.append(text(str(getattr(item, "text", ""))))
        else:
            blocks.append(text(str(item)))
    if not blocks:
        blocks.append(text("(empty tool result)"))
    return blocks


async def _handle_mcp_bridge(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "list_servers").strip().lower()
    servers = _load_servers()

    if action == "list_servers":
        return [text(_format_servers(servers))]

    server_name = str(args.get("Server") or "").strip()
    if not server_name or server_name not in servers:
        raise ToolError(f"unknown MCP server: {server_name!r}")
    cfg = servers[server_name]
    timeout_s = opt_int(args, "TimeoutSec", 30) or 30
    if not 5 <= timeout_s <= 90:
        raise ToolError("TimeoutSec must be between 5 and 90")

    if action == "list_tools":
        if ctx.config.emergency_readonly and not (cfg.get("serverUrl") or cfg.get("url")):
            raise ToolError("emergency read-only mode is active")
        async def _list() -> list[dict]:
            async with _open_session(cfg) as session:
                res = await session.list_tools()
                tools = getattr(res, "tools", []) or []
                lines = [f"Tools on {server_name} ({len(tools)}):"]
                for tool in tools:
                    desc = (getattr(tool, "description", None) or "").strip().replace("\n", " ")[:120]
                    lines.append(f"- {tool.name}" + (f": {desc}" if desc else ""))
                return [text("\n".join(lines))]

        try:
            return await asyncio.wait_for(_list(), timeout=timeout_s)
        except TimeoutError as exc:
            raise ToolError(f"timed out listing tools on {server_name} after {timeout_s}s") from exc

    if action == "call_tool":
        if ctx.config.emergency_readonly:
            raise ToolError("emergency read-only mode is active")
        tool_name = str(args.get("Tool") or "").strip()
        if not tool_name:
            raise ToolError("Tool is required for Action=call_tool")
        raw_call_args = args.get("Arguments")
        if raw_call_args is None:
            call_args: dict[str, Any] = {}
        elif isinstance(raw_call_args, str):
            try:
                parsed = json.loads(raw_call_args)
            except json.JSONDecodeError as exc:
                raise ToolError(f"Arguments JSON error: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ToolError("Arguments JSON must decode to an object")
            call_args = parsed
        elif isinstance(raw_call_args, dict):
            call_args = raw_call_args
        else:
            raise ToolError("Arguments must be an object or JSON string")

        async def _call() -> list[dict]:
            async with _open_session(cfg) as session:
                res = await session.call_tool(tool_name, arguments=call_args)
                blocks = _convert_blocks(res)
                if getattr(res, "isError", False):
                    msg = "\n".join(b["text"] for b in blocks if b.get("type") == "text") or "MCP tool error"
                    raise ToolError(msg)
                return blocks

        try:
            return await asyncio.wait_for(_call(), timeout=timeout_s)
        except TimeoutError as exc:
            raise ToolError(f"timed out calling {server_name}.{tool_name} after {timeout_s}s") from exc

    raise ToolError("Action must be one of: list_servers, list_tools, call_tool")


def handlers() -> dict[str, Handler]:
    return {"mcp_bridge": _handle_mcp_bridge}
