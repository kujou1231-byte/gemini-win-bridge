"""In-process Streamable HTTP tests (no real sockets, design §5.11).

The SDK's ``session_manager.run()`` starts through the Starlette
lifespan, which ``ASGITransport`` never triggers — so every test holds
``app.router.lifespan_context(app)`` open for as long as it talks to
the app, exactly like the brief's fixture prescribes.  The mounted
stack is an async context manager *entered inside the test's own
task*: anyio's cancel scopes (the session manager, the streamable
client) are task-bound, and a pytest-asyncio fixture would tear them
down from a different task.  ``pick_port`` and ``allowed_hosts_for``
are plain unit scenarios on real sockets.
"""

from __future__ import annotations

import json
import socket
from contextlib import asynccontextmanager

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gwb.config import Config, ConfigError
from gwb.context import AppContext, make_context
from gwb.files.paths import PathError
from gwb.server.http_app import (
    allowed_hosts_for,
    build_http_app,
    pick_port,
)

#: Base URL of the in-process app.  ASGITransport never opens a socket,
#: but the Host header must carry a port — the SDK's loopback allowlist
#: matches ``127.0.0.1:*``, not the bare host name.
_BASE_URL = "http://127.0.0.1:7676"


def _config(ws, **kw) -> Config:
    """A deterministic local-mode config rooted at *ws*."""
    base = dict(connect="local", workspace=[str(ws)], language="en")
    base.update(kw)
    return Config(**base)


@asynccontextmanager
async def _mounted(ws, tmp_path, monkeypatch, cfg=None):
    """App plus live lifespan, ASGI client and initialized session.

    Yields ``(session, http_client, ctx)`` — the same wiring
    :func:`gwb.cli.cmd_serve` builds, minus the process.
    """
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = cfg or _config(ws)
    ctx = make_context(cfg)
    app = build_http_app(ctx, cfg)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=_BASE_URL
        ) as hc:
            async with streamable_http_client(
                f"{_BASE_URL}/mcp", http_client=hc
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session, hc, ctx


@pytest.fixture
def client(ws, tmp_path, monkeypatch):
    """The brief's client, as a factory: ``async with client() as (s, hc, ctx)``.

    A zero-argument call mounts the default local-mode app; pass a
    :class:`Config` to vary language or connect mode.
    """

    def mount(cfg: Config | None = None):
        return _mounted(ws, tmp_path, monkeypatch, cfg)

    return mount


# --- initialize / instructions --------------------------------------------------


async def test_initialize_succeeds(client, ws):
    async with client() as (session, _, _):
        result = await session.initialize()
        assert result.server_info.name == "gemini-win-bridge"
        assert str(ws) in result.instructions


async def test_instructions_carry_the_absolute_path_rule(client, ws):
    """The zh instructions name the workspace roots and the rule (W-05)."""
    async with client(_config(ws, language="zh")) as (session, _, _):
        result = await session.initialize()
        assert str(ws) in result.instructions
        assert "绝对 Windows 路径" in result.instructions


# --- tools/list / tools/call ----------------------------------------------------


async def test_list_tools_twelve_sanitized_schemas(client):
    async with client() as (session, _, _):
        result = await session.list_tools()
        assert len(result.tools) == 35
        for tool in result.tools:
            schema = json.dumps(tool.input_schema)
            assert '"title"' not in schema
            assert '"anyOf"' not in schema
            assert '"$ref"' not in schema


async def test_server_info_over_http(client):
    async with client() as (session, _, _):
        result = await session.call_tool("server_info", {})
        assert not result.is_error
        assert "connect" in result.content[0].text


async def test_write_outside_workspace_is_rejected(client):
    async with client() as (session, _, _):
        result = await session.call_tool(
            "write_file", {"Path": "C:/outside.txt", "Content": "x"}
        )
        assert result.is_error


async def test_read_file_lines_are_numbered(client, ws):
    (ws / "a.txt").write_text("hello\nfoo\n", encoding="utf-8")
    async with client() as (session, _, _):
        result = await session.call_tool("read_file", {"Path": str(ws / "a.txt")})
        assert not result.is_error
        assert result.content[0].text.startswith("1\t")


async def test_calls_land_in_the_audit_log_under_the_http_session(client):
    """The SDK's Mcp-Session-Id reaches the audit log (§5.0)."""
    async with client() as (session, _, ctx):
        await session.call_tool("server_info", {})
        entry = ctx.audit.recent()[-1]
        assert entry["session"]
        assert entry["session"] != "stateless"


# --- /healthz -------------------------------------------------------------------


async def test_healthz_local(client):
    async with client() as (_, hc, _):
        res = await hc.get("/healthz")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["connect"] == "local"
        assert isinstance(body["workspace"], list) and body["workspace"]
        assert body["version"]


async def test_healthz_hides_the_workspace_in_remote_mode(client, ws):
    async with client(_config(ws, connect="tailscale")) as (_, hc, _):
        res = await hc.get("/healthz")
        assert res.status_code == 200
        body = res.json()
        assert body["connect"] == "tailscale"
        assert body["workspace"] is None


# --- transport-level behavior ---------------------------------------------------


async def test_get_mcp_without_accept_is_rejected(client):
    async with client() as (_, hc, _):
        res = await hc.get("/mcp")
        assert 400 <= res.status_code < 500


async def test_dns_rebinding_host_is_rejected(client):
    """Local mode: only the SDK's loopback allowlist answers (§2.7)."""
    async with client() as (_, hc, _):
        res = await hc.get("/mcp", headers={"Host": "evil.example"})
        assert 400 <= res.status_code < 500


# --- pick_port / allowed_hosts_for ----------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def port_base():
    """A just-freed listen_port base, so the scenarios start clean."""
    return _free_port()


def _hold(port: int) -> socket.socket:
    """A listening socket occupying *port*."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    return sock


def test_pick_port_skips_the_busy_port(ws, port_base):
    cfg = _config(ws, listen_port=port_base)
    holder = _hold(port_base)
    try:
        assert pick_port(cfg) == port_base + 1
    finally:
        holder.close()


def test_pick_port_raises_when_all_attempts_are_busy(ws, port_base):
    cfg = _config(ws, listen_port=port_base)
    holders = [_hold(port_base + offset) for offset in range(10)]
    try:
        with pytest.raises(ConfigError) as excinfo:
            pick_port(cfg)
        assert "busy" in str(excinfo.value).lower()
    finally:
        for sock in holders:
            sock.close()


def test_allowed_hosts_for_loopback_without_hostnames_is_none(ws):
    assert allowed_hosts_for(_config(ws), []) is None


def test_allowed_hosts_for_non_loopback_lists_the_hostnames(ws):
    cfg = _config(ws, connect="public")
    assert cfg.bind_host() == "0.0.0.0"
    settings = allowed_hosts_for(cfg, ["x.ts.net"])
    assert "x.ts.net:*" in settings.allowed_hosts
    assert "127.0.0.1:*" in settings.allowed_hosts
    assert "https://x.ts.net" in settings.allowed_origins
    assert "https://gemini.google.com" in settings.allowed_origins


def test_allowed_hosts_for_loopback_with_hostnames_is_not_none(ws):
    """A tunnel hostname on a loopback bind still needs the allowlist."""
    settings = allowed_hosts_for(_config(ws), ["x.ts.net"])
    assert settings is not None
    assert "x.ts.net:*" in settings.allowed_hosts


# --- the context factory --------------------------------------------------------


def test_make_context_wires_the_runtime(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = make_context(_config(ws))
    assert isinstance(ctx, AppContext)
    assert ctx.dangerous_ok is True
    assert ctx.port is None
    assert ctx.executions is None
    assert ctx.web_base == "http://127.0.0.1:7676/web"
    # the config dir itself is blacklisted for the file tools
    with pytest.raises(PathError):
        ctx.guard.resolve_write(str(tmp_path / "cfg" / "config.json"))


def test_make_context_stdio_disables_dangerous_commands(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = _config(ws, listen_port=9000)
    ctx = make_context(cfg, dangerous_ok=False, public_url="https://x.example")
    assert ctx.dangerous_ok is False
    assert ctx.public_url == "https://x.example"
    assert ctx.web_base == "http://127.0.0.1:9000/web"


async def test_unknown_mcp_session_id_auto_resumes_without_404(client):
    async with client() as (_, hc, ctx):
        sid = "deadbeef12345678"
        res = await hc.post(
            "/mcp",
            headers={
                "Mcp-Session-Id": sid,
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "server_info", "arguments": {}},
            },
        )
        assert res.status_code == 200
        assert "7676" in res.text
        entry = ctx.audit.recent()[-1]
        assert entry["session"] == sid

        del_res = await hc.delete(
            "/mcp",
            headers={"Mcp-Session-Id": "never-seen-session-01"},
        )
        assert del_res.status_code == 200


async def test_unauthenticated_chunked_delete_drains_body_on_401(ws, tmp_path, monkeypatch):
    from gwb.auth.provider import BridgeProvider

    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = _config(ws, connect="tailscale")
    ctx = make_context(cfg)
    provider = BridgeProvider(tmp_path / "clients.json", tmp_path / "tokens.dat")
    app = build_http_app(
        ctx,
        cfg,
        issuer_url="https://example.ts.net",
        provider=provider,
        hostnames=["example.ts.net"],
    )

    chunks = [
        {"type": "http.request", "body": b"ignored-", "more_body": True},
        {"type": "http.request", "body": b"tail", "more_body": False},
    ]
    received_idx = 0
    sent_messages = []

    async def fake_receive():
        nonlocal received_idx
        if received_idx < len(chunks):
            msg = chunks[received_idx]
            received_idx += 1
            return msg
        return {"type": "http.disconnect"}

    async def fake_send(msg):
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "DELETE",
        "scheme": "https",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [(b"host", b"example.ts.net"), (b"mcp-session-id", b"old-sid")],
        "server": ("example.ts.net", 443),
    }

    async with app.router.lifespan_context(app):
        await app(scope, fake_receive, fake_send)

    start_msg = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start_msg["status"] == 401
    assert received_idx == len(chunks)


def test_pick_port_public_mode_does_not_drift(ws, port_base, monkeypatch):
    monkeypatch.setattr("gwb.server.http_app.time.sleep", lambda _s: None)
    cfg = _config(ws, connect="public", listen_port=port_base, public_base_url="https://example.test")
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("0.0.0.0", port_base))
    holder.listen(1)
    try:
        with pytest.raises(ConfigError):
            pick_port(cfg)
    finally:
        holder.close()
