"""V3 club-league data layer (football-data.co.uk free historical CSVs).

Why this exists: the international-only dataset cannot train a half-time /
full-time (BQC) model, and it has almost no pre-match club odds.  football-data
CSVs carry half-time scores, full-time scores, closing 1X2 prices and closing
totals / Asian lines for 11 European divisions over 15 seasons, all published
before kick-off.

Leakage rules applied here:

* Only pre-match fields are stored as model inputs.  Every statistic in this
  file is match-level and therefore only usable as a *lagged* feature for later
  matches; the feature layer enforces the as-of boundary.
* Odds columns are closing prices (recorded pre-kick-off).  They are used as a
  market-probability baseline, never as an input feature of an independent
  model, and never as a settlement source.
* Half-time scores are a genuine pre-match-unknown label used only for training
  the half-time model; they never enter a feature.

The module writes no business ledger, contacts no Sporttery endpoint, and is
offline reproducible once the raw files are present.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "skills" / "jc-football-ev" / "data" / "research_v3"
RAW_CLUB_DIR = DATA_DIR / "raw" / "club"
DB_PATH = DATA_DIR / "international.db"
STATUS_PATH = DATA_DIR / "raw" / "club_fetch_status.jsonl"

DIVISIONS = {
    "E0": ("England", 1), "E1": ("England", 2),
    "D1": ("Germany", 1), "D2": ("Germany", 2),
    "SP1": ("Spain", 1), "SP2": ("Spain", 2),
    "I1": ("Italy", 1), "I2": ("Italy", 2),
    "F1": ("France", 1), "F2": ("France", 2),
    "N1": ("Netherlands", 1), "P1": ("Portugal", 1),
    "G1": ("Greece", 1), "T1": ("Turkey", 1), "B1": ("Belgium", 1),
    "SC0": ("Scotland", 1), "SC1": ("Scotland", 2),
}

CLUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS club_matches (
    match_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_file TEXT NOT NULL,
    season TEXT NOT NULL,
    season_start INTEGER NOT NULL,
    division TEXT NOT NULL,
    country TEXT NOT NULL,
    tier INTEGER NOT NULL,
    date TEXT NOT NULL,
    kickoff TEXT,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    home_goals INTEGER,
    away_goals INTEGER,
    result TEXT,
    home_goals_ht INTEGER,
    away_goals_ht INTEGER,
    result_ht TEXT,
    ht_available INTEGER NOT NULL,
    shots_home INTEGER, shots_away INTEGER,
    shots_on_target_home INTEGER, shots_on_target_away INTEGER,
    corners_home INTEGER, corners_away INTEGER,
    yellows_home INTEGER, yellows_away INTEGER,
    reds_home INTEGER, reds_away INTEGER,
    odds_1x2_home REAL, odds_1x2_draw REAL, odds_1x2_away REAL,
    odds_1x2_source TEXT,
    odds_avg_home REAL, odds_avg_draw REAL, odds_avg_away REAL,
    odds_max_home REAL, odds_max_draw REAL, odds_max_away REAL,
    odds_over25 REAL, odds_under25 REAL, odds_totals_source TEXT,
    asian_line REAL, odds_ah_home REAL, odds_ah_away REAL
);
CREATE INDEX IF NOT EXISTS club_date_idx ON club_matches(date);
CREATE INDEX IF NOT EXISTS club_season_idx ON club_matches(season_start);
CREATE INDEX IF NOT EXISTS club_home_idx ON club_matches(home);
CREATE INDEX IF NOT EXISTS club_away_idx ON club_matches(away);
CREATE TABLE IF NOT EXISTS club_sources (
    season TEXT NOT NULL,
    division TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    rows INTEGER NOT NULL,
    skipped INTEGER NOT NULL,
    issues TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (season, division)
);
"""

ODDS_COLUMNS = (
    ("PSH", "PSD", "PSA", "Pinnacle closing"),
    ("B365H", "B365D", "B365A", "Bet365 closing"),
    ("BFH", "BFD", "BFA", "Betfair closing"),
    ("WHH", "WHD", "WHA", "William Hill closing"),
)

TOTALS_COLUMNS = (
    ("P>2.5", "P<2.5", "Pinnacle totals 2.5"),
    ("B365>2.5", "B365<2.5", "Bet365 totals 2.5"),
    ("Avg>2.5", "Avg<2.5", "market average totals 2.5"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


ROW_DROPPING_ISSUES = frozenset({
    "unparsable_date", "row_without_teams", "missing_full_time_score",
    "negative_goals", "half_time_exceeds_full_time",
})
"""Issues that remove a match from the database entirely.

Everything else (missing totals odds, missing half-time score, a mismatched
result label) keeps the match and merely records an absent field, so counting it
as a skipped row would overstate the loss.
"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_rows(path: Path) -> list[dict]:
    """Read a football-data CSV that may be UTF-8-BOM or legacy cp1252."""
    payload = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = payload.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - unreachable for the shipped files
        raise ValueError("CLUB_FILE_UNDECODABLE:" + path.name)
    return list(csv.DictReader(text.splitlines()))


def _number(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        result = float(text)
    except ValueError:
        return None
    return result if result == result and abs(result) != float("inf") else None


def _integer(value):
    number = _number(value)
    if number is None:
        return None
    return int(number)


def _parse_day(value: str, season_start: int) -> str:
    """football-data dates are d/m/Y or d/m/y; a 2-digit year needs the season."""
    text = str(value).strip()
    parts = text.replace("-", "/").split("/")
    if len(parts) != 3:
        raise ValueError("CLUB_DATE_INVALID:" + text)
    day, month, year = (int(part) for part in parts)
    if year < 100:
        low, high = season_start, season_start + 1
        candidates = [2000 + year, 1900 + year]
        chosen = [c for c in candidates if c in (low, high)]
        if not chosen:
            raise ValueError("CLUB_DATE_OUT_OF_SEASON:" + text)
        year = chosen[0]
    return datetime(year, month, day).date().isoformat()


def _result(home_goals, away_goals):
    if home_goals is None or away_goals is None:
        return None
    if home_goals > away_goals:
        return "H"
    if home_goals < away_goals:
        return "A"
    return "D"


def _season_label(season: str) -> tuple[str, int]:
    """'2425' -> ('2024-25', 2024)."""
    if not season.isdigit() or len(season) != 4:
        raise ValueError("CLUB_SEASON_INVALID:" + season)
    start = 2000 + int(season[:2])
    end = int(season[2:])
    if start % 100 != end:
        start = 1900 + int(season[:2])
    else:
        start = 2000 + int(season[:2])
    start = 2000 + int(season[:2]) if int(season[:2]) <= 30 else 1900 + int(season[:2])
    return f"{start}-{str(start + 1)[-2:]}", start


def _pick_odds(row: dict, columns) -> tuple[float, float, float, str] | None:
    for home, draw, away, label in columns:
        values = (_number(row.get(home)), _number(row.get(draw)), _number(row.get(away)))
        if all(v is not None and v > 1.0 for v in values):
            return values[0], values[1], values[2], label
    return None


def _pick_totals(row: dict) -> tuple[float, float, str] | None:
    for over, under, label in TOTALS_COLUMNS:
        values = (_number(row.get(over)), _number(row.get(under)))
        if all(v is not None and v > 1.0 for v in values):
            return values[0], values[1], label
    return None


def _match_id(season: str, division: str, day: str, home: str, away: str) -> str:
    raw = "|".join(("club", season, division, day, home, away))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def parse_club_file(path: Path, season: str) -> tuple[list[dict], Counter]:
    """Parse one division-season CSV into typed rows plus a quality counter."""
    label, season_start = _season_label(season)
    division = path.stem.split("_")[-1]
    if division not in DIVISIONS:
        raise ValueError("CLUB_DIVISION_UNKNOWN:" + division)
    country, tier = DIVISIONS[division]
    rows, issues = [], Counter()
    for raw in _read_rows(path):
        if not raw.get("HomeTeam") or not raw.get("AwayTeam"):
            issues["row_without_teams"] += 1
            continue
        try:
            day = _parse_day(raw.get("Date", ""), season_start)
        except ValueError:
            issues["unparsable_date"] += 1
            continue
        home_goals = _integer(raw.get("FTHG"))
        away_goals = _integer(raw.get("FTAG"))
        if home_goals is None or away_goals is None:
            issues["missing_full_time_score"] += 1
            continue
        if home_goals < 0 or away_goals < 0:
            issues["negative_goals"] += 1
            continue
        home_ht = _integer(raw.get("HTHG"))
        away_ht = _integer(raw.get("HTAG"))
        ht_available = 1
        if home_ht is None or away_ht is None:
            home_ht, away_ht, ht_available = None, None, 0
            issues["missing_half_time_score"] += 1
        elif home_ht > home_goals or away_ht > away_goals:
            issues["half_time_exceeds_full_time"] += 1
            home_ht, away_ht, ht_available = None, None, 0
        published = _result(home_goals, away_goals)
        stated = str(raw.get("FTR", "")).strip()
        if stated and stated != published:
            issues["result_label_mismatch"] += 1
        one = _pick_odds(raw, ODDS_COLUMNS)
        if one is None:
            issues["missing_1x2_odds"] += 1
            odds_home = odds_draw = odds_away = None
            odds_source = None
        else:
            odds_home, odds_draw, odds_away, odds_source = one
        average = (_number(raw.get("AvgH")), _number(raw.get("AvgD")), _number(raw.get("AvgA")))
        if not all(v is not None and v > 1.0 for v in average):
            average = (None, None, None)
        maximum = (_number(raw.get("MaxH")), _number(raw.get("MaxD")), _number(raw.get("MaxA")))
        if not all(v is not None and v > 1.0 for v in maximum):
            maximum = (None, None, None)
        totals = _pick_totals(raw)
        if totals is None:
            over25 = under25 = None
            totals_source = None
            issues["missing_totals_odds"] += 1
        else:
            over25, under25, totals_source = totals
        line = _number(raw.get("AHh"))
        ah_home, ah_away = _number(raw.get("AvgAHH")), _number(raw.get("AvgAHA"))
        if line is None or ah_home is None or ah_away is None or ah_home <= 1.0 or ah_away <= 1.0:
            line = ah_home = ah_away = None
        rows.append({
            "match_id": _match_id(season, division, day, raw["HomeTeam"].strip(), raw["AwayTeam"].strip()),
            "source": "football_data_club",
            "source_file": path.name,
            "season": label,
            "season_start": season_start,
            "division": division,
            "country": country,
            "tier": tier,
            "date": day,
            "kickoff": str(raw.get("Time", "")).strip() or None,
            "home": raw["HomeTeam"].strip(),
            "away": raw["AwayTeam"].strip(),
            "home_goals": home_goals,
            "away_goals": away_goals,
            "result": published,
            "home_goals_ht": home_ht,
            "away_goals_ht": away_ht,
            "result_ht": _result(home_ht, away_ht) if ht_available else None,
            "ht_available": ht_available,
            "shots_home": _integer(raw.get("HS")), "shots_away": _integer(raw.get("AS")),
            "shots_on_target_home": _integer(raw.get("HST")),
            "shots_on_target_away": _integer(raw.get("AST")),
            "corners_home": _integer(raw.get("HC")), "corners_away": _integer(raw.get("AC")),
            "yellows_home": _integer(raw.get("HY")), "yellows_away": _integer(raw.get("AY")),
            "reds_home": _integer(raw.get("HR")), "reds_away": _integer(raw.get("AR")),
            "odds_1x2_home": odds_home, "odds_1x2_draw": odds_draw, "odds_1x2_away": odds_away,
            "odds_1x2_source": odds_source,
            "odds_avg_home": average[0], "odds_avg_draw": average[1], "odds_avg_away": average[2],
            "odds_max_home": maximum[0], "odds_max_draw": maximum[1], "odds_max_away": maximum[2],
            "odds_over25": over25, "odds_under25": under25, "odds_totals_source": totals_source,
            "asian_line": line, "odds_ah_home": ah_home, "odds_ah_away": ah_away,
        })
    return rows, issues


FIELDS = [
    "match_id", "source", "source_file", "season", "season_start", "division", "country",
    "tier", "date", "kickoff", "home", "away", "home_goals", "away_goals", "result",
    "home_goals_ht", "away_goals_ht", "result_ht", "ht_available",
    "shots_home", "shots_away", "shots_on_target_home", "shots_on_target_away",
    "corners_home", "corners_away", "yellows_home", "yellows_away", "reds_home", "reds_away",
    "odds_1x2_home", "odds_1x2_draw", "odds_1x2_away", "odds_1x2_source",
    "odds_avg_home", "odds_avg_draw", "odds_avg_away",
    "odds_max_home", "odds_max_draw", "odds_max_away",
    "odds_over25", "odds_under25", "odds_totals_source",
    "asian_line", "odds_ah_home", "odds_ah_away",
]

INSERT_SQL = ("INSERT OR REPLACE INTO club_matches ("
              + ",".join(FIELDS) + ") VALUES ("
              + ",".join("?" * len(FIELDS)) + ")")


def build_club_database(raw_dir: Path | None = None, db_path: Path | None = None) -> dict:
    """(Re)build only the club tables; the international tables are untouched."""
    raw_dir = Path(raw_dir or RAW_CLUB_DIR)
    db_path = Path(db_path or DB_PATH)
    if not raw_dir.exists():
        raise FileNotFoundError("club raw directory missing: " + str(raw_dir))
    files = {}
    for path in sorted(raw_dir.glob("*.csv")):
        stem = path.stem
        if "_" not in stem:
            continue
        season = stem.split("_")[0]
        if len(season) != 4 or not season.isdigit():
            continue
        files[(season, stem.split("_")[-1])] = path
    if not files:
        raise FileNotFoundError("no club CSV files found in " + str(raw_dir))
    rows, source_rows = [], []
    quality = Counter()
    for (season, division), path in sorted(files.items()):
        parsed, issues = parse_club_file(path, season)
        rows.extend(parsed)
        quality.update(issues)
        # ``skipped`` counts rows that produced no match at all; ``issues`` counts
        # every individual quality flag, including benign ones such as a season
        # that simply has no 2.5-goal market.  Lumping the two together would
        # report 240 "skipped" rows for a file that actually yielded 240 matches.
        skipped_rows = sum(count for name, count in issues.items()
                           if name in ROW_DROPPING_ISSUES)
        source_rows.append({
            "season": season, "division": division, "path": str(path),
            "sha256": _sha256(path), "rows": len(parsed),
            "skipped": skipped_rows,
            "issues": json.dumps(dict(sorted(issues.items())), ensure_ascii=False),
            "fetched_at": _utc_now(),
        })
    duplicate_ids = Counter(row["match_id"] for row in rows)
    duplicates = {key: count for key, count in duplicate_ids.items() if count > 1}
    quality["duplicate_match_id"] = len(duplicates)
    unique = {row["match_id"]: row for row in rows}
    rows = sorted(unique.values(), key=lambda row: (row["date"], row["match_id"]))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        # The sources table gains columns as the audit detail grows, and
        # ``CREATE TABLE IF NOT EXISTS`` would silently keep an older shape.
        # It is a derived registry rebuilt with every build, so dropping it is
        # safe; the match table is only emptied, never dropped.
        conn.execute("DROP TABLE IF EXISTS club_sources")
        conn.executescript(CLUB_SCHEMA)
        conn.execute("DELETE FROM club_matches")
        conn.execute("DELETE FROM club_sources")
        conn.executemany(
            INSERT_SQL, [tuple(row[field] for field in FIELDS) for row in rows]
        )
        conn.executemany(
            "INSERT OR REPLACE INTO club_sources VALUES (:season,:division,:path,:sha256,:rows,:skipped,:issues,:fetched_at)",
            source_rows,
        )
    return {
        "schema_version": "sporttery-v3-club-data/v1",
        "db_path": str(db_path),
        "files": len(files),
        "rows": len(rows),
        "seasons": sorted({row["season"] for row in rows}),
        "divisions": sorted({row["division"] for row in rows}),
        "ht_available": sum(row["ht_available"] for row in rows),
        "odds_1x2": sum(1 for row in rows if row["odds_1x2_home"] is not None),
        "totals": sum(1 for row in rows if row["odds_over25"] is not None),
        "teams": len({row["home"] for row in rows} | {row["away"] for row in rows}),
        "quality": dict(sorted(quality.items())),
        "duplicates": duplicates,
    }


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def load_club_matches(db_path: Path | None = None, seasons=None, divisions=None) -> list[dict]:
    query = "SELECT * FROM club_matches"
    clauses, params = [], []
    if seasons:
        clauses.append("season_start IN (%s)" % ",".join("?" * len(seasons)))
        params.extend(int(x) for x in seasons)
    if divisions:
        clauses.append("division IN (%s)" % ",".join("?" * len(divisions)))
        params.extend(str(x) for x in divisions)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY date, division, match_id"
    with connect(db_path) as conn:
        return [dict(row) for row in conn.execute(query, params)]


def club_inventory(db_path: Path | None = None) -> dict:
    with connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM club_matches").fetchone()[0]
        if not total:
            return {"schema_version": "sporttery-v3-club-inventory/v1", "rows": 0,
                    "generated_at": _utc_now(), "tables_present": True}
        by_season = [dict(row) for row in conn.execute(
            "SELECT season, COUNT(*) AS matches, SUM(ht_available) AS with_ht, "
            "SUM(odds_1x2_home IS NOT NULL) AS with_1x2, SUM(odds_over25 IS NOT NULL) AS with_totals "
            "FROM club_matches GROUP BY season ORDER BY season_start"
        )]
        by_division = [dict(row) for row in conn.execute(
            "SELECT division, country, tier, COUNT(*) AS matches, MIN(date) AS first_date, "
            "MAX(date) AS last_date, SUM(ht_available) AS with_ht FROM club_matches "
            "GROUP BY division ORDER BY matches DESC"
        )]
        goals = [dict(row) for row in conn.execute(
            "SELECT season, SUM(home_goals) + SUM(away_goals) AS goals, COUNT(*) AS matches, "
            "SUM(ht_available) AS with_ht, "
            "SUM(home_goals_ht) + SUM(away_goals_ht) AS ht_goals FROM club_matches "
            "WHERE ht_available = 1 GROUP BY season ORDER BY season_start"
        )]
        duplicates = [dict(row) for row in conn.execute(
            "SELECT date, division, home, away, COUNT(*) AS n FROM club_matches "
            "GROUP BY date, division, home, away HAVING n > 1 LIMIT 20"
        )]
        bad_ht = conn.execute(
            "SELECT COUNT(*) FROM club_matches WHERE ht_available = 1 AND "
            "(home_goals_ht > home_goals OR away_goals_ht > away_goals)"
        ).fetchone()[0]
        negative = conn.execute(
            "SELECT COUNT(*) FROM club_matches WHERE home_goals < 0 OR away_goals < 0"
        ).fetchone()[0]
        teams = conn.execute(
            "SELECT COUNT(*) FROM (SELECT home FROM club_matches UNION SELECT away FROM club_matches)"
        ).fetchone()[0]
        sources = [dict(row) for row in conn.execute(
            "SELECT * FROM club_sources ORDER BY season, division"
        )]
    return {
        "schema_version": "sporttery-v3-club-inventory/v1",
        "generated_at": _utc_now(),
        "db_path": str(db_path or DB_PATH),
        "rows": total,
        "teams": teams,
        "by_season": by_season,
        "by_division": by_division,
        "goals_by_season": goals,
        "duplicate_date_teams": duplicates,
        "half_time_exceeding_full_time": bad_ht,
        "negative_scores": negative,
        "source_files": len(sources),
        "sources": sources,
    }


def fetch_status(raw_dir: Path | None = None) -> dict:
    """Summarise the shell fetcher's provenance log (missing files included)."""
    path = Path(raw_dir or DATA_DIR / "raw") / "club_fetch_status.jsonl"
    if not path.exists():
        return {"status_file": str(path), "present": False}
    entries = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    by_status = Counter(entry["status"] for entry in entries)
    return {"status_file": str(path), "present": True, "entries": len(entries),
            "by_status": dict(by_status),
            "missing": sorted(f"{e['season']}/{e['league']}" for e in entries if e["status"] == "missing")}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build or inspect the V3 club-league database")
    parser.add_argument("command", nargs="?", default="build", choices=["build", "inventory", "fetch-status"])
    parser.add_argument("--raw", type=Path, default=RAW_CLUB_DIR)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        payload = build_club_database(raw_dir=args.raw, db_path=args.db)
    elif args.command == "inventory":
        payload = club_inventory(db_path=args.db)
    else:
        payload = fetch_status()
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(args.out)
    else:
        print(text)
