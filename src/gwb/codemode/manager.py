"""Code Mode execution manager: worker lifecycle and tool-call bridging.

Each execution is one ``gwb.codemode.worker`` subprocess.  :meth:`start`
validates the snippet with the same static checks the worker applies,
spawns the child with a minimal environment and hands it the snippet
over stdin.  The worker's tool calls come back as ``{"op": "call", ...}``
protocol lines and are answered through the very same
:class:`~gwb.tools.dispatcher.Dispatcher` every other entrance uses —
under the *starting* session's identity, so the audit log shows each
call under the session that ran the snippet (design §5.0).

Limits (§5.1): one shared 10 MB output budget per execution counting
every result line and stderr byte — a worker can emit arbitrarily large
result lines, so the pipe reader's limit is set above the budget and a
line that overruns even that is reported as over budget, never as a
crash — a wall-clock timeout, at most 6 concurrent executions (the
64-tool-call cap is enforced worker-side) and a retention window of 32
finished executions.

A finished worker blocks reading the channel until EOF (Task 22a
review), so :meth:`_finish` closes the child's stdin and gives it a
short grace period to exit on its own; :func:`terminate_tree` is the
fallback, and the stderr reader gets a last bounded moment to drain
what is still buffered so the logs are complete before the execution
is reported finished.
"""

import asyncio
import os
import secrets
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from gwb.codemode.protocol import dump, load
from gwb.codemode.sandbox import SnippetRejected, Validator, parse_snippet
from gwb.commands import runner
from gwb.commands.terminate import dispose, terminate_tree
from gwb.constants import (
    CODEMODE_KEEP,
    CODEMODE_LOG_CHARS,
    CODEMODE_LOG_MAX,
    CODEMODE_MAX_CONCURRENT,
    CODEMODE_OUTPUT_BYTES,
    CODEMODE_TIMEOUT_S,
)
from gwb.tools.dispatcher import ToolError, suppress_turn_count

#: Bytes of slack a protocol line may occupy in the pipe reader above the
#: output budget before ``readline`` gives up on it.  A line that big is
#: always over budget, so the overrun is simply reported as such.
_LINE_SLACK_BYTES = 64 * 1024
#: Seconds a finished worker gets to exit on its own after stdin EOF.
_EXIT_GRACE_S = 1.0
#: Seconds the stderr reader may take to drain buffered lines once the
#: worker is gone (it is only reading out a dead pipe).
_DRAIN_S = 5.0


def _child_env() -> dict[str, str]:
    """The worker's environment: the essentials, nothing more.

    ``PATH`` (a frozen build needs it to resolve its bundled Python) and
    the UTF-8 stdio encoding travel over; on Windows ``SystemRoot`` and
    ``SystemDrive`` are required as well, because asyncio's event loop
    needs them for WSAStartup (Task 22a review).  ``TEMP``/``TMP`` go
    along too: a frozen one-file worker re-executes the exe, and the
    PyInstaller bootloader extracts itself under ``GetTempPathW``'s
    base — without the variables that probe falls back to the (not
    writable) Windows directory and the worker dies before Python even
    starts (Task 29 smoke).  Nothing else of the parent's environment
    leaks to the snippet.
    """
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8"}
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ.get("SystemRoot", "")
        env["SystemDrive"] = os.environ.get("SystemDrive", "")
        for var in ("TEMP", "TMP"):
            value = os.environ.get(var)
            if value:
                env[var] = value
    return env


@dataclass
class Execution:
    """One Code Mode run: state, logs and the worker's process handles."""

    id: str
    session_id: str
    code: str
    status: str = "running"  # running | done | error | cancelled
    logs: deque = field(default_factory=lambda: deque(maxlen=CODEMODE_LOG_MAX))
    result: Any = None
    error: str | None = None
    calls: int = 0
    #: Bytes counted against the execution's shared output budget.
    chars: int = 0
    started: float = field(default_factory=time.time)
    finished: float | None = None
    proc: Any = None
    tasks: list = field(default_factory=list)
    #: The stderr reader, drained at the finish so no log line is lost.
    stderr_task: Any = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


def _human_bytes(n: int) -> str:
    """A byte count in whole bytes/KB/MB — the budget as it is reported.

    The default budget formats as ``10 MB``; a smaller override (the
    tests use 20 000) reads as ``19 KB`` instead of a nonsensical
    ``0 MB``.
    """
    if n >= 1024 * 1024:
        return f"{n // (1024 * 1024)} MB"
    if n >= 1024:
        return f"{n // 1024} KB"
    return f"{n} bytes"


def _compact(blocks: list[dict]):
    """Blocks small enough for the protocol channel.

    A lone text block becomes its string; image blocks are summarized
    to their base64 length so a large read never floods the channel.
    """
    if len(blocks) == 1 and blocks[0].get("type") == "text":
        return blocks[0]["text"]
    return [
        {"type": b["type"], "mimeType": b["mimeType"], "bytes": len(b["data"])}
        if b["type"] == "image"
        else b
        for b in blocks
    ]


class ExecutionManager:
    """Starts, watches and reaps Code Mode executions."""

    def __init__(
        self,
        dispatcher,
        output_bytes: int = CODEMODE_OUTPUT_BYTES,
        timeout_s: float = CODEMODE_TIMEOUT_S,
    ):
        self.dispatcher = dispatcher
        self.output_bytes = output_bytes
        self.timeout_s = timeout_s
        self._items: dict[str, Execution] = {}

    def get(self, execution_id: str) -> Execution | None:
        return self._items.get(execution_id)

    def all(self) -> list[Execution]:
        return list(self._items.values())

    def running_count(self) -> int:
        return sum(1 for e in self._items.values() if e.status == "running")

    async def start(self, session_id: str, code: str) -> Execution:
        """Validate *code* and spawn a worker running it.

        Rejected snippets (syntax or safety) raise :class:`ToolError`
        before any process is started; so does a full execution slot.
        """
        try:
            tree = parse_snippet(code)
        except SyntaxError:
            raise ToolError("code has a syntax error")
        try:
            Validator(self.dispatcher.tool_names()).validate(tree)
        except SnippetRejected as e:
            raise ToolError(
                f"code rejected: {e} (Code Mode forbids import/def/with and d[k]=v assignment; "
                "tools/json/print are pre-injected; for full Python scripts with imports use autopilot_run or run_command)"
            )
        if self.running_count() >= CODEMODE_MAX_CONCURRENT:
            raise ToolError(
                f"execution limit ({CODEMODE_MAX_CONCURRENT}) reached; "
                "poll or cancel running executions"
            )
        # Register *before* the spawn await: the gate above and this
        # registration are synchronous relative to the event loop, so
        # parallel start() calls see each other's in-flight spawns and
        # the limit holds under concurrency (Task 22b review).  A spawn
        # that raises removes the entry again — no ghost execution.
        ex = Execution("e-" + secrets.token_hex(3), session_id, code)
        self._items[ex.id] = ex
        frozen = bool(getattr(sys, "frozen", False))
        argv = (
            [sys.executable, "--code-mode-worker"]
            if frozen
            else [sys.executable, "-m", "gwb.codemode.worker"]
        )
        try:
            ex.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=tempfile.gettempdir(),
                creationflags=runner.creationflags(False),
                env=_child_env(),
                limit=self.output_bytes + _LINE_SLACK_BYTES,
            )
        except OSError as e:
            del self._items[ex.id]
            raise ToolError(f"could not start the code worker: {e}")
        try:
            ex.proc.stdin.write(
                dump({"code": code, "tools": self.dispatcher.tool_names()}).encode("utf-8")
            )
            await ex.proc.stdin.drain()
        except OSError:
            # The worker died before it could even read the snippet;
            # finish it instead of leaving a running ghost behind.
            await self._finish(ex, "error", "the code worker closed the channel")
            return ex
        ex.stderr_task = asyncio.create_task(self._stderr(ex))
        ex.tasks = [
            asyncio.create_task(self._stdout(ex)),
            ex.stderr_task,
            asyncio.create_task(self._timeout(ex)),
        ]
        return ex

    async def wait(self, ex: Execution, ms: float) -> Execution:
        """Wait up to *ms* milliseconds for *ex* to finish; never cancels it."""
        try:
            await asyncio.wait_for(asyncio.shield(ex.done.wait()), ms / 1000)
        except TimeoutError:
            pass
        return ex

    async def cancel(self, ex: Execution, reason: str = "cancelled by caller") -> None:
        """Stop *ex*; a finished execution is left untouched."""
        await self._finish(ex, "cancelled", reason)

    async def shutdown(self) -> None:
        """Cancel every running execution and wait for each to finish.

        The serve exit path (§5.11 step 9) calls this so no Code Mode
        worker outlives the server: each running execution goes through
        the ordinary :meth:`cancel` reap (stdin EOF, tree kill, drain),
        and because :meth:`_finish` records the outcome first, an
        execution finishing itself concurrently is simply left to its
        own result.
        """
        running = [e for e in self._items.values() if e.status == "running"]
        for ex in running:
            await self.cancel(ex, "server shutting down")

    def snapshot(self, ex: Execution, log_lines: int = 20) -> dict:
        """The model-facing state of *ex* (last *log_lines* log lines)."""
        return {
            "execution_id": ex.id,
            "status": ex.status,
            "result": ex.result,
            "error": ex.error,
            "tool_calls": ex.calls,
            "logs": list(ex.logs)[-log_lines:],
        }

    async def _finish(
        self, ex: Execution, status: str, error: str | None = None, result: Any = None
    ) -> None:
        """Record the outcome exactly once, then reap the worker.

        Idempotent: the first caller wins and later calls are no-ops.
        """
        if ex.status != "running":
            return
        ex.status, ex.error, ex.result, ex.finished = status, error, result, time.time()
        # The worker's reader thread sits in a blocking read of the
        # channel until EOF, so a worker that finished its snippet
        # would linger forever: closing stdin lets it exit on its own,
        # and the short grace below keeps the tree kill a fallback.
        if ex.proc.stdin is not None:
            ex.proc.stdin.close()
        try:
            await asyncio.wait_for(ex.proc.wait(), _EXIT_GRACE_S)
        except TimeoutError:
            pass
        await terminate_tree(ex.proc, can_signal=False)
        me = asyncio.current_task()
        for t in ex.tasks:
            if t is not me and t is not ex.stderr_task:
                t.cancel()
        # The worker is gone; let the stderr reader drain what is still
        # buffered so the logs are complete when the execution reports.
        if ex.stderr_task is not None and ex.stderr_task is not me:
            try:
                await asyncio.wait_for(ex.stderr_task, _DRAIN_S)
            except Exception:
                pass
        dispose(ex.proc)
        ex.done.set()
        finished = sorted(
            (e for e in self._items.values() if e.status != "running"),
            key=lambda e: e.finished or 0.0,
        )
        for e in finished[:-CODEMODE_KEEP]:
            del self._items[e.id]

    async def _over_budget(self, ex: Execution, nbytes: int) -> bool:
        """Count *nbytes* against the budget; over it, cancel the execution."""
        ex.chars += nbytes
        if ex.chars > self.output_bytes:
            await self._finish(
                ex,
                "cancelled",
                f"output exceeds the output budget ({_human_bytes(self.output_bytes)})"
                " for this execution",
            )
            return True
        return False

    async def _stdout(self, ex: Execution) -> None:
        """The protocol channel: dispatch calls, collect the outcome."""
        while ex.status == "running":
            try:
                line = await ex.proc.stdout.readline()
            except ValueError:
                # A single line beyond the reader limit is way over
                # budget by definition; report it as the budget
                # rejection it is instead of crashing the reader.
                await self._over_budget(ex, self.output_bytes + 1)
                return
            except OSError:
                break
            if not line:
                break
            try:
                msg = load(line)
            except ValueError:
                ex.logs.append("[protocol] unreadable line from worker")
                continue
            if not isinstance(msg, dict):
                ex.logs.append("[protocol] unreadable line from worker")
                continue
            op = msg.get("op")
            if op == "call":
                ex.calls += 1
                ex.tasks.append(asyncio.create_task(self._handle(ex, msg)))
            elif op == "result":
                if not await self._over_budget(ex, len(dump(msg).encode("utf-8"))):
                    await self._finish(ex, "done", None, msg.get("value"))
            elif op == "error":
                await self._finish(
                    ex, "error", str(msg.get("text", ""))[:CODEMODE_LOG_CHARS]
                )
        if ex.status == "running":
            await self._finish(ex, "error", "worker exited without a result")

    async def _handle(self, ex: Execution, msg: dict) -> None:
        """Answer one worker tool call through the dispatcher.

        The snippet must always get an answer, whatever explodes; a
        missing call id has nothing to answer, though.  Writes to a
        closed channel are dropped — the worker is gone.
        """
        call_id = msg.get("id")
        name = msg.get("name")
        if call_id is None or not isinstance(name, str):
            return
        try:
            with suppress_turn_count():
                blocks, is_error = await self.dispatcher.call(
                    name, msg.get("args") or {}, session_id=ex.session_id
                )
        except Exception as e:
            blocks, is_error = [
                {"type": "text", "text": f"internal error: {type(e).__name__}"}
            ], True
        if is_error:
            resp = {
                "id": call_id,
                "ok": False,
                "error": "\n".join(
                    b.get("text", "") for b in blocks if b.get("type") == "text"
                ),
            }
        else:
            resp = {"id": call_id, "ok": True, "value": _compact(blocks)}
        try:
            ex.proc.stdin.write(dump(resp).encode("utf-8"))
            await ex.proc.stdin.drain()
        except (OSError, RuntimeError):
            pass

    async def _stderr(self, ex: Execution) -> None:
        """The log channel: prints and tracebacks, budget-counted."""
        while True:
            try:
                line = await ex.proc.stderr.readline()
            except ValueError:
                # A log line beyond the reader limit is always over
                # budget; treat it as the flood it is.
                await self._over_budget(ex, self.output_bytes + 1)
                return
            except OSError:
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")[:CODEMODE_LOG_CHARS]
            if await self._over_budget(ex, len(line)):
                return
            ex.logs.append(text)

    async def _timeout(self, ex: Execution) -> None:
        """The wall clock: cancel the execution after ``timeout_s``."""
        await asyncio.sleep(self.timeout_s)
        await self._finish(ex, "cancelled", f"execution exceeded {int(self.timeout_s)} seconds")
