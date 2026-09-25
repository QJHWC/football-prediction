#!/usr/bin/env python3
"""Validate daily slate CSV shape for jc-football-ev."""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path


REQUIRED = [
    "date",
    "match_id",
    "match",
    "home",
    "away",
    "play",
    "handicap",
    "outcome",
    "sporttery_sp",
    "signana_prob",
    "polymarket_raw_prob",
    "opta_prob",
    "elo_prob",
    "bookmaker_consensus_prob",
    "poisson_prob",
    "xg_model_prob",
    "manual_prob",
    "news_adjustment",
    "lineup_adjustment",
    "market_movement_adjustment",
    "is_single_allowed",
    "is_pass_allowed",
    "allowed_pass_types",
    "probability_source",
    "notes",
]

OPTIONAL = [
    "single_marker_source",
    "account_signal_score",
    "account_signal_notes",
    "recommended_play_type",
    "stable_or_attack",
    "scenario_loss_if_wrong",
]


def _parse_handicap(raw: str) -> int | None:
    """Best-effort extract handicap magnitude from strings like ``[-2]``/``+1``/``-3``."""
    if not raw:
        return None
    stripped = raw.strip().strip("[]")
    try:
        return abs(int(stripped))
    except ValueError:
        return None


def check_anchor_diversity(rows: list[dict[str, str]]) -> list[str]:
    """Warn (do not fail) when single-match deep handicaps lack a same-logic 2x1 pair.

    Lesson from 2026-06-21: when two matches share an anti-favorite thesis (双让负 /
    双平局 / 双爆冷方向), a 2x1 across those two matches should outrank a single deep
    handicap bet such as ``[-2] 让负``. We only emit warnings here so generation is
    never blocked, and the original validator semantics stay intact.
    """
    warnings: list[str] = []
    deep_singles: list[tuple[str, str, int]] = []
    han_lose_matches: set[str] = set()
    draw_matches: set[str] = set()
    away_anti_fav_matches: set[str] = set()

    for row in rows:
        match = (row.get("match") or "").strip()
        if not match:
            continue
        play = (row.get("play") or "").strip()
        outcome = (row.get("outcome") or "").strip()
        handicap_mag = _parse_handicap(row.get("handicap") or "")

        if outcome.endswith("让负"):
            han_lose_matches.add(match)
            if play in {"RQSPF", "让球胜平负"} and handicap_mag is not None and handicap_mag >= 2:
                deep_singles.append((match, outcome, handicap_mag))
        if outcome in {"平", "平局", "draw"}:
            draw_matches.add(match)
        if outcome in {"客胜", "away", "Away"} and play in {"SPF", "胜平负"}:
            away_anti_fav_matches.add(match)

    for label, group in (
        ("双让负", han_lose_matches),
        ("双平局", draw_matches),
        ("双客胜（同向反热门）", away_anti_fav_matches),
    ):
        if len(group) >= 2:
            warnings.append(
                f"[INFO] anchor-diversity: 同逻辑 {label} 出现在 {len(group)} 场（{sorted(group)}），"
                f"按 2026-06-21 经验该 2x1 优先级 > 单场深盘重仓"
            )

    if deep_singles and len(han_lose_matches) < 2:
        for match, outcome, mag in deep_singles:
            warnings.append(
                f"[WARN] anchor-diversity: {match} 含深盘 {outcome}（|让球|={mag}）但当日无同逻辑配对，"
                f"建议优先寻找另一场让负组 2x1，再考虑单场重仓"
            )

    return warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("slate", type=Path)
    parser.add_argument("--require-plays", default="", help="Comma-separated play codes that must be present")
    args = parser.parse_args()

    play_counts: Counter[str] = Counter()
    rows_buffer: list[dict[str, str]] = []
    with args.slate.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        missing = [field for field in REQUIRED if field not in fieldnames]
        unknown = [field for field in fieldnames if field not in REQUIRED and field not in OPTIONAL]
        if missing or unknown:
            print("Invalid header", file=sys.stderr)
            if missing:
                print(f"Missing: {missing}", file=sys.stderr)
            if unknown:
                print(f"Unknown: {unknown}", file=sys.stderr)
            print(fieldnames, file=sys.stderr)
            return 1
        for line_no, row in enumerate(reader, 2):
            if row.get(None):
                print(f"Line {line_no}: too many columns: {row[None]}", file=sys.stderr)
                return 1
            for field in ("date", "match_id", "match", "play", "outcome", "sporttery_sp"):
                if not row.get(field, "").strip():
                    print(f"Line {line_no}: missing required field {field}", file=sys.stderr)
                    return 1
            play_counts[row["play"].strip()] += 1
            rows_buffer.append(row)
    required = [item.strip() for item in args.require_plays.split(",") if item.strip()]
    missing = [play for play in required if play not in play_counts]
    if missing:
        print(f"Missing required play types: {', '.join(missing)}", file=sys.stderr)
        print(f"Present play types: {dict(play_counts)}", file=sys.stderr)
        return 1
    for warn in check_anchor_diversity(rows_buffer):
        print(warn, file=sys.stderr)
    print("Slate CSV is valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
