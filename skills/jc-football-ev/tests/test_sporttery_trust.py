import copy
import hashlib
import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sporttery_local as local
import sporttery_trust as trust
import sporttery_settlement as settlement
import sporttery_evidence as provenance
import test_sporttery_local as f


def inputs():
    raw = f.raw_fixture()
    snapshot = f.snapshot_fixture(raw)
    evidence = f.evidence_fixture(raw, 'poisson')
    plan = f.plan_fixture([f.ticket()])
    notes = dict(business_date=f.DAY, tickets=[dict(ticket_id='Shop-A', series_id='single',
                 label='单关', title_confirmed=True, semantics_confirmed=True, allocation_confirmed=True)])
    return plan, snapshot, evidence, notes


class TrustTests(unittest.TestCase):
    def test_pipeline_has_cent_metrics_and_never_promotes_shadow(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        row = report['rows'][0]
        self.assertIsNotNone(row['metrics'], row.get('calculation_error'))
        self.assertIsNotNone(row['stress'])
        self.assertIn('MODEL_SHADOW_ONLY', row['reason_codes'])
        self.assertIn('EVIDENCE_INSUFFICIENT', row['reason_codes'])
        self.assertEqual(report['purchase_recommendations'], [])
        self.assertEqual(report['manifest']['quality'], 'limited_reconstruction')
        self.assertIn('回本', trust.render(report))

    def test_calculation_failure_is_not_negative_ev(self):
        plan, snapshot, evidence, notes = inputs()
        with mock.patch.object(trust, 'evaluate_portfolio', side_effect=ValueError('forced failure')):
            report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        row = report['rows'][0]
        self.assertIsNone(row['metrics'])
        self.assertEqual(row['value_status'], 'not_computed')
        self.assertNotIn('EV_NOT_POSITIVE', row['reason_codes'])
        self.assertIn('CALCULATION_FAILED', row['reason_codes'])
        self.assertFalse(row['purchase_eligible'])

    def test_late_first_seen_blocks_even_if_observed_at_is_old(self):
        plan, snapshot, evidence, notes = inputs()
        evidence['matches'][0]['references'][0]['first_seen_at'] = (f.NOW + timedelta(seconds=1)).isoformat()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertIsNone(report['rows'][0]['metrics'])
        self.assertEqual(report['relative_shortlist'], [])

    def test_gate_ignores_chinese_reason_wording(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        one = trust.ticket_data_codes(plan['tickets'][0], review['tickets'][0], notes['tickets'][0],
                                     local.snapshot_matches(snapshot), snapshot, evidence, f.NOW)
        for row in review['tickets'][0]['selections']:
            row['reasons'] = ['已开赛 停售 this is merely presentation']
        two = trust.ticket_data_codes(plan['tickets'][0], review['tickets'][0], notes['tickets'][0],
                                     local.snapshot_matches(snapshot), snapshot, evidence, f.NOW)
        self.assertEqual(one, two)
        self.assertNotIn('SALE_STATE_STALE', two)

    def test_missing_semantics_amount_and_stale_are_explicit(self):
        plan, snapshot, evidence, notes = inputs()
        notes['tickets'][0].update(semantics_confirmed=False, allocation_confirmed=False)
        snapshot['fetched_at'] = (f.NOW - timedelta(hours=1)).isoformat()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        codes = report['rows'][0]['reason_codes']
        for code in ('ODDS_STALE', 'STAKE_OR_PASS_MISSING', 'SELECTION_SEMANTICS_PENDING'):
            self.assertIn(code, codes)
        self.assertEqual(report['purchase_recommendations'], [])

    def test_half_full_remains_unqualified(self):
        plan, snapshot, evidence, notes = inputs()
        plan['tickets'][0]['legs'][0]['selections'] = [f.selection('BQC', '胜胜')]
        ref = evidence['matches'][0]['references'][0]
        ref.update(first_half_share=.45, first_half_source='synthetic fixture only')
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertIn('BQC_UNVALIDATED', report['rows'][0]['reason_codes'])
        self.assertIsNone(report['rows'][0]['metrics'])

    def test_relative_ranking_is_separate_not_filled(self):
        rows = [dict(ticket_id='a', label='单关', comparable=True, metrics={'ev': -.1},
                     stress=dict(worst_ev=-.2, worst_hit_probability=.7)),
                dict(ticket_id='b', label='战鹰', comparable=True, metrics={'ev': -.3},
                     stress=dict(worst_ev=-.4, worst_hit_probability=.6))]
        self.assertEqual(trust.select_relative(rows), trust.select_relative(rows[::-1]))
        self.assertEqual(len(trust.select_relative(rows)), 2)
        rows[1]['comparable'] = False
        self.assertEqual(len(trust.select_relative(rows)), 1)
        rows[0]['comparable'] = False
        self.assertEqual(trust.select_relative(rows), [])

    def test_freeze_binds_report_and_does_not_overwrite(self):
        plan, snapshot, evidence, notes = inputs()
        original = copy.deepcopy([plan, snapshot, evidence, notes])
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        gated = trust.apply_review_gates(review, report)
        with TemporaryDirectory() as tmp:
            trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                 annotations=notes, review=gated, audit=report)
            manifest = json.loads((Path(tmp) / 'manifest.json').read_text())
            bundle = dict(plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                          review=gated, mentor=report, history=None)
            self.assertTrue(provenance.verify_manifest(manifest, inputs=bundle)['valid'])
            bundle['mentor'] = dict(report, purchase_recommendations=[{'ticket_id': 'Shop-A'}])
            with self.assertRaisesRegex(ValueError, 'frozen input mismatch'):
                provenance.verify_manifest(manifest, inputs=bundle)
            with self.assertRaises(FileExistsError):
                trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                     annotations=notes, review=gated, audit=report)
        self.assertEqual([plan, snapshot, evidence, notes], original)

    def test_cash_preview_uses_money_kernel_and_refuses_live(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        ticket = review['tickets'][0]
        results = {f.MID: dict(ready=True, status='finished', settlement_scope='regulation_90',
                               score_90=[1, 0], half_time=[0, 0])}
        cash = settlement.settle_ticket_cashflows(ticket, results)
        self.assertEqual(cash['return_cents'], 480)
        results[f.MID]['status'] = 'in_progress'
        self.assertEqual(settlement.settle_ticket_cashflows(ticket, results)['status'], 'pending')

    def test_protected_ledger_path_fails_before_reading_results(self):
        with self.assertRaisesRegex(ValueError, 'protected historical ledger'):
            settlement.main(['--run-dir', '/does/not/exist', '--results', '/does/not/exist',
                             '--ledger', str(local.ROOT / 'skills/jc-football-ev/data/local_sporttery/settlement_ledger.json')])

    def test_replay_is_deterministic(self):
        plan, snapshot, evidence, notes = inputs()
        first = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertEqual(first, trust.build_audit(plan, snapshot, evidence, f.NOW, notes))

    def test_no_active_nested_legacy_purchase_hints(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        active = trust.apply_review_gates(review, audit)
        for ticket in active['tickets']:
            for row in ticket['selections']:
                self.assertFalse(row['purchase_eligible'])
                self.assertEqual(row['action'], '暂缓')
        for match in active['matches']:
            for row in match['rows']:
                self.assertFalse(row['purchase_eligible'])
        for row in audit['rows']:
            for selection in row['selections']:
                self.assertFalse(selection['purchase_eligible'])
                self.assertEqual(selection['action'], '暂缓')

    def test_supplied_artifact_times_survive_freezing(self):
        plan, snapshot, evidence, notes = inputs()
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'poster.txt'
            source.write_text('synthetic poster')
            known = (f.NOW - timedelta(minutes=10)).isoformat()
            receipts = dict(artifacts=[dict(path=str(source), sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                                            known_at=known, first_seen_at=known, source='synthetic capture receipt')])
            artifacts = trust.explicit_artifacts(['Shop-A=' + str(source)], receipts=receipts)
            review = local.build_review(plan, snapshot, evidence, f.NOW)
            audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review, artifacts)
            target = Path(tmp) / 'frozen'
            target.mkdir()
            trust.freeze_outputs(target, plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                                 review=trust.apply_review_gates(review, audit), audit=audit)
            manifest = local.load_json(target / 'manifest.json')
            copied = next(a for a in manifest['artifacts'] if a['role'] == 'poster')
            self.assertEqual(copied['first_seen_at'], provenance.utc_iso(known))
            self.assertEqual(copied['known_at'], provenance.utc_iso(known))
            self.assertEqual(copied['capture_receipt'], receipts['artifacts'][0])
