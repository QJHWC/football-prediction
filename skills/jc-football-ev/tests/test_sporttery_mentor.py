"""Offline oracles for historical accounting, compound payouts and ranking gates."""
import math
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_local as local
import sporttery_mentor as mentor
sys.path.pop(0)
import test_sporttery_local as fixtures


def row(play, outcome, p, sp=3, mid="A", line=0):
    return dict(play=play, outcome=outcome, handicap=line, probability=p,
                sp=sp, match_id=mid)


def ticket(rows, components):
    return dict(selections=rows, components=[dict(selections=c,
                sp_product=math.prod(rows[i]["sp"] for i in c)) for c in components])


def ledger(rows=None):
    return dict(trust="user_confirmed", payout_definition="gross_including_stake",
                rows=rows or [dict(series_id="a", date="2026-09-01", selection="001 win",
                             stake_yuan=1000, gross_if_hit_yuan=1600, status="hit")])


class HistoryTests(unittest.TestCase):
    def test_confirmed_gross_is_not_net_profit(self):
        value = mentor.history_summary(ledger(), "2026-09-07")["a"]
        self.assertEqual(value["reconstructed_net_yuan"], 600)
        self.assertAlmostEqual(value["reconstructed_roi"], .6)

    def test_deduplicate_and_reject_conflicts(self):
        data = ledger()
        data["rows"] *= 2
        self.assertEqual(mentor.history_summary(data, "2026-09-07")["a"]["samples"], 1)
        data["rows"][1] = dict(data["rows"][1], status="miss")
        with self.assertRaisesRegex(ValueError, "conflicting"):
            mentor.history_summary(data, "2026-09-07")

    def test_today_future_and_pending_never_leak_into_prediction(self):
        data = ledger()
        seed = data["rows"][0]
        data["rows"] += [dict(seed, date="2026-09-07"), dict(seed, date="2026-09-08"),
                         dict(seed, date="2026-09-02", status="pending")]
        self.assertEqual(mentor.history_summary(data, "2026-09-07")["a"]["samples"], 1)

    def test_numeric_miss_marker_requires_explicit_transcription(self):
        data = ledger()
        data["rows"][0]["status"] = "6"
        with self.assertRaises(ValueError):
            mentor.history_summary(data, "2026-09-07")

    def test_actual_fifty_rows_accounting(self):
        data = local.load_json(SCRIPTS.parent / "data/local_sporttery/shop_history_user_confirmed_20260907.json")
        result = mentor.history_summary(data, "2026-09-07")
        expected = {"single": (8, 10, 1300), "two_three": (7, 10, 1200),
                    "combo_2": (8, 11, 5400), "combo_3": (5, 9, 3900), "three_four": (6, 10, 1400)}
        for key, (wins, n, net) in expected.items():
            self.assertEqual((result[key]["wins"], result[key]["samples"],
                              result[key]["reconstructed_net_yuan"]), (wins, n, net))
        self.assertEqual(sum(v["samples"] for v in result.values()), 50)
        self.assertAlmostEqual(result["single"]["wilson_low"], .49016247, places=6)

    def test_unknown_payout_or_unconfirmed_trust_rejected(self):
        for field in ("trust", "payout_definition"):
            data = ledger()
            data[field] = "unknown"
            with self.assertRaises(ValueError):
                mentor.history_summary(data, "2026-09-07")


class DistributionTests(unittest.TestCase):
    def test_two_three_mutually_exclusive_not_independent(self):
        t = ticket([row("ZJQ", "2", .27, 2.85), row("ZJQ", "3", .20, 3.6)], [[0], [1]])
        m = mentor.payout_distribution(t)
        self.assertAlmostEqual(m["hit_probability"], .47)
        self.assertAlmostEqual(m["zero_return_probability"], .53)
        self.assertAlmostEqual(m["profit_probability"], .47)
        self.assertAlmostEqual(m["ev"], .27 * 2.85 / 2 + .20 * 3.6 / 2 - 1)
        self.assertAlmostEqual(sum(x["probability"] for x in m["gross_multiple_distribution"]), 1)

    def test_compound_hit_is_not_always_whole_ticket_profit(self):
        t = ticket([row("SPF", "主胜", .60, 1.4), row("SPF", "平", .20, 4)], [[0], [1]])
        m = mentor.payout_distribution(t)
        self.assertAlmostEqual(m["hit_probability"], .8)
        self.assertAlmostEqual(m["profit_probability"], .2)

    def test_mixed_double_draw_with_shared_other_leg(self):
        t = ticket([row("RQSPF", "让胜", .65, 1.38, "A", 1),
                    row("SPF", "平", .33, 2.58, "B"),
                    row("RQSPF", "让平", .24, 3.7, "B", -1)], [[0, 1], [0, 2]])
        m = mentor.payout_distribution(t)
        self.assertAlmostEqual(m["hit_probability"], .65 * (.33 + .24))
        self.assertAlmostEqual(m["ev"], .65 * (.33 * 1.38 * 2.58 + .24 * 1.38 * 3.7) / 2 - 1)

    def test_overlapping_same_match_choices_rejected(self):
        t = ticket([row("SPF", "主胜", .6), row("RQSPF", "让平", .2, line=-1)], [[0], [1]])
        with self.assertRaisesRegex(ValueError, "overlapping"):
            mentor.payout_distribution(t)

    def test_invalid_probability_mass_and_missing_values_rejected(self):
        for ps in ((.8, .5), (None, .2), (float("nan"), .2), (True, .2)):
            t = ticket([row("ZJQ", "2", ps[0]), row("ZJQ", "3", ps[1])], [[0], [1]])
            with self.assertRaises(ValueError):
                mentor.payout_distribution(t)

    def test_dutch_equal_return_is_not_sum_of_odds(self):
        t = ticket([row("ZJQ", "2", .27, 2.85), row("ZJQ", "3", .20, 3.6)], [[0], [1]])
        m = mentor.dutch_distribution(t)
        expected = 1 / (1 / 2.85 + 1 / 3.6)
        self.assertAlmostEqual(m["gross_multiple_if_hit"], expected)
        self.assertAlmostEqual(m["breakeven_hit_probability"], 1 / expected)
        self.assertAlmostEqual(m["ev"], .47 * expected - 1)

    def test_co_winning_system_components_do_not_have_equal_return(self):
        t = ticket([row("SPF", "主胜", .6, mid="A"), row("SPF", "主胜", .7, mid="B")], [[0], [1]])
        self.assertAlmostEqual(mentor.payout_distribution(t)["hit_probability"], 1 - .4 * .3)
        with self.assertRaises(ValueError):
            mentor.dutch_distribution(t)


class IntegrationTests(unittest.TestCase):
    def setup_report(self):
        raw = fixtures.raw_fixture()
        snapshot = fixtures.snapshot_fixture(raw)
        evidence = fixtures.evidence_fixture(raw)
        plan = fixtures.plan_fixture([fixtures.ticket()])
        review = local.build_review(plan, snapshot, evidence, fixtures.NOW)
        notes = dict(business_date=fixtures.DAY, tickets=[dict(ticket_id=review["tickets"][0]["id"],
                      series_id="a", label="Synthetic plan", semantics_confirmed=True,
                      allocation_confirmed=True)])
        return raw, snapshot, evidence, plan, review, notes

    def test_prediction_market_prices_have_explicit_adapter(self):
        ref = fixtures.reference()
        ref.update(kind="prediction_market", prices_1x2=dict(home=.51, draw=.30, away=.21))
        base, _, _ = local.reference_model(ref, fixtures.NOW, fixtures.NOW + timedelta(hours=3), 0)
        self.assertAlmostEqual(base["SPF"]["主胜"], .51 / 1.02)
        self.assertEqual(set(base), {"SPF"})
        ref["prices_1x2"]["home"] = 0
        with self.assertRaises(ValueError):
            local.reference_model(ref, fixtures.NOW, fixtures.NOW + timedelta(hours=3), 0)

    def test_relative_picks_do_not_flip_negative_ev_buy_gate(self):
        def r(name, p, ev, **extra):
            value = dict(ticket_id=name, unavailable=False, source_floor_hit=p,
                         source_floor_ev=ev, history={}, interpretation_pending=False,
                         buy_qualified=False, metrics={"ev": ev})
            value.update(extra)
            return value
        rows = [r("A", .7, -.3), r("B", .4, -.1), r("C", .5, -.2)]
        # Negative EV is a purchase outcome, not a ranking gate, so all three qualify.
        result = mentor.relative_shortlist(rows)
        self.assertEqual([p["ticket_id"] for p in result], ["B", "C"])
        self.assertTrue(all(not p["buy_qualified"] for p in result))
        rows[0]["unavailable"] = True
        self.assertNotIn("A", [p["ticket_id"] for p in mentor.relative_shortlist(rows)])

    def test_hit_probability_no_longer_outranks_ev(self):
        # The retired "命中优先 / 价格优先" pair produced two contradictory orders.
        def r(name, p, ev, stress):
            return dict(ticket_id=name, unavailable=False, source_floor_hit=p,
                        source_floor_ev=ev, history={}, interpretation_pending=False,
                        buy_qualified=False, metrics={"ev": ev},
                        stress={"worst_ev": stress, "worst_hit_probability": p})
        rows = [r("safe", .80, -.30, -.40), r("priced", .45, -.05, -.08)]
        self.assertEqual([p["ticket_id"] for p in mentor.relative_shortlist(rows)],
                         ["priced", "safe"])

    def test_relative_shortlist_states_all_five_stages(self):
        rows = [dict(ticket_id="x", label="单关", unavailable=False, metrics={"ev": .1},
                     stress={"worst_ev": -.05}, buy_qualified=True)]
        pick = mentor.relative_shortlist(rows)[0]
        self.assertEqual(len(pick["stages"]), 5)
        self.assertTrue(pick["stages"][0].startswith("1资格"))

    def test_history_changes_do_not_change_today_probabilities(self):
        _, _, evidence, _, review, notes = self.setup_report()
        a = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        other = ledger()
        other["rows"][0]["status"] = "miss"
        b = mentor.build_mentor(review, other, notes, evidence, fixtures.NOW)
        self.assertEqual(a["rows"][0]["metrics"], b["rows"][0]["metrics"])

    def test_render_does_not_assume_five_posters(self):
        _, _, evidence, _, review, notes = self.setup_report()
        report = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        rendered = mentor.render(report)
        self.assertIn("本次原方案里先看谁", rendered)
        self.assertNotIn("五张里", rendered)
        self.assertIn("不是最大可能亏损或统计置信下界", rendered)

    def test_stale_closed_and_unconfirmed_semantics_are_not_buys(self):
        raw, snapshot, evidence, plan, review, notes = self.setup_report()
        notes["tickets"][0]["semantics_confirmed"] = False
        value = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        self.assertFalse(value["rows"][0]["buy_qualified"])
        stale = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW + timedelta(hours=1))
        self.assertEqual(stale["relative_shortlist"], [])
        fixtures.raw_matches(raw)[0]["matchStatus"] = "Closed"
        snapshot = fixtures.snapshot_fixture(raw)
        closed = local.build_review(plan, snapshot, evidence, fixtures.NOW)
        value = mentor.build_mentor(closed, ledger(), notes, evidence, fixtures.NOW)
        self.assertEqual(value["relative_shortlist"], [])

    def test_all_annotations_required(self):
        _, _, evidence, _, review, notes = self.setup_report()
        notes["tickets"] = []
        with self.assertRaises(ValueError):
            mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)

    def test_independent_check_rejects_future_and_extra_time(self):
        _, _, evidence, _, review, notes = self.setup_report()
        evidence["matches"][0]["independent_model_check"] = dict(
            selection={"play": "SPF", "outcome": "主胜"}, published_selected_win_probability=.9,
            settlement_scope="regulation_90", uses_sporttery=False,
            source_url="https://reference.invalid/model", observed_at=fixtures.NOW.isoformat())
        value = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        self.assertAlmostEqual(value["rows"][0]["independent_model_sensitivity"]["hit_probability"], .9)
        check = evidence["matches"][0]["independent_model_check"]
        check["observed_at"] = (fixtures.NOW + timedelta(hours=1)).isoformat()
        value = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        self.assertIsNone(value["rows"][0]["independent_model_sensitivity"])
        check.update(observed_at=fixtures.NOW.isoformat(), settlement_scope="includes_extra_time")
        value = mentor.build_mentor(review, ledger(), notes, evidence, fixtures.NOW)
        self.assertIsNone(value["rows"][0]["independent_model_sensitivity"])

    def test_offline_cli_writes_reproducible_inputs_without_network(self):
        _, snapshot, evidence, plan, _, notes = self.setup_report()
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            inputs = dict(plan=plan, evidence=evidence, history=ledger(), annotations=notes, snapshot=snapshot)
            args = ["--out-dir", str(p / "out")]
            for key, value in inputs.items():
                local.write_json(p / f"{key}.json", value)
                args += ["--" + key, str(p / f"{key}.json")]
            with mock.patch.object(local, "collect_snapshot", side_effect=AssertionError("network forbidden")):
                self.assertEqual(mentor.main(args), 0)
            run = next((p / "out").iterdir())
            self.assertEqual(local.load_json(run / "snapshot.json"), snapshot)
            self.assertTrue((run / "mentor.md").exists())
            self.assertEqual(local.load_json(run / "mentor.json")["relative_shortlist"], [])


if __name__ == "__main__":
    unittest.main()
