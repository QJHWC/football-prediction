"""Exact, standard-library DLT coverage under the seven-tier rule from 26014.

Public results are JSON-compatible. Tickets use ``front``/``back`` integer
lists; normalization never changes caller-owned data. Evaluation accepts 1-5
tickets, including repeated whole tickets (multiplicity affects winner counts,
not the union). Fresh candidates are distinct; search may retain its baseline.
No I/O is performed.

``evaluate_portfolio(tickets)`` returns integer counts over SPACE, float display
probabilities, exact fractions, and distributions with string keys. Constructors
return ``tickets``, ``evaluation``, ``status`` and ``evidence``; the optimizer
also returns ``baseline_evaluation``, ``budget``, ``trace`` and
``improvement_trace``. All cached values are immutable and caches are bounded.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
from math import comb, gcd
import random


VERSION = "dlt-coverage-v2.0.0"
ENGINE_VERSION = "membership-hit-vectors-v1"
SEARCH_VERSION = "shortlist-greedy-single-replace-v1"
RULES_VERSION = "dlt-26014-hit-conditions-v1"
FRONT_SPACE = 324632
BACK_SPACE = 66
SPACE = 21425712
SINGLE_ANY_PRIZE_COUNT = 1429197
SINGLE_HIGH_HIT_COUNT = 94521
MAX_TICKETS = 5
MAX_BUDGET = 128
MAX_STARTS = 8
ZONE_CACHE_SIZE = 64
COVERAGE_CACHE_SIZE = 512

__all__ = [
    "VERSION", "ENGINE_VERSION", "SEARCH_VERSION", "RULES_VERSION", "SPACE",
    "FRONT_SPACE", "BACK_SPACE", "SINGLE_ANY_PRIZE_COUNT", "SINGLE_HIGH_HIT_COUNT",
    "MAX_TICKETS", "MAX_BUDGET", "MAX_STARTS", "ZONE_CACHE_SIZE", "COVERAGE_CACHE_SIZE",
    "rules_info", "validate_ticket", "validate_tickets", "prize_level", "winning_tier",
    "prize_tier", "judge_ticket", "judge_portfolio", "hypergeometric_hit_counts",
    "zone_hit_vector_counts", "evaluate_portfolio", "single_ticket_oracle",
    "proven_high_hit", "optimize_any_prize", "relabel_portfolio", "portfolio_signature",
]

# Rows are exact front hits 0..5, columns exact back hits 0..2; 0 is no prize.
_PRIZE_LEVELS = ((0, 0, 7), (0, 0, 7), (0, 7, 6),
                 (7, 6, 5), (5, 4, 3), (3, 2, 1))
_RULE_SOURCE = "https://m.lottery.gov.cn/ksjz/m/yxgz_dlt/"
_EFFECTIVE_SOURCE = "https://m.lottery.gov.cn/zx/zj/20260205/10052318.html"


def rules_info():
    """Return a fresh rule manifest, not a historical or monetary settlement."""
    return {
        "version": RULES_VERSION,
        "effective_from_issue": "26014",
        "effective_from_draw_date": "2026-02-02",
        "scope": "basic ticket hit conditions only; no monetary settlement",
        "front": {"population": 35, "draw": 5, "ticket": 5},
        "back": {"population": 12, "draw": 2, "ticket": 2},
        "space": SPACE,
        "prize_levels": 7,
        "winning_tiers": {str(level): [[h, b] for h in range(5, -1, -1)
                                       for b in range(2, -1, -1) if _PRIZE_LEVELS[h][b] == level]
                          for level in range(1, 8)},
        "winning_conditions": [
            {"front_hits": h, "back_hits": b, "prize_level": level}
            for h, row in enumerate(_PRIZE_LEVELS)
            for b, level in enumerate(row) if level
        ],
        "any_prize": "h >= 3 or b == 2 or (h >= 2 and b >= 1)",
        "high_hit": "h >= 3 and b >= 1 on the same ticket",
        "high_hit_is_official_prize_level": False,
        "sources": [_RULE_SOURCE, _EFFECTIVE_SOURCE],
        "historical_rules_inferred": False,
        "historical_unverified_rule_scope": "hit_counts_only",
        "payouts_calculated": False,
    }


def _integer(value, low, high, error):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(error)
    return value


def _numbers(values, size, population, error):
    if (not isinstance(values, (list, tuple)) or len(values) != size
            or any(type(n) is not int or not 1 <= n <= population for n in values)
            or len(set(values)) != size):
        raise ValueError(error)
    return tuple(sorted(values))


def validate_ticket(ticket):
    """Return normalized copies; reject strings, booleans and repeated numbers."""
    if not isinstance(ticket, Mapping):
        raise ValueError("INVALID_TICKET")
    front = _numbers(ticket.get("front"), 5, 35, "INVALID_FRONT")
    back = _numbers(ticket.get("back"), 2, 12, "INVALID_BACK")
    return {"front": list(front), "back": list(back)}


def validate_tickets(tickets):
    """Accept repeated whole tickets, but never silently truncate or simulate."""
    if not isinstance(tickets, (list, tuple)):
        raise ValueError("INVALID_TICKETS")
    _integer(len(tickets), 1, MAX_TICKETS, "COUNT_OUT_OF_RANGE_1_5")
    return [validate_ticket(ticket) for ticket in tickets]


def prize_level(front_hits, back_hits):
    """Classify one ticket's exact hits as 0 (none) or official level 1..7."""
    _integer(front_hits, 0, 5, "INVALID_FRONT_HITS")
    _integer(back_hits, 0, 2, "INVALID_BACK_HITS")
    return _PRIZE_LEVELS[front_hits][back_hits]


def winning_tier(h, b):
    """Public integration alias: 0 means no prize, 1..7 are current tiers."""
    return prize_level(h, b)


prize_tier = winning_tier


def judge_ticket(ticket, draw):
    """Classify a single current-rule draw without guessing an issue or payout."""
    ticket, draw = validate_ticket(ticket), validate_ticket(draw)
    h = len(set(ticket["front"]).intersection(draw["front"]))
    b = len(set(ticket["back"]).intersection(draw["back"]))
    level = prize_level(h, b)
    return {"front_hits": h, "back_hits": b, "prize_level": level,
            "any_prize": level != 0, "high_hit": h >= 3 and b >= 1,
            "jackpot": level == 1}


def judge_portfolio(tickets, draw):
    """Do not combine front hits on one ticket with back hits on another."""
    tickets, draw = validate_tickets(tickets), validate_ticket(draw)
    results = [judge_ticket(ticket, draw) for ticket in tickets]
    levels = [result["prize_level"] for result in results if result["any_prize"]]
    return {"tickets": results, "any_prize": bool(levels),
            "zero_prize": not levels, "high_hit": any(r["high_hit"] for r in results),
            "jackpot": any(r["jackpot"] for r in results),
            "best_prize": min(levels, default=0), "winning_ticket_count": len(levels)}


def hypergeometric_hit_counts(population, ticket_size, draw_size):
    """Counts for hits 0..draw_size, with impossible outcomes represented by 0."""
    _integer(population, 1, 35, "INVALID_POPULATION_1_35")
    _integer(ticket_size, 0, population, "INVALID_TICKET_SIZE")
    _integer(draw_size, 0, population, "INVALID_DRAW_SIZE")
    return tuple(comb(ticket_size, h) * comb(population - ticket_size, draw_size - h)
                 if h <= ticket_size and draw_size - h <= population - ticket_size else 0
                 for h in range(draw_size + 1))


def _signature(number_sets, population):
    membership = [0] * population
    for i, numbers in enumerate(number_sets):
        for n in numbers:
            membership[n - 1] |= 1 << i
    groups = Counter(membership)
    return tuple(groups.get(mask, 0) for mask in range(1 << len(number_sets)))


def portfolio_signature(tickets):
    """Exact structural key, JSON-compatible and invariant to number relabeling.

    Ticket order is retained: do not independently permute the two zones.
    Equal signatures imply equal whole evaluation results. Cache keys use the
    complete integer tuples, not merely pairwise overlaps or probabilistic hashes.
    """
    tickets = validate_tickets(tickets)
    return {"version": ENGINE_VERSION, "rules_version": RULES_VERSION,
            "ticket_count": len(tickets),
            "front_cell_sizes": list(_signature([t["front"] for t in tickets], 35)),
            "back_cell_sizes": list(_signature([t["back"] for t in tickets], 12))}


@lru_cache(maxsize=ZONE_CACHE_SIZE)
def _zone_vectors(signature, draw_size, ticket_count):
    """Coefficient DP equivalent to enumerating every unordered zone draw.

    Numbers in a membership cell are interchangeable. Selecting x of its g
    numbers contributes C(g,x) identical hit vectors. Packed lanes never carry:
    every hit count is at most draw_size. Descending draw counts prevent using
    a cell twice, and cell 0 completes each partial selection at the end.
    """
    bits = max(1, draw_size.bit_length())
    states = [{} for _ in range(draw_size + 1)]
    states[0][0] = 1
    for mask, size in enumerate(signature[1:], 1):
        if not size:
            continue
        increment = sum(1 << (bits * i) for i in range(ticket_count) if mask & (1 << i))
        choices = [(x * increment, comb(size, x)) for x in range(1, min(size, draw_size) + 1)]
        for used in range(draw_size, 0, -1):
            target = states[used]
            for picked, (delta, multiplicity) in enumerate(choices[:used], 1):
                for code, weight in states[used - picked].items():
                    key = code + delta
                    target[key] = target.get(key, 0) + weight * multiplicity
    totals = {}
    for used, bucket in enumerate(states):
        remaining = draw_size - used
        if remaining > signature[0]:
            continue
        multiplicity = comb(signature[0], remaining)
        for code, weight in bucket.items():
            totals[code] = totals.get(code, 0) + weight * multiplicity
    lane_mask = (1 << bits) - 1
    return tuple((tuple((code >> (bits * i)) & lane_mask for i in range(ticket_count)), weight)
                 for code, weight in sorted(totals.items()))


def zone_hit_vector_counts(number_sets, population, draw_size):
    """Small-space/oracle helper: return a fresh {tuple_of_hits: integer_count}.

    At most five nonempty number sets, population <= 35 and draw_size <= 5
    keep the structural cache bounded in both entry count and entry size.
    This helper's tuple keys are mathematical vectors, not JSON object keys.
    """
    _integer(population, 1, 35, "INVALID_POPULATION_1_35")
    _integer(draw_size, 0, min(population, 5), "INVALID_DRAW_SIZE_0_5")
    if not isinstance(number_sets, (list, tuple)) or not 1 <= len(number_sets) <= 5:
        raise ValueError("INVALID_NUMBER_SETS")
    normalized = []
    for numbers in number_sets:
        if not isinstance(numbers, (list, tuple)) or not 1 <= len(numbers) <= population:
            raise ValueError("INVALID_NUMBER_SET")
        normalized.append(_numbers(numbers, len(numbers), population, "INVALID_NUMBER_SET"))
    return dict(_zone_vectors(_signature(normalized, population), draw_size, len(normalized)))


def _combine_vectors(front_vectors, back_vectors, ticket_count):
    best_counts, winner_counts, high_count = [0] * 8, [0] * (ticket_count + 1), 0
    for front_hits, front_weight in front_vectors:
        rows = tuple(_PRIZE_LEVELS[h] for h in front_hits)
        for back_hits, back_weight in back_vectors:
            best, winners, high = 8, 0, False
            for h, b, row in zip(front_hits, back_hits, rows):
                level = row[b]
                if level:
                    winners += 1
                    if level < best:
                        best = level
                if h >= 3 and b >= 1:
                    high = True
            weight = front_weight * back_weight
            best_counts[best if winners else 0] += weight
            winner_counts[winners] += weight
            if high:
                high_count += weight
    return tuple(best_counts), tuple(winner_counts), high_count


@lru_cache(maxsize=COVERAGE_CACHE_SIZE)
def _coverage_counts(front_signature, back_signature, ticket_count):
    front = _zone_vectors(front_signature, 5, ticket_count)
    back = _zone_vectors(back_signature, 2, ticket_count)
    return _combine_vectors(front, back, ticket_count), len(front), len(back)


def _fraction(numerator, denominator=SPACE, *, reduce=False):
    divisor = gcd(numerator, denominator) if reduce else 1
    return {"numerator": numerator // divisor, "denominator": denominator // divisor}


def _evaluation_result(best, winners, high, ticket_count):
    if sum(best) != SPACE or sum(winners) != SPACE or best[0] != winners[0]:
        raise AssertionError("EXACT_SPACE_CONSERVATION_FAILED")
    counts = {"any_prize": SPACE - best[0], "high_hit": high,
              "zero_prize": best[0], "jackpot": best[1]}
    expectation_numerator = sum(i * n for i, n in enumerate(winners))
    return {
        "version": VERSION, "rules": rules_info(), "space": SPACE,
        "ticket_count": ticket_count, "status": "EXACT",
        "counts": counts,
        "probabilities": {key: value / SPACE for key, value in counts.items()},
        "probability_fractions": {key: _fraction(value) for key, value in counts.items()},
        "best_prize_counts": {str(i): n for i, n in enumerate(best)},
        "winning_ticket_count_counts": {str(i): n for i, n in enumerate(winners)},
        "expected_winning_tickets": expectation_numerator / SPACE,
        "expected_winning_tickets_fraction": _fraction(expectation_numerator),
        "assumptions": ["uniform unordered draws without replacement in each zone",
                        "front and back draws independent", "all tickets share one draw"],
        "metrics_are_not_additive": True,
    }


def evaluate_portfolio(tickets):
    """Exact union/distribution over all 324632 * 66 shared DLT outcomes."""
    tickets = validate_tickets(tickets)
    count = len(tickets)
    fs = _signature([t["front"] for t in tickets], 35)
    bs = _signature([t["back"] for t in tickets], 12)
    (best, winners, high), front_states, back_states = _coverage_counts(fs, bs, count)
    result = _evaluation_result(best, winners, high, count)
    result["unique_ticket_count"] = len({_ticket_key(ticket) for ticket in tickets})
    result["duplicate_ticket_count"] = count - result["unique_ticket_count"]
    result["evidence"] = {
        "engine": ENGINE_VERSION, "method": "exact_membership_cell_hit_vector_dp",
        "integer_arithmetic": True, "simulation_used": False,
        "front_draw_count": FRONT_SPACE, "back_draw_count": BACK_SPACE,
        "front_hit_vector_count": front_states, "back_hit_vector_count": back_states,
        "front_membership_cell_sizes": list(fs), "back_membership_cell_sizes": list(bs),
        "cache_limits": {"zone_entries": ZONE_CACHE_SIZE, "coverage_entries": COVERAGE_CACHE_SIZE},
    }
    return result


def single_ticket_oracle():
    """Independent closed-form hypergeometric oracle, with a 6-by-3 hit table."""
    front = hypergeometric_hit_counts(35, 5, 5)
    back = hypergeometric_hit_counts(12, 2, 2)
    joint = [[a * b for b in back] for a in front]
    best, high = [0] * 8, 0
    for h, row in enumerate(joint):
        for b, count in enumerate(row):
            best[_PRIZE_LEVELS[h][b]] += count
            if h >= 3 and b >= 1:
                high += count
    result = _evaluation_result(best, [best[0], SPACE - best[0]], high, 1)
    result.update(joint_hit_counts=joint,
                  joint_hit_probabilities=[[n / SPACE for n in row] for row in joint],
                  evidence={"method": "independent_hypergeometric_formula", "simulation_used": False})
    return result


def _ticket_key(ticket):
    return tuple(ticket["front"]), tuple(ticket["back"])


def _seed(seed):
    if type(seed) is not int:
        raise ValueError("SEED_MUST_BE_INTEGER")
    return seed


def relabel_portfolio(tickets, seed):
    """Apply one bijection per zone, preserving each row and all intersections.

    The mappings depend only on seed, not on the tickets, history or a target
    draw. Use the same relabel seed for a frozen baseline and its linked search
    result. Their frozen evaluations are reusable without any new exact search.
    """
    tickets = validate_tickets(tickets)
    rng = random.Random(_seed(seed))
    front, back = list(range(1, 36)), list(range(1, 13))
    rng.shuffle(front)
    rng.shuffle(back)
    return [{"front": sorted(front[n - 1] for n in ticket["front"]),
             "back": sorted(back[n - 1] for n in ticket["back"])} for ticket in tickets]


def _disjoint_tickets(rng, count):
    numbers = list(range(1, 36))
    rng.shuffle(numbers)
    return [{"front": sorted(numbers[i * 5:(i + 1) * 5]),
             "back": sorted(rng.sample(range(1, 13), 2))} for i in range(count)]


def proven_high_hit(seed, count=5):
    """Attain the union bound for h>=3 AND b>=1 only; not any-prize optimality."""
    _seed(seed)
    _integer(count, 1, MAX_TICKETS, "COUNT_OUT_OF_RANGE_1_5")
    tickets = _disjoint_tickets(random.Random(seed), count)
    evaluation = evaluate_portfolio(tickets)
    one = single_ticket_oracle()["counts"]["high_hit"]
    upper_count = count * one
    if evaluation["counts"]["high_hit"] != upper_count:
        raise AssertionError("HIGH_HIT_UNION_BOUND_NOT_ATTAINED")
    return {
        "version": VERSION, "method": "proven_high_hit", "seed": seed, "count": count,
        "tickets": tickets, "evaluation": evaluation, "status": "HIGH_HIT_UPPER_BOUND_ATTAINED",
        "budget": {"limit": 1, "used": 1, "remaining": 0}, "improvement_trace": [],
        "evidence": {
            "objective": "high_hit", "front_sets_pairwise_disjoint": True,
            "single_ticket_count": one, "union_upper_bound_count": upper_count,
            "union_upper_bound_fraction": _fraction(upper_count, reduce=True),
            "proof": "Two disjoint front tickets would need at least 6 distinct hits in a 5-number draw; their high_hit events are disjoint. Each legal back pair has the same marginal probability, so the sum attains the union bound.",
            "optimality": "PROVEN_FOR_HIGH_HIT_ONLY", "any_prize_optimality": "NOT_CLAIMED",
            "predictive_advantage_claimed": False,
        },
    }


def _uniform_tickets(rng, count):
    result, seen = [], set()
    while len(result) < count:
        ticket = {"front": sorted(rng.sample(range(1, 36), 5)),
                  "back": sorted(rng.sample(range(1, 13), 2))}
        key = _ticket_key(ticket)
        if key not in seen:
            seen.add(key)
            result.append(ticket)
    return result


def _overlap_score(ticket, selected):
    """Proposal ordering only; it is never reported as a coverage probability."""
    front, back = set(ticket["front"]), set(ticket["back"])
    overlaps = [(len(front.intersection(t["front"])), len(back.intersection(t["back"])))
                for t in selected]
    return (sum(b == 2 for _, b in overlaps), sum(h * (h - 1) // 2 for h, _ in overlaps),
            sum(h * b for h, b in overlaps), sum(b for _, b in overlaps))


def _candidate_pool(rng, baseline, count):
    pool = baseline + _disjoint_tickets(rng, count) + _uniform_tickets(rng, 32)
    unique = {_ticket_key(ticket): ticket for ticket in pool}
    return [unique[key] for key in sorted(unique)]


def _replace(portfolio, index, zone, old, new):
    result = [{key: list(ticket[key]) for key in ("front", "back")} for ticket in portfolio]
    result[index][zone] = sorted(new if n == old else n for n in result[index][zone])
    return result


def _replacement_moves(portfolio, rng):
    moves = {}
    for zone, population in (("front", 35), ("back", 12)):
        candidates = []
        for i, ticket in enumerate(portfolio):
            others = portfolio[:i] + portfolio[i + 1:]
            other_keys = {_ticket_key(t) for t in others}
            for old in ticket[zone]:
                for new in range(1, population + 1):
                    if new in ticket[zone]:
                        continue
                    changed = dict(ticket)
                    changed[zone] = sorted(new if n == old else n for n in ticket[zone])
                    if _ticket_key(changed) not in other_keys:
                        candidates.append((_overlap_score(changed, others), (i, zone, old, new)))
        rng.shuffle(candidates)
        candidates.sort(key=lambda candidate: candidate[0])
        moves[zone] = [move for _, move in reversed(candidates)]
    return moves


def optimize_any_prize(seed, baseline, count=5, budget=128, starts=8):
    """Bounded deterministic multi-start search, never a global-optimum claim.

    Baseline costs one evaluation. The remaining budget is divided across ALL
    starts, not multiplied by starts. Exact evaluations of greedy prefixes and
    cache hits are charged as well, so neither can evade the global limit.
    Only strict improvements replace a local incumbent or the global baseline;
    ties retain the first candidate in a frozen deterministic ordering.
    """
    _seed(seed)
    _integer(count, 1, MAX_TICKETS, "COUNT_OUT_OF_RANGE_1_5")
    _integer(budget, 1, MAX_BUDGET, "BUDGET_OUT_OF_RANGE_1_128")
    _integer(starts, 1, MAX_STARTS, "STARTS_OUT_OF_RANGE_1_8")
    baseline = validate_tickets(baseline)
    if len(baseline) != count:
        raise ValueError("BASELINE_COUNT_MISMATCH")

    rng = random.Random(seed)
    start_seeds = [rng.getrandbits(64) for _ in range(starts)]
    trace, improvements, start_records = [], [], []
    best_tickets, best_evaluation = baseline, None

    def measure(tickets, start, phase, **details):
        nonlocal best_tickets, best_evaluation
        if len(trace) >= budget:
            raise AssertionError("EXACT_EVALUATION_BUDGET_EXCEEDED")
        evaluation = evaluate_portfolio(tickets)
        score = evaluation["counts"]["any_prize"]
        event = {"evaluation": len(trace) + 1, "start": start, "phase": phase,
                 "ticket_count": len(tickets), "any_prize_count": score,
                 "high_hit_count": evaluation["counts"]["high_hit"],
                 "global_improvement": False, **details}
        trace.append(event)
        if len(tickets) == count and (best_evaluation is None or
                                     score > best_evaluation["counts"]["any_prize"]):
            previous = best_evaluation["counts"]["any_prize"] if best_evaluation else score
            best_tickets, best_evaluation = tickets, evaluation
            event["global_improvement"] = score > previous
            improvements.append({"evaluation": len(trace), "start": start, "phase": phase,
                                 "any_prize_count": score, "delta_count": score - previous,
                                 "tickets": validate_tickets(tickets)})
        return evaluation, event

    baseline_evaluation, _ = measure(baseline, None, "baseline")
    base_quota, extra = divmod(budget - 1, starts)
    for start, start_seed in enumerate(start_seeds):
        quota = base_quota + (start < extra)
        local_rng = random.Random(start_seed)
        used_before = len(trace)
        if not quota:
            start_records.append({"start": start, "seed": start_seed, "quota": 0,
                                  "used": 0, "status": "SKIPPED_BUDGET"})
            continue
        source = ("baseline", "disjoint_front", "uniform")[start] if start < 3 else "greedy_overlap"
        if source == "greedy_overlap" and quota < count + 1:
            source = "uniform_budget_fallback"
        if source == "greedy_overlap":
            pool = _candidate_pool(local_rng, baseline, count)
            current = []
            width = min(2, (quota - 1) // count)
            for slot in range(count):
                ordered = sorted(pool, key=lambda t: (_overlap_score(t, current), _ticket_key(t)))
                selected, selected_evaluation, selected_event = None, None, None
                for candidate in ordered[:width]:
                    proposal = current + [candidate]
                    evaluation, event = measure(proposal, start, "greedy_candidate", slot=slot,
                                                selected_for_prefix=False)
                    if (selected_evaluation is None or evaluation["counts"]["any_prize"] >
                            selected_evaluation["counts"]["any_prize"]):
                        selected, selected_evaluation, selected_event = candidate, evaluation, event
                selected_event["selected_for_prefix"] = True
                current = current + [selected]
                current_evaluation = selected_evaluation
                pool = [t for t in pool if _ticket_key(t) != _ticket_key(selected)]
        else:
            current = (baseline if source == "baseline" else
                       _disjoint_tickets(local_rng, count) if source == "disjoint_front" else
                       _uniform_tickets(local_rng, count))
            current_evaluation, _ = measure(current, start, "start_candidate", source=source)

        moves = _replacement_moves(current, local_rng)
        attempts, accepted = 0, 0
        while len(trace) - used_before < quota:
            zone = "front" if attempts % 2 == 0 else "back"
            if not moves[zone]:
                zone = "back" if zone == "front" else "front"
            if not moves[zone]:
                break
            index, zone, old, new = moves[zone].pop()
            proposal = _replace(current, index, zone, old, new)
            previous_score = current_evaluation["counts"]["any_prize"]
            evaluation, event = measure(proposal, start, "single_number_replace",
                                        move={"ticket": index, "zone": zone, "old": old, "new": new},
                                        previous_any_prize_count=previous_score, accepted=False)
            attempts += 1
            if evaluation["counts"]["any_prize"] > previous_score:
                current, current_evaluation = proposal, evaluation
                event["accepted"] = True
                accepted += 1
                moves = _replacement_moves(current, local_rng)
        start_records.append({"start": start, "seed": start_seed, "source": source,
                              "quota": quota, "used": len(trace) - used_before,
                              "status": "QUOTA_EXHAUSTED" if len(trace) - used_before == quota
                              else "NEIGHBORHOOD_EXHAUSTED", "local_moves_evaluated": attempts,
                              "local_moves_accepted": accepted,
                              "final_any_prize_count": current_evaluation["counts"]["any_prize"]})

    delta = {key: best_evaluation["counts"][key] - baseline_evaluation["counts"][key]
             for key in baseline_evaluation["counts"]}
    partial = sum(event["ticket_count"] != count for event in trace)
    return {
        "version": VERSION, "method": "optimize_any_prize", "seed": seed, "count": count,
        "tickets": validate_tickets(best_tickets), "evaluation": best_evaluation,
        "baseline_tickets": validate_tickets(baseline), "baseline_evaluation": baseline_evaluation,
        "status": "IMPROVED_BASELINE" if delta["any_prize"] else "BASELINE_RETAINED",
        "metric_delta_counts": delta,
        "budget": {"limit": budget, "used": len(trace), "remaining": budget - len(trace),
                   "hard_maximum": MAX_BUDGET, "baseline_evaluations": 1,
                   "full_portfolio_evaluations": len(trace) - partial,
                   "partial_portfolio_evaluations": partial, "cache_hits_charged": True,
                   "starts_requested": starts, "starts_run": sum(r["used"] > 0 for r in start_records),
                   "per_start": start_records},
        "search": {"version": SEARCH_VERSION, "start_seeds": start_seeds,
                   "greedy_uniform_pool_size": 32, "greedy_shortlist_maximum": 2,
                   "tie_break": "first in deterministic ordering; never replace on equality",
                   "local_zone_order": "front/back alternating, reset neighbors after strict improvement",
                   "stopping_rule": "fixed total exact-evaluation budget across all starts"},
        "trace": trace, "improvement_trace": improvements,
        "evidence": {"objective": "any_prize", "evaluation": "exact_integer_shared_draw_counts",
                     "baseline_included": True, "baseline_non_degradation_verified": delta["any_prize"] >= 0,
                     "optimality": "NOT_PROVEN", "global_optimality_claimed": False,
                     "all_metrics_improved_claimed": False, "predictive_advantage_claimed": False,
                     "method_scope": "original bounded greedy/overlap-control and single-replacement heuristic; not a paper experiment reproduction",
                     "local_optimality_proven": False},
    }
