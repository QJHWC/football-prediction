#!/usr/bin/env python3
"""Focused domain/ledger/execution-safety contract tests."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SCRIPTS))

from auto_trade_executor import MODE_RANK, no_upgrade_mode  # noqa: E402
from jc_football_ev.domain import (  # noqa: E402
    DomainValidationError,
    ExecutionResult,
    ExecutionState,
    Quote,
    Side,
    TradeIntent,
    Venue,
    derive_idempotency_key,
    market_ref_from_mapping,
    quote_checks,
)
from jc_football_ev.ledger import (  # noqa: E402
    ExecutionLedger,
    IdempotencyConflict,
    UnknownExecutionError,
)
from jc_football_ev.sell_plan import validate_rule_contract, validate_sell_plan_rules  # noqa: E402


def _binance_market(token: str = "bin-tok-1") -> dict:
    return {
        "venue": "binance",
        "binance_token_id": token,
        "event_id": "evt-1",
        "market_id": "mkt-1",
        "period": "FT",
        "settlement_scope": "match",
        "semantic_market_type": "moneyline",
        "market_side": "HOME Yes",
        "line": "0",
        "source_timestamp": int(time.time() * 1000),
    }


def _buy_intent(**overrides) -> TradeIntent:
    market = market_ref_from_mapping(_binance_market(), expected_venue=Venue.BINANCE)
    now = int(time.time() * 1000)
    payload = {
        "idempotency_key": "test:intent:1",
        "market": market,
        "side": Side.BUY,
        "strategy_instance_id": "strategy:test",
        "created_at": now,
        "expires_at": now + 60_000,
        "amount_usdt": 10.0,
        "price_cap": 0.55,
        "max_fee_bps": 250.0,
        "max_price_impact_bps": 200.0,
    }
    payload.update(overrides)
    return TradeIntent(**payload)


class DomainExecutionSafetyTests(unittest.TestCase):
    def test_polymarket_token_blocked_on_binance(self) -> None:
        with self.assertRaises(DomainValidationError):
            market_ref_from_mapping(
                {
                    "venue": "binance",
                    "token_id": "poly-clob-123",
                    "clob_token_id": "poly-clob-123",
                    "event_id": "e",
                    "market_id": "m",
                    "period": "FT",
                    "settlement_scope": "match",
                    "semantic_market_type": "moneyline",
                    "market_side": "Yes",
                    "line": "0",
                    "source_timestamp": 1,
                },
                expected_venue=Venue.BINANCE,
            )

    def test_ambiguous_token_without_venue_rejected(self) -> None:
        with self.assertRaises(DomainValidationError):
            market_ref_from_mapping({"token_id": "ambiguous-token"})

    def test_duplicate_intent_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = ExecutionLedger(Path(td) / "ledger.sqlite3")
            ledger.migrate()
            intent = _buy_intent()
            first = ledger.create_intent(intent)
            second = ledger.create_intent(intent)
            self.assertTrue(first.created)
            self.assertFalse(second.created)
            self.assertEqual(first.intent_id, second.intent_id)

    def test_idempotency_conflict_on_payload_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = ExecutionLedger(Path(td) / "ledger.sqlite3")
            ledger.migrate()
            ledger.create_intent(_buy_intent())
            with self.assertRaises(IdempotencyConflict):
                ledger.create_intent(_buy_intent(amount_usdt=11.0))

    def test_unknown_intent_blocks_resubmission(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = ExecutionLedger(Path(td) / "ledger.sqlite3")
            ledger.migrate()
            intent = _buy_intent(idempotency_key="test:unknown:1")
            receipt = ledger.create_intent(intent)
            ledger.record_quote(
                receipt.intent_id,
                Quote(
                    quote_id="q-1",
                    venue=Venue.BINANCE,
                    token_id=intent.market.token_id,
                    side=Side.BUY,
                    average_price=0.50,
                    amount_in=10.0,
                    amount_out=20.0,
                    min_receive=19.0,
                    fee_amount=0.1,
                    price_impact_bps=50.0,
                    expires_at=int(time.time() * 1000) + 30_000,
                    received_at=int(time.time() * 1000),
                    raw={"feeAmount": "100000000000000000"},
                ),
            )
            ledger.begin_submission(receipt.intent_id, "q-1")
            ledger.mark_unknown(receipt.intent_id, "timeout")
            with self.assertRaises(UnknownExecutionError):
                ledger.begin_submission(receipt.intent_id, "q-1")

    def test_execution_result_exit_codes(self) -> None:
        self.assertEqual(ExecutionResult(status="filled").exit_code, 0)
        self.assertEqual(ExecutionResult(status="blocked").exit_code, 20)
        self.assertEqual(ExecutionResult(status="quoted_only").exit_code, 21)
        self.assertEqual(ExecutionResult(status="quote_rejected").exit_code, 22)
        self.assertEqual(ExecutionResult(status="unknown").exit_code, 23)
        self.assertFalse(ExecutionResult(status="sell_failed", message="x").ok)

    def test_quote_price_cap_rejects_over_cap_buy(self) -> None:
        intent = _buy_intent(price_cap=0.40)
        quote = Quote(
            quote_id="q-cap",
            venue=Venue.BINANCE,
            token_id=intent.market.token_id,
            side=Side.BUY,
            average_price=0.45,
            amount_in=10.0,
            amount_out=20.0,
            min_receive=19.0,
            fee_amount=0.1,
            price_impact_bps=50.0,
            expires_at=int(time.time() * 1000) + 30_000,
            received_at=int(time.time() * 1000),
            raw={"feeAmount": "100000000000000000", "priceImpact": "0.5%"},
        )
        checks = quote_checks(intent, quote, now_ms=int(time.time() * 1000))
        cap = next(c for c in checks if c.check == "price_cap")
        self.assertFalse(cap.passed)

    def test_sell_plan_overlap_and_missing_token_rejected(self) -> None:
        future = int(time.time() * 1000) + 3600_000
        base = {
            "rule_id": "r1",
            "position_id": "pos-1",
            "strategy_instance_id": "sell:test",
            "expires_at": future,
            "approval_hash": "abc123",
            "max_executions": 1,
            "min_net_exit_price": 0.20,
            "token_ids": ["tok-a"],
        }
        _, errors = validate_sell_plan_rules(
            [
                base,
                {**base, "rule_id": "r2", "token_ids": ["tok-a"]},
            ],
            require_contract=True,
        )
        self.assertTrue(any("claimed by" in e for e in errors))

        fuzzy_only = [{**base, "token_ids": [], "managed_outcomes": ["1-1"]}]
        _, errors = validate_sell_plan_rules(fuzzy_only, require_contract=True)
        self.assertTrue(any("missing token_id" in e for e in errors))

    def test_sell_plan_expired_rule_rejected(self) -> None:
        past = int(time.time() * 1000) - 60_000
        rule = {
            "rule_id": "expired",
            "token_id": "tok-a",
            "position_id": "pos-1",
            "strategy_instance_id": "sell:test",
            "expires_at": past,
            "approval_hash": "abc",
            "max_executions": 1,
            "min_net_exit_price": 0.2,
        }
        errors = validate_rule_contract(rule)
        self.assertTrue(any("expired" in e for e in errors))

    def test_prematch_mode_cannot_upgrade_via_cli(self) -> None:
        self.assertEqual(no_upgrade_mode("auto_guarded", "monitor_only"), "monitor_only")
        self.assertEqual(no_upgrade_mode("paper", "monitor_only"), "paper")
        self.assertLessEqual(
            MODE_RANK[no_upgrade_mode("auto_guarded", "paper")],
            MODE_RANK["paper"],
        )

    def test_real_buy_gate_defaults_closed_without_flags(self) -> None:
        from binance_place_order import real_buy_gate  # noqa: E402

        policy = {"trade_mode": "auto_guarded", "executor": {"real_money_enabled": True}}
        env = {}
        ok, detail = real_buy_gate(policy, env, allow_real_buy=False)
        self.assertFalse(ok)
        self.assertIn("missing --allow-real-buy", detail)

    def test_legacy_jsonl_import_is_audit_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            jsonl = data_dir / "orders.jsonl"
            jsonl.write_text('{"token_id":"legacy","status":"placed"}\n', encoding="utf-8")
            ledger = ExecutionLedger.for_data_dir(data_dir)
            ledger.migrate()
            counts = ledger.import_legacy_jsonl(jsonl)
            self.assertEqual(counts["imported"], 1)
            self.assertEqual(ledger.open_positions(), [])
            self.assertEqual(ledger.risk_records(), [])

    def test_derive_idempotency_key_is_stable(self) -> None:
        payload = {"a": 1, "b": 2}
        self.assertEqual(
            derive_idempotency_key(payload, namespace="x"),
            derive_idempotency_key({"b": 2, "a": 1}, namespace="x"),
        )


class BinancePlaceOrderGateTests(unittest.TestCase):
    def test_process_order_blocked_without_real_gate(self) -> None:
        from binance_place_order import process_order  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            policy = {
                "trade_mode": "auto_guarded",
                "executor": {"real_money_enabled": True, "quote_max_age_seconds": 30},
                "quote_defaults": {"order_type": "MARKET", "default_slippage_bps": 200, "fee_rate_bps": 200},
                "auto_allowed": {"allowed_markets": ["moneyline"]},
                "auto_guard": {},
                "execution_constraints": {},
            }
            now = int(time.time() * 1000)
            order = {
                **_binance_market(),
                "match": "A vs B",
                "outcome": "A Yes",
                "market_type": "moneyline",
                "amount_usdt": 10,
                "price": 0.5,
                "price_cap": 0.55,
                "slippage_bps": 200,
                "grade": "A",
                "strategy_instance_id": "strategy:test",
                "idempotency_key": "prematch:test:1",
                "expires_at": now + 60_000,
                "source_timestamp": now,
            }
            fake_quote = {
                "quoteId": "quote-1",
                "side": "BUY",
                "averagePrice": "0.50",
                "amountIn": str(int(10 * 10**18)),
                "amountOut": str(int(20 * 10**18)),
                "minReceive": str(int(19 * 10**18)),
                "feeAmount": str(int(0.1 * 10**18)),
                "priceImpact": "0.5%",
                "expireAt": now + 30_000,
                "_receivedAt": now,
            }
            with mock.patch("binance_place_order.get_quote", return_value=fake_quote):
                with mock.patch("binance_place_order.run_pretrade_checks", return_value=[{"check": "ok", "passed": True}]):
                    with mock.patch("binance_place_order.all_passed", return_value=True):
                        result = process_order(
                            order,
                            "auto_guarded",
                            policy,
                            {},
                            data_dir,
                            assume_yes=True,
                            allow_real_buy=False,
                        )
            self.assertEqual(result.status, "quoted_only")
            self.assertEqual(result.exit_code, 21)


if __name__ == "__main__":
    unittest.main()
