#!/usr/bin/env python3
"""赛中深度统计：角球 / 射门 / 射正 / 控球 / 点球 / 黄红牌（ESPN summary）。

补 fetch_live_score.py 拿不到的"节奏类"数据：后者只给比分/分钟/进球事件，本脚本
按需（建议 60s/次，不与比分轮询同频）拉 ESPN summary 的 boxscore + keyEvents。

诚实边界：
  - ESPN soccer 域【无 xG、无 win probability】（boxscore 无该列）。实时 xG 免费源
    仅 Sofascore，标准库不可达（见 references/live_score_sources.md），故本脚本不含 xG。
  - 这里的 penalty_goals / penalty_shots 是【本场】点球，不是"历史点球率"；
    历史费率需赛季数据，另接（external_analytics_sources.md 的 FBref/Understat）。
  - 节奏只能用"射门数 + 射正 + 控球 + 角球"近似（无 xG 时的代理）。

复用 fetch_live_score 的 get_matches/match_filter 按队名找 ESPN event id；仅标准库。

用法：
  python3 fetch_match_stats.py --event 760487
  python3 fetch_match_stats.py --match "Brazil Japan" --with-events
  python3 fetch_match_stats.py --match "France Sweden" --json-out ../data/live/stats_fra_swe.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_common import get_json, md_table  # noqa: E402

try:
    from fetch_live_score import get_matches, match_filter  # noqa: E402
except Exception:  # pragma: no cover
    get_matches = None  # type: ignore
    match_filter = None  # type: ignore

ESPN_SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/soccer/fifa.world/summary"

# ESPN boxscore statistics name → 统一中文友好键
STAT_KEYS = {
    "wonCorners": "corners",
    "penaltyKickGoals": "penalty_goals",
    "penaltyKickShots": "penalty_shots",
    "totalShots": "shots",
    "shotsOnTarget": "shots_on_target",
    "possessionPct": "possession_pct",
    "yellowCards": "yellow_cards",
    "redCards": "red_cards",
    "saves": "saves",
    "foulsCommitted": "fouls",
    "offsides": "offsides",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def resolve_event_id(match_query: str) -> str | None:
    """用 fetch_live_score 的 ESPN 源按队名解析出 ESPN event id。"""
    if get_matches is None or match_filter is None:
        return None
    matches, _used, _errors = get_matches("espn", "fifa.world", None, 10)
    targets = match_filter(matches, match_query, None)
    if targets:
        return str(targets[0].get("match_id"))
    return None


def fetch_summary(event_id: str) -> dict[str, Any]:
    url = f"{ESPN_SUMMARY}?event={urllib.parse.quote(str(event_id))}"
    return get_json(url)


def parse_boxscore(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """boxscore.teams[].statistics → {ABBR: {corners, shots, ...}}。"""
    box = summary.get("boxscore") or {}
    out: dict[str, dict[str, Any]] = {}
    for side in box.get("teams") or []:
        team = side.get("team") or {}
        abbr = team.get("abbreviation") or team.get("displayName") or "team"
        row: dict[str, Any] = {}
        for stat in side.get("statistics") or []:
            name = stat.get("name") or stat.get("abbreviation") or ""
            mapped = STAT_KEYS.get(name)
            if not mapped:
                continue
            row[mapped] = stat.get("displayValue", stat.get("value"))
        if row:
            out[abbr] = row
    return out


def parse_key_events(summary: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in summary.get("keyEvents") or []:
        etype = (item.get("type") or {}).get("text") or ""
        team = ((item.get("team") or {}).get("displayName")) or ""
        athletes = item.get("athletesInvolved") or []
        events.append(
            {
                "minute": (item.get("clock") or {}).get("displayValue") or "",
                "type": str(etype),
                "team": team,
                "player": athletes[0].get("displayName") if athletes else None,
                "text": item.get("text") or "",
            }
        )
    return events


def header_score(summary: dict[str, Any]) -> dict[str, Any]:
    header = summary.get("header") or {}
    comps = (header.get("competitions") or [{}])[0]
    competitors = comps.get("competitors") or []
    home = next((c for c in competitors if c.get("homeAway") == "home"), {})
    away = next((c for c in competitors if c.get("homeAway") == "away"), {})
    status = (comps.get("status") or {}).get("type") or {}

    def _name(c: dict[str, Any]) -> str:
        t = c.get("team") or {}
        return t.get("displayName") or t.get("abbreviation") or ""

    return {
        "home": _name(home),
        "away": _name(away),
        "home_score": home.get("score"),
        "away_score": away.get("score"),
        "minute": (comps.get("status") or {}).get("displayClock"),
        "status": status.get("state"),
        "status_detail": status.get("shortDetail"),
    }


def build_stats(event_id: str, with_events: bool = False) -> dict[str, Any]:
    summary = fetch_summary(event_id)
    out: dict[str, Any] = {
        "event_id": str(event_id),
        **header_score(summary),
        "stats": parse_boxscore(summary),
        "fetched_at": _now_iso(),
    }
    if with_events:
        out["key_events"] = parse_key_events(summary)
    return out


def render_table(data: dict[str, Any]) -> str:
    stats = data.get("stats", {})
    abbrs = list(stats.keys())
    metrics = ["possession_pct", "shots", "shots_on_target", "corners", "fouls", "yellow_cards", "red_cards", "penalty_goals", "saves"]
    rows = [[m] + [str(stats.get(a, {}).get(m, "-")) for a in abbrs] for m in metrics]
    title = f"{data.get('home')} {data.get('home_score')}-{data.get('away_score')} {data.get('away')} | {data.get('minute') or ''} {data.get('status') or ''}"
    return title + "\n" + md_table(["指标"] + abbrs, rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="赛中深度统计（ESPN summary 角球/射门/控球/点球；无 xG）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--event", help="ESPN event id")
    g.add_argument("--match", help="队名/对阵，如 'Brazil Japan'（自动解析 ESPN id）")
    ap.add_argument("--with-events", action="store_true", help="附带 keyEvents（进球/红黄牌时间线）")
    ap.add_argument("--json-out", type=Path, help="落盘 JSON")
    args = ap.parse_args(argv)

    event_id = args.event
    if not event_id:
        event_id = resolve_event_id(args.match)
        if not event_id:
            print(json.dumps({"error": "未解析到 ESPN event id", "query": args.match}, ensure_ascii=False))
            return 1

    try:
        data = build_stats(event_id, with_events=args.with_events)
    except Exception as exc:  # noqa: BLE001
        print(f"拉取 summary 失败：{exc}", file=sys.stderr)
        return 2

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON: {args.json_out}")

    print(render_table(data))
    if not data.get("stats"):
        print("（该场暂无 boxscore：多为未开赛/刚开场，属正常）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
