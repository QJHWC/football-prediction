"""Chronological walk-forward backtests for the V3 research models.

Rules enforced by construction:

* Windows are built from the calendar, never from a random split.
* Training uses seasons strictly before the validation season; validation is
  strictly before the test season.  A model's tuning constants may only be
  chosen on the validation rows, and the test rows are scored once.
* Every window records its own row counts, date bounds, model versions, and
  chosen parameters, so a later reader can replay it exactly.
* Pooled test predictions are compared against the market baseline with a paired
  bootstrap; nothing here implies future profitability.

The module is pure research: no ledger, no orders, no Sporttery access.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np

import sporttery_research_models as models

SHADOW = True
VERSION = "sporttery-v3-walkforward/v1-shadow"

# Test seasons are the ones deliberately held out.  The first three seasons only
# serve as training history (a model needs some league history to be meaningful).
DEFAULT_SCHEMES = {
    "expanding": {"description": "train on every earlier season", "min_train": 3},
    "rolling_5": {"description": "train on the five seasons before validation",
                  "min_train": 5, "train_window": 5},
}

# Row floors, not season floors.  Without them a yearly calendar bucket (the
# international domain has one match per year early on) yields a "window"
# trained on two matches and tested on one: a perfect score that is an artefact
# of the split, not evidence about the model.
MIN_TRAIN_ROWS = 400
MIN_VALID_ROWS = 100
MIN_TEST_ROWS = 100


def season_of(row) -> int:
    """Calendar bucket used for ordering: season start for clubs, year for intl."""
    value = row.get("season_start")
    if value is not None:
        return int(value)
    return int(str(row["date"])[:4])


def build_windows(rows, scheme="expanding", scheme_config=None) -> list[dict]:
    if scheme not in DEFAULT_SCHEMES:
        raise ValueError("UNKNOWN_SCHEME:" + str(scheme))
    config = dict(DEFAULT_SCHEMES[scheme])
    config.update(scheme_config or {})
    seasons = sorted({season_of(row) for row in rows})
    if not seasons:
        raise ValueError("EMPTY_ROWS")
    min_train = int(config.get("min_train", 3))
    window = config.get("train_window")
    min_rows = {
        "train": int(config.get("min_train_rows", MIN_TRAIN_ROWS)),
        "valid": int(config.get("min_valid_rows", MIN_VALID_ROWS)),
        "test": int(config.get("min_test_rows", MIN_TEST_ROWS)),
    }
    counts = {season: 0 for season in seasons}
    for row in rows:
        counts[season_of(row)] += 1
    windows = []
    skipped = []
    for index, test_season in enumerate(seasons):
        if index < min_train:
            continue
        valid_season = seasons[index - 1]
        train_seasons = seasons[:index - 1]
        if window:
            train_seasons = train_seasons[-int(window):]
        if not train_seasons:
            continue
        sizes = {
            "train": sum(counts[s] for s in train_seasons),
            "valid": counts[valid_season],
            "test": counts[test_season],
        }
        undersized = [part for part, floor in min_rows.items() if sizes[part] < floor]
        if undersized:
            skipped.append({"test_season": test_season, "reason": "undersized_window",
                            "undersized": undersized, "rows": sizes,
                            "floors": min_rows})
            continue
        windows.append({
            "test_season": test_season,
            "valid_season": valid_season,
            "train_seasons": train_seasons,
            "train_first": train_seasons[0],
            "train_last": train_seasons[-1],
            "sizes": sizes,
        })
    build_windows.skipped = skipped
    return windows


def _slice(rows, seasons) -> list[dict]:
    wanted = set(int(s) for s in seasons)
    return [row for row in rows if season_of(row) in wanted]


def _partition(rows, spec) -> tuple[list[dict], list[dict], list[dict]]:
    """Season slices, then trimmed so the calendar periods cannot overlap.

    Seasons are not calendar-aligned: a 2019-20 fixture replayed in August 2020
    can sit after the first 2020-21 fixture.  Slicing by season alone therefore
    leaves validation rows dated inside the test period.  The trimming below
    enforces ``train_end < valid_start`` and ``valid_end < test_start`` on the
    actual match dates; the dropped rows are counted, not silently discarded.
    """
    train = _slice(rows, spec["train_seasons"])
    valid = _slice(rows, [spec["valid_season"]])
    test = _slice(rows, [spec["test_season"]])
    if not train or not test:
        raise ValueError("EMPTY_WINDOW_PARTITION")
    _partition.dropped = {"train_after_valid_start": 0, "valid_after_test_start": 0}
    dropped = _partition.dropped
    if valid:
        valid_first = min(row["date"] for row in valid)
        test_first = min(row["date"] for row in test)
        kept = [row for row in train if row["date"] < valid_first]
        dropped["train_after_valid_start"] = len(train) - len(kept)
        train = kept
        kept = [row for row in valid if row["date"] < test_first]
        dropped["valid_after_test_start"] = len(valid) - len(kept)
        valid = kept
    if not train:
        raise ValueError("EMPTY_WINDOW_PARTITION")
    return train, valid, test


def _date_bounds(rows_) -> dict:
    if not rows_:
        return {"first": None, "last": None, "n": 0}
    dates = [row["date"] for row in rows_]
    return {"first": min(dates), "last": max(dates), "n": len(rows_)}


MODEL_LIST = ("frequency", "elo", "elo_tuned", "market", "poisson", "dixon_coles",
              "sot_proxy", "knn", "random_forest")


def fit_and_predict(name, train, valid, test, *, seed=20260101) -> dict:
    """Fit one named model on train(+valid for tuning) and score the test rows once."""
    labels_test = np.array([row["label"] for row in test], dtype=int)
    record = {"model": name, "version": models.MODEL_VERSIONS.get(name, "unknown")}
    if name == "frequency":
        model = models.fit_frequency(train)
        prediction = models.predict_frequency(model, test)
    elif name == "elo":
        model = models.fit_elo(train)
        prediction = models.predict_elo(model, test)
    elif name == "elo_tuned":
        model = models.fit_elo_tuned(valid or train)
        prediction = models.predict_elo(model, test)
    elif name == "market":
        model = models.fit_market(train, method="shin")
        prediction = models.predict_market(model, test)
    elif name == "poisson":
        model = models.fit_poisson(train)
        prediction = models.predict_poisson(model, test)
    elif name == "dixon_coles":
        model = models.fit_dixon_coles(train)
        prediction = models.predict_poisson(model, test)
    elif name == "sot_proxy":
        model = models.fit_sot_proxy(train)
        prediction = models.predict_sot_proxy(model, test)
    elif name == "knn":
        model = models.fit_knn_with_validation(train, valid)
        prediction = models.predict_knn(model, test)
    elif name == "random_forest":
        model = models.fit_random_forest(train, n_estimators=200, random_state=seed)
        prediction = models.predict_random_forest(model, test)
    else:
        raise ValueError("UNKNOWN_MODEL:" + str(name))
    record["metrics"] = models.evaluate(prediction, labels_test)
    availability = None
    if name == "market":
        # ``predict_market`` fills unpriced rows with the training market mean, so
        # its own metric is not a pure market score.  Keep the availability mask
        # so comparisons can be restricted to rows that actually carry a price.
        _, availability = models._odds_matrix(test)
        record["priced_rows"] = int(availability.sum())
        record["price_coverage"] = float(availability.mean()) if len(test) else 0.0
        if bool(availability.any()):
            record["metrics_priced"] = models.evaluate(prediction[availability],
                                                       labels_test[availability])
        else:
            record["metrics_priced"] = None
    record["parameters"] = {key: value for key, value in model.items()
                            if key in ("rho", "k", "draw_level", "draw_decay", "method",
                                       "label", "shots_per_goal_prior", "validation_log_loss",
                                       "tuning_log_loss", "coverage")}
    if name == "random_forest":
        record["parameters"]["feature_importances"] = model["feature_importances"]
    record["feature_list"] = list(model.get("features", ())) or None
    return {"record": record, "prediction": prediction, "labels": labels_test,
            "model": model, "availability": availability}


# Models whose fitted constants can be recomputed cheaply enough to be audited
# inside every window.  Random forest is excluded: 200 trees per refit would
# double the runtime, and its hyperparameters are fixed constants with no
# tuning path, so there is nothing to audit.
TUNING_AUDITABLE = ("frequency", "elo", "elo_tuned", "market", "poisson",
                    "dixon_coles", "sot_proxy", "knn")
TUNING_NOT_AUDITED = ("random_forest",)


def audit_tuning(name, train, valid, test, recorded_parameters, *, seed=20260101) -> dict:
    """Re-fit with the test rows swapped out and compare the fitted constants.

    A model that never sees test rows must produce byte-identical constants when
    those rows are replaced.  This is a real (if narrow) check: it catches
    leakage through module-level caches, closures or accidental ``rows`` reuse.
    It cannot prove that a human never eyeballed the test metrics, and it does
    not cover the fusion weights or calibrators, which are audited separately.
    """
    if name in TUNING_NOT_AUDITED:
        return {"status": "not_audited", "reason": "hyperparameters_are_fixed_constants"}
    substitute = valid or train
    refit = fit_and_predict(name, train, valid, substitute, seed=seed)
    keys = ("rho", "k", "draw_level", "draw_decay", "method", "label",
            "shots_per_goal_prior", "validation_log_loss", "tuning_log_loss")
    left = {key: recorded_parameters.get(key) for key in keys}
    right = {key: refit["record"]["parameters"].get(key) for key in keys}
    same = True
    for key in keys:
        a, b = left[key], right[key]
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            if abs(float(a) - float(b)) > 1e-12:
                same = False
        elif a != b:
            same = False
    return {"status": "identical" if same else "changed",
            "substituted_rows": len(substitute)}


def _tuning_evidence(records, scheme) -> dict:
    """Aggregate the per-window refit audit into one auditable record."""
    violations = []
    checked = 0
    not_audited = []
    for season, per_model in sorted(records.items()):
        for name, record in sorted(per_model.items()):
            if record.get("status") == "not_audited":
                not_audited.append({"test_season": season, "model": name,
                                    "reason": record.get("reason")})
                continue
            checked += 1
            if record.get("status") != "identical":
                violations.append({"test_season": season, "model": name,
                                   "status": record.get("status")})
    return {
        "status": "pass" if not violations else "fail",
        "scheme": scheme,
        "windows_checked": len(records),
        "model_windows_checked": checked,
        "violations": violations,
        "not_audited": not_audited,
        "method": ("each model is re-fitted with the test rows replaced by the "
                   "validation rows; fitted constants must be identical"),
        "scope": ("covers per-window fitted constants of the audited models; does not "
                  "cover human test-set peeking, the fusion weights or the calibrators"),
        "fusion_weights": "fitted on validation rows only (see per-window parameters.tuned_on)",
        "calibrators": "fitted on validation rows only (see per-window calibration_poisson)",
    }


def tumble_predictions(rows, prediction) -> list[dict]:
    return [{"match_id": row["match_id"], "date": row["date"],
             "home": row["home"], "away": row["away"],
             "label": int(row["label"]),
             "p_home": round(float(prediction[i, 0]), 6),
             "p_draw": round(float(prediction[i, 1]), 6),
             "p_away": round(float(prediction[i, 2]), 6)}
            for i, row in enumerate(rows)]


def bootstrap_paired(candidate, baseline, labels, *, samples=2000, seed=7,
                     confidence=0.95, metric="log_loss") -> dict:
    """Paired bootstrap of the metric difference (candidate - baseline)."""
    fn = {"log_loss": models.log_loss, "brier": models.brier, "rps": models.rps}[metric]
    candidate = np.asarray(candidate, dtype=float)
    baseline = np.asarray(baseline, dtype=float)
    labels = np.asarray(labels, dtype=int)
    n = len(labels)
    if n == 0:
        raise ValueError("EMPTY_COMPARISON")
    generator = np.random.default_rng(seed)
    point_c = fn(candidate, labels)
    point_b = fn(baseline, labels)
    diffs = np.empty(int(samples))
    for index in range(int(samples)):
        draw = generator.integers(0, n, n)
        diffs[index] = fn(candidate[draw], labels[draw]) - fn(baseline[draw], labels[draw])
    alpha = (1.0 - float(confidence)) / 2.0
    return {"metric": metric, "candidate": point_c, "baseline": point_b,
            "difference": point_c - point_b,
            "low": float(np.quantile(diffs, alpha)),
            "high": float(np.quantile(diffs, 1.0 - alpha)),
            "samples": int(samples),
            "better": bool(point_c < point_b),
            "significantly_better": bool(np.quantile(diffs, 1.0 - alpha) < 0.0),
            "interpretation": "paired_bootstrap_on_pooled_test_rows"}


CALIBRATION_VARIANTS = ("none", "temperature", "platt", "isotonic")


def calibrate(valid_pred, valid_labels, test_pred, test_labels) -> dict:
    """Fit each calibrator on validation rows, then score test rows once.

    Returns per-variant metrics and the fitted parameters.  Isotonic is applied to
    the argmax-class probability column and redistributed over the residual, which
    keeps the three-way sum at one without inventing independent columns.
    """
    import sporttery_calibration as calibration

    out = {}
    base_test = models.evaluate(test_pred, test_labels)
    out["none"] = {"metrics": base_test, "parameters": {}}
    if len(valid_pred) == 0:
        return out

    try:
        temperature = calibration.fit_temperature(valid_pred.tolist(),
                                                  [int(x) for x in valid_labels])
        scaled = np.array(calibration.temperature_scale(test_pred.tolist(), temperature))
        out["temperature"] = {"metrics": models.evaluate(scaled, test_labels),
                              "parameters": {"temperature": temperature}}
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        out["temperature"] = {"status": "unsupported", "reason": type(exc).__name__}

    try:
        fitted = calibration.platt_multiclass(valid_pred.tolist(),
                                              [int(x) for x in valid_labels],
                                              test_pred.tolist())
        calibrated = np.array(fitted["valid_probs"])
        out["platt"] = {"metrics": models.evaluate(calibrated, test_labels),
                        "parameters": {"a": fitted["a"], "b": fitted["b"]}}
    except (ValueError, TypeError) as exc:
        out["platt"] = {"status": "unsupported", "reason": type(exc).__name__}

    try:
        argmax_valid = valid_pred.argmax(axis=1)
        confidence_valid = valid_pred.max(axis=1)
        correct_valid = (argmax_valid == valid_labels).astype(float)
        confidence_test = test_pred.max(axis=1)
        fitted_iso = calibration.isotonic_binary(confidence_valid.tolist(),
                                                 correct_valid.tolist(),
                                                 confidence_test.tolist())
        new_confidence = np.clip(np.array(fitted_iso["valid_probs"], dtype=float), 1e-6, 1.0)
        # Redistribute the remaining mass over the non-argmax outcomes in their
        # original proportion so rows still sum to one.
        argmax_test = test_pred.argmax(axis=1)
        rest = 1.0 - test_pred[np.arange(len(test_pred)), argmax_test]
        rest = np.where(rest > 1e-12, rest, 1e-12)
        calibrated = test_pred.copy()
        calibrated[np.arange(len(calibrated)), argmax_test] = new_confidence
        others = 1.0 - new_confidence
        for index in range(len(calibrated)):
            row = calibrated[index]
            row[argmax_test[index]] = 0.0
            row = row / row.sum() if row.sum() > 0 else row
            calibrated[index] = row * others[index]
            calibrated[index, argmax_test[index]] = new_confidence[index]
        calibrated = models._sanitise(calibrated)
        out["isotonic"] = {"metrics": models.evaluate(calibrated, test_labels),
                           "parameters": {"fallback": fitted_iso.get("fallback"),
                                          "clipped": fitted_iso.get("clipped")}}
    except (ValueError, TypeError) as exc:
        out["isotonic"] = {"status": "unsupported", "reason": type(exc).__name__}
    return out


def run_backtest(rows, *, scheme="expanding", scheme_config=None, models_to_run=MODEL_LIST,
                 include_calibration=True, seed=20260101, progress=None) -> dict:
    build_windows.skipped = []
    windows = build_windows(rows, scheme=scheme, scheme_config=scheme_config)
    skipped = list(getattr(build_windows, "skipped", []))
    if not windows:
        raise ValueError("NO_VALID_WINDOW")
    per_window = []
    pooled = defaultdict(lambda: {"pred": [], "labels": [], "keys": [], "priced": []})
    tuning_records = {}
    for spec in windows:
        train, valid, test = _partition(rows, spec)
        dropped = dict(getattr(_partition, "dropped", {}) or {})
        entry = {
            "test_season": spec["test_season"],
            "valid_season": spec["valid_season"],
            "train_seasons": spec["train_seasons"],
            "rows": {"train": len(train), "valid": len(valid), "test": len(test)},
            "dates": {"train": _date_bounds(train), "valid": _date_bounds(valid),
                      "test": _date_bounds(test)},
            "rows_dropped_for_time_order": dropped,
            "models": {},
        }
        predictions = {}
        for name in models_to_run:
            try:
                result = fit_and_predict(name, train, valid, test, seed=seed)
            except (ValueError, TypeError, KeyError) as exc:
                entry["models"][name] = {"status": "unsupported", "reason": str(exc)[:200]}
                continue
            entry["models"][name] = result["record"]
            predictions[name] = (result["prediction"], result["labels"], result["model"])
            pooled[name]["pred"].append(result["prediction"])
            pooled[name]["labels"].append(result["labels"])
            pooled[name]["keys"].append(spec["test_season"])
            pooled[name]["priced"].append(result.get("availability"))
            tuning_records.setdefault(spec["test_season"], {})[name] = audit_tuning(
                name, train, valid, test, result["record"]["parameters"], seed=seed)
        labels_test = np.array([row["label"] for row in test], dtype=int)

        # ---- fusion -----------------------------------------------------
        if "market" in predictions and "poisson" in predictions:
            member_probs = [predictions["poisson"][0], predictions["market"][0]]
            try:
                equal = models.fuse_equal(member_probs)
                entry["models"]["fusion_equal"] = {
                    "model": "fusion_equal", "version": models.MODEL_VERSIONS["fusion"],
                    "metrics": models.evaluate(equal, labels_test),
                    "parameters": {"weights": [0.5, 0.5], "members": ["poisson", "market"]},
                }
                pooled["fusion_equal"]["pred"].append(equal)
                pooled["fusion_equal"]["labels"].append(labels_test)
                pooled["fusion_equal"]["keys"].append(spec["test_season"])

                valid_poisson = models.predict_poisson(predictions["poisson"][2], valid) if len(valid) else []
                valid_market = models.predict_market(predictions["market"][2], valid) if len(valid) else []
                if len(valid):
                    labels_valid = np.array([row["label"] for row in valid], dtype=int)
                    fitted = models.fit_weight_fusion([valid_poisson, valid_market], labels_valid)
                    weighted = models.fuse_weighted(member_probs, fitted["weights"])
                    entry["models"]["fusion_weighted"] = {
                        "model": "fusion_weighted", "version": models.MODEL_VERSIONS["fusion"],
                        "metrics": models.evaluate(weighted, labels_test),
                        "parameters": {"weights": fitted["weights"],
                                       "validation_log_loss": fitted["validation_log_loss"],
                                       "members": ["poisson", "market"],
                                       "tuned_on": "validation_only"},
                    }
                    pooled["fusion_weighted"]["pred"].append(weighted)
                    pooled["fusion_weighted"]["labels"].append(labels_test)
                    pooled["fusion_weighted"]["keys"].append(spec["test_season"])
            except (ValueError, TypeError) as exc:
                entry["models"]["fusion_error"] = {"status": "unsupported", "reason": str(exc)[:200]}

        # ---- calibration of the independent model ---------------------------
        if include_calibration and "poisson" in predictions and len(valid):
            try:
                valid_pred = models.predict_poisson(predictions["poisson"][2], valid)
                labels_valid = np.array([row["label"] for row in valid], dtype=int)
                entry["calibration_poisson"] = calibrate(
                    valid_pred, labels_valid,
                    predictions["poisson"][0], labels_test)
            except (ValueError, TypeError) as exc:
                entry["calibration_poisson"] = {"status": "unsupported", "reason": str(exc)[:200]}
        if progress:
            progress(spec["test_season"], entry)
        per_window.append(entry)

    summary = {}
    baseline_key = "market"
    # The market baseline is only a market baseline on rows that carry a real
    # price.  ``predict_market`` fills the rest with the training-set mean, so a
    # pooled "market" score over all rows mixes a price with a constant prior.
    # Everything below therefore restricts both sides to jointly priced rows.
    market_priced = {}
    if baseline_key in pooled:
        for key, mask in zip(pooled[baseline_key]["keys"], pooled[baseline_key]["priced"]):
            if mask is not None:
                market_priced[key] = np.asarray(mask, dtype=bool)
    for name, bundle in pooled.items():
        if not bundle["pred"]:
            continue
        pred = np.vstack(bundle["pred"])
        labels = np.concatenate(bundle["labels"])
        evaluate_rows = np.ones(len(labels), dtype=bool)
        if name == baseline_key and market_priced:
            evaluate_rows = np.concatenate([market_priced[key] for key in bundle["keys"]])
        summary[name] = models.evaluate(pred[evaluate_rows], labels[evaluate_rows])
        if name == baseline_key and market_priced:
            summary[name]["priced_rows"] = int(evaluate_rows.sum())
            summary[name]["prior_filled_rows"] = int((~evaluate_rows).sum())
            summary[name]["price_coverage"] = float(evaluate_rows.mean())
    # Model comparison is done on the windows where BOTH models actually scored
    # rows.  Comparing a model's 71-window pool against a baseline that only
    # covers 4 of those windows would be a fabricated head-to-head.
    if baseline_key in summary:
        for name in summary:
            if name == baseline_key:
                continue
            keys = sorted(set(pooled[name]["keys"]) & set(pooled[baseline_key]["keys"]))
            if not keys:
                summary[name]["vs_market"] = {
                    "status": "blocked", "reason": "no_shared_evaluation_window",
                    "baseline_windows": len(pooled[baseline_key]["keys"]),
                }
                continue
            candidate_rows, baseline_rows, label_rows = [], [], []
            priced_rows = 0
            prior_filled_rows = 0
            for key in keys:
                index = pooled[name]["keys"].index(key)
                base_index = pooled[baseline_key]["keys"].index(key)
                mask = market_priced.get(key)
                candidate = pooled[name]["pred"][index]
                baseline = pooled[baseline_key]["pred"][base_index]
                labels_window = pooled[name]["labels"][index]
                if mask is None or len(mask) != len(candidate):
                    # No availability mask means the baseline cannot be verified
                    # as a real price; refuse the comparison rather than fall back
                    # to a prior-filled baseline.
                    candidate_rows = None
                    break
                candidate_rows.append(candidate[mask])
                baseline_rows.append(baseline[mask])
                label_rows.append(np.asarray(labels_window)[mask])
                priced_rows += int(mask.sum())
                prior_filled_rows += int((~mask).sum())
            if candidate_rows is None:
                summary[name]["vs_market"] = {
                    "status": "blocked", "reason": "market_price_availability_missing",
                    "baseline_windows": len(pooled[baseline_key]["keys"]),
                }
                continue
            candidate_stack = np.vstack(candidate_rows)
            baseline_stack = np.vstack(baseline_rows)
            pooled_labels = np.concatenate(label_rows)
            if len(candidate_stack) != len(baseline_stack):
                summary[name]["vs_market"] = {
                    "status": "blocked", "reason": "window_row_counts_differ",
                    "candidate_rows": int(len(candidate_stack)),
                    "baseline_rows": int(len(baseline_stack)),
                }
                continue
            summary[name]["vs_market"] = bootstrap_paired(candidate_stack, baseline_stack,
                                                          pooled_labels)
            # ``pred`` is the loop variable from the summary pass above and holds
            # whichever model was evaluated last — using it here reported the
            # baseline's row count as the candidate's coverage.  Sum the
            # candidate's own per-window rows instead.
            summary[name]["vs_market"]["shared_windows"] = len(keys)
            summary[name]["vs_market"]["shared_rows"] = int(len(pooled_labels))
            summary[name]["vs_market"]["shared_priced_rows"] = int(priced_rows)
            summary[name]["vs_market"]["shared_prior_filled_rows"] = int(prior_filled_rows)
            summary[name]["vs_market"]["market_price_coverage"] = (
                float(priced_rows / (priced_rows + prior_filled_rows))
                if (priced_rows + prior_filled_rows) else 0.0)
            summary[name]["vs_market"]["candidate_rows_all_windows"] = int(
                sum(len(rows) for rows in pooled[name]["pred"]))
    # ECE has three defensible aggregates and they are not interchangeable:
    # pooling every row weights big seasons more, the equal-weight window mean
    # answers "how well calibrated in a typical season", and the sample-weighted
    # window mean sits between them.  Mixing the three across a comparison is a
    # fabricated gap, so every aggregate is stored explicitly per model and
    # ``pooled_ece``/``window_ece_mean`` below are named for what they are.
    ece_aggregation = {}
    for name in summary:
        values = [(entry["models"].get(name, {}).get("metrics", {}).get("ece"),
                   entry["models"].get(name, {}).get("metrics", {}).get("n"))
                  for entry in per_window]
        values = [(ece, n) for ece, n in values if ece is not None and n]
        if not values:
            continue
        weight = sum(n for _, n in values)
        ece_aggregation[name] = {
            "pooled": float(summary[name]["ece"]),
            "window_mean_equal_weight": float(np.mean([ece for ece, _ in values])),
            "window_mean_sample_weighted": float(
                sum(ece * n for ece, n in values) / weight) if weight else None,
            "windows": len(values),
            "rows": int(weight),
            "note": ("pooled is the ECE of the pooled prediction pool; the two window "
                     "means are averages of per-window ECE.  Comparisons must use the "
                     "same aggregate on both sides."),
        }

    # Per-model stability across windows.
    stability = {}
    for name in set(list(summary)) | {f"fusion_{s}" for s in ("equal", "weighted")}:
        values = [entry["models"].get(name, {}).get("metrics", {}).get("log_loss")
                  for entry in per_window]
        values = [v for v in values if v is not None]
        if values:
            stability[name] = {"windows": len(values), "mean": float(np.mean(values)),
                               "std": float(np.std(values)), "min": float(np.min(values)),
                               "max": float(np.max(values))}
    tuning_evidence = _tuning_evidence(tuning_records, scheme)
    return {"version": VERSION, "scheme": scheme, "shadow": True,
            "windows": per_window, "pooled": summary, "stability": stability,
            "ece_aggregation": ece_aggregation,
            "tuning_evidence": tuning_evidence,
            "n_windows": len(per_window),
            "protocol": {"min_train_rows": MIN_TRAIN_ROWS, "min_valid_rows": MIN_VALID_ROWS,
                         "min_test_rows": MIN_TEST_ROWS,
                         "note": "windows below these row floors are skipped and listed"},
            "skipped_windows": skipped,
            "n_skipped_windows": len(skipped)}


def main(argv=None) -> int:
    import argparse
    import sys
    from pathlib import Path as _Path

    here = _Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import sporttery_club_data as club

    parser = argparse.ArgumentParser(description="V3 walk-forward backtest")
    parser.add_argument("--db", type=_Path, default=club.DB_PATH)
    parser.add_argument("--out", type=_Path, required=True)
    parser.add_argument("--scheme", default="expanding", choices=sorted(DEFAULT_SCHEMES))
    parser.add_argument("--models", default=",".join(MODEL_LIST))
    parser.add_argument("--no-calibration", action="store_true")
    parser.add_argument("--domain", default="club", choices=("club", "international"))
    args = parser.parse_args(argv)
    if args.domain == "club":
        rows = build_feature_rows(club.load_club_matches(db_path=args.db), "club")
    else:
        import sporttery_dataset as dataset
        rows = build_feature_rows(dataset.load_matches_with_market(db_path=args.db), "international")
    result = run_backtest(rows, scheme=args.scheme,
                          models_to_run=tuple(m.strip() for m in args.models.split(",") if m.strip()),
                          include_calibration=not args.no_calibration)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(str(args.out))
    print(json.dumps({k: {m: round(v[m], 5) for m in ("log_loss", "brier", "rps", "ece", "accuracy")}
                      for k, v in result["pooled"].items()}, ensure_ascii=False, indent=1))
    return 0


def build_feature_rows(matches, domain) -> list[dict]:
    import sporttery_features as features

    return features.build_features(matches, domain)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
