import copy
import hashlib
import json
import unittest
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import sporttery_free_odds as api
import sporttery_local as local
from test_sporttery_htft_integration import fixture, calculate, external
import test_sporttery_local as f


def receipt(url, response):
    text = json.dumps(dict(response=response, errors=[], paging=dict(current=1, total=1)))
    return dict(status='captured', source_url=url, raw_text=text,
                raw_response_sha256=hashlib.sha256(text.encode()).hexdigest(),
                fetched_at='2026-09-07T06:55:00Z', first_seen_at='2026-09-07T06:55:00Z',
                known_at='2026-09-07T06:55:00Z')


def materials():
    values = fixture()
    mapping = external(values[1])
    mapping.update(fixture_id=123, event_home='Home', event_away='Away', provider_competition='Test league')
    cat = receipt(api.endpoint('bets'), [dict(id=88, name='HT/FT Double')])
    event = dict(fixture=dict(id=123, date=mapping['kickoff'], status=dict(short='NS')),
                 league=dict(name='Test league'), teams=dict(home=dict(name='Home'), away=dict(name='Away')))
    fixtures = receipt(api.endpoint('fixtures', fixture=123), [event])
    prices = [dict(value=a + '/' + b, odd='9') for a in ('Home', 'Draw', 'Away') for b in ('Home', 'Draw', 'Away')]
    row = dict(fixture=event['fixture'], update='2026-09-07T06:50:00Z',
               bookmakers=[dict(id=7, name='Synthetic bookmaker', bets=[dict(id=88, name='HT/FT Double', values=prices)])])
    odds = receipt(api.endpoint('odds', fixture=123), [row])
    return values, cat, fixtures, odds, mapping


def mutate(r, fn):
    data = json.loads(r['raw_text'])
    fn(data)
    r['raw_text'] = json.dumps(data)
    r['raw_response_sha256'] = hashlib.sha256(r['raw_text'].encode()).hexdigest()


class FreeOddsTests(unittest.TestCase):
    def test_private_key_roundtrip_and_no_overwrite(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'private' / 'api-football.key'
            self.assertIsNone(api.saved_key(path))
            api.save_key('synthetic_private_key', path)
            self.assertEqual(api.saved_key(path), 'synthetic_private_key')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                api.save_key('another_synthetic_key', path)

    def test_saved_key_rejects_public_permissions_and_symlink(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'private' / 'api-football.key'
            api.save_key('synthetic_private_key', path)
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, 'PERMISSIONS_UNSAFE'):
                api.saved_key(path)
            link = Path(tmp) / 'link'
            link.symlink_to(path)
            with self.assertRaises(OSError):
                api.saved_key(link)

    def test_no_key_no_network(self):
        with mock.patch.object(api, 'build_opener', side_effect=AssertionError('no network')):
            self.assertEqual(api.capture('bets', None)['reason_code'], 'FREE_API_KEY_REQUIRED')

    def test_read_only_endpoints(self):
        self.assertEqual(api.endpoint('odds', 123), api.BASE + '/odds?fixture=123&page=1')
        for kind, fid in [('orders', 123), ('odds', '../secrets'), ('odds', True)]:
            with self.assertRaises(ValueError):
                api.endpoint(kind, fid)

    def test_external_proxy_is_explicit_loopback_only(self):
        self.assertEqual(api.proxy_handler(None).proxies, {})
        self.assertIn('https', api.proxy_handler('http://127.0.0.1:7890').proxies)
        for url in ('http://external.test:80', 'http://key:secret@127.0.0.1:7890', 'https://127.0.0.1:7890'):
            with self.assertRaises(ValueError):
                api.proxy_handler(url)

    def test_joint_labels_not_marginals(self):
        self.assertEqual(api.label('Home/Draw'), '胜平')
        self.assertEqual(api.label('X/1'), '平胜')
        with self.assertRaises(ValueError):
            api.label('Draw')

    def test_synthetic_import_through_real_cash_pipeline(self):
        values, cat, fixtures, odds, mapping = materials()
        refs = api.references(cat, fixtures, odds, mapping)
        values[2]['matches'][0]['references'] = refs
        audit, scopes = calculate(values)
        result = scopes['external_market_reference']
        self.assertEqual(result['calculation_status'], 'completed')
        self.assertAlmostEqual(result['metrics']['hit_probability'], 2/9)
        self.assertFalse(result['purchase_eligible'])
        self.assertEqual(audit['purchase_recommendations'], [])
        self.assertIsNone(refs[0]['quote_updated_at'])
        self.assertEqual(refs[0]['provider_update_at'], '2026-09-07T06:50:00Z')

    def test_incomplete_nine_rejected(self):
        _, cat, fixtures, odds, mapping = materials()
        mutate(odds, lambda d: d['response'][0]['bookmakers'][0]['bets'][0]['values'].pop())
        with self.assertRaises(ValueError):
            api.references(cat, fixtures, odds, mapping)

    def test_unknown_or_marginal_catalog_rejected(self):
        _, cat, fixtures, odds, mapping = materials()
        mutate(cat, lambda d: d['response'][0].update(name='First Half Winner'))
        with self.assertRaisesRegex(ValueError, 'EXACT_HTFT_NOT_IN_CATALOG'):
            api.references(cat, fixtures, odds, mapping)

    def test_wrong_home_away_rejected(self):
        _, cat, fixtures, odds, mapping = materials()
        mapping['event_home'] = 'Away'
        with self.assertRaisesRegex(ValueError, 'ORIENTATION_MISMATCH'):
            api.references(cat, fixtures, odds, mapping)

    def test_pagination_does_not_silently_drop_quotes(self):
        _, cat, fixtures, odds, mapping = materials()
        mutate(odds, lambda d: d['paging'].update(total=2))
        with self.assertRaisesRegex(ValueError, 'PAGINATION_INCOMPLETE'):
            api.references(cat, fixtures, odds, mapping)

    def test_inplay_or_late_capture_rejected(self):
        _, cat, fixtures, odds, mapping = materials()
        mutate(fixtures, lambda d: d['response'][0]['fixture']['status'].update(short='HT'))
        with self.assertRaisesRegex(ValueError, 'PREMATCH'):
            api.references(cat, fixtures, odds, mapping)

    def test_raw_tampering_rejected(self):
        _, cat, fixtures, odds, mapping = materials()
        odds['raw_text'] += ' '
        with self.assertRaisesRegex(ValueError, 'HASH_MISMATCH'):
            api.references(cat, fixtures, odds, mapping)

    def test_secret_echo_is_never_saved(self):
        key = 'synthetic_private_key'
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({'errors': key}).encode()
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(api, 'build_opener', return_value=opener):
            r = api.capture('bets', key)
        self.assertEqual(r['reason_code'], 'RESPONSE_CONTAINS_SECRET')
        self.assertNotIn(key, json.dumps(r))
        self.assertNotIn('raw_text', r)

    def test_http200_provider_error_not_success(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"errors":{"plan":"not available"}}'
        response.status = 200
        response.headers = {}
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(api, 'build_opener', return_value=opener):
            r = api.capture('bets', 'synthetic_private_key')
        self.assertEqual(r['status'], 'blocked')
        self.assertEqual(r['reason_code'], 'PROVIDER_ERROR_CHECK_FREE_SEASON_OR_QUOTA')


class ReadOnlyLineupEndpointTests(unittest.TestCase):
    def test_injury_and_lineup_paths(self):
        self.assertEqual(api.endpoint('injuries', 1575237),
                         api.BASE + '/injuries?fixture=1575237')
        self.assertEqual(api.endpoint('lineups', 1575237),
                         api.BASE + '/fixtures/lineups?fixture=1575237')

    def test_lineup_kinds_require_fixture_id(self):
        for kind in ('injuries', 'lineups'):
            for fid in (None, 0, -3, '../injuries', True):
                with self.assertRaises(ValueError):
                    api.endpoint(kind, fid)

    def test_lineup_kinds_reject_extra_query_parameters(self):
        for kind in ('injuries', 'lineups'):
            with self.assertRaises(ValueError):
                api.endpoint(kind, 42, date='2026-11-27')
            with self.assertRaises(ValueError):
                api.endpoint(kind, 42, page=2)

    def test_capture_still_needs_a_key_for_new_kinds(self):
        with mock.patch.object(api, 'build_opener', side_effect=AssertionError('no network')):
            for kind in ('injuries', 'lineups'):
                r = api.capture(kind, None, fixture=1575237)
                self.assertEqual(r['reason_code'], 'FREE_API_KEY_REQUIRED')
                self.assertEqual(r['source_url'], api.endpoint(kind, fixture=1575237))
