#!/usr/bin/env python3
"""Read-only injury/lineup context for one API-Football fixture.

This module reports only what the provider published. It never changes a
probability, an EV or a confidence, and it never spends API quota on a match
that already kicked off.
"""

import argparse
import copy
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import sporttery_free_odds as api

CACHE_DIR = Path.home() / '.cache' / 'sporttery-reference' / 'match_context'

STATUS_COMPLETE = 'VERIFIED_COMPLETE'
STATUS_PARTIAL = 'VERIFIED_PARTIAL'
STATUS_NOT_YET = 'NOT_YET_PUBLISHED'
STATUS_UNAVAILABLE = 'UNAVAILABLE'
STATUS_CONFLICTING = 'CONFLICTING'
STATUS_SKIPPED = 'SKIPPED_CLOSED_TODAY'

CONTENT_STATUSES = (STATUS_COMPLETE, STATUS_PARTIAL, STATUS_NOT_YET,
                    STATUS_UNAVAILABLE, STATUS_CONFLICTING)

KINDS = ('injuries', 'lineups')

# Real transport; tests replace this module attribute with a fake.
DEFAULT_CAPTURE = api.capture


def _as_utc(value):
    """Parse an ISO string or datetime; naive input is read as UTC."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if text.endswith(('Z', 'z')):
            text = text[:-1] + '+00:00'
        moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment):
    return _as_utc(moment).isoformat()


def _document_now(document):
    for key in ('collected_at', 'kickoff'):
        value = document.get(key)
        if value:
            try:
                return _as_utc(value)
            except (TypeError, ValueError):
                continue
    return datetime.now(timezone.utc)


def _endpoint_set(endpoints):
    if isinstance(endpoints, str):
        raise ValueError('ENDPOINT_SET_INVALID')
    names = tuple(str(name) for name in endpoints)
    if not names or len(set(names)) != len(names) or any(n not in KINDS for n in names):
        raise ValueError('ENDPOINT_SET_INVALID')
    return names


def _endpoint_map(document):
    out = {}
    for entry in document.get('endpoints') or []:
        if isinstance(entry, dict) and entry.get('name'):
            out[str(entry['name'])] = entry
    return out


def _count(document, name):
    """Rows the provider reported for one endpoint, or None when not asked."""
    entry = _endpoint_map(document).get(name)
    if entry is None:
        return None
    value = entry.get('results')
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _has_starting_sheets(document):
    sides = [s for s in document.get('sides') or [] if isinstance(s, dict)]
    return len(sides) == 2 and all(side.get('startXI') for side in sides)


def _conflict_names(document):
    """Concrete contradictions between the two published endpoints."""
    flags = []
    sides = [s for s in document.get('sides') or [] if isinstance(s, dict)]
    names = [str(side.get('team') or '').strip() for side in sides]
    seen = set()
    for name in names:
        token = name.casefold()
        if name and token in seen:
            flags.append(f'首发同一队重复：{name}')
        seen.add(token)
    starters = {str(player).strip().casefold()
                for side in sides for player in (side.get('startXI') or [])}
    for row in document.get('injuries') or []:
        if 'missing' not in str(row.get('type') or '').casefold():
            continue
        player = str(row.get('player') or '').strip()
        if player and player.casefold() in starters:
            flags.append(f'首发与伤停冲突：{player}')
    injury_teams = {str(row.get('team') or '').strip().casefold()
                    for row in document.get('injuries') or []} - {''}
    lineup_teams = {name.casefold() for name in names if name}
    if injury_teams and lineup_teams and not (injury_teams & lineup_teams):
        flags.append('伤停与首发队伍名称不一致')
    return flags


def _classify(document, now):
    """Apply the documented rules, transport failure first."""
    endpoints = _endpoint_map(document)
    # Rule: any endpoint whose receipt is not captured, whose parsed body has
    # errors, or whose http_status is >= 400 is UNAVAILABLE, and nothing else
    # outranks that.
    for name in KINDS:
        entry = endpoints.get(name)
        if entry is None:
            continue
        http_status = entry.get('http_status')
        if (entry.get('status') != 'captured'
                or entry.get('errors') not in (None, [], {}, '')
                or (isinstance(http_status, int) and http_status >= 400)):
            return STATUS_UNAVAILABLE
    # Rule: CONFLICTING outranks every content verdict.
    if _conflict_names(document):
        return STATUS_CONFLICTING
    injuries = len(document.get('injuries') or [])
    injury_rows = _count(document, 'injuries')
    lineup_rows = _count(document, 'lineups')
    if injury_rows is not None:
        injuries = injury_rows
    if lineup_rows is None:
        lineup_rows = len(document.get('sides') or [])
    both = _count(document, 'injuries') is not None and _count(document, 'lineups') is not None
    # Rule: COMPLETE needs injury rows and two starting sheets with players.
    if both and injuries > 0 and lineup_rows == 2 and _has_starting_sheets(document):
        return STATUS_COMPLETE
    # Rule: injuries published while lineups are not is PARTIAL, never a
    # failure; missing lineups are not evidence of missing injuries.
    if injuries > 0:
        return STATUS_PARTIAL
    if lineup_rows > 0:
        return STATUS_PARTIAL
    # Rule: no rows at all more than 24h before kickoff means not yet published.
    try:
        hours = (_as_utc(document.get('kickoff')) - now).total_seconds() / 3600
    except (TypeError, ValueError):
        hours = 0
    if hours > 24:
        return STATUS_NOT_YET
    # Rule: no rows at all inside 24h is UNAVAILABLE, the free plan has nothing.
    return STATUS_UNAVAILABLE


def classify(document):
    """Content status for a collected document; one of the five real states."""
    if not isinstance(document, dict):
        return STATUS_UNAVAILABLE
    return _classify(document, _document_now(document))


REASONS = {
    STATUS_COMPLETE: None,
    STATUS_PARTIAL: 'LINEUPS_NOT_PUBLISHED',
    STATUS_NOT_YET: 'ROWS_NOT_PUBLISHED_YET',
    STATUS_UNAVAILABLE: 'NO_ROWS_PUBLISHED_NEAR_KICKOFF',
    STATUS_CONFLICTING: 'INJURY_LINEUP_CONFLICT',
    STATUS_SKIPPED: 'MATCH_CLOSED_NO_QUOTA_SPENT',
}


def _injury_summary(injuries):
    counts = {}
    for row in injuries:
        team = str(row.get('team') or '').strip() or '未知球队'
        counts[team] = counts.get(team, 0) + 1
    team, count = sorted(counts.items(), key=lambda item: -item[1])[0]
    types = []
    for row in injuries:
        kind = str(row.get('type') or '').strip()
        if kind and kind not in types:
            types.append(kind)
    detail = '、'.join(types[:2])
    suffix = f'（{detail}）' if detail else ''
    return f'伤停{len(injuries)}条：{team}{count}人{suffix}'


def _risk_flags(document, status):
    flags = _conflict_names(document)
    injuries = [row for row in document.get('injuries') or [] if isinstance(row, dict)]
    if injuries:
        # A plain count is context, not risk, once the sheets are verified.
        if status != STATUS_COMPLETE:
            flags.append(_injury_summary(injuries))
    else:
        flags.append('伤停未返回：未返回伤停不等于无伤停')
    if not _has_starting_sheets(document):
        flags.append('首发未公布')
    return flags


def _finalize(document, now):
    document['status'] = _classify(document, now)
    document['risk_flags'] = _risk_flags(document, document['status'])
    if document.get('reason_code') is None:
        document['reason_code'] = REASONS.get(document['status'])
    return document


def _injury_row(row):
    if not isinstance(row, dict):
        return {'team': '', 'player': '', 'type': '', 'reason': ''}
    team = row.get('team') if isinstance(row.get('team'), dict) else {}
    player = row.get('player') if isinstance(row.get('player'), dict) else {}
    return {'team': str(team.get('name') or '').strip(),
            'player': str(player.get('name') or '').strip(),
            'type': str(player.get('type') or '').strip(),
            'reason': str(player.get('reason') or '').strip()}


def _names(rows):
    names = []
    for row in rows or []:
        player = row.get('player') if isinstance(row, dict) else None
        if isinstance(player, dict):
            name = str(player.get('name') or '').strip()
        else:
            name = str(player or '').strip() if player is not None else ''
        if name:
            names.append(name)
    return names


def _side_row(row):
    if not isinstance(row, dict):
        return None
    team = row.get('team') if isinstance(row.get('team'), dict) else {}
    name = str(team.get('name') or '').strip()
    if not name:
        return None
    return {'team': name,
            'formation': str(row.get('formation') or '').strip() or None,
            'startXI': _names(row.get('startXI')),
            'substitutes': _names(row.get('substitutes'))}


def _match_side(sides, wanted):
    target = str(wanted).strip().casefold()
    for side in sides:
        if side['team'].casefold() == target:
            return copy.deepcopy(side)
    return None


def _capture_receipt(capture, kind, key, fixture_id):
    try:
        receipt = capture(kind, key, fixture=fixture_id)
    except Exception:
        # Exception strings can carry request headers; keep only a safe code.
        return {'status': 'blocked', 'reason_code': 'NETWORK_OR_RESPONSE_ERROR'}
    return receipt if isinstance(receipt, dict) else {'status': 'blocked',
                                                      'reason_code': 'CAPTURE_FAILED'}


def _endpoint_record(name, receipt, body):
    status = str(receipt.get('status') or 'blocked')
    http_status = receipt.get('http_status')
    # A 200 body that carries provider errors is a failure, not a result set.
    if isinstance(body, dict) and body.get('errors') not in (None, [], {}, ''):
        status = 'blocked'
    response = body.get('response') if isinstance(body, dict) else None
    if not isinstance(response, list):
        response = []
    results = receipt.get('results')
    if results is None and isinstance(body, dict):
        results = body.get('results')
    if isinstance(results, bool) or not isinstance(results, int):
        results = len(response)
    return {'name': name,
            'status': status,
            'http_status': http_status if isinstance(http_status, int) else None,
            'results': results,
            'quota_remaining': receipt.get('quota_remaining'),
            'raw_response_sha256': receipt.get('raw_response_sha256'),
            'fetched_at': receipt.get('fetched_at')}


def _parsed_body(receipt):
    text = receipt.get('raw_text')
    if not text:
        return {}
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _cache_path(fixture_id):
    return CACHE_DIR / f'{fixture_id}.json'


def _cache_directory():
    if not CACHE_DIR.exists():
        CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if CACHE_DIR.stat().st_mode & 0o077:
            CACHE_DIR.chmod(0o700)
    except OSError:
        pass
    return CACHE_DIR


def _read_cache(fixture_id, names, now, max_age_hours):
    path = _cache_path(fixture_id)
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or document.get('fixture_id') != fixture_id:
        return None
    stored = tuple(sorted(str(entry.get('name')) for entry in document.get('endpoints') or []
                          if isinstance(entry, dict)))
    if stored != tuple(sorted(names)):
        return None
    try:
        age = (now - _as_utc(document.get('collected_at'))).total_seconds()
    except (TypeError, ValueError):
        return None
    if not 0 <= age <= max_age_hours * 3600:
        return None
    return document


def _write_cache(document):
    directory = _cache_directory()
    path = _cache_path(document['fixture_id'])
    handle, temp_name = tempfile.mkstemp(dir=str(directory), prefix='.tmp-', suffix='.json')
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def _empty_document(fixture_id, kickoff, collected_at):
    return {'fixture_id': fixture_id,
            'kickoff': _iso(kickoff),
            'collected_at': _iso(collected_at),
            'source': 'none',
            'status': STATUS_SKIPPED,
            'api_calls': 0,
            'reason_code': None,
            'endpoints': [],
            'injuries': [],
            'sides': [],
            'home': None,
            'away': None,
            'risk_flags': [],
            'probability_impact': 'none',
            'purchase_eligible': False}


def collect(fixture_id, *, kickoff, now, key, endpoints=('injuries', 'lineups'),
            max_age_hours=6, use_cache=True, capture_fn=None, home=None, away=None):
    """Collect injury/lineup context for one fixture without touching odds."""
    fid = api.positive_id(fixture_id)
    names = _endpoint_set(endpoints)
    kick = _as_utc(kickoff)
    current = _as_utc(now)
    # Rule: a closed match must cost zero API calls.
    if kick <= current:
        document = _empty_document(fid, kick, current)
        document['reason_code'] = 'MATCH_CLOSED_NO_QUOTA_SPENT'
        return document
    if use_cache:
        cached = _read_cache(fid, names, current, max_age_hours)
        if cached is not None:
            document = _finalize(cached, current)
            document['source'] = 'cache'
            document['api_calls'] = 0
            return document
    capture = capture_fn if capture_fn is not None else DEFAULT_CAPTURE
    records, injuries, sides = [], [], []
    calls = 0
    reason = None
    captured_all = True
    for name in names:
        calls += 1
        receipt = _capture_receipt(capture, name, key, fid)
        body = _parsed_body(receipt)
        record = _endpoint_record(name, receipt, body)
        records.append(record)
        if record['status'] != 'captured' or record['http_status'] and record['http_status'] >= 400:
            captured_all = False
            if reason is None:
                reason = receipt.get('reason_code') or 'CAPTURE_NOT_SUCCESSFUL'
        response = body.get('response') if record['status'] == 'captured' else []
        if not isinstance(response, list):
            response = []
        if name == 'injuries':
            injuries.extend(_injury_row(row) for row in response)
        elif name == 'lineups':
            sides.extend(side for side in (_side_row(row) for row in response) if side)
    document = _empty_document(fid, kick, current)
    document.update(source='api-football', api_calls=calls, reason_code=reason,
                    endpoints=records, injuries=injuries, sides=sides)
    if home is not None or away is not None:
        if home is not None:
            document['home'] = _match_side(sides, home)
        if away is not None:
            document['away'] = _match_side(sides, away)
    document = _finalize(document, current)
    if captured_all:
        try:
            _write_cache(document)
        except OSError:
            pass
    return document


def _canonical(document):
    payload = {key: value for key, value in document.items()
               if key not in ('source', 'api_calls')}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False, separators=(',', ':')).encode()).hexdigest()


SUMMARY_STATUS = {
    STATUS_COMPLETE: '完整（伤停与首发均已公布并通过校验）',
    STATUS_PARTIAL: '部分（仅伤停已公布，首发未公布）',
    STATUS_NOT_YET: '尚未公布（距开赛超过24小时，伤停与首发都还没有）',
    STATUS_UNAVAILABLE: '不可用（开赛24小时内仍未取到有效伤停或首发数据）',
    STATUS_CONFLICTING: '冲突（伤停与首发互相矛盾，不可采信）',
}


def to_evidence_context(document):
    """Evidence-schema projection of a collected document."""
    injuries = [row for row in document.get('injuries') or [] if isinstance(row, dict)]
    sides = [side for side in document.get('sides') or [] if isinstance(side, dict)]
    if document.get('status') == STATUS_SKIPPED:
        # A closed match is never collected, so it must never be presented as
        # checked. Without this branch classify() would re-derive a content
        # verdict from empty rows and could claim the背景 was verified.
        return {'provider': 'API-Football', 'upstream_id': None, 'upstream_verified': False,
                'checked_at': document.get('collected_at'), 'sources': [],
                'summary': '该场已停售或已开赛，按额度纪律未做伤停/首发核对。',
                'risk_flags': ['伤停/首发未核对：比赛已停售，未消耗额度'],
                'content_sha256': _canonical(document), 'verified': False}
    status = document.get('status') if document.get('status') in SUMMARY_STATUS else classify(document)
    parts = [f'伤停/首发核对：{SUMMARY_STATUS[status]}。']
    if injuries:
        parts.append(f'伤停{len(injuries)}条；首发{len(sides)}队。')
    else:
        parts.append('未返回伤停不等于无伤停。')
    parts.append('本核对不改变任何概率、期望值或信心度。')
    fixture_id = document.get('fixture_id')
    sources = []
    for entry in document.get('endpoints') or []:
        if isinstance(entry, dict) and entry.get('name') in KINDS:
            sources.append(api.endpoint(entry['name'], fixture=fixture_id))
    return {'provider': 'API-Football',
            'upstream_id': f'api-football:fixture:{fixture_id}',
            'upstream_verified': status == STATUS_COMPLETE,
            'checked_at': document.get('collected_at'),
            'summary': ''.join(parts),
            'sources': sources,
            'risk_flags': list(document.get('risk_flags') or []),
            'content_sha256': _canonical(document),
            'verified': status == STATUS_COMPLETE}


def merge_into_evidence(evidence, documents, *, overwrite=False):
    """Attach collected context to an evidence document, risks only.

    `documents` maps an evidence `match_id` to a document returned by `collect`.
    The merged `context` carries only what the provider published plus its
    `risk_flags`; no probability, EV or confidence field is read or written.
    Existing verified context is kept unless `overwrite` is explicit, so a
    hand-checked background is never silently replaced by an empty one.
    """
    if not isinstance(evidence, dict) or not isinstance(evidence.get('matches'), list):
        raise ValueError('evidence must be an object containing matches array')
    if not isinstance(documents, dict):
        raise ValueError('documents must map match_id to a collected document')
    merged = copy.deepcopy(evidence)
    known = {row.get('match_id') for row in merged['matches'] if isinstance(row, dict)}
    unknown = sorted(set(documents) - known)
    if unknown:
        raise ValueError('context for unknown match_id: ' + ', '.join(unknown))
    for row in merged['matches']:
        document = documents.get(row.get('match_id'))
        if document is None:
            continue
        if row.get('context', {}).get('verified') is True and not overwrite:
            continue
        row['context'] = to_evidence_context(document)
    return merged


def _write_output(path, document):
    path = Path(path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, 'w', encoding='utf-8') as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', type=int, required=True)
    parser.add_argument('--kickoff', required=True, help='ISO 8601 kickoff with timezone')
    parser.add_argument('--home')
    parser.add_argument('--away')
    parser.add_argument('--out')
    parser.add_argument('--no-cache', action='store_true', dest='no_cache')
    parser.add_argument('--now', help='ISO 8601 reference time for tests and replays')
    parser.add_argument('--evidence-in', help='Evidence JSON to copy with this match context merged')
    parser.add_argument('--evidence-out', help='Where to write the merged evidence JSON')
    parser.add_argument('--match-id', help='Evidence match_id for this fixture, e.g. 周五003')
    parser.add_argument('--overwrite-verified', action='store_true', dest='overwrite',
                        help='Replace an already-verified context instead of keeping it')
    args = parser.parse_args(argv)
    if bool(args.evidence_in) != bool(args.evidence_out):
        parser.error('--evidence-in and --evidence-out must be given together')
    if args.evidence_in and not args.match_id:
        parser.error('--match-id is required with --evidence-in')
    now = _as_utc(args.now) if args.now else datetime.now(timezone.utc)
    try:
        key = api.saved_key()
    except (ValueError, OSError):
        key = None
    document = collect(args.fixture, kickoff=args.kickoff, now=now, key=key,
                       use_cache=not args.no_cache, home=args.home, away=args.away)
    out = Path(args.out) if args.out else Path.cwd() / f'{document["fixture_id"]}_context.json'
    _write_output(out, document)
    if args.evidence_in:
        evidence = json.loads(Path(args.evidence_in).read_text(encoding='utf-8'))
        merged = merge_into_evidence(evidence, {args.match_id: document},
                                     overwrite=args.overwrite)
        _write_output(Path(args.evidence_out), merged)
    print(f'fixture {document["fixture_id"]} status {document["status"]} '
          f'api_calls {document["api_calls"]}')
    return 0 if document['status'] not in (STATUS_SKIPPED, STATUS_UNAVAILABLE) else 2


if __name__ == '__main__':
    sys.exit(main())
