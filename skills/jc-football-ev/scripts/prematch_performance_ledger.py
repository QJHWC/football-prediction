#!/usr/bin/env python3
"""Local prediction-quality ledger for pre-match recommendations.

The ledger records predictions and computes CLV, paper PnL, Brier score and
log-loss.  It never places orders and never treats planned stake as a real fill.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Iterable

from devig_clv import clv_full, clv_simple


LEDGER_SCHEMA_VERSION = "prematch-performance-ledger/1"
EPSILON = 1e-15


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _record_id(value: Any) -> str:
    return "pred_" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:24]


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _identity_key(identity: dict[str, Any]) -> dict[str, Any]:
    return {
        key: identity.get(key)
        for key in (
            "venue",
            "event_id",
            "market_id",
            "token_id",
            "period",
            "settlement_scope",
            "semantic_market_type",
            "side",
            "line",
            "source_timestamp",
        )
    }


def prediction_record(
    *,
    plan: dict[str, Any],
    evaluation: dict[str, Any],
    recommendation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identity = _identity_key(evaluation.get("market_identity") or {})
    strategy_instance_id = (
        (recommendation or {}).get("strategy_instance_id")
        or evaluation.get("strategy_instance_id")
        or "psi_observe_"
        + hashlib.sha256(
            _canonical(
                {
                    "artifact_hash": plan.get("artifact_hash"),
                    "strategy_id": evaluation.get("strategy_id"),
                    "market_identity": identity,
                }
            ).encode("utf-8")
        ).hexdigest()[:20]
    )
    key = {
        "artifact_hash": plan.get("artifact_hash"),
        "strategy_instance_id": strategy_instance_id,
        "market_identity": identity,
    }
    uncertainty = evaluation.get("uncertainty")
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "record_type": "prediction",
        "record_id": _record_id(key),
        "prediction_id": _record_id({**key, "kind": "prediction"}),
        "strategy_instance_id": strategy_instance_id,
        "strategy_id": evaluation.get("strategy_id"),
        "artifact_hash": plan.get("artifact_hash"),
        "plan_hash": plan.get("plan_hash"),
        "code_version": plan.get("code_version"),
        "config_version": plan.get("config_version"),
        "generated_at": plan.get("generated_at"),
        "expires_at": plan.get("expires_at"),
        "match": evaluation.get("match") or plan.get("match"),
        "market_identity": identity,
        "market_title": evaluation.get("market_title"),
        "outcome": evaluation.get("outcome"),
        "fair_probability": _number(evaluation.get("fair_probability")),
        "risk_adjusted_fair_probability": _number(
            evaluation.get("risk_adjusted_fair_probability")
        ),
        "uncertainty": uncertainty,
        "entry_price": _number(evaluation.get("price")),
        "effective_entry_price": _number(evaluation.get("effective_entry_price")),
        "breakeven": _number(evaluation.get("breakeven")),
        "edge": _number(evaluation.get("edge")),
        "signal_score": _number(evaluation.get("signal_score")),
        "grade": evaluation.get("grade"),
        "decision": "recommend" if recommendation else "observe",
        "planned_stake_usdt": _number((recommendation or {}).get("amount_usdt")),
        "real_money": False,
        "settlement": None,
        "metrics": {
            "clv": None,
            "paper_pnl_usdt": None,
            "actual_pnl_usdt": None,
            "brier": None,
            "log_loss": None,
        },
        "source_receipt": evaluation.get("source_receipt"),
    }


def records_from_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    orders_by_identity: dict[str, dict[str, Any]] = {}
    for order in plan.get("orders", []) or []:
        key = _canonical(_identity_key(order.get("market_identity") or {}))
        orders_by_identity[key] = order
    records: list[dict[str, Any]] = []
    for evaluation in plan.get("evaluations", []) or []:
        if _number(evaluation.get("fair_probability")) is None:
            continue
        key = _canonical(_identity_key(evaluation.get("market_identity") or {}))
        records.append(
            prediction_record(
                plan=plan,
                evaluation=evaluation,
                recommendation=orders_by_identity.get(key),
            )
        )
    return records


def append_records(path: Path, records: Iterable[dict[str, Any]]) -> int:
    """Idempotently append records by record_id."""

    rows = list(records)
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("record_id"):
                existing.add(str(record["record_id"]))
    added = [record for record in rows if str(record.get("record_id")) not in existing]
    if added:
        with path.open("a", encoding="utf-8") as handle:
            for record in added:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return len(added)


def score_prediction(probability: float, outcome: int | bool) -> dict[str, float]:
    if not (0.0 <= probability <= 1.0):
        raise ValueError("probability must be in [0,1]")
    actual = 1.0 if bool(outcome) else 0.0
    clipped = min(1.0 - EPSILON, max(EPSILON, probability))
    return {
        "brier": (probability - actual) ** 2,
        "log_loss": -(actual * math.log(clipped) + (1.0 - actual) * math.log(1.0 - clipped)),
    }


def settle_prediction(
    record: dict[str, Any],
    *,
    outcome: int | bool,
    settled_at: int,
    close_price: float | None = None,
    close_book_prices: list[float] | None = None,
    close_book_index: int | None = None,
    actual_stake_usdt: float | None = None,
    actual_payout_usdt: float | None = None,
) -> dict[str, Any]:
    """Return a settled copy; missing metrics stay null instead of being guessed."""

    output = json.loads(json.dumps(record))
    probability = _number(output.get("fair_probability"))
    metrics = dict(output.get("metrics") or {})
    if probability is not None:
        metrics.update(score_prediction(probability, outcome))
    entry_price = _number(output.get("entry_price"))
    close = _number(close_price)
    if entry_price is not None and close is not None and 0 < entry_price < 1 and 0 < close < 1:
        if close_book_prices is not None and close_book_index is not None:
            if not (0 <= close_book_index < len(close_book_prices)):
                raise ValueError("close_book_index is outside close_book_prices")
            odds = [1.0 / value for value in close_book_prices]
            total = sum(close_book_prices)
            close_novig = close_book_prices[close_book_index] / total if total > 0 else None
            metrics["clv"] = clv_full(
                1.0 / entry_price,
                odds[close_book_index],
                p_close_novig=close_novig,
            )
        else:
            metrics["clv"] = clv_simple(1.0 / entry_price, 1.0 / close)
    planned_stake = _number(output.get("planned_stake_usdt"))
    if planned_stake is not None and entry_price is not None and 0 < entry_price < 1:
        metrics["paper_pnl_usdt"] = (
            planned_stake * (1.0 / entry_price - 1.0)
            if bool(outcome)
            else -planned_stake
        )
    actual_stake = _number(actual_stake_usdt)
    actual_payout = _number(actual_payout_usdt)
    if actual_stake is not None and actual_payout is not None:
        metrics["actual_pnl_usdt"] = actual_payout - actual_stake
    output["settlement"] = {
        "settled_at": settled_at,
        "outcome": 1 if bool(outcome) else 0,
        "close_price": close,
        "actual_stake_usdt": actual_stake,
        "actual_payout_usdt": actual_payout,
    }
    output["metrics"] = metrics
    output["record_type"] = "settlement"
    output["record_id"] = _record_id(
        {
            "prediction_id": output.get("prediction_id"),
            "settled_at": settled_at,
            "outcome": bool(outcome),
        }
    )
    return output


def append_plan_predictions(plan: dict[str, Any], ledger_path: Path) -> int:
    """Append prediction records derived from a trade plan JSON artifact."""

    evaluations = plan.get("evaluations")
    if evaluations is None:
        evaluations = plan.get("candidates") or plan.get("scored") or []
        plan = {**plan, "evaluations": evaluations}
    return append_records(ledger_path, records_from_plan(plan))


def aggregate_metrics(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    brier: list[float] = []
    log_loss: list[float] = []
    paper_pnl: list[float] = []
    actual_pnl: list[float] = []
    clv_odds_pct: list[float] = []
    total = 0
    settled = 0
    for record in records:
        total += 1
        metrics = record.get("metrics") or {}
        if record.get("settlement"):
            settled += 1
        for value, target in (
            (metrics.get("brier"), brier),
            (metrics.get("log_loss"), log_loss),
            (metrics.get("paper_pnl_usdt"), paper_pnl),
            (metrics.get("actual_pnl_usdt"), actual_pnl),
        ):
            number = _number(value)
            if number is not None:
                target.append(number)
        clv = metrics.get("clv") or {}
        number = _number(clv.get("clv_odds_pct"))
        if number is not None:
            clv_odds_pct.append(number)
    mean = lambda values: (sum(values) / len(values) if values else None)
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "records": total,
        "settled_records": settled,
        "coverage": settled / total if total else 0.0,
        "mean_brier": mean(brier),
        "mean_log_loss": mean(log_loss),
        "mean_clv_odds_pct": mean(clv_odds_pct),
        "paper_pnl_usdt": sum(paper_pnl) if paper_pnl else None,
        "actual_pnl_usdt": sum(actual_pnl) if actual_pnl else None,
        "metric_counts": {
            "brier": len(brier),
            "log_loss": len(log_loss),
            "clv": len(clv_odds_pct),
            "paper_pnl": len(paper_pnl),
            "actual_pnl": len(actual_pnl),
        },
    }

