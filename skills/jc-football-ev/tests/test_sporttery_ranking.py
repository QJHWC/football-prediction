"""The frozen five-stage ordering must not drift and must never rank a failed row."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import sporttery_ranking as ranking
finally:
    sys.path.pop(0)


def row(tid, ev=None, stress=None, shared=None, codes=(), **extra):
    value = dict(ticket_id=tid, label=tid, reason_codes=list(codes),
                 data_reason_codes=[], shared_risk_yuan=shared,
                 metrics=None if ev is None else {"ev": ev},
                 stress=None if stress is None else {"worst_ev": stress})
    value.update(extra)
    return value


class StageOrderTests(unittest.TestCase):
    def test_declared_stage_order_is_exactly_the_agreed_order(self):
        self.assertEqual(ranking.STAGES,
                         ("qualification", "stress_ev", "central_ev", "data_quality", "shared_risk"))

    def test_stress_ev_outranks_a_better_central_ev(self):
        high_stress = row("high_stress", ev=-0.05, stress=-0.10)
        high_central = row("high_central", ev=0.30, stress=-0.40)
        qualified, _ = ranking.ordered([high_central, high_stress])
        self.assertEqual([r["ticket_id"] for r in qualified], ["high_stress", "high_central"])

    def test_central_ev_breaks_a_stress_tie(self):
        a = row("a", ev=0.10, stress=-0.20)
        b = row("b", ev=0.02, stress=-0.20)
        qualified, _ = ranking.ordered([b, a])
        self.assertEqual([r["ticket_id"] for r in qualified], ["a", "b"])

    def test_a_stale_quote_is_a_gate_not_a_tie_break(self):
        clean = row("clean", ev=0.10, stress=-0.10)
        stale = row("stale", ev=0.90, stress=0.90, codes=["ODDS_STALE"])
        qualified, diagnostic = ranking.ordered([stale, clean])
        self.assertEqual([r["ticket_id"] for r in qualified], ["clean"])
        self.assertEqual([r["ticket_id"] for r in diagnostic], ["stale"])

    def test_data_quality_penalty_applies_only_to_non_gating_codes(self):
        clean = row("clean", ev=0.10, stress=-0.10)
        noisy = row("noisy", ev=0.10, stress=-0.10, codes=["MODEL_SHADOW_ONLY", "CONTEXT_RISK"])
        qualified, _ = ranking.ordered([noisy, clean])
        self.assertEqual([r["ticket_id"] for r in qualified], ["clean", "noisy"])

    def test_shared_exposure_is_the_last_tie_break(self):
        wide = row("wide", ev=0.10, stress=-0.10, shared=40)
        narrow = row("narrow", ev=0.10, stress=-0.10, shared=20)
        qualified, _ = ranking.ordered([wide, narrow])
        self.assertEqual([r["ticket_id"] for r in qualified], ["narrow", "wide"])


class GateTests(unittest.TestCase):
    def test_failed_gate_rows_are_diagnostic_only_not_ranked_with_candidates(self):
        good = row("good", ev=-0.10, stress=-0.20)
        blocked = row("blocked", ev=0.50, stress=0.50, codes=["STAKE_OR_PASS_MISSING"])
        qualified, diagnostic = ranking.ordered([blocked, good])
        self.assertEqual([r["ticket_id"] for r in qualified], ["good"])
        self.assertEqual([r["ticket_id"] for r in diagnostic], ["blocked"])

    def test_higher_ev_never_promotes_a_failed_gate(self):
        for code in sorted(ranking.NON_QUALIFYING_CODES):
            with self.subTest(code=code):
                blocked = row("x", ev=9.9, stress=9.9, codes=[code])
                self.assertEqual(ranking.status_of(blocked), ranking.DIAGNOSTIC_ONLY)
                self.assertIn(code, " ".join(ranking.qualification_blockers(blocked)))

    def test_missing_ev_is_not_zero_and_not_a_candidate(self):
        no_ev = row("no_ev")
        self.assertEqual(ranking.status_of(no_ev), ranking.DIAGNOSTIC_ONLY)
        self.assertIn("中心EV未计算", " ".join(ranking.qualification_blockers(no_ev)))

    def test_nan_and_bool_are_not_numbers(self):
        nan = row("nan", ev=float("nan"), stress=float("nan"))
        flag = row("flag", ev=True, stress=True)
        self.assertEqual(ranking.status_of(nan), ranking.DIAGNOSTIC_ONLY)
        self.assertEqual(ranking.status_of(flag), ranking.DIAGNOSTIC_ONLY)

    def test_missing_values_sort_last_without_becoming_zero(self):
        present = row("present", ev=-0.90, stress=-0.90)
        absent = row("absent", ev=None, stress=None)
        ranked = sorted([absent, present], key=ranking.rank_key)
        self.assertEqual(ranked[0]["ticket_id"], "present")
        self.assertEqual(ranked[1]["ticket_id"], "absent")

    def test_unavailable_and_invalid_are_gated(self):
        for flag in ({"invalid": True}, {"unavailable": True}, {"comparable": False}):
            with self.subTest(flag=flag):
                self.assertEqual(ranking.status_of(row("x", ev=0.5, stress=0.5, **flag)),
                                 ranking.DIAGNOSTIC_ONLY)

    def test_negative_but_valid_stress_still_qualifies(self):
        # Negative EV is a purchase outcome, not a ranking gate; the gate is data.
        self.assertEqual(ranking.status_of(row("x", ev=-0.2, stress=-0.3)), ranking.QUALIFIED)


class DocumentTests(unittest.TestCase):
    def test_document_separates_the_two_lists_and_denies_purchase_permission(self):
        doc = ranking.ranking_document([row("a", ev=0.1, stress=0.0),
                                        row("b", ev=0.2, stress=0.3, codes=["TICKET_INVALID"])])
        self.assertEqual([p["ticket_id"] for p in doc["qualified"]], ["a"])
        self.assertEqual([p["ticket_id"] for p in doc["diagnostic_only"]], ["b"])
        self.assertTrue(doc["diagnostic_is_not_purchase_permission"])
        self.assertEqual([p["position"] for p in doc["qualified"]], [1])
        self.assertEqual([p["position"] for p in doc["diagnostic_only"]], [1])

    def test_explain_lists_all_five_stages_in_order(self):
        notes = ranking.explain(row("a", ev=0.1, stress=0.0, shared=40))
        self.assertEqual(len(notes), 5)
        for index, prefix in enumerate(("1资格", "2压力EV", "3中心EV", "4数据质量", "5共同风险")):
            self.assertTrue(notes[index].startswith(prefix), notes[index])

    def test_empty_input_returns_empty_lists(self):
        doc = ranking.ranking_document([])
        self.assertEqual((doc["qualified"], doc["diagnostic_only"]), ([], []))

    def test_ordering_is_independent_of_input_order(self):
        rows = [row("a", ev=0.1, stress=0.0), row("b", ev=0.1, stress=0.2),
                row("c", ev=-0.1, stress=-0.5)]
        self.assertEqual(ranking.ranking_document(rows), ranking.ranking_document(rows[::-1]))


if __name__ == "__main__":
    unittest.main()
