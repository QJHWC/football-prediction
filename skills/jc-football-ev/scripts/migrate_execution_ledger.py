#!/usr/bin/env python3
"""Create/upgrade the execution ledger and optionally import legacy JSONL."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jc_football_ev.ledger import ExecutionLedger  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the SQLite/WAL execution ledger.")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--db", type=Path, help="Override the default data/execution_ledger.sqlite3")
    parser.add_argument(
        "--import-jsonl",
        type=Path,
        action="append",
        default=[],
        help="Import an old orders.jsonl into the audit-only legacy table",
    )
    args = parser.parse_args()

    ledger = ExecutionLedger(args.db) if args.db else ExecutionLedger.for_data_dir(args.data_dir)
    version = ledger.migrate()
    imports = {
        str(path): ledger.import_legacy_jsonl(path)
        for path in args.import_jsonl
    }
    print(
        json.dumps(
            {
                "schema_version": version,
                "health": ledger.health(),
                "legacy_imports": imports,
                "legacy_is_live_truth": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
