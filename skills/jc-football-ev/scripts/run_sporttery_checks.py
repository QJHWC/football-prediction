#!/usr/bin/env python3
"""Run only the local Sporttery tests with process/network/write audit guards."""

import argparse
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--result', type=Path, help='New engineering result file (never a business ledger)')
    parser.add_argument('--pattern', default='test_sporttery*.py')
    args = parser.parse_args()
    skill = Path(__file__).resolve().parents[1]
    project = skill.parents[1]
    protected = [project / 'reports/local_sporttery', skill / 'data/local_sporttery']
    baseline = {str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest()
                for folder in protected for p in folder.rglob('*') if p.is_file()}
    if args.result:
        result_path = args.result.resolve()
        if result_path.exists() or any(result_path.is_relative_to(p) for p in protected):
            raise ValueError('result must be a new non-business artifact')
        result_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        result_path = None
    sys.dont_write_bytecode = True
    scratch = tempfile.TemporaryDirectory(prefix='sporttery-guarded-')
    allowed = Path(scratch.name).resolve()
    tempfile.tempdir = str(allowed)
    violations = []

    def resolve(value, dir_fd=None):
        path = Path(os.fsdecode(value))
        if not path.is_absolute() and isinstance(dir_fd, int) and dir_fd >= 0:
            if sys.platform == 'darwin':
                parent = fcntl.fcntl(dir_fd, 50, bytes(1024)).split(b'\0', 1)[0]
                path = Path(os.fsdecode(parent)) / path
            else:
                path = Path(os.readlink(f'/proc/self/fd/{dir_fd}')) / path
        return path.resolve()

    def deny(event):
        violations.append(event)
        raise PermissionError('Sporttery offline guard: ' + event)

    def write_target(value, dir_fd=None):
        if isinstance(value, (str, bytes, os.PathLike)):
            path = resolve(value, dir_fd)
            if not path.is_relative_to(allowed) and path != allowed and path != result_path:
                deny('write outside test scratch')

    def audit(event, values):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system', 'os.posix_spawn'):
            deny(event)
        if event == 'open':
            path, mode, flags = values
            if isinstance(path, (str, bytes)):
                resolved = resolve(path)
                if not resolved.is_relative_to(allowed):
                    from sporttery_evidence import reject_sensitive_path
                    reject_sensitive_path(resolved)
                if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    write_target(path)
        elif event in ('os.remove', 'os.rmdir', 'os.mkdir', 'os.chmod', 'os.truncate'):
            write_target(values[0], values[-1] if len(values) > 1 else None)
        elif event in ('os.rename', 'os.link'):
            write_target(values[0], values[2] if len(values) > 2 else None)
            write_target(values[1], values[3] if len(values) > 3 else None)
        elif event == 'os.symlink':
            write_target(values[1], values[2] if len(values) > 2 else None)

    sys.path.insert(0, str(skill / 'scripts'))
    # Import this pure validator before activating the hook (avoid recursive import).
    import sporttery_evidence  # noqa: F401
    sys.addaudithook(audit)
    suite = unittest.defaultTestLoader.discover(str(skill / 'tests'), pattern=args.pattern)

    def test_ids(value):
        if isinstance(value, unittest.TestSuite):
            return [name for child in value for name in test_ids(child)]
        return [value.id()]

    executed_ids = test_ids(suite)
    source_files = sorted(set((skill / 'scripts').glob('sporttery*.py')) | {
        skill / 'scripts' / name for name in ('football_models.py', 'fetch_sporttery_odds.py',
                                             'run_sporttery_checks.py', 'audit_sporttery_upgrade.py')
    })
    checked_files = source_files + sorted((skill / 'tests').glob('test_sporttery*.py')) + [
        skill / 'SKILL.md', skill / 'agents/openai.yaml', skill / 'references/local_shop_review.md',
        skill / 'references/sporttery_trust_upgrade.md', skill / 'references/sporttery_payout_rules.md']
    source_manifest = {str(p.relative_to(project)): hashlib.sha256(p.read_bytes()).hexdigest() for p in checked_files}
    for path in checked_files:
        if path.suffix == '.py':
            compile(path.read_bytes(), str(path), 'exec')
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    after = {str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest()
             for folder in protected for p in folder.rglob('*') if p.is_file()}
    report = dict(tests_run=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                  skipped=len(result.skipped), protected_files=len(baseline),
                  protected_unchanged=baseline == after, guard_violations=violations,
                  source_unchanged=all(hashlib.sha256((project / p).read_bytes()).hexdigest() == digest
                                       for p, digest in source_manifest.items()),
                  executed_tests=executed_ids,
                  tests_by_module=dict(sorted(Counter(name.split('.')[0] for name in executed_ids).items())),
                  source_manifest=source_manifest, python_syntax_checked=True,
                  generated_at=datetime.now(timezone.utc).isoformat(),
                  success=result.wasSuccessful() and baseline == after and not violations,
                  scope='offline engineering tests; no probability calibration or real-ticket reconciliation')
    report['success'] = report['success'] and report['source_unchanged']
    if result_path:
        with result_path.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in report.items() if k not in ('executed_tests', 'source_manifest')},
                     ensure_ascii=False))
    scratch.cleanup()
    return 0 if report['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
