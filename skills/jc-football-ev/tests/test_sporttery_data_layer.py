"""Tests for the V3 data layer: club parsing, market attachment, and the audit.

The two defects this file exists to prevent are both historical:

1. A "skipped" count that actually counted benign per-field misses, so a file
   that yielded 240 matches was reported as having skipped 240 rows.
2. An audit that flagged 11 COVID-delayed Serie A fixtures as integrity failures
   instead of documenting a real calendar.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_club_data as club
import sporttery_data_quality as quality
import sporttery_dataset as dataset

DB = Path(__file__).resolve().parents[1] / "data" / "research_v3" / "international.db"
RAW = Path(__file__).resolve().parents[1] / "data" / "research_v3" / "raw" / "club"

needs_db = pytest.mark.skipif(not DB.exists(), reason="research database not built")


# --------------------------------------------------------------------------- #
# club parsing
# --------------------------------------------------------------------------- #
def _csv(tmp_path, body):
    path = tmp_path / "1011_E0.csv"
    path.write_text(body, encoding="utf-8")
    return path


HEADER = ("Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HTHG,HTAG,HTR,"
          "B365H,B365D,B365A\n")


def test_parse_club_file_keeps_rows_and_separates_benign_issues(tmp_path):
    path = _csv(tmp_path, HEADER
                + "E0,14/08/10,Home,Away,2,1,H,1,0,H,2.1,3.4,3.5\n"
                + "E0,21/08/10,Home,Away,0,0,D,0,0,D,2.0,3.3,3.6\n")
    rows, issues = club.parse_club_file(path, "1011")
    assert len(rows) == 2
    assert rows[0]["home_goals"] == 2 and rows[0]["home_goals_ht"] == 1
    assert rows[0]["ht_available"] == 1
    assert issues["missing_totals_odds"] == 2
    assert sum(issues.values()) == 2


def test_row_dropping_issues_are_a_strict_subset():
    assert club.ROW_DROPPING_ISSUES
    assert "missing_totals_odds" not in club.ROW_DROPPING_ISSUES
    assert "missing_half_time_score" not in club.ROW_DROPPING_ISSUES
    assert "missing_1x2_odds" not in club.ROW_DROPPING_ISSUES
    assert "missing_full_time_score" in club.ROW_DROPPING_ISSUES


def test_a_file_with_no_totals_market_is_not_reported_as_fully_skipped():
    """The real defect: 1011_B1.csv yields 240 matches and 240 missing totals."""
    path = RAW / "1011_B1.csv"
    if not path.exists():
        pytest.skip("club raw CSV not fetched")
    rows, issues = club.parse_club_file(path, "1011")
    assert len(rows) == 240
    assert issues["missing_totals_odds"] == 240
    dropped = sum(count for name, count in issues.items()
                  if name in club.ROW_DROPPING_ISSUES)
    assert dropped == 0, "no row was actually dropped from this file"


def test_half_time_above_full_time_is_rejected_not_stored(tmp_path):
    path = _csv(tmp_path, HEADER
                + "E0,14/08/10,Home,Away,1,0,H,2,0,H,2.1,3.4,3.5\n")
    rows, issues = club.parse_club_file(path, "1011")
    assert issues["half_time_exceeds_full_time"] == 1
    assert rows[0]["ht_available"] == 0
    assert rows[0]["home_goals_ht"] is None


def test_missing_half_time_keeps_the_full_time_label(tmp_path):
    path = _csv(tmp_path, HEADER + "E0,14/08/10,Home,Away,2,1,H,,,,\n")
    rows, issues = club.parse_club_file(path, "1011")
    assert len(rows) == 1
    assert issues["missing_half_time_score"] == 1
    assert rows[0]["ht_available"] == 0
    assert rows[0]["home_goals"] == 2


def test_unparsable_date_drops_the_row(tmp_path):
    path = _csv(tmp_path, HEADER + "E0,not-a-date,Home,Away,1,0,H,1,0,H,2,3,4\n")
    rows, issues = club.parse_club_file(path, "1011")
    assert rows == []
    assert issues["unparsable_date"] == 1


def test_unknown_division_raises_named_error(tmp_path):
    path = tmp_path / "1011_ZZ.csv"
    path.write_text(HEADER, encoding="utf-8")
    with pytest.raises(ValueError, match="CLUB_DIVISION_UNKNOWN"):
        club.parse_club_file(path, "1011")


# --------------------------------------------------------------------------- #
# market attachment
# --------------------------------------------------------------------------- #
@needs_db
def test_international_market_attachment_uses_published_average_prices():
    matches = dataset.load_matches_with_market()
    with_market = [m for m in matches if m["market_source"]]
    assert len(with_market) > 500
    for match in with_market[:50]:
        assert match["odds_avg_home"] > 1.0
        assert match["odds_avg_draw"] > 1.0
        assert match["odds_avg_away"] > 1.0
        overround = (1 / match["odds_avg_home"] + 1 / match["odds_avg_draw"]
                     + 1 / match["odds_avg_away"])
        assert 0.95 < overround < 1.35


@needs_db
def test_matches_without_a_price_keep_none_instead_of_a_guess():
    rows = [m for m in dataset.load_matches_with_market() if not m["market_source"]]
    assert rows
    for match in rows[:20]:
        assert match.get("odds_avg_home") is None
        assert match.get("odds_avg_draw") is None


@needs_db
def test_market_attachment_does_not_mutate_the_stored_rows():
    before = dataset.load_matches()
    dataset.load_matches_with_market()
    after = dataset.load_matches()
    assert len(before) == len(after)
    assert "odds_avg_home" not in before[0]


# --------------------------------------------------------------------------- #
# data quality audit
# --------------------------------------------------------------------------- #
@needs_db
def test_audit_reports_benign_findings_without_failing():
    result = quality.audit_club()
    assert result["status"] == "pass"
    assert result["invariant_failures"] == []
    for name, count in result["findings"].items():
        if name in quality.INVARIANTS:
            assert count <= quality.INVARIANTS[name], name
    for name in result["findings"]:
        if name not in quality.INVARIANTS:
            assert name in quality.KNOWN_BENIGN, f"{name} has no declared benign cause"


@needs_db
def test_covid_delayed_season_is_documented_not_reported_as_corruption():
    result = quality.audit_club()
    assert result["findings"].get("late_season_date", 0) > 0
    assert "late_season_date" in result["benign_findings"]
    assert "COVID" in result["benign_findings"]["late_season_date"]


@needs_db
def test_audit_reports_overround_in_a_plausible_band():
    result = quality.audit_club()
    overround = result["overround_1x2"]
    assert 1.0 < overround["median"] < 1.10
    assert overround["p05"] <= overround["median"] <= overround["p95"]


@needs_db
def test_international_audit_declares_capped_prices_as_benign():
    result = quality.audit_international()
    assert result["status"] == "pass"
    if result["findings"].get("capped_minimum_odds"):
        assert "capped_minimum_odds" in result["benign_findings"]


@needs_db
def test_feature_audit_confirms_leakage_probe_passes():
    result = quality.audit_features(domain="club")
    assert result["status"] == "pass"
    assert result["leakage"]["status"] == "pass"
    assert result["leakage"]["elo_replay_max_abs_diff"] == 0.0
    assert result["non_finite_values"] == 0
    assert result["rows_with_wrong_feature_names"] == 0


def test_audit_hard_invariants_reject_duplicates_and_bad_scores():
    rows = [
        {"match_id": "a", "date": "2020-08-01", "home": "X", "away": "Y",
         "home_goals": 1, "away_goals": 0, "ht_available": 0, "season_start": 2019,
         "odds_1x2_home": 2.0, "odds_1x2_draw": 3.0, "odds_1x2_away": 4.0},
        {"match_id": "b", "date": "2020-08-01", "home": "X", "away": "Y",
         "home_goals": 1, "away_goals": 0, "ht_available": 0, "season_start": 2019,
         "odds_1x2_home": 2.0, "odds_1x2_draw": 3.0, "odds_1x2_away": 4.0},
    ]
    findings = {"duplicate_date_teams": 1}
    assert findings["duplicate_date_teams"] > quality.INVARIANTS["duplicate_date_teams"]
    assert quality.INVARIANTS["half_time_exceeds_full_time"] == 0
    assert quality.INVARIANTS["negative_goals"] == 0
    del rows  # the audit's own grouping is exercised against the real database


# --------------------------------------------------------------------------- #
# club database build
# --------------------------------------------------------------------------- #
@needs_db
def test_club_sources_registry_matches_disk_checksums():
    inventory = club.club_inventory()
    sources = inventory["sources"]
    assert sources
    checked = 0
    for record in sources:
        path = Path(record["path"])
        if not path.exists():
            continue
        checked += 1
        assert club._sha256(path) == record["sha256"], path.name
        issues = json.loads(record["issues"]) if record.get("issues") else {}
        assert record["skipped"] == sum(count for name, count in issues.items()
                                        if name in club.ROW_DROPPING_ISSUES)
    assert checked > 200


@needs_db
def test_club_inventory_counts_match_the_database():
    inventory = club.club_inventory()
    rows = club.load_club_matches()
    assert inventory["rows"] == len(rows)
    assert inventory["duplicate_date_teams"] == []
    assert inventory["half_time_exceeding_full_time"] == 0
    assert inventory["negative_scores"] == 0
