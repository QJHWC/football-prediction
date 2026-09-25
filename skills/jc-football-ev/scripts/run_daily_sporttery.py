#!/usr/bin/env python3
"""Run the daily Sporttery fetch, validation, and EV report pipeline."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from fetch_sporttery_odds import tomorrow_shanghai


REQUIRED_PLAYS = "SPF,RQSPF,BF,ZJQ,BQC"


def run(cmd: list[str], cwd: Path, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch tomorrow Sporttery odds and render the EV report.")
    parser.add_argument("--date", default=tomorrow_shanghai(), help="Target matchDate; default is tomorrow in Asia/Shanghai")
    parser.add_argument("--budget", type=int, default=200, help="Stable/control budget in yuan")
    parser.add_argument("--risk-budget", type=int, default=100, help="Risk/attack budget in yuan")
    parser.add_argument("--dutch-budget", type=int, default=1500, help="Budget used for single-match three-way cover checks")
    parser.add_argument("--out-dir", type=Path, default=Path("data"))
    parser.add_argument("--report-dir", type=Path, default=Path("reports"))
    parser.add_argument("--allow-proxy", action="store_true", help="Allow proxies; default keeps Sporttery direct/no-proxy")
    parser.add_argument("--skip-page-check", action="store_true")
    parser.add_argument("--with-accounts", action="store_true", help="Fetch Polymarket watchlist positions and enrich the slate")
    parser.add_argument(
        "--account-watchlist",
        type=Path,
        default=Path("skills/jc-football-ev/templates/polymarket_watchlist.csv"),
        help="Watchlist CSV for --with-accounts",
    )
    args = parser.parse_args()

    root = Path.cwd()
    script_dir = Path(__file__).resolve().parent
    csv_path = args.out_dir / f"sporttery_slate_{args.date}.csv"
    report_path = args.report_dir / f"sporttery_ev_{args.date}.md"

    fetch_cmd = [
        sys.executable,
        str(script_dir / "fetch_sporttery_odds.py"),
        "--date",
        args.date,
        "--out-dir",
        str(args.out_dir),
    ]
    if args.allow_proxy:
        fetch_cmd.append("--allow-proxy")
    if args.skip_page_check:
        fetch_cmd.append("--skip-page-check")
    run(fetch_cmd, root)

    run(
        [
            sys.executable,
            str(script_dir / "validate_slate.py"),
            str(csv_path),
            "--require-plays",
            REQUIRED_PLAYS,
        ],
        root,
    )

    slate_for_report = csv_path
    if args.with_accounts:
        accounts_csv = args.out_dir / f"polymarket_accounts_{args.date}.csv"
        enriched_csv = args.out_dir / f"sporttery_slate_{args.date}_accounts.csv"
        report_path = args.report_dir / f"sporttery_ev_{args.date}_accounts.md"
        run(
            [
                sys.executable,
                str(script_dir / "fetch_polymarket_accounts.py"),
                "--date",
                args.date,
                "--watchlist",
                str(args.account_watchlist),
                "--out-dir",
                str(args.out_dir),
                "--report-dir",
                str(args.report_dir),
            ],
            root,
        )
        run(
            [
                sys.executable,
                str(script_dir / "enrich_with_account_signals.py"),
                "--slate",
                str(csv_path),
                "--accounts",
                str(accounts_csv),
                "--out",
                str(enriched_csv),
            ],
            root,
        )
        run(
            [
                sys.executable,
                str(script_dir / "validate_slate.py"),
                str(enriched_csv),
                "--require-plays",
                REQUIRED_PLAYS,
            ],
            root,
        )
        slate_for_report = enriched_csv

    report = run(
        [
            sys.executable,
            str(script_dir / "jc_ev.py"),
            "--slate",
            str(slate_for_report),
            "--budget",
            str(args.budget),
            "--risk-budget",
            str(args.risk_budget),
            "--dutch-budget",
            str(args.dutch_budget),
        ],
        root,
        capture=True,
    ).stdout

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    print(f"Daily Sporttery EV report written: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
