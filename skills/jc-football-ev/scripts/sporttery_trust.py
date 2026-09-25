"""Versioned, fail-closed local audit over the retained v1 replay functions."""

from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path

import sporttery_local as local
import sporttery_evidence as provenance
from sporttery_names import display_order, series_identity
from sporttery_payoffs import prepare_ticket
from sporttery_portfolio import evaluate_portfolio, stress_ticket
from sporttery_probability import audit_market_rows, build_match_model, without_source_group
from sporttery_validation import ranking_stability
from sporttery_htft import POLICY as HTFT_POLICY
from sporttery_htft_review import build_calculations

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
    if note.get('allocation_confirmed') is not True or any(original.get(k) is None for k in ('multiplier', 'pass_type')):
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
    candidates = [r for r in rows if r.get('comparable') and r.get('metrics') and r.get('stress')]
    if not candidates:
        return []
    first = min(candidates, key=lambda r: (-r['stress']['worst_hit_probability'],
                                         -r['stress']['worst_ev'], r['ticket_id']))
    picks = [dict(ticket_id=first['ticket_id'], label=first['label'], role='命中优先的相对比较')]
    rest = [r for r in candidates if r['ticket_id'] != first['ticket_id']]
    if rest:
        second = min(rest, key=lambda r: (-r['stress']['worst_ev'], r['ticket_id']))
        picks.append(dict(ticket_id=second['ticket_id'], label=second['label'], role='价格优先的相对比较'))
    return picks


def build_audit(plan, snapshot, evidence, now, annotations=None, review=None, artifacts=()):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('DECISION_TIMEZONE_REQUIRED')
    evidence = evidence or dict(business_date=plan['business_date'], matches=[])
    review = review or local.build_review(plan, snapshot, evidence, now)
    raw = local.snapshot_matches(snapshot)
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
                        'sporttery_htft_io.py', 'sporttery_htft_replay.py', 'sporttery_free_odds.py']
        code = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                for name in source_files}
        manifest = provenance.build_manifest(
            decision_at=now, sales_day=plan['business_date'], tickets=plan['tickets'],
            matches=[matches[mid] for mid in used if mid in matches], observations=observations,
            artifacts=artifacts,
            versions=dict(code=code, model=VERSION, rules='sporttery-normal/v1',
                          config={'stress_fraction': .1, 'max_joint_states': 100000,
                                  'ranking_version': 'worst-hit-then-ev/v2', 'purchase': 'shadow_locked',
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
                legacy_probability_audit=audits, purchase_recommendations=[],
                relative_shortlist=select_relative(rows), portfolio=portfolio,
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


def render(audit):
    if any(r.get('reference_calculations') for r in audit['rows']):
        return render_with_htft(audit)
    pct = lambda n: '未计算' if n is None else f'{n:.2%}'
    lines = ['今天没有通过检查的购买方案', '', '# 原方案可信审核（影子版）', '',
             f"销售日：{audit['business_date']}；审核时刻：{audit['generated_at']}；快照：{audit['snapshot_at']}",
             '返奖包含本金；以下为正常有效比赛、税前、明确基础注金额的情景，不是实际购票收益。', '',
             '数据不足时，数值仅属有限重建情景；正EV不表示可信审核通过。', '',
             '## 全部原方案', '',
             '|海报名称|情景本金/元|有返奖|回本|盈利|零返奖|中心EV|压力EV|',
             '|---|---:|---:|---:|---:|---:|---:|---:|']
    for r in audit['rows']:
        m, s = r['metrics'] or {}, r['stress'] or {}
        lines.append(f"|{r['label']}|{r['unit_cost_yuan']}|{pct(m.get('hit_probability'))}|"
                     f"{pct(m.get('recovery_probability'))}|{pct(m.get('profit_probability'))}|"
                     f"{pct(m.get('zero_prize_probability'))}|{pct(m.get('ev'))}|{pct(s.get('worst_ev'))}|")
    lines += ['', '## 相对前二及不足（不是购买建议）', '']
    for p in audit['relative_shortlist']:
        r = next(r for r in audit['rows'] if r['ticket_id'] == p['ticket_id'])
        lines.append(f"- {p['label']}：{p['role']}；" + '；'.join(r['buy_blockers']))
    if not audit['relative_shortlist']:
        lines.append('目前没有通过可比性检查的原方案，不强行凑前二。')
    lines += ['', '## 待确认事项', '']
    for r in audit['rows']:
        lines.append(f"- **{r['label']}**：" + '；'.join(r['buy_blockers']))
        if r.get('calculation_error'):
            lines.append('  - 计算停止：' + r['calculation_error'])
    lines += ['', '同一比赛在多张票中共享一个赛果；跨比赛独立仅为近似。',
              '旧市场基准、比分拟合和派生BTTS不是独立证据；新版概率尚未晋升，不保证收益。', '']
    return '\n'.join(lines)


def render_with_htft(audit):
    pct = lambda n: '未计算' if n is None else f'{n:.2%}'
    money = lambda n: '未计算' if n is None else f'{n / 100:.2f}元'
    lines = ['今天没有通过检查的购买方案', '', '# 原方案审核：半全场分来源参考', '',
             f"销售日：{audit['business_date']}；计算采用时点：{audit['generated_at']}；体彩快照：{audit['snapshot_at']}",
             '以下为正常有效比赛的税前含本金情景；不是实际购票收益。参考或影子EV为正也不开放购买。', '',
             '## 全部原方案数据', '']
    captions = [('external_market_reference', '外部市场参考（不是正式中心EV）'),
                ('sporttery_self_reference', '体彩自身参考（不是独立定价优势）'),
                ('team_model_shadow', '半场联合影子模型（未专项验证）')]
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
        lines += ['### 其他原方案：保留原有全场影子口径', '',
                  '|方案|原方案|命中估计|中心EV|压力EV|期望返奖|', '|---|---|---:|---:|---:|---:|']
        for r in others:
            m, s = r.get('metrics') or {}, r.get('stress') or {}
            selection = '；'.join(f"{v['match_id']} {v['play']} {v['outcome']}" for v in r['selections'])
            lines.append(f"|{r['label']}（{r['unit_cost_yuan']}元）|{selection}|{pct(m.get('hit_probability'))}|"
                         f"{pct(m.get('ev'))}|{pct(s.get('worst_ev'))}|{money(m.get('expected_return_cents'))}|")
    lines += ['', '## 相对前二及不足（不是购买建议）', '']
    for p in audit['relative_shortlist']:
        lines.append(f"- {p['label']}：{p['role']}，仅在原有影子口径内比较。")
    if not audit['relative_shortlist']:
        lines.append('没有通过原有可比性检查的前二，不强行补齐。')
    groups = {}
    for row in audit['rows']:
        for ref in row.get('reference_calculations', []):
            key = ref['probability_scope'], ref['source_id'], ref['price_basis']
            groups.setdefault(key, []).append(dict(ref, label=row['label']))
    for key, values in sorted(groups.items()):
        picks = select_relative(values)
        if picks:
            lines.append(f"- 单独研究排序 `{key}`：" + '；'.join(p['label'] for p in picks))
    lines += ['外部参考不与自身参考或影子结果混排；缺合格压力时不进入保守前二。', '', '## 待确认事项', '']
    for row in audit['rows']:
        lines.append(f"- **{row['label']}**：" + '；'.join(row['buy_blockers']))
    lines += ['', '每个真实比赛共享同一半场/全场状态；跨比赛独立只是近似。',
              '市场报价参考、自建模型和真实概率不是同义词；未执行出票、账户或账本写入。', '']
    return '\n'.join(lines)
