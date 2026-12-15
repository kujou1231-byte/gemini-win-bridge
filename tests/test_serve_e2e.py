"""End-to-end serve and stdio scenarios with real processes.

W-04/W-09: a real ``python -m gwb serve`` child writes server.pid,
answers Streamable HTTP on the port it picked, refuses a second
instance and dies under ``gwb stop`` with the pid file cleared and the
port free again.  W-05/W-06: a real ``gwb stdio`` child speaks the
JSON-RPC line protocol on binary pipes and never lets a dangerous
command run.  The stdout-purity scenario is in-process instead: the
SDK's ``stdio_server`` is swapped for anyio memory streams so every
message the server writes can be validated, and nothing may print to
the real stdout.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import anyio
import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCRequest, jsonrpc_message_adapter

from gwb.cli import main
from gwb.config import Config
from gwb.context import make_context
from gwb.server.http_app import pick_port
from gwb.server.stdio_app import run_stdio_async
from gwb.single_instance import is_pid_alive, read_pid

#: Upper bound for every real-process wait below (the brief's 15 s).
_WAIT_S = 15.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_config(cfg_dir, ws, port) -> None:
    """A deterministic local-mode config.json inside *cfg_dir*."""
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "connect": "local",
                "listenPort": port,
                "workspace": [str(ws)],
                "language": "en",
                "shell": "git-bash",
            }
        ),
        encoding="utf-8",
    )


def _spawn(cfg_dir, *argv, binary=False) -> subprocess.Popen:
    """A real gwb child with its config directory redirected."""
    env = os.environ | {"GWB_CONFIG_DIR": str(cfg_dir)}
    kwargs = (
        dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if binary
        else dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                  encoding="utf-8")
    )
    return subprocess.Popen([sys.executable, "-m", "gwb", *argv], env=env, **kwargs)


def _wait_for_pid(cfg_dir, proc) -> dict:
    """Poll server.pid until it names a live pid (the brief's 15 s)."""
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        info = read_pid(cfg_dir / "server.pid")
        if info and isinstance(info.get("pid"), int) and is_pid_alive(info["pid"]):
            return info
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(
                f"the server exited early rc={proc.returncode}\n{out}\n{err}"
            )
        time.sleep(0.2)
    pytest.fail("server.pid never appeared within 15 s")


async def _wait_listening(port: int) -> None:
    """Poll /healthz until the real uvicorn listener answers."""
    deadline = time.monotonic() + _WAIT_S
    async with httpx2.AsyncClient(timeout=2.0) as hc:
        while time.monotonic() < deadline:
            try:
                res = await hc.get(f"http://127.0.0.1:{port}/healthz")
                if res.status_code == 200:
                    return
            except httpx2.HTTPError:
                pass
            await asyncio.sleep(0.2)
    pytest.fail(f"the server never answered on port {port}")


# --- serve lifecycle (W-04 / W-09 / W-10) ---------------------------------------


async def test_serve_lifecycle(ws, tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    port = pick_port(Config(workspace=[str(ws)], listen_port=_free_port()))
    _write_config(cfg_dir, ws, port)

    proc = _spawn(cfg_dir, "serve")
    try:
        info = _wait_for_pid(cfg_dir, proc)
        assert info["port"] == port
        assert info["connect"] == "local"
        await _wait_listening(port)

        async with streamable_http_client(
            f"http://127.0.0.1:{port}/mcp"
        ) as (read, write):
            async with ClientSession(read, write) as session:
                result = await session.initialize()
                assert result.server_info.name == "gemini-win-bridge"
                tools = await session.list_tools()
                assert len(tools.tools) == 35
                info_result = await session.call_tool("server_info", {})
                assert not info_result.is_error
                assert "connect" in info_result.content[0].text

        assert main(["stop"]) == 0
        proc.wait(10)
        assert not (cfg_dir / "server.pid").exists()
        # W-10: the port is bindable again right after the exit.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)


async def test_second_instance_exits_while_the_first_serves(
    ws, tmp_path, monkeypatch
):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    port = pick_port(Config(workspace=[str(ws)], listen_port=_free_port()))
    _write_config(cfg_dir, ws, port)

    first = _spawn(cfg_dir, "serve")
    try:
        info = _wait_for_pid(cfg_dir, first)
        await _wait_listening(port)

        second = _spawn(cfg_dir, "serve")
        try:
            second.wait(_WAIT_S)
            _, err = second.communicate()
            assert second.returncode == 1
            assert "already running" in err
        finally:
            if second.poll() is None:
                second.kill()
                second.wait(10)

        assert is_pid_alive(info["pid"])
        assert main(["stop"]) == 0
        first.wait(10)
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(10)


# --- stdio roundtrip (W-05 / W-06) ----------------------------------------------


def _send(proc, message: dict) -> None:
    """One JSON-RPC line into the child's stdin."""
    proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _recv(proc, want_id) -> dict:
    """The response line for request *want_id* (notifications skipped)."""
    while True:
        line = proc.stdout.readline()
        assert line, "the server closed its stdout"
        message = json.loads(line.decode("utf-8"))
        if message.get("id") == want_id:
            return message


def test_stdio_roundtrip(ws, tmp_path):
    cfg_dir = tmp_path / "cfg"
    _write_config(cfg_dir, ws, 7676)
    proc = _spawn(cfg_dir, "stdio", binary=True)
    try:
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            },
        )
        result = _recv(proc, 1)["result"]
        assert result["serverInfo"]["name"] == "gemini-win-bridge"

        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert "read_file" in json.dumps(_recv(proc, 2))

        # W-06: a dangerous command is never available in stdio mode.
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "run_command",
                    "arguments": {
                        "CommandLine": "cmd /c del /s /q C:\\x",
                        "toolSummary": "t",
                    },
                },
            },
        )
        call = _recv(proc, 3)["result"]
        assert call["isError"] is True
        assert "stdio" in call["content"][0]["text"]

        # Closing stdin ends the session; the process exits cleanly.
        proc.stdin.close()
        proc.wait(10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)


async def test_stdio_stdout_is_json_only(ws, tmp_path, monkeypatch, capsys):
    """Every stdout message is a JSONRPCMessage; no print text mixes in."""
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = Config(workspace=[str(ws)], language="en")
    ctx = make_context(cfg, dangerous_ok=False)

    # Two stream pairs stand in for the pipes: the "stdin" side carries
    # the client's requests, the "stdout" side receives the server's
    # messages.  Buffered, so a send never waits for the server.
    request_send, request_recv = anyio.create_memory_object_stream(16)
    response_send, response_recv = anyio.create_memory_object_stream(16)

    @asynccontextmanager
    async def fake_stdio(stdin=None, stdout=None):
        try:
            yield request_recv, response_send
        finally:
            await response_send.aclose()
            await request_recv.aclose()

    monkeypatch.setattr("gwb.server.stdio_app.stdio_server", fake_stdio)

    await request_send.send(
        SessionMessage(
            JSONRPCRequest(
                jsonrpc="2.0",
                id=1,
                method="initialize",
                params={
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            )
        )
    )
    server_task = asyncio.create_task(run_stdio_async(ctx))
    first = await asyncio.wait_for(response_recv.receive(), 10)
    await request_send.aclose()  # EOF: the session ends and run() returns
    await asyncio.wait_for(server_task, 10)

    messages = [first]
    async for message in response_recv:
        messages.append(message)
    assert messages
    for message in messages:
        validated = jsonrpc_message_adapter.validate_python(message.message)
        assert validated is not None
    # Nothing but the SDK's protocol ever reached the real stdout.
    assert capsys.readouterr().out == ""
