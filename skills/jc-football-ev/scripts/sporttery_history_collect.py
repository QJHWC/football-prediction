#!/usr/bin/env python3
"""Collect the full Sporttery odds-change history for a matchId range.

`getOddsHistoryV1.qry` answers for settled matches and returns every recorded
odds update with its own `updateDate`/`updateTime`. Rows are ordered **newest
first**, so `list[-1]` is the opening quote and `list[0]` is the latest.

This is the only point-in-time source that carries Sporttery's own timestamps,
so it is the backbone of the V3.1 replay. There is no published matchId index;
matchId is monotonic in time, so the range is walked directly.

Raw payloads are appended to JSONL for audit (sha256 per response). Resumable:
a `done` sidecar records every id already attempted.

Direct connection only, fixed delay, no retry loop, no proxy rotation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

GATEWAY = "https://webapi.sporttery.cn/gateway/uniform/football"
ALL_POOLS = "had,hhad,ttg,crs,hafu"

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


def summarise(value: dict) -> dict:
    """Per-pool observation counts and the observed time span."""
    out = {"pools": {}, "opening_at": None, "latest_at": None}
    stamps = []
    for key, pool in (("had", "HAD"), ("hhad", "HHAD"), ("ttg", "TTG"),
                      ("crs", "CRS"), ("hafu", "HAFU")):
        rows = value.get(f"{key}List") or []
        if not rows:
            continue
        times = []
        for row in rows:
            stamp = f"{row.get('updateDate', '')} {row.get('updateTime', '')}".strip()
            if stamp:
                times.append(stamp)
        out["pools"][pool] = {"observations": len(rows), "first": min(times) if times else None,
                              "last": max(times) if times else None}
        stamps.extend(times)
    if stamps:
        out["opening_at"] = min(stamps)
        out["latest_at"] = max(stamps)
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int, default=2_030_000)
    parser.add_argument("--stop", type=int, default=2_043_300)
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument("--out-dir", default="reports/research/v3.1_sporttery_replay/odds_history")
    parser.add_argument("--max-requests", type=int, default=0)
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "raw_history.jsonl"
    meta_path = out_dir / "match_index.jsonl"
    done_path = out_dir / "done_ids.txt"

    done: set[int] = set()
    if done_path.exists():
        done = {int(line) for line in done_path.read_text().split() if line.strip()}

    opener = opener_direct()
    ids = [i for i in range(args.start, args.stop) if i not in done]
    print(f"range {args.start}..{args.stop - 1}  already done={len(done)}  to fetch={len(ids)}")
    if args.max_requests:
        ids = ids[: args.max_requests]
        print(f"capped to {len(ids)} requests")

    hits = misses = errors = 0
    started = time.time()
    # line-buffered so an interrupted run keeps everything it already fetched
    with open(raw_path, "a", encoding="utf-8", buffering=1) as raw_out, \
            open(meta_path, "a", encoding="utf-8", buffering=1) as meta_out, \
            open(done_path, "a", encoding="utf-8", buffering=1) as done_out:
        for index, match_id in enumerate(ids, 1):
            url = f"{GATEWAY}/getOddsHistoryV1.qry?" + urllib.parse.urlencode(
                {"matchId": str(match_id), "poolCode": ALL_POOLS}
            )
            request = urllib.request.Request(url, headers=HEADERS)
            try:
                with opener.open(request, timeout=args.timeout) as response:
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                errors += 1
                meta_out.write(json.dumps({"match_id": match_id, "error": f"http_{exc.code}"}) + "\n")
                done_out.write(f"{match_id}\n")
                time.sleep(args.delay)
                continue
            except Exception as exc:
                errors += 1
                meta_out.write(json.dumps({"match_id": match_id, "error": type(exc).__name__}) + "\n")
                done_out.write(f"{match_id}\n")
                time.sleep(args.delay)
                continue

            digest = hashlib.sha256(raw).hexdigest()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                errors += 1
                meta_out.write(json.dumps({"match_id": match_id, "error": "not_json"}) + "\n")
                done_out.write(f"{match_id}\n")
                time.sleep(args.delay)
                continue

            value = payload.get("value") or {}
            info = summarise(value)
            if not info["pools"]:
                misses += 1
                meta_out.write(json.dumps({"match_id": match_id, "hit": False}) + "\n")
                done_out.write(f"{match_id}\n")
                time.sleep(args.delay)
                continue

            hits += 1
            fetched_at = datetime.now(timezone.utc).isoformat()
            raw_out.write(json.dumps({"match_id": match_id, "fetched_at": fetched_at,
                                      "raw_sha256": digest, "payload": payload},
                                     ensure_ascii=False) + "\n")
            record = {
                "match_id": match_id,
                "hit": True,
                "home": value.get("homeTeamAbbName"),
                "away": value.get("awayTeamAbbName"),
                "home_id": value.get("homeTeamId"),
                "away_id": value.get("awayTeamId"),
                "league": value.get("leagueAbbName"),
                "league_id": value.get("leagueId"),
                "opening_at": info["opening_at"],
                "latest_at": info["latest_at"],
                "pools": info["pools"],
                "single": {row.get("poolCode"): row.get("single")
                           for row in (value.get("singleList") or [])},
                "raw_sha256": digest,
                "fetched_at": fetched_at,
            }
            meta_out.write(json.dumps(record, ensure_ascii=False) + "\n")
            done_out.write(f"{match_id}\n")

            if index % 25 == 0 or index == len(ids):
                elapsed = time.time() - started
                rate = index / elapsed if elapsed else 0
                remaining = (len(ids) - index) / rate if rate else 0
                print(f"  {index}/{len(ids)} hits={hits} miss={misses} err={errors} "
                      f"{rate:.2f} req/s eta={remaining/60:.0f}min", flush=True)
            time.sleep(args.delay)

    print(f"\ndone. hits={hits} misses={misses} errors={errors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
