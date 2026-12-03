"""Turn poster skip numbers into de-duplicated miss streaks.

The 2026-12-02 confirmation settled a question that had been open since the
11-27 report: a poster row reading `4` means **four consecutive misses ending at
that row**, not four separate misses. Each new poster reprints only the latest
row of the streak and deletes the earlier ones, so the numbers 1, 2, 3, 4 are
four views of ONE four-period streak — never 1+2+3+4=10.

That matters twice over:

  * a naive sum inflates the miss count and pushes the hit rate down;
  * simply expanding every gap (the retired V3.2 approach that produced 81/196)
    double-counts streaks that span successive posters.

The rule implemented here: group rows into streaks per series, close a streak as
soon as a HIT settles it, and take the streak's contribution as the **maximum**
skip observed inside it rather than the sum. Streaks are identified by
`(series, start_date, end_date)` so re-reading the same poster cannot create a
duplicate.
"""

from __future__ import annotations

import datetime as _dt


def _date(value):
    if isinstance(value, _dt.date):
        return value
    return _dt.date.fromisoformat(str(value)[:10])


def build_streaks(records):
    """Group settled rows of one series into consecutive-miss streaks.

    A HIT closes any open streak. A MISS extends it. `skip_periods` on a MISS
    row says how many consecutive misses end at that row, so the streak's length
    is the largest value seen in it — not the count of rows, and not their sum.
    """
    ordered = sorted(records, key=lambda r: _date(r["record_date"]))
    streaks, open_streak = [], None
    for record in ordered:
        status = record.get("result_status")
        if status not in ("HIT", "MISS", "PENDING"):
            continue
        if status == "HIT":
            if open_streak:
                streaks.append(_close(open_streak))
                open_streak = None
            streaks.append(dict(
                skip_streak_id=f"{record['series']}|{_date(record['record_date']).isoformat()}|hit",
                series=record["series"], kind="hit",
                start_date=_date(record["record_date"]).isoformat(),
                end_date=_date(record["record_date"]).isoformat(),
                observed_rows=1, skip_periods=0, confirmed_missing=0))
            continue
        if status == "PENDING":
            continue
        skip = record.get("skip_periods")
        if open_streak is None:
            open_streak = dict(rows=[], max_skip=0, series=record["series"])
        open_streak["rows"].append(_date(record["record_date"]).isoformat())
        if isinstance(skip, int) and skip > open_streak["max_skip"]:
            open_streak["max_skip"] = skip
    if open_streak:
        streaks.append(_close(open_streak))
    return streaks


def _close(streak):
    rows = streak["rows"]
    observed = len(rows)
    longest = max(streak["max_skip"], observed)
    return dict(
        skip_streak_id=f"{streak['series']}|{rows[0]}|{rows[-1]}",
        series=streak["series"], kind="miss",
        start_date=rows[0], end_date=rows[-1],
        observed_rows=observed,
        skip_periods=longest,
        # Periods the poster proved happened but whose plan was never archived.
        confirmed_missing=max(0, longest - observed),
        observed_dates=rows)


def streak_chain_audit(records):
    """Independent second opinion on the missing count, ignoring row positions.

    `build_streaks` walks the ledger in order, so a hole in the local archive
    (a sale day that was never captured at all) could shift its answer. This
    audit reads only the printed `skip_periods` values and their local sequence:

      * the first MISS after a HIT has `skip-1` unarchived periods before it;
      * between two consecutive MISSes the printed skip must grow by at least
        one per period, so anything beyond `prev + 1` is unarchived.

    Row indices are never used, so a gap in dates cannot inflate the answer.
    Agreement between this and `build_streaks` is the minimum bar for trusting
    a corrected hit rate; agreement with an outside table is not.
    """
    by_series = {}
    for record in records:
        if record.get("result_status") not in ("HIT", "MISS"):
            continue
        by_series.setdefault(record["series"], []).append(record)
    result = {}
    for series, rows in sorted(by_series.items()):
        ordered = sorted(rows, key=lambda r: _date(r["record_date"]))
        gap, previous, problems = 0, None, []
        for record in ordered:
            if record["result_status"] == "HIT":
                previous = None
                continue
            skip = record.get("skip_periods") or 0
            if previous is None:
                if skip < 1:
                    problems.append(dict(date=_date(record["record_date"]).isoformat(),
                                         reason="skip below 1 on a MISS"))
                gap += max(0, skip - 1)
            else:
                if skip <= previous:
                    problems.append(dict(date=_date(record["record_date"]).isoformat(),
                                         reason="skip did not advance inside a streak",
                                         previous=previous, current=skip))
                gap += max(0, skip - previous - 1)
            previous = skip
        result[series] = dict(confirmed_missing=gap, problems=problems)
    total = sum(entry["confirmed_missing"] for entry in result.values())
    return dict(by_series=result, total=total,
                method=("chain audit over printed skip values only; "
                        "independent of ledger row positions"))


def cross_check(records):
    """Compare the streak walk with the chain audit; both must agree."""
    primary = summarise(records)["totals"]["confirmed_missing"]
    audit = streak_chain_audit(records)
    return dict(primary=primary, chain=audit["total"],
                agrees=primary == audit["total"],
                per_series={name: dict(streak=summarise(records)["by_series"][name]
                                       ["confirmed_missing_miss_count"],
                                       chain=entry["confirmed_missing"])
                            for name, entry in audit["by_series"].items()},
                problems={name: entry["problems"] for name, entry in audit["by_series"].items()
                          if entry["problems"]})


def summarise(records):
    """Observed vs streak-corrected totals, per series and overall.

    `observed_*` counts only rows the local ledger actually holds.
    `corrected_miss` adds the confirmed-but-unarchived misses inside each streak,
    which is the honest denominator when asking "how often has this series hit".

    Every corrected figure carries the same gross return as the observed one: a
    confirmed missing period is a MISS, so it contributes stake but no payout.
    """
    by_series = {}
    for record in records:
        by_series.setdefault(record["series"], []).append(record)

    def gross_of(rows):
        total = 0.0
        for record in rows:
            if record.get("result_status") != "HIT":
                continue
            actual = record.get("actual_gross_return_yuan")
            total += float(actual if actual is not None
                           else (record.get("advertised_gross_return_yuan") or 0))
        return total

    result, totals = {}, dict(settled=0, hit=0, miss=0, pending=0,
                              confirmed_missing=0, corrected_settled=0,
                              corrected_hit=0, observed_stake=0.0,
                              observed_gross=0.0, corrected_stake=0.0)
    for series, rows in sorted(by_series.items()):
        settled = [r for r in rows if r.get("result_status") in ("HIT", "MISS")]
        hits = sum(1 for r in settled if r["result_status"] == "HIT")
        misses = sum(1 for r in settled if r["result_status"] == "MISS")
        streaks = build_streaks(rows)
        missing = sum(s["confirmed_missing"] for s in streaks)
        gross = gross_of(settled)
        stake = float(sum(r.get("stake_yuan") or 0 for r in settled))
        corrected_count = len(settled) + missing
        # Confirmed missing periods were all MISS at the same per-period stake.
        per_period = (stake / len(settled)) if settled else 0.0
        corrected_stake = stake + missing * per_period
        corrected_net = gross - corrected_stake
        entry = dict(
            series=series,
            observed_records=len(settled),
            observed_hit=hits,
            observed_miss=misses,
            observed_hit_rate=(hits / len(settled)) if settled else None,
            observed_stake_yuan=stake,
            observed_gross_yuan=gross,
            observed_net_yuan=gross - stake,
            observed_roi=((gross - stake) / stake) if stake else None,
            confirmed_missing_miss_count=missing,
            streak_count=sum(1 for s in streaks if s["kind"] == "miss"),
            corrected_settled=corrected_count,
            corrected_hit=hits,
            corrected_miss=misses + missing,
            corrected_hit_rate=(hits / corrected_count) if corrected_count else None,
            corrected_stake_yuan=corrected_stake,
            corrected_gross_yuan=gross,
            corrected_net_yuan=corrected_net,
            corrected_roi=(corrected_net / corrected_stake) if corrected_stake else None,
            observed_pending=sum(1 for r in rows if r.get("result_status") == "PENDING"),
            streaks=streaks)
        result[series] = entry
        totals["settled"] += entry["observed_records"]
        totals["hit"] += hits
        totals["miss"] += misses
        totals["pending"] += entry["observed_pending"]
        totals["confirmed_missing"] += missing
        totals["corrected_settled"] += corrected_count
        totals["corrected_hit"] += hits
        totals["observed_stake"] += stake
        totals["observed_gross"] += gross
        totals["corrected_stake"] += corrected_stake
    totals["corrected_miss"] = totals["miss"] + totals["confirmed_missing"]
    totals["observed_net_yuan"] = totals["observed_gross"] - totals["observed_stake"]
    totals["corrected_net_yuan"] = totals["observed_gross"] - totals["corrected_stake"]
    totals["observed_hit_rate"] = (totals["hit"] / totals["settled"]) if totals["settled"] else None
    totals["corrected_hit_rate"] = (totals["corrected_hit"] / totals["corrected_settled"]
                                    if totals["corrected_settled"] else None)
    totals["observed_roi"] = (totals["observed_net_yuan"] / totals["observed_stake"]
                              if totals["observed_stake"] else None)
    totals["corrected_roi"] = (totals["corrected_net_yuan"] / totals["corrected_stake"]
                               if totals["corrected_stake"] else None)
    # Series-level keys are `observed_net_yuan` / `corrected_net_yuan`; keep the
    # same names at the top level so a consumer reading either works.
    totals["observed_net"] = totals["observed_net_yuan"]
    totals["corrected_net"] = totals["corrected_net_yuan"]
    return dict(by_series=result, totals=totals,
                definition=("skip_periods is the count of consecutive misses ending at that row; "
                            "a streak contributes its maximum, never the sum of its printed numbers"),
                gross_rule=("confirmed missing periods are MISS with zero payout, so adding them "
                            "lowers net and ROI and never raises gross return"))


def uniform_stake_scenario(summary, observed_gross_yuan, stake_yuan=1000):
    """Missing periods have no recorded stake and no recorded return.

    Two facts must never be violated:

      * a period the poster proved was a MISS returns **zero** — adding it can
        only take money out, never put money in;
      * the gross return is whatever the observed HITs actually paid. It does
        not change when the denominator grows.

    An earlier version multiplied the hit count by the stake as a stand-in for
    gross, which silently invented a payout for the augmented periods and made
    the corrected ROI look positive. `observed_gross_yuan` is now required and
    is passed through untouched.
    """
    totals = summary["totals"]
    corrected = totals["corrected_settled"]
    if not corrected:
        return None
    staked = corrected * stake_yuan
    gross = float(observed_gross_yuan)
    if gross < 0:
        raise ValueError("observed gross return cannot be negative")
    net = gross - staked
    return dict(assumption="FLAT_STAKE_HYPOTHETICAL",
                stake_per_period_yuan=stake_yuan,
                corrected_periods=corrected,
                corrected_hit=totals["corrected_hit"],
                corrected_miss=corrected - totals["corrected_hit"],
                confirmed_missing_miss_count=totals["confirmed_missing"],
                hypothetical_staked_yuan=staked,
                observed_gross_return_yuan=gross,
                hypothetical_net_yuan=net,
                hypothetical_roi=(net / staked) if staked else None,
                note=("缺失期次无实际投入，只能做每期统一投入的假设情景；不是账户真实盈亏。"
                      "缺失期次按 MISS 计，返奖为 0。"),
                gross_note="返奖沿用已观察命中期的实际条件返奖，不因增加失败期次而增加")
