import copy
import hashlib
import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sporttery_local as local
import sporttery_trust as trust
import sporttery_settlement as settlement
import sporttery_evidence as provenance
import test_sporttery_local as f


def inputs():
    raw = f.raw_fixture()
    snapshot = f.snapshot_fixture(raw)
    evidence = f.evidence_fixture(raw, 'poisson')
    plan = f.plan_fixture([f.ticket()])
    notes = dict(business_date=f.DAY, tickets=[dict(ticket_id='Shop-A', series_id='single',
                 label='单关', title_confirmed=True, semantics_confirmed=True, allocation_confirmed=True)])
    return plan, snapshot, evidence, notes


class TrustTests(unittest.TestCase):
    def test_pipeline_has_cent_metrics_and_never_promotes_shadow(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        row = report['rows'][0]
        self.assertIsNotNone(row['metrics'], row.get('calculation_error'))
        self.assertIsNotNone(row['stress'])
        self.assertIn('MODEL_SHADOW_ONLY', row['reason_codes'])
        self.assertIn('EVIDENCE_INSUFFICIENT', row['reason_codes'])
        self.assertEqual(report['purchase_recommendations'], [])
        self.assertEqual(report['manifest']['quality'], 'limited_reconstruction')
        self.assertIn('回本', trust.render(report))

    def test_calculation_failure_is_not_negative_ev(self):
        plan, snapshot, evidence, notes = inputs()
        with mock.patch.object(trust, 'evaluate_portfolio', side_effect=ValueError('forced failure')):
            report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        row = report['rows'][0]
        self.assertIsNone(row['metrics'])
        self.assertEqual(row['value_status'], 'not_computed')
        self.assertNotIn('EV_NOT_POSITIVE', row['reason_codes'])
        self.assertIn('CALCULATION_FAILED', row['reason_codes'])
        self.assertFalse(row['purchase_eligible'])

    def test_late_first_seen_blocks_even_if_observed_at_is_old(self):
        plan, snapshot, evidence, notes = inputs()
        evidence['matches'][0]['references'][0]['first_seen_at'] = (f.NOW + timedelta(seconds=1)).isoformat()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertIsNone(report['rows'][0]['metrics'])
        self.assertEqual(report['relative_shortlist'], [])

    def test_gate_ignores_chinese_reason_wording(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        one = trust.ticket_data_codes(plan['tickets'][0], review['tickets'][0], notes['tickets'][0],
                                     local.snapshot_matches(snapshot), snapshot, evidence, f.NOW)
        for row in review['tickets'][0]['selections']:
            row['reasons'] = ['已开赛 停售 this is merely presentation']
        two = trust.ticket_data_codes(plan['tickets'][0], review['tickets'][0], notes['tickets'][0],
                                     local.snapshot_matches(snapshot), snapshot, evidence, f.NOW)
        self.assertEqual(one, two)
        self.assertNotIn('SALE_STATE_STALE', two)

    def test_missing_semantics_and_stale_are_explicit(self):
        """A missing allocation flag is no longer a blocker on its own.

        2026-12-02 the user confirmed every multi-choice ticket is split evenly
        (USER_CONFIRMED_EQUAL_STAKE). Semantics and staleness still block.
        """
        plan, snapshot, evidence, notes = inputs()
        notes['tickets'][0].update(semantics_confirmed=False, allocation_confirmed=False)
        snapshot['fetched_at'] = (f.NOW - timedelta(hours=1)).isoformat()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        codes = report['rows'][0]['reason_codes']
        for code in ('ODDS_STALE', 'SELECTION_SEMANTICS_PENDING'):
            self.assertIn(code, codes)
        self.assertNotIn('STAKE_OR_PASS_MISSING', codes)
        self.assertEqual(report['purchase_recommendations'], [])

    def test_unstated_pass_type_still_blocks(self):
        """Even-split allocation does not excuse an unknown pass type or multiplier."""
        plan, snapshot, evidence, notes = inputs()
        plan['tickets'][0].pop('pass_type', None)
        snap = copy.deepcopy(snapshot)
        snap['fetched_at'] = f.NOW.isoformat()
        report = trust.build_audit(plan, snap, evidence, f.NOW, notes)
        self.assertIn('STAKE_OR_PASS_MISSING', report['rows'][0]['reason_codes'])

    def test_half_full_remains_unqualified(self):
        plan, snapshot, evidence, notes = inputs()
        plan['tickets'][0]['legs'][0]['selections'] = [f.selection('BQC', '胜胜')]
        ref = evidence['matches'][0]['references'][0]
        ref.update(first_half_share=.45, first_half_source='synthetic fixture only')
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertIn('BQC_UNVALIDATED', report['rows'][0]['reason_codes'])
        self.assertIsNone(report['rows'][0]['metrics'])

    def test_relative_ranking_is_separate_not_filled(self):
        rows = [dict(ticket_id='a', label='单关', comparable=True, metrics={'ev': -.1},
                     stress=dict(worst_ev=-.2, worst_hit_probability=.7)),
                dict(ticket_id='b', label='战鹰', comparable=True, metrics={'ev': -.3},
                     stress=dict(worst_ev=-.4, worst_hit_probability=.6))]
        self.assertEqual(trust.select_relative(rows), trust.select_relative(rows[::-1]))
        self.assertEqual(len(trust.select_relative(rows)), 2)
        rows[1]['comparable'] = False
        self.assertEqual(len(trust.select_relative(rows)), 1)
        rows[0]['comparable'] = False
        self.assertEqual(trust.select_relative(rows), [])

    def test_freeze_binds_report_and_does_not_overwrite(self):
        plan, snapshot, evidence, notes = inputs()
        original = copy.deepcopy([plan, snapshot, evidence, notes])
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        gated = trust.apply_review_gates(review, report)
        with TemporaryDirectory() as tmp:
            trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                 annotations=notes, review=gated, audit=report)
            manifest = json.loads((Path(tmp) / 'manifest.json').read_text())
            bundle = dict(plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                          review=gated, mentor=report, history=None)
            self.assertTrue(provenance.verify_manifest(manifest, inputs=bundle)['valid'])
            bundle['mentor'] = dict(report, purchase_recommendations=[{'ticket_id': 'Shop-A'}])
            with self.assertRaisesRegex(ValueError, 'frozen input mismatch'):
                provenance.verify_manifest(manifest, inputs=bundle)
            with self.assertRaises(FileExistsError):
                trust.freeze_outputs(tmp, plan=plan, snapshot=snapshot, evidence=evidence,
                                     annotations=notes, review=gated, audit=report)
        self.assertEqual([plan, snapshot, evidence, notes], original)

    def test_cash_preview_uses_money_kernel_and_refuses_live(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        ticket = review['tickets'][0]
        results = {f.MID: dict(ready=True, status='finished', settlement_scope='regulation_90',
                               score_90=[1, 0], half_time=[0, 0])}
        cash = settlement.settle_ticket_cashflows(ticket, results)
        self.assertEqual(cash['return_cents'], 480)
        results[f.MID]['status'] = 'in_progress'
        self.assertEqual(settlement.settle_ticket_cashflows(ticket, results)['status'], 'pending')

    def test_protected_ledger_path_fails_before_reading_results(self):
        with self.assertRaisesRegex(ValueError, 'protected historical ledger'):
            settlement.main(['--run-dir', '/does/not/exist', '--results', '/does/not/exist',
                             '--ledger', str(local.ROOT / 'skills/jc-football-ev/data/local_sporttery/settlement_ledger.json')])

    def test_replay_is_deterministic(self):
        plan, snapshot, evidence, notes = inputs()
        first = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertEqual(first, trust.build_audit(plan, snapshot, evidence, f.NOW, notes))

    def test_no_active_nested_legacy_purchase_hints(self):
        plan, snapshot, evidence, notes = inputs()
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        active = trust.apply_review_gates(review, audit)
        for ticket in active['tickets']:
            for row in ticket['selections']:
                self.assertFalse(row['purchase_eligible'])
                self.assertEqual(row['action'], '暂缓')
        for match in active['matches']:
            for row in match['rows']:
                self.assertFalse(row['purchase_eligible'])
        for row in audit['rows']:
            for selection in row['selections']:
                self.assertFalse(selection['purchase_eligible'])
                self.assertEqual(selection['action'], '暂缓')

    def test_supplied_artifact_times_survive_freezing(self):
        plan, snapshot, evidence, notes = inputs()
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'poster.txt'
            source.write_text('synthetic poster')
            known = (f.NOW - timedelta(minutes=10)).isoformat()
            receipts = dict(artifacts=[dict(path=str(source), sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                                            known_at=known, first_seen_at=known, source='synthetic capture receipt')])
            artifacts = trust.explicit_artifacts(['Shop-A=' + str(source)], receipts=receipts)
            review = local.build_review(plan, snapshot, evidence, f.NOW)
            audit = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review, artifacts)
            target = Path(tmp) / 'frozen'
            target.mkdir()
            trust.freeze_outputs(target, plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                                 review=trust.apply_review_gates(review, audit), audit=audit)
            manifest = local.load_json(target / 'manifest.json')
            copied = next(a for a in manifest['artifacts'] if a['role'] == 'poster')
            self.assertEqual(copied['first_seen_at'], provenance.utc_iso(known))
            self.assertEqual(copied['known_at'], provenance.utc_iso(known))
            self.assertEqual(copied['capture_receipt'], receipts['artifacts'][0])


class ReportSectionTests(unittest.TestCase):
    """The three sections a 2026-11-27 report got wrong."""

    def test_no_htft_day_still_prints_the_frozen_ranking(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        text = trust.render(report)
        self.assertIn('资格审核 → 压力EV → 中心EV → 数据质量 → 共同风险', text)
        # A ticket that only fails on evidence is still gated, so the qualified
        # list is empty and the diagnostic table must say position buys nothing.
        self.assertEqual(report['ranking']['qualified'], [])
        self.assertIn('位置不代表购买资格', text)
        self.assertNotIn('目前没有通过可比性检查的原方案', text)

    def test_htft_render_prints_the_same_ranking(self):
        plan, snapshot, evidence, notes = inputs()
        plan['tickets'][0]['legs'][0]['selections'] = [f.selection('BQC', '胜胜')]
        review = local.build_review(plan, snapshot, evidence, f.NOW)
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, review)
        text = trust.render(report)
        self.assertIn('资格审核 → 压力EV → 中心EV → 数据质量 → 共同风险', text)
        self.assertIn('位置不代表购买资格', text)

    def test_amount_section_never_presents_one_scenario_as_the_truth(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        text = trust.render(report)
        self.assertIn('金额情景', text)
        # gross must equal cost x (1+ev) and the net may differ in sign only here
        for row in report['rows']:
            ev, cost = (row['metrics'] or {}).get('ev'), row['unit_cost_yuan']
            if ev is None or cost is None:
                continue
            gross = round(cost * (1 + ev), 2)
            self.assertGreaterEqual(gross, 0)
            self.assertIn(f'{gross:.2f}元', text)

    def test_context_section_states_no_probability_impact(self):
        plan, snapshot, evidence, notes = inputs()
        evidence['matches'][0]['context'] = dict(
            verified=True, summary='首发与伤停未核实', sources=['https://example.invalid/x'],
            checked_at=f.NOW.isoformat(), risk_flags=['伤停未返回：未返回伤停不等于无伤停'])
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        text = trust.render(report)
        self.assertIn('只进风险，不改任何概率', text)
        self.assertIn('未返回伤停不等于无伤停', text)
        self.assertEqual(report['match_contexts'][f.MID]['summary'], '首发与伤停未核实')

    def test_manifest_freezes_the_new_decision_modules(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        code = report['manifest']['versions']['code']
        for name in ('sporttery_ranking.py', 'sporttery_amounts.py',
                     'sporttery_match_context.py', 'sporttery_history_audit.py'):
            self.assertIn(name, code)
        self.assertEqual(report['manifest']['versions']['config']['ranking_version'],
                         'qualification-stress-central-quality-shared/v3')


class PosterAmountTests(unittest.TestCase):
    """第五部分必须同时给出 2 元单位情景与海报 1000 元本金情景."""

    def noted(self):
        plan, snapshot, evidence, notes = inputs()
        notes['tickets'][0].update(poster_stake_yuan=1000, poster_gross_yuan=1600,
                                  poster_note='海报投入1000收益1600')
        return plan, snapshot, evidence, notes

    def test_poster_columns_are_transcribed_not_derived(self):
        plan, snapshot, evidence, notes = self.noted()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        row = report['rows'][0]
        self.assertEqual((row['poster_stake_yuan'], row['poster_gross_yuan']), (1000, 1600))
        text = trust.render(report)
        self.assertIn('海报本金情景', text)
        self.assertIn('|单关|1000元|1600元|1.6000|+600.00元|', text)
        # The unit scenario stays the 2元 one; the poster 1000元 never replaces it.
        self.assertIn('|单关|2元|1|', text)

    def test_implied_multiple_comes_from_the_poster_not_the_model(self):
        plan, snapshot, evidence, notes = self.noted()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        text = trust.render(report)
        self.assertIn('不来自', text)
        self.assertIn('不得反推出命中概率', text)
        ev = (report['rows'][0]['metrics'] or {}).get('ev')
        if ev is not None:
            self.assertNotIn(f'{1 + ev:.4f}', text.split('海报本金情景')[1])

    def test_missing_poster_amounts_do_not_invent_a_table(self):
        plan, snapshot, evidence, notes = inputs()  # poster amounts absent
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertNotIn('海报本金情景', trust.render(report))


class ClosedSeriesTests(unittest.TestCase):
    """六类策略必须全部出现；停售的那类只列事实，不进任何排序."""

    def with_closed(self):
        plan, snapshot, evidence, notes = inputs()
        notes['closed_today'] = [dict(ticket_id='zy', series_id='two_three', series_title='战鹰',
                                      label='战鹰：001 2/3球', selection_raw='001 2/3球',
                                      status='CLOSED_TODAY')]
        notes['series_status'] = dict(single='OPEN', two_three='CLOSED_TODAY')
        return plan, snapshot, evidence, notes

    def test_closed_series_is_listed_but_never_ranked(self):
        plan, snapshot, evidence, notes = self.with_closed()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        text = trust.render(report)
        self.assertIn('CLOSED_TODAY', text)
        self.assertIn('战鹰：001 2/3球', text)
        self.assertIn('不产生 EV', text)
        ranked = [p['label'] for p in report['ranking']['qualified']]
        self.assertNotIn('战鹰：001 2/3球', ranked)
        diag = [p['label'] for p in report['ranking']['diagnostic_only']]
        self.assertNotIn('战鹰：001 2/3球', diag)

    def test_closed_row_does_not_create_an_ev_row(self):
        plan, snapshot, evidence, notes = self.with_closed()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertNotIn('战鹰', [r['label'] for r in report['rows']])
        self.assertEqual(report['series_status']['two_three'], 'CLOSED_TODAY')

    def test_day_without_closed_rows_prints_nothing_extra(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        self.assertNotIn('CLOSED_TODAY', trust.render(report))


class HistorySectionTests(unittest.TestCase):
    """第三部分：六类策略都必须出现，且不得被当成今日概率."""

    def summary(self):
        def bucket(rate, roi, size, status, draw, skip, maxskip, r10):
            return dict(counts={}, staked_yuan=size * 1000, net_yuan=size * 1000 * roi,
                        analytics=dict(sample_size=size, sample_status=status, hit_rate=rate,
                                       roi=roi, max_drawdown_yuan=draw,
                                       current_skip_periods=skip, max_skip_periods=maxskip,
                                       recent={'10': dict(hit_rate=r10)}))
        return dict(schema='sporttery-poster-history/v1', trust='USER_CONFIRMED_POSTER',
                    counts=dict(settled=124, hit=81, miss=43, pending=6, unverified=4, total=134),
                    hit_rate=dict(value=81 / 124),
                    reconstructed_roi=dict(value=34500 / 124000, net_yuan=34500,
                                           staked_yuan=124000, basis='ESTIMATED_RECONSTRUCTED'),
                    verified_roi=dict(status='NOT_AVAILABLE', value=None),
                    by_series={'单关': bucket(0.5454, -0.2, 22, 'SUFFICIENT', -4900, 3, 3, 0.5),
                               '半全场': bucket(0.7143, 0.419, 21, 'SUFFICIENT', -1300, 5, 5, 0.6),
                               '3.0': bucket(0.65, 0.865, 20, 'SUFFICIENT', -1000, 0, 8, 0.6),
                               '2.0': bucket(0.70, 0.32, 20, 'SUFFICIENT', -1300, 0, 7, 0.7),
                               '高进球': bucket(0.6522, 0.2087, 23, 'SUFFICIENT', -1500, 0, 4, 0.7),
                               '战鹰': bucket(0.6667, 0.0889, 18, 'LIMITED', -1600, 0, 6, 0.7)})

    def test_all_six_strategies_print_even_without_a_ticket(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, history=self.summary())
        text = trust.render(report)
        for title in ('单关', '战鹰', '2.0', '3.0', '高进球', '半全场'):
            self.assertIn(f'| {title} |', text)
        self.assertIn('54.54%', text)
        self.assertIn('-20.00%', text)
        self.assertIn('+86.50%', text)
        self.assertIn('65.32%', text)

    def test_history_is_explicitly_not_todays_probability(self):
        plan, snapshot, evidence, notes = inputs()
        report = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, history=self.summary())
        text = trust.render(report)
        self.assertIn('不是今天的命中概率', text)
        self.assertIn('不得相加', text)
        # A history figure must not leak into any row's EV or hit probability.
        for row in report['rows']:
            m = row['metrics'] or {}
            if m.get('hit_probability') is not None:
                self.assertNotAlmostEqual(m['hit_probability'], 0.6532258064516129, places=9)

    def test_missing_history_prints_no_fabricated_rates(self):
        plan, snapshot, evidence, notes = inputs()
        text = trust.render(trust.build_audit(plan, snapshot, evidence, f.NOW, notes))
        self.assertNotIn('65.32%', text)
        self.assertNotIn('| 策略 | 历史命中率', text)


class ComparisonSectionTests(unittest.TestCase):
    """第四部分只对照；历史数字不得回流成今日概率."""

    def summary(self):
        return dict(trust='USER_CONFIRMED_POSTER',
                    counts=dict(settled=124, hit=81, miss=43, pending=6, unverified=4, total=134),
                    hit_rate=dict(value=81 / 124),
                    reconstructed_roi=dict(value=0.2782, net_yuan=34500, staked_yuan=124000,
                                           basis='ESTIMATED_RECONSTRUCTED'),
                    verified_roi=dict(status='NOT_AVAILABLE', value=None),
                    by_series={'单关': dict(analytics=dict(
                        sample_size=22, sample_status='SUFFICIENT', hit_rate=0.5455, roi=-0.2,
                        max_drawdown_yuan=-4900, current_skip_periods=3, max_skip_periods=3,
                        recent={'10': dict(hit_rate=0.5)}))})

    def test_gap_is_labelled_and_never_becomes_the_probability(self):
        plan, snapshot, evidence, notes = inputs()
        before = trust.build_audit(plan, snapshot, evidence, f.NOW, notes)
        after = trust.build_audit(plan, snapshot, evidence, f.NOW, notes, history=self.summary())
        text = trust.render(after)
        self.assertIn('今日模型与历史表现对照', text)
        self.assertIn('不是误差', text)
        self.assertIn('不得用历史命中率去平滑、替换或修正模型概率', text)
        # The probability must be identical with and without history attached.
        self.assertEqual(before['rows'][0]['metrics'], after['rows'][0]['metrics'])

    def test_short_history_cell_says_not_computed(self):
        plan, snapshot, evidence, notes = inputs()
        history = self.summary()
        history['by_series']['单关']['analytics']['hit_rate'] = None
        text = trust.render(trust.build_audit(plan, snapshot, evidence, f.NOW, notes, history=history))
        self.assertIn('无法比较', text)

    def test_no_history_still_prints_the_section_but_never_a_number(self):
        plan, snapshot, evidence, notes = inputs()
        text = trust.render(trust.build_audit(plan, snapshot, evidence, f.NOW, notes))
        self.assertIn('第四部分 · 今日模型与历史表现对照', text)
        self.assertIn('无法对照', text)
        # Six-part template stays complete; absence of history is stated, not hidden.
        self.assertIn('第三部分 · 历史表现', text)
        self.assertIn('不印任何历史命中率或 ROI', text)
