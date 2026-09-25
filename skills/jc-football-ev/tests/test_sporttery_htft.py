import copy
import math
import unittest

import sporttery_local as local
from sporttery_htft import event_distribution, normalise_market
from sporttery_portfolio import evaluate_portfolio


LABELS = local.LABELS['BQC']
HH, HD, HA, DH, DD, DA, AH, AD, AA = LABELS


def ticket(tid='htft', choices=None, multiplier=8):
    choices = choices or [('A', HD, 6), ('A', HH, 2), ('B', DH, 4), ('B', HH, 1.5)]
    selections = [dict(match_id=m, play='BQC', outcome=o, handicap=0, sp=s)
                  for m, o, s in choices]
    mids = list(dict.fromkeys(m for m, _, _ in choices))
    import itertools
    components = [dict(selections=list(indices), sp_product=math.prod(selections[i]['sp'] for i in indices))
                  for indices in itertools.product(*[[i for i, s in enumerate(selections) if s['match_id'] == m]
                                                      for m in mids])]
    return dict(id=tid, pass_type='Single' if len(mids) == 1 else f'{len(mids)}x1',
                multiplier=multiplier, cost_yuan=len(components) * 2 * multiplier,
                base_bets=len(components), selections=selections, components=components)


class HTFTProbabilityTests(unittest.TestCase):
    def test_full_nine_and_same_price_ev_identity(self):
        odds = dict(zip(LABELS, [2, 12, 35, 4, 5, 8, 40, 18, 6]))
        model = normalise_market(dict(quote_type='decimal_nine', quotes=odds))
        q = model['event_probabilities']
        self.assertAlmostEqual(sum(q.values()), 1)
        ev = 1 / sum(1 / p for p in odds.values()) - 1
        for k in LABELS:
            self.assertAlmostEqual(q[k] * odds[k] - 1, ev)
        self.assertFalse(model['purchase_eligible'])

    def test_two_bookmaker_prices_are_not_normalised(self):
        with self.assertRaisesRegex(ValueError, 'NINE_QUOTES_INCOMPLETE'):
            normalise_market(dict(quote_type='decimal_nine', quotes={DD: 3.6, DH: 5}))

    def test_fractional_prices_and_binary_midpoint(self):
        model = normalise_market(dict(quote_type='fractional_nine', quotes=dict.fromkeys(LABELS, '8/1')))
        self.assertAlmostEqual(model['event_probabilities'][HH], 1 / 9)
        model = normalise_market(dict(quote_type='binary_bid_ask', quotes={DH: {
            'bid': .24, 'ask': .26, 'bid_size': 10, 'ask_size': 12}}, active=True))
        result = evaluate_portfolio([ticket(choices=[('A', DH, 3.60)], multiplier=1)], {'A': model}, {'A': 'game:A'})
        self.assertAlmostEqual(result['portfolio']['ev'], -.10)

    def test_exchange_two_sides_and_missing_depth(self):
        model = normalise_market(dict(quote_type='exchange_back_lay', active=True,
            quotes={DH: dict(back=4, lay=4.2, back_size=10, lay_size=11)}))
        self.assertAlmostEqual(model['event_probabilities'][DH], (.25 + 1 / 4.2) / 2)
        with self.assertRaisesRegex(ValueError, 'QUOTE_TWO_SIDED_MISSING'):
            normalise_market(dict(quote_type='binary_bid_ask', active=True, quotes={DH: {'bid': .2}}))
        bad = dict(quote_type='binary_bid_ask', active=True,
                   quotes={DH: dict(bid=.2, ask=.4, bid_size=0, ask_size=10)})
        m = normalise_market(bad)
        self.assertIn('QUOTE_SPREAD_TOO_WIDE', m['quality_reason_codes'])
        self.assertIn('LIQUIDITY_UNVERIFIED', m['quality_reason_codes'])

    def test_bad_probability_and_marginals_rejected(self):
        for values in ({HH: .8, DD: .5}, {HH: float('nan')}, {HH: -1}, {'bad': .1}):
            with self.assertRaises(ValueError):
                event_distribution(values)
        with self.assertRaisesRegex(ValueError, 'JOINT_EVENT_REQUIRED'):
            normalise_market(dict(quote_type='half_full_marginals', half={'draw': .4}, full={'home': .6}))
        with self.assertRaisesRegex(ValueError, 'PROBABILITY_INCOHERENT'):
            event_distribution(dict.fromkeys(LABELS, .1))


class HTFTCashTests(unittest.TestCase):
    def setUp(self):
        self.a = dict(zip(LABELS, [.30, .10, .05, .20, .15, .05, .03, .04, .08]))
        self.b = dict(zip(LABELS, [.40, .05, .03, .25, .10, .05, .02, .04, .06]))
        self.models = {'A': event_distribution(self.a), 'B': event_distribution(self.b)}
        self.ids = {'A': 'game:A', 'B': 'game:B'}

    def test_64_yuan_hand_calculation(self):
        result = evaluate_portfolio([ticket()], self.models, self.ids)
        p = result['portfolio']
        for key, value in dict(hit_probability=.26, recovery_probability=.14, profit_probability=.14,
                               zero_prize_probability=.74, ev=-.52, expected_return_cents=3072).items():
            self.assertAlmostEqual(p[key], value)
        self.assertEqual(result['cost_cents'], 6400)

    def test_other_state_equals_full_nine(self):
        small = {'A': event_distribution({HD: self.a[HD], HH: self.a[HH]}),
                 'B': event_distribution({DH: self.b[DH], HH: self.b[HH]})}
        one = evaluate_portfolio([ticket()], self.models, self.ids)
        two = evaluate_portfolio([ticket()], small, self.ids)
        for k in ('ev', 'hit_probability', 'recovery_probability', 'expected_return_cents'):
            self.assertAlmostEqual(one['portfolio'][k], two['portfolio'][k])

    def test_same_match_shared_between_htft_and_spf(self):
        ht = ticket('ht', [('A', DH, 4)], 1)
        ft = ticket('ft', [('A', DH, 4)], 1)
        ft['selections'][0].update(play='SPF', outcome=local.LABELS['SPF'][2])
        m = {'A': event_distribution({DH: .7, AA: .3})}
        result = evaluate_portfolio([ht, ft], m, self.ids)
        self.assertAlmostEqual(result['portfolio']['hit_probability'], 1)
        self.assertEqual(evaluate_portfolio([ft, ht], m, self.ids), result)

    def test_coarse_states_cannot_invent_score_or_unknown_events(self):
        t = ticket('x', [('A', DH, 4)], 1)
        m = {'A': event_distribution({DH: .4, DD: .2})}
        for play, outcome in [('BF', '1:0'), ('RQSPF', local.LABELS['RQSPF'][0]), ('BQC', HH)]:
            changed = copy.deepcopy(t)
            changed['selections'][0].update(play=play, outcome=outcome)
            with self.assertRaisesRegex(ValueError, 'STATE_RESOLUTION_INSUFFICIENT'):
                evaluate_portfolio([changed], m, self.ids)


if __name__ == '__main__':
    unittest.main()
