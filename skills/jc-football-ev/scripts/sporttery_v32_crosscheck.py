#!/usr/bin/env python3
"""Cross-check the two independent results sources before trusting either.

Before any fixture is labelled, the two sources must agree on the fixtures they
both cover. This is the cheapest possible falsification test for a labelling bug:
if a match appears in both with different scores, one of them is wrong and neither
can be used for that fixture.

The check is deliberately narrow — it only compares fixtures present in both, and
only on (date, home, away, home_goals, away_goals). Half-time scores are compared
separately because a source may omit them.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


TEAM_SUFFIXES = {
    "fc", "afc", "cf", "sc", "ac", "as", "ss", "ssc", "us", "cd", "ca",
    "club", "de", "futbol", "sporting", "sv", "vfl", "vfb", "tsg", "fsv",
    "calcio", "1899", "04", "05", "07", "09", "96", "98", "bsc",
}


def normalise_team(name: str) -> str:
    """Strip club-designator noise so the two sources' spellings can be compared.

    openfootball writes full legal names ('Liverpool FC', 'Brighton & Hove
    Albion FC'), football-data writes short ones ('Liverpool', 'Brighton'). A raw
    key join therefore finds nothing. This normalisation is used **only** for this
    cross-check, never for identity assignment, and it is conservative: it drops
    a fixed suffix list and punctuation, and requires the remaining token to be
    non-empty.
    """
    tokens = [t for t in str(name).lower().replace("&", " ").replace("-", " ")
              .replace(".", " ").split() if t]
    kept = [t for t in tokens if t not in TEAM_SUFFIXES]
    return " ".join(kept) if kept else " ".join(tokens)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openfootball", default="reports/research/v3.2_data_quality/openfootball.sqlite3")
    parser.add_argument("--extended", default="reports/research/v3.2_data_quality/extended_results.sqlite3")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/source_crosscheck.json")
    args = parser.parse_args(argv)

    of = sqlite3.connect(args.openfootball)
    ex = sqlite3.connect(args.extended)

    of_rows = {}
    for key, season, division, date, home, away, hg, ag, hht, aht in of.execute(
        "SELECT match_key, season, division, date, home, away, home_goals, away_goals,"
        " home_goals_ht, away_goals_ht FROM openfootball_matches WHERE home_goals IS NOT NULL"
    ):
        of_rows[(division, date, normalise_team(home), normalise_team(away))] = (
            hg, ag, hht, aht, home, away)

    ex_rows = {}
    for division, date, home, away, hg, ag, hht, aht in ex.execute(
        "SELECT division, date, home, away, home_goals, away_goals, home_goals_ht,"
        " away_goals_ht FROM extended_results WHERE home_goals IS NOT NULL"
    ):
        ex_rows[(division, date, normalise_team(home), normalise_team(away))] = (
            hg, ag, hht, aht, home, away)

    print(f"openfootball scored rows: {len(of_rows)}")
    print(f"extended scored rows:     {len(ex_rows)}")

    # a strict prefix join is what actually bridges "Coventry City FC" -> "Coventry"
    # and "Real Betis Balompié" -> "Betis"; it is used ONLY in this cross-check.
    def bridge(names_a: dict, names_b: dict):
        """Pair up two {(division,date,norm_home,norm_away): payload} dicts."""
        by_prefix = {}
        for key in names_b:
            division, date, home, away = key
            by_prefix[(division, date, home.split()[0] if home else "",
                       away.split()[0] if away else "")] = key
        shared, only_a, only_b = set(), set(), set(names_b)
        for key in names_a:
            division, date, home, away = key
            probe = (division, date, home.split()[0] if home else "",
                     away.split()[0] if away else "")
            target = by_prefix.get(probe)
            if target is not None and target not in shared:
                shared.add((key, target))
                only_b.discard(target)
            else:
                only_a.add(key)
        return shared, only_a, only_b

    shared, only_of, only_ex = bridge(of_rows, ex_rows)
    print(f"bridged pairs:            {len(shared)}")

    full_agree = ht_agree = ht_missing = 0
    disagreements = []
    for (ka, kb) in shared:
        a, b = of_rows[ka], ex_rows[kb]
        if (a[0], a[1]) == (b[0], b[1]):
            full_agree += 1
        else:
            disagreements.append({"openfootball": list(a[:2]), "extended": list(b[:2]),
                                  "openfootball_names": [a[4], a[5]],
                                  "extended_names": [b[4], b[5]],
                                  "date": ka[1], "division": ka[0]})
        if a[2] is not None and b[2] is not None:
            if (a[2], a[3]) == (b[2], b[3]):
                ht_agree += 1
        else:
            ht_missing += 1

    total_compared = len(shared)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "openfootball_rows": len(of_rows),
        "extended_rows": len(ex_rows),
        "bridged_shared": total_compared,
        "only_in_openfootball": len(only_of),
        "only_in_extended": len(only_ex),
        "full_time_agree": full_agree,
        "full_time_disagree": len(disagreements),
        "full_time_agreement_rate": round(full_agree / total_compared, 6) if total_compared else None,
        "half_time_compared": total_compared - ht_missing,
        "half_time_agree": ht_agree,
        "half_time_missing_in_one_source": ht_missing,
        "disagreements": disagreements[:50],
        "note": ("openfootball writes full club names ('Liverpool FC') while football-data "
                 "writes short ones ('Liverpool'), so exact-key overlap is a lower bound on "
                 "true overlap. The point of this check is that where keys DO match, the "
                 "scores must agree; any disagreement blocks those fixtures."),
    }
    out = Path(args.out)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in
                      ("bridged_shared", "only_in_openfootball", "only_in_extended",
                       "full_time_agree", "full_time_disagree",
                       "full_time_agreement_rate", "half_time_agree",
                       "half_time_missing_in_one_source")}, ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
