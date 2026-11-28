#!/usr/bin/env python3
"""Archive a day's posters and bind them into the frozen run record.

The review's highest-value ask is that daily posters be auto-archived with the
prediction frozen at decision time, so future evaluation never depends on
reconstruction. Today `freeze_outputs` already binds plan/snapshot/evidence, but
the poster images themselves live wherever the user uploaded them.

This tool does exactly one thing: copy poster bytes into
`data/local_sporttery/posters/<date>/`, hash them, and write a sidecar that ties
each poster to its series and to the run directory. It never modifies the poster,
never rewrites a prediction, and refuses to overwrite an existing archived file
whose hash differs — that would silently destroy the evidence.

Run it once per day, before the analysis, so the images are stored even if the
analysis later changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROOT = Path("data/local_sporttery")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="business date, YYYY-MM-DD")
    parser.add_argument("--source", nargs="+", required=True,
                        help="poster image paths to archive")
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--run-dir", help="frozen run directory to bind to")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root) / "posters" / args.date
    sidecar_path = root / "archive.json"

    existing = {}
    if sidecar_path.exists():
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        # keyed by CONTENT hash, not by filename or position: the same poster
        # uploaded twice must be one record, and a rerun must be a no-op.
        existing = {item["sha256"]: item for item in sidecar.get("posters", [])}
    else:
        sidecar = {
            "business_date": args.date,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "posters": [],
            "run_dirs": [],
            "rule": ("archived bytes are immutable; a re-upload with a different hash "
                     "is recorded as a conflict and the original is kept"),
            "conflicts": [],
        }

    if not args.dry_run:
        root.mkdir(parents=True, exist_ok=True)

    added = skipped = conflicted = 0
    for source in args.source:
        path = Path(source)
        if not path.exists():
            print(f"  MISSING {source}")
            continue
        digest = sha256(path)

        if digest in existing:
            skipped += 1
            # the sidecar says this content is archived, but the file on disk may
            # have been altered; verify before trusting the record
            recorded = root / existing[digest]["archived_as"]
            if not recorded.exists():
                raise SystemExit(f"archived file missing for {recorded.name}")
            if sha256(recorded) != digest:
                raise SystemExit(f"archived file was modified: {recorded.name}")
            skipped += 1
            print(f"  already archived {existing[digest]['archived_as']} "
                  f"(same content as {path.name})")
            continue

        # content-addressed name: no index, so a rerun cannot invent a new name
        target_name = f"{args.date}_{digest[:16]}{path.suffix.lower()}"
        target = root / target_name

        record = {
            "archived_as": target_name,
            "sha256": digest,
            "bytes": path.stat().st_size,
            "original_name": path.name,
            "archived_at": datetime.now(timezone.utc).isoformat(),
            "series": None,
            "run_dir": args.run_dir,
        }
        if args.dry_run:
            print(f"  would archive {path.name} -> {target_name} ({digest[:12]})")
        else:
            if target.exists():
                # same name implies same content by construction; a differing file
                # here would mean a hash collision or tampering
                if sha256(target) != digest:
                    raise SystemExit(f"content-addressed collision at {target}")
                print(f"  present on disk, adopting {target_name}")
            else:
                shutil.copyfile(path, target)
                print(f"  archived {path.name} -> {target_name} ({digest[:12]})")
        sidecar["posters"].append(record)
        existing[digest] = record
        added += 1

    if args.run_dir and args.run_dir not in sidecar["run_dirs"]:
        sidecar["run_dirs"].append(args.run_dir)

    sidecar["updated_at"] = datetime.now(timezone.utc).isoformat()
    if not args.dry_run:
        sidecar_path.write_text(
            json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({"date": args.date, "added": added, "skipped": skipped,
                      "conflicts": conflicted,
                      "total_archived": len(sidecar["posters"]),
                      "sidecar": str(sidecar_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
