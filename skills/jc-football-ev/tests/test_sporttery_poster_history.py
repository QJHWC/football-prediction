"""Poster history ledger: PENDING -> HIT/MISS, advertised return vs actual receipt.

Rules under test come from the 2026-11-27 producer clarification:
  * stake_yuan is money actually staked.
  * advertised gross return is what the poster shows BEFORE kickoff if the
    ticket hits, principal included. It is NOT money received and NOT a
    probability-weighted expectation.
  * "中" = HIT, a bare number = MISS with that many skipped periods, "期待" =
    PENDING.
  * Settlement updates the SAME record; it never appends a second purchase.
  * HIT without a receipt reconstructs from the poster and must be labelled
    ESTIMATED_RECONSTRUCTED, never VERIFIED_ACTUAL.
  * MISS returns exactly 0 by rule.
"""

import copy
import sys
import unittest
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_poster_history as history
sys.path.pop(0)

ANCHOR = date(2026, 11, 27)


def row(result, *, date_text="11月26日", stake=1000, gross=1900, selection="005 2/3球",
        occluded=False, **extra):
    base = dict(date=date_text, selection_raw=selection, stake_raw=stake,
                gross_raw=gross, result_raw=result, occluded=occluded)
    base.update(extra)
    return base


class DateParsing(unittest.TestCase):
    def test_month_day_parses_against_anchor(self):
        self.assertEqual(history.parse_poster_date("11月26日", ANCHOR), date(2026, 11, 26))

    def test_future_month_rolls_back_a_year(self):
        self.assertEqual(history.parse_poster_date("12月31日", ANCHOR), date(2025, 12, 31))

    def test_garbage_is_rejected_not_guessed(self):
        for bad in ("", None, "昨天", "2026-11-26", "11-26", "11月"):
            with self.assertRaises(ValueError):
                history.parse_poster_date(bad, ANCHOR)

    def test_impossible_calendar_date_is_rejected(self):
        with self.assertRaises(ValueError):
            history.parse_poster_date("2月30日", ANCHOR)


class ResultClassification(unittest.TestCase):
    def test_hit(self):
        self.assertEqual(history.classify("中")["result_status"], history.STATUS_HIT)
        self.assertEqual(history.classify("中")["skip_periods"], 0)

    def test_pending(self):
        out = history.classify("期待")
        self.assertEqual(out["result_status"], history.STATUS_PENDING)
        self.assertIsNone(out["skip_periods"])

    def test_numeric_miss_records_skip_periods(self):
        for raw in ("1", "4", "8", 4):
            out = history.classify(raw)
            self.assertEqual(out["result_status"], history.STATUS_MISS)
            self.assertEqual(out["skip_periods"], int(raw))

    def test_zero_skips_is_not_a_miss_marker(self):
        with self.assertRaises(ValueError):
            history.classify("0")

    def test_unknown_token_is_rejected(self):
        for bad in ("未中", "输", "喷", "", None):
            with self.assertRaises(ValueError):
                history.classify(bad)

    def test_occluded_rows_never_enter_statistics(self):
        out = history.classify("中", occluded=True)
        self.assertEqual(out["result_status"], history.STATUS_UNVERIFIED)
        self.assertIsNotNone(out["exclusion"])


class RecordShape(unittest.TestCase):
    def test_required_fields_present(self):
        rec = history.normalize_row("战鹰", row("中"))
        for field in ("record_key", "series", "date_text", "record_date",
                      "selection_raw", "stake_yuan", "advertised_gross_return_yuan",
                      "advertised_net_profit_yuan", "result_raw", "result_status",
                      "skip_periods", "actual_gross_return_yuan", "return_basis",
                      "settlement_date", "first_seen_at", "result_updated_at",
                      "revisions"):
            self.assertIn(field, rec)

    def test_advertised_net_profit_is_gross_minus_stake(self):
        rec = history.normalize_row("战鹰", row("中", stake=1000, gross=1900))
        self.assertEqual(rec["stake_yuan"], 1000)
        self.assertEqual(rec["advertised_gross_return_yuan"], 1900)
        self.assertEqual(rec["advertised_net_profit_yuan"], 900)

    def test_advertised_return_is_not_an_expectation(self):
        rec = history.normalize_row("战鹰", row("中"))
        self.assertFalse(rec["is_probability_weighted_expectation"])
        for forbidden in ("expected_value_yuan", "ev", "probability"):
            self.assertNotIn(forbidden, rec)

    def test_stake_and_gross_must_be_positive_integers(self):
        for bad in (None, 0, -1, 1.5, "1000", True):
            with self.assertRaises(ValueError):
                history.normalize_row("战鹰", row("中", stake=bad))

    def test_nonzero_handicap_free_row_keeps_raw_selection(self):
        rec = history.normalize_row("3.0", row("中", selection="002让胜+006胜"))
        self.assertEqual(rec["selection_raw"], "002让胜+006胜")


class SettlementSemantics(unittest.TestCase):
    def test_hit_without_receipt_is_estimated_not_verified(self):
        rec = history.normalize_row("战鹰", row("中"))
        self.assertEqual(rec["return_basis"], history.BASIS_ESTIMATED)
        self.assertIsNone(rec["actual_gross_return_yuan"])

    def test_verified_hit_requires_a_receipt_digest(self):
        good = row("中", receipt_sha256="a" * 64, actual_gross_return_yuan=1900)
        rec = history.normalize_row("战鹰", good)
        self.assertEqual(rec["return_basis"], history.BASIS_VERIFIED)
        self.assertEqual(rec["actual_gross_return_yuan"], 1900)
        for broken in (row("中", actual_gross_return_yuan=1900),
                       row("中", receipt_sha256="a" * 64),
                       row("中", receipt_sha256="nothex", actual_gross_return_yuan=1900)):
            with self.assertRaises(ValueError):
                history.normalize_row("战鹰", broken)

    def test_miss_returns_zero_by_rule(self):
        rec = history.normalize_row("战鹰", row("4"))
        self.assertEqual(rec["actual_gross_return_yuan"], 0)
        self.assertEqual(rec["return_basis"], history.BASIS_RULE_ZERO)
        self.assertEqual(history.net_yuan(rec), -1000)

    def test_miss_may_not_claim_a_positive_return(self):
        with self.assertRaises(ValueError):
            history.normalize_row("战鹰", row("4", actual_gross_return_yuan=500))

    def test_pending_has_no_return_and_no_settlement_date(self):
        rec = history.normalize_row("战鹰", row("期待"))
        self.assertIsNone(rec["actual_gross_return_yuan"])
        self.assertIsNone(rec["settlement_date"])
        self.assertIsNone(rec["return_basis"])

    def test_pending_may_not_carry_actual_money(self):
        with self.assertRaises(ValueError):
            history.normalize_row("战鹰", row("期待", actual_gross_return_yuan=0))


class NetYield(unittest.TestCase):
    def test_net_uses_estimate_only_for_hits(self):
        hit = history.normalize_row("战鹰", row("中", stake=1000, gross=1900))
        miss = history.normalize_row("战鹰", row("4", stake=1000, gross=1900))
        pending = history.normalize_row("战鹰", row("期待", stake=1000, gross=1900))
        self.assertEqual(history.net_yuan(hit), 900)
        self.assertEqual(history.net_yuan(miss), -1000)
        self.assertIsNone(history.net_yuan(pending))


class SameRecordUpdate(unittest.TestCase):
    def test_pending_to_hit_is_one_record_two_revisions(self):
        before = history.normalize_row("战鹰", row("期待", date_text="11月26日"),
                                       first_seen_at="2026-11-26T12:00:00+00:00")
        after = history.normalize_row("战鹰", row("中", date_text="11月26日"),
                                      first_seen_at="2026-11-27T12:00:00+00:00")
        merged = history.merge_records([before, after])
        self.assertEqual(len(merged), 1)
        rec = merged[0]
        self.assertEqual(rec["result_status"], history.STATUS_HIT)
        self.assertEqual(rec["advertised_gross_return_yuan"], 1900)
        self.assertEqual(rec["first_seen_at"], "2026-11-26T12:00:00+00:00")
        self.assertEqual(rec["result_updated_at"], "2026-11-27T12:00:00+00:00")
        self.assertEqual([r["result_status"] for r in rec["revisions"]],
                         [history.STATUS_PENDING, history.STATUS_HIT])

    def test_settlement_never_overwrites_the_advertised_return(self):
        before = history.normalize_row("战鹰", row("期待", gross=1900))
        after = history.normalize_row("战鹰", row("中", gross=1234))
        rec = history.merge_records([before, after])[0]
        self.assertEqual(rec["advertised_gross_return_yuan"], 1900)
        self.assertEqual(rec["advertised_net_profit_yuan"], 900)
        self.assertTrue(any(c["field"] == "advertised_gross_return_yuan"
                            for c in rec["conflicts"]))

    def test_settlement_never_overwrites_the_stake(self):
        before = history.normalize_row("战鹰", row("期待", stake=1000))
        after = history.normalize_row("战鹰", row("中", stake=2000))
        rec = history.merge_records([before, after])[0]
        self.assertEqual(rec["stake_yuan"], 1000)
        self.assertTrue(rec["conflicts"])

    def test_conflicting_settlements_are_refused(self):
        hit = history.normalize_row("战鹰", row("中"))
        miss = history.normalize_row("战鹰", row("4"))
        with self.assertRaises(ValueError):
            history.merge_records([hit, miss])

    def test_miss_to_miss_with_different_skip_periods_is_a_conflict(self):
        with self.assertRaises(ValueError):
            history.merge_records([history.normalize_row("战鹰", row("4")),
                                   history.normalize_row("战鹰", row("5"))])

    def test_same_result_repeated_is_idempotent(self):
        one = history.normalize_row("战鹰", row("中"))
        merged = history.merge_records([copy.deepcopy(one), copy.deepcopy(one)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["result_status"], history.STATUS_HIT)

    def test_distinct_series_on_the_same_day_stay_distinct(self):
        a = history.normalize_row("战鹰", row("中", selection="005 2/3球"))
        b = history.normalize_row("高进球", row("中", selection="004/3.4球"))
        self.assertEqual(len(history.merge_records([a, b])), 2)


class SummaryMetrics(unittest.TestCase):
    def records(self):
        return [
            history.normalize_row("战鹰", row("中", date_text="11月25日", gross=1600)),
            history.normalize_row("战鹰", row("中", date_text="11月24日", gross=1800)),
            history.normalize_row("战鹰", row("2", date_text="11月23日")),
            history.normalize_row("战鹰", row("1", date_text="11月22日")),
            history.normalize_row("战鹰", row("期待", date_text="11月27日")),
            history.normalize_row("战鹰", row("中", date_text="11月11日", occluded=True)),
        ]

    def test_pending_and_unverified_are_excluded(self):
        out = history.summarize(self.records())
        self.assertEqual(out["counts"]["settled"], 4)
        self.assertEqual(out["counts"]["pending"], 1)
        self.assertEqual(out["counts"]["unverified"], 1)

    def test_hit_rate_uses_settled_rows_only(self):
        out = history.summarize(self.records())
        self.assertAlmostEqual(out["hit_rate"]["value"], 0.5)
        self.assertEqual(out["hit_rate"]["denominator"], 4)
        self.assertEqual(out["hit_rate"]["numerator"], 2)

    def test_reconstructed_roi_uses_advertised_return_for_hits(self):
        out = history.summarize(self.records())
        # 600 + 800 - 1000 - 1000 over 4000 staked
        self.assertAlmostEqual(out["reconstructed_roi"]["net_yuan"], -600)
        self.assertAlmostEqual(out["reconstructed_roi"]["staked_yuan"], 4000)
        self.assertAlmostEqual(out["reconstructed_roi"]["value"], -0.15)
        self.assertEqual(out["reconstructed_roi"]["basis"], history.BASIS_ESTIMATED)

    def test_verified_roi_is_not_available_without_receipts(self):
        out = history.summarize(self.records())
        self.assertIsNone(out["verified_roi"]["value"])
        self.assertEqual(out["verified_roi"]["status"], "NOT_AVAILABLE")

    def test_verified_roi_computes_when_receipts_exist(self):
        receipts = [
            history.normalize_row("战鹰", row("中", date_text="11月25日", gross=1600,
                                              receipt_sha256="b" * 64,
                                              actual_gross_return_yuan=1500)),
            history.normalize_row("战鹰", row("2", date_text="11月23日")),
        ]
        out = history.summarize(receipts)
        self.assertEqual(out["verified_roi"]["status"], "AVAILABLE")
        self.assertAlmostEqual(out["verified_roi"]["net_yuan"], 500)
        self.assertAlmostEqual(out["verified_roi"]["value"], 0.5)
        self.assertEqual(out["verified_roi"]["denominator"], 1)

    def test_three_metrics_are_distinct_objects(self):
        out = history.summarize(self.records())
        self.assertIsNot(out["hit_rate"], out["reconstructed_roi"])
        self.assertIsNot(out["reconstructed_roi"], out["verified_roi"])
        for key in ("hit_rate", "reconstructed_roi", "verified_roi"):
            self.assertIn("definition", out[key])

    def test_summary_never_reports_a_probability_weighted_expectation(self):
        out = history.summarize(self.records())
        self.assertFalse(out["is_probability_weighted_expectation"])
        blob = repr(out).lower()
        for forbidden in ("expected_value", "'ev'", "kelly"):
            self.assertNotIn(forbidden, blob)

    def test_empty_input_is_not_zero_performance(self):
        out = history.summarize([])
        self.assertEqual(out["hit_rate"]["value"], None)
        self.assertEqual(out["reconstructed_roi"]["value"], None)
        self.assertEqual(out["counts"]["settled"], 0)

    def test_all_pending_is_not_zero_performance(self):
        out = history.summarize([history.normalize_row("战鹰", row("期待"))])
        self.assertIsNone(out["hit_rate"]["value"])
        self.assertIsNone(out["reconstructed_roi"]["value"])

    def test_per_series_breakdown(self):
        out = history.summarize(self.records())
        self.assertIn("战鹰", out["by_series"])
        self.assertEqual(out["by_series"]["战鹰"]["counts"]["settled"], 4)

    def test_skip_periods_are_aggregated_from_misses(self):
        out = history.summarize(self.records())
        self.assertEqual(out["skip_periods"]["total"], 3)
        self.assertEqual(out["skip_periods"]["max"], 2)
        self.assertEqual(out["skip_periods"]["miss_rows"], 2)
        self.assertIn("not a miss tally", out["skip_periods"]["warning"])


class LedgerRoundTrip(unittest.TestCase):
    def test_loads_the_raw_transcription_shape(self):
        raw = {"series": {"战鹰": [row("中", date_text="11月25日"),
                                   row("4", date_text="11月24日"),
                                   row("期待", date_text="11月27日")]}}
        records = history.build_records(raw, ANCHOR)
        self.assertEqual(len(records), 3)
        self.assertEqual({r["result_status"] for r in records},
                         {history.STATUS_HIT, history.STATUS_MISS, history.STATUS_PENDING})

    def test_rejects_a_ledger_without_series(self):
        with self.assertRaises(ValueError):
            history.build_records({"rows": []}, ANCHOR)

    def test_json_round_trip_preserves_dates(self):
        records = history.build_records({"series": {"战鹰": [row("中")]}}, ANCHOR)
        decoded = history.loads(history.dumps(records))
        self.assertEqual(decoded[0]["record_date"], records[0]["record_date"])
        self.assertEqual(decoded[0], records[0])


class RealPosterLedger(unittest.TestCase):
    """Regression against the actual 2026-11-27 transcription, when present."""

    LEDGER = (Path(__file__).resolve().parents[3] / "data/local_sporttery"
              / "2026-11-27_history_ledger.json")

    def setUp(self):
        if not self.LEDGER.exists():
            self.skipTest("frozen poster ledger not present in this checkout")
        import json
        self.raw = json.loads(self.LEDGER.read_text(encoding="utf-8"))
        self.records = history.build_records(self.raw, ANCHOR)

    def test_every_row_becomes_exactly_one_record(self):
        total = sum(len(rows) for rows in self.raw["series"].values())
        self.assertEqual(len(self.records), total)
        self.assertEqual(len({r["record_key"] for r in self.records}), total)

    def test_three_statuses_all_appear(self):
        seen = {r["result_status"] for r in self.records}
        self.assertEqual(seen, {history.STATUS_HIT, history.STATUS_MISS,
                                history.STATUS_PENDING, history.STATUS_UNVERIFIED})

    def test_only_hits_carry_the_reconstructed_basis(self):
        for record in self.records:
            if record["result_status"] == history.STATUS_HIT:
                self.assertEqual(record["return_basis"], history.BASIS_ESTIMATED)
                self.assertIsNone(record["actual_gross_return_yuan"])
            elif record["result_status"] == history.STATUS_MISS:
                self.assertEqual(record["return_basis"], history.BASIS_RULE_ZERO)
                self.assertEqual(record["actual_gross_return_yuan"], 0)
            else:
                self.assertIsNone(record["return_basis"])
                self.assertIsNone(record["actual_gross_return_yuan"])

    def test_no_row_claims_verified_money(self):
        self.assertTrue(all(r["return_basis"] != history.BASIS_VERIFIED
                            for r in self.records))

    def test_occluded_rows_stay_out_of_the_tally(self):
        occluded = [r for r in self.records if r["result_status"] == history.STATUS_UNVERIFIED]
        self.assertTrue(occluded)
        out = history.summarize(self.records)
        self.assertEqual(out["counts"]["unverified"], len(occluded))
        self.assertEqual(out["counts"]["settled"] + out["counts"]["pending"]
                         + out["counts"]["unverified"], out["counts"]["total"])

    def test_miss_tokens_cover_the_observed_skip_range(self):
        periods = {r["skip_periods"] for r in self.records
                   if r["result_status"] == history.STATUS_MISS}
        self.assertTrue(periods)
        self.assertTrue(all(1 <= p <= 8 for p in periods), periods)

    def test_pending_rows_are_the_open_today_rows(self):
        pending = [r for r in self.records if r["result_status"] == history.STATUS_PENDING]
        self.assertTrue(pending)
        for record in pending:
            self.assertEqual(record["result_raw"], history.PENDING_TOKEN)
            self.assertIsNone(record["settlement_date"])

    def test_summary_matches_hand_tally(self):
        out = history.summarize(self.records)
        hits = sum(1 for r in self.records if r["result_status"] == history.STATUS_HIT)
        staked = sum(r["stake_yuan"] for r in self.records
                     if r["result_status"] in history.SETTLED)
        net = sum(history.net_yuan(r) for r in self.records
                  if r["result_status"] in history.SETTLED)
        self.assertEqual(out["hit_rate"]["numerator"], hits)
        self.assertEqual(out["reconstructed_roi"]["staked_yuan"], staked)
        self.assertEqual(out["reconstructed_roi"]["net_yuan"], net)
        self.assertAlmostEqual(out["reconstructed_roi"]["value"], net / staked)
        self.assertEqual(out["verified_roi"]["status"], "NOT_AVAILABLE")


class NextDayUpdate(unittest.TestCase):
    """The 2026-11-28 re-upload settles yesterday's PENDING rows in place."""

    def setUp(self):
        self.yesterday = [
            history.normalize_row("战鹰", row("期待", date_text="11月27日", gross=1900),
                                  first_seen_at="2026-11-27T11:33:21+00:00"),
            history.normalize_row("2.0", row("期待", date_text="11月27日", gross=2000),
                                  first_seen_at="2026-11-27T11:33:21+00:00"),
            history.normalize_row("高进球", row("期待", date_text="11月27日", gross=1900),
                                  first_seen_at="2026-11-27T11:33:21+00:00"),
        ]

    def test_pending_hit_and_miss_settle_without_new_records(self):
        settled = [
            history.normalize_row("战鹰", row("中", date_text="11月27日", gross=1900),
                                  first_seen_at="2026-11-28T10:00:00+00:00"),
            history.normalize_row("2.0", row("2", date_text="11月27日", gross=2000),
                                  first_seen_at="2026-11-28T10:00:00+00:00"),
            history.normalize_row("高进球", row("期待", date_text="11月27日", gross=1900),
                                  first_seen_at="2026-11-28T10:00:00+00:00"),
        ]
        merged = history.merge_records(self.yesterday + settled)
        self.assertEqual(len(merged), 3)
        by = {r["series"]: r for r in merged}
        self.assertEqual(by["战鹰"]["result_status"], history.STATUS_HIT)
        self.assertEqual(by["战鹰"]["advertised_gross_return_yuan"], 1900)
        self.assertEqual(by["战鹰"]["revisions"][-1]["at"], "2026-11-28T10:00:00+00:00")
        self.assertEqual(by["2.0"]["result_status"], history.STATUS_MISS)
        self.assertEqual(by["2.0"]["skip_periods"], 2)
        self.assertEqual(by["2.0"]["actual_gross_return_yuan"], 0)
        self.assertEqual(by["2.0"]["advertised_gross_return_yuan"], 2000)
        self.assertEqual(by["高进球"]["result_status"], history.STATUS_PENDING)

    def test_first_seen_at_stays_the_original_upload(self):
        settled = [history.normalize_row("战鹰", row("中", date_text="11月27日"),
                                         first_seen_at="2026-11-28T10:00:00+00:00")]
        rec = history.merge_records(self.yesterday + settled)[0]
        self.assertEqual(rec["first_seen_at"], "2026-11-27T11:33:21+00:00")

    def test_settled_summary_is_updated_but_stake_is_not(self):
        settled = [
            history.normalize_row("战鹰", row("中", date_text="11月27日", gross=1900)),
            history.normalize_row("2.0", row("2", date_text="11月27日", gross=2000)),
        ]
        out = history.summarize(self.yesterday + settled)
        self.assertEqual(out["counts"]["settled"], 2)
        self.assertEqual(out["counts"]["pending"], 1)
        self.assertEqual(out["reconstructed_roi"]["staked_yuan"], 2000)
        self.assertEqual(out["reconstructed_roi"]["net_yuan"], 900 - 1000)

    def test_miss_then_hit_is_refused(self):
        hit = history.normalize_row("2.0", row("中", date_text="11月27日"))
        miss = history.normalize_row("2.0", row("2", date_text="11月27日"))
        with self.assertRaises(ValueError):
            history.merge_records([hit, miss])


class SeriesAnalytics(unittest.TestCase):
    def build(self, spec):
        return [history.normalize_row("战鹰", row(result, date_text=day))
                for day, result in spec]

    def test_recent_windows_use_date_order_and_flag_partial(self):
        records = self.build([("11月1日", "中"), ("11月2日", "中"), ("11月3日", "1")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["recent"][5]["rows"], 3)
        self.assertEqual(a["recent"][5]["sample_status"], "PARTIAL(3/5)")
        self.assertAlmostEqual(a["recent"][5]["hit_rate"], 2 / 3)
        self.assertAlmostEqual(a["recent"][5]["roi"],
                               (900 + 900 - 1000) / 3000)
        self.assertEqual(a["recent"][5]["from_date"], "2026-11-01")
        self.assertEqual(a["recent"][5]["to_date"], "2026-11-03")

    def test_windows_ignore_upload_order(self):
        records = self.build([("11月3日", "1"), ("11月1日", "中"), ("11月2日", "中")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["recent"][5]["to_date"], "2026-11-03")
        self.assertAlmostEqual(a["recent"][5]["hit_rate"], 2 / 3)

    def test_average_multiple_is_hit_only(self):
        records = self.build([("11月1日", "中"), ("11月2日", "4")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertAlmostEqual(a["average_multiple"], 1.9)
        self.assertAlmostEqual(a["average_gross_return_yuan"], 1900)

    def test_miss_streak_is_counted_not_summed_from_skip_numbers(self):
        records = self.build([("11月1日", "8"), ("11月2日", "8"), ("11月3日", "中"),
                              ("11月4日", "1")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["max_consecutive_miss"], 2)
        self.assertEqual(a["current_miss_streak"], 1)

    def test_drawdown_is_peak_to_trough(self):
        records = self.build([("11月1日", "4"), ("11月2日", "4"), ("11月3日", "中")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["max_drawdown_yuan"], -2000)

    def test_coverage_reports_range_and_exclusions(self):
        records = self.build([("11月1日", "中"), ("11月5日", "期待"),
                              ("11月6日", "中")])
        records[2]["result_status"] = history.STATUS_UNVERIFIED
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["coverage"]["first_date"], "2026-11-01")
        self.assertEqual(a["coverage"]["last_date"], "2026-11-01")
        self.assertEqual(a["coverage"]["excluded_pending"], 1)
        self.assertEqual(a["coverage"]["excluded_unreadable"], 1)
        self.assertEqual(a["sample_size"], 1)

    def test_sample_status_reflects_real_availability(self):
        tiny = history.summarize(self.build([("11月1日", "中")]))["by_series"]["战鹰"]["analytics"]
        self.assertEqual(tiny["sample_status"], "INSUFFICIENT")
        mid = history.summarize(self.build(
            [("11月1日", "中"), ("11月2日", "中"), ("11月3日", "中"),
             ("11月4日", "中"), ("11月5日", "中")]))["by_series"]["战鹰"]["analytics"]
        self.assertEqual(mid["sample_status"], "LIMITED")

    def test_analytics_are_not_a_forecast(self):
        out = history.summarize(self.build([("11月1日", "中")]))
        self.assertFalse(out["is_forecast"])
        self.assertEqual(out["trust"], history.TRUST_USER_CONFIRMED)
        for forbidden in ("predict", "next_hit_probability", "expected_value"):
            self.assertNotIn(forbidden, repr(out["by_series"]).lower())

    def test_series_with_only_pending_rows_is_still_listed(self):
        out = history.summarize(self.build([("11月27日", "期待")]))
        a = out["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["sample_size"], 0)
        self.assertIsNone(a["hit_rate"])
        self.assertIsNone(a["roi"])

    def test_current_skip_reads_the_last_settled_row(self):
        records = self.build([("11月1日", "中"), ("11月2日", "3")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["current_skip_periods"], 3)
        self.assertEqual(a["max_skip_periods"], 3)

    def test_current_skip_is_zero_when_the_last_row_hit(self):
        records = self.build([("11月1日", "4"), ("11月2日", "中")])
        a = history.summarize(records)["by_series"]["战鹰"]["analytics"]
        self.assertEqual(a["current_skip_periods"], 0)
        self.assertEqual(a["max_skip_periods"], 4)

    def test_skip_numbers_are_never_summed_into_a_miss_count(self):
        records = self.build([("11月1日", "8"), ("11月2日", "8")])
        out = history.summarize(records)
        self.assertEqual(out["counts"]["miss"], 2)
        self.assertEqual(out["skip_periods"]["total"], 16)
        self.assertNotEqual(out["skip_periods"]["total"], out["counts"]["miss"])
        self.assertEqual(out["skip_periods"]["miss_rows"], 2)
        self.assertIn("not a miss tally", out["skip_periods"]["warning"])

    def test_analytics_warn_against_the_gamblers_fallacy(self):
        a = history.summarize(self.build([("11月1日", "8")]))["by_series"]["战鹰"]["analytics"]
        self.assertIn("more likely", a["not_a_forecast"])


class TrustMarker(unittest.TestCase):
    def test_clear_poster_defaults_to_user_confirmed(self):
        rec = history.normalize_row("战鹰", row("中"))
        self.assertEqual(rec["trust"], history.TRUST_USER_CONFIRMED)

    def test_trust_does_not_imply_a_receipt(self):
        rec = history.normalize_row("战鹰", row("中"))
        self.assertEqual(rec["trust"], history.TRUST_USER_CONFIRMED)
        self.assertEqual(rec["return_basis"], history.BASIS_ESTIMATED)
        self.assertIsNone(rec["actual_gross_return_yuan"])
        self.assertIsNone(rec["receipt_sha256"])

    def test_unconfirmed_poster_is_marked_separately(self):
        rec = history.normalize_row("战鹰", row("中", user_confirmed=False))
        self.assertEqual(rec["trust"], history.TRUST_UNCONFIRMED)

    def test_summary_declares_the_ledger_is_trusted_but_not_a_bank_credit(self):
        out = history.summarize([history.normalize_row("战鹰", row("中"))])
        self.assertEqual(out["trust"], history.TRUST_USER_CONFIRMED)
        self.assertEqual(out["reconstructed_roi"]["basis"], history.BASIS_ESTIMATED)
        self.assertEqual(out["verified_roi"]["status"], "NOT_AVAILABLE")


if __name__ == "__main__":
    unittest.main()
