import ast
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sporttery_local as local
import sporttery_research as research
import sporttery_trust as trust
import sporttery_settlement as settlement
import test_sporttery_trust as fixture
import test_sporttery_local as f

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
MODULES = {'sporttery_local', 'sporttery_mentor', 'sporttery_settlement', 'sporttery_names',
           'sporttery_evidence', 'sporttery_payoffs', 'sporttery_ledger', 'sporttery_probability',
           'sporttery_portfolio', 'sporttery_trust', 'sporttery_research', 'sporttery_validation',
           'sporttery_team_model', 'fetch_sporttery_odds', 'football_models',
           'sporttery_htft', 'sporttery_htft_review', 'sporttery_htft_data',
           'sporttery_htft_io', 'sporttery_htft_replay', 'sporttery_free_odds',
           'sporttery_ranking', 'sporttery_amounts', 'sporttery_history_audit',
           'sporttery_match_context', 'sporttery_poster_history',
           # Pure arithmetic over an already-built ledger; imports only datetime.
           'sporttery_skip_streaks'}


class IsolationTests(unittest.TestCase):
    def test_transitive_local_import_allowlist_excludes_trading_modules(self):
        for name in MODULES:
            tree = ast.parse((SCRIPTS / (name + '.py')).read_text())
            for node in ast.walk(tree):
                imports = []
                if isinstance(node, ast.Import):
                    imports = [n.name.split('.')[0] for n in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports = [node.module.split('.')[0]]
                for module in imports:
                    self.assertIn(module, MODULES | sys.stdlib_module_names, (name, module))

    def test_credentials_rejected_before_any_read(self):
        with mock.patch.object(Path, 'read_text', side_effect=AssertionError('must not open')):
            with self.assertRaisesRegex(ValueError, 'credential'):
                local.load_json('/Users/qjhwc/Documents/世界杯/jp_bian.pem')

    def test_research_empty_evidence_produces_blocked_artifact(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local.write_json(root / 'input.json', {'records': [], 'as_of': f.NOW.isoformat()})
            rc = research.main(['score', '--input', str(root / 'input.json'), '--out-dir', str(root / 'output')])
            self.assertEqual(rc, 2)
            result = local.load_json(next((root / 'output').glob('*/result.json')))
            self.assertEqual(result['status'], 'blocked')
            self.assertFalse(result['automatic_activation'])

    def test_full_freeze_verify_and_cash_preview_are_offline(self):
        plan, snapshot, evidence, notes = fixture.inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        review = trust.apply_review_gates(review, audit)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / 'frozen'
            frozen.mkdir()
            for name, value in dict(shop_plan=plan, snapshot=snapshot, evidence=evidence,
                                    annotations=notes, review=review, mentor=audit).items():
                local.write_json(frozen / (name + '.json'), value)
            trust.freeze_outputs(frozen, plan=plan, snapshot=snapshot, evidence=evidence,
                                 annotations=notes, review=review, audit=audit)
            rc = research.main(['verify-freeze', '--run-dir', str(frozen), '--out-dir', str(root / 'checks')])
            self.assertEqual(rc, 0)
            results = dict(schema_version='sporttery-results/v1', business_date=f.DAY, matches=[dict(
                match_id=f.MID, home='Home-1', away='Away-1', status='finished',
                settlement_scope='regulation_90', observed_at='2026-09-07T15:00:00Z',
                score_90=[1, 0], sources=[dict(title='Synthetic final', url='https://result.invalid/final', score_90=[1, 0])])])
            local.write_json(root / 'results.json', results)
            args = ['--run-dir', str(frozen), '--results', str(root / 'results.json'), '--out-dir', str(root / 'preview')]
            self.assertEqual(settlement.main(args), 0)
            preview = local.load_json(next((root / 'preview').glob('*/cash_preview.json')))
            self.assertFalse(preview['ledger_written'])
            self.assertEqual(preview['rows'][0]['cash_scenario']['return_cents'], 480)
            from sporttery_ledger import summarize_ledger
            summary = summarize_ledger(preview['simulation_events'])
            self.assertTrue(summary)
            self.assertEqual(preview['simulation_events'][0]['ledger_kind'], 'simulation')
            self.assertIsNone(preview['simulation_events'][0]['purchase'])
            manifest = local.load_json(frozen / 'manifest.json')
            self.assertEqual(preview['simulation_events'][0]['plan_id'], manifest['tickets'][0]['plan_id'])
            self.assertEqual(preview['simulation_events'][0]['decision_id'], manifest['manifest_sha256'])
            inventory = research.evidence.read_inventory(str(frozen), allowed_paths=[str(frozen)])
            self.assertEqual(inventory['tickets'][0]['plan_id'], manifest['tickets'][0]['plan_id'])
            self.assertNotIn('no_verified_point_in_time_manifest', inventory['issues'])
            self.assertEqual(research.main(['inventory', '--run-dir', str(frozen),
                                           '--out-dir', str(root / 'inventory')]), 0)
            registered = local.load_json(next((root / 'inventory').glob('*/result.json')))
            self.assertEqual(registered['result']['entries'][0]['tickets'][0]['plan_id'],
                             manifest['tickets'][0]['plan_id'])
            changed = local.load_json(frozen / 'mentor.json')
            changed['rows'][0]['metrics']['ev'] = 100
            local.write_json(frozen / 'mentor.json', changed)
            with self.assertRaisesRegex(ValueError, 'frozen input mismatch'):
                settlement.main(args)
            local.write_json(frozen / 'manifest.json', audit['manifest'])
            with self.assertRaisesRegex(ValueError, 'FINAL_OUTPUT_BINDING_REQUIRED'):
                settlement.main(args)

    def test_inventory_verifies_bound_history_and_artifacts(self):
        plan, snapshot, evidence, notes = fixture.inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        review = trust.apply_review_gates(review, audit)
        history = {'schema_version': 'synthetic-history/v1', 'rows': []}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, value in dict(shop_plan=plan, snapshot=snapshot, evidence=evidence,
                                    annotations=notes, review=review, mentor=audit, history=history).items():
                local.write_json(root / (name + '.json'), value)
            trust.freeze_outputs(root, plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                                 review=review, audit=audit, history=history)
            checked = research.evidence.read_inventory(str(root), allowed_paths=[str(root)])
            self.assertNotIn('no_verified_point_in_time_manifest', checked['issues'])
            (root / 'history.json').unlink()
            with self.assertRaisesRegex(ValueError, 'frozen input mismatch: history'):
                research.evidence.read_inventory(str(root), allowed_paths=[str(root)])
            local.write_json(root / 'history.json', history)
            local.write_json(root / 'evidence_manifest.json', audit['manifest'])
            with self.assertRaisesRegex(ValueError, 'conflicting frozen manifest'):
                research.evidence.read_inventory(str(root), allowed_paths=[str(root)])
            (root / 'evidence_manifest.json').unlink()
            (root / 'code/sporttery_local.py').write_text('tampered frozen code')
            with self.assertRaisesRegex(ValueError, 'artifact content mismatch'):
                research.evidence.read_inventory(str(root), allowed_paths=[str(root)])

    def test_research_freezes_first_input_not_a_later_file_version(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'input.json'
            local.write_json(source, {'marker': 'evaluated'})

            def compute(command, payload):
                local.write_json(source, {'marker': 'changed after computation'})
                return {'marker': payload['marker']}

            with mock.patch.object(research, 'execute', side_effect=compute):
                self.assertEqual(research.main(['score', '--input', str(source), '--out-dir', str(root / 'out')]), 0)
            frozen = local.load_json(next((root / 'out').glob('*/input.json')))
            self.assertEqual(frozen, {'marker': 'evaluated'})

    def test_comparison_cli_passes_confidence(self):
        with mock.patch.object(research.validation, 'paired_comparison', return_value={}) as compare:
            research.execute('compare', dict(candidate=[], baseline=[], protocol={}, confidence=.99))
        self.assertEqual(compare.call_args.kwargs['confidence'], .99)
