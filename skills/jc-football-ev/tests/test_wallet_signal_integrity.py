#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "wallet_signal_integrity"
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_match_whales as analysis  # noqa: E402
import fetch_wallet_winrate  # noqa: E402
import monitor_whale_flows as monitor  # noqa: E402
import profile_wallets  # noqa: E402
from wallet_signal_integrity import (  # noqa: E402
    build_wallet_registry,
    classify_event_wallet_roles,
    diff_top_holder_snapshots,
    normalize_order_filled,
    summarize_settled_soccer_history,
)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class WalletSignalIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor_fixture = fixture("monitor_cases.json")
        self.rules = {
            "whale_trade_flow_usd": 30_000,
            "whale_position_delta_usd": 30_000,
            "valuation_change_log_usd": 1,
            "same_side_whale_count": 2,
        }
        self.tokens = monitor.match_tokens("France Sweden")

    def _snapshot(
        self,
        positions: object,
        activities: object,
        now_ms: int,
    ) -> dict:
        return monitor.build_snapshot(
            self.monitor_fixture["watchlist"],
            self.tokens,
            "France Sweden",
            lambda _wallet: positions,
            activity_fetch_fn=lambda _wallet: activities,
            now_ms=now_ms,
        )

    def test_unchanged_valuation_with_official_trade_is_directional_flow(self) -> None:
        position = self.monitor_fixture["position_before"]
        previous = self._snapshot([position], [], 1_000)
        current = self._snapshot(
            [position],
            [self.monitor_fixture["official_trade_same_valuation"]],
            2_000,
        )

        events = monitor.diff_and_flag(previous, current, self.rules)
        flows = [event for event in events if event["event_type"] == "verified_trade_flow"]
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0]["side"], "BUY")
        self.assertEqual(flows[0]["flow_usd"], 35_000)
        self.assertTrue(flows[0]["directional"])
        self.assertEqual(flows[0]["verifications"], ["official_data_api_trade"])
        self.assertFalse(any(event["event_type"] == "valuation_change" for event in events))

    def test_price_change_without_trade_is_never_buy_or_sell(self) -> None:
        previous = self._snapshot([self.monitor_fixture["position_before"]], [], 1_000)
        current = self._snapshot([self.monitor_fixture["position_price_changed"]], [], 2_000)

        events = monitor.diff_and_flag(previous, current, self.rules)
        valuations = [event for event in events if event["event_type"] == "valuation_change"]
        self.assertEqual(len(valuations), 1)
        self.assertEqual(valuations[0]["valuation_delta_usd"], 10_000)
        self.assertFalse(valuations[0]["directional"])
        self.assertIsNone(valuations[0]["flow_source"])
        self.assertEqual(monitor.select_push_events(events, self.rules), [])

    def test_complete_exit_is_observed_but_sell_is_not_inferred(self) -> None:
        previous = self._snapshot([self.monitor_fixture["position_before"]], [], 1_000)
        current = self._snapshot([], [], 2_000)

        events = monitor.diff_and_flag(previous, current, self.rules)
        exits = [event for event in events if event["event_type"] == "position_exit_observed"]
        self.assertEqual(len(exits), 1)
        self.assertFalse(exits[0]["directional"])
        self.assertNotIn("side", exits[0])
        self.assertEqual(monitor.select_push_events(events, self.rules), [])

    def test_api_missing_preserves_unknown_state_and_does_not_emit_exit(self) -> None:
        previous = self._snapshot([self.monitor_fixture["position_before"]], [], 1_000)
        current = self._snapshot(
            {"status": "unavailable", "reason": "fixture timeout", "positions": []},
            [],
            2_000,
        )

        events = monitor.diff_and_flag(previous, current, self.rules)
        self.assertTrue(any(event["event_type"] == "positions_data_unavailable" for event in events))
        self.assertFalse(any(event["event_type"] == "position_exit_observed" for event in events))
        self.assertFalse(any(event.get("directional") for event in events))

    def test_order_filled_direction_requires_verifiable_log_fields(self) -> None:
        wallet = self.monitor_fixture["watchlist"][0]["wallet"]
        valid = normalize_order_filled(self.monitor_fixture["valid_order_filled"], wallet)
        self.assertIsNotNone(valid)
        assert valid is not None
        self.assertEqual(valid["side"], "BUY")
        self.assertEqual(valid["usd"], 25.0)
        self.assertEqual(valid["price"], 0.5)

        invalid = dict(self.monitor_fixture["valid_order_filled"])
        invalid.pop("blockNumber")
        self.assertIsNone(normalize_order_filled(invalid, wallet))

    def test_top_n_dropout_and_api_missing_are_not_sales(self) -> None:
        cases = fixture("holder_snapshot_cases.json")
        changed = diff_top_holder_snapshots(cases["previous"], cases["top_n_changed"])
        dropout = next(event for event in changed if event["event_type"] == "top_n_dropout")
        self.assertFalse(dropout["directional"])
        self.assertIn("not_a_verified_sell", dropout["reason"])

        missing = diff_top_holder_snapshots(cases["previous"], cases["api_missing"])
        self.assertEqual([event["event_type"] for event in missing], ["holder_data_unavailable"])
        self.assertFalse(missing[0]["directional"])

    def test_fixed_and_dynamic_wallet_sources_merge_with_provenance(self) -> None:
        event = fixture("cross_condition_roles.json")["event"]
        fixed = [
            {
                "wallet": "0xunknown",
                "label": "fixed-label",
                "type": "directional_whale",
                "is_followable": "true",
                "weight": "0.7",
            }
        ]
        registry = {row["wallet"]: row for row in build_wallet_registry(fixed, event)}

        self.assertEqual(
            set(registry["0xunknown"]["discovery_sources"]),
            {"dynamic_top_holder", "fixed_watchlist"},
        )
        self.assertTrue(registry["0xunknown"]["is_followable"])
        self.assertFalse(registry["0xhedge"]["is_followable"])
        self.assertEqual(registry["0xhedge"]["discovery_sources"], ["dynamic_top_holder"])

    def test_settled_soccer_history_is_deduplicated_by_event(self) -> None:
        data = fixture("settled_soccer_history.json")
        summary = summarize_settled_soccer_history(data["rows"], min_sample=3)
        for key, expected in data["expected"].items():
            self.assertEqual(summary[key], expected)
        self.assertFalse(summary["historical_sample_sufficient"])
        self.assertEqual(len(summary["settled_soccer_events"]), 2)

        compatibility = fetch_wallet_winrate.summarize_wallet(
            data["wallet"],
            data["rows"],
            soccer_only=False,
            min_sample=3,
            history_complete=True,
        )
        self.assertEqual(compatibility["settled"], 2)
        self.assertEqual(compatibility["capability_scope"], "settled_soccer_events_only")
        self.assertFalse(compatibility["trustworthy"])

    def test_current_position_cash_pnl_cannot_create_smart_money(self) -> None:
        data = fixture("settled_soccer_history.json")
        history = summarize_settled_soccer_history(data["rows"], min_sample=20)
        profile = {
            **history,
            "value_usd": 100_000,
            "total_value_from_positions": 100_000,
            "world_cup_value_usd": 80_000,
            "position_count": 5,
            "distinct_event_count": 5,
            "by_condition": {},
            "safety_position_count": 0,
            "abnormal_position_count": 0,
            "current_open_cash_pnl_usd": 9_999_999,
        }
        policy = {
            "holder_analysis": {
                "bot_market_count": 80,
                "smart_money_min_soccer_events": 20,
                "smart_money_min_historical_soccer_pnl_usd": 5_000,
                "smart_money_min_soccer_roi": 0.02,
                "smart_money_min_soccer_wilson_lb": 0.5,
                "smart_money_max_entry_price": 0.9,
                "smart_money_min_value_usd": 30_000,
                "smart_money_max_market_count": 60,
                "worldcup_focus_min_ratio": 0.2,
                "hedger_min_both_sides_usd": 1_000,
            }
        }
        wallet_class, _weight, notes = profile_wallets.classify(profile, policy)
        self.assertEqual(wallet_class, "directional_whale")
        self.assertNotEqual(wallet_class, "smart_money")
        self.assertTrue(any("样本不足" in note or "足球历史" in note for note in notes))

    def test_cross_condition_roles_exclude_hedge_mm_arbitrage_bot_and_safety(self) -> None:
        data = fixture("cross_condition_roles.json")
        roles = classify_event_wallet_roles(data["event"], data["profile_classes"])
        for wallet, expected in data["expected_roles"].items():
            self.assertEqual(roles[wallet]["portfolio_role"], expected)
        self.assertTrue(roles["0xarb"]["arbitrage_verification"]["verified"])
        for wallet in ("0xhedge", "0xmm", "0xarb", "0xbot", "0xsafety"):
            self.assertFalse(roles[wallet]["directional_eligible"])

    def test_bot_mm_and_unknown_never_receive_winrate_amplification(self) -> None:
        winrates = {
            wallet: {
                "trustworthy": True,
                "soccer_settled_event_count": 100,
                "soccer_win_rate_wilson_lb": 0.8,
                "winrate_multiplier_design": 1.2,
            }
            for wallet in ("0xbot", "0xmm", "0xunknown")
        }
        for wallet, profile_class, role in (
            ("0xbot", "hft_bot", "hft_bot"),
            ("0xmm", "market_maker", "market_maker"),
            ("0xunknown", "unknown", "directional"),
        ):
            holder = {"wallet": wallet}
            multiplier = analysis._winrate_mult_for(  # noqa: SLF001
                holder,
                winrates,
                profile_class=profile_class,
                portfolio_role=role,
            )
            self.assertEqual(multiplier, 1.0)
            self.assertFalse(holder["winrate_applied"])

    def test_wallet_score_is_auxiliary_no_bet_and_market_fields_do_not_vote(self) -> None:
        data = fixture("cross_condition_roles.json")
        event = analysis.analyze_event(copy.deepcopy(data["event"]), profiles=None, policy={})
        leans = analysis.rank_market_outcomes(event, use_weighted=True)
        self.assertTrue(leans)
        for lean in leans:
            self.assertEqual(lean["score_label"], "资金观察分")
            self.assertEqual(lean["recommended_action"], "NO_BET")
            self.assertFalse(lean["affects_fair_probability"])
            self.assertEqual(lean["fair_probability_adjustment"], 0.0)
            self.assertEqual(lean["market_context"]["independent_vote_weight"], 0.0)
            self.assertEqual(lean["lean_score"], lean["wallet_observation_score"])
            self.assertEqual(lean["smart_money_usd"], 0.0)
            self.assertEqual(lean["weighted_directional_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
