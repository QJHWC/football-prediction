"""Offline tests; all writes are synthetic temporary files or caller-owned outputs."""

import ast
from email.message import Message
from fractions import Fraction
from hashlib import sha256
import importlib.util
import io
import itertools
import json
from math import ceil, comb
from pathlib import Path
import random
import shutil
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dlt_research.py"
SPEC = importlib.util.spec_from_file_location("dlt_research_under_test", SCRIPT)
research = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(research)
REGISTRY = json.loads(research.REGISTRY_PATH.read_text())
EVIDENCE = research.SKILL_ROOT.parents[1] / REGISTRY["evidence_bundle"]["path"]


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.network = patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("NETWORK_FORBIDDEN"))
        self.socket = patch.object(socket.socket, "connect", side_effect=AssertionError("NETWORK_FORBIDDEN"))
        self.network.start()
        self.socket.start()
        self.addCleanup(self.network.stop)
        self.addCleanup(self.socket.stop)


class ContractTests(OfflineCase):
    def test_import_does_not_network(self):
        spec = importlib.util.spec_from_file_location("fresh_research", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.shadow_status()["status"], "PAPER_SPEC_INCOMPLETE")

    def test_only_standard_library_imports(self):
        allowed = {"collections", "datetime", "fractions", "hashlib", "html", "itertools",
                   "json", "math", "pathlib", "random", "re", "subprocess", "sys", "urllib"}
        for node in ast.walk(ast.parse(SCRIPT.read_text())):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], allowed)
            elif isinstance(node, ast.ImportFrom):
                self.assertIn(node.module.split(".")[0], allowed)

    def test_all_paper_results_json_safe_and_scoped(self):
        for paper_id in research.list_papers():
            with self.subTest(paper_id=paper_id):
                result = research.research_paper(paper_id)
                self.assertNotIn(result["status"], ("RESEARCH_FAILED", "EVIDENCE_UNAVAILABLE", "VERIFICATION_FAILED"))
                self.assertIsInstance(result["reasons"], list)
                self.assertEqual(len(result["levels"]), 6)
                self.assertFalse(result["prediction_enabled"])
                self.assertFalse(result["purchase_enabled"])
                self.assertFalse(result["advantage_claim"])
                self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_shadow_never_invents_model_or_numbers(self):
        state = research.shadow_status()
        self.assertEqual(state["status"], "PAPER_SPEC_INCOMPLETE")
        self.assertIsInstance(state["reasons"], list)
        self.assertFalse(state["available"])
        self.assertFalse(state["training_performed"])
        self.assertEqual(state["tickets"], [])
        self.assertIsNone(state["predictions"])
        self.assertIsNone(state["model_artifact"])
        self.assertEqual(len(state["missing_spec_fields"]), 15)
        self.assertEqual({item["field"] for item in state["missing_spec_fields"]},
                         set(REGISTRY["papers"]["gao2022"]["missing_spec_fields"]))

    def test_default_read_only_and_deterministic(self):
        with patch.object(research, "_write_new", side_effect=AssertionError("WRITE_FORBIDDEN")):
            first = research.research_paper("liu2025", seed=7)
            random.seed(123456)
            second = research.research_paper("liu2025", seed=7)
            self.assertEqual(first, second)

    def test_positional_out_dir_and_exclusive_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "parent_freeze.json"
            old.write_text("parent-owned")
            result = research.research_paper("Cushing_2024", tmp)
            path = Path(tmp) / "research_cushing2024.json"
            self.assertEqual(json.loads(path.read_text()), result)
            with self.assertRaises(FileExistsError):
                research.research_paper("cushing2024", tmp)
            self.assertEqual(old.read_text(), "parent-owned")

    def test_aliases_and_unknown(self):
        for value, canonical in (("Cushing2024", "cushing2024"), ("gao-2022", "gao2022"),
                                 ("Furedi_1996", "furedi1996"), ("rules", "official_rules_2026")):
            self.assertEqual(research.research_paper(value)["paper_id"], canonical)
        result = research.research_paper("../../unknown")
        self.assertEqual(result["status"], "UNKNOWN_PAPER")
        self.assertTrue(result["reasons"])

    def test_network_requires_explicit_flag_and_output(self):
        with self.assertRaisesRegex(ValueError, "REQUIRES_NEW_OUT_DIR"):
            research.research_paper("gao2022", allow_network=True)
        for value in (1, "true", None):
            with self.assertRaises(ValueError):
                research.research_paper("gao2022", allow_network=value)

    def test_new_acquisition_never_promotes_evidence(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(research, "freeze_public_get") as get:
            get.return_value = {"status": "FETCHED", "http_status": 200, "sha256": "synthetic"}
            result = research.research_paper("gao2022", tmp, allow_network=True)
            self.assertEqual(result["status"], "EVIDENCE_REVIEW_REQUIRED")
            self.assertEqual(result["levels"]["full_text_acquired"]["status"], "NOT_RUN")
            self.assertIsNone(result["results"])
            self.assertFalse(result["prediction_enabled"])
            get.assert_called_once()


class EvidenceTests(OfflineCase):
    def copy_bundle(self, tmp):
        root = Path(tmp) / "evidence"
        shutil.copytree(EVIDENCE, root)
        return root

    def test_entire_source_manifest_hashes(self):
        raw = (EVIDENCE / "evidence_manifest.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), REGISTRY["evidence_bundle"]["manifest_sha256"])
        manifest = json.loads(raw)
        self.assertEqual(len(manifest["artifacts"]), 94)
        for relative, item in manifest["artifacts"].items():
            data = (EVIDENCE / relative).read_bytes()
            self.assertEqual(sha256(data).hexdigest(), item["sha256"], relative)
            self.assertEqual(len(data), item["bytes"], relative)

    def test_relocated_bundle_supports_offline_parent_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.copy_bundle(tmp)
            result = research.research_paper("cushing2024", evidence_dir=root)
            self.assertEqual(result["status"], "CONSTRUCTION_VERIFIED")
            self.assertEqual(result["evidence"]["root"], str(root.resolve()))

    def test_missing_body_blocks_reproduction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.copy_bundle(tmp)
            (root / "sources/cushing2024_pdf/body.pdf").unlink()
            result = research.research_paper("cushing2024", evidence_dir=root)
            self.assertEqual(result["status"], "EVIDENCE_UNAVAILABLE")
            self.assertEqual(result["levels"]["construction_verified"]["status"], "NOT_RUN")

    def test_tampered_body_blocks_reproduction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.copy_bundle(tmp)
            path = root / "sources/cushing2024_pdf/body.pdf"
            path.write_bytes(path.read_bytes() + b"tampered")
            result = research.research_paper("cushing2024", evidence_dir=root)
            self.assertEqual(result["status"], "EVIDENCE_UNAVAILABLE")
            self.assertIn("HASH_MISMATCH", result["reasons"][0])

    def test_tampered_manifest_blocks_reproduction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.copy_bundle(tmp)
            path = root / "evidence_manifest.json"
            path.write_bytes(path.read_bytes() + b" ")
            result = research.research_paper("haigh1997", evidence_dir=root)
            self.assertEqual(result["status"], "EVIDENCE_UNAVAILABLE")
            self.assertIn("MANIFEST_HASH_MISMATCH", result["reasons"][0])

    def test_web_excerpt_never_claims_pdf_hash(self):
        for paper in ("liu2025", "li2002", "haigh1997"):
            result = research.research_paper(paper)
            self.assertIsNone(result["levels"]["full_text_acquired"]["raw_pdf_sha256"])
            self.assertNotEqual(result["levels"]["full_text_acquired"]["status"], "RAW_FULL_TEXT_ACQUIRED")
            self.assertTrue(result["evidence"]["web_captures"])
            for capture in result["evidence"]["web_captures"]:
                self.assertIsNone(capture["original_pdf_sha256"])

    def test_error_pages_are_not_full_text(self):
        result = research.research_paper("gao2022")
        receipts = result["evidence"]["public_get_receipts"]
        self.assertTrue(any(r["http_status"] == 200 and "/404.html" in r["final_url"] for r in receipts))
        self.assertEqual(result["status"], "PAPER_SPEC_INCOMPLETE")
        self.assertEqual(result["levels"]["full_text_acquired"]["status"], "PUBLISHER_ABSTRACT_ONLY")

    def test_source_paths_cannot_escape_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in ("../outside", "/tmp/outside"):
                with self.assertRaisesRegex(ValueError, "UNSAFE"):
                    research._safe_artifact(Path(tmp), path)

    def test_registered_raw_pdf_hashes_agree_with_manifest(self):
        manifest = json.loads((EVIDENCE / "evidence_manifest.json").read_text())
        for paper in REGISTRY["papers"].values():
            if paper["full_text_artifact"]:
                self.assertEqual(paper["raw_pdf_sha256"],
                                 manifest["artifacts"][paper["full_text_artifact"]]["sha256"])

    def test_official_rules_receipts_and_current_parent_mapping(self):
        result = research.research_paper("official_rules_2026")
        self.assertEqual(result["status"], "RULES_VERIFIED")
        checks = result["results"]
        self.assertTrue(checks["matches_reviewed_rule_bytes"])
        self.assertEqual(checks["condition_count"], 13)
        self.assertTrue(checks["conditions_mutually_exclusive"])
        self.assertTrue(checks["union_formula_verified"])
        self.assertEqual(checks["effective_from_issue"], "26014")
        self.assertFalse(checks["draw_time_inferred"])
        for receipt in result["evidence"]["public_get_receipts"]:
            for key in ("requested_url", "final_url", "method", "started_at_utc", "completed_at_utc",
                        "http_status", "body_path", "sha256", "byte_count"):
                self.assertIn(key, receipt)
            self.assertEqual(receipt["method"], "GET")
            self.assertFalse(receipt["credentials_used"])


class MathematicsTests(OfflineCase):
    def test_cushing_complete_exact_certificate(self):
        result = research.verify_pair_design(59, 6, 6, research.cushing_27())
        self.assertEqual(result["total_draws"], 45057474)
        self.assertEqual(result["uncovered_draws"], 0)
        self.assertEqual([len(c["vertices"]) for c in result["components"]], [8, 9, 14, 14, 14])
        self.assertFalse(result["optimality_proved"])

    def test_each_removed_cushing_block_yields_losing_witness(self):
        blocks = research.cushing_27()
        for index in range(27):
            subset = blocks[:index] + blocks[index + 1:]
            result = research.verify_pair_design(59, 6, 6, subset)
            self.assertGreater(result["uncovered_draws"], 0, index)
            witness = set(result["uncovered_witness"])
            self.assertEqual(len(witness), 6)
            self.assertTrue(all(len(witness & set(b)) < 2 for b in subset))

    def test_pair_graph_matches_independent_brute_force(self):
        rng = random.Random(5)
        choices = list(itertools.combinations(range(1, 8), 3))
        for _ in range(30):
            blocks = rng.sample(choices, rng.randrange(0, 10))
            exact = research.exact_small_coverage(7, 3, 3, 2, blocks)
            graph = research.verify_pair_design(7, 3, 3, blocks)
            self.assertEqual(exact["covered_draws"], graph["covered_draws"])

    def test_furedi_construction_and_theorem_bound(self):
        blocks = research.furedi_100()
        result = research.verify_pair_design(90, 5, 5, blocks)
        self.assertEqual(len(blocks), 100)
        self.assertEqual(result["covered_draws"], 43949268)
        self.assertEqual(result["uncovered_draws"], 0)
        bound = research.furedi_lower_bound(90, 5, 5)
        self.assertEqual(bound["bound"], Fraction(498, 5))
        self.assertEqual(bound["integer_bound"], 100)
        self.assertFalse(bound["theorem_reproved"])

    def test_partition_dynamic_program_against_exhaustion(self):
        for n in range(4, 13):
            costs = [a * ceil(Fraction(a - 1, 2)) + (n - a) * ceil(Fraction(n - a - 1, 2))
                     for a in range(n + 1)]
            self.assertEqual(research.furedi_lower_bound(n, 3, 3)["bound"], Fraction(min(costs), 3))

    def test_gordon_orders_cover_all_pairs(self):
        for order in ("lex", "colex", "gordon_lcg"):
            result = research.greedy_cover(7, 3, 2, 2, order=order, seed=1)
            self.assertEqual(result["verification"]["covered_draws"], 21)
            self.assertFalse(result["optimality_proved"])
            self.assertEqual(result, research.greedy_cover(7, 3, 2, 2, order=order, seed=1))

    def test_gordon_lcg_first_swap_matches_paper(self):
        result = research.greedy_cover(5, 3, 2, 2, order="gordon_lcg", seed=1)
        self.assertEqual(result["blocks"][0], (2, 4, 5))

    def test_li_backtracking_optimum_independently_checked(self):
        result = research.li_small_backtrack()
        self.assertEqual(len(result["blocks"]), 4)
        self.assertTrue(result["optimality_proved"])
        self.assertEqual(result["excluded_ticket_counts"], [1, 2, 3])
        triples = list(itertools.combinations(range(1, 8), 3))
        masks = [sum(1 << i for i, draw in enumerate(triples) if len(set(draw) & set(b)) >= 2)
                 for b in triples]
        full = (1 << len(triples)) - 1
        self.assertFalse(any(a | b | c == full for a, b, c in itertools.combinations(masks, 3)))

    def test_invalid_blocks_and_budgets_fail_explicitly(self):
        for block in ((1, 1, 2), (0, 2, 3), (True, 2, 3), (1, 2), (1, 2, 9)):
            with self.assertRaises(ValueError):
                research.verify_pair_design(7, 3, 3, [block])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_BLOCK"):
            research.verify_pair_design(7, 3, 3, [(1, 2, 3)] * 2)
        with self.assertRaisesRegex(ValueError, "BUDGET"):
            research.greedy_cover(35, 5, 2, 2)
        with self.assertRaisesRegex(ValueError, "BUDGET"):
            research.li_small_backtrack(max_nodes=1)
        with self.assertRaisesRegex(ValueError, "BUDGET"):
            research.exact_small_coverage(59, 6, 6, 2, [(1, 2, 3, 4, 5, 6)])


class StatisticalAndLiuTests(OfflineCase):
    def test_liu_original_score_every_trace_step(self):
        for seed in range(5):
            result = research.liu_randomized_greedy(seed=seed)
            candidates = list(itertools.combinations(range(1, 10), 3))
            uncovered = set(itertools.combinations(range(1, 10), 2))
            chosen = []
            for step in result["trace"]:
                scores = []
                for index in step["candidate_indices"]:
                    b = candidates[index]
                    gain = len(set(itertools.combinations(b, 2)) & uncovered)
                    overlaps = sorted((len(set(b) & set(c)) for c in chosen), reverse=True)
                    penalty = sum(v * 11**(len(overlaps) - 1 - i) for i, v in enumerate(overlaps))
                    scores.append((gain - penalty, index))
                best = max(scores, key=lambda value: value[0])
                self.assertEqual((step["score"], step["chosen_index"]), best)
                block = candidates[step["chosen_index"]]
                chosen.append(block)
                uncovered.difference_update(itertools.combinations(block, 2))
            self.assertEqual(chosen, result["blocks"])
            self.assertEqual(sorted(uncovered), result["uncovered_t_subsets"])

    def test_liu_seed_zero_toy_is_not_claimed_as_original_experiment(self):
        result = research.liu_randomized_greedy(seed=0)
        self.assertEqual(result["verification"]["covered_draws"], 72)
        self.assertEqual(result["verification"]["total_draws"], 84)
        self.assertFalse(result["original_experiment_reproduced"])
        self.assertFalse(result["optimality_proved"])

    def test_liu_zero_weight_explicit_prose_choice(self):
        result = research.liu_randomized_greedy(weight=0)
        self.assertTrue(all(step["penalty"] == 0 for step in result["trace"]))
        self.assertTrue(any("W=0" in item for item in result["port_choices"]))

    def test_liu_duplicate_stall_is_reported_not_silently_fixed(self):
        result = research.liu_randomized_greedy(n=3, k=2, t=1, m=3, s=1, weight=3, seed=0)
        self.assertEqual(result["status"], "STALLED_DUPLICATE_BLOCK")
        self.assertEqual(len(result["blocks"]), 1)

    def test_liu_limits_and_weight_constraints(self):
        for change in ({"weight": 3}, {"weight": True}, {"s": 100}, {"n": 59, "k": 6}):
            with self.assertRaises(ValueError):
                research.liu_randomized_greedy(**change)

    def test_liu_partial_sample_remains_partial(self):
        result = research.research_paper("liu2025")["results"]["original_sample_check"]
        self.assertEqual(result["status"], "PAPER_SAMPLE_INCOMPLETE")
        self.assertEqual(result["readable_ticket_count"], 48)
        self.assertEqual(result["missing_ticket_ids"], [17, 34])
        self.assertFalse(result["original_randomized_greedy_sample"])
        self.assertEqual(sum(result["pairwise_overlap_histogram_of_readable_rows"].values()), comb(48, 2))

    def test_haigh_table1_recomputes_published_scalar(self):
        result = research.haigh_table1_recompute()
        self.assertTrue(result["frequency_sum_valid"])
        self.assertEqual(result["without_replacement_statistic"], Fraction(11345, 258))
        self.assertEqual(result["local_rounded_statistic"], "43.97")
        self.assertTrue(result["published_statistic_reproduced"])
        self.assertFalse(result["whole_experiment_reproduced"])

    def test_genest_covariance_example_and_negative_dependencies(self):
        result = research.verify_genest_example()
        self.assertTrue(result["formula_matches_enumeration"])
        self.assertTrue(result["trace_and_trace_square_match"])
        self.assertEqual(result["draws_enumerated"], 10)
        self.assertLess(research.subset_indicator_covariance(5, 3, [1], [2]), 0)
        self.assertEqual(result["pearson_asymptotic_weights"], [Fraction(4, 3), Fraction(1, 3)])

    def test_sorted_positions_not_uniform_and_match_enumeration(self):
        self.assertEqual(research.sorted_position_distribution(5, 2, 1),
                         [Fraction(4, 10), Fraction(3, 10), Fraction(2, 10), Fraction(1, 10), 0])
        for n, k in ((5, 2), (7, 3), (9, 5)):
            draws = list(itertools.combinations(range(1, n + 1), k))
            for rank in range(1, k + 1):
                probabilities = research.sorted_position_distribution(n, k, rank)
                empirical = [Fraction(sum(d[rank - 1] == v for d in draws), len(draws))
                             for v in range(1, n + 1)]
                self.assertEqual(probabilities, empirical)

    def test_coronel_original_inverse_examples(self):
        result = research.verify_coronel_examples()
        self.assertTrue(result["mean_matches_enumeration"])
        self.assertTrue(result["covariance_matches_enumeration"])
        self.assertTrue(result["rank_pmf_normalized"])
        self.assertTrue(all(item["matrix_product_is_identity"] for item in result["section_2_3_examples"]))
        self.assertFalse(result["mexican_italian_history_experiment_reproduced"])


class FakeResponse(io.BytesIO):
    def __init__(self, body, code=200, url="https://example.org/paper.pdf"):
        super().__init__(body)
        self.code, self.url = code, url
        self.headers = Message()
        self.headers["Content-Type"] = "application/pdf"

    def geturl(self):
        return self.url


class PublicGetTests(OfflineCase):
    def test_get_receipt_exact_bytes_no_proxy_no_auth(self):
        raw = b"%PDF-1.4 synthetic"
        opener = Mock()
        opener.open.return_value = FakeResponse(raw)
        with tempfile.TemporaryDirectory() as tmp, patch.object(research, "build_opener", return_value=opener) as build:
            result = research.freeze_public_get("https://example.org/paper.pdf", Path(tmp) / "source", source_id="fake")
            self.assertEqual(result["sha256"], sha256(raw).hexdigest())
            self.assertEqual(result["status"], "FETCHED")
            self.assertFalse(result["full_text_certified"])
            self.assertEqual(build.call_args.args[0].proxies, {})
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertNotIn("Cookie", dict(request.header_items()))
            self.assertNotIn("Authorization", dict(request.header_items()))
            saved = json.loads((Path(tmp) / "source/receipt.json").read_text())
            self.assertEqual(saved, result)

    def test_http_error_body_and_timeout_receipts(self):
        for error in (HTTPError("https://example.org/p", 403, "Forbidden", Message(), io.BytesIO(b"blocked")),
                      URLError("offline")):
            opener = Mock()
            opener.open.side_effect = error
            with tempfile.TemporaryDirectory() as tmp, patch.object(research, "build_opener", return_value=opener):
                result = research.freeze_public_get("https://example.org/p", Path(tmp) / "source", source_id="fake")
                self.assertIn(result["status"], ("HTTP_ERROR", "FETCH_FAILED"))
                self.assertTrue((Path(tmp) / "source/receipt.json").is_file())
                self.assertFalse(result["full_text_certified"])

    def test_no_overwrite_and_invalid_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "existing"
            path.mkdir()
            with self.assertRaises(FileExistsError):
                research.freeze_public_get("https://example.org/p", path, source_id="fake")
            for url in ("file:///tmp/x", "https://user:pass@example.org/p", "ftp://example.org/p"):
                with self.assertRaises(ValueError):
                    research.freeze_public_get(url, Path(tmp) / "new", source_id="fake")
            self.assertFalse((Path(tmp) / "new").exists())

    def test_size_budget_stores_failure_not_full_body(self):
        opener = Mock()
        opener.open.return_value = FakeResponse(b"%PDF-too-large")
        with tempfile.TemporaryDirectory() as tmp, patch.object(research, "build_opener", return_value=opener), \
                patch.object(research, "MAX_SOURCE_BYTES", 4):
            result = research.freeze_public_get("https://example.org/p", Path(tmp) / "source", source_id="fake")
            self.assertEqual(result["status"], "FETCH_FAILED")
            self.assertIsNone(result["body_path"])
            self.assertIn("SIZE_LIMIT", result["error"])


if __name__ == "__main__":
    unittest.main()
