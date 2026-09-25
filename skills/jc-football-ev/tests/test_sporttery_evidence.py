"""Synthetic/time-travel evidence contracts; no business entrypoints or network."""

import ast
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_evidence as evidence
sys.path.pop(0)

DAY = "2026-09-08"
DECISION = "2026-09-08T09:00:00Z"


def match(mid="9001", day=DAY):
    return {"official_match_id": mid, "sales_day": day, "match_id": "Tuesday008",
            "home": "Home", "away": "Away", "kickoff": "2026-09-08T12:00:00Z"}


def ticket(outcome="home", title="Single"):
    return {"id": "poster-a", "title": title, "pass_type": "Single", "multiplier": 1,
            "legs": [{"match_id": "Tuesday008", "home": "Home", "away": "Away",
                      "selections": [{"play": "SPF", "outcome": outcome}]}]}


def observation(oid="quote", parents=None, upstream="feed-a"):
    return {"id": oid, "provider": "Example", "upstream_id": upstream,
            "market_id": "9001:1x2", "parents": parents or [],
            "content_sha256": "a" * 64, "data_at": "2026-09-08T08:00:00Z",
            "published_at": "2026-09-08T08:01:00Z", "first_seen_at": "2026-09-08T08:02:00Z",
            "fetched_at": "2026-09-08T08:03:00Z", "known_at": "2026-09-08T08:04:00Z"}


def manifest_args():
    plan = {"business_date": DAY, "tickets": [ticket()]}
    source = {**observation(), "source": "Example", "upstream_verified": True}
    return dict(decision_at=DECISION, sales_day=DAY, tickets=plan["tickets"], matches=[match()],
                observations=[observation()], artifacts=[
                    {"role": "poster", "sha256": "b" * 64, "size_bytes": 7,
                     "ticket_ids": ["poster-a"], "first_seen_at": "2026-09-08T08:00:00Z",
                     "known_at": "2026-09-08T08:01:00Z"},
                    {"role": "raw_response", "sha256": "a" * 64, "size_bytes": 10}],
                versions={"code": "test-sha", "model": "test-v1", "rules": "test-rules",
                          "config": "test-config"},
                inputs={"plan": plan, "snapshot": {
                    "fetched_at": "2026-09-08T08:03:00Z", "first_seen_at": "2026-09-08T08:02:00Z",
                    "known_at": "2026-09-08T08:04:00Z"},
                    "evidence": {"matches": [{"match_id": "Tuesday008", "references": [source]}]},
                    "annotations": {}})


class EvidenceTests(unittest.TestCase):
    def test_local_modules_import_only_stdlib_and_the_evidence_contract(self):
        for filename in ("sporttery_evidence.py", "sporttery_ledger.py"):
            tree = ast.parse((SCRIPTS / filename).read_text())
            imports = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(a.name.split(".")[0] for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports.append((node.module or "").split(".")[0])
            self.assertLessEqual(set(imports), sys.stdlib_module_names | {"sporttery_evidence"})
            self.assertFalse({"socket", "urllib", "subprocess", "http"} & set(imports))

    def test_utc_is_explicit_and_naive_is_rejected(self):
        self.assertEqual(evidence.utc_iso("2026-09-08T17:00:00+08:00"), DECISION)
        for value in ("2026-09-08T09:00:00", "2026-09-08", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evidence.utc_timestamp(value)

    def test_snapshot_receipt_adapts_without_backfilling_or_ignoring_conflicts(self):
        args = manifest_args()
        times = copy.deepcopy(args['inputs']['snapshot'])
        args['inputs']['snapshot'] = dict(fetched_at=times['fetched_at'], acquisition_receipt=times)
        manifest = evidence.build_manifest(**args)
        self.assertEqual(manifest['quality'], 'strict_pit')
        self.assertEqual(evidence.verify_manifest(manifest, inputs=args['inputs'])['quality'], 'strict_pit')
        args['inputs']['snapshot']['first_seen_at'] = '2026-09-08T08:00:00Z'
        with self.assertRaisesRegex(ValueError, 'acquisition times conflict'):
            evidence.build_manifest(**args)
        del args['inputs']['snapshot']['first_seen_at']
        args['inputs']['snapshot']['acquisition_receipt']['known_at'] = '2026-09-08T10:00:00Z'
        with self.assertRaisesRegex(ValueError, 'after decision'):
            evidence.build_manifest(**args)
        del args['inputs']['snapshot']['acquisition_receipt']['known_at']
        self.assertIn('snapshot:missing_known_at', evidence.build_manifest(**args)['issues'])

    def test_match_uses_official_id_and_retains_sales_day_alias(self):
        one = evidence.match_identity("9001", DAY)
        two = evidence.match_identity("9001", "2026-09-09")
        self.assertEqual(one["fixture_id"], two["fixture_id"])
        self.assertNotEqual(one["offer_id"], two["offer_id"])
        for mid in (None, "", "Tuesday008", "周二008", True):
            with self.subTest(mid=mid), self.assertRaises(ValueError):
                evidence.match_identity(mid, DAY)

    def test_title_photo_price_and_input_order_do_not_identify_ticket(self):
        base = ticket()
        variant = copy.deepcopy(base)
        variant.update(id="different-image", title="Another title", source_file="new.jpg", multiplier=5)
        variant["legs"][0]["selections"][0]["quoted_sp"] = 9.5
        key = evidence.ticket_identity(base, sales_day=DAY, matches=[match()])
        self.assertEqual(key, evidence.ticket_identity(variant, sales_day=DAY, matches=[match()]))
        self.assertNotEqual(key, evidence.ticket_identity(ticket("away"), sales_day=DAY, matches=[match()]))
        base["legs"][0]["selections"].append({"play": "SPF", "outcome": "draw"})
        variant = copy.deepcopy(base)
        variant["legs"][0]["selections"].reverse()
        self.assertEqual(evidence.ticket_identity(base, sales_day=DAY, matches=[match()]),
                         evidence.ticket_identity(variant, sales_day=DAY, matches=[match()]))

    def test_unknown_handicap_and_ambiguous_mapping_rejected(self):
        value = ticket()
        value["legs"][0]["selections"][0]["play"] = "RQSPF"
        with self.assertRaises(ValueError):
            evidence.ticket_identity(value, sales_day=DAY, matches=[match()])
        with self.assertRaises(ValueError):
            evidence.ticket_identity(ticket(), sales_day=DAY, matches=[match(), match("9002")])

    def test_dag_rejects_dangling_cycles_duplicates_and_parent_future(self):
        a, b = observation("a"), observation("b", ["a"])
        for nodes in ([observation("a", ["missing"])], [a, a],
                      [observation("a", ["b"]), b]):
            with self.subTest(nodes=nodes), self.assertRaises(ValueError):
                evidence.validate_lineage(nodes, decision_at=DECISION)
        b["known_at"] = "2026-09-08T08:02:30Z"
        with self.assertRaises(ValueError):
            evidence.validate_lineage([a, b], decision_at=DECISION)

    def test_republished_same_upstream_is_not_independent_evidence(self):
        a, b = observation("a"), observation("b")
        b["provider"], b["content_sha256"] = "Reseller", "c" * 64
        result = evidence.validate_lineage([a, b], decision_at=DECISION)
        self.assertEqual(result["provenance_group_count"], 1)
        self.assertFalse(result["independence_established"])
        b["upstream_id"] = None
        result = evidence.validate_lineage([a, b], decision_at=DECISION)
        self.assertEqual(result["quality"], "limited_reconstruction")

    def test_no_future_information_or_invented_first_seen(self):
        for field in ("known_at", "first_seen_at", "fetched_at", "published_at", "data_at"):
            node = observation()
            node[field] = "2026-09-08T10:00:00Z"
            with self.subTest(field=field), self.assertRaises(ValueError):
                evidence.validate_lineage([node], decision_at=DECISION)
        node = observation()
        del node["first_seen_at"]
        node["observed_at"] = "2026-09-08T08:00:00Z"
        result = evidence.validate_lineage([node], decision_at=DECISION)
        self.assertEqual(result["quality"], "limited_reconstruction")
        self.assertIsNone(result["nodes"][0]["first_seen_at"])

    def test_manifest_validates_hashes_times_and_input_binding(self):
        args = manifest_args()
        manifest = evidence.build_manifest(**args)
        self.assertEqual(manifest["quality"], "strict_pit")
        self.assertEqual(evidence.verify_manifest(manifest, inputs=args["inputs"])["quality"], "strict_pit")
        bad = copy.deepcopy(manifest)
        bad["decision_at"] = "2026-09-08T10:00:00Z"
        with self.assertRaises(ValueError):
            evidence.verify_manifest(bad)
        with self.assertRaises(ValueError):
            evidence.verify_manifest(manifest, inputs={**args["inputs"], "plan": {}})
        args["matches"][0]["kickoff"] = DECISION
        with self.assertRaises(ValueError):
            evidence.build_manifest(**args)

    def test_missing_material_stays_limited_and_canonical_order_is_stable(self):
        args = manifest_args()
        args["artifacts"] = []
        value = evidence.build_manifest(**args)
        self.assertEqual(value["quality"], "limited_reconstruction")
        a, b = observation("a"), observation("b", ["a"])
        args["observations"] = [a, b]
        one = evidence.build_manifest(**args)
        args["observations"].reverse()
        self.assertEqual(one, evidence.build_manifest(**args))

    def test_forged_quality_is_rejected_even_if_manifest_is_rehashed(self):
        args = manifest_args()
        args["artifacts"] = []
        value = evidence.build_manifest(**args)
        value["quality"], value["issues"] = "strict_pit", []
        del value["manifest_sha256"]
        value["manifest_sha256"] = evidence.canonical_hash(value)
        with self.assertRaises(ValueError):
            evidence.verify_manifest(value)

    def test_only_selected_legs_define_decision_deadline(self):
        args = manifest_args()
        unrelated = {**match("other"), "match_id": "Other009", "kickoff": "2026-09-08T07:00:00Z"}
        args["matches"].append(unrelated)
        value = evidence.build_manifest(**args)
        self.assertEqual(len(value["matches"]), 1)

    def test_current_reference_adapter_keeps_unknown_first_seen_and_one_node_per_feed(self):
        ref = {"source": "Dealer", "source_url": "https://source.invalid/game", "lineage": "one-feed",
               "observed_at": "2026-09-08T08:00:00Z", "kind": "bookmaker",
               "odds_1x2": {"home": 2, "draw": 3, "away": 4}, "btts_yes": .5}
        original = {"matches": [{"match_id": "Tuesday008", "references": [ref]}]}
        nodes = evidence.observations_from_references(original)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["upstream_id"], "one-feed")
        self.assertIsNone(nodes[0]["first_seen_at"])
        self.assertIsNone(nodes[0]["known_at"])
        self.assertIsNone(nodes[0]["content_sha256"])
        self.assertEqual(nodes[0]["observed_at"], ref["observed_at"])
        self.assertEqual(evidence.validate_lineage(nodes, decision_at=DECISION)["quality"], "limited_reconstruction")
        ref["observed_at"] = "2026-09-08T10:00:00Z"
        with self.assertRaises(ValueError):
            evidence.validate_lineage(evidence.observations_from_references(original), decision_at=DECISION)

    def test_input_future_snapshot_and_dropped_future_reference_still_rejected(self):
        args = manifest_args()
        args["inputs"]["snapshot"] = {"fetched_at": "2026-09-08T10:00:00Z"}
        with self.assertRaises(ValueError):
            evidence.build_manifest(**args)
        args["inputs"]["snapshot"] = {}
        args["inputs"]["evidence"] = {"matches": [{"match_id": "x", "references": [
            {"source": "late", "observed_at": "2026-09-08T10:00:00Z"}]}]}
        with self.assertRaises(ValueError):
            evidence.build_manifest(**args)

    def test_inventory_reads_mentor_rows_and_preserves_poster_labels(self):
        plan = {"business_date": DAY, "tickets": [ticket()]}
        mentor = {"rows": [{"ticket_id": "poster-a", "unavailable": True, "series_id": "single",
                             "series_title": "Single", "buy_qualified": False}]}
        value = evidence.inventory_entry(plan, mentor=mentor)
        self.assertEqual(value["tickets"][0]["status"], "unavailable")
        self.assertEqual(value["tickets"][0]["series_id"], "single")

    def test_empty_hashed_inputs_do_not_establish_strict_evidence(self):
        args = manifest_args()
        args["inputs"]["snapshot"] = {}
        args["inputs"]["evidence"] = {}
        manifest = evidence.build_manifest(**args)
        self.assertEqual(manifest["quality"], "limited_reconstruction")
        self.assertEqual(evidence.verify_manifest(manifest, inputs=args["inputs"])["quality"], "limited_reconstruction")

    def test_unbound_predictions_and_original_legacy_hashes(self):
        args = manifest_args()
        manifest = evidence.build_manifest(**args)
        plan = args["inputs"]["plan"]
        review = {"generated_at": DECISION, "business_date": DAY, "matches": [match()]}
        entry = evidence.inventory_entry(plan, review=review, snapshot=args["inputs"]["snapshot"],
                                         evidence=args["inputs"]["evidence"], annotations={}, manifest=manifest)
        self.assertEqual(entry["quality"], "limited_reconstruction")
        review["plan_sha256"] = hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertIn("plan", evidence.inventory_entry(plan, review=review)["legacy_hashes_verified"])
        mutated = copy.deepcopy(plan)
        mutated["tickets"][0]["legs"][0]["selections"][0]["outcome"] = "away"
        with self.assertRaises(ValueError):
            evidence.inventory_entry(mutated, review=review)

    def test_artifact_verification_detects_tampered_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            poster = root / "poster.jpg"
            poster.write_bytes(b"original")
            raw = root / "quote.json"
            raw.write_bytes(b"quote")
            args = manifest_args()
            args["artifacts"] = [evidence.hash_artifact(poster, role="poster", allowed_paths=[root],
                                                         ticket_ids=["poster-a"]),
                                 evidence.hash_artifact(raw, role="raw_response", allowed_paths=[root])]
            value = evidence.build_manifest(**args)
            self.assertEqual(len(evidence.verify_manifest(value, allowed_paths=[root])["artifacts_verified"]), 2)
            poster.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                evidence.verify_manifest(value, allowed_paths=[root])

    def test_explicit_hash_paths_reject_credentials_and_symlink_escape(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as outside:
            root = Path(tmp)
            poster = root / "poster.jpg"
            poster.write_bytes(b"poster")
            result = evidence.hash_artifact(poster, role="poster", allowed_paths=[root])
            self.assertEqual(result["sha256"], hashlib.sha256(b"poster").hexdigest())
            with self.assertRaises(ValueError):
                evidence.hash_artifact(poster, role="poster", allowed_paths=[])
            for name in ("jp_bian.pem", ".env", "api_credentials.json", "wallet.key"):
                secret = root / name
                secret.write_bytes(b"synthetic credential")
                with self.subTest(name=name), self.assertRaises(ValueError):
                    evidence.hash_artifact(secret, role="raw_response", allowed_paths=[root])
            target = Path(outside) / "raw.json"
            target.write_bytes(b"{}")
            (root / "escape.json").symlink_to(target)
            with self.assertRaises(ValueError):
                evidence.hash_artifact(root / "escape.json", role="raw_response", allowed_paths=[root])

    def test_all_posters_retained_without_changing_old_inputs(self):
        plan = {"business_date": DAY, "tickets": [ticket(), {**ticket("draw"), "id": "pending"}]}
        review = {"generated_at": DECISION, "business_date": DAY, "matches": [match()],
                  "tickets": [{"id": "poster-a", "action": "unavailable"},
                              {"id": "pending", "status": "pending"}]}
        before = json.dumps([plan, review], sort_keys=True)
        entry = evidence.inventory_entry(plan, review=review)
        self.assertEqual(entry["quality"], "limited_reconstruction")
        self.assertEqual({t["ticket_id"] for t in entry["tickets"]}, {"poster-a", "pending"})
        self.assertEqual(entry["tickets"][1]["status"], "pending")
        self.assertEqual(before, json.dumps([plan, review], sort_keys=True))
        self.assertEqual(evidence.inventory_entry(plan)["quality"], "poster_only")

    def test_inventory_reads_only_explicit_frozen_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shop_plan.json").write_text(json.dumps({"business_date": DAY, "tickets": [ticket()]}))
            item = evidence.read_inventory(root, allowed_paths=[root])
            self.assertEqual(len(item["tickets"]), 1)
            self.assertEqual(item["quality"], "poster_only")


if __name__ == "__main__":
    unittest.main()
