"""Tests for the command runner: shells, spawn, drain, wait and input.

All scenarios use real subprocesses — no mocking of process behavior.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from gwb.commands.runner import (
    creationflags,
    find_git_bash,
    resolve_shell,
    send_input,
    start,
    wait,
)
from gwb.commands.tasks import TaskRegistry
from gwb.constants import CMD_OUTPUT_MAX_BYTES


def _skip_without_bash() -> None:
    if find_git_bash() is None:
        pytest.skip("Git Bash is not installed")


# --- Git Bash end to end -----------------------------------------------------


async def test_git_bash_runs_echo_and_pwd():
    _skip_without_bash()
    reg = TaskRegistry()
    task = await start(
        reg, "s1", "echo hello && pwd", "git-bash", False, None, summary="say hello"
    )

    assert await wait(task, 10000)
    assert "hello" in task.output
    assert task.status == "done"
    assert task.exit_code == 0
    assert task.truncated is False
    assert task.session_id == "s1"
    assert task.summary == "say hello"
    assert reg.get(task.id) is task


async def test_drain_truncates_output_over_the_cap():
    _skip_without_bash()
    reg = TaskRegistry()
    cmd = "for i in {1..1000}; do echo 0123456789012345678901234567890123456789; done"
    task = await start(reg, "s1", cmd, "git-bash", False, None)

    assert await wait(task, 30000)
    # 1000 lines x 41 bytes far exceed the cap; only the first
    # CMD_OUTPUT_MAX_BYTES bytes plus the marker line survive.
    assert task.truncated is True
    assert len(task.output.encode()) <= CMD_OUTPUT_MAX_BYTES + 64
    assert task.status == "done"


async def test_wait_reports_running_then_finished():
    _skip_without_bash()
    reg = TaskRegistry()
    task = await start(reg, "s1", "sleep 2", "git-bash", False, None)

    assert not await wait(task, 500)
    assert task.status == "running"
    assert task.finished is None
    assert reg.running() == [task]

    assert await wait(task, 10000)
    assert task.status == "done"
    assert task.exit_code == 0
    assert task.finished is not None


async def test_send_input_reaches_the_running_process():
    _skip_without_bash()
    reg = TaskRegistry()
    task = await start(reg, "s1", "read v; echo got:$v", "git-bash", False, None)

    await asyncio.sleep(0.5)
    send_input(task, "hi")

    assert await wait(task, 10000)
    assert "got:hi" in task.output
    assert task.status == "done"


async def test_send_input_rejects_closed_stdin():
    _skip_without_bash()
    reg = TaskRegistry()
    task = await start(reg, "s1", "echo bye", "git-bash", False, None)

    assert await wait(task, 10000)
    with pytest.raises(ValueError):
        send_input(task, "late")


async def test_start_rejects_unresolvable_shell():
    reg = TaskRegistry()
    with pytest.raises(ValueError):
        await start(reg, "s1", "echo nope", "zsh", False, None)


# --- PowerShell and cmd ------------------------------------------------------


async def test_powershell_shell_runs_command():
    if resolve_shell("powershell") is None:
        pytest.skip("PowerShell is not installed")
    reg = TaskRegistry()
    task = await start(reg, "s1", "Write-Output ps-ok", "powershell", False, None)

    assert await wait(task, 30000)
    assert "ps-ok" in task.output
    assert task.status == "done"


async def test_cmd_shell_runs_command():
    if resolve_shell("cmd") is None:
        pytest.skip("cmd.exe is not installed")
    reg = TaskRegistry()
    task = await start(reg, "s1", "echo cmd-ok", "cmd", False, None)

    assert await wait(task, 30000)
    assert "cmd-ok" in task.output
    assert task.status == "done"


# --- Pure resolution helpers --------------------------------------------------


def test_resolve_shell_git_bash_uses_bash_dash_c():
    bash = find_git_bash()
    if bash is None:
        assert resolve_shell("git-bash") is None
    else:
        assert resolve_shell("git-bash") == [bash, "-c"]


def test_resolve_shell_unknown_returns_none():
    assert resolve_shell("zsh") is None


def test_resolve_shell_powershell_flags():
    argv = resolve_shell("powershell")
    if argv is None:
        pytest.skip("PowerShell is not installed")
    assert argv[0].lower().endswith(("pwsh.exe", "powershell.exe"))
    assert argv[1:] == ["-NoProfile", "-NonInteractive", "-Command"]


def test_resolve_shell_cmd_flags():
    argv = resolve_shell("cmd")
    if argv is None:
        pytest.skip("cmd.exe is not installed")
    assert argv[0].lower().endswith("cmd.exe")
    assert argv[1:] == ["/d", "/c"]


def test_creationflags():
    if sys.platform == "win32":
        assert creationflags(False) == subprocess.CREATE_NEW_PROCESS_GROUP
        assert creationflags(True) == (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
    else:
        assert creationflags(False) == 0
        assert creationflags(True) == 0


def test_decode_output_falls_back_to_ansi_codepage():
    import locale

    from gwb.commands.runner import decode_output

    assert decode_output("中文 ok".encode("utf-8")) == "中文 ok"
    gbk = "中文".encode("gbk")
    assert decode_output(gbk) == gbk.decode(locale.getencoding(), "replace")
