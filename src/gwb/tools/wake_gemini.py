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
    return out[:16000]


_ALPHA_REGIONS = frozenset({"DEU", "GBR", "EUR", "USA", "GLB"})
_ALPHA_FOCUSES = frozenset({"coverage", "cost", "turnover", "orthogonal", "recent", "subuniverse"})
_ALPHA_ALLOWED_KEYS = frozenset(
    {
        "region",
        "focus",
        "universe",
        "priority_remedy_ids",
        "stop_datasets",
        "remedy",
        "notes",
        "reason",
        "rationale",
    }
)


def _resolve_timeout_sec(cfg: dict[str, Any], default: int, *, enable_mcp: bool = False) -> int:
    raw = cfg.get("timeoutSec", cfg.get("TimeoutSec", default))
    try:
        timeout = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        timeout = default
    timeout = max(20, timeout)
    if enable_mcp:
        timeout = max(timeout, 480)
    return timeout


def _is_valid_str_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(item, str) and bool(item.strip()) for item in val)


def _validate_alpha_advice(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    if data.get("region") not in _ALPHA_REGIONS or data.get("focus") not in _ALPHA_FOCUSES:
        return None
    if not set(data).issubset(_ALPHA_ALLOWED_KEYS):
        return None
    if "universe" in data and (not isinstance(data["universe"], str) or not data["universe"].strip()):
        return None
    if "priority_remedy_ids" in data and not _is_valid_str_list(data["priority_remedy_ids"]):
        return None
    if "stop_datasets" in data and not _is_valid_str_list(data["stop_datasets"]):
        return None
    if "remedy" in data:
        rem = data["remedy"]
        if isinstance(rem, str):
            if not rem.strip():
                return None
        elif not _is_valid_str_list(rem):
            return None
    for text_key in ("notes", "reason", "rationale"):
        if text_key in data and not isinstance(data[text_key], str):
            return None
    return data


def _parse_alpha_advice(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        start = text.find("{", idx)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            idx = start + 1
            continue
        validated = _validate_alpha_advice(obj)
        if validated is not None:
            candidates.append(validated)
        idx = max(start + 1, end)
    return candidates[-1] if candidates else None


def _serialize_alpha_advice(data: dict[str, Any]) -> str:
    encoded = json.dumps(data, ensure_ascii=True)
    if len(encoded) > 480:
        encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    return encoded


async def _set_tab_owner(page: Any, owner: str, *, add_init: bool = True) -> None:
    if add_init and hasattr(page, "add_init_script"):
        await page.add_init_script(f"window.name = {json.dumps(owner)};")
    await page.evaluate("owner => { window.name = owner; }", owner)


async def _wait_page_ready(page: Any, gw: Any, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        gw._raise_if_issue(await gw._page_state_issue(page))
        box = await gw._find_first_visible(page, gw._INPUT_SELECTORS, timeout_ms=300)
        if box is not None:
            return
        await asyncio.sleep(0.4)


_LOCAL_CDP_URL_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):92\d\d/?$", re.IGNORECASE)


def _validate_local_cdp_url(cdp_url: str) -> int:
    """Allow only local 92xx Edge CDP URLs and return the parsed port."""
    cleaned = str(cdp_url or "").strip()
    if not _LOCAL_CDP_URL_RE.fullmatch(cleaned):
        raise ValueError(
            f"Alpha requires local Edge CDP (http://127.0.0.1:92xx or http://localhost:92xx), got {cdp_url!r}"
        )
    return browser_tools._cdp_port(cleaned)


async def _alpha_task(prompt: str, cdp_url: str, launch: bool, timeout: int, cfg: dict) -> str:
    """Run Alpha Task-mode mining/advisory on persistent Task chat or temp Task tab."""
    gw = gemini_web_tools
    cdp_port = _validate_local_cdp_url(cdp_url)
    base = cfg["alphaBase"]
    if not re.fullmatch(r"https://gemini\.google\.com/u/\d+/app", base):
        raise ValueError("Alpha account route missing")

    persistent = bool(cfg.get("persistentTaskChat", False))
    chat_id = str(cfg.get("alphaChatId") or "").strip()
    if chat_id:
        gw.bind_chat_cdp_url(chat_id, cdp_url)
    enable_mcp = bool(cfg.get("enableMcp", False))
    files = [str(p) for p in (cfg.get("files") or []) if isinstance(p, str) and p.strip()]
    owner = gw._DRIVER_BUSY_TAB_NAME + ":" + str(int((time.time() + timeout + 120) * 1000))

    async with gw.async_playwright() as pw:
        browser = await browser_tools._connect_cdp(pw, cdp_url, launch)
        page = None
        created_page = False
        orig_name: str | None = None
        try:
            main = (
                next((p for p in browser_tools._all_pages(browser) if gw._extract_chat_id(p.url) == chat_id), None)
                if chat_id
                else None
            )
            if main and gw._app_base_url(main.url) != base:
                raise RuntimeError("Alpha main chat account changed")

            use_new_chat = True
            if persistent and chat_id:
                if main is not None:
                    page = main
                    orig_name = str(await page.evaluate("() => String(window.name || '')"))
                    await _set_tab_owner(page, owner, add_init=False)
                else:
                    ctx = browser.contexts[0] if getattr(browser, "contexts", None) else await browser.new_context()
                    page = await ctx.new_page()
                    created_page = True
                    await _set_tab_owner(page, owner, add_init=True)
                    await gw._safe_goto(page, f"{base}/{chat_id}", timeout_ms=30000)
                    await _set_tab_owner(page, owner, add_init=False)
                await _wait_page_ready(page, gw, timeout_s=15.0)
                if gw._app_base_url(page.url) != base:
                    raise RuntimeError("Alpha main chat account changed")

                cur_cid = gw._extract_chat_id(page.url)
                is_task_chat = cur_cid == chat_id and await gw._is_existing_task_chat(page, wait_s=3.0)
                if is_task_chat:
                    if not await gw._wait_idle_before_send(page):
                        raise RuntimeError("Alpha persistent chat is still generating")
                    use_new_chat = False
                    print(f"Edge CDP {cdp_port}, persistent Task chat {chat_id}, mcp={enable_mcp}", flush=True)
                else:
                    # Old chat ID missing or not a Task thread -> recreate cleanly in Task mode.
                    if gw._extract_chat_id(page.url):
                        await gw._safe_goto(page, base, timeout_ms=30000)
                    await _set_tab_owner(page, owner, add_init=False)
                    await gw._require_task_mode(page, select=True)
                    use_new_chat = True
                    print(f"Edge CDP {cdp_port}, persistent chat {chat_id} unavailable; recreated Task chat", flush=True)
            else:
                page = await (main.context if main else browser.contexts[0]).new_page()
                created_page = True
                await _set_tab_owner(page, owner, add_init=True)
                await gw._safe_goto(page, base, timeout_ms=30000)
                await _set_tab_owner(page, owner, add_init=False)
                await gw._require_task_mode(page, select=True)
                if gw._app_base_url(page.url) != base or gw._extract_chat_id(page.url):
                    raise RuntimeError("Unexpected account or chat before Alpha task")
                print(f"Edge CDP {cdp_port}, route {base}, main matched: {bool(main)}", flush=True)

            prev_count, prev_text = await gw._send_prompt_on_page(
                page, prompt, files, enable_mcp=enable_mcp, new_chat=use_new_chat, task_mode=True
            )
            cur_cid_after_send = gw._extract_chat_id(page.url) or chat_id
            if cur_cid_after_send:
                gw.bind_chat_cdp_url(cur_cid_after_send, cdp_url, url=page.url)
            print("Task selected and verified before send", flush=True)

            last: str | None = None
            invalid_ticks = 0
            for _ in range(timeout):
                await asyncio.sleep(1)
                if gw._app_base_url(page.url) != base or not await page.evaluate("owner => window.name === owner", owner):
                    raise RuntimeError("Alpha tab ownership lost")
                gw._raise_if_issue(await gw._page_state_issue(page))
                if await gw._is_generating(page):
                    last = None
                    invalid_ticks = 0
                    continue
                cnt, raw = await gw._extract_last_response(page)
                if not raw or (cnt <= prev_count and raw == prev_text):
                    last = None
                    invalid_ticks = 0
                    continue
                if raw != last:
                    last = raw
                    invalid_ticks = 0
                    continue
                advice = _parse_alpha_advice(raw)
                if advice is not None:
                    return _serialize_alpha_advice(advice)
                invalid_ticks += 1
                if invalid_ticks >= 2 and not await gw._is_empty_response_still_thinking(page):
                    raise RuntimeError("invalid alpha advice")
            raise RuntimeError("Task mode confirmed but no complete Alpha advice returned")
        finally:
            if page is not None and not page.is_closed():
                try:
                    is_owned = await page.evaluate("owner => window.name === owner", owner)
                except Exception:
                    is_owned = False
                if created_page and is_owned:
                    await page.close()
                elif not created_page and orig_name is not None and is_owned:
                    try:
                        await page.evaluate("n => { window.name = n; }", orig_name)
                    except Exception:
                        pass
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
                print(datetime.now().isoformat(timespec="seconds"), message, file=f)
        enable_mcp = bool(cfg.get("enableMcp", False))
        timeout_sec = _resolve_timeout_sec(cfg, 240, enable_mcp=enable_mcp)
        cdp_port = browser_tools._cdp_port(cdp_url)
        note(
            f"start CDP {cdp_port} {cfg['alphaBase']} persistent={bool(cfg.get('persistentTaskChat', False))} "
            f"mcp={enable_mcp} timeout={timeout_sec}s"
        )
        try:
            reply = await _alpha_task(prompt, cdp_url, launch_edge, timeout_sec, cfg)
        except Exception as exc:
            note(f"failed {type(exc).__name__} {str(exc).splitlines()[0][:120]}")
            raise
        note("Task verified, received " + reply)
        path = report_dir / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.md"
        path.write_text("# Gemini Task verified\n\n" + reply + "\n", encoding="utf-8")
        return path

    enable_mcp = bool(cfg.get("enableMcp", True))
    timeout_sec = _resolve_timeout_sec(cfg, 180, enable_mcp=enable_mcp)
    parallel_args: dict[str, Any] = {
        "Tasks": [task_item],
        "ParentSession": f"Wake-{name}",
        "TimeoutSec": timeout_sec,
        "CloseAfter": True,
        "CleanupExtraTabs": False,
        "EnableMcp": enable_mcp,
    }
    if "taskMode" in cfg or "TaskMode" in cfg:
        parallel_args["TaskMode"] = bool(cfg.get("taskMode", cfg.get("TaskMode")))
    blocks = await gemini_web_tools._handle_run_parallel(parallel_args, cdp_url, launch_edge)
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
