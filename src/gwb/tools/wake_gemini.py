"""Standalone entrypoint invoked by Windows Task Scheduler to wake Gemini Web."""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import inspect
import json
import logging
import math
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


_ALPHA_CDP_PORT = 9223
_ALPHA_CDP_URL = "http://127.0.0.1:9223"
_ALPHA_REGIONS = frozenset({"DEU", "GBR", "EUR", "USA", "GLB"})
_ALPHA_FOCUSES = frozenset({"coverage", "cost", "turnover", "orthogonal", "recent", "subuniverse"})
_ALPHA_PRIORITIES = frozenset({"critical", "high", "medium", "normal", "low", "urgent", "p0", "p1", "p2", "p3"})
_ALPHA_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "decision_id",
        "valid_until",
        "priority",
        "region",
        "focus",
        "universe",
        "target_datasets",
        "priority_remedy_ids",
        "stop_datasets",
        "remedy",
        "notes",
        "reason",
        "rationale",
        "expected_improvement",
        "evidence",
        "bug_reports",
        "step1_enum_jobs",
        "step2_remedy_jobs",
        "distilled_learnings",
        "kb_sync_requested",
    }
)
_TARGET_DATASET_ALLOWED_KEYS = frozenset(
    {"region", "universe", "dataset", "reason", "priority", "limit"}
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

ALPHA_V2_SCHEMA_CONTRACT = (
    "\n\n[Alpha Advice Schema v2 Contract]\n"
    "在回复结尾仅输出一个合法的 ```json ... ``` 数据对象（严禁输出可执行脚本或命令行指令），"
    "包含字段：`schema_version` (2), `decision_id`, `valid_until` (ISO-8601), `priority` "
    "(critical|high|medium|normal|low), `region`, `focus`, `target_datasets`, `stop_datasets`, "
    "`priority_remedy_ids`, `kb_sync_requested`, `expected_improvement`, `evidence`"
    "（兼容 `universe`, `step1_enum_jobs`, `step2_remedy_jobs`, `bug_reports`, `distilled_learnings`, "
    "`notes`, `reason`, `rationale`）。"
)


def _build_alpha_prompt(prompt: str, cfg: dict[str, Any] | None = None) -> str:
    base_prompt = str(prompt or "").strip()
    if not base_prompt:
        return base_prompt
    if cfg and cfg.get("appendSchemaPrompt") is False:
        return base_prompt
    if "schema_version" in base_prompt:
        return base_prompt
    return f"{base_prompt}{ALPHA_V2_SCHEMA_CONTRACT}"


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


def _is_valid_iso_or_epoch(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return math.isfinite(val) and val > 0
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned or len(cleaned) > 64:
            return False
        try:
            datetime.fromisoformat(cleaned)
            return True
        except ValueError:
            return False
    return False


def _is_valid_priority(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return 1 <= val <= 5
    if isinstance(val, str):
        return val.strip().lower() in _ALPHA_PRIORITIES
    return False


def _is_valid_flat_dict(val: Any, *, max_keys: int = 16) -> bool:
    if not isinstance(val, dict) or not (1 <= len(val) <= max_keys):
        return False
    for k, v in val.items():
        if not isinstance(k, str) or not k.strip() or len(k) > 64:
            return False
        if isinstance(v, str):
            if len(v) > 500:
                return False
        elif isinstance(v, bool) or isinstance(v, int):
            continue
        elif isinstance(v, float):
            if not math.isfinite(v):
                return False
        else:
            return False
    return True


def _is_valid_target_dataset(item: Any) -> bool:
    if isinstance(item, str):
        cleaned = item.strip()
        return bool(cleaned) and len(cleaned) <= 128
    if not isinstance(item, dict) or not set(item).issubset(_TARGET_DATASET_ALLOWED_KEYS):
        return False
    ds = item.get("dataset")
    if not isinstance(ds, str) or not ds.strip() or len(ds.strip()) > 64:
        return False
    if "region" in item and (not isinstance(item["region"], str) or item["region"] not in _ALPHA_REGIONS):
        return False
    if "universe" in item and (not isinstance(item["universe"], str) or not item["universe"].strip()):
        return False
    if "reason" in item and not isinstance(item["reason"], str):
        return False
    if "priority" in item and not _is_valid_priority(item["priority"]):
        return False
    if "limit" in item:
        lim = item["limit"]
        if isinstance(lim, bool) or not isinstance(lim, int) or not (1 <= lim <= 120):
            return False
    return True


def _is_valid_expected_improvement(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return math.isfinite(val)
    if isinstance(val, str):
        cleaned = val.strip()
        return bool(cleaned) and len(cleaned) <= 500
    if isinstance(val, dict):
        return _is_valid_flat_dict(val)
    return False


def _is_valid_evidence(val: Any) -> bool:
    if isinstance(val, str):
        cleaned = val.strip()
        return bool(cleaned) and len(cleaned) <= 1000
    if isinstance(val, dict):
        return _is_valid_flat_dict(val)
    if isinstance(val, list):
        if len(val) > 20:
            return False
        return all(
            (isinstance(x, str) and bool(x.strip()) and len(x.strip()) <= 500) or _is_valid_flat_dict(x)
            for x in val
        )
    return False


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
    if "schema_version" in data:
        sv = data["schema_version"]
        if isinstance(sv, bool) or not isinstance(sv, int) or sv not in (1, 2):
            return None
    region = data.get("region")
    focus = data.get("focus")
    if not isinstance(region, str) or region not in _ALPHA_REGIONS:
        return None
    if not isinstance(focus, str) or focus not in _ALPHA_FOCUSES:
        return None
    if not set(data).issubset(_ALPHA_ALLOWED_KEYS):
        return None
    if "decision_id" in data:
        did = data["decision_id"]
        if not isinstance(did, str) or not did.strip() or len(did.strip()) > 128 or "\n" in did or "\r" in did:
            return None
    if "valid_until" in data and not _is_valid_iso_or_epoch(data["valid_until"]):
        return None
    if "priority" in data and not _is_valid_priority(data["priority"]):
        return None
    if "universe" in data and (not isinstance(data["universe"], str) or not data["universe"].strip()):
        return None
    if "target_datasets" in data:
        tds = data["target_datasets"]
        if not isinstance(tds, list) or len(tds) > 24 or not all(_is_valid_target_dataset(x) for x in tds):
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
    if "expected_improvement" in data and not _is_valid_expected_improvement(data["expected_improvement"]):
        return None
    if "evidence" in data and not _is_valid_evidence(data["evidence"]):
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


_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)(?:```|$)", re.IGNORECASE)


def _parse_alpha_advice_strict(raw_text: str) -> dict[str, Any] | None:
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


def _extract_repair_candidate(raw_text: str) -> str | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced_blocks = [m.group(1) for m in _FENCED_BLOCK_RE.finditer(text) if "{" in m.group(1)]
    if fenced_blocks:
        chosen = fenced_blocks[-1]
        first = chosen.find("{")
        return chosen[first:] if first != -1 else None

    # Locate the last plausible top-level JSON object start outside string literals.
    in_string = False
    escape = False
    depth = 0
    candidate_starts: list[int] = []
    fallback_starts: list[int] = []
    n = len(text)
    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                fallback_starts.append(i)
                j = i + 1
                while j < n and text[j].isspace():
                    j += 1
                if j < n and text[j] in ('"', "}"):
                    candidate_starts.append(i)
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
    if candidate_starts:
        return text[candidate_starts[-1] :]
    if fallback_starts:
        return text[fallback_starts[-1] :]
    return None


def _repair_alpha_advice_json(raw_text: str) -> str | None:
    """Attempt 1 deterministic structural repair: strip fences/chatter, trim trailing commas, close truncated brackets."""
    src = _extract_repair_candidate(raw_text)
    if not src:
        return None
    out: list[str] = []
    stack: list[str] = []
    in_string = False
    escape = False

    def _strip_trailing_comma_in_out() -> None:
        ws_tail: list[str] = []
        while out and out[-1].isspace():
            ws_tail.append(out.pop())
        if out and out[-1] == ",":
            out.pop()
        while ws_tail:
            out.append(ws_tail.pop())

    for ch in src:
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
        elif ch == "{":
            stack.append("}")
            out.append(ch)
        elif ch == "[":
            stack.append("]")
            out.append(ch)
        elif ch in ("}", "]"):
            if ch not in stack:
                continue
            _strip_trailing_comma_in_out()
            while stack and stack[-1] != ch:
                out.append(stack.pop())
            if stack and stack[-1] == ch:
                stack.pop()
                out.append(ch)
            if not stack:
                break
        else:
            out.append(ch)

    if in_string:
        if escape and out and out[-1] == "\\":
            out.pop()
        out.append('"')

    repaired = "".join(out).rstrip()
    while repaired.endswith(","):
        repaired = repaired[:-1].rstrip()
    if stack:
        repaired = repaired + "".join(reversed(stack))
    return repaired


def _preserve_raw_reply(raw_text: str, raw_dir: Path) -> Path:
    """Persist unparsed Gemini reply verbatim to disk before attempting repair."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / f"alpha-raw-{datetime.now():%Y%m%d-%H%M%S}-{os.urandom(2).hex()}.txt"
    _atomic_write_text(target, raw_text if raw_text is not None else "")
    return target


def _parse_alpha_advice(
    raw_text: str,
    *,
    allow_repair: bool = True,
    raw_dump_dir: Path | None = None,
    meta_out: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    strict = _parse_alpha_advice_strict(raw_text)
    if strict is not None:
        if meta_out is not None:
            meta_out["repaired"] = False
        return strict

    if raw_dump_dir is not None and (raw_text or "").strip():
        raw_path = _preserve_raw_reply(raw_text, raw_dump_dir)
        if meta_out is not None:
            meta_out["raw_path"] = str(raw_path)

    if not allow_repair:
        if meta_out is not None:
            meta_out["repaired"] = False
        return None

    repaired_text = _repair_alpha_advice_json(raw_text)
    if repaired_text:
        repaired_advice = _parse_alpha_advice_strict(repaired_text)
        if repaired_advice is not None:
            if meta_out is not None:
                meta_out["repaired"] = True
            return repaired_advice

    if meta_out is not None:
        meta_out["repaired"] = False
    return None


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
_CURRENT_JOB_LOCK_HELD: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_CURRENT_JOB_LOCK_HELD", default=False
)
_CURRENT_BACKOFF_BOX: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "_CURRENT_BACKOFF_BOX", default=None
)
_SESSION_RECOVERY_FAILURE_THRESHOLD = 2
_DEGRADED_FAILURE_THRESHOLD = 3
_ORIG_GW_SAFE_RELOAD = getattr(gemini_web_tools, "_safe_reload", None)
_LAST_ALPHA_STAGE_TIMINGS: dict[str, Any] | None = None


def _append_alpha_event(state_dir: Path | None, message: str, *, create_dir: bool = False) -> None:
    if state_dir is None:
        return
    try:
        if create_dir:
            state_dir.mkdir(parents=True, exist_ok=True)
        elif not state_dir.is_dir():
            return
        events = state_dir / "alpha_task_events.log"
        with events.open("a", encoding="utf-8") as f:
            print(datetime.now().isoformat(timespec="seconds"), message, file=f)
    except OSError:
        pass


@contextmanager
def _try_job_lock(name: str):
    """Acquire non-blocking exclusive per-job lock; yields True if acquired, False if another run holds it."""
    lock_dir = config_dir() / _JOB_LOCKS_DIR
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "job"))
    lock_path = lock_dir / f".{safe}.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    ctx_token: contextvars.Token[bool] | None = None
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
            ctx_token = _CURRENT_JOB_LOCK_HELD.set(True)
        yield acquired
    finally:
        if ctx_token is not None:
            try:
                _CURRENT_JOB_LOCK_HELD.reset(ctx_token)
            except ValueError:
                pass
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


def _parse_driver_busy_name(raw_name: str | None, gw: Any) -> tuple[bool, int | None]:
    """Return (is_driver_busy_marker, expiry_epoch_ms_or_None)."""
    val = str(raw_name or "")
    busy_tag = str(getattr(gw, "_DRIVER_BUSY_TAB_NAME", "__gwb_driver_busy__"))
    if val == busy_tag:
        return True, None
    prefix = busy_tag + ":"
    if val.startswith(prefix):
        raw_ts = val[len(prefix) :].strip()
        try:
            return True, int(raw_ts)
        except ValueError:
            return True, 0
    return False, None


async def _safe_is_generating(gw: Any, page: Any) -> bool:
    fn = getattr(gw, "_is_generating", None)
    if not callable(fn):
        return False
    try:
        return bool(await fn(page))
    except Exception:
        return False


async def _reclaim_or_check_driver_busy_lock(
    page: Any,
    gw: Any,
    *,
    job_lock_held: bool,
    cdp_locked: bool,
    state_dir: Path | None = None,
    create_event_dir: bool = False,
) -> str:
    """Inspect window.name after acquiring cdp_lock; reclaim expired/orphan __gwb_driver_busy__ locks idempotently."""
    raw_name = str(await page.evaluate("() => String(window.name || '')"))
    is_busy_tag, exp_ms = _parse_driver_busy_name(raw_name, gw)
    now_ms = int(time.time() * 1000)

    if is_busy_tag:
        is_expired = exp_ms is not None and exp_ms <= now_ms
        in_mem_busy = getattr(page, "_gwb_driver_busy", False) is True
        can_reclaim_orphan = (
            bool(job_lock_held)
            and bool(cdp_locked)
            and not in_mem_busy
            and not await _safe_is_generating(gw, page)
        )
        if is_expired or can_reclaim_orphan:
            await page.evaluate("n => { window.name = n; }", "")
            reason_tag = "expired" if is_expired else "orphan_with_job_and_cdp_lock"
            _append_alpha_event(
                state_dir,
                f"reclaimed {reason_tag} driver_busy window.name={raw_name!r}",
                create_dir=create_event_dir,
            )
            return ""
        err = RuntimeError("Alpha persistent chat is currently owned by another active run")
        setattr(err, "_alpha_polite_skip", True)
        raise err

    busy_fn = getattr(gw, "_is_driver_busy_page", None)
    if callable(busy_fn) and await busy_fn(page):
        err = RuntimeError("Alpha persistent chat is currently owned by another active run")
        setattr(err, "_alpha_polite_skip", True)
        raise err
    return raw_name


async def _release_tab_owner_safely(
    page: Any,
    gw: Any,
    *,
    owner: str,
    created_page: bool,
    orig_name: str | None,
    owner_written: bool,
) -> None:
    """Idempotently clear/restore our window.name owner lease in finally without leaking orphan __gwb_driver_busy__."""
    if page is None:
        return
    try:
        if page.is_closed():
            return
    except Exception:
        return

    is_owned = False
    for attempt in range(2):
        try:
            is_owned = bool(await page.evaluate("owner => window.name === owner", owner))
            break
        except Exception:
            if attempt == 0:
                await asyncio.sleep(0.05)

    cur_name = ""
    if not is_owned:
        try:
            cur_name = str(await page.evaluate("() => String(window.name || '')"))
        except Exception:
            cur_name = ""
        if cur_name == owner:
            is_owned = True
        else:
            is_busy_cur, exp_ms_cur = _parse_driver_busy_name(cur_name, gw)
            if is_busy_cur and exp_ms_cur is not None and exp_ms_cur <= int(time.time() * 1000):
                try:
                    await page.evaluate("n => { window.name = n; }", "")
                except Exception:
                    pass

    if created_page:
        if is_owned or owner_written:
            if is_owned:
                try:
                    await page.evaluate("n => { window.name = n; }", "")
                except Exception:
                    pass
                try:
                    await page.close()
                except Exception:
                    pass
        return

    if is_owned:
        safe_restore = (
            ""
            if (orig_name is None or _parse_driver_busy_name(orig_name, gw)[0])
            else orig_name
        )
        for attempt in range(2):
            try:
                await page.evaluate("n => { window.name = n; }", safe_restore)
                break
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(0.05)


async def _set_tab_owner(page: Any, owner: str, *, add_init: bool = True) -> None:
    if add_init and hasattr(page, "add_init_script"):
        await page.add_init_script(f"window.name = {json.dumps(owner)};")
    await page.evaluate("owner => { window.name = owner; }", owner)


async def _wait_page_ready(
    page: Any, gw: Any, timeout_s: float = 15.0, *, expected_base: str = ""
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        gw._raise_if_issue(await gw._page_state_issue(page))
        box = await gw._find_first_visible(page, gw._INPUT_SELECTORS, timeout_ms=300)
        if box is not None:
            return
        await asyncio.sleep(0.4)
    gw._raise_if_issue(await gw._page_state_issue(page))
    if expected_base and gw._app_base_url(getattr(page, "url", "") or "") != expected_base:
        raise gw._AccountRiskError(
            f"Alpha account route mismatch while waiting for page ready: expected {expected_base}"
        )


_LOCAL_CDP_URL_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):(\d{1,5})/?$", re.IGNORECASE)


def _validate_local_cdp_url(cdp_url: str, *, required_port: int = _ALPHA_CDP_PORT) -> int:
    """Strictly validate local loopback Edge CDP URL and enforce required port (9223, never 9222)."""
    cleaned = str(cdp_url or "").strip()
    m = _LOCAL_CDP_URL_RE.fullmatch(cleaned)
    if not m:
        raise ValueError(
            f"Alpha supervisor strictly requires local Edge CDP http://127.0.0.1:{required_port} "
            f"or http://localhost:{required_port} (never fallback to 9222), got {cdp_url!r}"
        )
    port = browser_tools._cdp_port(cleaned)
    if port != required_port:
        raise ValueError(
            f"Alpha supervisor strictly requires Edge CDP port {required_port} (never fallback to 9222), "
            f"got port {port} ({cdp_url!r})"
        )
    return port


def _resolve_alpha_state_dir(cfg: dict[str, Any] | None = None) -> Path:
    if isinstance(cfg, dict) and cfg.get("reportDir"):
        return Path(str(cfg["reportDir"]))
    return config_dir() / "alpha-watchdog"


def _backoff_state_path(state_dir: Path) -> Path:
    return state_dir / "alpha_supervisor_backoff.json"


def _load_alpha_backoff(state_dir: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "consecutive_failures": 0,
        "next_allowed_at": 0.0,
        "last_error": "",
        "degraded": False,
        "recovery_required": False,
        "stage": "healthy",
    }
    path = _backoff_state_path(state_dir)
    if not path.is_file():
        return dict(default_state)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            failures = int(loaded.get("consecutive_failures") or 0)
            degraded = bool(loaded.get("degraded", failures >= _DEGRADED_FAILURE_THRESHOLD))
            recovery_req = bool(
                loaded.get("recovery_required", failures >= _SESSION_RECOVERY_FAILURE_THRESHOLD)
            )
            merged = dict(default_state)
            merged.update(loaded)
            merged["consecutive_failures"] = failures
            merged["degraded"] = degraded
            merged["recovery_required"] = recovery_req
            if "stage" not in loaded:
                merged["stage"] = (
                    "degraded"
                    if degraded
                    else ("session_recovery" if recovery_req else ("retry_backoff" if failures > 0 else "healthy"))
                )
            return merged
    except (OSError, ValueError):
        pass
    return dict(default_state)


def _record_alpha_backoff(
    state_dir: Path,
    *,
    reason: str,
    raw_reply_path: str = "",
    base_sec: int = 60,
    max_sec: int = 1800,
) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    prev = _load_alpha_backoff(state_dir)
    failures = int(prev.get("consecutive_failures") or 0) + 1
    degraded = failures >= _DEGRADED_FAILURE_THRESHOLD
    recovery_required = failures >= _SESSION_RECOVERY_FAILURE_THRESHOLD
    delay = min(max_sec, base_sec * (2 ** (failures - 1)))
    now_ts = time.time()
    next_ts = now_ts + delay
    clean_reason = str(reason or "unknown")[:200]
    stage = "degraded" if degraded else ("session_recovery" if recovery_required else "retry_backoff")
    state = {
        "consecutive_failures": failures,
        "backoff_seconds": delay,
        "next_allowed_at": next_ts,
        "next_allowed_iso": datetime.fromtimestamp(next_ts).isoformat(timespec="seconds"),
        "last_error": clean_reason,
        "raw_reply_path": str(raw_reply_path or ""),
        "degraded": degraded,
        "recovery_required": recovery_required,
        "stage": stage,
        "updated_at": datetime.fromtimestamp(now_ts).isoformat(timespec="seconds"),
    }
    _atomic_write_text(_backoff_state_path(state_dir), json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    if degraded:
        _record_alpha_critical_alert(
            state_dir,
            kind="alpha_supervisor_degraded",
            detail=f"consecutive_failures={failures} backoff={delay}s reason={clean_reason}",
        )
    return state


def _clear_alpha_backoff(state_dir: Path) -> None:
    path = _backoff_state_path(state_dir)
    if not path.exists():
        return
    prev = _load_alpha_backoff(state_dir)
    if (
        int(prev.get("consecutive_failures") or 0) == 0
        and float(prev.get("next_allowed_at") or 0.0) == 0.0
        and not bool(prev.get("degraded"))
        and not bool(prev.get("recovery_required"))
    ):
        return
    state = {
        "consecutive_failures": 0,
        "backoff_seconds": 0,
        "next_allowed_at": 0.0,
        "next_allowed_iso": "",
        "last_error": "",
        "raw_reply_path": "",
        "degraded": False,
        "recovery_required": False,
        "stage": "healthy",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _is_polite_busy_skip_error(exc: BaseException) -> bool:
    if getattr(exc, "_alpha_polite_skip", False) is True:
        return True
    msg = str(exc or "").lower()
    return (
        "busy with another active job" in msg
        or "owned by another active run" in msg
        or "still generating after bounded wait" in msg
    )


def _mark_alpha_backoff_once(
    state_dir: Path,
    exc: BaseException,
    *,
    reason: str | None = None,
    raw_reply_path: str = "",
    recorded_box: list[bool] | None = None,
) -> dict[str, Any] | None:
    box = recorded_box if recorded_box is not None else _CURRENT_BACKOFF_BOX.get()
    if (box is not None and box[0]) or _is_polite_busy_skip_error(exc):
        return None
    first_line = str(exc or "").splitlines()[0].strip() if str(exc or "").strip() else ""
    reason_text = reason or (f"{type(exc).__name__}: {first_line[:160]}" if first_line else type(exc).__name__)
    state = _record_alpha_backoff(state_dir, reason=reason_text, raw_reply_path=raw_reply_path)
    if box is not None:
        box[0] = True
    return state


def _is_recoverable_ui_error(exc: BaseException, gw: Any) -> bool:
    if isinstance(exc, gw._AccountRiskError) or _is_polite_busy_skip_error(exc):
        return False
    tool_err_cls = getattr(gw, "ToolError", None)
    if tool_err_cls is not None and isinstance(exc, tool_err_cls):
        return True
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    return "timeout" in type(exc).__name__.lower()


async def _clear_stale_editor_draft(page: Any, gw: Any | None = None) -> int:
    """Idempotently clear stale/oversized prompt draft in Gemini editor without rAF dependency."""
    if not hasattr(page, "evaluate"):
        return 0
    try:
        cleared = await page.evaluate(
            """() => {
                const selectors = [
                    'textarea[aria-label="描述任务"]',
                    'textarea[aria-label*="task" i]',
                    'div.ql-editor[contenteditable="true"]',
                    'rich-textarea [contenteditable="true"]:not(.ql-clipboard)',
                    '[role="textbox"][contenteditable="true"]'
                ];
                let removed = 0;
                for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (el.classList && el.classList.contains('ql-clipboard')) continue;
                        if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                            const prev = (el.value || '').length;
                            if (prev > 0) {
                                el.focus();
                                el.value = '';
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                                removed = Math.max(removed, prev);
                            }
                        } else if (el.isContentEditable || el.getAttribute('contenteditable') === 'true') {
                            const prev = (el.innerText || el.textContent || '').trim().length;
                            if (prev > 0) {
                                el.focus();
                                const _p = document.createElement('p');
                                _p.appendChild(document.createElement('br'));
                                el.replaceChildren(_p);
                                el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
                                removed = Math.max(removed, prev);
                            }
                        }
                    }
                }
                return removed;
            }"""
        )
        return int(cleared) if isinstance(cleared, (int, float)) and not isinstance(cleared, bool) else 0
    except Exception:
        return 0


def _prompt_fingerprint(prompt: str) -> str:
    compact = re.sub(r"\s+", " ", str(prompt or "").strip())
    return compact[:72]


async def _capture_submission_baseline(page: Any, gw: Any, prompt: str) -> dict[str, Any]:
    resp_count, resp_text = await gw._extract_last_response(page)
    fp = _prompt_fingerprint(prompt)
    uq_count = 0
    last_uq_has_fp = False
    has_dom_uq = False
    if hasattr(page, "evaluate"):
        try:
            snap = await page.evaluate(
                """(fp) => {
                    const uqs = document.querySelectorAll('user-query');
                    const last = uqs.length ? (uqs[uqs.length - 1].innerText || '') : '';
                    const norm = last.replace(/\\s+/g, ' ').trim();
                    return { uqCount: uqs.length, hasFp: Boolean(fp && norm.includes(fp)) };
                }""",
                fp,
            )
            if isinstance(snap, dict) and isinstance(snap.get("uqCount"), int):
                has_dom_uq = True
                uq_count = int(snap["uqCount"])
                last_uq_has_fp = bool(snap.get("hasFp"))
        except Exception:
            has_dom_uq = False
    return {
        "resp_count": resp_count,
        "resp_text": resp_text,
        "has_dom_uq": has_dom_uq,
        "uq_count": uq_count,
        "last_uq_has_fp": last_uq_has_fp,
        "fp": fp,
    }


async def _was_prompt_already_submitted(
    page: Any, gw: Any, baseline: dict[str, Any], prompt: str
) -> bool:
    if await _safe_is_generating(gw, page):
        return True
    fp = str(baseline.get("fp") or _prompt_fingerprint(prompt))
    if baseline.get("has_dom_uq") and hasattr(page, "evaluate"):
        try:
            snap = await page.evaluate(
                """(fp) => {
                    const uqs = document.querySelectorAll('user-query');
                    const last = uqs.length ? (uqs[uqs.length - 1].innerText || '') : '';
                    const norm = last.replace(/\\s+/g, ' ').trim();
                    return { uqCount: uqs.length, hasFp: Boolean(fp && norm.includes(fp)) };
                }""",
                fp,
            )
            if isinstance(snap, dict) and isinstance(snap.get("uqCount"), int):
                if int(snap["uqCount"]) > int(baseline.get("uq_count") or 0):
                    return True
                if bool(snap.get("hasFp")) and not bool(baseline.get("last_uq_has_fp")):
                    return True
        except Exception:
            pass
    try:
        cur_cnt, cur_txt = await gw._extract_last_response(page)
        if cur_cnt > int(baseline.get("resp_count") or 0) and bool(cur_txt):
            return True
    except Exception:
        pass
    return False


async def _controlled_page_reload(page: Any, gw: Any, *, timeout_ms: int = 30000) -> bool:
    reload_fn = getattr(gw, "_safe_reload", None)
    if callable(reload_fn) and (hasattr(page, "reload") or reload_fn is not _ORIG_GW_SAFE_RELOAD):
        await reload_fn(page, timeout_ms=timeout_ms)
        return True
    if hasattr(page, "reload"):
        await page.reload(wait_until="commit", timeout=timeout_ms)
        return True
    return False


async def _recover_alpha_page_and_task_session(
    page: Any,
    gw: Any,
    *,
    base: str,
    chat_id: str,
    persistent: bool,
    owner: str,
    cfg: dict[str, Any],
    busy_wait_s: float,
    state_dir: Path | None = None,
    create_event_dir: bool = False,
) -> bool:
    """Controlled Tier-2 recovery: check risk -> _safe_reload -> clear oversized draft -> verify remy or recreate Task chat with double check."""
    gw._raise_if_issue(await gw._page_state_issue(page))
    if await _safe_is_generating(gw, page):
        if not await _call_wait_idle_before_send(gw, page, busy_wait_s):
            err = RuntimeError(
                f"Alpha persistent chat is still generating after bounded wait ({busy_wait_s:.0f}s); aborted without preemption"
            )
            setattr(err, "_alpha_polite_skip", True)
            raise err

    reloaded = await _controlled_page_reload(page, gw, timeout_ms=30000)
    await _set_tab_owner(page, owner, add_init=False)
    await _wait_page_ready(page, gw, timeout_s=15.0, expected_base=base)
    await _verify_alpha_session(page, gw, base, cfg)
    cleared_chars = await _clear_stale_editor_draft(page, gw)

    if persistent and chat_id:
        cur_cid = gw._extract_chat_id(getattr(page, "url", "") or "")
        if cur_cid != chat_id:
            await gw._safe_goto(page, f"{base}/{chat_id}", timeout_ms=30000)
            await _set_tab_owner(page, owner, add_init=False)
            await _wait_page_ready(page, gw, timeout_s=15.0, expected_base=base)
            await _verify_alpha_session(page, gw, base, cfg)
            cleared_chars = max(cleared_chars, await _clear_stale_editor_draft(page, gw))
            cur_cid = gw._extract_chat_id(getattr(page, "url", "") or "")

        is_task_chat = cur_cid == chat_id and await gw._is_existing_task_chat(page, wait_s=3.0)
        if is_task_chat:
            if not await _call_wait_idle_before_send(gw, page, busy_wait_s):
                err = RuntimeError(
                    f"Alpha persistent chat is still generating after bounded wait ({busy_wait_s:.0f}s); aborted without preemption"
                )
                setattr(err, "_alpha_polite_skip", True)
                raise err
            cleared_chars = max(cleared_chars, await _clear_stale_editor_draft(page, gw))
            await gw._require_task_mode(page, select=False)
            _append_alpha_event(
                state_dir,
                f"recovery: reloaded={reloaded} persistent Task chat {chat_id} remy_verified=True draft_cleared={cleared_chars}",
                create_dir=create_event_dir,
            )
            return False

    # Persistent session lost or detached from Task mode -> clean navigate to alphaBase and double-verify Task mode (0 downgrade).
    await gw._safe_goto(page, base, timeout_ms=30000)
    await _set_tab_owner(page, owner, add_init=False)
    await _wait_page_ready(page, gw, timeout_s=15.0, expected_base=base)
    await _verify_alpha_session(page, gw, base, cfg)
    cleared_chars = max(cleared_chars, await _clear_stale_editor_draft(page, gw))
    if gw._app_base_url(getattr(page, "url", "") or "") != base or gw._extract_chat_id(getattr(page, "url", "") or ""):
        raise gw.ToolError("Alpha recovery failed to open clean alphaBase new chat; regular chat downgrade forbidden")
    await gw._require_task_mode(page, select=True)
    await gw._require_task_mode(page, select=False)
    _append_alpha_event(
        state_dir,
        f"recovery: reloaded={reloaded} recreated clean Task chat on {base} task_double_verified=True draft_cleared={cleared_chars}",
        create_dir=create_event_dir,
    )
    return True


def _collect_stage_timings(gw: Any, *, response_wait_ms: int | None = None) -> dict[str, Any] | None:
    raw = getattr(gw, "_LAST_SEND_STAGE_TIMINGS", None)
    if not isinstance(raw, dict):
        raw = getattr(gw, "_LAST_STAGE_TIMINGS", None)
    merged: dict[str, Any] = {}
    if isinstance(_LAST_ALPHA_STAGE_TIMINGS, dict):
        merged.update(_LAST_ALPHA_STAGE_TIMINGS)
    if isinstance(raw, dict):
        merged.update(raw)
    if response_wait_ms is not None and merged and not merged.get("response_wait_ms"):
        merged["response_wait_ms"] = response_wait_ms
    return merged if merged else None


def _format_stage_timings(gw: Any) -> str:
    merged = _collect_stage_timings(gw)
    if not merged:
        return ""
    return json.dumps(merged, ensure_ascii=False, separators=(",", ":"))


def _record_alpha_critical_alert(state_dir: Path, *, kind: str, detail: str) -> None:
    clean_detail = re.sub(r"\s+", " ", str(detail or "").strip())[:240]
    logging.getLogger(__name__).critical("Alpha supervisor critical alert [%s]: %s", kind, clean_detail)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        events = state_dir / "alpha_task_events.log"
        with events.open("a", encoding="utf-8") as f:
            print(datetime.now().isoformat(timespec="seconds"), f"[CRITICAL] {kind}: {clean_detail}", file=f)
        alerts_file = state_dir / "alpha_supervisor_alerts.jsonl"
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "severity": "critical",
            "kind": kind,
            "cdp_port": _ALPHA_CDP_PORT,
            "detail": clean_detail,
        }
        with alerts_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _resolve_busy_wait_sec(cfg: dict[str, Any], timeout: int) -> float:
    raw = cfg.get("busyWaitTimeoutSec", cfg.get("busyWaitSec", 45.0))
    try:
        val = float(raw) if raw is not None else 45.0
    except (TypeError, ValueError):
        val = 45.0
    return max(2.0, min(120.0, float(max(10, timeout)), val))


async def _call_wait_idle_before_send(gw: Any, page: Any, timeout_s: float) -> bool:
    fn = gw._wait_idle_before_send
    try:
        sig = inspect.signature(fn)
        accepts_kw = "timeout_s" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_kw = False
    if accepts_kw:
        return bool(await fn(page, timeout_s=timeout_s))
    return bool(await fn(page))


async def _extract_page_account_hint(page: Any) -> str:
    if not hasattr(page, "evaluate"):
        return ""
    try:
        val = await page.evaluate(
            """() => {
                const nodes = document.querySelectorAll(
                    'a[aria-label*="@"], button[aria-label*="@"], [data-email]'
                );
                for (const el of nodes) {
                    const email = (el.getAttribute('data-email') || el.getAttribute('aria-label') || '').trim();
                    if (email.includes('@')) return email;
                }
                return '';
            }"""
        )
        return str(val or "").strip() if isinstance(val, str) else ""
    except Exception:
        return ""


async def _verify_alpha_session(
    page: Any, gw: Any, expected_base: str, cfg: dict[str, Any]
) -> None:
    gw._raise_if_issue(await gw._page_state_issue(page))
    actual_base = gw._app_base_url(getattr(page, "url", "") or "")
    if actual_base != expected_base:
        raise gw._AccountRiskError(
            f"Alpha account route mismatch: expected {expected_base}, got {actual_base or getattr(page, 'url', '')}"
        )
    expected_acct = str(cfg.get("expectedAccount") or cfg.get("alphaAccount") or "").strip().lower()
    if expected_acct:
        hint = (await _extract_page_account_hint(page)).lower()
        if not hint or expected_acct not in hint:
            raise gw._AccountRiskError(
                "Alpha Google account mismatch or missing identity; halted cleanly without bypass"
            )


async def _alpha_task(
    prompt: str,
    cdp_url: str,
    launch: bool,
    timeout: int,
    cfg: dict,
    *,
    job_lock_held: bool | None = None,
) -> str:
    """Run Alpha Task-mode mining/advisory on persistent Task chat or temp Task tab."""
    global _LAST_ALPHA_STAGE_TIMINGS
    _LAST_ALPHA_STAGE_TIMINGS = None
    gw = gemini_web_tools
    cdp_port = _validate_local_cdp_url(cdp_url)
    base = cfg["alphaBase"]
    if not re.fullmatch(r"https://gemini\.google\.com/u/\d+/app", base):
        raise ValueError("Alpha account route missing")

    state_dir = _resolve_alpha_state_dir(cfg)
    has_explicit_report_dir = bool(cfg.get("reportDir"))
    raw_dir = state_dir / "raw_replies"
    busy_wait_s = _resolve_busy_wait_sec(cfg, timeout)
    persistent = bool(cfg.get("persistentTaskChat", False))
    chat_id = str(cfg.get("alphaChatId") or "").strip()
    if chat_id:
        gw.bind_chat_cdp_url(chat_id, cdp_url)
    enable_mcp = bool(cfg.get("enableMcp", False))
    files = [str(p) for p in (cfg.get("files") or []) if isinstance(p, str) and p.strip()]
    owner = gw._DRIVER_BUSY_TAB_NAME + ":" + str(int((time.time() + timeout + 120) * 1000))
    effective_job_lock_held = (
        _CURRENT_JOB_LOCK_HELD.get() if job_lock_held is None else bool(job_lock_held)
    )

    prev_backoff = _load_alpha_backoff(state_dir)
    prev_failures = int(prev_backoff.get("consecutive_failures") or 0)
    need_startup_recovery = (
        bool(prev_backoff.get("recovery_required"))
        or prev_failures >= _SESSION_RECOVERY_FAILURE_THRESHOLD
    )

    outer_box = _CURRENT_BACKOFF_BOX.get()
    local_box = outer_box if outer_box is not None else [False]
    box_token = _CURRENT_BACKOFF_BOX.set(local_box) if outer_box is None else None

    cdp_lock = browser_tools.cdp_lock_for(cdp_url)
    lock_acquired = False
    try:
        try:
            await asyncio.wait_for(cdp_lock.acquire(), timeout=busy_wait_s)
            lock_acquired = True
        except asyncio.TimeoutError as exc:
            _record_alpha_critical_alert(
                state_dir,
                kind="cdp_9223_busy_timeout",
                detail=f"CDP {cdp_port} lock held longer than {busy_wait_s:.0f}s; skipped without preemption",
            )
            busy_err = RuntimeError(
                f"Alpha Edge CDP {cdp_port} is busy with another active job; waited {busy_wait_s:.0f}s without preemption"
            )
            setattr(busy_err, "_alpha_polite_skip", True)
            raise busy_err from exc

        async with gw.async_playwright() as pw:
            try:
                browser = await browser_tools._connect_cdp(pw, cdp_url, launch)
            except Exception as exc:
                _record_alpha_critical_alert(
                    state_dir,
                    kind="cdp_9223_unreachable",
                    detail=f"Isolated Edge CDP {cdp_port} ({cdp_url}) unreachable; fallback to 9222 forbidden: {exc}",
                )
                unreach_err = RuntimeError(
                    f"Isolated Alpha Edge CDP {cdp_port} ({cdp_url}) unreachable (fallback to 9222 forbidden): {exc}"
                )
                _mark_alpha_backoff_once(state_dir, unreach_err)
                raise unreach_err from exc

            page = None
            created_page = False
            orig_name: str | None = None
            owner_written = False
            did_session_recovery = False
            resp_wait_started_at: float | None = None
            try:
                main = (
                    next((p for p in browser_tools._all_pages(browser) if gw._extract_chat_id(p.url) == chat_id), None)
                    if chat_id
                    else None
                )
                if main and gw._app_base_url(main.url) != base:
                    raise gw._AccountRiskError("Alpha main chat account changed")

                use_new_chat = True
                if persistent and chat_id:
                    if main is not None:
                        page = main
                        orig_name = await _reclaim_or_check_driver_busy_lock(
                            page,
                            gw,
                            job_lock_held=effective_job_lock_held,
                            cdp_locked=cdp_lock.locked(),
                            state_dir=state_dir,
                            create_event_dir=has_explicit_report_dir,
                        )
                        await _set_tab_owner(page, owner, add_init=False)
                        owner_written = True
                    else:
                        ctx = browser.contexts[0] if getattr(browser, "contexts", None) else await browser.new_context()
                        page = await ctx.new_page()
                        created_page = True
                        await _set_tab_owner(page, owner, add_init=True)
                        owner_written = True
                        await gw._safe_goto(page, f"{base}/{chat_id}", timeout_ms=30000)
                        await _set_tab_owner(page, owner, add_init=False)

                    if need_startup_recovery:
                        use_new_chat = await _recover_alpha_page_and_task_session(
                            page,
                            gw,
                            base=base,
                            chat_id=chat_id,
                            persistent=persistent,
                            owner=owner,
                            cfg=cfg,
                            busy_wait_s=busy_wait_s,
                            state_dir=state_dir,
                            create_event_dir=has_explicit_report_dir,
                        )
                        did_session_recovery = True
                    else:
                        try:
                            await _wait_page_ready(page, gw, timeout_s=15.0, expected_base=base)
                            await _verify_alpha_session(page, gw, base, cfg)

                            cur_cid = gw._extract_chat_id(page.url)
                            is_task_chat = cur_cid == chat_id and await gw._is_existing_task_chat(page, wait_s=3.0)
                            if is_task_chat:
                                if not await _call_wait_idle_before_send(gw, page, busy_wait_s):
                                    busy_gen_err = RuntimeError(
                                        f"Alpha persistent chat is still generating after bounded wait ({busy_wait_s:.0f}s); aborted without preemption"
                                    )
                                    setattr(busy_gen_err, "_alpha_polite_skip", True)
                                    raise busy_gen_err
                                use_new_chat = False
                                print(f"Edge CDP {cdp_port}, persistent Task chat {chat_id}, mcp={enable_mcp}", flush=True)
                            else:
                                # Old chat ID missing or not a Task thread -> recreate cleanly in Task mode.
                                if gw._extract_chat_id(page.url):
                                    await gw._safe_goto(page, base, timeout_ms=30000)
                                await _set_tab_owner(page, owner, add_init=False)
                                await _verify_alpha_session(page, gw, base, cfg)
                                if gw._app_base_url(page.url) != base or gw._extract_chat_id(page.url):
                                    raise gw.ToolError(
                                        "Failed to navigate to clean alphaBase for Task recreation; regular chat downgrade forbidden"
                                    )
                                await gw._require_task_mode(page, select=True)
                                use_new_chat = True
                                print(f"Edge CDP {cdp_port}, persistent chat {chat_id} unavailable; recreated Task chat", flush=True)
                        except Exception as prep_exc:
                            if (
                                not _is_recoverable_ui_error(prep_exc, gw)
                                or (prev_failures + 1) < _SESSION_RECOVERY_FAILURE_THRESHOLD
                                or did_session_recovery
                            ):
                                raise
                            use_new_chat = await _recover_alpha_page_and_task_session(
                                page,
                                gw,
                                base=base,
                                chat_id=chat_id,
                                persistent=persistent,
                                owner=owner,
                                cfg=cfg,
                                busy_wait_s=busy_wait_s,
                                state_dir=state_dir,
                                create_event_dir=has_explicit_report_dir,
                            )
                            did_session_recovery = True
                else:
                    page = await (main.context if main else browser.contexts[0]).new_page()
                    created_page = True
                    await _set_tab_owner(page, owner, add_init=True)
                    owner_written = True
                    if need_startup_recovery:
                        use_new_chat = await _recover_alpha_page_and_task_session(
                            page,
                            gw,
                            base=base,
                            chat_id="",
                            persistent=False,
                            owner=owner,
                            cfg=cfg,
                            busy_wait_s=busy_wait_s,
                            state_dir=state_dir,
                            create_event_dir=has_explicit_report_dir,
                        )
                        did_session_recovery = True
                    else:
                        await gw._safe_goto(page, base, timeout_ms=30000)
                        await _set_tab_owner(page, owner, add_init=False)
                        await _verify_alpha_session(page, gw, base, cfg)
                        await gw._require_task_mode(page, select=True)
                        if gw._app_base_url(page.url) != base or gw._extract_chat_id(page.url):
                            raise RuntimeError("Unexpected account or chat before Alpha task")
                    print(f"Edge CDP {cdp_port}, route {base}, main matched: {bool(main)}", flush=True)

                baseline = await _capture_submission_baseline(page, gw, prompt)
                try:
                    prev_count, prev_text = await gw._send_prompt_on_page(
                        page, prompt, files, enable_mcp=enable_mcp, new_chat=use_new_chat, task_mode=True
                    )
                except Exception as send_exc:
                    if not _is_recoverable_ui_error(send_exc, gw):
                        raise
                    await _verify_alpha_session(page, gw, base, cfg)
                    if await _was_prompt_already_submitted(page, gw, baseline, prompt):
                        prev_count = int(baseline["resp_count"])
                        prev_text = str(baseline["resp_text"])
                        _append_alpha_event(
                            state_dir,
                            f"recovered in-round: prompt already submitted despite {type(send_exc).__name__} (duplicate resend prevented)",
                            create_dir=has_explicit_report_dir,
                        )
                    elif (prev_failures + 1) >= _SESSION_RECOVERY_FAILURE_THRESHOLD and not did_session_recovery:
                        use_new_chat = await _recover_alpha_page_and_task_session(
                            page,
                            gw,
                            base=base,
                            chat_id=chat_id,
                            persistent=persistent,
                            owner=owner,
                            cfg=cfg,
                            busy_wait_s=busy_wait_s,
                            state_dir=state_dir,
                            create_event_dir=has_explicit_report_dir,
                        )
                        did_session_recovery = True
                        prev_count, prev_text = await gw._send_prompt_on_page(
                            page, prompt, files, enable_mcp=enable_mcp, new_chat=use_new_chat, task_mode=True
                        )
                    else:
                        # Tier-1 in-round relocate & draft cleanup retry (without full reload)
                        cleared_in_round = await _clear_stale_editor_draft(page, gw)
                        await _wait_page_ready(page, gw, timeout_s=5.0, expected_base=base)
                        await _verify_alpha_session(page, gw, base, cfg)
                        if use_new_chat or not gw._extract_chat_id(getattr(page, "url", "") or ""):
                            await gw._require_task_mode(page, select=True)
                        else:
                            await gw._require_task_mode(page, select=False)
                        if await _was_prompt_already_submitted(page, gw, baseline, prompt):
                            prev_count = int(baseline["resp_count"])
                            prev_text = str(baseline["resp_text"])
                        else:
                            _append_alpha_event(
                                state_dir,
                                f"in-round relocate retry after {type(send_exc).__name__} (draft_cleared={cleared_in_round})",
                                create_dir=has_explicit_report_dir,
                            )
                            prev_count, prev_text = await gw._send_prompt_on_page(
                                page, prompt, files, enable_mcp=enable_mcp, new_chat=use_new_chat, task_mode=True
                            )

                cur_cid_after_send = gw._extract_chat_id(page.url) or chat_id
                if cur_cid_after_send:
                    gw.bind_chat_cdp_url(cur_cid_after_send, cdp_url, url=page.url)
                print("Task selected and verified before send", flush=True)

                resp_wait_started_at = time.monotonic()
                last: str | None = None
                invalid_ticks = 0
                for _ in range(timeout):
                    await asyncio.sleep(1)
                    if not await page.evaluate("owner => window.name === owner", owner):
                        raise RuntimeError("Alpha tab ownership lost")
                    await _verify_alpha_session(page, gw, base, cfg)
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
                    advice = _parse_alpha_advice(raw, allow_repair=False)
                    if advice is not None:
                        resp_ms = int(round((time.monotonic() - resp_wait_started_at) * 1000))
                        _LAST_ALPHA_STAGE_TIMINGS = _collect_stage_timings(gw, response_wait_ms=resp_ms)
                        _clear_alpha_backoff(state_dir)
                        return _serialize_alpha_advice(advice)
                    invalid_ticks += 1
                    if invalid_ticks >= 2 and not await gw._is_empty_response_still_thinking(page):
                        repair_meta: dict[str, Any] = {}
                        repaired_advice = _parse_alpha_advice(
                            raw, allow_repair=True, raw_dump_dir=raw_dir, meta_out=repair_meta
                        )
                        if repaired_advice is not None:
                            resp_ms = int(round((time.monotonic() - resp_wait_started_at) * 1000))
                            _LAST_ALPHA_STAGE_TIMINGS = _collect_stage_timings(gw, response_wait_ms=resp_ms)
                            _clear_alpha_backoff(state_dir)
                            return _serialize_alpha_advice(repaired_advice)
                        bad_err = RuntimeError("invalid alpha advice")
                        _mark_alpha_backoff_once(
                            state_dir,
                            bad_err,
                            reason="invalid alpha advice",
                            raw_reply_path=str(repair_meta.get("raw_path") or ""),
                        )
                        raise bad_err

                if last:
                    repair_meta = {}
                    repaired_advice = _parse_alpha_advice(
                        last, allow_repair=True, raw_dump_dir=raw_dir, meta_out=repair_meta
                    )
                    if repaired_advice is not None:
                        resp_ms = int(round((time.monotonic() - resp_wait_started_at) * 1000))
                        _LAST_ALPHA_STAGE_TIMINGS = _collect_stage_timings(gw, response_wait_ms=resp_ms)
                        _clear_alpha_backoff(state_dir)
                        return _serialize_alpha_advice(repaired_advice)
                    timeout_bad_err = RuntimeError("Task mode confirmed but no complete Alpha advice returned")
                    _mark_alpha_backoff_once(
                        state_dir,
                        timeout_bad_err,
                        reason="timeout with invalid alpha advice",
                        raw_reply_path=str(repair_meta.get("raw_path") or ""),
                    )
                    raise timeout_bad_err

                timeout_empty_err = RuntimeError("Task mode confirmed but no complete Alpha advice returned")
                _mark_alpha_backoff_once(
                    state_dir,
                    timeout_empty_err,
                    reason="timeout with no alpha advice",
                )
                raise timeout_empty_err
            except gw._AccountRiskError as exc:
                _record_alpha_critical_alert(state_dir, kind="alpha_session_risk", detail=str(exc))
                _mark_alpha_backoff_once(state_dir, exc, reason=f"account_risk:{str(exc)[:120]}")
                raise
            except Exception as exc:
                if resp_wait_started_at is not None:
                    resp_ms = int(round((time.monotonic() - resp_wait_started_at) * 1000))
                    _LAST_ALPHA_STAGE_TIMINGS = _collect_stage_timings(gw, response_wait_ms=resp_ms)
                else:
                    _LAST_ALPHA_STAGE_TIMINGS = _collect_stage_timings(gw)
                _mark_alpha_backoff_once(state_dir, exc)
                raise
            finally:
                await _release_tab_owner_safely(
                    page,
                    gw,
                    owner=owner,
                    created_page=created_page,
                    orig_name=orig_name,
                    owner_written=owner_written,
                )
                await browser.close()
    finally:
        if lock_acquired:
            cdp_lock.release()
        if box_token is not None:
            try:
                _CURRENT_BACKOFF_BOX.reset(box_token)
            except ValueError:
                pass


def _is_alpha_supervisor_job(name: str, cfg: dict[str, Any]) -> bool:
    if name == "alpha-24h-watchdog":
        return True
    raw_cdp = str(cfg.get("cdpUrl") or "").strip()
    if raw_cdp and browser_tools._cdp_port(raw_cdp) == _ALPHA_CDP_PORT:
        return True
    return bool(cfg.get("alphaBase"))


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

    is_alpha = _is_alpha_supervisor_job(name, cfg)
    raw_cdp = str(cfg.get("cdpUrl") or "").strip()
    cdp_url = (raw_cdp or _ALPHA_CDP_URL) if is_alpha else raw_cdp
    launch_edge = bool(cfg.get("launchEdge", True))

    if name == "alpha-24h-watchdog" or (is_alpha and bool(cfg.get("alphaBase"))):
        report_dir = Path(str(cfg.get("reportDir") or _resolve_alpha_state_dir(cfg)))
        if (report_dir.parent / "notebook_alpha_bridge" / "pause").exists():
            return report_dir
        report_dir.mkdir(parents=True, exist_ok=True)
        events = report_dir / "alpha_task_events.log"
        def note(message: str) -> None:
            with events.open("a", encoding="utf-8") as f:
                print(datetime.now().isoformat(timespec="seconds"), message, file=f)

        try:
            cdp_port = _validate_local_cdp_url(cdp_url)
        except ValueError as exc:
            _record_alpha_critical_alert(report_dir, kind="invalid_alpha_cdp_port", detail=str(exc))
            raise

        with _try_job_lock(name) as acquired:
            if not acquired:
                note("skipped: active wake run already holds lock")
                return report_dir
            if not cfg.get("ignoreBackoff", False):
                backoff = _load_alpha_backoff(report_dir)
                next_allowed = float(backoff.get("next_allowed_at") or 0.0)
                if next_allowed > time.time():
                    degraded_tag = " [degraded=true]" if backoff.get("degraded") else ""
                    note(
                        f"skipped: backoff active{degraded_tag} until {backoff.get('next_allowed_iso') or int(next_allowed)} "
                        f"({backoff.get('last_error') or 'previous failure'})"
                    )
                    return report_dir

            alpha_prompt = _build_alpha_prompt(prompt, cfg)
            enable_mcp = bool(cfg.get("enableMcp", False))
            timeout_sec = _resolve_timeout_sec(cfg, 240, enable_mcp=enable_mcp)
            note(
                f"start CDP {cdp_port} {cfg['alphaBase']} persistent={bool(cfg.get('persistentTaskChat', False))} "
                f"mcp={enable_mcp} timeout={timeout_sec}s"
            )
            global _LAST_ALPHA_STAGE_TIMINGS
            _LAST_ALPHA_STAGE_TIMINGS = None
            run_backoff_box = [False]
            box_tok = _CURRENT_BACKOFF_BOX.set(run_backoff_box)
            try:
                reply = await _alpha_task(alpha_prompt, cdp_url, launch_edge, timeout_sec, cfg)
            except Exception as exc:
                if isinstance(exc, gemini_web_tools._AccountRiskError) and not run_backoff_box[0]:
                    _record_alpha_critical_alert(report_dir, kind="alpha_session_risk", detail=str(exc))
                    _mark_alpha_backoff_once(
                        report_dir,
                        exc,
                        reason=f"account_risk:{str(exc)[:120]}",
                        recorded_box=run_backoff_box,
                    )
                else:
                    _mark_alpha_backoff_once(report_dir, exc, recorded_box=run_backoff_box)
                timings_str = _format_stage_timings(gemini_web_tools)
                first_err = str(exc).splitlines()[0][:120] if str(exc) else ""
                suffix = f" timings={timings_str}" if timings_str else ""
                note(f"failed {type(exc).__name__} {first_err}{suffix}")
                raise
            finally:
                try:
                    _CURRENT_BACKOFF_BOX.reset(box_tok)
                except ValueError:
                    pass
            timings_str = _format_stage_timings(gemini_web_tools)
            if timings_str:
                note(f"stage_timings timings={timings_str}")
            note("Task verified, received " + reply)
            raw_dir = report_dir / "raw_replies"
            parse_meta: dict[str, Any] = {}
            advice = _parse_alpha_advice(
                reply, allow_repair=True, raw_dump_dir=raw_dir, meta_out=parse_meta
            )
            if advice is None:
                _record_alpha_backoff(
                    report_dir,
                    reason="unparseable alpha reply",
                    raw_reply_path=str(parse_meta.get("raw_path") or ""),
                )
                note("failed invalid alpha advice after raw dump + 1 structural repair")
                raise RuntimeError("invalid alpha advice")
            _clear_alpha_backoff(report_dir)
            persisted = _persist_alpha_bug_reports(advice, report_dir)
            if persisted > 0:
                note(f"persisted {persisted} bug_report(s)")
            persisted_learnings = _persist_alpha_distilled_learnings(advice, report_dir)
            if persisted_learnings > 0:
                note(f"persisted {persisted_learnings} distilled_learning(s)")
            path = report_dir / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.md"
            path.write_text("# Gemini Task verified\n\n" + reply + "\n", encoding="utf-8")
            return path

    if is_alpha:
        _validate_local_cdp_url(cdp_url)

    task_item: dict[str, Any] = {"Role": f"Wake-{name}", "Prompt": prompt}
    files = cfg.get("files")
    if isinstance(files, list) and files:
        task_item["Files"] = files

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
    raw_space = str(cfg.get("spaceName") or "").strip()
    if raw_space:
        parallel_args["SpaceName"] = raw_space
    if is_alpha:
        parallel_args["TaskMode"] = True
    elif "taskMode" in cfg or "TaskMode" in cfg:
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
