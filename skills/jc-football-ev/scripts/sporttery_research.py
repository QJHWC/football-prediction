#!/usr/bin/env python3
"""Explicit offline research tools; never activates a model or writes a cash ledger."""

import argparse
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import sporttery_evidence as evidence
import sporttery_local as local
import sporttery_validation as validation
from sporttery_ledger import PROTECTED_PATHS, summarize_ledger
from sporttery_team_model import fit_team_model, predict_match


def inspect_inventory(run):
    root = Path(run).resolve()
    try:
        result = evidence.read_inventory(str(root), allowed_paths=[str(root)])
    except (ValueError, TypeError, KeyError) as exc:
        # Invalid old predictions are excluded, not erased from received-plan history.
        plan = local.load_json(root / 'shop_plan.json')
        result = evidence.inventory_entry(plan)
        result['issues'].append('frozen_prediction_excluded:' + str(exc))
        result['frozen_prediction_verified'] = False
    result['run_dir'] = str(root)
    return result


def execute(command, payload):
    if command == 'score':
        return validation.score_records(payload['records'], as_of=payload['as_of'], bins=payload.get('bins', 10))
    if command == 'split':
        return validation.rolling_splits(payload['records'], windows=payload['windows'],
                                         evaluation_as_of=payload['evaluation_as_of'],
                                         test_used_for_tuning=payload.get('test_used_for_tuning', False))
    if command == 'compare':
        return validation.paired_comparison(payload['candidate'], payload['baseline'], protocol=payload['protocol'],
                                            seed=payload.get('seed', 0),
                                            bootstrap_samples=payload.get('bootstrap_samples', 2000),
                                            confidence=payload.get('confidence', .95))
    if command == 'promotion':
        return validation.promotion_gate(payload['comparison'], evidence=payload.get('evidence'))
    if command == 'stability':
        return validation.ranking_stability(payload['rankings'], reference=payload['reference'])
    if command == 'fit-team':
        return fit_team_model(payload['matches'], payload['protocol'], train_cutoff=payload['train_cutoff'],
                              fitted_at=payload['fitted_at'])
    if command == 'predict-team':
        return predict_match(payload['artifact'], payload['home'], payload['away'], as_of=payload['as_of'],
                             neutral=payload.get('neutral', False), competition=payload.get('competition'))
    if command == 'ledger-check':
        return summarize_ledger(payload['events'])
    raise ValueError('unknown research operation')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inventory', 'verify-freeze', 'score', 'split', 'compare',
                                            'promotion', 'stability', 'fit-team', 'predict-team', 'ledger-check'])
    parser.add_argument('--input', type=Path)
    parser.add_argument('--run-dir', action='append', default=[])
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    output = args.out_dir.resolve()
    evidence.reject_sensitive_path(output)
    if any(output == p or output.is_relative_to(p) for p in PROTECTED_PATHS):
        raise ValueError('research output must not be a historical report or business ledger directory')
    for run in args.run_dir:
        root = Path(run).resolve()
        if output == root or output.is_relative_to(root):
            raise ValueError('research output must not modify its frozen input')
    payload = None
    try:
        if args.command in ('inventory', 'verify-freeze'):
            if not args.run_dir or args.input:
                raise ValueError('supply explicit --run-dir values and no --input')
            if args.command == 'inventory':
                entries = [inspect_inventory(run) for run in args.run_dir]
                result = dict(entries=entries, model_validation_performed=False)
            else:
                entries = []
                for run in args.run_dir:
                    root = Path(run).resolve()
                    manifest = local.load_json(root / 'manifest.json')
                    if not {'plan', 'snapshot', 'evidence', 'annotations', 'review', 'mentor'} <= set(manifest.get('input_sha256', {})):
                        raise ValueError('FINAL_OUTPUT_BINDING_REQUIRED')
                    inputs = {}
                    for key in manifest['input_sha256']:
                        name = 'shop_plan' if key == 'plan' else key
                        path = root / f'{name}.json'
                        inputs[key] = local.load_json(path) if path.exists() else None
                    entry = evidence.verify_manifest(manifest, inputs=inputs, allowed_paths=[str(root)])
                    entry['run_dir'] = str(root)
                    entries.append(entry)
                result = dict(entries=entries, prediction_recomputed=False)
        else:
            if not args.input or args.run_dir:
                raise ValueError('supply --input and no --run-dir')
            payload = local.load_json(args.input)
            result = execute(args.command, payload)
        blocked = isinstance(result, dict) and result.get('status') in ('insufficient', 'unsupported', 'not_converged', 'tainted')
        document = dict(status='blocked' if blocked else 'completed', result=result)
        rc = 2 if blocked else 0
    except (KeyError, TypeError, ValueError, OSError) as exc:
        document = dict(status='blocked', reason=str(exc), result=None)
        rc = 2
    now = datetime.now(timezone.utc)
    folder = output / (now.strftime('%Y%m%d_%H%M%S_%f') + '_' + args.command)
    folder.mkdir(parents=True, exist_ok=False)
    if payload is not None:
        # Freeze exactly what was evaluated, not a second read of a changing file.
        local.write_json(folder / 'input.json', payload)
    document.update(command=args.command, generated_at=now.isoformat(), automatic_activation=False,
                    actual_ledger_written=False, profitability_proven=False)
    code = {}
    for name in ('sporttery_research.py', 'sporttery_validation.py', 'sporttery_team_model.py',
                 'sporttery_evidence.py', 'sporttery_ledger.py'):
        payload = Path(__file__).with_name(name).read_bytes()
        code[name] = hashlib.sha256(payload).hexdigest()
        code_dir = folder / 'code'
        code_dir.mkdir(exist_ok=True)
        with (code_dir / name).open('xb') as stream:
            stream.write(payload)
    document['code_sha256'] = code
    if (folder / 'input.json').exists():
        document['input_file_sha256'] = hashlib.sha256((folder / 'input.json').read_bytes()).hexdigest()
    local.write_json(folder / 'result.json', document)
    print(folder / 'result.json')
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
