#!/usr/bin/env python3
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from auto_sell_manager import find_sell_rule, infer_sell_plan_stage, load_sell_plan, target_sell_pct_from_plan  # noqa: E402
from daily_scoreline_evaluator import (  # noqa: E402
    build_sell_rules,
    evaluate_row,
    parse_scores,
    write_outputs,
)


CFG = {
    "exact_score_entry_discount": 0.88,
    "pregame_scalp_entry_discount": 0.86,
    "combo_entry_discount": 0.96,
    "max_structural_lambda_shift": 0.12,
    "max_score_entry_penalty": 0.08,
    "score_entry_penalty_per_bias": 0.10,
    "max_one_one_entry_penalty": 0.12,
    "one_one_entry_penalty_per_bias": 0.08,
    "one_one_entry_penalty_per_risk": 0.08,
    "max_confidence_delta": 0.08,
    "risk_flag_threshold": 2.0,
    "manual_review_risk_value": 2.0,
    "manual_review_risk_score": 0.45,
    "one_one_watch_structural_bias_threshold": 0.25,
    "one_one_no_structural_bias_threshold": 0.45,
    "min_direction_prob": 0.48,
    "min_scoreline_prob": 0.055,
    "min_protective_1_1_prob": 0.045,
    "min_btts_for_protective_1_1": 0.38,
    "max_win_prob_gap_for_protective_1_1": 0.55,
    "max_clean_sheet_score_share_for_1_1": 0.60,
    "min_manual_opp_goal_threat_for_1_1": 0.45,
    "protective_target_profit_mult": 1.12,
    "protective_event_profit_mult": 1.08,
    "protective_time_exit_minute": 30,
    "protective_min_time_exit_mult": 1.02,
    "reverse_buy_notify_usdt": 5,
    "reverse_buy_max_usdt": 20,
    "reverse_buy_profit_fraction": 0.35,
    "reverse_buy_min_profit_usdt": 5,
    "exact_score_target_profit_mult": 1.60,
    "exact_score_time_exit_minute": 75,
    "exact_score_min_time_exit_mult": 1.10,
    "combo_target_profit_mult": 1.25,
    "combo_time_exit_minute": 75,
    "combo_min_time_exit_mult": 1.05,
    "whale_follow_min_gap_usd": 50000.0,
    "whale_follow_min_trusted": 1.0,
    "whale_follow_min_win_lb": 0.55,
    "whale_follow_min_roi": 0.10,
    "whale_abnormal_holder_usd": 50000.0,
    "whale_abnormal_mega_usd": 200000.0,
    "whale_abnormal_win_lb": 0.70,
    "whale_abnormal_roi": 0.30,
    "whale_large_holder_usd": 20000.0,
    "whale_winrate_min_sample": 20.0,
    "whale_winrate_max_pages": 4.0,
    "whale_winrate_ttl_days": 7.0,
    "btts_market_adjust_threshold": 0.03,
    "btts_market_adjust_scale": 2.5,
    "btts_market_adjust_cap": 0.18,
}


class DailyScorelineSellPlanTests(unittest.TestCase):
    def test_parse_user_score_cluster(self) -> None:
        self.assertEqual(parse_scores("2:0|3:0|2:1"), [(2, 0), (3, 0), (2, 1)])

    def test_evaluator_builds_england_combo_and_sell_only_reverse_signal(self) -> None:
        row = {
            "date": "2026-07-02",
            "match": "England vs. DR Congo",
            "home": "England",
            "away": "DR Congo",
            "primary_direction": "home",
            "predicted_scores": "2:0|3:0|2:1|1:0",
            "home_lambda": "2.453",
            "away_lambda": "0.453",
        }
        markets = [
            {
                "topic_title": "England vs. DR Congo - More Markets",
                "market_type": "spread",
                "market_title": "England (-1.5)",
                "outcome": "ENG",
                "price": "0.50",
                "tokenId": "tok-eng-15",
            }
        ]
        ev = evaluate_row(row, markets, CFG)
        self.assertEqual(ev["verdict"], "candidate_if_price_ok")
        self.assertGreater(ev["combo"]["home_win"], 0.70)
        self.assertEqual(ev["protective_1_1"]["gate_status"], "blocked")
        self.assertEqual(ev["one_one_strategy"]["verdict"], "no")
        rules = build_sell_rules([ev], CFG)
        combo = next(r for r in rules if r["strategy_id"] == "daily_user_scoreline_combo_market")
        self.assertEqual(combo["token_ids"], ["tok-eng-15"])
        self.assertFalse(any(r["strategy_id"] == "daily_user_scoreline_protective_1_1" for r in rules))

    def test_btts_cluster_can_authorize_1_1_only_when_price_ok(self) -> None:
        row = {
            "date": "2026-07-02",
            "match": "Belgium vs. Senegal",
            "home": "Belgium",
            "away": "Senegal",
            "primary_direction": "away",
            "predicted_scores": "1:2|1:1",
            "home_lambda": "1.12",
            "away_lambda": "1.42",
            "opponent_goal_threat": "0.60",
        }
        markets = [
            {
                "topic_title": "Belgium vs. Senegal - Exact Score",
                "market_type": "exact_score",
                "market_title": "BEL 1 - 1 SEN",
                "outcome": "Yes",
                "price": "0.06",
                "tokenId": "tok-1-1",
            }
        ]
        ev = evaluate_row(row, markets, CFG)
        self.assertEqual(ev["protective_1_1"]["gate_status"], "eligible")
        self.assertEqual(ev["one_one_strategy"]["verdict"], "yes")
        rules = build_sell_rules([ev], CFG)
        protective = next(r for r in rules if r["strategy_id"] == "daily_user_scoreline_protective_1_1")
        self.assertEqual(protective["token_ids"], ["tok-1-1"])

    def test_btts_market_overlay_can_reorder_score_preference(self) -> None:
        row = {
            "date": "2026-07-06",
            "match": "Brazil vs. Norway",
            "home": "Brazil",
            "away": "Norway",
            "primary_direction": "home",
            "predicted_scores": "1:0|1:1|2:0",
            "home_lambda": "1.944",
            "away_lambda": "1.047",
            "opponent_goal_threat": "0.65",
        }
        markets = [
            {
                "topic_title": "Brazil vs. Norway",
                "topic_question": "Will both teams score in Brazil vs. Norway?",
                "market_type": "btts",
                "market_title": "Both Teams to Score",
                "outcome": "Yes",
                "price": "0.75",
            },
            {
                "topic_title": "Brazil vs. Norway",
                "topic_question": "Will both teams score in Brazil vs. Norway?",
                "market_type": "btts",
                "market_title": "Both Teams to Score",
                "outcome": "No",
                "price": "0.25",
            },
        ]
        ev = evaluate_row(row, markets, CFG)
        self.assertTrue(ev["btts_overlay"]["available"])
        self.assertEqual(ev["btts_overlay"]["direction"], "support_btts_yes")
        self.assertEqual(ev["final_pick_score"], "1:1")

    def test_factor_risk_can_force_manual_review_and_block_one_one(self) -> None:
        row = {
            "date": "2026-07-06",
            "match": "Brazil vs. Norway",
            "home": "Brazil",
            "away": "Norway",
            "primary_direction": "home",
            "predicted_scores": "1:1|2:1|2:0",
            "home_lambda": "1.90",
            "away_lambda": "1.08",
            "opponent_goal_threat": "0.65",
        }
        factors = {
            "2026-07-06|brazilvsnorway": {
                "date": "2026-07-06",
                "match": "Brazil vs. Norway",
                "coach_tier": "1",
                "confederation_edge": "0",
                "host_geo_edge": "0",
                "historical_tournament_edge": "1",
                "ranking_or_strength_override": "1",
                "stability_risk": "2",
                "pressure_risk": "2",
                "black_swan_risk": "2",
                "injury_cluster_risk": "0",
            }
        }
        ev = evaluate_row(row, [], CFG, factors)
        self.assertTrue(ev["manual_review_required"])
        self.assertIn("黑天鹅风险", ev["risk_flags"])
        self.assertEqual(ev["one_one_strategy"]["verdict"], "watch")
        self.assertTrue(ev["one_one_strategy"]["warnings"])

    def test_local_only_write_outputs_does_not_emit_sell_plan(self) -> None:
        ev = {
            "date": "2026-07-06",
            "match": "Demo vs. Demo",
            "predicted_scores": ["1:1"],
            "lambda_home": 1.2,
            "lambda_away": 1.1,
            "lambda_source": "csv_lambda",
            "verdict": "watch",
            "reasons": ["demo"],
            "final_pick_score": "1:1",
            "backup_score_cluster": [],
            "combo": {
                "home_win": 0.3,
                "draw": 0.4,
                "away_win": 0.3,
                "side_minus_1_prob": 0.1,
                "over_1_5": 0.7,
                "over_2_5": 0.4,
                "under_3_5": 0.8,
                "under_4_5": 0.9,
                "between_1_5_and_3_5": 0.5,
                "market_candidates": [],
            },
            "structural_adjustment": 0.0,
            "risk_penalty": 0.0,
            "manual_review_required": False,
            "risk_flags": [],
            "scorelines": [{"score": "1:1", "prob": 0.14, "fair_price": 0.14, "max_entry_price": 0.12, "market_price": None, "edge": None}],
            "protective_1_1": {
                "gate_status": "eligible",
                "prob": 0.14,
                "btts_yes": 0.5,
                "win_prob_gap": 0.05,
                "clean_sheet_score_share": 0.0,
                "max_entry_price": 0.12,
                "purpose": "demo",
                "blockers": [],
                "warnings": [],
            },
            "one_one_strategy": {"verdict": "watch", "reason": "demo", "max_entry_price": 0.12, "blockers": [], "warnings": []},
            "top_model_scorelines": [{"score": "1:1", "prob": 0.14, "adjusted_rank_prob": 0.14}],
            "whale_precheck": {"called": False, "reason": "demo", "moneyline_views": [], "btts_views": [], "abnormal_accounts": [], "trusted_wallets": 0},
            "btts_overlay": {"called": True, "available": False, "reason": "demo"},
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Monkeypatch skill root paths by precreating expected tree then using direct function outputs.
            import daily_scoreline_evaluator as module  # noqa: WPS433

            old = module.skill_root
            module.skill_root = lambda: root  # type: ignore[assignment]
            try:
                paths = write_outputs([ev], [], "2026-07-06", [], local_only=True)
            finally:
                module.skill_root = old  # type: ignore[assignment]
            self.assertIn("report", paths)
            self.assertIn("trade", paths)
            self.assertNotIn("sell", paths)
            self.assertFalse((root / "data" / "cloud_sell_plans" / "active_sell_plan.json").exists())

    def test_sell_plan_matches_manual_1_1_position_by_outcome(self) -> None:
        rule = {
            "match": "United States vs. Bosnia and Herzegovina",
            "managed_market_types": ["exact_score"],
            "managed_outcomes": ["1:1 Yes", "1 - 1 Yes"],
            "management_authorized": True,
        }
        buy = {
            "match": "United States vs. Bosnia and Herzegovina",
            "market_type": "exact_score",
            "outcome": "1 - 1 Yes",
            "source": "manual_position_sync",
        }
        self.assertIs(find_sell_rule(buy, [rule]), rule)

    def test_protective_1_1_goal_exit_sells_only_after_min_profit(self) -> None:
        rule = {
            "target_profit_mult": 1.12,
            "sell_pct": 100,
            "event_exit": {"on_any_goal": True, "min_event_profit_mult": 1.08},
        }
        score = {"home_score": 1, "away_score": 0, "minute": "18'"}
        pct, reason = target_sell_pct_from_plan(0.10, 0.107, 0, rule, score)
        self.assertEqual(pct, 0)
        self.assertIn("goal seen", reason)
        pct, reason = target_sell_pct_from_plan(0.10, 0.109, 0, rule, score)
        self.assertEqual(pct, 100)
        self.assertIn("goal-exit", reason)

    def test_sell_plan_max_cumulative_sell_pct_prevents_full_exit(self) -> None:
        rule = {"target_profit_mult": 1.2, "sell_pct": 40, "max_cum_sell_pct": 70}
        pct, reason = target_sell_pct_from_plan(0.50, 0.61, 0, rule, None)
        self.assertEqual(pct, 40)
        self.assertIn("target", reason)
        pct, _reason = target_sell_pct_from_plan(0.50, 0.61, 40, rule, None)
        self.assertEqual(pct, 30)
        pct, reason = target_sell_pct_from_plan(0.50, 0.61, 70, rule, None)
        self.assertEqual(pct, 0)
        self.assertIn("max cumulative", reason)

    def test_sell_plan_target_does_not_repeat_by_default(self) -> None:
        rule = {"target_profit_mult": 1.2, "sell_pct": 45, "max_cum_sell_pct": 55}
        pct, reason = target_sell_pct_from_plan(0.50, 0.61, 0, rule, None, {"target": 0})
        self.assertEqual(pct, 45)
        self.assertEqual(infer_sell_plan_stage(reason), "target")
        pct, reason = target_sell_pct_from_plan(0.50, 0.61, 45, rule, None, {"target": 1})
        self.assertEqual(pct, 0)
        self.assertIn("already executed", reason)

    def test_sell_plan_time_exit_does_not_repeat_by_default(self) -> None:
        rule = {"sell_pct": 45, "max_cum_sell_pct": 70, "time_exit_minute": 35, "min_time_exit_mult": 1.02}
        score = {"home_score": 0, "away_score": 1, "minute": "35'"}
        pct, reason = target_sell_pct_from_plan(0.20, 0.205, 0, rule, score, {"time_exit": 0})
        self.assertEqual(pct, 45)
        self.assertEqual(infer_sell_plan_stage(reason), "time_exit")
        pct, reason = target_sell_pct_from_plan(0.20, 0.205, 45, rule, score, {"time_exit": 1})
        self.assertEqual(pct, 0)
        self.assertIn("already executed", reason)

    def test_load_sell_plan_accepts_rules_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "plan.json"
            p.write_text(json.dumps({"rules": [{"rule_id": "a"}, {"rule_id": "b", "enabled": False}]}), encoding="utf-8")
            rules, errors = load_sell_plan(p)
        self.assertEqual(errors, [])
        self.assertEqual([r["rule_id"] for r in rules], ["a"])


if __name__ == "__main__":
    unittest.main()
