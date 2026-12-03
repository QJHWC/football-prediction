"""Tests for ticket exposure, joint-event structure and narrative auditing.

The behaviour under test is arithmetic over the shop plan, plus one historical
defect: a written summary once attributed 周四003 to the "2.0" ticket, which never
contained it.  The narrative auditor must catch that and must not cry wolf on the
correct sentence.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_exposure as exposure

PLAN_PATH = (Path(__file__).resolve().parents[3] / "data" / "local_sporttery"
             / "2026-11-26_shop_plan.json")


def _plan():
    if not PLAN_PATH.exists():
        pytest.skip("frozen 2026-11-26 shop plan is not present")
    return json.loads(PLAN_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def plan():
    return _plan()


def _ticket(ticket_id, legs, *, pass_type="2x1", multiplier=1):
    return {"id": ticket_id, "pass_type": pass_type, "multiplier": multiplier,
            "legs": legs}


def _leg(match_id, *selections, home=None, away=None):
    rows = []
    for item in selections:
        play, outcome = item[0], item[1]
        handicap = item[2] if len(item) > 2 else 0
        rows.append({"play": play, "outcome": outcome, "handicap": handicap})
    return {"match_id": match_id, "home": home, "away": away, "selections": rows}


def _minimal_plan():
    return {
        "business_date": "2026-01-01",
        "unit_cost_yuan": 2,
        "tickets": [
            _ticket("combo2_A_B", [
                _leg("周四001", ("SPF", "主胜")),
                _leg("周四005", ("SPF", "平"), ("RQSPF", "让平", 1)),
            ]),
            _ticket("zhanying_B", [_leg("周四005", ("ZJQ", "2"), ("ZJQ", "3"))],
                    pass_type="Single"),
            _ticket("htft_A", [_leg("周四001", ("BQC", "平平"), ("BQC", "平负"),
                                    ("BQC", "平胜"))], pass_type="Single"),
        ],
    }


# --------------------------------------------------------------------------- #
# unit arithmetic
# --------------------------------------------------------------------------- #
def test_single_pass_type_buys_one_unit_per_selection():
    result = exposure.match_exposure(_minimal_plan())
    assert result["tickets"]["zhanying_B"]["units"] == 2
    assert result["tickets"]["htft_A"]["units"] == 3


def test_parlay_units_are_the_product_of_leg_selection_counts():
    result = exposure.match_exposure(_minimal_plan())
    # 1 selection on 周四001 * 2 alternative selections on 周四005 = 2 notes.
    assert result["tickets"]["combo2_A_B"]["units"] == 2
    assert result["tickets"]["combo2_A_B"]["cost_cents"] == 400


def test_frozen_plan_totals_are_11_units_and_2200_cents(plan):
    result = exposure.match_exposure(plan)
    assert sum(t["units"] for t in result["tickets"].values()) == 11
    assert sum(t["cost_cents"] for t in result["tickets"].values()) == 2200
    assert result["tickets"]["combo2_009_005"]["units"] == 2
    assert result["tickets"]["htft_003"]["units"] == 3
    assert result["tickets"]["single_008"]["units"] == 1
    assert result["tickets"]["combo3_003_011"]["units"] == 1
    assert result["tickets"]["gaojinqiu_004"]["units"] == 2
    assert result["tickets"]["zhanying_005"]["units"] == 2


def test_shared_match_cash_is_attributed_to_every_ticket_that_names_it(plan):
    result = exposure.match_exposure(plan)
    assert result["matches"]["周四003"]["cost_cents"] == 800
    assert result["matches"]["周四005"]["cost_cents"] == 800
    assert result["matches"]["周四008"]["cost_cents"] == 200
    assert result["shared_matches"] == ["周四003", "周四005"]
    assert "周四009" in result["independent_matches"]


def test_repeated_match_inside_one_parlay_is_rejected():
    broken = {"tickets": [_ticket("combo2_X", [
        _leg("周四001", ("SPF", "主胜")), _leg("周四001", ("SPF", "平")),])]}
    with pytest.raises(ValueError, match="REPEATED_MATCH_IN_TICKET"):
        exposure.match_exposure(broken)


def test_invalid_multiplier_is_rejected():
    with pytest.raises(ValueError, match="MULTIPLIER_INVALID"):
        exposure.match_exposure({"tickets": [_ticket("combo2_X", [
            _leg("周四001", ("SPF", "主胜"))], multiplier=0)]})


def test_missing_selection_is_rejected():
    broken = {"tickets": [_ticket("combo2_X", [
        {"match_id": "周四001", "selections": []}])]}
    with pytest.raises(ValueError, match="SELECTION_MISSING"):
        exposure.match_exposure(broken)


# --------------------------------------------------------------------------- #
# joint structure: the 双平 leg
# --------------------------------------------------------------------------- #
def test_double_draw_leg_carries_two_alternatives_in_one_leg():
    result = exposure.joint_event_structure(_minimal_plan())
    combo = result["combo2_A_B"]
    assert combo["combination_count"] == 2
    double_draw = [leg for leg in combo["legs"] if leg["match_id"] == "周四005"][0]
    assert double_draw["selection_count"] == 2
    assert "SPF平" in double_draw["label"] and "RQSPF让平(1)" in double_draw["label"]


def test_same_match_different_selection_is_reported_not_collapsed():
    result = exposure.joint_event_structure(_minimal_plan())
    combo = result["combo2_A_B"]
    overlap = combo["same_match_different_selection"]
    # 周四005 is shared with the 战鹰 ticket and 周四001 with the 半全场 ticket.
    assert {row["match_id"] for row in overlap} == {"周四001", "周四005"}
    by_match = {row["match_id"]: row for row in overlap}
    assert by_match["周四005"]["ticket_id"] == "zhanying_B"
    assert by_match["周四001"]["ticket_id"] == "htft_A"
    assert not combo["shares_selection_with"], "no play/outcome pair is reused across tickets"


def test_frozen_plan_joint_structure(plan):
    result = exposure.joint_event_structure(plan)
    assert result["combo2_009_005"]["combination_count"] == 2
    assert result["combo3_003_011"]["combination_count"] == 1
    assert result["htft_003"]["combination_count"] == 3
    assert result["gaojinqiu_004"]["combination_count"] == 2
    assert result["combo2_009_005"]["shares_selection_with"] == []
    matches = {leg["match_id"] for leg in result["combo3_003_011"]["legs"]}
    assert matches == {"周四003", "周四011"}


# --------------------------------------------------------------------------- #
# narrative audit: the historical defect
# --------------------------------------------------------------------------- #
def test_wrong_attribution_is_flagged(plan):
    """The real defect: '2.0 里的 003' -- 003 is not on the 2.0 ticket."""
    audit = exposure.audit_narrative(plan, "2.0 的 003 主胜 + 005 双平。")
    assert audit["status"] == "contradiction"
    assert audit["contradictions"][0]["claimed_match"] == "003"
    assert audit["contradictions"][0]["ticket_label"] == "2.0"
    assert audit["contradictions"][0]["actual_matches"] == ["周四005", "周四009"]


def test_correct_attribution_passes(plan):
    good = "2.0 的 009 主胜 + 005 双平；半全场的 003 平平/平负/平胜。"
    audit = exposure.audit_narrative(plan, good)
    assert audit["status"] == "ok"


def test_negated_claim_is_not_a_contradiction(plan):
    audit = exposure.audit_narrative(plan, "2.0 没有包含 003 这场。")
    assert audit["status"] == "ok"


def test_bare_number_and_decimal_are_distinguished(plan):
    audit = exposure.audit_narrative(plan, "3.0 的 003 客胜 + 011 主胜。")
    assert audit["status"] == "ok", "2.0 and 003 must never be read as the same token"


def test_narrative_must_be_text(plan):
    with pytest.raises(ValueError, match="NARRATIVE_NOT_TEXT"):
        exposure.audit_narrative(plan, None)


# --------------------------------------------------------------------------- #
# correlation summary
# --------------------------------------------------------------------------- #
def test_correlation_summary_reports_concentration_and_assumptions(plan):
    summary = exposure.correlation_summary(plan)
    assert summary["total_cost_cents"] == 2200
    assert summary["shared_matches"] == ["周四003", "周四005"]
    assert summary["matches"]["周四003"]["cost_fraction"] == pytest.approx(800 / 2200)
    assert "cross_match_independence_is_approximation" in summary["assumptions"]
    assert "same_match_selections_are_correlated_by_construction" in summary["assumptions"]
    assert any("003" in line for line in summary["lines"])


def test_unknown_ticket_family_label_still_reports():
    result = exposure.match_exposure({"tickets": [_ticket(
        "mystery_A", [_leg("周四001", ("SPF", "主胜"))])]})
    assert result["tickets"]["mystery_A"]["units"] == 1
    assert "label" not in result["tickets"]["mystery_A"]
