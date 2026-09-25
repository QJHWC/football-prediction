"""Sell-plan hard contract validation (stdlib only)."""

from __future__ import annotations

import re
import time
from typing import Any, Mapping


class SellPlanValidationError(ValueError):
    """Raised when a sell-plan rule cannot authorize real execution."""


REQUIRED_RULE_FIELDS = (
    "position_id",
    "strategy_instance_id",
    "expires_at",
    "approval_hash",
    "max_executions",
    "min_net_exit_price",
)


def _norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _listify(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    text = str(value).strip()
    return [text] if text else []


def rule_token_ids(rule: Mapping[str, Any]) -> list[str]:
    tokens = _listify(rule.get("token_ids"))
    single = str(rule.get("token_id") or "").strip()
    if single and single not in tokens:
        tokens.append(single)
    return tokens


def _parse_expiry_ms(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
        if number <= 0:
            return None
        return int(number * 1000 if number < 10_000_000_000 else number)
    except (TypeError, ValueError):
        return None


def validate_rule_contract(rule: Mapping[str, Any], *, now_ms: int | None = None) -> list[str]:
    """Return validation errors; empty list means the rule contract is complete."""
    errors: list[str] = []
    rule_id = str(rule.get("rule_id") or rule.get("id") or "<unnamed>")
    tokens = rule_token_ids(rule)
    if not tokens:
        errors.append(f"{rule_id}: missing token_id/token_ids")
    for field in REQUIRED_RULE_FIELDS:
        if rule.get(field) in (None, ""):
            errors.append(f"{rule_id}: missing {field}")
    try:
        max_exec = int(rule.get("max_executions"))
        if max_exec <= 0:
            errors.append(f"{rule_id}: max_executions must be positive")
    except (TypeError, ValueError):
        errors.append(f"{rule_id}: invalid max_executions")
    try:
        floor = float(rule.get("min_net_exit_price"))
        if floor <= 0:
            errors.append(f"{rule_id}: min_net_exit_price must be positive")
    except (TypeError, ValueError):
        errors.append(f"{rule_id}: invalid min_net_exit_price")
    expires = _parse_expiry_ms(rule.get("expires_at"))
    if expires is None:
        errors.append(f"{rule_id}: invalid expires_at")
    elif expires <= int(now_ms or time.time() * 1000):
        errors.append(f"{rule_id}: expired")
    # Fuzzy-only rules (match/outcome without token) are not executable.
    if not tokens and any(rule.get(k) for k in ("match", "managed_outcomes", "outcome_patterns")):
        errors.append(f"{rule_id}: fuzzy match/outcome rule without token_id is not executable")
    return errors


def detect_overlapping_rules(rules: list[Mapping[str, Any]]) -> list[str]:
    """Detect token collisions and ambiguous outcome-only overlaps."""
    errors: list[str] = []
    token_owner: dict[str, str] = {}
    for rule in rules:
        rule_id = str(rule.get("rule_id") or rule.get("id") or "<unnamed>")
        for token in rule_token_ids(rule):
            owner = token_owner.get(token)
            if owner and owner != rule_id:
                errors.append(f"token {token[:16]}… claimed by {owner} and {rule_id}")
            token_owner[token] = rule_id

    fuzzy_keys: dict[tuple[str, str], str] = {}
    for rule in rules:
        rule_id = str(rule.get("rule_id") or rule.get("id") or "<unnamed>")
        if rule_token_ids(rule):
            continue
        match = _norm_key(rule.get("match"))
        for outcome in _listify(rule.get("managed_outcomes")) + _listify(rule.get("outcome_patterns")):
            key = (match, _norm_key(outcome))
            if not key[1]:
                continue
            owner = fuzzy_keys.get(key)
            if owner and owner != rule_id:
                errors.append(f"ambiguous outcome rule {owner} overlaps {rule_id} on {key}")
            fuzzy_keys[key] = rule_id
    return errors


def validate_sell_plan_rules(
    rules: list[Mapping[str, Any]],
    *,
    now_ms: int | None = None,
    require_contract: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Filter enabled rules and return (valid_rules, errors)."""
    enabled = [dict(r) for r in rules if isinstance(r, dict) and r.get("enabled", True)]
    errors: list[str] = []
    if require_contract:
        for rule in enabled:
            errors.extend(validate_rule_contract(rule, now_ms=now_ms))
    errors.extend(detect_overlapping_rules(enabled))
    if errors:
        return [], errors
    return enabled, []


def bind_rule_to_position(
    rule: Mapping[str, Any],
    position: Mapping[str, Any],
) -> tuple[bool, str]:
    """Require exact token_id + position_id binding before a real SELL."""
    rule_id = str(rule.get("rule_id") or rule.get("id") or "<unnamed>")
    tokens = set(rule_token_ids(rule))
    token = str(position.get("token_id") or "").strip()
    if not token:
        return False, f"{rule_id}: position missing token_id"
    if tokens and token not in tokens:
        return False, f"{rule_id}: token mismatch ({token[:16]}…)"
    rule_pos = str(rule.get("position_id") or "").strip()
    pos_id = str(position.get("position_id") or "").strip()
    if not rule_pos:
        return False, f"{rule_id}: rule missing position_id"
    if not pos_id:
        return False, f"{rule_id}: position missing position_id"
    if rule_pos != pos_id:
        return False, f"{rule_id}: position_id mismatch ({pos_id} != {rule_pos})"
    return True, f"{rule_id}: bound {token[:16]}…/{pos_id}"
