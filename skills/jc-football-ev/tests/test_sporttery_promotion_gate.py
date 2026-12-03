"""Tests for the V3 promotion gate.

The gate is the only thing between a research model and a purchase path, so these
tests target the specific ways it could wrongly say *pass*:

1. Reading sample size and window count from the model's own evaluation pool
   instead of the comparison that actually produced the verdict.  This promoted
   five international models on 1,568 compared rows while reporting 33,163 —
   a fabricated margin of evidence.
2. Turning a missing market comparison into ``pass`` instead of ``blocked``.
3. Treating a trivially small (or negative-basis) edge as material.
4. Letting a candidate that *is* the baseline compare against itself.

Every test asserts the SHADOW guarantee too: a verdict never grants purchase.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_promotion as gate


def _comparison(*, difference, low, high, better, shared_windows, shared_rows):
    return {
        "metric": "log_loss",
        "candidate": 1.0,
        "baseline": 1.0 - difference,
        "difference": difference,
        "low": low,
        "high": high,
        "samples": 2000,
        "better": better,
        "significantly_better": better,
        "shared_windows": shared_windows,
        "shared_rows": shared_rows,
    }


def _gates(windows_checked=13, violations=()):
    return {"tuning_evidence": {"status": "pass" if not violations else "fail",
                                "windows_checked": windows_checked,
                                "violations": list(violations),
                                "scope": "test-double"}}


def _pooled(**overrides):
    base = {"n": 33163, "log_loss": 0.97, "ece": 0.01,
            "vs_market": _comparison(difference=-0.077, low=-0.118, high=-0.023,
                                     better=True, shared_windows=2, shared_rows=1568)}
    base.update(overrides)
    return base


def test_sample_size_comes_from_the_comparison_not_the_model_pool():
    """33,163 scored rows compared on only 1,568 must not satisfy the 5,000 floor."""
    verdict = gate.evaluate_model("international_expanding:elo", _pooled(),
                                  {"windows": 71})
    assert verdict["decision"] != "promote_candidate"
    assert "has_pooled_metrics" in verdict["failed"]
    assert "1568" in verdict["checks"]["has_pooled_metrics"]["detail"]


def test_window_count_comes_from_the_comparison_not_the_model_pool():
    """71 scored windows with 2 comparable ones must not satisfy the 6-window floor."""
    verdict = gate.evaluate_model("international_expanding:elo", _pooled(),
                                  {"windows": 71})
    assert "window_stability" in verdict["failed"]
    assert "2 comparable window" in verdict["checks"]["window_stability"]["detail"]


def test_a_genuinely_covered_comparison_can_still_pass_every_check():
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    pooled = {"n": 74636, "log_loss": 0.97, "ece": 0.01, "vs_market": comparison}
    verdict = gate.evaluate_model("hypothetical:model", pooled, {"windows": 13},
                                  gates=_gates())
    assert verdict["decision"] == "promote_candidate"
    assert verdict["failed"] == []


def test_a_promotion_still_forbids_purchase():
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "hypothetical:model",
        {"n": 74636, "log_loss": 0.97, "ece": 0.01, "vs_market": comparison},
        {"windows": 13}, gates=_gates())
    assert verdict["purchase_eligible"] is False
    assert verdict["requires_independent_user_approval"] is True
    assert "SHADOW" in verdict["note"]


def test_missing_comparison_is_blocked_not_passed():
    verdict = gate.evaluate_model("club:market", {"n": 74636, "ece": 0.005},
                                  {"windows": 13}, gates=_gates())
    assert verdict["decision"] == "insufficient_evidence"
    assert verdict["blocked"] == ["beats_market"]


def test_blocked_market_comparison_does_not_crash_the_gate():
    """walkforward emits ``status: blocked`` dicts; the gate must not KeyError."""
    for reason in ("no_shared_evaluation_window", "window_row_counts_differ",
                   "market_price_availability_missing"):
        comparison = {"status": "blocked", "reason": reason,
                      "baseline_windows": 2, "candidate_rows": 10, "baseline_rows": 8}
        verdict = gate.evaluate_model(
            "international_expanding:knn",
            {"n": 33163, "ece": 0.01, "vs_market": comparison},
            {"windows": 71}, gates=_gates())
        assert verdict["decision"] == "insufficient_evidence"
        assert "beats_market" in verdict["blocked"]
        assert reason in verdict["checks"]["beats_market"]["detail"]


def test_missing_tuning_evidence_cannot_pass():
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "hypothetical:model",
        {"n": 74636, "log_loss": 0.97, "ece": 0.01, "vs_market": comparison},
        {"windows": 13})
    assert verdict["decision"] == "insufficient_evidence"
    assert "no_test_tuning" in verdict["blocked"]


def test_tuning_violation_rejects_the_model():
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "hypothetical:model",
        {"n": 74636, "log_loss": 0.97, "ece": 0.01, "vs_market": comparison},
        {"windows": 13},
        gates=_gates(violations=[{"test_season": 2020, "model": "knn",
                                  "status": "changed"}]))
    assert verdict["decision"] == "reject"
    assert "no_test_tuning" in verdict["failed"]
    assert "1 violation" in verdict["checks"]["no_test_tuning"]["detail"]


def test_a_negative_but_immaterial_edge_is_rejected():
    """-0.001 is better, but the declared materiality floor is -0.005."""
    comparison = _comparison(difference=-0.001, low=-0.004, high=-0.0005,
                             better=True, shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "club:x", {"n": 74636, "ece": 0.01, "vs_market": comparison}, {"windows": 13},
        gates=_gates())
    assert verdict["decision"] == "reject"
    assert "beats_market" in verdict["failed"]


def test_a_worse_model_is_rejected():
    comparison = _comparison(difference=0.025, low=0.024, high=0.027, better=False,
                             shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "club:y", {"n": 74636, "ece": 0.01, "vs_market": comparison}, {"windows": 13},
        gates=_gates())
    assert verdict["decision"] == "reject"
    assert verdict["checks"]["beats_market"]["status"] == "fail"


def test_bad_calibration_blocks_promotion():
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    verdict = gate.evaluate_model(
        "club:z", {"n": 74636, "ece": 0.05, "vs_market": comparison}, {"windows": 13},
        gates=_gates())
    assert verdict["decision"] == "keep_shadow"
    assert "calibration_bound" in verdict["failed"]


def test_materiality_constant_is_negative_and_declared_before_results():
    assert gate.MATERIAL_LOG_LOSS_GAIN > 0
    assert gate.MIN_TEST_ROWS >= 5000
    assert gate.MIN_WINDOWS >= 6
    assert 0 < gate.MAX_ECE <= 0.02


def test_evaluate_never_promotes_the_baseline_against_itself():
    document = gate.evaluate({
        "club_expanding": str(Path(__file__).resolve().parents[3] / "reports" / "research"
                              / "v3" / "artifacts" / "walkforward_expanding.json")
    })
    for verdict in document["verdicts"]:
        if verdict["model"].endswith(":market"):
            assert verdict["decision"] != "promote_candidate"


def test_evaluate_marks_a_missing_artifact_blocked_instead_of_skipping_it():
    document = gate.evaluate({"gone": "/nonexistent/path.json"})
    assert document["artifacts"]["gone"]["status"] == "blocked"
    assert document["summary"]["models_evaluated"] == 0


def test_evaluate_declares_shadow_and_no_automation():
    document = gate.evaluate({})
    assert document["shadow_retained"] is True
    assert document["automatic_activation"] is False
    assert document["purchase_eligible"] is False
    json.dumps(document)


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[3] / "reports" / "research" / "v3"
         / "artifacts" / "walkforward_international.json").exists(),
    reason="international backtest artifact not built")
def test_the_real_international_artifact_cannot_promote_on_a_shared_window_count():
    path = (Path(__file__).resolve().parents[3] / "reports" / "research" / "v3"
            / "artifacts" / "walkforward_international.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    verdicts = []
    for name, pooled in document["pooled"].items():
        verdict = gate.evaluate_model(
            f"international_expanding:{name}", pooled,
            document.get("stability", {}).get(name, {}))
        verdicts.append(verdict)
    promoted = [v["model"] for v in verdicts if v["decision"] == "promote_candidate"]
    assert promoted == [], promoted
    for verdict in verdicts:
        assert verdict["purchase_eligible"] is False


def test_market_alias_is_detected_from_predictions_not_from_weights():
    """Weight 1.0 on market in every window means the fusion *is* the market."""
    windows = []
    for season in range(2010, 2023):
        windows.append({"test_season": season, "models": {
            "market": {"metrics": {"log_loss": 0.99 + season * 1e-6}},
            "fusion_weighted": {"metrics": {"log_loss": 0.99 + season * 1e-6},
                                "parameters": {"weights": [0.0, 1.0]}},
            "fusion_equal": {"metrics": {"log_loss": 1.02}, "parameters": {"weights": [0.5, 0.5]}},
        }})
    evidence = gate.market_alias_evidence({"windows": windows})
    assert evidence["fusion_weighted"]["is_market_alias"] is True
    assert evidence["fusion_weighted"]["windows_identical_to_market"] == 13
    assert evidence["fusion_equal"]["is_market_alias"] is False


def test_a_market_alias_cannot_be_promoted_even_with_a_passing_edge():
    """A 'model' that reproduces the market must not present a tie as an edge."""
    comparison = _comparison(difference=-0.02, low=-0.03, high=-0.01, better=True,
                             shared_windows=13, shared_rows=74636)
    gates = _gates()
    gates["market_alias"] = {"windows_compared": 13, "windows_identical_to_market": 12,
                            "is_market_alias": True, "mean_weight_on_market": 0.984615}
    verdict = gate.evaluate_model(
        "club_expanding:fusion_weighted",
        {"n": 74636, "log_loss": 0.97, "ece": 0.01, "vs_market": comparison},
        {"windows": 13}, gates=gates)
    assert verdict["decision"] == "reject"
    assert "not_market_alias" in verdict["failed"]
    assert "12 of 13" in verdict["checks"]["not_market_alias"]["detail"]


def test_alias_check_is_not_applicable_without_per_window_predictions():
    verdict = gate.evaluate_model("club:x", {"n": 74636, "ece": 0.01},
                                  {"windows": 13}, gates=_gates())
    assert verdict["checks"]["not_market_alias"]["status"] == "not_applicable"
    assert "not_market_alias" not in verdict["failed"]
