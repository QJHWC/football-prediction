#!/usr/bin/env python3
"""Liquidate explicitly listed bad/dust positions with live SELL quotes.

This script is intentionally allowlist-only. It never discovers positions to
sell by itself; every token must be passed through --token-id.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from binance_common import load_env, load_policy, skill_root, wei_to_usdt
from binance_get_quote import get_quote
from sync_manual_positions import fetch_positions


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def append_log(data_dir: Path, record: dict[str, Any]) -> None:
    path = data_dir / "order_logs" / "orders.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_sell(scripts_dir: Path, token_id: str, shares: float, outcome: str, match: str, reason: str, allow_real: bool) -> tuple[int, str]:
    cmd = [
        sys.executable,
        str(scripts_dir / "binance_place_order.py"),
        "--mode",
        "auto_guarded",
        "--sell-token-id",
        token_id,
        "--sell-shares",
        str(shares),
        "--sell-outcome",
        outcome,
        "--sell-match",
        match,
        "--sell-reason",
        reason,
    ]
    if allow_real:
        cmd.append("--allow-real-sell")
    proc = subprocess.run(
        cmd,
        cwd=str(scripts_dir),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Liquidate explicitly allowlisted bad/dust positions.")
    parser.add_argument("--token-id", action="append", required=True, help="Token id to consider. Repeat for multiple.")
    parser.add_argument("--reason", default="manual emergency bad-position liquidation")
    parser.add_argument("--min-receive-usdt", type=float, default=1.5, help="Skip if full-position SELL quote receives less than this.")
    parser.add_argument("--keep-dust-shares", type=float, default=0.005, help="Keep tiny tail to avoid precision rejection.")
    parser.add_argument("--slippage-bps", type=int, default=None)
    parser.add_argument("--allow-real-sell", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    root = skill_root()
    scripts_dir = root / "scripts"
    env = load_env(args.env)
    policy = load_policy(args.policy)
    qd = policy.get("quote_defaults", {})
    slippage = args.slippage_bps if args.slippage_bps is not None else int(qd.get("default_slippage_bps", 200))
    wanted = {str(x) for x in args.token_id}
    positions = {str(p.get("tokenId")): p for p in fetch_positions(env)}

    for token_id in sorted(wanted):
        pos = positions.get(token_id)
        if not pos:
            print(f"[liquidate] skip {token_id[:12]}: no open live position")
            append_log(
                args.data_dir,
                {
                    "ts": int(time.time() * 1000),
                    "side": "LIQUIDATE_META",
                    "status": "skipped",
                    "token_id": token_id,
                    "reason": "no open live position",
                },
            )
            continue
        shares = max(0.0, parse_float(pos.get("shares")) - args.keep_dust_shares)
        match = str(pos.get("marketTopicTitle") or "").split(" - ", 1)[0]
        outcome = f"{pos.get('marketTitle', '')} {pos.get('outcomeName', '')}".strip()
        if shares <= 0:
            print(f"[liquidate] skip {outcome}: no sellable shares")
            continue
        try:
            quote = get_quote(
                env,
                token_id,
                "SELL",
                shares,
                str(qd.get("order_type", "MARKET")),
                slippage,
                str(qd.get("chain_id", "56")),
                int(qd.get("fee_rate_bps", 200)),
                str(env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC"))),
                None,
            )
            receive = wei_to_usdt(quote.get("amountOut"))
            avg = receive / shares if shares > 0 else 0.0
        except Exception as exc:  # noqa: BLE001
            print(f"[liquidate] quote_failed {outcome} shares={shares}: {exc}")
            append_log(
                args.data_dir,
                {
                    "ts": int(time.time() * 1000),
                    "side": "LIQUIDATE_META",
                    "status": "quote_failed",
                    "token_id": token_id,
                    "match": match,
                    "outcome": outcome,
                    "shares": shares,
                    "reason": f"{args.reason}; quote failed: {exc}",
                },
            )
            continue
        print(f"[liquidate] {match} {outcome}: shares={shares:.6f} quote_avg={avg:.4f} receive={receive:.4f}U")
        if receive < args.min_receive_usdt:
            print(f"[liquidate] skip {outcome}: receive {receive:.4f}U < min {args.min_receive_usdt:.4f}U")
            append_log(
                args.data_dir,
                {
                    "ts": int(time.time() * 1000),
                    "side": "LIQUIDATE_META",
                    "status": "too_small_to_sell",
                    "token_id": token_id,
                    "match": match,
                    "outcome": outcome,
                    "shares": shares,
                    "estimated_receive_usdt": round(receive, 6),
                    "reason": args.reason,
                },
            )
            continue
        rc, out = run_sell(scripts_dir, token_id, shares, outcome, match, args.reason, args.allow_real_sell)
        print(f"[liquidate] sell rc={rc}\n{out[-1200:]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
