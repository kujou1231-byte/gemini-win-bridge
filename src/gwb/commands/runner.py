"""Command execution: shell resolution, spawning and output draining.

Every started command becomes a :class:`~gwb.commands.tasks.Task` in
the owning session's registry.  The drain coroutine merges stdout and
stderr into one buffer, enforces the output byte cap and records the
final status once the process exits.
"""

from __future__ import annotations

import asyncio
import locale
import os
import shutil
import subprocess
import sys
import time

from gwb.commands import job as jobs
from gwb.commands.terminate import dispose
from gwb.commands.tasks import Task, TaskRegistry, new_id
from gwb.constants import CMD_OUTPUT_MAX_BYTES

#: Marker appended to the output when the byte cap cut data away.
_TRUNCATED_MARK = "[output truncated at {n} bytes]"
#: How many pipe bytes the drain reads per iteration.
_READ_CHUNK = 4096


def find_git_bash() -> str | None:
    """The path of Git Bash's ``bash.exe``, or ``None`` when absent.

    Tried in order: the two Program Files installs, the ``bin``
    directory sitting next to a ``git.exe`` found on PATH, and finally
    any other ``bash.exe`` on PATH — except the WSL one under System32
    and Store-installed ones under WindowsApps, which are not Git
    Bash.
    """
    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    git = shutil.which("git")
    if git:
        beside = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe")
        if os.path.isfile(beside):
            return beside
    bash = shutil.which("bash")
    if bash is not None:
        low = bash.lower()
        if "system32" not in low and "windowsapps" not in low:
            return bash
    return None


def resolve_shell(shell: str) -> list[str] | None:
    """Resolve *shell* into ``[exe, fixed args...]`` for spawning.

    Returns ``None`` for an unknown shell name or one whose executable
    is not installed on this machine.
    """
    if shell == "git-bash":
        bash = find_git_bash()
        return [bash, "-c"] if bash is not None else None
    if shell == "powershell":
        exe = shutil.which("pwsh") or shutil.which("powershell")
        if exe is None:
            return None
        return [exe, "-NoProfile", "-NonInteractive", "-Command"]
    if shell == "cmd":
        exe = os.environ.get("ComSpec") or shutil.which("cmd.exe") or shutil.which("cmd")
        if exe is None:
            return None
        return [exe, "/d", "/c"]
    return None


def creationflags(daemon: bool) -> int:
    """Windows process-creation flags for a new command task.

    ``CREATE_NEW_PROCESS_GROUP`` puts the child into a process group of
    its own, so a CTRL_BREAK event can be delivered to the whole
    command tree without ever reaching gwb's own console group; the
    child still shares our console, which is what makes the event
    delivery possible at all (design §5.3).  Daemons get
    ``CREATE_NO_WINDOW`` (not ``DETACHED_PROCESS``: Windows PowerShell 5.1
    started detached with redirected pipes exits 0 without running the
    command).  Other platforms need no flags.
    """
    if sys.platform != "win32":
        return 0
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    if daemon:
        flags |= subprocess.CREATE_NO_WINDOW
    return flags


def decode_output(data: bytes) -> str:
    """UTF-8 when valid, else the Windows ANSI/OEM code page (cmd and PowerShell 5.1 print GBK on zh systems)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getencoding(), "replace")


async def start(
    registry: TaskRegistry,
    session_id: str,
    command: str,
    shell: str,
    daemon: bool,
    cwd: str | None = None,
    summary: str = "",
    *,
    extra_registry: TaskRegistry | None = None,
) -> Task:
    """Spawn *command* through *shell* and register the new task.

    The child's stdin is a pipe (for :func:`send_input`), stdout and
    stderr are merged into a single pipe, and the environment gains
    ``PYTHONIOENCODING=utf-8`` so Python children print UTF-8.  The
    drain coroutine runs in the background and finalizes the task in
    *registry* when the process exits.
    """
    argv = resolve_shell(shell)
    if argv is None:
        raise ValueError(f"shell {shell} is not installed")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        command,
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        creationflags=creationflags(daemon),
        env=os.environ | {"PYTHONIOENCODING": "utf-8"},
    )
    task = Task(
        id=new_id(),
        session_id=session_id,
        command=command,
        daemon=daemon,
        proc=proc,
        started=time.time(),
        summary=summary,
    )
    # Every Windows task gets its own job object, assigned to the
    # process right after the spawn and before it can spawn children:
    # MSYS fork/exec grandchildren are invisible to tree walkers like
    # taskkill /T, but they all join the job, which terminate_tree can
    # then kill in one stroke (design §5.3).
    task.job = jobs.create()
    if task.job is not None and not task.job.assign(proc.pid):
        task.job.close()
        task.job = None
    registry.add(task)
    if extra_registry is not None and extra_registry is not registry:
        extra_registry.add(task)
    task.reader = asyncio.get_running_loop().create_task(
        _drain(task, registry, extra_registry)
    )
    return task


async def _drain(
    task: Task,
    registry: TaskRegistry,
    extra_registry: TaskRegistry | None = None,
) -> None:
    """Collect *task*'s merged output until EOF, then record the outcome.

    Bytes beyond ``CMD_OUTPUT_MAX_BYTES`` are still read — and dropped
    — so a chatty child can never block on a full pipe; ``truncated``
    on the task marks that output was lost.
    """
    buf = bytearray()
    while True:
        chunk = await task.proc.stdout.read(_READ_CHUNK)
        if not chunk:
            break
        room = CMD_OUTPUT_MAX_BYTES - len(buf)
        if room >= len(chunk):
            buf.extend(chunk)
        else:
            buf.extend(chunk[:room])
            task.truncated = True
    output = decode_output(bytes(buf))
    if task.truncated:
        output += "\n" + _TRUNCATED_MARK.format(n=CMD_OUTPUT_MAX_BYTES)
    task.output = output
    code = await task.proc.wait()
    if task.killed:
        task.status = "killed"
        task.exit_code = None
    else:
        task.status = "done" if code == 0 else "failed"
        task.exit_code = code
    task.finished = time.time()
    # asyncio never closes the transport of an exited process itself;
    # see gwb.commands.terminate.dispose for why it must not linger.
    dispose(task.proc)
    registry.finish(task)
    if extra_registry is not None and extra_registry is not registry:
        extra_registry.finish(task)
    # The job handle lives exactly as long as the task; closing here
    # covers natural exits (close is idempotent, so a job already
    # closed by terminate_tree is safe).
    job, task.job = task.job, None
    if job is not None:
        job.close()


async def wait(task: Task, ms: int) -> bool:
    """Wait up to *ms* milliseconds for *task* to finish.

    True when the drain completed, so ``output`` and ``status`` are
    final.  False on timeout — the task keeps running in the
    background.  The drain is shielded so a timeout never cancels it.
    """
    try:
        await asyncio.wait_for(asyncio.shield(task.reader), ms / 1000)
    except TimeoutError:
        return False
    return True


def send_input(task: Task, data: str) -> None:
    """Write *data* as one line to the running task's stdin.

    Raises ``ValueError`` when stdin is already gone — the task was
    never given a pipe or its transport has closed.
    """
    stdin = task.proc.stdin
    if stdin is None or stdin.is_closing():
        raise ValueError("task stdin is not writable")
    stdin.write((data + "\n").encode("utf-8"))
    _flush_later(stdin)


def _flush_later(stdin: asyncio.StreamWriter) -> None:
    """Drain *stdin*'s write buffer in the background.

    Keeps :func:`send_input` synchronous while still honoring pipe
    flow control.  Pipe errors are ignored on purpose: they mean the
    process died, which the caller observes through the task status.
    """

    async def _flush() -> None:
        try:
            await stdin.drain()
        except OSError:
            pass

    asyncio.get_running_loop().create_task(_flush())
