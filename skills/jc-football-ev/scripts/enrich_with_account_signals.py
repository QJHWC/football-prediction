#!/usr/bin/env python3
"""Add Polymarket account signals to a Sporttery slate CSV."""

from __future__ import annotations

import argparse
import csv
import re
from collections import defaultdict
from pathlib import Path


EXTRA_FIELDS = [
    "account_signal_score",
    "account_signal_notes",
    "recommended_play_type",
    "stable_or_attack",
    "scenario_loss_if_wrong",
]

TEAM_EN = {
    "巴西": "brazil",
    "日本": "japan",
    "德国": "germany",
    "巴拉圭": "paraguay",
    "荷兰": "netherlands",
    "摩洛哥": "morocco",
    "南非": "south africa",
    "加拿大": "canada",
    "法国": "france",
    "瑞典": "sweden",
    "英格兰": "england",
    "阿根廷": "argentina",
    "西班牙": "spain",
    "葡萄牙": "portugal",
    "美国": "united states",
    "土耳其": "turkiye",
    "突尼斯": "tunisia",
    "澳大利亚": "australia",
    "比利时": "belgium",
    "伊朗": "iran",
    "乌拉圭": "uruguay",
    "埃及": "egypt",
}


def parse_float(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def team_token(team: str) -> str:
    return TEAM_EN.get(team.strip(), team.strip().lower())


def match_terms(row: dict[str, str]) -> tuple[str, str]:
    return team_token(row.get("home", "")), team_token(row.get("away", ""))


def row_total_goals(outcome: str) -> int | None:
    if outcome == "7+":
        return 7
    try:
        return int(outcome)
    except ValueError:
        return None


def score_total(outcome: str) -> int | None:
    if ":" not in outcome:
        return None
    left, right = outcome.split(":", 1)
    try:
        return int(left) + int(right)
    except ValueError:
        return None


def score_winner(outcome: str) -> str | None:
    if ":" not in outcome:
        return None
    left, right = outcome.split(":", 1)
    try:
        home = int(left)
        away = int(right)
    except ValueError:
        return None
    if home > away:
        return "home"
    if away > home:
        return "away"
    return "draw"


def signal_matches_match(signal: dict[str, str], row: dict[str, str]) -> bool:
    home, away = match_terms(row)
    blob = normalize(" ".join([signal.get("market_title", ""), signal.get("slug", ""), signal.get("event_slug", "")]))
    home_hit = normalize(home) in blob
    away_hit = normalize(away) in blob
    return home_hit and away_hit


def supports_row(signal: dict[str, str], row: dict[str, str]) -> bool:
    market = signal.get("signal_market", "")
    side = normalize(signal.get("signal_side", ""))
    play = row.get("play", "")
    outcome = row.get("outcome", "")
    handicap = row.get("handicap", "").strip()
    home, away = match_terms(row)
    home_norm = normalize(home)
    away_norm = normalize(away)

    if market == "total":
        if side == "under":
            if play == "ZJQ":
                total = row_total_goals(outcome)
                return total is not None and total <= 2
            if play == "BF":
                total = score_total(outcome)
                return total is not None and total <= 2
        if side == "over":
            if play == "ZJQ":
                total = row_total_goals(outcome)
                return total is not None and total >= 3
            if play == "BF":
                total = score_total(outcome)
                return total is not None and total >= 3

    if market == "spread" and play == "RQSPF":
        if handicap.startswith("-"):
            # A position on the away/underdog side against a home spread supports
            # home not covering: let-draw and let-loss.
            if away_norm in side or side in {"away", "paraguay", "japan", "morocco"}:
                return outcome in {"让平", "让负"}
            if home_norm in side:
                return outcome == "让胜"
        if handicap.startswith("+"):
            if home_norm in side:
                return outcome in {"让胜", "让平"}
            if away_norm in side:
                return outcome == "让负"

    if market == "moneyline":
        if play == "SPF":
            if side == "draw":
                return outcome == "平"
            if side == "not draw":
                return outcome in {"主胜", "客胜"}
            if home_norm in side or side in {"yes"}:
                title = normalize(signal.get("market_title", ""))
                if home_norm in title and "win" in title:
                    return outcome == "主胜"
            if away_norm in side:
                return outcome == "客胜"
            if "no" == side:
                title = normalize(signal.get("market_title", ""))
                if home_norm in title and "win" in title:
                    return outcome in {"平", "客胜"}
                if away_norm in title and "win" in title:
                    return outcome in {"主胜", "平"}
        if play == "BF":
            winner = score_winner(outcome)
            if side == "draw":
                return winner == "draw"
            if home_norm in side:
                return winner == "home"
            if away_norm in side:
                return winner == "away"

    if market == "exact_score" and play == "BF":
        return normalize(outcome).replace(" ", ":") in normalize(signal.get("market_title", ""))

    return False


def effective_strength(signal: dict[str, str], row: dict[str, str]) -> float:
    strength = parse_float(signal.get("signal_strength"))
    market = signal.get("signal_market", "")
    side = normalize(signal.get("signal_side", ""))
    play = row.get("play", "")
    if market == "total":
        strength *= 0.55 if play == "ZJQ" else 0.40
    if side == "not draw":
        strength *= 0.35
    if market == "futures":
        strength = 0.0
    return strength


def recommended_play(row: dict[str, str], score: float) -> str:
    play = row.get("play", "")
    if play == "SPF":
        return "胜平负-单关优先" if score > 0 else "胜平负-复核"
    if play == "RQSPF":
        return "让球胜平负-优先复核" if score > 0 else "让球胜平负-观察"
    if play == "BF":
        return "比分-小额攻击" if score > 0 else "比分-娱乐/观察"
    if play == "ZJQ":
        return "总进球-剧本辅助" if score > 0 else "总进球-观察"
    if play == "BQC":
        return "半全场-证据不足默认不买"
    return "混合过关-由单腿组合生成"


def stable_layer(row: dict[str, str], score: float) -> str:
    play = row.get("play", "")
    if score >= 0.45 and play in {"SPF", "RQSPF"}:
        return "closest_stable"
    if score >= 0.25:
        return "attack"
    if score <= -0.25:
        return "avoid_or_reduce"
    return "observe"


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich a Sporttery slate with Polymarket account signals.")
    parser.add_argument("--slate", type=Path, required=True)
    parser.add_argument("--accounts", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-notes", type=int, default=3)
    args = parser.parse_args()

    with args.accounts.open(newline="", encoding="utf-8") as f:
        signals = [
            row
            for row in csv.DictReader(f)
            if row.get("is_world_cup") == "true"
            and row.get("low_odds_safety") != "true"
            and parse_float(row.get("signal_strength")) > 0
        ]

    with args.slate.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    for field in EXTRA_FIELDS:
        if field not in fieldnames:
            fieldnames.append(field)

    for row in rows:
        matched: list[tuple[float, str]] = []
        for signal in signals:
            if not signal_matches_match(signal, row):
                continue
            strength = effective_strength(signal, row)
            if strength <= 0:
                continue
            if supports_row(signal, row):
                note = f"{signal.get('label')}:{signal.get('signal_market')} {signal.get('signal_side')} ({strength:.2f})"
                matched.append((strength, note))
        total = min(1.0, sum(score for score, _ in matched))
        matched.sort(reverse=True)
        row["account_signal_score"] = f"{total:.4f}" if total else ""
        row["account_signal_notes"] = "; ".join(note for _, note in matched[: args.max_notes])
        row["recommended_play_type"] = recommended_play(row, total)
        row["stable_or_attack"] = stable_layer(row, total)
        row["scenario_loss_if_wrong"] = row.get("scenario_loss_if_wrong", "")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Account-enriched slate written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
