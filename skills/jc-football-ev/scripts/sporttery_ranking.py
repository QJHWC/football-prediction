"""One frozen ordering for every report.

The user fixed this order on 2026-11-28 and it must not drift between runs:

    1 资格审核  qualification  — a gate, not a score
    2 压力EV    stress EV      — worst-case sensitivity, descending
    3 中心EV    central EV     — descending
    4 数据质量  data quality   — fewer blocking reason codes first
    5 共同风险  shared risk    — less shared match exposure first

A row that fails stage 1 is *not* ranked with the qualified rows. It still gets a
diagnostic order so the operator can see it, but the report must label that list
as diagnostic-only: no purchase permission is implied by position.

This module never computes a probability or an EV; it only orders rows and
explains the order. Missing values sort last rather than being read as zero, so
a failed calculation can never be promoted by ranking.
"""

from __future__ import annotations

import math

STAGES = ("qualification", "stress_ev", "central_ev", "data_quality", "shared_risk")

NON_QUALIFYING_CODES = frozenset({
    "TICKET_INVALID",
    "SELECTION_SEMANTICS_PENDING",
    "STAKE_OR_PASS_MISSING",
    "SALE_STATE_STALE",
    "ODDS_STALE",
    "MATCH_AMBIGUOUS",
    "ORIENTATION_UNCONFIRMED",
    "RULE_SCOPE_UNVERIFIED",
})

QUALIFIED = "QUALIFIED"
DIAGNOSTIC_ONLY = "DIAGNOSTIC_ONLY"


def _num(value):
    """Finite float or None. Booleans and NaN are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def qualification_blockers(row):
    """Stage 1. Reasons that stop a row from being ranked as a candidate at all."""
    if not isinstance(row, dict):
        return ["行结构不合法"]
    codes = set(row.get("reason_codes") or ()) | set(row.get("data_reason_codes") or ())
    blockers = [f"门控未通过：{code}" for code in sorted(codes & NON_QUALIFYING_CODES)]
    if row.get("invalid"):
        blockers.append("原票结构不合法")
    if row.get("unavailable"):
        blockers.append("不可用或已过期")
    if row.get("comparable") is False:
        blockers.append("不含必需证据，不可比")
    metrics = row.get("metrics") or {}
    if _num(metrics.get("ev")) is None:
        blockers.append("中心EV未计算")
    if _stress_ev(row) is None and row.get("stress") is not None:
        blockers.append("压力EV未计算")
    return blockers


def _stress_ev(row):
    stress = row.get("stress") or {}
    value = _num(stress.get("worst_ev"))
    if value is None:
        value = _num(row.get("stress_ev"))
    return value


def _central_ev(row):
    return _num((row.get("metrics") or {}).get("ev"))


def _quality_penalty(row):
    codes = set(row.get("data_reason_codes") or ()) | set(row.get("reason_codes") or ())
    return len(codes)


def _shared_risk(row):
    value = _num(row.get("shared_risk_yuan"))
    if value is None:
        value = _num(row.get("shared_match_exposure_yuan"))
    return value


def rank_key(row):
    """Ascending sort key: smaller is better. Never assumes a missing value is zero."""
    stress, central = _stress_ev(row), _central_ev(row)
    shared = _shared_risk(row)
    return (
        0 if not qualification_blockers(row) else 1,
        stress is None, -(stress if stress is not None else 0.0),
        central is None, -(central if central is not None else 0.0),
        _quality_penalty(row),
        shared is None, (shared if shared is not None else 0.0),
        str(row.get("ticket_id", "")),
    )


def ordered(rows):
    """Split into (qualified, diagnostic_only); each list already ordered."""
    ranked = sorted((r for r in rows or () if isinstance(r, dict)), key=rank_key)
    qualified = [r for r in ranked if not qualification_blockers(r)]
    diagnostic = [r for r in ranked if qualification_blockers(r)]
    return qualified, diagnostic


def status_of(row):
    return QUALIFIED if not qualification_blockers(row) else DIAGNOSTIC_ONLY


def explain(row):
    """Short Chinese reason strings for the report, in stage order."""
    stress, central = _stress_ev(row), _central_ev(row)
    shared = _shared_risk(row)
    notes = [f"1资格：{'通过' if not qualification_blockers(row) else '；'.join(qualification_blockers(row))}"]
    notes.append("2压力EV：" + ("未计算" if stress is None else f"{stress:.2%}"))
    notes.append("3中心EV：" + ("未计算" if central is None else f"{central:.2%}"))
    notes.append(f"4数据质量：{_quality_penalty(row)}项限制")
    notes.append("5共同风险：" + ("未提供" if shared is None else f"{shared:.0f}元共用场次敞口"))
    return notes


def ranking_document(rows):
    """Serialisable ordering for a frozen report."""
    qualified, diagnostic = ordered(rows)
    build = lambda items, kind: [
        {"position": index + 1, "ticket_id": row.get("ticket_id"), "label": row.get("label"),
         "status": kind, "stages": explain(row)}
        for index, row in enumerate(items)]
    return {
        "schema": "sporttery-ranking/v1",
        "stages": list(STAGES),
        "rule": "资格审核 → 压力EV → 中心EV → 数据质量 → 共同风险",
        "qualified": build(qualified, QUALIFIED),
        "diagnostic_only": build(diagnostic, DIAGNOSTIC_ONLY),
        "diagnostic_is_not_purchase_permission": True,
        "missing_values_sort_last": True,
    }
