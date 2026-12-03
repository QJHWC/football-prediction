"""V3 research models: baselines, independent models, and market comparison.

Every model here is SHADOW research.  Nothing writes a ledger, nothing unlocks a
purchase, and no model reads the Sporttery interface.

Contract
--------
``fit(rows, **params) -> model``
``predict(model, rows) -> numpy array (n, 3)`` with columns (home, draw, away).

``rows`` are the dicts produced by ``sporttery_features.build_features``; they
already carry only pre-match information, so a model cannot leak the future even
if it is careless: the leakage boundary lives in the feature builder.

Named alternatives that deliberately do *not* exist
--------------------------------------------------
* An xG model is not implemented as "xG": the club source publishes no xG
  column, so only ``sot_proxy`` (shots-on-target strength) is available and it is
  labelled as a proxy everywhere it appears.
"""

from __future__ import annotations

import math

import numpy as np

RESULT_NAMES = ("主胜", "平", "客胜")
MODEL_VERSIONS = {
    "frequency": "v3-baseline-frequency/v1-shadow",
    "elo": "v3-baseline-elo/v1-shadow",
    "market": "v3-baseline-market-devig/v2",
    "poisson": "v3-independent-poisson/v1-shadow",
    "dixon_coles": "v3-independent-dixon-coles/v1-shadow",
    "sot_proxy": "v3-proxy-sot-strength/v1-shadow",
    "knn": "v3-research-knn/v1-shadow",
    "random_forest": "v3-research-rf/v1-shadow",
    "fusion": "v3-research-fusion/v1-shadow",
}
PURCHASE_ELIGIBLE = False
XG_MODEL_STATUS = "blocked_no_xg_source"


# --------------------------------------------------------------------------- #
# shared helpers
# --------------------------------------------------------------------------- #
def _label_array(rows) -> np.ndarray:
    return np.array([int(row["label"]) for row in rows], dtype=int)


def _feature_array(rows, names) -> np.ndarray:
    values = np.empty((len(rows), len(names)), dtype=float)
    for index, row in enumerate(rows):
        source = row["features"]
        for column, name in enumerate(names):
            value = source.get(name)
            values[index, column] = np.nan if value is None else float(value)
    if not len(rows):
        return values.reshape(0, len(names))
    return np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)


def _sanitise(probs: np.ndarray) -> np.ndarray:
    """Clip, replace non-finite rows with the training-free uniform, renormalise."""
    probs = np.asarray(probs, dtype=float)
    if probs.ndim != 2 or probs.shape[1] != 3:
        raise ValueError("PROBABILITY_SHAPE_INVALID")
    probs = np.where(np.isfinite(probs), probs, 0.0)
    probs = np.clip(probs, 1e-9, 1.0)
    totals = probs.sum(axis=1, keepdims=True)
    totals = np.where(totals > 0, totals, 1.0)
    return probs / totals


def _poisson_pmf(rate: float, maximum: int = 12) -> np.ndarray:
    values = np.empty(maximum + 1, dtype=float)
    values[0] = math.exp(-rate)
    for goals in range(maximum):
        values[goals + 1] = values[goals] * rate / (goals + 1)
    return values


def score_matrix(lambda_home: float, lambda_away: float, rho: float = 0.0,
                 maximum: int = 12) -> np.ndarray:
    """Poisson product with the Dixon-Coles low-score correction when rho != 0."""
    home = _poisson_pmf(lambda_home, maximum)
    away = _poisson_pmf(lambda_away, maximum)
    matrix = np.outer(home, away)
    if rho:
        def tau(h, a):
            if h == 0 and a == 0:
                return 1.0 - rho
            if h == 0 and a == 1:
                return 1.0 + rho / lambda_away
            if h == 1 and a == 0:
                return 1.0 + rho / lambda_home
            if h == 1 and a == 1:
                return 1.0 - rho / (lambda_home * lambda_away)
            return 1.0

        for h in range(3):
            for a in range(3):
                matrix[h, a] *= tau(h, a)
    matrix = np.clip(matrix, 0.0, None)
    total = matrix.sum()
    if not total > 0:
        raise ValueError("SCORE_MATRIX_DEGENERATE")
    return matrix / total


def matrix_probabilities(matrix: np.ndarray) -> np.ndarray:
    home = float(np.tril(matrix, -1).sum())
    draw = float(np.trace(matrix))
    away = float(np.triu(matrix, 1).sum())
    vector = np.array([home, draw, away], dtype=float)
    return vector / vector.sum()


def _outcome_vector(lambda_home, lambda_away, rho=0.0) -> np.ndarray:
    return matrix_probabilities(score_matrix(float(lambda_home), float(lambda_away), float(rho)))


# --------------------------------------------------------------------------- #
# baselines
# --------------------------------------------------------------------------- #
def fit_frequency(rows) -> dict:
    labels = _label_array(rows)
    counts = np.bincount(labels, minlength=3).astype(float)
    smoothed = counts + 1.0
    return {"version": MODEL_VERSIONS["frequency"], "prior": smoothed / smoothed.sum(),
            "n": int(len(labels))}


def predict_frequency(model, rows) -> np.ndarray:
    return _sanitise(np.tile(model["prior"], (len(rows), 1)))


def fit_elo(rows, *, draw_scale=(0.28, 0.10)) -> dict:
    """Map Elo expectation to three outcomes with two a-priori-fixed constants.

    ``draw_scale`` is (draw probability at a level match, decay per unit of
    |2p-1|).  It is fixed a priori rather than fitted to any evaluation window;
    ``fit_elo_tuned`` exists separately for the validation-driven variant.
    """
    if len(rows) == 0:
        raise ValueError("EMPTY_TRAIN_ROWS")
    return {"version": MODEL_VERSIONS["elo"], "draw_level": float(draw_scale[0]),
            "draw_decay": float(draw_scale[1]), "n": len(rows)}


def _elo_probs(rows, draw_level, draw_decay) -> np.ndarray:
    diffs = np.array([float(row["features"]["elo_diff"]) for row in rows], dtype=float)
    expected = 1.0 / (1.0 + np.power(10.0, -diffs / 400.0))
    draw = np.clip(draw_level - draw_decay * np.abs(2.0 * expected - 1.0), 1e-6, 1.0)
    home = np.clip(expected - 0.5 * draw, 1e-9, 1.0)
    away = np.clip(1.0 - expected - 0.5 * draw, 1e-9, 1.0)
    return np.stack([home, draw, away], axis=1)


def predict_elo(model, rows) -> np.ndarray:
    return _sanitise(_elo_probs(rows, model["draw_level"], model["draw_decay"]))


def fit_elo_tuned(rows) -> dict:
    """Grid search the two Elo constants on the rows given (train or validation)."""
    labels = _label_array(rows)
    best = None
    for draw_level in np.arange(0.16, 0.36, 0.01):
        for draw_decay in np.arange(0.0, 0.30, 0.02):
            probs = _sanitise(_elo_probs(rows, draw_level, draw_decay))
            loss = float(-np.mean(np.log(probs[np.arange(len(labels)), labels])))
            if best is None or loss < best[0]:
                best = (loss, float(draw_level), float(draw_decay))
    return {"version": MODEL_VERSIONS["elo"], "draw_level": best[1],
            "draw_decay": best[2], "tuning_log_loss": best[0], "n": len(rows),
            "tuned_on": "validation_only"}


MARKET_PRICE_COLUMNS = ("odds_1x2_home", "odds_1x2_draw", "odds_1x2_away")
MARKET_AVG_COLUMNS = ("odds_avg_home", "odds_avg_draw", "odds_avg_away")


def devig_normalization(odds: np.ndarray) -> np.ndarray:
    inverse = 1.0 / np.clip(odds, 1.0001, None)
    return inverse / inverse.sum(axis=1, keepdims=True)


def devig_shin(odds: np.ndarray, iterations: int = 200) -> np.ndarray:
    """Shin (1993) on a batch of three-way rows; bisection on the insider share z."""
    inverse = 1.0 / np.clip(odds, 1.0001, None)
    rows = inverse.shape[0]
    low = np.zeros(rows)
    high = np.full(rows, 1.0 - 1e-9)
    for _ in range(iterations):
        mid = 0.5 * (low + high)
        z = mid[:, None]
        denominator = 2.0 * (1.0 - z)
        terms = (np.sqrt(z ** 2 + 4.0 * (1.0 - z) * inverse ** 2) - z) / denominator
        total = terms.sum(axis=1)
        above = total > 1.0
        low = np.where(above, mid, low)
        high = np.where(above, high, mid)
    z = (0.5 * (low + high))[:, None]
    denominator = 2.0 * (1.0 - z)
    terms = (np.sqrt(z ** 2 + 4.0 * (1.0 - z) * inverse ** 2) - z) / denominator
    return terms / terms.sum(axis=1, keepdims=True)


def _odds_matrix(rows) -> tuple[np.ndarray, np.ndarray]:
    matrix = np.full((len(rows), 3), np.nan)
    for index, row in enumerate(rows):
        market = row.get("market") or {}
        for group in (MARKET_PRICE_COLUMNS, MARKET_AVG_COLUMNS):
            values = [market.get(name) for name in group]
            if all(value is not None and float(value) > 1.0 for value in values):
                matrix[index] = [float(value) for value in values]
                break
    return matrix, np.all(np.isfinite(matrix), axis=1)


def fit_market(rows, *, method="shin") -> dict:
    odds, available = _odds_matrix(rows)
    selected = odds[available]
    if not len(selected):
        raise ValueError("NO_MARKET_ODDS_IN_TRAIN")
    probs = devig_shin(selected) if method == "shin" else devig_normalization(selected)
    # An overround-free prior for rows without a price: the training market mean.
    return {"version": MODEL_VERSIONS["market"], "method": method,
            "prior": probs.mean(axis=0), "n": int(len(selected)),
            "coverage": float(available.mean())}


def predict_market(model, rows, *, fallback=None) -> np.ndarray:
    odds, available = _odds_matrix(rows)
    output = np.tile(model["prior"], (len(rows), 1))
    if available.any():
        probs = (devig_shin(odds[available]) if model["method"] == "shin"
                 else devig_normalization(odds[available]))
        output[available] = probs
    if fallback is not None:
        output[~available] = fallback[~available] if len(fallback) == len(rows) else fallback
    return _sanitise(output)


# --------------------------------------------------------------------------- #
# independent models
# --------------------------------------------------------------------------- #
def fit_poisson(rows) -> dict:
    """No parameters are fitted to outcomes; lambdas come from the feature layer."""
    if len(rows) == 0:
        raise ValueError("EMPTY_TRAIN_ROWS")
    lambdas = np.array([[float(row["lambda_home"]), float(row["lambda_away"])] for row in rows])
    return {"version": MODEL_VERSIONS["poisson"], "rho": 0.0,
            "lambda_mean": lambdas.mean(axis=0).tolist(), "n": len(rows)}


def predict_poisson(model, rows) -> np.ndarray:
    vector = np.array([
        _outcome_vector(row["lambda_home"], row["lambda_away"], model["rho"]) for row in rows
    ])
    return _sanitise(vector)


def fit_rho(rows, *, grid=None) -> dict:
    """Maximum-likelihood rho for the Dixon-Coles correction on the given rows.

    The likelihood only involves the four low-score cells, so the search is a
    cheap 1-D grid plus a parabolic refinement.
    """
    grid = grid if grid is not None else np.arange(-0.20, 0.20, 0.002)
    home_goals = np.array([int(row["home_goals"]) for row in rows])
    away_goals = np.array([int(row["away_goals"]) for row in rows])
    lambda_home = np.array([float(row["lambda_home"]) for row in rows])
    lambda_away = np.array([float(row["lambda_away"]) for row in rows])
    low = (home_goals <= 1) & (away_goals <= 1)
    h, a = home_goals[low], away_goals[low]
    lh, la = lambda_home[low], lambda_away[low]
    best, best_value = 0.0, -np.inf
    for rho in grid:
        tau = np.ones(len(h))
        tau[(h == 0) & (a == 0)] = 1.0 - rho
        tau[(h == 0) & (a == 1)] = 1.0 + rho / la[(h == 0) & (a == 1)]
        tau[(h == 1) & (a == 0)] = 1.0 + rho / lh[(h == 1) & (a == 0)]
        tau[(h == 1) & (a == 1)] = 1.0 - rho / (lh[(h == 1) & (a == 1)] * la[(h == 1) & (a == 1)])
        if np.any(tau <= 0):
            continue
        value = float(np.sum(np.log(tau)))
        if value > best_value:
            best, best_value = float(rho), value
    return {"version": MODEL_VERSIONS["dixon_coles"], "rho": best,
            "log_likelihood_delta": best_value, "low_score_rows": int(low.sum()),
            "n": len(rows)}


def fit_dixon_coles(rows) -> dict:
    base = fit_poisson(rows)
    rho_fit = fit_rho(rows)
    base.update({"rho": rho_fit["rho"], "rho_fit": rho_fit,
                 "version": MODEL_VERSIONS["dixon_coles"]})
    return base


def fit_sot_proxy(rows, *, shots_per_goal_prior=3.2, weight=6.0) -> dict:
    """Shots-on-target based strength.  Explicitly a PROXY, never called xG."""
    if len(rows) == 0:
        raise ValueError("EMPTY_TRAIN_ROWS")
    total_goals = sum(int(r["home_goals"]) + int(r["away_goals"]) for r in rows)
    if total_goals == 0:
        raise ValueError("NO_GOALS_IN_TRAIN")
    return {"version": MODEL_VERSIONS["sot_proxy"], "label": "sot_proxy_not_xg",
            "shots_per_goal_prior": float(shots_per_goal_prior),
            "weight": float(weight), "n": len(rows)}


def predict_sot_proxy(model, rows) -> np.ndarray:
    """Convert shots-on-target strength into a goal-rate ratio per side."""
    arm = model["shots_per_goal_prior"]
    vector = []
    for row in rows:
        f = row["features"]
        home_rate = (f["sot_proxy_for_home"] + arm) / (arm + f["sot_proxy_against_away"])
        away_rate = (f["sot_proxy_for_away"] + arm) / (arm + f["sot_proxy_against_home"])
        league = 0.5 * (f["league_home_goals"] + f["league_away_goals"])
        vector.append(_outcome_vector(max(home_rate * league, 0.15),
                                      max(away_rate * league, 0.12)))
    return _sanitise(np.array(vector))


# --------------------------------------------------------------------------- #
# research models
# --------------------------------------------------------------------------- #
KNN_FEATURES = ("elo_diff", "strength_diff", "form_diff", "rest_diff", "attack_diff", "defence_diff")
RF_FEATURES = ("elo_diff", "elo_home", "elo_away", "attack_home", "defence_home", "attack_away",
               "defence_away", "strength_diff", "form_diff", "form_gd_home", "form_gd_away",
               "rest_days_home", "rest_days_away", "sot_diff", "matches_home", "matches_away")


def fit_knn(rows, *, k=40, neighbours_grid=(10, 20, 40, 80)) -> dict:
    """Standardised k-NN density classifier over a small, a-priori feature set."""
    if len(rows) < 100:
        raise ValueError("INSUFFICIENT_TRAIN_ROWS")
    matrix = _feature_array(rows, KNN_FEATURES)
    mean = matrix.mean(axis=0)
    scale = matrix.std(axis=0)
    scale = np.where(scale > 1e-9, scale, 1.0)
    return {"version": MODEL_VERSIONS["knn"], "k": int(k), "features": KNN_FEATURES,
            "mean": mean, "scale": scale, "train": (matrix - mean) / scale,
            "labels": _label_array(rows), "n": len(rows),
            "neighbours_grid": list(neighbours_grid)}


def predict_knn(model, rows, *, k=None, chunk=256) -> np.ndarray:
    matrix = _feature_array(rows, model["features"])
    matrix = (matrix - model["mean"]) / model["scale"]
    train = model["train"]
    labels = model["labels"]
    k = int(k or model["k"])
    k = max(1, min(k, len(train)))
    output = np.empty((len(matrix), 3))
    train_norm = np.einsum("ij,ij->i", train, train)
    for start in range(0, len(matrix), chunk):
        block = matrix[start:start + chunk]
        # Squared Euclidean distance via the |a|^2+|b|^2-2ab identity.
        distances = (np.einsum("ij,ij->i", block, block)[:, None]
                     + train_norm[None, :]
                     - 2.0 * block @ train.T)
        nearest = np.argpartition(distances, k - 1, axis=1)[:, :k]
        for offset in range(block.shape[0]):
            counts = np.bincount(labels[nearest[offset]], minlength=3).astype(float)
            output[start + offset] = (counts + 0.5) / (counts.sum() + 1.5)
    return _sanitise(output)


def fit_knn_with_validation(train_rows, valid_rows, *, neighbours_grid=(10, 20, 40, 80)) -> dict:
    """Pick k on a validation split, then return the model with that k."""
    base = fit_knn(train_rows, k=neighbours_grid[0], neighbours_grid=neighbours_grid)
    if not len(valid_rows):
        return base
    labels = _label_array(valid_rows)
    best = None
    for k in neighbours_grid:
        probs = predict_knn(base, valid_rows, k=k)
        loss = float(-np.mean(np.log(probs[np.arange(len(labels)), labels])))
        if best is None or loss < best[0]:
            best = (loss, k)
    base["k"] = int(best[1])
    base["validation_log_loss"] = best[0]
    base["tuned_on"] = "validation_only"
    return base


def fit_random_forest(rows, *, n_estimators=400, max_depth=12, min_samples_leaf=20,
                      random_state=20260101) -> dict:
    from sklearn.ensemble import RandomForestClassifier

    if len(rows) < 200:
        raise ValueError("INSUFFICIENT_TRAIN_ROWS")
    matrix = _feature_array(rows, RF_FEATURES)
    labels = _label_array(rows)
    forest = RandomForestClassifier(
        n_estimators=n_estimators, max_depth=max_depth, min_samples_leaf=min_samples_leaf,
        random_state=random_state, n_jobs=-1, class_weight="balanced_subsample",
    )
    forest.fit(matrix, labels)
    return {"version": MODEL_VERSIONS["random_forest"], "features": RF_FEATURES,
            "estimator": forest, "n": len(rows),
            "feature_importances": dict(zip(RF_FEATURES, forest.feature_importances_.tolist()))}


def predict_random_forest(model, rows) -> np.ndarray:
    matrix = _feature_array(rows, model["features"])
    probs = model["estimator"].predict_proba(matrix)
    # Classes seen in training may miss a label; re-expand to three columns.
    classes = model["estimator"].classes_
    expanded = np.full((len(matrix), 3), 1e-9)
    for column, label in enumerate(classes):
        expanded[:, int(label)] = probs[:, column]
    return _sanitise(expanded)


# --------------------------------------------------------------------------- #
# fusion
# --------------------------------------------------------------------------- #
def fit_equal_fusion(members) -> dict:
    return {"version": MODEL_VERSIONS["fusion"], "scheme": "equal",
            "members": list(members), "weights": [1.0 / len(members)] * len(members)}


def fuse_equal(member_probs) -> np.ndarray:
    if not member_probs:
        raise ValueError("NO_FUSION_MEMBERS")
    return _sanitise(np.mean(np.stack(member_probs, axis=0), axis=0))


def fit_weight_fusion(member_probs, labels, *, step=0.05, min_weight=0.0) -> dict:
    """Simplex grid search over convex weights on the supplied (validation) rows."""
    stacks = np.stack(member_probs, axis=0)
    members = stacks.shape[0]
    labels = np.asarray(labels, dtype=int)
    best = None
    if members == 2:
        for weight in np.arange(min_weight, 1.0 - min_weight + 1e-9, step):
            probs = _sanitise(weight * stacks[0] + (1.0 - weight) * stacks[1])
            loss = float(-np.mean(np.log(probs[np.arange(len(labels)), labels])))
            if best is None or loss < best[0]:
                best = (loss, [float(weight), float(1.0 - weight)])
    else:
        # Deterministic random simplex search for >2 members.
        generator = np.random.default_rng(20260101)
        candidates = [np.full(members, 1.0 / members)]
        candidates += [generator.dirichlet(np.ones(members)) for _ in range(400)]
        for weights in candidates:
            probs = _sanitise(np.tensordot(weights, stacks, axes=(0, 0)))
            loss = float(-np.mean(np.log(probs[np.arange(len(labels)), labels])))
            if best is None or loss < best[0]:
                best = (loss, weights.tolist())
    return {"version": MODEL_VERSIONS["fusion"], "scheme": "validation_weighted",
            "weights": best[1], "validation_log_loss": best[0],
            "tuned_on": "validation_only", "members": members}


def fuse_weighted(member_probs, weights) -> np.ndarray:
    stacks = np.stack(member_probs, axis=0)
    weighted = np.tensordot(np.asarray(weights, dtype=float), stacks, axes=(0, 0))
    return _sanitise(weighted)


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def log_loss(probs, labels) -> float:
    probs = np.asarray(probs, dtype=float)
    labels = np.asarray(labels, dtype=int)
    picked = probs[np.arange(len(labels)), labels]
    return float(-np.mean(np.log(np.clip(picked, 1e-12, None))))


def brier(probs, labels) -> float:
    probs = np.asarray(probs, dtype=float)
    labels = np.asarray(labels, dtype=int)
    target = np.zeros_like(probs)
    target[np.arange(len(labels)), labels] = 1.0
    return float(np.mean(np.sum((probs - target) ** 2, axis=1)))


def rps(probs, labels) -> float:
    probs = np.asarray(probs, dtype=float)
    labels = np.asarray(labels, dtype=int)
    cumulative = np.cumsum(probs, axis=1)[:, :-1]
    target = np.zeros_like(cumulative)
    for index, label in enumerate(labels):
        # O_k = P(Y <= k): one for every cut at or beyond the observed outcome.
        target[index, int(label):] = 1.0
    return float(np.mean(np.sum((cumulative - target) ** 2, axis=1) / (probs.shape[1] - 1)))


def accuracy(probs, labels) -> float:
    return float(np.mean(np.argmax(np.asarray(probs), axis=1) == np.asarray(labels, dtype=int)))


def ece(probs, labels, bins=10) -> float:
    probs = np.asarray(probs, dtype=float)
    labels = np.asarray(labels, dtype=int)
    confidence = probs.max(axis=1)
    predicted = probs.argmax(axis=1)
    correct = (predicted == labels).astype(float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    total = 0.0
    for lower, upper in zip(edges[:-1], edges[1:]):
        mask = (confidence > lower) & (confidence <= upper) if upper < 1.0 else \
               (confidence > lower) & (confidence <= upper)
        if not mask.any():
            continue
        gap = abs(correct[mask].mean() - confidence[mask].mean())
        total += gap * mask.mean()
    return float(total)


def evaluate(probs, labels) -> dict:
    return {"n": int(len(labels)), "log_loss": log_loss(probs, labels),
            "brier": brier(probs, labels), "rps": rps(probs, labels),
            "ece": ece(probs, labels), "accuracy": accuracy(probs, labels)}

