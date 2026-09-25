#!/usr/bin/env python3
"""Replay explicitly selected local freezes into a NEW engineering directory."""

import argparse
import hashlib
from pathlib import Path

import sporttery_evidence as evidence
import sporttery_local as local
import sporttery_mentor as mentor
import sporttery_settlement as settlement
from sporttery_trust import build_audit, render
from sporttery_research import inspect_inventory


def numerical_view(value):
    if isinstance(value, dict):
        return {k: numerical_view(v) for k, v in value.items() if not k.endswith('sha256')}
    if isinstance(value, list):
        return [numerical_view(v) for v in value]
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, required=True)
    parser.add_argument('--protected-manifest', type=Path, required=True)
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    source, target = args.run_dir.resolve(), args.out_dir.resolve()
    if target.exists() or target.is_relative_to(local.ROOT / 'reports/local_sporttery'):
        raise ValueError('audit output must be a NEW engineering directory')
    protected = local.load_json(args.protected_manifest)

    def unchanged():
        failed = []
        for relative, expected in protected.items():
            path = (local.ROOT / relative).resolve()
            if not path.is_relative_to(local.ROOT):
                raise ValueError('protected path escapes project')
            evidence.reject_sensitive_path(path)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                failed.append(relative)
        return failed

    if unchanged():
        raise ValueError('historical baseline changed before replay')
    files = {name: local.load_json(source / (name + '.json')) for name in
             ('shop_plan', 'snapshot', 'evidence', 'annotations', 'history', 'review', 'mentor')}
    now = local.timestamp(files['review']['generated_at'])
    review = local.build_review(files['shop_plan'], files['snapshot'], files['evidence'], now)
    old = mentor.build_mentor(review, files['history'], files['annotations'], files['evidence'], now)
    comparison = dict(legacy_review_numerically_identical=numerical_view(review) == numerical_view(files['review']),
                      legacy_mentor_numerically_identical=numerical_view(old) == numerical_view(files['mentor']),
                      excluded_comparison_fields='*_sha256 only; code changed, probabilities and policy must not',
                      original_purchase_recommendations=files['mentor']['purchase_recommendations'],
                      replay_purchase_recommendations=old['purchase_recommendations'])
    audit = build_audit(files['shop_plan'], files['snapshot'], files['evidence'], now, files['annotations'], review)
    inventory = []
    for path in sorted((local.ROOT / 'reports/local_sporttery').glob('*/shop_plan.json')):
        try:
            inventory.append(inspect_inventory(path.parent))
        except (ValueError, TypeError, KeyError, OSError) as exc:
            inventory.append(dict(run_dir=str(path.parent), status='unavailable', reason=str(exc)))
    failed = unchanged()
    comparison.update(protected_files=len(protected), protected_unchanged=not failed, changed=failed,
                      real_model_training=False, out_of_sample_validation=False, actual_ticket_reconciliation=False)
    target.mkdir(parents=True, exist_ok=False)
    for name, obj in (('replay_checks', comparison), ('shadow_review', audit), ('inventory', inventory)):
        local.write_json(target / (name + '.json'), obj)
    (target / 'shadow_review.md').write_text('历史时点的新版影子回放，不是今日预测。\n\n' + render(audit), encoding='utf-8')
    print(comparison)
    return 0 if (comparison['legacy_review_numerically_identical'] and
                 comparison['legacy_mentor_numerically_identical'] and not failed) else 1


if __name__ == '__main__':
    raise SystemExit(main())
