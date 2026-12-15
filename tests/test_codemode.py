"""Tests for the Code Mode execution manager and tools (Task 22b).

Almost every scenario runs a real ``python -m gwb.codemode.worker``
child through the :class:`~gwb.codemode.manager.ExecutionManager`, with
a fake dispatcher standing in for the tool set: tool calls are answered
in-process, recorded with the session they were bridged under, and the
``slow`` tool parks until the fixture's ``release`` event lets it go.
"""

import asyncio
import json
import os
import sys
import tempfile

import pytest

from gwb.codemode.manager import ExecutionManager
from gwb.config import Config
from gwb.constants import CODEMODE_LOG_CHARS
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.server.app import build_server
from gwb.tools.codemode_tools import handlers
from gwb.tools.dispatcher import Dispatcher, ToolError


class FakeDispatcher:
    """Three tools: two immediate, one parked on ``release``."""

    def __init__(self):
        self.calls = []
        self.release = asyncio.Event()

    def tool_names(self):
        return ["read_file", "write_file", "slow"]

    async def call(self, name, args, session_id=None):
        self.calls.append((name, args, session_id))
        if name == "read_file":
            return [{"type": "text", "text": "hello"}], False
        if name == "write_file":
            return [{"type": "image", "data": "AAAA", "mimeType": "image/png"}], False
        if name == "slow":
            await self.release.wait()
            return [{"type": "text", "text": "done"}], False
        raise AssertionError(name)


@pytest.fixture
async def fake():
    d = FakeDispatcher()
    return d


@pytest.fixture
async def make(fake):
    """Factory for ExecutionManagers, all torn down at the end.

    The slow tool is released first so parked calls can finish, then
    every still-running execution is cancelled and reaped: no worker
    outlives its test.
    """
    made = []

    def factory(**kwargs):
        mgr = ExecutionManager(fake, **kwargs)
        made.append(mgr)
        return mgr

    yield factory
    fake.release.set()
    for mgr in made:
        for ex in list(mgr.all()):
            if ex.status == "running":
                await mgr.cancel(ex)
            # ``done`` fires only at the very end of _finish — after the
            # worker was reaped and its transport disposed — so an
            # execution that finishes itself during this teardown must
            # not be abandoned mid-reap (its transport would leak once
            # the loop closes).
            await mgr.wait(ex, 5000)


def make_ctx(ws, tmp_path):
    """An AppContext for the tool-layer scenarios (test_app's shape)."""
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="en",
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg"), str(ws / ".ssh")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="en",
    )


async def test_roundtrip_call_print_and_result(fake, make):
    mgr = make()
    code = 't = await tools.read_file({"Path": "x"})\nprint(t)\nreturn t.upper()'
    ex = await mgr.start("sess-code", code)
    await mgr.wait(ex, 5000)
    assert ex.status == "done"
    assert ex.result == "HELLO"
    # The call was bridged under the starting session's identity.
    assert fake.calls == [("read_file", {"Path": "x"}, "sess-code")]
    assert any(line.startswith("[line 2] hello") for line in ex.logs)


async def test_image_blocks_compact_to_lengths(fake, make):
    mgr = make()
    ex = await mgr.start("s", 'return await tools.write_file({"Path": "x"})')
    await mgr.wait(ex, 5000)
    assert ex.status == "done"
    assert ex.result == [{"type": "image", "mimeType": "image/png", "bytes": 4}]


async def test_tool_call_limit(fake, make):
    mgr = make()
    ex = await mgr.start("s", 'for i in range(505):\n    await tools.read_file({})\nreturn "ok"')
    await mgr.wait(ex, 10000)
    assert ex.status == "error"
    assert "tool call limit (500)" in ex.error
    assert len(fake.calls) == 500


async def _reaped(proc, timeout_s: float = 2.0) -> None:
    """Assert *proc* is reaped (asyncio's Process has ``returncode``,
    not ``poll``) within *timeout_s* seconds."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_s
    while proc.returncode is None:
        assert loop.time() < end, "worker was not reaped"
        await asyncio.sleep(0.02)


async def test_cancel_stops_and_reaps_the_worker(fake, make):
    mgr = make()
    ex = await mgr.start("s", "await tools.slow({})")
    await asyncio.sleep(0.5)
    assert ex.status == "running"
    await mgr.cancel(ex)
    assert ex.status == "cancelled"
    # The cancel reaped the worker: no lingering process.
    await _reaped(ex.proc)


async def test_shutdown_cancels_and_reaps_running_executions(fake, make):
    """The serve-exit path leaves nothing running behind (§5.11 step 9)."""
    mgr = make()
    ex = await mgr.start("s", "await tools.slow({})")
    await asyncio.sleep(0.5)
    assert ex.status == "running"
    await mgr.shutdown()
    assert ex.status == "cancelled"
    assert ex.error == "server shutting down"
    assert mgr.running_count() == 0
    await _reaped(ex.proc)


async def test_channel_discipline(fake, make):
    mgr = make()
    ex = await mgr.start("s", 'print("x" * 3000)\n1 / 0')
    await mgr.wait(ex, 5000)
    assert ex.status == "error"
    assert "ZeroDivisionError" in ex.error
    assert any("Traceback" in line for line in ex.logs)
    assert len(ex.logs[-1]) <= CODEMODE_LOG_CHARS


async def test_static_rejections_spawn_nothing(fake, make):
    mgr = make()
    with pytest.raises(ToolError, match="rejected"):
        await mgr.start("s", "import os")
    with pytest.raises(ToolError, match="syntax error"):
        await mgr.start("s", "def (")
    assert mgr.all() == []


async def test_spawn_failure_leaves_no_ghost(fake, make, monkeypatch):
    """A failing spawn removes the registered entry again.

    The execution is registered *before* the spawn await (so parallel
    starts see it); a spawn that raises OSError must undo that
    registration or a dead start would block an execution slot forever.
    """
    async def boom(*args, **kwargs):
        raise OSError("no interpreter")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    mgr = make()
    with pytest.raises(ToolError, match="could not start the code worker"):
        await mgr.start("s", "print(1)")
    assert mgr.all() == []
    assert mgr.running_count() == 0


async def test_concurrency_limit(fake, make):
    mgr = make()
    for _ in range(6):
        await mgr.start("s", "await tools.slow({})")
    with pytest.raises(ToolError, match=r"execution limit \(6\)"):
        await mgr.start("s", "await tools.slow({})")
    assert mgr.running_count() == 6


async def test_concurrency_limit_under_parallel_starts(fake, make):
    """Eight *simultaneous* start() calls: exactly six spawn, two refused.

    MCP servers answer requests concurrently, so the gate must hold
    across in-flight spawns: each start() registers its execution
    before awaiting the subprocess, and the synchronous stretch from
    the gate check to that registration closes the race (Task 22b
    review).  The parked ``slow`` tool keeps all six workers running
    until they are cancelled — no timing dependence.
    """
    mgr = make()
    results = await asyncio.gather(
        *(mgr.start("s", "await tools.slow({})") for _ in range(8)),
        return_exceptions=True,
    )
    started = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, BaseException)]
    assert len(started) == 6
    assert len(refused) == 2
    for r in refused:
        assert isinstance(r, ToolError)
        assert "execution limit (6)" in str(r)
    assert mgr.running_count() == 6
    for ex in started:
        await mgr.cancel(ex)
    assert mgr.running_count() == 0


async def test_output_budget(fake, make):
    mgr = make(output_bytes=20000)
    ex = await mgr.start("s", 'while True:\n    print("x" * 2000)')
    await mgr.wait(ex, 10000)
    assert ex.status == "cancelled"
    assert "budget" in ex.error
    # The message reports the *configured* budget, not a hardcoded size.
    assert "(19 KB)" in ex.error


async def test_timeout(fake, make):
    mgr = make(timeout_s=1)
    ex = await mgr.start("s", "await tools.slow({})")
    await mgr.wait(ex, 5000)
    assert ex.status == "cancelled"
    assert "exceeded 1 seconds" in ex.error


async def test_retention_keeps_the_last_32(fake, make):
    mgr = make()
    first = await mgr.start("s", "print(1)")
    await mgr.wait(first, 5000)
    for _ in range(32):
        ex = await mgr.start("s", "print(1)")
        await mgr.wait(ex, 5000)
        assert ex.status == "done", ex.error
    assert len(mgr.all()) == 32
    assert mgr.get(first.id) is None


async def test_worker_environment_is_minimal(fake, make, monkeypatch):
    captured = {}
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        if "env" not in captured:
            captured.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    mgr = make()
    ex = await mgr.start("s", "print(1)")
    await mgr.wait(ex, 5000)
    expected = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8"}
    if sys.platform == "win32":
        # asyncio in the child needs WSAStartup, which needs SystemRoot
        # (Task 22a review); SystemDrive travels with it.  TEMP/TMP go
        # along because a frozen one-file worker re-executes the exe and
        # the PyInstaller bootloader extracts itself under the base
        # GetTempPathW resolves from them (Task 29 smoke).
        expected["SystemRoot"] = os.environ.get("SystemRoot", "")
        expected["SystemDrive"] = os.environ.get("SystemDrive", "")
        for var in ("TEMP", "TMP"):
            if os.environ.get(var):
                expected[var] = os.environ[var]
    assert captured["env"] == expected
    assert captured["cwd"] == tempfile.gettempdir()
    assert ex.status == "done"


async def test_tool_layer_handlers(fake, make, ws, tmp_path):
    ctx = make_ctx(ws, tmp_path)
    ctx.executions = make()
    dispatcher = Dispatcher(ctx, handlers())
    blocks, err = await dispatcher.call(
        "execute", {"code": "print(1)\nreturn 2"}, "sess-tool"
    )
    assert err is False
    data = json.loads(blocks[0]["text"])
    assert data["status"] == "done"
    assert data["result"] == 2
    blocks, err = await dispatcher.call(
        "poll_execution", {"execution_id": "nope"}, "sess-tool"
    )
    assert err is True
    assert "unknown execution_id" in blocks[0]["text"]
    # Cancelling a finished execution reports its state, not an error.
    blocks, err = await dispatcher.call(
        "cancel_execution", {"execution_id": data["execution_id"]}, "sess-tool"
    )
    assert err is False
    assert json.loads(blocks[0]["text"])["status"] == "done"


async def test_execute_refused_without_a_manager(ws, tmp_path):
    ctx = make_ctx(ws, tmp_path)  # executions stays None
    dispatcher = Dispatcher(ctx, handlers())
    blocks, err = await dispatcher.call("execute", {"code": "print(1)"}, "sess-tool")
    assert err is True
    assert "not available" in blocks[0]["text"]


def test_build_server_attaches_the_execution_manager(ws, tmp_path):
    ctx = make_ctx(ws, tmp_path)
    _, dispatcher = build_server(ctx)
    assert isinstance(ctx.executions, ExecutionManager)
    assert ctx.executions.dispatcher is dispatcher
    assert {"execute", "poll_execution", "cancel_execution"} <= set(
        dispatcher.tool_names()
    )
