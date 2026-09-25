#!/usr/bin/env python3
"""Backward-compatible automatic producer for the unified prematch pipeline."""

from __future__ import annotations

from prematch_pipeline import (
    aliases,
    auto_cli_main,
    build_candidates,
    build_trade_plan,
    candidate_score,
    default_exit_plan,
    has_match_moneyline_yes,
    is_active_moneyline_yes,
    is_three_way_yes,
    latest_binance_snapshot,
    latest_json_files,
    load_events,
    load_order_log,
    match_exposure,
    matching_lean,
    normalize_text,
    parse_float,
    price_cap,
    side_key,
    write_plan,
)
from sync_manual_positions import sync_manual_positions


def main() -> int:
    # Preserve the legacy pre-hook.  All scoring and planning is delegated to
    # prematch_pipeline; this compatibility hook only imports manual exposure.
    try:
        from binance_common import load_env, skill_root

        data_dir = skill_root() / "data"
        imported = sync_manual_positions(data_dir, load_env(None))
        if imported:
            print(f"auto plan: imported manual positions {len(imported)}")
    except Exception as exc:  # noqa: BLE001
        print(f"auto plan: manual position sync skipped: {exc}")
    return auto_cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
