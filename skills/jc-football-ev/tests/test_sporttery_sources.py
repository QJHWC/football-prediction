"""Tests for the V3 source-provenance registry.

The behaviour that matters is the independence arithmetic: three bookmakers behind
one aggregator must report as ONE observation channel, not three.  A registry that
gets this wrong would let a report claim "confirmed by three independent books".
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_sources as sources

NOW = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)


def test_registry_indexes_every_source_exactly_once():
    reg = sources.registry()
    assert reg["n_sources"] == len(sources.DEFAULT_REGISTRY)
    assert reg["n_groups"] < reg["n_sources"], "some sources must share an independence group"
    for record in sources.DEFAULT_REGISTRY:
        assert reg["sources"][record["source_id"]]["name"] == record["name"]


def test_duplicate_source_id_is_rejected():
    broken = list(sources.DEFAULT_REGISTRY) + [dict(sources.DEFAULT_REGISTRY[0])]
    with pytest.raises(ValueError, match="DUPLICATE_SOURCE_ID"):
        sources.registry(broken)


def test_missing_required_field_is_rejected():
    with pytest.raises(ValueError, match="SOURCE_FIELD_MISSING:kind"):
        sources.registry([{"source_id": "x", "name": "x", "domain": "d",
                           "independence_group": "g"}])


def test_three_bookmakers_behind_one_aggregator_count_as_one_channel():
    # The real case: Pinnacle, Bet365 and Betfair all arrive via API-Football.
    reg = sources.registry()
    assert reg["sources"]["api_football_aggregator"]["kind"] == "aggregator"
    report = sources.independence_report(["api_football_aggregator", "sporttery_official"])
    assert report["n_cited"] == 2
    assert report["effective_n"] == 2
    assert report["independent"] is True
    assert report["collapsed_groups"] == []


def test_citing_one_channel_twice_is_downgraded_not_counted_twice():
    records = [
        {"source_id": "book_a", "name": "Book A", "kind": "bookmaker", "domain": "x",
         "transports": ["agg_api"], "independence_group": "agg_family",
         "url": "", "license_note": "", "freshness_hours": None, "markets": [], "notes": ""},
        {"source_id": "book_b", "name": "Book B", "kind": "bookmaker", "domain": "x",
         "transports": ["agg_api"], "independence_group": "agg_family",
         "url": "", "license_note": "", "freshness_hours": None, "markets": [], "notes": ""},
    ]
    report = sources.independence_report(["book_a", "book_b"], records=records)
    assert report["n_cited"] == 2
    assert report["effective_n"] == 1
    assert report["independent"] is False
    assert report["collapsed_groups"] == ["agg_family"]
    assert set(report["downgraded"]) == {"book_a", "book_b"}
    assert report["distinct_transports"] == 1


def test_fusion_shares_the_market_group_because_it_consumes_prices():
    reg = sources.registry()
    fusion = reg["sources"]["v3_fusion"]
    assert fusion["independence_group"] == reg["sources"]["v3_self_model"]["independence_group"]
    report = sources.independence_report(["v3_fusion", "v3_self_model"])
    assert report["effective_n"] == 1
    assert report["independent"] is False


def test_unknown_source_id_raises():
    with pytest.raises(ValueError, match="UNKNOWN_SOURCE"):
        sources.independence_report(["not_a_source"])


def test_freshness_flags_stale_and_unknown():
    fresh = sources.freshness_report(
        ["sporttery_official"],
        fetched_at={"sporttery_official": (NOW - timedelta(hours=3)).isoformat()},
        now=NOW,
    )
    assert fresh["status"] == "pass"
    assert fresh["sources"]["sporttery_official"]["status"] == "fresh"
    assert fresh["sources"]["sporttery_official"]["age_hours"] == pytest.approx(3.0)

    stale = sources.freshness_report(
        ["sporttery_official"],
        fetched_at={"sporttery_official": (NOW - timedelta(hours=40)).isoformat()},
        now=NOW,
    )
    assert stale["status"] == "fail"
    assert stale["stale"] == ["sporttery_official"]

    unknown = sources.freshness_report(["sporttery_official"], fetched_at={}, now=NOW)
    assert unknown["unknown_fetch_time"] == ["sporttery_official"]
    assert unknown["sources"]["sporttery_official"]["status"] == "unknown_fetch_time"


def test_source_without_declared_cadence_cannot_be_fresh():
    report = sources.freshness_report(["football_data_club"], fetched_at={
        "football_data_club": NOW.isoformat()}, now=NOW)
    assert report["sources"]["football_data_club"]["status"] == "no_cadence_declared"
    assert report["status"] == "pass", "an archival source is neither stale nor fresh"


def test_market_coverage_reports_absence_instead_of_imitating_it():
    report = sources.market_coverage(["SPF", "BQC", "HT_score"],
                                     ["sporttery_official", "football_data_club"])
    assert report["covered"]["SPF"]["covered"] is True
    assert report["covered"]["BQC"]["sources"] == ["sporttery_official"]
    assert report["covered"]["HT_score"]["sources"] == ["football_data_club"]
    missing = sources.market_coverage(["SPF", "xG"], ["sporttery_official"])
    assert missing["missing"] == ["xG"]
    assert missing["status"] == "missing_markets"


def test_club_source_declares_no_xg_market():
    reg = sources.registry()
    assert "xG" not in reg["sources"]["football_data_club"]["markets"]
    assert reg["sources"]["football_data_club"]["notes"].count("proxy") == 1


def test_audit_combines_the_three_views_without_promoting_anything():
    document = sources.audit(cited_sources=["sporttery_official", "football_data_worldcup2026"],
                             required_markets=["SPF", "1X2_avg_close"],
                             fetched_at={"sporttery_official": (NOW - timedelta(hours=1)).isoformat()},
                             now=NOW)
    assert document["independence"]["effective_n"] == 2
    assert document["coverage"]["missing"] == []
    assert document["freshness"]["status"] == "pass"
    assert document["registry"]["sporttery_live_rules"]


def test_live_price_rule_forbids_substitution():
    rules = " ".join(sources.SPORTTERY_LIVE_RULES)
    assert "directly" in rules and "proxy" in rules
    assert "third-party" in rules
    assert "historical record" in rules
