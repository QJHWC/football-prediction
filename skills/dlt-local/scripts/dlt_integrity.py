"""Hash an explicit research/protected-file set; never scan credential stores."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def file_hash(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def capture(root, output):
    root, output = Path(root).resolve(), Path(output).resolve()
    files = set()
    for dirname in ("reports/local_dlt", "reports/local_sporttery",
                    "skills/jc-football-ev/data/local_sporttery",
                    "skills/jc-football-ev/scripts", "skills/jc-football-ev/tests"):
        folder = root / dirname
        if not folder.exists():
            continue
        for path in folder.rglob("*"):
            if (not path.is_file() or path.is_symlink() or path == output or
                    "__pycache__" in path.parts or
                    any(word in path.name.lower() for word in ("credential", "secret", ".env", "api_key"))):
                continue
            if path.suffix in {".py", ".json", ".jsonl", ".md", ".csv", ".txt", ".html", ".raw", ".pdf", ".png", ".jpg", ".bin"}:
                files.add(path)
    manifest = {"scope": "Explicit DLT history and local football code/reports/ledger; no credential files",
                "files": {str(p.relative_to(root)): file_hash(p) for p in sorted(files)}}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, indent=2)
    return {"captured": len(files), "manifest": str(output)}


def verify(root, manifest_path):
    root = Path(root).resolve()
    manifest = json.loads(Path(manifest_path).read_text())
    changed, missing = [], []
    for name, expected in manifest["files"].items():
        path = root / name
        if not path.is_file():
            missing.append(name)
        elif file_hash(path) != expected:
            changed.append(name)
    return {"checked": len(manifest["files"]), "changed": changed, "missing": missing,
            "unchanged": not changed and not missing}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "verify"))
    parser.add_argument("root")
    parser.add_argument("manifest")
    args = parser.parse_args()
    result = capture(args.root, args.manifest) if args.action == "capture" else verify(args.root, args.manifest)
    print(json.dumps(result, ensure_ascii=False))
