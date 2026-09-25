"""Offline synthetic evidence/score tests; no historical artifacts are written."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dlt_prospective.py"
SPEC = importlib.util.spec_from_file_location("dlt_prospective", SCRIPT)
p = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(p)

RAW = b"Synthetic target announcement: 20001, 2020-01-01, 21:00 +08:00"
GENERATED = "2019-12-31T12:00:00+00:00"
OBSERVED = "2020-01-01T14:00:00+00:00"


def evidence(raw=RAW, fetched="2019-12-31T10:00:00+00:00"):
    return {"source": "official", "url": "https://www.lottery.gov.cn/test/target",
            "sha256": hashlib.sha256(raw).hexdigest(), "fetched_at": fetched,
            "source_published_at": None}


def target():
    extracted = {"issue": "20001", "date": "2020-01-01",
                 "draw_at": "2020-01-01T21:00:00+08:00"}
    return dict(extracted, timezone="Asia/Shanghai",
                evidence=dict(evidence(), extracted=extracted.copy()))


def snapshot():
    rows = [{"issue": "19100", "date": "2019-12-30", "front": [1, 2, 3, 4, 5],
             "back": [1, 2], "evidence": [evidence()]}]
    return {"rows": rows, "data_hash": p._digest(rows),
            "fetched_at": "2019-12-31T11:00:00Z"}


def run(run_id="run-a", known_target=True):
    result = {"run_id": run_id, "generated_at": GENERATED,
              "target": target() if known_target else None,
              "input_evidence": {"snapshot": snapshot()},
              "protocol_version": "synthetic-protocol-v2",
              "methods": {
                  "uniform": {"status": "ready", "tickets": [
                      {"front": [1, 2, 3, 4, 5], "back": [1, 2]},
                      {"front": [6, 7, 8, 9, 10], "back": [3, 4]}]},
                  "paper_shadow": {"status": "blocked", "tickets": None,
                                   "reasons": ["PAPER_SPEC_INCOMPLETE"]}}}
    result["target_validation"] = p.validate_target(result["target"], GENERATED,
                                                    result["input_evidence"]["snapshot"],
                                                    evidence_bytes=RAW)
    return result


def draw(front=None, back=None):
    return {"issue": "20001", "date": "2020-01-01", "draw_at": "2020-01-01T13:00:00Z",
            "front": front or [1, 2, 3, 4, 5], "back": back or [1, 2],
            "evidence": evidence(b"Synthetic draw result", "2020-01-01T13:05:00Z")}


def rules(start="20001"):
    # Synthetic fixture scope: not an assertion about the actual 2020 rules.
    return {"version": "synthetic-seven-tiers", "effective_from_issue": start,
            "effective_to_issue": None,
            "evidence": evidence(b"Synthetic rules", "2019-12-31T10:00:00Z"),
            "tiers": {"1": [[5, 2]], "2": [[5, 1]], "3": [[5, 0], [4, 2]],
                      "4": [[4, 1]], "5": [[4, 0], [3, 2]], "6": [[3, 1], [2, 2]],
                      "7": [[3, 0], [2, 1], [1, 2], [0, 2]]}}


class TargetTests(unittest.TestCase):
    def test_unknown_is_not_issue_plus_one(self):
        result = p.validate_target(None, GENERATED, snapshot())
        self.assertIsNone(result["target"])
        self.assertFalse(result["prospective_eligible"])
        self.assertEqual(["TARGET_UNCONFIRMED"], result["reasons"])

    def test_raw_receipt_binding_is_not_official_authentication(self):
        result = p.validate_target(target(), GENERATED, snapshot(), evidence_bytes=RAW)
        self.assertTrue(result["prospective_eligible"])
        self.assertEqual("evidence_bound", result["status"])
        self.assertEqual("raw_bound_manual_extract", result["verification_level"])
        self.assertFalse(result["official_contents_independently_authenticated"])
        self.assertEqual("2020-01-01T13:00:00+00:00", result["target"]["draw_at"])

    def test_missing_raw_is_only_transcription(self):
        result = p.validate_target(target(), GENERATED, snapshot())
        self.assertFalse(result["prospective_eligible"])
        self.assertEqual("official_transcription", result["status"])
        self.assertIn("TARGET_RAW_EVIDENCE_MISSING", result["reasons"])

    def test_raw_and_manual_extract_must_match(self):
        result = p.validate_target(target(), GENERATED, snapshot(), evidence_bytes=b"wrong")
        self.assertIn("TARGET_RAW_HASH_MISMATCH", result["reasons"])
        altered = target()
        altered["evidence"]["extracted"]["issue"] = "20002"
        result = p.validate_target(altered, GENERATED, snapshot(), evidence_bytes=RAW)
        self.assertIn("TARGET_EXTRACTED_FIELDS_MISMATCH", result["reasons"])

    def test_unknown_timezone_naive_and_date_mismatch_block(self):
        for key, value, reason in (
                ("timezone", "Never/Exists", "TARGET_TIMEZONE_UNKNOWN"),
                ("draw_at", "2020-01-01T21:00:00", "TARGET_DRAW_AT_TIMEZONE_REQUIRED"),
                ("draw_at", "2020-01-01T23:00:00Z", "TARGET_DRAW_DATE_MISMATCH")):
            with self.subTest(key=key, value=value):
                altered = dict(target(), **{key: value})
                result = p.validate_target(altered, GENERATED, evidence_bytes=RAW)
                self.assertIn(reason, result["reasons"])

    def test_generation_and_receipt_must_precede_draw(self):
        result = p.validate_target(target(), "2020-01-01T13:00:00Z", evidence_bytes=RAW)
        self.assertIn("GENERATION_NOT_BEFORE_DRAW", result["reasons"])
        altered = target()
        altered["evidence"]["fetched_at"] = "2019-12-31T13:00:00Z"
        result = p.validate_target(altered, GENERATED, evidence_bytes=RAW)
        self.assertIn("TARGET_FETCHED_AFTER_CUTOFF", result["reasons"])

    def test_published_after_fetch_and_spoofed_official_domain_block(self):
        altered = target()
        altered["evidence"]["source_published_at"] = "2019-12-31T11:00:00Z"
        result = p.validate_target(altered, GENERATED, evidence_bytes=RAW)
        self.assertIn("TARGET_PUBLISHED_AFTER_FETCH", result["reasons"])
        altered["evidence"]["url"] = "https://lottery.gov.cn.example.org/target"
        result = p.validate_target(altered, GENERATED, evidence_bytes=RAW)
        self.assertIn("TARGET_OFFICIAL_SOURCE_REQUIRED", result["reasons"])

    def test_snapshot_downloaded_later_cannot_be_historical_foreknowledge(self):
        later = snapshot()
        later["fetched_at"] = "2026-09-11T00:00:00Z"
        result = p.validate_target(target(), GENERATED, later, evidence_bytes=RAW)
        self.assertFalse(result["prospective_eligible"])
        self.assertIn("SNAPSHOT_FETCHED_AFTER_GENERATION", result["reasons"])

    def test_missing_receipt_and_data_tamper_block(self):
        missing = snapshot()
        del missing["fetched_at"]
        result = p.validate_target(target(), GENERATED, missing, evidence_bytes=RAW)
        self.assertIn("SNAPSHOT_FETCHED_AT_TIMEZONE_REQUIRED", result["reasons"])
        changed = snapshot()
        changed["rows"][0]["front"][0] = 11
        result = p.validate_target(target(), GENERATED, changed, evidence_bytes=RAW)
        self.assertIn("SNAPSHOT_DATA_HASH_MISMATCH", result["reasons"])

    def test_target_and_future_rows_never_enter_evidence(self):
        changed = snapshot()
        changed["rows"].append({"issue": "20001", "date": "2020-01-01",
                                "front": [1, 2, 3, 4, 5], "back": [1, 2]})
        changed["data_hash"] = p._digest(changed["rows"])
        result = p.validate_target(target(), GENERATED, changed, evidence_bytes=RAW)
        self.assertFalse(result["prospective_eligible"])
        self.assertIn("SNAPSHOT_NOT_BEFORE_GENERATION_DAY", result["reasons"])

    def test_history_receipt_cannot_precede_its_draw(self):
        changed = snapshot()
        changed["rows"][0]["evidence"][0]["fetched_at"] = "2019-12-29T00:00:00Z"
        changed["data_hash"] = p._digest(changed["rows"])
        result = p.validate_target(target(), GENERATED, changed, evidence_bytes=RAW)
        self.assertIn("HISTORY_FETCHED_BEFORE_DRAW_DATE", result["reasons"])

    def test_no_snapshot_can_support_history_free_math(self):
        result = p.validate_target(target(), GENERATED, None, evidence_bytes=RAW)
        self.assertTrue(result["prospective_eligible"])
        self.assertEqual("not_used", result["snapshot_validation"]["status"])

    def test_backdated_snapshot_receipt_is_not_first_observation(self):
        data = snapshot()
        data["fetched_at"] = "2019-12-29T12:00:00Z"
        result = p.validate_target(target(), GENERATED, data, evidence_bytes=RAW)
        self.assertIn("SNAPSHOT_FETCHED_BEFORE_CONTAINED_DRAW", result["reasons"])
        data["fetched_at"] = "2019-12-30T12:00:00Z"
        result = p.validate_target(target(), GENERATED, data, evidence_bytes=RAW)
        self.assertIn("SNAPSHOT_SAME_DAY_DRAW_TIME_UNCONFIRMED", result["reasons"])

    def test_malformed_target_and_row_return_explicit_reason(self):
        self.assertIn("TARGET_INVALID", p.validate_target([], GENERATED, snapshot())["reasons"])
        data = snapshot()
        data["rows"] = [None]
        data["data_hash"] = p._digest(data["rows"])
        self.assertIn("INVALID_DRAW_ROW", p.validate_target(target(), GENERATED, data)["reasons"])


class ScoringTests(unittest.TestCase):
    def test_all_methods_share_one_draw_and_missing_method_remains(self):
        data = run()
        data["methods"]["history"] = copy.deepcopy(data["methods"]["uniform"])
        scored = p.score_run(data, draw(), OBSERVED)
        self.assertEqual(scored["methods"]["uniform"], scored["methods"]["history"])
        self.assertEqual("not_computed", scored["methods"]["paper_shadow"]["status"])
        self.assertFalse(scored["actual_purchase_ledger"])
        self.assertFalse(scored["payouts_calculated"])

    def test_manifest_and_bound_target_required_for_prospective(self):
        data = dict(run(), sealed_at="2019-12-31T12:01:00Z")
        a = p.score_run(data, draw(), OBSERVED, target_evidence_bytes=RAW)
        self.assertFalse(a["prospective_eligible"])
        b = p.score_run(data, draw(), OBSERVED, target_evidence_bytes=RAW, manifest_verified=True)
        self.assertTrue(b["prospective_eligible"])
        c = p.score_run(data, draw(), OBSERVED, manifest_verified=True)
        self.assertTrue(c["prospective_eligible"])
        self.assertTrue(c["target_validation"]["reused_frozen_receipt_validation"])

    def test_missing_seal_is_provisional_not_complete_prospective(self):
        scored = p.score_run(run(), draw(), OBSERVED, manifest_verified=True)
        self.assertFalse(scored["prospective_eligible"])
        self.assertIsNone(scored["seal_validation"]["sealed_before_draw"])
        self.assertEqual("missing", scored["seal_validation"]["status"])
        self.assertIn("SEAL_TIME_MISSING", scored["prospective_reasons"])
        self.assertEqual("provisional_candidate_unsealed", scored["research_classification"])
        self.assertEqual("scored", scored["methods"]["uniform"]["status"])

    def test_late_or_same_draw_seal_cannot_use_early_generated_time(self):
        baseline = p.score_run(run(), draw(), OBSERVED)
        for sealed_at in ("2020-01-01T13:00:00Z", "2020-01-01T13:01:00Z"):
            with self.subTest(sealed_at=sealed_at):
                data = dict(run(), sealed_at=sealed_at)
                scored = p.score_run(data, draw(), OBSERVED, manifest_verified=True)
                self.assertFalse(scored["prospective_eligible"])
                self.assertFalse(scored["seal_validation"]["sealed_before_draw"])
                self.assertIn("SEAL_NOT_BEFORE_DRAW", scored["prospective_reasons"])
                self.assertEqual(baseline["methods"], scored["methods"])

    def test_seal_before_generation_and_bad_timezone_keep_research_score(self):
        for sealed_at, reason in (
                ("2019-12-31T11:59:59Z", "SEAL_BEFORE_GENERATION"),
                ("2019-12-31T12:01:00", "SEALED_AT_TIMEZONE_REQUIRED"),
                ("2020-01-01T15:00:00Z", "SEAL_AFTER_SCORE_OBSERVATION")):
            with self.subTest(sealed_at=sealed_at):
                scored = p.score_run(dict(run(), sealed_at=sealed_at), draw(), OBSERVED,
                                     manifest_verified=True)
                self.assertFalse(scored["prospective_eligible"])
                self.assertIn(reason, scored["prospective_reasons"])
                self.assertEqual("scored", scored["methods"]["uniform"]["status"])

    def test_seal_equal_generation_is_valid_but_strictly_before_draw(self):
        data = dict(run(), sealed_at=GENERATED)
        scored = p.score_run(data, draw(), OBSERVED, manifest_verified=True)
        self.assertTrue(scored["prospective_eligible"])
        self.assertEqual("valid", scored["seal_validation"]["status"])

    def test_frozen_validation_cannot_be_reused_for_modified_evidence(self):
        data = run()
        data["target"]["evidence"]["fetched_at"] = "2019-12-31T09:00:00Z"
        scored = p.score_run(data, draw(), OBSERVED, manifest_verified=True)
        self.assertFalse(scored["prospective_eligible"])

    def test_unknown_target_requires_explicit_retrospective_assignment(self):
        data = run(known_target=False)
        with self.assertRaisesRegex(ValueError, "TARGET_UNCONFIRMED_FOR_SCORING"):
            p.score_run(data, draw(), OBSERVED)
        scored = p.score_run(data, draw(), OBSERVED, unbound_reason="manual retrospective comparison")
        self.assertFalse(scored["prospective_eligible"])
        self.assertEqual("retrospective_target_assignment", scored["research_classification"])

    def test_result_issue_date_and_clock_are_checked(self):
        wrong = draw()
        wrong["issue"] = "20002"
        with self.assertRaisesRegex(ValueError, "RESULT_TARGET_MISMATCH"):
            p.score_run(run(), wrong, OBSERVED)
        wrong = draw()
        wrong["evidence"]["fetched_at"] = "2020-01-01T12:00:00Z"
        with self.assertRaisesRegex(ValueError, "RESULT_OBSERVED_BEFORE_DRAW"):
            p.score_run(run(), wrong, OBSERVED)

    def test_unknown_historical_rules_only_hits(self):
        for rule in (None, rules(start="26014")):
            scored = p.score_run(run(), draw(), OBSERVED, rules=rule)
            self.assertEqual("RULE_SCOPE_UNKNOWN", scored["rule_scope"]["status"])
            method = scored["methods"]["uniform"]
            self.assertEqual({"0+0": 1, "5+2": 1}, method["hit_counts"])
            self.assertIsNone(method["winning_ticket_count"])
            self.assertIsNone(method["tickets"][0]["prize_tier"])
            self.assertIsNone(method["any_prize"])

    def test_no_cross_ticket_front_back_stitching(self):
        data = run()
        data["methods"]["uniform"]["tickets"][0]["back"] = [3, 4]
        data["methods"]["uniform"]["tickets"][1]["back"] = [1, 2]
        scored = p.score_run(data, draw(), OBSERVED, rules=rules())
        method = scored["methods"]["uniform"]
        self.assertEqual([3, 7], [t["prize_tier"] for t in method["tickets"]])
        self.assertEqual(3, method["best_prize_tier"])
        self.assertNotIn(1, [t["prize_tier"] for t in method["tickets"]])

    def test_duplicate_tickets_and_rule_conditions_rejected(self):
        data = run()
        data["methods"]["uniform"]["tickets"] *= 2
        with self.assertRaisesRegex(ValueError, "RUN_DUPLICATE_TICKET"):
            p.score_run(data, draw(), OBSERVED)
        bad_rule = rules()
        bad_rule["tiers"]["7"].append([5, 2])
        with self.assertRaisesRegex(ValueError, "RULE_CONDITION_INVALID"):
            p.score_run(run(), draw(), OBSERVED, rules=bad_rule)

    def test_same_day_unbound_result_requires_draw_time(self):
        result = draw()
        del result["draw_at"]
        with self.assertRaisesRegex(ValueError, "RESULT_DRAW_TIME_REQUIRED_ON_SAME_DAY"):
            p.score_run(run(known_target=False), result, OBSERVED, unbound_reason="research")

    def test_result_cannot_backdate_draw_to_skip_frozen_target(self):
        result = draw()
        result["draw_at"] = "2020-01-01T12:00:00Z"
        with self.assertRaisesRegex(ValueError, "RESULT_DRAW_TIME_CONFLICT_WITH_TARGET"):
            p.score_run(run(), result, OBSERVED)

    def test_truthy_manifest_string_cannot_enable_prospective(self):
        with self.assertRaisesRegex(ValueError, "MANIFEST_VERIFIED_FLAG_INVALID"):
            p.score_run(run(), draw(), OBSERVED, manifest_verified="false")


class AppendOnlyTests(unittest.TestCase):
    def test_retry_is_idempotent_and_files_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = p.append_score(tmp, run(), draw(), OBSERVED)
            before = {f.name: f.read_bytes() for f in Path(tmp).iterdir()}
            b = p.append_score(tmp, run(), draw(), "2020-01-01T15:00:00Z")
            self.assertTrue(a["appended"])
            self.assertFalse(b["appended"])
            self.assertEqual(a["event"]["event_id"], b["event"]["event_id"])
            self.assertEqual(before, {f.name: f.read_bytes() for f in Path(tmp).iterdir()})
            self.assertEqual(1, b["summary"]["independent_draw_count"])

    def test_revision_preserves_old_event_and_replaces_not_adds_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = p.append_score(tmp, run(), draw(), OBSERVED)
            old = Path(tmp, first["event"]["event_id"] + ".event.json").read_bytes()
            changed = draw(front=[11, 12, 13, 14, 15], back=[5, 6])
            with self.assertRaisesRegex(ValueError, "REVISION_REQUIRED_OR_STALE"):
                p.append_score(tmp, run(), changed, OBSERVED)
            with self.assertRaisesRegex(ValueError, "REVISION_REASON_REQUIRED"):
                p.append_score(tmp, run(), changed, OBSERVED, revision_of=first["event"]["event_id"])
            revised = p.append_score(tmp, run(), changed, OBSERVED,
                                     revision_of=first["event"]["event_id"], reason="corrected manual result")
            self.assertEqual(old, Path(tmp, first["event"]["event_id"] + ".event.json").read_bytes())
            summary = revised["summary"]
            self.assertEqual(2, summary["event_count"])
            self.assertEqual(1, summary["superseded_event_count"])
            self.assertEqual(2, summary["method_totals"]["uniform"]["ticket_count"])
            self.assertEqual(0, summary["method_totals"]["uniform"]["front_hits"])
            again = p.append_score(tmp, run(), changed, OBSERVED,
                                   revision_of=first["event"]["event_id"], reason="corrected manual result")
            self.assertFalse(again["appended"])

    def test_same_issue_seeds_not_independent_and_conflict_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = p.append_score(tmp, run("a"), draw(), OBSERVED)
            b = p.append_score(tmp, run("b"), draw(), OBSERVED)
            self.assertEqual(2, b["summary"]["current_run_count"])
            self.assertEqual(1, b["summary"]["independent_draw_count"])
            changed = draw(front=[11, 12, 13, 14, 15], back=[5, 6])
            c = p.append_score(tmp, run("a"), changed, OBSERVED,
                               revision_of=a["event"]["event_id"], reason="draw corrected")
            self.assertEqual(0, c["summary"]["independent_draw_count"])
            self.assertEqual({}, c["summary"]["method_totals"])
            self.assertEqual("DRAW_CONFLICT_PENDING_REVISIONS",
                             c["summary"]["unresolved_issue_conflicts"][0]["reason"])
            d = p.append_score(tmp, run("b"), changed, OBSERVED,
                               revision_of=b["event"]["event_id"], reason="apply same draw correction")
            self.assertEqual(1, d["summary"]["independent_draw_count"])
            self.assertEqual(4, d["summary"]["method_totals"]["uniform"]["ticket_count"])

    def test_foreign_directory_lock_and_tamper_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "existing-ledger.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "NOT_RESEARCH_SCORE_STORE"):
                p.append_score(tmp, run(), draw(), OBSERVED)
            self.assertEqual("{}", Path(tmp, "existing-ledger.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".research_score.lock").touch()
            with self.assertRaisesRegex(ValueError, "RESEARCH_SCORE_STORE_BUSY"):
                p.append_score(tmp, run(), draw(), OBSERVED)
        with tempfile.TemporaryDirectory() as tmp:
            event = p.append_score(tmp, run(), draw(), OBSERVED)["event"]
            event["draw"]["front"][0] = 35
            Path(tmp, event["event_id"] + ".event.json").write_text(json.dumps(event))
            with self.assertRaisesRegex(ValueError, "RESEARCH_EVENT_HASH_MISMATCH"):
                p.read_events(tmp)

    def test_changed_run_identity_is_not_a_second_purchase_or_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            p.append_score(tmp, run(), draw(), OBSERVED)
            changed = run()
            changed["protocol_version"] = "different-experiment"
            with self.assertRaisesRegex(ValueError, "RUN_ID_CONTENT_CONFLICT"):
                p.append_score(tmp, changed, draw(), OBSERVED)

    def test_evidence_only_correction_has_explicit_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = p.append_score(tmp, run(), draw(), OBSERVED)
            corrected = draw()
            corrected["evidence"]["sha256"] = hashlib.sha256(b"new official result evidence").hexdigest()
            with self.assertRaisesRegex(ValueError, "REVISION_REQUIRED_OR_STALE"):
                p.append_score(tmp, run(), corrected, OBSERVED)
            revised = p.append_score(tmp, run(), corrected, OBSERVED,
                                     revision_of=first["event"]["event_id"], reason="source correction only")
            self.assertEqual(2, revised["summary"]["event_count"])
            self.assertEqual(2, revised["summary"]["method_totals"]["uniform"]["ticket_count"])

    def test_attaching_verified_seal_requires_revision_not_new_run_or_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            initial = p.append_score(tmp, run(), draw(), OBSERVED, manifest_verified=True)
            with_seal = dict(run(), sealed_at="2019-12-31T12:01:00Z")
            with self.assertRaisesRegex(ValueError, "REVISION_REQUIRED_OR_STALE"):
                p.append_score(tmp, with_seal, draw(), OBSERVED, manifest_verified=True)
            revised = p.append_score(tmp, with_seal, draw(), OBSERVED, manifest_verified=True,
                                     revision_of=initial["event"]["event_id"],
                                     reason="attach verified manifest final seal")
            self.assertTrue(revised["event"]["prospective_eligible"])
            self.assertEqual(initial["event"]["run_content_hash"], revised["event"]["run_content_hash"])
            self.assertEqual(1, revised["summary"]["current_run_count"])
            self.assertEqual(2, revised["summary"]["method_totals"]["uniform"]["ticket_count"])

    def test_duplicate_event_input_rejected_and_no_network_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = p.append_score(tmp, run(), draw(), OBSERVED)["event"]
            with self.assertRaisesRegex(ValueError, "DUPLICATE_RESEARCH_EVENT_ID"):
                p.summarize_events([event, event])
        source = SCRIPT.read_text()
        for forbidden in ("urllib.request", "requests", "http.client", "sporttery_", "subprocess", "exec("):
            self.assertNotIn(forbidden, source)

    def test_json_file_adapter_does_not_execute_frozen_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("result.json").write_text(json.dumps(run()))
            root.joinpath("draw.json").write_text(json.dumps(draw()))
            root.joinpath("dlt_version.py").write_text("raise RuntimeError('MUST NOT EXECUTE')")
            result = p.score_files(root, root / "draw.json", root / "scores", OBSERVED)
            self.assertTrue(result["appended"])
            self.assertFalse(result["event"]["payouts_calculated"])


if __name__ == "__main__":
    unittest.main()
