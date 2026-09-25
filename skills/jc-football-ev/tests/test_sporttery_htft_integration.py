import copy
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import sporttery_local as local
import sporttery_trust as trust
import sporttery_htft_review as htft
import sporttery_settlement as settlement
from sporttery_htft import LABELS
import test_sporttery_local as f
from test_sporttery_trust import inputs


def fixture():
    plan, snapshot, evidence, notes = inputs()
    plan['tickets'][0]['legs'][0]['selections'] = [f.selection('BQC', LABELS[4]), f.selection('BQC', LABELS[3])]
    plan['tickets'][0]['multiplier'] = 1
    plan['tickets'][0]['shop_cost_yuan'] = 4
    evidence['matches'][0]['references'] = []
    return plan, snapshot, evidence, notes


def external(snapshot):
    raw = local.snapshot_matches(snapshot)[f.MID]['raw']
    stamp = snapshot['fetched_at']
    return dict(kind='htft_market', provider='External fixture', source='Synthetic test source',
        source_url='https://example.test/htft/1', lineage='synthetic-upstream', upstream_id='synthetic-upstream',
        upstream_verified=True, official_match_id=str(raw['matchId']), home='Home-1', away='Away-1',
        market_id='synthetic:HTFT', market_type='half_time_full_time', settlement_scope='regulation_90',
        kickoff=f.DAY + 'T20:00:00+08:00', competition='Synthetic league', identity_evidence='test fixture',
        rules_source_url='https://example.test/synthetic-rules',
        rules_confirmed=True, identity_verified=True, uses_sporttery=False,
        observed_at=stamp, fetched_at=stamp, first_seen_at=stamp, known_at=stamp, quote_updated_at=stamp,
        content_sha256='a' * 64, quote_type='decimal_nine', quotes=dict.fromkeys(LABELS, 9))


def calculate(values):
    plan, snapshot, evidence, notes = values
    audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
    return audit, {r['probability_scope']: r for r in audit['rows'][0]['reference_calculations']}


class HTFTIntegrationTests(unittest.TestCase):
    def test_self_without_half_parameters_or_external_lambda(self):
        audit, scopes = calculate(fixture())
        one = scopes['sporttery_self_reference']
        self.assertEqual(one['calculation_status'], 'completed')
        self.assertAlmostEqual(one['metrics']['hit_probability'], 2 / 9)
        self.assertIsNone(one['stress'])
        self.assertFalse(one['purchase_eligible'])
        self.assertEqual(audit['purchase_recommendations'], [])
        self.assertIn('EXTERNAL_HTFT_QUOTE_MISSING', scopes['external_market_reference']['reason_codes'])

    def test_external_positive_ev_still_not_purchasable(self):
        values = fixture()
        values[2]['matches'][0]['references'].append(external(values[1]))
        audit, scopes = calculate(values)
        row = scopes['external_market_reference']
        self.assertGreater(row['metrics']['ev'], 0)
        self.assertFalse(row['purchase_eligible'])
        self.assertEqual(audit['purchase_recommendations'], [])
        rendered = trust.render(audit)
        self.assertLess(rendered.index('外部市场参考'), rendered.index('体彩自身参考'))

    def test_unknown_actual_allocation_has_only_explicit_unit_scenario(self):
        values = fixture()
        values[3]['tickets'][0]['allocation_confirmed'] = False
        _, scopes = calculate(values)
        row = scopes['sporttery_self_reference']
        self.assertIsNone(row['metrics'])
        self.assertIsNone(row['actual_metrics'])
        self.assertIsNotNone(row['scenario_metrics'])
        self.assertEqual(row['amount_yuan'], 4)

    def test_missing_multiplier_does_not_invent_amount_or_erase_coverage(self):
        values = fixture()
        del values[0]['tickets'][0]['multiplier']
        _, scopes = calculate(values)
        row = scopes['sporttery_self_reference']
        self.assertEqual(row['calculation_status'], 'coverage_only')
        self.assertAlmostEqual(row['coverage_probability'], 2 / 9)
        self.assertIsNone(row['scenario_metrics'])
        self.assertIn('STAKE_OR_PASS_MISSING', row['reason_codes'])

    def test_bad_stress_does_not_clear_successful_center(self):
        values = fixture()
        ref = external(values[1])
        ref['scenarios'] = [dict(scenario_id='bad', quotes={LABELS[3]: 9})]
        values[2]['matches'][0]['references'].append(ref)
        _, scopes = calculate(values)
        row = scopes['external_market_reference']
        self.assertEqual(row['calculation_status'], 'completed')
        self.assertIsNotNone(row['metrics'])
        self.assertIsNone(row['stress'])
        self.assertEqual(row['stress_reason_code'], 'STRESS_INPUT_INVALID')

    def test_whole_distribution_stress_retains_cash_and_recovery_metrics(self):
        values = fixture()
        ref = external(values[1])
        ref['scenarios'] = [dict(scenario_id='synthetic sensitivity', scenario_source='synthetic whole market',
                                 quotes=dict.fromkeys(LABELS, 10))]
        values[2]['matches'][0]['references'].append(ref)
        _, scopes = calculate(values)
        stress = scopes['external_market_reference']['stress']
        self.assertIsNotNone(stress)
        self.assertIn('recovery_probability', stress['worst_ev_metrics'])
        self.assertIn('zero_prize_probability', stress['scenarios'][0]['metrics'])

    def test_upstream_dedup_and_conflicting_quotes_not_best_ev_selection(self):
        values = fixture()
        ref = external(values[1])
        clone = dict(ref, provider='Re-publisher')
        values[2]['matches'][0]['references'] = [ref, clone]
        audit, scopes = calculate(values)
        one = scopes['external_market_reference']
        self.assertEqual(len(one['source_observations']), 1)
        self.assertEqual(len(one['source_aliases']), 2)
        clone['quotes'] = dict.fromkeys(LABELS, 12)
        _, scopes = calculate(values)
        self.assertIn('SOURCE_SNAPSHOT_AMBIGUOUS', scopes['external_market_reference']['reason_codes'])

    def test_future_identity_orientation_and_rules_block_external_only(self):
        mutations = [dict(first_seen_at=(f.NOW + timedelta(seconds=1)).isoformat()),
                     dict(official_match_id='other'), dict(home='Home-1 U19'),
                     dict(settlement_scope='advance_to_next_round'), dict(active=False)]
        for change in mutations:
            with self.subTest(change=change):
                values = fixture()
                values[2]['matches'][0]['references'] = [{**external(values[1]), **change}]
                _, scopes = calculate(values)
                self.assertIsNone(scopes['external_market_reference']['metrics'])
                self.assertIsNotNone(scopes['sporttery_self_reference']['metrics'])

    def test_stale_prices_are_diagnostic_not_current_qualified(self):
        values = fixture()
        ref = external(values[1])
        ref.update(observed_at=(f.NOW - timedelta(hours=1)).isoformat(),
                   fetched_at=(f.NOW - timedelta(hours=1)).isoformat(), quote_updated_at=None)
        values[2]['matches'][0]['references'] = [ref]
        _, scopes = calculate(values)
        row = scopes['external_market_reference']
        self.assertIsNotNone(row['metrics'])
        self.assertFalse(row['comparable'])
        self.assertIn('REFERENCE_STALE', row['reason_codes'])

    def test_captured_sp_separate_from_official_without_mutation(self):
        values = fixture()
        values[0]['tickets'][0]['legs'][0]['selections'][0]['quoted_sp'] = 4
        values[0]['tickets'][0]['legs'][0]['selections'][1]['quoted_sp'] = 3
        before = copy.deepcopy(values)
        _, official = calculate(values)
        values[2]['htft_options'] = dict(price_basis='captured_ticket_sp')
        _, captured = calculate(values)
        self.assertNotEqual(official['sporttery_self_reference']['metrics']['ev'],
                            captured['sporttery_self_reference']['metrics']['ev'])
        self.assertEqual(values[0], before[0])
        self.assertEqual(values[1], before[1])

    def test_reference_freeze_replays_offline_and_switch_off_keeps_old_rows(self):
        values = fixture()
        values[2]['matches'][0]['references'] = [external(values[1])]
        audit, _ = calculate(values)
        self.assertEqual(audit, calculate(values)[0])
        plan, snapshot, evidence, notes = values
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        with TemporaryDirectory() as tmp:
            trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                 annotations=notes, review=review, audit=audit)
            self.assertTrue((Path(tmp) / 'manifest.json').exists())
        evidence['htft_options'] = dict(enabled=False)
        disabled = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertFalse(disabled['rows'][0].get('reference_calculations'))
        self.assertEqual(review['tickets'], local.build_review(plan, snapshot, evidence, f.NOW)['tickets'])

    def test_each_binary_receipt_checked_not_only_parent_timestamp(self):
        values = fixture()
        ref = external(values[1])
        ref.update(active=True, quote_type='binary_bid_ask', quotes={LABELS[3]: dict(
            bid=.24, ask=.26, bid_size=1, ask_size=1, fetched_at=(f.NOW + timedelta(seconds=1)).isoformat())})
        values[2]['matches'][0]['references'] = [ref]
        _, scopes = calculate(values)
        self.assertIn('REFERENCE_AFTER_DECISION_OR_KICKOFF', scopes['external_market_reference']['reason_codes'])

    def test_disjoint_binary_contracts_form_selected_plus_other_not_source_votes(self):
        values = fixture()
        for index in (3, 4):
            ref = external(values[1])
            ref.update(active=True, quote_type='binary_bid_ask', market_id='event:' + str(index),
                       quotes={LABELS[index]: dict(bid=.24, ask=.26, bid_size=1, ask_size=1,
                                                  fetched_at=values[1]['fetched_at'])})
            values[2]['matches'][0]['references'].append(ref)
        _, scopes = calculate(values)
        row = scopes['external_market_reference']
        self.assertEqual(row['coverage_probability'], .5)
        self.assertEqual(len(row['source_observations']), 2)
        self.assertFalse(row['purchase_eligible'])

    def test_selected_price_missing_is_not_missing_model_or_negative_ev(self):
        values = fixture()
        raw = values[1]['raw']
        f.raw_matches(raw)[0]['hafu']['dd'] = '--'
        values[1]['raw_sha256'] = local.digest(raw)
        values[2]['matches'][0]['references'] = [external(values[1])]
        _, scopes = calculate(values)
        ext = scopes['external_market_reference']
        self.assertIsNotNone(ext['coverage_probability'])
        self.assertIsNone(ext['metrics'])
        self.assertIn('SELECTED_SP_MISSING_OR_POOL_UNAVAILABLE', ext['reason_codes'])
        self.assertNotIn('EV_NOT_POSITIVE', ext['reason_codes'])

    def test_missing_unselected_official_price_does_not_block_external_probability(self):
        values = fixture()
        raw = values[1]['raw']
        f.raw_matches(raw)[0]['hafu']['aa'] = '--'
        values[1]['raw_sha256'] = local.digest(raw)
        values[2]['matches'][0]['references'] = [external(values[1])]
        _, scopes = calculate(values)
        self.assertEqual(scopes['external_market_reference']['calculation_status'], 'completed')
        self.assertIn('NINE_QUOTES_INCOMPLETE', scopes['sporttery_self_reference']['reason_codes'])

    def test_reconstruction_cannot_create_additional_ledger_entity(self):
        plan, snapshot, evidence, notes = fixture()
        audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        audit['reconstruction'] = dict(not_an_original_published_forecast=True)
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        results = dict(schema_version='sporttery-results/v1', business_date=f.DAY, matches=[dict(
            match_id=f.MID, home='Home-1', away='Away-1', status='finished', settlement_scope='regulation_90',
            observed_at='2026-09-07T15:00:00Z', score_90=[1, 0], half_time=[0, 0],
            sources=[dict(title='Synthetic final only', url='https://example.test/final')])])
        with TemporaryDirectory() as tmp:
            trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                 annotations=notes, review=review, audit=audit)
            preview = settlement.build_cash_preview(review, audit, notes, results, f.NOW + timedelta(hours=9),
                manifest=local.load_json(Path(tmp) / 'manifest.json'), raw_plan=plan)
        self.assertEqual(preview['simulation_events'], [])
        self.assertEqual(preview['rows'][0]['event_unavailable_reason'],
                         'RECONSTRUCTION_EVALUATION_NOT_A_NEW_LEDGER_ENTITY')
        self.assertFalse(preview['ledger_written'])


if __name__ == '__main__':
    unittest.main()
