"""Poster history ledger: pre-kickoff advertised return vs settled result.

Business rules fixed by the shop producer on 2026-11-27:

  * ``stake_yuan`` is money actually staked (poster "投入").
  * ``advertised_gross_return_yuan`` is what the poster shows BEFORE kickoff if
    the ticket hits, principal included (poster "收益"). It is neither money
    received nor a probability-weighted expectation.
  * ``result_raw`` "中" = HIT, a bare number = MISS carrying that many skipped
    periods, "期待" = PENDING.
  * Settlement updates the SAME record. It never appends a second purchase and
    never overwrites the pre-kickoff stake or advertised return.
  * A HIT without a payout receipt may reconstruct its return from the poster,
    but must be labelled ``ESTIMATED_RECONSTRUCTED``, never ``VERIFIED_ACTUAL``.
  * A MISS returns exactly 0 by rule.
  * PENDING takes part in neither hit rate nor settled ROI.

Nothing here scores a match, fetches results, or transfers money.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date
from pathlib import Path

SCHEMA = "sporttery-poster-history/v1"

STATUS_HIT = "HIT"
STATUS_MISS = "MISS"
STATUS_PENDING = "PENDING"
STATUS_UNVERIFIED = "UNVERIFIED"
STATUSES = (STATUS_HIT, STATUS_MISS, STATUS_PENDING, STATUS_UNVERIFIED)
SETTLED = (STATUS_HIT, STATUS_MISS)

BASIS_ESTIMATED = "ESTIMATED_RECONSTRUCTED"
BASIS_VERIFIED = "VERIFIED_ACTUAL"
BASIS_RULE_ZERO = "RULE_ZERO"
BASES = (BASIS_ESTIMATED, BASIS_VERIFIED, BASIS_RULE_ZERO)

# Trust marker: the user confirmed a clear poster is itself the business ledger.
# This is NOT the same as a bank receipt and never becomes VERIFIED_ACTUAL.
TRUST_USER_CONFIRMED = "USER_CONFIRMED_POSTER"
TRUST_UNCONFIRMED = "UNCONFIRMED_POSTER"
TRUST_LEVELS = (TRUST_USER_CONFIRMED, TRUST_UNCONFIRMED)

HIT_TOKEN = "中"
PENDING_TOKEN = "期待"

# The first day this ledger format was defined; only used to attach a year to
# bare "M月D日" poster dates when the caller supplies no anchor.
DEFAULT_ANCHOR = date(2026, 11, 27)

_DATE = re.compile(r"^(\d{1,2})月(\d{1,2})日$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_MAX_SKIP = 99


def parse_poster_date(text, anchor):
    """Attach a year to a bare poster date, rolling back past the anchor."""
    if not isinstance(text, str):
        raise ValueError(f"poster date must be a string, got {type(text).__name__}")
    match = _DATE.match(text.strip())
    if not match:
        raise ValueError(f"poster date is not M月D日: {text!r}")
    month, day = int(match.group(1)), int(match.group(2))
    if anchor is None:
        raise ValueError("anchor date is required to resolve a poster date")
    year = anchor.year if month <= anchor.month else anchor.year - 1
    try:
        return date(year, month, day)
    except ValueError as error:
        raise ValueError(f"poster date is not a real calendar day: {text!r}") from error


def classify(raw, occluded=False):
    """Map a raw 赛果 cell to a status without inventing meaning."""
    if occluded:
        return dict(result_status=STATUS_UNVERIFIED, skip_periods=None,
                    exclusion="cell occluded on the poster; content unreadable")
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"unrecognised 赛果 value: {raw!r}")
    text = str(raw).strip()
    if text == HIT_TOKEN:
        return dict(result_status=STATUS_HIT, skip_periods=0, exclusion=None)
    if text == PENDING_TOKEN:
        return dict(result_status=STATUS_PENDING, skip_periods=None, exclusion=None)
    if text.isdigit():
        periods = int(text)
        if not 1 <= periods <= _MAX_SKIP:
            raise ValueError(f"轮空期数 out of range: {raw!r}")
        return dict(result_status=STATUS_MISS, skip_periods=periods, exclusion=None)
    raise ValueError(f"unrecognised 赛果 value: {raw!r}")


def _integer(value, field, *, positive=True):
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError(f"{field} must be a {'positive' if positive else 'nonnegative'} integer")
    return value


def _sha(value, field):
    if not isinstance(value, str) or not _SHA.match(value):
        raise ValueError(f"{field} must be a lowercase sha256 digest")
    return value


def _optional_date(value, field):
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError as error:
        raise ValueError(f"{field} must be an ISO date") from error


def normalize_row(series, row, *, first_seen_at=None, anchor=None):
    """Build one history record from one poster table row."""
    anchor = DEFAULT_ANCHOR if anchor is None else anchor
    if not isinstance(row, dict):
        raise ValueError("history row must be an object")
    for field in ("date", "selection_raw", "stake_raw", "gross_raw", "result_raw"):
        if field not in row:
            raise ValueError(f"history row is missing {field}")
    selection = row["selection_raw"]
    if not isinstance(selection, str) or not selection.strip():
        raise ValueError("selection_raw must be a nonempty string")
    stake = _integer(row["stake_raw"], "stake_yuan")
    gross = _integer(row["gross_raw"], "advertised_gross_return_yuan")
    verdict = classify(row["result_raw"], occluded=bool(row.get("occluded")))

    status = verdict["result_status"]
    receipt = row.get("receipt_sha256")
    declared = row.get("actual_gross_return_yuan")
    if declared is not None:
        _integer(declared, "actual_gross_return_yuan", positive=False)

    if status == STATUS_PENDING:
        if declared is not None or receipt is not None:
            raise ValueError("a PENDING row cannot carry settled money")
        basis, actual = None, None
    elif status == STATUS_UNVERIFIED:
        if declared is not None or receipt is not None:
            raise ValueError("an unverified row cannot carry settled money")
        basis, actual = None, None
    elif status == STATUS_MISS:
        if declared not in (None, 0):
            raise ValueError("a MISS row returns 0 by rule; it cannot claim a payout")
        if receipt is not None:
            raise ValueError("a MISS row has no payout receipt")
        basis, actual = BASIS_RULE_ZERO, 0
    else:
        if receipt is None:
            if declared is not None:
                raise ValueError("an unverified HIT cannot claim actual money without a receipt")
            basis, actual = BASIS_ESTIMATED, None
        else:
            _sha(receipt, "receipt_sha256")
            if declared is None:
                raise ValueError("a VERIFIED_ACTUAL row requires actual_gross_return_yuan")
            basis, actual = BASIS_VERIFIED, declared

    record_date = parse_poster_date(row["date"], anchor)
    stamp = first_seen_at if first_seen_at is not None else row.get("first_seen_at")
    settlement = None if status not in SETTLED else _optional_date(
        row.get("settlement_date"), "settlement_date")
    return {
        "schema": SCHEMA,
        "record_key": f"{series}|{record_date.isoformat()}",
        "series": series,
        "date_text": row["date"],
        "record_date": record_date,
        "selection_raw": selection.strip(),
        "stake_yuan": stake,
        "advertised_gross_return_yuan": gross,
        "advertised_net_profit_yuan": gross - stake,
        "is_probability_weighted_expectation": False,
        "result_raw": str(row["result_raw"]).strip(),
        "result_status": status,
        "trust": TRUST_USER_CONFIRMED if row.get("user_confirmed", True) else TRUST_UNCONFIRMED,
        "skip_periods": verdict["skip_periods"],
        "exclusion": verdict["exclusion"],
        "actual_gross_return_yuan": actual,
        "return_basis": basis,
        "receipt_sha256": receipt,
        "settlement_date": settlement,
        "first_seen_at": stamp,
        "result_updated_at": stamp if status in SETTLED else None,
        "revisions": [dict(result_raw=str(row["result_raw"]).strip(), result_status=status,
                           skip_periods=verdict["skip_periods"], at=stamp)],
        "conflicts": [],
    }


def net_yuan(record):
    """Net money for one record; None while the row is still open."""
    status = record["result_status"]
    if status == STATUS_PENDING or status == STATUS_UNVERIFIED:
        return None
    if status == STATUS_MISS:
        return -record["stake_yuan"]
    if record["return_basis"] == BASIS_VERIFIED:
        return record["actual_gross_return_yuan"] - record["stake_yuan"]
    return record["advertised_gross_return_yuan"] - record["stake_yuan"]


def _same_settlement(left, right):
    if left["result_status"] != right["result_status"]:
        return False
    return left["skip_periods"] == right["skip_periods"]


def merge_records(records):
    """Fold a re-uploaded poster row into the one existing record."""
    merged = {}
    order = []
    for incoming in records:
        key = incoming["record_key"]
        kept = merged.get(key)
        if kept is None:
            merged[key] = copy.deepcopy(incoming)
            order.append(key)
            continue
        if not _same_settlement(kept, incoming):
            if kept["result_status"] in SETTLED and incoming["result_status"] in SETTLED:
                raise ValueError(
                    f"conflicting settlements for {key}: "
                    f"{kept['result_status']}({kept['skip_periods']}) vs "
                    f"{incoming['result_status']}({incoming['skip_periods']})")
            if kept["result_status"] != incoming["result_status"]:
                # Settlement supersedes PENDING; the advertised figures stay put.
                for field, label in (("stake_yuan", "stake_yuan"),
                                     ("advertised_gross_return_yuan",
                                      "advertised_gross_return_yuan")):
                    if kept[field] != incoming[field]:
                        kept["conflicts"].append(dict(
                            field=label, kept=kept[field], incoming=incoming[field],
                            rule="pre-kickoff figure is preserved; settlement never overwrites it"))
                kept.update(result_raw=incoming["result_raw"],
                            result_status=incoming["result_status"],
                            skip_periods=incoming["skip_periods"],
                            exclusion=incoming["exclusion"],
                            actual_gross_return_yuan=incoming["actual_gross_return_yuan"],
                            return_basis=incoming["return_basis"],
                            receipt_sha256=incoming["receipt_sha256"],
                            settlement_date=incoming["settlement_date"],
                            result_updated_at=incoming["first_seen_at"])
                if kept["selection_raw"] != incoming["selection_raw"]:
                    kept["conflicts"].append(dict(
                        field="selection_raw", kept=kept["selection_raw"],
                        incoming=incoming["selection_raw"],
                        rule="selection is not silently rewritten"))
        kept["revisions"].append(dict(
            result_raw=incoming["result_raw"], result_status=incoming["result_status"],
            skip_periods=incoming["skip_periods"], at=incoming["first_seen_at"]))
        if incoming["first_seen_at"] and (
                kept["first_seen_at"] is None
                or str(incoming["first_seen_at"]) < str(kept["first_seen_at"])):
            kept["first_seen_at"] = incoming["first_seen_at"]
    return [merged[key] for key in order]


def _rate(numerator, denominator, definition):
    if not denominator:
        return dict(value=None, numerator=numerator, denominator=0, definition=definition)
    return dict(value=numerator / denominator, numerator=numerator,
                denominator=denominator, definition=definition)


def _empty_summary():
    return dict(settled=0, hit=0, miss=0, pending=0, unverified=0, total=0)


def _settled_rows(records):
    rows = [r for r in records if r["result_status"] in SETTLED]
    rows.sort(key=lambda r: r["record_date"])
    return rows


def _streaks(rows):
    """Longest and trailing run of consecutive MISS, in date order."""
    best = current = 0
    for record in rows:
        if record["result_status"] == STATUS_MISS:
            current += 1
            best = max(best, current)
        else:
            current = 0
    trailing = 0
    for record in reversed(rows):
        if record["result_status"] == STATUS_MISS:
            trailing += 1
        else:
            break
    return best, trailing


def _drawdown(rows):
    """Peak-to-trough of the cumulative net curve, in yuan."""
    cumulative = peak = worst = 0
    for record in rows:
        cumulative += net_yuan(record)
        peak = max(peak, cumulative)
        worst = min(worst, cumulative - peak)
    return worst


def _window(rows, size):
    window = rows[-size:]
    hits = sum(1 for r in window if r["result_status"] == STATUS_HIT)
    staked = sum(r["stake_yuan"] for r in window)
    net = sum(net_yuan(r) for r in window)
    return dict(
        size=size, rows=len(window), hit=hits,
        hit_rate=(hits / len(window)) if window else None,
        staked_yuan=staked,
        net_yuan=net if window else None,
        roi=(net / staked) if window and staked else None,
        from_date=window[0]["record_date"].isoformat() if window else None,
        to_date=window[-1]["record_date"].isoformat() if window else None,
        sample_status=("OK" if len(window) == size else
                       f"PARTIAL({len(window)}/{size})"))


def _series_analytics(rows, counts):
    """Per-strategy description; still not a forecast and not a probability."""
    hits = [r for r in rows if r["result_status"] == STATUS_HIT]
    staked = sum(r["stake_yuan"] for r in rows)
    net = sum(net_yuan(r) for r in rows)
    runs, current_run = _streaks(rows)
    skips = [r["skip_periods"] or 0 for r in rows if r["result_status"] == STATUS_MISS]
    latest = rows[-1] if rows else None
    current_skip = (latest["skip_periods"] or 0
                    if latest and latest["result_status"] == STATUS_MISS else 0)
    hit_rate = (counts["hit"] / counts["settled"]) if counts["settled"] else None
    return dict(
        sample_size=counts["settled"],
        sample_status=("SUFFICIENT" if counts["settled"] >= 20 else
                       "LIMITED" if counts["settled"] >= 5 else "INSUFFICIENT"),
        coverage=dict(
            first_date=rows[0]["record_date"].isoformat() if rows else None,
            last_date=rows[-1]["record_date"].isoformat() if rows else None,
            span_days=((rows[-1]["record_date"] - rows[0]["record_date"]).days
                       if rows else None),
            excluded_pending=counts["pending"],
            excluded_unreadable=counts["unverified"]),
        hit_rate=hit_rate,
        staked_yuan=staked,
        net_yuan=net,
        roi=(net / staked) if staked else None,
        average_gross_return_yuan=(
            sum(r["advertised_gross_return_yuan"] for r in hits) / len(hits)
            if hits else None),
        average_multiple=(
            sum(r["advertised_gross_return_yuan"] / r["stake_yuan"] for r in hits) / len(hits)
            if hits else None),
        recent={size: _window(rows, size) for size in (5, 10, 20)},
        # The poster's own 轮空 number, read from the last settled row.
        current_skip_periods=current_skip,
        max_skip_periods=max(skips) if skips else 0,
        current_miss_streak=current_run,
        max_consecutive_miss=runs,
        max_drawdown_yuan=_drawdown(rows) if rows else None,
        not_a_forecast="skip numbers describe the past only; a long miss run does "
                       "not make the next period more likely to hit",
    )


def summarize(records):
    """Three separate views; none of them is a probability-weighted expectation.

    Duplicate keys are folded first, so a caller may hand over yesterday's
    PENDING rows plus today's settled re-upload of the same table.
    """
    records = merge_records(records)
    counts = _empty_summary()
    staked = hits = 0
    net = 0
    verified_staked = verified_net = verified_rows = 0
    skip_total = skip_max = misses = 0
    by_series = {}
    grouped = {}

    for record in records:
        counts["total"] += 1
        status = record["result_status"]
        bucket = by_series.setdefault(
            record["series"], dict(counts=_empty_summary(), staked_yuan=0, net_yuan=0))
        bucket["counts"]["total"] += 1

        if status == STATUS_PENDING:
            counts["pending"] += 1
            bucket["counts"]["pending"] += 1
            continue
        if status == STATUS_UNVERIFIED:
            counts["unverified"] += 1
            bucket["counts"]["unverified"] += 1
            continue

        counts["settled"] += 1
        bucket["counts"]["settled"] += 1
        grouped.setdefault(record["series"], []).append(record)
        staked += record["stake_yuan"]
        bucket["staked_yuan"] += record["stake_yuan"]
        row_net = net_yuan(record)
        net += row_net
        bucket["net_yuan"] += row_net
        if status == STATUS_HIT:
            hits += 1
            counts["hit"] += 1
            bucket["counts"]["hit"] += 1
        else:
            misses += 1
            counts["miss"] += 1
            bucket["counts"]["miss"] += 1
            periods = record["skip_periods"] or 0
            skip_total += periods
            skip_max = max(skip_max, periods)
        if record["return_basis"] == BASIS_VERIFIED:
            verified_rows += 1
            verified_staked += record["stake_yuan"]
            verified_net += row_net

    reconstructed = dict(
        value=None, net_yuan=None, staked_yuan=staked, basis=BASIS_ESTIMATED,
        status="NOT_AVAILABLE" if not counts["settled"] else "AVAILABLE",
        definition="sum of net money over settled rows, using the poster's "
                   "pre-kickoff advertised gross return for HIT and 0 for MISS")
    if counts["settled"]:
        reconstructed["net_yuan"] = net
        reconstructed["value"] = net / staked

    verified = dict(
        value=None, net_yuan=None, staked_yuan=verified_staked, basis=BASIS_VERIFIED,
        status="AVAILABLE" if verified_rows else "NOT_AVAILABLE",
        denominator=verified_rows,
        definition="receipt-only: rows carrying a payout receipt. Deliberately "
                   "excludes reconstructed hits and rule-zero misses, so it is "
                   "not comparable to the reconstructed figure")
    if verified_rows:
        verified["net_yuan"] = verified_net
        verified["value"] = verified_net / verified_staked

    for name, bucket in by_series.items():
        rows = _settled_rows(grouped.get(name, []))
        bucket["analytics"] = (_series_analytics(rows, bucket["counts"]) if rows else
                               _series_analytics([], bucket["counts"]))

    return {
        "schema": SCHEMA,
        "is_probability_weighted_expectation": False,
        "is_forecast": False,
        "trust": TRUST_USER_CONFIRMED,
        "counts": counts,
        "hit_rate": _rate(hits, counts["settled"],
                          "hit rows / settled rows; PENDING and unverified excluded"),
        "reconstructed_roi": reconstructed,
        "verified_roi": verified,
        "skip_periods": dict(
            total=skip_total, max=skip_max, miss_rows=misses,
            warning="these numbers are the poster's own 轮空 counts; they are not "
                    "a miss tally and must never be summed into one"),
        "by_series": by_series,
        "notes": [
            "The poster 收益 column is the pre-kickoff advertised gross return, "
            "principal included. It is not money received.",
            "A clear poster the user confirmed is USER_CONFIRMED_POSTER: usable as "
            "the business ledger without a separate payout receipt.",
            "Reconstructed return is still ESTIMATED_RECONSTRUCTED, never a bank "
            "credit; VERIFIED_ACTUAL stays optional.",
            "A MISS returns 0 by rule; the poster keeps showing the advertised figure.",
            "PENDING never enters hit rate or settled ROI. Unreadable rows are excluded.",
            "None of these figures is a probability-weighted expectation, and no "
            "history figure may be used as today's hit probability or added to EV.",
        ],
    }


def build_records(ledger, anchor=None, *, first_seen_at=None):
    """Turn a raw transcription ledger into normalised records."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get("series"), dict):
        raise ValueError("ledger must carry a 'series' mapping")
    records = []
    for series, rows in ledger["series"].items():
        if not isinstance(rows, list):
            raise ValueError(f"series {series} must be a list of rows")
        for row in rows:
            records.append(normalize_row(series, row, first_seen_at=first_seen_at,
                                        anchor=anchor))
    return merge_records(records)


def _encode(value):
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialise {type(value).__name__}")


def dumps(records):
    return json.dumps(records, ensure_ascii=False, indent=1, default=_encode) + "\n"


def loads(text):
    raw = json.loads(text)
    out = []
    for record in raw:
        item = dict(record)
        item["record_date"] = date.fromisoformat(item["record_date"])
        out.append(item)
    return out


def main(argv=None):
    """Read-only: normalise a frozen transcription ledger into three metrics."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True,
                        help="frozen poster history transcription (JSON)")
    parser.add_argument("--anchor", default=None,
                        help="ISO date used to resolve bare M月D日 (default 2026-11-27)")
    parser.add_argument("--out", default=None,
                        help="optional explicit path for normalised records")
    args = parser.parse_args(argv)

    anchor = date.fromisoformat(args.anchor) if args.anchor else DEFAULT_ANCHOR
    ledger = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
    records = build_records(ledger, anchor)
    summary = summarize(records)

    if args.out:
        target = Path(args.out)
        target.write_text(dumps(records), encoding="utf-8")
        sys.stdout.write(f"records -> {target}\n")

    counts = summary["counts"]
    sys.stdout.write(
        f"trust {summary['trust']} | "
        f"settled {counts['settled']} (hit {counts['hit']} / miss {counts['miss']}) | "
        f"pending {counts['pending']} | unverified {counts['unverified']} | "
        f"total {counts['total']}\n")
    hit = summary["hit_rate"]["value"]
    sys.stdout.write("hit rate: " + ("n/a" if hit is None else f"{hit:.4f}") + "\n")
    recon = summary["reconstructed_roi"]
    sys.stdout.write(
        "reconstructed ROI: " + ("n/a" if recon["value"] is None
                                 else f"{recon['value']:+.4f}") +
        f" (net {recon['net_yuan']} / staked {recon['staked_yuan']}, {recon['basis']})\n")
    verified = summary["verified_roi"]
    sys.stdout.write(
        "verified ROI: " + ("NOT_AVAILABLE" if verified["value"] is None
                            else f"{verified['value']:+.4f}") +
        f" ({verified['denominator']} receipted rows, optional)\n")
    sys.stdout.write("\nper series (history only, not a forecast):\n")
    for name, bucket in summary["by_series"].items():
        a = bucket["analytics"]
        rate = "n/a" if a["hit_rate"] is None else f"{a['hit_rate']:.2%}"
        roi = "n/a" if a["roi"] is None else f"{a['roi']:+.2%}"
        recent = a["recent"][10]
        r10 = "n/a" if recent["hit_rate"] is None else f"{recent['hit_rate']:.2%}"
        sys.stdout.write(
            f"  {name:<6} n={a['sample_size']:<3} [{a['sample_status']}] "
            f"hit {rate:<7} roi {roi:<8} last10 {r10:<7} "
            f"skip {a['current_skip_periods']} (max {a['max_skip_periods']}) "
            f"drawdown {a['max_drawdown_yuan']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
