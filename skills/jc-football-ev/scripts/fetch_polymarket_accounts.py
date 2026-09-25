#!/usr/bin/env python3
"""Fetch Polymarket World Cup positions for a wallet watchlist."""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
import urllib.parse
import urllib.request
from urllib.error import URLError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DATA_API = "https://data-api.polymarket.com"
DEFAULT_TERMS = ("world cup", "fifwc")
LOW_ODDS_CUTOFF = 0.95


def script_root() -> Path:
    return Path(__file__).resolve().parents[1]


def parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def priority_weight(priority: str) -> float:
    return {
        "A": 1.00,
        "A-": 0.90,
        "B+": 0.75,
        "B": 0.60,
        "B-": 0.45,
        "C": 0.25,
    }.get(priority.strip(), 0.35)


def policy_weight(policy: str) -> float:
    policy = policy.strip().lower()
    if policy == "strong_observe":
        return 1.00
    if policy == "observe":
        return 0.80
    if policy == "flow_only":
        return 0.35
    if policy == "futures_only":
        return 0.25
    if policy in {"watch_only", "history_only"}:
        return 0.10
    return 0.35


def get_json(url: str, timeout: int = 20, retries: int = 2, backoff: float = 0.8) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "jc-football-ev/1.0"})
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except (OSError, URLError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(backoff * (attempt + 1))
    raise RuntimeError(f"request failed after retries: {url}: {last_error}")


def fetch_positions(wallet: str, limit: int, size_threshold: float) -> list[dict[str, Any]]:
    params = {
        "user": wallet,
        "limit": str(limit),
        "sortBy": "CURRENT",
        "sortDirection": "DESC",
        "sizeThreshold": str(size_threshold),
    }
    url = f"{DATA_API}/positions?{urllib.parse.urlencode(params)}"
    data = get_json(url)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    return []


def text_blob(position: dict[str, Any]) -> str:
    fields = [
        position.get("title"),
        position.get("slug"),
        position.get("eventSlug"),
        position.get("outcome"),
    ]
    return " ".join(str(item or "") for item in fields).lower()


def is_world_cup(position: dict[str, Any], terms: tuple[str, ...]) -> bool:
    blob = text_blob(position)
    return any(term.lower() in blob for term in terms)


def is_low_odds_safety(position: dict[str, Any]) -> bool:
    title = str(position.get("title") or "").lower()
    outcome = str(position.get("outcome") or "").lower()
    avg = parse_float(position.get("avgPrice")) or 0.0
    cur = parse_float(position.get("curPrice")) or 0.0
    if max(avg, cur) >= LOW_ODDS_CUTOFF:
        return True
    return "exact score" in title and outcome == "no"


def classify_position(position: dict[str, Any]) -> tuple[str, str, str]:
    title = str(position.get("title") or "")
    outcome = str(position.get("outcome") or "")
    blob = f"{title} {position.get('slug') or ''} {outcome}".lower()

    if "world cup winner" in blob or "win the 2026 fifa world cup" in blob or "golden boot" in blob:
        return "futures", outcome, "长期 futures，只记录方向，不转成当天体彩单"
    if "exact score" in blob:
        return "exact_score", outcome, "比分市场；No安全单默认剔除"
    if "o/u" in blob or "over/under" in blob or "total" in blob:
        if outcome.lower().startswith("under"):
            return "total", "under", "转译：总进球0/1/2；低比分簇"
        if outcome.lower().startswith("over"):
            return "total", "over", "转译：总进球3/4/5+；开放比分簇"
        return "total", outcome, "总进球相关，需人工确认盘口"
    if "spread" in blob or "handicap" in blob:
        return "spread", outcome, "转译：让球胜平负；优先判断热门是否穿盘"
    if "draw" in blob:
        if outcome.lower() == "yes":
            return "moneyline", "draw", "转译：SPF平、低比分平局"
        if outcome.lower() == "no":
            return "moneyline", "not_draw", "转译：减少平局保护，偏胜负分出"
    if "win" in blob or " vs. " in title.lower() or " vs " in title.lower():
        return "moneyline", outcome, "转译：SPF胜平负；结合队名和Yes/No判断"
    return "other", outcome, "未识别市场，人工复核"


def signal_strength(position: dict[str, Any], watch_row: dict[str, str]) -> float:
    if is_low_odds_safety(position):
        return 0.0
    current_value = parse_float(position.get("currentValue"))
    if current_value is None:
        current_value = parse_float(position.get("initialValue")) or 0.0
    if current_value <= 0:
        return 0.0
    value_weight = min(1.0, math.log10(max(current_value, 10.0)) / 5.0)
    bot_penalty = max(0.25, 1.0 - ((parse_float(watch_row.get("bot_score")) or 0.0) / 180.0))
    return round(priority_weight(watch_row.get("priority", "")) * policy_weight(watch_row.get("follow_policy", "")) * value_weight * bot_penalty, 4)


def load_watchlist(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row.get("wallet", "").strip()]


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        "fetched_at",
        "wallet",
        "label",
        "role",
        "priority",
        "bot_score",
        "follow_policy",
        "market_title",
        "event_slug",
        "slug",
        "outcome",
        "size",
        "avg_price",
        "cur_price",
        "initial_value",
        "current_value",
        "cash_pnl",
        "percent_pnl",
        "end_date",
        "low_odds_safety",
        "is_world_cup",
        "signal_market",
        "signal_side",
        "signal_strength",
        "translation_notes",
        "watch_notes",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def write_report(path: Path, rows: list[dict[str, Any]]) -> None:
    usable = [row for row in rows if row.get("is_world_cup") == "true" and float(row.get("signal_strength") or 0) > 0]
    top = sorted(usable, key=lambda row: float(row.get("signal_strength") or 0), reverse=True)[:30]
    table_rows = [
        [
            row["label"],
            row["role"],
            row["market_title"],
            row["outcome"],
            row["cur_price"],
            row["current_value"],
            row["signal_market"],
            row["signal_side"],
            row["signal_strength"],
            row["translation_notes"],
        ]
        for row in top
    ]
    lines = [
        "# Polymarket 账户信号报告",
        "",
        f"- 总持仓行：{len(rows)}",
        f"- 可用 World Cup 信号：{len(usable)}",
        "",
        "## Top signals",
        md_table(
            ["账户", "类型", "市场", "方向", "现价", "当前价值", "信号市场", "信号方向", "强度", "体彩转译"],
            table_rows,
        )
        if table_rows
        else "- 无可用账户信号。",
        "",
        "## 使用原则",
        "- 账户信号只增强或削弱候选，不直接代替 Sporttery 可买性和概率判断。",
        "- 0.95+ 安全单、exact score No、明显做市/对冲默认不进入推荐。",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Polymarket account positions for jc-football-ev.")
    parser.add_argument("--watchlist", type=Path, default=script_root() / "templates" / "polymarket_watchlist.csv")
    parser.add_argument("--date", default=datetime.now(timezone.utc).date().isoformat(), help="Snapshot label date")
    parser.add_argument("--out-dir", type=Path, default=Path("data"))
    parser.add_argument("--report-dir", type=Path, default=Path("reports"))
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--size-threshold", type=float, default=0)
    parser.add_argument("--terms", default=",".join(DEFAULT_TERMS), help="Comma-separated filters for World Cup rows")
    parser.add_argument("--sleep", type=float, default=0.3)
    args = parser.parse_args()

    terms = tuple(term.strip().lower() for term in args.terms.split(",") if term.strip())
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    all_rows: list[dict[str, Any]] = []
    for watch_row in load_watchlist(args.watchlist):
        wallet = watch_row["wallet"].strip()
        try:
            positions = fetch_positions(wallet, args.limit, args.size_threshold)
        except RuntimeError as exc:
            print(f"warning: {wallet} skipped: {exc}")
            positions = []
        for position in positions:
            market, side, notes = classify_position(position)
            low_safety = is_low_odds_safety(position)
            wc = is_world_cup(position, terms)
            all_rows.append(
                {
                    "fetched_at": fetched_at,
                    "wallet": wallet,
                    "label": watch_row.get("label", ""),
                    "role": watch_row.get("role", ""),
                    "priority": watch_row.get("priority", ""),
                    "bot_score": watch_row.get("bot_score", ""),
                    "follow_policy": watch_row.get("follow_policy", ""),
                    "market_title": position.get("title", ""),
                    "event_slug": position.get("eventSlug", ""),
                    "slug": position.get("slug", ""),
                    "outcome": position.get("outcome", ""),
                    "size": position.get("size", ""),
                    "avg_price": position.get("avgPrice", ""),
                    "cur_price": position.get("curPrice", ""),
                    "initial_value": position.get("initialValue", ""),
                    "current_value": position.get("currentValue", ""),
                    "cash_pnl": position.get("cashPnl", ""),
                    "percent_pnl": position.get("percentPnl", ""),
                    "end_date": position.get("endDate", ""),
                    "low_odds_safety": str(low_safety).lower(),
                    "is_world_cup": str(wc).lower(),
                    "signal_market": market,
                    "signal_side": side,
                    "signal_strength": signal_strength(position, watch_row) if wc else 0,
                    "translation_notes": notes,
                    "watch_notes": watch_row.get("notes", ""),
                }
            )
        time.sleep(args.sleep)

    csv_path = args.out_dir / f"polymarket_accounts_{args.date}.csv"
    report_path = args.report_dir / f"polymarket_accounts_{args.date}.md"
    write_csv(csv_path, all_rows)
    write_report(report_path, all_rows)
    print(f"Polymarket account CSV written: {csv_path}")
    print(f"Polymarket account report written: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
