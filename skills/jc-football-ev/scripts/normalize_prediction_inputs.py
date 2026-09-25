#!/usr/bin/env python3
"""Normalize read-only prediction inputs into one auditable schema."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from fetch_binance_prediction_markets import normalize_json as normalize_binance_json
from fetch_model_ratings import canonical_team
from fetch_sporttery_odds import normalize_json as normalize_sporttery_json


SCHEMA_VERSION = "jc-prediction-input/v1"
BUNDLE_SCHEMA_VERSION = "jc-prediction-input-bundle/v1"
ROLES = ("polymarket", "binance", "sporttery", "model", "context", "calibration")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else canonical(value).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def iso_time(value: Any, fallback: str) -> str:
    if value in (None, ""):
        return fallback
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            return fallback
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _teams(title: Any) -> tuple[str, str]:
    parts = re.split(
        r"\s+(?:vs\.?|v)\s+|\s+-\s+",
        str(title or ""),
        maxsplit=1,
        flags=re.I,
    )
    if len(parts) != 2:
        return "", ""
    return canonical_team(parts[0].strip()), canonical_team(parts[1].strip())


def _events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("results"), list):
        return [
            dict(row["event"])
            for row in payload["results"]
            if isinstance(row, dict) and isinstance(row.get("event"), dict)
        ]
    for key in ("events", "matches", "data", "rows"):
        value = payload.get(key)
        if isinstance(value, list):
            return [dict(row) for row in value if isinstance(row, dict)]
    return []


def _metadata(
    role: str,
    payload: dict[str, Any] | None,
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    meta = meta or {}
    payload = payload or {}
    source_timestamp = iso_time(
        payload.get("source_timestamp")
        or payload.get("fetched_at")
        or payload.get("generated_at")
        or meta.get("modified_at"),
        now,
    )
    raw_sha = (
        payload.get("raw_sha256")
        or meta.get("sha256")
        or (digest(payload) if payload else None)
    )
    return {
        "role": role,
        "source_timestamp": source_timestamp,
        "fetched_at": iso_time(payload.get("fetched_at") or meta.get("modified_at"), now),
        "upstream_version": (
            payload.get("upstream_version")
            or payload.get("source_commit")
            or payload.get("model_version")
            or "unknown"
        ),
        "raw_sha256": raw_sha,
        "source_path": meta.get("path"),
    }


def _missing(role: str, meta: dict[str, Any] | None, now: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "role": role,
        "status": "missing",
        "source": None,
        "source_timestamp": None,
        "fetched_at": now,
        "upstream_version": None,
        "raw_sha256": None,
        "lineage_id": None,
        "information_family": None,
        "uses_market_data": role in {"polymarket", "binance", "sporttery"},
        "events": [],
        "normalization_receipt": {
            "available": False,
            "source_path": (meta or {}).get("path"),
            "reason_code": "INPUT_MISSING",
        },
    }


def normalize_polymarket(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    details = _metadata("polymarket", payload, meta, now)
    events = []
    for raw in _events(payload):
        title = str(raw.get("title") or raw.get("name") or raw.get("question") or "")
        home, away = _teams(title)
        event = dict(raw)
        event.update({
            "event_id": str(
                raw.get("event_id") or raw.get("id") or raw.get("slug") or digest(title)[7:23]
            ),
            "title": title,
            "home": canonical_team(raw.get("home") or home),
            "away": canonical_team(raw.get("away") or away),
            "kickoff_at": raw.get("kickoff_at") or raw.get("startDate") or raw.get("start_time"),
        })
        events.append(event)
    return {
        "schema_version": SCHEMA_VERSION,
        "role": "polymarket",
        "status": "available" if events else "empty",
        "source": str(payload.get("source") or "polymarket_gamma_snapshot"),
        **{key: details[key] for key in (
            "source_timestamp", "fetched_at", "upstream_version", "raw_sha256"
        )},
        "lineage_id": "market:polymarket",
        "information_family": "market_consensus",
        "uses_market_data": True,
        "events": events,
        "normalization_receipt": {
            "available": True,
            "event_count": len(events),
            "source_path": details["source_path"],
        },
    }


def normalize_binance(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    if payload.get("schema_version") == SCHEMA_VERSION and payload.get("role") == "binance":
        result = dict(payload)
    else:
        topics = payload.get("marketTopics") if isinstance(payload.get("marketTopics"), list) else None
        if topics is None and isinstance(payload.get("events"), list):
            result = dict(payload)
            result.setdefault("schema_version", SCHEMA_VERSION)
            result.setdefault("role", "binance")
        else:
            result = normalize_binance_json(
                topics or [],
                fetched_at=_metadata("binance", payload, meta, now)["fetched_at"],
                raw_sha256=_metadata("binance", payload, meta, now)["raw_sha256"],
            )
    details = _metadata("binance", payload, meta, now)
    result.update({
        "status": "available" if result.get("events") else "empty",
        "source_timestamp": details["source_timestamp"],
        "fetched_at": details["fetched_at"],
        "upstream_version": result.get("upstream_version") or details["upstream_version"],
        "raw_sha256": result.get("raw_sha256") or details["raw_sha256"],
    })
    return result


def normalize_sporttery(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
    trade_day: date,
) -> dict[str, Any]:
    if payload.get("schema_version") == SCHEMA_VERSION and payload.get("role") == "sporttery":
        result = dict(payload)
    elif isinstance((payload.get("value") or {}).get("matchInfoList"), list):
        result = normalize_sporttery_json(
            payload,
            trade_day.isoformat(),
            "matchDate",
            fetched_at=_metadata("sporttery", payload, meta, now)["fetched_at"],
        )
    else:
        result = {
            "schema_version": SCHEMA_VERSION,
            "role": "sporttery",
            "source": str(payload.get("source") or "sporttery_normalized_input"),
            "events": _events(payload),
            "lineage_id": "market:sporttery",
            "information_family": "market_consensus",
            "uses_market_data": True,
        }
    details = _metadata("sporttery", payload, meta, now)
    result.update({
        "status": "available" if result.get("events") else "empty",
        "source_timestamp": details["source_timestamp"],
        "fetched_at": details["fetched_at"],
        "upstream_version": result.get("upstream_version") or details["upstream_version"],
        "raw_sha256": result.get("raw_sha256") or details["raw_sha256"],
    })
    return result


def _probabilities(row: dict[str, Any]) -> dict[str, float] | None:
    values = (
        row.get("p_home", row.get("p_a_win")),
        row.get("p_draw"),
        row.get("p_away", row.get("p_b_win")),
    )
    try:
        probabilities = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if any(value < 0 for value in probabilities) or sum(probabilities) <= 0:
        return None
    total = sum(probabilities)
    return dict(zip(("home", "draw", "away"), (value / total for value in probabilities)))


def normalize_model(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    if payload.get("schema_version") == SCHEMA_VERSION and payload.get("role") == "model":
        return dict(payload)
    details = _metadata("model", payload, meta, now)
    source_name = str(payload.get("source") or payload.get("model") or "independent_model")
    is_steodose = "steodose" in source_name.lower()
    lineage = str(
        payload.get("lineage_id")
        or ("structural:steodose_composite" if is_steodose else "structural:independent_model")
    )
    information_family = str(
        payload.get("information_family")
        or ("structural_ratings" if is_steodose else "structural_model")
    )
    source_uses_market = bool(
        payload.get("uses_market_data") or payload.get("uses_market_data_as_input")
    )
    events = []
    rows = _events(payload)
    if not rows and isinstance(payload.get("match_predictions"), list):
        rows = [dict(row) for row in payload["match_predictions"] if isinstance(row, dict)]
    for row in rows:
        title = str(row.get("title") or row.get("match") or "")
        home = canonical_team(row.get("home") or row.get("team_a") or "")
        away = canonical_team(row.get("away") or row.get("team_b") or "")
        if not title and home and away:
            title = f"{home} vs {away}"
        probabilities = _probabilities(row)
        model_id = str(
            row.get("model_id")
            or payload.get("model_id")
            or ("steodose_composite_1x2" if is_steodose else "unregistered_model")
        )
        model_version = str(
            row.get("model_version")
            or payload.get("model_version")
            or payload.get("upstream_version")
            or "unknown"
        )
        model_source = {
            "name": source_name,
            "model_id": model_id,
            "model_version": model_version,
            "probabilities": probabilities,
            "bucket": "structural",
            "lineage_id": str(row.get("lineage_id") or lineage),
            "information_family": str(row.get("information_family") or information_family),
            "uses_market_data": bool(row.get("uses_market_data", source_uses_market)),
            "reliability": row.get("reliability", 0.6),
            "confidence_intervals": row.get("confidence_intervals"),
            "provenance": {
                "source": source_name,
                "model_id": model_id,
                "model_version": model_version,
                "source_timestamp": details["source_timestamp"],
                "raw_sha256": details["raw_sha256"],
                "component_models": payload.get("component_models"),
            },
        }
        event = dict(row)
        event.update({
            "event_id": str(row.get("event_id") or row.get("match_id") or row.get("match_no") or digest(title)[7:23]),
            "title": title,
            "home": home,
            "away": away,
            "kickoff_at": row.get("kickoff_at") or row.get("date"),
            "probabilities": probabilities,
            "model_id": model_id,
            "model_version": model_version,
            "lineage_id": model_source["lineage_id"],
            "information_family": model_source["information_family"],
            "uses_market_data": model_source["uses_market_data"],
            "sources": [model_source] if probabilities else [],
        })
        events.append(event)
    return {
        "schema_version": SCHEMA_VERSION,
        "role": "model",
        "status": "available" if events else "empty",
        "source": source_name,
        **{key: details[key] for key in (
            "source_timestamp", "fetched_at", "upstream_version", "raw_sha256"
        )},
        "lineage_id": lineage,
        "information_family": information_family,
        "uses_market_data": source_uses_market,
        "events": events,
        "normalization_receipt": {
            "available": True,
            "event_count": len(events),
            "steodose_components_folded_to_one_lineage": is_steodose,
            "source_path": details["source_path"],
        },
    }


def normalize_context(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    details = _metadata("context", payload, meta, now)
    events = []
    for raw in _events(payload):
        row = dict(raw)
        title = str(row.get("title") or row.get("match") or "")
        home, away = _teams(title)
        row.setdefault("home", home)
        row.setdefault("away", away)
        row.setdefault("event_id", row.get("match_id") or digest(title)[7:23])
        raw_sources = row.get("sources") if isinstance(row.get("sources"), list) else []
        verified_sources = [
            dict(source)
            for source in raw_sources
            if isinstance(source, dict)
            and source.get("mapping_verified") is True
            and source.get("observed_at")
        ]
        for source in verified_sources:
            source["bucket"] = "verified_context"
            source["information_family"] = "verified_context"
            source.setdefault("lineage_id", "context:verified_facts")
        row["sources"] = verified_sources
        events.append(row)
    return {
        "schema_version": SCHEMA_VERSION,
        "role": "context",
        "status": "available" if events else "empty",
        "source": str(payload.get("source") or "prematch_context"),
        **{key: details[key] for key in (
            "source_timestamp", "fetched_at", "upstream_version", "raw_sha256"
        )},
        "lineage_id": "context:verified_facts",
        "information_family": "verified_context",
        "uses_market_data": False,
        "events": events,
        "normalization_receipt": {
            "available": True,
            "event_count": len(events),
            "unmapped_facts_do_not_modify_probabilities": True,
            "source_path": details["source_path"],
        },
    }


def normalize_calibration(
    payload: dict[str, Any],
    meta: dict[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    details = _metadata("calibration", payload, meta, now)
    result = dict(payload)
    result.update({
        "schema_version": payload.get("schema_version") or "jc-prediction-evaluation/v1",
        "role": "calibration",
        "status": "available",
        "source_timestamp": details["source_timestamp"],
        "fetched_at": details["fetched_at"],
        "upstream_version": details["upstream_version"],
        "raw_sha256": details["raw_sha256"],
    })
    return result


def normalize_inputs(
    raw_inputs: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]],
    trade_day: date,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_text = now_dt.isoformat()
    normalized: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        payload, meta = raw_inputs.get(role, (None, {"role": role, "available": False}))
        if not payload:
            normalized[role] = _missing(role, meta, now_text)
        elif role == "polymarket":
            normalized[role] = normalize_polymarket(payload, meta, now_text)
        elif role == "binance":
            normalized[role] = normalize_binance(payload, meta, now_text)
        elif role == "sporttery":
            normalized[role] = normalize_sporttery(payload, meta, now_text, trade_day)
        elif role == "model":
            normalized[role] = normalize_model(payload, meta, now_text)
        elif role == "context":
            normalized[role] = normalize_context(payload, meta, now_text)
        else:
            normalized[role] = normalize_calibration(payload, meta, now_text)
    bundle = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "trade_day": trade_day.isoformat(),
        "generated_at": now_text,
        "inputs": normalized,
        "integrity": {
            "available_roles": [
                role for role, payload in normalized.items()
                if payload.get("status") == "available"
            ],
            "missing_roles": [
                role for role, payload in normalized.items()
                if payload.get("status") in {"missing", "empty"}
            ],
            "all_inputs_have_raw_sha": all(
                payload.get("raw_sha256")
                for payload in normalized.values()
                if payload.get("status") == "available"
            ),
            "market_and_model_lineages_separated": True,
        },
    }
    bundle["bundle_hash"] = digest(bundle)
    return bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trade-date", required=True)
    parser.add_argument("--output", type=Path, required=True)
    for role in ROLES:
        parser.add_argument(f"--{role}-file", type=Path)
    args = parser.parse_args(argv)
    raw_inputs: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]] = {}
    for role in ROLES:
        path = getattr(args, f"{role}_file")
        if path is None or not path.exists():
            raw_inputs[role] = (None, {"role": role, "available": False, "path": str(path) if path else None})
            continue
        raw = path.read_bytes()
        raw_inputs[role] = (
            json.loads(raw.decode("utf-8")),
            {
                "role": role,
                "available": True,
                "path": str(path),
                "sha256": digest(raw),
                "modified_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
            },
        )
    bundle = normalize_inputs(raw_inputs, date.fromisoformat(args.trade_date))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output), "bundle_hash": bundle["bundle_hash"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
