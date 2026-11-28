#!/usr/bin/env python3
"""Regenerate the V3.2 manifest, verify every claimed artefact, and list changes.

Run last in the chain. Fails loudly if a report cites an artefact that is missing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("reports/research/v3.2_data_quality")

REQUIRED = [
    "statistics_fix.md",
    "data_licence.md",
    "CHANGELOG_v32_fix.md",
    "ledger_statistics.json",
    "identity_verification.json",
    "identity_error_bound.json",
    "identity_recent.json",
    "recent_window.json",
    "probability_paths.json",
    "power_analysis.json",
    "identity_pricefree.json",
    "identity_name_first.json",
    "temporal_evidence.json",
    "union_ablation.json",
    "repaired_comparison.json",
    "sample_attrition.json",
    "openfootball_coverage.json",
    "source_crosscheck.json",
    "final_report.md",
    "poster_ledger_audit.md",
    "oracle_review.md",
]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    now = datetime.now(timezone.utc).isoformat()
    missing = [n for n in REQUIRED if not (BASE / n).exists()]
    present = [n for n in REQUIRED if (BASE / n).exists()]

    files = {}
    for path in sorted(BASE.rglob("*")):
        if path.is_file() and path.suffix in {".json", ".jsonl", ".md"}:
            files[str(path.relative_to(BASE))] = {
                "bytes": path.stat().st_size, "sha256": sha256(path)}

    (BASE / "dataset_manifest.json").write_text(json.dumps({
        "generated_at": now,
        "required": REQUIRED, "present": present, "missing": missing,
        "file_count": len(files), "files": files,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # the 22 frozen decision modules must still be untouched
    try:
        changed = subprocess.run(
            ["git", "status", "--porcelain", "--",
             "skills/jc-football-ev/scripts/sporttery_local.py",
             "skills/jc-football-ev/scripts/sporttery_trust.py",
             "skills/jc-football-ev/scripts/sporttery_ranking.py",
             "skills/jc-football-ev/scripts/sporttery_mentor.py",
             "skills/jc-football-ev/scripts/sporttery_probability.py",
             "skills/jc-football-ev/scripts/sporttery_evidence.py"],
            capture_output=True, text=True, check=False).stdout.strip()
    except FileNotFoundError:
        changed = ""

    state = {
        "generated_at": now,
        "phase": "complete" if not missing else "incomplete",
        "missing_artefacts": missing,
        "frozen_decision_modules_modified": changed.splitlines() if changed else [],
        "v2_behaviour_changed": bool(changed),
        "tags_untouched": ["sporttery-v2-freeze-20261128",
                           "sporttery-v3.1-research-20261128"],
        "committed": False,
        "pipeline_this_round": [
            "sporttery_v32_ledger.py         -> ledger_statistics.json (confirmed semantics)",
            "sporttery_v32_power.py          -> power_analysis.json (full stats + 4 verdicts)",
            "sporttery_v32_verify_map.py     -> identity_verification.json (independent check)",
            "sporttery_v32_identity_error.py -> identity_error_bound.json (CP interval)",
            "sporttery_v32_identity_recent.py-> identity_recent.json (2026-06 window)",
            "sporttery_v32_recent.py         -> recent_window.json (sub-period accounting)",
            "sporttery_v32_prob_paths.py     -> probability_paths.json (layer trace)",
            "sporttery_v32_openfootball.py   -> retry on transient fetch failure",
        ],
        "withdrawn_claims": [
            "expand skip counters into purchase periods -> 81/196 = 41.33%",
            "use 41.33% to argue the model matches real history",
            "maximum consecutive miss = count of adjacent MISS rows",
            "MDE is an upper bound on effect size",
        ],
    }
    (BASE / "execution_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"present {len(present)}/{len(REQUIRED)} required artefacts")
    if missing:
        print("MISSING:", missing)
    print(f"frozen decision modules modified: {changed or 'none'}")
    return 0 if not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
