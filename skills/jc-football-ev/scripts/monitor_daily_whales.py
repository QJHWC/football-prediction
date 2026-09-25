#!/usr/bin/env python3
"""Daily rolling whale monitor: watch every match in a daily list.

Reads a daily matches CSV (column: match) and, on each cycle, takes a whale
snapshot + diff for every listed match, pushing abnormal flows. The match list
is re-read every cycle, so you can edit it (today watching tomorrow's
fixtures) without restarting the service.

Polymarket public data only; no API key needed.
"""

from __future__ import annotations

import argparse
import csv
import time
from pathlib import Path

from binance_common import load_policy, skill_root, snapshot_dir, translate_text
from notify import notify
from monitor_whale_flows import (
    build_snapshot,
    diff_and_flag,
    fetch_positions,
    latest_snapshot,
    load_watchlist,
    match_tokens,
    append_timeline,
)
import json


def select_push_events(events, rules):
    threshold = float(rules.get("whale_position_delta_usd", 30000) or 30000)
    out = []
    for ev in events:
        if ev.get("same_side_count"):
            out.append(ev)
            continue
        if ev.get("followable") and float(ev.get("delta_usd", 0) or 0) >= threshold * 2:
            out.append(ev)
    return out


def load_matches(path: Path) -> list[str]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return [row["match"].strip() for row in csv.DictReader(f) if row.get("match", "").strip()]


def cycle_match(match: str, watchlist, rules, data_dir: Path, report_dir: Path) -> int:
    tokens = match_tokens(match)
    directory = snapshot_dir(data_dir, "whale_snapshots", match)
    prev = latest_snapshot(directory)
    cur = build_snapshot(watchlist, tokens, match, fetch_positions)
    (directory / f"{cur['ts']}.json").write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    events = diff_and_flag(prev, cur, rules)
    report_path = report_dir / "live_monitor" / f"whale_{match.lower().replace(' ', '_')}.md"
    append_timeline(report_path, match, events)
    signal_dir = snapshot_dir(data_dir, "signal_snapshots", match)
    (signal_dir / f"whale_{cur['ts']}.json").write_text(
        json.dumps({"ts": cur["ts"], "match": match, "source": "whale", "events": events}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    push_events = select_push_events(events, rules)
    if push_events:
        lines = []
        fields = []
        for ev in push_events:
            tag = f"x{ev['same_side_count']}同向" if ev.get("same_side_count") else str(ev.get("wallet", ""))[:10]
            outcome = translate_text(ev.get("outcome", ""))
            market = translate_text(ev.get("market_title", ""))
            lines.append(f"{outcome}（{market[:24]}）{ev['delta_usd']:+,.0f}U [{tag}]")
            if len(fields) < 8:
                fields.append((outcome[:18], f"{market[:24]} {ev['delta_usd']:+,.0f}U [{tag}]"))
        color = "red" if any(e.get("same_side_count") for e in push_events) else "orange"
        notify(f"[巨鲸异动] {match}", f"{len(push_events)} 条关键资金流异动（普通估值变化已降噪落盘）", "abnormal",
               card_fields=fields, card_summary="Polymarket 巨鲸持仓变动", card_color=color)
    return len(events)


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily rolling whale monitor for a list of matches.")
    parser.add_argument("--matches-file", type=Path, default=skill_root() / "templates" / "daily_matches.csv")
    parser.add_argument("--watchlist", type=Path, default=skill_root() / "templates" / "whale_watchlist.csv")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--interval", type=int, default=30, help="Seconds between full cycles (min 15)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    args = parser.parse_args()

    watchlist = load_watchlist(args.watchlist)
    policy = load_policy(args.policy)
    rules = policy.get("abnormal_rules", {})
    interval = max(args.interval, 15)

    def run_once() -> None:
        matches = load_matches(args.matches_file)
        if not matches:
            print(f"清单为空：{args.matches_file}（在该文件里填明天要盯的场次，每行一个英文队名对）")
            return
        ts = time.strftime("%H:%M:%S")
        for match in matches:
            try:
                n = cycle_match(match, watchlist, rules, args.data_dir, args.report_dir)
                print(f"{ts} {match}: 异动 {n} 条")
            except Exception as exc:  # noqa: BLE001 - keep daily loop resilient
                print(f"{ts} {match}: 监控失败 {exc}")

    if args.once:
        run_once()
        return 0

    print(f"按天巨鲸监控启动，清单 {args.matches_file}，每 {interval}s 一轮。Ctrl-C 停止。")
    try:
        while True:
            run_once()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
