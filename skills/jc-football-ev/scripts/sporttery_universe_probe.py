#!/usr/bin/env python3
"""Sample the Sporttery matchId space to map the historical odds universe.

`getOddsHistoryV1.qry?matchId=<id>&poolCode=<pool>` answers for settled matches
too, but there is no published matchId index. matchId is monotonic in time, so a
bounded strided sample gives the real date coverage, the fraction of ids that
still carry odds history, and the earliest reachable date.

Direct connection only. Politeness: fixed small delay, one attempt per id, hard
cap on requests. No proxy rotation, no retry loop.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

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


def opener_direct():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )


def odds_history(opener, match_id, pool, timeout):
    url = f"{GATEWAY}/getOddsHistoryV1.qry?" + urllib.parse.urlencode(
        {"matchId": str(match_id), "poolCode": pool}
    )
    with opener.open(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def describe(payload, pool):
    value = payload.get("value") or {}
    rows = value.get(f"{pool}List") or []
    if not rows:
        return None
    stamps = sorted(
        f"{row.get('updateDate', '')} {row.get('updateTime', '')}".strip() for row in rows
    )
    return {
        "home": value.get("homeTeamAbbName"),
        "away": value.get("awayTeamAbbName"),
        "league": value.get("leagueAbbName"),
        "league_id": value.get("leagueId"),
        "observations": len(rows),
        "first_observed": stamps[0],
        "last_observed": stamps[-1],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int, default=1_980_000)
    parser.add_argument("--stop", type=int, default=2_043_100)
    parser.add_argument("--step", type=int, default=5_000)
    parser.add_argument("--pool", default="had")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--delay", type=float, default=0.4)
    parser.add_argument("--out")
    args = parser.parse_args(argv)

    opener = opener_direct()
    ids = list(range(args.start, args.stop, args.step))
    hits, misses, errors = [], [], []
    print(f"sampling {len(ids)} ids, step={args.step}, pool={args.pool}")
    for index, match_id in enumerate(ids, 1):
        try:
            payload = odds_history(opener, match_id, args.pool, args.timeout)
        except urllib.error.HTTPError as exc:
            errors.append({"match_id": match_id, "http": exc.code})
            time.sleep(args.delay)
            continue
        except Exception as exc:
            errors.append({"match_id": match_id, "error": f"{type(exc).__name__}"})
            time.sleep(args.delay)
            continue
        info = describe(payload, args.pool)
        if info:
            info["match_id"] = match_id
            hits.append(info)
            print(
                f"  [{index:>3}/{len(ids)}] HIT {match_id} {info['first_observed'][:10]}.."
                f"{info['last_observed'][:10]} n={info['observations']:>3} "
                f"{info['league']} {info['home']} vs {info['away']}"
            )
        else:
            misses.append(match_id)
        time.sleep(args.delay)

    print(f"\nhits={len(hits)} misses={len(misses)} errors={len(errors)}")
    if hits:
        dates = sorted(h["first_observed"][:10] for h in hits if h["first_observed"])
        print(f"earliest observed: {dates[0]}   latest observed: {dates[-1]}")
        print(f"observation count: min={min(h['observations'] for h in hits)} "
              f"max={max(h['observations'] for h in hits)} "
              f"mean={sum(h['observations'] for h in hits)/len(hits):.1f}")

    if args.out:
        payload = {
            "probed_at": datetime.now(timezone.utc).isoformat(),
            "pool": args.pool,
            "start": args.start,
            "stop": args.stop,
            "step": args.step,
            "hits": hits,
            "misses": misses,
            "errors": errors,
        }
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
