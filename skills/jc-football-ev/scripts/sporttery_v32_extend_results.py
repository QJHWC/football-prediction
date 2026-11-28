#!/usr/bin/env python3
"""Extend the results window past 2026-05-31 into the 2026-27 season.

Why this exists: the V3.1 labelled sample stops at 2026-05-31 because the local
`research_v3` copy of football-data.co.uk ends with season 2526. The same publisher
already has 2627 files carrying results through 2026-11-25 — the window the review
asked about. This module fetches those files, caches them byte-exact with sha256,
and builds them into a **separate** table so the existing database is not touched.

Licence status, recorded honestly:
  * football-data.co.uk publishes no terms-of-use page; four candidate URLs 404.
    `notes.txt` describes columns only and contains no licence statement.
  * Therefore these files are used for **local, non-redistributed analysis only**,
    which is the same footing the existing `research_v3` copy already stands on.
    They are never re-published, never bundled into the skill, and never sent to a
    third party.
  * Where an explicit public-domain alternative exists (openfootball) it is
    ingested separately and cross-checked, so a dispute about one source does not
    silently change the sample.

Only the divisions in DIVISIONS are fetched, and only pre-existing fields are
used: date, teams, full-time and half-time goals. No odds column from this source
is used as a feature — it is a results source.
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

BASE = "https://www.football-data.co.uk/mmz4281"

DIVISIONS = {
    "E0": "E0", "E1": "E1", "E2": "E2", "E3": "E3",
    "D1": "D1", "D2": "D2", "SP1": "SP1", "SP2": "SP2",
    "I1": "I1", "I2": "I2", "F1": "F1", "F2": "F2",
    "N1": "N1", "P1": "P1", "B1": "B1", "T1": "T1",
    "G1": "G1", "SC0": "SC0", "SC1": "SC1",
}

SEASONS = ("2627",)

SCHEMA = """
CREATE TABLE IF NOT EXISTS extended_results (
    match_key TEXT PRIMARY KEY,      -- division|date|home|away
    season TEXT NOT NULL,
    division TEXT NOT NULL,
    date TEXT NOT NULL,
    kickoff TEXT,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    home_goals INTEGER,
    away_goals INTEGER,
    home_goals_ht INTEGER,
    away_goals_ht INTEGER,
    result TEXT,
    result_ht TEXT,
    source_file TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ext_lookup ON extended_results(division, date);
"""


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "jc-football-ev/research"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def iso_date(value: str):
    """football-data writes dd/mm/yyyy (and dd/mm/yy in older files)."""
    parts = (value or "").strip().split("/")
    if len(parts) != 3:
        return None
    day, month, year = parts
    if len(year) == 2:
        year = ("20" + year) if int(year) < 70 else ("19" + year)
    try:
        return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    except ValueError:
        return None


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def result_of(home, away):
    if home is None or away is None:
        return None
    return "H" if home > away else "A" if home < away else "D"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default="reports/research/v3.2_data_quality/football_data_2627/raw")
    parser.add_argument("--db", default="reports/research/v3.2_data_quality/extended_results.sqlite3")
    parser.add_argument("--report", default="reports/research/v3.2_data_quality/extended_results_coverage.json")
    args = parser.parse_args(argv)

    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(args.db)
    connection.executescript(SCHEMA)

    now = datetime.now(timezone.utc).isoformat()
    coverage = []
    totals = Counter()

    for season in SEASONS:
        for division in DIVISIONS:
            url = f"{BASE}/{season}/{division}.csv"
            try:
                payload = fetch(url)
            except Exception as exc:
                coverage.append({"season": season, "division": division,
                                 "error": f"{type(exc).__name__}: {exc}"})
                continue
            digest = hashlib.sha256(payload).hexdigest()
            (cache / f"{season}_{division}.csv").write_bytes(payload)

            text = payload.decode("utf-8", "replace").replace("\r\n", "\n")
            lines = [line for line in text.split("\n") if line.strip()]
            if not lines:
                continue
            header = [c.strip() for c in lines[0].split(",")]
            index = {name: i for i, name in enumerate(header)}
            needed = ("Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG")
            if any(name not in index for name in needed):
                coverage.append({"season": season, "division": division,
                                 "error": f"missing columns: {[n for n in needed if n not in index]}"})
                continue

            ingested = scored = 0
            dates = []
            for line in lines[1:]:
                cells = line.split(",")
                if len(cells) < len(header):
                    cells += [""] * (len(header) - len(cells))
                day = iso_date(cells[index["Date"]])
                home = cells[index["HomeTeam"]].strip()
                away = cells[index["AwayTeam"]].strip()
                if not day or not home or not away:
                    continue
                home_goals = to_int(cells[index["FTHG"]])
                away_goals = to_int(cells[index["FTAG"]])
                home_ht = to_int(cells[index["HTHG"]]) if "HTHG" in index else None
                away_ht = to_int(cells[index["HTAG"]]) if "HTAG" in index else None
                kickoff = cells[index["Time"]].strip() if "Time" in index else None
                key = f"{division}|{day}|{home}|{away}"
                connection.execute(
                    "INSERT OR REPLACE INTO extended_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, season, division, day, kickoff, home, away,
                     home_goals, away_goals, home_ht, away_ht,
                     result_of(home_goals, away_goals), result_of(home_ht, away_ht),
                     f"{season}/{division}.csv", digest, now),
                )
                ingested += 1
                if home_goals is not None and away_goals is not None:
                    scored += 1
                    dates.append(day)

            totals["rows"] += ingested
            totals["scored"] += scored
            coverage.append({
                "season": season, "division": division,
                "rows": ingested, "scored": scored,
                "first": min(dates) if dates else None,
                "last": max(dates) if dates else None,
                "sha256": digest,
            })
            print(f"  {season}/{division:<4} rows={ingested:<4} scored={scored:<4} "
                  f"{min(dates) if dates else '-'} .. {max(dates) if dates else '-'}")

    connection.commit()
    connection.close()

    scored_dates = [c["last"] for c in coverage if c.get("last")]
    report = {
        "generated_at": now,
        "source": f"{BASE}/<season>/<division>.csv",
        "licence_status": ("no terms-of-use page found (four candidate URLs 404); "
                           "used for local non-redistributed analysis only, on the same "
                           "footing as the pre-existing research_v3 copy"),
        "usage": "results only (date, teams, FT/HT goals); no odds column used as a feature",
        "totals": dict(totals),
        "files": coverage,
        "latest_scored_date": max(scored_dates) if scored_dates else None,
    }
    out = Path(args.report)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"totals": report["totals"],
                      "latest_scored_date": report["latest_scored_date"]},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
