"""Pure, offline DLT randomness diagnostics and draw-clustered comparisons.

History rows have issue/date/front/back, strictly increasing issue and ISO date,
and sorted, distinct integer balls (35/5 and 12/2). No sorting, source repair,
file access, clock access, global RNG mutation, or optional packages are used.

paired_block_summary accepts chronological rows like:
    {"issue": "26001", "date": "2026-01-03",
     "differences": {"weighted-uniform/front_hits": 0.1}}
Each value is an already paired, equal-budget method-minus-baseline mean, NOT a
ticket outcome. Legacy weighted_minus_uniform: [front_delta, back_delta] is
also accepted. Optional integer seed identifies within-draw replicates: all
draws must use the same seed panel, and each (issue, seed) occurs once. Seeds
are averaged within draw before resampling; tickets never become observations.

Protocols are fixed in code, not evidence of prospective preregistration.
The caller must freeze inputs, this source, Python version, seed and budget.
"""

from collections.abc import Mapping
from datetime import date
import hashlib
from itertools import combinations
import json
import math
import random
import re
import sys


VERSION = "dlt-statistics-v2.1"
ALPHA = 0.05
BLOCK_LENGTHS = (100, 50, 200)
MIN_COMPLETE_BLOCKS = 2
TEST_DEFINITIONS = (
    ("front_frequency", "Pearson dispersion of all 35 single-number counts"),
    ("back_frequency", "Pearson dispersion of all 12 single-number counts"),
    ("front_pairs", "Pearson dispersion of all 595 unordered pair counts"),
    ("back_pairs", "Pearson dispersion of all 66 unordered pair counts"),
    ("front_adjacent_overlap", "Pearson dispersion of overlap sizes 0..5"),
    ("back_adjacent_overlap", "Pearson dispersion of overlap sizes 0..2"),
    ("cross_zone_relationship", "Squared norm of all 35x12 centered co-counts"),
)
_FRONT_PAIRS = tuple(combinations(range(35), 2))
_BACK_PAIRS = tuple(combinations(range(12), 2))
_FRONT_POPULATION = range(35)
_BACK_POPULATION = range(12)
_FRONT_BITS = tuple(1 << i for i in range(35))
_BACK_BITS = tuple(1 << i for i in range(12))


def _pair_lookup(n, pairs):
    lookup = [[-1] * n for _ in range(n)]
    for index, (a, b) in enumerate(pairs):
        lookup[a][b] = lookup[b][a] = index
    return tuple(map(tuple, lookup))


_FRONT_PAIR_LOOKUP = _pair_lookup(35, _FRONT_PAIRS)
_BACK_PAIR_LOOKUP = _pair_lookup(12, _BACK_PAIRS)


def _overlap_reference(n, k):
    numerators = tuple(math.comb(k, r) * math.comb(n - k, k - r)
                       for r in range(k + 1))
    common = math.lcm(*numerators)
    return numerators, math.comb(n, k), common, tuple(common // a for a in numerators)


_FRONT_OVERLAP = _overlap_reference(35, 5)
_BACK_OVERLAP = _overlap_reference(12, 2)


def _integer(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("INVALID_" + name)
    return value


def _budget(seed, replicates):
    _integer(seed, "SEED")
    _integer(replicates, "REPLICATES", 1)


def _identity(row):
    if not isinstance(row, Mapping):
        raise ValueError("ROW_MUST_BE_MAPPING")
    issue, day = row.get("issue"), row.get("date")
    if (not isinstance(issue, str) or not re.fullmatch(r"[0-9]{5}", issue)
            or int(issue[2:]) == 0):
        raise ValueError("INVALID_ISSUE")
    if not isinstance(day, str):
        raise ValueError("INVALID_DATE")
    try:
        parsed = date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError("INVALID_DATE") from exc
    if parsed.isoformat() != day:
        raise ValueError("DATE_MUST_BE_CANONICAL_ISO")
    if not 2007 <= parsed.year <= 2099 or parsed.year % 100 != int(issue[:2]):
        raise ValueError("ISSUE_DATE_MISMATCH")
    return issue, day


def _sequence(rows):
    if not isinstance(rows, (list, tuple)):
        raise ValueError("ROWS_MUST_BE_LIST_OR_TUPLE")


def _validate_rows(rows):
    _sequence(rows)
    result = []
    prior_issue = prior_date = ""
    for row in rows:
        issue, day = _identity(row)
        if issue <= prior_issue or day <= prior_date:
            raise ValueError("ROWS_NOT_STRICTLY_CHRONOLOGICAL_OR_DUPLICATE")
        item = {"issue": issue, "date": day}
        for key, k, n in (("front", 5, 35), ("back", 2, 12)):
            balls = row.get(key)
            if (not isinstance(balls, (list, tuple)) or len(balls) != k
                    or any(type(v) is not int or not 1 <= v <= n for v in balls)
                    or any(a >= b for a, b in zip(balls, balls[1:]))):
                raise ValueError("INVALID_SORTED_" + key.upper())
            item[key] = list(balls)
        result.append(item)
        prior_issue, prior_date = issue, day
    return result


def _adjacency(rows):
    edges, excluded = [], []
    for index in range(1, len(rows)):
        a, b = rows[index - 1]["issue"], rows[index]["issue"]
        if a[:2] == b[:2] and int(b) == int(a) + 1:
            edges.append(index)
        else:
            excluded.append({"after": a, "before": b,
                             "reason": "YEAR_BOUNDARY_UNVERIFIED" if a[:2] != b[:2]
                             else "ISSUE_GAP"})
    return frozenset(edges), excluded


def order_statistic_baseline(N, k, position):
    """Return P(X_(position)=x), indexed by x-1; position is ONE based.

    There are C(x-1, position-1) C(N-x, k-position) subsets with x at that
    sorted position out of C(N,k) equiprobable subsets. Impossible slots are 0.
    """
    _integer(N, "N", 1)
    _integer(k, "K", 1)
    _integer(position, "POSITION", 1)
    if not 1 <= position <= k <= N:
        raise ValueError("REQUIRE_1_LE_POSITION_LE_K_LE_N")
    denominator = math.comb(N, k)
    return [(math.comb(x - 1, position - 1) * math.comb(N - x, k - position)
             / denominator if position <= x <= N - k + position else 0.0)
            for x in range(1, N + 1)]


def holm_adjust(p_values):
    """Holm step-down adjusted p-values; None retains its family slot.

    Unavailable tests are treated as p=1 for multiplicity, but their returned
    value remains None. No independence between tests is assumed.
    """
    _sequence(p_values)
    valid = []
    for index, value in enumerate(p_values):
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= 1):
            raise ValueError("INVALID_P_VALUE")
        valid.append((float(value), index))
    adjusted, running = [None] * len(p_values), 0.0
    for rank, (value, index) in enumerate(sorted(valid)):
        running = max(running, min(1.0, (len(p_values) - rank) * value))
        adjusted[index] = running
    return adjusted


def _count_draws(draws, edges):
    front, back = [0] * 35, [0] * 12
    front_pairs, back_pairs = [0] * 595, [0] * 66
    front_overlap, back_overlap, cross = [0] * 6, [0] * 3, [0] * 420
    prior_front = prior_back = 0
    for index, (f, b) in enumerate(draws):
        fm = bm = 0
        b0, b1 = b
        for x in f:
            front[x] += 1
            fm |= _FRONT_BITS[x]
            offset = x * 12
            cross[offset + b0] += 1
            cross[offset + b1] += 1
        for y in b:
            back[y] += 1
            bm |= _BACK_BITS[y]
        for x, y in combinations(f, 2):
            front_pairs[_FRONT_PAIR_LOOKUP[x][y]] += 1
        back_pairs[_BACK_PAIR_LOOKUP[b0][b1]] += 1
        if index in edges:
            front_overlap[(fm & prior_front).bit_count()] += 1
            back_overlap[(bm & prior_back).bit_count()] += 1
        prior_front, prior_back = fm, bm
    return (front, back, front_pairs, back_pairs, front_overlap, back_overlap, cross)


def _scores(counts, n):
    # Fixed totals make sum(count**2) exactly order-equivalent to Pearson T.
    # LCM weights likewise compare overlap Pearson statistics without float ties.
    scores = [sum(c * c for c in group) for group in counts[:4]]
    for group, reference in zip(counts[4:6], (_FRONT_OVERLAP, _BACK_OVERLAP)):
        scores.append(sum(c * c * w for c, w in zip(group, reference[3])))
    scores.append(sum((n * counts[6][x * 12 + y] - fx * by) ** 2
                      for x, fx in enumerate(counts[0])
                      for y, by in enumerate(counts[1])))
    return scores


def _statistic_values(scores, n, m):
    if n < 2:
        return [None] * len(TEST_DEFINITIONS)
    expected = (n * 5 / 35, n * 2 / 12, n * 10 / 595, n / 66)
    totals = (n * 5, n * 2, n * 10, n)
    values = [max(0.0, score / mean - total)
              for score, mean, total in zip(scores[:4], expected, totals)]
    for score, reference in zip(scores[4:6], (_FRONT_OVERLAP, _BACK_OVERLAP)):
        values.append(max(0.0, reference[1] * score / (m * reference[2]) - m)
                      if m else None)
    vf, vb = (5 / 35) * (30 / 35), (2 / 12) * (10 / 12)
    values.append(scores[6] / (n ** 3 * vf * vb))
    return values


def _mc_error(extreme, replicates):
    b, e, z = replicates, extreme, 1.959963984540054
    p = (1 + e) / (b + 1)
    q = e / b
    denominator = 1 + z * z / b
    center = (q + z * z / (2 * b)) / denominator
    half = z * math.sqrt(q * (1 - q) / b + z * z / (4 * b * b)) / denominator
    lower, upper = max(0.0, center - half), min(1.0, center + half)
    smoothed_q = (e + 0.5) / (b + 1)
    return {
        "p_value": p,
        "extreme_count": e,
        "mc_standard_error": math.sqrt(b * smoothed_q * (1 - smoothed_q)) / (b + 1),
        "mc_tail_probability_interval_95": [lower, upper],
        "mc_p_value_interval_95": [(1 + b * lower) / (b + 1),
                                    (1 + b * upper) / (b + 1)],
    }


def _audit_protocol():
    return {
        "id": VERSION + "/audit-7",
        "null": "IID draws; independent uniform 5-subsets of 1..35 and 2-subsets of 1..12",
        "calibration": "Full-draw simulation, never independent-ball multinomial calibration",
        "test_family": [{"id": key, "statistic": description, "tail": "upper_inclusive"}
                        for key, description in TEST_DEFINITIONS],
        "family_size": len(TEST_DEFINITIONS),
        "alpha": ALPHA,
        "multiplicity": "Holm; unavailable tests retain family slots with p=1",
        "minimum_draws": 2,
        "adjacency": "Only consecutive issue suffixes within the same year; no gap bridging",
        "frequency_formula": "sum((count - expected)^2 / expected)",
        "overlap_pmf": "C(k,r)*C(N-k,k-r)/C(N,k)",
        "cross_zone_formula": "sum((n*C_fb-C_f*C_b)^2)/(n^3*p_f*(1-p_f)*p_b*(1-p_b))",
        "prospective_registration_claimed": False,
    }


def audit_history(rows, seed=0, replicates=999):
    """Return a frozen seven-test, JSON-compatible retrospective audit.

    All statistics are upper-tail omnibus tests, not 1,000+ post-hoc individual
    number tests. Complete draws are sampled without replacement, including the
    shared middle draw of successive overlap observations. Memory is O(n), not
    O(n*replicates); time is O(n*replicates) for fixed lottery dimensions.
    """
    _budget(seed, replicates)
    clean = _validate_rows(rows)
    n = len(clean)
    edges, excluded = _adjacency(clean)
    counts = _count_draws(((tuple(x - 1 for x in r["front"]),
                            tuple(x - 1 for x in r["back"])) for r in clean), edges)
    scores = _scores(counts, n)
    values = _statistic_values(scores, n, len(edges))
    active = [i for i, value in enumerate(values) if value is not None]
    extremes = [0] * len(TEST_DEFINITIONS)
    rng = random.Random(seed)
    sample = rng.sample
    if active:
        for _ in range(replicates):
            simulated = _count_draws(((sample(_FRONT_POPULATION, 5),
                                      sample(_BACK_POPULATION, 2)) for _ in range(n)), edges)
            null_scores = _scores(simulated, n)
            for i in active:
                extremes[i] += null_scores[i] >= scores[i]
    tests = []
    for i, (key, _) in enumerate(TEST_DEFINITIONS):
        available = values[i] is not None
        test = {"id": key, "status": "OK" if available else "INSUFFICIENT_DATA",
                "sample_size": len(edges) if i in (4, 5) else n,
                "statistic": values[i],
                "exact_calibration_score": str(scores[i]) if available else None,
                "replicates_used": replicates if available else 0,
                "p_value": None, "extreme_count": None, "mc_standard_error": None,
                "mc_tail_probability_interval_95": None, "mc_p_value_interval_95": None}
        if available:
            test.update(_mc_error(extremes[i], replicates))
        tests.append(test)
    adjusted = holm_adjust([t["p_value"] for t in tests])
    for test, p in zip(tests, adjusted):
        test["p_value_holm"] = p
        test["reject_null"] = p <= ALPHA if p is not None else None
        test["decision"] = ("NOT_TESTED" if p is None else "REJECT_FAIR_IID_NULL"
                            if p <= ALPHA else "NOT_REJECTED")
    observed = {}
    for key, singles, pairs, overlaps, pair_labels, reference, k, high in (
            ("front", counts[0], counts[2], counts[4], _FRONT_PAIRS, _FRONT_OVERLAP, 5, 35),
            ("back", counts[1], counts[3], counts[5], _BACK_PAIRS, _BACK_OVERLAP, 2, 12)):
        probabilities = [a / reference[1] for a in reference[0]]
        observed[key] = {
            "single_counts": singles, "single_expected": n * k / high,
            "pair_counts": [{"numbers": [a + 1, b + 1], "count": c}
                            for (a, b), c in zip(pair_labels, pairs)],
            "pair_expected": n * math.comb(k, 2) / math.comb(high, 2),
            "adjacent_overlap_counts": overlaps,
            "adjacent_overlap_probabilities": probabilities,
            "adjacent_overlap_expected": [len(edges) * p for p in probabilities],
        }
    observed["cross_zone_counts"] = [counts[6][i * 12:(i + 1) * 12] for i in range(35)]
    protocol = _audit_protocol()
    rejected = any(t["reject_null"] is True for t in tests)
    return {
        "schema_version": VERSION, "analysis": "retrospective_randomness_audit",
        "status": "OK" if len(active) == len(tests) else "PARTIAL" if active else "INSUFFICIENT_DATA",
        "n_draws": n, "first_issue": clean[0]["issue"] if n else None,
        "last_issue": clean[-1]["issue"] if n else None,
        "eligible_adjacent_pairs": len(edges), "excluded_adjacent_pairs": excluded,
        "protocol": protocol,
        "protocol_sha256": hashlib.sha256(json.dumps(protocol, sort_keys=True,
                                                     separators=(",", ":")).encode()).hexdigest(),
        "calibration": {
            "seed": seed, "replicates": replicates, "rng": "python.random.Random/MT19937",
            "python_version": sys.version.split()[0], "p_formula": "(1 + extreme) / (B + 1)",
            "extreme_rule": "null_integer_score >= observed_integer_score",
            "minimum_p_value": 1 / (replicates + 1),
            "resolution_allows_holm_rejection": len(tests) / (replicates + 1) <= ALPHA,
            "mc_se_formula": "sqrt(B*q_tilde*(1-q_tilde))/(B+1); q_tilde=(extreme+0.5)/(B+1)",
            "mc_interval_method": "Marginal Wilson 95% for binomial null tail; also mapped to plus-one p scale",
            "mc_error_scope": "Simulation error only, not history uncertainty or simultaneous intervals",
        },
        "tests": tests, "observed": observed,
        "conclusion": "ANOMALY_REQUIRES_INVESTIGATION" if rejected else
                      "NOT_REJECTED_NOT_PROVEN_RANDOM" if active else "INSUFFICIENT_DATA",
        "randomness_proven": False, "predictability_established": False,
        "automatic_weight_change": False,
        "limitations": [
            "A rejection first calls for source, missingness, rule and mechanism investigation.",
            "Non-rejection does not prove randomness; detected deviation does not establish predictability.",
            "These seven statistics do not exhaust alternatives; current history is retrospective, not unseen evidence.",
            "Source authenticity, non-random missingness and real-time availability are not certified here.",
        ],
    }


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("DIFFERENCES_MUST_BE_FINITE_NUMBERS")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("DIFFERENCES_MUST_BE_FINITE_NUMBERS") from exc
    if not math.isfinite(result):
        raise ValueError("DIFFERENCES_MUST_BE_FINITE_NUMBERS")
    return result


def _paired_rows(per_draw):
    _sequence(per_draw)
    grouped, metrics, seeded = [], None, None
    prior_issue = prior_date = ""
    for row in per_draw:
        issue, day = _identity(row)
        has_seed = "seed" in row
        if seeded is not None and has_seed != seeded:
            raise ValueError("MIXED_AGGREGATED_AND_SEEDED_ROWS")
        seeded = has_seed
        replicate_seed = _integer(row["seed"], "ROW_SEED") if has_seed else None
        if "differences" in row and "weighted_minus_uniform" in row:
            raise ValueError("AMBIGUOUS_DIFFERENCE_FORMAT")
        if "weighted_minus_uniform" in row:
            delta = row["weighted_minus_uniform"]
            if not isinstance(delta, (list, tuple)) or len(delta) != 2:
                raise ValueError("LEGACY_DIFFERENCE_REQUIRES_FRONT_AND_BACK")
            differences = dict(zip(("front_hits", "back_hits"), delta))
        else:
            differences = row.get("differences")
        if (not isinstance(differences, Mapping) or not differences
                or any(not isinstance(key, str) or not key for key in differences)):
            raise ValueError("DIFFERENCES_MUST_BE_NONEMPTY_METRIC_MAP")
        keys = tuple(sorted(differences))
        if metrics is not None and keys != metrics:
            raise ValueError("INCONSISTENT_METRICS_NO_SILENT_COMPLETE_CASE_FILTER")
        metrics = keys
        values = tuple(_finite_number(differences[key]) for key in metrics)
        if issue == prior_issue:
            if day != prior_date:
                raise ValueError("DRAW_DATE_CONFLICT")
            if not has_seed:
                raise ValueError("DUPLICATE_DRAW_REQUIRES_UNIQUE_SEEDS")
            if replicate_seed in grouped[-1]["seeds"]:
                raise ValueError("DUPLICATE_DRAW_SEED")
            grouped[-1]["seeds"].add(replicate_seed)
            grouped[-1]["values"].append(values)
        else:
            if issue <= prior_issue or day <= prior_date:
                raise ValueError("ROWS_NOT_STRICTLY_CHRONOLOGICAL_OR_DUPLICATE")
            grouped.append({"issue": issue, "date": day, "seeds": {replicate_seed},
                            "values": [values]})
        prior_issue, prior_date = issue, day
    if any(group["seeds"] != grouped[0]["seeds"] for group in grouped):
        raise ValueError("UNBALANCED_SEED_PANEL")
    averages = [[math.fsum(values[i] / len(group["values"]) for values in group["values"])
                 for i in range(len(metrics))] for group in grouped]
    return grouped, metrics or (), averages, len(grouped[0]["seeds"]) if seeded else None


def _quantile(ordered, p):
    index = (len(ordered) - 1) * p
    lower = int(index)
    if lower == len(ordered) - 1:
        return ordered[lower]
    fraction = index - lower
    return ordered[lower] * (1 - fraction) + ordered[lower + 1] * fraction


def paired_block_summary(per_draw, seed=0, replicates=999):
    """95% circular moving-block percentile intervals for paired draw means.

    All metrics share sampled draw indices. Fixed block lengths are 100/50/200;
    each needs at least 2 full blocks and 2 bootstrap replicates. This is only a
    computation floor, not a sufficient-evidence threshold. Intervals are
    marginal, assume suitably stationary weak dependence, and never certify a
    predictive advantage. Missing/failed metrics must not be silently dropped.
    """
    _budget(seed, replicates)
    grouped, metrics, values, seed_count = _paired_rows(per_draw)
    n = len(grouped)
    columns = list(zip(*values))
    scales = [max(map(abs, column)) or 1.0 for column in columns]
    normalized = [[value / scale for value in column] for column, scale in zip(columns, scales)]
    means = ({key: math.fsum(column) / n * scale
              for key, column, scale in zip(metrics, normalized, scales)} if n else None)
    prefixes = []
    for column in normalized:
        prefix = [0.0]
        for value in column + column:
            prefix.append(prefix[-1] + value)
        prefixes.append(prefix)
    results = []
    for length in BLOCK_LENGTHS:
        enough = n >= MIN_COMPLETE_BLOCKS * length and replicates >= 2
        result = {"block_length": length, "complete_blocks": n // length,
                  "status": "COMPUTED" if enough else "INSUFFICIENT_DATA" if n < 2 * length
                  else "INSUFFICIENT_REPLICATES",
                  "limited_blocks": n // length < 5,
                  "replicates_used": replicates if enough else 0,
                  "intervals": {key: None for key in metrics}}
        if enough:
            # Substreams are stable if a sensitivity result is computed on its own.
            rng = random.Random(f"{VERSION}/paired/{seed}/{length}")
            samples = [[] for _ in metrics]
            full_blocks, remainder = divmod(n, length)
            for _ in range(replicates):
                starts = [rng.randrange(n) for _ in range(full_blocks)]
                last = rng.randrange(n) if remainder else None
                for column_index, prefix in enumerate(prefixes):
                    total = math.fsum(prefix[start + length] - prefix[start] for start in starts)
                    if remainder:
                        total += prefix[last + remainder] - prefix[last]
                    samples[column_index].append(total / n)
            for key, sample, scale in zip(metrics, samples, scales):
                sample.sort()
                result["intervals"][key] = [_quantile(sample, p) * scale for p in (0.025, 0.975)]
        results.append(result)
    _, excluded = _adjacency(grouped)
    computed = sum(item["status"] == "COMPUTED" for item in results)
    return {
        "schema_version": VERSION, "analysis": "paired_draw_block_bootstrap",
        "status": "OK" if computed == 3 else "PARTIAL" if computed else "INSUFFICIENT_DATA",
        "n_draws": n, "n_input_rows": len(per_draw), "seed_replicates_per_draw": seed_count,
        "inference_unit": "draw_not_seed_or_ticket", "effective_independent_samples": None,
        "mean_paired_difference": means, "metric_names": list(metrics),
        "default_block_length": 100, "block_lengths": list(BLOCK_LENGTHS), "blocks": results,
        "excluded_adjacency_from_issue_metadata": excluded,
        "constant_metrics": [key for key, column in zip(metrics, columns) if len(set(column)) == 1],
        "protocol": {
            "id": VERSION + "/paired-blocks", "seed": seed, "replicates": replicates,
            "python_version": sys.version.split()[0], "rng": "python.random.Random/MT19937",
            "method": "circular_moving_block_percentile", "confidence_level": 0.95,
            "block_lengths": list(BLOCK_LENGTHS), "minimum_complete_blocks": MIN_COMPLETE_BLOCKS,
            "minimum_replicates": 2, "resample_size": n,
            "quantile": "linear interpolation at (B-1)*p",
            "pairing": "average the identical seed panel within each draw, then equally weight draws",
            "resampling": "shared draw blocks across all metrics; final block truncated to n",
            "time_unit": "observed draws; gaps are disclosed, never imputed",
            "simultaneous_intervals": False, "prospective_registration_claimed": False,
        },
        "advantage_established": False,
        "limitations": [
            "Seed and ticket counts do not increase the number of draw observations.",
            "Two blocks is a computation floor, not a sufficiency or model-promotion threshold.",
            "Circular blocks join the endpoints artificially and require approximate stationarity and weak dependence.",
            "All 100/50/200 sensitivities must be shown, not selected by favorability.",
            "Intervals are marginal; low replicate counts poorly resolve 2.5% tails.",
            "A constant empirical series cannot quantify unseen outcomes; a zero-width interval is not proof.",
            "Observed-draw blocks can bridge missing issues; non-random missingness invalidates interpretation.",
            "Coverage structure, retrospective reuse and forecasting increment require separate evidence.",
        ],
    }


def history_before_target(rows, target, window=100):
    """Select strictly earlier observations without using target/future balls.

    target only needs issue/date. Calendar labels are not proof that the data
    were available at the historical forecast time. The input is not modified.
    """
    _integer(window, "WINDOW", 1)
    clean = _validate_rows(rows)
    issue, day = _identity(target)
    return [row for row in clean if row["issue"] < issue and row["date"] < day][-window:]


def check_temporal_isolation(train_rows, validation_rows, test_rows):
    """Check ALL rows and pairwise split boundaries, not only the last target.

    This is a pure metadata check. It does not certify first-seen timestamps,
    frozen predictions, untouched test history, or label-horizon availability.
    """
    splits = {"train": _validate_rows(train_rows), "validation": _validate_rows(validation_rows),
              "test": _validate_rows(test_rows)}
    violations = []
    for name, rows in splits.items():
        if not rows:
            violations.append({"reason": "EMPTY_SPLIT", "split": name})
    for left, right in combinations(splits, 2):
        a, b = splits[left], splits[right]
        if not a or not b:
            continue
        overlap = sorted({r["issue"] for r in a} & {r["issue"] for r in b})
        if overlap:
            violations.append({"reason": "OVERLAPPING_ISSUES", "splits": [left, right],
                               "issues": overlap})
        if a[-1]["issue"] >= b[0]["issue"] or a[-1]["date"] >= b[0]["date"]:
            violations.append({"reason": "TEMPORAL_BOUNDARY_LEAK", "splits": [left, right]})
    return {"ok": not violations, "violations": violations,
            "split_sizes": {name: len(rows) for name, rows in splits.items()},
            "prospective_validity_established": False,
            "scope": "issue/date order only; availability, multi-period label horizons and prior reuse are not certified"}
