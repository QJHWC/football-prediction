"""Pure, versioned Sporttery money calculations; never fetch, issue or record a bet.

Only integer cents leave the payment calculation. Probabilities/expectations use
Decimal internally and JSON-compatible floats in the analytical metrics. This
module checks expanded-ticket money, not current sale eligibility or forecasts.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, localcontext
import hashlib
import itertools
import json
import math
import re
from urllib.parse import urlparse


RULE_PROFILE = "sporttery-normal/v1"
PREPARED_VERSION = "sporttery-prepared/v1"
RULE_VERIFIED_ON = "2026-09-09"
RULE_EFFECTIVE_FROM = "2020-11-01"
ROUNDING_RULE = "third_digit_5_cent_parity_truncate_suffix/v1"
UNIT_COST_CENTS = 200
MAX_MULTIPLIER = 50
MAX_TICKET_CENTS = 600000
MASS_TOLERANCE = Decimal("1e-12")
# Bounded inputs make 512 digits sufficient for eight exact SP products. Do not
# inherit a caller's Decimal precision, rounding mode or Inexact trap settings.
DECIMAL_CONTEXT = Context(prec=512)
PLAY_LEG_LIMITS = {"SPF": 8, "RQSPF": 8, "BF": 4, "ZJQ": 6, "BQC": 4}
SYSTEM_SIZES = {
    "3x3": (2,), "3x4": (2, 3), "4x4": (3,), "4x5": (3, 4),
    "4x6": (2,), "4x11": (2, 3, 4), "5x5": (4,), "5x6": (4, 5),
    "5x10": (2,), "5x16": (3, 4, 5), "5x20": (2, 3),
    "5x26": (2, 3, 4, 5), "6x6": (5,), "6x7": (5, 6),
    "6x15": (2,), "6x20": (3,), "6x22": (4, 5, 6), "6x35": (2, 3),
    "6x42": (3, 4, 5, 6), "6x50": (2, 3, 4), "6x57": (2, 3, 4, 5, 6),
    "7x7": (6,), "7x8": (6, 7), "7x21": (5,), "7x35": (4,),
    "7x120": (2, 3, 4, 5, 6, 7), "8x8": (7,), "8x9": (7, 8),
    "8x28": (6,), "8x56": (5,), "8x70": (4,),
    "8x247": (2, 3, 4, 5, 6, 7, 8),
}


class RuleScopeError(ValueError):
    """Invalid input or a rule not verified for this narrowly scoped profile."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _fail(code, message):
    raise RuleScopeError(code, message)


def _decimal(value, name, exponent_limit=48):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        _fail("INVALID_NUMBER", f"{name} requires a finite decimal number")
    if len(str(value)) > 128:
        _fail("NUMERIC_SCOPE_UNSUPPORTED", f"{name} exceeds the numeric input limit")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        _fail("INVALID_NUMBER", f"{name} is not a decimal number")
    if not result.is_finite():
        _fail("INVALID_NUMBER", f"{name} must be finite")
    if len(result.as_tuple().digits) > 48 or abs(result.as_tuple().exponent) > exponent_limit:
        _fail("NUMERIC_SCOPE_UNSUPPORTED", f"{name} exceeds the exact-arithmetic input limit")
    return result


def _integer(value, name, minimum=0, maximum=None):
    number = _decimal(value, name)
    if number != number.to_integral_value() or number < minimum:
        _fail("INVALID_AMOUNT", f"{name} must be an integer >= {minimum}")
    if maximum is not None and number > maximum:
        _fail("INVALID_AMOUNT", f"{name} exceeds {maximum}")
    return int(number)


def _cents(value, name, minimum=0):
    if type(value) is not int or not minimum <= value <= 10**48:
        _fail("INVALID_AMOUNT", f"{name} must be integer cents >= {minimum}")
    return value


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        _fail("TICKET_DATA_MISSING", f"{name} requires explicit nonempty text")
    return value


def _aware_time(value, name):
    try:
        instant = datetime.fromisoformat(_text(value, name).replace("Z", "+00:00"))
    except ValueError as exc:
        _fail("TIME_EVIDENCE_INVALID", f"{name}: {exc}")
    if instant.tzinfo is None or instant.utcoffset() is None:
        _fail("TIME_EVIDENCE_INVALID", f"{name} must specify a timezone")
    return instant


def _rounded_cents(amount):
    # Published rule looks at the THIRD digit, not an exact mathematical tie.
    # Thus 8.4259 -> 8.42; ROUND_HALF_EVEN alone would incorrectly give 8.43.
    mills = int(amount * 1000)
    cents, third = divmod(mills, 10)
    return cents + int(third > 5 or (third == 5 and cents % 2 == 1))


def round_unit_prize_cents(amount_yuan) -> int:
    """Apply the literal four branches of the linked official rounding notice."""
    with localcontext(DECIMAL_CONTEXT):
        amount = _decimal(amount_yuan, "unit prize")
        if amount < 0:
            _fail("INVALID_AMOUNT", "unit prize cannot be negative")
        return _rounded_cents(amount)


def _cap(legs):
    if legs == 1:
        return 10000000
    if legs <= 3:
        return 20000000
    if legs <= 5:
        return 50000000
    return 100000000


def _product(selections, indices, field="settlement_sp"):
    result = Decimal(1)
    for index in indices:
        result *= Decimal(selections[index][field])
    return result


def _unit_receipt(selections, indices):
    product = _product(selections, indices)
    raw = 2 * product
    rounded = _rounded_cents(raw)
    cap = _cap(len(indices))
    return {
        "sp_product_decimal": str(product), "raw_unit_gross_yuan": str(raw),
        "rounded_unit_gross_cents": rounded, "unit_cap_cents": cap,
        "cap_applied": rounded > cap, "unit_gross_cents": min(rounded, cap),
    }


def _pass_sizes(pass_type, matches):
    if pass_type in ("Single", "\u5355\u5173"):
        return "Single", (1,)
    if not isinstance(pass_type, str):
        _fail("STAKE_OR_PASS_MISSING", "pass_type is required")
    canonical = pass_type.replace("\u4e32", "x").replace("*", "x")
    if not re.fullmatch(r"[2-8]x[1-9][0-9]*", canonical) or int(canonical[0]) != matches:
        _fail("PASS_TYPE_UNSUPPORTED", "pass_type does not match the selected matches")
    if canonical.endswith("x1"):
        return canonical, (matches,)
    if canonical not in SYSTEM_SIZES:
        _fail("PASS_TYPE_UNSUPPORTED", "no verified system expansion for pass_type")
    return canonical, SYSTEM_SIZES[canonical]


def _void_evidence(evidence, mid):
    if not isinstance(evidence, dict):
        _fail("VOID_EVIDENCE_MISSING", "void requires an explicit official decision")
    if evidence.get("status") != "official_void" or evidence.get("match_id") != mid:
        _fail("VOID_EVIDENCE_INVALID", "official void status and match identity must agree")
    try:
        url = urlparse(evidence.get("source_url", ""))
        valid_host = any(url.hostname == domain or (url.hostname or "").endswith("." + domain)
                         for domain in ("sporttery.cn", "lottery.gov.cn"))
        valid_url = (url.scheme == "https" and valid_host and url.path not in ("", "/")
                     and not url.username and not url.password and url.port in (None, 443))
    except (ValueError, TypeError, AttributeError):
        valid_url = False
    if not valid_url:
        _fail("VOID_EVIDENCE_INVALID", "a specific official HTTPS result/announcement URL is required")
    _aware_time(evidence.get("observed_at"), "void observed_at")
    digest = evidence.get("content_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        _fail("VOID_EVIDENCE_INVALID", "void decision requires the captured content SHA256")
    return {key: evidence[key] for key in
            ("status", "match_id", "source_url", "observed_at", "content_sha256")}


def _signature(prepared):
    payload = {key: value for key, value in prepared.items() if key != "integrity_sha256"}
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError):
        _fail("PREPARED_INTEGRITY_ERROR", "prepared ticket is not finite JSON data")
    return hashlib.sha256(encoded).hexdigest()


def prepare_ticket(ticket: dict, rule_profile: str = RULE_PROFILE) -> dict:
    """Validate a pre-expanded ticket and freeze its per-base-bet money schedule.

    Default pricing_mode=scenario uses selections.sp. Explicit issued mode needs
    actual_ticket_id, aware issued_at and issued_sp on EVERY selection. A prepared
    ticket is a pure calculation artifact, not a sale approval or payment receipt.
    """
    if rule_profile != RULE_PROFILE:
        _fail("RULE_SCOPE_UNVERIFIED", "unknown or unverified rule profile")
    if not isinstance(ticket, dict) or ticket.get("invalid"):
        _fail("TICKET_INVALID", "a valid expanded ticket dictionary is required")
    if ticket.get("tax_basis", "pre_tax") != "pre_tax":
        _fail("TAX_SCOPE_UNVERIFIED", "post-tax aggregation and withholding are not supported")
    if ticket.get("currency", "CNY") != "CNY":
        _fail("RULE_SCOPE_UNVERIFIED", "only CNY stakes are supported")
    if ticket.get("settlement_scope", "regulation_90") != "regulation_90":
        _fail("RULE_SCOPE_UNVERIFIED", "only regulation_90 football is supported")
    for field in ("fee_cents", "fee_yuan", "tax_cents", "rebate_cents", "discount_cents"):
        if field in ticket and _decimal(ticket[field], field) != 0:
            _fail("FEE_SCOPE_UNVERIFIED", "fees, deductions and rebates are not supported")
    with localcontext(DECIMAL_CONTEXT):
        multiplier = _integer(ticket.get("multiplier"), "multiplier", 1)
        if multiplier > MAX_MULTIPLIER:
            _fail("MULTIPLIER_LIMIT", "multiplier exceeds 50; automatic ticket splitting is forbidden")
        pricing = ticket.get("pricing_mode", "scenario")
        if pricing not in ("scenario", "issued"):
            _fail("PRICING_MODE_UNSUPPORTED", "pricing_mode must be scenario or issued")
        issued_at, actual_id = None, None
        if pricing == "issued":
            if not ticket.get("actual_ticket_id") or not ticket.get("issued_at"):
                _fail("ISSUED_EVIDENCE_MISSING", "issued mode requires an actual ticket ID and issued_at")
            actual_id = _text(ticket["actual_ticket_id"], "actual_ticket_id")
            issued_at = ticket["issued_at"]
            issued_day = _aware_time(issued_at, "issued_at").astimezone(timezone(timedelta(hours=8))).date()
            if issued_day.isoformat() < RULE_EFFECTIVE_FROM:
                _fail("RULE_DATE_UNSUPPORTED", "this profile cannot settle pre-2020-11-01 tickets")
        raw_selections, raw_components = ticket.get("selections"), ticket.get("components")
        if not isinstance(raw_selections, list) or not raw_selections:
            _fail("TICKET_DATA_MISSING", "selections must be a nonempty list")
        if not isinstance(raw_components, list) or not raw_components:
            _fail("TICKET_DATA_MISSING", "components must be a nonempty list")
        cost = UNIT_COST_CENTS * multiplier * len(raw_components)
        if cost > MAX_TICKET_CENTS:
            _fail("TICKET_AMOUNT_LIMIT", "single ticket exceeds CNY 6000; do not auto-split")
        if len(raw_selections) > 3000:
            _fail("NUMERIC_SCOPE_UNSUPPORTED", "too many selected options")
        if "cost_yuan" not in ticket and "cost_cents" not in ticket:
            _fail("STAKE_OR_PASS_MISSING", "cost_yuan or cost_cents is required")
        if "cost_yuan" in ticket:
            declared = _decimal(ticket["cost_yuan"], "cost_yuan") * 100
            if declared != declared.to_integral_value() or declared != cost:
                _fail("COST_MISMATCH", "cost must equal CNY 2 x components x multiplier, in exact cents")
        if "cost_cents" in ticket and _cents(ticket["cost_cents"], "cost_cents", 1) != cost:
            _fail("COST_MISMATCH", "declared cost_cents does not reconcile")
        if "base_bets" in ticket and _integer(ticket["base_bets"], "base_bets", 1) != len(raw_components):
            _fail("COMPONENT_EXPANSION_MISMATCH", "base_bets does not reconcile")
        selections, groups, selection_keys = [], {}, set()
        for index, row in enumerate(raw_selections):
            if not isinstance(row, dict):
                _fail("TICKET_DATA_MISSING", "selection must be an object")
            mid, play = _text(row.get("match_id"), "match_id"), row.get("play")
            if not isinstance(play, str) or play not in PLAY_LEG_LIMITS:
                _fail("RULE_SCOPE_UNVERIFIED", "unknown or non-football play")
            outcome = _text(row.get("outcome"), "outcome")
            handicap = row.get("handicap", 0 if play != "RQSPF" else None)
            line = _decimal(handicap, "handicap")
            if line != line.to_integral_value():
                _fail("ORIENTATION_UNCONFIRMED", "fractional handicap is not supported")
            key = mid, play, outcome, int(line)
            if key in selection_keys:
                _fail("DUPLICATE_SELECTION", "duplicate semantic selection")
            selection_keys.add(key)
            sp = _decimal(row.get("sp"), "sp")
            if pricing == "issued" and row.get("issued_sp") is None:
                _fail("ISSUED_EVIDENCE_MISSING", "issued_sp is required on every selection")
            actual_sp = _decimal(row["issued_sp"], "issued_sp") if pricing == "issued" else sp
            if not (1 <= sp <= Decimal("1e12") and 1 <= actual_sp <= Decimal("1e12")):
                _fail("SP_INVALID", "SP must be >= 1 and within the numeric input limit")
            selections.append(dict(match_id=mid, play=play, outcome=outcome, handicap=int(line),
                                   audit_sp=str(sp), settlement_sp=str(actual_sp)))
            groups.setdefault(mid, []).append(index)
        if len(groups) > 8:
            _fail("PASS_TYPE_UNSUPPORTED", "a ticket may contain no more than eight matches")
        pass_type, sizes = _pass_sizes(ticket.get("pass_type"), len(groups))
        if max(sizes) > min(PLAY_LEG_LIMITS[s["play"]] for s in selections):
            _fail("PASS_TYPE_UNSUPPORTED", "pass length exceeds one of the selected play limits")
        components, component_keys = [], set()
        for row in raw_components:
            if not isinstance(row, dict):
                _fail("COMPONENT_INVALID", "component must be an object")
            indices = row.get("selections")
            if (not isinstance(indices, list) or not indices
                    or any(type(i) is not int or not 0 <= i < len(selections) for i in indices)
                    or len({selections[i]["match_id"] for i in indices}) != len(indices)):
                _fail("COMPONENT_INVALID", "invalid indices or a repeated match within one base bet")
            key = tuple(sorted(indices))
            if key in component_keys:
                _fail("DUPLICATE_COMPONENT", "repeat a base bet through multiplier, not duplicate entries")
            component_keys.add(key)
            if "multiplier" in row and _integer(row["multiplier"], "component multiplier", 1) != multiplier:
                _fail("MULTIPLIER_MISMATCH", "one physical ticket must use one multiplier")
            if "sp_product" in row:
                expected = _product(selections, indices, "audit_sp")
                cached = _decimal(row["sp_product"], "sp_product")
                if abs(cached - expected) > max(Decimal(1), expected) * Decimal("1e-12"):
                    _fail("SP_PRODUCT_MISMATCH", "cached audit SP product disagrees with its selections")
            components.append(dict(selection_indices=list(indices), multiplier=multiplier,
                                   cost_cents=UNIT_COST_CENTS * multiplier,
                                   **_unit_receipt(selections, indices)))
        group_values = list(groups.values())
        expected_count = sum(math.prod(len(g) for g in subset)
                             for size in sizes for subset in itertools.combinations(group_values, size))
        if expected_count != len(components):
            _fail("COMPONENT_EXPANSION_MISMATCH", "pass_type must include its complete original expansion")
        for size in sizes:
            for subset in itertools.combinations(group_values, size):
                for choice in itertools.product(*subset):
                    if tuple(sorted(choice)) not in component_keys:
                        _fail("COMPONENT_EXPANSION_MISMATCH", "missing or invented base bet in expansion")
        voids = ticket.get("official_voids", {})
        if not isinstance(voids, dict) or any(mid not in groups for mid in voids):
            _fail("VOID_EVIDENCE_INVALID", "official_voids must map selected match IDs to decisions")
        prepared = {
            "schema_version": PREPARED_VERSION, "rule_profile": rule_profile,
            "status": "ready", "reasons": ["SCENARIO_NOT_ACTUAL_PURCHASE"] if pricing == "scenario" else [],
            "pricing_mode": pricing, "tax_basis": "pre_tax", "currency": "CNY",
            "actual_ticket_id": actual_id, "issued_at": issued_at,
            "cost_cents": cost, "multiplier": multiplier, "pass_type": pass_type,
            "selections": selections, "components": components,
            "official_voids": {mid: _void_evidence(value, mid) for mid, value in voids.items()},
            "rule_receipt": {"verified_on": RULE_VERIFIED_ON, "effective_from": RULE_EFFECTIVE_FROM,
                             "rounding": ROUNDING_RULE, "cap_basis": "per_2_yuan_base_bet_before_multiplier",
                             "max_multiplier": MAX_MULTIPLIER, "max_ticket_cents": MAX_TICKET_CENTS},
            "sale_eligibility_verified": False, "actual_payment_verified": False,
        }
        prepared["integrity_sha256"] = _signature(prepared)
        return prepared


def settle_prepared(prepared: dict, selection_states: list) -> dict:
    """Settle one *shared* outcome state; supplied states are not independent draws.

    A void string needs prepared.official_voids[match_id]. Alternatively use
    {state: 'void', evidence: {...}}. Decisions are caller-captured evidence;
    this pure kernel validates the contract but does not certify authenticity.
    """
    if (not isinstance(prepared, dict) or prepared.get("schema_version") != PREPARED_VERSION
            or prepared.get("rule_profile") != RULE_PROFILE or prepared.get("status") != "ready"
            or prepared.get("tax_basis") != "pre_tax"
            or prepared.get("integrity_sha256") != _signature(prepared)):
        _fail("PREPARED_INTEGRITY_ERROR", "use an unmodified result of prepare_ticket")
    selections = prepared["selections"]
    if not isinstance(selection_states, list) or len(selection_states) != len(selections):
        _fail("SELECTION_STATE_INVALID", "one state per prepared selection is required")
    states, proofs, per_match, won_pools = [], {}, {}, set()
    for index, item in enumerate(selection_states):
        selection = selections[index]
        mid = selection["match_id"]
        state = item.get("state") if isinstance(item, dict) else item
        if not isinstance(state, str) or state not in ("won", "lost", "void"):
            _fail("SELECTION_STATE_INVALID", "only final won/lost or officially confirmed void is accepted")
        if state == "void":
            supplied = item.get("evidence") if isinstance(item, dict) else None
            recorded = prepared["official_voids"].get(mid)
            proof = _void_evidence(supplied if supplied is not None else recorded, mid)
            if recorded is not None and proof != recorded:
                _fail("VOID_EVIDENCE_INVALID", "supplied void evidence conflicts with the prepared decision")
            if mid in proofs and proof != proofs[mid]:
                _fail("VOID_EVIDENCE_INVALID", "one match has conflicting void decisions")
            proofs[mid] = proof
        elif mid in prepared["official_voids"]:
            _fail("SELECTION_STATE_CONFLICT", "won/lost contradicts a prepared whole-match void decision")
        per_match.setdefault(mid, set()).add(state)
        if state == "won":
            pool = mid, selection["play"], selection["handicap"]
            if pool in won_pools:
                _fail("SELECTION_STATE_CONFLICT", "mutually exclusive outcomes cannot both win")
            won_pools.add(pool)
        states.append(state)
    if any("void" in values and len(values) > 1 for values in per_match.values()):
        _fail("SELECTION_STATE_CONFLICT", "whole-match void must apply to every selected option of that match")
    receipts = []
    with localcontext(DECIMAL_CONTEXT):
        for index, component in enumerate(prepared["components"]):
            indices = component["selection_indices"]
            void_indices = [i for i in indices if states[i] == "void"]
            active = [i for i in indices if states[i] != "void"]
            prize = refund = 0
            amount = _unit_receipt(selections, active) if active else None
            if not active:
                if len(indices) != 1:
                    _fail("ALL_VOID_PARLAY_UNVERIFIED", "no explicit all-void parlay refund rule in this profile")
                refund, result = component["cost_cents"], "refunded"
            elif any(states[i] == "lost" for i in active):
                result = "lost"
            else:
                if (void_indices and _cap(len(active)) != _cap(len(indices))
                        and amount["rounded_unit_gross_cents"] > min(_cap(len(active)), _cap(len(indices)))):
                    _fail("VOID_CAP_UNVERIFIED", "removing a void leg changes a binding cap; official clarification required")
                prize, result = amount["unit_gross_cents"] * component["multiplier"], "won"
            receipts.append({
                "component_index": index, "selection_indices": list(indices),
                "active_selection_indices": active, "void_selection_indices": void_indices,
                "multiplier": component["multiplier"], "cost_cents": component["cost_cents"],
                "status": result, "won": result == "won", "prize_cents": prize,
                "refund_cents": refund, "return_cents": prize + refund,
                "unit_calculation": amount,
            })
    prize = sum(row["prize_cents"] for row in receipts)
    refund = sum(row["refund_cents"] for row in receipts)
    return {
        "status": "settled", "schema_version": "sporttery-payoff/v1", "rule_profile": RULE_PROFILE,
        "pricing_mode": prepared["pricing_mode"], "tax_basis": "pre_tax",
        "cost_cents": prepared["cost_cents"], "prize_cents": prize, "refund_cents": refund,
        "return_cents": prize + refund, "net_cents": prize + refund - prepared["cost_cents"],
        "hit": prize > 0, "components": receipts, "official_voids": proofs,
        "prepared_sha256": prepared["integrity_sha256"], "actual_payment_verified": False,
    }


def distribution_metrics(cost_cents: int, states: list[dict]) -> dict:
    """Whole-ticket W/F/Q metrics; not per-leg hit rates or a purchase signal.

    recovery/profit use W. cash_recovery/cash_profit and EV use Q=W+F. No
    cancellation probability is invented. Normal-only inputs are conditional on
    valid matches; the caller must supply the joint, exhaustive outcome states.
    """
    cost = _cents(cost_cents, "cost_cents", 1)
    if not isinstance(states, list) or not states:
        _fail("PROBABILITY_MASS_INVALID", "a nonempty exhaustive outcome distribution is required")
    with localcontext(DECIMAL_CONTEXT):
        checked = []
        for row in states:
            if not isinstance(row, dict):
                _fail("PROBABILITY_MASS_INVALID", "state must be an object")
            p = _decimal(row.get("probability"), "probability", exponent_limit=1024)
            if not 0 <= p <= 1:
                _fail("PROBABILITY_MASS_INVALID", "probability must be in [0, 1]")
            prize = _cents(row.get("prize_cents"), "prize_cents")
            refund = _cents(row.get("refund_cents"), "refund_cents")
            if refund > cost:
                _fail("INVALID_AMOUNT", "non-winning principal refund exceeds ticket cost")
            if "return_cents" in row and _cents(row["return_cents"], "return_cents") != prize + refund:
                _fail("COST_MISMATCH", "return_cents must equal prize_cents + refund_cents")
            if "cost_cents" in row and _cents(row["cost_cents"], "state cost_cents", 1) != cost:
                _fail("COST_MISMATCH", "all outcome states must use the same whole-ticket cost")
            if row.get("tax_basis", "pre_tax") != "pre_tax":
                _fail("TAX_SCOPE_UNVERIFIED", "cannot mix pre-tax and post-tax state returns")
            checked.append((p, prize, refund))
        mass = sum((p for p, _, _ in checked), Decimal(0))
        if mass == 0 or abs(mass - 1) > MASS_TOLERANCE:
            _fail("PROBABILITY_MASS_INVALID", "states must exhaust probability 1 within 1e-12")
        totals = {key: Decimal(0) for key in (
            "hit_probability", "recovery_probability", "profit_probability", "zero_prize_probability",
            "cash_recovery_probability", "cash_profit_probability", "zero_return_probability")}
        expected_prize = expected_refund = Decimal(0)
        for probability, prize, refund in checked:
            p = probability / mass
            events = (prize > 0, prize >= cost, prize > cost, prize == 0,
                      prize + refund >= cost, prize + refund > cost, prize + refund == 0)
            for key, event in zip(totals, events):
                if event:
                    totals[key] += p
            expected_prize += p * prize
            expected_refund += p * refund
        return {
            **{key: float(value) for key, value in totals.items()},
            "ev": float((expected_prize + expected_refund) / cost - 1),
            "prize_ev": float(expected_prize / cost - 1),
            "expected_prize_cents": float(expected_prize), "expected_refund_cents": float(expected_refund),
            "expected_return_cents": float(expected_prize + expected_refund),
            "expected_net_cents": float(expected_prize + expected_refund - cost),
            "cost_cents": cost, "tax_basis": "pre_tax", "ev_definition": "E[W+F]/C-1",
            "probability_mass_decimal": str(mass), "probability_mass_normalized": mass != 1,
            "probability_mass_tolerance": float(MASS_TOLERANCE), "state_count": len(checked),
            "conditional_on_supplied_distribution": True,
        }
