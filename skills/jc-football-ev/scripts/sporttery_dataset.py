"""V3 research data layer for international football.

Builds a local SQLite database from two public, reproducible sources:

* martj42/international_results ``results.csv`` -- international match results.
* football-data.co.uk ``WorldCup2026.csv`` -- 2026 World Cup qualifying results
  with pre-match 1X2 odds and (partial) match xG.

Important limitation of the results source: its score column includes extra
time but not penalty shoot-outs.  The builder therefore marks a match as a
reliable 90-minute label only for competition phases that cannot go to extra
time (friendlies, qualifiers, World Cup group stage, Nations League league
phase).  Knockout matches are retained for Elo/history but never used as
90-minute training or evaluation labels.

This module never fetches Sporttery endpoints and never writes a business
ledger.  It is offline-reproducible after the first download.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sqlite3
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "skills" / "jc-football-ev" / "data" / "research_v3"
RAW_DIR = DATA_DIR / "raw"
DB_PATH = DATA_DIR / "international.db"
RESULTS_URL = "https://raw.githubusercontent.com/martj42/international_results/master/results.csv"
ODDS_URL = "https://www.football-data.co.uk/WorldCup2026.csv"

SOURCES = {
    "international_results": {
        "url": RESULTS_URL,
        "filename": "results.csv",
        "license": "CC0-1.0 (martj42/international_results)",
        "notes": "Scores include extra time, not penalty shoot-outs.",
    },
    "football_data_worldcup2026": {
        "url": ODDS_URL,
        "filename": "WorldCup2026.csv",
        "license": "football-data.co.uk free historical data",
        "notes": "2026 World Cup qualifying; average and maximum 1X2 odds; partial xG.",
    },
}

# Competition phases that cannot contain extra time.  A conservative allowlist
# is used instead of assuming that every score in the source is a 90-minute score.
RELIABLE_CATEGORIES = {"friendly", "qualification", "world_cup_group", "nations_league_league"}

# World Cup group-stage date windows (inclusive).  Knockout matches in the same
# tournament are deliberately excluded from 90-minute labels.
WORLD_CUP_GROUP_WINDOWS = {
    2010: ("2010-06-11", "2010-06-25"),
    2014: ("2014-06-12", "2014-06-26"),
    2018: ("2018-06-14", "2018-06-28"),
    2022: ("2022-11-20", "2022-12-02"),
    2026: ("2026-06-11", "2026-06-27"),
}

# Common name variants between the two sources.  Keys are normalised with
# ``normalise_team`` before lookup.
TEAM_ALIASES = {
    "bosnia herzegovina": "Bosnia and Herzegovina",
    "bosnia and herzegovina": "Bosnia and Herzegovina",
    "d r congo": "DR Congo",
    "dr congo": "DR Congo",
    "congo dr": "DR Congo",
    "ireland": "Republic of Ireland",
    "republic of ireland": "Republic of Ireland",
    "trinidad tobago": "Trinidad and Tobago",
    "trinidad and tobago": "Trinidad and Tobago",
    "curacao": "Curaçao",
    "central africa": "Central African Republic",
    "central african republic": "Central African Republic",
    "south korea": "South Korea",
    "korea republic": "South Korea",
    "ir iran": "Iran",
    "china pr": "China",
    "cape verde": "Cape Verde",
    "czech republic": "Czech Republic",
    "turkey": "Turkey",
    "united states": "United States",
    "usa": "United States",
    "ivory coast": "Ivory Coast",
    "cote d ivoire": "Ivory Coast",
    "north macedonia": "North Macedonia",
    "macedonia": "North Macedonia",
    "swaziland": "Eswatini",
    "east germany": "German Democratic Republic",
    "west germany": "Germany",
    "soviet union": "USSR",
    "czechoslovakia": "Czechoslovakia",
    "yugoslavia": "Yugoslavia",
    "serbia and montenegro": "Serbia and Montenegro",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalise_key(value: str) -> str:
    return " ".join(
        "".join(ch.lower() if ch.isalnum() else " " for ch in str(value)).split()
    )


def normalise_team(name: str) -> str:
    """Canonical display name used by the research database."""
    key = _normalise_key(name)
    return TEAM_ALIASES.get(key, str(name).strip())


def tournament_category(tournament: str, day: str) -> str:
    name = str(tournament)
    low = name.lower()
    if "qualification" in low:
        return "qualification"
    if name == "FIFA World Cup":
        year = int(day[:4])
        window = WORLD_CUP_GROUP_WINDOWS.get(year)
        if window and window[0] <= day <= window[1]:
            return "world_cup_group"
        return "world_cup_knockout"
    if name in {"UEFA Nations League", "CONCACAF Nations League"}:
        month = int(day[5:7])
        return "nations_league_league" if month not in (6, 7) else "nations_league_finals"
    if low == "friendly":
        return "friendly"
    if name in {"UEFA Euro", "Copa América", "African Cup of Nations", "AFC Asian Cup",
                "Gold Cup", "Confederations Cup"}:
        return "continental_finals"
    return "other"


def label_reliability(category: str) -> tuple[bool, str]:
    if category in RELIABLE_CATEGORIES:
        note = "competition phase has no extra time; score used as 90-minute label"
        if category == "qualification":
            note += " (a small number of two-legged play-offs may have extra time; documented)"
        return True, note
    if category == "world_cup_knockout":
        return False, "knockout match may include extra time; 90-minute score not recoverable from source"
    if category == "continental_finals":
        return False, "continental finals include knockout matches with possible extra time"
    if category == "nations_league_finals":
        return False, "Nations League finals are knockout matches with possible extra time"
    return False, "phase not in the conservative 90-minute allowlist"


def _match_id(day: str, home: str, away: str, tournament: str) -> str:
    raw = "|".join((day, home, away, tournament))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_date(value: str) -> str:
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("unrecognised date: " + value)


def ensure_sources(offline: bool = False) -> dict:
    """Download the two public sources once and record hashes/metadata."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = RAW_DIR / "sources.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    for key, spec in SOURCES.items():
        path = RAW_DIR / spec["filename"]
        if not path.exists():
            if offline:
                raise FileNotFoundError(f"offline mode: missing {path}")
            request = urllib.request.Request(spec["url"], headers={"User-Agent": "jc-football-ev-v3/1.0"})
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = response.read()
            path.write_bytes(payload)
        meta[key] = {
            "url": spec["url"],
            "path": str(path),
            "sha256": _sha256(path),
            "bytes": path.stat().st_size,
            "fetched_at": meta.get(key, {}).get("fetched_at") or _utc_now(),
            "license": spec["license"],
            "notes": spec["notes"],
        }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta


def load_results(path: Path | None = None) -> list[dict]:
    path = Path(path or RAW_DIR / SOURCES["international_results"]["filename"])
    rows = []
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            day = _parse_date(row["date"])
            home = normalise_team(row["home_team"])
            away = normalise_team(row["away_team"])
            tournament = row["tournament"].strip()
            category = tournament_category(tournament, day)
            reliable, note = label_reliability(category)
            home_goals = int(row["home_score"])
            away_goals = int(row["away_score"])
            neutral = str(row.get("neutral", "")).strip().upper() == "TRUE"
            rows.append({
                "match_id": _match_id(day, home, away, tournament),
                "source": "international_results",
                "source_match_id": None,
                "date": day,
                "home": home,
                "away": away,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "home_goals_90": home_goals if reliable else None,
                "away_goals_90": away_goals if reliable else None,
                "tournament": tournament,
                "category": category,
                "stage": category,
                "neutral": 1 if neutral else 0,
                "city": row.get("city", "").strip(),
                "country": row.get("country", "").strip(),
                "label_90min_reliable": 1 if reliable else 0,
                "label_note": note,
                "et_possible": 0 if reliable else 1,
            })
    return rows


def load_odds(path: Path | None = None) -> list[dict]:
    path = Path(path or RAW_DIR / SOURCES["football_data_worldcup2026"]["filename"])
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            try:
                day = _parse_date(row["Date"])
            except ValueError:
                continue
            home = normalise_team(row["Home"])
            away = normalise_team(row["Away"])
            tournament = "FIFA World Cup qualification"
            category = tournament_category(tournament, day)
            reliable, _ = label_reliability(category)
            try:
                home_goals = int(row["HG"])
                away_goals = int(row["AG"])
            except (TypeError, ValueError):
                continue
            def number(key):
                value = row.get(key, "")
                try:
                    return float(value) if value not in ("", None) else None
                except ValueError:
                    return None
            rows.append({
                "match_id": _match_id(day, home, away, tournament),
                "date": day,
                "home": home,
                "away": away,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "home_goals_90": home_goals if reliable else None,
                "away_goals_90": away_goals if reliable else None,
                "label_90min_reliable": 1 if reliable else 0,
                "h_avg": number("H_Avg"),
                "d_avg": number("D_Avg"),
                "a_avg": number("A_Avg"),
                "h_max": number("H_Max"),
                "d_max": number("D_Max"),
                "a_max": number("A_Max"),
                "hxg": number("HxG"),
                "axg": number("AxG"),
                "source": "football_data_worldcup2026",
            })
    return rows


SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    rows INTEGER NOT NULL,
    license TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS matches (
    match_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_match_id TEXT,
    date TEXT NOT NULL,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    home_goals INTEGER NOT NULL,
    away_goals INTEGER NOT NULL,
    home_goals_90 INTEGER,
    away_goals_90 INTEGER,
    tournament TEXT NOT NULL,
    category TEXT NOT NULL,
    stage TEXT NOT NULL,
    neutral INTEGER NOT NULL,
    city TEXT,
    country TEXT,
    label_90min_reliable INTEGER NOT NULL,
    label_note TEXT,
    et_possible INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS matches_date_idx ON matches(date);
CREATE INDEX IF NOT EXISTS matches_home_idx ON matches(home);
CREATE INDEX IF NOT EXISTS matches_away_idx ON matches(away);
CREATE TABLE IF NOT EXISTS odds (
    match_id TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    home_goals INTEGER NOT NULL,
    away_goals INTEGER NOT NULL,
    h_avg REAL, d_avg REAL, a_avg REAL,
    h_max REAL, d_max REAL, a_max REAL,
    hxg REAL, axg REAL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS odds_date_idx ON odds(date);
"""


def build_database(offline: bool = False, db_path: Path | None = None) -> dict:
    db_path = Path(db_path or DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    meta = ensure_sources(offline=offline)
    results = load_results()
    odds = load_odds()
    # Keep one deterministic row per canonical match id.  The source has no
    # duplicate match ids in normal operation; this makes the build idempotent.
    unique = {}
    for row in results:
        unique.setdefault(row["match_id"], row)
    results = list(unique.values())
    unique_odds = {}
    for row in odds:
        unique_odds.setdefault(row["match_id"], row)
    odds = list(unique_odds.values())
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("DELETE FROM matches")
        conn.execute("DELETE FROM odds")
        conn.execute("DELETE FROM sources")
        conn.executemany(
            "INSERT INTO matches VALUES (:match_id,:source,:source_match_id,:date,:home,:away,"
            ":home_goals,:away_goals,:home_goals_90,:away_goals_90,:tournament,:category,:stage,"
            ":neutral,:city,:country,:label_90min_reliable,:label_note,:et_possible)",
            results,
        )
        conn.executemany(
            "INSERT INTO odds VALUES (:match_id,:date,:home,:away,:home_goals,:away_goals,"
            ":h_avg,:d_avg,:a_avg,:h_max,:d_max,:a_max,:hxg,:axg,:source)",
            odds,
        )
        for key, spec in SOURCES.items():
            entry = meta[key]
            count = len(results) if key == "international_results" else len(odds)
            conn.execute("INSERT INTO sources VALUES (?,?,?,?,?,?,?)",
                         (key, entry["url"], entry["sha256"], entry["fetched_at"], count,
                          entry["license"], entry["notes"]))
    return {"db_path": str(db_path), "matches": len(results), "odds": len(odds), "sources": meta}


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def load_matches(db_path: Path | None = None) -> list[dict]:
    with connect(db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM matches ORDER BY date, match_id")]


def load_odds_matches(db_path: Path | None = None) -> list[dict]:
    with connect(db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM odds ORDER BY date, match_id")]


# The odds table publishes average close prices, not per-bookmaker 1X2 columns.
# They are mapped onto the names the feature builder expects so the market
# baseline exists in the international domain too; the mapping is declared rather
# than guessed, and rows without a price keep ``None`` so the market model falls
# back instead of inventing a quote.
ODDS_FIELD_MAP = {
    "odds_avg_home": "h_avg",
    "odds_avg_draw": "d_avg",
    "odds_avg_away": "a_avg",
}


def load_matches_with_market(db_path: Path | None = None) -> list[dict]:
    """Matches with the average close price attached where the source has one.

    Returns a new list; the stored match rows are not modified.  ``market_source``
    records whether the quote is present, so a downstream report can state the
    market baseline's real coverage instead of assuming it is complete.
    """
    matches = load_matches(db_path=db_path)
    odds = {row["match_id"]: row for row in load_odds_matches(db_path=db_path)}
    out = []
    for match in matches:
        row = dict(match)
        quote = odds.get(match["match_id"])
        has_market = False
        if quote:
            for target, field in ODDS_FIELD_MAP.items():
                value = quote.get(field)
                if value is not None and float(value) > 1.0:
                    row[target] = float(value)
                    has_market = True
            if quote.get("hxg") is not None and quote.get("axg") is not None:
                row["xgf_home"] = float(quote["hxg"])
                row["xgf_away"] = float(quote["axg"])
        row["market_source"] = "football_data_worldcup2026_avg" if has_market else None
        out.append(row)
    return out


def data_inventory(db_path: Path | None = None) -> dict:
    with connect(db_path) as conn:
        matches = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
        teams = conn.execute(
            "SELECT COUNT(*) FROM (SELECT home FROM matches UNION SELECT away FROM matches)"
        ).fetchone()[0]
        reliable = conn.execute("SELECT COUNT(*) FROM matches WHERE label_90min_reliable=1").fetchone()[0]
        world_cup_group = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE category='world_cup_group'"
        ).fetchone()[0]
        world_cup_knockout = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE category='world_cup_knockout'"
        ).fetchone()[0]
        odds = conn.execute("SELECT COUNT(*) FROM odds").fetchone()[0]
        odds_complete = conn.execute(
            "SELECT COUNT(*) FROM odds WHERE h_avg IS NOT NULL AND d_avg IS NOT NULL AND a_avg IS NOT NULL"
        ).fetchone()[0]
        xg = conn.execute("SELECT COUNT(*) FROM odds WHERE hxg IS NOT NULL AND axg IS NOT NULL").fetchone()[0]
        by_year = [dict(row) for row in conn.execute(
            "SELECT substr(date,1,4) AS year, COUNT(*) AS matches, "
            "SUM(label_90min_reliable) AS reliable FROM matches GROUP BY year ORDER BY year"
        )]
        by_category = [dict(row) for row in conn.execute(
            "SELECT category, COUNT(*) AS matches, SUM(label_90min_reliable) AS reliable "
            "FROM matches GROUP BY category ORDER BY matches DESC"
        )]
        by_tournament = [dict(row) for row in conn.execute(
            "SELECT tournament, COUNT(*) AS matches, SUM(label_90min_reliable) AS reliable "
            "FROM matches GROUP BY tournament ORDER BY matches DESC LIMIT 40"
        )]
        duplicates = [dict(row) for row in conn.execute(
            "SELECT date, home, away, COUNT(*) AS n FROM matches GROUP BY date, home, away "
            "HAVING n > 1 ORDER BY n DESC LIMIT 20"
        )]
        sources = [dict(row) for row in conn.execute("SELECT * FROM sources ORDER BY name")]
    return {
        "schema_version": "sporttery-v3-data-inventory/v1",
        "generated_at": _utc_now(),
        "matches": matches,
        "teams": teams,
        "reliable_90min": reliable,
        "world_cup_group_matches": world_cup_group,
        "world_cup_knockout_matches": world_cup_knockout,
        "odds_rows": odds,
        "odds_complete_1x2": odds_complete,
        "xg_rows": xg,
        "by_year": by_year,
        "by_category": by_category,
        "by_tournament": by_tournament,
        "duplicate_date_home_away": duplicates,
        "sources": sources,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build the V3 international research database")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    args = parser.parse_args()
    result = build_database(offline=args.offline, db_path=args.db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
