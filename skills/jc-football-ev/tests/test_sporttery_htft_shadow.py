import copy
import unittest
from collections import defaultdict

import sporttery_local as local
from sporttery_htft import LABELS
from sporttery_htft_data import fit_parameters, validate_artifact, shadow_state_model
from sporttery_probability import half_score_states
from sporttery_portfolio import evaluate_portfolio
from sporttery_settlement import settle_ticket_cashflows
from test_sporttery_htft import ticket
from test_sporttery_htft_integration import fixture
from sporttery_htft_review import build_calculations
import test_sporttery_local as f


def records():
    return [dict(match_id='sample:' + str(i), home='H', away='A', competition='Synthetic league',
        kickoff='2026-08-01T12:00:00Z', final_at='2026-08-01T14:00:00Z',
        known_at='2026-08-01T15:00:00Z', status='finished', settlement_scope='regulation_90',
        source_url='https://example.test/synthetic/' + str(i), half_time=half, score_90=full)
        for i, (half, full) in enumerate([([1, 0], [2, 1]), ([0, 1], [1, 2])])]


class HTFTShadowTests(unittest.TestCase):
    def test_conditional_states_preserve_score_marginal_and_nine(self):
        matrix = [[.2, .1, 0], [.2, .1, .05], [.15, .1, .1]]
        marginal, nine = defaultdict(float), defaultdict(float)
        for hh, ah, h, a, p in half_score_states(matrix, .4, .6):
            self.assertLessEqual(hh, h)
            self.assertLessEqual(ah, a)
            marginal[h, a] += p
            nine[local.result(hh, ah) + local.result(h, a)] += p
            if h == a == 0:
                self.assertEqual((hh, ah), (0, 0))
        for h, row in enumerate(matrix):
            for a, p in enumerate(row):
                self.assertAlmostEqual(marginal[h, a], p)
        self.assertAlmostEqual(sum(nine.values()), 1)
        for side in ('胜', '平', '负'):
            expected = sum(p for h, row in enumerate(matrix) for a, p in enumerate(row) if local.result(h, a) == side)
            self.assertAlmostEqual(sum(p for k, p in nine.items() if k[1] == side), expected)

    def test_full_score_and_htft_share_one_compatible_state(self):
        ht = ticket('ht', [('A', LABELS[3], 4)], 1)
        bf = ticket('bf', [('A', LABELS[3], 4)], 1)
        bf['selections'][0].update(play='BF', outcome='1:0')
        model = dict(state_kind='htft_score', matrix=[[0., 0.], [1., 0.]],
                     half_shares=dict(home=0., away=0.), tail_mass_bound=0.)
        result = evaluate_portfolio([ht, bf], {'A': model}, {'A': 'real:A'})
        self.assertEqual(result['joint_states'], 1)
        self.assertEqual(result['portfolio']['hit_probability'], 1)

    def test_parameter_artifact_derived_from_records_without_defaults(self):
        artifact = fit_parameters(records(), '2026-08-02T00:00:00Z', 'Synthetic league')
        self.assertAlmostEqual(artifact['parameters']['home'], 1 / 3)
        self.assertEqual(len(artifact['sensitivity_shares']), 2)
        match = dict(kickoff='2026-09-07T20:00:00+08:00', league='Synthetic league')
        self.assertEqual(validate_artifact(artifact, f.NOW, match), artifact['parameters'])
        model = shadow_state_model(dict(status='shadow', central=dict(matrix=[[1.]], tail_mass_bound=0.)),
                                   artifact, f.NOW, match)
        self.assertFalse(model['purchase_eligible'])
        mutated = copy.deepcopy(artifact)
        mutated['parameters']['home'] = .5
        with self.assertRaisesRegex(ValueError, 'HALF_ARTIFACT_HASH_MISMATCH'):
            validate_artifact(mutated, f.NOW, match)

    def test_bad_half_data_and_future_known_rejected(self):
        for change, reason in [(dict(half_time=[4, 0]), 'HALF_EXCEEDS_FULL'),
                               (dict(known_at='2026-09-10T00:00:00Z'), 'HALF_DATA_TIME_LEAKAGE'),
                               (dict(status='in_progress'), 'HALF_DATA_NOT_REGULATION_FINAL'),
                               (dict(half_time=None), 'HALF_SCORE_MISSING_OR_INVALID')]:
            data = records()
            data[0].update(change)
            with self.assertRaisesRegex(ValueError, reason):
                fit_parameters(data, '2026-08-02T00:00:00Z', 'Synthetic league')
        with self.assertRaisesRegex(ValueError, 'HALF_DATA_EMPTY'):
            fit_parameters([], '2026-08-02T00:00:00Z', 'Synthetic league')

    def test_settlement_uses_half_and_final_not_second_half(self):
        for half, full, outcome in [([0, 0], [1, 0], LABELS[3]),
                                     ([1, 0], [1, 1], LABELS[1]),
                                     ([0, 1], [2, 1], LABELS[6])]:
            t = ticket('one', [('A', outcome, 4)], 1)
            result = dict(ready=True, status='finished', settlement_scope='regulation_90',
                          half_time=half, score_90=full)
            self.assertEqual(settle_ticket_cashflows(t, {'A': result})['prize_cents'], 800)
            result['half_time'] = None
            self.assertEqual(settle_ticket_cashflows(t, {'A': result})['reason_code'], 'HALF_TIME_RESULT_MISSING')

    def test_parameter_artifact_to_shadow_center_and_stress_pipeline(self):
        plan, snapshot, evidence, notes = fixture()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        evidence['htft_parameters'] = {f.MID: fit_parameters(records(), '2026-08-02T00:00:00Z', 'Synthetic league')}
        central = dict(matrix=[[.25, .25], [.25, .25]], tail_mass_bound=0.)
        models = {f.MID: dict(status='shadow', central=central, scenarios=[dict(central, scenario_id='fixed-full')])}
        rows = build_calculations(review['tickets'][0], plan['tickets'][0], notes['tickets'][0],
            {m['match_id']: m for m in review['matches']}, snapshot, evidence, f.NOW, models)
        shadow = next(r for r in rows if r['probability_scope'] == 'team_model_shadow')
        self.assertEqual(shadow['calculation_status'], 'completed')
        self.assertIsNotNone(shadow['stress'])
        self.assertEqual(len(shadow['stress']['scenarios']), 6)
        self.assertFalse(shadow['purchase_eligible'])

    def test_invalid_half_is_rejected_by_shared_cash_adapter(self):
        t = ticket('one', [('A', LABELS[4], 4)], 1)
        result = dict(ready=True, status='finished', settlement_scope='regulation_90', half_time=[1, 0], score_90=[0, 0])
        with self.assertRaisesRegex(ValueError, 'HALF_EXCEEDS_FULL'):
            settle_ticket_cashflows(t, {'A': result})


if __name__ == '__main__':
    unittest.main()
