"""Machine-checkable ticket exposure, joint-event structure, and narrative audit.

Pure functions only: this module opens no file, writes nothing, and never places
an order.  It exists because a hand-written summary once claimed that a match
appeared on a ticket that never contained it, and nothing in the pipeline could
catch that contradiction.  Everything here is derived from the shop plan itself,
so a report can be diffed against a computed fact instead of a recollection.

Units follow the plan's real structure:

* ``pass_type == 'Single'`` (also ``'单关'``): one unit per selection, because
  each selection is its own note.
* any parlay: one unit per combination of selections across legs, i.e. the
  product of per-leg selection counts.  A "双平"-style leg carrying two
  alternative selections therefore costs two units -- alternatives are never
  collapsed, because both notes are actually bought.
"""

from __future__ import annotations

import itertools
import math
import re

__all__ = [
    "NOTE_CENTS",
    "TICKET_FAMILY_LABELS",
    "ASSUMPTIONS",
    "match_exposure",
    "joint_event_structure",
    "audit_narrative",
    "correlation_summary",
]

NOTE_CENTS = 200
"""One note costs 2 yuan = 200 cents before any multiplier is applied."""

TICKET_FAMILY_LABELS = {
    "single": "单关",
    "combo2": "2.0",
    "combo3": "3.0",
    "zhanying": "战鹰",
    "two_three": "战鹰",
    "gaojinqiu": "高进球",
    "three_four": "高进球",
    "htft": "半全场",
    "bqc": "半全场",
}
"""Poster families used by the shop, keyed by the leading token of the ticket id.

Only a label mapping: no probability, price or settlement meaning lives here.
"""

ASSUMPTIONS = [
    "cross_match_independence_is_approximation",
    "same_match_selections_are_correlated_by_construction",
]
"""Disclosed limits of every cash figure this module reports."""

MATCH_LABEL_GAP = 24
"""Maximum character gap between a ticket label and a match label for attribution.

Anything further apart is treated as unrelated prose rather than a claim.
"""

_NEGATIONS = ("没有", "不含", "不包括", "并非", "不属于", "未含")
_MATCH_TOKEN = re.compile(
    r"(?:周|星期)[一二三四五六日天][0-9]{1,3}"  # 周四003
    r"|(?<![0-9.周一二三四五六日天])[0-9]{3}(?![0-9.])"  # bare 003, never 2.0 / 0034
)
_SENTENCE_SPLIT = re.compile(r"[。；;！？\n]")


# --------------------------------------------------------------------------- #
# plan normalisation and validation
# --------------------------------------------------------------------------- #

def _family_label(ticket_id):
    return TICKET_FAMILY_LABELS.get(str(ticket_id).split("_")[0].strip().lower())


def _selection(row):
    if not isinstance(row, dict):
        raise ValueError("SELECTION_MISSING")
    play, outcome = row.get("play"), row.get("outcome")
    if not isinstance(play, str) or not play.strip():
        raise ValueError("SELECTION_MISSING")
    if not isinstance(outcome, str) or not outcome.strip():
        raise ValueError("SELECTION_MISSING")
    handicap = row.get("handicap", 0)
    if isinstance(handicap, bool) or not isinstance(handicap, (int, float)):
        raise ValueError("HANDICAP_INVALID")
    if not math.isfinite(handicap):
        raise ValueError("HANDICAP_INVALID")
    return {"play": play.strip(), "outcome": outcome.strip(), "handicap": handicap}


def _leg(row, ticket_id):
    if not isinstance(row, dict):
        raise ValueError("LEG_MISSING_MATCH_ID")
    match_id = row.get("match_id")
    if not isinstance(match_id, str) or not match_id.strip():
        raise ValueError("LEG_MISSING_MATCH_ID")
    match_id = match_id.strip()
    selections = row.get("selections")
    if not isinstance(selections, list) or not selections:
        raise ValueError("SELECTION_MISSING")
    legs_selections = [_selection(s) for s in selections]
    home, away = row.get("home"), row.get("away")
    return {
        "match_id": match_id,
        "home": home.strip() if isinstance(home, str) else None,
        "away": away.strip() if isinstance(away, str) else None,
        "selections": legs_selections,
        "label": row.get("label") if isinstance(row.get("label"), str) else None,
    }


def _multiplier(ticket):
    value = ticket.get("multiplier", 1)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("MULTIPLIER_INVALID")
    return value


def _normalise(plan):
    """Return validated ticket records; every failure is a documented code."""
    if not isinstance(plan, dict):
        raise ValueError("PLAN_NOT_OBJECT")
    tickets = plan.get("tickets")
    if not isinstance(tickets, list) or not tickets:
        raise ValueError("TICKETS_MISSING")
    out, seen = [], set()
    for raw in tickets:
        if not isinstance(raw, dict):
            raise ValueError("TICKET_ID_MISSING")
        ticket_id = raw.get("id")
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("TICKET_ID_MISSING")
        ticket_id = ticket_id.strip()
        if ticket_id in seen:
            raise ValueError("TICKET_ID_DUPLICATE")
        seen.add(ticket_id)
        pass_type = raw.get("pass_type")
        if not isinstance(pass_type, str) or not pass_type.strip():
            raise ValueError("PASS_TYPE_MISSING")
        pass_type = pass_type.strip()
        legs = raw.get("legs")
        if not isinstance(legs, list) or not legs:
            raise ValueError("LEG_MISSING_MATCH_ID")
        normalised_legs = [_leg(leg, ticket_id) for leg in legs]
        label = raw.get("label")
        label = label.strip() if isinstance(label, str) and label.strip() else None
        labels = [label] if label else []
        for alias in (raw.get("series_title"), _family_label(ticket_id)):
            if isinstance(alias, str) and alias.strip() and alias.strip() not in labels:
                labels.append(alias.strip())
        out.append({
            "id": ticket_id,
            "pass_type": pass_type,
            "single": pass_type.strip().lower().replace(" ", "") in ("single", "单关", "singlepass"),
            "multiplier": _multiplier(raw),
            "legs": normalised_legs,
            "label": label or (labels[0] if labels else None),
            "labels": labels or [ticket_id],
        })
    return out


def _units(ticket):
    if ticket["single"]:
        return sum(len(leg["selections"]) for leg in ticket["legs"])
    count = 1
    for leg in ticket["legs"]:
        count *= len(leg["selections"])
    return count


# --------------------------------------------------------------------------- #
# exposure
# --------------------------------------------------------------------------- #

def match_exposure(plan):
    """Units, cash and per-match membership of every ticket in ``plan``.

    ``cost_cents`` on a match is the whole ticket cost of each ticket that names
    the match, not a per-leg share: a parlay note dies with any losing leg, so
    its full price is at risk on that match.  Shared matches are therefore
    counted in more than one match bucket; the ticket total is the honest sum.
    """
    tickets = _normalise(plan)
    by_ticket, matches = {}, {}
    for ticket in tickets:
        mid_list = [leg["match_id"] for leg in ticket["legs"]]
        match_ids = sorted(set(mid_list))
        if len(match_ids) != len(mid_list):
            raise ValueError("REPEATED_MATCH_IN_TICKET")
        units = _units(ticket)
        cost = units * NOTE_CENTS * ticket["multiplier"]
        record = {"match_ids": match_ids, "units": units, "cost_cents": cost}
        if ticket["label"]:
            record["label"] = ticket["label"]
        by_ticket[ticket["id"]] = record
        for match_id in match_ids:
            entry = matches.setdefault(match_id, {
                "ticket_ids": [], "cost_cents": 0, "unit_cost_cents": 0,
            })
            entry["ticket_ids"].append(ticket["id"])
            entry["cost_cents"] += cost
            entry["unit_cost_cents"] += NOTE_CENTS * ticket["multiplier"]
    for entry in matches.values():
        entry["ticket_ids"] = sorted(entry["ticket_ids"])
        entry["ticket_count"] = len(entry["ticket_ids"])
    return {
        "tickets": by_ticket,
        "matches": matches,
        "shared_matches": sorted(m for m, e in matches.items() if e["ticket_count"] > 1),
        "independent_matches": sorted(m for m, e in matches.items() if e["ticket_count"] == 1),
    }


# --------------------------------------------------------------------------- #
# joint structure
# --------------------------------------------------------------------------- #

def _leg_label(leg):
    if leg["label"]:
        return leg["label"]
    parts = [leg["match_id"]]
    if leg["home"] and leg["away"]:
        parts.append(f"{leg['home']}VS{leg['away']}")
    parts.append("/".join(
        f"{s['play']}{s['outcome']}"
        + (f"({s['handicap']:g})" if s["handicap"] else "")
        for s in leg["selections"]))
    return " ".join(parts)


def _selection_fields(selection):
    return {"play": selection["play"], "outcome": selection["outcome"],
            "handicap": selection["handicap"]}


def joint_event_structure(plan):
    """Which tickets ride the same match, and whether they share a selection.

    ``shares_selection_with`` is only filled when the same real match carries the
    same ``(play, outcome, handicap)``.  Tickets that merely name the same match
    with different selections land in ``same_match_different_selection``; they
    are still correlated through the shared score, but they are not duplicates.
    """
    tickets = _normalise(plan)
    structure = {}
    for ticket in tickets:
        structure[ticket["id"]] = {
            "pass_type": ticket["pass_type"],
            "legs": [{"match_id": leg["match_id"],
                      "selection_count": len(leg["selections"]),
                      "label": _leg_label(leg)} for leg in ticket["legs"]],
            "combination_count": _units(ticket),
            "shares_selection_with": [],
            "same_match_different_selection": [],
        }
    for a, b in itertools.combinations(tickets, 2):
        for leg_a in a["legs"]:
            for leg_b in b["legs"]:
                if leg_a["match_id"] != leg_b["match_id"]:
                    continue
                shared = [sa for sa in leg_a["selections"]
                          if any(_selection_fields(sa) == _selection_fields(sb)
                                 for sb in leg_b["selections"])]
                for selection in shared:
                    for source, target in ((a, b), (b, a)):
                        structure[target["id"]]["shares_selection_with"].append({
                            "ticket_id": source["id"],
                            "match_id": leg_a["match_id"],
                            "selection": selection["outcome"],
                            "play": selection["play"],
                        })
                if not shared:
                    for source, target in ((a, b), (b, a)):
                        other = leg_b if source is a else leg_a
                        mine = leg_a if source is a else leg_b
                        structure[target["id"]]["same_match_different_selection"].append({
                            "ticket_id": source["id"],
                            "match_id": leg_a["match_id"],
                            "selections": [_selection_fields(s) for s in mine["selections"]],
                            "their_selections": [_selection_fields(s) for s in other["selections"]],
                        })
    for record in structure.values():
        record["shares_selection_with"].sort(
            key=lambda r: (r["ticket_id"], r["match_id"], r["play"], r["selection"]))
        record["same_match_different_selection"].sort(key=lambda r: (r["ticket_id"], r["match_id"]))
    return structure


# --------------------------------------------------------------------------- #
# narrative audit
# --------------------------------------------------------------------------- #

def _canonical_match_key(label):
    digits = re.sub(r"[^0-9]", "", label)
    return str(int(digits)) if digits else ""


def _label_groups(tickets):
    groups = {}
    for ticket in tickets:
        keys = {_canonical_match_key(leg["match_id"]) for leg in ticket["legs"]}
        labels = sorted(leg["match_id"] for leg in ticket["legs"])
        for label in ticket["labels"]:
            entry = groups.setdefault(label, {"ticket_ids": [], "matches": set(),
                                              "match_labels": []})
            entry["ticket_ids"].append(ticket["id"])
            entry["matches"] |= keys
            entry["match_labels"] = sorted(set(entry["match_labels"]) | set(labels))
    return groups


def _sentences(text):
    return [part.strip() for part in _SENTENCE_SPLIT.split(text) if part.strip()]


def _match_tokens(sentence):
    return [(m.start(), m.end(), m.group(0), _canonical_match_key(m.group(0)))
            for m in _MATCH_TOKEN.finditer(sentence)]


def _attribution(sentence, match_start, match_end, tickets):
    """Nearest ticket mention, or ``None`` when the claim is ambiguous."""
    gaps = []
    for start, end, label in tickets:
        gap = match_start - end if end <= match_start else start - match_end
        if gap >= 0:
            gaps.append((gap, label, start, end))
    if not gaps:
        return None
    best = min(gap for gap, _, _, _ in gaps)
    winners = [g for g in gaps if g[0] == best]
    if len({g[1] for g in winners}) > 1:
        return None
    if best > MATCH_LABEL_GAP:
        return None
    return winners[0]


def _between(sentence, a_start, a_end, b_start, b_end):
    return sentence[min(a_end, b_end):max(a_start, b_start)]


def audit_narrative(plan, text):
    """Check a human summary against the computed per-ticket match sets.

    Both directions are covered: ``"<ticket>" ... 周四NNN`` and ``周四NNN ...
    "<ticket>"``.  The nearest ticket label wins, only when no other ticket label
    sits between the two mentions, when the gap is short and when no negation
    word intervenes -- otherwise the sentence is left alone.  A match label that
    is mentioned as belonging to some *other* ticket is therefore never flagged.
    """
    if not isinstance(text, str):
        raise ValueError("NARRATIVE_NOT_TEXT")
    groups = _label_groups(_normalise(plan))
    contradictions, checked = [], 0
    seen = set()
    for sentence in _sentences(text):
        tickets = [(m.start(), m.end(), label)
                   for label in groups for m in re.finditer(re.escape(label), sentence)]
        matches = _match_tokens(sentence)
        if not tickets or not matches:
            continue
        checked += 1
        for start, end, raw, key in matches:
            ticket_hit = _attribution(sentence, start, end, tickets)
            if ticket_hit is None:
                continue
            _, label, t_start, t_end = ticket_hit
            between = _between(sentence, start, end, t_start, t_end)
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
                "actual_matches": list(groups[label]["match_labels"]),
                "quote": sentence,
            })
    contradictions.sort(key=lambda r: (r["ticket_label"], r["claimed_match"], r["quote"]))
    return {
        "status": "contradiction" if contradictions else "ok",
        "contradictions": contradictions,
        "narratives_checked": checked,
    }


# --------------------------------------------------------------------------- #
# correlation / concentration summary
# --------------------------------------------------------------------------- #

def correlation_summary(plan):
    """Deterministic, human-checkable lines about single-match concentration."""
    exposure = match_exposure(plan)
    tickets, matches = exposure["tickets"], exposure["matches"]
    total = sum(record["cost_cents"] for record in tickets.values())
    rows, lines = {}, []
    lines.append(f"总成本 {total} 分（{total / 100:.2f} 元），"
                 f"共 {len(tickets)} 张票，覆盖 {len(matches)} 场比赛。")
    for match_id in exposure["shared_matches"]:
        entry = matches[match_id]
        fraction = (entry["cost_cents"] / total) if total else 0.0
        rows[match_id] = {
            "ticket_ids": entry["ticket_ids"],
            "ticket_count": entry["ticket_count"],
            "unit_cost_cents": entry["unit_cost_cents"],
            "cost_cents": entry["cost_cents"],
            "cost_fraction": round(fraction, 6),
            "max_simultaneous_loss_cents": entry["cost_cents"],
            "shared": True,
        }
        lines.append(
            f"{match_id}：{entry['ticket_count']} 张票（{'、'.join(entry['ticket_ids'])}）"
            f"共 {entry['cost_cents']} 分，占总额 {fraction * 100:.2f}%；"
            f"该场按相关选择反向结算时最大同时损失 {entry['cost_cents']} 分（整票作废计）。")
    for match_id in exposure["independent_matches"]:
        entry = matches[match_id]
        rows[match_id] = {
            "ticket_ids": entry["ticket_ids"],
            "ticket_count": entry["ticket_count"],
            "unit_cost_cents": entry["unit_cost_cents"],
            "cost_cents": entry["cost_cents"],
            "cost_fraction": round(entry["cost_cents"] / total, 6) if total else 0.0,
            "max_simultaneous_loss_cents": entry["cost_cents"],
            "shared": False,
        }
        lines.append(f"{match_id}：仅 {entry['ticket_ids'][0]} 一张票，"
                     f"{entry['cost_cents']} 分，不与其他票共享该场。")
    lines.append("假设：不同比赛之间按独立近似；同一场比赛内的不同选择天然相关，"
                 "不能当作彼此独立的命中机会，也不能把共享场次的金额重复相加为总成本。")
    return {
        "lines": lines,
        "matches": rows,
        "shared_matches": list(exposure["shared_matches"]),
        "independent_matches": list(exposure["independent_matches"]),
        "total_cost_cents": total,
        "cost_fraction_basis": "ticket cost",
        "max_simultaneous_loss_basis": "whole ticket forfeited when one leg loses",
        "assumptions": list(ASSUMPTIONS),
    }
