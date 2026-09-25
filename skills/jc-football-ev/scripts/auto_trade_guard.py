#!/usr/bin/env python3
"""Pre-trade risk guard for Binance prediction orders.

Exposes run_pretrade_checks() used by binance_place_order.py and a CLI to
validate a whole plan file. Every order must pass all applicable checks before
any quote/order is allowed. Reads the append-only order log for exposure,
daily loss, dedupe, and cooldown state.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from binance_common import load_policy, skill_root

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jc_football_ev.domain import DomainValidationError, Venue, market_ref_from_mapping  # noqa: E402
from jc_football_ev.ledger import ExecutionLedger, LedgerError  # noqa: E402

GRADE_RANK = {"A": 3, "B": 2, "C": 1, "D": 0, "X": -1}


def norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def load_order_log(data_dir: Path) -> list[dict[str, Any]]:
    """Compatibility view backed exclusively by the SQLite live ledger.

    Legacy ``orders.jsonl`` can be imported for audit by
    ``migrate_execution_ledger.py`` but is intentionally never read here.
    """
    ledger = ExecutionLedger.for_data_dir(data_dir)
    if not ledger.path.exists():
        return []
    try:
        return ledger.risk_records()
    except LedgerError:
        return []


def ledger_health_check(data_dir: Path) -> tuple[bool, str]:
    ledger = ExecutionLedger.for_data_dir(data_dir)
    if not ledger.path.exists():
        return False, f"live execution ledger missing: {ledger.path}"
    try:
        health = ledger.health()
    except (LedgerError, OSError, ValueError) as exc:
        return False, f"ledger unavailable: {exc}"
    ok = (
        health.get("schema_version", 0) >= 1
        and health.get("journal_mode") == "wal"
        and health.get("integrity") == "ok"
    )
    return ok, (
        f"schema={health.get('schema_version')} wal={health.get('journal_mode')} "
        f"integrity={health.get('integrity')}"
    )


def venue_identity_check(order: dict[str, Any]) -> tuple[bool, str]:
    try:
        market = market_ref_from_mapping(
            order,
            expected_venue=Venue.BINANCE,
            allow_legacy_binance_token=True,
        )
    except DomainValidationError as exc:
        return False, str(exc)
    return True, (
        f"{market.venue.value}:{market.event_id}:{market.market_id}:"
        f"{market.token_id[:16]}"
    )


def match_exposure(log: list[dict[str, Any]], match: str) -> float:
    return sum(
        float(r.get("amount_usdt", 0))
        for r in log
        if r.get("match") == match and r.get("status") in {"filled", "placed", "open"}
    )


def daily_loss(log: list[dict[str, Any]]) -> float:
    today = time.strftime("%Y-%m-%d")
    loss = 0.0
    for r in log:
        ts = r.get("ts", 0)
        day = time.strftime("%Y-%m-%d", time.localtime(ts / 1000)) if ts else ""
        if day == today:
            loss += min(0.0, float(r.get("realized_pnl", 0)))
    return -loss


def already_bought(log: list[dict[str, Any]], match: str, token_id: str, outcome: str, cooldown_s: float) -> tuple[bool, str]:
    now = time.time() * 1000
    for r in log:
        if r.get("match") == match and str(r.get("token_id")) == str(token_id) and r.get("status") in {"filled", "placed", "open"}:
            age_s = (now - r.get("ts", now)) / 1000.0
            if age_s < cooldown_s:
                return True, f"同方向已下单且在冷却内（{age_s:.0f}s < {cooldown_s:.0f}s）"
            return True, "同方向已有持仓（去重）"
        if (
            r.get("match") == match
            and str(r.get("outcome", "")).strip().lower() == str(outcome or "").strip().lower()
            and r.get("status") in {"filled", "placed", "open"}
        ):
            return True, "同一比赛同一 outcome 已有持仓（跨 token 去重）"
    return False, ""


def _is_yes_outcome(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text == "yes" or text.endswith(" yes")


def _moneyline_yes_conflict(log: list[dict[str, Any]], order: dict[str, Any]) -> tuple[bool, str]:
    """Block mutually exclusive three-way moneyline Yes exposure in the same match."""
    if str(order.get("market_type", "")).strip().lower() != "moneyline":
        return False, ""
    if not _is_yes_outcome(order.get("outcome", "")):
        return False, ""
    match = order.get("match", "")
    token_id = str(order.get("token_id", ""))
    market_title = str(order.get("market_title", "") or order.get("outcome", ""))
    active = {"filled", "placed", "open"}
    conflicts: list[str] = []
    for r in log:
        if r.get("match") != match or r.get("status") not in active:
            continue
        if str(r.get("market_type", "")).strip().lower() not in {"", "moneyline"}:
            continue
        if not _is_yes_outcome(r.get("outcome", "")):
            continue
        if token_id and str(r.get("token_id", "")) == token_id:
            continue
        other = str(r.get("market_title", "") or r.get("outcome", "")).strip()
        if other and other != market_title:
            conflicts.append(other)
    if conflicts:
        uniq = sorted(set(conflicts))
        return True, "同一比赛已有互斥胜平负 Yes 持仓：" + ", ".join(uniq[:3])
    return False, ""


def order_context(order: dict[str, Any]) -> str:
    fields = (
        "match",
        "topic_title",
        "topic_question",
        "market_topic_title",
        "market_topic_question",
        "market_title",
        "outcome",
        "market_type",
        "semantic_market_type",
        "classified_market_type",
        "actual_market_type",
        "strategy_script",
        "scenario",
        "thesis",
        "notes",
    )
    return norm_text(" ".join(str(order.get(k, "")) for k in fields))


def semantic_market_check(order: dict[str, Any], policy: dict[str, Any]) -> tuple[bool, str]:
    auto_allowed = policy.get("auto_allowed", {})
    guard = policy.get("auto_guard", {})
    if not bool(guard.get("require_semantic_confirmation", False)):
        return True, "未启用语义硬校验"

    market_type = norm_text(order.get("market_type", ""))
    context = order_context(order)
    blocked_terms = [norm_text(x) for x in (auto_allowed.get("blocked_topic_keywords") or []) if norm_text(x)]
    for term in blocked_terms:
        if term and term in context:
            if market_type == "moneyline" or not bool(order.get("specialty_script")):
                return False, f"盘口语义含禁止关键词：{term}"

    actual = norm_text(order.get("semantic_market_type") or order.get("classified_market_type") or order.get("actual_market_type"))
    if actual and actual != market_type:
        return False, f"声明玩法={market_type} 但语义玩法={actual}"

    if bool(auto_allowed.get("require_fulltime_main_market", False)) and market_type == "moneyline":
        topic_title = str(order.get("topic_title") or order.get("market_topic_title") or order.get("match") or "")
        if " - " in topic_title and not bool(order.get("specialty_script")):
            return False, f"moneyline 自动买入只允许全场主盘，topic={topic_title}"
        question = norm_text(order.get("topic_question") or order.get("market_topic_question") or "")
        if question and not (
            "match winner" in question
            or "moneyline" in question
            or ("will" in question and " win" in f" {question} ")
            or ("will" in question and " draw" in f" {question} ")
        ):
            return False, f"moneyline 问题文本未确认全场胜平负：{question}"

    if bool(order.get("semantic_confirmed")) or actual or order.get("topic_title") or order.get("market_topic_title"):
        return True, "盘口语义已确认"
    return False, "缺少盘口语义证据（topic/question/semantic_market_type）"


def strategy_script_check(order: dict[str, Any], policy: dict[str, Any]) -> tuple[bool, str]:
    guard = policy.get("auto_guard", {})
    if not bool(guard.get("require_strategy_script", False)):
        return True, "未要求剧本"
    script = str(order.get("strategy_script") or order.get("scenario") or order.get("thesis") or "").strip()
    if script and script.lower() not in {"auto", "unknown", "n/a", "none"}:
        return True, script
    return False, "缺少交易剧本/买入理由"


def exit_plan_check(order: dict[str, Any], policy: dict[str, Any]) -> tuple[bool, str]:
    guard = policy.get("auto_guard", {})
    if not bool(guard.get("require_exit_plan", False)):
        return True, "未要求退出计划"
    if order.get("exit_plan") or order.get("take_profit") or order.get("stop_loss") or order.get("invalidation"):
        return True, "已有止盈/止损/失效条件"
    return False, "缺少退出计划"


def signal_sources(order: dict[str, Any]) -> set[str]:
    raw = order.get("signal_sources") or order.get("sources") or []
    if isinstance(raw, str):
        sources = {norm_text(x) for x in re.split(r"[,|/ ]+", raw) if norm_text(x)}
    elif isinstance(raw, list):
        sources = {norm_text(x) for x in raw if norm_text(x)}
    else:
        sources = set()
    if float(order.get("price", 0) or 0) > 0:
        sources.add("binance_price")
    if float(order.get("lean_score", 0) or 0) > 0 or float(order.get("directional_usd", 0) or 0) > 0:
        sources.add("polymarket_whale")
    if order.get("strategy_script") or order.get("scenario") or order.get("thesis"):
        sources.add("strategy_script")
    if float(order.get("football_logic", 0) or 0) > 0 or float(order.get("script_confidence", 0) or 0) > 0:
        sources.add("football_logic")
    for kind in order.get("reason_kinds") or []:
        if norm_text(kind):
            sources.add(norm_text(kind))
    return sources


def multi_signal_check(order: dict[str, Any], policy: dict[str, Any]) -> tuple[bool, str]:
    guard = policy.get("auto_guard", {})
    if not bool(guard.get("require_multi_signal_confirmation", False)):
        return True, "未要求多信号确认"
    sources = signal_sources(order)
    if sources and sources <= {"liquidity", "volume", "binance_price"}:
        return False, "只有流动性/成交/价格异动，不能触发自动买入"
    min_sources = int(guard.get("min_signal_sources", 2) or 2)
    if len(sources) >= min_sources and "strategy_script" in sources:
        return True, "signals=" + ",".join(sorted(sources))
    return False, "信号不足或缺少剧本确认：signals=" + ",".join(sorted(sources))


def market_permission_check(order: dict[str, Any], policy: dict[str, Any]) -> tuple[bool, str]:
    """Market allowlist with a narrow specialty-script escape hatch.

    General auto trading still obeys allowed_markets/blocked_markets. Narrow
    markets such as exact_score may pass only when explicitly listed in
    specialty_allowed_markets and the order carries a named specialty script.
    """
    auto_allowed = policy.get("auto_allowed", {})
    allowed = set(auto_allowed.get("allowed_markets", []) or [])
    blocked = set(auto_allowed.get("blocked_markets", []) or [])
    specialty_allowed = set(auto_allowed.get("specialty_allowed_markets", []) or [])
    market_type = norm_text(order.get("market_type", ""))

    if market_type in allowed and market_type not in blocked:
        return True, f"market_type={market_type}"

    is_specialty = bool(order.get("specialty_script")) and bool(order.get("strategy_id") or order.get("strategy_script"))
    if is_specialty and market_type in specialty_allowed:
        return True, f"market_type={market_type} 专项剧本放行"

    if market_type in blocked:
        return False, f"market_type={market_type} 在 blocked_markets；需要专项剧本"
    return False, f"market_type={market_type} 不在 allowed_markets"


def run_pretrade_checks(order: dict[str, Any], policy: dict[str, Any], data_dir: Path, expected_outcome: str | None = None) -> list[dict[str, Any]]:
    auto_allowed = policy.get("auto_allowed", {})
    guard = policy.get("auto_guard", {})
    thresholds = policy.get("grade_thresholds", {})
    log = load_order_log(data_dir)

    market_type = order.get("market_type", "")
    price = float(order.get("price", 0))
    slippage = int(order.get("slippage_bps", 0))
    amount = float(order.get("amount_usdt", 0))
    match = order.get("match", "")
    token = order.get("token_id", "")
    grade = order.get("grade", "D")

    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": passed, "detail": detail})

    ledger_ok, ledger_detail = ledger_health_check(data_dir)
    add("0.事务账本", ledger_ok, ledger_detail)
    venue_ok, venue_detail = venue_identity_check(order)
    add("0b.venue-safe 身份", venue_ok, venue_detail)
    market_ok, market_detail = market_permission_check(order, policy)
    add("1.市场白名单", market_ok, market_detail)
    sem_ok, sem_detail = semantic_market_check(order, policy)
    add("1b.盘口语义确认", sem_ok, sem_detail)
    script_ok, script_detail = strategy_script_check(order, policy)
    add("1c.交易剧本", script_ok, script_detail)
    exit_ok, exit_detail = exit_plan_check(order, policy)
    add("1d.退出计划", exit_ok, exit_detail)
    multi_ok, multi_detail = multi_signal_check(order, policy)
    add("1e.多信号确认", multi_ok, multi_detail)
    add("2.选项一致", expected_outcome is None or expected_outcome == order.get("outcome"), f"outcome={order.get('outcome')}")
    add("3.追价上限", price <= float(order.get("price_cap", price)), f"price={price} cap={order.get('price_cap')}")
    max_auto_buy_price = guard.get("max_auto_buy_price")
    if max_auto_buy_price is not None:
        add("3b.自动买入价格上限", price <= float(max_auto_buy_price), f"price={price} max={max_auto_buy_price}")
    add("4.滑点限制", slippage <= int(guard.get("max_slippage_bps", 10000)), f"slippage_bps={slippage} max={guard.get('max_slippage_bps')}")
    max_order = guard.get("max_order_usdt")
    if max_order is not None:
        add("4b.单笔金额", amount <= float(max_order), f"amount={amount}U max={max_order}U")
    exposure_after = match_exposure(log, match) + amount
    add("5.单场敞口", exposure_after <= float(guard.get("max_match_exposure_usdt", 1e9)), f"after={exposure_after:.0f}U max={guard.get('max_match_exposure_usdt')}")
    dloss = daily_loss(log)
    add("6.当日亏损", dloss <= float(guard.get("max_daily_loss_usdt", 1e9)), f"daily_loss={dloss:.0f}U max={guard.get('max_daily_loss_usdt')}")
    dup, dup_detail = already_bought(log, match, token, order.get("outcome", ""), float(guard.get("cooldown_seconds", 0)))
    add("7.去重/冷却", not dup, dup_detail or "无重复")
    conflict, conflict_detail = _moneyline_yes_conflict(log, order)
    add("7b.互斥胜平负", not conflict, conflict_detail or "无互斥 Yes 持仓")
    late = float(thresholds.get("late_stage_price", 0.95))
    add("8.临结算极端价", price < late, f"price={price} late={late}")

    require_grade = guard.get("require_signal_grade", "")
    if require_grade:
        add("信号级别", GRADE_RANK.get(grade, -1) >= GRADE_RANK.get(require_grade, 99), f"grade={grade} require={require_grade}")
    if amount < 2:
        add("最小金额", False, f"amount={amount}U < 2U")
    return checks


def check_quote_fresh(quote: dict[str, Any], max_age_seconds: float | None = None) -> dict[str, Any]:
    expire = int(quote.get("expireAt", 0))
    now = int(time.time() * 1000)
    if expire <= now:
        return {"check": "9.报价未过期", "passed": False, "detail": f"expireAt={expire} now={now}"}
    if max_age_seconds is not None:
        if "_receivedAt" not in quote:
            return {
                "check": "9.报价本地年龄",
                "passed": False,
                "detail": "quote missing _receivedAt while max_age_seconds is enabled",
            }
        received = int(quote.get("_receivedAt", 0))
        age_s = max(0.0, (now - received) / 1000.0)
        if age_s > max_age_seconds:
            return {
                "check": "9.报价本地年龄",
                "passed": False,
                "detail": f"age={age_s:.1f}s max={max_age_seconds:.1f}s",
            }
        return {
            "check": "9.报价新鲜",
            "passed": True,
            "detail": f"expireAt={expire} age={age_s:.1f}s max={max_age_seconds:.1f}s",
        }
    return {"check": "9.报价未过期", "passed": True, "detail": f"expireAt={expire} now={now}"}


def all_passed(checks: list[dict[str, Any]]) -> bool:
    return all(c["passed"] for c in checks)


def print_checks(checks: list[dict[str, Any]]) -> None:
    for c in checks:
        mark = "通过" if c["passed"] else "拦截"
        print(f"  [{mark}] {c['check']}: {c['detail']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a trade plan against the risk guard.")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    args = parser.parse_args()

    policy = load_policy(args.policy)
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    orders = plan.get("orders", [])
    if not orders:
        print("计划中没有订单。")
        return 0

    blocked_any = False
    for order in orders:
        order.setdefault("match", plan.get("match", ""))
        checks = run_pretrade_checks(order, policy, args.data_dir, expected_outcome=order.get("outcome"))
        ok = all_passed(checks)
        blocked_any = blocked_any or not ok
        print(f"\n{order['outcome']}（{order['market_type']}）{order['amount_usdt']}U @ {order['price']} -> {'放行' if ok else '拦截'}")
        print_checks(checks)
    return 1 if blocked_any else 0


if __name__ == "__main__":
    raise SystemExit(main())
