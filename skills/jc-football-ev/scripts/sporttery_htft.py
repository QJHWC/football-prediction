"""Pure HT/FT quote conversion and shared-state adapters; never trading decisions."""

import math
from collections import defaultdict
from decimal import Decimal, InvalidOperation

import sporttery_local as local
from sporttery_probability import half_score_states, validate_matrix

VERSION = 'sporttery-htft/v1-reference'
LABELS = tuple(local.LABELS['BQC'])
POLICY = dict(bookmaker_age_seconds=1800, official_age_seconds=1800,
              bookmaker_skew_seconds=600, orderbook_age_seconds=60,
              orderbook_skew_seconds=60, max_probability_spread=.05,
              mass_tolerance=1e-12, purchase_eligible=False)


def event_distribution(probabilities, **metadata):
    """A partition sufficient for its consumers, not fabricated missing nine cells."""
    if not isinstance(probabilities, dict) or not probabilities or not set(probabilities) <= set(LABELS):
        raise ValueError('HTFT_LABELS_INVALID')
    q = {k: local.number(probabilities[k], 'HTFT probability', 0, 1) for k in LABELS if k in probabilities}
    mass = math.fsum(q.values())
    if mass > 1 + POLICY['mass_tolerance'] or (len(q) == 9 and abs(mass - 1) > POLICY['mass_tolerance']):
        raise ValueError('PROBABILITY_INCOHERENT')
    return {**metadata, 'state_kind': 'htft_events', 'event_probabilities': q,
            # A complete nine-cell partition has no tenth outcome; floating-point
            # summation noise must not create an unresolvable OTHER event.
            'remainder_probability': 0. if len(q) == 9 else max(0., 1 - mass), 'tail_mass_bound': 0.,
            'version': VERSION, 'purchase_eligible': False}


def decimal_odds(value, fractional=False):
    try:
        if isinstance(value, bool):
            raise ValueError('ODDS_INVALID')
        if fractional:
            top, bottom = str(value).split('/')
            result = Decimal(1) + Decimal(top) / Decimal(bottom)
        else:
            result = Decimal(str(value))
        if not result.is_finite() or result <= 1:
            raise ValueError('ODDS_INVALID')
        return float(result)
    except (InvalidOperation, ZeroDivisionError, OverflowError) as exc:
        raise ValueError('ODDS_INVALID') from exc


def normalise_market(quote):
    """Prices and explicit joint probabilities have different evidence contracts."""
    kind = quote.get('quote_type')
    values = quote.get('quotes')
    if quote.get('active') is False:
        raise ValueError('MARKET_NOT_ACTIVE')
    codes, bounds, odds = [], {}, None
    if kind in ('decimal_nine', 'fractional_nine'):
        if not isinstance(values, dict) or set(values) != set(LABELS):
            raise ValueError('NINE_QUOTES_INCOMPLETE')
        odds = {k: decimal_odds(values[k], kind == 'fractional_nine') for k in LABELS}
        total = math.fsum(1 / p for p in odds.values())
        probabilities = {k: 1 / odds[k] / total for k in LABELS}
        method = 'proportional_devig_complete_nine'
    elif kind == 'joint_probabilities':
        if not quote.get('probability_method'):
            raise ValueError('PROBABILITY_METHOD_MISSING')
        probabilities = values
        total = None
        method = quote['probability_method']
    elif kind in ('binary_bid_ask', 'exchange_back_lay'):
        if quote.get('active') is not True:
            raise ValueError('MARKET_NOT_ACTIVE')
        if not isinstance(values, dict) or not values:
            raise ValueError('JOINT_EVENT_REQUIRED')
        probabilities, total = {}, None
        for label, row in values.items():
            try:
                if kind == 'binary_bid_ask':
                    low = local.number(row['bid'], 'bid', 0, 1)
                    high = local.number(row['ask'], 'ask', 0, 1)
                    sizes = (row.get('bid_size'), row.get('ask_size'))
                else:
                    low, high = 1 / decimal_odds(row['lay']), 1 / decimal_odds(row['back'])
                    sizes = (row.get('back_size'), row.get('lay_size'))
            except (KeyError, TypeError) as exc:
                raise ValueError('QUOTE_TWO_SIDED_MISSING') from exc
            if low > high:
                raise ValueError('QUOTE_CROSSED')
            if high - low > POLICY['max_probability_spread'] + 1e-12:
                codes.append('QUOTE_SPREAD_TOO_WIDE')
            if any(s is None or local.number(s, 'depth', 0) <= 0 for s in sizes):
                codes.append('LIQUIDITY_UNVERIFIED')
            bounds[label] = [low, high]
            probabilities[label] = (low + high) / 2
        method = 'two_sided_probability_midpoint_not_a_confidence_interval'
    else:
        raise ValueError('JOINT_EVENT_REQUIRED')
    return event_distribution(probabilities, quote_type=kind, method=method,
                              decimal_odds=odds, inverse_odds_sum=total,
                              quote_bounds=bounds, quality_reason_codes=sorted(set(codes)))


def _event_wins(label, selection):
    if selection['play'] == 'BQC':
        return selection['outcome'] == label
    if selection['play'] == 'SPF':
        final = dict(zip((LABELS[0][0], LABELS[4][0], LABELS[8][0]), local.LABELS['SPF']))[label[1]]
        return selection['outcome'] == final
    raise ValueError('STATE_RESOLUTION_INSUFFICIENT')


def validate_state_model(model, needs_half=False):
    kind = model.get('state_kind', 'score')
    if kind == 'htft_events':
        valid = event_distribution(model.get('event_probabilities'))
        if abs(model.get('remainder_probability', -1) - valid['remainder_probability']) > 1e-12:
            raise ValueError('PROBABILITY_INCOHERENT')
        if model.get('tail_mass_bound') != 0:
            raise ValueError('categorical states have no unmodelled score tail')
    else:
        validate_matrix(model.get('matrix'))
        if needs_half and kind != 'htft_score':
            raise ValueError('BQC_JOINT_STATE_MISSING')
        if kind == 'htft_score':
            for name in ('home', 'away'):
                local.number(model.get('half_shares', {}).get(name), 'half share', 0, 1)
    if kind not in ('score', 'htft_events', 'htft_score'):
        raise ValueError('MODEL_UNSUPPORTED')


def selection_patterns(model, indexed_selections):
    """Aggregate equal payout patterns before multiplying distinct-match states."""
    kind = model.get('state_kind', 'score')
    mass = defaultdict(float)
    if kind == 'htft_events':
        q = model['event_probabilities']
        for label, p in q.items():
            pattern = tuple(i for i, selection in indexed_selections if _event_wins(label, selection))
            mass[pattern] += p
        other = model['remainder_probability']
        if other:
            patterns = {tuple(i for i, s in indexed_selections if _event_wins(label, s))
                        for label in LABELS if label not in q}
            if len(patterns) != 1:
                raise ValueError('STATE_RESOLUTION_INSUFFICIENT')
            mass[patterns.pop()] += other
    elif kind == 'htft_score':
        shares = model['half_shares']
        for hh, ah, h, a, p in half_score_states(model['matrix'], shares['home'], shares['away']):
            won = tuple(i for i, s in indexed_selections if local.label_for(
                s['play'], h, a, handicap=s['handicap'], half=local.result(hh, ah)) == s['outcome'])
            mass[won] += p
    else:
        for h, row in enumerate(model['matrix']):
            for a, p in enumerate(row):
                if p:
                    won = tuple(i for i, s in indexed_selections if local.label_for(
                        s['play'], h, a, handicap=s['handicap']) == s['outcome'])
                    mass[won] += p
    return sorted((pattern, p) for pattern, p in mass.items() if p)
