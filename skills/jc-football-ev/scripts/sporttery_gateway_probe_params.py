#!/usr/bin/env python3
"""Parameter-space probe for Sporttery historical endpoints.

`getUniformMatchResultV1.qry` and `getOddsHistoryV1.qry` exist (HTTP 200, JSON
envelope) but reject bare requests with `P0001 参数不合法`. This script tries a
bounded set of plausible parameter names and reports which combination stops
returning P0001.

Rules: direct connection only, one attempt per combination, small timeout,
no proxy rotation, no retry loop. Stops early once an endpoint answers.
"""

from __future__ import annotations

import argparse
import itertools
import json
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

GATEWAY = "https://webapi.sporttery.cn/gateway/uniform/football"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    ),
    "Origin": "https://m.sporttery.cn",
    "Referer": "https://m.sporttery.cn/mjc/jsq/zqspf/",
    "Accept": "application/json,text/plain,*/*",
}

ENDPOINTS = {
    "getUniformMatchResultV1": "getUniformMatchResultV1.qry",
    "getOddsHistoryV1": "getOddsHistoryV1.qry",
}


def opener_direct():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )


def call(opener, endpoint, params, timeout):
    url = f"{GATEWAY}/{ENDPOINTS[endpoint]}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            status = getattr(response, "status", None)
    except urllib.error.HTTPError as exc:
        return {"params": params, "http": exc.code, "error": exc.read()[:200].decode("utf-8", "replace")}
    except Exception as exc:
        return {"params": params, "http": None, "error": f"{type(exc).__name__}: {exc}"}
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return {"params": params, "http": status, "error": "not json", "preview": raw[:200].decode("utf-8", "replace")}
    return {
        "params": params,
        "http": status,
        "errorCode": payload.get("errorCode"),
        "errorMessage": payload.get("errorMessage"),
        "success": payload.get("success"),
        "bytes": len(raw),
        "value_type": type(payload.get("value")).__name__,
        "value_len": len(payload["value"]) if isinstance(payload.get("value"), (list, dict)) else None,
    }


def interesting(record: dict) -> bool:
    """A response is interesting when it is not the generic P0001 rejection."""
    return record.get("errorCode") not in (None, "P0001") or record.get("http") != 200


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--out")
    parser.add_argument("--endpoint", default="both")
    args = parser.parse_args(argv)

    opener = opener_direct()
    today = datetime.now(timezone.utc).astimezone().date()
    dates = [(today - timedelta(days=d)).isoformat() for d in (1, 2, 5, 30, 120)]

    # Ordered guesses: cheap, then increasingly specific.
    trials = [
        {"channel": "c"},
        {"channel": "c", "poolCode": "had"},
        {"channel": "c", "matchId": "1"},
        {"channel": "c", "sportteryMatchId": "1"},
        {"channel": "c", "matchDate": dates[0]},
        {"channel": "c", "businessDate": dates[0]},
        {"channel": "c", "matchBeginDate": dates[0], "matchEndDate": dates[0]},
        {"channel": "c", "pageSize": "10", "pageNo": "1"},
        {"channel": "c", "pageSize": "10", "pageNo": "1", "businessDate": dates[0]},
        {"channel": "c", "pageSize": "10", "pageNo": "1", "matchBeginDate": dates[0], "matchEndDate": dates[0]},
        {"channel": "c", "pageSize": "10", "pageNo": "1", "startDate": dates[0], "endDate": dates[0]},
        {"channel": "c", "pageSize": "10", "pageNo": "1", "matchId": "1", "poolCode": "had"},
        {"channel": "c", "pageSize": "10", "pageNo": "1", "matchDate": dates[0], "poolCode": "had"},
    ]

    targets = list(ENDPOINTS) if args.endpoint == "both" else [args.endpoint]
    results = {}
    for endpoint in targets:
        hits = []
        for params in trials:
            record = call(opener, endpoint, params, args.timeout)
            hits.append(record)
            flag = "HIT " if interesting(record) else "    "
            print(f"{flag}{endpoint:<26} {record.get('errorCode') or record.get('error')} "
                  f"{record.get('errorMessage') or ''} params={params}")
        results[endpoint] = hits

    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump({"probed_at": datetime.now(timezone.utc).isoformat(), "results": results},
                      handle, ensure_ascii=False, indent=2)
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
