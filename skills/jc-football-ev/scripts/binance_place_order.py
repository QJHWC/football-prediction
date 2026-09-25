#!/usr/bin/env python3
"""Phase 4-6: execute a trade plan with mode-aware safety.

Modes (from plan / --mode / policy):
  monitor_only  - print only, never quote/order
  paper         - simulate fills, write paper log, no real API
  confirm       - quote -> show -> human yes/no -> place-order -> sync -> log
  auto_restricted - allow SELL/de-risk only; BUY is quoted/blocked
  auto_guarded  - quote -> guard -> auto place (whitelist + small only)

Every real order runs auto_trade_guard.run_pretrade_checks first and verifies
the quote is fresh. Secrets are never logged; only quoteId/orderId are stored.

新增能力（向后兼容，现有 BUY 流程行为不变）：
  - SELL/平仓：--sell-token-id + --sell-shares 走 get-quote(SELL) → guard →
    place-order（用 SELL 报价的 quoteId；place-order-bundle 本身无 side 字段）。
    默认仅到“只读报价”，必须显式 --allow-real-sell 才会真实卖出（多重安全闸门）。
  - 止盈纯函数 compute_take_profit_actions(position, ladder)：纯计算“该卖多少份额”。
  - 撤单：--cancel-order-id（封装 binance_common.cancel_order，默认 dry-run 预览，
    必须显式 --allow-real-cancel 才真实撤单）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from binance_common import (
    PLACE_ORDER_PATH,
    BinanceError,
    cancel_order,
    load_env,
    load_policy,
    sas_headers,
    signed_request,
    skill_root,
    wei_to_usdt,
)
from binance_get_quote import get_quote
from auto_trade_guard import all_passed, check_quote_fresh, print_checks, run_pretrade_checks
from notify import notify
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
    LedgerError,
    StateTransitionError,
    UnknownExecutionError,
)

ORDER_LOG_REL = "order_logs/orders.jsonl"
RESULT_PREFIX = "EXECUTION_RESULT="


def env_flag(env: dict[str, str], name: str) -> bool:
    value = os.environ.get(name, env.get(name, ""))
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def real_buy_gate(policy: dict[str, Any], env: dict[str, str], allow_real_buy: bool) -> tuple[bool, str]:
    """All non-interactive real BUY paths must pass this central gate."""
    missing: list[str] = []
    if not allow_real_buy:
        missing.append("missing --allow-real-buy")
    if policy.get("trade_mode") == "auto_restricted":
        missing.append("policy trade_mode is auto_restricted (BUY disabled)")
    if policy.get("trade_mode") != "auto_guarded":
        missing.append("policy trade_mode is not auto_guarded")
    if not bool(policy.get("executor", {}).get("real_money_enabled", False)):
        missing.append("policy executor.real_money_enabled is not true")
    if not env_flag(env, "AUTO_TRADE_ALLOW_REAL"):
        missing.append("AUTO_TRADE_ALLOW_REAL is not 1")
    return (not missing, "; ".join(missing) if missing else "real BUY gate open")


def reverse_buy_gate(policy: dict[str, Any], env: dict[str, str], allow_real_reverse_buy: bool, order: dict[str, Any]) -> tuple[bool, str]:
    """Narrow gate for post-sell reverse buys.

    This is intentionally separate from AUTO_TRADE_ALLOW_REAL so disabling the
    initial auto executor still leaves a small, profit-funded reverse BUY path
    available after a successful sell-plan exit.
    """
    pos = policy.get("position_management", {})
    missing: list[str] = []
    amount = parse_float(order.get("amount_usdt"))
    max_amount = parse_float(pos.get("reverse_buy_max_usdt"), 20.0)
    if not allow_real_reverse_buy:
        missing.append("missing --allow-real-reverse-buy")
    if policy.get("trade_mode") != "auto_guarded":
        missing.append("policy trade_mode is not auto_guarded")
    if not bool(policy.get("executor", {}).get("real_money_enabled", False)):
        missing.append("policy executor.real_money_enabled is not true")
    if not bool(pos.get("auto_reverse_buy_after_sell", False)):
        missing.append("position_management.auto_reverse_buy_after_sell is not true")
    if not env_flag(env, "AUTO_REVERSE_BUY_ALLOW_REAL"):
        missing.append("AUTO_REVERSE_BUY_ALLOW_REAL is not 1")
    if str(order.get("source") or "") != "reverse_after_sell":
        missing.append("order.source is not reverse_after_sell")
    if amount <= 0:
        missing.append("reverse amount <= 0")
    if max_amount > 0 and amount > max_amount:
        missing.append(f"reverse amount {amount}U > max {max_amount}U")
    if not order.get("trigger_sell_token_id"):
        missing.append("missing trigger_sell_token_id")
    return (not missing, "; ".join(missing) if missing else "reverse BUY gate open")


def real_sell_gate(
    policy: dict[str, Any],
    env: dict[str, str],
    allow_real_sell: bool,
    intent: dict[str, Any],
) -> tuple[bool, str]:
    """SELL has the same independent policy/env/CLI/approval gates as BUY."""
    pos = policy.get("position_management", {})
    missing: list[str] = []
    if not allow_real_sell:
        missing.append("missing --allow-real-sell")
    if policy.get("trade_mode") not in {"auto_restricted", "auto_guarded"}:
        missing.append("policy trade_mode is neither auto_restricted nor auto_guarded")
    if not bool(policy.get("executor", {}).get("real_money_enabled", False)):
        missing.append("policy executor.real_money_enabled is not true")
    if not bool(pos.get("real_sell_enabled", False)):
        missing.append("position_management.real_sell_enabled is not true")
    if not env_flag(env, "AUTO_SELL_ALLOW_REAL"):
        missing.append("AUTO_SELL_ALLOW_REAL is not 1")
    for field_name in (
        "position_id",
        "strategy_instance_id",
        "approval_hash",
        "sell_plan_rule_id",
        "expires_at",
        "min_net_exit_price",
    ):
        if intent.get(field_name) in (None, ""):
            missing.append(f"missing {field_name}")
    return (not missing, "; ".join(missing) if missing else "real SELL gate open")


def emit_result(result: ExecutionResult) -> None:
    print(RESULT_PREFIX + json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True))


def _execution_constraints(policy: dict[str, Any]) -> dict[str, Any]:
    return policy.get("execution_constraints", {}) or {}


def _build_trade_intent(
    payload: dict[str, Any],
    side: Side,
    policy: dict[str, Any],
) -> TradeIntent:
    market = market_ref_from_mapping(
        payload,
        expected_venue=Venue.BINANCE,
        allow_legacy_binance_token=True,
    )
    constraints = _execution_constraints(policy)
    source_ts = payload.get("source_timestamp") or payload.get("generated_at") or payload.get("ts")
    expires_at = payload.get("expires_at") or payload.get("intent_expires_at")
    if expires_at in (None, ""):
        raise DomainValidationError("missing expires_at for executable intent")
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if not idempotency_key:
        raise DomainValidationError("missing idempotency_key")
    metadata = {
        "match": payload.get("match"),
        "outcome": payload.get("outcome"),
        "market_type": payload.get("market_type"),
        "market_title": payload.get("market_title"),
        "sell_plan_rule_id": payload.get("sell_plan_rule_id"),
        "sell_plan_stage": payload.get("sell_plan_stage"),
        "min_net_exit_price": payload.get("min_net_exit_price"),
        "max_executions": payload.get("max_executions"),
        "sold_cost_basis_usdt": payload.get("sold_cost_basis_usdt"),
        "config_hash": payload.get("config_hash"),
        "strategy_version": payload.get("strategy_version"),
        "reason": payload.get("reason") or payload.get("strategy_script"),
        "signal_sources": payload.get("signal_sources"),
    }
    return TradeIntent(
        idempotency_key=idempotency_key,
        market=market,
        side=side,
        strategy_instance_id=payload.get("strategy_instance_id"),
        created_at=source_ts,
        expires_at=expires_at,
        amount_usdt=payload.get("amount_usdt") if side is Side.BUY else None,
        shares=payload.get("shares") if side is Side.SELL else None,
        price_cap=payload.get("price_cap") if side is Side.BUY else None,
        min_receive=(
            payload.get("min_receive_shares")
            if side is Side.BUY
            else payload.get("min_receive_usdt")
        ),
        max_fee_bps=float(
            payload.get("max_fee_bps")
            or constraints.get("max_fee_bps")
            or policy.get("quote_defaults", {}).get("fee_rate_bps", 200)
        ),
        max_price_impact_bps=float(
            payload.get("max_price_impact_bps")
            or constraints.get("max_price_impact_bps")
            or 200
        ),
        position_id=payload.get("position_id"),
        approval_hash=payload.get("approval_hash"),
        metadata=metadata,
    )


def _is_uncertain_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    markers = (
        "request failed",
        "timed out",
        "timeout",
        "connection",
        "reset by peer",
        "remote end closed",
        "http 500",
        "http 502",
        "http 503",
        "http 504",
    )
    return any(marker in text for marker in markers)


def _duplicate_result(receipt_state: str, intent: TradeIntent, persisted_intent_id: str) -> ExecutionResult:
    if receipt_state == ExecutionState.UNKNOWN.value:
        return ExecutionResult(
            status="unknown",
            message="existing intent is UNKNOWN; query/reconcile exchange before retry",
            intent_id=persisted_intent_id,
            idempotency_key=intent.idempotency_key,
            ledger_state=receipt_state,
            retry_allowed=False,
        )
    return ExecutionResult(
        status="blocked",
        message=f"duplicate intent already persisted in state={receipt_state}",
        intent_id=persisted_intent_id,
        idempotency_key=intent.idempotency_key,
        ledger_state=receipt_state,
        retry_allowed=False,
    )


def append_log(data_dir: Path, record: dict[str, Any]) -> None:
    path = data_dir / ORDER_LOG_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_learning_event(data_dir: Path, record: dict[str, Any]) -> None:
    """Append a compact trade-review seed for later replay and rule promotion."""
    path = data_dir / "trade_learning" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": int(time.time() * 1000),
        "review_status": "pending",
        "post_trade_high_price": None,
        "post_trade_low_price": None,
        "sold_too_early": None,
        "wrong_market": None,
    }
    payload.update(record)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


def normalize_anchor(value: Any) -> str:
    return str(value or "").strip().lower()


def duplicate_order_anchors(orders: list[dict[str, Any]]) -> list[str]:
    seen: set[tuple[str, str]] = set()
    dup: list[str] = []
    for order in orders:
        key = (normalize_anchor(order.get("match")), normalize_anchor(order.get("outcome")))
        if key in seen:
            dup.append(f"{order.get('match')} / {order.get('outcome')}")
        seen.add(key)
    return dup


def duplicate_moneyline_yes_matches(orders: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    dup: list[str] = []
    for order in orders:
        if str(order.get("market_type", "")).strip().lower() != "moneyline":
            continue
        outcome = str(order.get("outcome", "")).strip().lower()
        if outcome != "yes" and not outcome.endswith(" yes"):
            continue
        match = normalize_anchor(order.get("match"))
        if match in seen:
            dup.append(str(order.get("match", "")))
        seen.add(match)
    return dup


def place_order(env: dict[str, str], quote_id: str, policy: dict[str, Any], order_type: str, slippage_bps: int, price_limit: str | None, side: str = "BUY") -> dict[str, Any]:
    # 注意：官方 place-order-bundle 参数表【没有 side 字段】，买/卖方向完全由 quoteId
    # 决定（get-quote 时已带 side）。因此 SELL 与 BUY 的下单参数结构完全一致，本函数
    # 对两者通用；side 仅用于本地日志/可读性，绝不发送给 API。
    qd = policy.get("quote_defaults", {})
    params: dict[str, Any] = {
        "walletAddress": env.get("BINANCE_PREDICTION_WALLET_ADDRESS", ""),
        "walletId": env.get("BINANCE_PREDICTION_WALLET_ID", ""),
        "quoteId": quote_id,
        "timeInForce": "FOK" if order_type == "MARKET" else "GTC",
        "accountType": env.get("BINANCE_ACCOUNT_TYPE", qd.get("account_type", "FUNDING")),
        "orderType": order_type,
        "slippageBps": slippage_bps,
        "fundingSource": env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC")),
    }
    if order_type == "LIMIT":
        params["priceLimit"] = price_limit
    if not params["walletId"]:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ID (.env not configured)")
    return signed_request("POST", PLACE_ORDER_PATH, params, env, extra_headers=sas_headers(env))


def compute_take_profit_actions(position: dict[str, Any], ladder: dict[str, Any]) -> dict[str, Any]:
    """纯函数：根据持仓与止盈阶梯，算出“现在应卖出多少份额”。无副作用、不联网、不下单。

    position（字段兼容 position/list 返回，均为人类可读小数，可为 str 或数值）：
      avgPrice        入场均价(0-1)
      currentPrice    现价(0-1)
      shares          当前剩余份额
      original_shares 可选，建仓时总份额（缺省＝shares）
      sold_pct        可选，此前已止盈卖出比例(%)（缺省 0）
    ladder（取自 templates/live_trade_policy.yaml 的 take_profit_ladder）：
      tp1_mult / tp1_sell_pct   入场价×倍数触发，卖“原仓”百分比
      tp2_mult / tp2_sell_pct
      tp3_price_gte / tp3_sell_pct  现价≥阈值触发（通常全清）
      （兼容旧键 tier1_trigger_multiple / tier1_sell_pct 等）

    返回 dict：gain_multiple / triggered_tier / target_cum_sell_pct / already_sold_pct /
    sell_pct_now / sell_shares / remaining_shares_after / reason。其中 sell_shares 可直接
    作为“卖出意图”的份额喂给 get-quote(SELL)。
    """

    def _f(v: Any, default: float = 0.0) -> float:
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    avg = _f(position.get("avgPrice"))
    cur = _f(position.get("currentPrice"))
    shares = _f(position.get("shares"))
    original = _f(position.get("original_shares")) or shares
    already_sold_pct = _f(position.get("sold_pct"))

    t1m = ladder.get("tp1_mult", ladder.get("tier1_trigger_multiple"))
    t1p = _f(ladder.get("tp1_sell_pct", ladder.get("tier1_sell_pct")))
    t2m = ladder.get("tp2_mult", ladder.get("tier2_trigger_multiple"))
    t2p = _f(ladder.get("tp2_sell_pct", ladder.get("tier2_sell_pct")))
    t3price = ladder.get("tp3_price_gte", ladder.get("tier3_trigger_price_gte"))
    t3p = _f(ladder.get("tp3_sell_pct", ladder.get("tier3_sell_pct")), 100.0)

    result: dict[str, Any] = {
        "avg_price": avg,
        "current_price": cur,
        "shares": shares,
        "original_shares": original,
        "gain_multiple": round(cur / avg, 4) if avg > 0 else None,
        "already_sold_pct": already_sold_pct,
        "triggered_tier": None,
        "target_cum_sell_pct": 0.0,
        "sell_pct_now": 0.0,
        "sell_shares": 0.0,
        "remaining_shares_after": shares,
        "reason": "",
    }

    if avg <= 0 or shares <= 0:
        result["reason"] = "无有效持仓或入场价（不卖出）"
        return result

    gain = cur / avg

    # 阶梯累进：命中更高档位时目标是“累计应卖比例”。tier3（临结算价）优先级最高＝全清。
    if t3price is not None and cur >= _f(t3price):
        target_cum, tier = t3p, "tier3"
        reason = f"现价 {cur} ≥ {t3price}，触发全清（{t3p:.0f}%）"
    elif t2m is not None and gain >= _f(t2m):
        target_cum, tier = t1p + t2p, "tier2"
        reason = f"涨幅 ×{gain:.2f} ≥ ×{_f(t2m):.2f}，累计止盈至 {target_cum:.0f}%"
    elif t1m is not None and gain >= _f(t1m):
        target_cum, tier = t1p, "tier1"
        reason = f"涨幅 ×{gain:.2f} ≥ ×{_f(t1m):.2f}，止盈 {target_cum:.0f}%"
    else:
        result["reason"] = f"涨幅 ×{gain:.2f} 未达首档止盈，暂不卖出"
        return result

    target_cum = min(100.0, target_cum)
    sell_pct_now = max(0.0, target_cum - already_sold_pct)
    sell_shares = original * sell_pct_now / 100.0
    if tier == "tier3":
        sell_shares = shares  # 全清＝卖光当前剩余，避免历史/精度误差留尾
    sell_shares = round(min(sell_shares, shares), 6)

    result.update(
        {
            "triggered_tier": tier,
            "target_cum_sell_pct": round(target_cum, 4),
            "sell_pct_now": round(sell_pct_now, 4),
            "sell_shares": sell_shares,
            "remaining_shares_after": round(max(0.0, shares - sell_shares), 6),
            "reason": reason,
        }
    )
    return result


def confirm_sell_prompt(intent: dict[str, Any], quote: dict[str, Any]) -> bool:
    print("\n准备卖出（平仓/止盈）：")
    print(f"比赛：{intent.get('match', '')}")
    print(f"选项：{intent.get('outcome', '')}")
    print(f"卖出份额：{intent.get('shares')} shares")
    print(f"SELL 报价均价：{quote.get('averagePrice', quote.get('lastPrice'))}")
    print(f"预计得到：约 {wei_to_usdt(quote.get('amountOut')):.4f}U（最少 {wei_to_usdt(quote.get('minReceive')):.4f}U）")
    answer = input("是否执行真实卖出？yes/no: ").strip().lower()
    return answer in {"yes", "y"}


def _legacy_process_sell(
    intent: dict[str, Any],
    mode: str,
    policy: dict[str, Any],
    env: dict[str, str],
    data_dir: Path,
    *,
    assume_yes: bool = False,
    allow_real_sell: bool = False,
) -> str:
    """卖出意图执行链：get-quote(SELL) → guard → place-order（用 SELL 报价的 quoteId）。

    多重安全闸门（本能力默认绝不真实卖出）：
      - monitor_only：只打印意图，不报价、不下单。
      - paper：写纸面卖出日志，不调任何 API。
      - confirm/auto_guarded：取 SELL【只读】报价并做新鲜度校验后停下；
        只有再显式 allow_real_sell=True 才会进入真实 place-order，否则到“只读报价”为止。
    """
    qd = policy.get("quote_defaults", {})
    order_type = qd.get("order_type", "MARKET")
    slippage = int(intent.get("slippage_bps", qd.get("default_slippage_bps", 200)))
    token_id = str(intent["token_id"])
    shares = float(intent["shares"])
    outcome = intent.get("outcome", "")
    match = intent.get("match", "")

    print(f"\n[卖出意图] {match} {outcome} 卖 {shares} 份（token {token_id[:12]}…）模式={mode}")

    if mode == "monitor_only":
        print("  -> monitor_only：仅输出卖出意图，不报价、不下单。")
        return "monitor_only"

    if mode == "paper":
        record = {
            "ts": int(time.time() * 1000),
            "match": match,
            "token_id": token_id,
            "outcome": outcome,
            "side": "SELL",
            "shares": shares,
            "status": "paper_sell",
            "mode": mode,
        }
        append_log(data_dir, record)
        append_learning_event(
            data_dir,
            {
                "event": "paper_sell",
                "match": match,
                "token_id": token_id,
                "outcome": outcome,
                "side": "SELL",
                "shares": shares,
                "mode": mode,
                "sell_reason": intent.get("reason"),
                "signal_sources": intent.get("signal_sources"),
            },
        )
        print("  -> 纸面卖出已记录（未调用任何 API）。")
        return "paper"

    try:
        quote = get_quote(
            env,
            token_id,
            "SELL",
            shares,
            order_type,
            slippage,
            str(qd.get("chain_id", "56")),
            int(qd.get("fee_rate_bps", 200)),
            str(env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC"))),
            None,
        )
    except BinanceError as exc:
        print(f"  -> SELL 报价失败: {exc}")
        return "quote_failed"

    max_age = policy.get("executor", {}).get("quote_max_age_seconds")
    if max_age is None:
        max_age = policy.get("execution_constraints", {}).get("quote_max_age_seconds")
    fresh = check_quote_fresh(quote, float(max_age) if max_age is not None else None)
    print(f"  [{'通过' if fresh['passed'] else '拦截'}] {fresh['check']}: {fresh['detail']}")
    print(
        f"  SELL 报价：均价 {quote.get('averagePrice')}，预计得 {wei_to_usdt(quote.get('amountOut')):.4f}U"
        f"（最少 {wei_to_usdt(quote.get('minReceive')):.4f}U）"
    )
    if not fresh["passed"]:
        print("  -> 报价已过期，跳过。")
        return "expired"

    if not allow_real_sell:
        print("  -> 安全闸门：未传 --allow-real-sell，仅完成 SELL【只读报价】，不执行真实卖出。")
        return "quoted_only"

    if mode == "confirm" and not assume_yes and not confirm_sell_prompt(intent, quote):
        print("  -> 用户取消。")
        return "cancelled"

    try:
        result = place_order(env, quote["quoteId"], policy, order_type, slippage, None, side="SELL")
    except BinanceError as exc:
        print(f"  -> 卖出下单失败: {exc}")
        notify(f"[卖出失败] {match}", f"{outcome} 卖 {shares} 份：{exc}", "order")
        return "sell_failed"

    record = {
        "ts": int(time.time() * 1000),
        "match": match,
        "token_id": token_id,
        "outcome": outcome,
        "side": "SELL",
        "shares": shares,
        "status": "sold",
        "mode": mode,
        "quote_id": quote.get("quoteId"),
        "order_id": result.get("orderId"),
        "received_usdt": wei_to_usdt(quote.get("amountOut")),
    }
    append_log(data_dir, record)
    append_learning_event(
        data_dir,
        {
            "event": "sell",
            "match": match,
            "token_id": token_id,
            "outcome": outcome,
            "side": "SELL",
            "shares": shares,
            "mode": mode,
            "quote_id": quote.get("quoteId"),
            "order_id": result.get("orderId"),
            "received_usdt": wei_to_usdt(quote.get("amountOut")),
            "sell_reason": intent.get("reason"),
            "signal_sources": intent.get("signal_sources"),
        },
    )
    print(f"  -> 卖出成功，orderId={result.get('orderId')}（请运行 binance_position_sync.py 复核持仓）。")
    notify(
        f"[卖出成功] {match}",
        f"{outcome} 卖 {shares} 份\norderId={result.get('orderId')}，约得 {wei_to_usdt(quote.get('amountOut')):.4f}U",
        "order",
    )
    return "sold"


def confirm_prompt(order: dict[str, Any], quote: dict[str, Any], slippage_bps: int) -> bool:
    print("\n准备买入：")
    print(f"比赛：{order.get('match', '')}")
    print(f"玩法：{order.get('market_type', '')}")
    print(f"盘口：{order.get('market_title', '')}")
    print(f"选项：{order.get('outcome', '')}")
    print(f"金额：{order.get('amount_usdt')}U")
    print(f"当前报价：{quote.get('averagePrice', quote.get('lastPrice'))}")
    print(f"最大滑点：{slippage_bps / 100:.2f}%")
    answer = input("是否执行？yes/no: ").strip().lower()
    return answer in {"yes", "y"}


def _legacy_process_order(
    order: dict[str, Any],
    mode: str,
    policy: dict[str, Any],
    env: dict[str, str],
    data_dir: Path,
    assume_yes: bool,
    allow_real_buy: bool = False,
    allow_real_reverse_buy: bool = False,
) -> str:
    slippage = int(order.get("slippage_bps", policy.get("quote_defaults", {}).get("default_slippage_bps", 200)))
    order_type = policy.get("quote_defaults", {}).get("order_type", "MARKET")

    checks = run_pretrade_checks(order, policy, data_dir, expected_outcome=order.get("outcome"))
    print(f"\n{order['outcome']}（{order['market_type']}）{order['amount_usdt']}U @ {order['price']}")
    print_checks(checks)
    if not all_passed(checks):
        print("  -> 被风控拦截，跳过。")
        return "blocked"

    if mode == "auto_restricted":
        print("  -> auto_restricted：只允许卖出/减仓，不执行新买入。")
        return "restricted"

    if mode == "paper":
        record = {
            "ts": int(time.time() * 1000),
            "match": order.get("match"),
            "token_id": order.get("token_id"),
            "outcome": order.get("outcome"),
            "market_type": order.get("market_type"),
            "amount_usdt": order.get("amount_usdt"),
            "price": order.get("price"),
            "status": "paper",
            "mode": mode,
        }
        append_log(data_dir, record)
        append_learning_event(
            data_dir,
            {
                "event": "paper_buy",
                "match": order.get("match"),
                "token_id": order.get("token_id"),
                "outcome": order.get("outcome"),
                "market_type": order.get("market_type"),
                "semantic_market_type": order.get("semantic_market_type"),
                "topic_title": order.get("topic_title"),
                "topic_question": order.get("topic_question"),
                "market_title": order.get("market_title"),
                "side": "BUY",
                "amount_usdt": order.get("amount_usdt"),
                "price": order.get("price"),
                "mode": mode,
                "buy_reason": order.get("strategy_script") or order.get("reason"),
                "exit_plan": order.get("exit_plan"),
                "allow_mechanical_stop": order.get("allow_mechanical_stop"),
                "signal_sources": order.get("signal_sources"),
            },
        )
        print(f"  -> 纸面买入已记录（模拟价 {order.get('price')}）。")
        return "paper"

    try:
        quote = get_quote(
            env,
            order["token_id"],
            "BUY",
            float(order["amount_usdt"]),
            order_type,
            slippage,
            str(policy.get("quote_defaults", {}).get("chain_id", "56")),
            int(policy.get("quote_defaults", {}).get("fee_rate_bps", 200)),
            str(env.get("BINANCE_FUNDING_SOURCE", policy.get("quote_defaults", {}).get("funding_source", "MPC"))),
            None,
        )
    except BinanceError as exc:
        print(f"  -> 报价失败: {exc}")
        return "quote_failed"

    max_age = policy.get("executor", {}).get("quote_max_age_seconds")
    if max_age is None:
        max_age = policy.get("execution_constraints", {}).get("quote_max_age_seconds")
    fresh = check_quote_fresh(quote, float(max_age) if max_age is not None else None)
    print(f"  [{'通过' if fresh['passed'] else '拦截'}] {fresh['check']}: {fresh['detail']}")
    if not fresh["passed"]:
        print("  -> 报价已过期，跳过。")
        return "expired"

    is_reverse_buy = str(order.get("source") or "") == "reverse_after_sell" or bool(order.get("reverse_after_sell"))
    if is_reverse_buy:
        real_gate_ok, real_gate_detail = reverse_buy_gate(policy, env, allow_real_reverse_buy, order)
    else:
        real_gate_ok, real_gate_detail = real_buy_gate(policy, env, allow_real_buy)

    if mode == "confirm":
        notify(
            f"[待确认下单] {order.get('match', '')}",
            f"玩法 {order.get('market_type')} / 盘口 {order.get('market_title')} / 选项 {order.get('outcome')}\n"
            f"金额 {order.get('amount_usdt')}U，报价 {quote.get('averagePrice', quote.get('lastPrice'))}，滑点≤{slippage / 100:.2f}%\n"
            f"请到终端输入 yes 确认。",
            "confirm",
        )
        if not assume_yes and not confirm_prompt(order, quote, slippage):
            print("  -> 用户取消。")
            return "cancelled"
        if assume_yes and not real_gate_ok:
            print(f"  -> 安全闸门：confirm --yes 缺少真钱 BUY 闸门，仅完成 BUY【只读报价】：{real_gate_detail}")
            notify(
                f"[确认买入被闸门拦截] {order.get('match', '')}",
                f"{order.get('outcome')} {order.get('amount_usdt')}U 已报价但未下单：{real_gate_detail}",
                "order",
            )
            return "quoted_only"

    if mode == "auto_guarded" and not real_gate_ok:
        print(f"  -> 安全闸门：auto_guarded 真钱 BUY 闸门未全开，仅完成 BUY【只读报价】：{real_gate_detail}")
        notify(
            f"[自动买入被闸门拦截] {order.get('match', '')}",
            f"{order.get('outcome')} {order.get('amount_usdt')}U 已报价但未下单：{real_gate_detail}",
            "order",
        )
        return "quoted_only"

    try:
        result = place_order(env, quote["quoteId"], policy, order_type, slippage, None)
    except BinanceError as exc:
        print(f"  -> 下单失败: {exc}")
        notify(f"[下单失败] {order.get('match', '')}", f"{order.get('outcome')} {order.get('amount_usdt')}U：{exc}", "order")
        return "order_failed"

    record = {
        "ts": int(time.time() * 1000),
        "match": order.get("match"),
        "token_id": order.get("token_id"),
        "outcome": order.get("outcome"),
        "market_type": order.get("market_type"),
        "amount_usdt": order.get("amount_usdt"),
        "price": order.get("price"),
        "status": "placed",
        "mode": mode,
        "source": order.get("source"),
        "trigger_sell_token_id": order.get("trigger_sell_token_id"),
        "quote_id": quote.get("quoteId"),
        "order_id": result.get("orderId"),
    }
    append_log(data_dir, record)
    append_learning_event(
        data_dir,
        {
            "event": "buy",
            "match": order.get("match"),
            "token_id": order.get("token_id"),
            "outcome": order.get("outcome"),
            "market_type": order.get("market_type"),
            "semantic_market_type": order.get("semantic_market_type"),
            "topic_title": order.get("topic_title"),
            "topic_question": order.get("topic_question"),
            "market_title": order.get("market_title"),
            "side": "BUY",
            "amount_usdt": order.get("amount_usdt"),
            "price": order.get("price"),
            "mode": mode,
            "source": order.get("source"),
            "trigger_sell_token_id": order.get("trigger_sell_token_id"),
            "quote_id": quote.get("quoteId"),
            "order_id": result.get("orderId"),
            "buy_reason": order.get("strategy_script") or order.get("reason"),
            "exit_plan": order.get("exit_plan"),
            "allow_mechanical_stop": order.get("allow_mechanical_stop"),
            "signal_sources": order.get("signal_sources"),
        },
    )
    print(f"  -> 下单成功，orderId={result.get('orderId')}（已写入订单日志，请运行 binance_position_sync.py 确认持仓）。")
    notify(
        f"[下单成功] {order.get('match', '')}",
        f"{order.get('outcome')}（{order.get('market_type')}）{order.get('amount_usdt')}U @ {order.get('price')}\norderId={result.get('orderId')}",
        "order",
    )
    return "placed"


def _record_response_fills(
    ledger: ExecutionLedger,
    intent_id: str,
    order_id: str,
    response: dict[str, Any],
    quote: Quote,
) -> bool:
    raw_fills = response.get("fills")
    fills = raw_fills if isinstance(raw_fills, list) else []
    if not fills and str(response.get("status") or "").upper() in {"FILLED", "COMPLETED"}:
        fills = [response]
    recorded = False
    for index, fill in enumerate(fills):
        if not isinstance(fill, dict):
            continue
        shares = parse_float(
            fill.get("shares")
            or fill.get("filledShares")
            or fill.get("executedQty")
            or fill.get("quantity")
        )
        price = parse_float(fill.get("price") or fill.get("averagePrice"), quote.average_price)
        if shares <= 0 or price <= 0:
            continue
        fill_id = str(
            fill.get("fillId")
            or fill.get("tradeId")
            or f"{order_id}:{index}"
        )
        ledger.record_fill(
            intent_id,
            fill_id=fill_id,
            exchange_order_id=order_id,
            shares=shares,
            price=price,
            fee=parse_float(fill.get("fee") or fill.get("feeAmount")),
            gross_amount=parse_float(fill.get("grossAmount"), 0.0) or None,
            net_amount=parse_float(fill.get("netAmount"), 0.0) or None,
            realized_pnl=parse_float(fill.get("realizedPnl"), 0.0) or None,
            filled_at=int(parse_float(fill.get("filledAt") or fill.get("updateTime"), time.time() * 1000)),
            payload=fill,
        )
        recorded = True
    return recorded


def process_sell(
    payload: dict[str, Any],
    mode: str,
    policy: dict[str, Any],
    env: dict[str, str],
    data_dir: Path,
    *,
    assume_yes: bool = False,
    allow_real_sell: bool = False,
) -> ExecutionResult:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    try:
        ledger.migrate()
        trade_intent = _build_trade_intent(payload, Side.SELL, policy)
        trade_intent.assert_binance_safe()
    except (DomainValidationError, LedgerError, OSError) as exc:
        return ExecutionResult(status="invalid", message=str(exc), retry_allowed=False)

    token_id = trade_intent.market.token_id
    shares = float(trade_intent.shares or 0)
    match = str(payload.get("match") or "")
    outcome = str(payload.get("outcome") or "")
    print(f"\n[卖出意图] {match} {outcome} 卖 {shares} 份（token {token_id[:12]}…）模式={mode}")

    if mode == "monitor_only":
        return ExecutionResult(
            status="monitor_only",
            message="monitor_only: no quote or submission",
            idempotency_key=trade_intent.idempotency_key,
        )

    try:
        receipt = ledger.create_intent(trade_intent, mode=mode)
    except IdempotencyConflict as exc:
        return ExecutionResult(
            status="blocked",
            message=str(exc),
            idempotency_key=trade_intent.idempotency_key,
        )
    if not receipt.created:
        return _duplicate_result(receipt.state, trade_intent, receipt.intent_id)

    if mode == "paper":
        ledger.mark_rejected(receipt.intent_id, "paper simulation; no exchange request")
        ledger.reconcile(
            receipt.intent_id,
            observed_outcome="not_found",
            evidence={"mode": "paper", "submitted": False},
        )
        append_log(
            data_dir,
            {
                "ts": int(time.time() * 1000),
                "intent_id": receipt.intent_id,
                "idempotency_key": receipt.idempotency_key,
                "match": match,
                "token_id": token_id,
                "outcome": outcome,
                "side": "SELL",
                "shares": shares,
                "status": "paper_sell",
                "mode": mode,
            },
        )
        return ExecutionResult(
            status="paper",
            message="paper SELL recorded; no exchange request",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.RECONCILED.value,
        )

    qd = policy.get("quote_defaults", {})
    slippage = int(payload.get("slippage_bps", qd.get("default_slippage_bps", 200)))
    order_type = str(qd.get("order_type", "MARKET"))
    try:
        raw_quote = get_quote(
            env,
            token_id,
            "SELL",
            shares,
            order_type,
            slippage,
            str(qd.get("chain_id", "56")),
            int(qd.get("fee_rate_bps", 200)),
            str(env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC"))),
            None,
        )
        quote = Quote.from_binance(raw_quote, trade_intent)
        ledger.record_quote(receipt.intent_id, quote)
    except (BinanceError, DomainValidationError, LedgerError) as exc:
        ledger.mark_rejected(receipt.intent_id, f"quote failed: {exc}")
        return ExecutionResult(
            status="rejected",
            message=f"SELL quote failed: {exc}",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
        )

    checks = quote_checks(
        trade_intent,
        quote,
        expiry_safety_ms=int(_execution_constraints(policy).get("quote_expiry_safety_ms", 1_000)),
    )
    for check in checks:
        print(f"  [{'通过' if check.passed else '拦截'}] quote.{check.check}: {check.detail}")
    if not all(check.passed for check in checks):
        failed = "; ".join(check.detail for check in checks if not check.passed)
        ledger.mark_rejected(receipt.intent_id, f"post-quote checks failed: {failed}")
        return ExecutionResult(
            status="quote_rejected",
            message=failed,
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
            details={"checks": [check.to_dict() for check in checks]},
        )

    gate_ok, gate_detail = real_sell_gate(policy, env, allow_real_sell, payload)
    if not gate_ok:
        ledger.mark_rejected(receipt.intent_id, f"real SELL gate closed: {gate_detail}")
        return ExecutionResult(
            status="quoted_only",
            message=gate_detail,
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
        )
    if mode == "confirm" and not assume_yes and not confirm_sell_prompt(payload, raw_quote):
        ledger.mark_rejected(receipt.intent_id, "user cancelled")
        return ExecutionResult(
            status="cancelled",
            message="user cancelled",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
        )

    try:
        ledger.begin_submission(receipt.intent_id, quote.quote_id)
        response = place_order(
            env,
            quote.quote_id,
            policy,
            order_type,
            slippage,
            None,
            side="SELL",
        )
    except (UnknownExecutionError, StateTransitionError, LedgerError) as exc:
        return ExecutionResult(
            status="blocked",
            message=str(exc),
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ledger.get_intent(intent_id=receipt.intent_id)["state"],
            quote_id=quote.quote_id,
        )
    except BinanceError as exc:
        if _is_uncertain_error(exc):
            ledger.mark_unknown(receipt.intent_id, str(exc))
            status = "unknown"
            state = ExecutionState.UNKNOWN.value
        else:
            ledger.mark_rejected(receipt.intent_id, str(exc))
            status = "rejected"
            state = ExecutionState.REJECTED.value
        return ExecutionResult(
            status=status,
            message=str(exc),
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=state,
            quote_id=quote.quote_id,
            retry_allowed=False,
        )

    if not isinstance(response, dict) or not response.get("orderId"):
        ledger.mark_unknown(
            receipt.intent_id,
            "place-order response missing orderId",
            response=response if isinstance(response, dict) else {"response": str(response)},
        )
        return ExecutionResult(
            status="unknown",
            message="place-order response missing orderId; query exchange before retry",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.UNKNOWN.value,
            quote_id=quote.quote_id,
            retry_allowed=False,
        )

    order_id = str(response["orderId"])
    ledger.mark_acknowledged(receipt.intent_id, order_id, response)
    filled = _record_response_fills(ledger, receipt.intent_id, order_id, response, quote)
    state = ExecutionState.FILLED.value if filled else ExecutionState.ACKNOWLEDGED.value
    notify(
        f"[卖出已受理] {match}",
        f"{outcome} 卖 {shares} 份\norderId={order_id}；需持仓对账确认成交",
        "order",
    )
    return ExecutionResult(
        status="filled" if filled else "acknowledged",
        message="SELL filled" if filled else "SELL acknowledged; reconciliation required",
        intent_id=receipt.intent_id,
        idempotency_key=receipt.idempotency_key,
        ledger_state=state,
        quote_id=quote.quote_id,
        order_id=order_id,
        details={
            "average_price": quote.average_price,
            "min_receive": quote.min_receive,
            "fee": quote.fee_amount,
            "price_impact_bps": quote.price_impact_bps,
        },
    )


def process_order(
    order: dict[str, Any],
    mode: str,
    policy: dict[str, Any],
    env: dict[str, str],
    data_dir: Path,
    assume_yes: bool,
    allow_real_buy: bool = False,
    allow_real_reverse_buy: bool = False,
) -> ExecutionResult:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    try:
        ledger.migrate()
    except (LedgerError, OSError) as exc:
        return ExecutionResult(status="invalid", message=f"ledger unavailable: {exc}")

    if mode == "monitor_only":
        return ExecutionResult(status="monitor_only", message="monitor_only: no quote or submission")

    checks = run_pretrade_checks(order, policy, data_dir, expected_outcome=order.get("outcome"))
    print(f"\n{order.get('outcome')}（{order.get('market_type')}）{order.get('amount_usdt')}U @ {order.get('price')}")
    print_checks(checks)
    if not all_passed(checks):
        return ExecutionResult(
            status="blocked",
            message="pretrade checks failed",
            idempotency_key=str(order.get("idempotency_key") or "") or None,
            details={"checks": checks},
        )
    if mode == "auto_restricted":
        return ExecutionResult(
            status="restricted",
            message="auto_restricted blocks new BUY",
            idempotency_key=str(order.get("idempotency_key") or "") or None,
        )

    try:
        trade_intent = _build_trade_intent(order, Side.BUY, policy)
        trade_intent.assert_binance_safe()
        receipt = ledger.create_intent(trade_intent, mode=mode)
    except (DomainValidationError, IdempotencyConflict, LedgerError) as exc:
        return ExecutionResult(
            status="invalid" if isinstance(exc, DomainValidationError) else "blocked",
            message=str(exc),
            idempotency_key=str(order.get("idempotency_key") or "") or None,
        )
    if not receipt.created:
        return _duplicate_result(receipt.state, trade_intent, receipt.intent_id)

    if mode == "paper":
        ledger.mark_rejected(receipt.intent_id, "paper simulation; no exchange request")
        ledger.reconcile(
            receipt.intent_id,
            observed_outcome="not_found",
            evidence={"mode": "paper", "submitted": False},
        )
        append_log(
            data_dir,
            {
                "ts": int(time.time() * 1000),
                "intent_id": receipt.intent_id,
                "idempotency_key": receipt.idempotency_key,
                "match": order.get("match"),
                "token_id": trade_intent.market.token_id,
                "outcome": order.get("outcome"),
                "market_type": order.get("market_type"),
                "amount_usdt": order.get("amount_usdt"),
                "price": order.get("price"),
                "status": "paper",
                "mode": mode,
            },
        )
        return ExecutionResult(
            status="paper",
            message="paper BUY recorded; no exchange request",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.RECONCILED.value,
        )

    qd = policy.get("quote_defaults", {})
    slippage = int(order.get("slippage_bps", qd.get("default_slippage_bps", 200)))
    order_type = str(qd.get("order_type", "MARKET"))
    try:
        raw_quote = get_quote(
            env,
            trade_intent.market.token_id,
            "BUY",
            float(trade_intent.amount_usdt or 0),
            order_type,
            slippage,
            str(qd.get("chain_id", "56")),
            int(qd.get("fee_rate_bps", 200)),
            str(env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC"))),
            None,
        )
        quote = Quote.from_binance(raw_quote, trade_intent)
        ledger.record_quote(receipt.intent_id, quote)
    except (BinanceError, DomainValidationError, LedgerError) as exc:
        ledger.mark_rejected(receipt.intent_id, f"quote failed: {exc}")
        return ExecutionResult(
            status="rejected",
            message=f"BUY quote failed: {exc}",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
        )

    post_quote = quote_checks(
        trade_intent,
        quote,
        expiry_safety_ms=int(_execution_constraints(policy).get("quote_expiry_safety_ms", 1_000)),
    )
    for check in post_quote:
        print(f"  [{'通过' if check.passed else '拦截'}] quote.{check.check}: {check.detail}")
    if not all(check.passed for check in post_quote):
        failed = "; ".join(check.detail for check in post_quote if not check.passed)
        ledger.mark_rejected(receipt.intent_id, f"post-quote checks failed: {failed}")
        return ExecutionResult(
            status="quote_rejected",
            message=failed,
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
            details={"checks": [check.to_dict() for check in post_quote]},
        )

    is_reverse_buy = str(order.get("source") or "") == "reverse_after_sell" or bool(order.get("reverse_after_sell"))
    if is_reverse_buy:
        gate_ok, gate_detail = reverse_buy_gate(policy, env, allow_real_reverse_buy, order)
    else:
        gate_ok, gate_detail = real_buy_gate(policy, env, allow_real_buy)
    if not gate_ok:
        ledger.mark_rejected(receipt.intent_id, f"real BUY gate closed: {gate_detail}")
        return ExecutionResult(
            status="quoted_only",
            message=gate_detail,
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
        )
    if mode == "confirm" and not assume_yes and not confirm_prompt(order, raw_quote, slippage):
        ledger.mark_rejected(receipt.intent_id, "user cancelled")
        return ExecutionResult(
            status="cancelled",
            message="user cancelled",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
        )
    if mode not in {"confirm", "auto_guarded"}:
        ledger.mark_rejected(receipt.intent_id, f"mode {mode} cannot submit BUY")
        return ExecutionResult(
            status="blocked",
            message=f"mode {mode} cannot submit BUY",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.REJECTED.value,
            quote_id=quote.quote_id,
        )

    try:
        ledger.begin_submission(receipt.intent_id, quote.quote_id)
        response = place_order(env, quote.quote_id, policy, order_type, slippage, None)
    except (UnknownExecutionError, StateTransitionError, LedgerError) as exc:
        current = ledger.get_intent(intent_id=receipt.intent_id) or {}
        return ExecutionResult(
            status="blocked",
            message=str(exc),
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=current.get("state"),
            quote_id=quote.quote_id,
        )
    except BinanceError as exc:
        if _is_uncertain_error(exc):
            ledger.mark_unknown(receipt.intent_id, str(exc))
            status = "unknown"
            state = ExecutionState.UNKNOWN.value
        else:
            ledger.mark_rejected(receipt.intent_id, str(exc))
            status = "rejected"
            state = ExecutionState.REJECTED.value
        return ExecutionResult(
            status=status,
            message=str(exc),
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=state,
            quote_id=quote.quote_id,
            retry_allowed=False,
        )

    if not isinstance(response, dict) or not response.get("orderId"):
        ledger.mark_unknown(
            receipt.intent_id,
            "place-order response missing orderId",
            response=response if isinstance(response, dict) else {"response": str(response)},
        )
        return ExecutionResult(
            status="unknown",
            message="place-order response missing orderId; query exchange before retry",
            intent_id=receipt.intent_id,
            idempotency_key=receipt.idempotency_key,
            ledger_state=ExecutionState.UNKNOWN.value,
            quote_id=quote.quote_id,
            retry_allowed=False,
        )

    order_id = str(response["orderId"])
    ledger.mark_acknowledged(receipt.intent_id, order_id, response)
    filled = _record_response_fills(ledger, receipt.intent_id, order_id, response, quote)
    state = ExecutionState.FILLED.value if filled else ExecutionState.ACKNOWLEDGED.value
    notify(
        f"[买入已受理] {order.get('match', '')}",
        f"{order.get('outcome')} {order.get('amount_usdt')}U\norderId={order_id}；需持仓对账确认成交",
        "order",
    )
    return ExecutionResult(
        status="filled" if filled else "acknowledged",
        message="BUY filled" if filled else "BUY acknowledged; reconciliation required",
        intent_id=receipt.intent_id,
        idempotency_key=receipt.idempotency_key,
        ledger_state=state,
        quote_id=quote.quote_id,
        order_id=order_id,
        details={
            "average_price": quote.average_price,
            "min_receive": quote.min_receive,
            "fee": quote.fee_amount,
            "price_impact_bps": quote.price_impact_bps,
        },
    )


MODE_RANK = {
    "monitor_only": 0,
    "paper": 1,
    "confirm": 2,
    "auto_restricted": 2,
    "auto_guarded": 3,
}


def no_upgrade_mode(requested: str | None, producer_mode: str | None) -> str:
    """A consumer/CLI may downgrade a prematch artifact, never promote it."""
    base = str(producer_mode or "monitor_only")
    if not requested:
        return base
    return (
        requested
        if MODE_RANK.get(requested, 0) <= MODE_RANK.get(base, 0)
        else base
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute a trade plan with mode-aware safety.")
    parser.add_argument("--plan", type=Path, default=skill_root() / "reports" / "trade_plans" / "latest.json")
    parser.add_argument("--mode", choices=["monitor_only", "paper", "confirm", "auto_restricted", "auto_guarded"], help="Override plan/policy mode")
    parser.add_argument("--dry-run", action="store_true", help="Force paper mode (no real API)")
    parser.add_argument("--confirm", action="store_true", help="Force confirm mode")
    parser.add_argument("--yes", action="store_true", help="Skip interactive prompt in confirm mode (dangerous)")
    parser.add_argument("--allow-real-buy", action="store_true", help="安全闸门：auto_guarded/confirm --yes 默认只报价；置位且 policy/env 同时打开才允许真实 BUY")
    parser.add_argument("--allow-real-reverse-buy", action="store_true", help="安全闸门：仅允许 sell-plan 盈利卖出后的少量反向 BUY；需 AUTO_REVERSE_BUY_ALLOW_REAL=1")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--env", type=Path, default=None)
    parser.add_argument("--sell-token-id", help="卖出意图：目标 outcome 的 tokenId（提供则走 SELL 流程而非 plan）")
    parser.add_argument("--sell-shares", type=float, help="卖出意图：要卖出的份额 shares（不是 USDT）")
    parser.add_argument("--sell-outcome", default="", help="卖出意图：选项名（仅日志）")
    parser.add_argument("--sell-match", default="", help="卖出意图：比赛名（仅日志）")
    parser.add_argument("--sell-reason", default="", help="卖出意图：止盈/止损/减仓原因（仅日志/复盘）")
    parser.add_argument("--venue", choices=["binance", "polymarket"], help="执行市场 venue；SELL 必须显式为 binance")
    parser.add_argument("--event-id", help="标准市场身份 event_id")
    parser.add_argument("--market-id", help="标准市场身份 market_id")
    parser.add_argument("--period", help="标准市场身份 period")
    parser.add_argument("--settlement-scope", help="标准市场身份 settlement_scope")
    parser.add_argument("--semantic-market-type", help="标准市场身份 semantic_market_type")
    parser.add_argument("--source-timestamp", help="来源快照时间（epoch/ISO-8601）")
    parser.add_argument("--intent-expires-at", help="执行意图过期时间（epoch/ISO-8601）")
    parser.add_argument("--idempotency-key", help="持久幂等键")
    parser.add_argument("--position-id", help="SELL 必须精确绑定的 Binance position_id")
    parser.add_argument("--strategy-instance-id", help="策略实例 ID")
    parser.add_argument("--approval-hash", help="sell-plan 审批哈希")
    parser.add_argument("--sell-plan-rule-id", help="sell-plan 规则 ID")
    parser.add_argument("--sell-plan-stage", help="sell-plan 阶段标记（target/time_exit/invalidation 等）")
    parser.add_argument("--min-net-exit-price", type=float, help="SELL 报价最小净退出价")
    parser.add_argument("--max-executions", type=int, help="sell-plan 最大执行次数")
    parser.add_argument("--sold-cost-basis-usdt", type=float, help="本次卖出成本基准")
    parser.add_argument("--allow-real-sell", action="store_true", help="安全闸门：默认仅到 SELL 只读报价；置位才允许真实卖出")
    parser.add_argument("--cancel-order-id", action="append", help="撤单意图：可重复传多个 orderId（默认 dry-run 预览）")
    parser.add_argument("--allow-real-cancel", action="store_true", help="安全闸门：默认 dry-run 预览；置位才真实撤单")
    args = parser.parse_args()

    policy = load_policy(args.policy)

    # 撤单意图（默认 dry-run 预览；绝不真实撤单，除非显式 --allow-real-cancel）
    if args.cancel_order_id:
        try:
            env = load_env(args.env) if args.allow_real_cancel else {}
            preview = cancel_order(env, args.cancel_order_id, dry_run=not args.allow_real_cancel)
        except BinanceError as exc:
            result = ExecutionResult(
                status="unknown" if _is_uncertain_error(exc) else "rejected",
                message=str(exc),
                retry_allowed=False,
            )
            emit_result(result)
            return result.exit_code
        failed = preview.get("failed") if isinstance(preview, dict) else None
        result = ExecutionResult(
            status="rejected" if failed else ("monitor_only" if not args.allow_real_cancel else "acknowledged"),
            message="cancel preview only" if not args.allow_real_cancel else ("cancel partially/fully rejected" if failed else "cancel acknowledged"),
            details={"response": preview},
        )
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        emit_result(result)
        return result.exit_code

    # 卖出意图（默认仅到 SELL 只读报价；绝不真实卖出，除非显式 --allow-real-sell）
    if args.sell_token_id:
        if args.sell_shares is None or args.sell_shares <= 0:
            print("--sell-shares 必须为正（要卖出的份额 shares）。")
            return 1
        sell_mode = args.mode or policy.get("trade_mode", "monitor_only")
        if args.dry_run:
            sell_mode = "paper"
        if args.confirm:
            sell_mode = "confirm"
        intent = {
            "token_id": args.sell_token_id,
            "binance_token_id": args.sell_token_id if args.venue == "binance" else None,
            "venue": args.venue,
            "event_id": args.event_id,
            "market_id": args.market_id,
            "period": args.period,
            "settlement_scope": args.settlement_scope,
            "semantic_market_type": args.semantic_market_type,
            "market_side": args.sell_outcome,
            "source_timestamp": args.source_timestamp,
            "expires_at": args.intent_expires_at,
            "idempotency_key": args.idempotency_key,
            "position_id": args.position_id,
            "strategy_instance_id": args.strategy_instance_id,
            "approval_hash": args.approval_hash,
            "sell_plan_rule_id": args.sell_plan_rule_id,
            "sell_plan_stage": args.sell_plan_stage,
            "min_net_exit_price": args.min_net_exit_price,
            "max_executions": args.max_executions,
            "sold_cost_basis_usdt": args.sold_cost_basis_usdt,
            "shares": args.sell_shares,
            "outcome": args.sell_outcome,
            "match": args.sell_match,
            "reason": args.sell_reason,
            "slippage_bps": int(policy.get("quote_defaults", {}).get("default_slippage_bps", 200)),
        }
        env = load_env(args.env) if sell_mode in {"confirm", "auto_restricted", "auto_guarded"} else {}
        result = process_sell(
            intent, sell_mode, policy, env, args.data_dir,
            assume_yes=args.yes, allow_real_sell=args.allow_real_sell,
        )
        print(f"\n卖出意图结果：{result.status}")
        emit_result(result)
        return result.exit_code

    if not args.plan.exists():
        print(f"未找到计划文件 {args.plan}，请先运行 generate_trade_plan.py。")
        return 1

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    producer_mode = plan.get("mode") or policy.get("trade_mode", "monitor_only")
    requested_mode = args.mode
    if args.dry_run:
        requested_mode = "paper"
    if args.confirm:
        requested_mode = "confirm"
    mode = no_upgrade_mode(requested_mode, producer_mode)

    orders = plan.get("orders", [])
    plan_hash = hashlib.sha256(args.plan.read_bytes()).hexdigest()
    inherited_market = plan.get("market_ref") if isinstance(plan.get("market_ref"), dict) else {}
    source_timestamp = plan.get("source_timestamp") or plan.get("generated_at")
    max_age_ms = int(float(policy.get("executor", {}).get("max_plan_age_seconds", 60) or 60) * 1000)
    default_expiry = plan.get("expires_at")
    if default_expiry in (None, "") and source_timestamp:
        try:
            source_number = float(source_timestamp)
            source_ms = int(source_number * 1000 if source_number < 10_000_000_000 else source_number)
            default_expiry = source_ms + max_age_ms
        except (TypeError, ValueError):
            default_expiry = None
    for index, o in enumerate(orders):
        nested_market = o.get("market_ref") if isinstance(o.get("market_ref"), dict) else {}
        for key, value in {**inherited_market, **nested_market}.items():
            o.setdefault(key, value)
        o.setdefault("match", plan.get("match", ""))
        o.setdefault("source_timestamp", source_timestamp)
        o.setdefault("expires_at", default_expiry)
        o.setdefault("strategy_instance_id", plan.get("strategy_instance_id"))
        o.setdefault(
            "idempotency_key",
            derive_idempotency_key(
                {"plan_sha256": plan_hash, "order_index": index},
                namespace="prematch",
            ),
        )

    print(f"计划：{plan.get('match')}，模式：{mode}，订单数：{len(orders)}")
    duplicates = duplicate_order_anchors(orders)
    if duplicates:
        print("计划内重复 outcome，整单拒绝：" + "；".join(duplicates))
        result = ExecutionResult(status="invalid", message="duplicate order anchors", details={"duplicates": duplicates})
        emit_result(result)
        return result.exit_code
    moneyline_dups = duplicate_moneyline_yes_matches(orders)
    if moneyline_dups:
        print("计划内同场互斥 moneyline Yes，整单拒绝：" + "；".join(moneyline_dups))
        result = ExecutionResult(status="invalid", message="mutually exclusive moneyline Yes", details={"matches": moneyline_dups})
        emit_result(result)
        return result.exit_code

    if mode == "monitor_only":
        for o in orders:
            print(f"  - [{o.get('grade')}] {o['outcome']}（{o['market_type']}）建议 {o['amount_usdt']}U @ {o['price']}，追价≤{o.get('price_cap')}")
        print("monitor_only：仅输出建议，不下单。")
        result = ExecutionResult(status="monitor_only", message="prematch producer mode is monitor_only")
        emit_result(result)
        return result.exit_code

    if mode == "auto_restricted":
        for o in orders:
            print(f"  - [限制模式/不买入] {o['outcome']}（{o['market_type']}）{o['amount_usdt']}U @ {o['price']}")
        print("auto_restricted：只允许卖出/减仓，不执行新买入。")
        result = ExecutionResult(status="restricted", message="auto_restricted blocks prematch BUY")
        emit_result(result)
        return result.exit_code

    env = load_env(args.env) if mode in {"confirm", "auto_guarded"} else {}
    status_counts: dict[str, int] = {}
    execution_results: list[ExecutionResult] = []
    for o in orders:
        result = process_order(
            o,
            mode,
            policy,
            env,
            args.data_dir,
            assume_yes=args.yes,
            allow_real_buy=args.allow_real_buy,
            allow_real_reverse_buy=args.allow_real_reverse_buy,
        )
        execution_results.append(result)
        status_counts[result.status] = status_counts.get(result.status, 0) + 1

    print("\n执行汇总：" + ", ".join(f"{k}={v}" for k, v in status_counts.items()))
    failed = next((item for item in execution_results if not item.ok), None)
    batch_status = failed.status if failed else (
        "filled"
        if any(item.status == "filled" for item in execution_results)
        else "acknowledged"
        if any(item.status == "acknowledged" for item in execution_results)
        else "paper"
    )
    batch = ExecutionResult(
        status=batch_status,
        message="prematch execution batch",
        details={
            "counts": status_counts,
            "results": [item.to_dict() for item in execution_results],
        },
    )
    emit_result(batch)
    return batch.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
