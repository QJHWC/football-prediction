#!/usr/bin/env python3
"""Leakage-safe per-market calibration metrics for prediction reports."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


EPS = 1e-12
HORIZONS_MINUTES = {
    "T-24h": 24 * 60,
    "T-6h": 6 * 60,
    "T-90m": 90,
    "T-15m": 15,
}


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def leakage_safe_records(
    records: Iterable[dict[str, Any]],
    cutoff: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    cutoff = (cutoff or datetime.now(timezone.utc)).astimezone(timezone.utc)
    accepted: list[dict[str, Any]] = []
    rejected: dict[str, int] = defaultdict(int)
    for raw in records:
        predicted = parse_time(raw.get("prediction_at") or raw.get("generated_at"))
        kickoff = parse_time(raw.get("event_start_at") or raw.get("kickoff_at"))
        settled = parse_time(raw.get("settled_at"))
        observed_values = raw.get("feature_observed_at")
        if not isinstance(observed_values, list):
            observed_values = [raw.get("observed_at")]
        observed = [
            parsed
            for parsed in (parse_time(value) for value in observed_values)
            if parsed is not None
        ]
        if not predicted or not kickoff or not settled:
            rejected["missing_time_axis"] += 1
            continue
        if not observed:
            rejected["missing_observed_at"] += 1
            continue
        if max(observed) > predicted:
            rejected["feature_available_after_prediction"] += 1
            continue
        if predicted >= kickoff:
            rejected["future_leakage"] += 1
            continue
        if settled < kickoff:
            rejected["settlement_before_kickoff"] += 1
            continue
        if settled > cutoff:
            rejected["not_available_at_cutoff"] += 1
            continue
        trained_until = parse_time(raw.get("trained_until") or raw.get("train_cutoff"))
        if trained_until and trained_until >= kickoff:
            rejected["model_trained_through_event"] += 1
            continue
        row = dict(raw)
        probabilities = raw.get("probabilities")
        if not isinstance(probabilities, dict):
            probabilities = {
                "home": raw.get("p_home"),
                "draw": raw.get("p_draw"),
                "away": raw.get("p_away"),
            }
        try:
            multiclass = {
                key: float(probabilities[key]) for key in ("home", "draw", "away")
            }
        except (KeyError, TypeError, ValueError):
            multiclass = {}
        result = str(raw.get("result") or raw.get("outcome_class") or "").lower()
        if (
            multiclass
            and all(math.isfinite(value) and value >= 0 for value in multiclass.values())
            and sum(multiclass.values()) > 0
            and result in {"home", "draw", "away"}
        ):
            total = sum(multiclass.values())
            row["_kind"] = "multiclass"
            row["_probs"] = {
                key: value / total for key, value in multiclass.items()
            }
            row["_class"] = result
        else:
            try:
                probability = float(raw["fair_probability"])
                outcome = int(raw["outcome"])
            except (KeyError, TypeError, ValueError):
                rejected["invalid_probability_or_outcome"] += 1
                continue
            if not 0 <= probability <= 1 or outcome not in (0, 1):
                rejected["invalid_probability_or_outcome"] += 1
                continue
            row["_kind"] = "binary"
            row["_p"], row["_y"] = probability, outcome
        row["_predicted"] = predicted
        row["_kickoff"] = kickoff
        row["_settled"] = settled
        row["_observed_at"] = max(observed)
        accepted.append(row)
    accepted.sort(key=lambda row: row["_predicted"])
    selected, dedupe_rejected = fixed_horizon_records(accepted)
    for key, value in dedupe_rejected.items():
        rejected[key] += value
    return selected, dict(rejected)


def fixed_horizon_records(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Select one point-in-time record per event/model/target/horizon."""
    selected: dict[tuple[str, ...], dict[str, Any]] = {}
    rejected: dict[str, int] = defaultdict(int)
    for row in rows:
        lead_minutes = (row["_kickoff"] - row["_predicted"]).total_seconds() / 60
        explicit = str(row.get("horizon") or "")
        if explicit in HORIZONS_MINUTES:
            horizon = explicit
            required_minutes = HORIZONS_MINUTES[horizon]
            if lead_minutes + 1e-9 < required_minutes:
                rejected["prediction_after_horizon_cutoff"] += 1
                continue
        else:
            eligible = [
                (name, minutes)
                for name, minutes in HORIZONS_MINUTES.items()
                if lead_minutes + 1e-9 >= minutes
            ]
            if not eligible:
                rejected["inside_last_15_minutes"] += 1
                continue
            horizon, required_minutes = min(
                eligible,
                key=lambda item: lead_minutes - item[1],
            )
        event_id = str(
            row.get("event_id")
            or row.get("match_id")
            or row.get("match")
            or row["_kickoff"].isoformat()
        )
        key = (
            event_id,
            str(row.get("model_id") or row.get("model_version") or "unknown"),
            str(row.get("target") or row.get("market_type") or "unknown"),
            str(row.get("market_type") or "unknown"),
            horizon,
        )
        candidate = dict(row)
        candidate["_horizon"] = horizon
        candidate["_horizon_minutes"] = required_minutes
        current = selected.get(key)
        if current is None or candidate["_predicted"] > current["_predicted"]:
            if current is not None:
                rejected["duplicate_refresh_same_horizon"] += 1
            selected[key] = candidate
        else:
            rejected["duplicate_refresh_same_horizon"] += 1
    return sorted(selected.values(), key=lambda row: (row["_kickoff"], row["_horizon_minutes"])), dict(rejected)


def calibration_bins(rows: list[dict[str, Any]], bin_count: int = 10) -> tuple[list[dict[str, Any]], float]:
    bins, ece = [], 0.0
    for index in range(bin_count):
        lower, upper = index / bin_count, (index + 1) / bin_count
        selected = [
            row for row in rows
            if lower <= row["_p"] and (row["_p"] < upper or index == bin_count - 1)
        ]
        if not selected:
            bins.append({"lower": lower, "upper": upper, "sample_size": 0, "mean_probability": None, "observed_rate": None})
            continue
        mean_p = sum(row["_p"] for row in selected) / len(selected)
        observed = sum(row["_y"] for row in selected) / len(selected)
        ece += len(selected) / len(rows) * abs(mean_p - observed)
        bins.append({"lower": lower, "upper": upper, "sample_size": len(selected), "mean_probability": mean_p, "observed_rate": observed})
    return bins, ece


def status_for_sample(sample_size: int) -> str:
    if sample_size < 30:
        return "experimental"
    if sample_size < 100:
        return "low_confidence"
    return "established"


def aggregate(rows: list[dict[str, Any]], market_type: str) -> dict[str, Any]:
    if not rows:
        return {
            "market_type": market_type, "sample_size": 0, "brier": None,
            "log_loss": None, "ece": None, "clv": None,
            "status": "experimental", "time_split": "rolling_origin", "bins": [],
        }
    n = len(rows)
    brier = sum((row["_p"] - row["_y"]) ** 2 for row in rows) / n
    log_loss = -sum(
        row["_y"] * math.log(max(EPS, min(1 - EPS, row["_p"])))
        + (1 - row["_y"]) * math.log(max(EPS, min(1 - EPS, 1 - row["_p"])))
        for row in rows
    ) / n
    bins, ece = calibration_bins(rows)
    clv_values = []
    for row in rows:
        value = row.get("clv")
        if value is None and row.get("closing_probability") is not None and row.get("market_probability") is not None:
            value = float(row["closing_probability"]) - float(row["market_probability"])
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            clv_values.append(value)
    return {
        "market_type": market_type,
        "sample_size": n,
        "brier": brier,
        "log_loss": log_loss,
        "ece": ece,
        "clv": sum(clv_values) / len(clv_values) if clv_values else None,
        "clv_sample_size": len(clv_values),
        "status": status_for_sample(n),
        "time_split": "rolling_origin",
        "bins": bins,
    }


def evaluate(records: Iterable[dict[str, Any]], cutoff: datetime | None = None) -> dict[str, Any]:
    accepted, rejected = leakage_safe_records(records, cutoff)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in accepted:
        grouped[str(row.get("market_type") or "unknown")].append(row)
    return {
        "schema_version": "jc-prediction-evaluation/v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "leakage_policy": "prediction_at < event_start_at <= settled_at <= cutoff",
        "accepted_sample_size": len(accepted),
        "rejected": rejected,
        "by_market_type": {
            key: aggregate(value, key) for key, value in sorted(grouped.items())
        },
    }


def load_records(path: Path) -> list[dict[str, Any]]:
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return payload
    for key in ("records", "predictions", "rows"):
        if isinstance(payload.get(key), list):
            return payload[key]
    raise ValueError("input does not contain records")


def atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cutoff")
    args = parser.parse_args()
    result = evaluate(load_records(args.input), parse_time(args.cutoff))
    atomic_write(args.output, result)
    print(json.dumps({"output": str(args.output), "samples": result["accepted_sample_size"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
