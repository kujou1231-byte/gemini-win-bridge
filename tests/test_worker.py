"""Tests for the Code Mode worker: real subprocesses over the JSON-line protocol.

Every scenario runs the actual ``python -m gwb.codemode.worker`` child process:
stdout carries only protocol lines, every snippet print goes to stderr with a
``[line N]`` prefix, and tool calls are answered by the harness.
"""

import asyncio
import os
import sys

from gwb.codemode.protocol import dump, load
from gwb.commands.terminate import dispose

TOOLS = ("read_file", "write_file")

# The worker needs the OS directories (Windows asyncio/WSAStartup requires
# SystemRoot) plus a UTF-8 stdio encoding; nothing else from the environment.
CHILD_ENV = {"PATH": os.environ["PATH"], "PYTHONIOENCODING": "utf-8",
             "SystemRoot": os.environ["SystemRoot"],
             "SystemDrive": os.environ.get("SystemDrive", "")}


def _hello(name, args):
    return True, "hello"


async def run_worker(code, tools=TOOLS, respond=None):
    """Start the worker, feed it *code*, answer its calls; collect the run.

    Returns ``(last_msg, stderr_text, stdout_lines)`` where the last message is
    the final ``result``/``error`` protocol line (``{}`` if stdout hit EOF).
    """
    if respond is None:
        respond = _hello
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "gwb.codemode.worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=CHILD_ENV,
    )
    proc.stdin.write(dump({"code": code, "tools": list(tools)}).encode("utf-8"))
    await proc.stdin.drain()
    lines = []
    last = {}
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            break
        msg = load(raw)
        lines.append(msg)
        if msg.get("op") == "call":
            ok, value = respond(msg["name"], msg["args"])
            resp = {"id": msg["id"], "ok": ok}
            resp["value" if ok else "error"] = value
            proc.stdin.write(dump(resp).encode("utf-8"))
            await proc.stdin.drain()
        else:
            last = msg
            if msg.get("op") in ("result", "error"):
                break
    _, stderr = await proc.communicate()
    # The transport of an exited process is never closed by asyncio
    # itself; without this a garbage-collected one can surface as an
    # "Event loop is closed" unraisable in a later, unrelated test.
    dispose(proc)
    return last, stderr.decode("utf-8", "replace"), lines


async def test_call_roundtrip_and_log_line():
    code = 't = await tools.read_file({"Path": "x"})\nprint(t)\nreturn t.upper()'
    last, stderr, lines = await run_worker(code)
    assert last["op"] == "result"
    assert last["value"] == "HELLO"
    assert len(lines) == 2
    assert [m["op"] for m in lines] == ["call", "result"]
    assert lines[0]["args"] == {"Path": "x"}
    assert lines[0]["id"] == 1
    assert "[line 2] hello" in stderr


async def test_print_line_and_none_result():
    last, stderr, lines = await run_worker("print(6*7)")
    assert "[line 1] 42" in stderr
    assert last["op"] == "result"
    assert last["value"] is None


async def test_sequential_multi_call():
    # The sandbox does not allow asyncio, so snippets cannot use gather for
    # concurrency; sequential awaits are the supported multi-call shape.
    code = ('a = await tools.read_file({"Path": "a"})\n'
            'b = await tools.write_file({"Path": "b"})\n'
            'return a + b')
    last, stderr, lines = await run_worker(code)
    calls = [m for m in lines if m.get("op") == "call"]
    assert [c["id"] for c in calls] == [1, 2]
    assert last["op"] == "result"
    assert last["value"] == "hellohello"


async def test_kwargs_form():
    last, stderr, lines = await run_worker('await tools.read_file(Path="x")')
    calls = [m for m in lines if m.get("op") == "call"]
    assert calls[0]["args"] == {"Path": "x"}


async def test_tool_error_propagation():
    code = ('try:\n    await tools.read_file({})\n'
            'except RuntimeError as e:\n    print(str(e))\nreturn "handled"')

    def respond(name, args):
        return False, "outside workspace"

    last, stderr, lines = await run_worker(code, respond=respond)
    assert "outside workspace" in stderr
    assert last["op"] == "result"
    assert last["value"] == "handled"


async def test_channel_discipline():
    last, stderr, lines = await run_worker('print("x" * 3000)\n1 / 0')
    assert len(lines) == 1
    assert lines[0]["op"] == "error"
    assert "ZeroDivisionError" in lines[0]["text"]
    assert "Traceback" in stderr


async def test_call_limit():
    code = 'for i in range(505):\n    await tools.read_file({})\nreturn "ok"'
    last, stderr, lines = await run_worker(code)
    assert last["op"] == "error"
    assert "tool call limit (500)" in last["text"]
    assert len(lines) == 501


async def test_second_validation_rejects():
    for code in ("import os", "def f(): pass"):
        last, stderr, lines = await run_worker(code)
        assert len(lines) == 1
        assert lines[0]["op"] == "error"
        assert "safety check" in lines[0]["text"]


async def test_syntax_error():
    last, stderr, lines = await run_worker("def (")
    assert len(lines) == 1
    assert lines[0]["op"] == "error"
    assert "syntax error" in lines[0]["text"]


async def test_namespace_print_falls_back_to_repr():
    last, stderr, lines = await run_worker("return print")
    assert last["op"] == "result"
    assert isinstance(last["value"], str)
    assert "_print" in last["value"]


async def test_namespace_sys_rejected():
    last, stderr, lines = await run_worker("return sys")
    assert len(lines) == 1
    assert lines[0]["op"] == "error"
    assert "safety check" in lines[0]["text"]


async def test_namespace_json():
    last, stderr, lines = await run_worker("return json.dumps([1])")
    assert last["op"] == "result"
    assert last["value"] == "[1]"


async def test_env_isolation():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "gwb.codemode.worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": "", "PYTHONIOENCODING": "utf-8", "SystemRoot": os.environ["SystemRoot"],
             "SystemDrive": os.environ.get("SystemDrive", "")},
    )
    header = dump({"code": 'print("ok")', "tools": list(TOOLS)}).encode("utf-8")
    stdout, stderr = await proc.communicate(header)
    dispose(proc)
    text = stderr.decode("utf-8", "replace")
    assert proc.returncode == 0, text
    lines = [load(raw) for raw in stdout.splitlines() if raw]
    assert lines and lines[-1]["op"] == "result", text
    assert "ok" in text


async def test_broken_header_exit_code():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "gwb.codemode.worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=CHILD_ENV,
    )
    await proc.communicate(b"not json\n")
    dispose(proc)
    assert proc.returncode == 2
