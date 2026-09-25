#!/usr/bin/env python3
"""Backward-compatible plan CLI for the unified prematch pipeline."""

from __future__ import annotations

from prematch_pipeline import (
    ANCHOR_MAX_EXPOSURE_PCT,
    ANCHOR_MAX_TICKETS,
    allocate,
    apply_anchor_constraints,
    build_trade_plan,
    generate_cli_main,
    no_buy_reason,
    price_cap,
    render_order_block,
    round_unit,
    stop_loss,
    take_profit,
)


def main() -> int:
    return generate_cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
