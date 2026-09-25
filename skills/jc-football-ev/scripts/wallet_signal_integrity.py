#!/usr/bin/env python3
"""Pure helpers for auditable, read-only wallet signals.

This module intentionally separates three different observations:

* executions: official Data API trades or independently verifiable OrderFilled
  logs; these are the only records allowed to carry BUY/SELL direction;
* valuations: position ``currentValue`` and price changes; these are never
  interpreted as cash flow;
* holder membership: top-N discovery; disappearing from top-N is not a sale.

All outputs are auxiliary evidence.  Nothing in this module produces or
adjusts a fair probability, order, stake, or trade instruction.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import defaultdict
from statistics import median
from typing import Any, Iterable

SCHEMA_VERSION = "wallet-signal-integrity-v1"
LOW_ODDS_CUTOFF = 0.95
WIN_CUTOFF = 0.99
LOSS_CUTOFF = 0.01

SOCCER_MARKERS = (
    "soccer",
    "association football",
    "fifwc",
    "fifa",
    "world-cup",
    "world cup",
    "uefa",
    "champions-league",
    "europa-league",
    "premier-league",
    "la-liga",
    "serie-a",
    "bundesliga",
    "ligue-1",
    "mls",
    "copa-",
)

NON_DIRECTIONAL_ROLES = {
    "arbitrage",
    "hft_bot",
    "market_maker",
    "portfolio_hedge",
    "safety",
    "unknown",
}


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def normalize_wallet(value: Any) -> str:
    return str(value or "").strip().lower()


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _deaccent(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(char for char in text if not unicodedata.combining(char))


def _stable_id(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dedupe_provenance(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        key = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def build_wallet_registry(
    fixed_rows: Iterable[dict[str, Any]] = (),
    event: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Merge fixed watchlist and dynamic top holders without losing origin.

    Dynamic discovery never makes a wallet followable by itself.  A wallet is
    followable only when the fixed watchlist explicitly says so; later profile
    and portfolio-role gates may still exclude it.
    """

    registry: dict[str, dict[str, Any]] = {}
    for row in fixed_rows:
        wallet = normalize_wallet(row.get("wallet"))
        if not wallet:
            continue
        entry = registry.setdefault(
            wallet,
            {
                "wallet": wallet,
                "label": row.get("label", ""),
                "type": row.get("type", ""),
                "is_followable": False,
                "weight": 0.0,
                "provenance": [],
            },
        )
        entry["label"] = entry.get("label") or row.get("label", "")
        entry["type"] = entry.get("type") or row.get("type", "")
        entry["is_followable"] = bool(entry["is_followable"] or _truthy(row.get("is_followable")))
        entry["weight"] = max(parse_float(entry.get("weight")), parse_float(row.get("weight")))
        entry["provenance"].append(
            {
                "source": "fixed_watchlist",
                "label": row.get("label", ""),
                "declared_type": row.get("type", ""),
                "priority": row.get("priority", ""),
            }
        )

    if event:
        observed_at = (event.get("holder_observation") or {}).get("observed_at")
        requested_limit = (event.get("holder_observation") or {}).get("requested_limit")
        for market in event.get("markets", []):
            condition_id = str(market.get("conditionId") or "")
            for outcome in market.get("outcomes", []):
                token_id = str(outcome.get("clob_token_id") or "")
                for rank, holder in enumerate(outcome.get("top_holders", []), 1):
                    wallet = normalize_wallet(holder.get("wallet") or holder.get("proxyWallet"))
                    if not wallet:
                        continue
                    entry = registry.setdefault(
                        wallet,
                        {
                            "wallet": wallet,
                            "label": holder.get("name", ""),
                            "type": "dynamic_top_holder",
                            "is_followable": False,
                            "weight": 0.0,
                            "provenance": [],
                        },
                    )
                    entry["label"] = entry.get("label") or holder.get("name", "")
                    provenance = holder.get("provenance") or {
                        "source": "dynamic_top_holder",
                        "event_id": event.get("event_id"),
                        "condition_id": condition_id,
                        "token_id": token_id,
                        "outcome": outcome.get("name"),
                        "rank": rank,
                        "requested_top_n": requested_limit,
                        "observed_at": observed_at,
                    }
                    if isinstance(provenance, dict):
                        entry["provenance"].append(provenance)
                    elif isinstance(provenance, list):
                        entry["provenance"].extend(p for p in provenance if isinstance(p, dict))

    for entry in registry.values():
        entry["provenance"] = _dedupe_provenance(entry["provenance"])
        entry["discovery_sources"] = sorted({p.get("source", "unknown") for p in entry["provenance"]})
    return sorted(registry.values(), key=lambda row: row["wallet"])


def normalize_activity_trade(row: dict[str, Any], wallet: str) -> dict[str, Any] | None:
    """Normalize one official Data API activity trade.

    Activity rows are accepted only when they explicitly identify a TRADE and
    a BUY/SELL side.  Position/value rows cannot pass this function.
    """

    activity_type = str(row.get("type") or row.get("activityType") or "").strip().upper()
    side = str(row.get("side") or "").strip().upper()
    if activity_type != "TRADE" or side not in {"BUY", "SELL"}:
        return None
    usd = parse_float(row.get("usdcSize") or row.get("cashAmount") or row.get("amountUsd"))
    size = parse_float(row.get("size") or row.get("shares") or row.get("amount"))
    price = parse_float(row.get("price"))
    if usd <= 0 and size > 0 and price > 0:
        usd = size * price
    if usd <= 0:
        return None
    tx_hash = str(row.get("transactionHash") or row.get("txHash") or "")
    raw_id = str(row.get("id") or row.get("tradeId") or "")
    identity = {
        "wallet": normalize_wallet(wallet),
        "tx": tx_hash,
        "id": raw_id,
        "timestamp": row.get("timestamp"),
        "condition": row.get("conditionId"),
        "asset": row.get("asset") or row.get("tokenId"),
        "side": side,
        "usd": round(usd, 8),
        "size": round(size, 8),
        "price": round(price, 8),
    }
    execution_id = raw_id or (
        f"{tx_hash}:{row.get('logIndex', '')}" if tx_hash else f"activity:{_stable_id(identity)}"
    )
    return {
        "execution_id": execution_id,
        "wallet": normalize_wallet(wallet),
        "source": "polymarket_data_api_activity",
        "source_lineage": "official_trade_activity",
        "verification": "official_data_api_trade",
        "directional": True,
        "side": side,
        "signed_flow_usd": round(usd if side == "BUY" else -usd, 2),
        "usd": round(usd, 2),
        "size": size,
        "price": price,
        "timestamp": row.get("timestamp"),
        "transaction_hash": tx_hash or None,
        "condition_id": str(row.get("conditionId") or ""),
        "token_id": str(row.get("asset") or row.get("tokenId") or ""),
        "outcome": row.get("outcome", ""),
        "market_title": row.get("title") or row.get("marketTitle") or "",
        "slug": row.get("slug") or row.get("eventSlug") or "",
    }


def normalize_order_filled(row: dict[str, Any], wallet: str) -> dict[str, Any] | None:
    """Verify and normalize a decoded CTF Exchange ``OrderFilled`` log.

    BUY/SELL is derived from which asset the monitored maker/taker gave and
    received.  An explicit, unverified ``side`` field is deliberately ignored.
    """

    if str(row.get("event") or row.get("eventName") or "") != "OrderFilled":
        return None
    tx_hash = str(row.get("transactionHash") or "")
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
        return None
    try:
        block_number = int(row["blockNumber"])
        log_index = int(row["logIndex"])
    except (KeyError, TypeError, ValueError):
        return None
    if block_number <= 0 or log_index < 0:
        return None

    wallet_norm = normalize_wallet(wallet)
    maker = normalize_wallet(row.get("maker"))
    taker = normalize_wallet(row.get("taker"))
    if wallet_norm not in {maker, taker}:
        return None
    maker_asset = str(row.get("makerAssetId") or "")
    taker_asset = str(row.get("takerAssetId") or "")
    outcome_token = str(row.get("outcomeTokenId") or row.get("tokenId") or "")
    condition_id = str(row.get("conditionId") or "")
    if not maker_asset or not taker_asset or not outcome_token or not condition_id:
        return None
    maker_amount = parse_float(row.get("makerAmountFilled"))
    taker_amount = parse_float(row.get("takerAmountFilled"))
    if maker_amount <= 0 or taker_amount <= 0:
        return None

    if wallet_norm == maker:
        given_asset, given_amount = maker_asset, maker_amount
        received_asset, received_amount = taker_asset, taker_amount
    else:
        given_asset, given_amount = taker_asset, taker_amount
        received_asset, received_amount = maker_asset, maker_amount

    collateral_asset = str(row.get("collateralAssetId", "0"))
    collateral_decimals = int(parse_float(row.get("collateralDecimals"), 6))
    outcome_decimals = int(parse_float(row.get("outcomeDecimals"), 6))
    if received_asset == outcome_token and given_asset == collateral_asset:
        side = "BUY"
        usd = given_amount / (10**collateral_decimals)
        shares = received_amount / (10**outcome_decimals)
    elif given_asset == outcome_token and received_asset == collateral_asset:
        side = "SELL"
        usd = received_amount / (10**collateral_decimals)
        shares = given_amount / (10**outcome_decimals)
    else:
        return None
    if usd <= 0 or shares <= 0:
        return None
    price = usd / shares
    if not (0 < price <= 1.01):
        return None
    return {
        "execution_id": f"{tx_hash}:{log_index}",
        "wallet": wallet_norm,
        "source": "polymarket_ctf_exchange",
        "source_lineage": "verified_onchain_order_filled",
        "verification": "decoded_assets_and_participant",
        "directional": True,
        "side": side,
        "signed_flow_usd": round(usd if side == "BUY" else -usd, 2),
        "usd": round(usd, 2),
        "size": shares,
        "price": round(price, 8),
        "timestamp": row.get("timestamp"),
        "transaction_hash": tx_hash,
        "block_number": block_number,
        "log_index": log_index,
        "condition_id": condition_id,
        "token_id": outcome_token,
        "outcome": row.get("outcome", ""),
        "market_title": row.get("title") or row.get("marketTitle") or "",
        "slug": row.get("slug") or row.get("eventSlug") or "",
    }


def is_soccer_position(row: dict[str, Any]) -> bool:
    """Return True only when the upstream category or text identifies soccer."""

    explicit = " ".join(
        str(row.get(key) or "").lower()
        for key in ("sport", "sportsType", "category", "subcategory", "league")
    )
    if any(value in explicit for value in ("soccer", "association football")):
        return True
    if any(value in explicit for value in ("american football", "nfl", "college football")):
        return False
    blob = " ".join(
        str(row.get(key) or "").lower()
        for key in ("eventSlug", "slug", "title", "question", "tags")
    )
    return any(marker in blob for marker in SOCCER_MARKERS)


def wilson_lower_bound(wins: int, sample_size: int, z: float = 1.96) -> float:
    if sample_size <= 0:
        return 0.0
    phat = wins / sample_size
    denominator = 1.0 + z * z / sample_size
    centre = phat + z * z / (2 * sample_size)
    margin = z * math.sqrt((phat * (1.0 - phat) + z * z / (4 * sample_size)) / sample_size)
    return max(0.0, (centre - margin) / denominator)


def _event_key(row: dict[str, Any]) -> tuple[str, str]:
    for key in ("eventId", "event_id", "eventSlug", "event_slug"):
        value = str(row.get(key) or "").strip().lower()
        if value:
            return f"{key}:{value}", key
    condition = str(row.get("conditionId") or row.get("condition_id") or "").strip().lower()
    if condition:
        return f"condition:{condition}", "condition_fallback"
    title = re.sub(r"\s+", " ", str(row.get("title") or row.get("question") or "").strip().lower())
    return f"title:{title}", "title_fallback"


def _position_identity(row: dict[str, Any]) -> str:
    asset = str(row.get("asset") or row.get("tokenId") or "")
    if asset:
        return f"asset:{asset}"
    payload = {
        "condition": row.get("conditionId"),
        "outcome": row.get("outcome"),
        "avgPrice": row.get("avgPrice"),
        "totalBought": row.get("totalBought"),
        "timestamp": row.get("timestamp"),
    }
    return f"fallback:{_stable_id(payload)}"


def summarize_settled_soccer_history(
    rows: list[dict[str, Any]],
    *,
    min_sample: int = 20,
    include_event_samples: bool = True,
) -> dict[str, Any]:
    """Aggregate settled soccer positions into one audited sample per event."""

    deduped: dict[str, dict[str, Any]] = {}
    duplicate_rows = 0
    for row in rows:
        identity = _position_identity(row)
        if identity in deduped:
            duplicate_rows += 1
            continue
        deduped[identity] = row

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    key_quality: dict[str, str] = {}
    excluded_non_soccer = excluded_unsettled = excluded_invalid = excluded_missing_event_identity = 0
    for row in deduped.values():
        if not is_soccer_position(row):
            excluded_non_soccer += 1
            continue
        cur_price = parse_float(row.get("curPrice"), -1.0)
        if not (cur_price >= WIN_CUTOFF or cur_price <= LOSS_CUTOFF):
            excluded_unsettled += 1
            continue
        shares = parse_float(row.get("totalBought") or row.get("shares") or row.get("amount"))
        entry_price = parse_float(row.get("avgPrice"), -1.0)
        if shares <= 0 or not (0.0 <= entry_price <= 1.0):
            excluded_invalid += 1
            continue
        event_key, quality = _event_key(row)
        if quality in {"condition_fallback", "title_fallback"}:
            excluded_missing_event_identity += 1
            continue
        grouped[event_key].append(row)
        key_quality[event_key] = quality

    samples: list[dict[str, Any]] = []
    total_cost = total_payout = total_shares = 0.0
    entry_prices: list[float] = []
    event_wins = event_losses = event_flats = 0
    hedged_events = 0
    for event_key, event_rows in sorted(grouped.items()):
        event_cost = event_payout = event_shares = 0.0
        conditions: set[str] = set()
        outcomes: set[str] = set()
        for row in event_rows:
            shares = parse_float(row.get("totalBought") or row.get("shares") or row.get("amount"))
            entry = parse_float(row.get("avgPrice"))
            settlement = 1.0 if parse_float(row.get("curPrice")) >= WIN_CUTOFF else 0.0
            event_cost += shares * entry
            event_payout += shares * settlement
            event_shares += shares
            conditions.add(str(row.get("conditionId") or ""))
            outcomes.add(str(row.get("outcome") or ""))
        pnl = event_payout - event_cost
        roi = (pnl / event_cost) if event_cost > 0 else 0.0
        avg_entry = (event_cost / event_shares) if event_shares > 0 else 0.0
        if pnl > 1e-9:
            result = "win"
            event_wins += 1
        elif pnl < -1e-9:
            result = "loss"
            event_losses += 1
        else:
            result = "flat"
            event_flats += 1
        hedged = len(conditions) > 1 or len(outcomes) > 1
        hedged_events += int(hedged)
        total_cost += event_cost
        total_payout += event_payout
        total_shares += event_shares
        entry_prices.append(avg_entry)
        samples.append(
            {
                "event_key": event_key,
                "event_key_quality": key_quality[event_key],
                "position_count": len(event_rows),
                "condition_count": len(conditions),
                "entry_price_weighted": round(avg_entry, 4),
                "cost_usd": round(event_cost, 2),
                "payout_usd": round(event_payout, 2),
                "pnl_usd": round(pnl, 2),
                "roi": round(roi, 4),
                "result": result,
                "hedged": hedged,
            }
        )

    decisive_events = event_wins + event_losses
    win_rate = event_wins / decisive_events if decisive_events else 0.0
    wilson = wilson_lower_bound(event_wins, decisive_events)
    pnl = total_payout - total_cost
    roi = pnl / total_cost if total_cost > 0 else 0.0
    weighted_entry = total_cost / total_shares if total_shares > 0 else 0.0
    summary: dict[str, Any] = {
        "history_scope": "settled_soccer_event_deduplicated",
        "history_source": "polymarket_closed_positions",
        "pnl_method": "settlement_reconstruction_totalBought_x_curPrice_minus_cost",
        "rows_seen": len(rows),
        "deduplicated_position_rows": len(deduped),
        "duplicate_rows_removed": duplicate_rows,
        "excluded_non_soccer_rows": excluded_non_soccer,
        "excluded_unsettled_rows": excluded_unsettled,
        "excluded_invalid_rows": excluded_invalid,
        "excluded_missing_event_identity_rows": excluded_missing_event_identity,
        "soccer_settled_event_count": decisive_events,
        "soccer_flat_event_count": event_flats,
        "soccer_win_event_count": event_wins,
        "soccer_loss_event_count": event_losses,
        "soccer_win_rate": round(win_rate, 4),
        "soccer_win_rate_wilson_lb": round(wilson, 4),
        "soccer_cost_usd": round(total_cost, 2),
        "soccer_payout_usd": round(total_payout, 2),
        "soccer_pnl_usd": round(pnl, 2),
        "soccer_roi": round(roi, 4),
        "soccer_entry_price_weighted": round(weighted_entry, 4),
        "soccer_entry_price_median_event": round(median(entry_prices), 4) if entry_prices else 0.0,
        "soccer_hedged_event_count": hedged_events,
        "historical_sample_sufficient": decisive_events >= min_sample,
        "min_sample": min_sample,
    }
    if include_event_samples:
        summary["settled_soccer_events"] = samples
    return summary


def history_multiplier(history: dict[str, Any], min_sample: int = 20) -> float:
    """Conservative observation-only multiplier based on soccer event history."""

    sample_size = int(parse_float(history.get("soccer_settled_event_count")))
    if sample_size < min_sample or not history.get("historical_sample_sufficient", sample_size >= min_sample):
        return 1.0
    lower = parse_float(history.get("soccer_win_rate_wilson_lb"))
    roi = parse_float(history.get("soccer_roi"))
    if roi <= 0:
        return 0.8
    if lower >= 0.60:
        return 1.20
    if lower >= 0.55:
        return 1.10
    if lower < 0.45:
        return 0.80
    return 1.0


def _canonical_moneyline_result(event: dict[str, Any], market: dict[str, Any]) -> str | None:
    market_type = str(market.get("sports_market_type") or market.get("market_type") or "").lower()
    if "moneyline" not in market_type and "draw" not in market_type:
        return None
    label = _deaccent(
        " ".join(
            str(market.get(key) or "")
            for key in ("group_item", "question", "slug")
        )
    ).lower()
    if "draw" in label or "tie" in label:
        return "draw"
    home = _deaccent(event.get("home")).lower().strip()
    away = _deaccent(event.get("away")).lower().strip()
    if home and home in label:
        return "home_win"
    if away and away in label:
        return "away_win"
    return None


def classify_event_wallet_roles(
    event: dict[str, Any],
    profile_classes: dict[str, str] | None = None,
    *,
    safety_cutoff: float = LOW_ODDS_CUTOFF,
) -> dict[str, dict[str, Any]]:
    """Classify event-level wallet portfolios across mutually exclusive claims."""

    profile_classes = {normalize_wallet(k): v for k, v in (profile_classes or {}).items()}
    wallets: dict[str, dict[str, Any]] = {}
    for market in event.get("markets", []):
        condition_id = str(market.get("conditionId") or "")
        canonical = _canonical_moneyline_result(event, market)
        for outcome in market.get("outcomes", []):
            outcome_name = str(outcome.get("name") or "")
            price = parse_float(outcome.get("price"))
            for holder in outcome.get("top_holders", []):
                wallet = normalize_wallet(holder.get("wallet") or holder.get("proxyWallet"))
                if not wallet:
                    continue
                record = wallets.setdefault(
                    wallet,
                    {
                        "wallet": wallet,
                        "profile_class": profile_classes.get(wallet, holder.get("profile_class", "unknown")),
                        "conditions": defaultdict(set),
                        "canonical_yes": defaultdict(lambda: {"shares": 0.0, "usd": 0.0, "cost": 0.0, "entry_known": True}),
                        "safety_observed": False,
                    },
                )
                record["conditions"][condition_id].add(outcome_name.lower())
                amount = parse_float(holder.get("amount"))
                entry_raw = holder.get("entry_price", holder.get("avgPrice", holder.get("avg_price")))
                entry_price = parse_float(entry_raw, -1.0)
                record["safety_observed"] = bool(
                    record["safety_observed"]
                    or max(price, entry_price if entry_price >= 0 else 0.0) >= safety_cutoff
                )
                if canonical and outcome_name.lower() == "yes":
                    exposure = record["canonical_yes"][canonical]
                    exposure["shares"] += amount
                    exposure["usd"] += amount * price
                    if 0.0 <= entry_price <= 1.0:
                        exposure["cost"] += amount * entry_price
                    else:
                        exposure["entry_known"] = False

    results: dict[str, dict[str, Any]] = {}
    for wallet, raw in wallets.items():
        both_sides = sorted(
            condition for condition, sides in raw["conditions"].items() if {"yes", "no"}.issubset(sides)
        )
        canonical_yes = {
            name: {
                **values,
                "shares": round(values["shares"], 8),
                "usd": round(values["usd"], 2),
                "cost": round(values["cost"], 2),
            }
            for name, values in raw["canonical_yes"].items()
            if values["shares"] > 0
        }
        result_set = set(canonical_yes)
        all_three = {"home_win", "draw", "away_win"}.issubset(result_set)
        entry_complete = all_three and all(canonical_yes[key]["entry_known"] for key in ("home_win", "draw", "away_win"))
        guaranteed_payout = (
            min(canonical_yes[key]["shares"] for key in ("home_win", "draw", "away_win"))
            if all_three
            else 0.0
        )
        entry_cost = (
            sum(canonical_yes[key]["cost"] for key in ("home_win", "draw", "away_win"))
            if all_three
            else 0.0
        )
        arbitrage_verified = bool(entry_complete and entry_cost > 0 and guaranteed_payout > entry_cost + 1e-9)
        profile_class = str(raw.get("profile_class") or "unknown")
        flags: list[str] = []
        if both_sides or profile_class == "market_maker":
            flags.append("market_maker")
        if profile_class == "hft_bot":
            flags.append("hft_bot")
        if arbitrage_verified:
            flags.append("arbitrage")
        elif len(result_set) >= 2:
            flags.append("portfolio_hedge")
        if raw["safety_observed"] or profile_class == "safety_farmer":
            flags.append("safety")

        if "market_maker" in flags:
            role = "market_maker"
        elif "hft_bot" in flags:
            role = "hft_bot"
        elif "arbitrage" in flags:
            role = "arbitrage"
        elif "portfolio_hedge" in flags:
            role = "portfolio_hedge"
        elif "safety" in flags:
            role = "safety"
        elif len(result_set) == 1:
            role = "directional"
        else:
            role = "unknown"
        results[wallet] = {
            "wallet": wallet,
            "profile_class": profile_class,
            "portfolio_role": role,
            "role_flags": flags,
            "directional_eligible": role == "directional",
            "canonical_yes_exposures": canonical_yes,
            "both_sides_conditions": both_sides,
            "arbitrage_verification": {
                "verified": arbitrage_verified,
                "entry_prices_complete": entry_complete,
                "guaranteed_payout_usd": round(guaranteed_payout, 2),
                "entry_cost_usd": round(entry_cost, 2),
                "guaranteed_profit_usd": round(guaranteed_payout - entry_cost, 2) if entry_complete else None,
            },
            "safety_observed": bool(raw["safety_observed"]),
        }
    return results


def diff_top_holder_snapshots(
    previous: dict[str, Any] | None,
    current: dict[str, Any],
) -> list[dict[str, Any]]:
    """Diff top-N snapshots without inventing BUY/SELL events."""

    if not previous:
        return []
    events: list[dict[str, Any]] = []
    prev_tokens = previous.get("tokens", {})
    cur_tokens = current.get("tokens", {})
    for token_id in sorted(set(prev_tokens) | set(cur_tokens)):
        before = prev_tokens.get(token_id, {})
        after = cur_tokens.get(token_id, {})
        status = after.get("status", "unavailable")
        if status != "complete":
            events.append(
                {
                    "event_type": "holder_data_unavailable",
                    "token_id": token_id,
                    "directional": False,
                    "reason": after.get("reason", status),
                }
            )
            continue
        before_holders = {
            normalize_wallet(item.get("wallet")): item
            for item in before.get("holders", [])
            if normalize_wallet(item.get("wallet"))
        }
        after_holders = {
            normalize_wallet(item.get("wallet")): item
            for item in after.get("holders", [])
            if normalize_wallet(item.get("wallet"))
        }
        for wallet in sorted(before_holders.keys() - after_holders.keys()):
            events.append(
                {
                    "event_type": "top_n_dropout",
                    "wallet": wallet,
                    "token_id": token_id,
                    "directional": False,
                    "reason": "wallet_absent_from_current_top_n_not_a_verified_sell",
                }
            )
        for wallet in sorted(after_holders.keys() - before_holders.keys()):
            events.append(
                {
                    "event_type": "top_n_entry",
                    "wallet": wallet,
                    "token_id": token_id,
                    "directional": False,
                    "reason": "new_top_n_membership_not_a_verified_buy",
                }
            )
    return events


def auxiliary_signal_metadata(*, reason: str = "wallet_factor_not_promoted") -> dict[str, Any]:
    return {
        "signal_role": "auxiliary_wallet_evidence",
        "validation_status": "unvalidated_for_probability_adjustment",
        "recommended_action": "NO_BET",
        "affects_fair_probability": False,
        "fair_probability_adjustment": 0.0,
        "reason": reason,
        "lineage": {
            "wallet": "polymarket_wallet_observation",
            "market_context": "polymarket_market",
            "independent_probability_evidence_count": 0,
        },
    }
