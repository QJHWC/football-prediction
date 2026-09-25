#!/usr/bin/env python3
"""Phase 2: monitor Binance prediction market order-book moves.

Polls the focus markets, snapshots price/chance/liquidity/volume per outcome,
diffs against the previous snapshot, and flags abnormal moves using the
abnormal_rules in auto_trade_policy.yaml. Writes a rolling timeline report and
structured signal snapshots for the scoring stage.

Use --once for a single cycle and --input to replay a saved raw market/list
JSON offline (no API key needed).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import unicodedata

from binance_common import (
    BinanceError,
    load_env,
    load_policy,
    skill_root,
    snapshot_dir,
    translate_text,
)
from fetch_binance_prediction_markets import fetch_pages, normalize
from notify import notify


def parse_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def load_focus(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row.get("match", "").strip()]


def normalize_text(value: str) -> str:
    """Normalize accents/punctuation so "Côte d'Ivoire" can match "Cote Ivoire"."""
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text).lower()
    return re.sub(r"\s+", " ", text).strip()


STOPWORDS = {"and", "the", "of", "vs", "v", "d"}


def keyword_matches(blob: str, keyword: str) -> bool:
    """Match all meaningful terms, with pipe-separated alternatives supported."""
    haystack = normalize_text(blob)
    for alternative in str(keyword or "").split("|"):
        tokens = [t for t in normalize_text(alternative).split() if t and t not in STOPWORDS]
        if tokens and all(token in haystack for token in tokens):
            return True
    return False


def filter_rows(rows: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    if not keyword:
        return rows
    return [
        row
        for row in rows
        if keyword_matches(f"{row.get('topic_title', '')} {row.get('market_title', '')} {row.get('outcome', '')}", keyword)
    ]


ALIASES = {
    "Côte d'Ivoire": ["Cote Ivoire", "Ivory Coast"],
    "Cote d'Ivoire": ["Cote Ivoire", "Ivory Coast"],
    "United States": ["United States", "USA", "US"],
    "Bosnia and Herzegovina": ["Bosnia Herzegovina", "Bosnia"],
    "DR Congo": ["DR Congo", "Congo", "Democratic Republic Congo"],
}


def team_aliases(team: str) -> list[str]:
    out = [team]
    out.extend(ALIASES.get(team, []))
    seen: set[str] = set()
    uniq: list[str] = []
    for item in out:
        key = normalize_text(item)
        if key and key not in seen:
            seen.add(key)
            uniq.append(item)
    return uniq


def read_focus_daily_json(data_dir: Path, max_age_hours: float = 36.0) -> list[dict[str, str]]:
    """Build Binance monitor focus rows from daily_world_cup_scan outputs.

    This keeps the server daemon on the latest Polymarket daily slate instead of
    a hard-coded CSV. Future matches are included; old matches are dropped after
    ``max_age_hours`` from kickoff.
    """
    root = data_dir / "polymarket_events"
    files = sorted(root.glob("daily_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    now = datetime.now(timezone.utc)
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for path in files[:4]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in payload.get("results", []) or []:
            event = item.get("event", item)
            slug = str(event.get("slug") or event.get("event_slug") or "")
            if not slug or slug in seen:
                continue
            start = event.get("start_time") or event.get("startTime") or ""
            if start:
                try:
                    dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    age_h = (now - dt).total_seconds() / 3600.0
                    if age_h > max_age_hours:
                        continue
                except ValueError:
                    pass
            home = str(event.get("home") or "").strip()
            away = str(event.get("away") or "").strip()
            title = str(event.get("title") or f"{home} vs. {away}").strip()
            if not home or not away:
                continue
            alternatives = [f"{ha} {aa}" for ha in team_aliases(home) for aa in team_aliases(away)]
            rows.append(
                {
                    "match": title,
                    "keyword": "|".join(alternatives),
                    "market_type": "moneyline",
                    "allow_auto": "false",
                    "max_match_exposure_usdt": "80",
                    "notes": f"auto from {path.name}; slug={slug}",
                }
            )
            seen.add(slug)
    return rows


def latest_snapshot(directory: Path) -> dict[str, Any] | None:
    files = sorted(directory.glob("*.json"))
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_snapshot(rows: list[dict[str, Any]], match: str) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
    source_timestamp = int(time.time() * 1000)
    for row in rows:
        token = str(row.get("tokenId") or "")
        if not token:
            continue
        outcomes[token] = {
            "venue": "binance",
            "event_id": row.get("marketTopicId", ""),
            "market_id": row.get("marketId", ""),
            "token_id": token,
            "topic_title": row.get("topic_title", ""),
            "topic_question": row.get("topic_question", ""),
            "market_title": row.get("market_title", ""),
            "outcome": row.get("outcome", ""),
            "market_type": row.get("market_type", ""),
            "semantic_market_type": row.get("market_type", ""),
            "price": parse_float(row.get("price")),
            "chance": parse_float(row.get("chance")),
            "liquidity": parse_float(row.get("liquidity")),
            "volume": parse_float(row.get("volume")),
            "end_date": row.get("end_date", ""),
            "status": row.get("status", ""),
            "trading_status": row.get("trading_status", ""),
            "fee_rate_bps": row.get("fee_rate_bps", ""),
            "slippage_bps": row.get("slippage_bps", ""),
            "chain_id": row.get("chain_id", ""),
            "source_timestamp": source_timestamp,
        }
    return {"ts": source_timestamp, "match": match, "source": "binance", "outcomes": outcomes}


def diff_and_flag(prev: dict[str, Any] | None, cur: dict[str, Any], rules: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not prev:
        return events
    elapsed_min = max((cur["ts"] - prev.get("ts", cur["ts"])) / 60000.0, 0.001)
    price_jump = parse_float(rules.get("price_jump_pct_5min", 8))
    volume_jump = parse_float(rules.get("volume_jump_usd_5min", 50000))
    liq_drop = parse_float(rules.get("liquidity_drop_pct_5min", 25))
    prev_out = prev.get("outcomes", {})
    for token, cur_o in cur["outcomes"].items():
        prev_o = prev_out.get(token)
        if not prev_o:
            continue
        reasons = []
        reason_kinds = []
        p0, p1 = parse_float(prev_o.get("price")), parse_float(cur_o.get("price"))
        if p0 > 0:
            pct = (p1 - p0) / p0 * 100
            if abs(pct) >= price_jump:
                reasons.append(f"价格 {p0:.3f}->{p1:.3f} ({pct:+.1f}% / {elapsed_min:.1f}min)")
                reason_kinds.append("price")
        v0, v1 = parse_float(prev_o.get("volume")), parse_float(cur_o.get("volume"))
        if (v1 - v0) >= volume_jump:
            reasons.append(f"成交量 +{v1 - v0:,.0f}U")
            reason_kinds.append("volume")
        l0, l1 = parse_float(prev_o.get("liquidity")), parse_float(cur_o.get("liquidity"))
        if l0 > 0:
            lpct = (l1 - l0) / l0 * 100
            if -lpct >= liq_drop:
                reasons.append(f"流动性 {lpct:+.1f}%")
                reason_kinds.append("liquidity")
        if reasons:
            events.append(
                {
                    "token_id": token,
                    "market_title": cur_o.get("market_title", ""),
                    "outcome": cur_o.get("outcome", ""),
                    "market_type": cur_o.get("market_type", ""),
                    "price": p1,
                    "reasons": reasons,
                    "reason_kinds": reason_kinds,
                }
            )
    return events


def is_liquidity_only(event: dict[str, Any]) -> bool:
    kinds = set(event.get("reason_kinds") or [])
    return bool(kinds) and kinds <= {"liquidity"}


def is_volume_only(event: dict[str, Any]) -> bool:
    kinds = set(event.get("reason_kinds") or [])
    return bool(kinds) and kinds <= {"volume"}


def select_push_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only push directional/decision-useful events.

    Liquidity-only events are important for execution cost, but they are not a
    side signal. They stay in reports/snapshots and do not page the chat.
    """
    push: list[dict[str, Any]] = []
    for event in events:
        if is_liquidity_only(event) or is_volume_only(event):
            continue
        push.append(event)
    return push


def append_timeline(report_path: Path, match: str, events: list[dict[str, Any]]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if not report_path.exists():
        report_path.write_text(f"# 实时盘口监控：{match}\n\n", encoding="utf-8")
    clock = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
    lines = []
    for ev in events:
        lines.append(f"{clock} {ev['outcome']}（{ev['market_type']}）{' / '.join(ev['reasons'])}")
    if lines:
        with report_path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def run_cycle(env_or_input: Any, focus: list[dict[str, str]], policy: dict[str, Any], data_dir: Path, report_dir: Path, use_input: bool) -> None:
    rules = policy.get("abnormal_rules", {})
    if use_input:
        payload = env_or_input
        topics = payload.get("marketTopics", []) if isinstance(payload, dict) else payload
        all_rows = normalize(topics)
    else:
        try:
            topics = fetch_pages(env_or_input, "VOLUME", 100, 3, 2.0)
        except BinanceError as exc:
            print(f"warning: Binance 抓取失败: {exc}", file=sys.stderr)
            return
        all_rows = normalize(topics)
    seen_matches = set()
    for row in focus:
        match = row["match"].strip()
        if match in seen_matches:
            continue
        seen_matches.add(match)
        keyword = row.get("keyword", match)
        rows = filter_rows(all_rows, keyword)
        desired_type = str(row.get("market_type", "")).strip().lower()
        if desired_type and desired_type not in {"all", "any"}:
            rows = [item for item in rows if str(item.get("market_type", "")).strip().lower() == desired_type]
        directory = snapshot_dir(data_dir, "binance_market_snapshots", match)
        prev = latest_snapshot(directory)
        cur = build_snapshot(rows, match)
        (directory / f"{cur['ts']}.json").write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        events = diff_and_flag(prev, cur, rules)
        report_path = report_dir / "live_monitor" / f"binance_{match.lower().replace(' ', '_')}.md"
        append_timeline(report_path, match, events)
        signal_dir = snapshot_dir(data_dir, "signal_snapshots", match)
        (signal_dir / f"binance_{cur['ts']}.json").write_text(
            json.dumps({"ts": cur["ts"], "match": match, "source": "binance", "events": events, "outcomes": cur["outcomes"]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        match_cn = translate_text(match)
        status = f"{match_cn}: {len(cur['outcomes'])} 选项"
        if events:
            status += f"，异动 {len(events)} 条 -> {report_path}"
        print(status)
        for ev in events:
            print(f"  ! {translate_text(ev['outcome'])}（{ev['market_type']}）{' / '.join(ev['reasons'])}")
        # Binance盘口异动频率高、噪音大：继续写 reports/data 供自动策略使用，
        # 但不再推群。群里只保留巨鲸关键共振、自动买卖、风控和赛中关键事件。


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Binance prediction markets for abnormal moves.")
    parser.add_argument("--focus", type=Path, default=skill_root() / "templates" / "binance_focus_markets.csv")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--interval", type=int, default=30, help="Seconds between cycles (min 15)")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--input", type=Path, help="Replay a saved raw market/list JSON (offline)")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    parser.add_argument("--from-daily-json", action="store_true", help="Build focus rows from data/polymarket_events/daily_*.json each cycle")
    parser.add_argument("--daily-json-max-age-hours", type=float, default=36.0, help="Keep matches until this many hours after kickoff")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    focus = read_focus_daily_json(args.data_dir, args.daily_json_max_age_hours) if args.from_daily_json else load_focus(args.focus)
    policy = load_policy(args.policy)
    interval = max(args.interval, 15)
    use_input = args.input is not None
    env_or_input: Any
    if use_input:
        env_or_input = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        env_or_input = load_env(args.env)

    if args.once or use_input:
        run_cycle(env_or_input, focus, policy, args.data_dir, args.report_dir, use_input)
        return 0

    print(f"开始监控 {len(focus)} 行重点盘口，每 {interval}s 一次。Ctrl-C 停止。")
    try:
        while True:
            if args.from_daily_json:
                focus = read_focus_daily_json(args.data_dir, args.daily_json_max_age_hours)
                if not focus:
                    print("# 暂无 daily json Binance focus，等待下一轮。")
                    time.sleep(interval)
                    continue
            run_cycle(env_or_input, focus, policy, args.data_dir, args.report_dir, use_input)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监控。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
