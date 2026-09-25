#!/usr/bin/env python3
"""Fetch live China Sporttery football odds without using system proxies."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


API_URL = "https://webapi.sporttery.cn/gateway/uniform/football/getMatchCalculatorV1.qry"
DEFAULT_POOL_CODES = "hhad,had,crs,ttg,hafu"
SOURCE_PAGES = {
    "SPF_RQSPF": "https://m.sporttery.cn/mjc/jsq/zqspf/",
    "BF": "https://m.sporttery.cn/mjc/jsq/zqbf/",
    "ZJQ": "https://m.sporttery.cn/mjc/jsq/zqzjq/",
    "BQC": "https://m.sporttery.cn/mjc/jsq/zqbqc/",
    "HHGG": "https://m.sporttery.cn/mjc/jsq/zqhhgg/",
}
CSV_HEADER = [
    "date",
    "match_id",
    "match",
    "home",
    "away",
    "play",
    "handicap",
    "outcome",
    "sporttery_sp",
    "signana_prob",
    "polymarket_raw_prob",
    "opta_prob",
    "elo_prob",
    "bookmaker_consensus_prob",
    "poisson_prob",
    "xg_model_prob",
    "manual_prob",
    "news_adjustment",
    "lineup_adjustment",
    "market_movement_adjustment",
    "is_single_allowed",
    "single_marker_source",
    "is_pass_allowed",
    "allowed_pass_types",
    "probability_source",
    "notes",
]

POOL_TO_PLAY = {
    "HAD": "SPF",
    "HHAD": "RQSPF",
    "CRS": "BF",
    "TTG": "ZJQ",
    "HAFU": "BQC",
}

POOL_TO_FAMILY = {
    "HAD": "sporttery_spf",
    "HHAD": "sporttery_rqspf",
    "CRS": "sporttery_exact_score",
    "TTG": "sporttery_total_goals",
    "HAFU": "sporttery_half_full",
}

POOL_SEMANTICS = {
    "HAD": ("full_time", "90分钟含伤停补时，不含加时和点球"),
    "HHAD": ("full_time", "90分钟含伤停补时；按现场固定整数让球结算"),
    "CRS": ("full_time", "90分钟含伤停补时的31个官方比分结果"),
    "TTG": ("full_time", "90分钟含伤停补时的精确总进球档"),
    "HAFU": ("half_and_full_time", "上半场结果与90分钟结果组合"),
}

OUTCOMES = {
    "HAD": [("h", "主胜"), ("d", "平"), ("a", "客胜")],
    "HHAD": [("h", "让胜"), ("d", "让平"), ("a", "让负")],
    "TTG": [(f"s{i}", str(i)) for i in range(7)] + [("s7", "7+")],
    "HAFU": [
        ("hh", "胜胜"),
        ("hd", "胜平"),
        ("ha", "胜负"),
        ("dh", "平胜"),
        ("dd", "平平"),
        ("da", "平负"),
        ("ah", "负胜"),
        ("ad", "负平"),
        ("aa", "负负"),
    ],
    "CRS": [
        ("s01s00", "1:0"),
        ("s02s00", "2:0"),
        ("s02s01", "2:1"),
        ("s03s00", "3:0"),
        ("s03s01", "3:1"),
        ("s03s02", "3:2"),
        ("s04s00", "4:0"),
        ("s04s01", "4:1"),
        ("s04s02", "4:2"),
        ("s05s00", "5:0"),
        ("s05s01", "5:1"),
        ("s05s02", "5:2"),
        ("s1sh", "胜其它"),
        ("s00s00", "0:0"),
        ("s01s01", "1:1"),
        ("s02s02", "2:2"),
        ("s03s03", "3:3"),
        ("s1sd", "平其它"),
        ("s00s01", "0:1"),
        ("s00s02", "0:2"),
        ("s01s02", "1:2"),
        ("s00s03", "0:3"),
        ("s01s03", "1:3"),
        ("s02s03", "2:3"),
        ("s00s04", "0:4"),
        ("s01s04", "1:4"),
        ("s02s04", "2:4"),
        ("s00s05", "0:5"),
        ("s01s05", "1:5"),
        ("s02s05", "2:5"),
        ("s1sa", "负其它"),
    ],
}


@dataclass
class FetchResult:
    raw: dict
    target_date: str
    rows: list[dict[str, str]]


def tomorrow_shanghai() -> str:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return (now.date() + timedelta(days=1)).isoformat()


def build_opener(allow_proxy: bool, context: ssl.SSLContext) -> urllib.request.OpenerDirector:
    https_handler = urllib.request.HTTPSHandler(context=context)
    if allow_proxy:
        return urllib.request.build_opener(https_handler)
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), https_handler)


def clear_proxy_env() -> None:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(key, None)


def verify_source_pages(timeout: int, allow_proxy: bool) -> dict[str, str]:
    # ProxyHandler({}) also bypasses macOS system proxies without mutating the
    # caller's environment (other, non-Sporttery sources may need that proxy).
    context = ssl.create_default_context()
    opener = build_opener(allow_proxy, context)
    statuses: dict[str, str] = {}
    for name, url in SOURCE_PAGES.items():
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                response.read(256)
                statuses[name] = str(getattr(response, "status", "ok"))
        except Exception as exc:  # Page checks are diagnostics; odds API remains authoritative.
            statuses[name] = f"error:{type(exc).__name__}"
    return statuses


def fetch_json(pool_codes: str, channel: str, timeout: int, allow_proxy: bool, *, receipt=None) -> dict:
    # Keep proxy policy scoped to this opener; never fall back to a proxy.
    query = urllib.parse.urlencode({"channel": channel, "poolCode": pool_codes})
    url = f"{API_URL}?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
            ),
            "Origin": "https://m.sporttery.cn",
            "Referer": "https://m.sporttery.cn/mjc/jsq/zqspf/",
            "Accept": "application/json,text/plain,*/*",
        },
    )
    context = ssl.create_default_context()
    opener = build_opener(allow_proxy, context)
    requested_at = datetime.now(timezone.utc).isoformat()
    with opener.open(request, timeout=timeout) as response:
        raw_bytes = response.read()
        received_at = datetime.now(timezone.utc).isoformat()
        payload = raw_bytes.decode("utf-8")
        if receipt is not None:
            receipt.update(requested_at=requested_at, first_seen_at=received_at,
                           fetched_at=received_at, known_at=received_at, raw_text=payload,
                           raw_response_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                           http_date=response.headers.get("Date"),
                           published_at=None, time_note="HTTP Date is not quote publication time")
    return json.loads(payload)


def bool_text(value: object) -> str:
    return "true" if str(value) in {"1", "true", "True"} else "false"


def bool_any(*values: object) -> bool:
    return any(str(value) in {"1", "true", "True"} for value in values)


def single_marker_source(meta: dict, single_allowed: bool) -> str:
    return (
        f"api:bettingSingle={meta.get('bettingSingle','')};"
        f"cbtSingle={meta.get('cbtSingle','')};"
        f"single={meta.get('single','')};"
        f"blue_single_equivalent={str(single_allowed).lower()}"
    )


def pool_meta(match: dict, pool_code: str) -> dict:
    for item in match.get("poolList", []) or []:
        if item.get("poolCode", "").upper() == pool_code:
            return item
    return {}


def formulas(raw: dict, pool_code: str) -> str:
    items = ((raw.get("value") or {}).get("allUpList") or {}).get(pool_code, []) or []
    seen = []
    for item in items:
        formula = item.get("formula")
        if not formula or formula == "Single" or formula in seen:
            continue
        seen.append(formula)
    return "|".join(seen)


def trend(odds_data: dict, key: str) -> str:
    flag = odds_data.get(f"{key}f")
    if flag == "1":
        return "up"
    if flag == "-1":
        return "down"
    return "flat"


def extract_rows(raw: dict, target_date: str, date_field: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    value = raw.get("value") or {}
    for group in value.get("matchInfoList", []) or []:
        for match in group.get("subMatchList", []) or []:
            if str(match.get(date_field, "")) != target_date:
                continue
            home = match.get("homeTeamAbbName") or match.get("homeTeamAllName") or ""
            away = match.get("awayTeamAbbName") or match.get("awayTeamAllName") or ""
            match_name = f"{home} vs {away}"
            base = {
                "date": match.get("matchDate", ""),
                "match_id": match.get("matchNumStr", ""),
                "match": match_name,
                "home": home,
                "away": away,
            }
            for pool_code in ("HAD", "HHAD", "CRS", "TTG", "HAFU"):
                odds_data = match.get(pool_code.lower()) or {}
                meta = pool_meta(match, pool_code)
                if not odds_data or not meta or meta.get("poolStatus") != "Selling":
                    continue
                play = POOL_TO_PLAY[pool_code]
                handicap = odds_data.get("goalLine", "") if pool_code == "HHAD" else ""
                single_allowed_bool = bool_any(meta.get("bettingSingle"), meta.get("cbtSingle"), meta.get("single"))
                single_allowed = bool_text(single_allowed_bool)
                pass_allowed = bool_text(bool_any(
                    meta.get("bettingAllup"), meta.get("cbtAllUp"), meta.get("allUp")
                ))
                allowed = formulas(raw, pool_code)
                for key, outcome in OUTCOMES[pool_code]:
                    odds = odds_data.get(key)
                    if not odds or odds in {"--", "-"}:
                        continue
                    row = dict.fromkeys(CSV_HEADER, "")
                    row.update(base)
                    row.update(
                        {
                            "play": play,
                            "handicap": handicap,
                            "outcome": outcome,
                            "sporttery_sp": str(odds),
                            "news_adjustment": "0",
                            "lineup_adjustment": "0",
                            "market_movement_adjustment": "0",
                            "is_single_allowed": single_allowed,
                            "single_marker_source": single_marker_source(meta, single_allowed_bool),
                            "is_pass_allowed": pass_allowed,
                            "allowed_pass_types": allowed,
                            "probability_source": "sporttery_live_only",
                            "notes": (
                                f"api_update={odds_data.get('updateDate','')} {odds_data.get('updateTime','')}; "
                                f"pool={pool_code}; trend={trend(odds_data, key)}; "
                                f"matchDate={match.get('matchDate','')}; businessDate={match.get('businessDate','')}; "
                                f"poolStatus={meta.get('poolStatus','')}; bettingSingle={meta.get('bettingSingle','')}; "
                                f"cbtSingle={meta.get('cbtSingle','')}"
                            ),
                        }
                    )
                    rows.append(row)
    return rows


def _sporttery_slot(pool_code: str, key: str, outcome: str) -> str:
    if pool_code in {"HAD", "HHAD"}:
        return {"h": "home", "d": "draw", "a": "away"}[key]
    if pool_code == "TTG":
        return "7+" if key == "s7" else key.removeprefix("s")
    if pool_code == "HAFU":
        side = {"h": "home", "d": "draw", "a": "away"}
        return f"{side[key[0]]}_{side[key[1]]}"
    if pool_code == "CRS":
        other = {"s1sh": "home_other", "s1sd": "draw_other", "s1sa": "away_other"}
        if key in other:
            return other[key]
        match = key.removeprefix("s").split("s")
        return f"{int(match[0])}_{int(match[1])}" if len(match) == 2 else outcome.replace(":", "_")
    return outcome


def _kickoff(match: dict) -> str | None:
    raw_date = str(match.get("matchDate") or "")
    raw_time = str(match.get("matchTime") or match.get("sellEndTime") or "")
    if not raw_date:
        return None
    candidate = f"{raw_date}T{raw_time}" if raw_time and "T" not in raw_time else raw_date
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return parsed.isoformat()


def normalize_json(
    raw: dict,
    target_date: str,
    date_field: str = "matchDate",
    *,
    fetched_at: str | None = None,
) -> dict:
    """Return canonical Sporttery events while preserving live RQSPF lines."""
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    events: list[dict] = []
    value = raw.get("value") or {}
    for group in value.get("matchInfoList", []) or []:
        for match in group.get("subMatchList", []) or []:
            if str(match.get(date_field, "")) != target_date:
                continue
            home = str(match.get("homeTeamAbbName") or match.get("homeTeamAllName") or "")
            away = str(match.get("awayTeamAbbName") or match.get("awayTeamAllName") or "")
            event_id = str(match.get("matchNumStr") or match.get("matchId") or "")
            markets: list[dict] = []
            for pool_code in ("HAD", "HHAD", "CRS", "TTG", "HAFU"):
                odds_data = match.get(pool_code.lower()) or {}
                meta = pool_meta(match, pool_code)
                if not odds_data or not meta or meta.get("poolStatus") != "Selling":
                    continue
                line: float | None = None
                semantic_status = "verified"
                if pool_code == "HHAD":
                    try:
                        line = float(odds_data.get("goalLine"))
                    except (TypeError, ValueError):
                        semantic_status = "ambiguous"
                    if line is not None and not line.is_integer():
                        semantic_status = "ambiguous"
                source_timestamp = " ".join(
                    part for part in (
                        str(odds_data.get("updateDate") or ""),
                        str(odds_data.get("updateTime") or ""),
                    ) if part
                ) or fetched_at
                outcomes = []
                for key, outcome_name in OUTCOMES[pool_code]:
                    odds = odds_data.get(key)
                    if odds in (None, "", "--", "-"):
                        continue
                    try:
                        decimal_odds = float(odds)
                    except (TypeError, ValueError):
                        continue
                    if decimal_odds <= 1:
                        continue
                    outcomes.append({
                        "token_id": f"{event_id}:{pool_code}:{key}",
                        "name": outcome_name,
                        "slot_key": _sporttery_slot(pool_code, key, outcome_name),
                        "price": decimal_odds,
                        "decimal_odds": decimal_odds,
                        "source_timestamp": source_timestamp,
                    })
                period, settlement_scope = POOL_SEMANTICS[pool_code]
                markets.append({
                    "venue": "sporttery",
                    "market_id": f"{event_id}:{pool_code}",
                    "family_id": POOL_TO_FAMILY[pool_code],
                    "market_type": POOL_TO_FAMILY[pool_code],
                    "period": period,
                    "settlement_scope": settlement_scope,
                    "line": line,
                    "semantic_status": semantic_status,
                    "status": "open",
                    "source_timestamp": source_timestamp,
                    "lineage_id": "market:sporttery",
                    "information_family": "market_consensus",
                    "uses_market_data": True,
                    "is_single_allowed": bool_any(
                        meta.get("bettingSingle"), meta.get("cbtSingle"), meta.get("single")
                    ),
                    "is_pass_allowed": bool_any(
                        meta.get("bettingAllup"), meta.get("cbtAllUp"), meta.get("allUp")
                    ),
                    "outcomes": outcomes,
                })
            events.append({
                "event_id": event_id,
                "id": event_id,
                "title": f"{home} vs {away}",
                "home": home,
                "away": away,
                "kickoff_at": _kickoff(match),
                "status": "scheduled",
                "markets": markets,
            })
    raw_sha = hashlib.sha256(
        json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "jc-prediction-input/v1",
        "role": "sporttery",
        "source": "china_sporttery_calculator_api",
        "source_timestamp": fetched_at,
        "fetched_at": fetched_at,
        "upstream_version": API_URL,
        "raw_sha256": f"sha256:{raw_sha}",
        "lineage_id": "market:sporttery",
        "information_family": "market_consensus",
        "uses_market_data": True,
        "events": events,
        "normalization_receipt": {
            "event_count": len(events),
            "market_count": sum(len(event["markets"]) for event in events),
            "token_count": sum(
                len(market["outcomes"])
                for event in events
                for market in event["markets"]
            ),
            "rqspf_live_line_required": True,
        },
    }


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADER)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch tomorrow Sporttery football odds directly, bypassing proxy.")
    parser.add_argument("--date", default=tomorrow_shanghai(), help="Target date, default tomorrow in Asia/Shanghai")
    parser.add_argument("--date-field", default="matchDate", choices=["matchDate", "businessDate"])
    parser.add_argument("--pool-codes", default=DEFAULT_POOL_CODES)
    parser.add_argument("--channel", default="m")
    parser.add_argument("--timeout", type=int, default=25)
    parser.add_argument("--out-dir", type=Path, default=Path("data"))
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--raw-json", type=Path)
    parser.add_argument("--normalized-json", type=Path)
    parser.add_argument("--allow-proxy", action="store_true", help="Allow environment proxies; default is direct/no proxy")
    parser.add_argument("--skip-page-check", action="store_true", help="Skip direct checks for the five mobile calculator pages")
    args = parser.parse_args()

    page_statuses: dict[str, str] = {}
    if not args.skip_page_check:
        page_statuses = verify_source_pages(args.timeout, args.allow_proxy)

    raw = fetch_json(args.pool_codes, args.channel, args.timeout, args.allow_proxy)
    if str(raw.get("errorCode")) != "0":
        print(f"Sporttery API error: {raw.get('errorCode')} {raw.get('errorMessage')}", file=sys.stderr)
        return 1

    rows = extract_rows(raw, args.date, args.date_field)
    csv_path = args.csv or args.out_dir / f"sporttery_slate_{args.date}.csv"
    raw_path = args.raw_json or args.out_dir / f"sporttery_raw_{args.date}.json"
    normalized_path = args.normalized_json or args.out_dir / f"sporttery_normalized_{args.date}.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    normalized_path.parent.mkdir(parents=True, exist_ok=True)
    normalized_path.write_text(
        json.dumps(
            normalize_json(raw, args.date, args.date_field),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    write_csv(csv_path, rows)

    matches = sorted({row["match_id"] + " " + row["match"] for row in rows})
    play_counts = Counter(row["play"] for row in rows)
    print(f"Direct fetch completed. target_date={args.date} rows={len(rows)} matches={len(matches)}")
    if page_statuses:
        print("Page checks: " + ", ".join(f"{name}={status}" for name, status in page_statuses.items()))
    print("Play rows: " + ", ".join(f"{play}={play_counts[play]}" for play in sorted(play_counts)))
    print(f"CSV: {csv_path}")
    print(f"Raw JSON: {raw_path}")
    print(f"Normalized JSON: {normalized_path}")
    for item in matches:
        print(f"- {item}")
    if not rows:
        print("No rows for target date. Check --date/--date-field or Sporttery sale schedule.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
