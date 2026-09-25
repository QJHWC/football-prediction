#!/usr/bin/env python3
"""Phase 1: fetch and normalize Binance prediction markets.

Calls GET /sapi/v1/w3w/wallet/prediction/market/list (signed), paginates,
filters by keyword, and flattens marketTopics -> markets -> outcomes into a
unified row format. Use --input to normalize a saved raw JSON response
offline (no API key needed).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from binance_common import (
    MARKET_LIST_PATH,
    BinanceError,
    classify_market,
    load_env,
    market_semantics,
    md_table,
    signed_request,
    skill_root,
)


FIELDS = [
    "event_id",
    "marketTopicId",
    "marketId",
    "tokenId",
    "topic_title",
    "topic_question",
    "market_title",
    "outcome",
    "market_type",
    "period",
    "settlement_scope",
    "line",
    "semantic_status",
    "price",
    "chance",
    "liquidity",
    "volume",
    "end_date",
    "status",
    "trading_status",
    "fee_rate_bps",
    "slippage_bps",
    "chain_id",
    "source_timestamp",
]


def fetch_pages(env: dict[str, str], sort_by: str, limit: int, max_pages: int, sleep: float) -> list[dict[str, Any]]:
    topics: list[dict[str, Any]] = []
    offset = 0
    for _ in range(max_pages):
        params = {"sortBy": sort_by, "orderBy": "DESC", "offset": offset, "limit": limit}
        payload = signed_request("GET", MARKET_LIST_PATH, params, env)
        batch = payload.get("marketTopics", []) if isinstance(payload, dict) else []
        topics.extend(batch)
        if not isinstance(payload, dict) or not payload.get("hasMore") or not batch:
            break
        offset += limit
        time.sleep(sleep)
    return topics


def normalize(topics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for topic in topics:
        topic_title = topic.get("title") or topic.get("question") or ""
        topic_question = topic.get("question") or topic_title
        for market in topic.get("markets", []) or []:
            market_title = market.get("title") or market.get("question") or ""
            semantics = market_semantics(
                topic_title,
                topic_question,
                market_title,
                market.get("description", ""),
            )
            market_type = semantics["family_id"]
            source_timestamp = (
                market.get("updatedAt")
                or topic.get("updatedAt")
                or topic.get("createTime")
                or ""
            )
            for outcome in market.get("outcomes", []) or []:
                rows.append(
                    {
                        "event_id": topic.get("eventId") or topic.get("marketTopicId", ""),
                        "marketTopicId": topic.get("marketTopicId", ""),
                        "marketId": market.get("marketId", ""),
                        "tokenId": outcome.get("tokenId", ""),
                        "topic_title": topic_title,
                        "topic_question": topic_question,
                        "market_title": market_title,
                        "outcome": outcome.get("name", ""),
                        "market_type": market_type,
                        "period": semantics["period"],
                        "settlement_scope": semantics["settlement_scope"],
                        "line": outcome.get("line", market.get("line", semantics["line"])),
                        "semantic_status": semantics["semantic_status"],
                        "price": outcome.get("price", ""),
                        "chance": outcome.get("chance", ""),
                        "liquidity": market.get("liquidity", topic.get("liquidity", "")),
                        "volume": market.get("tradeVolume", topic.get("tradeVolume", "")),
                        "end_date": topic.get("endDate", ""),
                        "status": topic.get("status", ""),
                        "trading_status": market.get("tradingStatus", ""),
                        "fee_rate_bps": topic.get("feeRateBps", ""),
                        "slippage_bps": topic.get("slippageBps", ""),
                        "chain_id": topic.get("chainId", ""),
                        "source_timestamp": outcome.get("updatedAt") or source_timestamp,
                    }
                )
    return rows


def _normal(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _teams(title: str) -> tuple[str, str]:
    cleaned = re.split(r"\s+-\s+(?:more markets|halftime|first half)", title, maxsplit=1, flags=re.I)[0]
    parts = re.split(r"\s+vs\.?\s+|\s+v\s+|\s+-\s+", cleaned, maxsplit=1, flags=re.I)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", "")


def _side(text: str, home: str, away: str) -> str | None:
    key = _normal(text)
    if any(word in key for word in ("draw", "tie")):
        return "draw"
    if home and (_normal(home) in key or key == _normal(home)):
        return "home"
    if away and (_normal(away) in key or key == _normal(away)):
        return "away"
    return None


def _slot_key(
    family_id: str,
    market: dict[str, Any],
    outcome: dict[str, Any],
    home: str,
    away: str,
    line: float | None,
) -> str:
    explicit = outcome.get("slot_key") or outcome.get("coverage_key")
    if explicit:
        return str(explicit).split("/", 1)[-1]
    name = str(outcome.get("name") or "")
    market_text = " ".join(
        str(market.get(key) or "") for key in ("title", "question", "description")
    )
    text = f"{market_text} {name}"
    answer_key = _normal(name)
    answer = "yes" if answer_key in {"yes", "y"} else "no" if answer_key in {"no", "n"} else None
    side = _side(market_text, home, away) or _side(name, home, away)
    lower = text.lower()
    if family_id in {"moneyline", "halftime_moneyline"} and side and answer:
        return f"{side}_{answer}"
    if family_id == "exact_score":
        score = re.search(r"\b(\d+)\s*[:\-]\s*(\d+)\b", text)
        if score and answer:
            return f"{score.group(1)}_{score.group(2)}_{answer}"
        if "other" in lower and answer:
            return f"other_{answer}"
    if family_id in {"total", "halftime_total", "corners"} and line is not None:
        direction = "over" if "over" in lower else "under" if "under" in lower else None
        if direction:
            return f"{direction}_{line:g}"
    if family_id == "spread" and line is not None and side:
        return f"{side}_{line:g}"
    if family_id == "btts" and answer:
        return answer
    if family_id in {"team_to_advance", "first_to_score"} and side:
        return side
    if family_id == "first_to_score" and any(term in lower for term in ("no goal", "no goals")):
        return "no_goal"
    return str(outcome.get("tokenId") or outcome.get("id") or "unmapped")


def normalize_json(
    topics: list[dict[str, Any]],
    *,
    fetched_at: str | None = None,
    raw_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the canonical read-only event/market/outcome JSON envelope."""
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    events: list[dict[str, Any]] = []
    for topic in topics:
        title = str(topic.get("title") or topic.get("question") or "")
        question = str(topic.get("question") or title)
        home, away = _teams(title)
        event_id = str(topic.get("eventId") or topic.get("marketTopicId") or "")
        markets: list[dict[str, Any]] = []
        for market in topic.get("markets", []) or []:
            market_title = str(market.get("title") or market.get("question") or "")
            semantics = market_semantics(title, question, market_title, str(market.get("description") or ""))
            line = market.get("line", semantics["line"])
            try:
                line = float(line) if line not in (None, "") else None
            except (TypeError, ValueError):
                line = None
            source_timestamp = str(
                market.get("updatedAt")
                or topic.get("updatedAt")
                or topic.get("createTime")
                or fetched_at
            )
            outcomes = []
            for outcome in market.get("outcomes", []) or []:
                outcomes.append({
                    "token_id": str(outcome.get("tokenId") or outcome.get("id") or "") or None,
                    "name": str(outcome.get("name") or ""),
                    "slot_key": _slot_key(
                        semantics["family_id"], market, outcome, home, away, line
                    ),
                    "price": outcome.get("price"),
                    "chance": outcome.get("chance"),
                    "liquidity": outcome.get("liquidity", market.get("liquidity", topic.get("liquidity"))),
                    "source_timestamp": str(outcome.get("updatedAt") or source_timestamp),
                })
            markets.append({
                "venue": "binance",
                "market_id": str(market.get("marketId") or market.get("id") or "") or None,
                "family_id": semantics["family_id"],
                "market_type": semantics["family_id"],
                "period": semantics["period"],
                "settlement_scope": semantics["settlement_scope"],
                "line": line,
                "semantic_status": semantics["semantic_status"],
                "status": str(market.get("tradingStatus") or topic.get("status") or "unknown").lower(),
                "source_timestamp": source_timestamp,
                "lineage_id": "market:binance",
                "information_family": "market_consensus",
                "uses_market_data": True,
                "outcomes": outcomes,
            })
        events.append({
            "event_id": event_id,
            "id": event_id,
            "title": title,
            "home": home,
            "away": away,
            "kickoff_at": topic.get("startDate") or topic.get("startTime"),
            "status": str(topic.get("status") or ""),
            "markets": markets,
        })
    return {
        "schema_version": "jc-prediction-input/v1",
        "role": "binance",
        "source": "binance_prediction_market_list",
        "source_timestamp": fetched_at,
        "fetched_at": fetched_at,
        "upstream_version": MARKET_LIST_PATH,
        "raw_sha256": raw_sha256,
        "lineage_id": "market:binance",
        "information_family": "market_consensus",
        "uses_market_data": True,
        "events": events,
        "normalization_receipt": {
            "event_count": len(events),
            "market_count": sum(len(event["markets"]) for event in events),
            "token_count": sum(
                len(market["outcomes"])
                for event in events
                for market in event["markets"]
            ),
        },
    }


def keyword_filter(rows: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    if not keyword:
        return rows
    tokens = [t for t in keyword.lower().split() if t]
    out = []
    for row in rows:
        blob = f"{row['topic_title']} {row['market_title']} {row['outcome']}".lower()
        if all(tok in blob for tok in tokens):
            out.append(row)
    return out


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in FIELDS})


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and normalize Binance prediction markets.")
    parser.add_argument("--keyword", default="", help="Space-separated terms, e.g. 'Netherlands Morocco'")
    parser.add_argument("--sort-by", default="VOLUME", choices=["RECOMMENDED", "VOLUME", "PARTICIPANTS", "CREATED_TIME", "END_DATE"])
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--sleep", type=float, default=2.0)
    parser.add_argument("--input", type=Path, help="Parse a saved raw market/list JSON instead of calling the API")
    parser.add_argument("--out", type=Path, help="CSV output path; default data/binance_market_snapshots/markets_<keyword>.csv")
    parser.add_argument("--json-out", type=Path, help="Canonical normalized JSON output (default: CSV path with .json)")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    if args.input:
        raw_bytes = args.input.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
        topics = payload.get("marketTopics", []) if isinstance(payload, dict) else payload
    else:
        env = load_env(args.env)
        try:
            topics = fetch_pages(env, args.sort_by, args.limit, args.max_pages, args.sleep)
        except BinanceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            print("提示：只读市场数据也是签名端点，请先在 .env 配置 BINANCE_API_KEY / BINANCE_API_SECRET，或用 --input 解析已保存的 JSON。", file=sys.stderr)
            return 2
        raw_bytes = json.dumps(topics, ensure_ascii=False, sort_keys=True).encode("utf-8")

    rows = keyword_filter(normalize(topics), args.keyword)

    default_name = f"markets_{(args.keyword or 'all').lower().replace(' ', '_')}.csv"
    out_path = args.out or (skill_root() / "data" / "binance_market_snapshots" / default_name)
    write_csv(out_path, rows)
    fetched_at = datetime.now(timezone.utc).isoformat()
    raw_sha256 = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    normalized_payload = normalize_json(
        topics,
        fetched_at=fetched_at,
        raw_sha256=raw_sha256,
    )
    json_path = args.json_out or out_path.with_suffix(".json")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(normalized_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    preview = [
        [r["topic_title"][:24], r["market_title"][:18], r["outcome"], r["market_type"], r["price"], r["chance"], r["liquidity"], r["volume"]]
        for r in rows[:25]
    ]
    print(
        f"已抓取 {len(topics)} 个话题，匹配 {len(rows)} 个可买选项。"
        f"CSV: {out_path} JSON: {json_path}"
    )
    if preview:
        print(md_table(["比赛/话题", "盘口", "选项", "玩法", "price", "chance", "liquidity", "volume"], preview))
    else:
        print("没有匹配的市场。检查关键词或 --input 数据。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
