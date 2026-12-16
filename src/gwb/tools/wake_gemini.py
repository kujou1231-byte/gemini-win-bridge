"""Standalone entrypoint invoked by Windows Task Scheduler to wake Gemini Web."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from gwb.commands.runner import decode_output
from gwb.config import config_dir, load_config
import gwb.tools.dispatcher  # noqa: F401 - ensure handler order before gemini_web_tools
from gwb.tools import browser_tools, gemini_web_tools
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
    if proc.returncode:
        raise RuntimeError(f"context command failed (exit {proc.returncode})")
    out = decode_output(proc.stdout or b"").strip()
    return out[:6000]


async def _alpha_task(prompt: str, cdp_url: str, launch: bool, timeout: int, cfg: dict) -> str:
    """Use a private work tab and accept only a complete two-field answer."""
    gw = gemini_web_tools
    if cdp_url != "http://127.0.0.1:9222":
        raise ValueError("Alpha requires local Edge CDP 9222")
    base = cfg["alphaBase"]
    if not re.fullmatch(r"https://gemini\.google\.com/u/\d+/app", base):
        raise ValueError("Alpha account route missing")
    owner = gw._DRIVER_BUSY_TAB_NAME + ":" + str(int((time.time()+timeout+120)*1000))
    async with gw.async_playwright() as pw:
        browser = await browser_tools._connect_cdp(pw, cdp_url, launch)
        page = None
        try:
            main = next((p for p in browser_tools._all_pages(browser)
                         if gw._extract_chat_id(p.url) == cfg["alphaChatId"]), None)
            if main and gw._app_base_url(main.url) != base:
                raise RuntimeError("Alpha main chat account changed")
            page = await (main.context if main else browser.contexts[0]).new_page()
            await gw._safe_goto(page, base, timeout_ms=30000)
            await page.evaluate("owner => { window.name = owner; }", owner)
            await gw._require_task_mode(page, select=True)
            if gw._app_base_url(page.url) != base or gw._extract_chat_id(page.url):
                raise RuntimeError("Unexpected account or chat before Alpha task")
            print(f"Edge CDP 9222, route {base}, main matched: {bool(main)}",flush=True)
            await gw._send_prompt_on_page(page, prompt, [], enable_mcp=False, new_chat=True)
            print("Task selected and verified before send", flush=True)
            # The new Task frontend renders text without the legacy model-response element.
            answer = page.get_by_text(re.compile(r'^\s*\{\s*"(?:region|focus)"\s*:[^{}]{1,180}\}\s*$'))
            last = None
            for _ in range(timeout):
                await asyncio.sleep(1)
                if gw._app_base_url(page.url) != base or not await page.evaluate("owner => window.name === owner",owner):
                    raise RuntimeError("Alpha tab ownership lost")
                gw._raise_if_issue(await gw._page_state_issue(page))
                if await gw._is_generating(page) or not await answer.last.is_visible():
                    last = None
                    continue
                raw = (await answer.last.inner_text(timeout=2000)).strip()
                if raw != last:
                    last = raw
                    continue
                data = json.loads(raw)
                if (set(data) == {"region", "focus"} and data["region"] in ("DEU","GBR","EUR","USA","GLB")
                        and data["focus"] in ("coverage","cost","turnover","orthogonal","recent","subuniverse")):
                    return json.dumps(data, ensure_ascii=True)
                raise RuntimeError("invalid alpha advice")
            raise RuntimeError("Task mode confirmed but no complete Alpha advice returned")
        finally:
            if page is not None and not page.is_closed() and await page.evaluate("owner => window.name === owner",owner):
                await page.close()
            await browser.close()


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
    if name == "alpha-24h-watchdog":
        report_dir = Path(cfg["reportDir"])
        if (report_dir.parent / "notebook_alpha_bridge" / "pause").exists():
            return report_dir
        report_dir.mkdir(parents=True, exist_ok=True)
        events = report_dir / "alpha_task_events.log"
        def note(message: str) -> None:
            with events.open("a", encoding="utf-8") as f:
                print(datetime.now().isoformat(timespec="seconds"),message,file=f)
        note("start CDP 9222 " + cfg["alphaBase"])
        try:
            reply = await _alpha_task(prompt, cdp_url, launch_edge, int(cfg.get("timeoutSec", 240)), cfg)
        except Exception as exc:
            note(f"failed {type(exc).__name__} {str(exc).splitlines()[0][:120]}")
            raise
        note("Task verified, received " + reply)
        path = report_dir / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.md"
        path.write_text("# Gemini Task verified\n\n" + reply + "\n", encoding="utf-8")
        return path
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
