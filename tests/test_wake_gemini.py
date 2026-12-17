"""Unit tests for wake_gemini tactical schema validation and distilled learnings persistence."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gwb.tools import wake_gemini


def test_step1_enum_jobs_validation_and_roundtrip():
    valid = {
        "region": "DEU",
        "universe": "TOP500",
        "focus": "coverage",
        "step1_enum_jobs": [
            {
                "region": "DEU",
                "universe": "TOP500",
                "dataset": "analyst7",
                "limit": 24,
                "neutralization": "INDUSTRY",
                "probe_mode": True,
                "quick_mode": True,
            },
            {
                "region": "GLB",
                "universe": "MINVOL10M",
                "dataset": "fundamental6",
                "limit": 1,
            },
            {
                "region": "USA",
                "universe": "TOP3000",
                "dataset": "news12",
                "limit": 120,
                "neutralization": "",
                "probe_mode": False,
                "quick_mode": False,
            },
        ],
    }
    parsed = wake_gemini._parse_alpha_advice(f"摘要\n```json\n{json.dumps(valid)}\n```")
    assert parsed == valid
    serialized = wake_gemini._serialize_alpha_advice(parsed)
    assert json.loads(serialized) == valid

    assert wake_gemini._validate_alpha_advice({"region": "DEU", "focus": "cost", "step1_enum_jobs": []}) == {
        "region": "DEU",
        "focus": "cost",
        "step1_enum_jobs": [],
    }
    assert (
        wake_gemini._validate_alpha_advice(
            {
                "region": "DEU",
                "focus": "cost",
                "step1_enum_jobs": [{"region": "EUR", "universe": "TOP2500", "dataset": "model77"}] * 8,
            }
        )
        is not None
    )

    invalid_jobs = [
        "not-a-list",
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7"}] * 9,
        ["DEU/TOP500/analyst7"],
        [{"universe": "TOP500", "dataset": "analyst7"}],
        [{"region": "CHN", "universe": "TOP500", "dataset": "analyst7"}],
        [{"region": ["DEU"], "universe": "TOP500", "dataset": "analyst7"}],
        [{"region": "DEU", "universe": "   ", "dataset": "analyst7"}],
        [{"region": "DEU", "universe": "TOP500", "dataset": ""}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "limit": 0}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "limit": 121}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "limit": True}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "limit": "24"}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "neutralization": 123}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "probe_mode": "true"}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "quick_mode": "true"}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "quick_mode": 1}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "quick_mode": None}],
        [{"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "extra": 1}],
    ]
    for bad in invalid_jobs:
        assert wake_gemini._validate_alpha_advice({"region": "DEU", "focus": "cost", "step1_enum_jobs": bad}) is None


def test_step2_remedy_jobs_validation_and_roundtrip():
    valid = {
        "region": "GBR",
        "focus": "orthogonal",
        "step2_remedy_jobs": [
            "alpha_str_1",
            {"alpha_id": "alpha_auto"},
            {"alpha_id": "alpha_step2", "mode": "step2"},
            {"alpha_id": "alpha_ablate", "mode": "ablate"},
            {"alpha_id": "alpha_decay", "mode": "scan_decay"},
            {"alpha_id": "alpha_neut", "mode": "scan_neut"},
            {"alpha_id": "alpha_step3", "mode": "step3"},
            {"alpha_id": "alpha_cross", "mode": "cross_universe"},
            {"alpha_id": "alpha_explicit_auto", "mode": "auto"},
        ],
    }
    parsed = wake_gemini._parse_alpha_advice(json.dumps(valid))
    assert parsed == valid
    assert json.loads(wake_gemini._serialize_alpha_advice(parsed)) == valid

    assert wake_gemini._validate_alpha_advice({"region": "GBR", "focus": "cost", "step2_remedy_jobs": []}) == {
        "region": "GBR",
        "focus": "cost",
        "step2_remedy_jobs": [],
    }
    assert (
        wake_gemini._validate_alpha_advice(
            {"region": "GBR", "focus": "cost", "step2_remedy_jobs": [f"a{i}" for i in range(12)]}
        )
        is not None
    )

    invalid_remedies = [
        "alpha_1",
        [f"a{i}" for i in range(13)],
        ["   "],
        [123],
        [{}],
        [{"alpha_id": "   "}],
        [{"alpha_id": 42}],
        [{"alpha_id": "a1", "mode": "submit"}],
        [{"alpha_id": "a1", "mode": ["auto"]}],
        [{"alpha_id": "a1", "mode": "auto", "extra": "x"}],
    ]
    for bad in invalid_remedies:
        assert wake_gemini._validate_alpha_advice({"region": "GBR", "focus": "cost", "step2_remedy_jobs": bad}) is None


def test_distilled_learnings_validation_and_roundtrip():
    valid = {
        "region": "EUR",
        "focus": "recent",
        "distilled_learnings": [
            "EUR TOP2500 uses COUNTRY neutralization safely for multi-country fundamental signals.",
            {
                "scope": "EUR/TOP2500",
                "region": "EUR",
                "dataset": "fundamental6",
                "pattern_type": "WINNING_PATTERN",
                "kind": "recipe",
                "summary": "Double neutralization with subindustry + market lifts 2Y sharpe.",
                "lesson": "Keep decay <= 8 when baseline turnover <= 12.5%.",
                "evidence": "Batch 2026-12-17: 3/12 passed",
                "source": "gemini-watchdog",
            },
            {
                "region": "DEU",
                "dataset": "analyst7",
                "kind": "DEAD_END",
                "lesson": "Pure count difference drops Sharpe below 0.9.",
            },
        ],
    }
    parsed = wake_gemini._parse_alpha_advice(json.dumps(valid, ensure_ascii=False))
    assert parsed == valid
    assert json.loads(wake_gemini._serialize_alpha_advice(parsed)) == valid

    assert wake_gemini._validate_alpha_advice({"region": "EUR", "focus": "cost", "distilled_learnings": []}) == {
        "region": "EUR",
        "focus": "cost",
        "distilled_learnings": [],
    }
    assert (
        wake_gemini._validate_alpha_advice(
            {"region": "EUR", "focus": "cost", "distilled_learnings": ["x" * 500] * 10}
        )
        is not None
    )

    invalid_learnings = [
        "not-a-list",
        ["tip"] * 11,
        ["   "],
        ["x" * 501],
        [99],
        [{}],
        [{"scope": "DEU", "dataset": "analyst7"}],
        [{"summary": "   ", "lesson": ""}],
        [{"summary": 123}],
        [{"summary": "ok", "evidence": ["not-str"]}],
        [{"summary": "ok", "unknown_field": "x"}],
    ]
    for bad in invalid_learnings:
        assert wake_gemini._validate_alpha_advice({"region": "EUR", "focus": "cost", "distilled_learnings": bad}) is None


def test_persist_alpha_distilled_learnings_idempotent_dedup_cap_and_dirty(tmp_path):
    report_dir = tmp_path / "research_gbr_deu"
    report_dir.mkdir(parents=True)
    bridge_dir = tmp_path / "notebook_alpha_bridge"
    bridge_dir.mkdir(parents=True)
    target = bridge_dir / "verified_learnings.json"
    dirty_flag = bridge_dir / "learnings_dirty.json"

    existing_insights = [
        {
            "source": "batch-verdict",
            "scope": "DEU",
            "dataset": "analyst7",
            "pattern_type": "DATASET_INSIGHT",
            "summary": f"Historical insight #{i}",
            "evidence": "",
            "recorded_at": "2026-12-16 10:00:00",
        }
        for i in range(119)
    ]
    target.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-16 10:00:00",
                "verified_champions": [{"alpha_id": "champ_1"}],
                "dead_ends": [{"target_key": "dead_1"}],
                "exhausted_seed_ids": ["seed_old"],
                "rule_corrections": [{"topic": "SC < 0.50"}],
                "custom_field": {"keep": True},
                "distilled_insights": existing_insights,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    advice = {
        "region": "DEU",
        "focus": "orthogonal",
        "distilled_learnings": [
            # Duplicate of existing_insights[10] with varied case & whitespace
            {
                "scope": "deu",
                "dataset": "ANALYST7",
                "pattern_type": "dataset_insight",
                "summary": "  historical   insight   #10 ",
            },
            # New string item -> inherits region DEU & DATASET_INSIGHT
            "Use signed_power(x, 2) instead of 0.5 on model77 to reduce PC.",
            # Duplicate within same batch of the string item above
            {
                "region": "deu",
                "pattern_type": "DATASET_INSIGHT",
                "summary": "use signed_power(x, 2) instead of 0.5 on model77 to reduce pc.",
            },
            # New dict item using lesson + kind
            {
                "scope": "GBR/TOP700",
                "dataset": "model77",
                "kind": "WINNING_PATTERN",
                "lesson": "Vector projection against industry factor stabilizes 2Y Sharpe.",
                "evidence": "alpha_abc PC 0.84 -> 0.64",
            },
        ],
    }

    added = wake_gemini._persist_alpha_distilled_learnings(advice, report_dir)
    assert added == 2
    assert dirty_flag.is_file()
    dirty_doc = json.loads(dirty_flag.read_text(encoding="utf-8"))
    assert dirty_doc["dirty"] is True
    assert dirty_doc["added"] == 2

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["verified_champions"] == [{"alpha_id": "champ_1"}]
    assert saved["dead_ends"] == [{"target_key": "dead_1"}]
    assert saved["exhausted_seed_ids"] == ["seed_old"]
    assert saved["rule_corrections"] == [{"topic": "SC < 0.50"}]
    assert saved["custom_field"] == {"keep": True}
    assert len(saved["distilled_insights"]) == 120
    # Oldest item (#0) rolled off when 119 + 2 = 121 exceeded 120 cap
    assert saved["distilled_insights"][0]["summary"] == "Historical insight #1"
    assert saved["distilled_insights"][-2]["scope"] == "DEU"
    assert saved["distilled_insights"][-2]["pattern_type"] == "DATASET_INSIGHT"
    assert saved["distilled_insights"][-1]["scope"] == "GBR/TOP700"
    assert saved["distilled_insights"][-1]["pattern_type"] == "WINNING_PATTERN"
    assert saved["distilled_insights"][-1]["dataset"] == "model77"

    # Re-running with same advice must be idempotent and not touch dirty flag
    dirty_flag.unlink()
    assert wake_gemini._persist_alpha_distilled_learnings(advice, report_dir) == 0
    assert not dirty_flag.exists()


def test_persist_alpha_distilled_learnings_empty_and_fresh_file(tmp_path):
    report_dir = tmp_path / "research_gbr_deu"
    report_dir.mkdir(parents=True)
    bridge_dir = tmp_path / "notebook_alpha_bridge"
    target = bridge_dir / "verified_learnings.json"
    dirty_flag = bridge_dir / "learnings_dirty.json"

    assert wake_gemini._persist_alpha_distilled_learnings({"region": "DEU", "focus": "cost"}, report_dir) == 0
    assert (
        wake_gemini._persist_alpha_distilled_learnings(
            {"region": "DEU", "focus": "cost", "distilled_learnings": []}, report_dir
        )
        == 0
    )
    assert not target.exists()
    assert not dirty_flag.exists()

    added = wake_gemini._persist_alpha_distilled_learnings(
        {
            "region": "USA",
            "focus": "subuniverse",
            "distilled_learnings": [
                {
                    "dataset": "fundamental6",
                    "pattern_type": "OPERATOR_RECIPE",
                    "summary": "ts_rank(x, 60) with truncation=0.05 avoids weight concentration",
                    "lesson": "Check sub-universe sharpe before expanding",
                }
            ],
        },
        report_dir,
    )
    assert added == 1
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc["verified_champions"] == []
    assert doc["dead_ends"] == []
    assert doc["exhausted_seed_ids"] == []
    assert doc["rule_corrections"] == []
    assert len(doc["distilled_insights"]) == 1
    assert doc["distilled_insights"][0]["scope"] == "USA"
    assert doc["distilled_insights"][0]["evidence"] == "Check sub-universe sharpe before expanding"
    assert json.loads(dirty_flag.read_text(encoding="utf-8"))["dirty"] is True


@pytest.mark.asyncio
async def test_run_wake_job_persists_distilled_learnings_and_preserves_new_keys(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    jobs_dir = cfg_dir / "wake-jobs"
    jobs_dir.mkdir(parents=True)
    report_dir = tmp_path / "research_gbr_deu"
    (jobs_dir / "alpha-24h-watchdog.json").write_text(
        json.dumps(
            {
                "name": "alpha-24h-watchdog",
                "alphaBase": "https://gemini.google.com/u/1/app",
                "alphaChatId": "f4d02279fca5d4ae",
                "persistentTaskChat": True,
                "enableMcp": True,
                "timeoutSec": 480,
                "prompt": "Run watchdog",
                "reportDir": str(report_dir),
                "cdpUrl": "http://127.0.0.1:9223",
                "launchEdge": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(wake_gemini, "load_config", lambda: SimpleNamespace(emergency_readonly=False))

    payload = {
        "region": "DEU",
        "universe": "TOP500",
        "focus": "coverage",
        "kb_sync_requested": True,
        "step1_enum_jobs": [
            {"region": "DEU", "universe": "TOP500", "dataset": "analyst7", "limit": 24, "probe_mode": True}
        ],
        "step2_remedy_jobs": [
            "seed_a",
            {"alpha_id": "seed_b", "mode": "step2"},
        ],
        "distilled_learnings": [
            "Avoid decay > 8 when turnover <= 12.5%",
            {
                "scope": "EUR/TOP2500",
                "dataset": "model77",
                "pattern_type": "DEAD_END",
                "summary": "Pure rank diff on model77 yields Sharpe < 1.0",
            },
        ],
    }
    serialized = wake_gemini._serialize_alpha_advice(payload)

    async def fake_alpha(*_args, **_kwargs):
        return serialized

    monkeypatch.setattr(wake_gemini, "_alpha_task", fake_alpha)

    out_path = await wake_gemini.run_wake_job("alpha-24h-watchdog")
    written_advice = wake_gemini._parse_alpha_advice(out_path.read_text(encoding="utf-8"))
    assert written_advice == payload

    learnings_file = tmp_path / "notebook_alpha_bridge" / "verified_learnings.json"
    dirty_file = tmp_path / "notebook_alpha_bridge" / "learnings_dirty.json"
    assert learnings_file.is_file()
    assert json.loads(dirty_file.read_text(encoding="utf-8"))["dirty"] is True
    assert len(json.loads(learnings_file.read_text(encoding="utf-8"))["distilled_insights"]) == 2

    events_text = (report_dir / "alpha_task_events.log").read_text(encoding="utf-8")
    assert "persisted 2 distilled_learning(s)" in events_text
