#!/usr/bin/env python3
"""Automatic real SELL manager using live Binance SELL quotes.

It reads local BUY records, requests a small live SELL quote per open token,
then sells only when the quoted exit price hits take-profit or stop-loss rules.
No time-based selling.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from auto_trade_guard import check_quote_fresh, load_order_log  # noqa: E402
from binance_common import load_env, load_policy, skill_root, wei_to_usdt  # noqa: E402
from binance_get_quote import get_quote  # noqa: E402
from jc_football_ev.domain import derive_idempotency_key  # noqa: E402
from jc_football_ev.ledger import ExecutionLedger, LedgerError  # noqa: E402
from jc_football_ev.sell_plan import (  # noqa: E402
    bind_rule_to_position,
    rule_token_ids,
    validate_sell_plan_rules,
)
from sync_manual_positions import fetch_positions, sync_manual_positions  # noqa: E402

try:  # pragma: no cover - network path, pure tests can run without it
    from fetch_live_score import get_matches, match_filter
except Exception:  # pragma: no cover
    get_matches = None  # type: ignore
    match_filter = None  # type: ignore


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def shares_from_cost(amount_usdt: float, avg_price: float) -> float:
    return round(amount_usdt / avg_price, 6) if avg_price > 0 else 0.0


def sold_pct(log: list[dict[str, Any]], token_id: str, buy_amount: float) -> float:
    if buy_amount <= 0:
        return 0.0
    sold_basis = 0.0
    for row in log:
        if row.get("token_id") != token_id:
            continue
        if row.get("side") == "SELL_META" and row.get("status") == "meta":
            sold_basis += parse_float(row.get("sold_cost_basis_usdt"))
        elif row.get("side") == "SELL" and row.get("status") in {"sold", "filled"}:
            sold_basis += parse_float(
                row.get("sold_cost_basis_usdt")
                or row.get("amount_usdt")
                or parse_float(row.get("shares")) * parse_float(row.get("price"))
            )
    return min(100.0, sold_basis / buy_amount * 100.0)


def open_buys(log: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    seen_tokens: set[str] = set()
    active_status = {"placed", "open"}
    for row in log:
        if row.get("status") not in active_status or row.get("side") == "SELL":
            continue
        token_id = str(row.get("token_id") or "")
        if not token_id or token_id in seen_tokens:
            continue
        if sold_pct(log, str(row.get("token_id")), parse_float(row.get("amount_usdt"))) >= 99:
            continue
        out.append(row)
        seen_tokens.add(token_id)
    return out


def is_manual_position(row: dict[str, Any]) -> bool:
    return row.get("source") == "manual_position_sync" or row.get("mode") == "manual"


def live_position_map(env: dict[str, str], *, fail_closed: bool = False) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        for pos in fetch_positions(env):
            token_id = str(pos.get("tokenId") or "")
            if token_id and str(pos.get("positionStatus") or "").upper() in {"OPEN", ""}:
                out[token_id] = pos
    except Exception as exc:  # noqa: BLE001
        if fail_closed:
            raise RuntimeError(f"position sync failed (fail-closed): {exc}") from exc
        print(f"[auto-sell] position sync skipped: {exc}", flush=True)
    return out


def parse_execution_result(stdout: str) -> dict[str, Any] | None:
    for line in stdout.splitlines():
        if line.startswith("EXECUTION_RESULT="):
            try:
                return json.loads(line[len("EXECUTION_RESULT=") :])
            except json.JSONDecodeError:
                return None
    return None


def sell_succeeded(rc: int, stdout: str) -> bool:
    parsed = parse_execution_result(stdout)
    if parsed:
        return bool(parsed.get("ok")) or str(parsed.get("status")) in {
            "filled",
            "acknowledged",
            "paper",
            "monitor_only",
        }
    return rc == 0


def run_real_sell(
    scripts_dir: Path,
    *,
    buy: dict[str, Any],
    sell_rule: dict[str, Any] | None,
    shares: float,
    reason: str,
    stage: str,
) -> tuple[int, str]:
    token_id = str(buy.get("token_id") or "")
    outcome = str(buy.get("outcome") or "")
    match = str(buy.get("match") or "")
    rule_id = str((sell_rule or {}).get("rule_id") or (sell_rule or {}).get("id") or "")
    position_id = str((sell_rule or {}).get("position_id") or buy.get("position_id") or "")
    strategy_instance_id = str(
        (sell_rule or {}).get("strategy_instance_id") or buy.get("strategy_instance_id") or "auto_sell_manager"
    )
    approval_hash = str((sell_rule or {}).get("approval_hash") or "")
    expires_at = (sell_rule or {}).get("expires_at") or int(time.time() * 1000) + 300_000
    min_net_exit_price = parse_float((sell_rule or {}).get("min_net_exit_price"), 0.0)
    max_executions = int(parse_float((sell_rule or {}).get("max_executions"), 1))
    idempotency_key = derive_idempotency_key(
        {
            "rule_id": rule_id,
            "token_id": token_id,
            "position_id": position_id,
            "shares": round(shares, 6),
            "reason": reason,
            "stage": stage,
        },
        namespace="sell-plan",
    )
    cmd = [
        sys.executable,
        str(scripts_dir / "binance_place_order.py"),
        "--mode",
        "auto_guarded",
        "--venue",
        "binance",
        "--sell-token-id",
        token_id,
        "--sell-shares",
        str(shares),
        "--sell-outcome",
        outcome,
        "--sell-match",
        match,
        "--sell-reason",
        reason,
        "--position-id",
        position_id,
        "--strategy-instance-id",
        strategy_instance_id,
        "--approval-hash",
        approval_hash,
        "--intent-expires-at",
        str(expires_at),
        "--idempotency-key",
        idempotency_key,
        "--min-net-exit-price",
        str(min_net_exit_price),
        "--max-executions",
        str(max_executions),
        "--allow-real-sell",
    ]
    if rule_id:
        cmd.extend(["--sell-plan-rule-id", rule_id])
    if stage:
        cmd.extend(["--sell-plan-stage", stage])
    proc = subprocess.run(
        cmd,
        cwd=str(scripts_dir),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def run_reverse_buy(scripts_dir: Path, data_dir: Path, order: dict[str, Any]) -> tuple[int, str]:
    runtime_dir = data_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    plan_path = runtime_dir / f"reverse_buy_{int(time.time() * 1000)}_{norm_key(order.get('token_id'))[:12]}.json"
    plan = {
        "match": order.get("match"),
        "mode": "auto_guarded",
        "orders": [order],
    }
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(scripts_dir / "binance_place_order.py"),
            "--plan",
            str(plan_path),
            "--mode",
            "auto_guarded",
            "--allow-real-reverse-buy",
        ],
        cwd=str(scripts_dir),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def build_reverse_order(
    reverse: dict[str, Any],
    buy: dict[str, Any],
    sell_token_id: str,
    sell_profit_usdt: float,
    policy: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    if str(reverse.get("mode") or "").lower() != "auto_guarded":
        return None, "reverse mode is not auto_guarded"
    token_id = str(reverse.get("token_id") or "")
    if not token_id:
        return None, "reverse token_id missing"
    pos = policy.get("position_management", {})
    min_profit = parse_float(reverse.get("min_profit_usdt"), parse_float(pos.get("reverse_buy_min_profit_usdt"), 5.0))
    if sell_profit_usdt < min_profit:
        return None, f"profit {sell_profit_usdt:.2f}U < min {min_profit:.2f}U"
    max_usdt = parse_float(reverse.get("max_usdt"), parse_float(pos.get("reverse_buy_max_usdt"), 20.0))
    fraction = parse_float(reverse.get("profit_fraction"), parse_float(pos.get("reverse_buy_profit_fraction"), 0.35))
    amount = min(max_usdt, max(0.0, sell_profit_usdt * fraction))
    if amount < 2.0:
        return None, f"reverse amount {amount:.2f}U < 2U"
    price = parse_float(reverse.get("price"), parse_float(reverse.get("price_cap"), 0.0))
    order = {
        "match": buy.get("match"),
        "token_id": token_id,
        "outcome": reverse.get("outcome"),
        "market_type": reverse.get("market_type"),
        "market_title": reverse.get("market_title"),
        "amount_usdt": round(amount, 2),
        "price": price,
        "price_cap": parse_float(reverse.get("price_cap"), price or 0.90),
        "slippage_bps": int(policy.get("quote_defaults", {}).get("default_slippage_bps", 200)),
        "grade": "A",
        "source": "reverse_after_sell",
        "trigger_sell_token_id": sell_token_id,
        "strategy_id": "sell_plan_reverse_after_profit",
        "strategy_script": "盈利卖出后用利润小部分买回主剧本，不创建第一笔仓位",
        "specialty_script": True,
        "exit_plan": "由 active sell plan 托管止盈/时间退出；reverse buy 不放大本金",
        "signal_sources": ["sell_plan", "binance_price", "strategy_script", "football_logic"],
        "reason": reverse.get("reason"),
    }
    return order, f"reverse amount {amount:.2f}U from profit {sell_profit_usdt:.2f}U"


def quote_exit_price(env: dict[str, str], policy: dict[str, Any], token_id: str, probe_shares: float) -> tuple[float, dict[str, Any]]:
    qd = policy.get("quote_defaults", {})
    quote = get_quote(
        env,
        token_id,
        "SELL",
        probe_shares,
        qd.get("order_type", "MARKET"),
        int(qd.get("default_slippage_bps", 200)),
        str(qd.get("chain_id", "56")),
        int(qd.get("fee_rate_bps", 200)),
        str(env.get("BINANCE_FUNDING_SOURCE", qd.get("funding_source", "MPC"))),
        None,
    )
    max_age = policy.get("executor", {}).get("quote_max_age_seconds")
    fresh = check_quote_fresh(quote, float(max_age) if max_age is not None else 8.0)
    if not fresh["passed"]:
        raise RuntimeError(f"stale SELL quote: {fresh['detail']}")
    amount_out = wei_to_usdt(quote.get("amountOut"))
    return (amount_out / probe_shares if probe_shares > 0 else 0.0), quote


def target_sell_pct(
    avg: float,
    current: float,
    sold: float,
    live_policy: dict[str, Any],
    *,
    stop_confirmed: bool = True,
    disable_take_profit: bool = False,
    disable_stop_loss: bool = False,
    stop_mult_override: float | None = None,
) -> tuple[float, str]:
    ladder = live_policy.get("take_profit_ladder", {})
    stop = live_policy.get("stop_loss", {})
    if current <= 0 or avg <= 0:
        return 0.0, "no valid price"
    stop_mult = stop_mult_override if stop_mult_override and stop_mult_override > 0 else parse_float(stop.get("avg_price_mult"), 0.70)
    if not disable_stop_loss and current <= avg * stop_mult:
        if not stop_confirmed:
            return 0.0, f"stop-watch {current:.3f} <= {avg:.3f}*{stop_mult:.2f}（等待连续确认）"
        return 100.0 - sold, f"stop-loss {current:.3f} <= {avg:.3f}*{stop_mult:.2f}"
    if disable_take_profit:
        if disable_stop_loss:
            return 0.0, f"hold tp/sl disabled current={current:.3f} avg={avg:.3f} sold={sold:.1f}%"
        return 0.0, f"hold tp disabled current={current:.3f} avg={avg:.3f} sold={sold:.1f}%"
    if current >= parse_float(ladder.get("tp3_price_gte"), 0.90):
        return 100.0 - sold, f"tp3 price {current:.3f}"
    if current >= avg * parse_float(ladder.get("tp2_mult"), 1.7) and sold < parse_float(ladder.get("tp1_sell_pct"), 30) + parse_float(ladder.get("tp2_sell_pct"), 30):
        return parse_float(ladder.get("tp2_sell_pct"), 30), f"tp2 {current:.3f} >= {avg:.3f}*{parse_float(ladder.get('tp2_mult'), 1.7):.2f}"
    if current >= avg * parse_float(ladder.get("tp1_mult"), 1.4) and sold < parse_float(ladder.get("tp1_sell_pct"), 30):
        return parse_float(ladder.get("tp1_sell_pct"), 30), f"tp1 {current:.3f} >= {avg:.3f}*{parse_float(ladder.get('tp1_mult'), 1.4):.2f}"
    return 0.0, f"hold current={current:.3f} avg={avg:.3f} sold={sold:.1f}%"


def stop_breach_count(history: dict[str, Any], token_id: str, avg: float, current: float, live_policy: dict[str, Any]) -> int:
    stop = live_policy.get("stop_loss", {})
    threshold = avg * parse_float(stop.get("avg_price_mult"), 0.70)
    key = str(token_id)
    prev = int(history.get(key, 0) or 0)
    if current <= threshold:
        history[key] = prev + 1
    else:
        history[key] = 0
    return int(history.get(key, 0) or 0)


def mechanical_stop_allowed(buy: dict[str, Any]) -> bool:
    """Require an explicit sell mandate before full mechanical stop-loss."""
    if bool(buy.get("allow_mechanical_stop")) or bool(buy.get("stop_loss_managed")):
        return True
    text = " ".join(str(buy.get(k, "")) for k in ("exit_plan", "stop_loss", "invalidation", "management_policy")).lower()
    return "mechanical_stop=true" in text or "allow mechanical stop" in text


def norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def load_sell_plan(path: Path | None, *, require_contract: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    """Load cloud sell-only mandates with optional hard-contract validation."""
    if not path or not path.exists():
        return [], []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [], [f"invalid JSON {path}: {exc}"]
    rules = payload.get("rules", payload if isinstance(payload, list) else [])
    if not isinstance(rules, list):
        return [], ["sell plan rules must be a list"]
    enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled", True)]
    return validate_sell_plan_rules(enabled, require_contract=require_contract)


def infer_sell_plan_stage(reason: str) -> str:
    text = str(reason or "").lower()
    if "scoreline impossible" in text:
        return "invalidation"
    if "sell-plan target" in text:
        return "target"
    if "sell-plan goal-exit" in text or "sell-plan forced goal-exit" in text:
        return "event_exit"
    if "sell-plan time-exit" in text:
        return "time_exit"
    return ""


def sell_plan_stage_counts(
    ledger: ExecutionLedger | None,
    log: list[dict[str, Any]],
    token_id: str,
    rule_id: str,
) -> dict[str, int]:
    if ledger is not None and ledger.path.exists():
        counts = ledger.sell_plan_stage_counts(token_id, rule_id)
        if counts:
            return counts
    counts: dict[str, int] = {}
    if not token_id or not rule_id:
        return counts
    for row in log:
        if row.get("side") != "SELL_META" or row.get("status") != "meta":
            continue
        if str(row.get("token_id") or "") != token_id:
            continue
        if str(row.get("sell_plan_rule_id") or "") != rule_id:
            continue
        stage = str(row.get("sell_plan_stage") or infer_sell_plan_stage(str(row.get("reason") or "")))
        if not stage:
            continue
        counts[stage] = counts.get(stage, 0) + 1
    return counts


def _listify(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    return [str(value)] if str(value).strip() else []


def find_sell_rule(
    buy: dict[str, Any],
    rules: list[dict[str, Any]],
    *,
    strict: bool = False,
) -> dict[str, Any] | None:
    """Match a position to a sell rule. Strict mode requires exact token_id binding."""
    token = str(buy.get("token_id") or "")
    match = norm_key(buy.get("match"))
    outcome = norm_key(buy.get("outcome"))
    market_type = norm_key(buy.get("market_type"))
    for rule in rules:
        token_ids = set(rule_token_ids(rule))
        if token and token_ids and token in token_ids:
            return rule
        if strict:
            continue
        rule_match = norm_key(rule.get("match"))
        if rule_match and match and rule_match != match:
            continue
        managed_types = {norm_key(x) for x in _listify(rule.get("managed_market_types"))}
        if managed_types and market_type not in managed_types:
            continue
        managed_outcomes = {norm_key(x) for x in _listify(rule.get("managed_outcomes"))}
        if managed_outcomes and outcome in managed_outcomes:
            return rule
        patterns = [norm_key(x) for x in _listify(rule.get("outcome_patterns"))]
        if patterns and any(p and p in outcome for p in patterns):
            return rule
    return None


def parse_minute_text(value: Any) -> int:
    nums = re.findall(r"\d+", str(value or ""))
    if not nums:
        return 0
    total = int(nums[0])
    if "+" in str(value) and len(nums) > 1:
        total += int(nums[1])
    return total


def score_total(score: dict[str, Any] | None) -> int:
    if not score:
        return 0
    return int(score.get("home_score") or 0) + int(score.get("away_score") or 0)


def target_score_from_text(*values: Any) -> tuple[int, int] | None:
    for value in values:
        if isinstance(value, list):
            found = target_score_from_text(*value)
            if found:
                return found
            continue
        text = str(value or "")
        match = re.search(r"\b(\d+)\s*(?:-|:)\s*(\d+)\b", text)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def scoreline_impossible(target: tuple[int, int] | None, live_score: dict[str, Any] | None) -> bool:
    if not target or not live_score:
        return False
    home_now = int(live_score.get("home_score") or 0)
    away_now = int(live_score.get("away_score") or 0)
    home_target, away_target = target
    return home_now > home_target or away_now > away_target or (home_now + away_now) > (home_target + away_target)


def scoreline_invalidation_reason(
    buy: dict[str, Any],
    rule: dict[str, Any] | None,
    live_score: dict[str, Any] | None,
) -> str:
    if not rule or not live_score:
        return ""
    enabled = bool(
        rule.get("sell_when_scoreline_impossible")
        or rule.get("scoreline_invalidation")
        or rule.get("invalidate_on_scoreline")
    )
    if not enabled:
        return ""
    target = target_score_from_text(
        rule.get("expected_score"),
        rule.get("target_score"),
        buy.get("market_title"),
        buy.get("outcome"),
        rule.get("managed_outcomes"),
        rule.get("outcome_patterns"),
    )
    if not scoreline_impossible(target, live_score):
        return ""
    return (
        f"scoreline impossible target={target[0]}-{target[1]} "
        f"live={live_score.get('home_score')}-{live_score.get('away_score')}"
    )


def target_sell_pct_from_plan(
    avg: float,
    current: float,
    sold: float,
    rule: dict[str, Any] | None,
    live_score: dict[str, Any] | None = None,
    stage_counts: dict[str, int] | None = None,
) -> tuple[float, str]:
    """Sell-plan override for scoreline scalp/manual mandates.

    This is intentionally sell-only. reverse_after_sell in the rule is logged as
    a recommendation after a successful sell; it never places a BUY.
    """
    if not rule or avg <= 0 or current <= 0:
        return 0.0, ""
    stage_counts = stage_counts or {}
    max_cum_sell_pct = parse_float(rule.get("max_cum_sell_pct"), 100.0)
    max_cum_sell_pct = min(100.0, max(0.0, max_cum_sell_pct))
    remaining_pct = max(0.0, max_cum_sell_pct - sold)
    sell_pct = min(remaining_pct, parse_float(rule.get("sell_pct"), 100.0))
    if sell_pct <= 0:
        return 0.0, f"sell-plan max cumulative sell reached ({sold:.1f}% >= {max_cum_sell_pct:.1f}%)"

    target_price = parse_float(rule.get("target_exit_price"), 0.0)
    target_mult = parse_float(rule.get("target_profit_mult"), 0.0)
    if target_price <= 0 and target_mult > 0:
        target_price = avg * target_mult
    if target_price > 0 and current >= target_price:
        if not bool(rule.get("repeat_target_hit")) and stage_counts.get("target", 0) > 0:
            return 0.0, f"sell-plan target already executed current={current:.3f} target={target_price:.3f}"
        return sell_pct, f"sell-plan target {current:.3f} >= {target_price:.3f}"

    event_exit = rule.get("event_exit") if isinstance(rule.get("event_exit"), dict) else {}
    if event_exit.get("on_any_goal") and score_total(live_score) > 0:
        if not bool(rule.get("repeat_event_exit")) and stage_counts.get("event_exit", 0) > 0:
            return 0.0, "sell-plan goal-exit already executed"
        min_mult = parse_float(event_exit.get("min_event_profit_mult"), 1.05)
        if current >= avg * min_mult:
            return sell_pct, (
                f"sell-plan goal-exit score={live_score.get('home_score')}-{live_score.get('away_score')} "
                f"price {current:.3f} >= entry {avg:.3f}*{min_mult:.2f}"
            )
        if event_exit.get("sell_on_goal_even_without_profit"):
            return sell_pct, (
                f"sell-plan forced goal-exit score={live_score.get('home_score')}-{live_score.get('away_score')} "
                f"price {current:.3f}"
            )
        return 0.0, (
            f"sell-plan goal seen but price {current:.3f} < entry {avg:.3f}*{min_mult:.2f}; wait/alert"
        )

    minute = parse_minute_text((live_score or {}).get("minute"))
    time_exit_minute = int(parse_float(rule.get("time_exit_minute"), 0))
    if time_exit_minute > 0 and minute >= time_exit_minute:
        if not bool(rule.get("repeat_time_exit")) and stage_counts.get("time_exit", 0) > 0:
            return 0.0, f"sell-plan time-exit already executed at {time_exit_minute}'"
        min_mult = parse_float(rule.get("min_time_exit_mult"), 1.02)
        if current >= avg * min_mult:
            return sell_pct, f"sell-plan time-exit {minute}' price {current:.3f} >= entry {avg:.3f}*{min_mult:.2f}"
        return 0.0, f"sell-plan time watch {minute}' price {current:.3f} < entry {avg:.3f}*{min_mult:.2f}"

    detail = f"sell-plan hold current={current:.3f}"
    if target_price > 0:
        detail += f" target={target_price:.3f}"
    if live_score:
        detail += f" score={live_score.get('home_score')}-{live_score.get('away_score')}"
    return 0.0, detail


def fetch_scoreboard_if_needed(rules: list[dict[str, Any]], score_date: str | None) -> list[dict[str, Any]]:
    if not rules or get_matches is None:
        return []
    needs_score = any(
        isinstance(r.get("event_exit"), dict) or parse_float(r.get("time_exit_minute"), 0) > 0
        for r in rules
    )
    if not needs_score:
        return []
    try:
        matches, used, errors = get_matches("auto", "fifa.world", score_date, 10)  # type: ignore[misc]
        if errors:
            print(f"[auto-sell] live score source={used} warnings={errors[:2]}", flush=True)
        return matches or []
    except Exception as exc:  # noqa: BLE001
        print(f"[auto-sell] live score unavailable: {exc}", flush=True)
        return []


def pick_live_score(match_name: str, scoreboard: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not scoreboard or match_filter is None:
        return None
    query = str(match_name or "").replace(" vs. ", " ").replace(" vs ", " ")
    try:
        targets = match_filter(scoreboard, query, None)  # type: ignore[misc]
    except Exception:
        return None
    return targets[0] if targets else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto SELL manager using live SELL quotes.")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=45)
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--live-policy", type=Path, default=skill_root() / "templates" / "live_trade_policy.yaml")
    parser.add_argument("--allow-real-sell", action="store_true")
    parser.add_argument("--max-sells-per-cycle", type=int, default=2)
    parser.add_argument("--probe-shares", type=float, default=2.0)
    parser.add_argument("--sell-plan", type=Path, default=skill_root() / "data" / "cloud_sell_plans" / "active_sell_plan.json")
    parser.add_argument("--score-date", help="YYYYMMDD for live-score lookup when sell-plan has event exits")
    parser.add_argument("--allow-real-reverse-buy", action="store_true", help="允许 sell-plan 盈利卖出后的小额反向 BUY；仍需 AUTO_REVERSE_BUY_ALLOW_REAL=1")
    args = parser.parse_args()

    scripts_dir = skill_root() / "scripts"
    policy = load_policy(args.policy)
    live_policy = load_policy(args.live_policy)
    env = load_env(None)
    stop_history: dict[str, Any] = {}

    def cycle() -> None:
        require_contract = bool(args.allow_real_sell)
        sell_rules, plan_errors = load_sell_plan(args.sell_plan, require_contract=require_contract)
        if plan_errors:
            for err in plan_errors:
                print(f"[auto-sell] sell plan blocked: {err}", flush=True)
            if require_contract:
                return
        scoreboard = fetch_scoreboard_if_needed(sell_rules, args.score_date)
        ledger = ExecutionLedger.for_data_dir(args.data_dir)
        try:
            ledger.migrate()
        except (LedgerError, OSError) as exc:
            print(f"[auto-sell] ledger unavailable (fail-closed): {exc}", flush=True)
            return
        try:
            imported = sync_manual_positions(args.data_dir, env)
            if imported:
                print(f"[auto-sell] imported manual positions: {len(imported)}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[auto-sell] manual sync failed (fail-closed): {exc}", flush=True)
            if args.allow_real_sell:
                return
        try:
            live_positions = live_position_map(env, fail_closed=args.allow_real_sell)
        except RuntimeError as exc:
            print(f"[auto-sell] {exc}", flush=True)
            return
        log = load_order_log(args.data_dir)
        pos_mgmt = policy.get("position_management", {})
        allow_bot_sell = bool(pos_mgmt.get("auto_sell_bot_positions", True))
        allow_manual_sell = bool(pos_mgmt.get("auto_sell_manual_positions", False))
        manual_requires_exit = bool(pos_mgmt.get("manual_trustee_requires_exit_plan", True))
        manual_requires_stop = bool(pos_mgmt.get("manual_trustee_requires_explicit_stop", True))
        stop_cfg = live_policy.get("stop_loss", {})
        min_stop_confirmations = int(stop_cfg.get("min_confirmations", 2) or 2)
        sells = 0
        for buy in open_buys(log):
            if sells >= args.max_sells_per_cycle:
                break
            token_id = str(buy.get("token_id"))
            avg = parse_float(buy.get("price"))
            amount = parse_float(buy.get("amount_usdt"))
            live_pos = live_positions.get(token_id, {})
            live_shares = parse_float(live_pos.get("shares"), parse_float(buy.get("shares")))
            if not token_id or avg <= 0 or amount <= 0:
                continue
            sell_rule = find_sell_rule(buy, sell_rules, strict=require_contract)
            if sell_rule and require_contract:
                bound, bind_detail = bind_rule_to_position(sell_rule, buy)
                if not bound:
                    print(f"[auto-sell] blocked {buy.get('match')} {buy.get('outcome')}: {bind_detail}", flush=True)
                    continue
                rule_id = str(sell_rule.get("rule_id") or sell_rule.get("id") or "")
                max_exec = int(parse_float(sell_rule.get("max_executions"), 1))
                if ledger.count_rule_executions(rule_id) >= max_exec:
                    print(
                        f"[auto-sell] blocked {buy.get('match')} {buy.get('outcome')}: "
                        f"max_executions reached ({max_exec})",
                        flush=True,
                    )
                    continue
            live_score = pick_live_score(str(buy.get("match", "")), scoreboard) if sell_rule else None
            invalidation_reason = scoreline_invalidation_reason(buy, sell_rule, live_score)
            stage_counts = sell_plan_stage_counts(
                ledger,
                log,
                token_id,
                str((sell_rule or {}).get("rule_id") or (sell_rule or {}).get("id") or ""),
            )
            if live_positions and live_shares <= 0:
                print(f"[auto-sell] skip no live shares {buy.get('match')} {buy.get('outcome')}", flush=True)
                continue
            if not is_manual_position(buy) and not allow_bot_sell:
                print(
                    f"[auto-sell] bot alert-only {buy.get('match')} {buy.get('outcome')} "
                    "（position_management.auto_sell_bot_positions=false）",
                    flush=True,
                )
                continue
            plan_authorizes_manual = bool(sell_rule and sell_rule.get("management_authorized"))
            if is_manual_position(buy) and not allow_manual_sell and not plan_authorizes_manual:
                print(
                    f"[auto-sell] manual alert-only {buy.get('match')} {buy.get('outcome')} "
                    "（手动仓位默认不自动卖；需开启 position_management.auto_sell_manual_positions）",
                    flush=True,
                )
                continue
            if is_manual_position(buy) and (allow_manual_sell or plan_authorizes_manual):
                has_exit = bool(buy.get("exit_plan") or buy.get("take_profit") or buy.get("stop_loss") or buy.get("invalidation"))
                has_stop = mechanical_stop_allowed(buy)
                if sell_rule:
                    has_exit = True
                    # A sell-plan can explicitly be take-profit/time-exit only.
                    # In that case do not require mechanical stop authorization,
                    # and later do not apply the global fallback stop-loss.
                    has_stop = has_stop or bool(sell_rule.get("allow_mechanical_stop")) or bool(sell_rule.get("disable_fallback_stop_loss"))
                if manual_requires_exit and not has_exit:
                    print(f"[auto-sell] manual trustee blocked {buy.get('match')} {buy.get('outcome')}: 缺少手动仓位退出计划", flush=True)
                    continue
                if manual_requires_stop and not has_stop:
                    print(f"[auto-sell] manual trustee blocked {buy.get('match')} {buy.get('outcome')}: 缺少明确机械止损授权", flush=True)
                    continue
            sold = sold_pct(log, token_id, amount)
            if invalidation_reason:
                remaining_pct = max(0.0, 100.0 - sold)
                pct = min(remaining_pct, parse_float((sell_rule or {}).get("invalidation_sell_pct"), 100.0))
                current = parse_float(live_pos.get("currentPrice"), 0.0)
                min_receive = parse_float((sell_rule or {}).get("min_liquidation_usdt"), 1.5)
                if current > 0 and live_shares * current < min_receive:
                    print(
                        f"[auto-sell] invalidated but uneconomic {buy.get('match')} {buy.get('outcome')} "
                        f"shares={live_shares:.4f} current={current:.4f} est={live_shares * current:.4f}U < {min_receive:.2f}U "
                        f"-> {invalidation_reason}",
                        flush=True,
                    )
                    continue
                reason = invalidation_reason
            else:
                try:
                    probe = min(args.probe_shares, shares_from_cost(max(2.0, amount * 0.1), avg), live_shares or args.probe_shares)
                    current, _quote = quote_exit_price(env, policy, token_id, probe)
                except Exception as exc:  # noqa: BLE001
                    print(f"[auto-sell] quote skipped {buy.get('match')} {buy.get('outcome')}: {exc}", flush=True)
                    continue
                pct, reason = target_sell_pct_from_plan(avg, current, sold, sell_rule, live_score, stage_counts)
            breaches = stop_breach_count(stop_history, token_id, avg, current, live_policy)
            stop_authorized = mechanical_stop_allowed(buy)
            if sell_rule and sell_rule.get("allow_mechanical_stop"):
                stop_authorized = True
            stop_confirmed = breaches >= min_stop_confirmations and stop_authorized
            if not invalidation_reason and pct <= 0:
                if sell_rule and sell_rule.get("disable_fallback_stop_loss"):
                    reason = reason + "；fallback stop disabled" if reason else "fallback stop disabled"
                else:
                    disable_fallback_tp = bool(sell_rule and sell_rule.get("disable_fallback_take_profit"))
                    disable_fallback_sl = bool(sell_rule and sell_rule.get("disable_fallback_stop_loss"))
                    stop_mult_override = None
                    if sell_rule:
                        parsed_stop_mult = parse_float(sell_rule.get("stop_loss_mult"), 0.0)
                        if parsed_stop_mult > 0:
                            stop_mult_override = parsed_stop_mult
                    fallback_pct, fallback_reason = target_sell_pct(
                        avg,
                        current,
                        sold,
                        live_policy,
                        stop_confirmed=stop_confirmed,
                        disable_take_profit=disable_fallback_tp,
                        disable_stop_loss=disable_fallback_sl,
                        stop_mult_override=stop_mult_override,
                    )
                    if not sell_rule or fallback_pct > 0:
                        pct, reason = fallback_pct, fallback_reason
            if breaches >= min_stop_confirmations and not stop_authorized and reason.startswith("stop-watch"):
                reason += "；缺少机械止损授权，仅提醒"
            print(f"[auto-sell] {buy.get('match')} {buy.get('outcome')} avg={avg:.3f} sell_quote={current:.3f} sold={sold:.1f}% -> {reason}", flush=True)
            if pct <= 0:
                continue
            sell_cost = amount * min(100.0, pct) / 100.0
            shares = shares_from_cost(sell_cost, avg)
            if live_shares > 0:
                shares = min(shares, round(live_shares * 0.995, 6))
            if shares <= 0:
                continue
            if not args.allow_real_sell:
                print("[auto-sell] blocked: missing --allow-real-sell", flush=True)
                continue
            stage = infer_sell_plan_stage(reason)
            rc, out = run_real_sell(
                scripts_dir,
                buy=buy,
                sell_rule=sell_rule,
                shares=shares,
                reason=reason,
                stage=stage,
            )
            print(f"[auto-sell] sell rc={rc}\n{out[-1200:]}", flush=True)
            if sell_succeeded(rc, out):
                estimated_revenue = shares * current
                estimated_cost = shares * avg
                estimated_profit = max(0.0, estimated_revenue - estimated_cost)
                reverse = (sell_rule or {}).get("reverse_after_sell")
                if isinstance(reverse, dict) and reverse:
                    reverse_order, reverse_reason = build_reverse_order(reverse, buy, token_id, estimated_profit, policy)
                    if reverse_order and args.allow_real_reverse_buy:
                        rrc, rout = run_reverse_buy(scripts_dir, args.data_dir, reverse_order)
                        print(f"[auto-sell] reverse buy rc={rrc}\n{rout[-1200:]}", flush=True)
                    else:
                        gate = "missing --allow-real-reverse-buy" if reverse_order else reverse_reason
                        print(f"[auto-sell] reverse BUY not executed: {gate}; signal={reverse}", flush=True)
                sells += 1
            elif str(parse_execution_result(out) or {}).get("status") == "unknown":
                print("[auto-sell] UNKNOWN response; query exchange before retry (no decrement fallback)", flush=True)

    if args.once or not args.watch:
        cycle()
        return 0
    while True:
        cycle()
        time.sleep(max(20, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
