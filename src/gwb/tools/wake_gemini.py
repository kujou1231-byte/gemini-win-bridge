"""Standalone entrypoint invoked by Windows Task Scheduler to wake Gemini Web."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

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
        "bug_reports",
        "step1_enum_jobs",
        "step2_remedy_jobs",
        "distilled_learnings",
        "kb_sync_requested",
    }
)
_STEP1_ENUM_ALLOWED_KEYS = frozenset(
    {"region", "universe", "dataset", "limit", "neutralization", "probe_mode", "quick_mode"}
)
_STEP2_REMEDY_ALLOWED_KEYS = frozenset({"alpha_id", "mode"})
_STEP2_REMEDY_MODES = frozenset({"auto", "step2", "ablate", "scan_decay", "scan_neut", "step3", "cross_universe"})
_DISTILLED_LEARNING_ALLOWED_KEYS = frozenset(
    {"scope", "region", "dataset", "pattern_type", "kind", "summary", "lesson", "evidence", "source"}
)
_BUG_REPORT_ALLOWED_KEYS = frozenset(
    {"component", "severity", "title", "symptom", "evidence", "files", "suspected_files"}
)
_BUG_REPORT_STR_KEYS = ("component", "severity", "title", "symptom", "evidence")
_BUG_COMPONENTS = frozenset({"brain-app", "nb-bridge", "aiworker", "gwb", "unknown"})
_BUG_SEVERITIES = frozenset({"high", "medium", "low"})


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


def _is_valid_bug_report(item: Any) -> bool:
    if isinstance(item, str):
        return bool(item.strip()) and len(item) <= 400
    if not isinstance(item, dict) or not set(item).issubset(_BUG_REPORT_ALLOWED_KEYS):
        return False
    for key in _BUG_REPORT_STR_KEYS:
        if key in item and not isinstance(item[key], str):
            return False
    for files_key in ("files", "suspected_files"):
        if files_key in item and not _is_valid_str_list(item[files_key]):
            return False
    title_or_symptom = str(item.get("title") or "").strip() or str(item.get("symptom") or "").strip()
    return bool(title_or_symptom)


def _is_valid_step1_enum_job(item: Any) -> bool:
    if not isinstance(item, dict) or not set(item).issubset(_STEP1_ENUM_ALLOWED_KEYS):
        return False
    region = item.get("region")
    universe = item.get("universe")
    dataset = item.get("dataset")
    if not isinstance(region, str) or region not in _ALPHA_REGIONS:
        return False
    if not isinstance(universe, str) or not universe.strip():
        return False
    if not isinstance(dataset, str) or not dataset.strip():
        return False
    if "limit" in item:
        lim = item["limit"]
        if isinstance(lim, bool) or not isinstance(lim, int) or not (1 <= lim <= 120):
            return False
    if "neutralization" in item and not isinstance(item["neutralization"], str):
        return False
    if "probe_mode" in item and not isinstance(item["probe_mode"], bool):
        return False
    if "quick_mode" in item and not isinstance(item["quick_mode"], bool):
        return False
    return True


def _is_valid_step2_remedy_job(item: Any) -> bool:
    if isinstance(item, str):
        return bool(item.strip())
    if not isinstance(item, dict) or not set(item).issubset(_STEP2_REMEDY_ALLOWED_KEYS):
        return False
    alpha_id = item.get("alpha_id")
    if not isinstance(alpha_id, str) or not alpha_id.strip():
        return False
    if "mode" in item:
        mode = item["mode"]
        if not isinstance(mode, str) or mode not in _STEP2_REMEDY_MODES:
            return False
    return True


def _is_valid_distilled_learning(item: Any) -> bool:
    if isinstance(item, str):
        return bool(item.strip()) and len(item) <= 500
    if not isinstance(item, dict) or not set(item).issubset(_DISTILLED_LEARNING_ALLOWED_KEYS):
        return False
    for key in _DISTILLED_LEARNING_ALLOWED_KEYS:
        if key in item and not isinstance(item[key], str):
            return False
    summary_or_lesson = str(item.get("summary") or "").strip() or str(item.get("lesson") or "").strip()
    return bool(summary_or_lesson)


def _validate_alpha_advice(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    region = data.get("region")
    focus = data.get("focus")
    if not isinstance(region, str) or region not in _ALPHA_REGIONS:
        return None
    if not isinstance(focus, str) or focus not in _ALPHA_FOCUSES:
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
    if "bug_reports" in data:
        bugs = data["bug_reports"]
        if not isinstance(bugs, list) or len(bugs) > 10 or not all(_is_valid_bug_report(b) for b in bugs):
            return None
    if "step1_enum_jobs" in data:
        jobs = data["step1_enum_jobs"]
        if not isinstance(jobs, list) or len(jobs) > 8 or not all(_is_valid_step1_enum_job(j) for j in jobs):
            return None
    if "step2_remedy_jobs" in data:
        remedies = data["step2_remedy_jobs"]
        if (
            not isinstance(remedies, list)
            or len(remedies) > 12
            or not all(_is_valid_step2_remedy_job(r) for r in remedies)
        ):
            return None
    if "kb_sync_requested" in data and not isinstance(data["kb_sync_requested"], bool):
        return None
    if "distilled_learnings" in data:
        learnings = data["distilled_learnings"]
        if (
            not isinstance(learnings, list)
            or len(learnings) > 10
            or not all(_is_valid_distilled_learning(item) for item in learnings)
        ):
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


def _normalize_bug_report(item: str | dict[str, Any]) -> tuple[str, str, str, str, str, str, list[str], str]:
    """Normalize a validated bug report into shared JSONL fields and explicit severity."""
    if isinstance(item, str):
        text = item.strip()
        comp, sev, explicit_sev = "unknown", "medium", ""
        title, symptom, evidence, files = text, text, "", []
    else:
        raw_comp = str(item.get("component") or "").strip().lower()
        comp = raw_comp if raw_comp in _BUG_COMPONENTS else "unknown"
        explicit_sev = str(item.get("severity") or "").strip().lower()
        sev = explicit_sev if explicit_sev in _BUG_SEVERITIES else "medium"
        raw_title = str(item.get("title") or "").strip()
        raw_symptom = str(item.get("symptom") or "").strip()
        title = raw_title or raw_symptom
        symptom = raw_symptom
        evidence = str(item.get("evidence") or "").strip()
        files = []
        for fkey in ("suspected_files", "files"):
            val = item.get(fkey)
            if isinstance(val, list):
                for entry in val:
                    fs = str(entry).strip()
                    if fs and fs not in files:
                        files.append(fs)
    fp = f"{comp}:{re.sub(r'\s+', ' ', title.strip().lower())[:80]}"
    return fp, comp, sev, title, symptom, evidence, files, explicit_sev


def _atomic_write_text(target: Path, payload: str) -> None:
    """Write text atomically to target with Windows PermissionError retry."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{os.urandom(2).hex()}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _persist_alpha_bug_reports(advice: dict[str, Any], report_dir: Path) -> int:
    """Upsert watchdog bug_reports into sibling notebook_alpha_bridge/gemini_bug_reports.jsonl."""
    bugs = advice.get("bug_reports")
    if not isinstance(bugs, list) or not bugs:
        return 0

    target = Path(report_dir).parent / "notebook_alpha_bridge" / "gemini_bug_reports.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)

    entries: list[tuple[dict[str, Any] | None, str]] = []
    open_by_fp: dict[str, dict[str, Any]] = {}
    if target.is_file():
        for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                entries.append((None, line))
                continue
            if not isinstance(rec, dict):
                entries.append((None, line))
                continue
            entries.append((rec, line))
            if str(rec.get("status") or "").strip().lower() == "open":
                fp_existing = rec.get("fingerprint")
                if isinstance(fp_existing, str) and fp_existing not in open_by_fp:
                    open_by_fp[fp_existing] = rec

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    persisted = 0
    for item in bugs:
        if not _is_valid_bug_report(item):
            continue
        fp, comp, sev, title, symptom, evidence, files, explicit_sev = _normalize_bug_report(item)
        existing = open_by_fp.get(fp)
        if existing is not None:
            existing["occurrences"] = int(existing.get("occurrences") or 0) + 1
            existing["last_seen_at"] = now_str
            if symptom:
                existing["symptom"] = symptom
            if evidence:
                existing["evidence"] = evidence
            if explicit_sev in _BUG_SEVERITIES:
                existing["severity"] = explicit_sev
            if files:
                cur_files = existing.get("suspected_files")
                merged = list(cur_files) if isinstance(cur_files, list) else []
                for f in files:
                    if f not in merged:
                        merged.append(f)
                existing["suspected_files"] = merged
        else:
            rec = {
                "bug_id": f"BUG-{now_dt:%Y%m%d-%H%M%S}-{os.urandom(2).hex()}",
                "fingerprint": fp,
                "component": comp,
                "severity": sev,
                "title": title,
                "symptom": symptom,
                "evidence": evidence,
                "suspected_files": files,
                "reporter": "gemini-watchdog",
                "status": "open",
                "occurrences": 1,
                "first_seen_at": now_str,
                "last_seen_at": now_str,
                "resolved_at": "",
                "resolution": "",
                "commit": "",
            }
            entries.append((rec, ""))
            open_by_fp[fp] = rec
        persisted += 1

    if persisted == 0:
        return 0

    lines = [
        json.dumps(rec, ensure_ascii=False) if rec is not None else raw
        for rec, raw in entries
    ]
    payload = "\n".join(lines) + "\n"
    _atomic_write_text(target, payload)
    return persisted


_DISTILLED_LEARNINGS_CAP = 120


def _distilled_learning_dedup_key(rec: dict[str, Any]) -> tuple[str, str, str, str]:
    scope = str(rec.get("scope") or "").strip().upper()
    dataset = str(rec.get("dataset") or "").strip().lower()
    pattern_type = str(rec.get("pattern_type") or "").strip().upper()
    summary = re.sub(r"\s+", " ", str(rec.get("summary") or "").strip().lower())[:100]
    return (scope, dataset, pattern_type, summary)


def _normalize_distilled_learning(
    item: str | dict[str, Any], default_scope: str, now_str: str
) -> dict[str, str]:
    if isinstance(item, str):
        return {
            "source": "gemini-watchdog",
            "scope": default_scope,
            "dataset": "",
            "pattern_type": "DATASET_INSIGHT",
            "summary": item.strip(),
            "evidence": "",
            "recorded_at": now_str,
        }
    scope = str(item.get("scope") or item.get("region") or "").strip().upper() or default_scope
    dataset = str(item.get("dataset") or "").strip()
    pattern_type = (
        str(item.get("pattern_type") or item.get("kind") or "").strip().upper() or "DATASET_INSIGHT"
    )
    raw_summary = str(item.get("summary") or "").strip()
    raw_lesson = str(item.get("lesson") or "").strip()
    summary = raw_summary or raw_lesson
    evidence = str(item.get("evidence") or "").strip()
    if not evidence and raw_summary and raw_lesson and raw_lesson != raw_summary:
        evidence = raw_lesson
    source = str(item.get("source") or "").strip() or "gemini-watchdog"
    return {
        "source": source,
        "scope": scope,
        "dataset": dataset,
        "pattern_type": pattern_type,
        "summary": summary,
        "evidence": evidence,
        "recorded_at": now_str,
    }


def _persist_alpha_distilled_learnings(advice: dict[str, Any], report_dir: Path) -> int:
    """Idempotently merge distilled_learnings into sibling notebook_alpha_bridge/verified_learnings.json."""
    items = advice.get("distilled_learnings")
    if not isinstance(items, list) or not items:
        return 0

    bridge_dir = Path(report_dir).parent / "notebook_alpha_bridge"
    target = bridge_dir / "verified_learnings.json"
    dirty_flag = bridge_dir / "learnings_dirty.json"

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                store = dict(loaded)
        except ValueError:
            store = {}

    if "verified_champions" not in store:
        store["verified_champions"] = []
    if "dead_ends" not in store:
        store["dead_ends"] = []
    if "exhausted_seed_ids" not in store:
        store["exhausted_seed_ids"] = []
    if "rule_corrections" not in store:
        store["rule_corrections"] = []

    raw_insights = store.get("distilled_insights")
    insights: list[dict[str, Any]] = (
        [dict(x) for x in raw_insights if isinstance(x, dict)]
        if isinstance(raw_insights, list)
        else []
    )
    seen = {_distilled_learning_dedup_key(rec) for rec in insights}

    default_scope = str(advice.get("region") or "").strip().upper() or "GLOBAL"
    added = 0
    for item in items:
        if not _is_valid_distilled_learning(item):
            continue
        rec = _normalize_distilled_learning(item, default_scope, now_str)
        key = _distilled_learning_dedup_key(rec)
        if key in seen:
            continue
        seen.add(key)
        insights.append(rec)
        added += 1

    if added == 0:
        return 0

    if len(insights) > _DISTILLED_LEARNINGS_CAP:
        insights = insights[-_DISTILLED_LEARNINGS_CAP:]

    store["updated_at"] = now_str
    store["distilled_insights"] = insights
    _atomic_write_text(target, json.dumps(store, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(
        dirty_flag,
        json.dumps(
            {
                "dirty": True,
                "updated_at": now_str,
                "added": added,
                "source": "gemini-watchdog",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    return added


_JOB_LOCKS_DIR = "wake-jobs"


@contextmanager
def _try_job_lock(name: str):
    """Acquire non-blocking exclusive per-job lock; yields True if acquired, False if another run holds it."""
    lock_dir = config_dir() / _JOB_LOCKS_DIR
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "job"))
    lock_path = lock_dir / f".{safe}.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        if msvcrt is not None:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:  # pragma: no cover
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        if acquired:
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        yield acquired
    finally:
        if acquired:
            try:
                if msvcrt is not None:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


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
                    busy_fn = getattr(gw, "_is_driver_busy_page", None)
                    if callable(busy_fn) and await busy_fn(page):
                        raise RuntimeError("Alpha persistent chat is currently owned by another active run")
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
        with _try_job_lock(name) as acquired:
            if not acquired:
                note("skipped: active wake run already holds lock")
                return report_dir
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
            advice = _parse_alpha_advice(reply)
            if advice is not None:
                persisted = _persist_alpha_bug_reports(advice, report_dir)
                if persisted > 0:
                    note(f"persisted {persisted} bug_report(s)")
                persisted_learnings = _persist_alpha_distilled_learnings(advice, report_dir)
                if persisted_learnings > 0:
                    note(f"persisted {persisted_learnings} distilled_learning(s)")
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
