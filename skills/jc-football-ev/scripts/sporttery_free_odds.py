#!/usr/bin/env python3
"""API-Football read-only adapter. Explicit free-account key; no legacy config."""

import argparse
import copy
import getpass
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, parse_qs
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import sporttery_local as local
from sporttery_htft import normalise_market
from sporttery_htft_io import MAX_BYTES, evidence_document, new_folder

BASE = 'https://v3.football.api-sports.io'
MARKETS = {'ht/ft double', 'half time/full time', 'half time / full time', 'ht/ft'}
PATHS = {'bets': '/odds/bets', 'fixtures': '/fixtures', 'odds': '/odds',
         'injuries': '/injuries', 'lineups': '/fixtures/lineups'}


def key_path():
    return Path.home() / '.config' / 'sporttery-reference' / 'api-football.key'


def saved_key(path=None):
    path = Path(path) if path is not None else key_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('SAVED_KEY_PERMISSIONS_UNSAFE')
        key = stream.read(257).strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,256}', key):
        raise ValueError('SAVED_KEY_INVALID')
    return key


def save_key(key, path=None):
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,256}', key):
        raise ValueError('API_KEY_INVALID')
    path = Path(path) if path is not None else key_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = path.parent.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
            or directory.st_mode & 0o077):
        raise ValueError('KEY_DIRECTORY_PERMISSIONS_UNSAFE')
    # Refuse replacement: rotating a saved key requires explicitly removing it first.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(key)
        stream.flush()
        os.fsync(stream.fileno())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('REDIRECT_REFUSED')


def endpoint(kind, fixture=None, date=None, page=1):
    if kind not in PATHS or type(page) is not int or page < 1:
        raise ValueError('READ_ONLY_ENDPOINT_INVALID')
    query = {}
    if kind == 'fixtures':
        if fixture is not None:
            query['id'] = positive_id(fixture)
        elif date and re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            datetime.strptime(date, '%Y-%m-%d')
            query.update(date=date, timezone='UTC')
        else:
            raise ValueError('FIXTURE_OR_UTC_DATE_REQUIRED')
    if kind == 'odds':
        query.update(fixture=positive_id(fixture), page=page)
    if kind in ('injuries', 'lineups'):
        # Read-only lineup/injury lookups accept a fixture id and nothing else.
        if fixture is None:
            raise ValueError('FIXTURE_ID_REQUIRED')
        if date is not None or page != 1:
            raise ValueError('UNSUPPORTED_QUERY_PARAMETER')
        query.update(fixture=positive_id(fixture))
    return BASE + PATHS[kind] + ('?' + urlencode(query) if query else '')


def positive_id(value):
    if isinstance(value, bool) or not str(value).isdecimal() or int(value) <= 0:
        raise ValueError('POSITIVE_FIXTURE_ID_REQUIRED')
    return int(value)


def proxy_handler(proxy):
    if proxy is None:
        return ProxyHandler({})
    p = urlsplit(proxy)
    if (p.scheme != 'http' or p.hostname not in ('127.0.0.1', 'localhost', '::1')
            or p.username or p.password or not p.port or p.path not in ('', '/') or p.query or p.fragment):
        raise ValueError('EXPLICIT_LOOPBACK_HTTP_PROXY_REQUIRED')
    return ProxyHandler({'https': proxy})


def capture(kind, key, fixture=None, date=None, page=1, proxy=None):
    url = endpoint(kind, fixture, date, page)
    receipt = dict(provider='API-Football', source_url=url, status='blocked',
                   requested_at=datetime.now(timezone.utc).isoformat(),
                   transport='explicit_loopback_proxy' if proxy else 'explicit_direct',
                   purchase_eligible=False)
    if not key or not re.fullmatch(r'[A-Za-z0-9_-]{8,256}', key):
        return {**receipt, 'reason_code': 'FREE_API_KEY_REQUIRED'}
    try:
        opener = build_opener(proxy_handler(proxy), NoRedirect())
        request = Request(url, headers={'x-apisports-key': key, 'Accept': 'application/json'})
        with opener.open(request, timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError('RESPONSE_TOO_LARGE')
            text = body.decode('utf-8')
            # Never persist a server response that echoes the authorization key.
            if key in text:
                raise ValueError('RESPONSE_CONTAINS_SECRET')
            data = json.loads(text)
            now = datetime.now(timezone.utc).isoformat()
            receipt.update(raw_text=text, raw_response_sha256=hashlib.sha256(body).hexdigest(),
                           fetched_at=now, first_seen_at=now, known_at=now,
                           http_status=response.status,
                           quota_remaining=response.headers.get('x-ratelimit-requests-remaining'))
            if data.get('errors'):
                receipt['reason_code'] = 'PROVIDER_ERROR_CHECK_FREE_SEASON_OR_QUOTA'
            else:
                receipt.update(status='captured', paging=data.get('paging'),
                               results=data.get('results'))
    except HTTPError as exc:
        receipt.update(http_status=exc.code, reason_code='RATE_LIMITED' if exc.code == 429 else 'HTTP_ERROR')
    except (ValueError, URLError, TimeoutError, UnicodeError, OSError, TypeError) as exc:
        # Exception strings can contain headers or query data; keep only safe codes.
        safe = {'RESPONSE_TOO_LARGE', 'RESPONSE_CONTAINS_SECRET', 'REDIRECT_REFUSED',
                'EXPLICIT_LOOPBACK_HTTP_PROXY_REQUIRED'}
        receipt['reason_code'] = str(exc) if str(exc) in safe else 'NETWORK_OR_RESPONSE_ERROR'
    return receipt


def unpack(receipt, path):
    if receipt.get('status') != 'captured':
        raise ValueError('CAPTURE_NOT_SUCCESSFUL')
    url = urlsplit(receipt['source_url'])
    if url.scheme != 'https' or url.netloc != urlsplit(BASE).netloc or url.path != path:
        raise ValueError('CAPTURE_ENDPOINT_MISMATCH')
    text = receipt['raw_text']
    if hashlib.sha256(text.encode()).hexdigest() != receipt.get('raw_response_sha256'):
        raise ValueError('CAPTURE_HASH_MISMATCH')
    data = json.loads(text)
    if data.get('errors') or not isinstance(data.get('response'), list):
        raise ValueError('PROVIDER_RESPONSE_INVALID')
    paging = data.get('paging', {})
    if paging.get('total', 1) != 1 or paging.get('current', 1) != 1:
        raise ValueError('PAGINATION_INCOMPLETE_IMPORT_NOT_SUPPORTED')
    for field in ('fetched_at', 'first_seen_at', 'known_at'):
        local.timestamp(receipt[field])
    return data['response']


def label(value):
    parts = re.split(r'\s*/\s*', str(value).strip().lower())
    names = {'home': '胜', 'draw': '平', 'away': '负', '1': '胜', 'x': '平', '2': '负'}
    if len(parts) != 2 or any(p not in names for p in parts):
        raise ValueError('HTFT_OUTCOME_LABEL_UNVERIFIED')
    return ''.join(names[p] for p in parts)


def references(catalog, fixtures, odds, mapping):
    """Require exact mapped identity and full nine per book, never infer aliases."""
    for k in ('official_match_id', 'home', 'away', 'event_home', 'event_away',
              'kickoff', 'competition', 'provider_competition', 'rules_source_url', 'identity_evidence'):
        if not mapping.get(k):
            raise ValueError('MAPPING_INCOMPLETE')
    if mapping.get('identity_verified') is not True or mapping.get('rules_confirmed') is not True:
        raise ValueError('MAPPING_UNCONFIRMED')
    fid = positive_id(mapping['fixture_id'])
    markets = {str(row['id']) for row in unpack(catalog, '/odds/bets')
               if str(row.get('name', '')).strip().lower() in MARKETS}
    if not markets:
        raise ValueError('EXACT_HTFT_NOT_IN_CATALOG')
    rows = [r for r in unpack(fixtures, '/fixtures') if r['fixture']['id'] == fid]
    if len(rows) != 1:
        raise ValueError('FIXTURE_IDENTITY_MISSING_OR_DUPLICATE')
    event = rows[0]
    if (event['teams']['home']['name'], event['teams']['away']['name']) != (mapping['event_home'], mapping['event_away']):
        raise ValueError('ORIENTATION_MISMATCH')
    if event['league']['name'] != mapping['provider_competition']:
        raise ValueError('COMPETITION_MISMATCH')
    kickoff = local.timestamp(event['fixture']['date'])
    if kickoff != local.timestamp(mapping['kickoff']) or event['fixture']['status']['short'] != 'NS':
        raise ValueError('FIXTURE_NOT_MATCHED_PREMATCH')
    if any(local.timestamp(r['fetched_at']) >= kickoff for r in (catalog, fixtures, odds)):
        raise ValueError('CAPTURE_AFTER_KICKOFF')
    query = parse_qs(urlsplit(odds['source_url']).query)
    if query.get('fixture') != [str(fid)]:
        raise ValueError('ODDS_QUERY_IDENTITY_MISMATCH')
    output, seen = [], set()
    for row in unpack(odds, '/odds'):
        if row['fixture']['id'] != fid:
            raise ValueError('ODDS_FIXTURE_MISMATCH')
        if local.timestamp(row['fixture']['date']) != kickoff:
            raise ValueError('ODDS_KICKOFF_MISMATCH')
        updated = row.get('update')
        if updated and local.timestamp(updated) > local.timestamp(odds['fetched_at']):
            raise ValueError('QUOTE_TIME_CONTRADICTION')
        for book in row.get('bookmakers', []):
            for bet in book.get('bets', []):
                if str(bet['id']) not in markets:
                    continue
                if str(bet.get('name', '')).strip().lower() not in MARKETS:
                    raise ValueError('BET_CATALOG_MISMATCH')
                quotes = {}
                for value in bet['values']:
                    name = label(value['value'])
                    if name in quotes:
                        raise ValueError('DUPLICATE_OUTCOME')
                    quotes[name] = value['odd']
                normalise_market(dict(quote_type='decimal_nine', quotes=quotes))
                identity = (str(book['id']), str(bet['id']))
                if identity in seen:
                    raise ValueError('DUPLICATE_BOOK_MARKET')
                seen.add(identity)
                output.append({**copy.deepcopy(mapping), 'kind': 'htft_market',
                    'provider': 'API-Football', 'source': 'API-Football / ' + book['name'],
                    'source_url': odds['source_url'], 'market_id': ':'.join((str(fid), *identity)),
                    'market_type': 'half_time_full_time', 'settlement_scope': 'regulation_90',
                    'uses_sporttery': False, 'quote_type': 'decimal_nine', 'quotes': quotes,
                    'lineage': 'api-football:bookmaker:' + str(book['id']),
                    'upstream_id': 'api-football:bookmaker:' + str(book['id']), 'upstream_verified': False,
                    'quote_updated_at': None, 'data_at': updated, 'provider_update_at': updated,
                    'observed_at': odds['fetched_at'], 'fetched_at': odds['fetched_at'],
                    'first_seen_at': odds['first_seen_at'], 'known_at': odds['known_at'],
                    'metadata_fetched_at': fixtures['fetched_at'],
                    'content_sha256': local.digest([catalog, fixtures, odds]),
                    'source_http_bodies_saved': True, 'purchase_eligible': False})
    if not output:
        raise ValueError('HTFT_QUOTES_NOT_FOUND_FOR_FIXTURE')
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('save-key', help='Save this data API key once in a private local file')
    fetch = sub.add_parser('fetch')
    fetch.add_argument('--kind', choices=PATHS, required=True)
    fetch.add_argument('--fixture', type=int)
    fetch.add_argument('--date')
    fetch.add_argument('--page', type=int, default=1)
    fetch.add_argument('--proxy', help='Explicit loopback HTTP proxy; external API only')
    fetch.add_argument('--prompt-key', action='store_true', help='Read key without terminal echo; never saved')
    imp = sub.add_parser('import')
    for name in ('catalog', 'fixtures', 'odds', 'mapping', 'snapshot', 'match-id'):
        imp.add_argument('--' + name, required=True)
    for p in (fetch, imp):
        p.add_argument('--out-dir', required=True)
    args = parser.parse_args(argv)
    if args.command == 'save-key':
        try:
            save_key(getpass.getpass('API-Football key (saved locally, hidden input): ').strip())
        except (ValueError, OSError):
            print('Key not saved: invalid input, unsafe permissions, or existing key file. No key printed.')
            return 2
        print('API-Football key saved privately. Future fetch commands read it automatically.')
        return 0
    folder = new_folder(args.out_dir, 'free_odds_' + args.command)
    if args.command == 'fetch':
        try:
            key = getpass.getpass('API-Football free key (not saved): ') if args.prompt_key else saved_key()
        except (ValueError, OSError):
            local.write_json(folder / 'result.json', dict(status='blocked', reason_code='SAVED_KEY_UNAVAILABLE_OR_UNSAFE'))
            print(folder)
            return 2
        result = capture(args.kind, key, args.fixture, args.date, args.page, args.proxy)
    else:
        inputs = {name: local.load_json(getattr(args, name)) for name in ('catalog', 'fixtures', 'odds', 'mapping')}
        try:
            refs = references(**inputs)
            result = evidence_document(refs, local.load_json(args.snapshot), args.match_id)
            for name, value in inputs.items():
                local.write_json(folder / (name + '.json'), value)
        except (ValueError, KeyError, TypeError) as exc:
            result = dict(status='blocked', reason_code=str(exc), purchase_eligible=False)
    local.write_json(folder / 'result.json', result)
    print(folder)
    return 2 if result.get('status') == 'blocked' else 0


if __name__ == '__main__':
    raise SystemExit(main())
