"""Windows Task Scheduler management restricted to the gwb-job-* namespace."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from gwb.commands.runner import decode_output
from gwb.config import config_dir
from gwb.context import AppContext
from gwb.files.write import atomic_write
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text

_TASK_PREFIX = "gwb-job-"
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_VALID_SCHEDULES = ("ONCE", "DAILY", "HOURLY", "MINUTE", "ONLOGON")


def _task_name(raw_name: object) -> str:
    if not isinstance(raw_name, str) or not _NAME_RE.match(raw_name.strip()):
        raise ToolError("Name must match ^[A-Za-z0-9_-]{1,40}$")
    return f"{_TASK_PREFIX}{raw_name.strip()}"


def _run_ps(script: str) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stdout = decode_output(proc.stdout or b"")
    stderr = decode_output(proc.stderr or b"")
    if proc.returncode != 0:
        err = (stderr or stdout or "").strip()
        raise ToolError(f"Task Scheduler error: {err or f'exit {proc.returncode}'}")
    return stdout.strip()


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _list_jobs() -> str:
    ps = """
$tasks = Get-ScheduledTask -TaskName 'gwb-job-*' -ErrorAction SilentlyContinue
$out = @()
foreach ($t in $tasks) {
    $info = Get-ScheduledTaskInfo -TaskName $t.TaskName -ErrorAction SilentlyContinue
    $act = ($t.Actions | Select-Object -First 1)
    $out += [pscustomobject]@{
        name = $t.TaskName
        state = [string]$t.State
        nextRun = if ($info -and $info.NextRunTime) { $info.NextRunTime.ToString('s') } else { $null }
        lastResult = if ($info) { $info.LastTaskResult } else { $null }
        execute = if ($act) { $act.Execute } else { '' }
        arguments = if ($act) { $act.Arguments } else { '' }
    }
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out) -Compress }
"""
    raw = _run_ps(ps)
    items = json.loads(raw or "[]")
    if not items:
        return "No gwb-job-* scheduled tasks found."
    lines = [f"Scheduled tasks ({len(items)}):"]
    for item in items:
        short = item["name"].removeprefix(_TASK_PREFIX)
        lines.append(
            f"- {short} ({item['name']}): state={item['state']}, next={item['nextRun']}, "
            f"lastResult={item['lastResult']}, cmd={item['execute']} {item['arguments']}"
        )
    return "\n".join(lines)


def _create_job(args: dict) -> str:
    full_name = _task_name(args.get("Name"))
    command = args.get("Command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("Command is required for Action=create")
    schedule = str(args.get("Schedule") or "DAILY").strip().upper()
    if schedule not in _VALID_SCHEDULES:
        raise ToolError(f"Schedule must be one of {_VALID_SCHEDULES}")
    start_time = args.get("StartTime")
    if start_time is not None:
        if not isinstance(start_time, str) or not _TIME_RE.match(start_time.strip()):
            raise ToolError("StartTime must be HH:mm (24-hour)")
        start_time = start_time.strip()
    elif schedule in ("ONCE", "DAILY"):
        raise ToolError("StartTime (HH:mm) is required for ONCE and DAILY schedules")
    modifier = opt_int(args, "Modifier", 1) or 1
    if modifier < 1 or modifier > 1440:
        raise ToolError("Modifier must be between 1 and 1440")

    cmd_b64 = base64.b64encode(command.strip().encode("utf-16-le")).decode("ascii")
    ps_arg = f"-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -EncodedCommand {cmd_b64}"

    if schedule == "ONLOGON":
        trigger_ps = "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME"
    elif schedule == "ONCE":
        trigger_ps = f"$trigger = New-ScheduledTaskTrigger -Once -At {_ps_quote(start_time)}"
    elif schedule == "DAILY":
        trigger_ps = (
            f"$trigger = New-ScheduledTaskTrigger -Daily -DaysInterval {modifier} "
            f"-At {_ps_quote(start_time)}"
        )
    elif schedule == "HOURLY":
        trigger_ps = (
            f"$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
            f"-RepetitionInterval (New-TimeSpan -Hours {modifier})"
        )
    else:  # MINUTE
        trigger_ps = (
            f"$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
            f"-RepetitionInterval (New-TimeSpan -Minutes {modifier})"
        )

    ps = f"""
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument {_ps_quote(ps_arg)}
{trigger_ps}
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName {_ps_quote(full_name)} -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output 'CREATED'
"""
    _run_ps(ps)
    return f"Created scheduled task {full_name} (Schedule={schedule})."


def _run_job(args: dict) -> str:
    full_name = _task_name(args.get("Name"))
    _run_ps(f"Start-ScheduledTask -TaskName {_ps_quote(full_name)}")
    return f"Started scheduled task {full_name}."


def _default_report_dir() -> Path:
    custom = os.environ.get("GWB_WAKE_REPORTS_DIR", "").strip()
    return Path(custom) if custom else (config_dir() / "wake-reports")


def _wake_job_path(short_name: str) -> Path:
    d = config_dir() / "wake-jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{short_name}.json"


def _save_wake_job_config(args: dict, ctx: AppContext | None = None) -> tuple[str, str]:
    full_name = _task_name(args.get("Name"))
    short_name = full_name.removeprefix(_TASK_PREFIX)
    prompt = args.get("Prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Prompt is required for Action=create_wake_gemini")
    schedule = str(args.get("Schedule") or "DAILY").strip().upper()
    if schedule == "MINUTE":
        raise ToolError("create_wake_gemini forbids MINUTE schedule to protect your Google account; use HOURLY/DAILY/ONCE/ONLOGON")
    if schedule not in _VALID_SCHEDULES:
        raise ToolError(f"Schedule must be one of ('ONCE', 'DAILY', 'HOURLY', 'ONLOGON')")

    files = args.get("Files")
    clean_files: list[str] = []
    if files is not None:
        if not isinstance(files, list) or not all(isinstance(p, str) for p in files):
            raise ToolError("Files must be a list of file paths")
        for p in files:
            ps = p.strip()
            if not ps:
                continue
            clean_files.append(ctx.guard.resolve_read(ps) if ctx is not None else ps)

    raw_report_dir = str(args.get("ReportDir") or _default_report_dir()).strip()
    report_dir = ctx.guard.resolve_write(raw_report_dir) if ctx is not None else raw_report_dir

    payload = {
        "name": short_name,
        "prompt": prompt.strip(),
        "contextCommand": str(args.get("ContextCommand") or "").strip() or None,
        "files": clean_files,
        "reportDir": report_dir,
        "spaceName": str(args.get("SpaceName") or "").strip() or None,
        "cdpUrl": str(args.get("CdpUrl") or "").strip(),
        "launchEdge": opt_bool(args, "LaunchEdge", False),
    }
    atomic_write(
        str(_wake_job_path(short_name)),
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    wake_cmd = f"& {_ps_quote(sys.executable)} -m gwb.tools.wake_gemini --job {_ps_quote(short_name)}"
    return full_name, wake_cmd


def _create_wake_gemini(args: dict, ctx: AppContext | None = None) -> str:
    full_name, wake_cmd = _save_wake_job_config(args, ctx=ctx)
    short_name = full_name.removeprefix(_TASK_PREFIX)
    try:
        _create_job({**args, "Command": wake_cmd})
    except Exception:
        _wake_job_path(short_name).unlink(missing_ok=True)
        raise
    return f"Created Gemini wake job {full_name} (opens new Gemini Web tab + saves report + Toast)."


def _delete_job(args: dict) -> str:
    full_name = _task_name(args.get("Name"))
    short_name = full_name.removeprefix(_TASK_PREFIX)
    _run_ps(f"Unregister-ScheduledTask -TaskName {_ps_quote(full_name)} -Confirm:$false")
    wake_file = config_dir() / "wake-jobs" / f"{short_name}.json"
    wake_file.unlink(missing_ok=True)
    return f"Deleted scheduled task {full_name}."


async def _handle_schedule_task(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "").strip().lower()
    if action == "list":
        return [text(await asyncio.to_thread(_list_jobs))]
    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    if action == "create":
        cmd = args.get("Command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ToolError("Command is required for Action=create")
        from gwb.tools import command_tools

        denied = command_tools._authorize(
            ctx,
            cmd.strip(),
            opt_bool(args, "Confirm", False),
            ctx.session().id,
            shell="powershell",
        )
        if denied is not None:
            raise ToolError(denied)
        return [text(await asyncio.to_thread(_create_job, args))]
    if action == "create_wake_gemini":
        ctx_cmd = args.get("ContextCommand")
        if isinstance(ctx_cmd, str) and ctx_cmd.strip():
            from gwb.tools import command_tools

            denied = command_tools._authorize(
                ctx,
                ctx_cmd.strip(),
                opt_bool(args, "Confirm", False),
                ctx.session().id,
                shell="powershell",
            )
            if denied is not None:
                raise ToolError(denied)
        return [text(await asyncio.to_thread(_create_wake_gemini, args, ctx))]
    if action == "run":
        return [text(await asyncio.to_thread(_run_job, args))]
    if action == "delete":
        return [text(await asyncio.to_thread(_delete_job, args))]
    raise ToolError("Action must be one of: list, create, create_wake_gemini, run, delete")


def handlers() -> dict[str, Handler]:
    return {"schedule_task": _handle_schedule_task}
