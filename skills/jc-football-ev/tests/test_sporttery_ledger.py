"""Append-only accounting tests using synthetic events and temporary ledgers."""

import copy
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_ledger as ledger
sys.path.pop(0)

DAY = "2026-09-08"


def event(entity="scenario-1", **changes):
    args = dict(ledger_kind="simulation", entity_id=entity, plan_id="plan-a", decision_id="decision-a",
                sales_day=DAY, recorded_at="2026-09-09T08:00:00Z", effective_at="2026-09-09T07:00:00Z",
                status="settled", cost_cents=400, winnings_cents=600, refund_cents=0,
                match_ids=["fixture-a"], rule_version="synthetic-pre-tax-v1",
                evidence=[{"role": "official_result", "sha256": "a" * 64,
                           "known_at": "2026-09-09T07:00:00Z"}])
    args.update(changes)
    return ledger.make_event(**args)


def purchase(tid, cost=400):
    return {"ticket_id": tid, "issued_at": "2026-09-08T09:10:00Z", "receipt_sha256": "b" * 64,
            "components": [{"component_id": "bet-1", "stake_cents": cost,
                            "issued_sp": ["1.50"]}]}


class LedgerTests(unittest.TestCase):
    def test_pure_append_is_idempotent_and_does_not_mutate(self):
        first = event()
        original = []
        values = ledger.append_event(original, first)
        self.assertEqual(original, [])
        self.assertEqual(values, ledger.append_event(values, copy.deepcopy(first)))
        self.assertEqual(len(ledger.rebuild_ledger(values)["latest"]), 1)

    def test_same_entity_conflict_needs_revision_evidence(self):
        first = event()
        for altered in (event(winnings_cents=700), event(recorded_at="2026-09-09T09:00:00Z")):
            with self.subTest(event=altered), self.assertRaises(ValueError):
                ledger.append_event([first], altered)
        for changes in ({"reason": None}, {"evidence": []}, {"supersedes": "missing"}):
            args = dict(supersedes=first["event_id"], reason="official correction",
                        recorded_at="2026-09-09T09:00:00Z", winnings_cents=0)
            args.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                ledger.append_event([first], event(**args))

    def test_revision_counts_only_latest_and_rejects_stale_parent(self):
        first = event()
        revised = event(supersedes=first["event_id"], reason="corrected result",
                        recorded_at="2026-09-09T09:00:00Z", winnings_cents=0)
        values = ledger.append_event([first], revised)
        summary = ledger.summarize_ledger(values)["simulation"]
        self.assertEqual(summary["settled_entities"], 1)
        self.assertEqual(summary["cost_cents"], 400)
        self.assertEqual(summary["hits"], 0)
        self.assertEqual(summary["cost_weighted_roi"], -1)
        self.assertEqual(len(values), 2)
        stale = event(supersedes=first["event_id"], reason="stale competing correction",
                      recorded_at="2026-09-09T10:00:00Z", winnings_cents=900)
        with self.assertRaises(ValueError):
            ledger.append_event(values, stale)

    def test_actual_ids_do_not_merge_identical_plans_and_simulation_is_separate(self):
        proof = [{"role": "payout_receipt", "sha256": "d" * 64,
                  "known_at": "2026-09-09T07:00:00Z"}]
        first = event("actual-1", ledger_kind="actual", purchase=purchase("actual-1"), evidence=proof)
        second = event("actual-2", ledger_kind="actual", purchase=purchase("actual-2"), evidence=proof)
        events = [first, second, event("actual-1")]
        summary = ledger.summarize_ledger(events)
        self.assertEqual(summary["actual"]["settled_entities"], 2)
        self.assertEqual(summary["actual"]["cost_cents"], 800)
        self.assertEqual(summary["simulation"]["cost_cents"], 400)
        self.assertEqual(len(ledger.append_event(events, first)), 3)

    def test_actual_without_receipt_or_sp_is_not_fabricated(self):
        for value in (None, {"ticket_id": "a"}, purchase("wrong-id")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                event("a", ledger_kind="actual", purchase=value)
        p = purchase("a")
        p["components"][0]["stake_cents"] = 200
        with self.assertRaises(ValueError):
            event("a", ledger_kind="actual", purchase=p)

    def test_refund_does_not_count_as_hit_or_zero_cash(self):
        value = event(status="voided", winnings_cents=0, refund_cents=400)
        summary = ledger.summarize_ledger([value])["simulation"]
        self.assertEqual(summary["hits"], 0)
        self.assertEqual(summary["prediction_samples"], 0)
        self.assertEqual(summary["zero_winnings_entities"], 1)
        self.assertEqual(summary["zero_cash_entities"], 0)
        self.assertEqual(summary["cost_weighted_roi"], 0)
        self.assertIsNone(summary["hit_rate"])

    def test_cost_weighted_and_equal_plan_roi_are_distinct(self):
        a = event(cost_cents=1000, winnings_cents=2000)
        b = event("scenario-2", plan_id="plan-b", cost_cents=10000, winnings_cents=0)
        summary = ledger.summarize_ledger([a, b])["simulation"]
        self.assertAlmostEqual(summary["cost_weighted_roi"], -9000 / 11000)
        self.assertEqual(summary["equal_original_plan_roi"], 0)

    def test_pending_and_unavailable_remain_but_do_not_count_returns(self):
        values = [event(status="pending", winnings_cents=None, refund_cents=None),
                  event("scenario-2", status="unavailable", cost_cents=None,
                        winnings_cents=None, refund_cents=None)]
        summary = ledger.summarize_ledger(values)["simulation"]
        self.assertEqual(summary["entities"], 2)
        self.assertEqual(summary["settled_entities"], 0)
        self.assertIsNone(summary["cost_weighted_roi"])

    def test_bad_money_future_evidence_and_tampering_rejected(self):
        for changes in ({"cost_cents": True}, {"cost_cents": 2.5}, {"cost_cents": 0},
                        {"refund_cents": 401}, {"winnings_cents": -1},
                        {"effective_at": "2026-09-10T00:00:00Z"},
                        {"evidence": [{"role": "result", "sha256": "e" * 64,
                                       "known_at": "2026-09-10T00:00:00Z"}]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                event(**changes)
        bad = event()
        bad["winnings_cents"] = 1
        with self.assertRaises(ValueError):
            ledger.rebuild_ledger([bad])

    def test_revision_time_identity_and_non_delta_accounting(self):
        original = event()
        for changes in ({"recorded_at": original["recorded_at"]}, {"plan_id": "other-plan"},
                        {"decision_id": "new-prediction"}, {"entity_id": "different-ticket"}):
            args = {"supersedes": original["event_id"], "reason": "correction",
                    "recorded_at": "2026-09-09T09:00:00Z", **changes}
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                ledger.append_event([original], event(**args))
        revised = event(supersedes=original["event_id"], reason="reclassified refund",
                        recorded_at="2026-09-09T09:00:00Z", status="voided", winnings_cents=0, refund_cents=400)
        totals = ledger.summarize_ledger([original, revised])["simulation"]
        self.assertEqual(totals["cash_return_cents"], 400)
        self.assertEqual(totals["winnings_cents"], 0)

    def test_actual_refund_requires_receipt_and_is_separate_from_winnings(self):
        args = {"entity": "real", "ledger_kind": "actual", "purchase": purchase("real"),
                "status": "voided", "winnings_cents": 0, "refund_cents": 400}
        with self.assertRaises(ValueError):
            event(**args)
        args["evidence"] = [{"role": "refund_receipt", "sha256": "e" * 64,
                             "known_at": "2026-09-09T07:00:00Z"}]
        value = event(**args)
        totals = ledger.summarize_ledger([value])["actual"]
        self.assertEqual(totals["hits"], 0)
        self.assertEqual(totals["cost_weighted_roi"], 0)

    def test_changed_original_plan_with_same_label_remains_a_distinct_entity(self):
        one = event("same-title-a", plan_id="original-content")
        two = event("same-title-b", plan_id="different-content")
        self.assertEqual(len(ledger.rebuild_ledger([one, two])["latest"]), 2)

    def test_file_create_append_and_reopen_are_explicit(self):
        with TemporaryDirectory() as tmp:
            root, path = Path(tmp), Path(tmp) / "new-ledger.json"
            state = ledger.create_ledger_file(path, allowed_directory=root)
            first = event()
            result = ledger.append_event_file(path, first, expected_head=state["head"], allowed_directory=root)
            self.assertEqual(result["events"], [first])
            self.assertEqual(ledger.read_ledger_file(path, allowed_directory=root), result)
            # A retried committed event remains idempotent even with its old head.
            self.assertEqual(ledger.append_event_file(path, first, expected_head=state["head"],
                                                      allowed_directory=root), result)
            with self.assertRaises(ValueError):
                ledger.create_ledger_file(path, allowed_directory=root)
            with self.assertRaises(ValueError):
                ledger.append_event_file(path, event("another"), expected_head=state["head"],
                                         allowed_directory=root)

    def test_protected_ranges_credentials_and_symlinks_refused(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / "frozen"
            frozen.mkdir()
            for path, protected in ((root / "settlement_ledger.json", ()),
                                    (root / "private_key.json", ()),
                                    (frozen / "new.json", (frozen,))):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    ledger.create_ledger_file(path, allowed_directory=root, protected_paths=protected)
            outside = root / "out"
            outside.mkdir()
            (root / "linked").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                ledger.create_ledger_file(root / "linked" / "new.json", allowed_directory=root)

    def test_simultaneous_stale_head_writers_cannot_both_commit(self):
        with TemporaryDirectory() as tmp:
            root, path = Path(tmp), Path(tmp) / "race.json"
            initial = ledger.create_ledger_file(path, allowed_directory=root)
            barrier, outcomes = Barrier(2), []
            def writer(i):
                barrier.wait()
                try:
                    ledger.append_event_file(path, event(str(i)), expected_head=initial["head"],
                                             allowed_directory=root)
                    outcomes.append("committed")
                except (ValueError, BlockingIOError):
                    outcomes.append("conflict")
            workers = [Thread(target=writer, args=(i,)) for i in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
            self.assertEqual(sorted(outcomes), ["committed", "conflict"])
            self.assertEqual(len(ledger.read_ledger_file(path, allowed_directory=root)["events"]), 1)


if __name__ == "__main__":
    unittest.main()
