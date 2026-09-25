#!/usr/bin/env python3
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import daily_prediction_push as prediction  # noqa: E402
import llm_summarize  # noqa: E402
import notification_outbox as outbox  # noqa: E402


def card_text(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


class DailyPredictionPushTests(unittest.TestCase):
    def test_shanghai_trade_day_crosses_utc_boundary(self) -> None:
        now = datetime(2026, 7, 10, 16, 30, tzinfo=timezone.utc)
        self.assertEqual(prediction.shanghai_day(now), date(2026, 7, 11))

    def test_exact_trade_day_artifact_wins_and_invalid_exact_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "daily_2026-07-09.json").write_text('{"date":"2026-07-09","results":[]}', encoding="utf-8")
            exact = root / "daily_2026-07-10.json"
            exact.write_text('{"date":"2026-07-10","results":[{"event":{"title":"A vs B"}}]}', encoding="utf-8")
            (root / "daily_2026-07-11.json").write_text('{"date":"2026-07-11","results":[]}', encoding="utf-8")

            selected = prediction.select_dated_artifact(root, "daily_", date(2026, 7, 10))
            self.assertEqual(selected.path, exact)

            exact.write_text("{broken", encoding="utf-8")
            fallback = prediction.select_dated_artifact(root, "daily_", date(2026, 7, 10))
            self.assertEqual(fallback.path, root / "daily_2026-07-09.json")

    def test_prematch_window_is_inclusive_45_to_90_minutes(self) -> None:
        now = datetime(2026, 7, 11, 10, 0, tzinfo=timezone.utc)

        def record(minutes: int) -> dict:
            return {
                "event": {
                    "title": f"A{minutes} vs B",
                    "start_time": (now + timedelta(minutes=minutes)).isoformat(),
                }
            }

        selected = prediction.prematch_records(
            [record(44), record(45), record(60), record(90), record(91)],
            now,
        )
        self.assertEqual(
            [row["event"]["title"] for row in selected],
            ["A45 vs B", "A60 vs B", "A90 vs B"],
        )

    def test_missing_data_card_is_observe_only_and_does_not_invent(self) -> None:
        payload = prediction.build_card(
            title="世界杯每日预测总览",
            trade_day=date(2026, 7, 11),
            now=datetime(2026, 7, 11, 12, 30, tzinfo=timezone.utc),
            summaries=[],
            event_id="daily-prediction:test",
            insufficient_reason="没有可核验 artifact",
        )
        text = card_text(payload)
        self.assertIn("数据不足/观望", text)
        self.assertIn("非自动下单", text)
        self.assertIn("未虚构概率、edge、钱包画像或市场报价", text)
        self.assertEqual(payload["card"]["header"]["template"], "orange")

    def test_unknown_wallet_is_never_claimed_as_smart_money(self) -> None:
        event = {
            "markets": [
                {
                    "question": "Will A win?",
                    "outcomes": [
                        {
                            "name": "Yes",
                            "top_holders": [
                                {
                                    "wallet": "0x1234567890abcdef",
                                    "profile_class": "unknown",
                                    "usd": 50_000,
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        summary = prediction.whale_summary(
            event,
            [
                {
                    "market_title": "A",
                    "outcome": "Yes",
                    "directional_usd": 50_000,
                    "opp_directional_usd": 10_000,
                    "smart_money_usd": 0,
                    "lean_score": 0.7,
                }
            ],
        )
        self.assertIn("unknown 钱包", summary)
        self.assertIn("不称聪明钱", summary)
        self.assertIn("未发现画像已确认的聪明钱", summary)
        self.assertNotIn("已验证聪明钱倾向", summary)

    def test_completeness_receipt_requires_every_expected_quote(self) -> None:
        outcomes: dict[str, dict] = {}
        for family, _, count in prediction.EXPECTED_FAMILIES:
            for index in range(count):
                token = f"{family}-{index}"
                outcomes[token] = {
                    "token_id": token,
                    "market_type": family,
                    "market_title": f"{family} {index}",
                    "outcome": "是",
                    "price": 0.5,
                    "liquidity": 1000,
                }
        complete = prediction.completeness_receipt({"outcomes": outcomes})
        self.assertTrue(complete["complete"])
        self.assertEqual(complete["priced_button_count"], complete["expected_button_count"])

        outcomes["moneyline-0"].pop("liquidity")
        partial = prediction.completeness_receipt({"outcomes": outcomes})
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["claim"], "部分分析，不得称完整分析")

    def test_old_and_new_plan_shapes_are_compatible(self) -> None:
        now = datetime(2026, 7, 11, tzinfo=timezone.utc)
        old = {
            "match": "France vs Sweden",
            "orders": [{"outcome": "Yes", "fair_probability": 0.6, "decision": "bet"}],
            "no_buy": [{"outcome": "No", "reason": "negative_edge"}],
        }
        new = {
            "schema_version": "jc-prematch-plan/v3",
            "matches": [
                {
                    "match": "France vs. Sweden",
                    "recommendations": [{"outcome": "Yes", "fair_probability": 0.61}],
                    "evaluations": [{"outcome": "No", "fair_probability": 0.39}],
                }
            ],
        }
        self.assertEqual(len(prediction.plan_view(old, "France vs. Sweden", now)["recommendations"]), 1)
        view = prediction.plan_view(new, "France vs Sweden", now)
        self.assertEqual(len(view["recommendations"]), 1)
        self.assertEqual(len(view["evaluations"]), 1)

    def test_daily_model_prefers_daily_override(self) -> None:
        self.assertEqual(
            llm_summarize.daily_model(
                {"BAILU_DAILY_MODEL": "bailu-turing", "BAILU_MODEL": "other-model"}
            ),
            "bailu-turing",
        )
        self.assertEqual(llm_summarize.daily_model({"BAILU_MODEL": "fallback-model"}), "fallback-model")

    def test_daily_llm_summary_rejects_invented_numbers(self) -> None:
        summaries = [
            {
                "title": "甲队 对阵 乙队",
                "model": "模型公允概率 60.0%；不确定度未量化。",
                "primary": "观望。",
                "receipt": "部分分析。",
            }
        ]
        with mock.patch.object(prediction, "call_daily_llm", return_value="模型给出 99% 必胜"):
            self.assertIsNone(prediction.daily_llm_summary(summaries, {}))

    def test_timer_contracts_use_shanghai_daily_and_fifteen_minute_refresh(self) -> None:
        systemd = ROOT / "deploy" / "systemd"
        daily = (systemd / "jc-prediction-daily@.timer").read_text(encoding="utf-8")
        refresh = (systemd / "jc-prediction-refresh@.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 20:30:00 Asia/Shanghai", daily)
        self.assertIn("OnCalendar=*:0/15", refresh)


class NotificationOutboxTests(unittest.TestCase):
    def test_persistent_dedupe_only_queues_changed_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "outbox.sqlite3"
            payload = {"msg_type": "interactive", "card": {"elements": []}}
            self.assertTrue(
                outbox.enqueue_if_changed(
                    db,
                    event_id="event-1",
                    event_type="prematch_refresh",
                    payload=payload,
                    dedupe_key="match-a",
                    artifact_hash="sha256:a",
                    now=1000,
                )
            )
            self.assertFalse(
                outbox.enqueue_if_changed(
                    db,
                    event_id="event-1",
                    event_type="prematch_refresh",
                    payload=payload,
                    dedupe_key="match-a",
                    artifact_hash="sha256:a",
                    now=1001,
                )
            )
            self.assertTrue(
                outbox.enqueue_if_changed(
                    db,
                    event_id="event-2",
                    event_type="prematch_refresh",
                    payload=payload,
                    dedupe_key="match-a",
                    artifact_hash="sha256:b",
                    now=1002,
                )
            )

    def test_feishu_business_error_is_retried_then_acked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "outbox.sqlite3"
            payload = {"msg_type": "interactive", "card": {"elements": []}}
            outbox.enqueue_if_changed(
                db,
                event_id="event-business-code",
                event_type="daily_prediction",
                payload=payload,
                now=1000,
            )

            def business_error(env: dict, body: dict, *, timeout: float) -> tuple[bool, str, str]:
                return False, "19001", "飞书业务错误 code=19001"

            failed = outbox.send_due(db, {}, now=1000, sender=business_error)
            self.assertEqual(failed["retried"], 1)
            with sqlite3.connect(db) as connection:
                status, attempts, next_attempt = connection.execute(
                    "SELECT status, attempts, next_attempt_at FROM notification_outbox"
                ).fetchone()
            self.assertEqual(status, "pending")
            self.assertEqual(attempts, 1)
            self.assertEqual(next_attempt, 1015)

            def success(env: dict, body: dict, *, timeout: float) -> tuple[bool, str, str]:
                return True, "0", "成功"

            sent = outbox.send_due(db, {}, now=1015, sender=success)
            self.assertEqual(sent["acked"], 1)
            with sqlite3.connect(db) as connection:
                status, business_code = connection.execute(
                    "SELECT status, business_code FROM notification_outbox"
                ).fetchone()
            self.assertEqual(status, "acked")
            self.assertEqual(business_code, "0")

    def test_feishu_http_success_with_nonzero_business_code_is_failure(self) -> None:
        class Response:
            status = 200

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"code":19001,"msg":"rejected"}'

        def opener(request: object, *, timeout: float) -> Response:
            return Response()

        ok, code, detail = outbox.send_feishu(
            {"FEISHU_WEBHOOK": "https://example.invalid/webhook"},
            {"msg_type": "interactive", "card": {"elements": []}},
            opener=opener,
            now=1000,
        )
        self.assertFalse(ok)
        self.assertEqual(code, "19001")
        self.assertIn("业务错误", detail)

    def test_producer_and_units_never_reference_execution_components(self) -> None:
        forbidden = (
            "binance_place_order",
            "auto_trade_executor",
            "auto_sell_manager",
        )
        paths = [
            ROOT / "scripts" / "daily_prediction_push.py",
            ROOT / "scripts" / "notification_outbox.py",
            *sorted((ROOT / "deploy" / "systemd").glob("*.service")),
            *sorted((ROOT / "deploy" / "systemd").glob("*.timer")),
        ]
        text = "\n".join(path.read_text(encoding="utf-8") for path in paths)
        for name in forbidden:
            self.assertNotIn(name, text)
        self.assertNotIn("--allow-real-", text)

    def test_env_example_has_empty_key_and_daily_model_only(self) -> None:
        text = (ROOT / "templates" / ".env.example").read_text(encoding="utf-8")
        self.assertIn("BAILU_API_KEY=\n", text)
        self.assertIn("BAILU_DAILY_MODEL=bailu-turing", text)
        self.assertNotRegex(text, r"BAILU_API_KEY=.+")


if __name__ == "__main__":
    unittest.main()
