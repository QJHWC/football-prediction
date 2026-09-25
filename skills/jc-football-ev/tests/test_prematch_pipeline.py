#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import generate_trade_plan  # noqa: E402
import prematch_performance_ledger as ledger  # noqa: E402
import prematch_pipeline as pipeline  # noqa: E402
import score_whale_signals  # noqa: E402


def policy() -> dict:
    return {
        "trade_mode": "confirm",
        "quote_defaults": {"fee_rate_bps": 200, "default_slippage_bps": 200},
        "signal_weights": {
            "market_prob": 0.25,
            "whale_same_side": 0.25,
            "price_change": 0.15,
            "volume_change": 0.15,
            "football_logic": 0.10,
            "price_value": 0.10,
        },
        "grade_thresholds": {"A": 0.70, "B": 0.55, "C": 0.40, "late_stage_price": 0.95},
        "prematch_pipeline": {
            "expected_market_families": ["moneyline", "total", "btts"],
            "kelly_fraction": 0.25,
            "kelly_cap": 0.25,
            "min_order_usdt": 2,
            "plan_ttl_seconds": 300,
        },
        "auto_guard": {
            "max_order_usdt": 20,
            "max_match_exposure_usdt": 80,
            "require_multi_signal_confirmation": False,
        },
    }


def model_payload(home: str = "France", away: str = "Sweden") -> dict:
    return {
        "source": "test_model",
        "uses_market_data_as_input": False,
        "match_predictions": [
            {
                "team_a": home,
                "team_b": away,
                "p_a_win": 0.55,
                "p_draw": 0.25,
                "p_b_win": 0.20,
            }
        ],
    }


def snapshot(
    *,
    home: str = "France",
    away: str = "Sweden",
    home_price: float = 0.40,
    away_price: float = 0.30,
    draw_price: float = 0.25,
) -> dict:
    return {
        "ts": 1_700_000_000_000,
        "source": "binance_snapshot",
        "outcomes": {
            "tok-home": {
                "token_id": "tok-home",
                "event_id": "evt-1",
                "market_id": "m-home",
                "topic_title": f"{home} vs. {away}",
                "topic_question": f"Will {home} win?",
                "market_title": "FRA",
                "outcome": "Yes",
                "market_type": "moneyline",
                "price": home_price,
                "liquidity": 5000,
            },
            "tok-away": {
                "token_id": "tok-away",
                "event_id": "evt-1",
                "market_id": "m-away",
                "topic_title": f"{home} vs. {away}",
                "topic_question": f"Will {away} win?",
                "market_title": "SWE",
                "outcome": "Yes",
                "market_type": "moneyline",
                "price": away_price,
                "liquidity": 4000,
            },
            "tok-draw": {
                "token_id": "tok-draw",
                "event_id": "evt-1",
                "market_id": "m-draw",
                "topic_title": f"{home} vs. {away}",
                "topic_question": "Will the match end in a draw?",
                "market_title": "Draw",
                "outcome": "Yes",
                "market_type": "moneyline",
                "price": draw_price,
                "liquidity": 3000,
            },
        },
    }


def analysis_with_leans(leans: list[dict]) -> dict:
    return {
        "event": {"title": "France vs. Sweden", "home": "France", "away": "Sweden"},
        "leans": leans,
    }


class PrematchPipelineTests(unittest.TestCase):
    def test_cross_market_whale_mismatch_does_not_claim_smart_money(self) -> None:
        analysis = analysis_with_leans(
            [
                {
                    "outcome": "Yes",
                    "market_title": "France leading at halftime",
                    "smart_money_usd": 50_000,
                    "opp_smart_money_usd": 1_000,
                    "smart_count": 2,
                    "top_holders": [{"profile_class": "smart_money", "proxyWallet": "0xabc"}],
                }
            ]
        )
        evidence = pipeline.smart_money_evidence(
            analysis,
            "Yes",
            market_title="FRA",
            match_title="France vs. Sweden",
        )
        self.assertFalse(evidence["supported"])
        self.assertIsNone(evidence["score"])
        self.assertEqual(evidence["reason"], "side_not_found")

    def test_unknown_wallet_or_zero_smart_money_not_supported(self) -> None:
        zero = pipeline.smart_money_evidence(
            analysis_with_leans(
                [
                    {
                        "outcome": "Yes",
                        "market_title": "FRA",
                        "smart_money_usd": 0,
                        "opp_smart_money_usd": 0,
                        "smart_count": 0,
                        "top_holders": [{"profile_class": "unknown", "proxyWallet": "0x1"}],
                    }
                ]
            ),
            "Yes",
            market_title="FRA",
        )
        self.assertFalse(zero["supported"])
        self.assertEqual(zero["reason"], "smart_money_usd_zero")

        unknown = pipeline.smart_money_evidence(
            analysis_with_leans(
                [
                    {
                        "outcome": "Yes",
                        "market_title": "FRA",
                        "smart_money_usd": 10_000,
                        "opp_smart_money_usd": 1_000,
                        "smart_count": 1,
                        "top_holders": [{"profile_class": "unknown", "proxyWallet": "0x2"}],
                    }
                ]
            ),
            "Yes",
            market_title="FRA",
        )
        self.assertFalse(unknown["supported"])
        self.assertEqual(unknown["reason"], "wallet_profile_unknown")

    def test_missing_model_data_is_observe_only(self) -> None:
        scored = pipeline.score_match(
            "France vs. Sweden",
            snapshot(),
            policy(),
            analysis=analysis_with_leans([]),
            model_payload=None,
        )
        home = next(row for row in scored["scored"] if row["token_id"] == "tok-home")
        self.assertIsNone(home["fair_probability"])
        self.assertEqual(home["analysis_status"], "observe_model_missing")
        plan = pipeline.build_trade_plan(
            scored,
            match="France vs. Sweden",
            mode="confirm",
            budget_usdt=100,
            policy=policy(),
        )
        self.assertEqual(plan["orders"], [])
        self.assertTrue(any("独立模型数据缺失" in item["reason"] for item in plan["no_buy"]))

    def test_negative_edge_does_not_allocate_stake(self) -> None:
        scored = pipeline.score_match(
            "France vs. Sweden",
            snapshot(home_price=0.80),
            policy(),
            analysis=analysis_with_leans([]),
            model_payload=model_payload(),
        )
        home = next(row for row in scored["scored"] if row["token_id"] == "tok-home")
        self.assertIsNotNone(home["fair_probability"])
        self.assertIsNotNone(home["edge"])
        self.assertLessEqual(home["edge"], 0)
        plan = pipeline.build_trade_plan(
            scored,
            match="France vs. Sweden",
            mode="confirm",
            budget_usdt=100,
            policy=policy(),
        )
        self.assertEqual(plan["orders"], [])
        self.assertTrue(any("净 edge" in item["reason"] for item in plan["no_buy"]))

    def test_quarter_kelly_respects_signal_score_and_order_caps(self) -> None:
        scored = pipeline.score_match(
            "France vs. Sweden",
            snapshot(home_price=0.35),
            policy(),
            analysis=analysis_with_leans(
                [
                    {
                        "outcome": "Yes",
                        "market_title": "FRA",
                        "smart_money_usd": 80_000,
                        "opp_smart_money_usd": 5_000,
                        "smart_count": 3,
                        "top_holders": [{"profile_class": "smart_money", "proxyWallet": "0xsmart"}],
                    }
                ]
            ),
            model_payload=model_payload(),
        )
        home = next(row for row in scored["scored"] if row["token_id"] == "tok-home")
        self.assertGreater(home["edge"], 0)
        plan = pipeline.build_trade_plan(
            scored,
            match="France vs. Sweden",
            mode="confirm",
            budget_usdt=100,
            policy=policy(),
            max_order_usdt=20,
        )
        self.assertEqual(len(plan["orders"]), 1)
        order = plan["orders"][0]
        caps = order["stake_caps"]
        self.assertLessEqual(order["amount_usdt"], caps["single_order_cap_usdt"])
        self.assertLessEqual(order["amount_usdt"], caps["signal_score_cap_usdt"])
        self.assertLessEqual(order["amount_usdt"], caps["quarter_kelly_usdt"])

    def test_completeness_receipt_blocks_complete_claim_when_family_missing(self) -> None:
        partial = {
            "ts": 1,
            "source": "binance_snapshot",
            "outcomes": {
                "tok-home": snapshot()["outcomes"]["tok-home"],
            },
        }
        receipt = pipeline.build_completeness_receipt(
            "France vs. Sweden",
            partial,
            policy(),
        )
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["claim"], "partial_analysis_do_not_claim_complete")
        self.assertTrue(receipt["missing_reasons"])

    def test_legacy_clis_delegate_to_same_pipeline(self) -> None:
        self.assertIs(generate_trade_plan.build_trade_plan, pipeline.build_trade_plan)
        self.assertIs(generate_trade_plan.allocate, pipeline.allocate)
        self.assertIs(score_whale_signals.smart_money_side_score, pipeline.smart_money_side_score)
        self.assertEqual(
            score_whale_signals.main.__code__.co_names,
            ("score_cli_main",),
        )
        self.assertEqual(
            generate_trade_plan.main.__code__.co_names,
            ("generate_cli_main",),
        )

    def test_plan_records_ledger_with_provenance_fields(self) -> None:
        scored = pipeline.score_match(
            "France vs. Sweden",
            snapshot(home_price=0.35),
            policy(),
            analysis=analysis_with_leans(
                [
                    {
                        "outcome": "Yes",
                        "market_title": "FRA",
                        "smart_money_usd": 80_000,
                        "opp_smart_money_usd": 5_000,
                        "smart_count": 3,
                        "top_holders": [{"profile_class": "smart_money", "proxyWallet": "0xsmart"}],
                    }
                ]
            ),
            model_payload=model_payload(),
        )
        plan = pipeline.build_trade_plan(
            scored,
            match="France vs. Sweden",
            mode="confirm",
            budget_usdt=100,
            policy=policy(),
            generated_at=1_700_000_000_000,
            ttl_seconds=300,
        )
        self.assertIn("artifact_hash", plan)
        self.assertIn("strategy_instance_id", plan)
        self.assertIn("expires_at", plan)
        order = plan["orders"][0]
        identity = order["market_identity"]
        for key in (
            "venue",
            "event_id",
            "market_id",
            "token_id",
            "period",
            "settlement_scope",
            "semantic_market_type",
            "side",
        ):
            self.assertIn(key, identity)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            added = ledger.append_plan_predictions(plan, path)
            self.assertGreater(added, 0)
            record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["schema_version"], ledger.LEDGER_SCHEMA_VERSION)
            self.assertEqual(record["artifact_hash"], plan["artifact_hash"])
            self.assertIn(record["decision"], {"recommend", "observe"})


if __name__ == "__main__":
    unittest.main()
