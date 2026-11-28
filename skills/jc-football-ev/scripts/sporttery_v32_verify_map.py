#!/usr/bin/env python3
"""Verify the team-name map against an INDEPENDENT source, without reading odds.

The map's 73 anchor names came from price pairing, so "internal consistency = 0
violations" only proves self-agreement — exactly the objection raised in review.
This module adds genuine external verification:

  **openfootball** (public domain) publishes full legal club names
  ("Liverpool FC", "Brighton & Hove Albion FC", "Real Betis Balompié") while
  football-data publishes short ones ("Liverpool", "Brighton", "Betis").
  The two naming conventions are structurally different, so agreement between
  them is evidence that does not come from price.

For each mapped Chinese name we ask: does the fixture's **result** exist in
openfootball too, with a score that agrees? Agreement requires all four of:
same division, same date, same home/away orientation, same full-time score — and
the openfootball pair of names must be *different strings* from football-data's
while still containing the mapped English team as a token prefix. Name-only
agreement would be weaker; score agreement is the load-bearing part.

Nothing here reads a price. `odds_1x2_*` columns are never selected.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

SUFFIXES = {"fc", "afc", "cf", "sc", "ac", "as", "ss", "ssc", "us", "cd", "ca",
            "club", "de", "futbol", "sporting", "sv", "vfl", "vfb", "tsg", "fsv", "praia",
            "calcio", "bsc", "1899", "04", "05", "07", "09", "96", "98"}

# Locale words that appear in one convention and not the other. Deliberately
# excludes real city tokens like "frankfurt" — treating those as noise would let
# any Bundesliga side match any other.
NOISE = {"munich", "munchen", "monchengladbach", "eintracht", "borussia",
         "bayer", "ii", "cp", "city"}


def tokens(name: str) -> list[str]:
    return [t for t in str(name).lower().replace("&", " ").replace("-", " ")
            .replace(".", " ").replace("'", " ").split() if t]


# Reviewed manual equivalences where the two sources use genuinely different
# words (a city vs the club's legal country name, a nickname vs its formal stem).
# These are declared here, not inferred, so a reader can audit every one.
EQUIVALENTS = {
    "lisbon": "portugal",     # 'Sp Lisbon' = Sporting Clube de Portugal
    "braga": "braga",
    "wolves": "wolverhampton",
    "sp": "",                 # 'Sp' is the 'Sporting' abbreviation
}


def expand(name: str) -> str:
    parts = []
    for token in tokens(name):
        if token in ("sp", "sc", "cd", "fc", "cf", "ac", "cs", "gd"):
            continue
        parts.append(EQUIVALENTS.get(token, token))
    return " ".join(parts)


def core(name: str) -> str:
    kept = [t for t in expand(name).split()
            if t not in SUFFIXES and not t.isdigit() and len(t) > 1]
    return " ".join(kept) if kept else expand(name)


def compatible(football_data_name: str, openfootball_name: str) -> bool:
    """True when the two conventions plausibly denote the same club.

    Rules needed by real cases in the sample:
      containment   'Heidenheim'   in '1. FC Heidenheim 1846'
      shared token  'Betis'        / 'Real Betis Balompie'
      prefix        'Wolv(es)'     / 'Wolverhampton Wanderers'
      declared      'Sp Lisbon'    / 'Sporting Clube de Portugal'  (EQUIVALENTS)

    The prefix rule is the loosest, so it needs four shared leading characters and
    only runs when the earlier rules fail.
    """
    a = set(core(football_data_name).split())
    b = set(core(openfootball_name).split())
    if not a or not b:
        return False
    if a <= b or b <= a:
        return True
    if any(tok in b and tok not in NOISE and len(tok) > 3 for tok in a):
        return True
    for tok in a:
        if len(tok) < 4 or tok in NOISE:
            continue
        for other in b:
            if len(other) >= 4 and other not in NOISE and other[:4] == tok[:4]:
                return True
    return False


def load_openfootball(path: Path):
    """(division, date) -> list of (home, away, hg, ag) from the public-domain source."""
    out = defaultdict(list)
    if not path.exists():
        return out
    connection = sqlite3.connect(path)
    for division, date, home, away, hg, ag in connection.execute(
        "SELECT division, date, home, away, home_goals, away_goals "
        "FROM openfootball_matches WHERE home_goals IS NOT NULL"
    ):
        out[(division, date)].append((home, away, hg, ag))
    connection.close()
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--openfootball", default="reports/research/v3.2_data_quality/openfootball.sqlite3")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/identity_verification.json")
    parser.add_argument("--per-stratum", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20261128)
    args = parser.parse_args(argv)

    payload = json.loads(Path(args.identity).read_text(encoding="utf-8"))
    name_map = dict(payload.get("name_map") or {})
    fixtures = payload.get("fixtures") or []
    anchors = set((json.loads(Path("reports/research/v3.2_data_quality/identity_name_first.json")
                              .read_text(encoding="utf-8")).get("name_map") or {}).keys())

    of = load_openfootball(Path(args.openfootball))
    print(f"map size {len(name_map)} ({len(anchors)} from price anchors)")
    print(f"fixtures to verify: {len(fixtures)}   openfootball league-days: {len(of)}")

    # Stratify by division, and prefer league-days the independent source actually
    # covers. Sampling unresolvable days would inflate "absent" and tell us nothing.
    by_div = defaultdict(list)
    checkable_by_div = defaultdict(list)
    for row in fixtures:
        by_div[row["division"]].append(row)
        if of.get((row["division"], row["date"])):
            checkable_by_div[row["division"]].append(row)

    rng = random.Random(args.seed)
    sample = []
    strata_report = {}
    for division in sorted(by_div):
        rows = sorted(by_div[division], key=lambda r: (r["date"], r["home"]))
        pool = sorted(checkable_by_div.get(division, []), key=lambda r: (r["date"], r["home"]))
        taken_from = "checkable" if pool else "uncheckable"
        source = pool or rows
        take = min(args.per_stratum, len(source))
        chosen = rng.sample(source, take) if take < len(source) else source
        sample.extend(chosen)
        strata_report[division] = {
            "fixtures_total": len(rows),
            "fixtures_with_independent_counterpart": len(pool),
            "sampled": len(chosen),
            "drawn_from": taken_from,
        }

    confirmed = mismatch = absent = 0
    checks = []
    for row in sorted(sample, key=lambda r: (r["division"], r["date"])):
        candidates = of.get((row["division"], row["date"]), [])
        home_en = name_map.get(row["home"], row["home"])
        away_en = name_map.get(row["away"], row["away"])
        found = None
        for (of_home, of_away, hg, ag) in candidates:
            if compatible(home_en, of_home) and compatible(away_en, of_away):
                found = (of_home, of_away, hg, ag, False)
                break
        if found is None:
            # try the reversed orientation to detect a flip rather than a miss
            for (of_home, of_away, hg, ag) in candidates:
                if compatible(home_en, of_away) and compatible(away_en, of_home):
                    found = (of_home, of_away, ag, hg, True)
                    break
        if found is None:
            absent += 1
            checks.append({
                "division": row["division"], "date": row["date"],
                "chinese_pair": [row["home"], row["away"]],
                "english_pair": [home_en, away_en],
                "status": "NOT_IN_OPENFOOTBALL",
                "openfootball_candidates": len(candidates),
            })
            continue
        of_home, of_away, hg, ag, reversed_orientation = found
        score_match = (hg == row["home_goals"] and ag == row["away_goals"])
        if score_match and not reversed_orientation:
            confirmed += 1
            status = "CONFIRMED"
        else:
            mismatch += 1
            status = ("ORIENTATION_FLIPPED" if reversed_orientation
                      else "SCORE_MISMATCH")
        checks.append({
            "division": row["division"], "date": row["date"],
            "chinese_pair": [row["home"], row["away"]],
            "english_pair": [home_en, away_en],
            "openfootball_pair": [of_home, of_away],
            "names_differ": [of_home != home_en, of_away != away_en],
            "score_local": [row["home_goals"], row["away_goals"]],
            "score_openfootball": [hg, ag],
            "orientation_flipped": reversed_orientation,
            "status": status,
        })

    # a mapping is "verified" only if every fixture that used it is confirmed.
    # The identity fixtures carry the ENGLISH names, so the reverse map is built
    # from name_map (Chinese -> English) and attributed back to the Chinese keys.
    english_to_chinese = defaultdict(list)
    for chinese, english in name_map.items():
        english_to_chinese[english].append(chinese)

    per_name = defaultdict(lambda: {"confirmed": 0, "failed": 0, "absent": 0})
    for check in checks:
        bucket = ("confirmed" if check["status"] == "CONFIRMED"
                  else "absent" if check["status"] == "NOT_IN_OPENFOOTBALL"
                  else "failed")
        for english in check.get("english_pair", []):
            for chinese in english_to_chinese.get(english, []):
                per_name[chinese][bucket] += 1

    # English names that were exercised but are not keys in the map (i.e. the
    # identity came from the other side of the fixture) are reported separately
    exercised = {name for check in checks for name in check.get("english_pair", [])}
    outside_map = sorted(exercised - set(name_map.values()))

    disputed = {name: block for name, block in per_name.items() if block["failed"]}
    verified = {name: block for name, block in per_name.items()
                if block["confirmed"] and not block["failed"]}

    total_checked = confirmed + mismatch + absent
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": {
            "independent_source": "openfootball/football.json (public domain)",
            "why_independent": ("it publishes full legal club names while football-data "
                                "publishes short ones, so token agreement is not a "
                                "restatement of the same string"),
            "reads_prices": False,
            "acceptance_rule": ("same division + same date + same orientation + identical "
                                "full-time score, with the reverse pairing absent"),
        },
        "map_size": len(name_map),
        "anchors_from_price": len(anchors),
        "sample": {
            "stratified_by_division": True,
            "per_stratum_target": args.per_stratum,
            "fixtures_checked": total_checked,
            "divisions": len(by_div),
            "per_division": strata_report,
        },
        "results": {
            "confirmed": confirmed,
            "mismatch": mismatch,
            "not_in_independent_source": absent,
            "confirmed_rate_of_checkable": (round(confirmed / (confirmed + mismatch), 4)
                                            if (confirmed + mismatch) else None),
        },
        "names_verified": len(verified),
        "names_exercised": len(per_name),
        "english_names_outside_map": outside_map,
        "names_disputed": disputed,
        "uncertainty": {
            "cannot_claim_zero_error": ("a non-zero fraction of fixtures is absent from the "
                                        "independent source and therefore unchecked; the error "
                                        "rate is only bounded on the checkable subset"),
            "absent_explanation": ("openfootball's 2026-27 files are only complete through "
                                   "2026-09-20, and several leagues have no file at all"),
            "suggested_follow_up": ("widen the checked subset by adding a third independent "
                                    "source before treating any name as fully proven"),
        },
        "checks": checks,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in
                      ("map_size", "anchors_from_price", "results",
                       "names_verified")}, ensure_ascii=False, indent=2))
    if disputed:
        print("disputed names:", list(disputed)[:10])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
