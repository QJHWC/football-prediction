"""Frozen-input HT/FT reconstruction. New output only; no business ledger writes."""

import copy
from datetime import datetime, timezone
from pathlib import Path

import sporttery_local as local
import sporttery_evidence as provenance
import sporttery_trust as trust


def replay_directory(args, folder):
    root = Path(args.run_dir).resolve()
    provenance.reject_sensitive_path(root)
    if (root / 'manifest.json').exists():
        provenance.read_inventory(str(root), allowed_paths=[str(root)])
    read = lambda name: local.load_json(root / (name + '.json'))
    plan, snapshot, original_evidence, annotations = [read(n) for n in ('shop_plan', 'snapshot', 'evidence', 'annotations')]
    old = read('mentor')
    now = local.timestamp(old['generated_at'])
    evidence = copy.deepcopy(original_evidence)
    evidence['htft_options'] = dict(enabled=not args.disable_reference, price_basis=args.price_basis)
    artifacts = [str(Path(p).resolve()) for p in args.source_artifact]
    if args.external_evidence:
        imported = local.load_json(args.external_evidence)
        if imported['business_date'] != plan['business_date']:
            raise ValueError('IMPORT_SALES_DAY_MISMATCH')
        by_id = {m['match_id']: m for m in evidence['matches']}
        for m in imported.get('matches', []):
            if m['match_id'] not in by_id or (by_id[m['match_id']]['home'], by_id[m['match_id']]['away']) != (m['home'], m['away']):
                raise ValueError('IMPORT_MATCH_IDENTITY_MISMATCH')
            by_id[m['match_id']].setdefault('references', []).extend(copy.deepcopy(m['references']))
        if imported.get('htft_parameters'):
            evidence['htft_parameters'] = copy.deepcopy(imported['htft_parameters'])
        artifacts.append(str(Path(args.external_evidence).resolve()))
    baseline = local.build_review(plan, snapshot, original_evidence, now)
    legacy_path = root / 'legacy_review.json'
    # Byte-exact replay of a frozen bundle is only possible on the exact code
    # version that produced it, so compare the *results* and report the code
    # hashes separately. Otherwise any later edit — even an output-neutral
    # safeguard — would silently mark every historical bundle as unverified.
    code_matches_frozen = None
    baseline_verified = None
    if legacy_path.exists():
        frozen = local.load_json(legacy_path)
        code_matches_frozen = baseline.get('code_sha256') == frozen.get('code_sha256')
        strip = lambda review: {k: v for k, v in review.items() if k != 'code_sha256'}
        baseline_verified = strip(baseline) == strip(frozen)
    review = local.build_review(plan, snapshot, evidence, now)
    audit = trust.build_audit(plan, snapshot, evidence, now, annotations, review,
                              trust.explicit_artifacts(source_args=artifacts))
    audit['reconstruction'] = dict(recomputed_at=datetime.now(timezone.utc).isoformat(),
        parent_run=str(root), parent_mentor_sha256=local.digest(old),
        original_decision_at=now.isoformat(), legacy_review_exact_replay=baseline_verified,
        code_matches_frozen=code_matches_frozen, compared_excluding_code_sha256=True,
        not_an_original_published_forecast=True, retrospective_new_code=True)
    upgraded = trust.apply_review_gates(review, audit)
    history = read('history') if (root / 'history.json').exists() else None
    for name, value in dict(shop_plan=plan, snapshot=snapshot, evidence=evidence, annotations=annotations,
                             review=upgraded, mentor=audit, history=history).items():
        local.write_json(folder / (name + '.json'), value)
    trust.freeze_outputs(folder, plan=plan, snapshot=snapshot, evidence=evidence, annotations=annotations,
                         review=upgraded, audit=audit, history=history)
    (folder / 'delivery.md').write_text('# 新代码对冻结输入的有限重建，不是原时点新预测\n\n' +
                                       trust.render(audit), encoding='utf-8')
    rows = [dict(ticket_id=r['ticket_id'], label=r['label'], calculations=r['reference_calculations'])
            for r in audit['rows'] if r.get('reference_calculations')]
    return dict(status='reconstructed', legacy_review_exact_replay=baseline_verified,
                purchase_recommendations=[], actual_ledger_written=False, rows=rows,
                manifest_available=(folder / 'manifest.json').exists(),
                original_decision_at=now.isoformat(), interpretation='limited_reconstruction_with_new_code')
