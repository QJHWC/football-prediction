import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pytest

import sporttery_free_odds as api
import sporttery_match_context as mc

KEY = 'synthetic_private_key_123'
KICKOFF = '2026-11-28T18:00:00+00:00'
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def receipt(kind, response, *, results=None, status='captured', errors=None,
            http_status=200, reason=None, fixture=1575237):
    body = {'response': response, 'errors': errors if errors is not None else [],
            'paging': {'current': 1, 'total': 1},
            'results': len(response) if results is None else results}
    text = json.dumps(body)
    out = {'provider': 'API-Football', 'source_url': api.endpoint(kind, fixture=fixture),
           'status': status, 'raw_text': text,
           'raw_response_sha256': __import__('hashlib').sha256(text.encode()).hexdigest(),
           'fetched_at': '2026-11-27T11:59:00+00:00', 'quota_remaining': '77',
           'http_status': http_status}
    if reason:
        out['reason_code'] = reason
    return out


def injury(name, team='Werder Bremen', kind='Missing Fixture', reason='Calf Injury'):
    return {'player': {'id': 1, 'name': name, 'type': kind, 'reason': reason},
            'team': {'id': 2, 'name': team}, 'fixture': {'id': 1575237}}


def lineup(team, starters, substitutes=('Sub One',), formation='4-2-3-1'):
    return {'team': {'id': 2, 'name': team}, 'formation': formation,
            'coach': {'name': 'Coach'},
            'startXI': [{'player': {'id': i, 'name': n, 'number': i}} for i, n in enumerate(starters)],
            'substitutes': [{'player': {'id': 90, 'name': n}} for n in substitutes]}


FULL = ['Keeper', 'Def One', 'Def Two', 'Def Three', 'Mid One', 'Mid Two',
        'Mid Three', 'Wing One', 'Wing Two', 'Striker', 'Forward']


def captured_lineups():
    return [lineup('Werder Bremen', FULL), lineup('Bayern Munich', FULL)]


class Fake:
    def __init__(self, receipts):
        self.receipts = receipts
        self.calls = []

    def __call__(self, kind, key, fixture=None, date=None, page=1, proxy=None):
        self.calls.append(kind)
        value = self.receipts.get(kind)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, list):
            return value.pop(0)
        return value


def healthy():
    return {'injuries': receipt('injuries', [injury('A Player')]),
            'lineups': receipt('lineups', captured_lineups())}


@pytest.fixture()
def cache(tmp_path, monkeypatch):
    directory = tmp_path / 'match_context'
    monkeypatch.setattr(mc, 'CACHE_DIR', directory)
    return directory


def run(receipts, *, kickoff=KICKOFF, now=NOW, endpoints=('injuries', 'lineups'),
        use_cache=True, **kwargs):
    fake = Fake(dict(receipts))
    document = mc.collect(1575237, kickoff=kickoff, now=now, key=KEY, endpoints=endpoints,
                          use_cache=use_cache, capture_fn=fake, **kwargs)
    return document, fake


# ---------------------------------------------------------------- closed match

def test_closed_match_spends_no_quota(cache):
    document, fake = run(healthy(), kickoff='2026-11-27T10:00:00+00:00')
    assert fake.calls == []
    assert document['status'] == mc.STATUS_SKIPPED
    assert document['api_calls'] == 0
    assert document['reason_code'] == 'MATCH_CLOSED_NO_QUOTA_SPENT'
    assert document['source'] == 'none'
    assert not cache.exists()


# ---------------------------------------------------------------------- cache

def test_second_collect_within_max_age_uses_cache(cache):
    first, fake_one = run(healthy())
    assert fake_one.calls == ['injuries', 'lineups']
    assert first['source'] == 'api-football' and first['api_calls'] == 2
    second, fake_two = run(healthy(), now=NOW + timedelta(hours=2))
    assert fake_two.calls == []
    assert second['source'] == 'cache'
    assert second['api_calls'] == 0
    assert second['status'] == first['status']
    assert second['injuries'] == first['injuries']


def test_stale_cache_refetches(cache):
    run(healthy())
    _, fake = run(healthy(), now=NOW + timedelta(hours=8))
    assert fake.calls == ['injuries', 'lineups']


def test_different_endpoint_set_does_not_reuse_cache(cache):
    run(healthy())
    document, fake = run(healthy(), endpoints=('injuries',))
    assert fake.calls == ['injuries']
    assert [e['name'] for e in document['endpoints']] == ['injuries']


def test_no_cache_flag_forces_refetch(cache):
    run(healthy())
    _, fake = run(healthy(), use_cache=False)
    assert fake.calls == ['injuries', 'lineups']


def test_cache_file_permissions(cache):
    run(healthy())
    if os.name != 'posix':
        pytest.skip('posix permissions only')
    path = cache / '1575237.json'
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700
    assert json.loads(path.read_text())['fixture_id'] == 1575237


# ------------------------------------------------------------------ transport

def test_transport_failure_is_unavailable_and_reason_preserved(cache):
    document, _ = run({'injuries': receipt('injuries', [], status='blocked', http_status=429,
                                          reason='RATE_LIMITED'),
                       'lineups': receipt('lineups', [])})
    assert document['status'] == mc.STATUS_UNAVAILABLE
    assert document['reason_code'] == 'RATE_LIMITED'


def test_capture_exception_is_unavailable(cache):
    document, _ = run({'injuries': RuntimeError('boom with header'), 'lineups': None})
    assert document['status'] == mc.STATUS_UNAVAILABLE
    assert document['reason_code'] == 'NETWORK_OR_RESPONSE_ERROR'
    assert 'boom' not in json.dumps(document)


def test_provider_errors_body_is_unavailable(cache):
    document, _ = run({'injuries': receipt('injuries', [], results=0,
                                          errors={'plan': 'not available'}),
                       'lineups': receipt('lineups', captured_lineups())})
    assert document['status'] == mc.STATUS_UNAVAILABLE


def test_http_error_status_is_unavailable(cache):
    document, _ = run({'injuries': receipt('injuries', [], results=0, http_status=403),
                       'lineups': receipt('lineups', captured_lineups())})
    assert document['status'] == mc.STATUS_UNAVAILABLE


# ------------------------------------------------------------------ classify

def test_complete_when_injuries_and_two_starting_sheets(cache):
    document, _ = run(healthy())
    assert document['status'] == mc.STATUS_COMPLETE
    assert document['risk_flags'] == []


def test_partial_when_injuries_published_but_no_lineups(cache):
    document, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                       'lineups': receipt('lineups', [])})
    assert document['status'] == mc.STATUS_PARTIAL
    assert document['risk_flags']


def test_not_yet_published_far_from_kickoff(cache):
    document, _ = run({'injuries': receipt('injuries', [], results=0),
                       'lineups': receipt('lineups', [], results=0)})
    assert document['status'] == mc.STATUS_NOT_YET


def test_unavailable_when_no_rows_near_kickoff(cache):
    document, _ = run({'injuries': receipt('injuries', [], results=0),
                       'lineups': receipt('lineups', [], results=0)},
                      now=NOW + timedelta(hours=10))
    assert document['status'] == mc.STATUS_UNAVAILABLE


def test_conflicting_injured_player_in_starting_xi(cache):
    rows = captured_lineups()
    rows[0]['startXI'].append({'player': {'name': 'A Player'}})
    document, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                       'lineups': receipt('lineups', rows)})
    assert document['status'] == mc.STATUS_CONFLICTING
    assert any('A Player' in flag for flag in document['risk_flags'])


def test_conflicting_duplicate_team_name(cache):
    rows = [lineup('Werder Bremen', FULL), lineup('Werder Bremen', FULL)]
    document, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                       'lineups': receipt('lineups', rows)})
    assert document['status'] == mc.STATUS_CONFLICTING


def test_conflicting_team_names_disagree(cache):
    document, _ = run({'injuries': receipt('injuries', [injury('A Player', team='Other FC')]),
                       'lineups': receipt('lineups', captured_lineups())})
    assert document['status'] == mc.STATUS_CONFLICTING


def test_conflict_outranks_complete(cache):
    rows = captured_lineups()
    rows[0]['startXI'].append({'player': {'name': 'A Player'}})
    document, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                       'lineups': receipt('lineups', rows)})
    assert len(rows) == 2
    assert document['status'] == mc.STATUS_CONFLICTING


def test_classify_on_document_directly(cache):
    document, _ = run(healthy())
    assert mc.classify(document) == mc.STATUS_COMPLETE
    assert document['probability_impact'] == 'none'
    assert document['purchase_eligible'] is False


# ------------------------------------------------------------------- shapes

def test_injury_rows_normalised(cache):
    document, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                       'lineups': receipt('lineups', [])})
    assert document['injuries'] == [{'team': 'Werder Bremen', 'player': 'A Player',
                                     'type': 'Missing Fixture', 'reason': 'Calf Injury'}]


def test_lineups_matched_to_home_and_away(cache):
    document, _ = run(healthy(), home='Werder Bremen', away='Bayern Munich')
    assert document['home']['team'] == 'Werder Bremen'
    assert document['away']['team'] == 'Bayern Munich'
    assert document['home']['formation'] == '4-2-3-1'
    assert document['home']['startXI'][0] == 'Keeper'
    assert document['home']['substitutes'] == ['Sub One']
    assert [side['team'] for side in document['sides']] == ['Werder Bremen', 'Bayern Munich']


def test_unmatched_team_keeps_sides_only(cache):
    document, _ = run(healthy(), home='Nonexistent FC')
    assert document['home'] is None
    assert len(document['sides']) == 2


def test_no_home_or_away_keeps_both_side_rows(cache):
    document, _ = run(healthy())
    assert document['home'] is None and document['away'] is None
    assert len(document['sides']) == 2


def test_document_shape_keys(cache):
    document, _ = run(healthy())
    assert set(document) == {
        'fixture_id', 'kickoff', 'collected_at', 'source', 'status', 'api_calls',
        'reason_code', 'endpoints', 'injuries', 'sides', 'home', 'away',
        'risk_flags', 'probability_impact', 'purchase_eligible'}
    assert set(document['endpoints'][0]) == {
        'name', 'status', 'http_status', 'results', 'quota_remaining',
        'raw_response_sha256', 'fetched_at'}


# --------------------------------------------------------------- evidence

def test_empty_injuries_summary_states_the_limit(cache):
    document, _ = run({'injuries': receipt('injuries', [], results=0),
                       'lineups': receipt('lineups', [])})
    context = mc.to_evidence_context(document)
    assert '未返回伤停不等于无伤停' in context['summary']
    assert context['verified'] is False


def test_evidence_context_keys_exact(cache):
    document, _ = run(healthy())
    context = mc.to_evidence_context(document)
    assert set(context) == {'provider', 'upstream_id', 'upstream_verified', 'checked_at',
                            'summary', 'sources', 'risk_flags', 'content_sha256', 'verified'}


def test_verified_only_for_complete(cache):
    complete, _ = run(healthy())
    assert mc.to_evidence_context(complete)['verified'] is True
    partial, _ = run({'injuries': receipt('injuries', [injury('A Player')]),
                      'lineups': receipt('lineups', [])}, use_cache=False)
    assert partial['status'] == mc.STATUS_PARTIAL
    assert mc.to_evidence_context(partial)['verified'] is False
    not_yet, _ = run({'injuries': receipt('injuries', [], results=0),
                      'lineups': receipt('lineups', [], results=0)}, use_cache=False)
    assert mc.to_evidence_context(not_yet)['verified'] is False


def test_sources_are_real_endpoint_urls(cache):
    document, _ = run(healthy())
    context = mc.to_evidence_context(document)
    assert context['sources'] == [api.endpoint('injuries', fixture=1575237),
                                  api.endpoint('lineups', fixture=1575237)]
    assert all(url.startswith('https://v3.football.api-sports.io/') for url in context['sources'])
    assert context['content_sha256'] != api.endpoint('injuries', fixture=1575237)


def test_closed_match_is_never_reported_as_verified_context(cache):
    document, _ = run(healthy(), kickoff='2026-11-27T10:00:00+00:00')
    assert document['status'] == mc.STATUS_SKIPPED
    context = mc.to_evidence_context(document)
    assert context['verified'] is False
    assert context['upstream_verified'] is False
    assert context['sources'] == []
    assert '未做伤停/首发核对' in context['summary']
    assert '未消耗额度' in ' '.join(context['risk_flags'])


# ---------------------------------------------------------------- merge


def evidence_fixture():
    return dict(business_date='2026-11-27',
                matches=[dict(match_id='周五005', home='Werder Bremen', away='B. Monchengladbach',
                              references=[], context={}),
                         dict(match_id='周五003', home='Groningen', away='Willem II',
                              references=[], context={'verified': True, 'summary': '已人工核对',
                                                      'sources': ['x'], 'checked_at': NOW.isoformat(),
                                                      'risk_flags': []})])


def test_merge_writes_context_and_leaves_references_untouched(cache):
    document, _ = run(healthy())
    base = evidence_fixture()
    merged = mc.merge_into_evidence(base, {'周五005': document})
    row = merged['matches'][0]
    assert row['references'] == []
    assert row['context']['verified'] is True
    assert '不改变任何概率' in row['context']['summary']
    # input untouched
    assert base['matches'][0]['context'] == {}


def test_merge_does_not_overwrite_a_verified_context_by_default(cache):
    document, _ = run(healthy(), use_cache=False)
    merged = mc.merge_into_evidence(evidence_fixture(), {'周五003': document})
    assert merged['matches'][1]['context']['summary'] == '已人工核对'
    forced = mc.merge_into_evidence(evidence_fixture(), {'周五003': document}, overwrite=True)
    assert forced['matches'][1]['context']['summary'] != '已人工核对'


def test_merge_replaces_an_unverified_placeholder(cache):
    document, _ = run(healthy())
    base = evidence_fixture()
    base['matches'][0]['context'] = {'verified': False, 'summary': '未核实'}
    assert mc.merge_into_evidence(base, {'周五005': document})['matches'][0]['context']['verified'] is True


def test_merge_rejects_unknown_match_id_and_bad_evidence(cache):
    document, _ = run(healthy())
    with pytest.raises(ValueError, match='unknown match_id'):
        mc.merge_into_evidence(evidence_fixture(), {'周五999': document})
    with pytest.raises(ValueError):
        mc.merge_into_evidence({'matches': 'no'}, {'周五005': document})
    with pytest.raises(ValueError):
        mc.merge_into_evidence(evidence_fixture(), [])


def test_merged_context_carries_no_probability_or_ev_field(cache):
    document, _ = run(healthy())
    for context in (mc.to_evidence_context(document),
                    mc.merge_into_evidence(evidence_fixture(), {'周五005': document})['matches'][0]['context']):
        for forbidden in ('probability', 'ev', 'confidence', 'edge'):
            assert forbidden not in context


# --------------------------------------------------------------------- secrets

def test_key_never_appears_in_output(cache):
    document, _ = run(healthy(), home='Werder Bremen')
    payload = json.dumps(document) + json.dumps(mc.to_evidence_context(document))
    assert KEY not in payload
    assert KEY not in (cache / '1575237.json').read_text()


# ------------------------------------------------------------------------ cli

def test_cli_exit_zero_writes_output(tmp_path, cache):
    fake = Fake(healthy())
    out = tmp_path / 'context.json'
    with mock.patch.object(mc, 'DEFAULT_CAPTURE', fake), \
            mock.patch.object(api, 'saved_key', return_value=KEY):
        code = mc.main(['--fixture', '1575237', '--kickoff', '2026-12-01T18:00:00Z',
                        '--now', '2026-11-27T12:00:00Z', '--out', str(out)])
    assert code == 0
    assert fake.calls == ['injuries', 'lineups']
    assert json.loads(out.read_text())['status'] in mc.CONTENT_STATUSES


def test_cli_exit_two_when_match_closed(tmp_path, cache):
    fake = Fake(healthy())
    out = tmp_path / 'context.json'
    with mock.patch.object(mc, 'DEFAULT_CAPTURE', fake), \
            mock.patch.object(api, 'saved_key', return_value=KEY):
        code = mc.main(['--fixture', '1575237', '--kickoff', '2026-11-20T18:00:00Z',
                        '--now', '2026-11-27T12:00:00Z', '--out', str(out)])
    assert code == 2
    assert fake.calls == []
    assert json.loads(out.read_text())['status'] == mc.STATUS_SKIPPED


def test_cli_exit_two_when_unavailable(tmp_path, cache):
    fake = Fake({'injuries': receipt('injuries', [], status='blocked', http_status=500,
                                     reason='HTTP_ERROR'),
                 'lineups': receipt('lineups', [])})
    out = tmp_path / 'context.json'
    with mock.patch.object(mc, 'DEFAULT_CAPTURE', fake), \
            mock.patch.object(api, 'saved_key', return_value=KEY):
        code = mc.main(['--fixture', '1575237', '--kickoff', '2026-12-01T18:00:00Z',
                        '--now', '2026-11-27T12:00:00Z', '--out', str(out)])
    assert code == 2
    assert json.loads(out.read_text())['status'] == mc.STATUS_UNAVAILABLE


def test_module_never_touches_probability_code():
    source = Path(mc.__file__).read_text()
    for forbidden in ('sporttery_probability', 'sporttery_trust', 'devig'):
        assert forbidden not in source
