#!/usr/bin/env python3
"""Per-family leg-level backtest using Sporttery's own prices at decision time.

The six families are answered separately, because they ask different questions:

  高进球 / 战鹰  total-goals buckets. Scored against Sporttery's own TTG prices
                 (0..7) at the decision instant, so the reference is the actual
                 market the ticket was bought at, not an outside approximation.
  2.0 / 3.0      target-odds accumulators. Only single-leg accuracy is measurable
                 from fixtures; a ticket needs the specific legs, so nothing here
                 is presented as ticket returns.
  单关           single-leg markets (SPF / RQSPF / BQC).
  半全场         nine-way joint. Now measurable against Sporttery's own HAFU
                 market, which resolves the previous "no parameters" block for
                 *reference pricing* (not for an independent model).

Everything is leg-level unless stated. A leg hit rate is NOT a ticket hit rate and
must never be quoted as one.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

HAFU_KEYS = ("hh", "hd", "ha", "dh", "dd", "da", "ah", "ad", "aa")


def load_pit(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.open(encoding="utf-8")]
    return [row for row in rows if row.get("status") == "ok"]


def representative(rows: list[dict], offset: float) -> dict[int, dict]:
    chosen: dict[int, dict] = {}
    for row in rows:
        if abs(row["offset_hours"] - offset) < 1e-9:
            chosen[row["match_id"]] = row
    return chosen


def devig_ttg(prices: dict) -> dict[str, float] | None:
    usable = {k: v for k, v in prices.items() if v}
    if len(usable) < 6:
        return None
    inverse = {k: 1.0 / v for k, v in usable.items()}
    total = sum(inverse.values())
    return {k: v / total for k, v in inverse.items()}


def devig_hafu(prices: dict) -> dict[str, float] | None:
    usable = {k: v for k, v in prices.items() if v}
    if len(usable) < 9:
        return None
    inverse = {k: 1.0 / v for k, v in usable.items()}
    total = sum(inverse.values())
    return {k: v / total for k, v in inverse.items()}


def htft_key(row: dict) -> str | None:
    if row.get("home_goals_ht") is None or row.get("away_goals_ht") is None:
        return None
    def letter(home, away):
        return "h" if home > away else "a" if home < away else "d"
    return letter(row["home_goals_ht"], row["away_goals_ht"]) + \
        letter(row["home_goals"], row["away_goals"])


def log_loss_of(scored: list[tuple[str, float]]) -> float | None:
    if not scored:
        return None
    return -sum(math.log(max(p, 1e-6)) for _, p in scored) / len(scored)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/strategy_backtest.json")
    parser.add_argument("--offset", type=float, default=0.0)
    args = parser.parse_args(argv)

    rows = representative(load_pit(Path(args.pit)), args.offset)
    fixtures = list(rows.values())
    print(f"fixtures at offset {args.offset}h: {len(fixtures)}")

    report: dict = {
        "offset_hours": args.offset,
        "n_fixtures": len(fixtures),
        "scope_note": ("leg-level only; a leg hit rate is not a ticket hit rate, "
                       "and nothing here is a return on a 1000-yuan poster ticket"),
        "families": {},
    }

    # ---- 高进球 (3 or 4 goals) and 战鹰 (2 or 3 goals) ---------------------
    ttg_rows = [row for row in fixtures if row.get("ttg_prices")]
    goals_report: dict = {"n_fixtures_with_ttg": len(ttg_rows)}
    for label, buckets in (("高进球_3_or_4", ("3", "4")), ("战鹰_2_or_3", ("2", "3"))):
        hits = 0
        model_probs = []
        for row in ttg_rows:
            total = str(row["home_goals"] + row["away_goals"])
            if total == "7" or int(total) >= 7:
                total = "7"
            if total in buckets:
                hits += 1
            model = devig_ttg(row["ttg_prices"])
            if model:
                model_probs.append(sum(model.get(b, 0.0) for b in buckets))
        hit_rate = hits / len(ttg_rows) if ttg_rows else None
        mean_model = sum(model_probs) / len(model_probs) if model_probs else None
        goals_report[label] = {
            "n": len(ttg_rows),
            "observed_hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
            "market_implied_mean_probability": round(mean_model, 4) if mean_model else None,
            "gap_observed_minus_market": (round(hit_rate - mean_model, 4)
                                          if hit_rate is not None and mean_model else None),
        }
    # bucket distribution vs market, to expose any structural bias
    dist = Counter(str(min(r["home_goals"] + r["away_goals"], 7)) for r in ttg_rows)
    market_mean = defaultdict(float)
    market_n = 0
    for row in ttg_rows:
        model = devig_ttg(row["ttg_prices"])
        if not model:
            continue
        market_n += 1
        for bucket, prob in model.items():
            market_mean[bucket] += prob
    goals_report["bucket_comparison"] = [
        {
            "goals": bucket,
            "observed_count": dist.get(bucket, 0),
            "observed_share": round(dist.get(bucket, 0) / len(ttg_rows), 4) if ttg_rows else None,
            "market_implied_share": round(market_mean[bucket] / market_n, 4) if market_n else None,
        }
        for bucket in [str(i) for i in range(8)]
    ]
    report["families"]["高进球_战鹰"] = goals_report

    # ---- 半全场 (nine-way joint) -----------------------------------------
    hafu_rows = [row for row in fixtures
                 if row.get("hafu_prices") and htft_key(row)]
    hafu_report: dict = {"n_fixtures_with_both": len(hafu_rows)}
    if hafu_rows:
        counts = Counter(htft_key(row) for row in hafu_rows)
        market = defaultdict(float)
        scored = []
        for row in hafu_rows:
            model = devig_hafu(row["hafu_prices"])
            if not model:
                continue
            key = htft_key(row)
            for k, prob in model.items():
                market[k] += prob
            scored.append((key, model.get(key, 0.0)))
        n_market = len(scored)
        hafu_report["outcome_counts"] = dict(sorted(counts.items()))
        hafu_report["market_vs_observed"] = [
            {
                "outcome": key,
                "observed_share": round(counts.get(key, 0) / len(hafu_rows), 4),
                "market_implied_share": round(market[key] / n_market, 4) if n_market else None,
            }
            for key in HAFU_KEYS
        ]
        ll = log_loss_of(scored)
        uniform_ll = math.log(9)
        hafu_report["log_loss_market"] = round(ll, 4) if ll is not None else None
        hafu_report["log_loss_uniform_reference"] = round(uniform_ll, 4)
        hafu_report["market_beats_uniform"] = bool(ll is not None and ll < uniform_ll)
        hafu_report["note"] = (
            "这是体彩自身九项盘的参考定价能力，不是自建半全场模型。"
            "独立模型仍需合格参数产物 + 样本外验证，当前未提供。"
        )
    report["families"]["半全场"] = hafu_report

    # ---- 单关 (SPF / RQSPF) ----------------------------------------------
    single = {"n": len(fixtures)}
    correct_home = 0
    market_home = 0.0
    for row in fixtures:
        probs = row["decision_prob"]
        market_home += probs[0]
        if row["result"] == "H":
            correct_home += 1
    single["home_win_rate"] = round(correct_home / len(fixtures), 4) if fixtures else None
    single["market_implied_home_rate"] = (round(market_home / len(fixtures), 4)
                                          if fixtures else None)
    single["note"] = ("单关腿的命中率与市场主胜概率直接比较；"
                      "差异在 ±3 个百分点内视为无结构性偏差，需更大样本才能定论")
    report["families"]["单关"] = single

    # ---- 2.0 / 3.0 --------------------------------------------------------
    report["families"]["2.0_3.0"] = {
        "status": "LEG_LEVEL_ONLY",
        "reason": ("2.0/3.0 是目标综合赔率，不是固定玩法。"
                   "没有票面腿组合就无法还原整票联合概率，"
                   "因此这里不输出任何整票命中率或收益率。"),
        "what_is_measurable": "单腿校准（见 decision_prob 与 market 的 log loss）",
    }

    # ---- calibration of the market itself, per family-relevant market -----
    report["market_calibration"] = {}
    for label, probs in (("SPF_home", lambda r: r["decision_prob"][0]),
                         ):
        pairs = [(probs(row), 1.0 if row["result"] == "H" else 0.0) for row in fixtures]
        pairs.sort()
        bins = []
        size = max(1, len(pairs) // 5)
        for index in range(5):
            chunk = pairs[index * size:(index + 1) * size] if index < 4 else pairs[index * size:]
            if not chunk:
                continue
            bins.append({"n": len(chunk),
                         "predicted": round(sum(p for p, _ in chunk) / len(chunk), 4),
                         "observed": round(sum(t for _, t in chunk) / len(chunk), 4)})
        report["market_calibration"][label] = bins

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(report["families"]["高进球_战鹰"], ensure_ascii=False, indent=2)[:1200])
    print(json.dumps(report["families"]["半全场"], ensure_ascii=False, indent=2)[:900])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
