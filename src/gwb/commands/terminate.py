"""Whole-tree process termination for command tasks (design §5.3, W-02).

Killing only the direct child is not enough: a ``bash -c`` script can
spawn its own workers, and any of them can keep the task's output
pipe open long after the shell itself is gone.  The stop sequence
here escalates — a graceful group event when the caller allows it,
then a kill of the whole process tree (taskkill for the Windows-tree
part, the task's Job Object for everything taskkill cannot see),
then a last-resort kill of the process itself.
"""

from __future__ import annotations

import asyncio
import ctypes
import subprocess
import sys

from gwb.commands.signals import hard_kill, send_graceful
from gwb.context import AppContext

#: Seconds to wait after a graceful stop before escalating.
_GRACEFUL_TIMEOUT_S = 3
#: Seconds to wait for the process to die after a job termination.
_JOB_TIMEOUT_S = 3
#: Seconds to wait for the process to be reaped at the end.
_FINAL_TIMEOUT_S = 5
#: Seconds :func:`terminate_all` gives each task's drain coroutine to
#: record its final status after the tree kill (server shutdown only).
_DRAIN_TIMEOUT_S = 1.0


def has_console() -> bool:
    """Whether this gwb process owns a console window.

    Windows: a real console window handle from ``GetConsoleWindow`` —
    redirected standard handles do not count, and any failure means
    "no console".  Other platforms fall back to stderr being a tty.
    The kill path needs this because the graceful CTRL_BREAK stop only
    reaches children that share our console (design §5.3); a gwb
    without a console must skip straight to the hard tree kill.
    """
    if sys.platform != "win32":
        return bool(sys.stderr.isatty())
    try:
        return ctypes.windll.kernel32.GetConsoleWindow() != 0
    except Exception:
        return False


def dispose(proc) -> None:
    """Close the dead *proc*'s subprocess transport.

    asyncio never closes it on its own: the pipes may see EOF, but the
    transport lingers until the garbage collector runs, and one
    collected after its event loop has closed surfaces as an "Event
    loop is closed" unraisable.  Every gwb spawn site therefore calls
    this once the process is confirmed dead; no public accessor for the
    transport exists, hence the private attribute.  The close is
    idempotent, so a transport already closed by :func:`terminate_tree`
    is safe.
    """
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()


async def terminate_tree(proc, *, can_signal: bool, job=None) -> None:
    """Stop *proc* and everything it spawned.

    *can_signal* is False for daemons (detached processes have no
    console that could receive the graceful event) and whenever the
    caller knows the event would not work; True tries the graceful
    stop first and gives the tree a moment to clean up.  *job* is the
    ``gwb.commands.job.Job`` of the task's spawn tree, when the runner
    created one.

    The tree kill itself runs in two steps, and the order matters:

    1. ``taskkill /T`` *while the root is still alive* — it walks the
       Windows parent links, so it reaches native grandchildren but
       not MSYS fork/exec grandchildren (their parent is a dead
       clone).  Once the root is dead, taskkill finds nothing, so
       this step has to come first.
    2. ``TerminateJobObject`` — everything that joined the task's job
       dies here, most importantly the MSYS grandchildren taskkill
       cannot see.  It also runs after the root is already gone,
       because the job outlives the root's death.

    The two mechanisms are disjoint complements: grandchildren spawned
    through a shell broker (e.g. PowerShell ``Start-Process``) are
    created outside the job but reachable by step 1; MSYS
    grandchildren are unreachable by step 1 but die in step 2.  Every
    wait is bounded — termination must never hang the caller.
    """
    if can_signal and send_graceful(proc):
        try:
            await asyncio.wait_for(proc.wait(), _GRACEFUL_TIMEOUT_S)
        except TimeoutError:
            pass
    if proc.returncode is None:
        await _kill_tree(proc)
    if job is not None:
        job.terminate()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), _JOB_TIMEOUT_S)
            except TimeoutError:
                pass
    if proc.returncode is None:
        hard_kill(proc)
    try:
        await asyncio.wait_for(proc.wait(), _FINAL_TIMEOUT_S)
    except TimeoutError:
        pass
    if job is not None:
        job.close()


async def _kill_tree(proc) -> None:
    """Kill the process tree rooted at *proc* via ``taskkill``.

    ``taskkill /PID <pid> /T /F`` walks the Windows process tree while
    the parent links are intact, so it must run before the root dies.
    It reaches native children and shell-brokered grandchildren but
    not MSYS grandchildren (see :mod:`gwb.commands.job`) — those die
    in the job termination that follows.  Other platforms have no
    ``taskkill``; they fall back to killing the process itself (the
    graceful stop above already ran when allowed).
    """
    if sys.platform != "win32":
        hard_kill(proc)
        return
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(proc.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        await killer.wait()
        # See :func:`dispose`: the killer's own transport must not
        # linger either.
        dispose(killer)
    except (NotImplementedError, OSError):
        # No subprocess support on this event loop, or no taskkill on
        # this machine — the last-resort kill still handles the root.
        pass


async def terminate_all(ctx: AppContext) -> None:
    """Kill every session's running tasks (serve shutdown, §5.11 step 9).

    The same escalation a single ``manage_task`` kill uses, applied to
    every running task of every session — graceful event only for
    console-sharing non-daemons, then the two-step tree kill.  After the
    trees are down each task's drain coroutine gets one bounded moment
    to record its final ``"killed"`` status, so the task table the web
    console would show is not left full of phantoms; the wait never
    propagates an exception and never hangs the shutdown.
    """
    running = [
        task
        for session in ctx.sessions.all()
        for task in session.tasks.all()
        if task.status == "running"
    ]
    for task in running:
        task.killed = True
        await terminate_tree(
            task.proc,
            can_signal=not task.daemon and has_console(),
            job=task.job,
        )
    for task in running:
        reader = getattr(task, "reader", None)
        if reader is None:
            continue
        try:
            await asyncio.wait_for(asyncio.shield(reader), _DRAIN_TIMEOUT_S)
        except (asyncio.CancelledError, Exception):
            # Shutdown must proceed whatever a stuck drain does; the
            # tree itself is already dead at this point.
            pass

