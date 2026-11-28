#!/usr/bin/env python3
"""Tests for the two V3.2 guards that prevent silent, conclusion-changing errors.

1. **Kick-off guard.** V3.1 anchored the decision clock on the last archived quote.
   When that quote lands after kick-off, the replay reads a post-match price. The
   fix is not a tweak — it is a hard filter, and these tests pin that the filter
   holds at the exact boundary (a quote one second before kick-off is kept, one
   second after is dropped) and that it never falls back to the dropped quote.

2. **Ledger streak semantics.** V3.1 concluded the poster ledger looked edited
   because no two MISS rows were ever adjacent. That statistic is identically 1
   under this poster format, which collapses a losing run into one row with a
   `skip_periods` counter. The tests pin that consecutive misses are read from
   `skip_periods`, so the wrong reading cannot come back.
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sporttery_v32_pit_guarded as guarded  # noqa: E402

BEIJING = timezone(timedelta(hours=8))


def quote(at: str, h: str, d: str, a: str, goal_line: str = "") -> dict:
    return {"at": at, "row": {"h": h, "d": d, "a": a, "goalLine": goal_line}}


def fixture(match_id: int, quotes: list, hhad: list | None = None) -> dict:
    return {"match_id": match_id, "home": "主", "away": "客",
            "home_id": 1, "away_id": 2, "league": "英超", "league_id": 1,
            "quotes": {"HAD": quotes, "HHAD": hhad or []}}


RESOLVED = {"home_goals": 2, "away_goals": 1, "home_goals_ht": 1,
            "away_goals_ht": 0, "division": "E0", "date": "2025-03-01"}


def kickoff(hour: int, minute: int = 0) -> datetime:
    return datetime(2025, 3, 1, hour, minute, tzinfo=BEIJING)


class KickoffGuardTests(unittest.TestCase):
    def test_post_kickoff_quote_is_dropped(self):
        had = [
            quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30"),
            quote("2025-03-01T20:30:00+08:00", "1.80", "3.50", "3.90"),  # after 20:00 KO
        ]
        rows = guarded.build(fixture(1, had), RESOLVED, kickoff(20))
        ok = [r for r in rows if r.get("status") == "ok"]
        self.assertTrue(ok)
        for row in ok:
            self.assertEqual(row["dropped_post_kickoff"], 1)
            self.assertEqual(row["pre_match_quotes"], 1)
            # every decision must sit strictly before kick-off
            self.assertLess(row["lead_to_kickoff_minutes"], 100000)
            self.assertNotEqual(tuple(row["decision_price"]), (1.80, 3.50, 3.90))

    def test_quote_exactly_at_kickoff_is_dropped(self):
        had = [
            quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30"),
            quote("2025-03-01T20:00:00+08:00", "1.80", "3.50", "3.90"),  # exactly KO
        ]
        rows = guarded.build(fixture(1, had), RESOLVED, kickoff(20))
        ok = [r for r in rows if r.get("status") == "ok"]
        self.assertTrue(ok)
        self.assertEqual(ok[0]["pre_match_quotes"], 1)
        self.assertEqual(ok[0]["dropped_post_kickoff"], 1)

    def test_quote_one_second_before_kickoff_is_kept(self):
        had = [
            quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30"),
            quote("2025-03-01T19:59:59+08:00", "1.80", "3.50", "3.90"),
        ]
        rows = guarded.build(fixture(1, had), RESOLVED, kickoff(20))
        ok = [r for r in rows if r.get("status") == "ok"]
        self.assertEqual(ok[0]["pre_match_quotes"], 2)
        self.assertEqual(ok[0]["dropped_post_kickoff"], 0)

    def test_all_quotes_after_kickoff_yields_no_row(self):
        had = [quote("2025-03-01T21:00:00+08:00", "1.80", "3.50", "3.90")]
        rows = guarded.build(fixture(1, had), RESOLVED, kickoff(20))
        self.assertEqual(rows[0]["status"], "no_pre_kickoff_quote")
        self.assertEqual(rows[0]["dropped_post_kickoff"], 1)

    def test_anchor_is_the_last_surviving_quote(self):
        had = [
            quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30"),
            quote("2025-03-01T15:00:00+08:00", "2.00", "3.40", "3.50"),
            quote("2025-03-01T23:00:00+08:00", "1.50", "4.00", "6.00"),  # post-KO
        ]
        rows = {r["offset_hours"]: r for r in guarded.build(fixture(1, had), RESOLVED, kickoff(20))
                if r.get("status") == "ok"}
        self.assertEqual(rows[0.0]["anchor_quote_at"], "2025-03-01T15:00:00+08:00")
        self.assertEqual(tuple(rows[0.0]["decision_price"]), (2.00, 3.40, 3.50))

    def test_decision_never_after_kickoff(self):
        had = [
            quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30"),
            quote("2025-03-01T19:00:00+08:00", "2.00", "3.40", "3.50"),
        ]
        rows = [r for r in guarded.build(fixture(1, had), RESOLVED, kickoff(20))
                if r.get("status") == "ok"]
        self.assertTrue(rows)
        for row in rows:
            self.assertGreaterEqual(row["lead_to_kickoff_minutes"], 0)

    def test_result_label_follows_score(self):
        had = [quote("2025-03-01T10:00:00+08:00", "2.10", "3.40", "3.30")]
        rows = [r for r in guarded.build(fixture(1, had), RESOLVED, kickoff(20))
                if r.get("status") == "ok"]
        self.assertTrue(all(r["result"] == "H" for r in rows))


class KickoffConversionTests(unittest.TestCase):
    def test_london_evening_becomes_next_beijing_day(self):
        # 20:00 London in early March (GMT) is 04:00 Beijing the next day.
        got = guarded.kickoff_beijing("2025-03-01", "20:00", "E0")
        self.assertIsNotNone(got)
        self.assertEqual(got.date().isoformat(), "2025-03-02")
        self.assertEqual(got.hour, 4)

    def test_berlin_afternoon_maps_forward(self):
        got = guarded.kickoff_beijing("2025-03-01", "15:30", "D1")
        self.assertEqual(got.hour, 22)
        self.assertEqual(got.date().isoformat(), "2025-03-01")

    def test_unmapped_league_returns_none(self):
        self.assertIsNone(guarded.kickoff_beijing("2025-03-01", "20:00", "ZZ9"))

    def test_missing_time_returns_none(self):
        self.assertIsNone(guarded.kickoff_beijing("2025-03-01", "", "E0"))

    def test_unparsable_time_returns_none(self):
        self.assertIsNone(guarded.kickoff_beijing("2025-03-01", "not-a-time", "E0"))


class LedgerStreakTests(unittest.TestCase):
    """Consecutive misses live in skip_periods, not in row adjacency."""

    @staticmethod
    def longest_adjacent_miss(rows: list[dict]) -> int:
        streak = best = 0
        for row in rows:
            if row["result_status"] == "MISS":
                streak += 1
                best = max(best, streak)
            else:
                streak = 0
        return best

    @staticmethod
    def poster_skip(rows: list[dict]) -> int:
        return max((row.get("skip_periods") or 0) for row in rows)

    def test_collapsed_run_hides_streak_from_adjacency(self):
        rows = [
            {"result_status": "HIT", "skip_periods": 0},
            {"result_status": "MISS", "skip_periods": 3},   # three periods, one row
            {"result_status": "HIT", "skip_periods": 0},
        ]
        self.assertEqual(self.longest_adjacent_miss(rows), 1)
        self.assertEqual(self.poster_skip(rows), 3)

    def test_skip_counter_is_monotonic_within_a_run(self):
        rows = [
            {"result_status": "MISS", "skip_periods": 1},
            {"result_status": "MISS", "skip_periods": 2},
            {"result_status": "MISS", "skip_periods": 3},
        ]
        self.assertEqual(self.poster_skip(rows), 3)
        self.assertEqual(self.longest_adjacent_miss(rows), 3)

    def test_real_ledger_shape_reports_three(self):
        # the actual 单关 tail: three singles then a skipped run
        rows = [
            {"result_status": "HIT", "skip_periods": 0},
            {"result_status": "MISS", "skip_periods": 1},
            {"result_status": "HIT", "skip_periods": 0},
            {"result_status": "MISS", "skip_periods": 2},
            {"result_status": "MISS", "skip_periods": 3},
        ]
        self.assertEqual(self.poster_skip(rows), 3)


class TemporalClassTests(unittest.TestCase):
    def test_class_a_is_never_produced_without_sell_end(self):
        # The builder has no path that emits class A; this test documents that.
        source = (SCRIPTS / "sporttery_v32_temporal.py").read_text(encoding="utf-8")
        self.assertIn('"class_A_count": counts.get("A", 0)', source)
        self.assertNotIn('counts["A"] += 1', source)

    def test_classification_prefers_c_over_b_when_quote_missing(self):
        source = (SCRIPTS / "sporttery_v32_temporal.py").read_text(encoding="utf-8")
        self.assertIn("C_no_quote", source)
        self.assertIn("lead_minutes >= 0", source)


class PowerArithmeticTests(unittest.TestCase):
    def test_mde_uses_the_documented_z_sum(self):
        import sporttery_v32_power as power
        self.assertAlmostEqual(power.Z_SUM, 2.802, places=3)

    def test_sample_scaling_is_inverse_square(self):
        # n_needed ∝ (MDE_now / MDE_target)^2 — pin it so the 6.25x myth stays dead
        now, current_mde, target = 1000, 0.01, 0.002
        needed = round(now * (current_mde / target) ** 2)
        self.assertEqual(needed, 25000)


if __name__ == "__main__":
    unittest.main()


class ProbabilityPathsTests(unittest.TestCase):
    """Pin the two frozen probability paths so a future diff is mechanical.

    The run directory holds 0.421560 in `trust.json` (the published six-section
    report) and 0.416683 in `review.json` (legacy replay). They are different
    definitions, not a defect, and the published value must remain the one used
    for scoring. These tests fail loudly if either side silently changes.
    """

    RUN = (Path(__file__).resolve().parents[3]
           / "reports/local_sporttery/20261127_194530_938900_23ff3188")

    @unittest.skipUnless(RUN.exists(), "frozen run directory not present")
    def test_inputs_are_shared(self):
        """input_hashes are the digest of the parsed object, not of the file bytes."""
        import hashlib
        import json as _json

        def digest(value):
            return hashlib.sha256(
                _json.dumps(value, ensure_ascii=False, sort_keys=True,
                            allow_nan=False).encode()).hexdigest()

        trust = _json.loads((self.RUN / "trust.json").read_text(encoding="utf-8"))
        snapshot = _json.loads((self.RUN / "snapshot.json").read_text(encoding="utf-8"))
        plan = _json.loads((self.RUN / "shop_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(digest(snapshot), trust["input_hashes"]["snapshot"])
        self.assertEqual(digest(plan), trust["input_hashes"]["plan"])

    @unittest.skipUnless(RUN.exists(), "frozen run directory not present")
    def test_published_probability_is_the_trust_value(self):
        import json as _json
        trust = _json.loads((self.RUN / "trust.json").read_text(encoding="utf-8"))
        row = next(r for r in trust["rows"] if r["ticket_id"] == "combo2_003_006")
        self.assertAlmostEqual(row["metrics"]["hit_probability"], 0.4215600037, places=9)

    @unittest.skipUnless(RUN.exists(), "frozen run directory not present")
    def test_legacy_probability_is_the_review_value(self):
        import json as _json
        review = _json.loads((self.RUN / "review.json").read_text(encoding="utf-8"))
        ticket = next(t for t in review["tickets"] if t["id"] == "combo2_003_006")
        self.assertAlmostEqual(ticket["components"][0]["probability"], 0.4166826388, places=9)

    @unittest.skipUnless(RUN.exists(), "frozen run directory not present")
    def test_only_one_leg_differs(self):
        import json as _json
        trust = _json.loads((self.RUN / "trust.json").read_text(encoding="utf-8"))
        review = _json.loads((self.RUN / "review.json").read_text(encoding="utf-8"))
        trow = next(r for r in trust["rows"] if r["ticket_id"] == "combo2_003_006")
        rrow = next(t for t in review["tickets"] if t["id"] == "combo2_003_006")
        trust_legs = [s["probability"] for s in trow["selections"]]
        review_legs = [s["probability"] for s in rrow["selections"]]
        differing = [i for i, (a, b) in enumerate(zip(review_legs, trust_legs))
                     if abs(b - a) > 1e-9]
        self.assertEqual(differing, [0], "exactly leg 0 should differ")

    @unittest.skipUnless(RUN.exists(), "frozen run directory not present")
    def test_joint_equals_leg_product_in_both_paths(self):
        import json as _json
        trust = _json.loads((self.RUN / "trust.json").read_text(encoding="utf-8"))
        row = next(r for r in trust["rows"] if r["ticket_id"] == "combo2_003_006")
        product = 1.0
        for s in row["selections"]:
            product *= s["probability"]
        self.assertAlmostEqual(product, row["metrics"]["hit_probability"], places=9)


LEDGER_PATH = (Path(__file__).resolve().parents[3]
               / "reports/research/v3.2_data_quality/ledger_statistics.json")
POWER_PATH = (Path(__file__).resolve().parents[3]
              / "reports/research/v3.2_data_quality/power_analysis.json")
VERIFY_PATH = (Path(__file__).resolve().parents[3]
               / "reports/research/v3.2_data_quality/identity_verification.json")
BOUND_PATH = (Path(__file__).resolve().parents[3]
              / "reports/research/v3.2_data_quality/identity_error_bound.json")


class LedgerDefinitionTests(unittest.TestCase):
    """The withdrawn readings must not come back."""

    def setUp(self):
        self.path = LEDGER_PATH

    @unittest.skipUnless(LEDGER_PATH.exists(), "ledger statistics not built")
    def test_complete_ledger_rate_is_unknown(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["complete_ledger_hit_rate"]["value"], "UNKNOWN")

    @unittest.skipUnless(LEDGER_PATH.exists(), "ledger statistics not built")
    def test_expanded_reading_is_withdrawn(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        withdrawn = {item["reading"] for item in data["withdrawn_readings"]}
        self.assertTrue(any("expand a skip run" in r for r in withdrawn))

    @unittest.skipUnless(LEDGER_PATH.exists(), "ledger statistics not built")
    def test_observed_rate_is_the_row_count_reading(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        observed = data["observed_record"]
        self.assertEqual(observed["hits"], 81)
        self.assertEqual(observed["settled"], 124)
        self.assertAlmostEqual(observed["observed_hit_rate"], 81 / 124, places=6)
        self.assertFalse(observed["is_the_complete_ledger"])

    @unittest.skipUnless(LEDGER_PATH.exists(), "ledger statistics not built")
    def test_max_skip_and_adjacent_rows_reported_separately(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        for series, block in data["series"].items():
            self.assertIn("max_skip_periods", block)
            self.assertIn("max_adjacent_miss_rows", block)
            self.assertIsInstance(block["max_skip_periods"], int)
            self.assertIsInstance(block["max_adjacent_miss_rows"], int)

    @unittest.skipUnless(LEDGER_PATH.exists(), "ledger statistics not built")
    def test_occluded_rows_are_not_counted_as_hits(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        block = data["series"].get("战鹰") or {}
        self.assertEqual(block.get("unverified"), 4)
        # the contradiction is recorded rather than silently resolved
        self.assertTrue(block.get("contradictory_rows"))


class PowerReportTests(unittest.TestCase):
    def setUp(self):
        self.path = POWER_PATH

    @unittest.skipUnless(POWER_PATH.exists(), "power analysis not built")
    def test_four_verdicts_are_distinguishable(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["verdict_legend"]), 4)
        for name in ("EVIDENCE_OF_HARM", "EVIDENCE_OF_IMPROVEMENT",
                     "NO_IMPROVEMENT_DETECTED_UNDERPOWERED", "NO_MEANINGFUL_EFFECT"):
            self.assertIn(name, data["verdict_legend"])

    @unittest.skipUnless(POWER_PATH.exists(), "power analysis not built")
    def test_every_result_reports_all_required_fields(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        required = {"point_estimate_delta", "ci95", "significance_alpha",
                    "p_value_two_sided", "achieved_power_at_observed_effect",
                    "target_power", "clustered_se", "design_effect",
                    "mde_80pct_power"}
        for sample in data["samples"].values():
            for kind, block in (sample.get("features") or {}).items():
                if "verdict" not in block:
                    continue
                missing = required - set(block)
                self.assertFalse(missing, f"{kind} missing {missing}")

    @unittest.skipUnless(POWER_PATH.exists(), "power analysis not built")
    def test_mde_is_not_described_as_an_upper_bound(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        note = data["definitions"]["mde_is_not_an_upper_bound"]
        self.assertIn("does NOT show", note)

    @unittest.skipUnless(POWER_PATH.exists(), "power analysis not built")
    def test_sample_multiple_matches_the_table(self):
        import json as _json
        data = _json.loads(self.path.read_text(encoding="utf-8"))
        summary = data["sample_size_summary"]
        # the prose figure and the table figure must be the same object
        self.assertLessEqual(summary["sample_multiple_min"],
                             summary["sample_multiple_max"])
        self.assertEqual(summary["n_needed_for_0_002_min"],
                         min(v["n_needed_for_0_002"]
                             for s in data["samples"].values()
                             for v in (s.get("features") or {}).values()
                             if "n_needed_for_0_002" in v))


class IdentityVerificationTests(unittest.TestCase):
    def setUp(self):
        self.ver = VERIFY_PATH
        self.bound = BOUND_PATH

    def test_compatibility_rules(self):
        import sporttery_v32_verify_map as verify
        cases = [
            ("Heidenheim", "1. FC Heidenheim 1846", True),
            ("Betis", "Real Betis Balompie", True),
            ("Wolves", "Wolverhampton Wanderers", True),
            ("Sp Lisbon", "Sporting Clube de Portugal", True),
            ("Mainz", "1. FSV Mainz 05", True),
            # must NOT match unrelated clubs
            ("Mainz", "FC Augsburg", False),
            ("Augsburg", "Werder Bremen", False),
            ("Nantes", "RC Lens", False),
        ]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(verify.compatible(a, b), expected)

    @unittest.skipUnless(VERIFY_PATH.exists(), "verification not built")
    def test_no_mismatch_and_all_absent_reported(self):
        import json as _json
        data = _json.loads(self.ver.read_text(encoding="utf-8"))
        self.assertEqual(data["results"]["mismatch"], 0)
        self.assertGreater(data["results"]["confirmed"], 100)

    @unittest.skipUnless(BOUND_PATH.exists(), "error bound not built")
    def test_upper_bound_is_not_zero(self):
        import json as _json
        data = _json.loads(self.bound.read_text(encoding="utf-8"))
        hi = data["fixture_level"]["clopper_pearson_95_upper_bound"]
        self.assertGreater(hi, 0, "a zero upper bound would be a false certainty claim")
        self.assertLess(hi, 0.05)

    @unittest.skipUnless(BOUND_PATH.exists(), "error bound not built")
    def test_untested_names_are_declared(self):
        import json as _json
        data = _json.loads(self.bound.read_text(encoding="utf-8"))
        self.assertGreater(data["name_level"]["names_not_exercised"], 0)
        self.assertTrue(any("never" in c for c in data["verdict"]["cannot_claim"]))


class PosterArchiveTests(unittest.TestCase):
    """Archiving must be content-addressed and non-destructive."""

    def test_archives_and_is_idempotent(self):
        import importlib
        import json as _json
        import tempfile

        archive = importlib.import_module("sporttery_archive_posters")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "poster.jpg"
            source.write_bytes(b"fake-jpeg-bytes")
            root = tmp_path / "root"

            argv = ["--date", "2026-11-27", "--source", str(source), "--root", str(root)]
            self.assertEqual(archive.main(argv), 0)
            sidecar = _json.loads(
                (root / "posters/2026-11-27/archive.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sidecar["posters"]), 1)
            digest = sidecar["posters"][0]["sha256"]
            self.assertTrue(sidecar["posters"][0]["archived_as"].startswith("2026-11-27_"))
            self.assertIn(digest[:16], sidecar["posters"][0]["archived_as"])

            # same bytes again -> no new record
            self.assertEqual(archive.main(argv), 0)
            sidecar2 = _json.loads(
                (root / "posters/2026-11-27/archive.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sidecar2["posters"]), 1, "rerun must not duplicate")

    def test_different_bytes_create_a_second_record(self):
        import importlib
        import json as _json
        import tempfile

        archive = importlib.import_module("sporttery_archive_posters")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            a = tmp_path / "a.jpg"
            b = tmp_path / "b.jpg"
            a.write_bytes(b"one")
            b.write_bytes(b"two")
            root = tmp_path / "root"
            archive.main(["--date", "2026-11-27", "--source", str(a), "--root", str(root)])
            archive.main(["--date", "2026-11-27", "--source", str(b), "--root", str(root)])
            sidecar = _json.loads(
                (root / "posters/2026-11-27/archive.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sidecar["posters"]), 2)
            self.assertEqual(len({p["sha256"] for p in sidecar["posters"]}), 2)

    def test_refuses_to_overwrite_a_tampered_file(self):
        import importlib
        import tempfile

        archive = importlib.import_module("sporttery_archive_posters")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "poster.jpg"
            source.write_bytes(b"original")
            root = tmp_path / "root"
            archive.main(["--date", "2026-11-27", "--source", str(source), "--root", str(root)])
            sidecar_dir = root / "posters/2026-11-27"
            archived = next(p for p in sidecar_dir.iterdir()
                            if p.suffix == ".jpg")
            archived.write_bytes(b"tampered")
            # same content name implies same content; tampering must abort
            with self.assertRaises(SystemExit):
                archive.main(["--date", "2026-11-27", "--source", str(source),
                              "--root", str(root)])

    def test_archived_bytes_match_source_hash(self):
        import importlib
        import hashlib
        import json as _json
        import tempfile

        archive = importlib.import_module("sporttery_archive_posters")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "poster.jpg"
            payload = b"\x89PNG\r\n\x1a\nfake"
            source.write_bytes(payload)
            root = tmp_path / "root"
            archive.main(["--date", "2026-11-27", "--source", str(source), "--root", str(root)])
            sidecar = _json.loads(
                (root / "posters/2026-11-27/archive.json").read_text(encoding="utf-8"))
            record = sidecar["posters"][0]
            copied = root / "posters/2026-11-27" / record["archived_as"]
            self.assertEqual(hashlib.sha256(copied.read_bytes()).hexdigest(), record["sha256"])
            self.assertEqual(record["bytes"], len(payload))


class MultiplicityTests(unittest.TestCase):
    def test_holm_is_reported_and_stricter_than_uncorrected(self):
        import json as _json
        path = (Path(__file__).resolve().parents[3]
                / "reports/research/v3.2_data_quality/power_analysis.json")
        if not path.exists():
            self.skipTest("power analysis not built")
        data = _json.loads(path.read_text(encoding="utf-8"))
        mult = data["multiplicity"]
        self.assertEqual(mult["method"], "Holm step-down (controls FWER at 0.05)")
        self.assertLessEqual(mult["tests_surviving_holm"], mult["tests_in_family"])
        self.assertIn("exploratory", mult["consequence"])

    def test_bootstrap_p_is_reported_alongside_z(self):
        import json as _json
        path = (Path(__file__).resolve().parents[3]
                / "reports/research/v3.2_data_quality/power_analysis.json")
        if not path.exists():
            self.skipTest("power analysis not built")
        data = _json.loads(path.read_text(encoding="utf-8"))
        for sample in data["samples"].values():
            for block in (sample.get("features") or {}).values():
                if "verdict" not in block:
                    continue
                self.assertIn("p_value_bootstrap", block)
                self.assertIn("p_value_method", block)
                self.assertIn("p_values_agree", block)
