"""Pure offline money oracles; no business imports, files, network or ledger."""

import ast
import copy
import importlib.util
import itertools
import json
import math
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("sporttery_payoffs", SCRIPTS / "sporttery_payoffs.py")
money = importlib.util.module_from_spec(spec)
spec.loader.exec_module(money)


def ticket(odds=("1.60", "3.00"), components=((0,), (1,)), multiplier=1,
           matches=None, pass_type="Single", **extra):
    matches = matches or ["A"] * len(odds)
    result = {
        "id": "synthetic", "pass_type": pass_type, "multiplier": multiplier,
        "cost_yuan": 2 * multiplier * len(components),
        "selections": [
            {"match_id": mid, "play": "SPF", "outcome": str(i),
             "handicap": 0, "sp": sp}
            for i, (mid, sp) in enumerate(zip(matches, odds))
        ],
        "components": [{"selections": list(c)} for c in components],
    }
    result.update(extra)
    return result


def official_void(mid="A"):
    return {
        "status": "official_void", "match_id": mid,
        "source_url": "https://www.sporttery.cn/announcement/test-fixture.html",
        "observed_at": "2026-09-09T12:00:00+08:00",
        "content_sha256": "a" * 64,
    }


class PayoffTests(unittest.TestCase):
    def assert_scope(self, code, call):
        with self.assertRaises(money.RuleScopeError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)

    def test_four_yuan_ticket_is_hit_but_not_always_recovered(self):
        p = money.prepare_ticket(ticket())
        states = []
        for probability, outcomes in ((.5, ["won", "lost"]),
                                      (.3, ["lost", "won"]),
                                      (.2, ["lost", "lost"])):
            states.append(dict(money.settle_prepared(p, outcomes), probability=probability))
        metrics = money.distribution_metrics(p["cost_cents"], states)
        self.assertEqual([s["return_cents"] for s in states], [320, 600, 0])
        for key, value in (("hit_probability", .8), ("recovery_probability", .3),
                           ("profit_probability", .3), ("zero_prize_probability", .2),
                           ("cash_recovery_probability", .3), ("zero_return_probability", .2),
                           ("ev", -.15)):
            self.assertAlmostEqual(metrics[key], value)

    def test_official_system_example_120_70_with_component_receipts(self):
        t = ticket(("1.65", "1.75", "1.46"), ((0, 1), (0, 2), (1, 2), (0, 1, 2)),
                   multiplier=5, matches=["A", "B", "C"], pass_type="3x4")
        p = money.prepare_ticket(t)
        self.assertEqual(p["cost_cents"], 4000)
        self.assertEqual([c["unit_gross_cents"] for c in p["components"]], [578, 482, 511, 843])
        settled = money.settle_prepared(p, ["won"] * 3)
        self.assertEqual(settled["prize_cents"], 12070)
        self.assertEqual(settled["refund_cents"], 0)
        self.assertEqual(sum(c["prize_cents"] for c in settled["components"]), 12070)
        self.assertEqual(settled["net_cents"], 8070)

    def test_recovery_equality_is_not_profit(self):
        m = money.distribution_metrics(400, [dict(probability=1, prize_cents=400, refund_cents=0)])
        self.assertEqual(m["recovery_probability"], 1)
        self.assertEqual(m["profit_probability"], 0)
        self.assertEqual(m["cash_profit_probability"], 0)
        self.assertEqual(m["ev"], 0)

    def test_literal_third_digit_rule_including_nonzero_suffix(self):
        examples = {"8.424999": 842, "8.425": 842, "8.425000": 842,
                    "8.4259": 842, "8.435": 844, "8.435001": 844,
                    "8.426": 843, "5.775": 578, "4.818": 482,
                    "8.4315": 843, "9.9959": 1000, "0.0059": 0}
        for value, expected in examples.items():
            with self.subTest(value=value):
                self.assertEqual(money.round_unit_prize_cents(value), expected)
        self.assertEqual(Decimal("8.4259").quantize(Decimal(".01"), rounding=ROUND_HALF_EVEN),
                         Decimal("8.43"))
        t = ticket(("1.37", "1.71", "1.73"), ((0, 1, 2),),
                   matches=["A", "B", "C"], pass_type="3x1")
        self.assertEqual(money.prepare_ticket(t)["components"][0]["unit_gross_cents"], 810)

    def test_external_decimal_context_cannot_change_payout(self):
        t = ticket(("1.37", "1.71", "1.73"), ((0, 1, 2),),
                   matches=["A", "B", "C"], pass_type="3x1")
        expected = money.prepare_ticket(t)
        with localcontext() as ctx:
            ctx.prec = 3
            actual = money.prepare_ticket(t)
            self.assertEqual(actual, expected)
            self.assertEqual(money.settle_prepared(actual, ["won"] * 3)["prize_cents"], 810)

    def test_cap_is_per_base_bet_before_multiplier(self):
        for legs, cap in ((1, 10000000), (2, 20000000), (3, 20000000),
                          (4, 50000000), (5, 50000000), (6, 100000000),
                          (7, 100000000), (8, 100000000)):
            with self.subTest(legs=legs):
                t = ticket(["1000000"] * legs, [list(range(legs))], multiplier=2,
                           matches=[str(i) for i in range(legs)],
                           pass_type="Single" if legs == 1 else f"{legs}x1")
                p = money.prepare_ticket(t)
                self.assertEqual(p["components"][0]["unit_gross_cents"], cap)
                self.assertTrue(p["components"][0]["cap_applied"])
                self.assertEqual(money.settle_prepared(p, ["won"] * legs)["prize_cents"], cap * 2)

    def test_at_cap_and_round_before_multiplier(self):
        p = money.prepare_ticket(ticket(("50000",), ((0,),), multiplier=50))
        self.assertFalse(p["components"][0]["cap_applied"])
        self.assertEqual(money.settle_prepared(p, ["won"])["return_cents"], 500000000)
        for multiplier in (1, 2, 5, 50):
            t = ticket(("1.65", "1.75"), ((0, 1),), multiplier=multiplier,
                       matches=["A", "B"], pass_type="2x1")
            p = money.prepare_ticket(t)
            self.assertEqual(money.settle_prepared(p, ["won", "won"])["prize_cents"], 578 * multiplier)

    def test_legal_linear_multiplier_keeps_ratio_metrics(self):
        measures = []
        for multiplier in (1, 2, 5, 50):
            p = money.prepare_ticket(ticket(multiplier=multiplier))
            values = [dict(money.settle_prepared(p, outcomes), probability=prob)
                      for prob, outcomes in ((.5, ["won", "lost"]),
                                             (.3, ["lost", "won"]),
                                             (.2, ["lost", "lost"]))]
            measures.append(money.distribution_metrics(p["cost_cents"], values))
        for name in ("ev", "hit_probability", "recovery_probability", "profit_probability",
                     "zero_prize_probability", "cash_recovery_probability"):
            self.assertTrue(all(x[name] == measures[0][name] for x in measures))

    def test_existing_float_sp_product_is_validation_only(self):
        t = ticket((1.65, 1.75, 1.46), ((0, 1, 2),),
                   matches=["A", "B", "C"], pass_type="3x1")
        t["components"][0]["sp_product"] = math.prod(x["sp"] for x in t["selections"])
        t["components"][0]["gross_if_wins_yuan"] = 99999
        self.assertEqual(money.prepare_ticket(t)["components"][0]["unit_gross_cents"], 843)
        t["components"][0]["sp_product"] = 4.99
        self.assert_scope("SP_PRODUCT_MISMATCH", lambda: money.prepare_ticket(t))

    def test_default_is_scenario_never_issued_price(self):
        t = ticket(("1.60",), ((0,),))
        t["selections"][0]["issued_sp"] = "2.00"
        p = money.prepare_ticket(t)
        self.assertEqual(p["pricing_mode"], "scenario")
        self.assertEqual(p["components"][0]["unit_gross_cents"], 320)
        self.assertIn("SCENARIO_NOT_ACTUAL_PURCHASE", p["reasons"])

    def test_issued_mode_requires_actual_ticket_metadata_and_all_prices(self):
        t = ticket(("1.60",), ((0,),), pricing_mode="issued")
        self.assert_scope("ISSUED_EVIDENCE_MISSING", lambda: money.prepare_ticket(t))
        t.update(actual_ticket_id="synthetic-issued-id", issued_at="2026-09-08T18:00:00+08:00")
        self.assert_scope("ISSUED_EVIDENCE_MISSING", lambda: money.prepare_ticket(t))
        t["selections"][0]["issued_sp"] = "2.00"
        p = money.prepare_ticket(t)
        s = money.settle_prepared(p, ["won"])
        self.assertEqual(s["return_cents"], 400)
        self.assertEqual(s["pricing_mode"], "issued")
        self.assertFalse(s["actual_payment_verified"])

    def test_invalid_money_and_multipliers_do_not_get_split(self):
        for value in (None, True, 0, -1, "NaN", "Infinity", 1.01, "4.001", 4.01):
            with self.subTest(cost=value), self.assertRaises(money.RuleScopeError):
                money.prepare_ticket(ticket(cost_yuan=value))
        for value in (None, True, 0, -1, 1.5, 51, 100000):
            with self.subTest(multiplier=value), self.assertRaises(money.RuleScopeError):
                t = ticket()
                t["multiplier"] = value
                money.prepare_ticket(t)

    def test_ticket_6000_yuan_boundary(self):
        choices = [{"match_id": str(i), "play": "SPF", "outcome": str(j), "sp": "2.00"}
                   for i in range(4) for j in range(3)]
        combinations = [dict(selections=list(c)) for c in itertools.product(range(3), range(3, 6),
                                                                           range(6, 9), range(9, 12))]
        t = dict(selections=choices, components=combinations, pass_type="4x1",
                 multiplier=37, cost_yuan=5994)
        self.assertEqual(money.prepare_ticket(t)["cost_cents"], 599400)
        t.update(multiplier=38, cost_yuan=6156)
        self.assert_scope("TICKET_AMOUNT_LIMIT", lambda: money.prepare_ticket(t))

    def test_duplicate_unreferenced_and_repeated_match_components_rejected(self):
        malformed = [ticket(components=((0,), (0,))), ticket(components=((0,),)),
                     ticket(components=((0, 1),), pass_type="2x1"),
                     ticket(components=((0,), (2,))), ticket(components=((0,), (True,)))]
        for t in malformed:
            with self.subTest(ticket=t), self.assertRaises(money.RuleScopeError):
                money.prepare_ticket(t)

    def test_incomplete_or_unknown_pass_type_cannot_look_like_valid_slip(self):
        for pass_type in (None, "unknown", "2x99", "3x4"):
            with self.subTest(pass_type=pass_type), self.assertRaises(money.RuleScopeError):
                money.prepare_ticket(ticket(pass_type=pass_type))
        t = ticket(("2", "2", "2"), ((0, 1), (0, 2)),
                   matches=["A", "B", "C"], pass_type="3x3")
        self.assert_scope("COMPONENT_EXPANSION_MISMATCH", lambda: money.prepare_ticket(t))

    def test_invalid_sp_tax_and_rule_profile_are_blocked(self):
        for value in (True, None, 0, -1, "NaN", "Infinity"):
            with self.subTest(sp=value), self.assertRaises(money.RuleScopeError):
                money.prepare_ticket(ticket((value,), ((0,),)))
        self.assert_scope("RULE_SCOPE_UNVERIFIED", lambda: money.prepare_ticket(ticket(), "unknown"))
        self.assert_scope("TAX_SCOPE_UNVERIFIED", lambda: money.prepare_ticket(ticket(tax_basis="post_tax")))
        self.assert_scope("FEE_SCOPE_UNVERIFIED", lambda: money.prepare_ticket(ticket(fee_cents=1)))

    def test_plain_void_or_news_cancellation_is_not_official_evidence(self):
        p = money.prepare_ticket(ticket(("1.60",), ((0,),)))
        self.assert_scope("VOID_EVIDENCE_MISSING", lambda: money.settle_prepared(p, ["void"]))
        for field, value in (("status", "cancelled"), ("source_url", "https://news.example/test"),
                             ("source_url", "https://www.sporttery.cn.evil.test/test"),
                             ("match_id", "B"), ("observed_at", "2026-09-09"),
                             ("content_sha256", "")):
            proof = official_void()
            proof[field] = value
            with self.subTest(field=field), self.assertRaises(money.RuleScopeError):
                money.settle_prepared(p, [dict(state="void", evidence=proof)])

    def test_confirmed_void_single_refund_is_not_hit(self):
        t = ticket(("1.60",), ((0,),), multiplier=50, official_voids={"A": official_void()})
        p = money.prepare_ticket(t)
        result = money.settle_prepared(p, ["void"])
        self.assertEqual((result["prize_cents"], result["refund_cents"], result["return_cents"]),
                         (0, 10000, 10000))
        m = money.distribution_metrics(p["cost_cents"], [dict(result, probability=1)])
        self.assertEqual((m["hit_probability"], m["recovery_probability"], m["profit_probability"]), (0, 0, 0))
        self.assertEqual((m["zero_prize_probability"], m["cash_recovery_probability"],
                          m["zero_return_probability"], m["ev"]), (1, 1, 0, 0))
        self.assertEqual(m["prize_ev"], -1)

    def test_void_parlay_keeps_original_remaining_sp(self):
        t = ticket(("5.00", "1.80"), ((0, 1),), multiplier=50,
                   matches=["A", "B"], pass_type="2x1")
        p = money.prepare_ticket(t)
        states = [dict(state="void", evidence=official_void()), "won"]
        r = money.settle_prepared(p, states)
        self.assertEqual((r["prize_cents"], r["refund_cents"]), (18000, 0))
        self.assertEqual(r["components"][0]["active_selection_indices"], [1])
        self.assertEqual(r["components"][0]["void_selection_indices"], [0])
        states[1] = "lost"
        self.assertEqual(money.settle_prepared(p, states)["return_cents"], 0)

    def test_void_system_components_are_not_deduplicated_after_removing_leg(self):
        t = ticket(("4.00", "1.80", "2.00"), ((0, 1), (0, 2), (1, 2)),
                   matches=["A", "B", "C"], pass_type="3x3")
        r = money.settle_prepared(money.prepare_ticket(t),
                                  [dict(state="void", evidence=official_void()), "won", "won"])
        self.assertEqual(r["return_cents"], 1480)
        self.assertEqual(len(r["components"]), 3)

    def test_all_void_parlay_and_cap_transition_remain_unsupported(self):
        p = money.prepare_ticket(ticket(("2", "2"), ((0, 1),),
                                        matches=["A", "B"], pass_type="2x1"))
        self.assert_scope("ALL_VOID_PARLAY_UNVERIFIED", lambda: money.settle_prepared(
            p, [dict(state="void", evidence=official_void("A")),
                dict(state="void", evidence=official_void("B"))]))
        p = money.prepare_ticket(ticket(("2", "100000"), ((0, 1),),
                                        matches=["A", "B"], pass_type="2x1"))
        self.assert_scope("VOID_CAP_UNVERIFIED", lambda: money.settle_prepared(
            p, [dict(state="void", evidence=official_void()), "won"]))

    def test_void_and_mutually_exclusive_state_conflicts_block(self):
        p = money.prepare_ticket(ticket())
        self.assert_scope("SELECTION_STATE_CONFLICT", lambda: money.settle_prepared(p, ["won", "won"]))
        self.assert_scope("SELECTION_STATE_CONFLICT", lambda: money.settle_prepared(
            p, [dict(state="void", evidence=official_void()), "lost"]))
        for states in (["pending", "lost"], ["won"], [True, "lost"]):
            with self.subTest(states=states), self.assertRaises(money.RuleScopeError):
                money.settle_prepared(p, states)

    def test_probability_mass_and_currency_validation(self):
        for probability in (-.1, 1.1, None, True, float("nan"), float("inf")):
            with self.subTest(p=probability), self.assertRaises(money.RuleScopeError):
                money.distribution_metrics(400, [dict(probability=probability, prize_cents=100, refund_cents=0)])
        for field, value in (("prize_cents", -1), ("prize_cents", 1.5), ("refund_cents", 401),
                             ("refund_cents", True), ("return_cents", 99)):
            state = dict(probability=1, prize_cents=100, refund_cents=0)
            state[field] = value
            with self.subTest(field=field), self.assertRaises(money.RuleScopeError):
                money.distribution_metrics(400, [state])
        for cost in (0, True, -1, 1.5):
            with self.assertRaises(money.RuleScopeError):
                money.distribution_metrics(cost, [dict(probability=1, prize_cents=0, refund_cents=0)])
        self.assert_scope("PROBABILITY_MASS_INVALID", lambda: money.distribution_metrics(
            400, [dict(probability=.9, prize_cents=0, refund_cents=0)]))

    def test_near_one_mass_is_explicitly_recorded_not_hidden(self):
        m = money.distribution_metrics(400, [dict(probability="0.9999999999999999",
                                                   prize_cents=400, refund_cents=0)])
        self.assertTrue(m["probability_mass_normalized"])
        self.assertEqual(m["recovery_probability"], 1)
        self.assertEqual(m["ev"], 0)

    def test_joint_distribution_can_keep_very_small_tail_states(self):
        m = money.distribution_metrics(400, [
            dict(probability="1e-90", prize_cents=0, refund_cents=0),
            dict(probability=1, prize_cents=400, refund_cents=0),
        ])
        self.assertGreater(m["zero_return_probability"], 0)
        self.assertAlmostEqual(m["ev"], 0)

    def test_issued_profile_boundary_uses_beijing_day(self):
        t = ticket(("2.0",), ((0,),), pricing_mode="issued",
                   actual_ticket_id="synthetic-issued-id", issued_at="2020-10-31T20:00:00Z")
        t["selections"][0]["issued_sp"] = "2.0"
        self.assertEqual(money.prepare_ticket(t)["status"], "ready")
        t["issued_at"] = "2020-10-31T15:00:00Z"
        self.assert_scope("RULE_DATE_UNSUPPORTED", lambda: money.prepare_ticket(t))

    def test_exact_6000_is_allowed_with_no_ticket_split(self):
        selections, groups = [], []
        for mid, (play, count) in enumerate((("SPF", 3), ("ZJQ", 5), ("SPF", 2), ("SPF", 2))):
            group = []
            for option in range(count):
                group.append(len(selections))
                selections.append(dict(match_id=str(mid), play=play, outcome=str(option), sp="1.5"))
            groups.append(group)
        t = dict(selections=selections, components=[dict(selections=list(c))
                                                   for c in itertools.product(*groups)],
                 pass_type="4x1", multiplier=50, cost_yuan=6000)
        self.assertEqual(money.prepare_ticket(t)["cost_cents"], 600000)

    def test_mixed_prize_and_refund_do_not_conflate_recovery_definitions(self):
        t = ticket(("1.6", "1.6"), ((0,), (1,)), matches=["A", "B"])
        r = money.settle_prepared(money.prepare_ticket(t),
                                  [dict(state="void", evidence=official_void()), "won"])
        self.assertEqual((r["prize_cents"], r["refund_cents"], r["return_cents"]), (320, 200, 520))
        m = money.distribution_metrics(400, [dict(r, probability=1)])
        self.assertEqual((m["recovery_probability"], m["cash_recovery_probability"]), (0, 1))
        self.assertEqual((m["profit_probability"], m["cash_profit_probability"]), (0, 1))
        self.assertAlmostEqual(m["ev"], .3)

    def test_inputs_are_not_mutated_and_prepared_is_json_roundtrippable(self):
        t = ticket()
        original = copy.deepcopy(t)
        p = money.prepare_ticket(t)
        frozen = copy.deepcopy(p)
        states = ["won", "lost"]
        result = money.settle_prepared(json.loads(json.dumps(p)), states)
        self.assertEqual(result["prize_cents"], 320)
        self.assertEqual(t, original)
        self.assertEqual(p, frozen)
        self.assertEqual(states, ["won", "lost"])

    def test_prepared_tampering_cannot_bypass_money_validation(self):
        p = money.prepare_ticket(ticket())
        p["components"][0]["unit_gross_cents"] = 9999999
        self.assert_scope("PREPARED_INTEGRITY_ERROR", lambda: money.settle_prepared(p, ["won", "lost"]))

    def test_no_business_imports_or_runtime_io(self):
        source = (SCRIPTS / "sporttery_payoffs.py").read_text()
        imports = {node.module.split(".")[0] for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.ImportFrom)}
        imports |= {alias.name.split(".")[0] for node in ast.walk(ast.parse(source))
                    if isinstance(node, ast.Import) for alias in node.names}
        self.assertLessEqual(imports, {"__future__", "decimal", "hashlib", "json", "math",
                                       "itertools", "re", "datetime", "urllib"})
        with mock.patch("builtins.open", side_effect=AssertionError("file IO forbidden")), \
                mock.patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("process forbidden")):
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            p = fresh.prepare_ticket(ticket())
            r = fresh.settle_prepared(p, ["won", "lost"])
            self.assertEqual(fresh.distribution_metrics(400, [dict(r, probability=1)])["ev"], -.2)


if __name__ == "__main__":
    unittest.main()
