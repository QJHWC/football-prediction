#!/usr/bin/env python3
"""Stage and commit the V3.2 freeze, then tag it. Explicit paths only.

Rules enforced here rather than in prose:

  * every path is listed explicitly — never `git add .` or `-A`;
  * a deny-list is checked BEFORE staging, so a forbidden path aborts the run;
  * the staged set is verified against the intended set after staging;
  * a secret scan runs over the staged diff;
  * the commit is local only — no push is attempted.

Run with `--dry-run` first to see exactly what would be staged.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

# Everything that belongs to the V3.2 freeze. Written out by hand so a new
# untracked file cannot slip in just because it exists.
TRACK = {
    # rules and freeze records
    "skills/jc-football-ev/SKILL.md",
    "skills/jc-football-ev/FREEZE_2026-11-28.md",
    # V3.2 research scripts
    "skills/jc-football-ev/scripts/sporttery_v32_artifacts.py",
    "skills/jc-football-ev/scripts/sporttery_v32_attrition.py",
    "skills/jc-football-ev/scripts/sporttery_v32_compare.py",
    "skills/jc-football-ev/scripts/sporttery_v32_crosscheck.py",
    "skills/jc-football-ev/scripts/sporttery_v32_extend_results.py",
    "skills/jc-football-ev/scripts/sporttery_v32_forecast_drift.py",
    "skills/jc-football-ev/scripts/sporttery_v32_freeze.py",
    "skills/jc-football-ev/scripts/sporttery_v32_identity_error.py",
    "skills/jc-football-ev/scripts/sporttery_v32_identity_namefirst.py",
    "skills/jc-football-ev/scripts/sporttery_v32_identity_pricefree.py",
    "skills/jc-football-ev/scripts/sporttery_v32_identity_recent.py",
    "skills/jc-football-ev/scripts/sporttery_v32_ledger.py",
    "skills/jc-football-ev/scripts/sporttery_v32_openfootball.py",
    "skills/jc-football-ev/scripts/sporttery_v32_pit_guarded.py",
    "skills/jc-football-ev/scripts/sporttery_v32_power.py",
    "skills/jc-football-ev/scripts/sporttery_v32_prob_paths.py",
    "skills/jc-football-ev/scripts/sporttery_v32_recent.py",
    "skills/jc-football-ev/scripts/sporttery_v32_repaired.py",
    "skills/jc-football-ev/scripts/sporttery_v32_reports.py",
    "skills/jc-football-ev/scripts/sporttery_v32_ticket_test.py",
    "skills/jc-football-ev/scripts/sporttery_v32_temporal.py",
    "skills/jc-football-ev/scripts/sporttery_v32_union.py",
    "skills/jc-football-ev/scripts/sporttery_v32_verify_map.py",
    # daily-use tool
    "skills/jc-football-ev/scripts/sporttery_archive_posters.py",
    # tests
    "skills/jc-football-ev/tests/test_sporttery_v32.py",
}

DENY_PATTERNS = [
    r"(^|/)\.env($|\.)",
    r"\.key$", r"\.pem$", r"\.p12$", r"\.pfx$",
    r"service\.json$", r"credentials\.json$", r"secrets\.json$",
    r"(^|/)reports/",
    r"(^|/)data/",
    r"\.sqlite3?$",
    r"\.csv$",
    r"\.jsonl$",
    r"\.jpg$", r"\.png$", r"\.pdf$",
]

SECRET_PATTERNS = [
    r"sk-(amr|win|or)-[A-Za-z0-9]",
    r"BEGIN [A-Z ]*PRIVATE KEY",
    r"password\s*[:=]\s*['\"][^'\"]{6,}",
    r"x-apisports-key\s*[:=]\s*['\"][A-Za-z0-9]",
]


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message", default=(
        "Sporttery: freeze V3.2 data quality and statistical corrections"))
    parser.add_argument("--tag", default="sporttery-v3.2-research-20261128")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[3]

    # ---- 1. deny-list check before anything is staged --------------------
    denied = []
    for path in TRACK:
        for pattern in DENY_PATTERNS:
            if re.search(pattern, path):
                denied.append((path, pattern))
    if denied:
        print("REFUSING: forbidden path in the staging list")
        for path, pattern in denied:
            print(f"  {path}  matches {pattern}")
        return 2

    missing = [p for p in TRACK if not (root / p).exists()]
    if missing:
        print("REFUSING: listed files do not exist")
        for path in missing:
            print(f"  {path}")
        return 2

    # ---- 2. tag must not already point somewhere else --------------------
    existing_tag = run(["git", "rev-parse", "-q", "--verify",
                        f"refs/tags/{args.tag}"], cwd=root)
    if existing_tag.returncode == 0:
        print(f"REFUSING: tag {args.tag} already exists at "
              f"{existing_tag.stdout.strip()[:12]}")
        return 2

    # ---- 3. stage explicitly -------------------------------------------
    if args.dry_run:
        print(f"would stage {len(TRACK)} files:")
        for path in sorted(TRACK):
            print(f"  {path}")
        print("\nwould commit with message:")
        print(f"  {args.message}")
        print(f"\nwould tag: {args.tag}")
        return 0

    for path in sorted(TRACK):
        result = run(["git", "add", "--", path], cwd=root)
        if result.returncode != 0:
            print(f"FAILED to stage {path}: {result.stderr.strip()}")
            return 1

    staged = set(run(["git", "diff", "--cached", "--name-only"], cwd=root).stdout.split())
    unexpected = staged - TRACK
    not_staged = TRACK - staged
    if unexpected:
        print("REFUSING: unexpected files were staged")
        for path in sorted(unexpected):
            print(f"  {path}")
        return 2
    if not_staged:
        print("REFUSING: intended files were not staged")
        for path in sorted(not_staged):
            print(f"  {path}")
        return 2

    # ---- 4. secret scan over the staged diff ----------------------------
    diff = run(["git", "diff", "--cached"], cwd=root).stdout
    hits = []
    for line in diff.splitlines():
        if not line.startswith("+"):
            continue
        for pattern in SECRET_PATTERNS:
            if re.search(pattern, line):
                hits.append((pattern, line[:120]))
    if hits:
        print("REFUSING: possible secret in the staged diff")
        for pattern, line in hits:
            print(f"  [{pattern}] {line}")
        return 2

    # ---- 5. commit and tag ---------------------------------------------
    commit = run(["git", "commit", "-m", args.message], cwd=root)
    if commit.returncode != 0:
        print(commit.stdout.strip())
        print(commit.stderr.strip())
        return 1

    sha = run(["git", "rev-parse", "HEAD"], cwd=root).stdout.strip()
    tag = run(["git", "tag", args.tag], cwd=root)
    if tag.returncode != 0:
        print(f"commit succeeded but tagging failed: {tag.stderr.strip()}")
        return 1

    print(f"commit {sha}")
    print(f"tag    {args.tag}")
    print(commit.stdout.strip().splitlines()[0] if commit.stdout.strip() else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
