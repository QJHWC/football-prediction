"""Probability calibration helpers (research only). Pure-Python temperature scaling
plus optional sklearn isotonic. Never auto-applied to production."""
from __future__ import annotations

import math
from typing import Callable, Sequence

import numpy as np
from scipy.optimize import minimize

_EPS = 1e-12


def temperature_scale(probs: Sequence[Sequence[float]], temperature: float) -> list[list[float]]:
    t = float(temperature)
    if t <= 0:
        raise ValueError("temperature must be positive")
    out = []
    for row in probs:
        scaled = [math.exp(math.log(max(p, 1e-12)) / t) for p in row]
        s = math.fsum(scaled)
        out.append([x / s for x in scaled])
    return out


def fit_temperature(probs: Sequence[Sequence[float]], labels: Sequence[int],
                    lo: float = 0.5, hi: float = 5.0, tol: float = 1e-6) -> float:
    """Minimize multiclass NLL over temperature in [lo, hi]."""
    if len(probs) != len(labels):
        raise ValueError("probs and labels length mismatch")
    if not probs:
        raise ValueError("empty input")
    n_classes = len(probs[0])

    def nll(t):
        s = 0.0
        for row, y in zip(probs, labels):
            scaled = [math.exp(math.log(max(row[k], 1e-12)) / t) for k in range(n_classes)]
            z = math.fsum(scaled)
            s += -math.log(scaled[y] / z)
        return s / len(probs)

    # ternary search
    for _ in range(200):
        m1 = lo + (hi - lo) / 3
        m2 = hi - (hi - lo) / 3
        if nll(m1) < nll(m2):
            hi = m2
        else:
            lo = m1
        if hi - lo < tol:
            break
    return 0.5 * (lo + hi)


def brier_multiclass(probs: Sequence[Sequence[float]], labels: Sequence[int]) -> float:
    n = len(probs)
    k = len(probs[0])
    s = 0.0
    for row, y in zip(probs, labels):
        for j in range(k):
            target = 1.0 if j == y else 0.0
            s += (row[j] - target) ** 2
    return s / n


def log_loss(probs: Sequence[Sequence[float]], labels: Sequence[int]) -> float:
    s = 0.0
    for row, y in zip(probs, labels):
        s += -math.log(max(row[y], 1e-12))
    return s / len(probs)


# ---------------------------------------------------------------------------
# Validation helpers shared by the v3 research-only calibration API.
# All errors are short machine-readable ValueError messages.
# ---------------------------------------------------------------------------

def _as_probs(probs, *, name: str = "probs"):
    """Convert a 2-D probability matrix to a validated float numpy array."""
    try:
        arr = np.asarray(probs, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_PROBABILITY:{name}") from exc
    if arr.size == 0:
        raise ValueError("EMPTY_INPUT")
    if arr.ndim != 2:
        raise ValueError("INVALID_PROBABILITY_SHAPE")
    if arr.shape[1] == 0:
        raise ValueError("INVALID_PROBABILITY_SHAPE")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"INVALID_PROBABILITY:{name}")
    if np.any(arr < -1e-9) or np.any(arr > 1.0 + 1e-9):
        raise ValueError(f"INVALID_PROBABILITY:{name}")
    return np.clip(arr, 0.0, 1.0)


def _as_labels(labels, n_rows: int, n_classes: int):
    if labels is None:
        raise ValueError("EMPTY_INPUT")
    try:
        arr = np.asarray(labels, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_LABEL") from exc
    if arr.size == 0:
        raise ValueError("EMPTY_INPUT")
    if arr.ndim != 1:
        raise ValueError("INVALID_LABEL")
    if arr.shape[0] != n_rows:
        raise ValueError("PROBS_LABELS_LENGTH_MISMATCH")
    if not np.all(np.isfinite(arr)):
        raise ValueError("INVALID_LABEL")
    if np.any(arr != np.floor(arr)):
        raise ValueError("INVALID_LABEL")
    ints = arr.astype(int)
    if np.any(ints < 0) or np.any(ints >= n_classes):
        raise ValueError("INVALID_LABEL")
    return ints


def _as_prob_column(probs, name: str = "probs"):
    if probs is None:
        raise ValueError("EMPTY_INPUT")
    try:
        arr = np.asarray(probs, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_PROBABILITY:{name}") from exc
    if arr.ndim != 1:
        raise ValueError("INVALID_PROBABILITY_SHAPE")
    if arr.size == 0:
        raise ValueError("EMPTY_INPUT")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"INVALID_PROBABILITY:{name}")
    if np.any(arr < 0.0) or np.any(arr > 1.0):
        raise ValueError(f"INVALID_PROBABILITY:{name}")
    return arr


def _binary_labels(labels, n_rows: int):
    if labels is None:
        raise ValueError("EMPTY_INPUT")
    try:
        arr = np.asarray(labels, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_LABEL") from exc
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("INVALID_LABEL")
    if arr.shape[0] != n_rows:
        raise ValueError("PROBS_LABELS_LENGTH_MISMATCH")
    if not np.all(np.isfinite(arr)) or np.any((arr != 0) & (arr != 1)):
        raise ValueError("INVALID_LABEL")
    return arr.astype(int)


def _check_bins(bins) -> int:
    try:
        b = int(bins)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_BINS") from exc
    if b < 1:
        raise ValueError("INVALID_BINS")
    return b


def _bin_edges(bins: int):
    """Edges spanning [0, 1] with the last edge exactly 1.0."""
    edges = np.linspace(0.0, 1.0, bins + 1)
    edges[0] = 0.0
    edges[-1] = 1.0
    return edges


def _reliability_rows(confidence, correct, bins: int) -> list[dict]:
    edges = _bin_edges(bins)
    idx = np.searchsorted(edges, confidence, side="right") - 1
    idx = np.clip(idx, 0, bins - 1)
    rows = []
    for k in range(bins):
        mask = idx == k
        n = int(mask.sum())
        rows.append({
            "lower": float(edges[k]),
            "upper": float(edges[k + 1]),
            "n": n,
            "mean_confidence": float(confidence[mask].mean()) if n else 0.0,
            "mean_accuracy": float(correct[mask].mean()) if n else 0.0,
        })
    return rows


def ece(probs: Sequence[Sequence[float]], labels: Sequence[int], bins: int = 10) -> dict:
    """Expected / maximum calibration error over predicted-class confidence."""
    p = _as_probs(probs)
    y = _as_labels(labels, p.shape[0], p.shape[1])
    nbins = _check_bins(bins)
    confidence = p.max(axis=1)
    correct = (p.argmax(axis=1) == y).astype(float)
    rows = _reliability_rows(confidence, correct, nbins)
    n = int(p.shape[0])
    ece_val = math.fsum(
        (r["n"] / n) * abs(r["mean_accuracy"] - r["mean_confidence"]) for r in rows
    )
    non_empty = [abs(r["mean_accuracy"] - r["mean_confidence"]) for r in rows if r["n"]]
    mce_val = float(max(non_empty)) if non_empty else 0.0
    return {"ece": float(ece_val), "mce": mce_val, "bins": rows, "n": n}


def reliability_curve(probs: Sequence[Sequence[float]], labels: Sequence[int],
                      bins: int = 10) -> list[dict]:
    """Per-bin reliability rows only (same shape as `ece(...)["bins"]`)."""
    p = _as_probs(probs)
    y = _as_labels(labels, p.shape[0], p.shape[1])
    nbins = _check_bins(bins)
    confidence = p.max(axis=1)
    correct = (p.argmax(axis=1) == y).astype(float)
    return _reliability_rows(confidence, correct, nbins)


# ---------------------------------------------------------------------------
# Platt scaling (parametric, multi + binary)
# ---------------------------------------------------------------------------

def _platt_multiclass_nll(a: float, b: float, log_p, labels) -> float:
    logits = a * log_p + b
    m = logits.max(axis=1, keepdims=True)
    lse = m[:, 0] + np.log(np.exp(logits - m).sum(axis=1))
    return float(np.mean(lse - logits[np.arange(len(labels)), labels]))


def _apply_platt_multiclass(probs, a: float, b: float) -> list[list[float]]:
    logits = a * np.log(np.maximum(probs, _EPS)) + b
    logits -= logits.max(axis=1, keepdims=True)
    w = np.exp(logits)
    w /= w.sum(axis=1, keepdims=True)
    return w.tolist()


def platt_multiclass(train_probs: Sequence[Sequence[float]], train_labels: Sequence[int],
                     valid_probs: Sequence[Sequence[float]] | None = None) -> dict:
    """Fit a,b with p_i (propto) exp(a*log(p_i)+b) by multiclass NLL."""
    p = _as_probs(train_probs, name="train_probs")
    y = _as_labels(train_labels, p.shape[0], p.shape[1])
    log_p = np.log(np.maximum(p, _EPS))
    n = int(p.shape[0])
    a, b = 1.0, 0.0
    try:
        res = minimize(
            lambda x: _platt_multiclass_nll(x[0], x[1], log_p, y),
            x0=np.array([1.0, 0.0]),
            method="L-BFGS-B",
            bounds=[(0.05, 5.0), (-5.0, 5.0)],
            options={"maxiter": 200, "ftol": 1e-12},
        )
        if np.all(np.isfinite(res.x)):
            a = float(np.clip(res.x[0], 0.05, 5.0))
            b = float(np.clip(res.x[1], -5.0, 5.0))
    except Exception:  # pragma: no cover - defensive, must never raise on valid rows
        a, b = 1.0, 0.0
    out = {"a": a, "b": b, "fit_n": n}
    if valid_probs is not None:
        v = _as_probs(valid_probs, name="valid_probs")
        if v.shape[1] != p.shape[1]:
            raise ValueError("CLASS_COUNT_MISMATCH")
        out["valid_probs"] = _apply_platt_multiclass(v, a, b)
    return out


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -500.0, 500.0)))


def _logit(p, floor: float = 1e-6):
    p = np.clip(p, floor, 1.0 - floor)
    return np.log(p / (1.0 - p))


def _platt_binary_nll(a: float, b: float, logits, labels) -> float:
    z = a * logits + b
    q = np.clip(_sigmoid(z), _EPS, 1.0 - _EPS)
    return float(-np.mean(labels * np.log(q) + (1 - labels) * np.log(1.0 - q)))


def platt_binary(train_probs: Sequence[float], train_labels: Sequence[int],
                 valid_probs: Sequence[float] | None = None) -> dict:
    """Fit a,b for p' = sigmoid(a*logit(p)+b) by binary log loss."""
    p = _as_prob_column(train_probs, "train_probs")
    y = _binary_labels(train_labels, p.shape[0])
    logits = _logit(p)
    a, b = 1.0, 0.0
    try:
        res = minimize(
            lambda x: _platt_binary_nll(x[0], x[1], logits, y),
            x0=np.array([1.0, 0.0]),
            method="L-BFGS-B",
            bounds=[(0.05, 5.0), (-5.0, 5.0)],
            options={"maxiter": 200, "ftol": 1e-12},
        )
        if np.all(np.isfinite(res.x)):
            a = float(np.clip(res.x[0], 0.05, 5.0))
            b = float(np.clip(res.x[1], -5.0, 5.0))
    except Exception:  # pragma: no cover - defensive
        a, b = 1.0, 0.0
    out = {"a": a, "b": b, "fit_n": int(p.shape[0])}
    if valid_probs is not None:
        v = _as_prob_column(valid_probs, "valid_probs")
        out["valid_probs"] = _sigmoid(a * _logit(v) + b).tolist()
    return out


# ---------------------------------------------------------------------------
# Isotonic (single column)
# ---------------------------------------------------------------------------

def isotonic_binary(train_probs: Sequence[float], train_labels: Sequence[int],
                    valid_probs: Sequence[float]) -> dict:
    """Monotone calibration of one probability column via sklearn IsotonicRegression."""
    x = _as_prob_column(train_probs, "train_probs")
    y = _binary_labels(train_labels, x.shape[0])
    v = _as_prob_column(valid_probs, "valid_probs")
    n_train = int(x.shape[0])
    n_valid = int(v.shape[0])
    if n_train < 30 or np.unique(y).size < 2:
        return {
            "valid_probs": v.tolist(),
            "n_train": n_train,
            "n_valid": n_valid,
            "clipped": 0,
            "fallback": "insufficient_training_data",
        }
    from sklearn.isotonic import IsotonicRegression

    iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
    iso.fit(x, y)
    pred = np.asarray(iso.predict(v), dtype=float)
    lo, hi = float(x.min()), float(x.max())
    clipped = int(np.count_nonzero((v < lo) | (v > hi)))
    return {
        "valid_probs": np.clip(pred, 0.0, 1.0).tolist(),
        "n_train": n_train,
        "n_valid": n_valid,
        "clipped": clipped,
    }


# ---------------------------------------------------------------------------
# Bootstrap CI + ranked probability score
# ---------------------------------------------------------------------------

def bootstrap_metric_ci(metric_fn: Callable, probs: Sequence[Sequence[float]],
                        labels: Sequence[int], samples: int = 2000,
                        confidence: float = 0.95, seed: int = 0) -> dict:
    """Row-resampling bootstrap CI for `metric_fn(probs, labels)`."""
    p = _as_probs(probs)
    y = _as_labels(labels, p.shape[0], p.shape[1])
    try:
        n_samples = int(samples)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_SAMPLES") from exc
    if n_samples < 1:
        raise ValueError("INVALID_SAMPLES")
    try:
        conf = float(confidence)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_CONFIDENCE") from exc
    if not (0.0 < conf < 1.0):
        raise ValueError("INVALID_CONFIDENCE")
    n = int(p.shape[0])
    estimate = float(metric_fn(p, y))
    rng = np.random.default_rng(int(seed))
    stats = np.empty(n_samples, dtype=float)
    for i in range(n_samples):
        idx = rng.integers(0, n, size=n)
        stats[i] = float(metric_fn(p[idx], y[idx]))
    alpha = (1.0 - conf) / 2.0
    low, high = np.percentile(stats, [100.0 * alpha, 100.0 * (1.0 - alpha)])
    return {
        "estimate": estimate,
        "low": float(low),
        "high": float(high),
        "samples": n_samples,
    }


def ranked_probability_score(probs: Sequence[Sequence[float]],
                             labels: Sequence[int]) -> float:
    """Mean RPS for ordered outcomes 0 < 1 < 2 < ... (standard formula)."""
    p = _as_probs(probs)
    y = _as_labels(labels, p.shape[0], p.shape[1])
    k = int(p.shape[1])
    if k < 2:
        raise ValueError("INVALID_PROBABILITY_SHAPE")
    cum_p = np.cumsum(p, axis=1)[:, :-1]
    target = np.zeros_like(cum_p)
    for j in range(k - 1):
        target[:, j] = (y <= j).astype(float)
    return float(np.mean(np.sum((cum_p - target) ** 2, axis=1) / (k - 1)))


if __name__ == "__main__":
    import json, sys
    if len(sys.argv) < 2:
        print("usage: sporttery_calibration.py", file=sys.stderr)
        sys.exit(2)
