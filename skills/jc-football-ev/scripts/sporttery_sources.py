"""Provenance registry: what each number is, and how independent it really is.

The project has one hard rule that this module exists to enforce mechanically:
**two prices are not two opinions when they come from the same aggregator.**
Bookmaker ids Pinnacle/Bet365/Betfair all arrive through a single third-party
aggregator, so they must be recorded as one source family, not three independent
ones.  A report that counts them as three confirmations is a fabrication of
evidence, and this registry makes that mistake detectable instead of invisible.

Each source record answers, in machine-checkable form:

* ``kind`` - official / aggregator / academic / publisher / model
* ``domain`` - which data domain it feeds (club / international / sporttery_live)
* ``transports`` - how the data physically arrives, which is what determines
  independence (two bookmakers behind one transport are one observation channel)
* ``independence_group`` - sources sharing this string are NOT independent
* ``freshness`` - declared cadence plus the timestamp of the data actually used
* ``markets`` - which markets the source publishes, so a missing market is a
  recorded absence rather than a silent imitation

Nothing here fetches, prices, or writes a ledger.  It is an audit surface.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

__all__ = [
    "INDEPENDENCE_RULES",
    "SPORTTERY_LIVE_RULES",
    "DEFAULT_REGISTRY",
    "registry",
    "independence_report",
    "freshness_report",
    "market_coverage",
    "audit",
]

INDEPENDENCE_RULES = [
    "Two sources are independent only when their independence_group differs.",
    "Bookmakers forwarded by one aggregator share one independence_group.",
    "A model that consumes a source's prices is not independent of that source.",
    "A shadow/self-built model is not evidence about the market, and vice versa.",
]
"""Stated once, so every downstream report can cite one rule instead of a vibe."""

SPORTTERY_LIVE_RULES = [
    "Sporttery prices must be fetched directly from the official domain, bypassing "
    "any system or environment proxy.",
    "A local saved snapshot is a historical record, never a live quote.",
    "If the official fetch fails, report the failure; do not substitute a third-party "
    "price or a cached value and call it official.",
]
"""The live-price contract.  Violations are defects, not workarounds."""


def _record(source_id, *, name, kind, domain, transports, independence_group,
            url, license_note, freshness_hours=None, markets=(), notes=""):
    return {
        "source_id": source_id,
        "name": name,
        "kind": kind,
        "domain": domain,
        "transports": list(transports),
        "independence_group": independence_group,
        "url": url,
        "license_note": license_note,
        "freshness_hours": freshness_hours,
        "markets": list(markets),
        "notes": notes,
    }


DEFAULT_REGISTRY = [
    _record(
        "sporttery_official", name="中国体育彩票（竞彩）官方接口",
        kind="official", domain="sporttery_live",
        transports=("direct_https_no_proxy",),
        independence_group="sporttery_official",
        url="https://webapi.sporttery.cn",
        license_note="Public match/odds endpoints; sales-status and SP must be read from the official service only.",
        freshness_hours=24,
        markets=("SPF", "RQSPF", "BQC", "ZJQ", "BF", "TGG"),
        notes="The only admissible source for live SP, handicap and sales state. Never proxied.",
    ),
    _record(
        "football_data_club", name="football-data.co.uk 俱乐部联赛结果与收盘赔率",
        kind="publisher", domain="club",
        transports=("direct_https",),
        independence_group="football_data_club",
        url="https://www.football-data.co.uk/mmz4281/",
        license_note="Free for research use; contains closing 1X2 prices and half-time scores.",
        freshness_hours=None,
        markets=("1X2_close", "OU2.5", "HT_score"),
        notes="Publishes no xG column: any 'xG' feature built from it would be a proxy and must be labelled as one.",
    ),
    _record(
        "football_data_worldcup2026", name="football-data.co.uk 国家队结果与平均收盘赔率",
        kind="publisher", domain="international",
        transports=("direct_https",),
        independence_group="football_data_worldcup2026",
        url="https://www.football-data.co.uk/",
        license_note="Free for research use; average close price plus optional xG columns.",
        freshness_hours=None,
        markets=("1X2_avg_close", "xG"),
        notes="Coverage is sparse (hundreds of matches, not tens of thousands) and must be reported as such.",
    ),
    _record(
        "international_results", name="国家队历史赛果（含赛事分类与 90 分钟可靠性标记）",
        kind="publisher", domain="international",
        transports=("direct_https",),
        independence_group="international_results",
        url="https://github.com/martj42/international_results",
        license_note="CC0 public-domain results; no prices.",
        freshness_hours=None,
        markets=(),
        notes="Source of the label reliability allowlist; carries no market prices at all.",
    ),
    _record(
        "api_football_aggregator", name="API-Football（聚合器，转发多家博彩公司）",
        kind="aggregator", domain="sporttery_live",
        transports=("single_aggregator_api",),
        independence_group="api_football_aggregator",
        url="https://www.api-football.com",
        license_note="Paid/seeded aggregator; every bookmaker id arrives through this one transport.",
        freshness_hours=6,
        markets=("1X2", "OU", "AH", "BTS"),
        notes="Pinnacle(id 4), Bet365(8) and Betfair(3) all arrive through this aggregator, "
              "so they are ONE observation channel and must never be counted as three independent confirmations.",
    ),
    _record(
        "v3_self_model", name="V3 自建模型（Poisson / Dixon-Coles / Elo / KNN / RF）",
        kind="model", domain="research",
        transports=("local_computation",),
        independence_group="v3_self_model",
        url="",
        license_note="First-party code; reproducible from stored artifacts.",
        freshness_hours=None,
        markets=("1X2", "HTFT_nine_cell"),
        notes="Independent of the sporttery price feed only when it is not fitted on those prices. "
              "Currently SHADOW: never purchase-eligible.",
    ),
    _record(
        "v3_fusion", name="V3 融合模型（市场 + 自建模型凸组合）",
        kind="model", domain="research",
        transports=("local_computation",),
        independence_group="v3_self_model",
        url="",
        license_note="First-party code.",
        freshness_hours=None,
        markets=("1X2",),
        notes="Consumes market prices, therefore NOT independent of the market baseline. "
              "Shares an independence group with v3_self_model to make that explicit.",
    ),
]


def registry(records=None) -> dict:
    """Validate and index a source registry."""
    records = DEFAULT_REGISTRY if records is None else records
    by_id = {}
    for record in records:
        for key in ("source_id", "name", "kind", "domain", "independence_group"):
            if not record.get(key):
                raise ValueError(f"SOURCE_FIELD_MISSING:{key}")
        if record["source_id"] in by_id:
            raise ValueError("DUPLICATE_SOURCE_ID:" + record["source_id"])
        by_id[record["source_id"]] = dict(record)
    groups = {}
    for record in by_id.values():
        groups.setdefault(record["independence_group"], []).append(record["source_id"])
    return {
        "sources": by_id,
        "independence_groups": {group: sorted(ids) for group, ids in sorted(groups.items())},
        "rules": list(INDEPENDENCE_RULES),
        "sporttery_live_rules": list(SPORTTERY_LIVE_RULES),
        "n_sources": len(by_id),
        "n_groups": len(groups),
    }


def independence_report(source_ids, records=None) -> dict:
    """Are the cited sources really independent of each other?

    ``effective_n`` is the number of distinct transports behind the citation, which
    is the honest count of independent observations.  A caller that cites three
    bookmakers from one aggregator gets ``effective_n = 1`` and an explicit
    ``downgraded`` list, rather than an inflated sample.
    """
    reg = registry(records)
    unknown = [sid for sid in source_ids if sid not in reg["sources"]]
    if unknown:
        raise ValueError("UNKNOWN_SOURCE:" + ",".join(sorted(unknown)))
    cited = [reg["sources"][sid] for sid in source_ids]
    groups = {record["independence_group"] for record in cited}
    transports = {tuple(record["transports"]) for record in cited}
    collapsed = sorted(
        {group for group in groups
         if len([r for r in cited if r["independence_group"] == group]) > 1}
    )
    return {
        "cited": sorted(source_ids),
        "n_cited": len(cited),
        "effective_n": len(groups),
        "independent": len(groups) == len(cited),
        "collapsed_groups": collapsed,
        "distinct_transports": len(transports),
        "downgraded": [sid for sid in sorted(source_ids)
                       if reg["sources"][sid]["independence_group"] in collapsed],
        "interpretation": ("effective_n counts distinct independence groups: sources sharing "
                           "one aggregator or one model are a single observation channel"),
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def freshness_report(source_ids, *, fetched_at=None, now=None, records=None) -> dict:
    """Is each cited source's data inside its declared cadence?"""
    reg = registry(records)
    now = now or _utc_now()
    now = _parse(now) if not isinstance(now, datetime) else now
    out = {}
    stale = []
    unknown = []
    for sid in source_ids:
        if sid not in reg["sources"]:
            raise ValueError("UNKNOWN_SOURCE:" + sid)
        record = reg["sources"][sid]
        stamp = _parse((fetched_at or {}).get(sid)) if isinstance(fetched_at, dict) else None
        hours = record.get("freshness_hours")
        if hours is None:
            out[sid] = {"status": "no_cadence_declared", "age_hours": None,
                        "freshness_hours": None, "fetched_at": stamp.isoformat() if stamp else None}
            continue
        if stamp is None:
            out[sid] = {"status": "unknown_fetch_time", "age_hours": None,
                        "freshness_hours": hours, "fetched_at": None}
            unknown.append(sid)
            continue
        age = (now - stamp) / timedelta(hours=1)
        status = "fresh" if age <= hours else "stale"
        out[sid] = {"status": status, "age_hours": round(age, 3),
                    "freshness_hours": hours, "fetched_at": stamp.isoformat()}
        if status == "stale":
            stale.append(sid)
    return {"sources": out, "stale": stale, "unknown_fetch_time": unknown,
            "as_of": now.isoformat(),
            "status": "fail" if stale else "pass",
            "note": "A source with no declared cadence cannot be called fresh."}


def market_coverage(required, source_ids, records=None) -> dict:
    """Which required markets are published by at least one cited source?"""
    reg = registry(records)
    covered = {}
    for market in required:
        holders = sorted(sid for sid in source_ids
                         if sid in reg["sources"] and market in reg["sources"][sid]["markets"])
        covered[market] = {"covered": bool(holders), "sources": holders}
    missing = sorted(m for m, record in covered.items() if not record["covered"])
    return {
        "required": sorted(required),
        "covered": covered,
        "missing": missing,
        "status": "complete" if not missing else "missing_markets",
        "note": "A missing market is recorded as absent; it is never imitated by another market.",
    }


def audit(*, cited_sources, required_markets=(), fetched_at=None, now=None,
          records=None) -> dict:
    """One document combining independence, freshness and market coverage."""
    return {
        "registry": registry(records),
        "independence": independence_report(cited_sources, records=records),
        "freshness": freshness_report(cited_sources, fetched_at=fetched_at, now=now,
                                      records=records),
        "coverage": market_coverage(required_markets, cited_sources, records=records),
    }


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="V3 source provenance audit")
    parser.add_argument("--cited", default="", help="comma-separated source ids")
    parser.add_argument("--markets", default="", help="comma-separated required markets")
    parser.add_argument("--out", type=Path, required=False)
    args = parser.parse_args(argv)
    cited = [part.strip() for part in args.cited.split(",") if part.strip()]
    markets = [part.strip() for part in args.markets.split(",") if part.strip()]
    document = audit(cited_sources=cited or ["sporttery_official"],
                     required_markets=markets)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        print(args.out)
    else:
        print(json.dumps(document, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
