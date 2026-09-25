import copy
from datetime import date, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import dlt
import dlt_runtime as runtime
import dlt_evaluation as evaluation


def rows(n=105):
    return [{"issue": f"20{i+1:03}", "date": (date(2020, 1, 1)+timedelta(days=i)).isoformat(),
             "front": [1, 2, 3, 4, 5], "back": [1, 2]} for i in range(n)]


def inputs(methods="uniform,history_weighted,high_hit_proven,paper_shadow"):
    data = rows()
    return {"snapshot": {"rows": data, "data_hash": dlt.digest(data), "fetched_at": "2020-04-20T00:00:00+00:00"},
            "seed": 23, "count": 5, "methods": methods, "cutoff": "2020-04-11", "policy": runtime.policy(),
            "target": None, "run_id": "synthetic-not-real", "generated_at": "2020-04-21T01:00:00+00:00"}


class RuntimeTests(unittest.TestCase):
    def test_missing_history_keeps_math_and_null_paper(self):
        value = inputs()
        value["snapshot"] = {"rows": [], "data_hash": dlt.digest([])}
        result = runtime.build_result(value)
        self.assertEqual(result["methods"]["history_weighted"]["status"], "HISTORY_LT_100")
        self.assertIsNone(result["methods"]["paper_shadow"]["coverage"])
        self.assertEqual(len(result["methods"]["high_hit_proven"]["tickets"]), 5)
        self.assertFalse(result["target_validation"]["prospective_eligible"])
        self.assertFalse(result["actual_purchase"])

    def test_future_numbers_do_not_change_candidates(self):
        value = inputs()
        first = runtime.build_result(value)
        changed = copy.deepcopy(value)
        changed["snapshot"]["rows"][-1]["front"] = [10, 11, 12, 13, 14]
        changed["snapshot"]["data_hash"] = dlt.digest(changed["snapshot"]["rows"])
        second = runtime.build_result(changed)
        for method in first["methods"]:
            self.assertEqual(first["methods"][method]["tickets"], second["methods"][method]["tickets"])
            self.assertEqual(first["methods"][method]["coverage"], second["methods"][method]["coverage"])

    def test_old_count_100_supported_but_not_exact(self):
        value = inputs("uniform,high_hit_proven")
        value["count"] = 100
        result = runtime.build_result(value)
        self.assertEqual(len(result["methods"]["uniform"]["tickets"]), 100)
        self.assertIsNone(result["methods"]["uniform"]["coverage"])
        self.assertEqual(result["methods"]["high_hit_proven"]["status"], "EXACT_COUNT_UNSUPPORTED_1_5")

    def test_rules_match_engine_exactly(self):
        from dlt_coverage import winning_tier
        rules = dlt.read_json(runtime.SKILL_ROOT / "references/rules_v2.json")
        expected = {tuple(hit): int(tier) for tier, hits in rules["winning_tiers"].items() for hit in hits}
        self.assertEqual(len(expected), 13)
        for h in range(6):
            for b in range(3):
                self.assertEqual(winning_tier(h, b) or 0, expected.get((h, b), 0))

    def test_source_bundle_offline_replay_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("NETWORK")):
                out = runtime.generate_run(None, tmp, 123, count=1, methods="uniform,high_hit_proven,paper_shadow")
                manifest = runtime.validate_manifest(out, current_code=True)
                self.assertGreaterEqual(len(manifest["source_hashes"]), 10)
                self.assertTrue(runtime.replay_run(out)["replayed"])
                self.assertFalse(runtime.replay_run(out)["network_used"])
                self.assertIsNotNone(runtime.coverage_run(out, tmp))
            path = out / "result.json"
            changed = dlt.read_json(path)
            changed["seed"] = 0
            path.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, "ARTIFACT_HASH_MISMATCH"):
                runtime.replay_run(out)

    def test_code_change_cannot_be_certified_after_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime.freeze_sources(tmp)
            real_sha = runtime._sha
            def change(path):
                return "changed" if Path(path) == runtime.SKILL_ROOT / "scripts/dlt.py" else real_sha(path)
            with patch.object(runtime, "_sha", side_effect=change):
                with self.assertRaisesRegex(ValueError, "SOURCE_CHANGED_DURING_RUN"):
                    runtime.finalize(tmp, "test")
            self.assertFalse((Path(tmp) / "manifest.json").exists())

    def test_unknown_method_rejected(self):
        with self.assertRaises(ValueError):
            runtime.build_result(inputs("anything"))

    def test_local_modules_do_not_import_football_or_trade(self):
        import ast
        forbidden = ("sporttery", "football", "polymarket", "binance", "auto_trade")
        for name in runtime.SOURCE_FILES:
            tree = ast.parse((SCRIPTS / name).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    continue
                self.assertFalse(any(any(word in m for word in forbidden) for m in modules), name)


class EvaluationTests(unittest.TestCase):
    def test_strict_window_and_late_labels(self):
        data = rows()
        target = data[101]
        train = evaluation.history_before(data, target)
        self.assertEqual(train[-1]["issue"], "20101")
        self.assertEqual(len(train), 100)
        altered = copy.deepcopy(data)
        altered[-1]["front"] = [10, 11, 12, 13, 14]
        self.assertEqual(train, evaluation.history_before(altered, target))
        for r in data:
            r["label_available_at"] = r["date"] + "T23:00:00+00:00"
        self.assertTrue(evaluation.verify_time_split(data[:50], data[50:100], data[100:],
                        training_cutoff="2020-03-01T00:00:00+00:00", calibration_cutoff="2020-04-11T00:00:00+00:00")["valid"])
        data[49]["label_available_at"] = "2020-05-01T00:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "LABEL_TIME_LEAK"):
            evaluation.verify_time_split(data[:50], data[50:100], data[100:],
                                         training_cutoff="2020-03-01T00:00:00+00:00", calibration_cutoff="2020-04-11T00:00:00+00:00")

    def test_relabel_has_exact_same_coverage(self):
        from dlt_coverage import evaluate_portfolio
        tickets = dlt.tickets(12, "uniform", 5)
        changed = evaluation.relabel(tickets, 45)
        self.assertEqual(evaluate_portfolio(tickets)["counts"], evaluate_portfolio(changed)["counts"])
        self.assertEqual(changed, evaluation.relabel(tickets, 45))

    def test_real_pipeline_all_methods_failures_draw_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = rows(102)
            snapshot = Path(tmp) / "snapshot.json"
            dlt.write_json(snapshot, {"rows": data, "data_hash": dlt.digest(data), "quality": {"status": "synthetic"}})
            out = evaluation.evaluate_research(snapshot, tmp, seeds=2, replicates=3, workers=1)
            result = dlt.read_json(out / "evaluation.json")
            self.assertEqual(result["evaluated_draws"], 2)
            self.assertEqual(result["records"], 2*2*5)
            records = [json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines()]
            unavailable = [r for r in records if r["method"] == "paper_shadow"]
            self.assertEqual(len(unavailable), 4)
            for row in records:
                if row["status"] == "calculated":
                    self.assertEqual(len(row["tickets"]), 5)
                    self.assertEqual(row["uniform_draw_theory"]["space"], 21425712)
                else:
                    self.assertIsNone(row["metrics"])
            self.assertEqual(result["uncertainty"]["n_draws"], 2)
            self.assertEqual(result["uncertainty"]["status"], "INSUFFICIENT_DATA")
            self.assertFalse(result["advantage_established"])


if __name__ == "__main__":
    unittest.main()
