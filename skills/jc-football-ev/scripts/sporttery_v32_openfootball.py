#!/usr/bin/env python3
"""Ingest openfootball/football.json as a second, price-free results source.

Why this source: it publishes public-domain match schedules and scores with
explicit home/away team names, half-time scores and dates, needs no API key, and
covers 2025-26 and 2026-27 — which is exactly the window where the local
football-data copy stops (2026-05-31). It is used **only** to attach scores to
fixtures we already know were sold by Sporttery; it never expands the sample by
itself.

Licence: the repository declares the data public domain. Raw files are copied
verbatim into a local cache with a sha256 each, so any later dispute can be
checked against the byte-exact source rather than a re-fetch.

Deliberate limits:
  * only the leagues in `DIVISIONS` are ingested, matching the whitelist already
    used for identity;
  * a match without a full-time score is recorded as pending, never as 0-0;
  * the source's date is the local match date; no timezone shifting happens here
    because the identity step already handles the Beijing-day offset.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

RAW_BASE = "https://raw.githubusercontent.com/openfootball/football.json/master"

# openfootball file stem -> (division code used by the identity layer, label)
DIVISIONS = {
    "en.1": ("E0", "England 1"),
    "en.2": ("E1", "England 2"),
    "es.1": ("SP1", "Spain 1"),
    "de.1": ("D1", "Germany 1"),
    "de.2": ("D2", "Germany 2"),
    "it.1": ("I1", "Italy 1"),
    "it.2": ("I2", "Italy 2"),
    "fr.1": ("F1", "France 1"),
    "fr.2": ("F2", "France 2"),
    "nl.1": ("N1", "Netherlands 1"),
    "pt.1": ("P1", "Portugal 1"),
    "be.1": ("B1", "Belgium 1"),
    "tr.1": ("T1", "Turkey 1"),
    "gr.1": ("G1", "Greece 1"),
    "sco.1": ("SC0", "Scotland 1"),
}

SEASONS = ("2025-26", "2026-27")

SCHEMA = """
CREATE TABLE IF NOT EXISTS openfootball_matches (
    match_key TEXT PRIMARY KEY,      -- season|division|date|home|away
    season TEXT NOT NULL,
    division TEXT NOT NULL,
    date TEXT NOT NULL,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    home_goals INTEGER,
    away_goals INTEGER,
    home_goals_ht INTEGER,
    away_goals_ht INTEGER,
    result TEXT,
    source_file TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ofb_lookup ON openfootball_matches(division, date);
"""


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "jc-football-ev/research"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def result_of(home: int, away: int) -> str:
    return "H" if home > away else "A" if home < away else "D"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default="reports/research/v3.2_data_quality/openfootball/raw")
    parser.add_argument("--db", default="reports/research/v3.2_data_quality/openfootball.sqlite3")
    parser.add_argument("--report", default="reports/research/v3.2_data_quality/openfootball_coverage.json")
    args = parser.parse_args(argv)

    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(args.db)
    connection.executescript(SCHEMA)

    coverage = []
    totals = Counter()
    now = datetime.now(timezone.utc).isoformat()

    for season in SEASONS:
        for stem, (division, label) in DIVISIONS.items():
            url = f"{RAW_BASE}/{season}/{stem}.json"
            # one retry: a transient SSL EOF cost us the whole F1 2025-26 season
            payload = None
            last_error = None
            for attempt in range(2):
                try:
                    payload = fetch(url)
                    break
                except Exception as exc:
                    last_error = exc
            if payload is None:
                coverage.append({"season": season, "stem": stem, "division": division,
                                 "error": f"{type(last_error).__name__}: {last_error}",
                                 "attempts": 2})
                continue
            digest = hashlib.sha256(payload).hexdigest()
            (cache / f"{season}_{stem}.json").write_bytes(payload)
            try:
                document = json.loads(payload)
            except json.JSONDecodeError:
                coverage.append({"season": season, "stem": stem, "division": division,
                                 "error": "not_json"})
                continue

            matches = document.get("matches") or []
            scored = pending = inserted = 0
            for match in matches:
                date = match.get("date")
                home = (match.get("team1") or match.get("home") or "").strip()
                away = (match.get("team2") or match.get("away") or "").strip()
                if not date or not home or not away:
                    continue
                score = match.get("score") or {}
                # openfootball uses two shapes: {"ft":[..],"ht":[..]} and a bare
                # [home, away] list for matches without a half-time score.
                if isinstance(score, dict):
                    ft = score.get("ft")
                    ht = score.get("ht")
                elif isinstance(score, list) and len(score) == 2:
                    ft, ht = score, None
                else:
                    ft, ht = None, None
                home_goals = away_goals = None
                home_ht = away_ht = None
                if isinstance(ft, list) and len(ft) == 2 and all(isinstance(x, int) for x in ft):
                    home_goals, away_goals = ft
                    scored += 1
                else:
                    pending += 1
                if isinstance(ht, list) and len(ht) == 2 and all(isinstance(x, int) for x in ht):
                    home_ht, away_ht = ht
                key = f"{season}|{division}|{date}|{home}|{away}"
                connection.execute(
                    "INSERT OR REPLACE INTO openfootball_matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, season, division, date, home, away,
                     home_goals, away_goals, home_ht, away_ht,
                     result_of(home_goals, away_goals) if home_goals is not None else None,
                     f"{season}/{stem}.json", digest, now),
                )
                inserted += 1

            totals["matches"] += inserted
            totals["scored"] += scored
            totals["pending"] += pending
            def has_score(match) -> bool:
                score = match.get("score")
                if isinstance(score, dict):
                    return bool(score.get("ft"))
                return isinstance(score, list) and len(score) == 2

            dated = sorted(m["date"] for m in matches if has_score(m) and m.get("date"))
            coverage.append({
                "season": season, "stem": stem, "division": division, "label": label,
                "matches_in_file": len(matches), "ingested": inserted,
                "scored": scored, "pending": pending,
                "scored_first": dated[0] if dated else None,
                "scored_last": dated[-1] if dated else None,
                "sha256": digest,
            })
            print(f"  {season}/{stem:<6} {division:<4} ingested={inserted:<4} "
                  f"scored={scored:<4} pending={pending:<4} "
                  f"{dated[0] if dated else '-'} .. {dated[-1] if dated else '-'}")

    connection.commit()
    connection.close()

    report = {
        "generated_at": now,
        "source": RAW_BASE,
        "licence_note": "openfootball/football.json declares its data public domain; raw bytes cached with sha256",
        "totals": dict(totals),
        "files": coverage,
        "scored_date_span": [
            min((c["scored_first"] for c in coverage if c.get("scored_first")), default=None),
            max((c["scored_last"] for c in coverage if c.get("scored_last")), default=None),
        ],
    }
    out = Path(args.report)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"totals": report["totals"], "span": report["scored_date_span"]},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
