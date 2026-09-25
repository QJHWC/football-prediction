#!/usr/bin/env python3
"""Explicit, isolated public HT/FT capture/import/replay. No account credentials."""

import argparse
import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import sporttery_local as local
from sporttery_htft import LABELS, normalise_market

MAX_BYTES = 5 * 1024 * 1024
AUTH_HOSTS = {'api.predict.fun', 'api.betfair.com', 'identitysso.betfair.com'}
ROUTES = {
    'www.betfred.com': (r'/sports/football/event/\d+/?', r'/help/bet-rules/football/?'),
    'www.betfair.com': (r'/exchange/plus/football/market/[\d.]+',),
    'www.binance.com': (r'/en/prediction/sports/soccer/all/events/?',),
    'gamma-api.polymarket.com': (r'/public-search', r'/events', r'/markets', r'/markets/\d+'),
    'clob.polymarket.com': (r'/book',),
}


def check_public_url(url):
    parsed = urlsplit(url)
    if parsed.hostname in AUTH_HOSTS:
        raise ValueError('AUTH_REQUIRED_NO_CREDENTIALS_USED')
    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError('PUBLIC_URL_NOT_ALLOWED')
    if not any(re.fullmatch(pattern, parsed.path) for pattern in ROUTES.get(parsed.hostname, ())):
        raise ValueError('PUBLIC_ENDPOINT_NOT_ALLOWED')
    allowed = {'q', 'limit', 'limit_per_type', 'offset', 'slug', 'closed', 'active', 'token_id', 'id'}
    if set(parse_qs(parsed.query, keep_blank_values=True)) - allowed or parsed.fragment:
        raise ValueError('PUBLIC_QUERY_NOT_ALLOWED')
    return url


class PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def capture_public(url):
    started = datetime.now(timezone.utc).isoformat()
    receipt = dict(source_url=url, requested_at=started, transport='anonymous_GET_explicit_no_proxy',
                   credentials_used=False, status='blocked', quote_updated_at=None)
    try:
        check_public_url(url)
        opener = build_opener(ProxyHandler({}), PublicRedirects())
        request = Request(url, headers={'User-Agent': 'SportteryLocalReference/1.0', 'Accept': 'application/json,text/html'})
        with opener.open(request, timeout=15) as response:
            content = response.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError('PUBLIC_RESPONSE_TOO_LARGE')
            now = datetime.now(timezone.utc).isoformat()
            receipt.update(status='captured', http_status=response.status,
                           fetched_at=now, first_seen_at=now, known_at=now,
                           raw_response_sha256=hashlib.sha256(content).hexdigest(),
                           raw_text=content.decode('utf-8'), response_url=response.geturl())
    except HTTPError as exc:
        receipt.update(http_status=exc.code, reason_code='ACCESS_BLOCKED' if exc.code in (401, 403) else 'HTTP_ERROR')
    except (ValueError, URLError, TimeoutError, UnicodeError, OSError) as exc:
        receipt['reason_code'] = str(exc)
    receipt['attempt_finished_at'] = datetime.now(timezone.utc).isoformat()
    return receipt


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, value):
        if not self.hidden and value.strip():
            self.parts.append(value.strip())


def parse_betfred(text, home, away):
    parser = VisibleText()
    parser.feed(text)
    visible = '\n'.join(parser.parts) if '<' in text else text
    marker = re.search(r'Half[ -]Time\s*/\s*Full[ -]Time', visible, re.I)
    if marker is None:
        raise ValueError('EXACT_HTFT_MARKET_NOT_FOUND')
    section = visible[marker.end():]
    # Literal participant names are provided by an independently checked mapping.
    names = (home, 'Draw', away)
    odds = {}
    for i, first in enumerate(names):
        for j, second in enumerate(names):
            pattern = re.escape(first) + r'\s*/\s*' + re.escape(second) + r'\s+(\d+\s*/\s*\d+)\b'
            matches = re.findall(pattern, section)
            if len(matches) != 1:
                raise ValueError('NINE_QUOTES_INCOMPLETE_OR_AMBIGUOUS')
            odds[LABELS[i * 3 + j]] = matches[0].replace(' ', '')
    normalise_market(dict(quote_type='fractional_nine', quotes=odds))
    return odds


def capture_reference(receipt, mapping):
    """Mapping is explicit, not inferred from home/away order in search results."""
    if receipt.get('status') != 'captured' or receipt.get('raw_text') is None:
        raise ValueError('PUBLIC_CAPTURE_MISSING')
    text = receipt['raw_text']
    if hashlib.sha256(text.encode()).hexdigest() != receipt.get('raw_response_sha256'):
        raise ValueError('PUBLIC_CAPTURE_HASH_MISMATCH')
    for key in ('official_match_id', 'home', 'away', 'event_home', 'event_away', 'market_id',
                'kickoff', 'competition', 'rules_source_url', 'identity_evidence'):
        if not mapping.get(key):
            raise ValueError('CAPTURE_MAPPING_INCOMPLETE')
    if mapping.get('identity_verified') is not True or mapping.get('rules_confirmed') is not True:
        raise ValueError('CAPTURE_MAPPING_UNCONFIRMED')
    check_public_url(receipt['source_url'])
    if urlsplit(receipt['source_url']).hostname != 'www.betfred.com':
        raise ValueError('CAPTURE_PARSER_UNSUPPORTED')
    quotes = parse_betfred(text, mapping['event_home'], mapping['event_away'])
    return {**copy.deepcopy(mapping), 'kind': 'htft_market', 'provider': 'Betfred', 'source': 'Betfred HT/FT',
            'source_url': receipt['source_url'], 'quote_type': 'fractional_nine', 'quotes': quotes,
            'market_type': 'half_time_full_time', 'settlement_scope': 'regulation_90', 'uses_sporttery': False,
            'lineage': 'Betfred', 'upstream_id': 'Betfred', 'upstream_verified': False,
            'content_sha256': receipt['raw_response_sha256'], 'source_http_bodies_saved': True,
            'observed_at': receipt['fetched_at'],
            **{k: receipt.get(k) for k in ('fetched_at', 'first_seen_at', 'known_at', 'quote_updated_at')}}


def import_legacy_auxiliary(artifact, snapshot):
    """Import the explicitly named old numeric transcript without inventing timestamps."""
    value = artifact.get('half_full_market')
    if not isinstance(value, dict) or not value.get('source_url') or not value.get('recorded_at'):
        raise ValueError('LEGACY_HTFT_ARTIFACT_MISSING')
    mid = value['match_id']
    raw = local.snapshot_matches(snapshot).get(mid, {}).get('raw')
    if not raw or not raw.get('matchId'):
        raise ValueError('MATCH_IDENTITY_UNVERIFIED')
    parent = [r for r in artifact.get('references', []) if r.get('match_id') == mid and r.get('url') == value['source_url']]
    if len(parent) != 1 or parent[0].get('provider') != 'Betfred':
        raise ValueError('LEGACY_PARENT_REFERENCE_UNVERIFIED')
    normalise_market(dict(quote_type='decimal_nine', quotes=value['odds']))
    home = raw.get('homeTeamAbbName') or raw.get('homeTeamAllName')
    away = raw.get('awayTeamAbbName') or raw.get('awayTeamAllName')
    ref = dict(kind='htft_market', source='Betfred frozen HT/FT numeric transcript', provider='Betfred',
               source_url=value['source_url'], lineage='Betfred', upstream_id='Betfred', upstream_verified=False,
               official_match_id=str(raw['matchId']), home=home, away=away,
               market_id=value['source_url'].rstrip('/').split('/')[-1] + ':HTFT',
               market_type='half_time_full_time', settlement_scope='regulation_90', uses_sporttery=False,
               identity_verified=True, rules_confirmed=True,
               identity_evidence='same-match parent and official frozen snapshot; not independently authenticated',
               rule_evidence='transcribed HT/FT; conditional normal 90-minute comparison, not historical rule certification',
               observed_at=value['recorded_at'], fetched_at=None, first_seen_at=None, known_at=None,
               quote_updated_at=None, content_sha256=None, source_http_bodies_saved=False,
               legacy_transcription_sha256=local.digest(artifact),
               quote_type='decimal_nine', quotes=copy.deepcopy(value['odds']),
               evidence_grade='limited_reconstruction', purchase_eligible=False)
    return dict(schema_version='sporttery-htft-import/v1', business_date=snapshot['business_date'],
                matches=[dict(match_id=mid, home=home, away=away, references=[ref])],
                interpretation='new calculation of an old transcript, not a past issued forecast')


def discover_polymarket(query):
    receipt = capture_public('https://gamma-api.polymarket.com/public-search?' + urlencode({'q': query, 'limit_per_type': 20}))
    result = dict(query=query, receipt=receipt, candidates=[], status=receipt['status'])
    if receipt['status'] == 'captured':
        payload = json.loads(receipt['raw_text'])
        for event in payload.get('events', []):
            for market in event.get('markets', []):
                question = str(market.get('question', ''))
                exact = bool(re.search(r'half.?time\s*[/ -]\s*full.?time', question, re.I))
                result['candidates'].append(dict(event_id=event.get('id'), market_id=market.get('id'),
                    question=question, status='joint_candidate_needs_rule_and_identity_check' if exact else 'not_verified_htft',
                    metadata=market))
    return result


def polymarket_binary_reference(market, book, mapping):
    """Only an explicitly matched YES contract for a complete HT/FT event."""
    if mapping.get('market_type') != 'half_time_full_time' or mapping.get('rules_confirmed') is not True:
        raise ValueError('JOINT_EVENT_REQUIRED')
    if mapping.get('verified_question') != market.get('question') or not re.search(
            r'half.?time.*full.?time|half.?time.*and.*full.?time', market.get('question', ''), re.I):
        raise ValueError('JOINT_EVENT_REQUIRED')
    if mapping.get('joint_outcome') not in LABELS:
        raise ValueError('HTFT_LABELS_INVALID')
    values = lambda v: json.loads(v) if isinstance(v, str) else v
    outcomes, tokens = values(market.get('outcomes')), values(market.get('clobTokenIds'))
    if not isinstance(outcomes, list) or not isinstance(tokens, list) or len(tokens) != len(outcomes) or outcomes.count('Yes') != 1:
        raise ValueError('BINARY_YES_TOKEN_UNVERIFIED')
    if str(tokens[outcomes.index('Yes')]) != str(book.get('asset_id')):
        raise ValueError('BINARY_YES_TOKEN_UNVERIFIED')
    if market.get('closed') is not False or market.get('active') is not True:
        raise ValueError('MARKET_NOT_ACTIVE')
    bids, asks = book.get('bids', []), book.get('asks', [])
    if not bids or not asks:
        raise ValueError('QUOTE_TWO_SIDED_MISSING')
    bid = max(bids, key=lambda r: float(r['price']))
    ask = min(asks, key=lambda r: float(r['price']))
    quote = {**mapping, 'kind': 'htft_market', 'provider': 'Polymarket', 'source': 'Polymarket public CLOB',
             'market_id': str(market['id']), 'upstream_id': 'Polymarket', 'upstream_verified': False,
             'lineage': 'Polymarket', 'uses_sporttery': False, 'active': True, 'quote_type': 'binary_bid_ask',
             'quotes': {mapping['joint_outcome']: dict(bid=bid['price'], ask=ask['price'],
                       bid_size=bid['size'], ask_size=ask['size'])}}
    normalise_market(quote)
    return quote


def evidence_document(refs, snapshot, mid):
    match = local.snapshot_matches(snapshot).get(mid, {}).get('raw')
    if not match or any(str(r['official_match_id']) != str(match['matchId']) for r in refs):
        raise ValueError('MATCH_IDENTITY_UNVERIFIED')
    home = match.get('homeTeamAbbName') or match.get('homeTeamAllName')
    away = match.get('awayTeamAbbName') or match.get('awayTeamAllName')
    if any((r.get('home'), r.get('away')) != (home, away) for r in refs):
        raise ValueError('ORIENTATION_UNCONFIRMED')
    return dict(schema_version='sporttery-htft-import/v1', business_date=snapshot['business_date'],
                matches=[dict(match_id=mid, home=home, away=away, references=refs)])


def capture_polymarket_binary(mapping):
    """GET metadata and YES order book only; every attempted response is retained."""
    receipts = []
    result = dict(status='blocked', receipts=receipts)
    try:
        market_id = str(mapping['market_id'])
        if not market_id.isdecimal():
            raise ValueError('MARKET_IDENTITY_UNVERIFIED')
        meta = capture_public('https://gamma-api.polymarket.com/markets/' + market_id)
        receipts.append(meta)
        if meta['status'] != 'captured':
            raise ValueError(meta.get('reason_code', 'PUBLIC_CAPTURE_MISSING'))
        market = json.loads(meta['raw_text'])
        if str(market.get('id')) != market_id:
            raise ValueError('MARKET_IDENTITY_UNVERIFIED')
        values = lambda v: json.loads(v) if isinstance(v, str) else v
        outcomes, tokens = values(market['outcomes']), values(market['clobTokenIds'])
        if outcomes.count('Yes') != 1 or len(outcomes) != len(tokens):
            raise ValueError('BINARY_YES_TOKEN_UNVERIFIED')
        token = str(tokens[outcomes.index('Yes')])
        if not token.isdecimal():
            raise ValueError('BINARY_YES_TOKEN_UNVERIFIED')
        book_receipt = capture_public('https://clob.polymarket.com/book?' + urlencode({'token_id': token}))
        receipts.append(book_receipt)
        if book_receipt['status'] != 'captured':
            raise ValueError(book_receipt.get('reason_code', 'PUBLIC_CAPTURE_MISSING'))
        book = json.loads(book_receipt['raw_text'])
        ref = polymarket_binary_reference(market, book, mapping)
        ref.update(source_url=meta['source_url'], content_sha256=local.digest(receipts),
                   source_http_bodies_saved=True, receipt_hashes=[r['raw_response_sha256'] for r in receipts],
                   observed_at=book_receipt['fetched_at'], fetched_at=book_receipt['fetched_at'],
                   first_seen_at=book_receipt['first_seen_at'], known_at=book_receipt['known_at'],
                   metadata_fetched_at=meta['fetched_at'], quote_updated_at=None)
        # A book timestamp is kept separately; its meaning is not guessed to be a trade time.
        ref['book_timestamp_raw'] = book.get('timestamp')
        ref['quotes'][mapping['joint_outcome']]['fetched_at'] = book_receipt['fetched_at']
        result.update(status='captured_exact_joint_reference', reference=ref)
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        result['reason_code'] = str(exc)
    return result


def new_folder(root, suffix):
    from sporttery_evidence import reject_sensitive_path
    root = Path(root).resolve()
    reject_sensitive_path(root)
    protected = [local.ROOT / 'reports/local_sporttery', local.ROOT / 'skills/jc-football-ev/data/local_sporttery']
    if any(root.is_relative_to(p) for p in protected):
        raise ValueError('use a new engineering directory, not business history')
    folder = root / (datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f') + '_' + suffix)
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    capture = sub.add_parser('capture')
    capture.add_argument('--url', required=True)
    discover = sub.add_parser('discover')
    discover.add_argument('--query', required=True)
    legacy = sub.add_parser('import-legacy')
    legacy.add_argument('--artifact', required=True)
    legacy.add_argument('--snapshot', required=True)
    imported = sub.add_parser('import-capture')
    imported.add_argument('--receipt', required=True)
    imported.add_argument('--mapping', required=True)
    imported.add_argument('--snapshot', required=True)
    imported.add_argument('--match-id', required=True)
    binary = sub.add_parser('capture-binary')
    binary.add_argument('--mapping', required=True)
    binary.add_argument('--snapshot', required=True)
    binary.add_argument('--match-id', required=True)
    fit = sub.add_parser('fit-half')
    fit.add_argument('--input', required=True)
    fit.add_argument('--cutoff', required=True)
    fit.add_argument('--competition', required=True)
    replay = sub.add_parser('replay')
    replay.add_argument('--run-dir', required=True)
    replay.add_argument('--external-evidence')
    replay.add_argument('--source-artifact', action='append', default=[])
    replay.add_argument('--price-basis', choices=('audit_official_sp', 'captured_ticket_sp'), default='audit_official_sp')
    replay.add_argument('--disable-reference', action='store_true')
    for p in (capture, discover, legacy, imported, binary, fit, replay):
        p.add_argument('--out-dir', required=True)
    args = parser.parse_args(argv)
    folder = new_folder(args.out_dir, args.command)
    if args.command == 'capture':
        result = capture_public(args.url)
    elif args.command == 'discover':
        result = discover_polymarket(args.query)
    elif args.command == 'import-legacy':
        result = import_legacy_auxiliary(local.load_json(args.artifact), local.load_json(args.snapshot))
    elif args.command == 'import-capture':
        receipt, mapping = local.load_json(args.receipt), local.load_json(args.mapping)
        local.write_json(folder / 'capture.json', receipt)
        local.write_json(folder / 'mapping.json', mapping)
        try:
            ref = capture_reference(receipt, mapping)
            result = evidence_document([ref], local.load_json(args.snapshot), args.match_id)
        except (ValueError, KeyError, TypeError) as exc:
            result = dict(status='blocked', reason_code=str(exc))
    elif args.command == 'capture-binary':
        mapping = local.load_json(args.mapping)
        local.write_json(folder / 'mapping.json', mapping)
        result = capture_polymarket_binary(mapping)
        if result['status'] != 'blocked':
            try:
                result.update(evidence_document([result['reference']], local.load_json(args.snapshot), args.match_id))
            except (ValueError, KeyError, TypeError) as exc:
                result.update(status='blocked', reason_code=str(exc))
    elif args.command == 'fit-half':
        from sporttery_htft_data import fit_parameters
        result = fit_parameters(local.load_json(args.input)['records'], args.cutoff, args.competition)
    else:
        from sporttery_htft_replay import replay_directory
        result = replay_directory(args, folder)
    local.write_json(folder / 'result.json', result)
    print(folder)
    return 2 if result.get('status') == 'blocked' else 0


if __name__ == '__main__':
    raise SystemExit(main())
