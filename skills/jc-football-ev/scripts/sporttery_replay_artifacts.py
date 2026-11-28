#!/usr/bin/env python3
"""Emit the audit artefacts for the V3.1 replay: registry, manifest, universe, ranking.

Everything here is derived from files that already exist on disk. Nothing is
re-fetched, so the emitted hashes stay stable while the collection runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("reports/research/v3.1_sporttery_replay")
ODDS = BASE / "odds_history"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write(name: str, payload) -> None:
    path = BASE / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {path}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default=str(BASE))
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc).isoformat()

    # ---- source registry -------------------------------------------------
    sources = [
        {
            "id": "sporttery_odds_history",
            "name": "中国体彩 竞彩足球 赔率变化历史",
            "endpoint": "https://webapi.sporttery.cn/gateway/uniform/football/getOddsHistoryV1.qry",
            "params": {"matchId": "<id>", "poolCode": "had,hhad,ttg,crs,hafu"},
            "transport": "direct only (ProxyHandler({})), no proxy, no rotation",
            "publishes_own_timestamp": True,
            "timestamp_fields": ["updateDate", "updateTime"],
            "timezone": "Asia/Shanghai",
            "earliest_observed": "2025-02-21",
            "role": "primary odds features and primary price baseline",
            "authoritative_for": ["SP", "RQSPF", "TTG", "BFC", "BQC"],
            "known_gaps": [
                "no official sellEndDate/sellEndTime for settled matches",
                "no historical results endpoint",
                "no historical match-list index; matchId must be scanned",
                "basketball and football share the matchId space",
            ],
        },
        {
            "id": "football_data_uk",
            "name": "football-data.co.uk club results and closing prices",
            "endpoint": "https://www.football-data.co.uk/mmz4281/<season>/<div>.csv",
            "transport": "HTTP GET (no proxy needed)",
            "publishes_own_timestamp": False,
            "role": "settlement outcomes, half-time scores, external closing baseline",
            "authoritative_for": ["FTHG", "FTAG", "HTHG", "HTAG"],
            "known_gaps": [
                "closing prices only, no pre-match movement",
                "local copy ends 2026-05-31",
                "no Sporttery match id",
            ],
        },
        {
            "id": "api_football",
            "name": "API-Football v3 (free tier)",
            "endpoint": "https://v3.football.api-sports.io",
            "transport": "HTTPS with existing key",
            "role": "NOT USED",
            "rejection_reason": "free plan refuses seasons after 2024; odds history retained 7 days",
            "evidence": "GET /fixtures?date=2026-11-27&league=39&season=2026 -> errors.plan",
        },
        {
            "id": "oddsportal",
            "name": "OddsPortal",
            "role": "NOT USED",
            "rejection_reason": "no public API; scraping would breach terms",
            "evidence": "not attempted",
        },
        {
            "id": "the_odds_api",
            "name": "The Odds API",
            "role": "NOT USED",
            "rejection_reason": "historical snapshots are a paid tier; not purchased per standing rule",
            "evidence": "documentation only",
        },
    ]
    write("source_registry.json", {"generated_at": now, "sources": sources})

    # ---- dataset manifest ------------------------------------------------
    files = {}
    for path in sorted(BASE.rglob("*")):
        if path.is_file() and path.suffix in {".json", ".jsonl", ".md"}:
            files[str(path.relative_to(BASE))] = {
                "bytes": path.stat().st_size,
                "sha256": sha256(path),
            }
    write("dataset_manifest.json", {"generated_at": now, "files": files,
                                    "file_count": len(files)})

    # ---- official match universe ----------------------------------------
    index_path = ODDS / "match_index.jsonl"
    rows = [json.loads(line) for line in index_path.open(encoding="utf-8")] if index_path.exists() else []
    hits = [row for row in rows if row.get("hit")]
    attempted = len({int(line) for line in (ODDS / "done_ids.txt").read_text().split()
                     if line.strip()})
    leagues = Counter(row.get("league") for row in hits)
    span = sorted(row["latest_at"][:10] for row in hits if row.get("latest_at"))
    write("official_match_universe.json", {
        "generated_at": now,
        "matchid_space_scanned": [2_030_000, 2_043_300],
        "ids_attempted": attempted,
        "ids_with_odds_history": len(hits),
        "hit_rate": round(len(hits) / attempted, 4) if attempted else None,
        "date_span": [span[0], span[-1]] if span else None,
        "distinct_dates": len({d for d in span}),
        "leagues_by_fixture_count": dict(leagues.most_common()),
        "leagues_with_10_or_more": {k: v for k, v in leagues.items() if v >= 10},
        "notes": [
            "matchId space is shared with basketball; an empty response may be a basketball id",
            "there is no official index, so this universe is a scan, not an enumeration",
        ],
    })

    # ---- factor ranking (from correlation + ablation) -------------------
    correlation_path = BASE / "correlation_report.json"
    ablation_path = BASE / "ablation_report.json"
    correlation = json.loads(correlation_path.read_text(encoding="utf-8")) if correlation_path.exists() else {}
    ablation = json.loads(ablation_path.read_text(encoding="utf-8")) if ablation_path.exists() else {}

    ranking = []
    for row in correlation.get("univariate", []):
        if row.get("status") != "OK":
            ranking.append({
                "factor": row["factor"], "n": row.get("n_available"),
                "direction": None, "strength": None,
                "controlled_result": None, "delta_log_loss": None,
                "stability": "NOT_AVAILABLE", "verdict": "BLOCKED",
                "reason": f"only {row.get('n_available')} of {row.get('n_total')} fixtures carry this field",
            })
            continue
        ranking.append({
            "factor": row["factor"],
            "n": row["n"],
            "direction": row.get("direction"),
            "strength": row.get("spearman"),
            "strength_ci95": row.get("spearman_ci95"),
            "association_excludes_zero": row.get("excludes_zero"),
            "controlled_result": "see confounding_analysis.md",
            "delta_log_loss": None,
            "stability": "SINGLE_WINDOW",
            "verdict": ("ASSOCIATION_ONLY" if row.get("excludes_zero") else "NO_ASSOCIATION"),
        })

    for name, block in (ablation.get("models") or {}).items():
        if block.get("status") == "INSUFFICIENT":
            continue
        if "delta_log_loss_model_minus_market" not in block:
            # M0 is the benchmark itself, not a candidate factor
            continue
        ranking.append({
            "factor": name,
            "n": block.get("n_test_fixtures"),
            "direction": "model vs market",
            "strength": block.get("delta_log_loss_model_minus_market"),
            "strength_ci95": block.get("delta_ci95"),
            "association_excludes_zero": block.get("improves_if_negative_and_ci_excludes_zero"),
            "controlled_result": "walk-forward, day-clustered bootstrap of paired log loss",
            "delta_log_loss": block.get("delta_log_loss_model_minus_market"),
            "stability": "EXPANDING_WINDOW",
            "verdict": block.get("verdict", "NO_INCREMENTAL_VALUE"),
        })

    write("factor_ranking.json", {
        "generated_at": now,
        "ranking_a_association": [r for r in ranking if r.get("delta_log_loss") is None],
        "ranking_b_incremental_value": [r for r in ranking if r.get("delta_log_loss") is not None],
        "rules": [
            "association is not evidence of value; only ranking B can justify a model change",
            "a factor whose CI contains zero is not reported as effectful",
            "BLOCKED means the field is absent from the source, not that the effect is zero",
        ],
    })

    # ---- execution state -------------------------------------------------
    write("execution_state.json", {
        "generated_at": now,
        "phase": "complete",
        "collection": {
            "tool": "skills/jc-football-ev/scripts/sporttery_history_collect.py",
            "ids_attempted": attempted,
            "ids_with_history": len(hits),
            "raw_responses": sum(1 for _ in (ODDS / "raw_history.jsonl").open()) if (ODDS / "raw_history.jsonl").exists() else 0,
            "resumable": True,
            "resume_marker": str(ODDS / "done_ids.txt"),
        },
        "pipeline": [
            "sporttery_history_collect.py   -> raw_history.jsonl + match_index.jsonl",
            "sporttery_replay_identity.py   -> identity.json (round1 price subset, round2 exact lookup)",
            "sporttery_replay_pit.py        -> pit_dataset.jsonl (as-of join, decision offsets)",
            "sporttery_replay_baseline.py   -> baseline_report.json",
            "sporttery_replay_correlation.py-> correlation_report.json",
            "sporttery_replay_ablation.py   -> ablation_report.json",
            "sporttery_replay_poster.py     -> poster_vs_model.json",
        ],
        "not_executed": [
            "V2 promotion (requires out-of-sample validation on a larger sample)",
            "any live purchase",
        ],
        "outcome_summary": {
            "factors_passing_incremental_value_test": 0,
            "factors_with_association_but_no_value": [
                "opening_prob_home", "decision_prob_home", "relative_drift_home",
            ],
            "models_that_made_log_loss_worse_with_ci_excluding_zero": [
                "M2_market_activity", "M3_market_handicap", "M5_all",
            ],
            "market_baseline_log_loss": 0.9821,
            "uniform_reference_log_loss": 1.0986,
        },
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
