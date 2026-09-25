#!/usr/bin/env python3
"""Sync Binance prediction positions and reconcile the SQLite execution ledger.

Queries a signed positions endpoint (path is configurable because the exact
route must be confirmed against the current Binance docs/FAQ) and prints open
positions / PnL. Live exposure is sourced from the SQLite ledger, not JSONL.

NOTE: verify --path against the official Prediction API before relying on the
live query. The ledger summary works offline regardless.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from auto_trade_guard import load_order_log  # noqa: E402
from binance_common import BinanceError, load_env, signed_request, skill_root  # noqa: E402
from jc_football_ev.ledger import ExecutionLedger, LedgerError  # noqa: E402

DEFAULT_POSITION_PATH = "/sapi/v1/w3w/wallet/prediction/position/list"


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def position_to_ledger_row(pos: dict[str, Any]) -> dict[str, Any]:
    topic = str(pos.get("marketTopicTitle") or pos.get("marketTopicQuestion") or "")
    market = str(pos.get("marketTitle") or "")
    outcome_name = str(pos.get("outcomeName") or "")
    token_id = str(pos.get("tokenId") or "")
    position_id = str(pos.get("positionId") or "").strip()
    if not position_id or not token_id:
        raise LedgerError("position sync requires positionId and tokenId")
    return {
        "position_id": position_id,
        "venue": "binance",
        "event_id": None,
        "market_id": None,
        "token_id": token_id,
        "strategy_instance_id": None,
        "source": "manual_position_sync",
        "status": "OPEN",
        "shares": parse_float(pos.get("shares")),
        "avg_price": parse_float(pos.get("avgPrice")),
        "current_price": parse_float(pos.get("currentPrice")),
        "total_cost": parse_float(pos.get("totalCost")),
        "realized_pnl": 0.0,
        "metadata": {
            "match": topic.split(" - ", 1)[0] or topic or market,
            "outcome": f"{market} {outcome_name}".strip() if market else outcome_name,
            "market_title": market,
            "market_type": str(pos.get("marketType") or "").lower() or "manual",
            "mode": "manual",
            "management_policy": "manual_alert_only",
            "market_topic_title": topic,
            "market_topic_question": pos.get("marketTopicQuestion"),
        },
    }


def fetch_positions(env: dict[str, str], path: str) -> Any:
    params = {"walletAddress": env.get("BINANCE_PREDICTION_WALLET_ADDRESS", "")}
    if not params["walletAddress"]:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ADDRESS (.env not configured)")
    return signed_request("GET", path, params, env)


def summarize_ledger(data_dir: Path) -> None:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    if not ledger.path.exists():
        print("本地执行账本不存在。")
        return
    health = ledger.health()
    open_positions = ledger.open_positions()
    print(
        f"本地执行账本：schema={health.get('schema_version')} "
        f"wal={health.get('journal_mode')} open_positions={len(open_positions)}"
    )
    log = load_order_log(data_dir)
    if log:
        by_match: dict[str, float] = {}
        for row in log:
            if row.get("status") not in {"open", "placed", "filled", "sold"}:
                continue
            by_match[row.get("match", "?")] = by_match.get(row.get("match", "?"), 0.0) + float(
                row.get("amount_usdt") or row.get("total_cost") or 0
            )
        for match, amount in by_match.items():
            print(f"  {match}: 敞口约 {amount:.0f}U")


def sync_exchange_positions(data_dir: Path, positions: list[dict[str, Any]]) -> int:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    ledger.migrate()
    rows = []
    for pos in positions:
        if str(pos.get("positionStatus") or "").upper() not in {"OPEN", ""}:
            continue
        if parse_float(pos.get("shares")) <= 0:
            continue
        try:
            rows.append(position_to_ledger_row(pos))
        except LedgerError:
            continue
    ledger.upsert_positions(rows, close_missing=True)
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Binance prediction positions into the SQLite ledger.")
    parser.add_argument("--path", default=DEFAULT_POSITION_PATH, help="Signed positions endpoint path (verify against docs)")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--log-only", action="store_true", help="Only summarize the local ledger, no API call")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    summarize_ledger(args.data_dir)

    if args.log_only:
        return 0

    env = load_env(args.env)
    try:
        data = fetch_positions(env, args.path)
    except BinanceError as exc:
        print(f"error: 持仓查询失败（fail-closed）: {exc}", file=sys.stderr)
        return 2

    positions = data.get("positions", data) if isinstance(data, dict) else data
    if not isinstance(positions, list):
        print("error: unexpected positions payload (fail-closed)", file=sys.stderr)
        return 2
    try:
        synced = sync_exchange_positions(args.data_dir, positions)
    except (LedgerError, OSError) as exc:
        print(f"error: ledger sync failed (fail-closed): {exc}", file=sys.stderr)
        return 2

    print(f"\n链上持仓已写入账本：{synced} 条 OPEN")
    print(json.dumps(positions, ensure_ascii=False, indent=2)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
