"""Pure, offline PIT validation and shadow-model evaluation.

No files, clocks, credentials, network, or business entrypoints are accessed.
Records describe frozen predictions, not purchases made by this module. Required
PIT receipts are deliberately stricter than the legacy shop-report schema; old
reports must not be upgraded by inventing timestamps.

A record contains record_id, poster_id, decision_at, sales_date, match_ids,
kickoffs (canonical match ID -> timestamp), scope='regulation_90', target,
probabilities (label -> mass), outcome, label_status='final', label_known_at,
base_bets, and pit. PIT contains snapshot_sha256, nonempty features, and fits
with model and policy receipts. Feature times: data_at, published_at,
first_seen_at, fetched_at; fit times: data_known_at, training_cutoff, fit_at.
Every receipt has a sha256; fit receipts also name protocol_id. Monetary fields
are optional but all-or-nothing: cost, winnings, refund, stake_basis. They are
already-settled, pre-tax amounts from the payoff engine, not odds estimates.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import defaultdict
from datetime import date, datetime, timezone


class ValidationError(ValueError):
    """Missing evidence, inconsistent identity, or an invalid time boundary."""


def utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError("INVALID_TIMESTAMP") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError("TIMEZONE_REQUIRED")
    return value.astimezone(timezone.utc)


def fingerprint(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ValidationError("NON_CANONICAL_INPUT") from exc
    return hashlib.sha256(raw).hexdigest()


def require_hash(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValidationError("SHA256_REQUIRED")
    return value


def finite(value, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValidationError("FINITE_NUMBER_REQUIRED")
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ValidationError("NUMBER_OUT_OF_RANGE")
    return float(value)


def positive_int(value, name):
    if type(value) is not int or value < 1:
        raise ValidationError(name + "_POSITIVE_INTEGER_REQUIRED")
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("NONEMPTY_ID_REQUIRED")
    return value


def validate_pit(record, *, as_of=None):
    """Raise on missing/future receipts; return a serializable evidence receipt.

    A receipt is an auditable claim, not cryptographic proof that the publisher
    really released the data at that time. Raw source certification is upstream.
    Evaluation labels may become known after the decision, never features/fits.
    """
    try:
        decision = utc(record["decision_at"])
        _text(record["record_id"])
        _text(record["poster_id"])
        _text(record["target"])
        date.fromisoformat(record["sales_date"])
        positive_int(record["base_bets"], "BASE_BETS")
        if record["scope"] != "regulation_90":
            raise ValidationError("UNSUPPORTED_SCOPE")
        ids = record["match_ids"]
        if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids):
            raise ValidationError("CANONICAL_MATCH_IDS_REQUIRED")
        for mid in ids:
            _text(mid)
        if set(record["kickoffs"]) != set(ids):
            raise ValidationError("KICKOFF_COVERAGE_MISMATCH")
        if any(decision >= utc(t) for t in record["kickoffs"].values()):
            raise ValidationError("DECISION_AFTER_FIRST_KICKOFF")
        pit = record["pit"]
        require_hash(pit["snapshot_sha256"])
        if not isinstance(pit["features"], list) or not pit["features"]:
            raise ValidationError("PIT_FEATURES_REQUIRED")
        for feature in pit["features"]:
            _text(feature["id"])
            require_hash(feature["sha256"])
            data, published, first, fetched = [utc(feature[k]) for k in
                                               ("data_at", "published_at", "first_seen_at", "fetched_at")]
            if not max(data, published) <= first <= fetched <= decision:
                raise ValidationError("FEATURE_TIME_LEAKAGE")
        fits = pit["fits"]
        if not isinstance(fits, dict) or not {"model", "policy"} <= set(fits):
            raise ValidationError("MODEL_AND_POLICY_FIT_RECEIPTS_REQUIRED")
        for fit in fits.values():
            _text(fit["protocol_id"])
            require_hash(fit["sha256"])
            known, cutoff, fitted = [utc(fit[k]) for k in ("data_known_at", "training_cutoff", "fit_at")]
            if not known <= cutoff <= fitted <= decision:
                raise ValidationError("FIT_TIME_LEAKAGE")
        if record["label_status"] != "final":
            raise ValidationError("FINAL_LABEL_REQUIRED")
        known = utc(record["label_known_at"])
        if known < max(utc(t) for t in record["kickoffs"].values()):
            raise ValidationError("LABEL_BEFORE_EVENT")
        if as_of is not None and (known > utc(as_of) or decision > utc(as_of)):
            raise ValidationError("LABEL_NOT_KNOWN_AS_OF")
        probs = record["probabilities"]
        if not isinstance(probs, dict) or len(probs) < 2 or record["outcome"] not in probs:
            raise ValidationError("COMPLETE_TARGET_DISTRIBUTION_REQUIRED")
        for label, mass in probs.items():
            _text(label)
            finite(mass, minimum=0, maximum=1)
        if abs(math.fsum(probs.values()) - 1) > 1e-10:
            raise ValidationError("PROBABILITY_MASS_INVALID")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError("PIT_EVIDENCE_MISSING_OR_MALFORMED") from exc
    return {"status": "verified", "record_sha256": fingerprint(record),
            "decision_at": decision.isoformat(), "label_known_at": known.isoformat()}


def _records(records, as_of):
    rows = list(records)
    seen, match_kickoffs = set(), {}
    for row in rows:
        validate_pit(row, as_of=as_of)
        if row["record_id"] in seen:
            raise ValidationError("DUPLICATE_RECORD_ID")
        seen.add(row["record_id"])
        for mid, kickoff in row["kickoffs"].items():
            kickoff = utc(kickoff)
            if mid in match_kickoffs and match_kickoffs[mid] != kickoff:
                raise ValidationError("CANONICAL_MATCH_KICKOFF_CONFLICT")
            match_kickoffs[mid] = kickoff
    return rows


def temporal_split(records, *, train, calibration, test, evaluation_as_of,
                   test_used_for_tuning=False):
    """Use explicit [start,end) decision windows; shared matches fail closed.

    Training/calibration labels must be known by their own window cutoff.
    Excluded records are counted, never silently moved to a convenient split.
    """
    try:
        bounds = [tuple(utc(t) for t in pair) for pair in (train, calibration, test)]
    except TypeError as exc:
        raise ValidationError("INVALID_WINDOW") from exc
    if any(len(pair) != 2 or pair[0] >= pair[1] for pair in bounds):
        raise ValidationError("INVALID_WINDOW")
    if bounds[0][1] > bounds[1][0] or bounds[1][1] > bounds[2][0]:
        raise ValidationError("WINDOWS_OVERLAP")
    if utc(evaluation_as_of) < bounds[2][1] or type(test_used_for_tuning) is not bool:
        raise ValidationError("INVALID_EVALUATION_CUTOFF")
    groups = {name: [] for name in ("train", "calibration", "test")}
    ownership, excluded = {}, []
    for row in _records(records, evaluation_as_of):
        decision = utc(row["decision_at"])
        split = next((name for name, (start, end) in zip(groups, bounds) if start <= decision < end), None)
        if split is None:
            excluded.append(row["record_id"])
            continue
        if split != "test":
            end = bounds[list(groups).index(split)][1]
            if utc(row["label_known_at"]) > end:
                raise ValidationError("LABEL_NOT_KNOWN_AT_" + split.upper() + "_CUTOFF")
        for mid in row["match_ids"]:
            if mid in ownership and ownership[mid] != split:
                raise ValidationError("MATCH_CROSSES_SPLITS: " + mid)
            ownership[mid] = split
        groups[split].append(row)
    for rows in groups.values():
        rows.sort(key=lambda r: (utc(r["decision_at"]), r["record_id"]))
    return {"status": "tainted" if test_used_for_tuning else "split",
            "tainted": test_used_for_tuning, **groups, "excluded_record_ids": sorted(excluded),
            "windows": {name: [t.isoformat() for t in pair] for name, pair in zip(groups, bounds)}}


def rolling_splits(records, *, windows, evaluation_as_of, test_used_for_tuning=False):
    """Caller registers explicit folds; no random shuffle or automatic tuning."""
    records, windows = list(records), list(windows)
    if not windows:
        raise ValidationError("EXPLICIT_WINDOWS_REQUIRED")
    previous_end = None
    out = []
    for window in windows:
        start, end = map(utc, window["test"])
        if previous_end is not None and start < previous_end:
            raise ValidationError("ROLLING_TEST_WINDOWS_OVERLAP")
        out.append(temporal_split(records, train=window["train"], calibration=window["calibration"],
                                  test=window["test"], evaluation_as_of=evaluation_as_of,
                                  test_used_for_tuning=test_used_for_tuning))
        previous_end = end
    test_owners = {}
    for fold, result in enumerate(out):
        for row in result["test"]:
            for mid in row["match_ids"]:
                if mid in test_owners and test_owners[mid] != fold:
                    raise ValidationError("MATCH_CROSSES_TEST_FOLDS")
                test_owners[mid] = fold
    return out


def _loss(row):
    p = row["probabilities"]
    brier = math.fsum((v - (k == row["outcome"])) ** 2 for k, v in p.items())
    observed = p[row["outcome"]]
    return brier, -math.log(observed) if observed else math.inf


def score_records(records, *, as_of, bins=10):
    """Multiclass summed Brier, unclipped log loss, and pre-tax cash metrics.

    Scores weight frozen prediction records equally, not independent matches.
    Counts and cluster-based comparisons expose this distinction explicitly.
    A zero probability for the observed event gives infinite log loss (JSON
    null plus an explicit status), never a conveniently clipped finite score.
    """
    rows = _records(records, as_of)
    positive_int(bins, "BINS")
    if bins > 100:
        raise ValidationError("TOO_MANY_BINS")
    if not rows:
        return {"status": "insufficient", "reason": "NO_RECORDS", "count": 0}
    counts = {"records": len(rows), "matches": len({m for r in rows for m in r["match_ids"]}),
              "posters": len({r["poster_id"] for r in rows}),
              "base_bets": sum(r["base_bets"] for r in rows),
              "sales_dates": len({r["sales_date"] for r in rows})}
    losses = [_loss(r) for r in rows]
    reliability = defaultdict(lambda: [[] for _ in range(bins)])
    for row in rows:
        for label, p in row["probabilities"].items():
            reliability[(row["scope"], row["target"], label)][min(int(p * bins), bins - 1)].append(
                (p, int(row["outcome"] == label)))
    curve = []
    for (scope, target, label), groups in sorted(reliability.items()):
        for i, values in enumerate(groups):
            curve.append({"scope": scope, "target": target, "label": label, "bin": i,
                          "count": len(values), "mean_probability":
                          math.fsum(v[0] for v in values) / len(values) if values else None,
                          "observed_frequency": math.fsum(v[1] for v in values) / len(values) if values else None})
    money = []
    keys = {"cost", "winnings", "refund", "stake_basis"}
    for row in rows:
        present = keys & row.keys()
        if present and present != keys:
            raise ValidationError("INCOMPLETE_MONEY_RECORD")
        if not present:
            continue
        cost = finite(row["cost"], minimum=0)
        if cost <= 0 or row["stake_basis"] not in {"simulation", "actual"}:
            raise ValidationError("INVALID_COST_OR_STAKE_BASIS")
        win, refund = (finite(row[k], minimum=0) for k in ("winnings", "refund"))
        money.append((row, cost, win, refund))
    if len({r[0]["stake_basis"] for r in money}) > 1:
        raise ValidationError("SIMULATED_AND_ACTUAL_MONEY_MUST_BE_SEPARATE")
    financial = None
    if money:
        cost = math.fsum(v[1] for v in money)
        cash = math.fsum(v[2] + v[3] for v in money)
        profits = [w + f - c for _, c, w, f in money]
        positive = sorted((p for p in profits if p > 0), reverse=True)
        positive_sum = math.fsum(positive)
        # Equal-time settlements are batched so input order cannot create drawdown.
        flows = defaultdict(list)
        for row, c, w, f in money:
            flows[utc(row["label_known_at"])].append(w + f - c)
        equity = peak = drawdown = 0.0
        for when in sorted(flows):
            equity += math.fsum(flows[when])
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        biases = {}
        for key, observed in (("recovery_probability", lambda c, w, f: w + f >= c),
                              ("zero_cash_probability", lambda c, w, f: w + f == 0)):
            items = [(c, finite(r[key], minimum=0, maximum=1) - observed(c, w, f))
                     for r, c, w, f in money if key in r]
            biases[key + "_bias"] = (math.fsum(c * d for c, d in items) /
                                              math.fsum(c for c, _ in items)) if items else None
            biases[key + "_count"] = len(items)
        financial = {"basis": money[0][0]["stake_basis"], "tax_basis": "pre_tax",
                     "money_records": len(money), "total_cost": cost, "total_cash": cash,
                     "cost_weighted_roi": cash / cost - 1, "net_cash": cash - cost,
                     "mean_equal_ticket_roi": math.fsum((w + f) / c - 1 for _, c, w, f in money) / len(money),
                     "hit_rate": sum(w > 0 for _, _, w, _ in money) / len(money),
                     "cash_recovery_rate": sum(w + f >= c for _, c, w, f in money) / len(money),
                     "zero_cash_rate": sum(w + f == 0 for _, _, w, f in money) / len(money),
                     "max_drawdown_amount": drawdown,
                     "largest_profit_share": positive[0] / positive_sum if positive else None,
                     "positive_profit_hhi": math.fsum((p / positive_sum) ** 2 for p in positive) if positive else None,
                     "bias_weighting": "cost; predicted minus observed", **biases}
    log_loss = math.fsum(v[1] for v in losses) / len(rows)
    return {"status": "scored", "counts": counts, "probability_weighting": "frozen_prediction_records",
            "brier_definition": "sum over complete mutually exclusive target labels",
            "records_are_independent_samples": False,
            "brier": math.fsum(v[0] for v in losses) / len(rows),
            "log_loss": log_loss if math.isfinite(log_loss) else None,
            "log_loss_status": "finite" if math.isfinite(log_loss) else "infinite",
            "reliability": curve, "financial": financial}


def _protocol(protocol):
    try:
        _text(protocol["id"])
        require_hash(protocol["registration_sha256"])
        registered, train_end, calibration_end, start, end, evaluated = [utc(protocol[k]) for k in
            ("registered_at", "train_end", "calibration_end", "test_start", "test_end", "evaluation_as_of")]
        if not registered <= train_end <= calibration_end <= start < end <= evaluated:
            raise ValidationError("PROTOCOL_TIME_CHAIN_INVALID")
        if utc(protocol["block_length_selected_at"]) > train_end or protocol["block_length_source"] != "train":
            raise ValidationError("BOOTSTRAP_BLOCK_LENGTH_NOT_TRAIN_ONLY")
        if utc(protocol["block_length_selected_at"]) < registered:
            raise ValidationError("BLOCK_LENGTH_PREDATES_REGISTRATION")
        positive_int(protocol["block_length_days"], "BLOCK_LENGTH")
        minimum = positive_int(protocol["min_effective_blocks"], "MIN_BLOCKS")
        if minimum < 3:
            raise ValidationError("AT_LEAST_THREE_BLOCKS_REQUIRED_FOR_RESAMPLING")
        if type(protocol["test_used_for_tuning"]) is not bool:
            raise ValidationError("TEST_USE_RECEIPT_REQUIRED")
        accesses = protocol.get("test_accesses", [])
        if not isinstance(accesses, list) or any(not isinstance(a, dict) for a in accesses):
            raise ValidationError("TEST_ACCESS_RECEIPTS_INVALID")
    except (KeyError, TypeError) as exc:
        raise ValidationError("REGISTERED_PROTOCOL_REQUIRED") from exc
    return protocol


def dependence_blocks(records, *, block_length_days):
    """Date blocks joined transitively when any canonical match is shared.

    The length is supplied by a train-only registered protocol, never inferred
    from the performance of the test sample. Blocks use UTC-independent sales
    dates, which need not equal kickoff dates.
    """
    length = positive_int(block_length_days, "BLOCK_LENGTH")
    rows = list(records)
    if not rows:
        return []
    days = [date.fromisoformat(r["sales_date"]) for r in rows]
    anchor = min(days)
    blocks = [(d - anchor).days // length for d in days]
    parent = {b: b for b in blocks}

    def find(b):
        while b != parent[b]:
            parent[b] = parent[parent[b]]
            b = parent[b]
        return b

    owner = {}
    for row, block in zip(rows, blocks):
        for mid in row["match_ids"]:
            if mid in owner:
                parent[find(block)] = find(owner[mid])
            owner[mid] = block
    groups = defaultdict(list)
    for index, block in enumerate(blocks):
        groups[find(block)].append(index)
    return [groups[key] for key in sorted(groups)]


def _quantile(values, q):
    values = sorted(values)
    x = (len(values) - 1) * q
    lo, hi = math.floor(x), math.ceil(x)
    return values[lo] + (x - lo) * (values[hi] - values[lo])


def paired_comparison(candidate, baseline, *, protocol, seed=0, bootstrap_samples=2000, confidence=0.95):
    """Strict same-coverage paired percentile block bootstrap; lower is better.

    The configured block minimum is a computational guard, not proof of power.
    Residual correlation across blocks is not covered by the reported interval.
    It is a study-design assumption to review before any model promotion.
    """
    _protocol(protocol)
    finite(confidence, minimum=0.8, maximum=0.999)
    if positive_int(bootstrap_samples, "BOOTSTRAP_SAMPLES") < 100:
        raise ValidationError("TOO_FEW_BOOTSTRAP_REPLICATES")
    if type(seed) is not int:
        raise ValidationError("INTEGER_RANDOM_SEED_REQUIRED")
    a, b = (_records(rows, protocol["evaluation_as_of"]) for rows in (candidate, baseline))
    amap, bmap = ({r["record_id"]: r for r in rows} for rows in (a, b))
    if set(amap) != set(bmap):
        raise ValidationError("PAIRED_COVERAGE_MISMATCH")
    a = [amap[k] for k in sorted(amap)]
    b = [bmap[k] for k in sorted(bmap)]
    start, end = map(utc, (protocol["test_start"], protocol["test_end"]))
    identity = ("poster_id", "sales_date", "decision_at", "kickoffs", "scope", "target",
                "outcome", "label_known_at", "label_status", "base_bets")
    for left, right in zip(a, b):
        if any(left[k] != right[k] for k in identity) or set(left["match_ids"]) != set(right["match_ids"]):
            raise ValidationError("PAIRED_TARGET_OR_TIME_MISMATCH")
        if set(left["probabilities"]) != set(right["probabilities"]):
            raise ValidationError("PAIRED_LABEL_SPACE_MISMATCH")
        money_keys = ("cost", "winnings", "refund", "stake_basis")
        if any(left.get(key) != right.get(key) for key in money_keys):
            raise ValidationError("PAIRED_MONEY_SCOPE_MISMATCH")
        if not start <= utc(left["decision_at"]) < end:
            raise ValidationError("RECORD_OUTSIDE_REGISTERED_TEST")
        for row in (left, right):
            for kind, fit in row["pit"]["fits"].items():
                limit = utc(protocol["train_end"] if kind == "model" else protocol["calibration_end"])
                if utc(fit["training_cutoff"]) > limit or utc(fit["fit_at"]) > start:
                    raise ValidationError("FIT_ACCESSED_TEST_WINDOW")
                if fit["protocol_id"] != protocol["id"]:
                    raise ValidationError("FIT_PROTOCOL_MISMATCH")
    tainted = protocol["test_used_for_tuning"] or any(
        access.get("purpose") != "evaluate" for access in protocol.get("test_accesses", []))
    groups = dependence_blocks(a, block_length_days=protocol["block_length_days"])
    result = {"schema_version": "sporttery-paired-validation/v1", "mode": "shadow",
              "status": "tainted" if tainted else "compared", "tainted": tainted,
              "protocol_sha256": fingerprint(protocol), "protocol_id": protocol["id"],
              "candidate_sha256": fingerprint(a), "baseline_sha256": fingerprint(b),
              "same_coverage": True, "pit_verified": True, "record_count": len(a),
              "effective_blocks": len(groups), "block_length_days": protocol["block_length_days"],
              "min_effective_blocks": protocol["min_effective_blocks"],
              "evaluation_as_of": utc(protocol["evaluation_as_of"]).isoformat(),
              "seed": seed, "bootstrap_samples": bootstrap_samples, "confidence": confidence,
              "candidate": score_records(a, as_of=protocol["evaluation_as_of"]),
              "baseline": score_records(b, as_of=protocol["evaluation_as_of"]),
              "deltas": None, "assumption": "paired resampling of date blocks joined by shared matches; residual dependence may remain",
              "reasons": []}
    if tainted:
        result["reasons"].append("TEST_USED_FOR_TUNING")
    if len(groups) < protocol["min_effective_blocks"]:
        result["status"] = "tainted" if tainted else "insufficient"
        result["reasons"].append("INSUFFICIENT_EFFECTIVE_BLOCKS")
        return result
    losses = [tuple(x - y for x, y in zip(_loss(left), _loss(right))) for left, right in zip(a, b)]
    if any(not all(math.isfinite(x) for x in pair) for pair in losses):
        result["status"] = "tainted" if tainted else "insufficient"
        result["reasons"].append("NONFINITE_LOG_LOSS_NO_FINITE_CI")
        return result
    rng = random.Random(seed)
    distributions = [[], []]
    for _ in range(bootstrap_samples):
        sampled = [index for _ in groups for index in groups[rng.randrange(len(groups))]]
        for metric in range(2):
            distributions[metric].append(math.fsum(losses[i][metric] for i in sampled) / len(sampled))
    if any(max(values) - min(values) < 1e-14 for values in distributions):
        result["status"] = "tainted" if tainted else "insufficient"
        result["reasons"].append("DEGENERATE_RESAMPLE_DISTRIBUTION")
        return result
    alpha = (1 - confidence) / 2
    result["deltas"] = {name: {"mean": math.fsum(x[i] for x in losses) / len(losses),
                               "ci": [_quantile(distributions[i], alpha), _quantile(distributions[i], 1 - alpha)]}
                        for i, name in enumerate(("brier", "log_loss"))}
    return result


def promotion_gate(comparison, *, evidence=None):
    """Default shadow; tests passed or positive ROI never suffice for promotion."""
    comparison = comparison if isinstance(comparison, dict) else {}
    evidence = evidence if isinstance(evidence, dict) else {}
    reasons = []
    if comparison.get("schema_version") != "sporttery-paired-validation/v1":
        reasons.append("VALIDATED_COMPARISON_REQUIRED")
    if comparison.get("status") != "compared" or comparison.get("tainted") is not False:
        reasons.append("INDEPENDENT_TEST_REQUIRED")
    if comparison.get("pit_verified") is not True or comparison.get("same_coverage") is not True:
        reasons.append("PIT_AND_SAME_COVERAGE_REQUIRED")
    try:
        blocks = positive_int(comparison["effective_blocks"], "BLOCKS")
        minimum = positive_int(comparison["min_effective_blocks"], "MIN_BLOCKS")
        if minimum < 3 or blocks < minimum or comparison.get("record_count", 0) < blocks:
            raise ValidationError("INSUFFICIENT_BLOCKS")
        finite(comparison["confidence"], minimum=0.95, maximum=0.999)
    except (KeyError, TypeError, ValidationError):
        reasons.append("BLOCK_AND_CONFIDENCE_EVIDENCE_REQUIRED")
    for key in ("protocol_sha256", "candidate_sha256", "baseline_sha256"):
        try:
            require_hash(comparison.get(key))
        except ValidationError:
            reasons.append("COMPARISON_RECEIPTS_REQUIRED")
    deltas = comparison.get("deltas") or {}
    for metric in ("brier", "log_loss"):
        try:
            low, high = deltas[metric]["ci"]
            finite(low)
            finite(high)
            if low > high or (high >= 0 if metric == "brier" else high > 0):
                reasons.append(metric.upper() + "_NO_PAIRED_EVIDENCE")
        except (KeyError, TypeError, ValueError):
            reasons.append(metric.upper() + "_PAIRED_CI_REQUIRED")
    for key in ("engineering_checks", "settlement_rules", "calibration", "stability", "scope_coverage", "independent_test"):
        receipt = evidence.get(key, {})
        try:
            require_hash(receipt.get("sha256"))
            if receipt.get("status") != "passed" or receipt.get("comparison_sha256") != fingerprint(comparison):
                raise ValidationError("UNBOUND_REVIEW")
            if utc(receipt["reviewed_at"]) < utc(comparison["evaluation_as_of"]):
                raise ValidationError("REVIEW_PREDATES_EVALUATION")
        except (KeyError, AttributeError, ValidationError):
            reasons.append(key.upper() + "_REVIEW_REQUIRED")
    return {"mode": "shadow", "promotion_eligible": not reasons,
            "decision": "eligible_for_manual_release" if not reasons else "remain_shadow",
            "reasons": sorted(set(reasons)), "automatic_activation": False,
            "profitability_proven": False}


def ranking_stability(rankings, *, reference):
    """Compare supplied source-removal/stress rankings without inventing picks.

    Missing entries are reported, never filled with a fallback recommendation.
    These ranges are sensitivity diagnostics, not confidence intervals.
    """
    if not isinstance(rankings, dict) or reference not in rankings or not rankings:
        raise ValidationError("REFERENCE_RANKING_REQUIRED")
    for name, order in rankings.items():
        _text(name)
        if not isinstance(order, list) or len(set(order)) != len(order):
            raise ValidationError("INVALID_RANKING")
        for item in order:
            _text(item)
    base = rankings[reference]
    all_ids = sorted({item for order in rankings.values() for item in order})
    details = []
    for item in all_ids:
        positions = {name: order.index(item) + 1 if item in order else None for name, order in rankings.items()}
        available = [p for p in positions.values() if p is not None]
        details.append({"poster_id": item, "positions": positions,
                        "best_rank": min(available), "worst_rank": max(available),
                        "missing_scenarios": [name for name, pos in positions.items() if pos is None],
                        "stable_position": len(available) == len(rankings) and len(set(available)) == 1})
    top = set(base[:2])
    return {"mode": "shadow", "status": "compared" if base else "insufficient",
            "reference": reference, "details": details,
            "reference_top_two_retained": {name: sorted(top & set(order[:2])) for name, order in rankings.items()},
            "purchase_recommendations": [], "interpretation": "sensitivity_only_not_confidence_interval"}
