#!/usr/bin/env python3
"""Import manually opened Binance prediction positions into the SQLite ledger."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from auto_trade_guard import load_order_log  # noqa: E402
from binance_common import BinanceError, load_env, signed_request, skill_root  # noqa: E402

DEFAULT_POSITION_PATH = "/sapi/v1/w3w/wallet/prediction/position/list"
from jc_football_ev.ledger import ExecutionLedger, LedgerError  # noqa: E402


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def fetch_positions(env: dict[str, str], path: str = DEFAULT_POSITION_PATH) -> list[dict[str, Any]]:
    wallet = env.get("BINANCE_PREDICTION_WALLET_ADDRESS", "")
    if not wallet:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ADDRESS (.env not configured)")
    data = signed_request("GET", path, {"walletAddress": wallet}, env)
    positions = data.get("positions", data) if isinstance(data, dict) else data
    return positions if isinstance(positions, list) else []


def position_to_record(pos: dict[str, Any]) -> dict[str, Any]:
    topic = str(pos.get("marketTopicTitle") or pos.get("marketTopicQuestion") or "")
    market = str(pos.get("marketTitle") or "")
    outcome_name = str(pos.get("outcomeName") or "")
    token_id = str(pos.get("tokenId") or "")
    created = int(parse_float(pos.get("createdTime"), time.time() * 1000))
    return {
        "ts": created,
        "match": topic.split(" - ", 1)[0] or topic or market,
        "token_id": token_id,
        "market_title": market,
        "outcome": f"{market} {outcome_name}".strip() if market else outcome_name,
        "market_type": str(pos.get("marketType") or "").lower() or "manual",
        "amount_usdt": parse_float(pos.get("totalCost")),
        "price": parse_float(pos.get("avgPrice")),
        "shares": parse_float(pos.get("shares")),
        "status": "open",
        "mode": "manual",
        "side": "BUY",
        "source": "manual_position_sync",
        "auto_sell_managed": False,
        "management_policy": "manual_alert_only",
        "position_id": pos.get("positionId"),
        "market_topic_title": topic,
        "market_topic_question": pos.get("marketTopicQuestion"),
        "current_price": parse_float(pos.get("currentPrice")),
        "position_status": pos.get("positionStatus"),
    }


def position_to_ledger_row(pos: dict[str, Any]) -> dict[str, Any]:
    record = position_to_record(pos)
    position_id = str(record.get("position_id") or "").strip()
    token_id = str(record.get("token_id") or "").strip()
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
        "shares": record["shares"],
        "avg_price": record["price"],
        "current_price": record["current_price"],
        "total_cost": record["amount_usdt"],
        "realized_pnl": 0.0,
        "metadata": {
            "match": record["match"],
            "outcome": record["outcome"],
            "market_title": record["market_title"],
            "market_type": record["market_type"],
            "mode": record["mode"],
            "management_policy": record["management_policy"],
            "market_topic_title": record["market_topic_title"],
            "market_topic_question": record["market_topic_question"],
        },
    }


def sync_positions_to_ledger(
    data_dir: Path,
    positions: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    ledger.migrate()
    known = {str(row.get("token_id")) for row in load_order_log(data_dir) if row.get("token_id")}
    imported: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for pos in positions:
        token_id = str(pos.get("tokenId") or "")
        if not token_id or token_id in known:
            continue
        if str(pos.get("positionStatus") or "").upper() not in {"OPEN", ""}:
            continue
        if parse_float(pos.get("shares")) <= 0:
            continue
        record = position_to_record(pos)
        imported.append(record)
        rows.append(position_to_ledger_row(pos))
        known.add(token_id)
    if rows and not dry_run:
        ledger.upsert_positions(rows)
    return imported


def sync_manual_positions(
    data_dir: Path,
    env: dict[str, str],
    path: str = DEFAULT_POSITION_PATH,
    *,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    positions = fetch_positions(env, path)
    return sync_positions_to_ledger(data_dir, positions, dry_run=dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync manual Binance prediction positions into the SQLite ledger.")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--env", type=Path, default=None)
    parser.add_argument("--path", default=DEFAULT_POSITION_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    env = load_env(args.env)
    try:
        imported = sync_manual_positions(args.data_dir, env, args.path, dry_run=args.dry_run)
    except (BinanceError, LedgerError) as exc:
        print(f"manual position sync failed (fail-closed): {exc}")
        return 2
    print(f"manual position sync: imported {len(imported)}")
    for row in imported:
        print(
            f"  - {row['match']} / {row['outcome']} {row['amount_usdt']}U "
            f"shares={row['shares']} token={str(row['token_id'])[:12]}..."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
