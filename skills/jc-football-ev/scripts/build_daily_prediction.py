#!/usr/bin/env python3
"""Sole read-only producer for normalized daily prediction reports."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from manual_prediction_report import (
    DEFAULT_STALE_SECONDS,
    atomic_write_json,
    find_daily_file,
    load_input,
    parse_time,
    write_report,
)
from normalize_prediction_inputs import ROLES, normalize_inputs


PRODUCER_VERSION = "build-daily-prediction/1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def tomorrow_shanghai(now: datetime | None = None) -> date:
    current = (now or datetime.now(timezone.utc)).astimezone(SHANGHAI)
    return current.date() + timedelta(days=1)


def _latest(paths: list[Path]) -> Path | None:
    existing = [path for path in paths if path.exists() and path.is_file()]
    return max(existing, key=lambda path: path.stat().st_mtime) if existing else None


def discover_inputs(data_dir: Path, trade_day: date) -> dict[str, Path | None]:
    day = trade_day.isoformat()
    polymarket = find_daily_file(data_dir, trade_day)
    binance_candidates = [
        data_dir / "binance_market_snapshots" / f"markets_{day}.json",
        data_dir / "binance_market_snapshots" / f"binance_{day}.json",
    ]
    binance_dir = data_dir / "binance_market_snapshots"
    if binance_dir.exists():
        binance_candidates.extend(sorted(binance_dir.glob("markets_*.json")))
    binance = _latest(binance_candidates)
    sporttery = _latest([
        data_dir / f"sporttery_normalized_{day}.json",
        data_dir / f"sporttery_raw_{day}.json",
    ])
    model = _latest([
        data_dir / f"model_ratings_{day}.json",
        data_dir / "model_ratings.json",
        data_dir / f"steodose_{day}.json",
    ])
    context = _latest([
        data_dir / f"prediction_context_{day}.json",
        data_dir / "prediction_context.json",
    ])
    calibration = _latest([
        data_dir / "prediction_evaluation.json",
        data_dir / "model_evaluation.json",
    ])
    return {
        "polymarket": polymarket,
        "binance": binance,
        "sporttery": sporttery,
        "model": model,
        "context": context,
        "calibration": calibration,
    }


def build(
    *,
    trade_day: date,
    data_dir: Path,
    report_dir: Path,
    paths: dict[str, Path | None],
    max_age: int = DEFAULT_STALE_SECONDS,
    now: datetime | None = None,
) -> tuple[Path, dict, bool, Path]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    discovered = discover_inputs(data_dir, trade_day)
    selected = {
        role: paths.get(role) or discovered.get(role)
        for role in ROLES
    }
    raw_inputs = {
        role: load_input(selected.get(role), role)
        for role in ROLES
    }
    bundle = normalize_inputs(raw_inputs, trade_day, now=now)
    bundle_dir = report_dir / "prediction_inputs" / trade_day.isoformat()
    bundle_path = bundle_dir / f"normalized_{bundle['bundle_hash'][7:23]}.json"
    if not bundle_path.exists():
        atomic_write_json(bundle_path, bundle)

    report_inputs = {}
    for role in ROLES:
        payload = bundle["inputs"][role]
        report_inputs[role] = (
            payload,
            {
                "role": role,
                "available": payload.get("status") == "available",
                "path": str(bundle_path),
                "sha256": payload.get("raw_sha256"),
                "source_timestamp": payload.get("source_timestamp"),
                "modified_at": payload.get("fetched_at") or now.isoformat(),
                "upstream_version": payload.get("upstream_version"),
                "lineage_id": payload.get("lineage_id"),
                "information_family": payload.get("information_family"),
                "uses_market_data": payload.get("uses_market_data"),
            },
        )
    producer_receipt = {
        "producer": "build_daily_prediction.py",
        "producer_version": PRODUCER_VERSION,
        "trade_day": trade_day.isoformat(),
        "normalized_bundle_hash": bundle["bundle_hash"],
        "read_only_sources": True,
        "network_requests": False,
        "report_side_effects_only": True,
    }
    report_path, report, reused = write_report(
        trade_day=trade_day,
        report_dir=report_dir,
        inputs=report_inputs,
        max_age=max(1, max_age),
        producer_receipt=producer_receipt,
        now=now,
    )
    current_path = (
        report_dir
        / "prediction_reports"
        / trade_day.isoformat()
        / "current_report.json"
    )
    return report_path, report, reused, current_path


def main(argv: list[str] | None = None) -> int:
    skill_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Normalize immutable inputs and produce current_report.json."
    )
    parser.add_argument("--trade-date")
    parser.add_argument("--data-dir", type=Path, default=skill_root / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root / "reports")
    parser.add_argument("--stale-seconds", type=int, default=DEFAULT_STALE_SECONDS)
    parser.add_argument("--now", help="UTC/offset timestamp for deterministic replay")
    for role in ROLES:
        parser.add_argument(f"--{role}-file", type=Path)
    args = parser.parse_args(argv)
    now = parse_time(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        parser.error("--now is not a valid ISO timestamp")
    trade_day = (
        date.fromisoformat(args.trade_date)
        if args.trade_date
        else tomorrow_shanghai(now)
    )
    report_path, report, reused, current_path = build(
        trade_day=trade_day,
        data_dir=args.data_dir.resolve(),
        report_dir=args.report_dir.resolve(),
        paths={
            role: getattr(args, f"{role}_file")
            for role in ROLES
        },
        max_age=args.stale_seconds,
        now=now,
    )
    print(json.dumps({
        "producer": PRODUCER_VERSION,
        "report_path": str(report_path),
        "current_report": str(current_path),
        "artifact_hash": report["artifact_hash"],
        "match_count": report["integrity"]["match_count"],
        "outcome_count": report["integrity"]["outcome_count"],
        "real_market_coverage": report["integrity"]["real_market_coverage"],
        "model_coverage": report["integrity"]["model_coverage"],
        "reused": reused,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
