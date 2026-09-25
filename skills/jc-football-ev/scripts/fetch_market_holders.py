#!/usr/bin/env python3
"""Fetch top holders for one or more Polymarket markets.

Uses the public Data API endpoint GET /holders (no auth, free). Returns the
top-N holders per outcome token, mapped back to the outcome name + price using
the event JSON produced by fetch_polymarket_event.py.

CLI:
  python3 fetch_market_holders.py --slug fifwc-civ-nor-2026-06-30 --limit 20

Library:
  from fetch_market_holders import fetch_holders, attach_holders_to_event
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from binance_common import get_json, md_table, skill_root, slug as path_slug
from fetch_polymarket_event import fetch_event, normalize_event
from wallet_signal_integrity import build_wallet_registry

DATA_API = "https://data-api.polymarket.com"


def fetch_holders(condition_ids: list[str], limit: int = 20, min_balance: int = 1) -> list[dict[str, Any]]:
    """Call GET /holders for one or more conditionIds (comma-joined)."""
    if not condition_ids:
        return []
    params = {"market": ",".join(condition_ids), "limit": str(limit), "minBalance": str(min_balance)}
    url = f"{DATA_API}/holders?{urllib.parse.urlencode(params, safe=',')}"
    data = get_json(url)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    raise RuntimeError("holders API returned an unexpected payload")


def attach_holders_to_event(
    event: dict[str, Any],
    limit: int = 20,
    *,
    fetch_fn: Any = fetch_holders,
    observed_at: int | None = None,
) -> dict[str, Any]:
    """For each market+outcome in the normalized event, attach top holders.

    The /holders endpoint returns entries keyed by token (the same as
    clob_token_id on the outcome). We map back using clob_token_id.
    """
    condition_ids = [m["conditionId"] for m in event["markets"] if m.get("conditionId")]
    observed_at = observed_at if observed_at is not None else int(time.time() * 1000)
    fetch_error: str | None = None
    try:
        holders_resp = fetch_fn(condition_ids, limit=limit)
        if not isinstance(holders_resp, list):
            raise RuntimeError("holders fetch function returned a non-list payload")
        global_status = "complete"
    except Exception as exc:  # noqa: BLE001 - preserve unavailable state
        holders_resp = []
        global_status = "unavailable"
        fetch_error = str(exc)
    by_token: dict[str, list[dict[str, Any]]] = {}
    for entry in holders_resp:
        token = str(entry.get("token") or "")
        if token:
            by_token[token] = entry.get("holders", []) or []
    for market in event["markets"]:
        for outcome in market["outcomes"]:
            token = str(outcome.get("clob_token_id") or "")
            holders = by_token.get(token, [])
            token_status = (
                "unavailable"
                if global_status == "unavailable"
                else ("complete" if token in by_token else "not_returned")
            )
            outcome["top_holders"] = [
                {
                    "wallet": h.get("proxyWallet", ""),
                    "name": h.get("name") or h.get("pseudonym") or "",
                    "amount": float(h.get("amount") or 0),
                    "verified": bool(h.get("verified")),
                    "provenance": {
                        "source": "dynamic_top_holder",
                        "event_id": event.get("event_id"),
                        "condition_id": market.get("conditionId", ""),
                        "token_id": token,
                        "outcome": outcome.get("name", ""),
                        "rank": rank,
                        "requested_top_n": limit,
                        "observed_at": observed_at,
                    },
                }
                for rank, h in enumerate(holders, 1)
            ]
            outcome["top_holders_total_shares"] = sum(h["amount"] for h in outcome["top_holders"])
            outcome["top_holders_total_usd"] = round(outcome["top_holders_total_shares"] * float(outcome.get("price") or 0), 2)
            outcome["top_holders_observation"] = {
                "status": token_status,
                "complete": token_status == "complete",
                "requested_top_n": limit,
                "returned_count": len(outcome["top_holders"]),
                "observed_at": observed_at,
                "reason": fetch_error if token_status == "unavailable" else (
                    "token_missing_from_response_empty_vs_api_omission_ambiguous"
                    if token_status == "not_returned"
                    else None
                ),
            }
    event["holder_observation"] = {
        "source": "polymarket_data_api_holders",
        "status": global_status,
        "requested_limit": limit,
        "observed_at": observed_at,
        "error": fetch_error,
        "membership_semantics": "top_n_snapshot_not_trade_flow",
    }
    return event


def wallet_registry_from_event(
    event: dict[str, Any],
    fixed_watchlist: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build one registry contract for dynamic and fixed wallet discovery."""

    return build_wallet_registry(fixed_watchlist or [], event)


def render_holders_report(event: dict[str, Any], top_n: int = 5) -> str:
    lines = [
        f"# 巨鲸顶级持仓：{event['title']}",
        "",
        f"- slug: {event['slug']}",
        f"- 开赛: {event['start_time']}",
        f"- 总流动性: {event['liquidity']:,.0f}    24h成交: {event['volume24hr']:,.0f}",
        "",
    ]
    if event.get("context_description"):
        lines += ["## 赛前分析（FIFA）", "", event["context_description"], ""]
    for market in event["markets"]:
        for outcome in market["outcomes"]:
            holders = outcome.get("top_holders", [])[:top_n]
            if not holders:
                continue
            title = market.get("group_item") or market.get("question", "")
            lines.append(f"## {title} → {outcome['name']}（price {outcome['price']}, 24h {market['one_day_price_change']:+.3f}）")
            lines.append(f"top {top_n} 合计 {outcome['top_holders_total_shares']:,.0f} 份 ≈ ${outcome['top_holders_total_usd']:,.0f}")
            rows = [
                [
                    h["name"][:18] or h["wallet"][:10] + "...",
                    h["wallet"][:10] + "..." + h["wallet"][-4:],
                    f"{h['amount']:,.0f}",
                    f"${h['amount'] * float(outcome['price'] or 0):,.0f}",
                ]
                for h in holders
            ]
            lines.append(md_table(["昵称", "钱包", "份额", "估值"], rows))
            lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch top holders for a Polymarket event's markets.")
    parser.add_argument("--slug", required=True, help="Event slug, e.g. fifwc-civ-nor-2026-06-30")
    parser.add_argument("--limit", type=int, default=20, help="Top-N holders per outcome (max 20)")
    parser.add_argument("--top-n", type=int, default=5, help="Top-N to render in the markdown report")
    parser.add_argument("--out", type=Path, help="JSON output path")
    parser.add_argument("--report", type=Path, help="Markdown report output path")
    parser.add_argument("--sleep", type=float, default=0.5, help="Sleep after holders fetch")
    args = parser.parse_args()

    try:
        event = normalize_event(fetch_event(args.slug))
        time.sleep(args.sleep)
        event = attach_holders_to_event(event, limit=min(args.limit, 20))
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2

    out_path = args.out or (skill_root() / "data" / "polymarket_events" / f"{path_slug(args.slug)}_with_holders.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"事件+持仓 JSON 已保存: {out_path}")

    report = render_holders_report(event, top_n=args.top_n)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report, encoding="utf-8")
        print(f"报告: {args.report}")
    else:
        print()
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
