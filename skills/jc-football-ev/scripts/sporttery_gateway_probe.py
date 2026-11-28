#!/usr/bin/env python3
"""Probe China Sporttery gateway endpoints for historical data availability.

Read-only diagnostic. Direct connection only (ProxyHandler({})), single attempt
per endpoint, short timeout, no retry storms, no proxy rotation.

Prints a compact inventory: HTTP status, response code, whether the payload is
JSON, top-level keys, and (if a data container is found) row count plus the
field names of the first row. Never writes credentials; never prints cookies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

GATEWAY = "https://webapi.sporttery.cn/gateway/uniform/football"

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
)

HEADERS = {
    "User-Agent": UA,
    "Origin": "https://m.sporttery.cn",
    "Referer": "https://m.sporttery.cn/mjc/jsq/zqspf/",
    "Accept": "application/json,text/plain,*/*",
}

# name -> (path, params)
CANDIDATES = {
    "getMatchCalculatorV1": ("getMatchCalculatorV1.qry", {"channel": "c", "poolCode": "had"}),
    "getUniformMatchResultV1": ("getUniformMatchResultV1.qry", {"channel": "c"}),
    "getFixedBonusV1": ("getFixedBonusV1.qry", {"channel": "c"}),
    "getOddsHistoryV1": ("getOddsHistoryV1.qry", {"channel": "c"}),
}


def opener_direct() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )


def probe(name: str, path: str, params: dict, timeout: int, opener) -> dict:
    url = f"{GATEWAY}/{path}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers=HEADERS)
    record = {
        "endpoint": name,
        "path": path,
        "params": params,
        "url": url,
        "attempted_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            record["http_status"] = getattr(response, "status", None)
            record["bytes"] = len(raw)
            record["sha256"] = hashlib.sha256(raw).hexdigest()
            record["content_type"] = response.headers.get("Content-Type")
    except urllib.error.HTTPError as exc:
        record["http_status"] = exc.code
        body = exc.read()[:400]
        record["error_body_preview"] = body.decode("utf-8", "replace")
        record["ok"] = False
        return record
    except Exception as exc:
        record["http_status"] = None
        record["exception"] = f"{type(exc).__name__}: {exc}"
        record["ok"] = False
        return record

    text = raw.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        record["json"] = False
        record["text_preview"] = text[:400]
        record["ok"] = False
        return record

    record["json"] = True
    record["top_level_keys"] = sorted(payload.keys()) if isinstance(payload, dict) else None
    if isinstance(payload, dict):
        for key in ("errorCode", "errorMessage", "success", "value", "data"):
            if key in payload:
                value = payload[key]
                record[f"field_{key}"] = (
                    value if not isinstance(value, (dict, list)) else f"<{type(value).__name__} len={len(value)}>"
                )
    # Find the first list of dicts to report shape.
    shape = find_container(payload)
    if shape:
        record["container_path"] = shape[0]
        record["container_rows"] = shape[1]
        record["row_fields"] = shape[2]
    record["ok"] = True
    return record


def find_container(payload, path=""):
    """Return (path, row_count, sorted field names) for the largest list of dicts."""
    best = None
    if isinstance(payload, dict):
        for key, value in payload.items():
            found = find_container(value, f"{path}.{key}" if path else key)
            if found and (best is None or found[1] > best[1]):
                best = found
    elif isinstance(payload, list):
        dicts = [item for item in payload if isinstance(item, dict)]
        if dicts:
            fields = sorted({k for item in dicts for k in item.keys()})
            best = (path, len(dicts), fields)
    return best


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument("--out", help="write full JSON report here")
    parser.add_argument("--only", help="comma separated endpoint names")
    args = parser.parse_args(argv)

    names = list(CANDIDATES)
    if args.only:
        wanted = {n.strip() for n in args.only.split(",")}
        names = [n for n in names if n in wanted]

    opener = opener_direct()
    results = []
    for name in names:
        path, params = CANDIDATES[name]
        record = probe(name, path, params, args.timeout, opener)
        results.append(record)
        status = record.get("http_status")
        if not record.get("ok"):
            reason = record.get("exception") or record.get("error_body_preview") or record.get("text_preview")
            print(f"[FAIL] {name:<26} status={status} {str(reason)[:120]}")
            continue
        print(
            f"[OK]   {name:<26} status={status} bytes={record['bytes']} "
            f"errorCode={record.get('field_errorCode')!r} rows={record.get('container_rows')} "
            f"at={record.get('container_path') or '-'}"
        )

    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump({"probed_at": datetime.now(timezone.utc).isoformat(), "results": results},
                      handle, ensure_ascii=False, indent=2)
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
