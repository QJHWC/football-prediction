#!/usr/bin/env python3
"""Daily World Cup scan: enumerate matches for a date and run whale analysis.

Uses Polymarket Gamma `series_slug=soccer-fifwc` to enumerate active events,
filters for main moneyline events (slug pattern `fifwc-XXX-YYY-YYYY-MM-DD`,
no extra suffix), and runs analyze_match_whales.analyze_event for each.

Writes:
  reports/trade_plans/daily_<date>.md      - markdown summary of all matches
  data/polymarket_events/daily_<date>.json - structured JSON

Optional --push sends a per-match Server酱 summary.

CLI:
  python3 daily_world_cup_scan.py --date 2026-07-01 --push
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from binance_common import get_json, load_policy, md_table, skill_root, translate_text
from fetch_polymarket_event import GAMMA_BASE, normalize_event
from fetch_market_holders import attach_holders_to_event
from analyze_match_whales import analyze_event, rank_market_outcomes, push_summary
from profile_wallets import profile_many

MAIN_SLUG_RE = re.compile(r"^fifwc-[a-z]+-[a-z]+-\d{4}-\d{2}-\d{2}$")


def enumerate_world_cup_events(pages: int = 5, page_size: int = 40) -> list[dict[str, Any]]:
    """Enumerate all active fifwc events (paginated)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for offset in range(0, pages * page_size, page_size):
        url = f"{GAMMA_BASE}/events?series_slug=soccer-fifwc&active=true&closed=false&limit={page_size}&offset={offset}"
        try:
            data = get_json(url)
        except Exception as exc:  # noqa: BLE001
            print(f"warn: page offset={offset} 抓取失败: {exc}", file=sys.stderr)
            break
        if not data:
            break
        new = [e for e in data if e.get("id") and e["id"] not in seen]
        for e in new:
            seen.add(e["id"])
        out.extend(new)
        time.sleep(0.5)
        if len(data) < page_size:
            break
    return out


def filter_main_matches_for_date(events: list[dict[str, Any]], target_date_iso: str) -> list[dict[str, Any]]:
    """Keep moneyline main events whose local kickoff matches the target date.

    `target_date_iso` is interpreted in Asia/Shanghai (UTC+8) since that is
    how the user picks the betting day.
    """
    target_day = datetime.fromisoformat(target_date_iso).date()
    matches = []
    for e in events:
        slug = e.get("slug", "")
        if not MAIN_SLUG_RE.match(slug):
            continue
        start = e.get("startTime") or ""
        try:
            dt = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=8)))
        except ValueError:
            continue
        if dt.date() == target_day:
            matches.append(e)
    return matches


def filter_main_matches_for_dates(events: list[dict[str, Any]], target_dates: list[str]) -> list[dict[str, Any]]:
    """跨多天（Asia/Shanghai）筛选主赛事并按 slug 去重。

    北京时间深夜/凌晨开球的欧美场，其 Asia/Shanghai 日期常落在"次日"，单日筛选会漏盯
    "今晚即将开赛"的比赛。用 [今天, 明天] 的窗口可保证这些场次始终被覆盖。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for d in target_dates:
        for e in filter_main_matches_for_date(events, d):
            slug = e.get("slug", "")
            if slug and slug not in seen:
                seen.add(slug)
                out.append(e)
    return out


def drop_finished_matches(events: list[dict[str, Any]], grace_hours: float = 2.5) -> list[dict[str, Any]]:
    """剔除已开赛超过 grace_hours 的比赛（约一场时长），只留"即将开赛/进行中"的场次。

    窗口含"今天"时，当天早些已打完的比赛会被一并选中；写进 daily_matches.csv 只会让
    monitor 空转。此函数保证写进监控清单的始终是还有意义盯的场次。无法解析开赛时间的保留。
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=grace_hours)
    out: list[dict[str, Any]] = []
    for e in events:
        start = e.get("startTime") or ""
        try:
            dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        except ValueError:
            out.append(e)
            continue
        if dt >= cutoff:
            out.append(e)
    return out


def write_daily_matches_csv(events: list[dict[str, Any]], csv_path: Path) -> None:
    """根据当日 main events 自动生成 templates/daily_matches.csv，供 monitor_daily_whales 使用。

    monitor_daily_whales 用 match_tokens（空格分隔），需要 'Home Away' 这种英文短串。
    """
    lines = ["match"]
    seen = set()
    for e in events:
        teams = e.get("teams") or []
        if len(teams) < 2:
            continue
        home = (teams[0].get("name") or "").strip()
        away = (teams[1].get("name") or "").strip()
        # 取队名第一个单词避免特殊字符（如 Côte d'Ivoire → Cote）
        def first_word(name: str) -> str:
            import re as _re
            import unicodedata as _ud
            # 先去音调：Côte → Cote
            normalized = _ud.normalize("NFKD", name or "")
            ascii_only = "".join(c for c in normalized if not _ud.combining(c))
            parts = _re.split(r"[^a-zA-Z]+", ascii_only.strip())
            return next((p for p in parts if p), "")
        h = first_word(home)
        a = first_word(away)
        if not h or not a:
            continue
        key = f"{h} {a}".strip()
        if key in seen:
            continue
        seen.add(key)
        lines.append(key)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_daily(date_iso: str, results: list[dict[str, Any]]) -> str:
    lines = [f"# 世界杯每日巨鲸扫描：{date_iso}", "", f"覆盖比赛：{len(results)} 场", ""]
    if not results:
        lines.append("当天没有匹配到主赛事。检查 Gamma API 或调整日期。")
        return "\n".join(lines)
    # 全局概览表
    overview_rows = []
    for r in results:
        evt = r["event"]
        top = r["leans"][:1]
        if top:
            l = top[0]
            overview_rows.append([
                translate_text(evt["title"])[:32],
                evt["start_time"],
                translate_text(l["market_title"])[:24],
                translate_text(l["outcome"]),
                l["price"],
                f"{l['one_day_price_change']:+.3f}",
                f"${float(l.get('directional_usd') or 0):,.0f}",
                f"${float(l.get('smart_money_usd') or 0):,.0f}",
                f"${float(l.get('bot_usd') or 0):,.0f}",
                f"${float(l.get('opp_directional_usd') or 0):,.0f}",
                l["lean_score"],
            ])
    lines.append(md_table(["比赛", "开赛(UTC)", "市场", "巨鲸倾向", "price", "24h", "顺向$", "聪明钱$", "机器人$", "逆向$", "score"], overview_rows))
    lines.append("")
    for r in results:
        evt = r["event"]
        lines.append(f"## {evt['title']}（{evt['start_time']}）")
        if evt.get("context_description"):
            lines.append(f"\n> {evt['context_description']}\n")
        rows = [
            [
                translate_text(l["market_title"])[:24],
                translate_text(l["outcome"]),
                l["price"],
                f"{l['one_day_price_change']:+.3f}",
                f"${float(l.get('directional_usd') or 0):,.0f}",
                f"${float(l.get('smart_money_usd') or 0):,.0f}",
                f"${float(l.get('bot_usd') or 0):,.0f}",
                f"${float(l.get('opp_directional_usd') or 0):,.0f}",
                f"${float(l.get('hedger_usd') or 0):,.0f}",
                l.get("smart_count", 0),
                l["lean_score"],
            ]
            for l in r["leans"]
        ]
        lines.append(md_table(["市场", "倾向", "price", "24h", "顺向$", "聪明钱$", "机器人$", "逆向$", "对冲$", "聪#", "score"], rows))
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    today_sh = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    parser = argparse.ArgumentParser(description="Daily World Cup whale scan.")
    parser.add_argument("--date", default=today_sh, help="窗口起始日期 YYYY-MM-DD (Asia/Shanghai)；默认今天")
    parser.add_argument("--days", type=int, default=2, help="覆盖天数窗口（默认 2 = 今天+明天；北京时间深夜场算到次日，单日会漏盯今晚比赛）")
    parser.add_argument("--limit", type=int, default=20, help="Top-N holders per outcome")
    parser.add_argument("--push", action="store_true", help="Send a Feishu push per match")
    parser.add_argument("--with-profiles", action="store_true", help="反查所有 top holders 的画像，应用聪明钱/机器人加权")
    parser.add_argument("--force-profile", action="store_true", help="忽略画像缓存 TTL")
    parser.add_argument("--write-matches-csv", action="store_true", help="把当天比赛写入 templates/daily_matches.csv 供 monitor_daily_whales 使用")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    args = parser.parse_args()

    policy = load_policy(skill_root() / "templates" / "auto_trade_policy.yaml")
    ttl = float(policy.get("holder_analysis", {}).get("profile_cache_hours", 12))

    target_dates = [
        (datetime.fromisoformat(args.date).date() + timedelta(days=i)).isoformat()
        for i in range(max(1, args.days))
    ]
    print(f"枚举世界杯赛事…")
    events = enumerate_world_cup_events()
    print(f"原始事件 {len(events)}，筛选窗口 {target_dates} 主赛事…")
    main_events = filter_main_matches_for_dates(events, target_dates)
    print(f"匹配 {len(main_events)} 场：" + ", ".join(e.get("title", "") for e in main_events))

    if args.write_matches_csv:
        csv_events = drop_finished_matches(main_events)
        if csv_events:
            csv_path = skill_root() / "templates" / "daily_matches.csv"
            write_daily_matches_csv(csv_events, csv_path)
            print(f"daily_matches.csv 已生成（{len(csv_events)} 场即将开赛/进行中）：{csv_path}")
        else:
            print("窗口内无即将开赛/进行中比赛，保留现有 daily_matches.csv（不覆盖）")

    # 第一遍：拉每场 markets + top holders，收集所有去重钱包用于一次性画像反查
    events_with_holders: list[dict[str, Any]] = []
    all_wallets: set[str] = set()
    for raw in main_events:
        slug = raw.get("slug", "")
        try:
            event = normalize_event(raw)
            time.sleep(0.3)
            event = attach_holders_to_event(event, limit=min(args.limit, 20))
            events_with_holders.append(event)
            for m in event.get("markets", []):
                for o in m.get("outcomes", []):
                    for h in o.get("top_holders", []):
                        if h.get("wallet"):
                            all_wallets.add(h["wallet"].lower())
        except Exception as exc:  # noqa: BLE001
            print(f"  warn {slug} 抓取失败: {exc}")
        time.sleep(0.4)

    profiles: dict[str, dict[str, Any]] | None = None
    if args.with_profiles and all_wallets:
        print(f"反查 {len(all_wallets)} 个去重钱包画像（首次较慢；TTL {ttl}h 内复用缓存）…")
        profiles = profile_many(sorted(all_wallets), args.data_dir, ttl_hours=ttl, sleep=0.4, force=args.force_profile)
        print(f"  完成 {len(profiles)} 个画像")

    results = []
    for event in events_with_holders:
        try:
            event = analyze_event(event, profiles=profiles, policy=policy)
            leans = rank_market_outcomes(event, use_weighted=bool(profiles))
            event["leans"] = leans
            results.append({"event": event, "leans": leans})
            top = leans[0] if leans else None
            label = f"top {top['outcome']} score {top['lean_score']}" if top else "-"
            print(f"  {event['title']}: {label}")
            if args.push:
                push_summary(event, leans)
        except Exception as exc:  # noqa: BLE001
            print(f"  warn 分析失败: {exc}")

    out_dir = args.data_dir / "polymarket_events"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"daily_{args.date}.json"
    json_path.write_text(json.dumps({"date": args.date, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"JSON: {json_path}")

    report_path = args.report_dir / "trade_plans" / f"daily_{args.date}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_daily(args.date, results), encoding="utf-8")
    print(f"报告: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
