"""Standalone entrypoint invoked by Windows Task Scheduler to wake Gemini Web."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from gwb.commands.runner import decode_output
from gwb.config import config_dir, load_config
from gwb.tools import browser_tools
import gwb.tools.dispatcher  # noqa: F401 - ensure handler order before gemini_web_tools
from gwb.tools import gemini_web_tools
from gwb.tools.schedule_tools import _default_report_dir
from gwb.web.notify import notify_message


def _load_job(name: str) -> dict[str, Any]:
    path = config_dir() / "wake-jobs" / f"{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"wake job config not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _collect_context(cmd: str) -> str:
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = decode_output((proc.stdout or b"") or (proc.stderr or b"")).strip()
    return out[:6000]


async def run_wake_job(name: str) -> Path:
    cfg_global = load_config()
    if cfg_global is not None and cfg_global.emergency_readonly:
        raise RuntimeError("emergency read-only mode is active; wake_gemini aborted")
    cfg = _load_job(name)
    prompt = str(cfg.get("prompt") or "").strip()
    ctx_cmd = cfg.get("contextCommand")
    if isinstance(ctx_cmd, str) and ctx_cmd.strip():
        ctx_out = _collect_context(ctx_cmd.strip())
        if ctx_out:
            prompt = f"{prompt}\n\n[本地采集上下文]\n```\n{ctx_out}\n```"

    task_item: dict[str, Any] = {"Role": f"Wake-{name}", "Prompt": prompt}
    files = cfg.get("files")
    if isinstance(files, list) and files:
        task_item["Files"] = files

    cdp_url = str(cfg.get("cdpUrl") or browser_tools.DEFAULT_CDP_URL).strip()
    launch_edge = bool(cfg.get("launchEdge", True))
    blocks = await gemini_web_tools._handle_run_parallel(
        {
            "Tasks": [task_item],
            "ParentSession": f"Wake-{name}",
            "TimeoutSec": int(cfg.get("timeoutSec", 180)),
            "CloseAfter": True,
            "CleanupExtraTabs": False,
            "EnableMcp": bool(cfg.get("enableMcp", True)),
        },
        cdp_url,
        launch_edge,
    )
    reply_text = "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")

    report_dir = Path(str(cfg.get("reportDir") or _default_report_dir()))
    report_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    report_path = report_dir / f"{name}-{ts}.md"
    report_path.write_text(reply_text, encoding="utf-8")

    notify_message(
        f"Gemini 定时唤醒完成: {name}",
        f"已生成回复并保存至 {report_path}",
        None,
        force=True,
    )
    return report_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wake Gemini Web for a scheduled job.")
    parser.add_argument("--job", required=True, help="Wake job short name")
    args = parser.parse_args(argv)
    asyncio.run(run_wake_job(args.job))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
