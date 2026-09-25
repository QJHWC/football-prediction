#!/usr/bin/env python3
"""0-0 开局买 1:1，弱势方先进球后卖出的专项策略。

定位：
  - 这不是赌“最终会不会 1:1”，而是交易 1:1 盘口在特定进球事件下的价格冲击。
  - 只处理 exact_score 1:1，且只允许 0-0 早期入场。
  - 与 pre_goal_draw_scoreline_scalp 分离：
      * pre_goal_draw_scoreline_scalp = 吃 0-0 无进球时间价值
      * underdog_first_goal_1_1_exit = 吃弱势方先进球后的价格冲击

主要输出：
  1) 入场候选（monitor_only / paper / confirm）
  2) 已持仓时的事件驱动退出决策（供 auto_sell_manager 复用）
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_common import load_policy, skill_root  # noqa: E402
from inplay_fair_value import fair_snapshot, remaining_lambda, score_distribution  # noqa: E402


STRATEGY_ID = "underdog_first_goal_1_1_exit"


def num(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) else v


def clamp01(value: Any, default: float = 0.0) -> float:
    return max(0.0, min(1.0, num(value, default)))


def parse_scores(text: Any) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for part in re.split(r"[|,，;；/]+", str(text or "")):
        nums = re.findall(r"\d+", part)
        if len(nums) >= 2:
            out.append((int(nums[0]), int(nums[1])))
    return out


def parse_minute(value: Any) -> int:
    nums = re.findall(r"\d+", str(value or ""))
    if not nums:
        return 0
    total = int(nums[0])
    if "+" in str(value) and len(nums) > 1:
        total += int(nums[1])
    return total


def clean_sheet_score_share(snapshot: dict[str, Any]) -> float:
    explicit = snapshot.get("clean_sheet_score_share")
    if explicit is not None:
        return clamp01(explicit)
    scores = parse_scores(snapshot.get("predicted_scores") or snapshot.get("score_cluster"))
    if not scores:
        return 0.0
    clean = sum(1 for h, a in scores if h == 0 or a == 0)
    return clean / len(scores)


def side_name(side: str) -> str:
    return "home" if str(side).strip().lower() == "home" else "away"


def _market(snapshot: dict[str, Any], key: str) -> dict[str, Any]:
    markets = snapshot.get("markets") or {}
    raw = markets.get(key) or snapshot.get(key) or {}
    return raw if isinstance(raw, dict) else {}


def _price(leg: dict[str, Any]) -> float:
    return num(leg.get("price") or leg.get("last_price") or leg.get("mid"), 0.0)


def _liquidity(leg: dict[str, Any]) -> float:
    return num(leg.get("liquidity_usdt") or leg.get("liquidity"), 0.0)


def _depth(leg: dict[str, Any], side: str) -> float:
    field = f"{side}_depth_usdt"
    return num(leg.get(field), 0.0)


def resolve_sides(snapshot: dict[str, Any], home_prices: dict[str, float] | None = None) -> tuple[str, str, str, str]:
    favorite_side = str(snapshot.get("favorite_side") or "").strip().lower()
    if favorite_side not in {"home", "away"}:
        favorite_team = str(snapshot.get("favorite_team") or "").strip()
        underdog_team = str(snapshot.get("underdog_team") or "").strip()
        home_team = str(snapshot.get("home_team") or snapshot.get("home") or "").strip()
        away_team = str(snapshot.get("away_team") or snapshot.get("away") or "").strip()
        if favorite_team and home_team and favorite_team == home_team:
            favorite_side = "home"
        elif favorite_team and away_team and favorite_team == away_team:
            favorite_side = "away"
        elif home_prices:
            favorite_side = "home" if home_prices.get("HOME", 0.0) >= home_prices.get("AWAY", 0.0) else "away"
        else:
            favorite_side = "home"
        if not underdog_team:
            underdog_team = away_team if favorite_side == "home" else home_team
        if not favorite_team:
            favorite_team = home_team if favorite_side == "home" else away_team
        return favorite_side, "away" if favorite_side == "home" else "home", favorite_team, underdog_team

    home_team = str(snapshot.get("home_team") or snapshot.get("home") or "").strip()
    away_team = str(snapshot.get("away_team") or snapshot.get("away") or "").strip()
    favorite_team = home_team if favorite_side == "home" else away_team
    underdog_team = away_team if favorite_side == "home" else home_team
    return favorite_side, "away" if favorite_side == "home" else "home", favorite_team, underdog_team


def exact_score_prob(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    target_home: int = 1,
    target_away: int = 1,
    match_minutes: int = 90,
    max_goals: int = 10,
) -> float:
    lam_h = remaining_lambda(home_lambda, minute, match_minutes)
    lam_a = remaining_lambda(away_lambda, minute, match_minutes)
    dist = score_distribution(home_score, away_score, lam_h, lam_a, max_goals)
    return float(dist["scoreline"].get((target_home, target_away), 0.0))


def btts_yes_prob(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int = 90,
    max_goals: int = 10,
) -> float:
    lam_h = remaining_lambda(home_lambda, minute, match_minutes)
    lam_a = remaining_lambda(away_lambda, minute, match_minutes)
    dist = score_distribution(home_score, away_score, lam_h, lam_a, max_goals)
    p = 0.0
    for (fh, fa), prob in dist["scoreline"].items():
        if fh > 0 and fa > 0:
            p += prob
    return p


def underdog_goal_threat(snapshot: dict[str, Any], underdog_side: str, minute: int, home_lambda: float, away_lambda: float, match_minutes: int) -> float:
    explicit = snapshot.get("underdog_goal_threat")
    if explicit is not None:
        return clamp01(explicit)
    lam = away_lambda if underdog_side == "away" else home_lambda
    return 1.0 - math.exp(-remaining_lambda(lam, minute, match_minutes))


def target_minutes(current_minute: int, cfg: dict[str, Any]) -> list[int]:
    out: list[int] = []
    for key in ("eval_target_minute_1", "eval_target_minute_2"):
        minute = int(num(cfg.get(key), 0))
        if minute > 0 and minute >= current_minute:
            out.append(minute)
    return out or [max(current_minute, 10)]


def price_cap_for_favorite_prob(favorite_win_prob: float, cfg: dict[str, Any]) -> float:
    split = num(cfg.get("price_cap_favorite_prob_split"), 0.70)
    if favorite_win_prob <= split:
        return num(cfg.get("price_cap_low_band"), 0.16)
    return num(cfg.get("price_cap_high_band"), 0.12)


def explain_targets(
    minute_targets: list[int],
    favorite_side: str,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int,
    max_goals: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for minute in minute_targets:
        p_pre = exact_score_prob(0, 0, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
        if favorite_side == "home":
            p_dog = exact_score_prob(0, 1, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
            p_fav = exact_score_prob(1, 0, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
        else:
            p_dog = exact_score_prob(1, 0, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
            p_fav = exact_score_prob(0, 1, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
        rows.append(
            {
                "minute": minute,
                "p_pre": round(p_pre, 4),
                "p_dog_goal": round(p_dog, 4),
                "p_fav_goal": round(p_fav, 4),
            }
        )
    return rows


def build_order(
    snapshot: dict[str, Any],
    cfg: dict[str, Any],
    entry_price: float,
    favorite_side: str,
    underdog_side: str,
    favorite_team: str,
    underdog_team: str,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int,
    max_goals: int,
    chosen_target: dict[str, Any],
    confidence: float,
) -> dict[str, Any]:
    max_usdt = num(cfg.get("max_usdt"), 8.0)
    full_mult = num(cfg.get("full_profit_mult"), 1.25)
    tail_discount = num(cfg.get("tail_fair_discount"), 0.98)
    target_exit_price = max(entry_price * full_mult, chosen_target["p_dog_goal"] * tail_discount)
    hard_exit_minute = int(num(cfg.get("hard_exit_minute"), 15))
    early_take_profit_minute = int(num(cfg.get("early_take_profit_minute"), 8))
    grade = "A" if confidence >= num(cfg.get("auto_candidate_min_score"), 0.70) else "B"
    entry_cap = price_cap_for_favorite_prob(clamp01(snapshot.get("favorite_win_prob")), cfg)
    return {
        "action": "BUY",
        "strategy_id": STRATEGY_ID,
        "source": STRATEGY_ID,
        "match": str(snapshot.get("match") or f"{snapshot.get('home')} vs. {snapshot.get('away')}"),
        "token_id": str(snapshot.get("token_id") or _market(snapshot, "exact_1_1").get("token_id") or _market(snapshot, "exact_1_1").get("clob_token_id") or ""),
        "outcome": "1:1 Yes",
        "market_type": "exact_score",
        "semantic_market_type": "exact_score",
        "semantic_confirmed": True,
        "specialty_script": True,
        "market_title": "1:1",
        "topic_title": str(snapshot.get("topic_title") or f"{snapshot.get('match')} - Exact Score 1:1"),
        "topic_question": str(snapshot.get("topic_question") or "Exact score 1-1?"),
        "amount_usdt": round(max_usdt, 2),
        "price": round(entry_price, 4),
        "price_cap": round(min(entry_cap, entry_price * num(cfg.get("entry_price_cap_buffer"), 1.03)), 4),
        "slippage_bps": int(num(cfg.get("max_slippage_bps"), 150)),
        "grade": grade,
        "strategy_script": (
            f"专项剧本 {STRATEGY_ID}: 0-0 早期买入 1:1，不赌结算；"
            f"目标是弱势方先进球后的价格冲击。强势方={favorite_team}({favorite_side})，"
            f"弱势方={underdog_team}({underdog_side})，"
            f"target@{chosen_target['minute']}' p_dog={chosen_target['p_dog_goal']:.4f} / "
            f"p_fav={chosen_target['p_fav_goal']:.4f}"
        ),
        "exit_plan": (
            f"弱势方先进球：>=×{num(cfg.get('full_profit_mult'), 1.25):.2f} 全卖；"
            f"×{num(cfg.get('partial_profit_mult'), 1.10):.2f}~×{num(cfg.get('full_profit_mult'), 1.25):.2f} 先卖70%，"
            f"余仓最多观察 {int(num(cfg.get('tail_watch_seconds'), 90))} 秒；"
            f"强势方先进球立即止损；{early_take_profit_minute}' 无进球且>=×{num(cfg.get('early_take_profit_mult'), 1.08):.2f} 先走；"
            f"最晚 {hard_exit_minute}' 清仓；不持有到结算，mechanical_stop=true"
        ),
        "allow_mechanical_stop": True,
        "no_settlement_hold": True,
        "automation_level": cfg.get("mode", "monitor_only"),
        "signal_sources": ["bookmaker_lambda", "exact_score_fair_value", "binance_price", "polymarket_cross_check", "strategy_script"],
        "favorite_side": favorite_side,
        "underdog_side": underdog_side,
        "favorite_team": favorite_team,
        "underdog_team": underdog_team,
        "home_team": str(snapshot.get("home_team") or snapshot.get("home") or ""),
        "away_team": str(snapshot.get("away_team") or snapshot.get("away") or ""),
        "home_lambda": round(home_lambda, 4),
        "away_lambda": round(away_lambda, 4),
        "match_minutes": match_minutes,
        "max_goals": max_goals,
        "entry_minute": int(num(snapshot.get("minute"), 0)),
        "early_take_profit_minute": early_take_profit_minute,
        "early_take_profit_mult": num(cfg.get("early_take_profit_mult"), 1.08),
        "partial_profit_mult": num(cfg.get("partial_profit_mult"), 1.10),
        "full_profit_mult": full_mult,
        "favorite_goal_stop_mult": num(cfg.get("favorite_goal_stop_mult"), 0.75),
        "hard_exit_minute": hard_exit_minute,
        "tail_watch_seconds": int(num(cfg.get("tail_watch_seconds"), 90)),
        "tail_fair_discount": tail_discount,
        "target_exit_price": round(target_exit_price, 4),
        "chosen_target_minute": chosen_target["minute"],
        "p_pre": chosen_target["p_pre"],
        "p_dog_goal": chosen_target["p_dog_goal"],
        "p_fav_goal": chosen_target["p_fav_goal"],
    }


def evaluate_entry(snapshot: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = policy or {}
    if not bool(cfg.get("enabled", True)):
        return {"strategy_id": STRATEGY_ID, "verdict": "disabled", "orders": [], "reasons": ["策略未启用"]}

    minute = int(num(snapshot.get("minute"), 0))
    home_score = int(num(snapshot.get("home_score"), 0))
    away_score = int(num(snapshot.get("away_score"), 0))
    reasons: list[str] = []
    warnings: list[str] = []

    if bool(cfg.get("require_score_0_0", True)) and (home_score != 0 or away_score != 0):
        return {
            "strategy_id": STRATEGY_ID,
            "verdict": "exit_existing",
            "orders": [],
            "reasons": [f"当前比分 {home_score}-{away_score}，只允许 0-0 入场"],
        }

    min_entry_minute = int(num(cfg.get("min_entry_minute"), 0))
    max_entry_minute = int(num(cfg.get("max_entry_minute"), 12))
    if minute < min_entry_minute or minute > max_entry_minute:
        reasons.append(f"当前分钟 {minute}' 不在入场窗口 {min_entry_minute}'-{max_entry_minute}'")

    home_lambda = num(snapshot.get("home_lambda"), -1)
    away_lambda = num(snapshot.get("away_lambda"), -1)
    match_minutes = int(num(cfg.get("match_minutes"), snapshot.get("match_minutes") or 90))
    max_goals = int(num(cfg.get("max_goals"), 10))
    if home_lambda < 0 or away_lambda < 0:
        reasons.append("缺少 home_lambda / away_lambda，无法做市场 λ 评估")

    fair = fair_snapshot(home_score, away_score, minute, max(home_lambda, 0.0), max(away_lambda, 0.0), match_minutes, max_goals)
    favorite_win_prob = clamp01(snapshot.get("favorite_win_prob"), max(fair["prices"]["HOME"], fair["prices"]["AWAY"]))
    min_fav = num(cfg.get("min_favorite_win_prob"), 0.58)
    max_fav = num(cfg.get("max_favorite_win_prob"), 0.82)
    if favorite_win_prob < min_fav:
        reasons.append(f"强势方胜率 {favorite_win_prob:.3f} < {min_fav:.3f}")
    if favorite_win_prob > max_fav:
        reasons.append(f"强势方胜率 {favorite_win_prob:.3f} > {max_fav:.3f}")

    favorite_side, underdog_side, favorite_team, underdog_team = resolve_sides(snapshot, fair["prices"])
    entry_leg = _market(snapshot, "exact_1_1")
    entry_price = _price(entry_leg)
    if entry_price <= 0:
        reasons.append("缺少 Binance 1:1 当前价格")
    liquidity = _liquidity(entry_leg)
    min_liq = num(cfg.get("min_liquidity_usdt"), 8000)
    if liquidity < min_liq:
        reasons.append(f"Binance 1:1 流动性 {liquidity:.0f}U < {min_liq:.0f}U")
    bid_depth = _depth(entry_leg, "bid")
    ask_depth = _depth(entry_leg, "ask")
    min_bid_depth = num(cfg.get("min_bid_depth_usdt"), 1500)
    min_ask_depth = num(cfg.get("min_ask_depth_usdt"), 1500)
    if bid_depth and bid_depth < min_bid_depth:
        reasons.append(f"Binance bid 深度 {bid_depth:.0f}U < {min_bid_depth:.0f}U")
    if ask_depth and ask_depth < min_ask_depth:
        reasons.append(f"Binance ask 深度 {ask_depth:.0f}U < {min_ask_depth:.0f}U")

    entry_cap = price_cap_for_favorite_prob(favorite_win_prob, cfg)
    if entry_price > entry_cap:
        reasons.append(f"1:1 价格 {entry_price:.3f} > 当前胜率档上限 {entry_cap:.3f}")

    btts_yes = btts_yes_prob(home_score, away_score, minute, home_lambda, away_lambda, match_minutes, max_goals) if home_lambda >= 0 and away_lambda >= 0 else 0.0
    min_btts = num(cfg.get("min_btts_yes"), 0.42)
    if btts_yes < min_btts:
        reasons.append(f"BTTS yes {btts_yes:.3f} < {min_btts:.3f}")

    dog_threat = underdog_goal_threat(snapshot, underdog_side, minute, home_lambda, away_lambda, match_minutes) if home_lambda >= 0 and away_lambda >= 0 else 0.0
    min_dog_threat = num(cfg.get("min_underdog_goal_threat"), 0.35)
    if dog_threat < min_dog_threat:
        reasons.append(f"弱势方进球威胁 {dog_threat:.3f} < {min_dog_threat:.3f}")

    clean_share = clean_sheet_score_share(snapshot)
    max_clean_share = num(cfg.get("max_clean_sheet_score_share"), 0.60)
    if clean_share >= max_clean_share:
        reasons.append(f"零封比分簇占比 {clean_share:.0%} ≥ {max_clean_share:.0%}")

    exposure = num(snapshot.get("existing_same_script_exposure_usdt"), 0.0)
    max_exposure = num(cfg.get("max_same_script_exposure_usdt"), 20.0)
    if exposure > max_exposure:
        reasons.append(f"同场同剧本已暴露 {exposure:.2f}U > {max_exposure:.2f}U")

    cross = _market(snapshot, "polymarket_exact_1_1")
    cross_price = _price(cross)
    cross_liq = _liquidity(cross)
    if cross_price > 0:
        gap = abs(entry_price - cross_price)
        max_gap = num(cfg.get("cross_check_max_gap_pct"), 0.08)
        if gap > max_gap:
            reasons.append(f"Binance/Polymarket 1:1 价差 {gap:.3f} > {max_gap:.3f}")
        min_cross_liq = num(cfg.get("min_cross_check_liquidity_usdt"), 5000)
        if cross_liq > 0 and cross_liq < min_cross_liq:
            reasons.append(f"Polymarket 1:1 流动性 {cross_liq:.0f}U < {min_cross_liq:.0f}U")
    elif bool(cfg.get("require_cross_check_market", False)):
        reasons.append("缺少 Polymarket 1:1 交叉校验盘口")
    else:
        warnings.append("缺少 Polymarket 1:1 交叉校验盘口，只按 Binance+市场 λ 评估")

    targets = explain_targets(target_minutes(minute, cfg), favorite_side, home_lambda, away_lambda, match_minutes, max_goals) if home_lambda >= 0 and away_lambda >= 0 else []
    min_dog_ratio = num(cfg.get("min_underdog_goal_ratio"), 1.60)
    max_fav_ratio = num(cfg.get("max_favorite_goal_ratio"), 0.85)
    chosen_target: dict[str, Any] | None = None
    if entry_price > 0 and targets:
        for row in targets:
            row["dog_ratio"] = round(row["p_dog_goal"] / entry_price, 4)
            row["fav_ratio"] = round(row["p_fav_goal"] / entry_price, 4)
        chosen_target = max(targets, key=lambda item: item["dog_ratio"])
        if chosen_target["dog_ratio"] < min_dog_ratio:
            reasons.append(f"弱势方进球冲击比 {chosen_target['dog_ratio']:.3f} < {min_dog_ratio:.3f}")
        if any(row["fav_ratio"] > max_fav_ratio for row in targets):
            worst = max(targets, key=lambda item: item["fav_ratio"])
            reasons.append(f"强势方先进球错向比 {worst['fav_ratio']:.3f} > {max_fav_ratio:.3f}")
    elif home_lambda >= 0 and away_lambda >= 0:
        reasons.append("无法生成 10'/20' 冲击评估")

    if reasons:
        return {
            "strategy_id": STRATEGY_ID,
            "verdict": "no_trade",
            "orders": [],
            "favorite_side": favorite_side,
            "underdog_side": underdog_side,
            "favorite_team": favorite_team,
            "underdog_team": underdog_team,
            "favorite_win_prob": round(favorite_win_prob, 4),
            "btts_yes": round(btts_yes, 4),
            "underdog_goal_threat": round(dog_threat, 4),
            "clean_sheet_score_share": round(clean_share, 4),
            "entry_price": round(entry_price, 4),
            "entry_price_cap": round(entry_cap, 4),
            "targets": targets,
            "warnings": warnings,
            "reasons": reasons,
        }

    assert chosen_target is not None
    liquidity_score = min(1.0, liquidity / max(min_liq, 1.0))
    confidence = (
        0.30 * min(1.0, chosen_target["dog_ratio"] / max(min_dog_ratio, 1e-9))
        + 0.20 * max(0.0, 1.0 - chosen_target["fav_ratio"] / max(max_fav_ratio, 1e-9))
        + 0.20 * clamp01((min_btts and btts_yes / min_btts) or 0.0, 0.0)
        + 0.15 * clamp01((min_dog_threat and dog_threat / min_dog_threat) or 0.0, 0.0)
        + 0.15 * clamp01(liquidity_score, 0.0)
    )
    order = build_order(
        snapshot,
        cfg,
        entry_price,
        favorite_side,
        underdog_side,
        favorite_team,
        underdog_team,
        home_lambda,
        away_lambda,
        match_minutes,
        max_goals,
        chosen_target,
        confidence,
    )
    return {
        "strategy_id": STRATEGY_ID,
        "verdict": "candidate",
        "mode": cfg.get("mode", "monitor_only"),
        "orders": [order],
        "favorite_side": favorite_side,
        "underdog_side": underdog_side,
        "favorite_team": favorite_team,
        "underdog_team": underdog_team,
        "favorite_win_prob": round(favorite_win_prob, 4),
        "btts_yes": round(btts_yes, 4),
        "underdog_goal_threat": round(dog_threat, 4),
        "clean_sheet_score_share": round(clean_share, 4),
        "entry_price": round(entry_price, 4),
        "entry_price_cap": round(entry_cap, 4),
        "targets": targets,
        "chosen_target": chosen_target,
        "confidence": round(confidence, 4),
        "warnings": warnings,
    }


def evaluate_position_exit(
    position: dict[str, Any],
    live_score: dict[str, Any] | None,
    current_price: float,
    sold_pct: float,
    now_ts: float,
    policy: dict[str, Any] | None = None,
    runtime_state: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """给 auto_sell_manager 的已持仓退出决策。

    返回：
      matched / sell_pct / reason / strategy_stage / strategy_meta
    """
    if str(position.get("strategy_id") or "") != STRATEGY_ID:
        return {"matched": False, "sell_pct": 0.0, "reason": ""}

    cfg = policy or {}
    runtime = runtime_state if runtime_state is not None else {}
    hist = history or {}
    if not live_score or current_price <= 0:
        return {"matched": True, "sell_pct": 0.0, "reason": "缺少 live_score 或有效卖出报价"}

    avg = num(position.get("price"), 0.0)
    if avg <= 0:
        return {"matched": True, "sell_pct": 0.0, "reason": "缺少入场价格"}

    minute = parse_minute(live_score.get("minute"))
    home_score = int(num(live_score.get("home_score"), 0))
    away_score = int(num(live_score.get("away_score"), 0))
    total_goals = home_score + away_score
    remaining_pct = max(0.0, 100.0 - sold_pct)
    if remaining_pct <= 0:
        return {"matched": True, "sell_pct": 0.0, "reason": "已无剩余仓位"}

    favorite_side = side_name(position.get("favorite_side"))
    underdog_side = side_name(position.get("underdog_side"))
    home_lambda = num(position.get("home_lambda"), -1)
    away_lambda = num(position.get("away_lambda"), -1)
    match_minutes = int(num(position.get("match_minutes"), cfg.get("match_minutes", 90)))
    max_goals = int(num(position.get("max_goals"), cfg.get("max_goals", 10)))
    early_take_profit_minute = int(num(position.get("early_take_profit_minute"), cfg.get("early_take_profit_minute", 8)))
    hard_exit_minute = int(num(position.get("hard_exit_minute"), cfg.get("hard_exit_minute", 15)))
    early_mult = num(position.get("early_take_profit_mult"), cfg.get("early_take_profit_mult", 1.08))
    partial_mult = num(position.get("partial_profit_mult"), cfg.get("partial_profit_mult", 1.10))
    full_mult = num(position.get("full_profit_mult"), cfg.get("full_profit_mult", 1.25))
    favorite_stop_mult = num(position.get("favorite_goal_stop_mult"), cfg.get("favorite_goal_stop_mult", 0.75))
    tail_watch_seconds = int(num(position.get("tail_watch_seconds"), cfg.get("tail_watch_seconds", 90)))
    tail_fair_discount = num(position.get("tail_fair_discount"), cfg.get("tail_fair_discount", 0.98))

    # 已经打成 1:1，说明价格冲击/目标比分已出现，立刻离场，不继续拿结算。
    if home_score == 1 and away_score == 1:
        runtime.clear()
        return {
            "matched": True,
            "sell_pct": remaining_pct,
            "reason": "1:1 已打出，立即卖出，不把专项冲击仓拖成结算仓",
            "strategy_stage": "u11_live_1_1",
            "strategy_meta": {},
        }

    if total_goals == 0:
        if minute >= hard_exit_minute:
            runtime.clear()
            return {
                "matched": True,
                "sell_pct": remaining_pct,
                "reason": f"{hard_exit_minute}' 仍 0-0，最晚清仓，不留结算",
                "strategy_stage": "u11_hard_exit_no_goal",
                "strategy_meta": {},
            }
        if minute >= early_take_profit_minute and current_price >= avg * early_mult:
            runtime.clear()
            return {
                "matched": True,
                "sell_pct": remaining_pct,
                "reason": f"{early_take_profit_minute}' 前后无进球，价格已到入场 ×{early_mult:.2f} 先走",
                "strategy_stage": "u11_early_tp_no_goal",
                "strategy_meta": {},
            }
        return {
            "matched": True,
            "sell_pct": 0.0,
            "reason": f"仍 0-0，等待 {early_take_profit_minute}' 提前止盈或 {hard_exit_minute}' 最晚清仓",
        }

    # 任意多球且不是 1:1，说明冲击窗口已过，强制离场。
    if total_goals > 1:
        runtime.clear()
        return {
            "matched": True,
            "sell_pct": remaining_pct,
            "reason": f"已出现 {home_score}-{away_score} 多球状态，专项冲击窗口结束，强制离场",
            "strategy_stage": "u11_force_exit_multi_goal",
            "strategy_meta": {},
        }

    scoring_side = "home" if home_score > away_score else "away"
    if scoring_side == favorite_side:
        runtime.clear()
        stage = "u11_favorite_goal_stop"
        if current_price >= avg * favorite_stop_mult:
            reason = f"强势方先进球，当前价仍 ≥ 入场 ×{favorite_stop_mult:.2f}，立即止损"
        else:
            stage = "u11_favorite_goal_forced_stop"
            reason = f"强势方先进球，当前价 < 入场 ×{favorite_stop_mult:.2f}，仍强制止损，不补仓"
        return {
            "matched": True,
            "sell_pct": remaining_pct,
            "reason": reason,
            "strategy_stage": stage,
            "strategy_meta": {},
        }

    # 弱势方先进球：优先利用价格冲击卖出，不等结算。
    fair_now = exact_score_prob(home_score, away_score, minute, home_lambda, away_lambda, 1, 1, match_minutes, max_goals)
    tail_target_price = max(avg * full_mult, fair_now * tail_fair_discount)
    first_seen_ts = float(runtime.get("underdog_goal_seen_at") or hist.get("u11_underdog_goal_seen_at") or now_ts)
    runtime.setdefault("underdog_goal_seen_at", first_seen_ts)
    runtime["tail_target_price"] = tail_target_price

    tail_started_ts = float(runtime.get("tail_watch_started_at") or hist.get("u11_underdog_tp70_ts") or 0.0)
    if sold_pct >= 69.9:
        if not tail_started_ts:
            tail_started_ts = now_ts
            runtime["tail_watch_started_at"] = tail_started_ts
        if current_price >= tail_target_price:
            runtime.clear()
            return {
                "matched": True,
                "sell_pct": remaining_pct,
                "reason": f"弱势方先进球后余仓达到尾仓目标价 {tail_target_price:.3f}，卖出剩余 30%",
                "strategy_stage": "u11_underdog_tail_target",
                "strategy_meta": {"tail_target_price": round(tail_target_price, 4)},
            }
        if now_ts - tail_started_ts >= tail_watch_seconds:
            runtime.clear()
            return {
                "matched": True,
                "sell_pct": remaining_pct,
                "reason": f"弱势方先进球后余仓观察满 {tail_watch_seconds}s，按可成交价卖出剩余 30%",
                "strategy_stage": "u11_underdog_tail_timeout",
                "strategy_meta": {"tail_target_price": round(tail_target_price, 4)},
            }
        return {
            "matched": True,
            "sell_pct": 0.0,
            "reason": f"弱势方先进球后余仓等待尾仓目标 {tail_target_price:.3f}，剩余 {max(0, int(tail_watch_seconds - (now_ts - tail_started_ts)))}s",
        }

    if current_price >= avg * full_mult:
        runtime.clear()
        return {
            "matched": True,
            "sell_pct": remaining_pct,
            "reason": f"弱势方先进球后价格达到入场 ×{full_mult:.2f}，立即全卖",
            "strategy_stage": "u11_underdog_full",
            "strategy_meta": {"tail_target_price": round(tail_target_price, 4)},
        }

    if current_price >= avg * partial_mult:
        runtime["tail_watch_started_at"] = now_ts
        return {
            "matched": True,
            "sell_pct": min(remaining_pct, max(0.0, 70.0 - sold_pct)),
            "reason": f"弱势方先进球后价格位于 ×{partial_mult:.2f}~×{full_mult:.2f}，先卖 70%，余仓观察 {tail_watch_seconds}s",
            "strategy_stage": "u11_underdog_tp70",
            "strategy_meta": {"tail_target_price": round(tail_target_price, 4)},
        }

    if now_ts - first_seen_ts >= tail_watch_seconds:
        runtime.clear()
        return {
            "matched": True,
            "sell_pct": remaining_pct,
            "reason": f"弱势方先进球后 {tail_watch_seconds}s 内未达到 ×{partial_mult:.2f}，强制离场",
            "strategy_stage": "u11_underdog_forced_timeout",
            "strategy_meta": {"tail_target_price": round(tail_target_price, 4)},
        }

    return {
        "matched": True,
        "sell_pct": 0.0,
        "reason": (
            f"弱势方先进球，当前价 {current_price:.3f} 仍 < 入场 ×{partial_mult:.2f}；"
            f"继续观察 {max(0, int(tail_watch_seconds - (now_ts - first_seen_ts)))}s"
        ),
    }


def demo_snapshot() -> dict[str, Any]:
    return {
        "match": "Demo Favorite vs Demo Underdog",
        "home": "Demo Favorite",
        "away": "Demo Underdog",
        "minute": 4,
        "home_score": 0,
        "away_score": 0,
        "home_lambda": 1.9,
        "away_lambda": 0.7,
        "favorite_side": "home",
        "favorite_team": "Demo Favorite",
        "underdog_team": "Demo Underdog",
        "favorite_win_prob": 0.66,
        "predicted_scores": "2:1|2:0|1:1",
        "markets": {
            "exact_1_1": {
                "price": 0.11,
                "liquidity_usdt": 14000,
                "bid_depth_usdt": 2500,
                "ask_depth_usdt": 2600,
                "token_id": "demo-exact-1-1",
            },
            "polymarket_exact_1_1": {
                "price": 0.104,
                "liquidity_usdt": 12000,
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="0-0 开局买 1:1，弱势方先进球后卖出的专项策略评估器")
    ap.add_argument("--snapshot", type=Path, help="JSON snapshot with score/lambda/markets")
    ap.add_argument("--policy", type=Path, default=skill_root() / "templates" / "live_trade_policy.yaml")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    policy = load_policy(args.policy).get(STRATEGY_ID, {})
    if args.demo:
        snapshot = demo_snapshot()
    elif args.snapshot:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    else:
        ap.error("需要 --snapshot 或 --demo")

    decision = evaluate_entry(snapshot, policy)
    if args.json:
        print(json.dumps(decision, ensure_ascii=False, indent=2))
    else:
        print(f"# {STRATEGY_ID}: {decision['verdict']}")
        for reason in decision.get("reasons", []):
            print(f"- {reason}")
        for warning in decision.get("warnings", []):
            print(f"- 提醒：{warning}")
        for row in decision.get("targets", []):
            print(
                f"- target@{row['minute']}' p_pre={row['p_pre']:.4f} "
                f"p_dog={row['p_dog_goal']:.4f} p_fav={row['p_fav_goal']:.4f} "
                f"dog_ratio={row.get('dog_ratio', 0):.3f} fav_ratio={row.get('fav_ratio', 0):.3f}"
            )
        for order in decision.get("orders", []):
            print(f"- 候选: {order['outcome']} {order['amount_usdt']}U @ {order['price']} grade={order['grade']}")
            print(f"  剧本: {order['strategy_script']}")
            print(f"  退出: {order['exit_plan']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
