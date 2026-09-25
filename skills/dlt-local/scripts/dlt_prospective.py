"""Local DLT target evidence and append-only *research* scoring.

No network, credentials, prediction-code execution, purchase ledger or payout
calculation lives here.  A hash binds a manually extracted statement to bytes;
it does not authenticate that statement against an official server.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


VERSION = "dlt-prospective-v2.1"
BEIJING = ZoneInfo("Asia/Shanghai")
STORE_MARKER = "dlt_research_scores.json"
STORE_DEFINITION = {
    "schema": VERSION,
    "kind": "append_only_dlt_research_scores",
    "actual_purchase_ledger": False,
    "payouts_calculated": False,
}


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _time(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not re.search(r"T.*(?:Z|[+-]\d{2}:\d{2})$", value):
        raise ValueError(label + "_TIMEZONE_REQUIRED")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(label + "_INVALID") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(label + "_TIMEZONE_REQUIRED")
    return parsed.astimezone(timezone.utc)


def _issue_day(issue: Any, day: Any) -> tuple[str, date]:
    if not isinstance(issue, str) or not re.fullmatch(r"\d{5}", issue) or int(issue[2:]) < 1:
        raise ValueError("INVALID_ISSUE")
    try:
        parsed = date.fromisoformat(day)
    except (ValueError, TypeError) as exc:
        raise ValueError("INVALID_DRAW_DATE") from exc
    if parsed.year < 2007 or parsed.year % 100 != int(issue[:2]):
        raise ValueError("ISSUE_DATE_MISMATCH")
    return issue, parsed


def _ticket(value: Any) -> dict[str, list[int]]:
    if not isinstance(value, Mapping):
        raise ValueError("INVALID_TICKET")
    result = {}
    for zone, count, limit in (("front", 5, 35), ("back", 2, 12)):
        nums = value.get(zone)
        if (not isinstance(nums, list) or len(nums) != count or
                any(type(n) is not int or not 1 <= n <= limit for n in nums) or
                len(set(nums)) != count):
            raise ValueError("INVALID_" + zone.upper())
        result[zone] = sorted(nums)
    return result


def _draw(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("INVALID_DRAW_ROW")
    issue, day = _issue_day(value.get("issue"), value.get("date"))
    return {"issue": issue, "date": day.isoformat(), **_ticket(value)}


def _hash(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(label + "_HASH_INVALID")
    return value


def _source(evidence: Any, cutoff: datetime, *, official: bool,
            label: str) -> dict[str, Any]:
    if not isinstance(evidence, Mapping):
        raise ValueError(label + "_EVIDENCE_MISSING")
    url = evidence.get("url")
    if not isinstance(url, str):
        raise ValueError(label + "_SOURCE_URL_INVALID")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(label + "_SOURCE_URL_INVALID")
    host = parsed.hostname.lower()
    official_host = any(host == h or host.endswith("." + h)
                        for h in ("lottery.gov.cn", "sporttery.cn"))
    if ((official and evidence.get("source") != "official") or
            ((official or evidence.get("source") == "official") and not official_host)):
        raise ValueError(label + "_OFFICIAL_SOURCE_REQUIRED")
    if not evidence.get("source"):
        raise ValueError(label + "_SOURCE_MISSING")
    sha = _hash(evidence.get("sha256"), label + "_SOURCE")
    fetched = _time(evidence.get("fetched_at"), label + "_FETCHED_AT")
    if fetched > cutoff:
        raise ValueError(label + "_FETCHED_AFTER_CUTOFF")
    published = evidence.get("source_published_at")
    first_seen = evidence.get("first_observed_at")
    if published is not None and _time(published, label + "_PUBLISHED_AT") > fetched:
        raise ValueError(label + "_PUBLISHED_AFTER_FETCH")
    if first_seen is not None and _time(first_seen, label + "_FIRST_OBSERVED_AT") > fetched:
        raise ValueError(label + "_FIRST_OBSERVED_AFTER_FETCH")
    return {
        "source": evidence["source"], "url": url, "sha256": sha,
        "fetched_at": fetched.isoformat(),
        "source_published_at": (_time(published, label + "_PUBLISHED_AT").isoformat()
                                if published is not None else None),
        "first_observed_at": (_time(first_seen, label + "_FIRST_OBSERVED_AT").isoformat()
                              if first_seen is not None else None),
    }


def validate_evidence_cutoff(snapshot: Mapping[str, Any] | None,
                             generated_at: str,
                             target: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate the actual downloaded rows, not an invented historical receipt.

    ``None`` means no history was used.  A supplied snapshot must have rows,
    their canonical data_hash and the time this snapshot was downloaded.
    """
    result: dict[str, Any] = {"status": "not_used", "reasons": [],
                              "data_hash": None, "fetched_at": None,
                              "row_count": 0, "latest_issue": None}
    try:
        generated = _time(generated_at, "GENERATED_AT")
        if snapshot is None:
            return result
        result["status"] = "invalid"
        if not isinstance(snapshot, Mapping):
            raise ValueError("SNAPSHOT_INVALID")
        fetched = _time(snapshot.get("fetched_at"), "SNAPSHOT_FETCHED_AT")
        if fetched > generated:
            raise ValueError("SNAPSHOT_FETCHED_AFTER_GENERATION")
        rows = snapshot.get("rows")
        if not isinstance(rows, list):
            raise ValueError("SNAPSHOT_ROWS_MISSING")
        data_hash = _hash(snapshot.get("data_hash"), "SNAPSHOT_DATA")
        if _digest(rows) != data_hash:
            raise ValueError("SNAPSHOT_DATA_HASH_MISMATCH")
        target_issue, target_day = (None, None)
        if target is not None:
            if not isinstance(target, Mapping):
                raise ValueError("TARGET_INVALID")
            target_issue, target_day = _issue_day(target.get("issue"), target.get("date"))
        previous = None
        for row in rows:
            checked = _draw(row)
            day = date.fromisoformat(checked["date"])
            if previous and (checked["issue"] <= previous["issue"] or checked["date"] <= previous["date"]):
                raise ValueError("SNAPSHOT_ORDER_OR_DUPLICATE")
            if day >= generated.astimezone(BEIJING).date():
                raise ValueError("SNAPSHOT_NOT_BEFORE_GENERATION_DAY")
            if day > fetched.astimezone(BEIJING).date():
                raise ValueError("SNAPSHOT_FETCHED_BEFORE_CONTAINED_DRAW")
            if day == fetched.astimezone(BEIJING).date():
                if row.get("draw_at") is None:
                    raise ValueError("SNAPSHOT_SAME_DAY_DRAW_TIME_UNCONFIRMED")
                row_time = _time(row["draw_at"], "HISTORY_DRAW_AT")
                if row_time.astimezone(BEIJING).date() != day or row_time > fetched:
                    raise ValueError("SNAPSHOT_FETCHED_BEFORE_CONTAINED_DRAW")
            if target_issue is not None and (checked["issue"] >= target_issue or day >= target_day):
                raise ValueError("SNAPSHOT_CONTAINS_TARGET_OR_FUTURE")
            receipts = row.get("evidence", [])
            if isinstance(receipts, Mapping):
                receipts = [receipts]
            if not isinstance(receipts, list):
                raise ValueError("SNAPSHOT_ROW_EVIDENCE_INVALID")
            for receipt in receipts:
                if not isinstance(receipt, Mapping):
                    raise ValueError("SNAPSHOT_ROW_EVIDENCE_INVALID")
                if receipt.get("fetched_at") is not None:
                    observed = _time(receipt["fetched_at"], "HISTORY_FETCHED_AT")
                    if observed > generated or observed > fetched:
                        raise ValueError("HISTORY_FETCHED_AFTER_CUTOFF")
                    if observed.astimezone(BEIJING).date() < day:
                        raise ValueError("HISTORY_FETCHED_BEFORE_DRAW_DATE")
                    if receipt.get("source_published_at") is not None:
                        published = _time(receipt["source_published_at"], "HISTORY_PUBLISHED_AT")
                        if published > observed:
                            raise ValueError("HISTORY_PUBLISHED_AFTER_FETCH")
            previous = checked
        result.update(status="valid", data_hash=data_hash,
                      fetched_at=fetched.isoformat(), row_count=len(rows),
                      latest_issue=previous["issue"] if previous else None)
    except (ValueError, TypeError, KeyError) as exc:
        result["status"] = "invalid"
        result["reasons"].append(str(exc))
    return result


def validate_target(target: Mapping[str, Any] | None, generated_at: str,
                    snapshot: Mapping[str, Any] | None = None, *,
                    evidence_bytes: bytes | None = None) -> dict[str, Any]:
    """Bind an explicit target, manually extracted fields and a raw receipt.

    Unknown targets remain null.  ``prospective_eligible`` is a procedural
    cutoff check, not independent authentication or prediction validation.
    No generated-at string or local hash is an externally trusted timestamp.
    """
    cutoff = validate_evidence_cutoff(snapshot, generated_at, target)
    result: dict[str, Any] = {
        "schema": VERSION, "status": "unknown", "target": None,
        "prospective_eligible": False, "reasons": [],
        "verification_level": "none", "raw_hash_verified": False,
        "official_contents_independently_authenticated": False,
        "timestamp_assurance": "local_receipts_not_external_notarization",
        "snapshot_validation": cutoff,
        "binding_hash": _digest({"target": target, "generated_at": generated_at,
                                 "snapshot": snapshot}),
    }
    try:
        generated = _time(generated_at, "GENERATED_AT")
        if target is None:
            result["reasons"].append("TARGET_UNCONFIRMED")
            result["reasons"].extend(cutoff["reasons"])
            return result
        if not isinstance(target, Mapping):
            raise ValueError("TARGET_INVALID")
        result["status"] = "invalid"
        issue, day = _issue_day(target.get("issue"), target.get("date"))
        if target.get("timezone") is not None:
            try:
                ZoneInfo(target["timezone"])
            except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
                raise ValueError("TARGET_TIMEZONE_UNKNOWN") from exc
        draw_at = _time(target.get("draw_at"), "TARGET_DRAW_AT")
        if draw_at.astimezone(BEIJING).date() != day:
            raise ValueError("TARGET_DRAW_DATE_MISMATCH")
        if generated >= draw_at:
            raise ValueError("GENERATION_NOT_BEFORE_DRAW")
        evidence = _source(target.get("evidence"), generated,
                           official=True, label="TARGET")
        extracted = target["evidence"].get("extracted")
        if not isinstance(extracted, Mapping):
            raise ValueError("TARGET_EXTRACTED_FIELDS_MISSING")
        extracted_issue, extracted_day = _issue_day(extracted.get("issue"), extracted.get("date"))
        if (extracted_issue != issue or extracted_day != day or
                _time(extracted.get("draw_at"), "EXTRACTED_DRAW_AT") != draw_at):
            raise ValueError("TARGET_EXTRACTED_FIELDS_MISMATCH")
        result.update(target={"issue": issue, "date": day.isoformat(),
                              "draw_at": draw_at.isoformat(), "evidence": evidence},
                      status="official_transcription",
                      verification_level="receipt_and_manual_extract_only")
        if evidence_bytes is None:
            result["reasons"].append("TARGET_RAW_EVIDENCE_MISSING")
        elif not isinstance(evidence_bytes, bytes):
            raise ValueError("TARGET_EVIDENCE_BYTES_REQUIRED")
        elif hashlib.sha256(evidence_bytes).hexdigest() != evidence["sha256"]:
            raise ValueError("TARGET_RAW_HASH_MISMATCH")
        else:
            result.update(status="evidence_bound", raw_hash_verified=True,
                          verification_level="raw_bound_manual_extract")
        result["reasons"].extend(cutoff["reasons"])
        result["prospective_eligible"] = result["raw_hash_verified"] and not result["reasons"]
    except (ValueError, TypeError, KeyError) as exc:
        result["status"] = "invalid"
        result["reasons"].append(str(exc))
        result["reasons"].extend(cutoff["reasons"])
    result["reasons"] = list(dict.fromkeys(result["reasons"]))
    return result


def _rule_lookup(rules: Mapping[str, Any] | None, issue: str,
                 observed: datetime) -> tuple[dict[tuple[int, int], int] | None, dict[str, Any]]:
    if rules is None:
        return None, {"status": "RULE_SCOPE_UNKNOWN", "version": None}
    try:
        if not isinstance(rules, Mapping) or not isinstance(rules.get("version"), str) or not rules["version"]:
            raise ValueError("RULE_SPEC_INVALID")
        start, end = rules.get("effective_from_issue"), rules.get("effective_to_issue")
        for value in (start, end):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"\d{5}", value)):
                raise ValueError("RULE_ISSUE_SCOPE_INVALID")
        if start is None or (end is not None and end < start):
            raise ValueError("RULE_ISSUE_SCOPE_INVALID")
        evidence = _source(rules.get("evidence"), observed, official=True, label="RULE")
        tiers = rules.get("tiers")
        if not isinstance(tiers, Mapping) or not tiers:
            raise ValueError("RULE_TIERS_MISSING")
        lookup = {}
        for tier, conditions in tiers.items():
            if not isinstance(tier, str) or not tier.isdigit() or int(tier) < 1 or not isinstance(conditions, list):
                raise ValueError("RULE_TIER_INVALID")
            for condition in conditions:
                if (not isinstance(condition, list) or len(condition) != 2 or
                        any(type(n) is not int for n in condition) or
                        not 0 <= condition[0] <= 5 or not 0 <= condition[1] <= 2 or
                        tuple(condition) in lookup):
                    raise ValueError("RULE_CONDITION_INVALID")
                lookup[tuple(condition)] = int(tier)
        meta = {"version": rules["version"], "rules_hash": _digest(rules),
                "evidence": evidence, "effective_from_issue": start,
                "effective_to_issue": end}
        if issue < start or (end is not None and issue > end):
            return None, dict(meta, status="RULE_SCOPE_UNKNOWN")
        return lookup, dict(meta, status="provided_rule_scope")
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("RULE_VALIDATION_FAILED: " + str(exc)) from exc


def _validate_seal(run: Mapping[str, Any], generated: datetime,
                   observed: datetime) -> dict[str, Any]:
    """The calculation timestamp is not the final immutable-seal timestamp."""
    result: dict[str, Any] = {
        "policy": "manifest_sealed_before_draw_v1", "status": "missing",
        "sealed_at": None, "sealed_before_draw": None,
        "reasons": ["SEAL_TIME_MISSING"],
        "timestamp_assurance": "verified_manifest_local_clock_not_notarization",
    }
    if run.get("sealed_at") is None:
        return result
    result.update(status="invalid", reasons=[])
    try:
        sealed = _time(run["sealed_at"], "SEALED_AT")
        result["sealed_at"] = sealed.isoformat()
        if sealed < generated:
            result["reasons"].append("SEAL_BEFORE_GENERATION")
        if sealed > observed:
            result["reasons"].append("SEAL_AFTER_SCORE_OBSERVATION")
        target = run.get("target")
        if not isinstance(target, Mapping):
            result["reasons"].append("SEAL_TARGET_UNCONFIRMED")
        else:
            target_at = _time(target.get("draw_at"), "TARGET_DRAW_AT")
            result["sealed_before_draw"] = sealed < target_at
            if sealed >= target_at:
                result["reasons"].append("SEAL_NOT_BEFORE_DRAW")
        if not result["reasons"]:
            result["status"] = "valid"
    except (ValueError, TypeError, KeyError) as exc:
        result["reasons"].append(str(exc))
    return result


def score_run(run: Mapping[str, Any], draw: Mapping[str, Any], observed_at: str, *,
              rules: Mapping[str, Any] | None = None,
              target_evidence_bytes: bytes | None = None,
              manifest_verified: bool = False,
              unbound_reason: str | None = None) -> dict[str, Any]:
    """Score every method against ONE draw, never against per-method results.

    Runtime must verify the manifest before setting ``manifest_verified`` and
    inject its final ``created_at`` as ``run.sealed_at``. Missing or late seals
    still permit research scoring, but never establish complete prospective
    eligibility.  The final seal must be at/after generation and before draw.
    Unknown targets need an explicit retrospective assignment reason.
    This returns a payload; ``append_score`` adds chain and storage metadata.
    """
    if not isinstance(run, Mapping) or not isinstance(run.get("run_id"), str) or not run["run_id"]:
        raise ValueError("RUN_ID_MISSING")
    if type(manifest_verified) is not bool:
        raise ValueError("MANIFEST_VERIFIED_FLAG_INVALID")
    generated = _time(run.get("generated_at"), "GENERATED_AT")
    observed = _time(observed_at, "OBSERVED_AT")
    if observed < generated:
        raise ValueError("SCORE_OBSERVED_BEFORE_GENERATION")
    normalized = _draw(draw)
    evidence = _source(draw.get("evidence"), observed, official=False, label="RESULT")
    target = run.get("target")
    if target is None and not (isinstance(unbound_reason, str) and unbound_reason.strip()):
        raise ValueError("TARGET_UNCONFIRMED_FOR_SCORING")
    if target is not None:
        if not isinstance(target, Mapping):
            raise ValueError("TARGET_INVALID")
        if target.get("issue") != normalized["issue"] or target.get("date") != normalized["date"]:
            raise ValueError("RESULT_TARGET_MISMATCH")
    result_draw_at = draw.get("draw_at") or (target.get("draw_at") if target else None)
    fetched = _time(evidence["fetched_at"], "RESULT_FETCHED_AT")
    if result_draw_at is not None:
        draw_time = _time(result_draw_at, "RESULT_DRAW_AT")
        if (target is not None and target.get("draw_at") is not None and
                _time(target["draw_at"], "TARGET_DRAW_AT") != draw_time):
            raise ValueError("RESULT_DRAW_TIME_CONFLICT_WITH_TARGET")
        if draw_time.astimezone(BEIJING).date().isoformat() != normalized["date"]:
            raise ValueError("RESULT_DRAW_DATE_MISMATCH")
        if observed < draw_time or fetched < draw_time:
            raise ValueError("RESULT_OBSERVED_BEFORE_DRAW")
        if evidence["source_published_at"] is not None and _time(evidence["source_published_at"], "RESULT_PUBLISHED_AT") < draw_time:
            raise ValueError("RESULT_PUBLISHED_BEFORE_DRAW")
        normalized["draw_at"] = draw_time.isoformat()
    elif fetched.astimezone(BEIJING).date().isoformat() <= normalized["date"]:
        raise ValueError("RESULT_DRAW_TIME_REQUIRED_ON_SAME_DAY")
    input_evidence = run.get("input_evidence", {})
    if not isinstance(input_evidence, Mapping):
        raise ValueError("RUN_INPUT_EVIDENCE_INVALID")
    cutoff = input_evidence.get("snapshot")
    validation = validate_target(target, run["generated_at"], cutoff,
                                 evidence_bytes=target_evidence_bytes)
    frozen = run.get("target_validation")
    if (manifest_verified and target_evidence_bytes is None and isinstance(frozen, Mapping) and
            frozen.get("binding_hash") == validation["binding_hash"] and
            frozen.get("verification_level") == "raw_bound_manual_extract" and
            frozen.get("raw_hash_verified") is True and frozen.get("prospective_eligible") is True and
            validation["reasons"] == ["TARGET_RAW_EVIDENCE_MISSING"]):
        validation = dict(frozen, reused_frozen_receipt_validation=True)
    seal = _validate_seal(run, generated, observed)
    prospective_reasons = list(validation["reasons"]) + seal["reasons"]
    if not manifest_verified:
        prospective_reasons.append("MANIFEST_NOT_VERIFIED")
    prospective = bool(manifest_verified and validation["prospective_eligible"] and
                       seal["status"] == "valid")
    rule_map, rule_meta = _rule_lookup(rules, normalized["issue"], observed)
    methods = run.get("methods")
    if not isinstance(methods, Mapping) or not methods:
        raise ValueError("RUN_METHODS_MISSING")
    method_scores = {}
    for name, method in methods.items():
        if not isinstance(name, str) or not isinstance(method, Mapping):
            raise ValueError("RUN_METHOD_INVALID")
        tickets = method.get("tickets")
        if tickets is not None and not isinstance(tickets, list):
            raise ValueError("RUN_TICKETS_INVALID")
        if not tickets:
            method_scores[name] = {"status": "not_computed", "ticket_count": 0,
                                   "generation_status": method.get("status"),
                                   "reasons": method.get("reasons", ["NO_FROZEN_TICKETS"]),
                                   "tickets": [], "hit_counts": None,
                                   "winning_ticket_count": None, "best_prize_tier": None}
            continue
        if len(tickets) > 100:
            raise ValueError("RUN_TICKETS_INVALID")
        ticket_scores, seen, frequencies = [], set(), Counter()
        for index, raw_ticket in enumerate(tickets):
            ticket = _ticket(raw_ticket)
            identity = (tuple(ticket["front"]), tuple(ticket["back"]))
            if identity in seen:
                raise ValueError("RUN_DUPLICATE_TICKET")
            seen.add(identity)
            h = len(set(ticket["front"]) & set(normalized["front"]))
            b = len(set(ticket["back"]) & set(normalized["back"]))
            frequencies[f"{h}+{b}"] += 1
            ticket_scores.append({"ticket_index": index, **ticket, "front_hits": h,
                                  "back_hits": b,
                                  "prize_tier": rule_map.get((h, b)) if rule_map is not None else None,
                                  "high_hit": h >= 3 and b >= 1})
        winning = [t["prize_tier"] for t in ticket_scores if t["prize_tier"] is not None]
        method_scores[name] = {
            "status": "scored", "generation_status": method.get("status"),
            "ticket_count": len(ticket_scores), "tickets": ticket_scores,
            "hit_counts": dict(sorted(frequencies.items())),
            "front_hits": sum(t["front_hits"] for t in ticket_scores),
            "back_hits": sum(t["back_hits"] for t in ticket_scores),
            "any_high_hit": any(t["high_hit"] for t in ticket_scores),
            "winning_ticket_count": len(winning) if rule_map is not None else None,
            "best_prize_tier": min(winning) if winning else None,
            "any_prize": bool(winning) if rule_map is not None else None,
        }
    return {
        "schema": VERSION, "kind": "dlt_research_score", "run_id": run["run_id"],
        # sealed_at is verified manifest metadata, not a modification to the
        # frozen candidates.  Attaching it later needs an evidence revision,
        # not a different run identity; all other content stays immutable.
        "run_content_hash": _digest({k: v for k, v in run.items() if k != "sealed_at"}),
        "generated_at": generated.isoformat(), "sealed_at": seal["sealed_at"],
        "observed_at": observed.isoformat(), "protocol_version": run.get("protocol_version"),
        "draw": normalized, "draw_evidence": evidence, "draw_outcome_hash": _digest(_draw(draw)),
        "methods": method_scores, "rule_scope": rule_meta,
        "prospective_eligible": prospective, "target_validation": validation,
        "prospective_reasons": list(dict.fromkeys(prospective_reasons)),
        "seal_validation": seal,
        "manifest_verified_by_caller": bool(manifest_verified),
        "research_classification": ("prospective_local_freeze" if prospective else
                                    "retrospective_target_assignment" if target is None else
                                    "provisional_candidate_unsealed" if
                                    validation["prospective_eligible"] and seal["status"] == "missing" else
                                    "retrospective_or_incomplete_time_evidence"),
        "unbound_target_reason": unbound_reason.strip() if unbound_reason else None,
        "independent_observation_unit": "draw_issue_not_method_ticket_or_seed",
        "actual_purchase_ledger": False, "payouts_calculated": False,
        "prediction_advantage_established": False,
    }


def _semantic_key(payload: Mapping[str, Any]) -> str:
    fields = {key: payload[key] for key in
              ("run_id", "run_content_hash", "draw_outcome_hash", "draw_evidence", "methods",
               "rule_scope", "prospective_eligible", "research_classification",
               "unbound_target_reason")}
    # Earlier research events remain readable with their original key.  New
    # seals and cutoff diagnoses are evidence changes, so cannot be discarded
    # as duplicate scores even when their ticket-hit counts are unchanged.
    if "seal_validation" in payload:
        fields["seal_validation"] = payload["seal_validation"]
        fields["prospective_reasons"] = payload["prospective_reasons"]
    return _digest(fields)


def _event_check(event: Mapping[str, Any]) -> None:
    if event.get("schema") != VERSION or event.get("kind") != "dlt_research_score":
        raise ValueError("RESEARCH_EVENT_SCHEMA_INVALID")
    if event.get("actual_purchase_ledger") is not False or event.get("payouts_calculated") is not False:
        raise ValueError("NOT_A_RESEARCH_EVENT")
    body = {k: v for k, v in event.items() if k != "event_id"}
    if event.get("event_id") != _digest(body):
        raise ValueError("RESEARCH_EVENT_HASH_MISMATCH")
    if event.get("semantic_key") != _semantic_key(event):
        raise ValueError("RESEARCH_EVENT_SEMANTIC_MISMATCH")
    _time(event.get("recorded_at"), "EVENT_RECORDED_AT")


def _heads(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id = {}
    for event in events:
        _event_check(event)
        if event["event_id"] in by_id:
            raise ValueError("DUPLICATE_RESEARCH_EVENT_ID")
        by_id[event["event_id"]] = event
    children, roots, hashes = {}, {}, {}
    for event in events:
        run_id = event["run_id"]
        if run_id in hashes and hashes[run_id] != event["run_content_hash"]:
            raise ValueError("RUN_ID_CONTENT_CONFLICT")
        hashes[run_id] = event["run_content_hash"]
        parent_id = event.get("revision_of")
        if parent_id is None:
            if run_id in roots:
                raise ValueError("MULTIPLE_RESEARCH_ROOT_EVENTS")
            roots[run_id] = event
        else:
            parent = by_id.get(parent_id)
            if parent is None or parent["run_id"] != run_id or parent["draw"]["issue"] != event["draw"]["issue"]:
                raise ValueError("REVISION_PARENT_INVALID")
            if not isinstance(event.get("revision_reason"), str) or not event["revision_reason"].strip():
                raise ValueError("REVISION_REASON_REQUIRED")
            if parent_id in children:
                raise ValueError("REVISION_FORK_INVALID")
            if _time(event["recorded_at"], "EVENT_RECORDED_AT") < _time(parent["recorded_at"], "PARENT_RECORDED_AT"):
                raise ValueError("REVISION_RECORDED_BEFORE_PARENT")
            children[parent_id] = event
    heads, visited = {}, set()
    for run_id, event in roots.items():
        while True:
            if event["event_id"] in visited:
                raise ValueError("REVISION_CYCLE")
            visited.add(event["event_id"])
            if event["event_id"] not in children:
                break
            event = children[event["event_id"]]
        heads[run_id] = event
    if len(visited) != len(events):
        raise ValueError("REVISION_CHAIN_INCOMPLETE")
    return heads


def summarize_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Current leaves only; conflicting revisions quarantine the whole issue."""
    heads = _heads(events)
    issues: dict[str, list[dict[str, Any]]] = {}
    for event in heads.values():
        issues.setdefault(event["draw"]["issue"], []).append(event)
    groups, conflicts, totals = [], [], {}
    for issue, group in sorted(issues.items()):
        if len({e["draw_outcome_hash"] for e in group}) != 1:
            conflicts.append({"issue": issue, "reason": "DRAW_CONFLICT_PENDING_REVISIONS",
                              "event_ids": sorted(e["event_id"] for e in group)})
            continue
        groups.append({"issue": issue, "draw": group[0]["draw"],
                       "run_ids": sorted(e["run_id"] for e in group),
                       "event_ids": sorted(e["event_id"] for e in group),
                       "independent_draw_count": 1})
        for event in group:
            for name, method in event["methods"].items():
                aggregate = totals.setdefault(name, {"scored_runs": 0, "not_computed_runs": 0,
                                                     "ticket_count": 0, "front_hits": 0,
                                                     "back_hits": 0, "hit_counts": {}})
                if method["status"] != "scored":
                    aggregate["not_computed_runs"] += 1
                    continue
                aggregate["scored_runs"] += 1
                for key in ("ticket_count", "front_hits", "back_hits"):
                    aggregate[key] += method[key]
                for key, count in method["hit_counts"].items():
                    aggregate["hit_counts"][key] = aggregate["hit_counts"].get(key, 0) + count
    return {"schema": VERSION, "kind": "dlt_research_score_summary",
            "event_count": len(events), "current_run_count": len(heads),
            "superseded_event_count": len(events) - len(heads),
            "registered_draw_count": len(issues), "independent_draw_count": len(groups),
            "draw_groups": groups, "unresolved_issue_conflicts": conflicts,
            "current_events": {run_id: event["event_id"] for run_id, event in sorted(heads.items())},
            "method_totals": totals, "actual_purchase_ledger": False,
            "payouts_calculated": False, "prediction_advantage_established": False}


def read_events(events_dir: str | Path) -> list[dict[str, Any]]:
    root = Path(events_dir)
    marker = root / STORE_MARKER
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("NOT_RESEARCH_SCORE_STORE")
    if json.loads(marker.read_text(encoding="utf-8")) != STORE_DEFINITION:
        raise ValueError("NOT_RESEARCH_SCORE_STORE")
    events = []
    for path in sorted(root.glob("*.event.json")):
        if path.is_symlink():
            raise ValueError("RESEARCH_EVENT_SYMLINK_REFUSED")
        event = json.loads(path.read_text(encoding="utf-8"))
        if path.name != event.get("event_id", "") + ".event.json":
            raise ValueError("RESEARCH_EVENT_FILENAME_MISMATCH")
        events.append(event)
    _heads(events)
    return events


def _write_new(path: Path, payload: Mapping[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def append_score(events_dir: str | Path, run: Mapping[str, Any],
                 draw: Mapping[str, Any], observed_at: str, *,
                 revision_of: str | None = None, reason: str | None = None,
                 rules: Mapping[str, Any] | None = None,
                 target_evidence_bytes: bytes | None = None,
                 manifest_verified: bool = False,
                 unbound_reason: str | None = None) -> dict[str, Any]:
    """Append one immutable event, or return the original on an idempotent retry.

    A stale lock fails closed; it is never silently removed.  Existing foreign
    directories cannot become research stores.  Corrections require the current
    event ID and an explanation; no event file is overwritten or deleted.
    """
    payload = score_run(run, draw, observed_at, rules=rules,
                        target_evidence_bytes=target_evidence_bytes,
                        manifest_verified=manifest_verified, unbound_reason=unbound_reason)
    if reason is not None and not isinstance(reason, str):
        raise ValueError("REVISION_REASON_INVALID")
    recorded = datetime.now(timezone.utc)
    if _time(observed_at, "OBSERVED_AT") > recorded:
        raise ValueError("OBSERVATION_AFTER_RECORDING_CLOCK")
    root = Path(events_dir)
    if root.is_symlink():
        raise ValueError("RESEARCH_STORE_SYMLINK_REFUSED")
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".research_score.lock"
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ValueError("RESEARCH_SCORE_STORE_BUSY") from exc
    os.close(fd)
    try:
        marker = root / STORE_MARKER
        if not marker.exists():
            if any(p != lock for p in root.iterdir()):
                raise ValueError("NOT_RESEARCH_SCORE_STORE")
            _write_new(marker, STORE_DEFINITION)
        events = read_events(root)
        heads = _heads(events)
        current = heads.get(payload["run_id"])
        semantic = _semantic_key(payload)
        if current is not None:
            if current["run_content_hash"] != payload["run_content_hash"]:
                raise ValueError("RUN_ID_CONTENT_CONFLICT")
            if semantic == current["semantic_key"]:
                if revision_of is not None and revision_of not in (current["event_id"], current.get("revision_of")):
                    raise ValueError("STALE_REVISION")
                return {"appended": False, "event": current, "summary": summarize_events(events)}
            if revision_of != current["event_id"]:
                raise ValueError("REVISION_REQUIRED_OR_STALE")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("REVISION_REASON_REQUIRED")
        elif revision_of is not None:
            raise ValueError("REVISION_PARENT_NOT_FOUND")
        event = dict(payload, semantic_key=semantic, recorded_at=recorded.isoformat(),
                     revision_of=revision_of, revision_reason=reason.strip() if reason else None)
        event["event_id"] = _digest(event)
        _heads(events + [event])
        _write_new(root / (event["event_id"] + ".event.json"), event)
        return {"appended": True, "event": event,
                "summary": summarize_events(events + [event])}
    finally:
        lock.unlink()


def score_files(run_path: str | Path, draw_path: str | Path, events_dir: str | Path,
                observed_at: str, **kwargs: Any) -> dict[str, Any]:
    """Thin CLI adapter.  Reads JSON data only; manifest verification is external."""
    run_path = Path(run_path)
    if run_path.is_dir():
        run_path = run_path / "result.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    draw = json.loads(Path(draw_path).read_text(encoding="utf-8"))
    return append_score(events_dir, run, draw, observed_at, **kwargs)
