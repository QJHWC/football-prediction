"""Promotion gate: decide, from stored evidence only, whether a V3 model may
leave SHADOW.

The gate is deliberately pessimistic.  It answers one question — "is there
out-of-sample evidence that this model beats the market baseline on the metrics
we committed to in advance?" — and it never grants permission to buy.  Two
independent facts must hold:

1. Statistical: a paired bootstrap over pooled test rows shows the candidate's
   log loss is better than the market baseline with the lower bound of the
   difference strictly below zero.
2. Practical: the improvement exceeds a pre-declared materiality threshold, so a
   trivially small edge cannot promote a model.

Any gate whose evidence file is missing returns ``blocked``, never ``pass``.
"""

from __future__ import annotations

import json
from pathlib import Path

VERSION = "sporttery-v3-promotion-gate/v1"
DECISION_VALUES = ("promote_candidate", "keep_shadow", "reject", "insufficient_evidence")

# Declared before looking at any result.  Log-loss improvement required over the
# market baseline to count as material: 0.005 nats per match (~0.5%).
MATERIAL_LOG_LOSS_GAIN = 0.005
MIN_TEST_ROWS = 5000
MIN_WINDOWS = 6
MAX_ECE = 0.02
MARKET_ALIAS_WINDOW_FRACTION = 0.9
"""Declared before results: a "model" whose log loss equals the market baseline in
at least this fraction of comparable windows is the market under another name,
not an independent model that happens to tie."""



def _load(path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def market_alias_evidence(document) -> dict:
    """Per-model evidence that a "model" is only the market under another name.

    ``fusion_weighted`` fits a two-member weight vector per window.  When the
    optimiser sends all the weight to ``market``, the fusion output is
    *positionally* the market's output and its log loss matches to floating
    point.  Reporting that as "another model that is merely worse than the
    market" would hide the only fact that matters: no independent signal was
    contributed.  This computes the match count instead of trusting the weights.
    """
    windows = (document or {}).get("windows") or []
    evidence = {}
    names = set()
    for window in windows:
        names |= set((window.get("models") or {}))
    for name in sorted(names - {"market"}):
        compared = 0
        identical = 0
        weights = []
        for window in windows:
            models = window.get("models") or {}
            candidate = ((models.get(name) or {}).get("metrics") or {})
            baseline = ((models.get("market") or {}).get("metrics") or {})
            if not candidate or not baseline:
                continue
            compared += 1
            if abs(float(candidate["log_loss"]) - float(baseline["log_loss"])) <= 1e-12:
                identical += 1
            params = (models.get(name) or {}).get("parameters") or {}
            vector = params.get("weights")
            if isinstance(vector, list) and len(vector) == 2:
                weights.append(float(vector[1]))
        if not compared:
            continue
        evidence[name] = {
            "windows_compared": compared,
            "windows_identical_to_market": identical,
            "identical_fraction": round(identical / compared, 6),
            "mean_weight_on_market": round(sum(weights) / len(weights), 6) if weights else None,
            "is_market_alias": (identical / compared) >= MARKET_ALIAS_WINDOW_FRACTION,
            "note": ("log loss equal to the market baseline in every comparable window "
                     "means the model reproduced the market, not that it tied it by skill"),
        }
    return evidence


def evaluate_model(name: str, pooled: dict, stability: dict, *, gates=None) -> dict:
    """One model's verdict from its pooled metrics and per-window stability.

    Sample size and window count are read from **the comparison that actually
    produced the verdict**, not from the model's own evaluation pool.  A model
    scored on 33,163 rows across 71 windows, against a market baseline present in
    only 2 of those windows, has been compared on 1,568 rows — promoting it on
    the 33,163 figure would be a fabricated margin of evidence.
    """
    gates = gates or {}
    checks = {}
    comparison = pooled.get("vs_market")

    status = (comparison or {}).get("status")
    usable = bool(comparison) and status not in ("blocked", "unsupported")
    if usable:
        compared_rows = int(comparison.get("shared_priced_rows") or comparison.get("shared_rows") or 0)
        compared_windows = int(comparison.get("shared_windows") or 0)
        coverage = comparison.get("market_price_coverage")
        coverage_detail = (f" (market baseline: {compared_windows} window(s), "
                           f"{compared_rows} priced rows of {pooled.get('n', 0)} scored"
                           + (f", price coverage {coverage:.4f}" if coverage is not None else "")
                           + ")")
    else:
        compared_rows, compared_windows = 0, 0
        coverage_detail = (" (no usable market comparison: %s)" % (status or "missing"))

    checks["has_pooled_metrics"] = {
        "status": "pass" if compared_rows >= MIN_TEST_ROWS else "fail",
        "detail": f"compared test rows {compared_rows} (need >= {MIN_TEST_ROWS})" + coverage_detail,
    }
    if not usable:
        checks["beats_market"] = {
            "status": "blocked",
            "detail": ("no paired comparison against the market baseline"
                       + (f" ({status}: {comparison.get('reason')})" if status else ""))}
    else:
        significant = bool(comparison.get("significantly_better"))
        material = float(comparison["difference"]) <= -MATERIAL_LOG_LOSS_GAIN
        checks["beats_market"] = {
            "status": "pass" if significant and material else "fail",
            "detail": (f"log_loss difference {comparison['difference']:.5f} "
                       f"(CI [{comparison['low']:.5f}, {comparison['high']:.5f}], "
                       f"need <= -{MATERIAL_LOG_LOSS_GAIN})"),
        }
    windows = compared_windows if usable else 0
    checks["window_stability"] = {
        "status": "pass" if windows >= MIN_WINDOWS else "fail",
        "detail": f"{windows} comparable window(s) (need >= {MIN_WINDOWS})" + coverage_detail,
    }
    ece_value = pooled.get("ece")
    checks["calibration_bound"] = {
        "status": "pass" if ece_value is not None and ece_value <= MAX_ECE else "fail",
        "detail": f"ece {ece_value} (need <= {MAX_ECE})",
    }
    alias = (gates or {}).get("market_alias")
    if not alias:
        # ``not_applicable`` is deliberately neither pass nor fail: a unit-test
        # call carries no per-window predictions, so there is nothing to compare.
        checks["not_market_alias"] = {
            "status": "not_applicable",
            "detail": "no per-window predictions supplied; alias check not applicable to this call",
        }
    else:
        checks["not_market_alias"] = {
            "status": "fail" if alias.get("is_market_alias") else "pass",
            "detail": ("log loss identical to the market baseline in %d of %d comparable "
                       "window(s) (mean weight on market %s)"
                       % (int(alias.get("windows_identical_to_market") or 0),
                          int(alias.get("windows_compared") or 0),
                          alias.get("mean_weight_on_market"))),
        }
    # Machine-checked, not declared.  ``gates`` must carry the per-window
    # provenance record produced by the backtest; a missing record is
    # ``unverified`` and can never pass.
    tuning = (gates or {}).get("tuning_evidence")
    if not tuning:
        checks["no_test_tuning"] = {
            "status": "blocked",
            "detail": "no machine-readable tuning provenance record for this artifact",
        }
    else:
        violations = [item for item in tuning.get("violations", ())]
        checks["no_test_tuning"] = {
            "status": "pass" if not violations else "fail",
            "detail": ("%d window(s) checked, %d violation(s); scope: %s"
                       % (int(tuning.get("windows_checked") or 0), len(violations),
                          tuning.get("scope") or "unspecified")),
        }
    # A verdict is only as strong as the sample behind it.  ``reject`` means
    # "do not promote", not "proven inferior": on 410 priced rows in a
    # non-random 2-window selection, neither direction generalises.
    if compared_rows >= MIN_TEST_ROWS and compared_windows >= MIN_WINDOWS:
        adequacy = {"status": "adequate", "detail": "sample clears both declared floors"}
    else:
        adequacy = {
            "status": "below_declared_floors",
            "detail": ("compared on %d row(s) / %d window(s), floors are %d / %d; the "
                       "verdict must not be read as a generalisable estimate of skill"
                       % (compared_rows, compared_windows, MIN_TEST_ROWS, MIN_WINDOWS)),
        }

    failed = [key for key, value in checks.items() if value["status"] == "fail"]
    blocked = [key for key, value in checks.items() if value["status"] == "blocked"]
    if blocked:
        decision = "insufficient_evidence"
    elif failed:
        # Losing to the market, or a demonstrable tuning-provenance violation,
        # are both disqualifying rather than "insufficient"; everything else
        # (e.g. a calibration bound) merely keeps the model in SHADOW.
        disqualifying = {"beats_market", "no_test_tuning", "not_market_alias"}
        decision = "reject" if disqualifying & set(failed) else "keep_shadow"
    else:
        decision = "promote_candidate"
    return {
        "model": name,
        "decision": decision,
        "checks": checks,
        "failed": failed,
        "blocked": blocked,
        "sample_adequacy": adequacy,
        "purchase_eligible": False,
        "requires_independent_user_approval": True,
        "note": "A promote_candidate verdict is still SHADOW until the user confirms in writing.",
    }


def evaluate(walkforward_paths: dict, *, out: Path | None = None) -> dict:
    """Evaluate every model present in every supplied backtest artifact."""
    artifacts = {}
    for label, path in walkforward_paths.items():
        document = _load(path)
        if document is None:
            artifacts[label] = {"status": "blocked", "reason": "artifact_missing", "path": str(path)}
            continue
        artifacts[label] = {"status": "loaded", "path": str(path),
                            "scheme": document.get("scheme"),
                            "n_windows": document.get("n_windows"),
                            "pooled": document.get("pooled", {}),
                            "stability": document.get("stability", {}),
                            "tuning_evidence": document.get("tuning_evidence"),
                            "market_alias": market_alias_evidence(document)}
    verdicts = []
    for label, artifact in artifacts.items():
        if artifact["status"] != "loaded":
            continue
        for name, pooled in artifact["pooled"].items():
            stability = artifact["stability"].get(name, {})
            verdict = evaluate_model(
                f"{label}:{name}", pooled, stability,
                gates={"tuning_evidence": artifact.get("tuning_evidence"),
                       "market_alias": artifact["market_alias"].get(name)})
            verdict["artifact"] = label
            verdict["scheme"] = artifact["scheme"]
            verdicts.append(verdict)
    promoted = [v["model"] for v in verdicts if v["decision"] == "promote_candidate"]
    document = {
        "version": VERSION,
            "shadow_retained": True,
        "automatic_activation": False,
        "purchase_eligible": False,
        "materiality_threshold_log_loss": MATERIAL_LOG_LOSS_GAIN,
        "min_test_rows": MIN_TEST_ROWS,
        "min_windows": MIN_WINDOWS,
        "max_ece": MAX_ECE,
        "artifacts": {k: {kk: vv for kk, vv in v.items() if kk not in ("pooled", "stability")}
                      for k, v in artifacts.items()},
        "market_alias_models": sorted(
            f"{label}:{name}"
            for label, artifact in artifacts.items() if artifact["status"] == "loaded"
            for name, record in (artifact.get("market_alias") or {}).items()
            if record.get("is_market_alias")),
        "verdicts": verdicts,
        "promote_candidate": promoted,
        "summary": {
            "models_evaluated": len(verdicts),
            "promote_candidate": len(promoted),
            "keep_shadow": sum(1 for v in verdicts if v["decision"] == "keep_shadow"),
            "reject": sum(1 for v in verdicts if v["decision"] == "reject"),
            "insufficient_evidence": sum(1 for v in verdicts if v["decision"] == "insufficient_evidence"),
        },
        "conclusion": ("no V3 model clears the out-of-sample materiality gate"
                       if not promoted else
                       f"{len(promoted)} candidate(s) clear the statistical gate but remain SHADOW pending user approval"),
    }
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return document


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="V3 promotion gate over stored backtests")
    parser.add_argument("--artifact", action="append", required=True,
                        metavar="LABEL=PATH")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    paths = {}
    for item in args.artifact:
        label, _, path = item.partition("=")
        paths[label] = path
    document = evaluate(paths, out=args.out)
    print(args.out)
    print(json.dumps(document["summary"], ensure_ascii=False, indent=1))
    print(document["conclusion"])
