#!/usr/bin/env python3
"""Generate a non-executable, full-coverage football prediction artifact."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from fetch_model_ratings import canonical_team, match_key
from prediction_ensemble import (
    ensemble_1x2,
    match_model_row,
    probability_for_slot,
    score_context,
    source,
    sources_from_model_row,
)
from prediction_evaluation import status_for_sample
from prediction_registry import (
    dynamic_option_inventory,
    expanded_families,
    load_model_registry,
    load_registry,
    model_registry_entry,
    registry_baseline_counts,
    registry_coverage_hash,
)


SCHEMA_VERSION = "jc-manual-prediction-report/v1"
RELEASE_VERSION = "prediction-producer/2.0.0"
DEFAULT_STALE_SECONDS = 15 * 60
LONG_TAIL = {
    "exact_score", "sporttery_exact_score", "halftime_moneyline",
    "sporttery_half_full", "corners", "first_to_score", "extra_time",
    "penalty", "next_goal", "tournament_futures", "sporttery_mixed_pass",
}
REQUIRED_OUTCOME_FIELDS = {
    "outcome_id", "coverage_key", "availability", "venue", "market_id",
    "token_id", "market_type", "name_zh", "line", "settlement_range",
    "real_price", "price_timestamp", "liquidity", "market_probability",
    "breakeven_probability", "fair_probability", "uncertainty", "edge", "ev", "correlation",
    "recommendation_level", "manual_actionable", "reason_for_not_buyable",
    "data_freshness", "provenance", "model_version", "receipt",
    "model_registry_status", "calibration_sample_size", "manual_stake_reference",
}


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else canonical(value).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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


def parse_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (float, int)):
        timestamp = float(value) / 1000 if float(value) > 10_000_000_000 else float(value)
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


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def json_array(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return decoded if isinstance(decoded, list) else []
    return []


def load_input(path: Path | None, role: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if path is None or not path.exists():
        return None, {"role": role, "available": False, "path": str(path) if path else None}
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{role} input must be a JSON object")
    modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return payload, {
        "role": role,
        "available": True,
        "path": str(path),
        "sha256": digest(raw),
        "size": len(raw),
        "modified_at": modified.isoformat(),
    }


def find_daily_file(data_dir: Path, trade_day: date) -> Path | None:
    candidate = data_dir / "polymarket_events" / f"daily_{trade_day.isoformat()}.json"
    return candidate if candidate.exists() else None


def event_list(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not payload:
        return []
    if isinstance(payload.get("results"), list):
        return [
            row["event"]
            for row in payload["results"]
            if isinstance(row, dict) and isinstance(row.get("event"), dict)
        ]
    for key in ("events", "matches", "data", "rows"):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
    return []


def normal(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def teams_from_title(title: str) -> tuple[str | None, str | None]:
    parts = re.split(r"\s+(?:vs\.?|v)\s+|\s+-\s+", title, maxsplit=1, flags=re.I)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else (None, None)


def event_identity(event: dict[str, Any]) -> dict[str, Any]:
    title = str(event.get("title") or event.get("name") or event.get("question") or "unknown match")
    home, away = teams_from_title(title)
    return {
        "id": str(event.get("event_id") or event.get("id") or event.get("slug") or digest(title)[7:23]),
        "title": title,
        "home": canonical_team(event.get("home") or home or ""),
        "away": canonical_team(event.get("away") or away or ""),
        "kickoff_at": event.get("kickoff_at") or event.get("startDate") or event.get("start_time"),
        "status": str(event.get("status") or ""),
    }


def match_event(payload: dict[str, Any] | None, identity: dict[str, Any]) -> dict[str, Any] | None:
    candidates = event_list(payload)
    wanted_id, wanted_title = normal(identity["id"]), normal(identity["title"])
    for row in candidates:
        row_id = normal(row.get("event_id") or row.get("id") or row.get("slug"))
        row_title = normal(row.get("title") or row.get("name") or row.get("match"))
        if wanted_id and row_id == wanted_id:
            return row
        if wanted_title and row_title == wanted_title:
            return row
    wanted_home, wanted_away = match_key(identity.get("home")), match_key(identity.get("away"))
    if wanted_home and wanted_away:
        for row in candidates:
            candidate = event_identity(row)
            row_home, row_away = match_key(candidate.get("home")), match_key(candidate.get("away"))
            if {row_home, row_away} == {wanted_home, wanted_away}:
                copied = dict(row)
                copied["_orientation_reversed"] = (
                    row_home == wanted_away and row_away == wanted_home
                )
                return copied
    if len(candidates) == 1 and not (wanted_home and wanted_away):
        return candidates[0]
    return None


def infer_moneyline_side(label: str, identity: dict[str, Any]) -> str | None:
    cleaned = normal(label)
    if "draw" in cleaned or "tie" in cleaned or "平局" in label:
        return "draw"
    if identity.get("home") and cleaned == normal(identity["home"]):
        return "home"
    if identity.get("away") and cleaned == normal(identity["away"]):
        return "away"
    return None


def no_vig(values: Iterable[float]) -> list[float] | None:
    clean = [float(value) for value in values]
    if not clean or any(value <= 0 for value in clean):
        return None
    implied = [1 / value if value > 1 else value for value in clean]
    total = sum(implied)
    return [value / total for value in implied] if total > 0 else None


def polymarket_rows(event: dict[str, Any], identity: dict[str, Any], snapshot_at: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for market in event.get("markets") or []:
        if not isinstance(market, dict):
            continue
        outcomes = json_array(market.get("outcomes"))
        nested = bool(outcomes and isinstance(outcomes[0], dict))
        if nested:
            outcome_names = [item.get("name") for item in outcomes]
            prices = [item.get("price") for item in outcomes]
            tokens = [item.get("clob_token_id") or item.get("token_id") for item in outcomes]
        else:
            outcome_names = outcomes
            prices = json_array(market.get("outcomePrices"))
            tokens = json_array(market.get("clobTokenIds"))
        probabilities = no_vig([value for value in (number(item) for item in prices) if value is not None])
        if len(outcome_names) != len(prices) or probabilities is None:
            continue
        label = str(market.get("groupItemTitle") or market.get("group_item") or market.get("question") or "")
        side = infer_moneyline_side(label, identity)
        family_id = "moneyline" if side else "unmapped_actual"
        market_timestamp = parse_time(market.get("updatedAt") or market.get("lastTradePriceAt")) or snapshot_at
        for index, outcome in enumerate(outcome_names):
            answer = str(outcome).strip().lower()
            answer_key = "yes" if answer in {"yes", "是"} else "no" if answer in {"no", "否"} else normal(answer)
            slot_key = f"{side}_{answer_key}" if side else f"{market.get('id')}_{answer_key}"
            rows.append({
                "family_id": family_id,
                "slot_key": slot_key,
                "venue": "polymarket",
                "market_id": str(market.get("conditionId") or market.get("id") or "") or None,
                "token_id": str(tokens[index]) if index < len(tokens) and tokens[index] else None,
                "market_type": family_id,
                "name_zh": f"{label}-{outcome}",
                "line": None,
                "period": "full_time" if family_id == "moneyline" else "market_defined",
                "semantic_status": "verified" if family_id == "moneyline" else "ambiguous",
                "settlement_range": "按原市场规则；单场赛果仅作只读参考",
                "real_price": number(prices[index]),
                "price_timestamp": market_timestamp.isoformat(),
                "liquidity": number(market.get("liquidityNum") or market.get("liquidity") or event.get("liquidity")),
                "market_probability": probabilities[index],
                "market_status": "closed" if market.get("closed") else "open",
                "provenance": {
                    "source": "polymarket_gamma_snapshot",
                    "question": market.get("question"),
                    "timestamp_basis": "market_updated_at" if market.get("updatedAt") else "snapshot_file_mtime",
                },
            })
    return rows


def _generic_slot(family_id: str, market: dict[str, Any], outcome: dict[str, Any]) -> str:
    explicit = outcome.get("slot_key") or outcome.get("coverage_key")
    if explicit:
        return str(explicit).split("/", 1)[-1]
    side = str(outcome.get("side") or outcome.get("name") or "").lower()
    answer = str(outcome.get("answer") or "").lower()
    line = outcome.get("line", market.get("line"))
    if family_id in {"moneyline", "halftime_moneyline", "exact_score"} and answer:
        return f"{side}_{answer}"
    if family_id in {"total", "spread", "corners"} and line is not None:
        return f"{side}_{float(line):g}"
    return side or str(outcome.get("token_id") or outcome.get("id") or "unknown")


def _reverse_slot(family_id: str, slot_key: str) -> str:
    swaps = {"home": "away", "away": "home"}
    parts = slot_key.split("_")
    if family_id in {
        "moneyline", "halftime_moneyline", "spread", "team_to_advance",
        "first_to_score", "sporttery_spf", "sporttery_rqspf",
    } and parts:
        parts[0] = swaps.get(parts[0], parts[0])
        return "_".join(parts)
    if family_id == "sporttery_half_full" and len(parts) == 2:
        return f"{swaps.get(parts[0], parts[0])}_{swaps.get(parts[1], parts[1])}"
    if family_id in {"exact_score", "sporttery_exact_score"} and len(parts) >= 2:
        if parts[0].isdigit() and parts[1].isdigit():
            return "_".join([parts[1], parts[0], *parts[2:]])
        if slot_key == "home_other":
            return "away_other"
        if slot_key == "away_other":
            return "home_other"
    return slot_key


def generic_market_rows(
    event: dict[str, Any] | None,
    expected_venue: str,
    snapshot_at: datetime,
) -> list[dict[str, Any]]:
    if not event:
        return []
    rows: list[dict[str, Any]] = []
    for market in event.get("markets") or event.get("market_matrix") or []:
        if not isinstance(market, dict):
            continue
        venue = str(market.get("venue") or expected_venue).lower()
        if venue != expected_venue:
            continue
        outcomes = market.get("outcomes")
        if not isinstance(outcomes, list):
            outcomes = [market]
        prices = [number(row.get("price") or row.get("real_price") or row.get("decimal_odds")) for row in outcomes]
        valid_prices = [value for value in prices if value is not None]
        probabilities = no_vig(valid_prices) if len(valid_prices) == len(outcomes) else None
        family_id = str(market.get("market_type") or market.get("family_id") or "unmapped_actual")
        for index, outcome in enumerate(outcomes):
            if not isinstance(outcome, dict):
                continue
            line = outcome.get("line", market.get("line"))
            slot_key = _generic_slot(family_id, market, outcome)
            line_value = line
            if event.get("_orientation_reversed"):
                slot_key = _reverse_slot(family_id, slot_key)
                if family_id == "sporttery_rqspf":
                    numeric_line = number(line)
                    line_value = -numeric_line if numeric_line is not None else line
            semantic_status = str(market.get("semantic_status") or "verified")
            rows.append({
                "family_id": family_id,
                "slot_key": slot_key,
                "venue": venue,
                "market_id": str(market.get("market_id") or market.get("marketId") or "") or None,
                "token_id": str(outcome.get("token_id") or outcome.get("tokenId") or "") or None,
                "market_type": family_id,
                "name_zh": str(outcome.get("name_zh") or outcome.get("name") or outcome.get("side") or family_id),
                "line": line_value,
                "period": str(market.get("period") or "market_defined"),
                "semantic_status": semantic_status,
                "settlement_range": str(market.get("settlement_scope") or market.get("settlement_range") or "MISSING_SETTLEMENT_SCOPE"),
                "real_price": prices[index],
                "price_timestamp": iso(
                    parse_time(
                        outcome.get("price_timestamp")
                        or outcome.get("source_timestamp")
                        or market.get("price_timestamp")
                        or market.get("source_timestamp")
                    )
                    or snapshot_at
                ),
                "liquidity": number(outcome.get("liquidity") or market.get("liquidity")),
                "market_probability": probabilities[index] if probabilities else None,
                "market_status": str(market.get("status") or "open").lower(),
                "availability": (
                    "supported"
                    if prices[index] is not None and semantic_status == "verified"
                    else "unavailable"
                ),
                "initial_reason": (
                    None if semantic_status == "verified" else "MARKET_SEMANTICS_AMBIGUOUS"
                ),
                "provenance": {
                    "source": f"{venue}_snapshot",
                    "identity_mapping": "venue/market_id/token_id/line/settlement kept in separate fields",
                    "lineage_id": market.get("lineage_id"),
                    "information_family": market.get("information_family"),
                    "source_timestamp": market.get("source_timestamp"),
                },
            })
    return rows


def market_source(actual_rows: list[dict[str, Any]], venue: str) -> dict[str, Any] | None:
    yes_rows = {
        row["slot_key"].split("_", 1)[0]: row
        for row in actual_rows
        if row["venue"] == venue
        and row["family_id"] == "moneyline"
        and row["slot_key"] in {"home_yes", "draw_yes", "away_yes"}
    }
    if set(yes_rows) != {"home", "draw", "away"}:
        return None
    built = source(
        name=f"{venue}_1x2_market",
        probabilities={key: yes_rows[key]["market_probability"] for key in yes_rows},
        bucket="prediction_market",
        lineage_id=f"market:{venue}",
        information_family="market_consensus",
        reliability=0.45,
        venue=venue,
        uses_market_data=True,
        provenance={"market_ids": [yes_rows[key]["market_id"] for key in sorted(yes_rows)]},
    )
    return built


def calibration_map(
    families: list[dict[str, Any]],
    payload: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    provided = (payload or {}).get("by_market_type")
    provided = provided if isinstance(provided, dict) else {}
    result = {}
    for family in families:
        family_id = family["id"]
        raw = provided.get(family_id) if isinstance(provided.get(family_id), dict) else {}
        sample_size = int(raw.get("sample_size") or 0)
        result[family_id] = {
            "market_type": family_id,
            "sample_size": sample_size,
            "brier": number(raw.get("brier")),
            "log_loss": number(raw.get("log_loss")),
            "ece": number(raw.get("ece")),
            "clv": number(raw.get("clv")),
            "status": str(raw.get("status") or status_for_sample(sample_size)),
            "time_split": str(raw.get("time_split") or "rolling_origin"),
            "bins": raw.get("bins") if isinstance(raw.get("bins"), list) else [],
        }
    return result


def placeholder_row(family: dict[str, Any], option: dict[str, Any]) -> dict[str, Any]:
    if family["scope"] == "tournament":
        reason = "NOT_MATCH_SCOPED"
    elif family["options"]["type"] == "placeholder":
        reason = "LIVE_TAXONOMY_NOT_ENUMERATED"
    elif family["id"] == "sporttery_rqspf":
        reason = "LIVE_LINE_MISSING"
    else:
        reason = "MARKET_NOT_LISTED"
    return {
        "family_id": family["id"],
        "slot_key": option["key"],
        "venue": family["venue"],
        "market_id": None,
        "token_id": None,
        "market_type": family["id"],
        "name_zh": option["name_zh"],
        "line": option["line"],
        "period": family["period"],
        "semantic_status": "registry_placeholder",
        "settlement_range": option["settlement_range"],
        "real_price": None,
        "price_timestamp": None,
        "liquidity": None,
        "market_probability": None,
        "market_status": "unavailable",
        "availability": "unavailable",
        "initial_reason": reason,
        "provenance": {
            "source": "skill_registry_placeholder",
            "source_evidence": family["source_evidence"],
            "fabricated_values": False,
            "is_registry_placeholder": True,
        },
    }


def match_status(identity: dict[str, Any], now: datetime) -> str:
    explicit = str(identity.get("status") or "").lower()
    if explicit in {"closed", "finished", "settled", "cancelled", "postponed"}:
        return explicit
    kickoff = parse_time(identity.get("kickoff_at"))
    if kickoff and kickoff <= now:
        return "started_or_finished"
    return explicit or "scheduled"


def freshness(timestamp: str | None, now: datetime, max_age: int) -> dict[str, Any]:
    parsed = parse_time(timestamp)
    if not parsed:
        return {"status": "missing", "age_seconds": None, "max_age_seconds": max_age}
    age = max(0.0, (now - parsed).total_seconds())
    return {
        "status": "fresh" if age <= max_age else "stale",
        "age_seconds": age,
        "max_age_seconds": max_age,
    }


def uncertainty_for(
    family_id: str,
    slot_key: str,
    ensemble: dict[str, Any],
) -> dict[str, Any]:
    intervals = ensemble.get("confidence_intervals")
    if intervals and family_id in {"moneyline", "sporttery_spf"}:
        side, answer = (slot_key.rsplit("_", 1) if family_id == "moneyline" else (slot_key, "yes"))
        interval = intervals.get(side)
        if interval:
            if answer == "no":
                interval = [1 - interval[1], 1 - interval[0]]
            return {
                "status": "quantified",
                "confidence_interval": interval,
                "method": str(
                    ensemble.get("uncertainty_method")
                    or "propagated_registered_source_intervals"
                ),
                "reason_code": None,
            }
    return {
        "status": "unquantified",
        "confidence_interval": None,
        "method": None,
        "reason_code": "SOURCE_DID_NOT_REPORT_PROPAGATABLE_UNCERTAINTY",
    }


def edge_threshold(family_id: str, calibration: dict[str, Any]) -> float:
    threshold = 0.08 if family_id in LONG_TAIL else 0.03
    if calibration["status"] == "experimental":
        threshold += 0.04 if family_id in LONG_TAIL else 0.02
    elif calibration["status"] == "low_confidence":
        threshold += 0.02 if family_id in LONG_TAIL else 0.01
    return threshold


def manual_fraction_reference(
    *,
    actionable: bool,
    fair_probability: float | None,
    real_price: float | None,
) -> dict[str, Any]:
    fraction = 0.0
    if actionable and fair_probability is not None and real_price:
        decimal_odds = real_price if real_price > 1 else 1 / real_price
        net_odds = decimal_odds - 1
        if net_odds > 0:
            full_kelly = (
                net_odds * fair_probability - (1 - fair_probability)
            ) / net_odds
            fraction = min(0.05, max(0.0, full_kelly * 0.25))
    return {
        "method": "quarter_kelly_fraction_reference_only",
        "reference_fraction": round(fraction, 6),
        # Kept for card/schema compatibility. No real balance or currency enters
        # this producer, so an amount is intentionally never calculated.
        "suggested_amount": 0.0,
        "currency": "N/A",
        "not_for_executor": True,
        "caps_applied": ["quarter_kelly", "fraction_cap_5pct"],
        "reason": "fraction_only_no_balance_input",
    }


def decorate_outcome(
    raw: dict[str, Any],
    *,
    identity: dict[str, Any],
    status: str,
    ensemble: dict[str, Any],
    score: dict[str, Any],
    direct_probabilities: dict[str, Any],
    calibration: dict[str, Any],
    model_version: str,
    model_registry_status: str,
    now: datetime,
    max_age: int,
) -> dict[str, Any]:
    family_id, slot_key = raw["family_id"], raw["slot_key"]
    fair_probability, derivation = probability_for_slot(
        family_id,
        slot_key,
        ensemble,
        score,
        direct_probabilities,
        line=raw.get("line"),
    )
    fair_probability = number(fair_probability)
    market_probability = number(raw.get("market_probability"))
    price = number(raw.get("real_price"))
    breakeven_probability = (
        (1 / price if price > 1 else price)
        if price is not None and price > 0
        else None
    )
    edge = (
        fair_probability - market_probability
        if fair_probability is not None and market_probability is not None
        else None
    )
    ev = None
    if fair_probability is not None and price is not None and price > 0:
        ev = fair_probability * price - 1 if price > 1 else fair_probability / price - 1
    available = raw.get("availability") or ("supported" if price is not None else "unavailable")
    data_freshness = freshness(raw.get("price_timestamp"), now, max_age)
    uncertainty = uncertainty_for(family_id, slot_key, ensemble)
    blocks: list[str] = []
    if available != "supported":
        blocks.append(str(raw.get("initial_reason") or "MARKET_DATA_MISSING"))
    if raw.get("semantic_status") == "ambiguous":
        blocks.append("MARKET_SEMANTICS_AMBIGUOUS")
    if raw.get("market_status") not in {"open", "active", "trading"}:
        blocks.append("MARKET_NOT_OPEN")
    if status != "scheduled":
        blocks.append("MATCH_NOT_PREMATCH")
    if price is None:
        blocks.append("PRICE_MISSING")
    if market_probability is None:
        blocks.append("DEVIG_PROBABILITY_MISSING")
    if data_freshness["status"] != "fresh":
        blocks.append("PRICE_STALE" if data_freshness["status"] == "stale" else "PRICE_TIMESTAMP_MISSING")
    liquidity = number(raw.get("liquidity"))
    minimum_liquidity = 500.0 if family_id in LONG_TAIL else 100.0
    if liquidity is None:
        blocks.append("LIQUIDITY_MISSING")
    elif liquidity < minimum_liquidity:
        blocks.append("LOW_LIQUIDITY")
    if fair_probability is None:
        blocks.append("INDEPENDENT_MODEL_MISSING")
    if uncertainty["status"] != "quantified":
        blocks.append("UNCERTAINTY_UNQUANTIFIED")
    if int(ensemble.get("independent_information_family_count") or 0) < 2:
        blocks.append("INSUFFICIENT_INFORMATION_FAMILIES")
    if model_registry_status not in {"champion", "benchmark"}:
        blocks.append("MODEL_EXPERIMENTAL")
    if edge is None:
        blocks.append("EDGE_UNAVAILABLE")
    elif edge <= 0:
        blocks.append("NON_POSITIVE_EDGE")
    elif edge < edge_threshold(family_id, calibration):
        blocks.append("EDGE_BELOW_STRICT_THRESHOLD")
    required_calibration = (
        1000 if family_id in {"exact_score", "sporttery_exact_score"}
        else 500 if family_id in LONG_TAIL
        else 300
    )
    if calibration["sample_size"] < required_calibration:
        blocks.append("CALIBRATION_SAMPLE_LOW")
    if family_id in LONG_TAIL and calibration["sample_size"] < 500:
        blocks.append("LONG_TAIL_CALIBRATION_SAMPLE_LOW")
    if raw.get("venue") == "polymarket":
        blocks.append("REFERENCE_VENUE_DATA_ONLY")
    if raw.get("venue") not in {"binance", "sporttery"}:
        blocks.append("VENUE_NOT_MANUAL_PURCHASE_TARGET")
    if not raw.get("market_id"):
        blocks.append("MARKET_ID_MISSING")
    blocks = list(dict.fromkeys(blocks))
    actionable = not blocks
    if actionable and edge is not None:
        level = "A" if edge >= 0.10 else "B" if edge >= 0.06 else "C"
    else:
        level = "unavailable" if available == "unavailable" else "observe"
    outcome_id = digest({
        "event": identity["id"], "venue": raw.get("venue"), "market": raw.get("market_id"),
        "token": raw.get("token_id"), "family": family_id, "slot": slot_key,
    })[7:31]
    return {
        "outcome_id": outcome_id,
        "coverage_key": f"{family_id}/{slot_key}",
        "availability": available,
        "venue": raw.get("venue"),
        "market_id": raw.get("market_id"),
        "token_id": raw.get("token_id"),
        "market_type": family_id,
        "name_zh": str(raw.get("name_zh") or slot_key),
        "line": raw.get("line"),
        "settlement_range": str(raw.get("settlement_range") or "MISSING_SETTLEMENT_SCOPE"),
        "real_price": price,
        "price_timestamp": raw.get("price_timestamp"),
        "liquidity": liquidity,
        "market_probability": market_probability,
        "breakeven_probability": breakeven_probability,
        "fair_probability": fair_probability,
        "uncertainty": uncertainty,
        "edge": edge,
        "ev": ev,
        "correlation": {
            "group": f"{identity['id']}:{family_id}",
            "independence_tag": "same_match_correlated",
        },
        "recommendation_level": level,
        "manual_actionable": actionable,
        "reason_for_not_buyable": blocks,
        "data_freshness": data_freshness,
        "provenance": {
            **(raw.get("provenance") or {}),
            "fair_probability_derivation": derivation,
            "direct_market_probabilities_ignored": bool(direct_probabilities),
            "calibration_status": calibration["status"],
            "ensemble_leave_one_venue_out": raw.get("venue"),
            "information_families": ensemble.get("information_families") or [],
        },
        "model_version": model_version,
        "model_registry_status": model_registry_status,
        "calibration_sample_size": int(calibration["sample_size"]),
        "receipt": {
            "raw_identity_hash": digest({
                "venue": raw.get("venue"), "market_id": raw.get("market_id"),
                "token_id": raw.get("token_id"), "line": raw.get("line"),
                "settlement_range": raw.get("settlement_range"),
            }),
            "registry_slot": f"{family_id}/{slot_key}",
            "real_values_only": bool(
                price is not None
                and raw.get("market_id")
                and not (raw.get("provenance") or {}).get("is_registry_placeholder")
            ),
            "is_registry_placeholder": bool(
                (raw.get("provenance") or {}).get("is_registry_placeholder")
            ),
        },
        "manual_stake_reference": manual_fraction_reference(
            actionable=actionable,
            fair_probability=fair_probability,
            real_price=price,
        ),
    }


def top_recommendations(matrix: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = sorted(
        (row for row in matrix if row["manual_actionable"]),
        key=lambda row: (
            {"A": 3, "B": 2, "C": 1}.get(row["recommendation_level"], 0),
            row.get("edge") or 0.0,
            row.get("liquidity") or 0.0,
        ),
        reverse=True,
    )
    return [
        {
            "outcome_id": row["outcome_id"],
            "market_type": row["market_type"],
            "name_zh": row["name_zh"],
            "venue": row["venue"],
            "market_id": row["market_id"],
            "token_id": row["token_id"],
            "recommendation_level": row["recommendation_level"],
            "edge": row["edge"],
            "ev": row["ev"],
            "fair_probability": row["fair_probability"],
            "real_price": row["real_price"],
            "manual_stake_reference": row["manual_stake_reference"],
        }
        for row in ranked[:3]
    ]


def build_match(
    event: dict[str, Any],
    *,
    daily_meta: dict[str, Any],
    binance_payload: dict[str, Any] | None,
    binance_meta: dict[str, Any],
    sporttery_payload: dict[str, Any] | None,
    sporttery_meta: dict[str, Any],
    model_payload: dict[str, Any] | None,
    context_payload: dict[str, Any] | None,
    calibrations: dict[str, dict[str, Any]],
    families: list[dict[str, Any]],
    model_registry: dict[str, Any],
    now: datetime,
    max_age: int,
) -> dict[str, Any]:
    identity = event_identity(event)
    daily_snapshot = (
        parse_time((event or {}).get("source_timestamp"))
        or parse_time(daily_meta.get("source_timestamp"))
        or parse_time(daily_meta.get("modified_at"))
        or now
    )
    binance_snapshot = (
        parse_time((binance_payload or {}).get("source_timestamp"))
        or parse_time(binance_meta.get("modified_at"))
        or now
    )
    sporttery_snapshot = (
        parse_time((sporttery_payload or {}).get("source_timestamp"))
        or parse_time(sporttery_meta.get("modified_at"))
        or now
    )
    actual_rows = polymarket_rows(event, identity, daily_snapshot)
    actual_rows.extend(generic_market_rows(match_event(binance_payload, identity), "binance", binance_snapshot))
    actual_rows.extend(generic_market_rows(match_event(sporttery_payload, identity), "sporttery", sporttery_snapshot))

    model_row = match_model_row(model_payload, event)
    context_row = match_model_row(context_payload, event)
    sources = sources_from_model_row(model_row)
    sources.extend(sources_from_model_row(context_row))
    for venue in ("polymarket", "binance", "sporttery"):
        built = market_source(actual_rows, venue)
        if built:
            sources.append(built)
    ensembles = {
        venue: ensemble_1x2(sources, exclude_venue=venue)
        for venue in ("polymarket", "binance", "sporttery")
    }
    structural_sources = [
        row for row in sources
        if row.get("bucket") == "structural" and not row.get("uses_market_data")
    ]
    structural = ensemble_1x2(structural_sources)
    score = score_context(model_row, structural)
    direct_probabilities = (
        model_row.get("market_probabilities")
        if isinstance(model_row, dict) and isinstance(model_row.get("market_probabilities"), dict)
        else {}
    )
    model_version = str(
        (model_row or {}).get("model_version")
        or (model_payload or {}).get("model_version")
        or "no-independent-model"
    )
    model_id = str(
        (model_row or {}).get("model_id")
        or (model_payload or {}).get("model_id")
        or "unregistered_model"
    )
    registered_model = model_registry_entry(
        model_id,
        model_version if model_version != "no-independent-model" else None,
        model_registry,
    )
    if registered_model is None:
        registered_model = model_registry_entry(model_id, registry=model_registry)
    model_status = str(
        (registered_model or {}).get("status") or "experimental"
    )
    status = match_status(identity, now)
    targets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in actual_rows:
        targets.setdefault((row["venue"], row["family_id"], row["slot_key"]), []).append(row)
    matrix = []
    for family in families:
        for option in family["expanded_options"]:
            target_key = (family["venue"], family["id"], option["key"])
            raw = targets[target_key].pop(0) if targets.get(target_key) else placeholder_row(family, option)
            matrix.append(decorate_outcome(
                raw,
                identity=identity,
                status=status,
                ensemble=ensembles.get(str(raw.get("venue")), ensemble_1x2([])),
                score=score,
                direct_probabilities=direct_probabilities,
                calibration=calibrations[family["id"]],
                model_version=model_version,
                model_registry_status=model_status,
                now=now,
                max_age=max_age,
            ))
    used_ids = {row["outcome_id"] for row in matrix}
    for rows in targets.values():
        for raw in rows:
            family_id = raw["family_id"]
            calibration = calibrations.get(family_id) or {
                "market_type": family_id,
                "sample_size": 0,
                "brier": None,
                "log_loss": None,
                "ece": None,
                "clv": None,
                "status": "experimental",
                "time_split": "rolling_origin",
                "bins": [],
            }
            decorated = decorate_outcome(
                raw,
                identity=identity,
                status=status,
                ensemble=ensembles.get(str(raw.get("venue")), ensemble_1x2([])),
                score=score,
                direct_probabilities=direct_probabilities,
                calibration=calibration,
                model_version=model_version,
                model_registry_status=model_status,
                now=now,
                max_age=max_age,
            )
            if decorated["outcome_id"] not in used_ids:
                matrix.append(decorated)
                used_ids.add(decorated["outcome_id"])
    coverage = []
    for family in families:
        family_rows = [row for row in matrix if row["market_type"] == family["id"]]
        target_rows = [row for row in family_rows if row["venue"] == family["venue"]]
        canonical_keys = {
            str(option["key"]) for option in family["expanded_options"]
        }
        canonical_rows = [
            row
            for row in target_rows
            if row["coverage_key"].split("/", 1)[1] in canonical_keys
        ]
        required = (
            len(family["expanded_options"])
            if family.get("expected_count") is not None
            else 0
        )
        represented = len({
            row["coverage_key"].split("/", 1)[1] for row in canonical_rows
        }) if required else 0
        real_rows = [
            row
            for row in canonical_rows
            if row["availability"] == "supported"
            and not row["receipt"]["is_registry_placeholder"]
        ]
        supported = len(real_rows)
        modeled = sum(row["fair_probability"] is not None for row in canonical_rows)
        actionable_count = sum(row["manual_actionable"] for row in canonical_rows)
        dynamic_rows = [
            row
            for row in target_rows
            if row["coverage_key"].split("/", 1)[1] not in canonical_keys
        ]
        coverage.append({
            "market_type": family["id"],
            "label_zh": family["label_zh"],
            "venue": family["venue"],
            "baseline_kind": "canonical" if required else "dynamic_or_audit_only",
            "required_slot_count": required,
            "represented_slot_count": represented,
            "supported_count": supported,
            "modeled_count": modeled,
            "manual_actionable_count": actionable_count,
            "real_token_count": len({
                row["token_id"] for row in real_rows if row.get("token_id")
            }),
            "dynamic_slot_count": len(dynamic_rows),
            "unavailable_count": sum(row["availability"] == "unavailable" for row in target_rows),
            "coverage_status": (
                "dynamic"
                if not required
                else "supported"
                if supported >= required
                else "partial"
                if supported
                else "unavailable"
            ),
            "registry_complete": represented >= required if required else True,
            "real_market_complete": supported >= required if required else True,
            "model_complete": modeled >= required if required else True,
            "manual_actionable_complete": actionable_count >= required if required else True,
            "no_silent_omission": represented >= required if required else True,
            "source_evidence": family["source_evidence"],
        })
    expected_slots = sum(item["required_slot_count"] for item in coverage)

    def coverage_dimension(field: str, complete_field: str) -> dict[str, Any]:
        count = sum(item[field] for item in coverage)
        return {
            "expected_count": expected_slots,
            "covered_count": count,
            "ratio": count / expected_slots if expected_slots else 1.0,
            "complete": all(item[complete_field] for item in coverage),
        }

    coverage_dimensions = {
        "registry_coverage": coverage_dimension(
            "represented_slot_count", "registry_complete"
        ),
        "real_market_coverage": coverage_dimension(
            "supported_count", "real_market_complete"
        ),
        "model_coverage": coverage_dimension("modeled_count", "model_complete"),
        "manual_actionable_coverage": coverage_dimension(
            "manual_actionable_count", "manual_actionable_complete"
        ),
    }
    dynamic_inventory = dynamic_option_inventory(actual_rows)
    matrix_hash = digest(matrix)
    risks = []
    if not structural.get("available"):
        risks.append("缺少独立结构模型，禁止以同一交易场所价格自证公平概率")
    if max(
        (
            ensemble.get("independent_information_family_count") or 0
            for ensemble in ensembles.values()
        ),
        default=0,
    ) < 2:
        risks.append("独立信息族不足两个，所有候选仅观察")
    if model_status not in {"champion", "benchmark"}:
        risks.append("模型尚无合格时间外样本，registry状态为experimental")
    if any(item["status"] == "experimental" for item in calibrations.values()):
        risks.append("部分或全部市场样本不足，校准状态为experimental")
    if status != "scheduled":
        risks.append("比赛不是可用的赛前scheduled状态")
    if not actual_rows:
        risks.append("没有真实盘口快照，仅保留SKILL覆盖占位")
    if direct_probabilities:
        risks.append("输入中的direct market probabilities已忽略，不能绕过血缘与留一规则")
    return {
        "match_id": identity["id"],
        "title": identity["title"],
        "status": status,
        "kickoff_at": iso(parse_time(identity.get("kickoff_at"))),
        "data_as_of": max(
            (row["price_timestamp"] for row in matrix if row["price_timestamp"]),
            default=now.isoformat(),
        ),
        "top_recommendations": top_recommendations(matrix),
        "major_risks": risks,
        "ensemble": {
            "leave_one_venue_out": ensembles,
            "structural_score_model": {key: value for key, value in score.items() if key != "matrix"},
            "source_count": len(sources),
            "model_registry": {
                "model_id": model_id,
                "model_version": model_version,
                "status": model_status,
                "registered": registered_model is not None,
            },
            "double_count_guards": [
                "同lineage先合并再计权",
                "市场衍生来源折叠为同一information family",
                "计算某venue公平概率时排除该venue",
                "direct market probabilities不参与公平概率",
                "巨鲸仓位信号不进入概率ensemble",
            ],
            "whale_signal": {
                "used_in_probability": False,
                "reason_code": "MARKET_DERIVED_WHALE_DOUBLE_COUNT_GUARD",
            },
            "verified_context": {
                "available": bool(context_row),
                "facts": {
                    key: context_row.get(key)
                    for key in ("lineups", "injuries", "suspensions", "schedule", "home_away", "weather", "live_events")
                    if isinstance(context_row, dict) and context_row.get(key) is not None
                },
                "probability_source_count": sum(
                    row.get("bucket") == "verified_context" for row in sources
                ),
                "policy": "没有可验证概率映射的事实仅展示，不凭空量化",
            },
        },
        "coverage": coverage,
        "coverage_dimensions": coverage_dimensions,
        "dynamic_market_inventory": dynamic_inventory,
        "market_matrix": matrix,
        "integrity": {
            "outcome_count": len(matrix),
            # Backward-compatible field consumed by current cards. It now means
            # real canonical market coverage, never registry placeholder coverage.
            "coverage_complete": (
                coverage_dimensions["registry_coverage"]["complete"]
                and coverage_dimensions["real_market_coverage"]["complete"]
            ),
            **coverage_dimensions,
            "matrix_hash": matrix_hash,
        },
    }


def validate_report(report: dict[str, Any], families: list[dict[str, Any]]) -> None:
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("invalid report schema version")
    policy = report.get("execution_policy") or {}
    if policy.get("mode") != "manual_reference_only":
        raise ValueError("report is not manual-only")
    if policy.get("real_money_enabled") is not False or policy.get("non_executable") is not True:
        raise ValueError("real-money execution must stay frozen")
    expected = {family["id"] for family in families}
    for match in report.get("matches") or []:
        dimensions = match.get("coverage_dimensions") or {}
        if set(dimensions) != {
            "registry_coverage",
            "real_market_coverage",
            "model_coverage",
            "manual_actionable_coverage",
        }:
            raise ValueError(f"{match.get('match_id')}: missing four-dimensional coverage")
        if (
            match.get("integrity", {}).get("coverage_complete")
            and not dimensions["real_market_coverage"].get("complete")
        ):
            raise ValueError(f"{match.get('match_id')}: placeholder inflated completeness")
        covered = {row.get("market_type") for row in match.get("coverage") or []}
        if covered != expected:
            raise ValueError(f"{match.get('match_id')}: registry family omission")
        matrix = match.get("market_matrix") or []
        for family_id in expected:
            if not any(row.get("market_type") == family_id for row in matrix):
                raise ValueError(f"{match.get('match_id')}: no row for {family_id}")
        for row in matrix:
            missing = REQUIRED_OUTCOME_FIELDS - set(row)
            if missing:
                raise ValueError(f"{row.get('outcome_id')}: missing fields {sorted(missing)}")
            if row["availability"] == "unavailable" and not row["reason_for_not_buyable"]:
                raise ValueError(f"{row['outcome_id']}: unavailable without reason")
            if row["data_freshness"]["status"] == "stale" and row["manual_actionable"]:
                raise ValueError(f"{row['outcome_id']}: stale outcome is actionable")
            if row["receipt"].get("is_registry_placeholder"):
                if row["availability"] == "supported" or row["manual_actionable"]:
                    raise ValueError(f"{row['outcome_id']}: registry placeholder treated as real")
            if "LOW_LIQUIDITY" in row["reason_for_not_buyable"] and row["manual_actionable"]:
                raise ValueError(f"{row['outcome_id']}: low-liquidity outcome is actionable")
            if (row["edge"] is None or row["edge"] <= 0 or not row["manual_actionable"]) and row["manual_stake_reference"]["suggested_amount"] != 0:
                raise ValueError(f"{row['outcome_id']}: invalid non-zero manual stake")
            if not row["manual_stake_reference"]["not_for_executor"]:
                raise ValueError(f"{row['outcome_id']}: executable stake reference")
            if row["manual_stake_reference"].get("suggested_amount") != 0:
                raise ValueError(f"{row['outcome_id']}: producer calculated a real amount")
    forbidden = {"orders", "trade_intents", "place_order", "execute_order", "allow_real"}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if forbidden.intersection(value):
                raise ValueError(f"executor field found: {sorted(forbidden.intersection(value))}")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(report)
    claimed_hash = report.get("artifact_hash")
    copy = dict(report)
    copy["artifact_hash"] = ""
    if claimed_hash != digest(copy):
        raise ValueError("artifact hash mismatch")


def _all_events(
    daily_payload: dict[str, Any] | None,
    binance_payload: dict[str, Any] | None,
    sporttery_payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for payload in (daily_payload, binance_payload, sporttery_payload):
        for event in event_list(payload):
            identity = event_identity(event)
            team_key = tuple(sorted((
                match_key(identity.get("home")),
                match_key(identity.get("away")),
            )))
            key = (
                ("teams:" + "|".join(team_key), "")
                if all(team_key)
                else (normal(identity["id"]), normal(identity["title"]))
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(event)
    return result


def build_report(
    *,
    trade_day: date,
    daily_payload: dict[str, Any] | None,
    daily_meta: dict[str, Any],
    binance_payload: dict[str, Any] | None,
    binance_meta: dict[str, Any],
    sporttery_payload: dict[str, Any] | None,
    sporttery_meta: dict[str, Any],
    model_payload: dict[str, Any] | None,
    model_meta: dict[str, Any],
    context_payload: dict[str, Any] | None,
    context_meta: dict[str, Any],
    calibration_payload: dict[str, Any] | None,
    calibration_meta: dict[str, Any],
    snapshot_path: Path,
    manifest_hash: str,
    max_age: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    registry = load_registry()
    model_registry = load_model_registry()
    families = expanded_families(registry)
    calibrations = calibration_map(families, calibration_payload)
    matches = [
        build_match(
            event,
            daily_meta=daily_meta,
            binance_payload=binance_payload,
            binance_meta=binance_meta,
            sporttery_payload=sporttery_payload,
            sporttery_meta=sporttery_meta,
            model_payload=model_payload,
            context_payload=context_payload,
            calibrations=calibrations,
            families=families,
            model_registry=model_registry,
            now=now,
            max_age=max_age,
        )
        for event in _all_events(daily_payload, binance_payload, sporttery_payload)
    ]
    for match in matches:
        match["top_recommendations"] = top_recommendations(match["market_matrix"])
        match["integrity"]["matrix_hash"] = digest(match["market_matrix"])
    input_rows = [
        daily_meta, binance_meta, sporttery_meta, model_meta, context_meta, calibration_meta
    ]
    as_of_values = [
        parse_time(row.get("source_timestamp") or row.get("modified_at"))
        for row in input_rows
        if row.get("available")
    ]
    as_of = max((value for value in as_of_values if value), default=now)
    content_key = digest({
        "manifest_hash": manifest_hash,
        "registry_hash": registry_coverage_hash(registry),
        "release": RELEASE_VERSION,
        "stale_seconds": max_age,
    })
    report = {
        "schema_version": SCHEMA_VERSION,
        "report_id": f"{trade_day.isoformat()}-{content_key[7:23]}",
        "artifact_hash": "",
        "idempotency_key": content_key,
        "generated_at": now.isoformat(),
        "as_of": as_of.isoformat(),
        "release_version": RELEASE_VERSION,
        "model_version": "auditable-ensemble+registered-score-model/v2",
        "execution_policy": {
            "mode": "manual_reference_only",
            "non_executable": True,
            "real_money_enabled": False,
            "output_namespace": "prediction_reports",
            "forbidden_executor_fields": [
                "orders", "trade_intents", "place_order", "allow_real"
            ],
        },
        "registry": {
            "schema_version": registry["schema_version"],
            "coverage_hash": registry_coverage_hash(registry),
            "family_count": len(families),
            "family_ids": [family["id"] for family in families],
            "canonical_baseline_counts": registry_baseline_counts(registry),
            "audited_non_skill_categories": registry["audited_non_skill_categories"],
        },
        "model_registry": {
            "schema_version": model_registry["schema_version"],
            "models": [
                {
                    "model_id": row["model_id"],
                    "version": row["version"],
                    "target": row["target"],
                    "lineage": row["lineage"],
                    "status": row["status"],
                    "data_coverage": row["data_coverage"],
                }
                for row in model_registry["models"]
            ],
            "current_state": "experimental"
            if not any(row["status"] == "champion" for row in model_registry["models"])
            else "has_champion",
        },
        "input_snapshot": {
            "manifest_hash": manifest_hash,
            "path": str(snapshot_path),
            "inputs": input_rows,
        },
        "calibration_by_market_type": calibrations,
        "matches": matches,
        "integrity": {
            "match_count": len(matches),
            "outcome_count": sum(len(match["market_matrix"]) for match in matches),
            "coverage_complete": bool(matches) and all(
                match["integrity"]["coverage_complete"] for match in matches
            ),
            "registry_coverage": {
                "expected_count": sum(
                    match["integrity"]["registry_coverage"]["expected_count"]
                    for match in matches
                ),
                "covered_count": sum(
                    match["integrity"]["registry_coverage"]["covered_count"]
                    for match in matches
                ),
                "complete": bool(matches) and all(
                    match["integrity"]["registry_coverage"]["complete"]
                    for match in matches
                ),
            },
            "real_market_coverage": {
                "expected_count": sum(
                    match["integrity"]["real_market_coverage"]["expected_count"]
                    for match in matches
                ),
                "covered_count": sum(
                    match["integrity"]["real_market_coverage"]["covered_count"]
                    for match in matches
                ),
                "complete": bool(matches) and all(
                    match["integrity"]["real_market_coverage"]["complete"]
                    for match in matches
                ),
            },
            "model_coverage": {
                "expected_count": sum(
                    match["integrity"]["model_coverage"]["expected_count"]
                    for match in matches
                ),
                "covered_count": sum(
                    match["integrity"]["model_coverage"]["covered_count"]
                    for match in matches
                ),
                "complete": bool(matches) and all(
                    match["integrity"]["model_coverage"]["complete"]
                    for match in matches
                ),
            },
            "manual_actionable_coverage": {
                "expected_count": sum(
                    match["integrity"]["manual_actionable_coverage"]["expected_count"]
                    for match in matches
                ),
                "covered_count": sum(
                    match["integrity"]["manual_actionable_coverage"]["covered_count"]
                    for match in matches
                ),
                "complete": bool(matches) and all(
                    match["integrity"]["manual_actionable_coverage"]["complete"]
                    for match in matches
                ),
            },
            "matrix_hash": digest([
                match["integrity"]["matrix_hash"] for match in matches
            ]),
        },
    }
    report["artifact_hash"] = digest(report)
    validate_report(report, families)
    return report


def write_report(
    *,
    trade_day: date,
    report_dir: Path,
    inputs: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]],
    max_age: int,
    producer_receipt: dict[str, Any],
    now: datetime | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    if producer_receipt.get("producer") != "build_daily_prediction.py":
        raise ValueError("current_report may only be written by build_daily_prediction.py")
    output_dir = report_dir / "prediction_reports" / trade_day.isoformat()
    manifest = {
        "schema_version": "jc-prediction-input-snapshot/v1",
        "trade_day": trade_day.isoformat(),
        "producer_receipt": producer_receipt,
        "inputs": {role: metadata for role, (_, metadata) in inputs.items()},
        "payloads": {role: payload for role, (payload, _) in inputs.items()},
    }
    manifest_hash = digest(manifest)
    snapshot_path = output_dir / f"input_snapshot_{manifest_hash[7:23]}.json"
    if not snapshot_path.exists():
        atomic_write_json(snapshot_path, manifest)
    expected_idempotency = digest({
        "manifest_hash": manifest_hash,
        "registry_hash": registry_coverage_hash(),
        "release": RELEASE_VERSION,
        "stale_seconds": max_age,
    })
    current_path = output_dir / "current_report.json"
    if current_path.exists():
        try:
            current = json.loads(current_path.read_text(encoding="utf-8"))
            if current.get("idempotency_key") == expected_idempotency:
                validate_report(current, expanded_families())
                return current_path, current, True
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    report = build_report(
        trade_day=trade_day,
        daily_payload=inputs["polymarket"][0],
        daily_meta=inputs["polymarket"][1],
        binance_payload=inputs["binance"][0],
        binance_meta=inputs["binance"][1],
        sporttery_payload=inputs["sporttery"][0],
        sporttery_meta=inputs["sporttery"][1],
        model_payload=inputs["model"][0],
        model_meta=inputs["model"][1],
        context_payload=inputs["context"][0],
        context_meta=inputs["context"][1],
        calibration_payload=inputs["calibration"][0],
        calibration_meta=inputs["calibration"][1],
        snapshot_path=snapshot_path,
        manifest_hash=manifest_hash,
        max_age=max_age,
        now=now,
    )
    immutable_path = output_dir / f"report_{report['report_id']}.json"
    atomic_write_json(immutable_path, report)
    atomic_write_json(current_path, report)
    return immutable_path, report, False


def main() -> int:
    import sys

    print(
        "manual_prediction_report.py is a library-only renderer; "
        "use build_daily_prediction.py as the sole report producer.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
