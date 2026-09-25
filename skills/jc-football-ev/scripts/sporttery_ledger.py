"""Pure append-only simulation/actual accounting plus opt-in local event storage.

There is no CLI or default output path. These functions do not settle matches,
infer winnings, fetch results, or load a business module. They accept documented
cash events. Atomic file replacement publishes the old event prefix plus one
event; it never rewrites or deletes a historical event. A caller must choose an
explicit new ledger outside protected historical data and pass its prior head.
"""

from __future__ import annotations

import copy
import fcntl
import json
import math
import os
import stat
import tempfile
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sporttery_evidence import canonical_hash, reject_sensitive_path, utc_iso, utc_timestamp

EVENT_SCHEMA = "sporttery-cash-event/v1"
LEDGER_SCHEMA = "sporttery-event-ledger/v1"
KINDS = ("simulation", "actual")
STATUSES = ("registered", "pending", "unavailable", "settled", "voided")
_PROJECT = Path(__file__).resolve().parents[3]
_SKILL = Path(__file__).resolve().parents[1]
PROTECTED_PATHS = (_PROJECT / "reports/local_sporttery", _SKILL / "data/local_sporttery")


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _cents(value, field, *, required=True, positive=False):
    if value is None and not required:
        return None
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError(f"{field} must be {'positive' if positive else 'nonnegative'} integer cents")
    return value


def _sha(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("evidence must contain a lowercase sha256 digest")
    return value


def _purchase(value, entity_id, cost, recorded_at):
    if not isinstance(value, dict) or value.get("ticket_id") != entity_id:
        raise ValueError("actual record requires the same explicit physical ticket ID")
    result = copy.deepcopy(value)
    _sha(result.get("receipt_sha256"))
    result["issued_at"] = utc_iso(result.get("issued_at"))
    if utc_timestamp(result["issued_at"]) > utc_timestamp(recorded_at):
        raise ValueError("actual ticket cannot be issued after recording")
    components = result.get("components")
    if not isinstance(components, list) or not components:
        raise ValueError("actual ticket requires issued components, stakes and SP")
    total, ids = 0, set()
    for component in components:
        cid = _text(component.get("component_id"), "component_id")
        if cid in ids:
            raise ValueError("duplicate issued component")
        ids.add(cid)
        total += _cents(component.get("stake_cents"), "component stake", positive=True)
        odds = component.get("issued_sp")
        if not isinstance(odds, list) or not odds:
            raise ValueError("actual ticket requires issued_sp for every component")
        parsed = []
        for raw in odds:
            if not isinstance(raw, str):
                raise ValueError("issued_sp must be decimal strings, not repriced floats")
            try:
                number = Decimal(raw)
            except InvalidOperation as exc:
                raise ValueError("invalid issued SP") from exc
            if not number.is_finite() or number < 1:
                raise ValueError("invalid issued SP")
            parsed.append(format(number.normalize(), "f"))
        component["issued_sp"] = parsed
    if total != cost:
        raise ValueError("issued component costs do not reconcile with ticket cost")
    result["components"] = sorted(components, key=lambda c: c["component_id"])
    return result


def make_event(*, ledger_kind, entity_id, plan_id, decision_id, sales_day,
               recorded_at, effective_at, status, cost_cents=None, winnings_cents=None,
               refund_cents=None, evidence, supersedes=None, reason=None,
               match_ids=(), purchase=None, rule_version=None):
    """Create a content-addressed FULL entity state, never a money delta.

    simulation entity_id identifies one frozen decision/amount scenario; actual
    entity_id identifies one physical ticket. Revisions refer to the current
    event via supersedes. Refunds are not winnings. All sums are pre-tax; no
    function infers user tax, rules, missing stakes or missing actual payouts.
    """
    if ledger_kind not in KINDS or status not in STATUSES:
        raise ValueError("unsupported ledger kind or event status")
    try:
        if date.fromisoformat(sales_day).isoformat() != sales_day:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError("sales_day must be YYYY-MM-DD") from exc
    recorded_at, effective_at = utc_iso(recorded_at), utc_iso(effective_at)
    if utc_timestamp(effective_at) > utc_timestamp(recorded_at):
        raise ValueError("effective_at must not follow recorded_at")
    entity_id = _text(entity_id, "entity_id")
    plan_id, decision_id = _text(plan_id, "plan_id"), _text(decision_id, "decision_id")
    final = status in ("settled", "voided")
    cost = _cents(cost_cents, "cost_cents", required=final or ledger_kind == "actual", positive=True)
    winnings = _cents(winnings_cents, "winnings_cents", required=final)
    refund = _cents(refund_cents, "refund_cents", required=final)
    if not final and (winnings is not None or refund is not None):
        raise ValueError("unsettled entities must not claim returns")
    if refund is not None and refund > cost:
        raise ValueError("refund cannot exceed original stake")
    if status == "voided" and (winnings != 0 or refund != cost):
        raise ValueError("voided means full stake refund and zero winnings")
    if status == "settled" and refund == cost:
        raise ValueError("a full refund must be voided, not a settled prediction hit")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("every event requires evidence")
    proofs = []
    for item in evidence:
        row = copy.deepcopy(item)
        _text(row.get("role"), "evidence role")
        _sha(row.get("sha256"))
        row["known_at"] = utc_iso(row.get("known_at"))
        if utc_timestamp(row["known_at"]) > utc_timestamp(recorded_at):
            raise ValueError("future evidence cannot justify this event")
        proofs.append(row)
    if supersedes is not None:
        supersedes = _sha(supersedes)
        reason = _text(reason, "revision reason")
    elif reason is not None:
        reason = _text(reason, "reason")
    if final:
        rule_version = _text(rule_version, "rule_version")
    elif rule_version is not None:
        rule_version = _text(rule_version, "rule_version")
    if ledger_kind == "actual":
        purchase = _purchase(purchase, entity_id, cost, recorded_at)
        if utc_timestamp(effective_at) < utc_timestamp(purchase["issued_at"]):
            raise ValueError("actual cash event predates ticket issue")
        roles = {p["role"] for p in proofs}
        if final and "official_result" not in roles and "payout_receipt" not in roles and "refund_receipt" not in roles:
            raise ValueError("actual settlement requires result or receipt evidence")
        if winnings and "payout_receipt" not in roles:
            raise ValueError("actual positive return requires a payout receipt, not simulated winnings")
        if refund and "refund_receipt" not in roles:
            raise ValueError("actual refund requires a refund receipt")
    elif purchase is not None:
        raise ValueError("simulation cannot masquerade as a physical purchase")
    result = {"schema_version": EVENT_SCHEMA, "ledger_kind": ledger_kind, "entity_id": entity_id,
              "plan_id": plan_id, "decision_id": decision_id, "sales_day": sales_day,
              "recorded_at": recorded_at, "effective_at": effective_at, "status": status,
              "cost_cents": cost, "winnings_cents": winnings, "refund_cents": refund,
              "evidence": sorted(proofs, key=canonical_hash), "supersedes": supersedes, "reason": reason,
              "match_ids": sorted({_text(mid, "match_id") for mid in match_ids}),
              "purchase": purchase, "rule_version": rule_version, "payout_basis": "pre_tax"}
    result["event_id"] = canonical_hash(result)
    return result


def _validate_event(event):
    obj = copy.deepcopy(event)
    claimed = obj.pop("event_id", None)
    if obj.pop("schema_version", None) != EVENT_SCHEMA or obj.pop("payout_basis", None) != "pre_tax":
        raise ValueError("unsupported event schema or payout basis")
    try:
        canonical = make_event(**obj)
    except TypeError as exc:
        raise ValueError("unsupported or missing event fields") from exc
    if claimed != canonical["event_id"] or canonical != event:
        raise ValueError("event content hash or normalization mismatch")
    return canonical


def rebuild_ledger(events):
    """Rebuild latest states; reject forks, cross-entity corrections and tampering."""
    if not isinstance(events, (list, tuple)):
        raise ValueError("events must be a list")
    latest, unique, seen = {}, [], {}
    for value in events:
        event = _validate_event(value)
        eid = event["event_id"]
        if eid in seen:
            if event != seen[eid]:
                raise ValueError("event ID collision")
            continue
        key = (event["ledger_kind"], event["entity_id"])
        prior = latest.get(key)
        if prior is None:
            if event["supersedes"] is not None:
                raise ValueError("revision parent not present for this entity")
        else:
            if event["supersedes"] != prior["event_id"]:
                raise ValueError("entity conflict: revision must supersede its latest event")
            if utc_timestamp(event["recorded_at"]) <= utc_timestamp(prior["recorded_at"]):
                raise ValueError("revision recorded_at must strictly follow prior record")
            if any(event[k] != prior[k] for k in ("plan_id", "decision_id", "sales_day")):
                raise ValueError("a revision cannot change the frozen plan/decision identity")
        seen[eid], latest[key] = event, event
        unique.append(event)
    return {"schema_version": LEDGER_SCHEMA, "events": unique,
            "latest": [latest[key] for key in sorted(latest)],
            "head": canonical_hash([event["event_id"] for event in unique])}


def append_event(events, event):
    """Return a new validated event list; never mutate the passed list or events."""
    return rebuild_ledger([*events, event])["events"]


def summarize_ledger(events):
    latest = rebuild_ledger(events)["latest"]
    groups = {}
    for kind in KINDS:
        rows = [r for r in latest if r["ledger_kind"] == kind]
        settled = [r for r in rows if r["status"] in ("settled", "voided")]
        samples = [r for r in settled if r["status"] == "settled"]
        cost = sum(r["cost_cents"] for r in settled)
        winnings = sum(r["winnings_cents"] for r in settled)
        refunds = sum(r["refund_cents"] for r in settled)
        plans = {}
        for row in settled:
            pcost, pcash = plans.get(row["plan_id"], (0, 0))
            plans[row["plan_id"]] = (pcost + row["cost_cents"], pcash + row["winnings_cents"] + row["refund_cents"])
        groups[kind] = {"entities": len(rows), "settled_entities": len(settled),
                       "unsettled_entities": len(rows) - len(settled), "original_plans": len(plans),
                       "prediction_samples": len(samples), "hits": sum(r["winnings_cents"] > 0 for r in samples),
                       "hit_rate": sum(r["winnings_cents"] > 0 for r in samples) / len(samples) if samples else None,
                       "cost_cents": cost, "winnings_cents": winnings, "refund_cents": refunds,
                       "cash_return_cents": winnings + refunds, "net_cents": winnings + refunds - cost,
                       "cost_weighted_roi": (winnings + refunds) / cost - 1 if cost else None,
                       "equal_original_plan_roi": math.fsum(q / c - 1 for c, q in plans.values()) / len(plans) if plans else None,
                       "equal_entity_roi": math.fsum((r["winnings_cents"] + r["refund_cents"]) / r["cost_cents"] - 1
                                                     for r in settled) / len(settled) if settled else None,
                       "zero_winnings_entities": sum(r["winnings_cents"] == 0 for r in settled),
                       "zero_cash_entities": sum(r["winnings_cents"] + r["refund_cents"] == 0 for r in settled),
                       "refund_only_entities": sum(r["refund_cents"] > 0 and r["winnings_cents"] == 0 for r in settled),
                       "match_count": len({m for r in settled for m in r["match_ids"]}),
                       "sales_day_count": len({r["sales_day"] for r in settled}),
                       "payout_basis": "pre_tax", "net_after_tax_cents": None}
    return groups


def _safe_path(path, allowed_directory, protected_paths):
    path, allowed = Path(path), Path(allowed_directory)
    if not path.is_absolute() or not allowed.is_absolute():
        raise ValueError("ledger path and allowed_directory must be explicit absolute paths")
    reject_sensitive_path(path)
    reject_sensitive_path(allowed)
    if not allowed.is_dir() or not path.parent.is_dir():
        raise ValueError("caller must explicitly create the destination directory first")
    # macOS /var -> /private/var is above the caller's directory, not an escape
    # inside it. Reject links at/below the allowlist root, not OS ancestor aliases.
    if allowed.is_symlink():
        raise ValueError("symlink ledger allowlist roots are forbidden")
    resolved_allowed = allowed.resolve(strict=True)
    for candidate in [path, *path.parents]:
        if (candidate.is_relative_to(allowed) or candidate.is_relative_to(resolved_allowed)) and candidate.is_symlink():
            raise ValueError("symlink ledger locations are forbidden")
    path, allowed = path.resolve(), allowed.resolve(strict=True)
    reject_sensitive_path(path)
    reject_sensitive_path(allowed)
    if not path.is_relative_to(allowed):
        raise ValueError("ledger is outside allowed_directory")
    if path.name == "settlement_ledger.json":
        raise ValueError("legacy formal ledger must never be touched")
    for protected in (*PROTECTED_PATHS, *protected_paths):
        protected = Path(protected).resolve()
        if path == protected or path.is_relative_to(protected):
            raise ValueError("ledger destination is in a protected frozen range")
    if path.exists():
        details = path.stat()
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ValueError("ledger must be a single-link regular file")
    return path


@contextmanager
def _lock(path):
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("lock must be a single-link regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _read_state(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate ledger JSON key")
            result[key] = value
        return result
    def nonfinite(_):
        raise ValueError("non-finite ledger JSON")
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("ledger must be a single-link regular file")
        value = json.load(stream, object_pairs_hook=pairs, parse_constant=nonfinite)
    rebuilt = rebuild_ledger(value.get("events", []))
    if value != rebuilt:
        raise ValueError("ledger envelope is corrupt or is not the new event-ledger schema")
    return rebuilt


def _atomic_publish(path, state, *, create):
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            # link is create-only: unlike replace it cannot overwrite an existing ledger.
            os.link(temp_name, path)
            os.unlink(temp_name)
        else:
            os.replace(temp_name, path)
        temp_name = None
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp_name is not None and os.path.exists(temp_name):
            os.unlink(temp_name)


def create_ledger_file(path, *, allowed_directory, protected_paths=(), events=()):
    """Create a new ledger only. Never create parent directories or load old data."""
    path = _safe_path(path, allowed_directory, protected_paths)
    state = rebuild_ledger(list(events))
    with _lock(path):
        if path.exists():
            raise ValueError("ledger already exists; creation cannot overwrite it")
        _atomic_publish(path, state, create=True)
    return state


def read_ledger_file(path, *, allowed_directory, protected_paths=()):
    return _read_state(_safe_path(path, allowed_directory, protected_paths))


def append_event_file(path, event, *, expected_head, allowed_directory, protected_paths=()):
    """Non-blocking lock + optimistic head + atomic publication of an event prefix.

    A retry of the *identical* already committed event is idempotent, even if its
    expected_head is old. Different stale writers fail instead of losing events.
    Cooperating local POSIX writers are supported; network filesystems and hostile
    directory mutation are not a distributed transaction or security boundary.
    """
    path = _safe_path(path, allowed_directory, protected_paths)
    event = _validate_event(event)
    _sha(expected_head)
    with _lock(path):
        current = _read_state(path)
        if any(old["event_id"] == event["event_id"] for old in current["events"]):
            return current
        if current["head"] != expected_head:
            raise ValueError("ledger head conflict; reload before appending")
        state = rebuild_ledger([*current["events"], event])
        _atomic_publish(path, state, create=False)
    return state
