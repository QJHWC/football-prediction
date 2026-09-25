"""Offline HT/FT record validation and versioned allocation artifacts. No defaults."""

import copy
import hashlib
from pathlib import Path

import sporttery_local as local

VERSION = 'sporttery-half-allocation/v1-shadow'


def validate_record(record, cutoff):
    for key in ('match_id', 'home', 'away', 'competition', 'source_url'):
        if not isinstance(record.get(key), str) or not record[key].strip():
            raise ValueError('HALF_DATA_IDENTITY_OR_SOURCE_MISSING')
    if record.get('status') != 'finished' or record.get('settlement_scope') != 'regulation_90':
        raise ValueError('HALF_DATA_NOT_REGULATION_FINAL')
    kickoff = local.timestamp(record['kickoff'])
    final = local.timestamp(record['final_at'])
    known = local.timestamp(record['known_at'])
    if not kickoff <= final <= known <= cutoff:
        raise ValueError('HALF_DATA_TIME_LEAKAGE')
    for field in ('half_time', 'score_90'):
        score = record.get(field)
        if not isinstance(score, list) or len(score) != 2 or any(
                isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in score):
            raise ValueError('HALF_SCORE_MISSING_OR_INVALID')
    if any(h > f for h, f in zip(record['half_time'], record['score_90'])):
        raise ValueError('HALF_EXCEEDS_FULL')


def fit_parameters(records, training_cutoff, competition):
    cutoff = local.timestamp(training_cutoff)
    if not records:
        raise ValueError('HALF_DATA_EMPTY')
    rows = sorted(copy.deepcopy(records), key=lambda r: (r.get('kickoff', ''), r.get('match_id', '')))
    if len({r.get('match_id') for r in rows}) != len(rows):
        raise ValueError('HALF_DATA_DUPLICATE_MATCH')
    for row in rows:
        validate_record(row, cutoff)
        if row['competition'] != competition:
            raise ValueError('HALF_COMPETITION_MISMATCH')
    totals = [sum(r['score_90'][i] for r in rows) for i in (0, 1)]
    halves = [sum(r['half_time'][i] for r in rows) for i in (0, 1)]
    if not all(totals):
        raise ValueError('HALF_PARAMETER_UNIDENTIFIABLE')
    sensitivity = []
    for row in rows:
        remaining = [totals[i] - row['score_90'][i] for i in (0, 1)]
        if all(remaining):
            shares = [(halves[i] - row['half_time'][i]) / remaining[i] for i in (0, 1)]
            sensitivity.append(['omit:' + row['match_id'], shares])
    artifact = dict(schema_version=VERSION, training_cutoff=training_cutoff,
                    competition=competition, records=rows, dataset_sha256=local.digest(rows),
                    sample_matches=len(rows), method='pooled_goal_share_mle_no_silent_shrinkage',
                    parameters=dict(home=halves[0] / totals[0], away=halves[1] / totals[1]),
                    full_goal_counts=totals, half_goal_counts=halves,
                    uncertainty='leave_one_match_out_influence_not_confidence_interval' if sensitivity else None,
                    sensitivity_shares=sensitivity,
                    validation_status='unvalidated_shadow', purchase_eligible=False,
                    limitations=['goal allocations assumed conditionally independent',
                                 'no score-dependent tactics or empirical calibration',
                                 'sample count does not establish accuracy'],
                    code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    artifact['artifact_sha256'] = local.digest(artifact)
    return artifact


def validate_artifact(artifact, decision_at, match):
    value = copy.deepcopy(artifact)
    signature = value.pop('artifact_sha256', None)
    if local.digest(value) != signature:
        raise ValueError('HALF_ARTIFACT_HASH_MISMATCH')
    cutoff = local.timestamp(artifact['training_cutoff'])
    if cutoff >= local.timestamp(match['kickoff']) or cutoff > decision_at:
        raise ValueError('HALF_DATA_TIME_LEAKAGE')
    if artifact['competition'] != match.get('league'):
        raise ValueError('HALF_COMPETITION_MISMATCH')
    rebuilt = fit_parameters(artifact['records'], artifact['training_cutoff'], artifact['competition'])
    for key in ('dataset_sha256', 'parameters', 'sample_matches', 'method', 'full_goal_counts', 'half_goal_counts'):
        if rebuilt[key] != artifact.get(key):
            raise ValueError('HALF_ARTIFACT_DERIVATION_MISMATCH')
    if artifact.get('sensitivity_shares') != rebuilt['sensitivity_shares']:
        raise ValueError('HALF_SENSITIVITY_DERIVATION_MISMATCH')
    return artifact['parameters']


def shadow_state_model(full_model, artifact, now, match):
    shares = validate_artifact(artifact, now, match)
    if full_model.get('status') != 'shadow' or not full_model.get('central'):
        raise ValueError('FULL_TIME_DISTRIBUTION_MISSING')
    return {**full_model['central'], 'state_kind': 'htft_score', 'half_shares': shares,
            'half_artifact_sha256': artifact['artifact_sha256'],
            'full_time_origin': full_model.get('version'), 'purchase_eligible': False,
            'half_model_validation': 'unvalidated_shadow'}
