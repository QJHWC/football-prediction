"""Uncertainty, drift, and disagreement reporting for the V3 research models.

Four separate questions, deliberately not merged into one "confidence" number:

1. **Sampling uncertainty** — how much would the pooled log loss move under a
   different sample of the same seasons?  Answered by a window-level bootstrap,
   because the windows are the independent units of the protocol; a row-level
   bootstrap would understate the uncertainty created by season-to-season drift.
2. **Ranking stability** — does a model's apparent advantage survive per window,
   or is it an artefact of pooling?
3. **Distribution shift** — how far has the input distribution moved between the
   earliest training season and the latest test season?  Reported as a
   population-stability-index style number per feature.
4. **Model disagreement** — where do the independent model and the market
   baseline most disagree, and is the disagreement concentrated in matches the
   independent model is least able to price (newly promoted / thin history)?

Pressure scenarios in the ticket layer must not be derived from these numbers:
they are diagnostics, not a substitute for a probability distribution.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

VERSION = "sporttery-v3-uncertainty/v1"
PSI_BANDS = {"stable": 0.10, "moderate": 0.25}   # >=0.25 is a material shift


def window_bootstrap_ci(values, *, samples=5000, confidence=0.95, seed=11) -> dict:
    """Bootstrap the mean of per-window metrics (windows are the resampling unit)."""
    values = np.asarray([value for value in values if value is not None], dtype=float)
    if len(values) == 0:
        return {"status": "unsupported", "reason": "no windows"}
    generator = np.random.default_rng(seed)
    means = np.empty(int(samples))
    for index in range(int(samples)):
        draw = generator.integers(0, len(values), len(values))
        means[index] = values[draw].mean()
    alpha = (1.0 - float(confidence)) / 2.0
    return {
        "n_windows": int(len(values)),
        "mean": float(values.mean()),
        "std": float(values.std(ddof=1)) if len(values) > 1 else 0.0,
        "low": float(np.quantile(means, alpha)),
        "high": float(np.quantile(means, 1.0 - alpha)),
        "samples": int(samples),
        "unit": "window",
    }


def ranking_stability(per_window_metrics: dict, *, top: int = 2) -> dict:
    """Which models appear in the per-window top-k, and how consistently."""
    windows = sorted({window for metrics in per_window_metrics.values()
                      for window in metrics})
    appearances = {name: 0 for name in per_window_metrics}
    wins = {name: 0 for name in per_window_metrics}
    for window in windows:
        ranked = sorted(
            ((name, metrics[window]) for name, metrics in per_window_metrics.items()
             if metrics.get(window) is not None),
            key=lambda item: item[1],
        )
        for position, (name, _) in enumerate(ranked[:top]):
            appearances[name] += 1
            if position == 0:
                wins[name] += 1
    return {
        "windows": len(windows),
        "top": top,
        "appearances": appearances,
        "wins": wins,
        "share_in_top": {name: appearances[name] / len(windows) if windows else 0.0
                         for name in appearances},
        "interpretation": "per-window log loss ranking; pooling can hide this instability",
    }


def psi(reference, current, bins=10) -> dict:
    """Population stability index between two 1-D samples."""
    reference = np.asarray(reference, dtype=float)
    current = np.asarray(current, dtype=float)
    reference = reference[np.isfinite(reference)]
    current = current[np.isfinite(current)]
    if len(reference) < 30 or len(current) < 30:
        return {"status": "insufficient", "n_reference": len(reference), "n_current": len(current)}
    edges = np.quantile(reference, np.linspace(0.0, 1.0, bins + 1))
    edges[0], edges[-1] = -np.inf, np.inf
    reference_counts, _ = np.histogram(reference, bins=edges)
    current_counts, _ = np.histogram(current, bins=edges)
    reference_share = np.clip(reference_counts / reference_counts.sum(), 1e-6, None)
    current_share = np.clip(current_counts / current_counts.sum(), 1e-6, None)
    value = float(np.sum((current_share - reference_share) * np.log(current_share / reference_share)))
    band = ("stable" if value < PSI_BANDS["stable"]
            else "moderate" if value < PSI_BANDS["moderate"] else "material")
    return {"psi": value, "band": band, "n_reference": len(reference), "n_current": len(current)}


def drift_report(rows, features, *, reference_years=None, current_years=None) -> dict:
    """Feature drift between the earliest seasons and the latest ones."""
    seasons = sorted({int(row.get("season_start") or str(row["date"])[:4]) for row in rows})
    reference_years = reference_years or seasons[:2]
    current_years = current_years or seasons[-2:]
    reference = [row for row in rows if int(row.get("season_start") or str(row["date"])[:4])
                 in set(reference_years)]
    current = [row for row in rows if int(row.get("season_start") or str(row["date"])[:4])
               in set(current_years)]
    out = {}
    for name in features:
        values_ref = [row["features"].get(name) for row in reference]
        values_cur = [row["features"].get(name) for row in current]
        values_ref = [value for value in values_ref if isinstance(value, (int, float))]
        values_cur = [value for value in values_cur if isinstance(value, (int, float))]
        if len(values_ref) < 30 or len(values_cur) < 30:
            out[name] = {"status": "insufficient"}
            continue
        stats = psi(values_ref, values_cur)
        stats["mean_reference"] = float(np.mean(values_ref))
        stats["mean_current"] = float(np.mean(values_cur))
        out[name] = stats
    material = [name for name, stats in out.items() if stats.get("band") == "material"]
    return {
        "reference_seasons": reference_years,
        "current_seasons": current_years,
        "features": out,
        "material_shift": material,
        "verdict": "distribution_shift_detected" if material else "no_material_shift",
    }


def disagreement_report(independent_probs, market_probs, labels, matches=None,
                        *, top_n=10) -> dict:
    """Where independent and market probabilities disagree most.

    Reported per match, plus the average total-variation distance and whether the
    disagreement concentrates in rows whose historical support is thin.
    """
    independent = np.asarray(independent_probs, dtype=float)
    market = np.asarray(market_probs, dtype=float)
    labels = np.asarray(labels, dtype=int)
    if independent.shape != market.shape:
        raise ValueError("SHAPE_MISMATCH")
    distance = 0.5 * np.abs(independent - market).sum(axis=1)
    order = np.argsort(-distance)[: int(top_n)]
    rows = []
    for index in order:
        row = {"index": int(index), "tvd": float(distance[index]),
               "p_independent": independent[index].round(5).tolist(),
               "p_market": market[index].round(5).tolist(),
               "label": int(labels[index])}
        if matches is not None:
            row.update({"match_id": matches[index].get("match_id"),
                        "home": matches[index].get("home"),
                        "away": matches[index].get("away"),
                        "date": matches[index].get("date")})
        rows.append(row)
    thin = None
    if matches is not None:
        thin = np.array([min(float(m["features"].get("matches_home", 0)),
                            float(m["features"].get("matches_away", 0)) < 5)
                         for m in matches], dtype=bool)
    return {
        "mean_tvd": float(distance.mean()),
        "median_tvd": float(np.median(distance)),
        "p90_tvd": float(np.quantile(distance, 0.9)),
        "largest_disagreements": rows,
        "thin_history_share": float(thin.mean()) if thin is not None else None,
        "thin_history_mean_tvd": float(distance[thin].mean()) if thin is not None and thin.any() else None,
        "established_history_mean_tvd": (float(distance[~thin].mean())
                                         if thin is not None and (~thin).any() else None),
        "note": "Disagreement magnitude is not evidence of edge in either direction.",
    }


def summarise(artifact_path, *, out=None) -> dict:
    document = json.loads(Path(artifact_path).read_text(encoding="utf-8"))
    pooled = document.get("pooled", {})
    windows = document.get("windows", [])
    per_window = {}
    for name in pooled:
        metrics = {}
        for entry in windows:
            value = entry.get("models", {}).get(name, {}).get("metrics", {}).get("log_loss")
            if value is not None:
                metrics[entry["test_season"]] = value
        per_window[name] = metrics
    sampling = {name: window_bootstrap_ci(list(metrics.values()))
                for name, metrics in per_window.items()}
    stability = ranking_stability(per_window)
    result = {
        "version": VERSION,
        "artifact": str(artifact_path),
        "scheme": document.get("scheme"),
        "sampling_uncertainty_log_loss": sampling,
        "ranking_stability": stability,
        "per_window_log_loss": per_window,
        "interpretation": ("Sampling bands come from window-level resampling; they represent "
                           "season-to-season variation, not a confidence interval for a single "
                           "future match."),
    }
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="V3 uncertainty and drift diagnostics")
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--drift", action="store_true", help="also compute feature drift")
    args = parser.parse_args()
    document = summarise(args.artifact, out=args.out)
    print(args.out)
    print(json.dumps({"models": list(document["sampling_uncertainty_log_loss"]),
                      "top_window_share": document["ranking_stability"]["share_in_top"]},
                     ensure_ascii=False, indent=1))
    if args.drift:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import sporttery_club_data as club
        import sporttery_features as features

        rows = features.build_features(club.load_club_matches(), "club")
        drift = drift_report(rows, ("elo_diff", "attack_diff", "form_diff", "rest_diff", "sot_diff"))
        drift_path = args.out.with_name(args.out.stem + "_drift.json")
        drift_path.write_text(json.dumps(drift, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(drift_path)
        print(drift["verdict"], drift["material_shift"])
