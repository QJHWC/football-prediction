#!/usr/bin/env python3
"""Single prematch analysis and planning pipeline.

The module is intentionally offline-first.  It joins already captured market,
wallet and independent-model artifacts, then performs:

    scan -> normalize -> profile -> model -> score -> stake -> plan

Market price is used only as a breakeven/cost input.  It is never promoted to
an independent model probability or rewarded directly in ``signal_score``.
Missing model or market identity data therefore produces an observe-only row.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import devig_clv
import football_models
import staking_calc
from binance_common import classify_market, load_policy, md_table, skill_root, slug


PIPELINE_VERSION = "1.0.0"
SCORED_SCHEMA_VERSION = "jc-prematch-scored/v2"
PLAN_SCHEMA_VERSION = "jc-prematch-plan/v2"
DEFAULT_PLAN_TTL_SECONDS = 300
DEFAULT_EXPECTED_MARKET_FAMILIES = ("moneyline", "total", "btts")
ANCHOR_MAX_TICKETS = 2
ANCHOR_MAX_EXPOSURE_PCT = 0.35
SMART_CLASSES = {"smart_money"}

ALIASES = {
    "Côte d'Ivoire": ["civ", "cote ivoire", "ivory coast"],
    "Norway": ["nor", "norway"],
    "France": ["fra", "france"],
    "Sweden": ["swe", "sweden"],
    "Mexico": ["mex", "mexico"],
    "Ecuador": ["ecu", "ecuador"],
    "United States": ["usa", "us", "united states"],
    "Bosnia and Herzegovina": ["bih", "bosnia", "bosnia herzegovina"],
    "England": ["eng", "england"],
    "DR Congo": ["cdr", "congo", "dr congo"],
    "Belgium": ["bel", "belgium"],
    "Senegal": ["sen", "senegal"],
    "Morocco": ["mar", "morocco"],
}


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text).lower()
    return re.sub(r"\s+", " ", text).strip()


def aliases(name: str) -> list[str]:
    values = [name]
    values.extend(ALIASES.get(name, []))
    return sorted({normalize_text(value) for value in values if normalize_text(value)})


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def object_hash(value: Any) -> str:
    return _sha256_bytes(_canonical_json(value))


def file_hash(path: Path | None) -> str | None:
    if not path or not path.exists() or not path.is_file():
        return None
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def code_version() -> dict[str, Any]:
    paths = [
        Path(__file__),
        Path(football_models.__file__),
        Path(devig_clv.__file__),
        Path(staking_calc.__file__),
    ]
    manifest = [{"path": path.name, "sha256": file_hash(path)} for path in paths]
    return {
        "pipeline_version": PIPELINE_VERSION,
        "source_hash": object_hash(manifest),
        "git_commit": os.environ.get("GIT_COMMIT") or os.environ.get("SOURCE_VERSION"),
        "files": manifest,
    }


def config_version(policy: dict[str, Any]) -> str:
    return object_hash(policy)


def artifact_receipt(
    source: str,
    path: Path | None,
    *,
    called: bool,
    payload: dict[str, Any] | None = None,
    missing_reason: str | None = None,
) -> dict[str, Any]:
    available = bool(path and path.exists() and payload is not None)
    timestamp = None
    if payload:
        timestamp = payload.get("ts") or payload.get("fetched_at") or payload.get("generated_at")
    if timestamp is None and path and path.exists():
        try:
            timestamp = int(path.stat().st_mtime * 1000)
        except OSError:
            timestamp = None
    return {
        "source": source,
        "called": bool(called),
        "available": available,
        "path": str(path) if path else None,
        "sha256": file_hash(path),
        "source_timestamp": timestamp,
        "missing_reason": None if available else (missing_reason or ("artifact_unavailable" if called else "not_called")),
    }


def latest_file_path(directory: Path, prefix: str) -> Path | None:
    files = sorted(directory.glob(f"{prefix}*.json"))
    return files[-1] if files else None


def load_json(path: Path | None) -> dict[str, Any] | None:
    if not path or not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def latest_file(directory: Path, prefix: str) -> dict[str, Any] | None:
    return load_json(latest_file_path(directory, prefix))


def load_analysis(path: Path | None) -> dict[str, Any] | None:
    return load_json(path)


def load_football(path: Path | None) -> dict[str, float]:
    if not path or not path.exists():
        return {}
    mapping: dict[str, float] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            outcome = (row.get("outcome") or "").strip().lower()
            if outcome:
                mapping[outcome] = parse_float(row.get("score"), 0.5)
    return mapping


def load_winrate(path: Path | None) -> dict[str, float]:
    if not path or not path.exists():
        return {}
    value = load_json(path)
    if value is None:
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    else:
        raw = value
    if isinstance(raw, dict) and "wallets" in raw:
        raw = raw["wallets"]
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for wallet, multiplier in raw.items():
            out[str(wallet).lower()] = parse_float(multiplier, 1.0)
    elif isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            wallet = row.get("wallet") or row.get("address") or row.get("proxyWallet")
            multiplier = row.get("winrate_multiplier", row.get("multiplier"))
            if wallet and multiplier is not None:
                out[str(wallet).lower()] = parse_float(multiplier, 1.0)
    return out


def _holder_wallets(lean: dict[str, Any]) -> list[str]:
    wallets: list[str] = []
    for holder in lean.get("top_holders") or []:
        if isinstance(holder, str):
            wallets.append(holder.lower())
        elif isinstance(holder, dict):
            wallet = holder.get("proxyWallet") or holder.get("wallet") or holder.get("address")
            if wallet:
                wallets.append(str(wallet).lower())
    return wallets


def winrate_multiplier_for_outcome(
    analysis: dict[str, Any] | None,
    winrate_map: dict[str, float],
    outcome: str,
    market_title: str = "",
    cap: float = 0.15,
) -> float:
    if not analysis or not winrate_map:
        return 1.0
    outcome_l = normalize_text(outcome)
    for lean in _all_leans(analysis):
        if outcome_l and not _outcomes_match(outcome_l, normalize_text(str(lean.get("outcome", "")))):
            continue
        if market_title and not _market_titles_match(
            market_title, str(lean.get("market_title", ""))
        ):
            continue
        holders = lean.get("top_holders") or []
        if any(isinstance(holder, dict) and "winrate_multiplier" in holder for holder in holders):
            return 1.0
        multipliers = [winrate_map[wallet] for wallet in _holder_wallets(lean) if wallet in winrate_map]
        if not multipliers:
            return 1.0
        mean = sum(multipliers) / len(multipliers)
        return max(1.0 - cap, min(1.0 + cap, mean))
    return 1.0


def _match_titles_equal(left: str, right: str) -> bool:
    left_n, right_n = normalize_text(left), normalize_text(right)
    return bool(left_n and right_n and left_n == right_n)


def select_analysis(analysis: dict[str, Any] | None, match: str) -> dict[str, Any] | None:
    if not analysis:
        return None
    if isinstance(analysis.get("results"), list):
        for item in analysis["results"]:
            if not isinstance(item, dict):
                continue
            event = item.get("event") or {}
            title = str(event.get("title") or item.get("match") or "")
            if _match_titles_equal(title, match):
                return item
        return None
    event = analysis.get("event") or analysis
    title = str(event.get("title") or analysis.get("match") or "")
    if title and match and not _match_titles_equal(title, match):
        return None
    return analysis


def _all_leans(analysis: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not analysis:
        return []
    direct = analysis.get("leans")
    if isinstance(direct, list):
        return [lean for lean in direct if isinstance(lean, dict)]
    out: list[dict[str, Any]] = []
    for item in analysis.get("results") or []:
        if isinstance(item, dict):
            out.extend(lean for lean in item.get("leans") or [] if isinstance(lean, dict))
    return out


def _strip_parenthetical(value: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", normalize_text(value)).strip()


def _market_titles_match(left: str, right: str) -> bool:
    left_n, right_n = normalize_text(left), normalize_text(right)
    if not left_n or not right_n:
        return False
    return left_n == right_n or _strip_parenthetical(left) == _strip_parenthetical(right)


def _outcomes_match(left: str, right: str) -> bool:
    left_n, right_n = normalize_text(left), normalize_text(right)
    if not left_n or not right_n:
        return False
    if left_n == right_n:
        return True
    return left_n.endswith(" " + right_n) or right_n.endswith(" " + left_n)


def _known_smart_holder(lean: dict[str, Any]) -> bool:
    holders = lean.get("top_holders") or []
    if not holders:
        return parse_float(lean.get("smart_count"), -1.0) > 0 or "smart_count" not in lean
    return any(
        isinstance(holder, dict)
        and str(holder.get("profile_class") or "").strip().lower() in SMART_CLASSES
        for holder in holders
    )


def smart_money_evidence(
    analysis: dict[str, Any] | None,
    outcome: str,
    market_title: str = "",
    match_title: str = "",
) -> dict[str, Any]:
    selected = select_analysis(analysis, match_title) if match_title else analysis
    if not selected:
        return {"supported": False, "score": None, "reason": "analysis_unavailable", "lean": None}
    for lean in _all_leans(selected):
        if outcome and not _outcomes_match(outcome, str(lean.get("outcome", ""))):
            continue
        if market_title and not _market_titles_match(market_title, str(lean.get("market_title", ""))):
            # A side from another market must never leak into this candidate.
            continue
        smart = parse_float(lean.get("smart_money_usd"))
        opponent = parse_float(lean.get("opp_smart_money_usd"))
        if smart <= 0:
            return {"supported": False, "score": None, "reason": "smart_money_usd_zero", "lean": lean}
        if "smart_count" in lean and parse_float(lean.get("smart_count")) <= 0:
            return {"supported": False, "score": None, "reason": "smart_count_zero", "lean": lean}
        if not _known_smart_holder(lean):
            return {"supported": False, "score": None, "reason": "wallet_profile_unknown", "lean": lean}
        denominator = smart + max(0.0, opponent)
        score = 1.0 if denominator <= 0 else clamp(smart / denominator)
        return {
            "supported": True,
            "score": score,
            "reason": None,
            "lean": lean,
            "smart_money_usd": smart,
            "opp_smart_money_usd": opponent,
        }
    return {"supported": False, "score": None, "reason": "side_not_found", "lean": None}


def smart_money_side_score(
    analysis: dict[str, Any] | None,
    outcome: str,
    market_title: str = "",
    match_title: str = "",
) -> float | None:
    return smart_money_evidence(analysis, outcome, market_title, match_title).get("score")


def whale_side_score(whale_events: list[dict[str, Any]], outcome: str) -> float:
    outcome_l = normalize_text(outcome)
    best = 0.0
    for event in whale_events:
        if outcome_l and not _outcomes_match(outcome_l, str(event.get("outcome", ""))):
            continue
        if event.get("same_side_count"):
            best = max(best, 1.0)
        elif event.get("followable") and parse_float(event.get("delta_usd")) > 0:
            best = max(best, 0.6)
    return best


def binance_flag_scores(binance_events: list[dict[str, Any]], token: str) -> tuple[float, float]:
    price_score = volume_score = 0.0
    for event in binance_events:
        if str(event.get("token_id")) != token:
            continue
        reason_kinds = set(event.get("reason_kinds") or [])
        if "price" in reason_kinds:
            price_score = 1.0
        if "volume" in reason_kinds:
            volume_score = 1.0
        for reason in event.get("reasons", []):
            if str(reason).startswith("价格"):
                price_score = 1.0
            if str(reason).startswith("成交量"):
                volume_score = 1.0
    return price_score, volume_score


def grade_for(score: float, price: float, thresholds: dict[str, Any]) -> str:
    late = parse_float(thresholds.get("late_stage_price", 0.95), 0.95)
    if price >= late:
        return "X"
    if score >= parse_float(thresholds.get("A", 0.70), 0.70):
        return "A"
    if score >= parse_float(thresholds.get("B", 0.55), 0.55):
        return "B"
    if score >= parse_float(thresholds.get("C", 0.40), 0.40):
        return "C"
    return "D"


def _team_side(title: str, event: dict[str, Any]) -> str | None:
    title_n = normalize_text(title)
    if not title_n:
        return None
    if title_n == "draw" or title_n.startswith("draw "):
        return "draw"
    home, away = str(event.get("home") or ""), str(event.get("away") or "")
    if title_n in set(aliases(home)):
        return "home"
    if title_n in set(aliases(away)):
        return "away"
    return None


def side_key(outcome: dict[str, Any], event: dict[str, Any]) -> str:
    return _team_side(str(outcome.get("market_title", "")), event) or normalize_text(
        str(outcome.get("market_title", ""))
    )


def is_three_way_yes(outcome: dict[str, Any], event: dict[str, Any]) -> bool:
    if str(outcome.get("market_type") or "").lower() != "moneyline":
        return False
    if normalize_text(str(outcome.get("outcome", ""))) != "yes":
        return False
    classified = classify_market(
        str(outcome.get("topic_title", "")),
        str(outcome.get("topic_question", "")),
        str(outcome.get("market_title", "")),
        str(outcome.get("outcome", "")),
    )
    if classified != "moneyline":
        return False
    context = normalize_text(
        " ".join(str(outcome.get(key, "")) for key in ("topic_title", "topic_question", "market_title"))
    )
    blocked = (
        "halftime",
        "half time",
        "leading at halftime",
        "more markets",
        "spread",
        "corner",
        "o u",
        "under",
        "over",
        "both teams",
        "double chance",
        "to score",
    )
    if any(term in context for term in blocked):
        return False
    return _team_side(str(outcome.get("market_title", "")), event) in {"home", "away", "draw"}


def matching_lean(
    leans: list[dict[str, Any]],
    side: str,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    home, away = str(event.get("home", "")), str(event.get("away", ""))
    side_aliases = {
        "home": set(aliases(home)),
        "away": set(aliases(away)),
        "draw": {"draw"},
    }.get(side, {normalize_text(side)})
    best: dict[str, Any] | None = None
    best_score = -1.0
    for lean in leans:
        if normalize_text(str(lean.get("outcome", ""))) != "yes":
            continue
        title = normalize_text(str(lean.get("market_title", "")))
        if not any(alias and (title == alias or title.startswith(alias + " ")) for alias in side_aliases):
            continue
        score = parse_float(lean.get("lean_score"))
        if score > best_score:
            best_score, best = score, lean
    return best


def _parse_line(*texts: str) -> float | None:
    blob = " ".join(texts)
    match = re.search(r"(?<!\d)(\d+(?:\.\d+)?)(?!\d)", blob)
    return optional_float(match.group(1)) if match else None


def normalize_market_identity(
    outcome: dict[str, Any],
    event: dict[str, Any],
    source_timestamp: Any,
) -> dict[str, Any]:
    venue = str(outcome.get("venue") or "binance").lower()
    event_id = outcome.get("event_id") or outcome.get("marketTopicId")
    market_id = outcome.get("market_id") or outcome.get("marketId")
    token_id = outcome.get("token_id") or outcome.get("tokenId")
    semantic_type = str(
        outcome.get("semantic_market_type")
        or outcome.get("market_type")
        or classify_market(
            str(outcome.get("topic_title", "")),
            str(outcome.get("topic_question", "")),
            str(outcome.get("market_title", "")),
            str(outcome.get("outcome", "")),
        )
    ).lower()
    side = outcome.get("side")
    if not side:
        base_side = _team_side(str(outcome.get("market_title", "")), event)
        raw_outcome = normalize_text(str(outcome.get("outcome", "")))
        if base_side and raw_outcome == "no":
            side = f"not_{base_side}"
        elif base_side:
            side = base_side
        elif raw_outcome in {"over", "under", "yes", "no"}:
            side = raw_outcome
        elif " over" in " " + raw_outcome:
            side = "over"
        elif " under" in " " + raw_outcome:
            side = "under"
    period = outcome.get("period")
    settlement_scope = outcome.get("settlement_scope")
    semantic_confirmed = bool(outcome.get("semantic_confirmed"))
    if is_three_way_yes(outcome, event):
        semantic_confirmed = True
        period = period or "full_time"
        settlement_scope = settlement_scope or "regulation_time_result"
    line = outcome.get("line")
    if line in (None, "") and semantic_type in {"total", "spread"}:
        line = _parse_line(
            str(outcome.get("topic_question", "")),
            str(outcome.get("market_title", "")),
            str(outcome.get("outcome", "")),
        )
    required: dict[str, Any] = {
        "venue": venue,
        "event_id": event_id,
        "market_id": market_id,
        "token_id": token_id,
        "period": period,
        "settlement_scope": settlement_scope,
        "semantic_market_type": semantic_type,
        "side": side,
    }
    if semantic_type in {"total", "spread"}:
        required["line"] = line
    missing = [key for key, value in required.items() if value in (None, "")]
    return {
        **required,
        "line": line,
        "source_timestamp": outcome.get("source_timestamp") or source_timestamp,
        "semantic_confirmed": semantic_confirmed,
        "identity_status": "complete" if not missing and semantic_confirmed else "incomplete",
        "missing_fields": missing + ([] if semantic_confirmed else ["semantic_confirmation"]),
    }


def _prediction_match(
    model_payload: dict[str, Any] | None,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    if not model_payload:
        return None
    home_aliases, away_aliases = set(aliases(str(event.get("home", "")))), set(
        aliases(str(event.get("away", "")))
    )
    if not home_aliases or not away_aliases:
        return None
    for row in model_payload.get("match_predictions") or model_payload.get("matches") or []:
        if not isinstance(row, dict):
            continue
        team_a = normalize_text(str(row.get("team_a") or row.get("home") or ""))
        team_b = normalize_text(str(row.get("team_b") or row.get("away") or ""))
        if team_a in home_aliases and team_b in away_aliases:
            return {**row, "_orientation": "home_away"}
        if team_a in away_aliases and team_b in home_aliases:
            return {**row, "_orientation": "away_home"}
    return None


def _uncertainty(row: dict[str, Any] | None, *, reason: str | None = None) -> dict[str, Any]:
    row = row or {}
    stddev = optional_float(row.get("probability_stddev") or row.get("stddev"))
    interval = row.get("confidence_interval") or row.get("prediction_interval")
    reasons: list[str] = []
    if reason:
        reasons.append(reason)
    if stddev is None and interval is None:
        reasons.append("model_source_did_not_report_uncertainty")
    return {
        "probability_stddev": stddev,
        "confidence_interval": interval,
        "level": "quantified" if stddev is not None or interval is not None else "unquantified",
        "reasons": reasons,
    }


def build_model_context(
    model_payload: dict[str, Any] | None,
    event: dict[str, Any],
) -> dict[str, Any]:
    row = _prediction_match(model_payload, event)
    source = str((model_payload or {}).get("source") or "independent_model")
    receipt: dict[str, Any] = {
        "source": source,
        "called": model_payload is not None,
        "available": False,
        "independent_of_market_price": bool(
            (model_payload or {}).get("uses_market_data_as_input") is False
            or (model_payload or {}).get("independent_of")
        ),
        "method": (model_payload or {}).get("model"),
        "source_urls": (model_payload or {}).get("source_urls"),
        "source_timestamp": (model_payload or {}).get("fetched_at"),
        "missing_reason": None,
    }
    if not row:
        receipt["missing_reason"] = "match_prediction_not_found" if model_payload else "model_artifact_not_called"
        return {
            "available": False,
            "fair_1x2": {},
            "matrix": None,
            "receipt": receipt,
            "uncertainty": _uncertainty(None, reason=receipt["missing_reason"]),
        }

    orientation = row.get("_orientation")
    if "lam_home" in row or "home_lambda" in row:
        lam_home = optional_float(row.get("lam_home", row.get("home_lambda")))
        lam_away = optional_float(row.get("lam_away", row.get("away_lambda")))
        if lam_home and lam_away:
            matrix = football_models.score_matrix(lam_home, lam_away, model="dixon-coles", rho=-0.08)
            fair = football_models.one_x_two(matrix)
            receipt.update(
                {
                    "available": True,
                    "independent_of_market_price": True,
                    "method": "football_models.score_matrix(dixon-coles)",
                    "missing_reason": None,
                    "football_models": {"called": True, "available": True},
                }
            )
            return {
                "available": True,
                "fair_1x2": fair,
                "matrix": matrix,
                "receipt": receipt,
                "uncertainty": _uncertainty(row),
            }

    pa = optional_float(row.get("p_a_win", row.get("p_home")))
    pd = optional_float(row.get("p_draw"))
    pb = optional_float(row.get("p_b_win", row.get("p_away")))
    if pa is None or pd is None or pb is None or min(pa, pd, pb) < 0 or pa + pd + pb <= 0:
        receipt["missing_reason"] = "model_probabilities_missing"
        return {
            "available": False,
            "fair_1x2": {},
            "matrix": None,
            "receipt": receipt,
            "uncertainty": _uncertainty(row, reason=receipt["missing_reason"]),
        }
    probs = football_models.devig([pa, pd, pb])
    if orientation == "away_home":
        fair = {"home": probs[2], "draw": probs[1], "away": probs[0]}
    else:
        fair = {"home": probs[0], "draw": probs[1], "away": probs[2]}
    matrix = None
    football_receipt: dict[str, Any]
    try:
        fitted = football_models.lambdas_from_1x2_fit(fair["home"], fair["draw"], fair["away"])
        matrix = football_models.score_matrix(
            fitted["lam_home"],
            fitted["lam_away"],
            model="dixon-coles",
            rho=-0.08,
        )
        football_receipt = {
            "called": True,
            "available": True,
            "method": "lambdas_from_1x2_fit+dixon_coles",
            "fit_sse": fitted.get("fit_sse"),
        }
    except (ValueError, ArithmeticError):
        football_receipt = {
            "called": True,
            "available": False,
            "method": "lambdas_from_1x2_fit+dixon_coles",
            "missing_reason": "fit_failed",
        }
    receipt.update(
        {
            "available": True,
            "missing_reason": None,
            "method": receipt.get("method") or "independent_1x2_probabilities",
            "football_models": football_receipt,
        }
    )
    return {
        "available": True,
        "fair_1x2": fair,
        "matrix": matrix,
        "receipt": receipt,
        "uncertainty": _uncertainty(
            row,
            reason="specialty_probabilities_derived_from_1x2_fit" if matrix is not None else None,
        ),
    }


def _embedded_fair(
    outcome: dict[str, Any],
    lean: dict[str, Any] | None,
) -> tuple[float | None, dict[str, Any] | None, dict[str, Any] | None]:
    for key in ("fair_probability", "model_fair"):
        value = optional_float(outcome.get(key))
        source = str(
            outcome.get("fair_probability_source")
            or outcome.get("model_source")
            or ("embedded_independent_model" if value is not None else "")
        )
        if value is not None and 0 <= value <= 1 and "market" not in source.lower():
            receipt = {
                "source": source,
                "called": True,
                "available": True,
                "independent_of_market_price": True,
                "method": outcome.get("model_method"),
                "source_timestamp": outcome.get("model_timestamp"),
                "missing_reason": None,
            }
            return value, receipt, _uncertainty(outcome)
    if lean:
        value = optional_float(lean.get("model_fair"))
        if value is not None and 0 <= value <= 1:
            receipt = {
                "source": "analysis_model_anchor",
                "called": True,
                "available": True,
                "independent_of_market_price": True,
                "method": lean.get("anchor_flag"),
                "source_timestamp": lean.get("model_timestamp"),
                "missing_reason": None,
            }
            return value, receipt, _uncertainty(lean)
    return None, None, None


def fair_probability_for_outcome(
    outcome: dict[str, Any],
    event: dict[str, Any],
    model_context: dict[str, Any],
    lean: dict[str, Any] | None,
) -> tuple[float | None, dict[str, Any], dict[str, Any]]:
    embedded, embedded_receipt, embedded_uncertainty = _embedded_fair(outcome, lean)
    if embedded is not None and embedded_receipt and embedded_uncertainty:
        return embedded, embedded_receipt, embedded_uncertainty

    receipt = dict(model_context.get("receipt") or {})
    uncertainty = dict(model_context.get("uncertainty") or _uncertainty(None, reason="model_missing"))
    if not model_context.get("available"):
        return None, receipt, uncertainty
    market_type = str(outcome.get("market_type") or outcome.get("semantic_market_type") or "").lower()
    raw_outcome = normalize_text(str(outcome.get("outcome", "")))
    if market_type == "moneyline":
        side = _team_side(str(outcome.get("market_title", "")), event)
        fair = optional_float((model_context.get("fair_1x2") or {}).get(side or ""))
        if fair is not None and raw_outcome == "no":
            fair = 1.0 - fair
        if fair is not None:
            return clamp(fair), receipt, uncertainty
    matrix = model_context.get("matrix")
    if matrix is not None and market_type == "btts":
        probabilities = football_models.btts(matrix)
        side = "no" if raw_outcome == "no" or raw_outcome.endswith(" no") else "yes"
        return probabilities[side], receipt, uncertainty
    if matrix is not None and market_type == "total":
        line = _parse_line(
            str(outcome.get("topic_question", "")),
            str(outcome.get("market_title", "")),
            str(outcome.get("outcome", "")),
        )
        if line is not None:
            probabilities = football_models.over_under(matrix, line)
            if raw_outcome == "over" or raw_outcome.endswith(" over"):
                return probabilities["over"], receipt, uncertainty
            if raw_outcome == "under" or raw_outcome.endswith(" under"):
                return probabilities["under"], receipt, uncertainty
    receipt = dict(receipt)
    receipt["available"] = False
    receipt["missing_reason"] = "model_does_not_cover_market_side"
    uncertainty.setdefault("reasons", []).append("model_does_not_cover_market_side")
    return None, receipt, uncertainty


def _market_group_key(outcome: dict[str, Any]) -> str:
    market_id = outcome.get("market_id") or outcome.get("marketId")
    if market_id:
        return f"id:{market_id}"
    return "title:" + normalize_text(
        " ".join(
            str(outcome.get(key, ""))
            for key in ("topic_title", "topic_question", "market_title")
        )
    )


def market_novig_probabilities(outcomes: dict[str, dict[str, Any]]) -> dict[str, float]:
    groups: dict[str, list[tuple[str, float]]] = {}
    for token, outcome in outcomes.items():
        price = optional_float(outcome.get("price"))
        if price is None or not 0 < price < 1:
            continue
        groups.setdefault(_market_group_key(outcome), []).append((token, price))
    result: dict[str, float] = {}
    for rows in groups.values():
        if len(rows) < 2:
            continue
        try:
            probabilities = devig_clv.devig_multiplicative([1.0 / price for _, price in rows])["probs"]
        except (ValueError, ZeroDivisionError):
            continue
        for (token, _), probability in zip(rows, probabilities):
            result[token] = probability
    return result


def expected_market_families(policy: dict[str, Any]) -> list[str]:
    configured = policy.get("prematch_pipeline", {}).get("expected_market_families")
    if isinstance(configured, list) and configured:
        return [str(value) for value in configured]
    return list(DEFAULT_EXPECTED_MARKET_FAMILIES)


def build_completeness_receipt(
    match: str,
    snapshot: dict[str, Any] | None,
    policy: dict[str, Any],
) -> dict[str, Any]:
    expected = expected_market_families(policy)
    source = str((snapshot or {}).get("source") or "binance_snapshot")
    source_timestamp = (snapshot or {}).get("ts")
    outcomes = (snapshot or {}).get("outcomes") or {}
    buttons: list[dict[str, Any]] = []
    for token, raw in outcomes.items():
        if not isinstance(raw, dict):
            continue
        price = optional_float(raw.get("price"))
        liquidity = optional_float(raw.get("liquidity"))
        missing: list[str] = []
        if price is None or not 0 < price < 1:
            missing.append("live_price_missing")
        if liquidity is None:
            missing.append("liquidity_missing")
        market_type = str(
            raw.get("semantic_market_type")
            or raw.get("market_type")
            or classify_market(
                str(raw.get("topic_title", "")),
                str(raw.get("topic_question", "")),
                str(raw.get("market_title", "")),
                str(raw.get("outcome", "")),
            )
        ).lower()
        buttons.append(
            {
                "token_id": str(raw.get("token_id") or raw.get("tokenId") or token),
                "market_id": raw.get("market_id") or raw.get("marketId"),
                "market_family": market_type,
                "market_title": raw.get("market_title"),
                "outcome": raw.get("outcome"),
                "live_price": price,
                "liquidity": liquidity,
                "called": snapshot is not None,
                "available": not missing,
                "source": source,
                "source_timestamp": raw.get("source_timestamp") or source_timestamp,
                "missing_reason": None if not missing else ",".join(missing),
            }
        )
    families: list[dict[str, Any]] = []
    for family in expected:
        family_buttons = [button for button in buttons if button["market_family"] == family]
        missing_reasons: list[str] = []
        if snapshot is None:
            missing_reasons.append("market_snapshot_not_called")
        elif not family_buttons:
            missing_reasons.append("market_family_not_returned")
        missing_reasons.extend(
            str(button["missing_reason"])
            for button in family_buttons
            if not button["available"] and button.get("missing_reason")
        )
        families.append(
            {
                "market_family": family,
                "expected": True,
                "actual_button_count": len(family_buttons),
                "actual_buttons": family_buttons,
                "called": snapshot is not None,
                "available": bool(family_buttons),
                "all_buttons_priced": bool(family_buttons) and all(button["available"] for button in family_buttons),
                "source": source,
                "missing_reason": None if not missing_reasons else ",".join(sorted(set(missing_reasons))),
            }
        )
    complete = bool(families) and all(
        family["called"] and family["available"] and family["all_buttons_priced"] for family in families
    )
    return {
        "match": match,
        "expected_market_families": expected,
        "actual_button_count": len(buttons),
        "actual_buttons": buttons,
        "families": families,
        "called": snapshot is not None,
        "available": bool(buttons),
        "source": source,
        "source_timestamp": source_timestamp,
        "complete": complete,
        "analysis_status": "complete" if complete else "partial",
        "claim": "complete_analysis" if complete else "partial_analysis_do_not_claim_complete",
        "missing_reasons": sorted(
            {
                str(family["missing_reason"])
                for family in families
                if family.get("missing_reason")
            }
        ),
    }


def _find_button_receipt(receipt: dict[str, Any], token: str) -> dict[str, Any] | None:
    return next(
        (
            button
            for button in receipt.get("actual_buttons") or []
            if str(button.get("token_id")) == str(token)
        ),
        None,
    )


def _pricing_and_staking(
    fair_probability: float | None,
    price: float | None,
    outcome: dict[str, Any],
    policy: dict[str, Any],
    *,
    bankroll: float,
) -> dict[str, Any]:
    defaults = policy.get("quote_defaults", {})
    fee_bps = optional_float(outcome.get("fee_rate_bps"))
    slippage_bps = optional_float(outcome.get("slippage_bps"))
    fee_bps = fee_bps if fee_bps is not None else parse_float(defaults.get("fee_rate_bps", 200), 200)
    slippage_bps = (
        slippage_bps
        if slippage_bps is not None
        else parse_float(defaults.get("default_slippage_bps", 200), 200)
    )
    total_cost_rate = max(0.0, fee_bps + slippage_bps) / 10_000.0
    effective_breakeven = price * (1.0 + total_cost_rate) if price is not None else None
    result: dict[str, Any] = {
        "market_breakeven_probability": price,
        "breakeven": effective_breakeven,
        "gross_probability_edge": None,
        "net_probability_edge": None,
        "edge": None,
        "net_decimal_odds": None,
        "cost_assumptions": {
            "fee_rate_bps": fee_bps,
            "slippage_bps": slippage_bps,
            "total_cost_rate": total_cost_rate,
            "method": "effective_entry_price=live_price*(1+fee+slippage)",
        },
        "kelly": None,
    }
    if fair_probability is None or price is None:
        return result
    result["gross_probability_edge"] = fair_probability - price
    result["net_probability_edge"] = (
        fair_probability - effective_breakeven if effective_breakeven is not None else None
    )
    if effective_breakeven is None or not 0 < effective_breakeven < 1:
        return result
    decimal_odds = 1.0 / effective_breakeven
    cfg = policy.get("prematch_pipeline", {})
    fraction = parse_float(cfg.get("kelly_fraction", 0.25), 0.25)
    cap = parse_float(cfg.get("kelly_cap", 0.25), 0.25)
    kelly = staking_calc.single_bet(
        fair_probability,
        decimal_odds,
        bankroll=max(bankroll, 0.0),
        fraction=fraction,
        cap=cap,
    )
    result["edge"] = kelly["edge"]
    result["net_decimal_odds"] = decimal_odds
    result["kelly"] = kelly
    return result


def _score_components(
    *,
    fair_available: bool,
    whale_score: float,
    price_change: float,
    volume_change: float,
    football_logic: float,
    net_edge: float | None,
    policy: dict[str, Any],
) -> tuple[float, dict[str, float]]:
    weights = policy.get("signal_weights", {})
    edge_component = clamp(max(0.0, net_edge or 0.0) / 0.25)
    components = {
        "independent_model_available": 1.0 if fair_available else 0.0,
        "verified_whale_or_monitor": clamp(whale_score),
        "price_change_signal": clamp(price_change),
        "volume_change_signal": clamp(volume_change),
        "football_logic_signal": clamp(football_logic),
        "positive_net_edge": edge_component,
    }
    score = (
        parse_float(weights.get("market_prob", 0.25), 0.25) * components["independent_model_available"]
        + parse_float(weights.get("whale_same_side", 0.25), 0.25) * components["verified_whale_or_monitor"]
        + parse_float(weights.get("price_change", 0.15), 0.15) * components["price_change_signal"]
        + parse_float(weights.get("volume_change", 0.15), 0.15) * components["volume_change_signal"]
        + parse_float(weights.get("football_logic", 0.10), 0.10) * components["football_logic_signal"]
        + parse_float(weights.get("price_value", 0.10), 0.10) * components["positive_net_edge"]
    )
    return clamp(score), components


def score_match(
    match: str,
    snapshot: dict[str, Any],
    policy: dict[str, Any],
    *,
    analysis: dict[str, Any] | None = None,
    whale_snapshot: dict[str, Any] | None = None,
    model_payload: dict[str, Any] | None = None,
    football_default: float = 0.5,
    football_map: dict[str, float] | None = None,
    winrate_map: dict[str, float] | None = None,
    source_receipts: list[dict[str, Any]] | None = None,
    generated_at: int | None = None,
) -> dict[str, Any]:
    generated_at = generated_at or int(time.time() * 1000)
    selected_analysis = select_analysis(analysis, match)
    event = dict((selected_analysis or {}).get("event") or {})
    event.setdefault("title", match)
    outcomes = {
        str(token): dict(raw)
        for token, raw in (snapshot.get("outcomes") or {}).items()
        if isinstance(raw, dict)
    }
    for token, raw in outcomes.items():
        raw.setdefault("token_id", token)
    completeness = build_completeness_receipt(match, snapshot, policy)
    model_context = build_model_context(model_payload, event)
    no_vig = market_novig_probabilities(outcomes)
    football_map = football_map or {}
    winrate_map = winrate_map or {}
    whale_events = (whale_snapshot or {}).get("events") or []
    binance_events = snapshot.get("events") or []
    thresholds = policy.get("grade_thresholds", {})
    scored: list[dict[str, Any]] = []

    for token, outcome in outcomes.items():
        price = optional_float(outcome.get("price"))
        lean = None
        side = side_key(outcome, event)
        if side:
            lean = matching_lean(_all_leans(selected_analysis), side, event)
        if lean is None:
            for candidate in _all_leans(selected_analysis):
                if _market_titles_match(
                    str(outcome.get("market_title", "")),
                    str(candidate.get("market_title", "")),
                ) and _outcomes_match(
                    str(outcome.get("outcome", "")),
                    str(candidate.get("outcome", "")),
                ):
                    lean = candidate
                    break
        smart = smart_money_evidence(
            selected_analysis,
            str(outcome.get("outcome", "")),
            str(outcome.get("market_title", "")),
            match,
        )
        monitor_whale = whale_side_score(whale_events, str(outcome.get("outcome", "")))
        if smart["supported"]:
            whale = parse_float(smart.get("score"))
            whale_source = "smart_money"
        elif monitor_whale > 0:
            whale = monitor_whale
            whale_source = "monitor_whale"
        else:
            whale = 0.0
            whale_source = "none"
        winrate_mult = winrate_multiplier_for_outcome(
            selected_analysis,
            winrate_map,
            str(outcome.get("outcome", "")),
            str(outcome.get("market_title", "")),
        )
        if whale_source == "smart_money" and winrate_mult != 1.0:
            whale = clamp(whale * winrate_mult)
            whale_source += "+winrate"

        fair, model_receipt, uncertainty = fair_probability_for_outcome(
            outcome,
            event,
            model_context,
            lean,
        )
        pricing = _pricing_and_staking(fair, price, outcome, policy, bankroll=1.0)
        price_change, volume_change = binance_flag_scores(binance_events, token)
        football_logic = football_map.get(
            str(outcome.get("outcome", "")).lower(),
            football_default,
        )
        signal_score, components = _score_components(
            fair_available=fair is not None,
            whale_score=whale,
            price_change=price_change,
            volume_change=volume_change,
            football_logic=football_logic,
            net_edge=pricing.get("edge"),
            policy=policy,
        )
        grade = grade_for(signal_score, price or 0.0, thresholds)
        if fair is None and grade in {"A", "B"}:
            grade = "C"
        identity = normalize_market_identity(outcome, event, snapshot.get("ts"))
        button_receipt = _find_button_receipt(completeness, token)
        source_receipt = [
            {
                "source": str(snapshot.get("source") or "binance_snapshot"),
                "called": True,
                "available": button_receipt is not None and bool(button_receipt.get("available")),
                "source_timestamp": snapshot.get("ts"),
                "token_id": token,
                "missing_reason": (button_receipt or {}).get("missing_reason"),
                "role": "market_breakeven_only",
            },
            {
                **model_receipt,
                "role": "independent_fair_probability",
            },
            {
                "source": whale_source,
                "called": selected_analysis is not None or whale_snapshot is not None,
                "available": whale > 0,
                "smart_money_supported": bool(smart["supported"]),
                "missing_reason": None if whale > 0 else smart.get("reason"),
                "role": "auxiliary_signal_only",
            },
            {
                "source": "devig_clv.devig_multiplicative",
                "called": True,
                "available": token in no_vig,
                "market_no_vig_probability": no_vig.get(token),
                "missing_reason": None if token in no_vig else "complete_outcome_book_unavailable",
                "role": "market_information_not_model_fair",
            },
        ]
        row = {
            "match": match,
            "token_id": token,
            "topic_title": outcome.get("topic_title", ""),
            "topic_question": outcome.get("topic_question", ""),
            "market_title": outcome.get("market_title", ""),
            "outcome": outcome.get("outcome", ""),
            "market_type": outcome.get("market_type", ""),
            "semantic_market_type": identity["semantic_market_type"],
            "semantic_confirmed": identity["semantic_confirmed"],
            "market_identity": identity,
            "price": round(price, 6) if price is not None else None,
            # Backward-compatible alias only. It is not an independent model input.
            "market_prob": round(price, 6) if price is not None else None,
            "market_prob_role": "breakeven_market_information_not_model_probability",
            "market_no_vig_probability": no_vig.get(token),
            "fair_probability": round(fair, 6) if fair is not None else None,
            "breakeven": (
                round(parse_float(pricing.get("breakeven")), 6)
                if pricing.get("breakeven") is not None
                else None
            ),
            "market_breakeven_probability": (
                round(parse_float(pricing.get("market_breakeven_probability")), 6)
                if pricing.get("market_breakeven_probability") is not None
                else None
            ),
            "gross_probability_edge": (
                round(parse_float(pricing.get("gross_probability_edge")), 6)
                if pricing.get("gross_probability_edge") is not None
                else None
            ),
            "net_probability_edge": (
                round(parse_float(pricing.get("net_probability_edge")), 6)
                if pricing.get("net_probability_edge") is not None
                else None
            ),
            "edge": round(parse_float(pricing.get("edge")), 6) if pricing.get("edge") is not None else None,
            "net_decimal_odds": pricing.get("net_decimal_odds"),
            "uncertainty": uncertainty,
            "cost_assumptions": pricing["cost_assumptions"],
            "kelly": pricing.get("kelly"),
            "whale_same_side": round(whale, 4),
            "whale_source": whale_source,
            "smart_money_supported": bool(smart["supported"]),
            "smart_money_usd": smart.get("smart_money_usd") if smart["supported"] else 0.0,
            "smart_money_missing_reason": None if smart["supported"] else smart.get("reason"),
            "winrate_mult": round(winrate_mult, 3),
            "price_change": price_change,
            "volume_change": volume_change,
            "football_logic": round(clamp(football_logic), 3),
            # Retain the key, but its semantics are now positive net edge quality.
            "price_value": components["positive_net_edge"],
            "price_value_role": "positive_net_edge_score_not_inverse_market_price",
            "score_components": components,
            "signal_score": round(signal_score, 4),
            "grade": grade,
            "source_receipt": source_receipt,
            "completeness_button_receipt": button_receipt,
            "analysis_status": "model_ready" if fair is not None else "observe_model_missing",
        }
        scored.append(row)

    scored.sort(key=lambda row: row["signal_score"], reverse=True)
    receipts = list(source_receipts or [])
    receipts.append(model_context["receipt"])
    payload: dict[str, Any] = {
        "schema_version": SCORED_SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "match": match,
        "generated_at": generated_at,
        "code_version": code_version(),
        "config_version": config_version(policy),
        "source_receipts": receipts,
        "input_artifact_hash": object_hash(receipts),
        "completeness_receipt": completeness,
        "scored": scored,
    }
    payload["artifact_hash"] = object_hash(payload)
    payload["artifact_hash_scope"] = "canonical_json_without_artifact_hash"
    return payload


def round_unit(amount: float, unit: int = 5) -> int:
    if amount <= 0:
        return 0
    return max(unit, int(round(amount / unit) * unit))


def _floor_cents(amount: float) -> float:
    return math.floor(max(0.0, amount) * 100.0 + 1e-9) / 100.0


def price_cap(price: float) -> float:
    return round(min(0.95, price * 1.08), 3)


def take_profit(price: float) -> float:
    return round(min(0.97, price * 1.33), 3)


def stop_loss(price: float) -> float:
    return round(max(0.02, price * 0.80), 3)


def default_exit_plan(price: float) -> str:
    stop = round(max(0.01, price * 0.70), 3)
    tp1 = round(min(0.95, price * 1.40), 3)
    tp2 = round(min(0.95, price * 1.70), 3)
    return f"分批止盈：{tp1}/{tp2}；止损需连续确认且剧本失效：{stop}"


def no_buy_reason(grade: str, price: float) -> str:
    if grade == "X":
        return "临结算/盘口太贵（≥0.95），不追"
    if grade == "D":
        return "信号不足，方向/资金/模型未共振"
    if grade == "C":
        return "仅观察，等待独立模型、正净 edge 或信号确认"
    return ""


def apply_anchor_constraints(
    orders: list[dict[str, Any]],
    budget: float,
    max_tickets: int = ANCHOR_MAX_TICKETS,
    max_exposure_pct: float = ANCHOR_MAX_EXPOSURE_PCT,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if budget <= 0 or not orders:
        return list(orders), []
    exposure_cap = budget * max_exposure_pct
    counts: dict[tuple[str, str], int] = {}
    exposures: dict[tuple[str, str], float] = {}
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for order in orders:
        anchor = (str(order.get("match", "")), normalize_text(str(order.get("outcome", ""))))
        amount = parse_float(order.get("amount_usdt"))
        count = counts.get(anchor, 0)
        exposure = exposures.get(anchor, 0.0)
        reasons: list[str] = []
        if count >= max_tickets:
            reasons.append(f"同锚点已达 ≤{max_tickets} 张上限")
        if exposure + amount > exposure_cap + 1e-9:
            reasons.append(f"同锚点累计超过 {max_exposure_pct * 100:.0f}% 预算上限")
        if reasons:
            dropped.append(
                {
                    "match": order.get("match"),
                    "outcome": order.get("outcome", ""),
                    "market_type": order.get("market_type", ""),
                    "price": order.get("price"),
                    "grade": "D",
                    "reason": "锚点集中风险：" + "；".join(reasons),
                    "downgraded_from": order.get("grade"),
                    "downgraded_amount_usdt": amount,
                    "decision": "observe",
                }
            )
            continue
        kept.append(order)
        counts[anchor] = count + 1
        exposures[anchor] = exposure + amount
    return kept, dropped


def load_order_log(data_dir: Path) -> list[dict[str, Any]]:
    path = data_dir / "order_logs" / "orders.jsonl"
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def match_exposure(log: list[dict[str, Any]], match: str) -> float:
    return sum(
        parse_float(row.get("amount_usdt"))
        for row in log
        if row.get("match") == match and row.get("status") in {"placed", "filled", "open"}
    )


def is_active_moneyline_yes(row: dict[str, Any]) -> bool:
    if row.get("status") not in {"placed", "filled", "open"}:
        return False
    if str(row.get("market_type", "")).strip().lower() not in {"", "moneyline"}:
        return False
    outcome = normalize_text(str(row.get("outcome", "")))
    return outcome == "yes" or outcome.endswith(" yes")


def has_match_moneyline_yes(log: list[dict[str, Any]], match: str) -> bool:
    return any(row.get("match") == match and is_active_moneyline_yes(row) for row in log)


def _actual_signal_sources(row: dict[str, Any]) -> list[str]:
    sources: list[str] = []
    if row.get("fair_probability") is not None:
        sources.append("independent_model")
    if row.get("smart_money_supported"):
        sources.append("verified_smart_money")
    elif parse_float(row.get("whale_same_side")) > 0:
        sources.append("monitor_whale")
    if parse_float(row.get("price_change")) > 0:
        sources.append("price_change")
    if parse_float(row.get("volume_change")) > 0:
        sources.append("volume_change")
    if parse_float(row.get("football_logic")) not in {0.0, 0.5}:
        sources.append("football_logic")
    return sources


def _candidate_gate_reasons(
    row: dict[str, Any],
    *,
    allowed_grades: set[str],
    require_multi_signal: bool,
) -> list[str]:
    reasons: list[str] = []
    fair = optional_float(row.get("fair_probability"))
    edge = optional_float(row.get("edge"))
    price = optional_float(row.get("price"))
    if fair is None:
        reasons.append("独立模型数据缺失，fail-closed 观察")
    if price is None or not 0 < price < 1:
        reasons.append("实时价格缺失或无效")
    if edge is None or edge <= 0:
        reasons.append("净 edge≤0，不下注")
    if str(row.get("grade")) not in allowed_grades:
        reasons.append(f"signal grade {row.get('grade')} 不满足 {sorted(allowed_grades)}")
    identity = row.get("market_identity") or {}
    if identity.get("identity_status") != "complete":
        reasons.append("venue-safe 市场身份不完整")
    button = row.get("completeness_button_receipt")
    if not button or not button.get("available"):
        reasons.append("该按钮的实时价/流动性 receipt 不完整")
    if require_multi_signal and len(_actual_signal_sources(row)) < 2:
        reasons.append("自动模式缺少第二个非价格确认信号")
    return reasons


def _strategy_script(row: dict[str, Any]) -> str:
    if row.get("strategy_script"):
        return str(row["strategy_script"])
    smart = (
        "；有已画像聪明钱同向辅助"
        if row.get("smart_money_supported")
        else "；无可验证聪明钱支持"
    )
    return "独立足球模型公允概率高于含成本盈亏平衡概率" + smart


def _dedupe_receipts(receipts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        key = object_hash(receipt)
        if key in seen:
            continue
        seen.add(key)
        out.append(receipt)
    return out


def _collect_completeness(scored_payload: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    direct = scored_payload.get("completeness_receipt")
    if isinstance(direct, dict):
        receipts.append(direct)
    for receipt in scored_payload.get("completeness_receipts") or []:
        if isinstance(receipt, dict):
            receipts.append(receipt)
    for row in rows:
        receipt = row.get("completeness_receipt")
        if isinstance(receipt, dict):
            receipts.append(receipt)
    return _dedupe_receipts(receipts)


def build_trade_plan(
    scored: dict[str, Any] | list[dict[str, Any]],
    *,
    match: str,
    mode: str,
    budget_usdt: float,
    policy: dict[str, Any],
    data_dir: Path | None = None,
    generated_at: int | None = None,
    ttl_seconds: int | None = None,
    source: str = "prematch_pipeline.py",
    max_order_usdt: float | None = None,
    max_orders: int | None = None,
) -> dict[str, Any]:
    generated_at = generated_at or int(time.time() * 1000)
    cfg = policy.get("prematch_pipeline", {})
    ttl = int(ttl_seconds or cfg.get("plan_ttl_seconds", DEFAULT_PLAN_TTL_SECONDS))
    expires_at = generated_at + max(1, ttl) * 1000
    scored_payload = scored if isinstance(scored, dict) else {"scored": scored}
    rows = [dict(row) for row in scored_payload.get("scored", []) if isinstance(row, dict)]
    rows.sort(key=lambda row: parse_float(row.get("signal_score")), reverse=True)
    strategy_seed = {
        "match": match,
        "mode": mode,
        "generated_at": generated_at,
        "config_version": scored_payload.get("config_version") or config_version(policy),
        "input_artifact_hash": scored_payload.get("artifact_hash") or object_hash(rows),
    }
    strategy_instance_id = "prematch:" + object_hash(strategy_seed).split(":", 1)[1][:24]
    guard = policy.get("auto_guard", {})
    if max_order_usdt is None and mode == "auto_guarded":
        max_order_usdt = parse_float(guard.get("max_order_usdt", 20), 20)
    if max_orders is None and mode == "auto_guarded":
        max_orders = int(policy.get("executor", {}).get("max_orders_per_cycle", 2) or 2)
    allowed_grades = {"A"} if mode == "auto_guarded" else {"A", "B"}
    require_multi = mode == "auto_guarded" and bool(guard.get("require_multi_signal_confirmation", True))
    max_match_exposure = parse_float(guard.get("max_match_exposure_usdt", budget_usdt), budget_usdt)
    max_strategy_budget = parse_float(cfg.get("max_strategy_budget_usdt", budget_usdt), budget_usdt)
    strategy_cap = min(max(0.0, budget_usdt), max(0.0, max_strategy_budget))
    min_order = parse_float(cfg.get("min_order_usdt", 2), 2)
    kelly_fraction = parse_float(cfg.get("kelly_fraction", 0.25), 0.25)
    kelly_cap = parse_float(cfg.get("kelly_cap", 0.25), 0.25)
    log = load_order_log(data_dir) if data_dir else []
    orders: list[dict[str, Any]] = []
    no_buy: list[dict[str, Any]] = []
    strategy_used = 0.0
    planned_by_match: dict[str, float] = {}
    seen_moneyline_matches: set[str] = set()

    for row in rows:
        row_match = str(row.get("match") or match)
        reasons = _candidate_gate_reasons(
            row,
            allowed_grades=allowed_grades,
            require_multi_signal=require_multi,
        )
        if (
            mode == "auto_guarded"
            and str(row.get("market_type", "")).lower() == "moneyline"
            and (
                has_match_moneyline_yes(log, row_match)
                or row_match in seen_moneyline_matches
            )
        ):
            reasons.append("同场已有/已规划互斥 moneyline Yes")
        fair = optional_float(row.get("fair_probability"))
        price = optional_float(row.get("price"))
        effective_breakeven = optional_float(row.get("breakeven"))
        if fair is not None and price is not None and effective_breakeven is None:
            repriced = _pricing_and_staking(fair, price, row, policy, bankroll=budget_usdt)
            effective_breakeven = optional_float(repriced.get("breakeven"))
            row.update(
                {
                    "breakeven": effective_breakeven,
                    "edge": repriced.get("edge"),
                    "net_decimal_odds": repriced.get("net_decimal_odds"),
                    "cost_assumptions": repriced.get("cost_assumptions"),
                }
            )
            if optional_float(row.get("edge")) is None or parse_float(row.get("edge")) <= 0:
                reasons.append("净 edge≤0，不下注")
        if reasons:
            row["decision"] = "observe"
            row["decision_reasons"] = sorted(set(reasons))
            no_buy.append(
                {
                    "match": row_match,
                    "token_id": row.get("token_id"),
                    "outcome": row.get("outcome", ""),
                    "market_type": row.get("market_type", ""),
                    "price": row.get("price"),
                    "grade": row.get("grade", "D"),
                    "reason": "；".join(sorted(set(reasons))),
                    "decision": "observe",
                    "fair_probability": row.get("fair_probability"),
                    "breakeven": row.get("breakeven"),
                    "edge": row.get("edge"),
                    "market_identity": row.get("market_identity"),
                }
            )
            continue

        assert fair is not None and effective_breakeven is not None
        decimal_odds = 1.0 / effective_breakeven
        stake = staking_calc.single_bet(
            fair,
            decimal_odds,
            bankroll=budget_usdt,
            fraction=kelly_fraction,
            cap=kelly_cap,
        )
        if not stake["positive_edge"] or stake["stake"] <= 0:
            reason = "Quarter Kelly 计算为 0，观察"
            row["decision"] = "observe"
            row["decision_reasons"] = [reason]
            no_buy.append(
                {
                    "match": row_match,
                    "token_id": row.get("token_id"),
                    "outcome": row.get("outcome", ""),
                    "market_type": row.get("market_type", ""),
                    "price": row.get("price"),
                    "grade": row.get("grade", "D"),
                    "reason": reason,
                    "decision": "observe",
                    "fair_probability": fair,
                    "breakeven": effective_breakeven,
                    "edge": stake["edge"],
                    "market_identity": row.get("market_identity"),
                }
            )
            continue

        existing = match_exposure(log, row_match)
        planned = planned_by_match.get(row_match, 0.0)
        caps = {
            "quarter_kelly_usdt": parse_float(stake["stake"]),
            "signal_score_cap_usdt": budget_usdt * clamp(parse_float(row.get("signal_score"))),
            "single_order_cap_usdt": max_order_usdt if max_order_usdt is not None else budget_usdt,
            "single_match_remaining_usdt": max(0.0, max_match_exposure - existing - planned),
            "single_strategy_remaining_usdt": max(0.0, strategy_cap - strategy_used),
            "total_budget_remaining_usdt": max(0.0, budget_usdt - strategy_used),
        }
        amount = _floor_cents(min(caps.values()))
        if amount < min_order:
            reason = f"所有上限取最小后 {amount:.2f}U < 最小计划额 {min_order:.2f}U"
            row["decision"] = "observe"
            row["decision_reasons"] = [reason]
            no_buy.append(
                {
                    "match": row_match,
                    "token_id": row.get("token_id"),
                    "outcome": row.get("outcome", ""),
                    "market_type": row.get("market_type", ""),
                    "price": row.get("price"),
                    "grade": row.get("grade", "D"),
                    "reason": reason,
                    "decision": "observe",
                    "fair_probability": fair,
                    "breakeven": effective_breakeven,
                    "edge": stake["edge"],
                    "stake_caps": caps,
                    "market_identity": row.get("market_identity"),
                }
            )
            continue
        identity = dict(row["market_identity"])
        signal_sources = _actual_signal_sources(row)
        order = {
            **row,
            "match": row_match,
            "venue": identity.get("venue"),
            "event_id": identity.get("event_id"),
            "market_id": identity.get("market_id"),
            "token_id": identity.get("token_id") or row.get("token_id"),
            "period": identity.get("period"),
            "settlement_scope": identity.get("settlement_scope"),
            "side": identity.get("side"),
            "line": identity.get("line"),
            "amount_usdt": amount,
            "bucket": "main" if row.get("grade") == "A" else "attack",
            "price_cap": price_cap(parse_float(row.get("price"))),
            "take_profit": take_profit(parse_float(row.get("price"))),
            "stop_loss": stop_loss(parse_float(row.get("price"))),
            "slippage_bps": int(
                parse_float(
                    (row.get("cost_assumptions") or {}).get(
                        "slippage_bps",
                        policy.get("quote_defaults", {}).get("default_slippage_bps", 200),
                    )
                )
            ),
            "quarter_kelly": stake,
            "stake_caps": caps,
            "strategy_instance_id": strategy_instance_id,
            "generated_at": generated_at,
            "expires_at": expires_at,
            "decision": "bet",
            "strategy_script": _strategy_script(row),
            "exit_plan": row.get("exit_plan") or default_exit_plan(parse_float(row.get("price"))),
            "allow_mechanical_stop": bool(row.get("allow_mechanical_stop", True)),
            "signal_sources": signal_sources,
            "source": "prematch_pipeline.py",
        }
        row["decision"] = "bet"
        row["decision_reasons"] = []
        orders.append(order)
        strategy_used += amount
        planned_by_match[row_match] = planned + amount
        if str(row.get("market_type", "")).lower() == "moneyline":
            seen_moneyline_matches.add(row_match)
        if max_orders is not None and len(orders) >= max_orders:
            break

    planned_tokens = {str(order.get("token_id")) for order in orders}
    considered_tokens = {
        str(entry.get("token_id"))
        for entry in no_buy
        if entry.get("token_id") is not None
    } | planned_tokens
    for row in rows:
        token = str(row.get("token_id"))
        if token in considered_tokens:
            continue
        reason = "达到每周期计划数量上限" if max_orders is not None else no_buy_reason(
            str(row.get("grade", "D")),
            parse_float(row.get("price")),
        )
        no_buy.append(
            {
                "match": row.get("match") or match,
                "token_id": row.get("token_id"),
                "outcome": row.get("outcome", ""),
                "market_type": row.get("market_type", ""),
                "price": row.get("price"),
                "grade": row.get("grade", "D"),
                "reason": reason or "未进入计划",
                "decision": "observe",
                "fair_probability": row.get("fair_probability"),
                "breakeven": row.get("breakeven"),
                "edge": row.get("edge"),
                "market_identity": row.get("market_identity"),
            }
        )

    orders, anchor_drops = apply_anchor_constraints(orders, budget_usdt)
    no_buy.extend(anchor_drops)
    allocated = sum(parse_float(order.get("amount_usdt")) for order in orders)
    completeness = _collect_completeness(scored_payload, rows)
    all_complete = bool(completeness) and all(receipt.get("complete") for receipt in completeness)
    source_receipts = _dedupe_receipts(
        list(scored_payload.get("source_receipts") or [])
        + [
            receipt
            for row in rows
            for receipt in (row.get("source_receipt") or [])
            if isinstance(receipt, dict)
        ]
    )
    plan: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "match": match,
        "mode": mode,
        "generated_at": generated_at,
        "expires_at": expires_at,
        "strategy_instance_id": strategy_instance_id,
        "budget_usdt": budget_usdt,
        "allocated_usdt": round(allocated, 2),
        "source": source,
        "pipeline_source": "prematch_pipeline.py",
        "code_version": scored_payload.get("code_version") or code_version(),
        "config_version": scored_payload.get("config_version") or config_version(policy),
        "input_artifact_hash": scored_payload.get("artifact_hash") or object_hash(rows),
        "source_receipts": source_receipts,
        "completeness_receipts": completeness,
        "analysis_status": "complete" if all_complete else "partial",
        "analysis_claim": "complete_analysis" if all_complete else "partial_analysis_do_not_claim_complete",
        "risk_method": {
            "staking": "Quarter Kelly via staking_calc.single_bet",
            "kelly_fraction": kelly_fraction,
            "kelly_cap": kelly_cap,
            "positive_net_edge_required": True,
            "caps": [
                "quarter_kelly",
                "signal_score",
                "single_order",
                "single_match",
                "single_strategy",
                "total_budget",
            ],
        },
        "anchor_constraints": {
            "max_tickets_per_outcome": ANCHOR_MAX_TICKETS,
            "max_exposure_pct": ANCHOR_MAX_EXPOSURE_PCT,
            "dropped_count": len(anchor_drops),
        },
        "orders": orders,
        "no_buy": no_buy,
        "candidates": rows,
        "evaluations": rows,
        "evaluation_ledger": {
            "schema_version": "jc-prematch-performance-ledger/v1",
            "schema_path": "schemas/prematch_performance_ledger.schema.json",
            "default_path": "data/evaluation/prematch_performance.jsonl",
        },
    }
    plan["artifact_hash"] = object_hash(plan)
    plan["artifact_hash_scope"] = "canonical_json_without_artifact_hash"
    return plan


def allocate(
    scored: list[dict[str, Any]],
    budget: float,
    max_order: float | None,
) -> list[dict[str, Any]]:
    policy_path = skill_root() / "templates" / "auto_trade_policy.yaml"
    policy = load_policy(policy_path)
    plan = build_trade_plan(
        scored,
        match=str(scored[0].get("match", "")) if scored else "",
        mode="confirm",
        budget_usdt=budget,
        policy=policy,
        max_order_usdt=max_order,
    )
    return plan["orders"]


def render_order_block(order: dict[str, Any]) -> str:
    smart = "已验证" if order.get("smart_money_supported") else "无可验证支持"
    return "\n".join(
        [
            f"比赛：{order.get('match', '')}",
            f"玩法：{order.get('market_type', '')}",
            f"盘口：{order.get('market_title', '')}",
            f"选项：{order.get('outcome', '')}",
            f"当前价格：{order.get('price')}",
            f"独立公允概率：{order.get('fair_probability')}",
            f"含成本盈亏平衡：{order.get('breakeven')}",
            f"净 edge：{order.get('edge')}",
            f"聪明钱：{smart}",
            f"推荐动作：Quarter Kelly（grade {order.get('grade')}, score {order.get('signal_score')}）",
            f"建议金额：{order.get('amount_usdt')}U",
            f"策略实例：{order.get('strategy_instance_id')}",
            f"有效期：{order.get('expires_at')}",
            f"止盈/减仓条件：价格到 {order.get('take_profit')} 减半；追价上限 {order.get('price_cap')}",
            f"止损：价格跌破 {order.get('stop_loss')} 或模型/剧本失效",
        ]
    )


def render_plan_markdown(plan: dict[str, Any]) -> str:
    lines = [
        f"# 交易计划：{plan['match']}",
        "",
        f"- 模式：{plan['mode']}",
        f"- 预算：{plan['budget_usdt']}U，已分配：{plan['allocated_usdt']}U",
        f"- 分析状态：{plan['analysis_status']}（{plan['analysis_claim']}）",
        f"- 计划 hash：{plan['artifact_hash']}",
        f"- strategy_instance_id：{plan['strategy_instance_id']}",
        f"- expires_at：{plan['expires_at']}",
        "",
        "## 推荐下单",
    ]
    if plan["orders"]:
        for order in plan["orders"]:
            lines.extend(["", "```text", render_order_block(order), "```"])
    else:
        lines.append("\n无满足独立模型 + 正净 edge + Quarter Kelly 门槛的选项，本场观望。")
    lines.extend(["", "## 不买清单"])
    if plan["no_buy"]:
        for row in plan["no_buy"]:
            lines.append(
                f"- {row.get('outcome')}（{row.get('market_type')}, price {row.get('price')}, "
                f"grade {row.get('grade')}）：{row.get('reason')}"
            )
    else:
        lines.append("- 无。")
    lines.extend(["", "## 市场完整性 receipt"])
    if plan["completeness_receipts"]:
        for receipt in plan["completeness_receipts"]:
            lines.append(
                f"- {receipt.get('match')}: {receipt.get('analysis_status')}，"
                f"按钮 {receipt.get('actual_button_count')}，缺失={receipt.get('missing_reasons') or '无'}"
            )
    else:
        lines.append("- 未获得逐项市场 receipt，不得宣称完整分析。")
    return "\n".join(lines)


def _append_performance_ledger(plan: dict[str, Any], ledger_path: Path | None) -> None:
    if ledger_path is None:
        return
    try:
        from prematch_performance_ledger import append_plan_predictions

        append_plan_predictions(plan, ledger_path)
    except (OSError, ValueError, ImportError) as exc:
        print(f"prematch ledger warning: {exc}")


def write_plan_artifacts(
    plan: dict[str, Any],
    report_dir: Path,
    *,
    auto: bool = False,
    ledger_path: Path | None = None,
) -> tuple[Path, Path]:
    plans_dir = report_dir / "trade_plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    latest = plans_dir / "latest.json"
    latest.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    prefix = "auto" if auto else slug(str(plan.get("match", "")))
    timestamped = plans_dir / f"{prefix}_{plan['generated_at']}.json"
    timestamped.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path = plans_dir / f"{slug(str(plan.get('match', '')))}.md"
    report_path.write_text(render_plan_markdown(plan), encoding="utf-8")
    _append_performance_ledger(plan, ledger_path)
    return latest, report_path


def latest_json_files(root: Path, limit: int = 4) -> list[Path]:
    return sorted(root.glob("daily_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:limit]


def load_events(data_dir: Path, max_age_hours: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    now = datetime.now(timezone.utc)
    for path in latest_json_files(data_dir / "polymarket_events"):
        payload = load_json(path)
        if not payload:
            continue
        for item in payload.get("results", []) or []:
            if not isinstance(item, dict):
                continue
            event = item.get("event", {})
            slug_value = str(event.get("slug") or "")
            if not slug_value or slug_value in seen:
                continue
            start = event.get("start_time") or event.get("startTime") or ""
            if start:
                try:
                    dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    if (now - dt).total_seconds() / 3600.0 > max_age_hours:
                        continue
                except ValueError:
                    pass
            copied = dict(item)
            copied["_daily_file"] = path.name
            copied["_daily_path"] = str(path)
            out.append(copied)
            seen.add(slug_value)
    return out


def latest_binance_snapshot_path(data_dir: Path, match_title: str) -> Path | None:
    return latest_file_path(data_dir / "signal_snapshots" / slug(match_title), "binance_")


def latest_binance_snapshot(data_dir: Path, match_title: str) -> dict[str, Any] | None:
    return load_json(latest_binance_snapshot_path(data_dir, match_title))


def latest_model_path(data_dir: Path) -> Path | None:
    root = data_dir / "model_snapshots"
    files = sorted(root.glob("*.json"))
    return files[-1] if files else None


def candidate_score(outcome: dict[str, Any], lean: dict[str, Any] | None) -> float:
    """Compatibility helper using evidence only, never inverse market price."""
    model_available = 1.0 if outcome.get("fair_probability") is not None else 0.0
    smart = 0.0
    if lean and parse_float(lean.get("smart_money_usd")) > 0 and _known_smart_holder(lean):
        smart = clamp(parse_float(lean.get("smart_money_usd")) / 100_000.0)
    edge_score = clamp(max(0.0, parse_float(outcome.get("edge"))) / 0.25)
    return round(0.45 * model_available + 0.30 * edge_score + 0.25 * smart, 4)


def build_candidates(
    events: list[dict[str, Any]],
    data_dir: Path,
    model_payload: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    policy = policy or load_policy(skill_root() / "templates" / "auto_trade_policy.yaml")
    candidates: list[dict[str, Any]] = []
    for item in events:
        event = item.get("event", {})
        title = str(event.get("title") or "")
        snapshot = latest_binance_snapshot(data_dir, title)
        if not snapshot:
            continue
        daily_path = Path(str(item.get("_daily_path"))) if item.get("_daily_path") else None
        snapshot_path = latest_binance_snapshot_path(data_dir, title)
        receipts = [
            artifact_receipt("binance_snapshot", snapshot_path, called=True, payload=snapshot),
            artifact_receipt("polymarket_analysis", daily_path, called=True, payload=item),
        ]
        scored_payload = score_match(
            title,
            snapshot,
            policy,
            analysis=item,
            model_payload=model_payload,
            source_receipts=receipts,
        )
        for row in scored_payload["scored"]:
            raw = (snapshot.get("outcomes") or {}).get(str(row.get("token_id"))) or {}
            if not is_three_way_yes(raw, event):
                continue
            candidate = dict(row)
            candidate["outcome"] = f"{row.get('market_title', '')} Yes"
            candidate["grade"] = row.get("grade")
            candidate["strategy_script"] = _strategy_script(row)
            candidate["exit_plan"] = default_exit_plan(parse_float(row.get("price")))
            candidate["allow_mechanical_stop"] = True
            candidate["signal_sources"] = _actual_signal_sources(row)
            candidate["source"] = f"prematch_pipeline:{item.get('_daily_file', '')}"
            candidate["completeness_receipt"] = scored_payload["completeness_receipt"]
            candidate["pipeline_code_version"] = scored_payload["code_version"]
            candidate["pipeline_config_version"] = scored_payload["config_version"]
            candidates.append(candidate)
    return sorted(candidates, key=lambda row: parse_float(row.get("signal_score")), reverse=True)


def write_plan(
    candidates: list[dict[str, Any]],
    policy: dict[str, Any],
    data_dir: Path,
    report_dir: Path,
    budget_usdt: float,
) -> Path | None:
    plan = build_trade_plan(
        {"scored": candidates},
        match="AUTO_MULTI_MATCH",
        mode="auto_guarded",
        budget_usdt=budget_usdt,
        policy=policy,
        data_dir=data_dir,
        source="auto_generate_trade_plan.py",
    )
    ledger_path = data_dir / "evaluation" / "prematch_performance.jsonl"
    latest, _ = write_plan_artifacts(plan, report_dir, auto=True, ledger_path=ledger_path)
    return latest if plan["orders"] else None


def score_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score buyable outcomes with the unified prematch pipeline.")
    parser.add_argument("--match", required=True)
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--football", type=float, default=0.5, help="Auxiliary football-logic score 0-1")
    parser.add_argument("--football-file", type=Path, help="CSV outcome,score auxiliary override")
    parser.add_argument("--analysis", type=Path, help="analyze_match_whales JSON")
    parser.add_argument("--winrate-file", type=Path, help="Optional holder win-rate multipliers")
    parser.add_argument("--model-file", type=Path, help="Independent model JSON; no market-price fallback")
    parser.add_argument("--out", type=Path, help="JSON output path")
    args = parser.parse_args(argv)

    policy = load_policy(args.policy)
    signal_dir = args.data_dir / "signal_snapshots" / slug(args.match)
    binance_path = latest_file_path(signal_dir, "binance_")
    whale_path = latest_file_path(signal_dir, "whale_")
    snapshot = load_json(binance_path)
    whale_snapshot = load_json(whale_path)
    analysis = load_json(args.analysis)
    model_path = args.model_file or latest_model_path(args.data_dir)
    model_payload = load_json(model_path)
    if not snapshot:
        print(f"未找到 {args.match} 的 Binance 信号快照，请先运行 monitor_binance_market.py。")
        return 1
    receipts = [
        artifact_receipt("binance_snapshot", binance_path, called=True, payload=snapshot),
        artifact_receipt(
            "whale_snapshot",
            whale_path,
            called=whale_path is not None,
            payload=whale_snapshot,
        ),
        artifact_receipt(
            "polymarket_analysis",
            args.analysis,
            called=args.analysis is not None,
            payload=analysis,
        ),
        artifact_receipt(
            "independent_model",
            model_path,
            called=model_path is not None,
            payload=model_payload,
        ),
        artifact_receipt("policy", args.policy, called=True, payload=policy),
    ]
    payload = score_match(
        args.match,
        snapshot,
        policy,
        analysis=analysis,
        whale_snapshot=whale_snapshot,
        model_payload=model_payload,
        football_default=args.football,
        football_map=load_football(args.football_file),
        winrate_map=load_winrate(args.winrate_file),
        source_receipts=receipts,
    )
    out_path = args.out or signal_dir / "scored_latest.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{args.match}: 已评分 {len(payload['scored'])} 个选项 -> {out_path}")
    print(
        md_table(
            ["选项", "玩法", "price", "fair", "breakeven", "edge", "聪明钱", "score", "级"],
            [
                [
                    str(row["outcome"])[:14],
                    row["market_type"],
                    row["price"],
                    row["fair_probability"],
                    row["breakeven"],
                    row["edge"],
                    "是" if row["smart_money_supported"] else "否",
                    row["signal_score"],
                    row["grade"],
                ]
                for row in payload["scored"]
            ],
        )
    )
    return 0


def generate_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a trade plan via the unified prematch pipeline.")
    parser.add_argument("--match", required=True)
    parser.add_argument("--budget-usdt", type=float, default=100.0)
    parser.add_argument(
        "--mode",
        choices=["monitor_only", "paper", "confirm", "auto_guarded"],
        help="Override policy trade_mode",
    )
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    parser.add_argument("--scored", type=Path, help="Override scored JSON path")
    parser.add_argument("--ttl-seconds", type=int)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--no-notify", action="store_true")
    args = parser.parse_args(argv)

    policy = load_policy(args.policy)
    mode = args.mode or policy.get("trade_mode", "monitor_only")
    scored_path = args.scored or (
        args.data_dir / "signal_snapshots" / slug(args.match) / "scored_latest.json"
    )
    scored_payload = load_json(scored_path)
    if not scored_payload:
        print(f"未找到评分文件 {scored_path}，请先运行 score_whale_signals.py。")
        return 1
    plan = build_trade_plan(
        scored_payload,
        match=args.match,
        mode=str(mode),
        budget_usdt=args.budget_usdt,
        policy=policy,
        data_dir=args.data_dir,
        ttl_seconds=args.ttl_seconds,
        source="generate_trade_plan.py",
    )
    ledger = args.ledger or args.data_dir / "evaluation" / "prematch_performance.jsonl"
    latest, report_path = write_plan_artifacts(plan, args.report_dir, ledger_path=ledger)
    print(f"交易计划已生成（模式 {mode}）：{latest}")
    print(f"报告：{report_path}")
    for order in plan["orders"]:
        print(
            f"  - [{order['grade']}/{order['bucket']}] {order['outcome']}（{order['market_type']}）"
            f"{order['amount_usdt']}U @ {order['price']}，追价≤{order['price_cap']}"
        )
    if not plan["orders"]:
        print("  无满足独立模型 + 正净 edge 的信号，本场观望。")
    elif not args.no_notify:
        try:
            from notify import notify

            push = [
                f"模式 {mode}，预算 {args.budget_usdt}U（已分配 {plan['allocated_usdt']}U）",
                f"artifact {plan['artifact_hash']}",
            ]
            push.extend(
                f"[{order['grade']}] {order['outcome']} {order['amount_usdt']}U "
                f"fair={order['fair_probability']} edge={order['edge']}"
                for order in plan["orders"]
            )
            notify(
                f"[交易方案] {args.match}",
                "\n".join(push),
                "plan",
                card_summary="交易方案（详见 reports/trade_plans）",
                card_color="blue",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"notify skipped: {exc}")
    if mode == "monitor_only":
        print("当前为 monitor_only，仅输出建议，不下单。")
    return 0


def auto_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate latest.json via the unified prematch pipeline.")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--budget-usdt", type=float, default=40.0)
    parser.add_argument("--max-age-hours", type=float, default=36.0)
    parser.add_argument("--model-file", type=Path, help="Independent model artifact")
    args = parser.parse_args(argv)
    policy = load_policy(args.policy)
    model_path = args.model_file or latest_model_path(args.data_dir)
    model_payload = load_json(model_path)
    events = load_events(args.data_dir, args.max_age_hours)
    candidates = build_candidates(events, args.data_dir, model_payload=model_payload, policy=policy)
    path = write_plan(candidates, policy, args.data_dir, args.report_dir, args.budget_usdt)
    if not path:
        print(f"auto plan: no buyable candidate from {len(candidates)} candidates")
        return 0
    print(f"auto plan: wrote {path} from {len(candidates)} candidates")
    return 0


if __name__ == "__main__":
    raise SystemExit(auto_cli_main())
