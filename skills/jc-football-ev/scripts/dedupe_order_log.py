#!/usr/bin/env python3
"""Remove exact duplicate manual sync rows from orders.jsonl, keeping the first."""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any

from binance_common import skill_root
from sync_manual_positions import order_log_lock


def row_key(row: dict[str, Any]) -> tuple[str, str, str] | None:
    token = str(row.get("token_id") or "")
    if not token:
        return None
    if row.get("source") == "manual_position_sync" and row.get("side") == "BUY" and row.get("status") == "placed":
        return ("manual_position_sync", token, "BUY")
    return None


def dedupe(path: Path) -> tuple[int, int]:
    rows: list[dict[str, Any]] = []
    raw_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for line in raw_lines:
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            rows.append({"_raw": line})
    seen: set[tuple[str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    removed = 0
    for row in rows:
        key = row_key(row)
        if key and key in seen:
            removed += 1
            continue
        if key:
            seen.add(key)
        kept.append(row)
    if removed:
        backup = path.with_suffix(path.suffix + f".dedupe.bak.{int(time.time())}")
        shutil.copy2(path, backup)
        with path.open("w", encoding="utf-8") as f:
            for row in kept:
                if "_raw" in row and len(row) == 1:
                    f.write(str(row["_raw"]) + "\n")
                else:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(rows), removed


def main() -> int:
    parser = argparse.ArgumentParser(description="Dedupe manual sync rows in orders.jsonl.")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    args = parser.parse_args()
    path = args.data_dir / "order_logs" / "orders.jsonl"
    with order_log_lock(args.data_dir):
        total, removed = dedupe(path)
    print(f"dedupe order log: total={total} removed={removed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
