import copy
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import sporttery_local as local
import sporttery_htft_io as capture
from sporttery_htft import LABELS
from sporttery_htft_replay import replay_directory


class HTFTCaptureTests(unittest.TestCase):
    def test_public_routes_exclude_authentication_orders_wallets_and_redirects(self):
        for url in ('https://api.predict.fun/v1/markets', 'https://api.betfair.com/exchange/betting/rest/v1.0/listMarketBook/',
                    'https://clob.polymarket.com/order', 'https://gamma-api.polymarket.com/markets?api_key=',
                    'https://user:password@www.betfred.com/sports/football/event/1', 'file:///tmp/input'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                capture.check_public_url(url)
        with mock.patch.object(capture, 'build_opener', side_effect=AssertionError('must not open auth route')):
            receipt = capture.capture_public('https://api.predict.fun/v1/markets')
        self.assertEqual(receipt['reason_code'], 'AUTH_REQUIRED_NO_CREDENTIALS_USED')
        self.assertFalse(receipt['credentials_used'])

    def test_betfred_complete_nine_fractional_parser(self):
        text = 'Half-Time/Full-Time\n' + '\n'.join(
            f'{first}/{second} 8/1' for first in ('Home', 'Draw', 'Away') for second in ('Home', 'Draw', 'Away'))
        self.assertEqual(capture.parse_betfred(text, 'Home', 'Away'), dict.fromkeys(LABELS, '8/1'))
        with self.assertRaisesRegex(ValueError, 'NINE_QUOTES_INCOMPLETE'):
            capture.parse_betfred(text.replace('Away/Away 8/1', ''), 'Home', 'Away')
        with self.assertRaisesRegex(ValueError, 'EXACT_HTFT_MARKET_NOT_FOUND'):
            capture.parse_betfred('Half-Time Result\nHome 8/1', 'Home', 'Away')

    def test_explicit_capture_import_retains_receipt_and_no_guess_mapping(self):
        text = 'Half-Time/Full-Time\n' + '\n'.join(
            f'{first}/{second} 8/1' for first in ('Home', 'Draw', 'Away') for second in ('Home', 'Draw', 'Away'))
        receipt = dict(status='captured', raw_text=text, raw_response_sha256=hashlib.sha256(text.encode()).hexdigest(),
                       source_url='https://www.betfred.com/sports/football/event/1', fetched_at='2026-09-07T06:55:00Z')
        mapping = dict(official_match_id='1', home='H', away='A', event_home='Home', event_away='Away',
            market_id='1:HTFT', kickoff='2026-09-07T20:00:00+08:00', competition='Synthetic',
            rules_source_url='https://example.test/rules', identity_evidence='synthetic explicit fixture',
            identity_verified=True, rules_confirmed=True)
        ref = capture.capture_reference(receipt, mapping)
        self.assertEqual(ref['content_sha256'], receipt['raw_response_sha256'])
        self.assertIsNone(ref['first_seen_at'])
        broken = dict(receipt, raw_text=text + 'x')
        with self.assertRaisesRegex(ValueError, 'PUBLIC_CAPTURE_HASH_MISMATCH'):
            capture.capture_reference(broken, mapping)

    def test_polymarket_yes_token_and_exact_event_not_page_percentage(self):
        market = dict(id='123', question='Half-Time/Full-Time: draw then home win?',
                      outcomes='["Yes", "No"]', clobTokenIds='["456", "789"]', active=True, closed=False)
        book = dict(asset_id='456', bids=[dict(price='.24', size='5')], asks=[dict(price='.26', size='6')])
        mapping = dict(market_type='half_time_full_time', rules_confirmed=True,
                       verified_question=market['question'], joint_outcome=LABELS[3])
        self.assertEqual(capture.polymarket_binary_reference(market, book, mapping)['quotes'][LABELS[3]]['bid'], '.24')
        with self.assertRaisesRegex(ValueError, 'BINARY_YES_TOKEN_UNVERIFIED'):
            capture.polymarket_binary_reference(market, dict(book, asset_id='789'), mapping)
        marginal = dict(market, question='Half-Time Result: draw?')
        with self.assertRaisesRegex(ValueError, 'JOINT_EVENT_REQUIRED'):
            capture.polymarket_binary_reference(marginal, book, dict(mapping, verified_question=marginal['question']))

    def test_polymarket_public_pipeline_retains_both_responses(self):
        def receipt(payload):
            text = json.dumps(payload)
            return dict(status='captured', raw_text=text, raw_response_sha256=hashlib.sha256(text.encode()).hexdigest(),
                        source_url='https://gamma-api.polymarket.com/markets/123',
                        fetched_at='2026-09-07T06:55:00Z', first_seen_at='2026-09-07T06:55:00Z',
                        known_at='2026-09-07T06:55:00Z')
        market = dict(id='123', question='Half-Time/Full-Time: draw then home win?',
                      outcomes=['Yes', 'No'], clobTokenIds=['456', '789'], active=True, closed=False)
        book = dict(asset_id='456', bids=[dict(price='.24', size='5')], asks=[dict(price='.26', size='6')])
        mapping = dict(market_id='123', market_type='half_time_full_time', rules_confirmed=True,
                       verified_question=market['question'], joint_outcome=LABELS[3])
        with mock.patch.object(capture, 'capture_public', side_effect=[receipt(market), receipt(book)]) as get:
            result = capture.capture_polymarket_binary(mapping)
        self.assertEqual(result['status'], 'captured_exact_joint_reference')
        self.assertEqual(len(result['receipts']), 2)
        self.assertIn('/book?token_id=456', get.call_args_list[1].args[0])
        self.assertIsNone(result['reference']['quote_updated_at'])


class HTFTFrozenCasesTests(unittest.TestCase):
    A = local.ROOT / 'reports/local_sporttery/20260909_205433_330596_mentor'
    B = local.ROOT / 'reports/local_sporttery/20260909_213353_083166_mentor'

    def test_real_frozen_cases_reference_not_synthetic_forecasts(self):
        if not self.A.exists() or not self.B.exists():
            self.skipTest('Original immutable case bundles are not installed in this checkout')
        auxiliary = next(p for p in self.A.glob('evidence_*.json') if local.load_json(p).get('half_full_market'))
        original = local.load_json(auxiliary)
        imported = capture.import_legacy_auxiliary(original, local.load_json(self.A / 'snapshot.json'))
        ref = imported['matches'][0]['references'][0]
        self.assertEqual(ref['official_match_id'], '2041369')
        self.assertIsNone(ref['first_seen_at'])
        self.assertIsNone(ref['content_sha256'])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'import.json'
            local.write_json(path, imported)
            for case, price in [(self.A, 'audit_official_sp'), (self.B, 'captured_ticket_sp')]:
                folder = root / case.name
                folder.mkdir()
                args = SimpleNamespace(run_dir=str(case), disable_reference=False, price_basis=price,
                    source_artifact=[str(auxiliary)] if case == self.A else [],
                    external_evidence=str(path) if case == self.A else None)
                output = replay_directory(args, folder)
                self.assertTrue(output['legacy_review_exact_replay'])
                self.assertFalse(output['actual_ledger_written'])
                refs = output['rows'][0]['calculations']
                own = next(r for r in refs if r['probability_scope'] == 'sporttery_self_reference')
                ext = next(r for r in refs if r['probability_scope'] == 'external_market_reference')
                self.assertEqual(own['calculation_status'], 'completed')
                if case == self.A:
                    self.assertEqual(ext['calculation_status'], 'completed')
                    odds = [3.3, 15, 51, 5, 3.6, 8, 34, 15, 6.5]
                    expected = (1 / 3.6 + 1 / 5) / sum(1 / sp for sp in odds)
                    self.assertAlmostEqual(ext['coverage_probability'], expected, places=12)
                    self.assertIsNone(ext['metrics'])
                    self.assertEqual(ext['scenario_metrics']['cost_cents'], 400)
                else:
                    self.assertEqual(own['metrics']['cost_cents'], 6400)
                    self.assertEqual(len(own['cash_ticket']['components']), 4)
                    self.assertEqual(own['cash_ticket']['multiplier'], 8)
                    self.assertEqual(len(ext['missing_inputs']), 2)
        self.assertEqual(original, local.load_json(auxiliary))


if __name__ == '__main__':
    unittest.main()
