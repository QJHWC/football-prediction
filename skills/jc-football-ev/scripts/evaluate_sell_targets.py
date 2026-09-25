#!/usr/bin/env python3
"""Evaluate sell-target presets on historical in-play favorite+draw scenarios.

This compares hold-to-settlement with alternative sell-only plans so we can see
whether a rule is optimizing for risk reduction or for terminal profit.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from backtest_inplay import build_match, detect_concede, list_finished_matches, settle


def leg_cashout(series: dict[int, float], entry_ts: int, stake: float, rule: dict[str, Any]) -> dict[str, Any]:
    entry_price = series[entry_ts]
    shares = stake / entry_price if entry_price > 0 else 0.0
    cash = 0.0
    sold_pct = 0.0
    target_hits = 0
    time_hits = 0
    ks = [k for k in sorted(series) if k >= entry_ts]
    entry_minute = entry_ts // 60
    for ts in ks:
        current = series[ts]
        minute = ts // 60
        remaining = max(0.0, rule["max_cum_sell_pct"] - sold_pct)
        if remaining <= 0:
            break
        if current >= entry_price * rule["target_profit_mult"]:
            if rule.get("repeat_target_hit") or target_hits == 0:
                pct = min(rule["sell_pct"], remaining)
                cash += shares * (pct / 100.0) * current
                shares *= 1.0 - pct / 100.0
                sold_pct += pct
                target_hits += 1
                continue
        if (minute - entry_minute) >= rule["time_exit_minute"] and current >= entry_price * rule["min_time_exit_mult"]:
            if rule.get("repeat_time_exit") or time_hits == 0:
                pct = min(rule["sell_pct"], remaining)
                cash += shares * (pct / 100.0) * current
                shares *= 1.0 - pct / 100.0
                sold_pct += pct
                time_hits += 1
    cash += shares * settle(series)
    return {
        "cash": cash,
        "entry_price": entry_price,
        "sold_pct": sold_pct,
        "target_hits": target_hits,
        "time_hits": time_hits,
    }


def evaluate_plan(matches: list[dict[str, Any]], bank: float, fav_split: float, threshold: float, min_fav: float, fav_rule: dict[str, Any], draw_rule: dict[str, Any]) -> dict[str, Any]:
    traded: list[dict[str, Any]] = []
    for match in matches:
        series = match["series"]
        home_pre = series["HOME"][min(series["HOME"])]
        away_pre = series["AWAY"][min(series["AWAY"])]
        fav_key = "HOME" if home_pre >= away_pre else "AWAY"
        fav_pre = max(home_pre, away_pre)
        if fav_pre < min_fav:
            continue
        entry_ts = detect_concede(series[fav_key], threshold=threshold)
        if entry_ts is None:
            continue
        draw_series = series["DRAW"]
        draw_entry_ts = min(draw_series, key=lambda k: abs(k - entry_ts))
        fav_leg = leg_cashout(series[fav_key], entry_ts, bank * fav_split, fav_rule)
        draw_leg = leg_cashout(draw_series, draw_entry_ts, bank * (1 - fav_split), draw_rule)
        payout = fav_leg["cash"] + draw_leg["cash"]
        traded.append(
            {
                "title": match["title"],
                "pnl": round(payout - bank, 4),
                "payout": round(payout, 4),
                "fav_entry_price": round(fav_leg["entry_price"], 4),
                "draw_entry_price": round(draw_leg["entry_price"], 4),
                "fav_sold_pct": round(fav_leg["sold_pct"], 2),
                "draw_sold_pct": round(draw_leg["sold_pct"], 2),
                "fav_target_hits": fav_leg["target_hits"],
                "draw_target_hits": draw_leg["target_hits"],
                "fav_time_hits": fav_leg["time_hits"],
                "draw_time_hits": draw_leg["time_hits"],
            }
        )
    total_in = len(traded) * bank
    total_out = sum(x["payout"] for x in traded)
    total_pnl = total_out - total_in
    return {
        "matches": traded,
        "traded": len(traded),
        "total_in": round(total_in, 4),
        "total_out": round(total_out, 4),
        "total_pnl": round(total_pnl, 4),
        "roi_pct": round((total_pnl / total_in * 100.0) if total_in else 0.0, 4),
    }


def presets() -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    hold = (
        {"sell_pct": 0, "max_cum_sell_pct": 0, "target_profit_mult": 999, "time_exit_minute": 999, "min_time_exit_mult": 999},
        {"sell_pct": 0, "max_cum_sell_pct": 0, "target_profit_mult": 999, "time_exit_minute": 999, "min_time_exit_mult": 999},
    )
    conservative = (
        {"sell_pct": 40, "max_cum_sell_pct": 70, "target_profit_mult": 1.20, "time_exit_minute": 65, "min_time_exit_mult": 1.08},
        {"sell_pct": 45, "max_cum_sell_pct": 55, "target_profit_mult": 1.045, "time_exit_minute": 35, "min_time_exit_mult": 1.02},
    )
    profit_max = (
        {"sell_pct": 50, "max_cum_sell_pct": 50, "target_profit_mult": 1.35, "time_exit_minute": 75, "min_time_exit_mult": 1.15},
        {"sell_pct": 25, "max_cum_sell_pct": 25, "target_profit_mult": 1.18, "time_exit_minute": 60, "min_time_exit_mult": 1.10},
    )
    return {"hold": hold, "conservative": conservative, "profit_max": profit_max}


def main() -> int:
    ap = argparse.ArgumentParser(description="Evaluate sell target presets against historical in-play matches.")
    ap.add_argument("--bank", type=float, default=100.0)
    ap.add_argument("--fav-split", type=float, default=0.5)
    ap.add_argument("--threshold", type=float, default=0.12)
    ap.add_argument("--min-fav", type=float, default=0.50)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()

    matches = []
    for ev in list_finished_matches():
        match = build_match(ev)
        if match:
            matches.append(match)

    result: dict[str, Any] = {
        "params": {
            "bank": args.bank,
            "fav_split": args.fav_split,
            "threshold": args.threshold,
            "min_fav": args.min_fav,
        },
        "presets": {},
    }
    for name, (fav_rule, draw_rule) in presets().items():
        result["presets"][name] = evaluate_plan(matches, args.bank, args.fav_split, args.threshold, args.min_fav, fav_rule, draw_rule)

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    for name, data in result["presets"].items():
        print(f"{name}: traded={data['traded']} pnl={data['total_pnl']:+.2f} roi={data['roi_pct']:+.2f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
