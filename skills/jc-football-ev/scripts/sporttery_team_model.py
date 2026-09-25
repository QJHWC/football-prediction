"""Small, explainable, OFFLINE attack/defence Poisson candidate; always shadow.

Input matches contain canonical match_id, home, away, goals_home, goals_away,
kickoff_at, finished_at, known_at, first_seen_at, sha256, status='final',
scope='regulation_90', competition and neutral (bool). Extra columns, including
SP/odds, are refused rather than accidentally becoming training features.

Protocol fields are id, registered_at, scope, competition, and hyperparameters:
half_life_days, l2, learning_rate, max_iterations, tolerance, min_matches_per_team.
Every hyperparameter must be supplied by the registered protocol. No grid
search, downloading, actual training job, or publication happens on import.

log(lambda_H) = intercept + home_advantage * not neutral + attack_H - defence_A
log(lambda_A) = intercept + attack_A - defence_H
Sum(attack) = Sum(defence) = 0. A design-rank check precedes ridge-regularized,
time-weighted optimization; regularization is not passed off as identifiability.
"""

from __future__ import annotations

import json
import math
from collections import Counter

from sporttery_validation import ValidationError, finite, fingerprint, positive_int, require_hash, utc


MATCH_FIELDS = {"match_id", "home", "away", "goals_home", "goals_away", "kickoff_at",
                "finished_at", "known_at", "first_seen_at", "sha256", "status", "scope",
                "competition", "neutral"}
HYPER_FIELDS = {"half_life_days", "l2", "learning_rate", "max_iterations", "tolerance", "min_matches_per_team"}


def _rank(matrix, tolerance=1e-10):
    matrix = [list(map(float, row)) for row in matrix]
    rank = 0
    for col in range(len(matrix[0])):
        pivot = max(range(rank, len(matrix)), key=lambda i: abs(matrix[i][col]), default=None)
        if pivot is None or abs(matrix[pivot][col]) <= tolerance:
            continue
        matrix[rank], matrix[pivot] = matrix[pivot], matrix[rank]
        factor = matrix[rank][col]
        matrix[rank] = [v / factor for v in matrix[rank]]
        for i in range(rank + 1, len(matrix)):
            factor = matrix[i][col]
            matrix[i] = [a - factor * b for a, b in zip(matrix[i], matrix[rank])]
        rank += 1
        if rank == len(matrix):
            break
    return rank


def _project(theta, n):
    theta = list(theta)
    for start in (2, 2 + n):
        mean = math.fsum(theta[start:start + n]) / n
        theta[start:start + n] = [v - mean for v in theta[start:start + n]]
    return theta


def _objective(theta, examples, n, l2):
    gradient = [0.0] * len(theta)
    objective = 0.0
    for attack, defence, home, goals, weight in examples:
        eta = theta[0] + home * theta[1] + theta[2 + attack] - theta[2 + n + defence]
        if not -40 <= eta <= 20:
            return math.inf, gradient
        lam = math.exp(eta)
        residual = weight * (lam - goals)
        objective += weight * (lam - goals * eta)
        gradient[0] += residual
        gradient[1] += residual * home
        gradient[2 + attack] += residual
        gradient[2 + n + defence] -= residual
    for index in range(1, len(theta)):
        objective += 0.5 * l2 * theta[index] ** 2
        gradient[index] += l2 * theta[index]
    return objective, _project(gradient, n)


def fit_team_model(matches, protocol, *, train_cutoff, fitted_at):
    """Fit only supplied historical scores; return an integrity-bound artifact.

    Invalid PIT/SP inputs raise ValidationError. Sparse/rank-deficient data or
    nonconvergence return unsupported/not_converged artifacts without usable
    prediction parameters. These are not measurements of real-world accuracy.
    """
    cutoff, fitted = utc(train_cutoff), utc(fitted_at)
    try:
        if set(protocol) != {"id", "registered_at", "scope", "competition", "hyperparameters"}:
            raise ValidationError("TEAM_PROTOCOL_FIELDS_INVALID")
        if not isinstance(protocol["id"], str) or not protocol["id"].strip():
            raise ValidationError("PROTOCOL_ID_REQUIRED")
        if not utc(protocol["registered_at"]) <= cutoff <= fitted:
            raise ValidationError("TEAM_PROTOCOL_OR_FIT_TIME_LEAKAGE")
        if protocol["scope"] != "regulation_90" or not protocol["competition"]:
            raise ValidationError("TEAM_SCOPE_UNSUPPORTED")
        hp = protocol["hyperparameters"]
        if set(hp) != HYPER_FIELDS:
            raise ValidationError("EXPLICIT_REGISTERED_HYPERPARAMETERS_REQUIRED")
        half_life = finite(hp["half_life_days"], minimum=1, maximum=3650)
        l2 = finite(hp["l2"], minimum=0, maximum=100)
        rate = finite(hp["learning_rate"], minimum=1e-6, maximum=10)
        tolerance = finite(hp["tolerance"], minimum=1e-10, maximum=1e-3)
        iterations = positive_int(hp["max_iterations"], "MAX_ITERATIONS")
        minimum = positive_int(hp["min_matches_per_team"], "MIN_MATCHES")
        if iterations > 20000:
            raise ValidationError("OPTIMIZER_BUDGET_EXCEEDED")
    except (KeyError, TypeError) as exc:
        raise ValidationError("TEAM_PROTOCOL_REQUIRED") from exc
    rows = list(matches)
    seen, counts = set(), Counter()
    for row in rows:
        if not isinstance(row, dict) or set(row) != MATCH_FIELDS:
            raise ValidationError("SCORE_ONLY_SCHEMA_REQUIRED_NO_SP_OR_ODDS")
        for key in ("match_id", "home", "away"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise ValidationError("CANONICAL_TEAM_AND_MATCH_IDS_REQUIRED")
        if row["match_id"] in seen or row["home"] == row["away"]:
            raise ValidationError("DUPLICATE_MATCH_OR_SAME_TEAM")
        seen.add(row["match_id"])
        if row["status"] != "final" or row["scope"] != protocol["scope"] or row["competition"] != protocol["competition"]:
            raise ValidationError("FINAL_REGULATION_SCORE_IN_SCOPE_REQUIRED")
        if type(row["neutral"]) is not bool:
            raise ValidationError("EXPLICIT_NEUTRAL_FLAG_REQUIRED")
        for key in ("goals_home", "goals_away"):
            if type(row[key]) is not int or not 0 <= row[key] <= 30:
                raise ValidationError("INVALID_FINAL_GOALS")
        require_hash(row["sha256"])
        kickoff, finished, known, first = [utc(row[k]) for k in
                                          ("kickoff_at", "finished_at", "known_at", "first_seen_at")]
        if not kickoff < finished <= known <= first <= cutoff:
            raise ValidationError("TRAINING_LABEL_NOT_AVAILABLE_AT_CUTOFF")
        counts.update((row["home"], row["away"]))
    rows.sort(key=lambda r: (utc(r["kickoff_at"]), r["match_id"]))
    teams = sorted(counts)
    artifact = {"schema_version": "sporttery-team-model/v1", "model_family": "attack_defence_independent_poisson",
                "mode": "shadow", "status": "unsupported", "eligible_for_purchase": False,
                "scope": protocol["scope"], "competition": protocol["competition"],
                "protocol_id": protocol["id"], "protocol": json.loads(json.dumps(protocol, allow_nan=False)),
                "protocol_sha256": fingerprint(protocol),
                "training_cutoff": cutoff.isoformat(), "fitted_at": fitted.isoformat(),
                "data_sha256": fingerprint(rows), "match_count": len(rows), "team_match_counts": dict(counts),
                "data_max_known_at": max((utc(r["first_seen_at"]) for r in rows), default=cutoff).isoformat(),
                "teams": teams, "parameters": None, "reasons": [], "validation_status": "not_empirically_validated"}

    def finish():
        artifact["artifact_sha256"] = fingerprint(artifact)
        return artifact

    if len(teams) < 3 or any(count < minimum for count in counts.values()):
        artifact["reasons"].append("INSUFFICIENT_TEAM_HISTORY")
        return finish()
    n, lookup = len(teams), {t: i for i, t in enumerate(teams)}
    examples, design, weights = [], [], []
    for row in rows:
        weight = math.exp(-math.log(2) * (cutoff - utc(row["kickoff_at"])).total_seconds() / (86400 * half_life))
        weights.append(weight)
        h, a = lookup[row["home"]], lookup[row["away"]]
        for attack, defence, home, goals in ((h, a, int(not row["neutral"]), row["goals_home"]),
                                            (a, h, 0, row["goals_away"])):
            examples.append((attack, defence, home, goals, weight))
            # Last-team coefficients are eliminated using the two zero-sum constraints.
            design.append([1, home] + [int(attack == j) - int(attack == n - 1) for j in range(n - 1)] +
                          [-int(defence == j) + int(defence == n - 1) for j in range(n - 1)])
    rank = _rank(design)
    artifact["design_rank"] = rank
    artifact["design_parameters"] = 2 * n
    if rank < 2 * n:
        artifact["reasons"].append("UNIDENTIFIABLE_DESIGN")
        return finish()
    mass = math.fsum(weights)
    if mass < 1e-12:
        artifact["reasons"].append("HISTORY_EFFECTIVELY_EXPIRED")
        return finish()
    examples = [(a, d, h, g, w / mass) for a, d, h, g, w in examples]
    mean_goals = math.fsum(g * w for _, _, _, g, w in examples) / 2
    if mean_goals <= 0:
        artifact["reasons"].append("DEGENERATE_ALL_ZERO_GOALS")
        return finish()
    theta = [math.log(mean_goals), 0.0] + [0.0] * (2 * n)
    initial_loss, _ = _objective(theta, examples, n, l2)
    converged = False
    for iteration in range(iterations):
        loss, gradient = _objective(theta, examples, n, l2)
        norm = max(abs(g) for g in gradient)
        if norm <= tolerance:
            converged = True
            break
        step = rate
        norm_squared = math.fsum(g * g for g in gradient)
        for _ in range(40):
            proposal = _project([v - step * g for v, g in zip(theta, gradient)], n)
            new_loss, _ = _objective(proposal, examples, n, l2)
            if new_loss <= loss - 1e-4 * step * norm_squared:
                theta = proposal
                break
            step /= 2
        else:
            break
    loss, gradient = _objective(theta, examples, n, l2)
    converged = converged or max(abs(g) for g in gradient) <= tolerance
    artifact["optimization"] = {"algorithm": "projected_gradient_armijo", "iterations": iteration + 1,
                                "initial_objective": initial_loss, "final_objective": loss,
                                "max_projected_gradient": max(abs(g) for g in gradient), "converged": converged}
    if not converged:
        artifact["status"] = "not_converged"
        artifact["reasons"].append("OPTIMIZER_NOT_CONVERGED")
        return finish()
    artifact["status"] = "fitted"
    artifact["parameters"] = {"intercept": theta[0], "home_advantage": theta[1],
                              "attack": dict(zip(teams, theta[2:2 + n])),
                              "defence": dict(zip(teams, theta[2 + n:]))}
    return finish()


def _poisson(lam):
    probabilities = [math.exp(-lam)]
    for goals in range(1, 129):
        probabilities.append(probabilities[-1] * lam / goals)
        if 1 - math.fsum(probabilities) <= 1e-13:
            return probabilities
    raise ValidationError("POISSON_TAIL_NOT_CONTROLLED")


def predict_match(artifact, home, away, *, as_of, neutral=False, competition=None):
    """Return a coherent shadow score matrix, or explicit cold-start rejection."""
    if type(neutral) is not bool:
        raise ValidationError("EXPLICIT_NEUTRAL_FLAG_REQUIRED")
    try:
        require_hash(artifact["artifact_sha256"])
        body = {k: v for k, v in artifact.items() if k != "artifact_sha256"}
        if fingerprint(body) != artifact["artifact_sha256"]:
            raise ValidationError("MODEL_ARTIFACT_HASH_MISMATCH")
        if artifact["schema_version"] != "sporttery-team-model/v1" or artifact["scope"] != "regulation_90":
            raise ValidationError("MODEL_ARTIFACT_UNSUPPORTED")
        require_hash(artifact["data_sha256"])
        if fingerprint(artifact["protocol"]) != artifact["protocol_sha256"]:
            raise ValidationError("PROTOCOL_HASH_MISMATCH")
        if (artifact["protocol"]["id"] != artifact["protocol_id"] or
                artifact["protocol"]["competition"] != artifact["competition"] or
                artifact["protocol"]["scope"] != artifact["scope"]):
            raise ValidationError("ARTIFACT_PROTOCOL_SCOPE_MISMATCH")
        if utc(artifact["protocol"]["registered_at"]) > utc(artifact["training_cutoff"]):
            raise ValidationError("ARTIFACT_PROTOCOL_TIME_LEAKAGE")
        if not utc(artifact["data_max_known_at"]) <= utc(artifact["training_cutoff"]) <= utc(artifact["fitted_at"]) <= utc(as_of):
            raise ValidationError("MODEL_NOT_AVAILABLE_AS_OF")
    except (KeyError, TypeError) as exc:
        raise ValidationError("MODEL_ARTIFACT_REQUIRED") from exc
    common = {"mode": "shadow", "eligible_for_purchase": False, "as_of": utc(as_of).isoformat(),
              "model_sha256": artifact["artifact_sha256"], "scope": artifact["scope"],
              "competition": artifact["competition"], "home": home, "away": away, "neutral": neutral}
    if artifact["status"] != "fitted":
        return {**common, "status": "unsupported", "reason": "MODEL_NOT_FITTED"}
    if competition is not None and competition != artifact["competition"]:
        return {**common, "status": "unsupported", "reason": "COMPETITION_OUT_OF_SCOPE"}
    if home == away or home not in artifact["teams"] or away not in artifact["teams"]:
        return {**common, "status": "unsupported", "reason": "COLD_START_OR_INVALID_TEAMS"}
    params = artifact["parameters"]
    if not isinstance(params, dict) or set(params) != {"intercept", "home_advantage", "attack", "defence"}:
        raise ValidationError("MODEL_PARAMETERS_MISSING")
    finite(params["intercept"])
    finite(params["home_advantage"])
    for kind in ("attack", "defence"):
        if set(params[kind]) != set(artifact["teams"]):
            raise ValidationError("PARAMETER_TEAM_COVERAGE_MISMATCH")
        for value in params[kind].values():
            finite(value)
        if abs(math.fsum(params[kind].values())) > 1e-8:
            raise ValidationError("IDENTIFIABILITY_CONSTRAINT_VIOLATED")
    eta_h = params["intercept"] + (0 if neutral else params["home_advantage"]) + params["attack"][home] - params["defence"][away]
    eta_a = params["intercept"] + params["attack"][away] - params["defence"][home]
    if not all(-10 <= eta <= math.log(15) for eta in (eta_h, eta_a)):
        return {**common, "status": "unsupported", "reason": "LAMBDA_OUT_OF_NUMERICAL_SCOPE"}
    lh, la = math.exp(eta_h), math.exp(eta_a)
    hp, ap = _poisson(lh), _poisson(la)
    mass = math.fsum(hp) * math.fsum(ap)
    matrix = [[h * a / mass for a in ap] for h in hp]
    spf, totals, btts = dict(home=0.0, draw=0.0, away=0.0), {str(i): 0.0 for i in range(7)}, 0.0
    totals["7+"] = 0.0
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            spf["home" if h > a else "away" if h < a else "draw"] += p
            totals[str(h + a) if h + a < 7 else "7+"] += p
            if h and a:
                btts += p
    return {**common, "status": "predicted", "lambda_home": lh, "lambda_away": la,
            "score_matrix": matrix, "probabilities_1x2": spf, "total_goals": totals,
            "btts_yes": btts, "truncated_mass_bound": max(0.0, 1 - mass),
            "validation_status": "not_empirically_validated"}
