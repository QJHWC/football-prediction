#!/usr/bin/env python3
"""Fetch a Polymarket event by slug and flatten its markets.

Uses the public Gamma API (no auth, free). Returns a structured JSON list of
markets with the fields we use for whale analysis:

  conditionId, question, slug, market_type, outcomes (name/price/index),
  liquidity, volume, volume24hr, oneDayPriceChange, lastTradePrice, bestBid,
  bestAsk, sportsMarketType, end_date, context_description (FIFA pre-match
  analysis).

Use as a library (fetch_event) or CLI:
  python3 fetch_polymarket_event.py --slug fifwc-civ-nor-2026-06-30
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from binance_common import classify_market, get_json, md_table, skill_root, slug as path_slug

GAMMA_BASE = "https://gamma-api.polymarket.com"


def parse_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def fetch_event(slug: str) -> dict[str, Any]:
    url = f"{GAMMA_BASE}/events?slug={urllib.parse.quote(slug)}"
    data = get_json(url)
    if not isinstance(data, list) or not data:
        raise RuntimeError(f"未找到事件 slug={slug}")
    return data[0]


def fetch_events_by_series(series_slug: str, date_iso: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Fetch active events in a series; optionally filter by ISO date (YYYY-MM-DD)."""
    params: dict[str, Any] = {"series_slug": series_slug, "limit": limit, "active": "true", "closed": "false"}
    if date_iso:
        params["start_date_min"] = f"{date_iso}T00:00:00Z"
        params["start_date_max"] = f"{date_iso}T23:59:59Z"
    url = f"{GAMMA_BASE}/events?{urllib.parse.urlencode(params)}"
    data = get_json(url)
    return data if isinstance(data, list) else []


def normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    teams = event.get("teams") or []
    home = (teams[0].get("name") if len(teams) > 0 else "") or ""
    away = (teams[1].get("name") if len(teams) > 1 else "") or ""
    markets_out: list[dict[str, Any]] = []
    for m in event.get("markets", []) or []:
        try:
            outcome_names = json.loads(m.get("outcomes") or "[]")
        except json.JSONDecodeError:
            outcome_names = []
        try:
            outcome_prices = [parse_float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
        except json.JSONDecodeError:
            outcome_prices = []
        try:
            clob_tokens = json.loads(m.get("clobTokenIds") or "[]")
        except json.JSONDecodeError:
            clob_tokens = []
        outcomes = [
            {
                "index": i,
                "name": outcome_names[i] if i < len(outcome_names) else "",
                "price": outcome_prices[i] if i < len(outcome_prices) else 0.0,
                "clob_token_id": clob_tokens[i] if i < len(clob_tokens) else "",
            }
            for i in range(len(outcome_names))
        ]
        markets_out.append(
            {
                "conditionId": m.get("conditionId", ""),
                "question": m.get("question", ""),
                "slug": m.get("slug", ""),
                "market_type": classify_market(m.get("question", ""), m.get("groupItemTitle", "")),
                "sports_market_type": m.get("sportsMarketType", ""),
                "group_item": m.get("groupItemTitle", ""),
                "outcomes": outcomes,
                "liquidity": parse_float(m.get("liquidityNum") or m.get("liquidity")),
                "volume": parse_float(m.get("volumeNum") or m.get("volume")),
                "volume24hr": parse_float(m.get("volume24hr")),
                "one_day_price_change": parse_float(m.get("oneDayPriceChange")),
                "last_trade_price": parse_float(m.get("lastTradePrice")),
                "best_bid": parse_float(m.get("bestBid")),
                "best_ask": parse_float(m.get("bestAsk")),
                "spread": parse_float(m.get("spread")),
                "accepting_orders": m.get("acceptingOrders"),
                "end_date": m.get("endDate", ""),
            }
        )
    meta = event.get("eventMetadata") or {}
    return {
        "event_id": event.get("id"),
        "slug": event.get("slug", ""),
        "title": event.get("title", ""),
        "home": home,
        "away": away,
        "start_time": event.get("startTime", ""),
        "end_date": event.get("endDate", ""),
        "liquidity": parse_float(event.get("liquidity")),
        "volume": parse_float(event.get("volume")),
        "volume24hr": parse_float(event.get("volume24hr")),
        "open_interest": parse_float(event.get("openInterest")),
        "competitive": parse_float(event.get("competitive")),
        "context_description": meta.get("context_description", ""),
        "markets": markets_out,
    }


def render_summary(event: dict[str, Any]) -> str:
    rows = []
    for m in event["markets"]:
        for o in m["outcomes"]:
            rows.append([
                m["sports_market_type"] or m["market_type"],
                m["question"][:30],
                o["name"],
                o["price"],
                m["one_day_price_change"],
                f"{m['liquidity']:,.0f}",
                f"{m['volume24hr']:,.0f}",
            ])
    lines = [
        f"# {event['title']}",
        "",
        f"- slug: {event['slug']}",
        f"- 开赛: {event['start_time']}",
        f"- 总流动性: {event['liquidity']:,.0f}",
        f"- 24h成交: {event['volume24hr']:,.0f}",
        f"- 竞争度: {event['competitive']:.3f}",
        "",
    ]
    if event.get("context_description"):
        lines += ["## 赛前分析", "", event["context_description"], ""]
    lines += ["## 市场快照", md_table(["玩法", "盘口", "选项", "price", "24h变化", "流动性", "24h成交"], rows)]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch a Polymarket event by slug.")
    parser.add_argument("--slug", required=True, help="Event slug, e.g. fifwc-civ-nor-2026-06-30")
    parser.add_argument("--out", type=Path, help="JSON output path")
    parser.add_argument("--report", type=Path, help="Markdown report output path")
    args = parser.parse_args()

    try:
        raw = fetch_event(args.slug)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2
    event = normalize_event(raw)

    out_path = args.out or (skill_root() / "data" / "polymarket_events" / f"{path_slug(args.slug)}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"事件 JSON 已保存: {out_path}")

    summary = render_summary(event)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(summary, encoding="utf-8")
        print(f"报告: {args.report}")
    else:
        print()
        print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
