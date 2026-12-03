"""Pin the two-path split so an EV is never quoted from the wrong file.

A run directory holds two probability definitions for the same selection:

  trust.json  rows[].metrics.ev              V2 coherent (score matrix) — authoritative
  review.json tickets[].ev                   v1 devig of Sporttery's own 1X2 — legacy

`sporttery_trust.apply_review_gates` relabels the review as v2 but only rewrites
`action` / `purchase_eligible` / `reason_codes`; it leaves the v1 `ev` and
`ev`-driving `probability` in place. Quoting `review.json` therefore publishes a
number that belongs to the other path. `sporttery_local.main` prints exactly
that field, so the console line and the written report can disagree.

These tests fix the arithmetic of each path independently. They do not assert
that either path is correct as a forecast — only that each identity holds and
that the detector reports a mismatch instead of silently merging them.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sporttery_ev_consistency as consistency  # noqa: E402


def single_row(p_coherent: float, p_legacy: float, sp: str, cost_cents: int) -> dict:
    """One selection, one bet — the case where `EV = p x SP - 1` must hold exactly."""
    unit_cents = int(round(2 * float(sp) * 100))
    return {
        "ticket_id": "single_demo",
        "series_title": "单关",
        "metrics": {"cost_cents": cost_cents, "ev": None},
        "selections": [{"probability": p_coherent, "legacy_probability": p_legacy,
                        "sp": float(sp), "match_id": "周日007",
                        "play": "SPF", "outcome": "客胜"}],
        "components": [{"selection_indices": [0], "multiplier": 1,
                        "sp_product_decimal": sp, "unit_gross_cents": unit_cents}],
        "legacy_components": [{"selections": [0], "sp_product": float(sp),
                               "gross_if_wins_yuan": 2.0 * float(sp),
                               "probability": p_legacy}],
    }


class SinglePathIdentityTests(unittest.TestCase):
    def test_coherent_path_reproduces_p_sp_minus_one(self):
        p = 0.5743133084865434
        row = single_row(p, 0.5561264491204533, "1.56", 200)
        result = consistency.check_ticket(row)
        self.assertAlmostEqual(result["recomputed_coherent_ev"], p * 1.56 - 1, places=12)

    def test_legacy_path_reproduces_p_sp_minus_one(self):
        p1 = 0.5561264491204533
        row = single_row(0.5743133084865434, p1, "1.56", 200)
        result = consistency.check_ticket(row)
        self.assertAlmostEqual(result["recomputed_legacy_ev"], p1 * 1.56 - 1, places=12)

    def test_the_two_paths_are_not_equal_on_this_selection(self):
        """0.5743 vs 0.5561 at SP 1.56 is a 2.8pp gap — large enough to matter."""
        row = single_row(0.5743133084865434, 0.5561264491204533, "1.56", 200)
        result = consistency.check_ticket(row)
        self.assertFalse(result["paths_agree"])
        gap = abs(result["recomputed_coherent_ev"] - result["recomputed_legacy_ev"])
        self.assertAlmostEqual(gap, 0.028371, places=5)

    def test_identical_probabilities_report_no_divergence(self):
        p = 0.223391590
        row = single_row(p, p, "4.00", 200)
        result = consistency.check_ticket(row)
        self.assertTrue(result["paths_agree"])
        self.assertAlmostEqual(result["recomputed_coherent_ev"],
                               result["recomputed_legacy_ev"], places=12)


class MultiStateTests(unittest.TestCase):
    def test_ev_is_the_state_sum_not_an_average(self):
        """A 2x2 combination pays differently per state; averaging is the error.

        Four states, each worth 2 yuan x its own SP. Probabilities sum to 1 only
        across the whole market, so the states in the ticket need not.
        """
        row = {
            "ticket_id": "combo_demo",
            "metrics": {"cost_cents": 800, "ev": None},
            "selections": [
                {"probability": 0.25, "legacy_probability": 0.20},
                {"probability": 0.51, "legacy_probability": 0.50},
                {"probability": 0.28, "legacy_probability": 0.30},
                {"probability": 0.24, "legacy_probability": 0.24},
            ],
            "components": [
                {"selection_indices": [0, 2], "sp_product_decimal": "10.0",
                 "unit_gross_cents": 2000},
                {"selection_indices": [0, 3], "sp_product_decimal": "12.0",
                 "unit_gross_cents": 2400},
                {"selection_indices": [1, 2], "sp_product_decimal": "5.0",
                 "unit_gross_cents": 1000},
                {"selection_indices": [1, 3], "sp_product_decimal": "6.0",
                 "unit_gross_cents": 1200},
            ],
            "legacy_components": [],
        }
        result = consistency.check_ticket(row)
        expected = (0.25 * 0.28 * 2000 + 0.25 * 0.24 * 2400
                    + 0.51 * 0.28 * 1000 + 0.51 * 0.24 * 1200) / 800 - 1
        self.assertAlmostEqual(result["recomputed_coherent_ev"], expected, places=12)

    def test_missing_probability_yields_no_ev_rather_than_zero(self):
        row = {
            "ticket_id": "blocked_demo",
            "metrics": {"cost_cents": 400, "ev": None},
            "selections": [{"probability": None, "legacy_probability": None}],
            "components": [{"selection_indices": [0], "sp_product_decimal": "4.0",
                            "unit_gross_cents": 800}],
            "legacy_components": [],
        }
        result = consistency.check_ticket(row)
        self.assertIsNone(result["recomputed_coherent_ev"])


class EndToEndDetectionTests(unittest.TestCase):
    """A run directory with two disagreeing paths must be flagged, not averaged."""

    def test_detector_reports_the_legacy_ev_in_review_json(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            p2 = 0.5743133084865434
            p1 = 0.5561264491204533
            trust = {
                "rows": [{
                    "ticket_id": "single_demo",
                    "series_title": "单关",
                    "metrics": {"cost_cents": 200, "ev": p2 * 1.56 - 1},
                    "selections": [{"probability": p2, "legacy_probability": p1,
                                    "legacy_ev": p1 * 1.56 - 1, "sp": 1.56,
                                    "match_id": "周日007", "play": "SPF", "outcome": "客胜"}],
                    "components": [{"selection_indices": [0], "sp_product_decimal": "1.56",
                                    "unit_gross_cents": 312}],
                    "legacy_components": [{"selections": [0], "sp_product": 1.56,
                                           "gross_if_wins_yuan": 2.0 * 1.56,
                                           "probability": p1}],
                }],
            }
            review = {"tickets": [{
                "id": "single_demo", "ev": p1 * 1.56 - 1,
                "selections": [{"match_id": "周日007", "play": "SPF",
                                "outcome": "客胜", "probability": p1}],
            }]}
            (run / "trust.json").write_text(json.dumps(trust), encoding="utf-8")
            (run / "review.json").write_text(json.dumps(review), encoding="utf-8")

            import io
            from contextlib import redirect_stdout
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = consistency.main(["--run", str(run),
                                         "--json-out", str(run / "audit.json")])
            text = buffer.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("v1_legacy", text)
            self.assertIn("review.json still carries the v1 EV", text)
            self.assertIn("review.json=v1", text)

            payload = json.loads((run / "audit.json").read_text(encoding="utf-8"))
            self.assertEqual(len(payload["problems"]), 1)
            self.assertEqual(payload["tickets"][0]["review_json_path"], "v1_legacy")


class HistoryBindingTests(unittest.TestCase):
    """`--history` must reach freeze_outputs, not only build_audit.

    The 2026-11-29 19:07 run printed a full history table in section 3 while its
    manifest recorded the digest of `None` for history, so the ledger it used was
    never bound to the freeze. This pins the forwarding.
    """

    def test_main_forwards_history_into_the_freeze(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest import mock

        import sporttery_local as local
        import sporttery_trust as trust

        root = Path(__file__).resolve().parents[3]
        run = root / "reports/local_sporttery/20261129_165719_1129/20261129_190745_439647_684ef349"
        ledger = root / "data/local_sporttery/2026-11-29_history_metrics.json"
        if not (run / "shop_plan.json").exists() or not ledger.exists():
            self.skipTest("frozen 2026-11-29 artifacts unavailable")

        captured = {}
        real = trust.freeze_outputs

        def spy(folder, **kwargs):
            captured.update(kwargs)
            return real(folder, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            args = ["--plan", str(run / "shop_plan.json"),
                    "--snapshot", str(run / "snapshot.json"),
                    "--evidence", str(run / "evidence.json"),
                    "--annotations", str(run / "annotations.json"),
                    "--history", str(ledger), "--out-dir", tmp]
            with mock.patch.object(local, "fetch_json",
                                   side_effect=AssertionError("replay must not fetch")), \
                    mock.patch.object(trust, "freeze_outputs", spy), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(local.main(args), 0)

        self.assertIn("history", captured)
        self.assertIsNotNone(captured["history"])
        self.assertEqual(captured["history"], json.loads(ledger.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
