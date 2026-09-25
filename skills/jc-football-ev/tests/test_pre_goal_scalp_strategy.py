#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from auto_trade_guard import all_passed, run_pretrade_checks  # noqa: E402
from pre_goal_scalp_strategy import STRATEGY_ID, evaluate_pre_goal_scalp  # noqa: E402


def strategy_policy() -> dict:
    return {
        "enabled": True,
        "mode": "monitor_only",
        "require_score_0_0": True,
        "max_entry_minute": 25,
        "target_horizon_minutes": 8,
        "min_favorite_win_prob": 0.58,
        "max_favorite_win_prob": 0.82,
        "min_scoring_motivation": 0.60,
        "max_goal_risk_before_exit": 0.24,
        "min_liquidity_usdt": 5000,
        "min_target_gain_pct": 0.10,
        "target_fair_discount": 0.97,
        "hard_take_profit_price": 0.95,
        "max_price_draw": 0.42,
        "max_price_exact_1_1": 0.18,
        "max_usdt": 10,
        "exact_score_max_usdt": 5,
        "max_slippage_bps": 150,
        "auto_candidate_min_score": 0.70,
        "entry_price_cap_buffer": 1.03,
    }


def base_snapshot() -> dict:
    return {
        "match": "Demo Favorite vs Demo Underdog",
        "minute": 12,
        "home_score": 0,
        "away_score": 0,
        "home_lambda": 1.65,
        "away_lambda": 0.95,
        "favorite_win_prob": 0.64,
        "scoring_motivation_score": 0.78,
        "motivation_evidence": ["golden_boot_chase", "must_win_group"],
        "markets": {
            "draw": {"price": 0.245, "liquidity_usdt": 18000, "token_id": "tok-draw", "outcome": "Draw Yes"},
            "exact_1_1": {"price": 0.105, "liquidity_usdt": 9000, "token_id": "tok-1-1", "outcome": "1:1 Yes"},
        },
    }


def guard_policy() -> dict:
    return {
        "auto_allowed": {
            "allowed_markets": ["moneyline", "total", "team_to_advance", "draw"],
            "blocked_markets": ["halftime", "exact_score", "penalty", "corners"],
            "specialty_allowed_markets": ["exact_score"],
            "require_fulltime_main_market": True,
            "blocked_topic_keywords": ["halftime", "leading at halftime", "exact score"],
        },
        "auto_guard": {
            "max_order_usdt": 20,
            "max_match_exposure_usdt": 80,
            "max_daily_loss_usdt": 100,
            "max_slippage_bps": 200,
            "cooldown_seconds": 90,
            "require_signal_grade": "B",
            "max_auto_buy_price": 0.90,
            "require_semantic_confirmation": True,
            "require_strategy_script": True,
            "require_exit_plan": True,
            "require_multi_signal_confirmation": True,
        },
        "grade_thresholds": {"late_stage_price": 0.95},
    }


class PreGoalScalpStrategyTests(unittest.TestCase):
    def test_prefers_1_1_when_projected_scalp_gain_beats_draw(self) -> None:
        decision = evaluate_pre_goal_scalp(base_snapshot(), strategy_policy())
        self.assertEqual(decision["verdict"], "candidate")
        order = decision["orders"][0]
        self.assertEqual(order["strategy_id"], STRATEGY_ID)
        self.assertEqual(order["market_type"], "exact_score")
        self.assertEqual(order["outcome"], "1:1 Yes")
        self.assertTrue(order["specialty_script"])
        self.assertTrue(order["no_settlement_hold"])
        self.assertIn("任意进球立即退出", order["exit_plan"])

    def test_missing_motivation_evidence_blocks_trade(self) -> None:
        snap = base_snapshot()
        snap.pop("scoring_motivation_score")
        snap["motivation_evidence"] = []
        decision = evaluate_pre_goal_scalp(snap, strategy_policy())
        self.assertEqual(decision["verdict"], "no_trade")
        self.assertTrue(any("动机证据不足" in r for r in decision["reasons"]))

    def test_any_goal_turns_strategy_into_exit_signal_not_new_buy(self) -> None:
        snap = base_snapshot()
        snap["home_score"] = 1
        decision = evaluate_pre_goal_scalp(snap, strategy_policy())
        self.assertEqual(decision["verdict"], "exit_existing")
        self.assertEqual(decision["orders"], [])
        self.assertEqual(decision["exit_signal"]["action"], "SELL")

    def test_liquidity_missing_or_low_blocks_actionable_candidate(self) -> None:
        snap = base_snapshot()
        snap["markets"]["draw"]["liquidity_usdt"] = 0
        snap["markets"]["exact_1_1"].pop("liquidity_usdt")
        decision = evaluate_pre_goal_scalp(snap, strategy_policy())
        self.assertEqual(decision["verdict"], "no_trade")
        self.assertTrue(any("流动性" in r for r in decision["reasons"]))

    def test_specialty_exact_score_can_pass_guard_only_with_named_script(self) -> None:
        decision = evaluate_pre_goal_scalp(base_snapshot(), strategy_policy())
        order = decision["orders"][0]
        order["grade"] = "B"
        with tempfile.TemporaryDirectory() as td:
            checks = run_pretrade_checks(order, guard_policy(), Path(td), expected_outcome=order["outcome"])
        self.assertTrue(all_passed(checks), checks)

    def test_exact_score_without_specialty_script_stays_blocked(self) -> None:
        decision = evaluate_pre_goal_scalp(base_snapshot(), strategy_policy())
        order = decision["orders"][0]
        order["grade"] = "B"
        order["specialty_script"] = False
        with tempfile.TemporaryDirectory() as td:
            checks = run_pretrade_checks(order, guard_policy(), Path(td), expected_outcome=order["outcome"])
        self.assertFalse(all_passed(checks))
        self.assertTrue(any(c["check"] == "1.市场白名单" and not c["passed"] for c in checks))


if __name__ == "__main__":
    unittest.main()
