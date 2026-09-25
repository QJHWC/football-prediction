import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from sporttery_portfolio import evaluate_portfolio, stress_ticket


def ticket(tid, outcome, sp=2):
    return dict(id=tid, pass_type='Single', multiplier=1, cost_yuan=2, base_bets=1,
                selections=[dict(match_id='001', play='SPF', outcome=outcome, handicap=0, sp=sp)],
                components=[dict(selections=[0], sp_product=sp)])


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self.models = {'001': {'matrix': [[.3, .2], [.5, 0]], 'tail_mass_bound': 0}}
        self.ids = {'001': 'official:123'}

    def test_same_match_opposing_tickets_cannot_both_win(self):
        result = evaluate_portfolio([ticket('home', '主胜'), ticket('away', '客胜')], self.models, self.ids)
        self.assertAlmostEqual(result['portfolio']['hit_probability'], .7)
        self.assertAlmostEqual(result['portfolio']['zero_prize_probability'], .3)
        self.assertAlmostEqual(result['portfolio']['ev'], -.3)
        self.assertEqual(result['match_exposure_cents'], {'official:123': 400})

    def test_duplicate_selection_not_independent(self):
        result = evaluate_portfolio([ticket('a', '主胜'), ticket('b', '主胜')], self.models, self.ids)
        self.assertAlmostEqual(result['portfolio']['hit_probability'], .5)
        self.assertEqual(len(result['repeated_selections']), 1)
        self.assertEqual(result['cost_cents'], 400)

    def test_alias_reuses_score_and_conflicting_models_rejected(self):
        b = ticket('b', '客胜')
        b['selections'][0]['match_id'] = 'other_day_001'
        models = {**self.models, 'other_day_001': copy.deepcopy(self.models['001'])}
        ids = {**self.ids, 'other_day_001': self.ids['001']}
        result = evaluate_portfolio([ticket('a', '主胜'), b], models, ids)
        self.assertAlmostEqual(result['portfolio']['hit_probability'], .7)
        models['other_day_001']['matrix'] = [[.4, .2], [.4, 0]]
        with self.assertRaisesRegex(ValueError, 'SAME_MATCH_MODEL_CONFLICT'):
            evaluate_portfolio([ticket('a', '主胜'), b], models, ids)

    def test_whole_distribution_stress_and_limit(self):
        variants = [dict(matrix=[[.3, .2], [.5, 0]], scenario_id='center', tail_mass_bound=0),
                    dict(matrix=[[.4, .2], [.4, 0]], scenario_id='lower_home', tail_mass_bound=0)]
        result = stress_ticket(ticket('a', '主胜'), {'001': {'scenarios': variants}}, self.ids)
        self.assertAlmostEqual(result['worst_ev'], -.2)
        self.assertEqual(result['worst_scenario'], {'001': 'lower_home'})
        with self.assertRaisesRegex(ValueError, 'STRESS_STATE_LIMIT_EXCEEDED'):
            stress_ticket(ticket('a', '主胜'), {'001': {'scenarios': variants}}, self.ids, 1)

    def test_half_full_and_missing_id_fail_closed(self):
        t = ticket('a', '主胜')
        with self.assertRaisesRegex(ValueError, 'MATCH_IDENTITY_UNVERIFIED'):
            evaluate_portfolio([t], self.models, {})
        t['selections'][0].update(play='BQC', outcome='胜胜')
        with self.assertRaisesRegex(ValueError, 'BQC_JOINT'):
            evaluate_portfolio([t], self.models, self.ids)

    def test_order_invariance(self):
        a, b = ticket('a', '主胜'), ticket('b', '客胜')
        one = evaluate_portfolio([a, b], self.models, self.ids)
        two = evaluate_portfolio([b, a], self.models, self.ids)
        self.assertEqual(one, two)

    def test_same_real_match_cannot_be_parlayed_under_two_aliases(self):
        t = ticket('a', '主胜')
        t['pass_type'] = '2x1'
        t['selections'].append(dict(t['selections'][0], match_id='alias'))
        t['components'] = [dict(selections=[0, 1], sp_product=4)]
        with self.assertRaisesRegex(ValueError, 'REPEATED_REAL_MATCH_IN_COMPONENT'):
            evaluate_portfolio([t], {**self.models, 'alias': self.models['001']},
                               {**self.ids, 'alias': self.ids['001']})

    def test_missing_negative_and_nan_tail_bounds_are_rejected(self):
        for value in (None, -1, float('nan'), float('inf'), True):
            model = dict(self.models['001'], tail_mass_bound=value)
            with self.assertRaisesRegex(ValueError, 'tail_mass_bound'):
                evaluate_portfolio([ticket('a', '主胜')], {'001': model}, self.ids)
