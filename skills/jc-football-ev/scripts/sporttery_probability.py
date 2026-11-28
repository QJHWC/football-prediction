"""Coherent score-distribution experiments. No fetching, fitting to Sporttery, or orders."""

import itertools
import math
from collections import defaultdict

import sporttery_local as local

VERSION = "sporttery-coherent-poisson/v1-shadow"


def _poisson_vector(rate, tolerance):
    rate = local.number(rate, "goal rate", .0001, 18)
    values = [math.exp(-rate)]
    for n in range(96):
        following = values[-1] * rate / (n + 1)
        if n + 2 > rate:
            bound = following / (1 - rate / (n + 2))
            if bound <= tolerance:
                return values, bound
        values.append(following)
    raise ValueError("TAIL_ERROR_UNBOUNDED")


def poisson_distribution(lambda_home, lambda_away, max_return_multiple=1):
    maximum = local.number(max_return_multiple, "max_return_multiple", 1)
    tolerance = min(1e-10, 1e-6 / maximum) / 4
    home, htail = _poisson_vector(lambda_home, tolerance)
    away, atail = _poisson_vector(lambda_away, tolerance)
    size = max(len(home), len(away))
    home += [0.] * (size - len(home))
    away += [0.] * (size - len(away))
    mass = math.fsum(home) * math.fsum(away)
    matrix = [[h * a / mass for a in away] for h in home]
    tail = htail + atail
    return {"matrix": matrix, "tail_mass_bound": tail, "ev_error_bound": tail * maximum,
            "lambda_home": lambda_home, "lambda_away": lambda_away,
            "max_goals": size - 1, "normalization": "conditional_on_retained_support",
            "version": VERSION}


def validate_matrix(matrix):
    if not isinstance(matrix, list) or not matrix or any(len(row) != len(matrix) for row in matrix):
        raise ValueError("square score matrix required")
    for row in matrix:
        for p in row:
            local.number(p, "score probability", 0, 1)
    if abs(math.fsum(math.fsum(row) for row in matrix) - 1) > 1e-10:
        raise ValueError("score matrix mass must be one")


def derive_play_probabilities(matrix, handicap=0):
    validate_matrix(matrix)
    if isinstance(handicap, bool) or not float(handicap).is_integer():
        raise ValueError("integer home handicap required")
    output = {p: dict.fromkeys(local.LABELS[p], 0.) for p in ("SPF", "RQSPF", "BF", "ZJQ")}
    output["BTTS"] = {"yes": 0., "no": 0.}
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            for play in ("SPF", "RQSPF", "BF", "ZJQ"):
                output[play][local.label_for(play, h, a, handicap)] += p
            output["BTTS"]["yes" if h and a else "no"] += p
    return output


def half_full_distribution(matrix, first_half_share):
    """Condition on FT goals and split each team's goals with a binomial law."""
    validate_matrix(matrix)
    share = local.number(first_half_share, "first_half_share", .1, .9)
    bins = [[math.comb(n, k) * share ** k * (1 - share) ** (n - k)
             for k in range(n + 1)] for n in range(len(matrix))]
    joint = dict.fromkeys(local.LABELS["BQC"], 0.)
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            if not p:
                continue
            final = local.result(h, a)
            for hh, ph in enumerate(bins[h]):
                for ah, pa in enumerate(bins[a]):
                    joint[local.result(hh, ah) + final] += p * ph * pa
    return joint


def half_score_states(matrix, share_home, share_away=None):
    """Shared (HT home, HT away, FT home, FT away, mass), conditional on FT.

    This is the same binomial allocation as half_full_distribution, exposed as
    states so BQC and score consumers cannot sample contradictory full times.
    """
    validate_matrix(matrix)
    rh = local.number(share_home, 'home half share', 0, 1)
    ra = local.number(share_away if share_away is not None else share_home, 'away half share', 0, 1)
    bins = [[[math.comb(n, k) * r ** k * (1 - r) ** (n - k) for k in range(n + 1)]
             for n in range(len(matrix))] for r in (rh, ra)]
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            if p:
                for hh, ph in enumerate(bins[0][h]):
                    for ah, pa in enumerate(bins[1][a]):
                        if ph * pa:
                            yield hh, ah, h, a, p * ph * pa


def audit_market_rows(rows, tolerance=1e-8):
    spf = {r["outcome"]: r["probability"] for r in rows if r["play"] == "SPF"}
    bf = {r["outcome"]: r["probability"] for r in rows if r["play"] == "BF"}
    if set(spf) != set(local.LABELS["SPF"]) or set(bf) != set(local.LABELS["BF"]) or any(
            p is None for p in list(spf.values()) + list(bf.values())):
        return {"coherent": None, "reason_code": "MODEL_UNSUPPORTED", "max_residual": None}
    derived = dict.fromkeys(local.LABELS["SPF"], 0.)
    for label, p in bf.items():
        if ":" in label:
            outcome = local.label_for("SPF", *map(int, label.split(":")))
        else:
            outcome = {"胜其它": "主胜", "平其它": "平", "负其它": "客胜"}[label]
        derived[outcome] += p
    residual = max(abs(spf[k] - derived[k]) for k in derived)
    return {"coherent": residual <= tolerance, "max_residual": residual,
            "market_spf": spf, "score_derived_spf": derived,
            "reason_code": None if residual <= tolerance else "PROBABILITY_INCOHERENT"}


def _mixture(weighted):
    size = max(len(m["matrix"]) for _, m in weighted)
    matrix = [[0.] * size for _ in range(size)]
    for weight, model in weighted:
        for h, row in enumerate(model["matrix"]):
            for a, p in enumerate(row):
                matrix[h][a] += weight * p
    validate_matrix(matrix)
    return {"matrix": matrix,
            "tail_mass_bound": math.fsum(w * m["tail_mass_bound"] for w, m in weighted),
            "version": VERSION}


def build_match_model(references, now, kickoff, handicap=0, max_return_multiple=1):
    """Group upstreams before mixing whole distributions; unknown lineage is one group."""
    complete, market_only, excluded = [], [], []
    for ref in sorted(references, key=lambda value: local.digest(value)):
        try:
            if not isinstance(ref, dict):
                raise ValueError('reference must be an object')
            if ref.get('parents'):
                # A transformation of an already-listed observation is not another voter.
                excluded.append({'source': ref.get('source'), 'reason': 'DERIVED_SOURCE_NOT_AN_INDEPENDENT_VOTE'})
                continue
            identity = local.digest(ref)
            base, _, parameters = local.reference_model(ref, now, kickoff, handicap)
            if parameters is None:
                market_only.append({"source": ref["source"], "probabilities": base, "scope": "SPF-only"})
                continue
            model = poisson_distribution(parameters["lambda_home"], parameters["lambda_away"], max_return_multiple)
            group = ref.get("upstream_id") if ref.get("upstream_verified") is True else "unknown_upstream"
            group = group or "unknown_upstream"
            if not isinstance(group, str):
                raise ValueError('upstream_id must be a string')
            complete.append({"source_id": identity, "source": ref["source"], "group": group,
                             "raw_hash": ref.get('raw_response_sha256') or ref.get('content_sha256'),
                             "model": model, "reference": ref, "parameters": parameters})
        except (ValueError, TypeError, KeyError) as exc:
            excluded.append({"source": ref.get("source") if isinstance(ref, dict) else None, "reason": str(exc)})
    if not complete:
        return {"status": "unsupported", "reason_code": "MODEL_UNSUPPORTED", "market_only": market_only,
                "excluded": excluded, "version": VERSION}
    # Equal numerical quotes do not establish shared provenance. Unite declared
    # groups only on a shared raw artifact; deduplicate models WITHIN each group.
    parents = {item['group']: item['group'] for item in complete}

    def root(group):
        while parents[group] != group:
            group = parents[group]
        return group

    artifacts = {}
    for item in complete:
        digest = item['raw_hash']
        if digest and digest in artifacts:
            a, b = root(item['group']), root(artifacts[digest])
            parents[max(a, b)] = min(a, b)
        elif digest:
            artifacts[digest] = item['group']
    unique = {}
    for item in complete:
        item['group'] = root(item['group'])
        key = item['group'], local.digest(item['parameters'])
        unique.setdefault(key, item)
    complete = list(unique.values())
    groups = defaultdict(list)
    for item in sorted(complete, key=lambda item: item["source_id"]):
        groups[item["group"]].append(item)
    weighted = [(1 / len(groups) / len(items), item["model"]) for items in groups.values() for item in items]
    central = _mixture(weighted)
    variants = []
    for item in sorted(complete, key=lambda x: x["source_id"]):
        model = item["model"]
        for hscale, ascale in ((1., 1.), *itertools.product((.9, 1.1), repeat=2)):
            variant = poisson_distribution(model["lambda_home"] * hscale, model["lambda_away"] * ascale, max_return_multiple)
            variants.append({"scenario_id": f"{item['source_id']}:{hscale}:{ascale}", **variant})
    # HT distributions must be mixed using the same full-model weights.
    half = dict.fromkeys(local.LABELS["BQC"], 0.)
    half_available = all(item["parameters"].get("first_half_share") is not None for item in complete)
    if half_available:
        for items in groups.values():
            for item in items:
                share = item["parameters"]["first_half_share"]
                for key, value in half_full_distribution(item["model"]["matrix"], share).items():
                    half[key] += value / len(groups) / len(items)
    return {"status": "shadow", "version": VERSION, "central": central,
            "probabilities": derive_play_probabilities(central["matrix"], handicap),
            "half_full": half if half_available else None,
            "half_full_status": "experimental" if half_available else "unsupported",
            "half_full_purchase_eligible": False,
            "scenarios": variants, "market_only": market_only, "excluded": excluded,
            "sources": [{"source_id": i["source_id"], "source": i["source"], "upstream_group": i["group"]}
                        for i in sorted(complete, key=lambda i: i["source_id"])],
            "independent_upstream_count": sum(g != "unknown_upstream" for g in groups),
            "upstream_unverified": "unknown_upstream" in groups,
            "stress_label": "source_and_parameter_sensitivity_not_confidence_interval",
            "purchase_eligible": False}


def without_source_group(model, removed_group):
    """Leave one upstream group out without changing any retained source model."""
    by_group = defaultdict(list)
    for source in model.get('sources', []):
        if source['upstream_group'] == removed_group:
            continue
        scenario_id = source['source_id'] + ':1.0:1.0'
        central = next((v for v in model['scenarios'] if v['scenario_id'] == scenario_id), None)
        if central is None:
            raise ValueError('SOURCE_CENTRAL_SCENARIO_MISSING')
        by_group[source['upstream_group']].append(central)
    if not by_group:
        raise ValueError('NO_SOURCE_AFTER_REMOVAL')
    return _mixture([(1 / len(by_group) / len(group), value) for group in by_group.values() for value in group])


def dixon_coles_tau(home_goals, away_goals, lambda_home, lambda_away, rho):
    """Dixon-Coles low-score correction factor tau (Dixon & Coles, 1997)."""
    if home_goals == 0 and away_goals == 0:
        return 1.0 - rho
    if home_goals == 0 and away_goals == 1:
        return 1.0 + rho / lambda_away
    if home_goals == 1 and away_goals == 0:
        return 1.0 + rho / lambda_home
    if home_goals == 1 and away_goals == 1:
        return 1.0 - rho / (lambda_home * lambda_away)
    return 1.0


def dixon_coles_distribution(lambda_home, lambda_away, rho=0.0, max_goals=12):
    """Score matrix under Dixon-Coles (low-score correlation). rho=0 reduces to Poisson."""
    lambda_home = local.number(lambda_home, "lambda_home", .02, 6)
    lambda_away = local.number(lambda_away, "lambda_away", .02, 6)
    rho = local.number(rho, "rho", -0.99, 0.99)
    home = [math.exp(-lambda_home) * lambda_home ** h / math.factorial(h) for h in range(max_goals + 1)]
    away = [math.exp(-lambda_away) * lambda_away ** a / math.factorial(a) for a in range(max_goals + 1)]
    matrix = [[home[h] * away[a] * dixon_coles_tau(h, a, lambda_home, lambda_away, rho)
               for a in range(max_goals + 1)] for h in range(max_goals + 1)]
    mass = math.fsum(math.fsum(row) for row in matrix)
    matrix = [[p / mass for p in row] for row in matrix]
    return {"matrix": matrix, "lambda_home": lambda_home, "lambda_away": lambda_away,
            "rho": rho, "max_goals": max_goals, "version": "dixon-coles/v1-shadow"}


def fit_dixon_coles_rho(outcomes, lambda_home, lambda_away, tol=1e-8, max_iter=200):
    """Maximum-likelihood estimate of rho from a list of (home_goals, away_goals).

    Returns (rho, converged). rho is bounded to (-0.99, 0.99). If the data are
    insufficient or the optimum is at the boundary, converged=False.
    """
    lambda_home = local.number(lambda_home, "lambda_home", .02, 6)
    lambda_away = local.number(lambda_away, "lambda_away", .02, 6)
    if not outcomes or len(outcomes) < 5:
        return 0.0, False
    # Grid + local refinement.
    best_rho, best_ll = 0.0, None
    for i in range(-99, 100):
        rho = i / 100.0
        ll = 0.0
        ok = True
        for h, a in outcomes:
            tau = dixon_coles_tau(h, a, lambda_home, lambda_away, rho)
            if tau <= 0:
                ok = False
                break
            ll += math.log(tau) + h * math.log(lambda_home) + a * math.log(lambda_away) - lambda_home - lambda_away - math.lgamma(h + 1) - math.lgamma(a + 1)
        if ok and (best_ll is None or ll > best_ll):
            best_ll, best_rho = ll, rho
    # Local ternary refinement.
    lo, hi = max(-0.99, best_rho - 0.02), min(0.99, best_rho + 0.02)
    for _ in range(max_iter):
        m1 = lo + (hi - lo) / 3
        m2 = hi - (hi - lo) / 3
        def ll_at(rho):
            s = 0.0
            for h, a in outcomes:
                tau = dixon_coles_tau(h, a, lambda_home, lambda_away, rho)
                if tau <= 0:
                    return float("-inf")
                s += math.log(tau)
            return s
        if ll_at(m1) < ll_at(m2):
            lo = m1
        else:
            hi = m2
        if hi - lo < tol:
            break
    rho = 0.5 * (lo + hi)
    converged = abs(rho) < 0.98
    return rho, converged
