"""Versioned, fail-closed local audit over the retained v1 replay functions."""

from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path

import sporttery_local as local
import sporttery_evidence as provenance
from sporttery_names import display_order, series_identity
import sporttery_ranking as ranking
from sporttery_payoffs import prepare_ticket
from sporttery_portfolio import evaluate_portfolio, stress_ticket
from sporttery_probability import audit_market_rows, build_match_model, without_source_group
from sporttery_validation import ranking_stability
from sporttery_htft import POLICY as HTFT_POLICY
from sporttery_htft_review import build_calculations
import sporttery_amounts as amounts

VERSION = 'sporttery-trust-review/v2-shadow'
MESSAGES = {
    'ODDS_STALE': '官方赔率快照过期或时间异常',
    'SALE_STATE_STALE': '销售状态未确认、已停售或已开赛',
    'MATCH_AMBIGUOUS': '比赛身份不明确',
    'ORIENTATION_UNCONFIRMED': '主客或整数让球方向未确认',
    'SELECTION_SEMANTICS_PENDING': '原票术语尚未确认',
    'STAKE_OR_PASS_MISSING': '金额、倍数、分配或过关方式未确认',
    'TICKET_INVALID': '原票结构或单串资格不合法',
    'EVIDENCE_INSUFFICIENT': '来源或当时已知证据不足',
    'CONTEXT_RISK': '比赛背景存在待复核风险',
    'MODEL_UNSUPPORTED': '没有适用的完整概率分布',
    'MODEL_SHADOW_ONLY': '新版概率尚未通过样本外晋升，仅作影子比较',
    'BQC_UNVALIDATED': '半全场联合近似未通过适用范围验证',
    'PROBABILITY_INCOHERENT': '旧概率跨玩法不一致，不用于联合判断',
    'RULE_SCOPE_UNVERIFIED': '金额规则范围尚未覆盖',
    'EV_NOT_POSITIVE': '已计算的整票中心EV不为正',
    'STRESS_NOT_PASSED': '完整分布压力情景未通过',
    'CALCULATION_FAILED': '计算失败，不能解释为负EV',
    'BUDGET_EXCEEDED': '原方案合计金额超出已提供预算',
}


def _fresh(value, now, hours):
    try:
        return local.age_ok(value, now, hours)
    except (ValueError, TypeError):
        return False


def ticket_data_codes(original, checked, note, raw_matches, snapshot, evidence, now):
    """Use typed inputs, never Chinese presentation strings, for eligibility."""
    codes = set()
    if checked.get('invalid'):
        codes.add('TICKET_INVALID')
    if not _fresh(snapshot.get('fetched_at'), now, .5):
        codes.update(('ODDS_STALE', 'SALE_STATE_STALE'))
    if note.get('semantics_confirmed') is not True:
        codes.add('SELECTION_SEMANTICS_PENDING')
    # 2026-12-02 the user confirmed every multi-choice ticket is split evenly
    # (USER_CONFIRMED_EQUAL_STAKE), so a missing allocation flag is no longer a
    # blocker on its own. Pass type, multiplier and cost must still be stated —
    # and a ticket whose stated cost disagrees with its expansion stays blocked.
    if any(original.get(k) is None for k in ('multiplier', 'pass_type')):
        codes.add('STAKE_OR_PASS_MISSING')
    if original.get('shop_cost_yuan') is not None:
        try:
            if local.number(original['shop_cost_yuan'], 'shop cost', 0) != checked.get('cost_yuan'):
                codes.add('STAKE_OR_PASS_MISSING')
        except ValueError:
            codes.add('STAKE_OR_PASS_MISSING')
    refs = {m['match_id']: m for m in evidence.get('matches', [])}
    for leg in original.get('legs', []):
        mid = leg.get('match_id')
        item = raw_matches.get(mid)
        if not item or not item['raw'].get('matchId'):
            codes.add('MATCH_AMBIGUOUS')
            continue
        raw = item['raw']
        names = (raw.get('homeTeamAbbName') or raw.get('homeTeamAllName'),
                 raw.get('awayTeamAbbName') or raw.get('awayTeamAllName'))
        if (leg.get('home'), leg.get('away')) != names:
            codes.add('ORIENTATION_UNCONFIRMED')
        kickoff = local.timestamp(f"{raw['matchDate']}T{raw['matchTime']}+08:00")
        cutoff = local.official_cutoff(raw.get('sellEndDate'), raw.get('sellEndTime'), raw['matchDate'])
        if kickoff <= now or raw.get('matchStatus') != 'Selling' or (cutoff and cutoff <= now):
            codes.add('SALE_STATE_STALE')
        for selection in leg.get('selections', []):
            play = selection.get('play')
            if play not in local.PLAYS:
                codes.add('TICKET_INVALID')
                continue
            pool = local.pool_meta(raw, local.PLAYS[play])
            close = local.official_cutoff(pool.get('poolCloseDate'), pool.get('poolCloseTime'), raw['matchDate'])
            if pool.get('poolStatus') != 'Selling' or (close and close <= now):
                codes.add('SALE_STATE_STALE')
        ref = refs.get(mid, {})
        context = ref.get('context', {})
        if (ref.get('home'), ref.get('away')) != names:
            codes.add('ORIENTATION_UNCONFIRMED')
        if (context.get('verified') is not True or not context.get('sources') or
                not context.get('summary') or not _fresh(context.get('checked_at'), now, 24)):
            codes.add('EVIDENCE_INSUFFICIENT')
        if context.get('risk_flags'):
            codes.add('CONTEXT_RISK')
    return sorted(codes)


def select_relative(rows):
    """First two *qualified* rows under the frozen five-stage order.

    The order is 资格审核 → 压力EV → 中心EV → 数据质量 → 共同风险, defined once in
    sporttery_ranking. A row that fails the qualification gate is never returned
    here: it belongs in the diagnostic list, where its position grants nothing.
    """
    qualified, _ = ranking.ordered(rows)
    picks = []
    for index, row in enumerate(qualified[:2]):
        picks.append(dict(ticket_id=row['ticket_id'], label=row['label'],
                          role='排序第一的相对比较' if index == 0 else '排序第二的相对比较',
                          stages=ranking.explain(row)))
    return picks


def _history_summary(history):
    """Accept a precomputed summary or raw ledger; never invent one.

    When a raw record list is supplied, the corrected (missing-streak) view is
    computed here so section 3 always carries both the observed and corrected
    numbers — printing only the observed ROI would flatter the shop.
    """
    if history is None:
        return None
    if not isinstance(history, dict):
        raise ValueError('history must be a sporttery_poster_history summary or a records bundle')
    if not isinstance(history.get('by_series'), dict):
        records = history.get('records')
        if not isinstance(records, list):
            raise ValueError('history must be a sporttery_poster_history summary')
        import sporttery_skip_streaks as streaks
        history = {**history, 'corrected': streaks.summarise(records)}
    return history


def build_audit(plan, snapshot, evidence, now, annotations=None, review=None, artifacts=(), history=None):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('DECISION_TIMEZONE_REQUIRED')
    evidence = evidence or dict(business_date=plan['business_date'], matches=[])
    review = review or local.build_review(plan, snapshot, evidence, now)
    raw = local.snapshot_matches(snapshot)
    history = _history_summary(history)
    notes = {n['ticket_id']: n for n in (annotations or {}).get('tickets', [])}
    if annotations is not None and (annotations.get('business_date') != plan['business_date'] or
            len(notes) != len(annotations.get('tickets', [])) or set(notes) != {t['id'] for t in plan['tickets']}):
        raise ValueError('ANNOTATION_IDENTITIES_INVALID')
    matches = {m['match_id']: m for m in review['matches']}
    refs = {m['match_id']: m for m in evidence['matches']}
    used = sorted({leg['match_id'] for t in plan['tickets'] for leg in t.get('legs', [])})
    manifest, manifest_error = None, None
    evidence_contradiction = False
    try:
        observations = provenance.observations_from_references(evidence)
        receipt = snapshot.get('acquisition_receipt', {})
        acquired = provenance.snapshot_times(snapshot)
        observations.append(dict(id='official-snapshot', provider='China Sporttery',
                                 source_url=snapshot.get('source_url'),
                                 upstream_id='China Sporttery', market_id='calculator:' + plan['business_date'],
                                 content_sha256=receipt.get('raw_response_sha256'), parents=[],
                                 data_at=acquired.get('data_at'), published_at=acquired.get('published_at'),
                                 first_seen_at=acquired.get('first_seen_at'), fetched_at=acquired.get('fetched_at'),
                                 known_at=acquired.get('known_at')))
        provenance.validate_lineage(observations, decision_at=now)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        observations = []
        manifest_error = str(exc)
        evidence_contradiction = True
    try:
        source_files = ['sporttery_local.py', 'sporttery_mentor.py', 'sporttery_names.py',
                        'sporttery_probability.py', 'sporttery_portfolio.py', 'sporttery_trust.py',
                        'sporttery_payoffs.py', 'sporttery_evidence.py', 'football_models.py',
                        'fetch_sporttery_odds.py', 'sporttery_validation.py',
                        'sporttery_htft.py', 'sporttery_htft_review.py', 'sporttery_htft_data.py',
                        'sporttery_htft_io.py', 'sporttery_htft_replay.py', 'sporttery_free_odds.py',
                        # Ordering, money scenarios, ledger audit, injuries/lineups and the
                        # poster ledger all feed a decision, so freeze their bytes too.
                        'sporttery_ranking.py', 'sporttery_amounts.py',
                        'sporttery_history_audit.py', 'sporttery_match_context.py',
                        'sporttery_poster_history.py']
        code = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                for name in source_files}
        manifest = provenance.build_manifest(
            decision_at=now, sales_day=plan['business_date'], tickets=plan['tickets'],
            matches=[matches[mid] for mid in used if mid in matches], observations=observations,
            artifacts=artifacts,
            versions=dict(code=code, model=VERSION, rules='sporttery-normal/v1',
                          config={'stress_fraction': .1, 'max_joint_states': 100000,
                                  'ranking_version': 'qualification-stress-central-quality-shared/v3',
                                  'purchase': 'shadow_locked',
                                  'htft_reference': HTFT_POLICY, 'htft_options': evidence.get('htft_options', {})}),
            inputs=dict(plan=plan, snapshot=snapshot, evidence=evidence, annotations=annotations))
    except (ValueError, TypeError, KeyError) as exc:
        manifest_error = str(exc)
    identities, models, audits = {}, {}, {}
    maximum = max((c['sp_product'] for t in review['tickets'] for c in t['components']), default=1)
    for mid in used:
        if mid not in matches:
            continue
        match = matches[mid]
        if match.get('official_match_id'):
            identities[mid] = 'sporttery:' + str(match['official_match_id'])
        audits[mid] = audit_market_rows(match['rows'])
        handicap = next((r['handicap'] for r in match['rows'] if r['play'] == 'RQSPF'), 0) or 0
        models[mid] = build_match_model(refs.get(mid, {}).get('references', []), now,
                                       local.timestamp(match['kickoff']), handicap,
                                       max_return_multiple=max(1, maximum * max(1, len(used))))
        if evidence_contradiction:
            models[mid] = dict(status='unsupported', reason_code='EVIDENCE_INSUFFICIENT')
    rows, eligible_tickets = [], []
    for original, checked in zip(plan['tickets'], review['tickets']):
        note = notes.get(checked['id'], {})
        identity = series_identity(note) if note.get('series_id') else dict(label=checked['id'], series_id=checked['id'])
        data_codes = ticket_data_codes(original, checked, note, raw, snapshot, evidence, now)
        if not manifest or manifest['quality'] != 'strict_pit' or evidence_contradiction:
            data_codes.append('EVIDENCE_INSUFFICIENT')
        if plan.get('example_only') or evidence.get('example_only'):
            data_codes.append('EVIDENCE_INSUFFICIENT')
        if plan.get('budget_yuan') is not None and review['total_planned_cost_yuan'] > plan['budget_yuan']:
            data_codes.append('BUDGET_EXCEEDED')
        mids = {s['match_id'] for s in checked['selections']}
        model_codes = ['MODEL_SHADOW_ONLY']
        if any(audits.get(mid, {}).get('coherent') is False for mid in mids):
            model_codes.append('PROBABILITY_INCOHERENT')
        if any(models.get(mid, {}).get('status') != 'shadow' for mid in mids):
            model_codes.append('MODEL_UNSUPPORTED')
        if any(s['play'] == 'BQC' for s in checked['selections']):
            model_codes.append('BQC_UNVALIDATED')
        row = dict(ticket_id=checked['id'], **identity, data_reason_codes=sorted(set(data_codes)),
                   model_reason_codes=model_codes, metrics=None, stress=None,
                   unit_cost_yuan=checked.get('cost_yuan'), components=checked['components'],
                   selections=copy.deepcopy(checked['selections']), rule_status='unverified',
                   interpretation_pending=note.get('semantics_confirmed') is not True,
                   # Poster amounts are the shop's real yuan, kept apart from the
                   # 2元 unit scenario so neither is mistaken for the other.
                   poster_stake_yuan=note.get('poster_stake_yuan'),
                   poster_gross_yuan=note.get('poster_gross_yuan'),
                   poster_note=note.get('poster_note'),
                   purchase_eligible=False, comparable=False)
        try:
            prepared = prepare_ticket(checked)
            row['cash_ticket'] = prepared
            row['rule_status'] = 'normal_pre_tax_scenario'
            if 'MODEL_UNSUPPORTED' not in model_codes and 'BQC_UNVALIDATED' not in model_codes:
                central = {mid: models[mid]['central'] for mid in mids}
                row['metrics'] = evaluate_portfolio([checked], central, identities)['tickets'][checked['id']]
                try:
                    row['stress'] = stress_ticket(checked, models, identities)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    row['stress_reason_code'] = str(exc)
                row['comparable'] = not data_codes
                if not set(data_codes) - {'EVIDENCE_INSUFFICIENT'}:
                    eligible_tickets.append(checked)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            row['calculation_error'] = str(exc)
            row['calculation_reason_code'] = getattr(exc, 'code', 'CALCULATION_FAILED')
            row['metrics'], row['stress'] = None, None
            row['data_reason_codes'].append('RULE_SCOPE_UNVERIFIED' if row['rule_status'] == 'unverified' else 'CALCULATION_FAILED')
        values = []
        if row['metrics'] is not None and row['metrics']['ev'] <= 0:
            values.append('EV_NOT_POSITIVE')
        if row['stress'] is not None and row['stress']['worst_ev'] <= 0:
            values.append('STRESS_NOT_PASSED')
        row['value_reason_codes'] = values
        row['reason_codes'] = sorted(set(row['data_reason_codes'] + row['model_reason_codes'] + values))
        row['buy_blockers'] = [MESSAGES[c] for c in row['reason_codes']]
        for selection in row['selections']:
            selection['legacy_action'] = selection.get('action')
            selection['legacy_reasons'] = selection.get('reasons', [])
            for field in ('probability', 'stress_probability', 'ev', 'stress_ev', 'minimum_sp'):
                selection['legacy_' + field] = selection.get(field)
                selection[field] = None
            selected_model = models.get(selection['match_id'], {})
            selection['probability'] = selected_model.get('probabilities', {}).get(selection['play'], {}).get(selection['outcome'])
            selection['probability_scope'] = 'coherent_shadow_not_promoted'
            selection['action'] = '暂缓'
            selection['reasons'] = row['buy_blockers']
            selection['reason_codes'] = row['reason_codes']
            selection['purchase_eligible'] = False
        row['legacy_components'] = row['components']
        row['components'] = (row.get('cash_ticket') or {}).get('components', [])
        row['data_status'] = 'valid' if not row['data_reason_codes'] else 'blocked'
        row['model_status'] = 'shadow' if row['metrics'] is not None else 'unsupported'
        row['value_status'] = 'not_computed' if row['metrics'] is None else ('scenario_failed' if values else 'scenario_positive')
        row['metrics_scope'] = ('limited_reconstruction_not_a_validated_forecast' if row['data_reason_codes']
                                else 'coherent_shadow_not_promoted')
        references = build_calculations(checked, original, note, matches, snapshot, evidence, now, models)
        if references:
            row['original_htft_ticket'] = copy.deepcopy(original)
            row['reference_calculations'] = references
            row['calculation_status'] = ('reference_available' if any(r['calculation_status'] in ('completed', 'coverage_only')
                                          for r in references) else 'blocked')
            row['buy_blockers'] = [MESSAGES[c] for c in row['reason_codes']
                                   if c not in ('MODEL_UNSUPPORTED', 'BQC_UNVALIDATED')]
            row['buy_blockers'].append('半全场正式购买资格未开放；参考计算及各路线具体缺项另列')
        rows.append(row)
    rows.sort(key=display_order)
    labels = [r['label'] for r in rows]
    if len(labels) != len(set(labels)):
        raise ValueError('DUPLICATE_POSTER_LABEL')
    portfolio = None
    portfolio_error = None
    if eligible_tickets:
        try:
            central = {mid: m['central'] for mid, m in models.items() if m.get('status') == 'shadow'}
            portfolio = evaluate_portfolio(eligible_tickets, central, identities)
        except (ValueError, TypeError, KeyError) as exc:
            portfolio_error = str(exc)
    rankings = {'central': [p['ticket_id'] for p in select_relative(rows)]}
    failed_removals = []
    source_groups = sorted({s['upstream_group'] for m in models.values() for s in m.get('sources', [])})
    for group in source_groups:
        scenario_rows = copy.deepcopy(rows)
        for row in scenario_rows:
            if not row['comparable']:
                continue
            checked = next(t for t in review['tickets'] if t['id'] == row['ticket_id'])
            try:
                selected_models = {}
                stress_models = {}
                for mid in {s['match_id'] for s in checked['selections']}:
                    active_groups = {s['upstream_group'] for s in models[mid].get('sources', [])}
                    selected_models[mid] = without_source_group(models[mid], group) if group in active_groups else models[mid]['central']
                    kept = [s for s in models[mid]['sources'] if s['upstream_group'] != group]
                    kept_ids = {s['source_id'] for s in kept}
                    stress_models[mid] = dict(models[mid], sources=kept,
                        scenarios=[s for s in models[mid]['scenarios'] if s['scenario_id'].split(':')[0] in kept_ids])
                metric = evaluate_portfolio([checked], selected_models, identities)['tickets'][checked['id']]
                row['metrics'] = metric
                row['stress'] = stress_ticket(checked, stress_models, identities)
            except (ValueError, KeyError, TypeError) as exc:
                row['comparable'] = False
                failed_removals.append(dict(group=group, ticket_id=row['ticket_id'], reason=str(exc)))
        rankings['without:' + group] = [p['ticket_id'] for p in select_relative(scenario_rows)]
    stability = ranking_stability(rankings, reference='central')
    return dict(schema_version=VERSION, business_date=plan['business_date'], generated_at=now.isoformat(),
                snapshot_at=snapshot['fetched_at'], rows=rows, matches=models,
                match_contexts={mid: (refs.get(mid) or {}).get('context') or {} for mid in used},
                # A series whose sale closed before the snapshot exists as a
                # ledger row, but it must never receive an EV or a ranking slot.
                closed_today=[dict(row) for row in (annotations or {}).get('closed_today') or []
                              if isinstance(row, dict)],
                series_status=dict((annotations or {}).get('series_status') or {}),
                history=history,
                legacy_probability_audit=audits, purchase_recommendations=[],
                relative_shortlist=select_relative(rows), portfolio=portfolio,
                ranking=ranking.ranking_document(rows),
                ranking_stability=stability, source_removal_failures=failed_removals,
                portfolio_error=portfolio_error,
                input_hashes={k: local.digest(v) for k, v in dict(plan=plan, snapshot=snapshot, evidence=evidence,
                                                                annotations=annotations).items()},
                manifest=manifest, manifest_error=manifest_error,
                mode='shadow_original_tickets_no_orders_no_actual_profit',
                policy=dict(purchase_limit=2, probability_promotion='locked_until_out_of_sample_validation',
                            pressure='whole_distribution_policy_sensitivity_not_95pct_ci',
                            settlement='conditional_on_normal_valid_matches_pre_tax',
                            bankroll_allocation='not_implemented_or_authorized'))


def explicit_artifacts(poster_args=(), source_args=(), receipts=None):
    """Only CLI-allowlisted paths are read; paths inside evidence are never followed."""
    entries = []
    times = {}
    for item in (receipts or {}).get('artifacts', []):
        key = str(Path(item['path']).resolve())
        if key in times:
            raise ValueError('duplicate artifact capture receipt')
        times[key] = item

    def capture(path, role, ticket_ids=()):
        receipt = times.get(str(Path(path).resolve()), {})
        value = provenance.hash_artifact(path, role=role, allowed_paths=[path], ticket_ids=ticket_ids,
                                         known_at=receipt.get('known_at'), first_seen_at=receipt.get('first_seen_at'))
        if receipt:
            if receipt.get('sha256') != value['sha256'] or not receipt.get('source'):
                raise ValueError('artifact capture receipt must bind its bytes and source')
            value['capture_receipt'] = copy.deepcopy(receipt)
        return value
    for value in poster_args:
        if '=' not in value:
            raise ValueError('poster must be ticket_id=/absolute/path')
        tid, path = value.split('=', 1)
        entries.append(capture(path, 'poster', [tid]))
    for path in source_args:
        entries.append(capture(path, 'raw_response'))
    return entries


def freeze_outputs(folder, *, plan, snapshot, evidence, annotations, review, audit, history=None):
    """Bind predictions as well as inputs in a NEW directory; no history backfill."""
    folder = Path(folder)
    manifest = audit.get('manifest')
    if manifest is None:
        local.write_json(folder / 'manifest_unavailable.json',
                         dict(reason=audit.get('manifest_error'), strict_pit=False))
        return
    material = []
    for item in manifest['artifacts']:
        path = item.get('path')
        if not path:
            continue
        checked = provenance.hash_artifact(path, role=item['role'], allowed_paths=[path],
                                           ticket_ids=item.get('ticket_ids', []),
                                           known_at=item.get('known_at'), first_seen_at=item.get('first_seen_at'))
        if checked['sha256'] != item['sha256']:
            raise ValueError('artifact changed during decision')
        target = folder / ('evidence_' + item['sha256'] + Path(path).suffix)
        if not target.exists():
            with target.open('xb') as stream:
                stream.write(provenance._read_bytes(path, [path]))
        material.append({**item, **provenance.hash_artifact(str(target.resolve()), role=item['role'],
                          allowed_paths=[str(folder.resolve())], ticket_ids=item.get('ticket_ids', []),
                          known_at=item.get('known_at'), first_seen_at=item.get('first_seen_at'))})
    receipt = snapshot.get('acquisition_receipt', {})
    if receipt.get('raw_text') is not None:
        payload = receipt['raw_text'].encode('utf-8')
        if hashlib.sha256(payload).hexdigest() != receipt.get('raw_response_sha256'):
            raise ValueError('raw official response hash mismatch')
        target = folder / 'official_response.json'
        with target.open('xb') as stream:
            stream.write(payload)
        material.append(provenance.hash_artifact(str(target.resolve()), role='raw_response',
                                                 allowed_paths=[str(folder.resolve())],
                                                 first_seen_at=receipt.get('first_seen_at'),
                                                 known_at=receipt.get('known_at')))
    code_dir = folder / 'code'
    code_dir.mkdir(exist_ok=False)
    for name, expected in manifest['versions']['code'].items():
        payload = Path(__file__).with_name(name).read_bytes()
        if hashlib.sha256(payload).hexdigest() != expected:
            raise ValueError('code changed during decision')
        with (code_dir / name).open('xb') as stream:
            stream.write(payload)
        material.append(provenance.hash_artifact(str((code_dir / name).resolve()), role='code',
                                                 allowed_paths=[str(folder.resolve())]))
    final = provenance.build_manifest(
        decision_at=manifest['decision_at'], sales_day=plan['business_date'], tickets=plan['tickets'],
        matches=manifest['matches'], observations=manifest['lineage']['nodes'], artifacts=material,
        versions=manifest['versions'], environment=manifest['environment'],
        inputs=dict(plan=plan, snapshot=snapshot, evidence=evidence, annotations=annotations,
                    review=review, mentor=audit, history=history))
    local.write_json(folder / 'manifest.json', final)


def apply_review_gates(review, audit):
    """Keep v1 probabilities for comparison, but do not expose v1 buy permission."""
    upgraded = copy.deepcopy(review)
    upgraded['schema_version'] = 'sporttery-local-review/v2'
    upgraded['legacy_calculation_version'] = review['schema_version']
    by_id = {r['ticket_id']: r for r in audit['rows']}
    for ticket in upgraded['tickets']:
        row = by_id[ticket['id']]
        ticket['legacy_action'] = ticket['action']
        ticket['action'] = '暂缓'
        ticket['reasons'] = row['buy_blockers']
        ticket['purchase_eligible'] = False
        ticket['reason_codes'] = row['reason_codes']
        ticket['probability_scope'] = 'legacy_estimate_not_purchase_permission'
        for selection in ticket['selections']:
            selection['legacy_action'] = selection.get('action')
            selection['action'] = '暂缓'
            selection['purchase_eligible'] = False
            selection['reason_codes'] = row['reason_codes']
    for match in upgraded['matches']:
        for selection in match['rows']:
            selection['legacy_action'] = selection.get('action')
            selection['action'] = '暂缓'
            selection['purchase_eligible'] = False
            selection['reason_codes'] = ['MODEL_SHADOW_ONLY']
    upgraded['trust_audit'] = audit
    return upgraded


def _history_lines(audit):
    """第三部分：历史表现，只描述过去，不进入任何概率或 EV."""
    summary = audit.get('history')
    if not summary:
        return ['', '# 第三部分 · 历史表现（USER_CONFIRMED_POSTER，只描述过去）', '',
                '本次未提供历史台账，**不印任何历史命中率或 ROI**：'
                '没有 `--history` 输入时不得凭印象补数字，也不得用上一份报告的数字顶替。']
    from sporttery_names import SERIES_TITLES
    counts = summary.get('counts') or {}
    lines = ['', '# 第三部分 · 历史表现（USER_CONFIRMED_POSTER，只描述过去）', '',
             f"样本：{counts.get('total', 0)} 条 → 已结算 {counts.get('settled', 0)}"
             f"（命中 {counts.get('hit', 0)} / 未中 {counts.get('miss', 0)}）、"
             f"待结算 {counts.get('pending', 0)}、不可辨读 {counts.get('unverified', 0)}；"
             f"数据性质 `{summary.get('trust')}`。", '',
             '| 策略 | 历史命中率 | 历史ROI | 最近10期 | 当前轮空 | 最大轮空 | 最大回撤 | 样本 | 样本状态 |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---|']
    series = summary.get('by_series') or {}
    seen = [r.get('series_title') for r in audit['rows']]
    seen += [c.get('series_title') for c in audit.get('closed_today') or []]
    # The six fixed strategies always print in one order, whether or not they
    # traded today; an unknown title still prints at the end rather than vanish.
    ordered = [t for t in SERIES_TITLES.values() if t in seen or t in series]
    ordered += [t for t in dict.fromkeys(t for t in seen if t) if t not in ordered]
    for name in ordered:
        bucket = series.get(name)
        if not bucket:
            lines.append(f"| {name} | 未计算 | 未计算 | 未计算 | 未计算 | 未计算 | 未计算 | 0 | INSUFFICIENT |")
            continue
        a = bucket.get('analytics') or {}
        rate = '未计算' if a.get('hit_rate') is None else f"{a['hit_rate']:.2%}"
        roi = '未计算' if a.get('roi') is None else f"{a['roi']:+.2%}"
        recent = (a.get('recent') or {}).get('10') or {}
        r10 = '未计算' if recent.get('hit_rate') is None else f"{recent['hit_rate']:.2%}"
        draw = a.get('max_drawdown_yuan')
        lines.append(f"| {name} | {rate} | {roi} | {r10} | {a.get('current_skip_periods', 0)} | "
                     f"{a.get('max_skip_periods', 0)} | "
                     f"{'未计算' if draw is None else f'{draw}元'} | "
                     f"{a.get('sample_size', 0)} | {a.get('sample_status', 'INSUFFICIENT')} |")
    hit = (summary.get('hit_rate') or {}).get('value')
    recon = summary.get('reconstructed_roi') or {}
    verified = summary.get('verified_roi') or {}
    lines += ['',
              f"合计命中率 {'未计算' if hit is None else f'{hit:.2%}'}；"
              f"重构 ROI {'未计算' if recon.get('value') is None else format(recon['value'], '+.2%')}"
              f"（净 {recon.get('net_yuan')} / 投入 {recon.get('staked_yuan')}，`{recon.get('basis')}`）；"
              f"实际核实 ROI `{verified.get('status')}`。"]
    corrected = summary.get('corrected') or {}
    ctot = corrected.get('totals') or {}
    lines.append('历史命中率不是今天的命中概率，也不得加进今天的 EV；轮空数字是海报原样值，'
                 '不是未命中次数，不得相加，也不得因轮空变长就认定“该出了”。')
    if ctot.get('corrected_settled'):
        # The observed figure ignores periods the poster proved were misses but
        # whose plans were never archived. Printing only the observed ROI flatters
        # the shop, so the corrected view is mandatory, not optional.
        rate = ctot.get('corrected_hit_rate')
        net = ctot.get('corrected_net_yuan') or 0
        staked = ctot.get('corrected_stake') or 0
        roi = ctot.get('corrected_roi')
        lines += ['',
                  '**纳入已确认缺失失败期次后（修正口径）**', '',
                  f"已观察 {ctot.get('settled', 0)} 期（命中 {ctot.get('hit', 0)}）"
                  f"＋已确认缺失 {ctot.get('confirmed_missing', 0)} 期"
                  f" = 修正 {ctot.get('corrected_settled', 0)} 期"
                  f"（命中 {ctot.get('corrected_hit', 0)} / 未中 {ctot.get('corrected_miss', 0)}）；"
                  f"修正命中率 {'未计算' if rate is None else format(rate, '.2%')}；"
                  f"修正净收益 {net:+.0f} 元；修正投入 {staked:.0f} 元；"
                  f"修正 ROI {'未计算' if roi is None else format(roi, '+.4%')}。", '',
                  '| 策略 | 已观察命中率 | 已观察ROI | 已确认缺失 | 修正期数 | 修正命中率 | 修正净收益 | 修正ROI |',
                  '|---|---:|---:|---:|---:|---:|---:|---:|']
        for name in ordered:
            bucket = (corrected.get('by_series') or {}).get(name)
            if not bucket:
                continue
            observed_rate = bucket.get('observed_hit_rate')
            observed_roi = bucket.get('observed_roi')
            fixed_rate = bucket.get('corrected_hit_rate')
            fixed_roi = bucket.get('corrected_roi')
            lines.append(
                f"| {name} | {'未计算' if observed_rate is None else format(observed_rate, '.2%')} | "
                f"{'未计算' if observed_roi is None else format(observed_roi, '+.2%')} | "
                f"{bucket.get('confirmed_missing_miss_count', 0)} | {bucket.get('corrected_settled', 0)} | "
                f"{'未计算' if fixed_rate is None else format(fixed_rate, '.2%')} | "
                f"{bucket.get('corrected_net_yuan', 0):+.0f}元 | "
                f"{'未计算' if fixed_roi is None else format(fixed_roi, '+.2%')} |")
        lines += ['',
                  '确认缺失期次按 **MISS 且返奖 0** 计：增加失败期次只会降低净收益与 ROI，'
                  '**绝不会增加总返奖**。已观察值不含这些期次，两者必须并列展示，'
                  '不得只印修正前的高收益数字。',
                  '修正值仍**不冒充完整历史命中率**：更早期次若海报只印一个数字，'
                  '只能按该数字推断，无法还原具体方案、编号或本金。']
    return lines


def _comparison_lines(audit):
    """第四部分：今日模型估计 vs 该策略历史表现；只对照，不修正概率."""
    summary = audit.get('history')
    if not summary:
        return ['', '# 第四部分 · 今日模型与历史表现对照（只对照，不修正概率）', '',
                '本次没有历史台账输入，无法对照。**今日概率照旧独立计算**，'
                '不因缺历史而改判，也不得用记忆中的历史命中率补位。']
    series = summary.get('by_series') or {}
    lines = ['', '# 第四部分 · 今日模型与历史表现对照（只对照，不修正概率）', '',
             '| 策略 | 今日命中估计 | 今日中心EV | 历史命中率 | 历史ROI | 差距 | 数据完整度 |',
             '|---|---:|---:|---:|---:|---|---|']
    for row in audit['rows']:
        name = row.get('series_title')
        bucket = series.get(name) or {}
        analytics = bucket.get('analytics') or {}
        m = row.get('metrics') or {}
        today = m.get('hit_probability')
        ev = m.get('ev')
        hist = analytics.get('hit_rate')
        gap = '无法比较' if today is None or hist is None else f"{today - hist:+.2%}"
        complete = '完整中心+压力' if m.get('ev') is not None and (row.get('stress') or {}).get('worst_ev') is not None \
            else '仅有参考/未完成'
        lines.append(f"| {name} | {'未计算' if today is None else f'{today:.2%}'} | "
                     f"{'未计算' if ev is None else f'{ev:+.2%}'} | "
                     f"{'未计算' if hist is None else f'{hist:.2%}'} | "
                     f"{'未计算' if analytics.get('roi') is None else format(analytics['roi'], '+.2%')} | "
                     f"{gap} | {complete} |")
    lines += ['',
              '差距 = 今日模型命中估计 − 该策略历史命中率，仅用于说明二者的不同，'
              '**不是误差**，也不得用历史命中率去平滑、替换或修正模型概率。'
              '历史样本不足时该列写"未计算"，不得用全系列合计值替代。']
    return lines


def _closed_lines(audit):
    """已停售策略单列：出现在排序表里，但不给数值位次。"""
    rows = [r for r in audit.get('closed_today') or [] if isinstance(r, dict)]
    if not rows:
        return []
    lines = ['', '### 已停售（CLOSED_TODAY）：不计算、不排序、不购买', '',
             '| 策略 | 今日方案 | 状态 | 处理 |', '|---|---|---|---|']
    for row in rows:
        status = row.get('status') or 'CLOSED_TODAY'
        lines.append(f"| {row.get('series_title') or row.get('series_id') or '未知'} | "
                     f"{row.get('label') or row.get('selection_raw') or '未转录'} | "
                     f"`{status}` | "
                     '停售已过：今日快照已无该场实时 SP，不补抓、不消耗任何采集额度；'
                     '不进正式排序、不进诊断排序、不产生 EV。 |')
    return lines


def _relative_lines(audit):
    """相对前二只是排序的附属说明，绝不构成购买建议."""
    lines = ['', '## 相对前二及不足（不是购买建议）', '']
    if not audit['relative_shortlist']:
        return lines + ['没有通过资格审核的原方案，不强行凑前二；诊断列表已单列，不参与该排序。']
    for pick in audit['relative_shortlist']:
        row = next(r for r in audit['rows'] if r['ticket_id'] == pick['ticket_id'])
        lines.append(f"- {pick['label']}：{pick['role']}；" + '；'.join(row['buy_blockers']))
    return lines


def _ranking_lines(audit):
    """The one frozen order, rendered once for both report flavours."""
    doc = audit.get('ranking') or {}
    lines = ['', '## 当日方案完整排序（资格审核 → 压力EV → 中心EV → 数据质量 → 共同风险）', '']
    if doc.get('qualified'):
        lines += ['| 排名 | 方案 | 阶段判定 |', '|---:|---|---|']
        for pick in doc['qualified']:
            lines.append(f"| {pick['position']} | {pick['label']} | " + '；'.join(pick['stages']) + ' |')
    else:
        lines.append('没有通过资格审核的方案，正式排序为空。')
    if doc.get('diagnostic_only'):
        lines += ['', '仅诊断排序（**位置不代表购买资格**）：', '',
                  '| 诊断位次 | 方案 | 缺项 |', '|---:|---|---|']
        for pick in doc['diagnostic_only']:
            lines.append(f"| {pick['position']} | {pick['label']} | {pick['stages'][0]} |")
    lines += _closed_lines(audit)
    return lines


def _context_lines(audit):
    """第六部分的一半：伤停/首发只进风险段，绝不进概率."""
    lines = ['', '## 伤停与首发核对（只进风险，不改任何概率）', '']
    contexts = audit.get('match_contexts') or {}
    if not contexts:
        return lines + ['本轮没有可核对的比赛背景记录。']
    lines += ['| 比赛 | 核对状态 | 摘要 | 风险标记 |', '|---|---|---|---|']
    for mid, context in contexts.items():
        if not isinstance(context, dict):
            context = {}
        summary = context.get('summary') or '未核对'
        flags = [str(f) for f in context.get('risk_flags') or []]
        verified = '已验证' if context.get('verified') is True else '未验证'
        lines.append(f"| {mid} | {verified} | {summary} | {'；'.join(flags) or '无'} |")
    lines += ['', '未返回伤停不等于无伤停；首发未公布不等于无轮换；预测首发不得写成正式首发。']
    return lines


def _amount_lines(audit):
    """第五部分的金额段落: 情景并列, 不冒充票面真实返奖."""
    lines = ['', '# 第五部分 · 金额情景（不是票面真实条件返奖）', '']
    rows = [r for r in audit['rows'] if r.get('metrics') or r.get('unit_cost_yuan')]
    if not rows:
        return lines + ['没有可计算金额的方案。']
    lines += ['|方案|情景本金|基础注|期望总返奖|预期净收益|', '|---|---:|---:|---:|---:|']
    for row in rows:
        m = row.get('metrics') or {}
        cost = row.get('unit_cost_yuan')
        ev = m.get('ev')
        if ev is not None and cost is not None:
            # One formula, one guard: gross is 本金 x (1+EV) and can never be negative.
            try:
                money = amounts.expected_amounts(cost, ev)
            except ValueError as exc:
                lines.append(f"|{row['label']}|{cost}元|{len(row.get('components') or [])}|"
                             f"无法计算（{exc}）|无法计算|")
                continue
            lines.append(f"|{row['label']}|{cost}元|{len(row.get('components') or [])}|"
                         f"{money['expected_gross_yuan']:.2f}元|"
                         f"{money['expected_net_yuan']:+.2f}元|")
        else:
            lines.append(f"|{row['label']}|{cost if cost is not None else '未知'}元|"
                         f"{len(row.get('components') or [])}|未计算|未计算|")
    for row in rows:
        components = row.get('components') or []
        if len(components) < 2:
            continue
        priced = [dict(sp_product=float(c['sp_product_decimal'])) for c in components
                  if c.get('sp_product_decimal') is not None]
        if len(priced) != len(components):
            continue
        cost = row['unit_cost_yuan']
        poster_stake = row.get('poster_stake_yuan')
        # The 2026-12-02 confirmation fixed the split as even, so the split is no
        # longer an open question. When a real poster stake exists we can state
        # one confirmed allocation instead of two hedged scenarios.
        if isinstance(poster_stake, (int, float)):
            try:
                confirmed = amounts.equal_stake(priced, poster_stake, user_confirmed=True)
            except ValueError as exc:
                lines += ['', f"**{row['label']}**：分注无法成立 —— {exc}"]
                continue
            parts = '；'.join(f"{r['stake_yuan']:g}元→{r['return_if_this_wins_yuan']:g}元"
                             for r in confirmed['rows'])
            lines += ['', f"**{row['label']}**（`{confirmed['scenario']}`）：{parts}。"
                          f"{confirmed['assumption_note']}"]
            if confirm_return := [r['return_if_this_wins_yuan'] for r in confirmed['rows']]:
                lines.append(f"- 命中回收区间 {min(confirm_return):g}–{max(confirm_return):g} 元；"
                             f"合计 {confirmed['total_yuan']:g} 元 / {confirmed['base_bets']} 注。")
            if row.get('poster_note'):
                lines.append(f"- 海报口径：{row['poster_note']}")
            continue
        lines += ['', f"**{row['label']}**：本票没有海报本金，只有 2 元单位情景；"
                      '不把单位情景倒推成真实分注。']
        try:
            for scenario in amounts.unknown_split_scenarios(priced, cost):
                label = '等额情景' if scenario['scenario'] == amounts.EQUAL_STAKE else '等返奖情景'
                parts = '；'.join(f"{r['stake_yuan']:g}元→{r['return_if_this_wins_yuan']:g}元"
                                 for r in scenario['rows'])
                lines.append(f"- {label}（`{scenario['assumption']}`）：{parts}。{scenario['assumption_note']}")
        except ValueError as exc:
            lines.append(f"- 分注情景无法成立：{exc}")
    poster = [r for r in rows if isinstance(r.get('poster_stake_yuan'), (int, float))
              and isinstance(r.get('poster_gross_yuan'), (int, float))]
    if poster:
        lines += ['', '### 海报本金情景（真实人民币，不是标准化研究情景）', '',
                  '|方案|海报投入|海报标注含本金总返奖|隐含倍数|该倍数下的净收益|',
                  '|---|---:|---:|---:|---:|']
        for row in poster:
            staked, gross = row['poster_stake_yuan'], row['poster_gross_yuan']
            if staked <= 0:
                continue
            lines.append(f"|{row['label']}|{staked:g}元|{gross:g}元|{gross / staked:.4f}|"
                         f"{gross - staked:+.2f}元|")
        lines += ['',
                  '海报倍数只用海报自身的“投入 / 收益”两列，**不来自**模型概率，也不得反推出命中概率。'
                  '多选票在 1000 元本金下的真实分注比例仍未确认，所以这里只列海报标注的整体倍数，'
                  '不把它拆分到各基础注；上表的等额/等返奖两个情景只在 2 元基础注标准化口径下成立。']
    return lines


def _conclusion_lines(audit):
    """第一部分：一句结论 + 四个计数；结论先于任何表."""
    rows = audit['rows']
    closed = [c for c in audit.get('closed_today') or [] if isinstance(c, dict)]
    qualified = (audit.get('ranking') or {}).get('qualified') or []
    with_ev = [r for r in rows if (r.get('metrics') or {}).get('ev') is not None]
    risk = ('今天没有可购买的方案：所有原方案均未通过资格审核或未完成中心 EV，'
            '不得把参考概率、参考 EV 或影子结果当成购买依据。' if not qualified else
            f"今天有 {len(qualified)} 个方案通过资格审核，但正式购买资格仍为锁定状态，"
            '下列数字仅为影子比较。')
    return ['# 当日结论', '',
            f"销售日 {audit['business_date']}；有效方案 {len(rows)} 张"
            f"（其中完成中心 EV {len(with_ev)} 张）；已停售 {len(closed)} 张；"
            f"通过严格资格审核 {len(qualified)} 张。", '',
            risk, '',
            '本报告不执行出票、不写账户、不写账本；返奖一律为含本金的税前情景。']


def render(audit):
    if any(r.get('reference_calculations') for r in audit['rows']):
        return render_with_htft(audit)
    pct = lambda n: '未计算' if n is None else f'{n:.2%}'
    lines = _conclusion_lines(audit) + ['', '# 第二部分 · 全部原方案（六类，按唯一排序规则）', '',
              '|海报名称|情景本金/元|有返奖|回本|盈利|零返奖|中心EV|压力EV|状态|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---|']
    for r in audit['rows']:
        m, s = r['metrics'] or {}, r['stress'] or {}
        status = '可购买' if r.get('purchase_eligible') else '影子/未通过'
        lines.append(f"|{r['label']}|{r['unit_cost_yuan']}|{pct(m.get('hit_probability'))}|"
                     f"{pct(m.get('recovery_probability'))}|{pct(m.get('profit_probability'))}|"
                     f"{pct(m.get('zero_prize_probability'))}|{pct(m.get('ev'))}|{pct(s.get('worst_ev'))}|"
                     f"{status}|")
    lines += _ranking_lines(audit)
    lines += _relative_lines(audit)
    lines += _history_lines(audit)
    lines += _comparison_lines(audit)
    lines += _amount_lines(audit)
    lines += ['', '# 第六部分 · 数据质量及风险', '']
    for r in audit['rows']:
        lines.append(f"- **{r['label']}**：" + '；'.join(r['buy_blockers']))
        if r.get('calculation_error'):
            lines.append('  - 计算停止：' + r['calculation_error'])
    lines += _context_lines(audit)
    lines += ['', '同一比赛在多张票中共享一个赛果；跨比赛独立仅为近似。',
              '旧市场基准、比分拟合和派生BTTS不是独立证据；新版概率尚未晋升，不保证收益。', '']
    return '\n'.join(lines)


def render_with_htft(audit):
    pct = lambda n: '未计算' if n is None else f'{n:.2%}'
    money = lambda n: '未计算' if n is None else f'{n / 100:.2f}元'
    lines = _conclusion_lines(audit) + ['', '# 第二部分 · 全部原方案数据（半全场分来源参考）', '',
             f"计算采用时点：{audit['generated_at']}；体彩快照：{audit['snapshot_at']}",
             '以下为正常有效比赛的税前含本金情景；不是实际购票收益。参考或影子EV为正也不开放购买。', '']
    captions = [('external_market_reference', '外部市场参考（不是正式中心EV）'),
                ('sporttery_self_reference', '体彩自身参考（不是独立定价优势）'),
                ('team_model_shadow', '半场联合影子模型（未专项验证）')]
    lines += ['## 半全场的计算边界（先读）', '',
              '含 BQC 的方案**只做参考概率与参考 EV**：'
              '独立模型缺 `half_time_parameter_artifact`，因此**没有完成中心 EV + 压力 EV**。',
              '下表按来源分口径单列，不同口径不得混排，也不得挑较高者当结论；'
              '缺失值一律写"未计算"，不得填 0，不得复用其他票的 EV。', '']
    for scope, caption in captions:
        lines += ['### ' + caption, '', '|方案|原方案|命中估计|中心EV|压力EV|期望返奖|',
                  '|---|---|---:|---:|---:|---:|']
        details = []
        for row in audit['rows']:
            selection = '；'.join(f"{s['match_id']} {s['play']} {s['outcome']}" for s in row['selections'])
            if row.get('original_htft_ticket'):
                selection = '；'.join(f"{leg['match_id']} {s['play']} {s['outcome']}"
                                     for leg in row['original_htft_ticket']['legs'] if isinstance(leg, dict)
                                     for s in leg.get('selections', []) if isinstance(s, dict))
            for ref in row.get('reference_calculations', []):
                if ref['probability_scope'] != scope:
                    continue
                m = ref.get('metrics') or ref.get('scenario_metrics') or {}
                stress = ref.get('stress') or {}
                scenario = '等额单位情景，非实际金额' if ref['amount_status'] == 'unit_scenario_only' else '截图/确认金额情景'
                amount = str(ref['amount_yuan']) + '元' if ref['amount_yuan'] is not None else '金额未知'
                label = f"{row['label']}（{amount}；{ref['source_id']}）"
                lines.append(f"|{label}|{selection}|{pct(ref.get('coverage_probability'))}|{pct(m.get('ev'))}|"
                             f"{pct(stress.get('worst_ev'))}|{money(m.get('expected_return_cents'))}|")
                details.append(f"- **{label}**：{scenario}；SP口径 `{ref['price_basis']}`；"
                               f"计算 `{ref['calculation_status']}`；证据 `{ref['evidence_status']}`。"
                               f"回本 {pct(m.get('recovery_probability'))}，盈利 {pct(m.get('profit_probability'))}，"
                               f"零返奖 {pct(m.get('zero_prize_probability'))}。")
                details.append('  - 未通过/限制：' + '；'.join(ref['reason_codes'] or ['正式资格未开放']) +
                               '；压力：' + str(ref.get('stress_reason_code') or '完整情景已计算'))
                for item in ref.get('missing_inputs', []):
                    details.append(f"  - 缺少 {item['match_id']} 的 `{item['input']}`。")
                for observation in ref.get('source_observations', []):
                    details.append(f"  - 来源：[{observation.get('provider', ref['source_id'])}]({observation['source_url']})；"
                                   f"观测 {observation.get('observed_at') or '未知'}；"
                                   f"来源报价时点 {observation.get('quote_updated_at') or '未知'}。")
        lines += ['', *details, '']
    others = [r for r in audit['rows'] if not r.get('reference_calculations')]
    if others:
        # Never claim a count the data does not support: name only the tickets
        # that really carry both a central EV and a stress EV.
        complete = [r for r in others if (r.get('metrics') or {}).get('ev') is not None
                    and (r.get('stress') or {}).get('worst_ev') is not None]
        lines += ['### 其他原方案：完整中心EV + 压力EV', '',
                  f'下表是**唯一完成"中心 EV + 压力 EV"**的 {len(complete)} 张'
                  f'（{" / ".join(r["label"].split("：")[0] for r in complete) or "无"}）。'
                  '半全场两张不在本表，它们只有参考概率与参考 EV。'
                  '期望返奖 = 本金 × (1 + 中心EV)，含本金，恒非负；负值只出现在预期净收益。',
                  '',
                  '|方案|原方案|命中估计|中心EV|压力EV|期望返奖|预期净收益|',
                  '|---|---|---:|---:|---:|---:|---:|']
        for r in others:
            m, s = r.get('metrics') or {}, r.get('stress') or {}
            selection = '；'.join(f"{v['match_id']} {v['play']} {v['outcome']}" for v in r['selections'])
            gross = m.get('expected_return_cents')
            cost = (r.get('unit_cost_yuan') or 0) * 100
            net = None if gross is None else gross - cost
            lines.append(f"|{r['label']}（{r['unit_cost_yuan']}元）|{selection}|{pct(m.get('hit_probability'))}|"
                         f"{pct(m.get('ev'))}|{pct(s.get('worst_ev'))}|{money(gross)}|"
                         f"{'未计算' if net is None else f'{net / 100:+.2f}元'}|")
    lines += _ranking_lines(audit)
    lines += _relative_lines(audit)
    lines += _history_lines(audit)
    lines += _comparison_lines(audit)
    groups = {}
    for row in audit['rows']:
        for ref in row.get('reference_calculations', []):
            key = ref['probability_scope'], ref['source_id'], ref['price_basis']
            groups.setdefault(key, []).append(dict(ref, label=row['label']))
    for key, values in sorted(groups.items()):
        picks = select_relative(values)
        if picks:
            lines.append(f"- 单独研究排序 `{key}`：" + '；'.join(p['label'] for p in picks))
    lines += ['外部参考不与自身参考或影子结果混排；缺合格压力时不进入保守前二。']
    lines += _amount_lines(audit)
    lines += ['', '# 第六部分 · 数据质量及风险', '']
    for row in audit['rows']:
        lines.append(f"- **{row['label']}**：" + '；'.join(row['buy_blockers']))
    lines += _context_lines(audit)
    lines += ['', '每个真实比赛共享同一半场/全场状态；跨比赛独立只是近似。',
              '市场报价参考、自建模型和真实概率不是同义词；未执行出票、账户或账本写入。', '']
    return '\n'.join(lines)
