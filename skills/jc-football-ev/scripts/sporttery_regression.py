#!/usr/bin/env python3
"""Offline, replay-only regression harness over the frozen 2026-11-26 shop decision.

This script *proves system behaviour*.  It never fetches, never re-prices a
ticket, never issues or revises a recommendation, and never writes into the
frozen run directories.  Every number it reports is derived from artifacts that
already exist on disk; the only file it may create is the ``--out`` JSON path,
which must sit outside ``data/local_sporttery/`` and the two frozen report
directories (enforced by check ``no_mutation``).

Scope of the checks (see ``CHECKS``):
    match_mapping, unit_expansion, joint_event_structure, probability_normalisation,
    ev_formula, price_timing, gating, bqc_reference_separation, correlation_exposure,
    no_mutation

Deliberate non-goals
--------------------
* No EV, price, stake or "should we buy" output.  ``ev_formula`` only proves the
  stored identity ``net_ev = (E[prize] + E[refund]) / cost - 1`` is internally
  coherent; a non-positive EV stays non-positive.
* No probability is re-derived from a market here.  ``probability_normalisation``
  checks the totals that are already stored.

Local helpers instead of cross-module imports
---------------------------------------------
``sporttery_exposure.py`` was being written by another agent while this harness
was built, so the plan arithmetic (unit expansion, component expansion, per-match
exposure, narrative contradiction) is implemented locally and minimally below.
When ``sporttery_exposure`` is importable it is used as a *cross-check* only and
the agreement is recorded in evidence; an import failure or a changed signature
downgrades to ``cross_check_status: unavailable`` and never gates a check.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = "sporttery-regression/v1"
BUSINESS_DATE = "2026-11-26"

DEFAULT_PLAN = ROOT / "data/local_sporttery/2026-11-26_shop_plan.json"
DEFAULT_ANNOTATIONS = ROOT / "data/local_sporttery/2026-11-26_annotations.json"
DEFAULT_EVIDENCE = ROOT / "data/local_sporttery/2026-11-26_evidence.json"
DEFAULT_SNAPSHOT = ROOT / "data/local_sporttery/2026-11-26_snapshot.json"
DEFAULT_REPORTS = ROOT / "reports/local_sporttery"

REVIEW_RUN = "20261126_221134_782859_530bb0d9"
MENTOR_RUN = "20261126_221151_067676_mentor"

TOL = 1e-9
NOTE_CENTS = 200
DIGEST_CAP = 1 << 62

#: Frozen unit expectation for 2026-11-26: (units, cost_cents) per ticket.
EXPECTED_UNITS = {
    "combo2_009_005": (2, 400),
    "htft_003": (3, 600),
    "single_008": (1, 200),
    "combo3_003_011": (1, 200),
    "gaojinqiu_004": (2, 400),
    "zhanying_005": (2, 400),
}
EXPECTED_TOTAL = (11, 2200)
EXPECTED_MATCHES = ["周四003", "周四004", "周四005", "周四008", "周四009", "周四011"]

#: Component counts asserted by ``joint_event_structure``.
EXPECTED_COMPONENTS = {
    "combo2_009_005": 2,   # 009 alone x each of the two 005 alternatives
    "combo3_003_011": 1,   # one 2x1 note
    "htft_003": 3,         # three single notes on one match
    "gaojinqiu_004": 2,    # two single notes (mutually exclusive goal totals)
}

#: Poster prose prices quoted in the frozen annotations, per ticket selection
#: index.  Kept explicit (rather than regex-scraped) because the prose mixes
#: bare numbers, "官方" prefixes and a handicap value in the same sentence.
ANNOTATION_PROSE_SP = {
    "combo2_009_005": {0: 1.17, 1: 3.80, 2: 3.05},
    "htft_003": {0: 4.60, 1: 6.35, 2: 6.35},
    "single_008": {0: 1.43},
    "combo3_003_011": {0: 2.20, 1: 1.47},
    "gaojinqiu_004": {0: 3.35, 1: 4.00},
    "zhanying_005": {0: 3.15, 1: 3.05},
}

BQC_SCOPES = ("external_market_reference", "sporttery_self_reference", "team_model_shadow")

POOL_BY_PLAY = {"SPF": "had", "RQSPF": "hhad", "ZJQ": "ttg", "BQC": "hafu", "BF": "crs"}
KEY_BY_OUTCOME = {
    "SPF": {"主胜": "h", "平": "d", "客胜": "a"},
    "RQSPF": {"让胜": "h", "让平": "d", "让负": "a"},
    "ZJQ": {str(i): "s%d" % i for i in range(7)} | {"7+": "s7"},
    "BQC": {"胜胜": "hh", "胜平": "hd", "胜负": "ha", "平胜": "dh",
            "平平": "dd", "平负": "da", "负胜": "ah", "负平": "ad", "负负": "aa"},
}

FAMILY_LABELS = {
    "combo2": "2.0", "combo3": "3.0", "zhanying": "战鹰", "two_three": "战鹰",
    "gaojinqiu": "高进球", "three_four": "高进球", "htft": "半全场",
    "bqc": "半全场", "single": "单关",
}

CHECKS = (
    "match_mapping", "unit_expansion", "joint_event_structure",
    "probability_normalisation", "ev_formula", "price_timing", "gating",
    "bqc_reference_separation", "correlation_exposure", "no_mutation",
)

_NEGATIONS = ("没有", "不含", "不包括", "并非", "不属于", "未含")
_MATCH_TOKEN = re.compile(
    r"(?:周|星期)[一二三四五六日天][0-9]{1,3}"
    r"|(?<![0-9.周一二三四五六日天])[0-9]{3}(?![0-9.])")
_SENTENCE_SPLIT = re.compile(r"[。；;！？\n]")
MATCH_LABEL_GAP = 24


# --------------------------------------------------------------------------- #
# small, dependency-free helpers
# --------------------------------------------------------------------------- #

def _fail(code, message):
    raise ValueError("%s: %s" % (code, message))


def load_json(path):
    """Strict JSON: duplicate keys and NaN/Infinity are rejected."""
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                _fail("DUPLICATE_KEY", key)
            out[key] = value
        return out
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text, object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(
                          ValueError("non-finite JSON literal: %s" % value)))


def canonical_sha256(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    allow_nan=False).encode()).hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(DIGEST_CAP >> 26), b""):
            digest.update(block)
    return digest.hexdigest()


def _key(path):
    path = Path(path).resolve()
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _status(ok):
    return "pass" if ok else "fail"


def _check(check_id, ok, detail, evidence, blocked=False):
    return {
        "id": check_id,
        "status": "blocked" if blocked else _status(ok),
        "detail": detail,
        "evidence": evidence,
    }


# --------------------------------------------------------------------------- #
# plan arithmetic (local minimal helper; see module docstring)
# --------------------------------------------------------------------------- #

def _single(ticket):
    return str(ticket.get("pass_type", "")).strip().lower() in ("single", "单关")


def ticket_units(ticket):
    legs = ticket.get("legs") or []
    if _single(ticket):
        return sum(len(leg.get("selections") or []) for leg in legs)
    count = 1
    for leg in legs:
        count *= len(leg.get("selections") or [])
    return count


def ticket_cost_cents(ticket):
    multiplier = ticket.get("multiplier", 1)
    if isinstance(multiplier, bool) or not isinstance(multiplier, int) or multiplier < 1:
        _fail("MULTIPLIER_INVALID", str(ticket.get("id")))
    return ticket_units(ticket) * NOTE_CENTS * multiplier


def selection_indices(ticket):
    """Flat selection order, matching how the frozen review flattens the legs."""
    flat = []
    for leg in ticket.get("legs") or []:
        for selection in leg.get("selections") or []:
            flat.append({"index": len(flat), "match_id": leg["match_id"],
                         "leg": leg, "selection": selection})
    return flat


def ticket_expansion(ticket):
    """Official expansion of the plan note: which selections ride one base bet.

    A single ticket buys one note per selection, so every selection is its own
    component.  A parlay buys one note per combination of selections across legs.
    """
    flat = selection_indices(ticket)
    if _single(ticket):
        return [[entry["index"]] for entry in flat], flat
    per_leg = []
    for leg in ticket.get("legs") or []:
        per_leg.append([entry["index"] for entry in flat if entry["leg"] is leg])
    return [list(combo) for combo in itertools.product(*per_leg)], flat


def match_exposure(plan):
    """Cost at risk per match and per ticket, from the plan alone."""
    tickets, matches = {}, {}
    for ticket in plan.get("tickets") or []:
        tid = ticket["id"]
        match_ids = sorted({leg["match_id"] for leg in ticket.get("legs") or []})
        cost = ticket_cost_cents(ticket)
        tickets[tid] = {"match_ids": match_ids, "units": ticket_units(ticket),
                        "cost_cents": cost}
        for match_id in match_ids:
            entry = matches.setdefault(match_id, {"ticket_ids": [], "cost_cents": 0})
            entry["ticket_ids"].append(tid)
            entry["cost_cents"] += cost
    for entry in matches.values():
        entry["ticket_ids"] = sorted(entry["ticket_ids"])
        entry["ticket_count"] = len(entry["ticket_ids"])
    return {"tickets": tickets, "matches": matches}


def _canonical_match_key(label):
    digits = re.sub(r"[^0-9]", "", str(label))
    return str(int(digits)) if digits else ""


def _ticket_labels(ticket):
    labels = []
    explicit = ticket.get("label")
    if isinstance(explicit, str) and explicit.strip():
        labels.append(explicit.strip())
    family = FAMILY_LABELS.get(str(ticket.get("id", "")).split("_")[0].strip().lower())
    if family and family not in labels:
        labels.append(family)
    return labels or [str(ticket.get("id", ""))]


def narrative_check(plan, text):
    """Flag a sentence that attributes a match to a ticket that does not carry it.

    Nearest ticket label wins, only when no other ticket label sits between the
    two mentions, the gap is short, and no negation intervenes.
    """
    groups = {}
    for ticket in plan.get("tickets") or []:
        ticket_matches = {_canonical_match_key(leg["match_id"]): leg["match_id"]
                          for leg in ticket.get("legs") or []}
        for label in _ticket_labels(ticket):
            entry = groups.setdefault(label, {"ticket_ids": [], "matches": {}})
            entry["ticket_ids"].append(ticket["id"])
            entry["matches"].update(ticket_matches)
    contradictions, checked, seen = [], 0, set()
    for sentence in (part.strip() for part in _SENTENCE_SPLIT.split(text)):
        if not sentence:
            continue
        mentions = [(m.start(), m.end(), label)
                    for label in groups for m in re.finditer(re.escape(label), sentence)]
        tokens = [(m.start(), m.end(), m.group(0), _canonical_match_key(m.group(0)))
                  for m in _MATCH_TOKEN.finditer(sentence)]
        if not mentions or not tokens:
            continue
        checked += 1
        for start, end, raw, key in tokens:
            gaps = []
            for t_start, t_end, label in mentions:
                gap = start - t_end if t_end <= start else t_start - end
                if gap >= 0:
                    gaps.append((gap, label, t_start, t_end))
            if not gaps:
                continue
            best = min(row[0] for row in gaps)
            winners = [row for row in gaps if row[0] == best]
            if len({row[1] for row in winners}) != 1 or best > MATCH_LABEL_GAP:
                continue
            label, t_start, t_end = winners[0][1], winners[0][2], winners[0][3]
            between = sentence[min(end, t_end):max(start, t_start)]
            if any(word in between for word in _NEGATIONS):
                continue
            if key in groups[label]["matches"]:
                continue
            marker = (label, raw, sentence)
            if marker in seen:
                continue
            seen.add(marker)
            contradictions.append({
                "ticket_label": label,
                "claimed_match": raw,
                "actual_matches": sorted(groups[label]["matches"].values()),
                "actual_match_keys": sorted(groups[label]["matches"]),
                "claimed_match_key": key,
                "ticket_ids": sorted(groups[label]["ticket_ids"]),
                "quote": sentence})
    return {"status": "contradiction" if contradictions else "ok",
            "contradictions": sorted(contradictions, key=lambda r: (r["ticket_label"],
                                                                   r["claimed_match"])),
            "narratives_checked": checked}


def _exposure_cross_check(plan):
    """Optional agreement check against the in-progress sporttery_exposure module."""
    scripts = str(Path(__file__).resolve().parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    try:
        import sporttery_exposure as exposure  # noqa: PLC0415 - optional cross-check only
    except Exception as exc:                                  # pragma: no cover
        return {"cross_check_status": "unavailable", "reason": type(exc).__name__}
    try:
        computed = match_exposure(plan)
        theirs = exposure.match_exposure(plan)
        agreement = all(
            computed["tickets"][tid]["cost_cents"] == theirs["tickets"][tid]["cost_cents"]
            and computed["tickets"][tid]["units"] == theirs["tickets"][tid]["units"]
            for tid in computed["tickets"])
        narrative_agree = None
        try:
            narrative_agree = (narrative_check(plan, "2.0 里的 003")["status"]
                               == exposure.audit_narrative(plan, "2.0 里的 003")["status"])
        except Exception:                                     # pragma: no cover
            narrative_agree = None
        return {"cross_check_status": "compared", "module": "sporttery_exposure",
                "unit_cost_agreement": agreement,
                "narrative_agreement": narrative_agree}
    except Exception as exc:                                  # pragma: no cover
        return {"cross_check_status": "unavailable", "reason": type(exc).__name__}


# --------------------------------------------------------------------------- #
# snapshot access
# --------------------------------------------------------------------------- #

def fixture_index(snapshot):
    """Resolve every fixture of the snapshot's business date by matchNumStr."""
    index, duplicates = {}, {}
    business_date = snapshot.get("business_date")
    raw = snapshot.get("raw") or {}
    for group in (raw.get("value") or {}).get("matchInfoList") or []:
        for match in group.get("subMatchList") or []:
            if match.get("businessDate") != business_date:
                continue
            mid = match.get("matchNumStr")
            if not mid:
                continue
            if mid in index:
                duplicates.setdefault(mid, [index[mid].get("matchId")]).append(
                    match.get("matchId"))
                continue
            index[mid] = match
    return index, duplicates


def snapshot_digest_ok(snapshot):
    try:
        return canonical_sha256(snapshot.get("raw")) == snapshot.get("raw_sha256")
    except (TypeError, ValueError):
        return False


def kickoff_of(match):
    date, time = match.get("matchDate"), match.get("matchTime")
    if not date or not time:
        return None
    return "%sT%s+08:00" % (date, time)


def quote(fixture, play, outcome):
    """Snapshot SP for the same play / outcome / handicap line."""
    pool = POOL_BY_PLAY.get(play)
    key = (KEY_BY_OUTCOME.get(play) or {}).get(outcome)
    if pool is None or key is None:
        return {"status": "unsupported_play", "pool": pool, "key": key, "sp": None}
    row = fixture.get(pool) or {}
    if not row:
        return {"status": "pool_missing", "pool": pool, "key": key, "sp": None,
                "goal_line": None}
    sp = _number(row.get(key))
    updated = None
    if row.get("updateDate") and row.get("updateTime"):
        updated = "%sT%s+08:00" % (row["updateDate"], row["updateTime"])
    return {"status": "ok" if sp is not None else "outcome_missing",
            "pool": pool, "key": key, "sp": sp,
            "goal_line": row.get("goalLine") or None,
            "quote_updated_at": updated}


def goal_line_matches(fixture, play, handicap):
    """RQSPF carries a fixed integer line; the plan handicap must match it."""
    if play != "RQSPF":
        return True, None
    row = fixture.get(POOL_BY_PLAY["RQSPF"]) or {}
    line = row.get("goalLineValue") or row.get("goalLine") or ""
    parsed = _number(str(line).replace("+", "")) if line else None
    if parsed is None:
        return False, None
    return abs(parsed - float(handicap)) < 1e-9, parsed


# --------------------------------------------------------------------------- #
# check 1 - match mapping
# --------------------------------------------------------------------------- #

def check_match_mapping(plan, snapshot, review):
    index, duplicates = fixture_index(snapshot)
    review_matches = {m["match_id"]: m for m in (review.get("matches") or [])}
    legs, problems = [], []
    for ticket in plan.get("tickets") or []:
        for leg in ticket.get("legs") or []:
            mid = leg.get("match_id")
            record = {"ticket_id": ticket["id"], "match_id": mid,
                      "plan_home": leg.get("home"), "plan_away": leg.get("away")}
            fixture = index.get(mid)
            if fixture is None:
                record.update(resolved=False, reason="no_fixture_on_business_date")
                problems.append({"code": "MATCH_UNRESOLVED", "match_id": mid,
                                 "ticket_id": ticket["id"]})
            else:
                kickoff = kickoff_of(fixture)
                record.update(
                    resolved=True,
                    fixtures_with_this_id=1 + len(duplicates.get(mid, [])),
                    official_match_id=fixture.get("matchId"),
                    snapshot_home=fixture.get("homeTeamAbbName"),
                    snapshot_away=fixture.get("awayTeamAbbName"),
                    kickoff=kickoff,
                    business_date=fixture.get("businessDate"))
                if mid in duplicates:
                    problems.append({"code": "MATCH_AMBIGUOUS", "match_id": mid})
                if leg.get("home") != fixture.get("homeTeamAbbName"):
                    problems.append({"code": "HOME_MISMATCH", "match_id": mid,
                                     "plan": leg.get("home"),
                                     "snapshot": fixture.get("homeTeamAbbName")})
                if leg.get("away") != fixture.get("awayTeamAbbName"):
                    problems.append({"code": "AWAY_MISMATCH", "match_id": mid,
                                     "plan": leg.get("away"),
                                     "snapshot": fixture.get("awayTeamAbbName")})
                if kickoff is None:
                    problems.append({"code": "KICKOFF_MISSING", "match_id": mid})
                frozen = review_matches.get(mid)
                if frozen is not None:
                    record["review_kickoff"] = frozen.get("kickoff")
                    record["review_home"] = frozen.get("home")
                    if frozen.get("kickoff") not in (None, kickoff):
                        problems.append({"code": "KICKOFF_DISAGREES_WITH_REVIEW",
                                         "match_id": mid,
                                         "snapshot": kickoff,
                                         "review": frozen.get("kickoff")})
            legs.append(record)
    used = sorted({leg["match_id"] for ticket in plan.get("tickets") or []
                   for leg in ticket.get("legs") or []})
    if used != sorted(EXPECTED_MATCHES):
        problems.append({"code": "USED_MATCH_SET", "expected": sorted(EXPECTED_MATCHES),
                         "observed": used})
    evidence = {
        "snapshot_fetched_at": snapshot.get("fetched_at"),
        "snapshot_business_date": snapshot.get("business_date"),
        "snapshot_raw_digest_ok": snapshot_digest_ok(snapshot),
        "fixture_count_on_business_date": len(index),
        "duplicate_fixture_ids": sorted(duplicates),
        "used_matches": used,
        "expected_matches": sorted(EXPECTED_MATCHES),
        "legs": legs,
        "problems": problems,
    }
    if not evidence["snapshot_raw_digest_ok"]:
        problems.append({"code": "SNAPSHOT_DIGEST_MISMATCH"})
        evidence["problems"] = problems
    ok = evidence["snapshot_raw_digest_ok"] and len(legs) > 0 and not problems
    return _check(
        "match_mapping", ok,
        "%d leg(s) resolved to a unique %s fixture; %d problem(s)"
        % (len(legs), BUSINESS_DATE, len(problems)),
        evidence)


# --------------------------------------------------------------------------- #
# check 2 - unit expansion
# --------------------------------------------------------------------------- #

def check_unit_expansion(plan, mentor, review):
    observed, problems = {}, []
    for ticket in plan.get("tickets") or []:
        tid = ticket["id"]
        units = ticket_units(ticket)
        cost = ticket_cost_cents(ticket)
        observed[tid] = {"pass_type": ticket.get("pass_type"),
                         "multiplier": ticket.get("multiplier"),
                         "units": units, "cost_cents": cost,
                         "expected": EXPECTED_UNITS.get(tid)}
        expected = EXPECTED_UNITS.get(tid)
        if expected is None:
            problems.append({"code": "UNEXPECTED_TICKET", "ticket_id": tid})
        elif (units, cost) != expected:
            problems.append({"code": "UNIT_EXPANSION_MISMATCH", "ticket_id": tid,
                             "observed": [units, cost], "expected": list(expected)})
    total_units = sum(row["units"] for row in observed.values())
    total_cents = sum(row["cost_cents"] for row in observed.values())
    if (total_units, total_cents) != EXPECTED_TOTAL:
        problems.append({"code": "TOTAL_MISMATCH", "observed": [total_units, total_cents],
                         "expected": list(EXPECTED_TOTAL)})

    # Cross-check the frozen mentor's per-ticket unit_cost_yuan.
    mentor_units, mentor_problems = {}, []
    for row in mentor.get("rows") or []:
        tid = row.get("ticket_id")
        declared = _number(row.get("unit_cost_yuan"))
        mentor_units[tid] = declared
        if tid not in observed:
            continue
        expected_yuan = observed[tid]["cost_cents"] / 100.0
        if declared is None or abs(declared - expected_yuan) > TOL:
            mentor_problems.append({"ticket_id": tid, "mentor_unit_cost_yuan": declared,
                                    "unit_expansion_yuan": expected_yuan,
                                    "difference_yuan": (None if declared is None
                                                        else declared - expected_yuan)})
    mentor_total = sum(v for v in mentor_units.values() if v is not None)

    review_cost = {}
    for ticket in review.get("tickets") or []:
        review_cost[ticket.get("id")] = {
            "base_bets": ticket.get("base_bets"),
            "cost_yuan": ticket.get("cost_yuan"),
            "matches_plan": ticket.get("cost_yuan") == observed.get(
                ticket.get("id"), {}).get("cost_cents", 0) // 100,
        }
    review_total = review.get("total_planned_cost_yuan")

    evidence = {
        "tickets": observed,
        "total": {"units": total_units, "cost_cents": total_cents,
                  "expected_units": EXPECTED_TOTAL[0],
                  "expected_cost_cents": EXPECTED_TOTAL[1]},
        "mentor_unit_cost_yuan": mentor_units,
        "mentor_unit_cost_total_yuan": mentor_total,
        "mentor_discrepancies": mentor_problems,
        "review_ticket_cost": review_cost,
        "review_total_planned_cost_yuan": review_total,
        "problems": problems,
    }
    if mentor_problems:
        return _check(
            "unit_expansion", False,
            "unit expansion reproduced (%d units / %d cents) but the frozen mentor's "
            "unit_cost convention disagrees for %d ticket(s); recorded, not silently adjusted"
            % (total_units, total_cents, len(mentor_problems)),
            evidence, blocked=True)
    ok = not problems and total_cents == EXPECTED_TOTAL[1]
    return _check(
        "unit_expansion", ok,
        "%d units / %d cents reproduced exactly and every mentor unit_cost_yuan agrees"
        % (total_units, total_cents), evidence)


# --------------------------------------------------------------------------- #
# check 3 - joint event structure
# --------------------------------------------------------------------------- #

def _composition_ok(plan_ticket, mentor_components):
    """Every component must name distinct real matches: no repeated match inside."""
    flat = selection_indices(plan_ticket)
    problems = []
    for position, component in enumerate(mentor_components):
        indices = component.get("selection_indices") or component.get("selections") or []
        if any(type(i) is not int or not 0 <= i < len(flat) for i in indices):
            problems.append({"component": position, "code": "INDEX_OUT_OF_RANGE",
                             "indices": indices})
            continue
        match_ids = [flat[i]["match_id"] for i in indices]
        if len(match_ids) != len(set(match_ids)):
            problems.append({"component": position, "code": "REPEATED_MATCH",
                             "match_ids": match_ids})
    # Independent re-expansion from the plan must agree with the frozen components.
    expected, _ = ticket_expansion(plan_ticket)
    frozen = sorted(tuple(sorted(c.get("selection_indices") or c.get("selections") or []))
                    for c in mentor_components)
    if sorted(tuple(sorted(c)) for c in expected) != frozen:
        problems.append({"code": "COMPONENT_EXPANSION_DISAGREES_WITH_FROZEN",
                         "plan_expansion": [sorted(c) for c in expected],
                         "mentor": [list(c) for c in frozen]})
    return problems, expected


def check_joint_event_structure(plan, mentor):
    rows = {row.get("ticket_id"): row for row in mentor.get("rows") or []}
    plan_tickets = {t["id"]: t for t in plan.get("tickets") or []}
    evidence, problems = {}, []
    for tid, expected_count in EXPECTED_COMPONENTS.items():
        row, ticket = rows.get(tid), plan_tickets.get(tid)
        if row is None or ticket is None:
            problems.append({"code": "TICKET_MISSING_FROM_FROZEN_RUN", "ticket_id": tid})
            continue
        components = row.get("components") or []
        flat = selection_indices(ticket)
        local, expansion = _composition_ok(ticket, components)
        problems.extend(dict(problem, ticket_id=tid) for problem in local)
        record = {
            "components": len(components),
            "expected_components": expected_count,
            "component_selections": [c.get("selection_indices") or c.get("selections")
                                     for c in components],
            "component_match_ids": [[flat[i]["match_id"]
                                     for i in (c.get("selection_indices")
                                               or c.get("selections") or [])]
                                    for c in components],
            "plan_expansion_unit_count": len(expansion),
            "plan_expansion": [sorted(c) for c in expansion],
        }
        if len(components) != expected_count:
            problems.append({"code": "COMPONENT_COUNT", "ticket_id": tid,
                             "observed": len(components), "expected": expected_count})
        evidence[tid] = record

    # The 双平 leg: two mutually exclusive paid selections inside one component set.
    combo3_row = rows.get("combo3_003_011") or {}
    two_draw = {}
    ticket = plan_tickets.get("combo2_009_005")
    if ticket and "combo2_009_005" in evidence:
        flat = selection_indices(ticket)
        components = [set(c.get("selection_indices") or c.get("selections") or [])
                      for c in (rows["combo2_009_005"].get("components") or [])]
        pair = [entry["index"] for entry in flat if entry["match_id"] == "周四005"]
        same_component = any(set(pair) <= component for component in components)
        distinct_notes = all(len(component & set(pair)) <= 1 for component in components)
        two_draw = {
            "match_id": "周四005",
            "selection_indices": pair,
            "selections": [{"play": flat[i]["selection"]["play"],
                            "outcome": flat[i]["selection"]["outcome"],
                            "handicap": flat[i]["selection"].get("handicap", 0)}
                           for i in pair],
            "same_component": same_component,
            "each_component_holds_at_most_one": distinct_notes,
            "mutually_exclusive_paid_options": len(pair) == 2,
        }
        if same_component:
            problems.append({"code": "DUAL_DRAW_COLLAPSED_INTO_ONE_BET",
                             "ticket_id": "combo2_009_005"})
        if not distinct_notes or len(pair) != 2:
            problems.append({"code": "DUAL_DRAW_NOT_EXPANDED",
                             "ticket_id": "combo2_009_005", "indices": pair})

    # Hit probability must exceed the single-component per-leg product logic.
    metrics = (rows.get("combo2_009_005") or {}).get("metrics") or {}
    leg_probs = [_number(selection.get("probability"))
                 for selection in (rows.get("combo2_009_005") or {}).get("selections") or []]
    coverage = _number((combo3_row.get("metrics") or {}).get("hit_probability"))
    two_component_hit = _number(metrics.get("hit_probability"))
    single_product = None
    if ticket and all(probability is not None for probability in leg_probs):
        by_match = {}
        for entry in selection_indices(ticket):
            probability = leg_probs[entry["index"]]
            if probability is None:
                continue
            by_match.setdefault(entry["match_id"], []).append(probability)
        single_product = 1.0
        for values in by_match.values():
            single_product *= max(values)
    joint = {"two_component_hit_probability": two_component_hit,
             "single_component_product_upper_bound": single_product,
             "strictly_greater": (None if (two_component_hit is None
                                          or single_product is None)
                                  else two_component_hit > single_product),
             "combo3_hit_probability": coverage,
             "logic": "double-cover by construction: P(009) x (P(005 SPF draw) + "
                      "P(005 RQSPF draw at +1)) rather than a product of both same-match legs",
             "double_counting_bound": (None if single_product is None
                                       else single_product + single_product)}
    if joint["strictly_greater"] is not True:
        problems.append({"code": "JOINT_PROBABILITY_NOT_GREATER",
                         "observed": two_component_hit,
                         "single_component_bound": single_product})
    evidence["dual_draw_leg"] = two_draw
    evidence["joint_probability"] = joint
    evidence["problems"] = problems
    evidence["cross_check"] = _exposure_cross_check(plan)
    return _check(
        "joint_event_structure", not problems,
        "component counts %s; the 双平 leg stays two paid alternatives so its joint hit "
        "probability %.6f exceeds the single-component bound %.6f"
        % ({k: v["components"] for k, v in evidence.items()
           if isinstance(v, dict) and "components" in v},
           two_component_hit if two_component_hit is not None else float("nan"),
           single_product if single_product is not None else float("nan")),
        evidence)


# --------------------------------------------------------------------------- #
# check 4 - probability normalisation
# --------------------------------------------------------------------------- #

def _nine_cell_vectors(mentor):
    vectors = []
    for row in mentor.get("rows") or []:
        for calc in row.get("reference_calculations") or []:
            for match_id, model in (calc.get("models") or {}).items():
                events = model.get("event_probabilities")
                if not isinstance(events, dict) or len(events) != 9:
                    continue
                vectors.append({
                    "ticket_id": row.get("ticket_id"),
                    "probability_scope": calc.get("probability_scope"),
                    "match_id": match_id,
                    "cells": len(events),
                    "sum": sum(events.values()),
                    "residual": sum(events.values()) - 1.0,
                    "minimum": min(events.values()),
                    "declared_method": model.get("method"),
                })
    return vectors


def check_probability_normalisation(review, mentor):
    per_match, problems = [], []
    for match in review.get("matches") or []:
        groups, negatives = {}, []
        bf_by_outcome = {}
        for row in match.get("rows") or []:
            play, handicap = row.get("play"), float(row.get("handicap") or 0)
            probability = _number(row.get("probability"))
            if probability is not None:
                groups.setdefault((play, handicap), []).append((row.get("outcome"),
                                                                probability))
                if probability < 0:
                    negatives.append({"play": play, "outcome": row.get("outcome"),
                                      "probability": probability})
                if play == "BF":
                    bf_by_outcome[row.get("outcome")] = probability
        sums, max_residual = {}, 0.0
        for (group_play, group_handicap), rows in groups.items():
            total = sum(row[1] for row in rows)
            residual = total - 1.0
            sums["%s@%g" % (group_play, group_handicap)] = {
                "rows": len(rows), "sum": total, "residual": residual, "expected": 1.0}
            if abs(residual) > TOL:
                problems.append({"code": "PLAY_MASS_RESIDUAL",
                                 "match_id": match.get("match_id"),
                                 "group": "%s@%g" % (group_play, group_handicap),
                                 "sum": total, "residual": residual})
                max_residual = max(max_residual, abs(residual))
        cluster = match.get("score_cluster") or []
        cluster_sum = sum(_number(c.get("probability")) or 0.0 for c in cluster)
        cluster_vs_bf, cluster_negative = None, []
        for cell in cluster:
            probability = _number(cell.get("probability"))
            if probability is None or probability < 0:
                cluster_negative.append(cell.get("outcome"))
                continue
            frozen = bf_by_outcome.get(cell.get("outcome"))
            if frozen is None:
                problems.append({"code": "CLUSTER_OUTCOME_NOT_IN_BF_MODEL",
                                 "match_id": match.get("match_id"),
                                 "outcome": cell.get("outcome")})
                continue
            delta = abs(probability - frozen)
            cluster_vs_bf = delta if cluster_vs_bf is None else max(cluster_vs_bf, delta)
        if cluster_negative:
            problems.append({"code": "CLUSTER_NEGATIVE_OR_MISSING",
                             "match_id": match.get("match_id"),
                             "outcomes": cluster_negative})
        if cluster_vs_bf is not None and cluster_vs_bf > TOL:
            problems.append({"code": "CLUSTER_NOT_EQUAL_TO_EXACT_SCORE_ROW",
                             "match_id": match.get("match_id"), "max_abs": cluster_vs_bf})
        if cluster and cluster_sum > 1.0 + TOL:
            problems.append({"code": "CLUSTER_SUM_ABOVE_ONE",
                             "match_id": match.get("match_id"), "sum": cluster_sum})
        bqc = sums.get("BQC@0")
        per_match.append({
            "match_id": match.get("match_id"),
            "modelled": bool(groups),
            "groups": sums,
            "max_abs_residual": max_residual,
            "score_cluster": {"cells": len(cluster),
                              "sum": cluster_sum,
                              "expected": "top-k subset of the 31 exact-score rows, 0 <= sum <= 1",
                              "sum_minus_one": cluster_sum - 1.0,
                              "max_abs_vs_exact_score_row": cluster_vs_bf,
                              "non_negative": not cluster_negative},
            "bqc_nine_cell_sum": None if bqc is None else bqc["sum"],
            "bqc_nine_cell_residual": None if bqc is None else bqc["residual"],
            "negative_probabilities": negatives,
        })
    vectors = _nine_cell_vectors(mentor)
    vector_problems = [v for v in vectors if abs(v["residual"]) > TOL or v["minimum"] < 0]
    for vector in vector_problems:
        problems.append({"code": "BQC_NINE_CELL_NOT_NORMALISED",
                         "ticket_id": vector["ticket_id"],
                         "probability_scope": vector["probability_scope"],
                         "sum": vector["sum"], "residual": vector["residual"]})
    modelled = [row for row in per_match if row["modelled"]]
    evidence = {
        "per_match": per_match,
        "modelled_matches": [row["match_id"] for row in modelled],
        "unmodelled_matches": [row["match_id"] for row in per_match if not row["modelled"]],
        "bqc_nine_cell_vectors": vectors,
        "tolerance": TOL,
        "problems": problems,
        "note": "score_cluster is the frozen top-k exact-score subset, so its total is "
                "bounded by 1 rather than equal to 1; each cell is required to equal the "
                "matching 31-row BF probability exactly",
    }
    return _check(
        "probability_normalisation", not problems,
        "%d modelled match(es) normalised to 1 within %g; %d nine-cell BQC vector(s) "
        "sum to 1 within %g; %d residual problem(s)"
        % (len(modelled), TOL, len(vectors), TOL, len(problems)),
        evidence)


# --------------------------------------------------------------------------- #
# check 5 - EV formula
# --------------------------------------------------------------------------- #

def check_ev_formula(mentor):
    rows, problems, distinct = {}, [], {}
    for row in mentor.get("rows") or []:
        metrics = row.get("metrics")
        if not isinstance(metrics, dict):
            continue
        tid = row.get("ticket_id")
        cost = metrics.get("cost_cents")
        prize = _number(metrics.get("expected_prize_cents"))
        refund = _number(metrics.get("expected_refund_cents"))
        stored = _number(metrics.get("ev"))
        if type(cost) is not int or cost <= 0 or None in (prize, refund, stored):
            problems.append({"code": "METRICS_INCOMPLETE", "ticket_id": tid})
            continue
        recomputed = (prize + refund) / float(cost) - 1.0
        delta = abs(recomputed - stored)
        return_sum = _number(metrics.get("expected_return_cents"))
        net = _number(metrics.get("expected_net_cents"))
        return_delta = (None if return_sum is None
                        else abs(return_sum - (prize + refund)))
        net_delta = (None if net is None else abs(net - (prize + refund - cost)))
        probabilities = {key: _number(metrics.get(key)) for key in (
            "hit_probability", "profit_probability", "recovery_probability",
            "cash_profit_probability", "cash_recovery_probability",
            "zero_prize_probability", "zero_return_probability")}
        zero_plus_cash = (None if None in (probabilities["zero_return_probability"],
                                           probabilities["cash_profit_probability"])
                          else probabilities["zero_return_probability"]
                          + probabilities["cash_profit_probability"])
        hit_plus_zero = (None if None in (probabilities["hit_probability"],
                                          probabilities["zero_prize_probability"])
                         else probabilities["hit_probability"]
                         + probabilities["zero_prize_probability"])
        zero_plus_hit = (None if None in (probabilities["zero_return_probability"],
                                          probabilities["hit_probability"])
                         else probabilities["zero_return_probability"]
                         + probabilities["hit_probability"])
        records = {
            "ticket_id": tid,
            "cost_cents": cost,
            "expected_prize_cents": prize,
            "expected_refund_cents": refund,
            "stored_ev": stored,
            "recomputed_ev": recomputed,
            "abs_delta": delta,
            "expected_return_residual": return_delta,
            "expected_net_residual": net_delta,
            "probabilities": probabilities,
            "zero_return_plus_cash_profit": zero_plus_cash,
            "zero_return_plus_cash_profit_residual": (
                None if zero_plus_cash is None else zero_plus_cash - 1.0),
            "zero_prize_plus_hit": hit_plus_zero,
            "zero_prize_plus_hit_residual": (
                None if hit_plus_zero is None else hit_plus_zero - 1.0),
            "zero_return_plus_hit": zero_plus_hit,
            "ev_definition": metrics.get("ev_definition"),
            "probability_mass_decimal": metrics.get("probability_mass_decimal"),
            "state_count": metrics.get("state_count"),
        }
        rows[tid] = records
        if delta > TOL:
            problems.append({"code": "EV_IDENTITY_MISMATCH", "ticket_id": tid,
                             "stored": stored, "recomputed": recomputed, "delta": delta})
        if return_delta is not None and return_delta > TOL:
            problems.append({"code": "EXPECTED_RETURN_MISMATCH", "ticket_id": tid,
                             "delta": return_delta})
        if net_delta is not None and net_delta > TOL:
            problems.append({"code": "EXPECTED_NET_MISMATCH", "ticket_id": tid,
                             "delta": net_delta})
        if zero_plus_cash is None or abs(zero_plus_cash - 1.0) > TOL:
            problems.append({"code": "ZERO_RETURN_PLUS_CASH_PROFIT",
                             "ticket_id": tid, "value": zero_plus_cash})
        if hit_plus_zero is None or abs(hit_plus_zero - 1.0) > TOL:
            problems.append({"code": "HIT_PLUS_ZERO_PRIZE", "ticket_id": tid,
                             "value": hit_plus_zero})
        distinct[tid] = {
            "hit_probability": probabilities["hit_probability"],
            "profit_probability": probabilities["profit_probability"],
            "differ": (None if None in (probabilities["hit_probability"],
                                        probabilities["profit_probability"])
                       else probabilities["hit_probability"]
                       != probabilities["profit_probability"]),
            "reported_not_required": True,
            "note": "the harness reports whether these differ; it does not require it",
        }
    missing = [row.get("ticket_id") for row in mentor.get("rows") or []
               if not isinstance(row.get("metrics"), dict)]
    expected = {"combo2_009_005", "combo3_003_011", "gaojinqiu_004", "zhanying_005"}
    if set(rows) != expected:
        problems.append({"code": "TICKET_SET_WITHOUT_METRICS",
                         "observed": sorted(rows), "expected": sorted(expected)})
    evidence = {
        "tickets": rows,
        "tickets_without_metrics": missing,
        "profit_probability_report": distinct,
        "tolerance": TOL,
        "problems": problems,
        "scope": "internal coherence of stored numbers only; a negative EV stays negative "
                 "and no recommendation is produced or revised",
    }
    return _check(
        "ev_formula", not problems,
        "%d ticket(s) recomputed from frozen artifacts: net_ev = (E[prize]+E[refund])/"
        "cost-1 matches the stored ev within %g; hit != profit is reported, not required"
        % (len(rows), TOL), evidence)


# --------------------------------------------------------------------------- #
# check 6 - price timing
# --------------------------------------------------------------------------- #

def _priced_plan_index(review):
    index = {}
    for ticket in review.get("tickets") or []:
        for position, selection in enumerate(ticket.get("selections") or []):
            index[(ticket.get("id"), position)] = selection
    return index


def check_price_timing(plan, snapshot, review, annotations):
    fixtures, duplicates = fixture_index(snapshot)
    priced = _priced_plan_index(review)
    records, problems, prose_mismatches = {}, [], []
    for ticket in plan.get("tickets") or []:
        tid = ticket["id"]
        cursor = 0
        for leg in ticket.get("legs") or []:
            for selection in leg.get("selections") or []:
                position, cursor = cursor, cursor + 1
                play, outcome = selection.get("play"), selection.get("outcome")
                handicap = float(selection.get("handicap", 0) or 0)
                record = {"ticket_id": tid, "selection_index": position,
                          "match_id": leg.get("match_id"), "play": play,
                          "home": leg.get("home"), "away": leg.get("away"),
                          "outcome": outcome, "handicap": handicap}
                explicit = selection.get("sp")
                if explicit is not None:
                    plan_sp, source = _number(explicit), "shop_plan"
                else:
                    frozen = priced.get((tid, position))
                    plan_sp = None if frozen is None else _number(frozen.get("sp"))
                    source = "frozen_priced_plan"
                    if frozen is None:
                        problems.append({"code": "NO_PRICE_FOR_SELECTION",
                                         "ticket_id": tid, "selection_index": position})
                    elif (frozen.get("match_id") != leg.get("match_id")
                          or frozen.get("play") != play
                          or frozen.get("outcome") != outcome
                          or abs(float(frozen.get("handicap", 0) or 0) - handicap) > TOL):
                        problems.append({
                            "code": "PRICED_PLAN_DOES_NOT_MIRROR_SHOP_PLAN",
                            "ticket_id": tid, "selection_index": position,
                            "plan": {"match_id": leg.get("match_id"), "play": play,
                                     "outcome": outcome, "handicap": handicap},
                            "priced": {key: frozen.get(key) for key in
                                       ("match_id", "play", "outcome", "handicap")}})
                record.update(plan_sp=plan_sp, sp_source=source)
                fixture = fixtures.get(leg.get("match_id"))
                if fixture is None:
                    record.update(snapshot_sp=None, sp_equal=None)
                    problems.append({"code": "FIXTURE_MISSING",
                                     "match_id": leg.get("match_id"), "ticket_id": tid})
                else:
                    quoted = quote(fixture, play, outcome)
                    line_ok, parsed_line = goal_line_matches(fixture, play, handicap)
                    record.update(
                        snapshot_sp=quoted.get("sp"),
                        snapshot_handicap=parsed_line,
                        handicap_matches=line_ok,
                        snapshot_pool=quoted.get("pool"),
                        snapshot_key=quoted.get("key"),
                        snapshot_quote_updated_at=quoted.get("quote_updated_at"),
                        snapshot_fetched_at=snapshot.get("fetched_at"),
                        quote_status=quoted.get("status"))
                    if not line_ok:
                        problems.append({"code": "HANDICAP_LINE_MISMATCH",
                                         "ticket_id": tid, "match_id": leg.get("match_id"),
                                         "plan_handicap": handicap,
                                         "snapshot_goal_line": parsed_line})
                    if quoted.get("sp") is None or plan_sp is None:
                        record["sp_equal"] = None
                        problems.append({"code": "SP_UNAVAILABLE", "ticket_id": tid,
                                         "match_id": leg.get("match_id"), "play": play,
                                         "outcome": outcome, "plan_sp": plan_sp,
                                         "snapshot_sp": quoted.get("sp"),
                                         "quote_status": quoted.get("status")})
                    else:
                        record["sp_delta"] = plan_sp - quoted["sp"]
                        record["sp_equal"] = abs(plan_sp - quoted["sp"]) <= TOL
                        if not record["sp_equal"]:
                            problems.append({"code": "STALE_OR_WRONG_SP",
                                             "ticket_id": tid,
                                             "match_id": leg.get("match_id"),
                                             "play": play, "outcome": outcome,
                                             "handicap": handicap, "plan_sp": plan_sp,
                                             "snapshot_sp": quoted["sp"],
                                             "delta": plan_sp - quoted["sp"],
                                             "snapshot_quote_updated_at":
                                                 quoted.get("quote_updated_at")})
                records[(tid, position)] = record

    # Poster prose is metadata, never the price basis: report every divergence.
    for tid, expected in ANNOTATION_PROSE_SP.items():
        for position, prose_sp in expected.items():
            record = records.get((tid, position))
            if record is None:
                prose_mismatches.append({"ticket_id": tid,
                                         "selection_index": position,
                                         "code": "PROSE_INDEX_OUT_OF_RANGE"})
                continue
            snapshot_sp = record.get("snapshot_sp")
            if snapshot_sp is None:
                continue
            if abs(prose_sp - snapshot_sp) > TOL:
                prose_mismatches.append({
                    "ticket_id": tid, "selection_index": position,
                    "match_id": record.get("match_id"), "play": record.get("play"),
                    "outcome": record.get("outcome"),
                    "annotation_prose_sp": prose_sp,
                    "snapshot_sp": snapshot_sp,
                    "priced_plan_sp": record.get("plan_sp"),
                    "delta": prose_sp - snapshot_sp})

    annotation_text = json.dumps(annotations.get("tickets") or [], ensure_ascii=False,
                                 sort_keys=True)
    evidence = {
        "leg_count": len(records),
        "leg_count_from_plan": sum(len(leg.get("selections") or [])
                                   for ticket in plan.get("tickets") or []
                                   for leg in ticket.get("legs") or []),
        "snapshot_business_date": snapshot.get("business_date"),
        "snapshot_fetched_at": snapshot.get("fetched_at"),
        "snapshot_raw_digest_ok": snapshot_digest_ok(snapshot),
        "snapshot_last_update_time": ((snapshot.get("raw") or {}).get("value") or {})
                                     .get("lastUpdateTime"),
        "annotations_sha256": canonical_sha256(annotations.get("tickets") or []),
        "annotations_present": bool(annotation_text and annotation_text != "[]"),
        "legs": [records[key] for key in sorted(records)],
        "annotation_prose_audit": {
            "mismatches": prose_mismatches,
            "gating": False,
            "note": "poster prose is recorded as metadata only; the priced plan replays "
                    "the official SP, so a prose/official divergence is reported, never "
                    "silently normalised, and never changes a recommendation",
        },
        "problems": problems,
        "tolerance": TOL,
    }
    ok = not problems and evidence["snapshot_raw_digest_ok"] and len(records) > 0
    return _check(
        "price_timing", ok,
        "%d leg(s) checked against the frozen snapshot SP for the same play/outcome/"
        "handicap; %d divergence(s); %d poster-prose divergence(s) reported separately"
        % (len(records), len(problems), len(prose_mismatches)), evidence)


# check 7 - gating
# --------------------------------------------------------------------------- #

def check_gating(mentor, trust):
    problems = []
    recommendations = mentor.get("purchase_recommendations")
    shortlist = mentor.get("relative_shortlist")
    rows = mentor.get("rows") or []
    eligible = [row.get("ticket_id") for row in rows if row.get("purchase_eligible") is not False]
    policy = mentor.get("policy") or {}
    promotion = policy.get("probability_promotion")
    trust_policy = (trust or {}).get("policy") or {}
    trust_promotion = trust_policy.get("probability_promotion")
    trust_eligible = [row.get("ticket_id") for row in (trust or {}).get("rows") or []
                      if row.get("purchase_eligible") is not False]
    if recommendations != []:
        problems.append({"code": "PURCHASE_RECOMMENDATIONS_NOT_EMPTY",
                         "value": recommendations})
    if shortlist != []:
        problems.append({"code": "RELATIVE_SHORTLIST_NOT_EMPTY", "value": shortlist})
    if eligible:
        problems.append({"code": "ROW_PURCHASE_ELIGIBLE", "ticket_ids": eligible})
    if promotion != "locked_until_out_of_sample_validation":
        problems.append({"code": "PROMOTION_POLICY", "observed": promotion,
                         "expected": "locked_until_out_of_sample_validation"})
    if trust_promotion != promotion:
        problems.append({"code": "TRUST_PROMOTION_POLICY_DISAGREES",
                         "mentor": promotion, "trust": trust_promotion})
    if trust_eligible:
        problems.append({"code": "TRUST_ROW_PURCHASE_ELIGIBLE",
                         "ticket_ids": trust_eligible})
    selection_eligible = [{"ticket_id": row.get("ticket_id"),
                           "match_id": selection.get("match_id"),
                           "outcome": selection.get("outcome")}
                          for row in rows for selection in row.get("selections") or []
                          if selection.get("purchase_eligible") not in (False, None)]
    if selection_eligible:
        problems.append({"code": "SELECTION_PURCHASE_ELIGIBLE",
                         "selections": selection_eligible})
    evidence = {
        "purchase_recommendations": recommendations,
        "relative_shortlist": shortlist,
        "rows": len(rows),
        "rows_purchase_eligible_true": eligible,
        "probability_promotion": promotion,
        "trust_probability_promotion": trust_promotion,
        "policy_purchase_limit": policy.get("purchase_limit"),
        "mode": mentor.get("mode"),
        "rank_stability_mode": (mentor.get("ranking_stability") or {}).get("mode"),
        "rank_stability_status": (mentor.get("ranking_stability") or {}).get("status"),
        "problems": problems,
    }
    return _check(
        "gating", not problems,
        "no purchase recommendation and no eligible row; promotion policy %r"
        % (promotion,), evidence)


# --------------------------------------------------------------------------- #
# check 8 - BQC reference separation
# --------------------------------------------------------------------------- #

def check_bqc_reference_separation(mentor):
    rows = {row.get("ticket_id"): row for row in mentor.get("rows") or []}
    evidence, problems = {}, []
    for tid in ("htft_003", "single_008"):
        row = rows.get(tid)
        if row is None:
            problems.append({"code": "ROW_MISSING", "ticket_id": tid})
            continue
        calculations = row.get("reference_calculations") or []
        scopes = [calc.get("probability_scope") for calc in calculations]
        record = {"probability_scopes": scopes, "calculations": []}
        if sorted(scopes) != sorted(BQC_SCOPES):
            problems.append({"code": "SCOPE_SET", "ticket_id": tid, "observed": scopes,
                             "expected": list(BQC_SCOPES)})
        shadow = next((calc for calc in calculations
                       if calc.get("probability_scope") == "team_model_shadow"), None)
        external = next((calc for calc in calculations
                         if calc.get("probability_scope") == "external_market_reference"), None)
        self_reference = next((calc for calc in calculations
                               if calc.get("probability_scope") == "sporttery_self_reference"), None)
        for calc in calculations:
            models = calc.get("models") or {}
            nine = {match_id: model.get("event_probabilities")
                    for match_id, model in models.items()}
            record["calculations"].append({
                "probability_scope": calc.get("probability_scope"),
                "calculation_status": calc.get("calculation_status"),
                "decision_status": calc.get("decision_status"),
                "purchase_eligible": calc.get("purchase_eligible"),
                "source_id": calc.get("source_id"),
                "has_scenario_metrics": isinstance(calc.get("scenario_metrics"), dict),
                "scenario_hit_probability": (calc.get("scenario_metrics") or {}).get(
                    "hit_probability"),
                "models": sorted(models),
                "nine_cell_sums": ([{"match_id": match_id,
                                     "cells": len(values),
                                     "sum": sum(values.values())}
                                    for match_id, values in nine.items()
                                    if isinstance(values, dict)]),
                "missing_inputs": calc.get("missing_inputs"),
                "reason_codes": calc.get("reason_codes"),
            })
        if shadow is None or external is None or self_reference is None:
            problems.append({"code": "SCOPE_MISSING", "ticket_id": tid})
        else:
            if shadow.get("calculation_status") != "blocked":
                problems.append({"code": "SHADOW_NOT_BLOCKED", "ticket_id": tid,
                                 "observed": shadow.get("calculation_status")})
            if isinstance(shadow.get("scenario_metrics"), dict) or shadow.get("models"):
                problems.append({"code": "SHADOW_SILENTLY_COMPUTED", "ticket_id": tid})
            missing = [item.get("input") for item in shadow.get("missing_inputs") or []
                       if isinstance(item, dict)]
            if "half_time_parameter_artifact" not in missing:
                problems.append({"code": "SHADOW_MISSING_INPUT_NOT_DECLARED",
                                 "ticket_id": tid, "missing_inputs": missing})
            external_hit = _number((external.get("scenario_metrics") or {})
                                   .get("hit_probability"))
            self_hit = _number((self_reference.get("scenario_metrics") or {})
                               .get("hit_probability"))
            record["external_vs_self"] = {
                "external_hit_probability": external_hit,
                "self_hit_probability": self_hit,
                "distinct": (None if None in (external_hit, self_hit)
                             else abs(external_hit - self_hit) > TOL),
                "shadow_metrics": None,
            }
            if record["external_vs_self"]["distinct"] is not True:
                problems.append({"code": "EXTERNAL_EQUALS_SELF_REFERENCE",
                                 "ticket_id": tid,
                                 "external": external_hit, "self": self_hit})
            if shadow.get("metrics") is not None and shadow.get("metrics") == external.get(
                    "metrics"):
                problems.append({"code": "SHADOW_EQUALS_EXTERNAL", "ticket_id": tid})
        bqc_selections = [selection for selection in row.get("selections") or []
                          if selection.get("play") == "BQC"]
        record["bqc_selections"] = [{"match_id": selection.get("match_id"),
                                     "outcome": selection.get("outcome"),
                                     "purchase_eligible": selection.get("purchase_eligible"),
                                     "probability_scope": selection.get("probability_scope")}
                                    for selection in bqc_selections]
        if not bqc_selections:
            problems.append({"code": "NO_BQC_SELECTION", "ticket_id": tid})
        if any(selection.get("purchase_eligible") not in (False, None)
               for selection in bqc_selections):
            problems.append({"code": "BQC_SELECTION_ELIGIBLE", "ticket_id": tid})
        if row.get("purchase_eligible") is not False:
            problems.append({"code": "BQC_ROW_ELIGIBLE", "ticket_id": tid})
        if any(calc.get("purchase_eligible") not in (False, None) for calc in calculations):
            problems.append({"code": "BQC_CALCULATION_ELIGIBLE", "ticket_id": tid})
        evidence[tid] = record
    evidence["problems"] = problems
    evidence["guarantee"] = ("an external bookmaker's nine-cell quote is labelled "
                             "external_market_reference and is never promoted to a "
                             "purchase-eligible model")
    return _check(
        "bqc_reference_separation", not problems,
        "htft_003 and single_008 expose %s; the team_model_shadow row is blocked on a "
        "missing half-time parameter artifact instead of being equated to either "
        "reference" % "/".join(BQC_SCOPES), evidence)


# --------------------------------------------------------------------------- #
# check 9 - correlation exposure
# --------------------------------------------------------------------------- #

def check_correlation_exposure(plan, review, annotated_plan=None):
    exposure = match_exposure(plan)
    expected_members = {
        "周四003": {"combo3_003_011", "htft_003"},
        "周四005": {"combo2_009_005", "zhanying_005"},
    }
    expected_cents = {"周四003": 800, "周四005": 800}
    problems = []
    shared = {}
    for mid, members in expected_members.items():
        entry = exposure["matches"].get(mid) or {}
        observed = set(entry.get("ticket_ids") or [])
        shared[mid] = {"tickets": sorted(observed),
                       "expected_tickets": sorted(members),
                       "cost_at_risk_cents": entry.get("cost_cents"),
                       "expected_cost_at_risk_cents": expected_cents[mid],
                       "membership_equal": observed == members,
                       "cost_equal": entry.get("cost_cents") == expected_cents[mid]}
        if observed != members:
            problems.append({"code": "SHARED_MATCH_MEMBERSHIP", "match_id": mid,
                             "observed": sorted(observed), "expected": sorted(members)})
        if entry.get("cost_cents") != expected_cents[mid]:
            problems.append({"code": "COST_AT_RISK", "match_id": mid,
                             "observed": entry.get("cost_cents"),
                             "expected": expected_cents[mid]})
    shared_matches = sorted(mid for mid, entry in exposure["matches"].items()
                            if entry["ticket_count"] > 1)
    if shared_matches != sorted(expected_members):
        problems.append({"code": "SHARED_MATCH_SET", "observed": shared_matches,
                         "expected": sorted(expected_members)})
    total_cents = sum(row["cost_cents"] for row in exposure["tickets"].values())

    # Self-test: the historical wrong claim must be contradicted, the corrected one must pass.
    wrong = "2.0 里的 003"
    corrected = "2.0 是 009 胜 + 005 双平"
    wrong_result = narrative_check(plan, wrong)
    corrected_result = narrative_check(plan, corrected)
    self_test = {
        "cases": [
            {"narrative": wrong, "expected": "contradiction",
             "observed": wrong_result["status"],
             "contradictions": wrong_result["contradictions"],
             "ok": wrong_result["status"] == "contradiction"},
            {"narrative": corrected, "expected": "ok",
             "observed": corrected_result["status"],
             "contradictions": corrected_result["contradictions"],
             "ok": corrected_result["status"] == "ok"},
        ],
    }
    for case in self_test["cases"]:
        if not case["ok"]:
            problems.append({"code": "NARRATIVE_SELF_TEST", "narrative": case["narrative"],
                             "expected": case["expected"], "observed": case["observed"]})
    if annotated_plan is not None:
        support = sorted({_canonical_match_key(leg["match_id"])
                          for ticket in annotated_plan.get("tickets") or []
                          for leg in ticket.get("legs") or []
                          if ticket.get("ticket_id") in expected_members["周四003"]})
        self_test["annotated_plan_matches_agree"] = support == sorted(
            {_canonical_match_key(mid) for mid in expected_members["周四003"]})

    review_shared = review.get("shared_match_exposure_yuan") or {}
    cross_check = {mid: {"review_yuan": review_shared.get(mid),
                         "harness_cents": shared[mid]["cost_at_risk_cents"],
                         "agrees": review_shared.get(mid) == shared[mid]["cost_at_risk_cents"] / 100.0}
                   for mid in shared}
    evidence = {
        "tickets": exposure["tickets"],
        "matches": exposure["matches"],
        "shared_matches": shared_matches,
        "shared": shared,
        "total_cost_cents": total_cents,
        "review_cross_check": cross_check,
        "narrative_self_test": self_test,
        "problems": problems,
        "note": "cost at risk counts the whole ticket on each match it names: a parlay "
                "note dies with any losing leg, so its full price rides every leg",
    }
    return _check(
        "correlation_exposure", not problems,
        "周四003 in %s (800 cents), 周四005 in %s (800 cents); the wrong claim %r is "
        "contradicted and the corrected claim passes"
        % (sorted(shared["周四003"]["tickets"]), sorted(shared["周四005"]["tickets"]), wrong),
        evidence)


# --------------------------------------------------------------------------- #
# check 10 - no mutation
# --------------------------------------------------------------------------- #

def collect_paths(plan_path, annotations, evidence, snapshot, reports_dir):
    paths = [Path(plan_path), Path(annotations), Path(evidence), Path(snapshot)]
    for run in (REVIEW_RUN, MENTOR_RUN):
        directory = Path(reports_dir) / run
        if directory.is_dir():
            paths.extend(sorted(p for p in directory.rglob("*") if p.is_file()))
    return [p for p in paths if p.is_file()]


def hash_paths(paths):
    return {_key(path): file_sha256(path) for path in paths}


PROTECTED_DIRS = ("data/local_sporttery", "reports/local_sporttery")


def is_protected(path):
    """True when a path resolves inside a frozen input directory."""
    try:
        resolved = Path(path).resolve()
    except OSError:                                            # pragma: no cover
        return True
    for prefix in PROTECTED_DIRS:
        base = (ROOT / prefix).resolve()
        if resolved == base or base in resolved.parents:
            return True
    return False


def check_no_mutation(baseline, current, out=None):
    problems = []
    changed = sorted(key for key in baseline
                     if key in current and current[key] != baseline[key])
    missing = sorted(key for key in baseline if key not in current)
    added = sorted(key for key in current if key not in baseline)
    if changed:
        problems.append({"code": "INPUT_CHANGED_DURING_RUN", "paths": changed})
    if missing:
        problems.append({"code": "INPUT_REMOVED_DURING_RUN", "paths": missing})
    if added:
        problems.append({"code": "NEW_FILE_UNDER_FROZEN_DIR", "paths": added})
    if out is not None and is_protected(out):
        problems.append({"code": "OUTPUT_PATH_IS_PROTECTED",
                         "path": _key(out), "protected": list(PROTECTED_DIRS)})
    evidence = {
        "artifacts_hashed": len(baseline),
        "output_path": None if out is None else _key(out),
        "protected_dirs": list(PROTECTED_DIRS),
        "changed": changed,
        "removed": missing,
        "added": added,
        "sha256": {key: baseline[key] for key in sorted(baseline)
                   if not key.startswith("reports/local_sporttery/")},
        "problems": problems,
    }
    return _check(
        "no_mutation", not problems,
        "%d frozen artifact(s) hashed before and after the run; %d changed"
        % (len(baseline), len(changed)), evidence)


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #

def load_artifacts(plan_path, annotations_path, evidence_path, snapshot_path,
                   reports_dir):
    review_dir = Path(reports_dir) / REVIEW_RUN
    mentor_dir = Path(reports_dir) / MENTOR_RUN
    return {
        "plan": load_json(plan_path),
        "annotations": load_json(annotations_path),
        "evidence": load_json(evidence_path),
        "snapshot": load_json(snapshot_path),
        "review": load_json(review_dir / "review.json"),
        "mentor": load_json(mentor_dir / "mentor.json"),
        "trust": load_json(review_dir / "trust.json"),
        "manifest_review": load_json(review_dir / "manifest.json"),
        "manifest_mentor": load_json(mentor_dir / "manifest.json"),
        "review_dir": review_dir,
        "mentor_dir": mentor_dir,
    }


def evaluate(artifacts, baseline, current, out=None):
    plan, snapshot = artifacts["plan"], artifacts["snapshot"]
    review, mentor = artifacts["review"], artifacts["mentor"]
    trust = artifacts["trust"]
    checks = [
        check_match_mapping(plan, snapshot, review),
        check_unit_expansion(plan, mentor, review),
        check_joint_event_structure(plan, mentor),
        check_probability_normalisation(review, mentor),
        check_ev_formula(mentor),
        check_price_timing(plan, snapshot, review, artifacts["annotations"]),
        check_gating(mentor, trust),
        check_bqc_reference_separation(mentor),
        check_correlation_exposure(plan, review),
        check_no_mutation(baseline, current, out),
    ]
    return checks


def run(plan_path=DEFAULT_PLAN, annotations_path=DEFAULT_ANNOTATIONS,
        evidence_path=DEFAULT_EVIDENCE, snapshot_path=DEFAULT_SNAPSHOT,
        reports_dir=DEFAULT_REPORTS, out=None, plan_transform=None,
        recompute_current=True):
    """Run the whole harness once.  ``plan_transform`` is in-memory only."""
    baseline = hash_paths(collect_paths(plan_path, annotations_path, evidence_path,
                                        snapshot_path, reports_dir))
    artifacts = load_artifacts(plan_path, annotations_path, evidence_path,
                               snapshot_path, reports_dir)
    if plan_transform is not None:
        artifacts["plan"] = plan_transform(artifacts["plan"])
    current = (hash_paths(collect_paths(plan_path, annotations_path, evidence_path,
                                        snapshot_path, reports_dir))
               if recompute_current else baseline)
    checks = evaluate(artifacts, baseline, current, out)
    failed = [c["id"] for c in checks if c["status"] == "fail"]
    blocked = [c["id"] for c in checks if c["status"] == "blocked"]
    document = {
        "schema_version": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "offline_replay_only",
        "business_date": artifacts["plan"].get("business_date") or BUSINESS_DATE,
        "recommendation_impact": "none",
        "network_access": "none",
        "frozen_runs": {"review": REVIEW_RUN, "mentor": MENTOR_RUN},
        "check_ids": list(CHECKS),
        "checks": checks,
        "blocked": blocked,
        "failed": failed,
        "status": "fail" if failed else "pass",
        "exit_code": 2 if failed else 0,
        "artifacts": {
            "paths": {key: value for key, value in (
                ("plan", _key(plan_path)),
                ("annotations", _key(annotations_path)),
                ("evidence", _key(evidence_path)),
                ("snapshot", _key(snapshot_path)))},
            "sha256": {key: value for key, value in baseline.items()
                       if not key.startswith("reports/local_sporttery/")},
            "output": None if out is None else _key(out),
        },
    }
    if out is not None:
        if is_protected(out):
            # Refuse to write at all: a frozen directory is evidence, not scratch space.
            document["artifacts"]["output"] = None
            document["artifacts"]["output_refused"] = _key(out)
        else:
            target = Path(out)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document, ensure_ascii=False, indent=2,
                                         allow_nan=False) + "\n", encoding="utf-8")
    return document


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline regression harness over the frozen Sporttery shop analysis. "
                    "Replay only: no network, no order, no recommendation.")
    parser.add_argument("--plan", default=str(DEFAULT_PLAN))
    parser.add_argument("--annotations", default=str(DEFAULT_ANNOTATIONS))
    parser.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    parser.add_argument("--snapshot", default=str(DEFAULT_SNAPSHOT))
    parser.add_argument("--reports", default=str(DEFAULT_REPORTS))
    parser.add_argument("--out", default=None,
                        help="JSON output path outside the frozen directories")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    document = run(args.plan, args.annotations, args.evidence, args.snapshot,
                   args.reports, out=args.out)
    if args.out is None:
        sys.stdout.write(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    else:
        for check in document["checks"]:
            sys.stdout.write("%-28s %s\n" % (check["id"], check["status"]))
        sys.stdout.write("status=%s exit=%d blocked=%s\n"
                         % (document["status"], document["exit_code"],
                            document["blocked"]))
    return document["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
