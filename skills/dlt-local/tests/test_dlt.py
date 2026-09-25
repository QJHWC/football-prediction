import contextlib
from datetime import date, timedelta
import importlib.util
import io
import itertools
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dlt.py"
spec = importlib.util.spec_from_file_location("dlt", SCRIPT)
dlt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dlt)


def history(n=105):
    return [{"issue": f"20{i+1:03}", "date": (date(2020, 1, 1)+timedelta(days=i)).isoformat(),
             "front": [1, 2, 3, 4, 5], "back": [1, 2]} for i in range(n)]


class SamplingTests(unittest.TestCase):
    def test_legality_unique(self):
        for mode in ("uniform", "history_weighted"):
            ts = dlt.tickets(1, mode, 100, dlt.history_weights(history()))
            self.assertEqual(len({dlt.digest(t) for t in ts}), 100)
            for t in ts:
                dlt.validate_row(dict(t, issue="20001", date="2020-01-01"))

    def test_small_space_uniform_enumeration(self):
        # Equal-weight sequential draws: 4*3 ordered paths -> six equally likely pairs.
        class Oracle:
            def __init__(self, path):
                self.path = iter(path)
            def randrange(self, total):
                value = next(self.path)
                assert value < total
                return value
        counts = dlt.Counter(tuple(dlt.weighted_sample(Oracle(p), [1]*4, 2))
                             for p in itertools.product(range(4), range(3)))
        self.assertEqual(len(counts), 6)
        self.assertEqual(set(counts.values()), {2})

    def test_weight_formula(self):
        fw, bw = dlt.history_weights(history())
        self.assertEqual(fw[:5], [101]*5)
        self.assertEqual(fw[5:], [1]*30)
        self.assertEqual(bw, [101, 101]+[1]*10)

    def test_missing_history(self):
        r = dlt.generate(history(99), 1)
        self.assertEqual(r["weighted_status"], "HISTORY_LT_100")
        self.assertEqual(len(r["uniform"]), 5)
        self.assertEqual(r["history_weighted"], [])

    def test_history_descriptive_statistics(self):
        r = dlt.generate(history(), 1)
        self.assertEqual(r["history_statistics"]["front"][0]["frequency"], 100)
        self.assertEqual(r["history_statistics"]["front"][5]["missing_in_window"], 100)

    def test_native_uniform_sample_small_enumeration(self):
        class EnumeratedRandom(random.Random):
            def __init__(self, path):
                self.path = iter(path)
            def _randbelow(self, n):
                result = next(self.path)
                assert result < n
                return result
        counts = dlt.Counter(tuple(sorted(EnumeratedRandom(p).sample(range(4), 2)))
                             for p in itertools.product(range(4), range(3)))
        self.assertEqual(set(counts.values()), {2})
        self.assertEqual(len(counts), 6)

    def test_future_invariance(self):
        rows = history()
        cutoff = rows[101]["date"]
        expected = dlt.generate(rows, 1, cutoff=cutoff)
        rows[-1]["front"] = [10, 11, 12, 13, 14]
        self.assertEqual(expected, dlt.generate(rows, 1, cutoff=cutoff))

    def test_input_order(self):
        rows = history()
        self.assertEqual(dlt.generate(rows, 1), dlt.generate(list(reversed(rows)), 1))

    def test_stable_seed_across_processes(self):
        import os
        code = f"import runpy; print(runpy.run_path({str(SCRIPT)!r})['stable_seed']('test'))"
        a = subprocess.check_output([sys.executable, "-B", "-c", code], env=dict(os.environ, PYTHONHASHSEED="1"))
        b = subprocess.check_output([sys.executable, "-B", "-c", code], env=dict(os.environ, PYTHONHASHSEED="2"))
        self.assertEqual(a, b)

    def test_invalid_count_weights(self):
        for n in (0, 101):
            with self.assertRaises(ValueError):
                dlt.tickets(1, "uniform", n)
        with self.assertRaises(ValueError):
            dlt.weighted_sample(random.Random(1), [0, 1], 1)

    def test_no_purchase_and_no_target_invention(self):
        r = dlt.generate(history(), 1)
        self.assertIsNone(r["target_issue"])
        self.assertFalse(r["actual_purchase"])
        self.assertFalse(r["advantage_claim"])
        self.assertEqual(r["first_prize_probability"]["denominator"], 21425712)


class DataTests(unittest.TestCase):
    def test_conflicts_quarantine_all(self):
        a = history(1)[0]
        b = dict(a, back=[3, 4])
        rows, q = dlt.reconcile([a, b])
        self.assertEqual(rows, [])
        self.assertEqual(q["conflicts"][0]["reason"], "SOURCE_CONFLICT")
        self.assertEqual(dlt.reconcile([b, a])[0], [])

    def test_duplicates_retained_evidence_not_rows(self):
        rows, q = dlt.reconcile(history(1)*2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["evidence"]), 2)
        self.assertEqual(q["duplicate_observations"], 1)

    def test_invalid_and_future(self):
        for change in ({"front": [1]*5}, {"back": [1, 13]}, {"front": [True, 2, 3, 4, 5]},
                       {"issue": "21001"}, {"date": "invalid"}):
            self.assertEqual(len(dlt.reconcile([dict(history(1)[0], **change)])[1]["rejected"]), 1)
        self.assertEqual(dlt.reconcile(history(1), today=date(2019, 1, 1))[0], [])

    def test_date_conflict_and_gap(self):
        rows = history(3)
        rows[1]["date"] = rows[0]["date"]
        result, q = dlt.reconcile(rows)
        self.assertEqual(len(q["conflicts"]), 2)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(dlt.reconcile([history(3)[0], history(3)[2]])[1]["gaps"]), 1)

    def test_official_mapping(self):
        payload = {"success": True, "value": {"list": [{"lotteryDrawNum": "26103",
                    "lotteryDrawTime": "2026-09-09", "lotteryDrawResult": "03 16 17 32 35 02 12"}]}}
        item = dlt.parse_payload(payload, "official", {"sha256": "test"})[0]
        self.assertEqual(item["front"], [3, 16, 17, 32, 35])
        self.assertEqual(item["back"], [2, 12])
        with self.assertRaises(ValueError):
            dlt.parse_payload({"success": False}, "official", {})

    def test_backup_mapping(self):
        p = [{"issueNumber": "20001", "drawDate": "2020-01-01", "frontBalls": [1,2,3,4,5], "backBalls": [1,2]}]
        self.assertEqual(dlt.validate_row(dlt.parse_payload(p, "github", {})[0]), history(1)[0])


class OfflineTests(unittest.TestCase):
    def test_sync_failures_preserve_old_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dlt, "fetch", side_effect=OSError("offline")):
            old = Path(tmp)/"old_snapshot.json"
            old.write_text("old immutable evidence")
            out = dlt.sync(tmp)
            snapshot = dlt.load_snapshot(out/"snapshot.json")
            self.assertEqual(snapshot["quality"]["status"], "NO_VALID_HISTORY")
            self.assertEqual(len(snapshot["quality"]["access_errors"]), 2)
            self.assertEqual(old.read_text(), "old immutable evidence")

    def test_sync_official_total_mismatch(self):
        payload = {"success": True, "value": {"total": 2, "pages": 1, "list": [{
            "lotteryDrawNum": "20001", "lotteryDrawTime": "2020-01-01", "lotteryDrawResult": "01 02 03 04 05 01 02"}]}}
        def fake_fetch(url, *_):
            if url.startswith(dlt.OFFICIAL):
                return payload, {"sha256": "synthetic"}
            raise OSError("offline")
        with tempfile.TemporaryDirectory() as tmp, patch.object(dlt, "fetch", side_effect=fake_fetch):
            out = dlt.sync(tmp)
            snapshot = dlt.load_snapshot(out/"snapshot.json")
            self.assertFalse(snapshot["quality"]["official_complete"])
            self.assertIn("OFFICIAL_TOTAL_MISMATCH", snapshot["quality"]["access_errors"][0]["reason"])

    def test_freeze_replay_no_network(self):
        with tempfile.TemporaryDirectory() as tmp, patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network")):
            run = dlt.freeze_generate(None, tmp, 123, 5)
            self.assertTrue(dlt.replay(run)["replayed"])
            r = dlt.read_json(run / "result.json")
            r["seed"] = 999
            (run / "result.json").write_text(json.dumps(r))
            with self.assertRaisesRegex(ValueError, "FREEZE_HASH_MISMATCH"):
                dlt.replay(run)

    def test_snapshot_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"s.json"
            dlt.write_json(p, {"rows": history(), "data_hash": "wrong"})
            with self.assertRaises(ValueError):
                dlt.load_snapshot(p)

    def test_exact_hits(self):
        self.assertEqual(dlt.hits({"front": [1, 2, 6, 7, 8], "back": [2, 3]}, history(1)[0]), (2, 1))

    def test_evaluate_all_seeds_and_targets(self):
        with tempfile.TemporaryDirectory() as tmp, patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network")):
            p = Path(tmp)/"snapshot.json"
            rows = history(102)
            dlt.write_json(p, {"rows": rows, "data_hash": dlt.digest(rows)})
            out = dlt.evaluate(p, tmp)
            r = dlt.read_json(out / "evaluation.json")
            self.assertEqual(r["evaluated_draws"], 2)
            self.assertEqual(r["tickets_per_method"], 1000)
            self.assertEqual(len((out/"outcomes.jsonl").read_text().splitlines()), 400)
            for mode in ("uniform", "history_weighted"):
                self.assertEqual(sum(r["joint_hit_counts"][mode].values()), 1000)

    def test_no_football_imports(self):
        self.assertFalse(any(k.startswith("sporttery") or k.startswith("football") for k in sys.modules))


if __name__ == "__main__":
    unittest.main()
