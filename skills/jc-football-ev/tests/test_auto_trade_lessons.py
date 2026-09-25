#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from auto_sell_manager import is_manual_position, mechanical_stop_allowed, target_sell_pct  # noqa: E402
from auto_trade_guard import all_passed, run_pretrade_checks  # noqa: E402
from binance_common import classify_market  # noqa: E402
from monitor_binance_market import select_push_events  # noqa: E402


def policy() -> dict:
    return {
        "auto_allowed": {
            "allowed_markets": ["moneyline", "total", "team_to_advance", "draw"],
            "blocked_markets": ["halftime", "exact_score", "penalty", "corners"],
            "require_fulltime_main_market": True,
            "blocked_topic_keywords": [
                "halftime",
                "leading at halftime",
                "more markets",
                "exact score",
                "o/u",
                "under",
                "both teams to score",
            ],
        },
        "auto_guard": {
            "max_order_usdt": 20,
            "max_match_exposure_usdt": 80,
            "max_daily_loss_usdt": 100,
            "max_slippage_bps": 200,
            "cooldown_seconds": 90,
            "require_signal_grade": "A",
            "max_auto_buy_price": 0.90,
            "require_semantic_confirmation": True,
            "require_strategy_script": True,
            "require_exit_plan": True,
            "require_multi_signal_confirmation": True,
        },
        "grade_thresholds": {"late_stage_price": 0.95},
    }


def base_order() -> dict:
    return {
        "match": "France vs. Sweden",
        "token_id": "tok-main-fra",
        "topic_title": "France vs. Sweden",
        "topic_question": "Will France win on 2026-06-30?",
        "market_title": "FRA",
        "outcome": "FRA Yes",
        "market_type": "moneyline",
        "semantic_market_type": "moneyline",
        "semantic_confirmed": True,
        "amount_usdt": 20,
        "price": 0.60,
        "price_cap": 0.65,
        "slippage_bps": 200,
        "grade": "A",
        "strategy_script": "全场主盘胜平负，模型和巨鲸方向一致",
        "exit_plan": "tp1/tp2/stop invalidation",
        "signal_sources": ["binance_price", "polymarket_whale", "strategy_script"],
    }


class AutoTradeLessonTests(unittest.TestCase):
    def test_halftime_civ_yes_is_blocked_as_fake_moneyline(self) -> None:
        order = base_order()
        order.update(
            {
                "match": "Côte d'Ivoire vs. Norway",
                "token_id": "tok-civ-ht",
                "topic_title": "Côte d'Ivoire vs. Norway - Halftime Result",
                "topic_question": "Côte d'Ivoire leading at halftime?",
                "market_title": "CIV",
                "outcome": "CIV Yes",
                "price": 0.20,
            }
        )
        with tempfile.TemporaryDirectory() as td:
            checks = run_pretrade_checks(order, policy(), Path(td), expected_outcome="CIV Yes")
        self.assertFalse(all_passed(checks))
        self.assertTrue(any(c["check"] == "1b.盘口语义确认" and not c["passed"] for c in checks))

    def test_valid_fulltime_main_market_can_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            checks = run_pretrade_checks(base_order(), policy(), Path(td), expected_outcome="FRA Yes")
        self.assertTrue(all_passed(checks), checks)

    def test_specialty_total_script_can_pass_when_not_fake_moneyline(self) -> None:
        order = base_order()
        order.update(
            {
                "token_id": "tok-under",
                "topic_title": "Côte d'Ivoire vs. Norway - More Markets",
                "topic_question": "O/U 2.5 goals",
                "market_title": "O/U 2.5",
                "outcome": "O/U 2.5 Under",
                "market_type": "total",
                "semantic_market_type": "total",
                "specialty_script": True,
                "strategy_script": "专项大小球剧本：慢节奏 + Under 方向确认",
                "signal_sources": ["binance_price", "polymarket_whale", "strategy_script"],
                "price": 0.62,
                "price_cap": 0.67,
            }
        )
        with tempfile.TemporaryDirectory() as td:
            checks = run_pretrade_checks(order, policy(), Path(td), expected_outcome="O/U 2.5 Under")
        self.assertTrue(all_passed(checks), checks)

    def test_btts_is_classified_as_specialty_market(self) -> None:
        self.assertEqual(classify_market("More Markets", "Both Teams to Score", "Yes"), "btts")

    def test_existing_moneyline_yes_blocks_same_match_opposite_yes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            log_dir = data / "order_logs"
            log_dir.mkdir()
            (log_dir / "orders.jsonl").write_text(
                '{"match":"Côte d\\u0027Ivoire vs. Norway","token_id":"tok-civ","outcome":"CIV Yes","market_title":"CIV","market_type":"moneyline","amount_usdt":20,"status":"placed","ts":1782839756083}\n',
                encoding="utf-8",
            )
            order = base_order()
            order.update(
                {
                    "match": "Côte d'Ivoire vs. Norway",
                    "token_id": "tok-nor",
                    "topic_title": "Côte d'Ivoire vs. Norway",
                    "topic_question": "Will Norway win on 2026-06-30?",
                    "market_title": "NOR",
                    "outcome": "NOR Yes",
                    "price": 0.27,
                }
            )
            checks = run_pretrade_checks(order, policy(), data, expected_outcome="NOR Yes")
        self.assertFalse(all_passed(checks))
        self.assertTrue(any(c["check"] == "7b.互斥胜平负" and not c["passed"] for c in checks))

    def test_liquidity_only_event_is_not_pushed(self) -> None:
        events = [
            {"outcome": "Yes", "reason_kinds": ["liquidity"], "reasons": ["流动性 -56%"]},
            {"outcome": "No", "reason_kinds": ["price"], "reasons": ["价格 +9%"]},
        ]
        self.assertEqual(select_push_events(events), [events[1]])

    def test_manual_position_default_is_alert_only(self) -> None:
        row = {"source": "manual_position_sync", "mode": "manual"}
        self.assertTrue(is_manual_position(row))

    def test_stop_loss_requires_confirmation_before_full_exit(self) -> None:
        live_policy = {"stop_loss": {"avg_price_mult": 0.70}, "take_profit_ladder": {}}
        pct, reason = target_sell_pct(0.715, 0.491, 0, live_policy, stop_confirmed=False)
        self.assertEqual(pct, 0)
        self.assertIn("stop-watch", reason)
        pct, reason = target_sell_pct(0.715, 0.491, 0, live_policy, stop_confirmed=True)
        self.assertEqual(pct, 100)
        self.assertIn("stop-loss", reason)

    def test_mechanical_stop_requires_explicit_mandate(self) -> None:
        self.assertFalse(mechanical_stop_allowed({"exit_plan": "提醒，不自动卖"}))
        self.assertTrue(mechanical_stop_allowed({"allow_mechanical_stop": True}))
        self.assertTrue(mechanical_stop_allowed({"exit_plan": "mechanical_stop=true if invalidated"}))


if __name__ == "__main__":
    unittest.main()
