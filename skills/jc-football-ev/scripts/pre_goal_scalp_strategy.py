#!/usr/bin/env python3
"""0-0 未进球前的平局/1:1 盘口短线策略。

策略目的：把"强队胜率 + 进球/奖项动机"转成可审计的专项剧本，而不是让
exact_score 伪装成普通 moneyline 自动买。默认只产出候选意图；真钱执行仍需
外层 trade_mode / pre-trade guard / 手动授权。

核心假设：
  - 当前必须是 0-0，且处于开场后较早阶段。
  - 强队确实有较高胜率，同时有明确进球动机证据（奖项、净胜球、必须争胜等）。
  - 买入的是"无进球时间价值"：draw 或 1:1 价格在短时间无进球时上升。
  - 任意进球都会推翻该短线剧本；目标是进球前达到目标价就卖，不拿去结算。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_common import load_policy, skill_root  # noqa: E402
from inplay_fair_value import fair_snapshot, remaining_lambda, score_distribution  # noqa: E402


STRATEGY_ID = "pre_goal_draw_scoreline_scalp"


def clamp01(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(v):
        return default
    return max(0.0, min(1.0, v))


def num(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) else v


def motivation_score(snapshot: dict[str, Any]) -> tuple[float, list[str]]:
    """Return scoring-motivation score and evidence labels.

    The strategy does not invent award/trophy context. Callers must pass either
    scoring_motivation_score or component evidence. Missing evidence means no
    actionable trade.
    """
    explicit = snapshot.get("scoring_motivation_score")
    evidence = [str(x) for x in snapshot.get("motivation_evidence") or [] if str(x).strip()]
    if explicit is not None:
        score = clamp01(explicit)
        return score, evidence or ["explicit_scoring_motivation_score"]

    components = {
        "golden_boot_motivation": 0.25,
        "trophy_motivation": 0.20,
        "goal_difference_need": 0.20,
        "must_win": 0.15,
        "attacking_lineup": 0.10,
        "favorite_needs_margin": 0.10,
    }
    score = 0.0
    used: list[str] = []
    for key, weight in components.items():
        if key in snapshot:
            value = clamp01(snapshot.get(key))
            score += value * weight
            if value > 0:
                used.append(key)
    return clamp01(score), evidence + used


def scoreline_prob(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    target_home: int,
    target_away: int,
    match_minutes: int,
    max_goals: int,
) -> float:
    lam_h = remaining_lambda(home_lambda, minute, match_minutes)
    lam_a = remaining_lambda(away_lambda, minute, match_minutes)
    dist = score_distribution(home_score, away_score, lam_h, lam_a, max_goals)
    return float(dist["scoreline"].get((target_home, target_away), 0.0))


def any_goal_risk(
    minute: int,
    horizon_minutes: int,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int,
) -> float:
    """Probability that at least one goal arrives during the intended hold window."""
    horizon = max(0, min(horizon_minutes, match_minutes - minute))
    if horizon <= 0 or match_minutes <= 0:
        return 0.0
    lam = (home_lambda + away_lambda) * (horizon / match_minutes)
    return 1.0 - math.exp(-lam)


def _market(snapshot: dict[str, Any], key: str) -> dict[str, Any]:
    markets = snapshot.get("markets") or {}
    raw = markets.get(key) or snapshot.get(key) or {}
    return raw if isinstance(raw, dict) else {}


def _price(leg: dict[str, Any]) -> float:
    return num(leg.get("price") or leg.get("last_price") or leg.get("mid"), 0.0)


def _liquidity(leg: dict[str, Any]) -> float | None:
    if "liquidity_usdt" in leg:
        return num(leg.get("liquidity_usdt"), 0.0)
    if "liquidity" in leg:
        return num(leg.get("liquidity"), 0.0)
    return None


def _candidate(
    key: str,
    leg: dict[str, Any],
    market_type: str,
    fair_now: float,
    fair_later: float,
    policy: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    price = _price(leg)
    if price <= 0:
        return None, f"{key}: 缺少市场价"

    min_liq = num(policy.get("min_liquidity_usdt"), 0.0)
    liq = _liquidity(leg)
    if liq is None:
        return None, f"{key}: 缺少流动性数据"
    if liq < min_liq:
        return None, f"{key}: 流动性 {liq:.0f}U < {min_liq:.0f}U"

    cap_key = "max_price_exact_1_1" if key == "exact_1_1" else "max_price_draw"
    cap = num(policy.get(cap_key), 1.0)
    if price > cap:
        return None, f"{key}: 价格 {price:.3f} > 上限 {cap:.3f}"

    target_discount = num(policy.get("target_fair_discount"), 0.97)
    target_price = min(num(policy.get("hard_take_profit_price"), 0.95), fair_later * target_discount)
    min_gain = num(policy.get("min_target_gain_pct"), 0.10)
    gain = (target_price - price) / price
    if gain < min_gain:
        return None, f"{key}: 目标涨幅 {gain*100:.1f}% < {min_gain*100:.1f}%"

    odds = 1.0 / price
    return {
        "key": key,
        "market_type": market_type,
        "price": round(price, 4),
        "fair_now": round(fair_now, 4),
        "fair_later_no_goal": round(fair_later, 4),
        "target_exit_price": round(target_price, 4),
        "projected_gain_pct": round(gain * 100, 2),
        "odds": round(odds, 2),
        "liquidity_usdt": round(liq, 2),
        "token_id": leg.get("token_id") or leg.get("clob_token_id") or "",
        "outcome": leg.get("outcome") or ("1:1 Yes" if key == "exact_1_1" else "Draw Yes"),
        "market_title": leg.get("market_title") or ("1:1" if key == "exact_1_1" else "Draw"),
        "topic_title": leg.get("topic_title") or "",
        "topic_question": leg.get("topic_question") or "",
    }, "ok"


def evaluate_pre_goal_scalp(snapshot: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate a 0-0 pre-goal draw/1:1 scalp candidate.

    Returns a machine-readable decision. decision["orders"] is either empty or
    contains one BUY intent compatible with the existing trade-plan schema.
    """
    cfg = policy or {}
    if not bool(cfg.get("enabled", True)):
        return {"strategy_id": STRATEGY_ID, "verdict": "disabled", "orders": [], "reasons": ["策略未启用"]}

    match = str(snapshot.get("match") or "")
    home_score = int(num(snapshot.get("home_score"), 0))
    away_score = int(num(snapshot.get("away_score"), 0))
    minute = int(num(snapshot.get("minute"), 0))
    reasons: list[str] = []

    if bool(cfg.get("require_score_0_0", True)) and (home_score != 0 or away_score != 0):
        return {
            "strategy_id": STRATEGY_ID,
            "verdict": "exit_existing",
            "orders": [],
            "exit_signal": {
                "action": "SELL",
                "reason": "任意进球/比分非 0-0，pre-goal 短线剧本失效；已有本策略仓位应离场或强提醒",
            },
            "reasons": [f"当前比分 {home_score}-{away_score}，不允许新买入"],
        }

    max_entry_minute = int(num(cfg.get("max_entry_minute"), 25))
    if minute > max_entry_minute:
        reasons.append(f"第 {minute}' > 入场上限 {max_entry_minute}'")

    favorite_win_prob = clamp01(snapshot.get("favorite_win_prob"))
    min_fav = num(cfg.get("min_favorite_win_prob"), 0.58)
    max_fav = num(cfg.get("max_favorite_win_prob"), 0.82)
    if favorite_win_prob < min_fav:
        reasons.append(f"强队胜率 {favorite_win_prob:.3f} < {min_fav:.3f}")
    if favorite_win_prob > max_fav:
        reasons.append(f"强队胜率 {favorite_win_prob:.3f} > {max_fav:.3f}，赔率通常已透支")

    motiv, evidence = motivation_score(snapshot)
    min_motiv = num(cfg.get("min_scoring_motivation"), 0.60)
    if motiv < min_motiv or not evidence:
        reasons.append(f"进球/奖项动机证据不足：score={motiv:.2f} < {min_motiv:.2f}")

    home_lambda = num(snapshot.get("home_lambda"), -1)
    away_lambda = num(snapshot.get("away_lambda"), -1)
    if home_lambda < 0 or away_lambda < 0:
        reasons.append("缺少 home_lambda / away_lambda，无法计算无进球 theta")

    match_minutes = int(num(cfg.get("match_minutes"), snapshot.get("match_minutes") or 90))
    max_goals = int(num(cfg.get("max_goals"), 10))
    horizon = int(num(cfg.get("target_horizon_minutes"), 8))
    goal_risk = any_goal_risk(minute, horizon, home_lambda, away_lambda, match_minutes) if home_lambda >= 0 and away_lambda >= 0 else 1.0
    max_goal_risk = num(cfg.get("max_goal_risk_before_exit"), 0.24)
    if goal_risk > max_goal_risk:
        reasons.append(f"{horizon} 分钟内任意进球风险 {goal_risk:.2%} > {max_goal_risk:.2%}")

    if reasons:
        return {
            "strategy_id": STRATEGY_ID,
            "verdict": "no_trade",
            "orders": [],
            "motivation_score": round(motiv, 3),
            "motivation_evidence": evidence,
            "goal_risk_before_exit": round(goal_risk, 4),
            "reasons": reasons,
        }

    now = fair_snapshot(home_score, away_score, minute, home_lambda, away_lambda, match_minutes, max_goals)
    later_minute = min(match_minutes, minute + horizon)
    later = fair_snapshot(home_score, away_score, later_minute, home_lambda, away_lambda, match_minutes, max_goals)
    p11_now = scoreline_prob(home_score, away_score, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
    p11_later = scoreline_prob(home_score, away_score, later_minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)

    candidates: list[dict[str, Any]] = []
    rejects: list[str] = []
    draw_c, draw_reason = _candidate(
        "draw", _market(snapshot, "draw"), "draw",
        float(now["prices"]["DRAW"]), float(later["prices"]["DRAW"]), cfg,
    )
    if draw_c:
        candidates.append(draw_c)
    else:
        rejects.append(draw_reason)
    exact_c, exact_reason = _candidate(
        "exact_1_1", _market(snapshot, "exact_1_1"), "exact_score",
        p11_now, p11_later, cfg,
    )
    if exact_c:
        candidates.append(exact_c)
    else:
        rejects.append(exact_reason)

    if not candidates:
        return {
            "strategy_id": STRATEGY_ID,
            "verdict": "no_trade",
            "orders": [],
            "motivation_score": round(motiv, 3),
            "motivation_evidence": evidence,
            "goal_risk_before_exit": round(goal_risk, 4),
            "fair": {
                "draw_now": round(float(now["prices"]["DRAW"]), 4),
                "draw_later_no_goal": round(float(later["prices"]["DRAW"]), 4),
                "score_1_1_now": round(p11_now, 4),
                "score_1_1_later_no_goal": round(p11_later, 4),
            },
            "reasons": rejects,
        }

    # Prefer expected scalp gain; if similar, choose the higher-odds leg per user rule.
    candidates.sort(key=lambda c: (c["projected_gain_pct"], c["odds"]), reverse=True)
    chosen = candidates[0]
    gain_score = clamp01(chosen["projected_gain_pct"] / 30.0)
    risk_score = 1.0 - min(1.0, goal_risk / max(max_goal_risk, 1e-9))
    confidence = 0.35 * motiv + 0.25 * favorite_win_prob + 0.25 * gain_score + 0.15 * risk_score
    grade = "A" if confidence >= num(cfg.get("auto_candidate_min_score"), 0.70) else "B"

    max_usdt = num(cfg.get("max_usdt"), 10)
    if chosen["market_type"] == "exact_score":
        max_usdt = min(max_usdt, num(cfg.get("exact_score_max_usdt"), 5))
    amount = max(0.0, round(max_usdt, 2))
    hard_exit_minute = min(max_entry_minute + horizon, later_minute)
    exit_plan = (
        f"目标价 {chosen['target_exit_price']:.3f} 或第 {hard_exit_minute}' 前卖出；"
        "任意进球立即退出/强提醒；不持有到结算，mechanical_stop=true"
    )
    strategy_script = (
        f"专项剧本 {STRATEGY_ID}: 0-0 未进球前 theta 短线；强队胜率 "
        f"{favorite_win_prob:.2f}，进球动机 {motiv:.2f}，证据 {','.join(evidence[:4])}；"
        f"选择 {chosen['market_title']} 因目标涨幅 {chosen['projected_gain_pct']:.1f}%、赔率 {chosen['odds']:.2f}"
    )

    order = {
        "action": "BUY",
        "strategy_id": STRATEGY_ID,
        "match": match,
        "token_id": chosen["token_id"],
        "outcome": chosen["outcome"],
        "market_type": chosen["market_type"],
        "semantic_market_type": chosen["market_type"],
        "semantic_confirmed": True,
        "specialty_script": True,
        "market_title": chosen["market_title"],
        "topic_title": chosen["topic_title"] or f"{match} - {'Exact Score' if chosen['market_type'] == 'exact_score' else 'Moneyline Draw'}",
        "topic_question": chosen["topic_question"] or ("Exact score 1-1?" if chosen["market_type"] == "exact_score" else "Will the match end in a draw?"),
        "amount_usdt": amount,
        "price": chosen["price"],
        "price_cap": round(min(chosen["target_exit_price"], num(cfg.get("entry_price_cap_buffer"), 1.03) * chosen["price"]), 4),
        "slippage_bps": int(num(cfg.get("max_slippage_bps"), 150)),
        "grade": grade,
        "strategy_script": strategy_script,
        "exit_plan": exit_plan,
        "allow_mechanical_stop": True,
        "target_exit_price": chosen["target_exit_price"],
        "hard_exit_minute": hard_exit_minute,
        "no_settlement_hold": True,
        "automation_level": cfg.get("mode", "monitor_only"),
        "signal_sources": ["football_logic", "fair_value_model", "binance_price", "motivation_evidence", "strategy_script"],
    }
    return {
        "strategy_id": STRATEGY_ID,
        "verdict": "candidate",
        "mode": cfg.get("mode", "monitor_only"),
        "orders": [order],
        "chosen": chosen,
        "candidates": candidates,
        "rejects": rejects,
        "motivation_score": round(motiv, 3),
        "motivation_evidence": evidence,
        "goal_risk_before_exit": round(goal_risk, 4),
        "confidence": round(confidence, 4),
        "fair": {
            "draw_now": round(float(now["prices"]["DRAW"]), 4),
            "draw_later_no_goal": round(float(later["prices"]["DRAW"]), 4),
            "score_1_1_now": round(p11_now, 4),
            "score_1_1_later_no_goal": round(p11_later, 4),
        },
    }


def demo_snapshot() -> dict[str, Any]:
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
            "draw": {"price": 0.245, "liquidity_usdt": 18000, "token_id": "demo-draw", "outcome": "Draw Yes"},
            "exact_1_1": {"price": 0.105, "liquidity_usdt": 9000, "token_id": "demo-1-1", "outcome": "1:1 Yes"},
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="0-0 未进球前 draw/1:1 短线专项策略评估器")
    ap.add_argument("--snapshot", type=Path, help="JSON snapshot with score/lambda/motivation/market prices")
    ap.add_argument("--policy", type=Path, default=skill_root() / "templates" / "live_trade_policy.yaml")
    ap.add_argument("--demo", action="store_true", help="使用内置样例")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)

    policy = load_policy(args.policy).get("pre_goal_draw_scoreline_scalp", {})
    if args.demo:
        snapshot = demo_snapshot()
    elif args.snapshot:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    else:
        ap.error("需要 --snapshot 或 --demo")

    decision = evaluate_pre_goal_scalp(snapshot, policy)
    if args.json:
        print(json.dumps(decision, ensure_ascii=False, indent=2))
    else:
        print(f"# {STRATEGY_ID}: {decision['verdict']}")
        for reason in decision.get("reasons", []):
            print(f"- {reason}")
        for order in decision.get("orders", []):
            print(f"- 候选: {order['outcome']} {order['amount_usdt']}U @ {order['price']} "
                  f"target={order['target_exit_price']} grade={order['grade']}")
            print(f"  剧本: {order['strategy_script']}")
            print(f"  退出: {order['exit_plan']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
