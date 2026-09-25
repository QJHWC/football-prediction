"""Reference-only HT/FT orchestration over existing tickets and cash functions."""

import copy
import itertools
import math
from collections import defaultdict

import sporttery_local as local
from sporttery_htft import POLICY, VERSION, normalise_market, selection_patterns, validate_state_model
from sporttery_portfolio import evaluate_portfolio, stress_ticket

SCOPES = ('external_market_reference', 'sporttery_self_reference', 'team_model_shadow')
TIME_FIELDS = ('observed_at', 'fetched_at', 'first_seen_at', 'known_at',
               'quote_updated_at', 'data_at', 'published_at', 'metadata_fetched_at')


def quality_codes(ref, match, snapshot_at, now, earliest_kickoff):
    """Unknown acquisition evidence remains unknown, even for a valid quotation."""
    if str(ref.get('official_match_id')) != str(match.get('official_match_id')):
        raise ValueError('MATCH_IDENTITY_UNVERIFIED')
    if (ref.get('home'), ref.get('away')) != (match['home'], match['away']):
        raise ValueError('ORIENTATION_UNCONFIRMED')
    if ref.get('kickoff') and local.timestamp(ref['kickoff']) != local.timestamp(match['kickoff']):
        raise ValueError('MATCH_KICKOFF_MISMATCH')
    if ref.get('competition') and ref['competition'] != match.get('league'):
        raise ValueError('MATCH_COMPETITION_MISMATCH')
    if ref.get('market_type') != 'half_time_full_time':
        raise ValueError('JOINT_EVENT_REQUIRED')
    if ref.get('settlement_scope') != 'regulation_90' or ref.get('rules_confirmed') is not True:
        raise ValueError('SETTLEMENT_SCOPE_MISMATCH')
    if ref.get('uses_sporttery') is not False:
        raise ValueError('SELF_SOURCE_NOT_EXTERNAL')
    if any(s in str(ref.get('source_url', '')).lower() for s in ('sporttery.cn', 'lottery.gov.cn')):
        raise ValueError('SELF_SOURCE_NOT_EXTERNAL')
    if not ref.get('source_url') or not ref.get('market_id') or ref.get('identity_verified') is not True:
        raise ValueError('MATCH_IDENTITY_UNVERIFIED')
    times = {k: local.timestamp(ref[k]) for k in TIME_FIELDS if ref.get(k) is not None}
    for when in times.values():
        if when > now or when >= earliest_kickoff:
            raise ValueError('REFERENCE_AFTER_DECISION_OR_KICKOFF')
    if 'quote_updated_at' in times and 'fetched_at' in times and times['quote_updated_at'] > times['fetched_at']:
        raise ValueError('REFERENCE_TIME_CONTRADICTION')
    if 'first_seen_at' in times and 'known_at' in times and times['first_seen_at'] > times['known_at']:
        raise ValueError('REFERENCE_TIME_CONTRADICTION')
    codes = []
    if not ref.get('kickoff') or not ref.get('competition') or not ref.get('identity_evidence'):
        codes.append('MATCH_DETAILS_INCOMPLETE')
    if not ref.get('rules_source_url'):
        codes.append('RULE_EVIDENCE_LIMITED')
    if not all(k in times for k in ('fetched_at', 'first_seen_at', 'known_at')) or not ref.get('content_sha256'):
        codes.append('LIMITED_RECONSTRUCTION')
    if not ref.get('upstream_verified'):
        codes.append('UPSTREAM_UNVERIFIED')
    if 'quote_updated_at' not in times:
        codes.append('QUOTE_TIME_UNKNOWN')
    acquired = times.get('fetched_at') or times.get('observed_at')
    if acquired is None:
        codes.append('QUOTE_TIME_UNKNOWN')
    else:
        orderbook = ref.get('quote_type') in ('binary_bid_ask', 'exchange_back_lay')
        age = POLICY['orderbook_age_seconds' if orderbook else 'bookmaker_age_seconds']
        skew = POLICY['orderbook_skew_seconds' if orderbook else 'bookmaker_skew_seconds']
        if (now - acquired).total_seconds() > age:
            codes.append('REFERENCE_STALE')
        if 'quote_updated_at' in times and (now - times['quote_updated_at']).total_seconds() > age:
            codes.append('REFERENCE_STALE')
        if abs((acquired - snapshot_at).total_seconds()) > skew:
            codes.append('REFERENCE_SNAPSHOT_SKEW')
    if ref.get('source_http_bodies_saved') is False:
        codes.append('LIMITED_RECONSTRUCTION')
    if ref.get('quote_type') in ('binary_bid_ask', 'exchange_back_lay'):
        # Each event may come from a different book response; check all receipts.
        event_times = []
        for row in ref.get('quotes', {}).values():
            if not row.get('fetched_at'):
                codes.append('EVENT_QUOTE_TIME_UNKNOWN')
                continue
            when = local.timestamp(row['fetched_at'])
            if when > now or when >= earliest_kickoff:
                raise ValueError('REFERENCE_AFTER_DECISION_OR_KICKOFF')
            event_times.append(when)
            if (now - when).total_seconds() > POLICY['orderbook_age_seconds']:
                codes.append('REFERENCE_STALE')
            if abs((when - snapshot_at).total_seconds()) > POLICY['orderbook_skew_seconds']:
                codes.append('REFERENCE_SNAPSHOT_SKEW')
        if event_times and (max(event_times) - min(event_times)).total_seconds() > POLICY['orderbook_skew_seconds']:
            codes.append('REFERENCE_SNAPSHOT_SKEW')
    return sorted(set(codes))


def event_coverage(original, matches, models):
    """Event coverage with no invented stakes or SP; valid only for the given pass."""
    pass_type, sizes = local.canonical_pass(original['pass_type'])
    legs = original['legs']
    if not legs or len(legs) > 8 or (pass_type != 'Single' and len(legs) != int(pass_type[0])):
        raise ValueError('STAKE_OR_PASS_MISSING')
    identities, states = set(), []
    for leg in legs:
        match = matches[leg['match_id']]
        rid = str(match['official_match_id'])
        if rid in identities:
            raise ValueError('REPEATED_REAL_MATCH_IN_COMPONENT')
        identities.add(rid)
        if (leg.get('home'), leg.get('away')) != (match['home'], match['away']):
            raise ValueError('ORIENTATION_UNCONFIRMED')
        selections = []
        for item in leg['selections']:
            play, outcome, line = local.canonical_selection(item)
            selections.append(dict(play=play, outcome=outcome, handicap=line))
        if not selections or len({(s['play'], s['outcome'], s['handicap']) for s in selections}) != len(selections):
            raise ValueError('SELECTION_SEMANTICS_PENDING')
        model = models[leg['match_id']]
        validate_state_model(model, needs_half=any(s['play'] == 'BQC' for s in selections))
        patterns = selection_patterns(model, list(enumerate(selections)))
        hit = math.fsum(p for pattern, p in patterns if pattern)
        states.append(((False, 1 - hit), (True, hit)))
    # Every component is placed with positive money; no amount metric is implied.
    minimum = min(sizes)
    return math.fsum(math.prod(p for _, p in state) for state in itertools.product(*states)
                     if sum(won for won, _ in state) >= minimum)


def sale_codes(original, snapshot, now):
    codes = []
    for leg in original['legs']:
        raw = local.snapshot_matches(snapshot)[leg['match_id']]['raw']
        cutoff = local.official_cutoff(raw.get('sellEndDate'), raw.get('sellEndTime'), raw['matchDate'])
        if raw.get('matchStatus') != 'Selling' or (cutoff and cutoff <= now):
            codes.append('SALE_STATE_STALE')
        for s in leg['selections']:
            pool = local.pool_meta(raw, local.PLAYS[s['play']])
            close = local.official_cutoff(pool.get('poolCloseDate'), pool.get('poolCloseTime'), raw['matchDate'])
            if pool.get('poolStatus') != 'Selling' or (close and close <= now):
                codes.append('SALE_STATE_STALE')
            price = raw.get(local.PLAYS[s['play']].lower(), {})
            if not price.get('updateDate') or not price.get('updateTime'):
                codes.append('OFFICIAL_QUOTE_TIME_UNKNOWN')
            else:
                updated = local.timestamp(f"{price['updateDate']}T{price['updateTime']}+08:00")
                if updated > now:
                    raise ValueError('REFERENCE_AFTER_DECISION_OR_KICKOFF')
                if (now - updated).total_seconds() > POLICY['official_age_seconds']:
                    codes.append('OFFICIAL_QUOTE_STALE')
    return codes


def price_ticket(checked, price_basis):
    if checked.get('invalid'):
        raise ValueError('TICKET_INVALID')
    t = copy.deepcopy(checked)
    if price_basis == 'captured_ticket_sp':
        if any(s.get('shop_sp') is None for s in t['selections']):
            raise ValueError('CAPTURED_SP_INCOMPLETE')
        for selection in t['selections']:
            selection['sp'] = selection['shop_sp']
        for component in t['components']:
            component['sp_product'] = math.prod(t['selections'][i]['sp'] for i in component['selections'])
    elif price_basis != 'audit_official_sp':
        raise ValueError('PRICE_BASIS_UNSUPPORTED')
    return t


def _official_model(match):
    rows = [r for r in match['rows'] if r['play'] == 'BQC']
    if len(rows) != 9 or len({r['outcome'] for r in rows}) != 9:
        raise ValueError('NINE_QUOTES_INCOMPLETE')
    return normalise_market(dict(quote_type='decimal_nine', quotes={r['outcome']: r['sp'] for r in rows}))


def build_calculations(checked, original, note, matches, snapshot, evidence, now, shadow_models=None):
    """Return all source scopes; never select the source with the greatest EV."""
    legs = original.get('legs')
    if not isinstance(legs, list):
        return []
    valid_legs = [leg for leg in legs if isinstance(leg, dict) and isinstance(leg.get('selections'), list)]
    if not any(isinstance(s, dict) and s.get('play') == 'BQC' for leg in valid_legs for s in leg['selections']):
        return []
    mids = sorted({str(leg.get('match_id', '')) for leg in valid_legs})
    options = evidence.get('htft_options', {})
    if not isinstance(options, dict):
        raise ValueError('HTFT_OPTIONS_INVALID')
    if options.get('enabled', True) is False:
        return []
    price_basis = options.get('price_basis', 'audit_official_sp')
    base = dict(ticket_id=checked['id'], purchase_eligible=False, comparable=False,
                metrics=None, scenario_metrics=None, coverage_probability=None, stress=None,
                stress_reason_code='STRESS_EVIDENCE_MISSING', actual_metrics=None,
                price_basis=price_basis, calculation_status='blocked', version=VERSION,
                amount_status='confirmed_scenario' if note.get('allocation_confirmed') else 'unit_scenario_only',
                amount_yuan=checked.get('cost_yuan'), evidence_status='limited_reconstruction',
                decision_status='reference_or_shadow_not_promoted', reason_codes=[], input_complete=False,
                assumptions=['independent_distinct_matches', 'normal_valid_matches_pre_tax',
                             'not_authenticated_ticket_or_actual_returns'])
    definitions = [('sporttery_self_reference', 'China Sporttery', {})]
    feeds = defaultdict(lambda: defaultdict(list))
    for match in evidence.get('matches', []):
        if match.get('match_id') not in mids:
            continue
        for ref in match.get('references', []):
            if ref.get('kind') == 'htft_market':
                # Same-upstream re-publications are not independent evidence.
                group = ref.get('upstream_id') or ref.get('provider') or ref.get('source') or 'unknown'
                feeds[str(group)][match['match_id']].append(ref)
    for group in sorted(feeds):
        definitions.append(('external_market_reference', group, feeds[group]))
    if not feeds:
        definitions.append(('external_market_reference', 'unavailable', {}))
    if options.get('shadow_enabled', True):
        definitions.append(('team_model_shadow', 'parameter_artifact', {}))
    outputs = []
    for scope, source, candidates in definitions:
        output = copy.deepcopy(base)
        output.update(probability_scope=scope, source_id=source, source_observations=[],
                      models={}, source_aliases=[], missing_inputs=[])
        outputs.append(output)
        try:
            if len(valid_legs) != len(legs) or any(not isinstance(s, dict) for leg in valid_legs for s in leg['selections']):
                raise ValueError('TICKET_INVALID')
            if note.get('semantics_confirmed') is not True:
                raise ValueError('SELECTION_SEMANTICS_PENDING')
            if any(mid not in matches or not matches[mid].get('official_match_id') for mid in mids):
                raise ValueError('MATCH_IDENTITY_UNVERIFIED')
            earliest = min(local.timestamp(matches[mid]['kickoff']) for mid in mids)
            snapshot_at = local.timestamp(snapshot['fetched_at'])
            if snapshot_at > now or snapshot_at >= earliest or now >= earliest:
                raise ValueError('REFERENCE_AFTER_DECISION_OR_KICKOFF')
            if (now - snapshot_at).total_seconds() > POLICY['official_age_seconds']:
                output['reason_codes'].append('ODDS_STALE')
            output['reason_codes'].extend(sale_codes(original, snapshot, now))
            ids = {mid: 'sporttery:' + str(matches[mid]['official_match_id']) for mid in mids}
            scenarios = {}
            for mid in mids:
                match = matches[mid]
                if scope == 'sporttery_self_reference':
                    output['models'][mid] = _official_model(match)
                    output['reason_codes'].append('SELF_REFERENCE_NOT_EXTERNAL_EDGE')
                elif scope == 'team_model_shadow':
                    from sporttery_htft_data import shadow_state_model
                    params = evidence.get('htft_parameters', {}).get(mid)
                    full = (shadow_models or {}).get(mid, {})
                    if params is None:
                        output['missing_inputs'].append(dict(match_id=mid, input='half_time_parameter_artifact'))
                        continue
                    output['models'][mid] = shadow_state_model(full, params, now, match)
                    output['reason_codes'].append('HALF_MODEL_UNVALIDATED')
                    rh, ra = params['parameters']['home'], params['parameters']['away']
                    interval = params.get('sensitivity_shares')
                    variants = []
                    if not interval:
                        output.setdefault('stress_input_errors', []).append('HALF_PARAMETER_SENSITIVITY_MISSING')
                    full_states = [dict(full['central'], scenario_id='full:central')] + full.get('scenarios', [])
                    for state in full_states:
                        for tag, shares in [('central', [rh, ra])] + (interval or []):
                            variants.append({**state, 'state_kind': 'htft_score',
                                             'half_shares': dict(home=shares[0], away=shares[1]),
                                             'scenario_id': state['scenario_id'] + ':half:' + tag})
                    scenarios[mid] = dict(scenarios=variants)
                else:
                    values = candidates.get(mid, [])
                    if not values:
                        output['missing_inputs'].append(dict(match_id=mid, input='same_time_external_htft_quote'))
                        continue
                    unique = {}
                    for ref in values:
                        signature = local.digest({k: ref.get(k) for k in ('quotes', 'quote_type', 'observed_at', 'market_id')})
                        unique.setdefault(signature, ref)
                        output['source_aliases'].append(ref.get('provider') or ref.get('source'))
                    if len(unique) > 1 and {r.get('quote_type') for r in unique.values()} in (
                            {'binary_bid_ask'}, {'exchange_back_lay'}):
                        combined = {}
                        for ref in unique.values():
                            output['reason_codes'].extend(quality_codes(ref, match, snapshot_at, now, earliest))
                            # Distinct mutually exclusive event contracts, not source voting.
                            if set(combined) & set(ref.get('quotes', {})):
                                raise ValueError('SOURCE_SNAPSHOT_AMBIGUOUS')
                            partial = normalise_market(ref)
                            output['reason_codes'].extend(partial['quality_reason_codes'])
                            combined.update(ref['quotes'])
                            output['source_observations'].append(copy.deepcopy(ref))
                        merged = dict(quote_type=ref['quote_type'], quotes=combined, active=True)
                        times = [local.timestamp(q['fetched_at']) for q in combined.values() if q.get('fetched_at')]
                        if times and (max(times) - min(times)).total_seconds() > POLICY['orderbook_skew_seconds']:
                            output['reason_codes'].append('REFERENCE_SNAPSHOT_SKEW')
                        output['models'][mid] = normalise_market(merged)
                        scenarios[mid] = dict(scenarios=[])
                        continue
                    if len(unique) != 1:
                        raise ValueError('SOURCE_SNAPSHOT_AMBIGUOUS')
                    ref = next(iter(unique.values()))
                    codes = quality_codes(ref, match, snapshot_at, now, earliest)
                    model = normalise_market(ref)
                    output['reason_codes'].extend(codes + model['quality_reason_codes'])
                    output['models'][mid] = model
                    output['source_observations'].append(copy.deepcopy(ref))
                    variants = []
                    for scenario in ref.get('scenarios', []):
                        try:
                            if not scenario.get('scenario_id') or not scenario.get('scenario_source'):
                                raise ValueError('STRESS_PROVENANCE_MISSING')
                            full_ref = {**ref, **scenario}
                            quality = quality_codes(full_ref, match, snapshot_at, now, earliest)
                            variant = normalise_market(full_ref)
                            if quality or variant['quality_reason_codes']:
                                raise ValueError('STRESS_EVIDENCE_UNQUALIFIED')
                            variants.append(dict(variant, scenario_id=scenario['scenario_id']))
                        except (ValueError, KeyError, TypeError) as exc:
                            output.setdefault('stress_input_errors', []).append(str(exc))
                    scenarios[mid] = dict(scenarios=variants)
            if output['missing_inputs']:
                raise ValueError('HALF_PARAMETER_ARTIFACT_MISSING' if scope == 'team_model_shadow' else 'EXTERNAL_HTFT_QUOTE_MISSING')
            output.update(coverage_probability=event_coverage(original, matches, output['models']),
                          calculation_status='coverage_only',
                          coverage_definition='selected_event_coverage_if_all_original_components_placed')
            if original.get('multiplier') is None:
                raise ValueError('STAKE_OR_PASS_MISSING')
            for leg in original['legs']:
                for item in leg['selections']:
                    key = local.canonical_selection(item)
                    if not any((r['play'], r['outcome'], r['handicap']) == key for r in matches[leg['match_id']]['rows']):
                        raise ValueError('SELECTED_SP_MISSING_OR_POOL_UNAVAILABLE')
            t = price_ticket(checked, price_basis)
            if original.get('shop_cost_yuan') is not None and original['shop_cost_yuan'] != t.get('cost_yuan'):
                raise ValueError('STAKE_OR_PASS_MISSING')
            result = evaluate_portfolio([t], output['models'], ids)
            metric = result['tickets'][t['id']]
            output.update(input_complete=True, calculation_status='completed', coverage_probability=metric['hit_probability'],
                          cash_ticket=t, numerical_ev_error_bound=result['ev_error_bound'],
                          scenario_metrics=metric, amount_yuan=t['cost_yuan'])
            if note.get('allocation_confirmed') is True:
                output['metrics'] = metric
            else:
                output['reason_codes'].append('STAKE_OR_PASS_MISSING')
            # Stress is a separate computation: failure must preserve the center.
            try:
                if output.get('stress_input_errors'):
                    raise ValueError('STRESS_INPUT_INVALID')
                if scope == 'sporttery_self_reference':
                    raise ValueError('STRESS_EVIDENCE_MISSING')
                output['stress'] = stress_ticket(t, scenarios, ids)
                output['stress_reason_code'] = None
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                output['stress_reason_code'] = str(exc)
            output['comparable'] = not output['reason_codes'] and output['metrics'] is not None and output['stress'] is not None
            if not output['reason_codes']:
                output['evidence_status'] = 'qualified_quote_not_validated_prediction'
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            output['reason_codes'].append(getattr(exc, 'code', str(exc)))
        output['reason_codes'] = sorted(set(output['reason_codes']))
        output['source_aliases'] = sorted({s for s in output['source_aliases'] if s})
    return sorted(outputs, key=lambda r: (SCOPES.index(r['probability_scope']), r['source_id']))
