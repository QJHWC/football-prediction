#!/usr/bin/env python3
"""Scenario payout table for one-match Sporttery score/total-goal portfolios."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


def ceil_unit(value: float, unit: int) -> int:
    if value <= 0:
        return 0
    return int(math.ceil(value / unit) * unit)


def parse_score(score: str) -> tuple[int, int] | None:
    if ":" not in score:
        return None
    left, right = score.split(":", 1)
    try:
        return int(left), int(right)
    except ValueError:
        return None


def score_side(score: str) -> str | None:
    parsed = parse_score(score)
    if parsed is None:
        return None
    home, away = parsed
    if home > away:
        return "home"
    if home < away:
        return "away"
    return "draw"


def total_goals(score: str) -> int | None:
    parsed = parse_score(score)
    if parsed is None:
        return None
    return parsed[0] + parsed[1]


def hits(bet: dict[str, Any], score: str) -> bool:
    play = str(bet.get("play", "")).upper()
    outcome = str(bet.get("outcome", ""))
    side = score_side(score)
    goals = total_goals(score)
    if play in {"BF", "比分", "SCORE"}:
        return outcome == score
    if play in {"ZJQ", "总进球", "总进球数", "TOTAL_GOALS"}:
        if goals is None:
            return False
        if outcome in {"7+", "7"}:
            return goals >= 7
        try:
            return goals == int(outcome)
        except ValueError:
            return False
    if play in {"SPF", "胜平负", "1X2"}:
        if side == "home":
            return outcome in {"主胜", "胜", "home"}
        if side == "away":
            return outcome in {"客胜", "负", "away"}
        if side == "draw":
            return outcome in {"平", "draw"}
    return False


def scenario_table(bets: list[dict[str, Any]], scores: list[str]) -> list[dict[str, Any]]:
    total_stake = sum(float(bet["stake"]) for bet in bets)
    rows = []
    for score in scores:
        hit_bets = [bet for bet in bets if hits(bet, score)]
        payout = sum(float(bet["stake"]) * float(bet["sp"]) for bet in hit_bets)
        rows.append(
            {
                "score": score,
                "hit_bets": [f"{bet['play']}:{bet['outcome']}" for bet in hit_bets],
                "payout": round(payout, 2),
                "net": round(payout - total_stake, 2),
            }
        )
    return rows


def supplement_stake(current_net: float, sp: float, target_net: float, unit: int) -> int:
    """Stake needed on an exact outcome to lift that scenario to target net."""
    return ceil_unit((target_net - current_net) / (sp - 1), unit)


def md_table(rows: list[dict[str, Any]]) -> str:
    lines = ["| 场景比分 | 命中项 | 返奖 | 净盈亏 |", "|---|---|---:|---:|"]
    for row in rows:
        hit = " / ".join(row["hit_bets"]) if row["hit_bets"] else "-"
        lines.append(f"| {row['score']} | {hit} | {row['payout']} | {row['net']} |")
    return "\n".join(lines)


def load_payload(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portfolio", required=True, help="JSON file with bets and scenario scores")
    parser.add_argument("--supplement-score", help="Optional score to calculate late supplement")
    parser.add_argument("--supplement-sp", type=float, help="SP for the supplement outcome")
    parser.add_argument("--target-net", type=float, default=0.0)
    parser.add_argument("--unit", type=int, default=2)
    args = parser.parse_args()

    payload = load_payload(Path(args.portfolio))
    bets = payload["bets"]
    scores = payload["scores"]
    rows = scenario_table(bets, scores)
    print(md_table(rows))

    if args.supplement_score and args.supplement_sp:
        current = next((row["net"] for row in rows if row["score"] == args.supplement_score), None)
        if current is None:
            raise SystemExit(f"supplement score not found in scenario list: {args.supplement_score}")
        stake = supplement_stake(float(current), args.supplement_sp, args.target_net, args.unit)
        print()
        print(f"补 {args.supplement_score} 到净盈亏 {args.target_net:g}：{stake} 元")


if __name__ == "__main__":
    main()
