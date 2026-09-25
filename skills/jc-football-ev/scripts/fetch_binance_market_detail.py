#!/usr/bin/env python3
"""Phase 1 helper: resolve a specific match/market to its tokenIds.

Reuses the market list fetch, filters by keyword, and prints the per-outcome
tokenId mapping needed for Get Quote / Place Order. Use --input for offline
parsing of a saved raw response.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from binance_common import BinanceError, load_env, md_table, skill_root
from fetch_binance_prediction_markets import fetch_pages, keyword_filter, normalize


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve a match to Binance tokenIds.")
    parser.add_argument("--keyword", required=True, help="e.g. 'Netherlands Morocco'")
    parser.add_argument("--market-type", default="", help="Optional filter: team_to_advance|total|moneyline|spread|exact_score|penalty")
    parser.add_argument("--input", type=Path, help="Saved raw market/list JSON")
    parser.add_argument("--out", type=Path, help="JSON output path for the resolved token map")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    if args.input:
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        topics = payload.get("marketTopics", []) if isinstance(payload, dict) else payload
    else:
        env = load_env(args.env)
        try:
            topics = fetch_pages(env, "VOLUME", 100, 3, 2.0)
        except BinanceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    rows = keyword_filter(normalize(topics), args.keyword)
    if args.market_type:
        rows = [r for r in rows if r["market_type"] == args.market_type]

    if not rows:
        print("未找到匹配市场。", file=sys.stderr)
        return 1

    token_map = [
        {
            "marketTopicId": r["marketTopicId"],
            "marketId": r["marketId"],
            "tokenId": r["tokenId"],
            "market_title": r["market_title"],
            "outcome": r["outcome"],
            "market_type": r["market_type"],
            "price": r["price"],
            "chance": r["chance"],
            "trading_status": r["trading_status"],
        }
        for r in rows
    ]

    out_path = args.out or (skill_root() / "data" / "binance_market_snapshots" / f"tokenmap_{args.keyword.lower().replace(' ', '_')}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(token_map, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"匹配 {len(token_map)} 个选项。tokenId 映射: {out_path}")
    print(
        md_table(
            ["盘口", "选项", "玩法", "tokenId", "price", "状态"],
            [[t["market_title"][:24], t["outcome"], t["market_type"], t["tokenId"], t["price"], t["trading_status"]] for t in token_map],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
