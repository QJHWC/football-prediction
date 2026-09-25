"""Exact shared-match cash outcomes. No allocation, sampling, or execution."""

from __future__ import annotations

import itertools
import math
from collections import defaultdict

import sporttery_local as local
from sporttery_payoffs import distribution_metrics, prepare_ticket, settle_prepared
from sporttery_htft import selection_patterns, validate_state_model


def evaluate_portfolio(tickets, models, identities, max_states=100000):
    """Settle each real match once across all original tickets.

    ``identities`` maps sales-day match labels to a verified real-match ID.
    ``models`` maps the same labels to coherent matrix records. Different matches
    are approximated independent; selections and tickets on one match are not.
    """
    if not tickets or len({t['id'] for t in tickets}) != len(tickets):
        raise ValueError('TICKET_ID_INVALID')
    prepared = [prepare_ticket(t) for t in tickets]
    for ticket in tickets:
        for component in ticket['components']:
            real_ids = [identities.get(ticket['selections'][i]['match_id']) for i in component['selections']]
            if not all(isinstance(mid, str) and mid for mid in real_ids):
                raise ValueError('MATCH_IDENTITY_UNVERIFIED')
            if len(set(real_ids)) != len(real_ids):
                raise ValueError('REPEATED_REAL_MATCH_IN_COMPONENT')
    selections, indices, grouped = [], [], defaultdict(list)
    distributions = {}
    for ticket in tickets:
        current = []
        for row in ticket['selections']:
            mid = row['match_id']
            rid = identities.get(mid)
            if not isinstance(rid, str) or not rid:
                raise ValueError('MATCH_IDENTITY_UNVERIFIED')
            if row['play'] not in ('SPF', 'RQSPF', 'BF', 'ZJQ', 'BQC'):
                raise ValueError('MODEL_UNSUPPORTED')
            if row['outcome'] not in local.LABELS[row['play']]:
                raise ValueError('SELECTION_SEMANTICS_PENDING')
            line = row.get('handicap')
            if isinstance(line, bool) or not isinstance(line, (int, float)) or not math.isfinite(line) or int(line) != line:
                raise ValueError('ORIENTATION_UNCONFIRMED')
            model = models.get(mid, {})
            local.number(model.get('tail_mass_bound'), 'tail_mass_bound', 0, 1)
            validate_state_model(model, needs_half=row['play'] == 'BQC')
            if rid in distributions and distributions[rid] != model:
                raise ValueError('SAME_MATCH_MODEL_CONFLICT')
            distributions[rid] = model
            index = len(selections)
            grouped[rid].append(index)
            current.append(index)
            selections.append(row)
        indices.append(current)
    states = []
    for rid in sorted(grouped):
        group = grouped[rid]
        states.append(selection_patterns(distributions[rid], [(i, selections[i]) for i in group]))
    if math.prod(map(len, states)) > max_states:
        raise ValueError('JOINT_STATE_LIMIT_EXCEEDED')
    ticket_mass = [defaultdict(float) for _ in tickets]
    joint_mass, caches = defaultdict(float), [{} for _ in tickets]
    for joint in itertools.product(*states):
        won = set().union(*(set(pattern) for pattern, _ in joint))
        probability = math.prod(p for _, p in joint)
        prize, refund = 0, 0
        for ti, ids in enumerate(indices):
            outcome = tuple('won' if i in won else 'lost' for i in ids)
            if outcome not in caches[ti]:
                caches[ti][outcome] = settle_prepared(prepared[ti], list(outcome))
            cash = caches[ti][outcome]
            key = cash['prize_cents'], cash['refund_cents']
            ticket_mass[ti][key] += probability
            prize += key[0]
            refund += key[1]
        joint_mass[prize, refund] += probability

    def metrics(cost, mass):
        rows = [dict(probability=p, prize_cents=w, refund_cents=f)
                for (w, f), p in sorted(mass.items())]
        return distribution_metrics(cost, rows)

    result = {ticket['id']: metrics(p['cost_cents'], mass)
              for ticket, p, mass in zip(tickets, prepared, ticket_mass)}
    cost = sum(p['cost_cents'] for p in prepared)
    total = metrics(cost, joint_mass)
    exposure, repeated = defaultdict(int), defaultdict(list)
    for ticket, p in zip(tickets, prepared):
        for component in ticket['components']:
            for mid in {ticket['selections'][i]['match_id'] for i in component['selections']}:
                exposure[identities[mid]] += 200 * ticket['multiplier']
        for row in ticket['selections']:
            repeated[(identities[row['match_id']], row['play'], row['outcome'], row['handicap'])].append(ticket['id'])
    tail = math.fsum(m['tail_mass_bound'] for m in distributions.values())
    max_return = sum(sum(c['unit_gross_cents'] * ticket['multiplier'] for c in p['components'])
                     for ticket, p in zip(tickets, prepared)) / cost
    error = tail * max_return
    if tail > 1e-10 or error > 1e-6:
        raise ValueError('TAIL_ERROR_UNBOUNDED')
    return dict(schema_version='sporttery-portfolio/v1-shadow', tickets=result,
                portfolio=total, cost_cents=cost, match_exposure_cents=dict(exposure),
                repeated_selections=[dict(real_match_id=k[0], play=k[1], outcome=k[2],
                                          handicap=k[3], ticket_ids=sorted(v))
                                     for k, v in sorted(repeated.items()) if len(v) > 1],
                joint_states=math.prod(map(len, states)), tail_mass_bound=tail,
                ev_error_bound=error, purchase_eligible=False,
                assumptions=['independent_distinct_matches', 'shared_score_per_real_match',
                             'conditional_on_normal_valid_matches', 'pre_tax_scenario_not_actual_purchase'])


def stress_ticket(ticket, match_models, identities, max_scenarios=1000):
    mids = sorted({s['match_id'] for s in ticket['selections']})
    variants = [match_models[mid].get('scenarios', []) for mid in mids]
    if not all(variants):
        raise ValueError('STRESS_EVIDENCE_MISSING')
    count = math.prod(map(len, variants))
    if count > max_scenarios:
        raise ValueError('STRESS_STATE_LIMIT_EXCEEDED')
    rows = []
    for combination in itertools.product(*variants):
        models = dict(zip(mids, combination))
        metric = evaluate_portfolio([ticket], models, identities)['tickets'][ticket['id']]
        rows.append(dict(scenario_ids={mid: m['scenario_id'] for mid, m in models.items()},
                         ev=metric['ev'], hit_probability=metric['hit_probability'], metrics=metric))
    worst = min(rows, key=lambda r: r['ev'])
    return dict(worst_ev=worst['ev'], worst_scenario=worst['scenario_ids'],
                worst_ev_metrics=worst['metrics'],
                worst_hit_probability=min(r['hit_probability'] for r in rows),
                scenarios=rows, uncertainty='policy_sensitivity_not_confidence_interval')
