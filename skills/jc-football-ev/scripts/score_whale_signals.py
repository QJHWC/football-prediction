#!/usr/bin/env python3
"""Backward-compatible scoring CLI for the unified prematch pipeline."""

from __future__ import annotations

from prematch_pipeline import (
    binance_flag_scores,
    grade_for,
    latest_file,
    load_analysis,
    load_football,
    load_winrate,
    parse_float,
    score_cli_main,
    smart_money_side_score,
    whale_side_score,
    winrate_multiplier_for_outcome,
)


def main() -> int:
    return score_cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
