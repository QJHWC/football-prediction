#!/usr/bin/env python3
"""每日用户比分观点评估 + 云端卖出托管计划生成。

定位：
  - 本机：读用户给的明日比分观点，计算比分/胜平负/让球/总进球概率，
    输出“可以买/需等价/不买”的本地评估。
  - 云端：只消费本脚本生成的 sell-only plan，自动卖出/减仓；不自动买入。

输入 CSV 例子见 templates/daily_scoreline_picks.csv。
输出：
  - reports/scoreline_plans/daily_scoreline_<date>.md
  - reports/trade_plans/daily_scoreline_<date>.json
  - data/cloud_sell_plans/sell_plan_<date>.json
  - data/cloud_sell_plans/active_sell_plan.json
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_common import skill_root  # noqa: E402
from football_models import (  # noqa: E402
    btts,
    exact_score_prob,
    one_x_two,
    over_under,
    score_matrix,
    top_scorelines,
)


TEAM_CODE_ALIASES = {
    "england": ["ENG"],
    "dr congo": ["CDR", "DRC"],
    "congo dr": ["CDR", "DRC"],
    "belgium": ["BEL"],
    "senegal": ["SEN"],
    "united states": ["USA", "US"],
    "bosnia and herzegovina": ["BIH", "BOS"],
}

STRUCTURAL_FACTOR_FIELDS = (
    "coach_tier",
    "confederation_edge",
    "host_geo_edge",
    "historical_tournament_edge",
    "ranking_or_strength_override",
)

RISK_FACTOR_FIELDS = (
    "stability_risk",
    "pressure_risk",
    "black_swan_risk",
    "injury_cluster_risk",
)

STRUCTURAL_FACTOR_WEIGHTS = {
    "coach_tier": 0.25,
    "confederation_edge": 0.15,
    "host_geo_edge": 0.20,
    "historical_tournament_edge": 0.15,
    "ranking_or_strength_override": 0.25,
}

RISK_FACTOR_WEIGHTS = {
    "stability_risk": 0.30,
    "pressure_risk": 0.20,
    "black_swan_risk": 0.30,
    "injury_cluster_risk": 0.20,
}

STRUCTURE_ALIASES = {
    "strong_negative": -2.0,
    "negative": -1.0,
    "away": -1.0,
    "away_edge": -1.0,
    "slight_away": -1.0,
    "neutral": 0.0,
    "none": 0.0,
    "strong_positive": 2.0,
    "positive": 1.0,
    "home": 1.0,
    "home_edge": 1.0,
    "slight_home": 1.0,
}

RISK_ALIASES = {
    "none": 0.0,
    "low": 0.0,
    "neutral": 0.0,
    "medium": 1.0,
    "mid": 1.0,
    "watch": 1.0,
    "high": 2.0,
    "severe": 2.0,
}


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) else v


def parse_scores(text: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for part in re.split(r"[|,，;；/]+", str(text or "")):
        nums = re.findall(r"\d+", part)
        if len(nums) >= 2:
            out.append((int(nums[0]), int(nums[1])))
    return out


def score_text(score: tuple[int, int]) -> str:
    return f"{score[0]}:{score[1]}"


def norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def team_code_candidates(team: str) -> list[str]:
    text = str(team or "").strip()
    lowered = re.sub(r"\s+", " ", text.lower())
    out: list[str] = []
    out.extend(TEAM_CODE_ALIASES.get(lowered, []))
    letters = re.sub(r"[^A-Za-z]", "", text).upper()
    if len(letters) >= 3:
        out.append(letters[:3])
    initials = "".join(part[0] for part in re.findall(r"[A-Za-z]+", text)).upper()
    if initials:
        out.append(initials)
    seen: set[str] = set()
    return [x for x in out if x and not (x in seen or seen.add(x))]


def infer_lambdas(row: dict[str, Any], scores: list[tuple[int, int]]) -> tuple[float, float, str]:
    """Infer lambda from explicit columns or user score cluster.

    This is a local prior, not a market truth. If market/model lambdas are later
    available they should be passed in CSV and will override this heuristic.
    """
    h = parse_float(row.get("home_lambda"), -1)
    a = parse_float(row.get("away_lambda"), -1)
    if h >= 0 and a >= 0:
        return h, a, "csv_lambda"
    if not scores:
        return 1.3, 1.0, "default_prior"
    avg_h = sum(s[0] for s in scores) / len(scores)
    avg_a = sum(s[1] for s in scores) / len(scores)
    # Add a small uncertainty floor so a 2:0 opinion still allows 2:1/1:0 paths.
    return max(0.35, avg_h + 0.12), max(0.30, avg_a + 0.12), "user_score_cluster"


def win_by_margin_prob(matrix: list[list[float]], side: str, min_margin: int) -> float:
    p = 0.0
    for i, row in enumerate(matrix):
        for j, v in enumerate(row):
            margin = i - j if side == "home" else j - i
            if margin >= min_margin:
                p += v
    return p


def total_between_prob(matrix: list[list[float]], low_exclusive: float, high_exclusive: float) -> float:
    p = 0.0
    for i, row in enumerate(matrix):
        for j, v in enumerate(row):
            total = i + j
            if total > low_exclusive and total < high_exclusive:
                p += v
    return p


def fair_price(prob: float) -> float:
    return max(0.0, min(0.99, prob))


def max_entry(prob: float, discount: float) -> float:
    return round(fair_price(prob) * discount, 4)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def factor_key(date: Any, match: Any) -> str:
    return f"{str(date or '').strip()}|{norm_key(match)}"


def parse_structure_factor(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        return max(-2.0, min(2.0, float(text)))
    except ValueError:
        return max(-2.0, min(2.0, STRUCTURE_ALIASES.get(text.lower(), 0.0)))


def parse_risk_factor(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        return max(0.0, min(2.0, float(text)))
    except ValueError:
        return max(0.0, min(2.0, RISK_ALIASES.get(text.lower(), 0.0)))


def load_factor_overrides(path: Path | None) -> dict[str, dict[str, str]]:
    if not path or not path.exists():
        return {}
    rows = read_csv(path)
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        key = factor_key(row.get("date"), row.get("match"))
        if key.endswith("|") or not row.get("match"):
            continue
        out[key] = row
    return out


def risk_label(field: str) -> str:
    labels = {
        "stability_risk": "稳定性风险",
        "pressure_risk": "心理压力风险",
        "black_swan_risk": "黑天鹅风险",
        "injury_cluster_risk": "伤病聚集风险",
    }
    return labels.get(field, field)


def build_factor_profile(
    date: str,
    match: str,
    factor_row: dict[str, str] | None,
    cfg: dict[str, float],
) -> dict[str, Any]:
    if not factor_row:
        return {
            "matched": False,
            "factor_summary": {
                "matched": False,
                "note": "未提供 manual_factor_overrides.csv 或本场无匹配因子，保持原模型行为",
            },
            "structural_adjustment": 0.0,
            "risk_penalty": 0.0,
            "risk_flags": [],
            "manual_review_required": False,
            "lambda_home_delta": 0.0,
            "lambda_away_delta": 0.0,
            "score_entry_multiplier": 1.0,
            "one_one_entry_multiplier": 1.0,
            "confidence_delta": 0.0,
        }

    structural_values = {field: parse_structure_factor(factor_row.get(field)) for field in STRUCTURAL_FACTOR_FIELDS}
    risk_values = {field: parse_risk_factor(factor_row.get(field)) for field in RISK_FACTOR_FIELDS}

    structural_score = 0.0
    for field, weight in STRUCTURAL_FACTOR_WEIGHTS.items():
        structural_score += weight * (structural_values[field] / 2.0)
    structural_score = max(-1.0, min(1.0, structural_score))

    risk_score = 0.0
    for field, weight in RISK_FACTOR_WEIGHTS.items():
        risk_score += weight * (risk_values[field] / 2.0)
    risk_score = max(0.0, min(1.0, risk_score))

    lambda_shift = structural_score * cfg["max_structural_lambda_shift"]
    score_entry_penalty = min(cfg["max_score_entry_penalty"], abs(structural_score) * cfg["score_entry_penalty_per_bias"])
    one_one_entry_penalty = min(cfg["max_one_one_entry_penalty"], abs(structural_score) * cfg["one_one_entry_penalty_per_bias"] + risk_score * cfg["one_one_entry_penalty_per_risk"])
    confidence_delta = max(-cfg["max_confidence_delta"], min(cfg["max_confidence_delta"], structural_score * 0.04 - risk_score * 0.08))

    risk_flags: list[str] = []
    for field, value in risk_values.items():
        if value >= cfg["risk_flag_threshold"]:
            risk_flags.append(risk_label(field))

    manual_review_required = bool(
        risk_values["black_swan_risk"] >= cfg["manual_review_risk_value"]
        or risk_values["stability_risk"] >= cfg["manual_review_risk_value"]
        or risk_values["pressure_risk"] >= cfg["manual_review_risk_value"]
        or risk_score >= cfg["manual_review_risk_score"]
    )

    return {
        "matched": True,
        "factor_summary": {
            "matched": True,
            "key": factor_key(date, match),
            "date": date,
            "match": match,
            "structure_inputs": structural_values,
            "risk_inputs": risk_values,
            "positive_is_home": True,
            "structural_note": "结构因子正值=偏主队，负值=偏客队；只做弱修正，不接管主概率",
            "risk_note": "风险因子只做降级/人工复核，不做加分",
        },
        "structural_adjustment": round(structural_score, 4),
        "risk_penalty": round(risk_score, 4),
        "risk_flags": risk_flags,
        "manual_review_required": manual_review_required,
        "lambda_home_delta": round(lambda_shift, 4),
        "lambda_away_delta": round(-lambda_shift, 4),
        "score_entry_multiplier": round(max(0.80, 1.0 - score_entry_penalty), 4),
        "one_one_entry_multiplier": round(max(0.75, 1.0 - one_one_entry_penalty), 4),
        "confidence_delta": round(confidence_delta, 4),
    }


def market_lookup(markets_csv: Path | None) -> list[dict[str, str]]:
    if not markets_csv or not markets_csv.exists():
        return []
    return read_csv(markets_csv)


def polymarket_lookup(path: Path | None) -> list[dict[str, str]]:
    if not path or not path.exists():
        return []
    payload = read_json(path)
    results = payload.get("results", []) if isinstance(payload, dict) else payload
    rows: list[dict[str, str]] = []
    for item in results if isinstance(results, list) else []:
        event = item.get("event", item) if isinstance(item, dict) else {}
        if not isinstance(event, dict):
            continue
        topic_title = str(event.get("title", ""))
        for market in event.get("markets", []) or []:
            if not isinstance(market, dict):
                continue
            market_type = str(market.get("market_type") or market.get("sports_market_type") or "")
            market_title = str(market.get("group_item") or market.get("question") or "")
            topic_question = str(market.get("question") or market_title)
            for outcome in market.get("outcomes", []) or []:
                if not isinstance(outcome, dict):
                    continue
                rows.append(
                    {
                        "marketTopicId": str(event.get("event_id", "")),
                        "marketId": str(market.get("conditionId", "")),
                        "tokenId": str(outcome.get("clob_token_id", "")),
                        "topic_title": topic_title,
                        "topic_question": topic_question,
                        "market_title": market_title,
                        "outcome": str(outcome.get("name", "")),
                        "market_type": market_type,
                        "price": str(outcome.get("price", "")),
                        "chance": str(outcome.get("price", "")),
                        "liquidity": str(market.get("liquidity", "")),
                        "volume": str(market.get("volume", "")),
                        "market_source": "polymarket",
                    }
                )
    return rows


def load_polymarket_event_map(path: Path | None) -> dict[str, dict[str, Any]]:
    if not path or not path.exists():
        return {}
    payload = read_json(path)
    results = payload.get("results", []) if isinstance(payload, dict) else payload
    out: dict[str, dict[str, Any]] = {}
    for item in results if isinstance(results, list) else []:
        event = item.get("event", item) if isinstance(item, dict) else {}
        if not isinstance(event, dict):
            continue
        title = str(event.get("title") or f"{event.get('home', '')} vs. {event.get('away', '')}").strip()
        if not title:
            continue
        out[norm_key(title)] = event
    return out


def empty_whale_precheck(reason: str) -> dict[str, Any]:
    return {
        "called": False,
        "reason": reason,
        "moneyline_views": [],
        "btts_views": [],
        "top_whale_leans": [],
        "abnormal_accounts": [],
        "trusted_wallets": 0,
    }


def holder_usd(holder: dict[str, Any], price: float) -> float:
    usd = parse_float(holder.get("usd"), 0.0)
    if usd > 0:
        return usd
    return parse_float(holder.get("amount"), 0.0) * price


def summarize_holder_side(
    holders: list[dict[str, Any]],
    price: float,
    winrates: dict[str, dict[str, Any]],
    large_usd_threshold: float,
) -> dict[str, Any]:
    large_holders: list[dict[str, Any]] = []
    trusted_wins: list[float] = []
    trusted_rois: list[float] = []
    for holder in holders:
        usd = holder_usd(holder, price)
        if usd < large_usd_threshold:
            continue
        wallet = str(holder.get("wallet", "")).lower()
        wr = winrates.get(wallet, {})
        trustworthy = bool(wr.get("trustworthy"))
        win_lb = parse_float(wr.get("win_rate_wilson_lb"), 0.0) if trustworthy else None
        roi = parse_float(wr.get("roi_reconstructed"), 0.0) if trustworthy else None
        if trustworthy and win_lb is not None:
            trusted_wins.append(win_lb)
        if trustworthy and roi is not None:
            trusted_rois.append(roi)
        large_holders.append(
            {
                "name": holder.get("name") or wallet[:10],
                "wallet": wallet,
                "usd": round(usd, 2),
                "profile_class": holder.get("profile_class", "unknown"),
                "profile_weight": round(parse_float(holder.get("profile_weight"), 1.0), 3),
                "trustworthy": trustworthy,
                "win_rate_wilson_lb": round(win_lb, 4) if win_lb is not None else None,
                "roi_reconstructed": round(roi, 4) if roi is not None else None,
                "settled": int(parse_float(wr.get("settled"), 0)),
            }
        )
    large_holders.sort(key=lambda item: item["usd"], reverse=True)
    return {
        "large_count": len(large_holders),
        "large_total_usd": round(sum(item["usd"] for item in large_holders), 2),
        "trusted_count": sum(1 for item in large_holders if item["trustworthy"]),
        "avg_trusted_win_lb": round(sum(trusted_wins) / len(trusted_wins), 4) if trusted_wins else None,
        "avg_trusted_roi": round(sum(trusted_rois) / len(trusted_rois), 4) if trusted_rois else None,
        "large_holders": large_holders,
    }


def whale_follow_verdict(yes_view: dict[str, Any], no_view: dict[str, Any], cfg: dict[str, float]) -> tuple[str, str]:
    yes_weighted = parse_float(yes_view.get("weighted_usd"), 0.0)
    no_weighted = parse_float(no_view.get("weighted_usd"), 0.0)
    min_gap = cfg["whale_follow_min_gap_usd"]
    min_trusted = int(cfg["whale_follow_min_trusted"])
    min_win_lb = cfg["whale_follow_min_win_lb"]
    min_roi = cfg["whale_follow_min_roi"]

    def side_passes(view: dict[str, Any]) -> bool:
        return bool(
            int(view["holders"]["trusted_count"]) >= min_trusted
            and parse_float(view["holders"].get("avg_trusted_win_lb"), 0.0) >= min_win_lb
            and parse_float(view["holders"].get("avg_trusted_roi"), 0.0) >= min_roi
        )

    if yes_weighted - no_weighted >= min_gap and side_passes(yes_view):
        return "follow_yes", "Yes 侧大资金更强，且可信胜率/盈利率达标"
    if no_weighted - yes_weighted >= min_gap and side_passes(no_view):
        return "follow_no", "No 侧大资金更强，且可信胜率/盈利率达标"
    if abs(yes_weighted - no_weighted) < min_gap:
        return "split_watch", "Yes/No 两侧大资金差距不大，先观察"
    return "watch", "虽有大额资金，但可信胜率或盈利率不足，不直接跟单"


def collect_abnormal_accounts(
    market_title: str,
    side_name: str,
    holders: list[dict[str, Any]],
    price: float,
    winrates: dict[str, dict[str, Any]],
    cfg: dict[str, float],
) -> list[dict[str, Any]]:
    flagged: list[dict[str, Any]] = []
    for holder in holders:
        usd = holder_usd(holder, price)
        if usd < cfg["whale_abnormal_holder_usd"]:
            continue
        wallet = str(holder.get("wallet", "")).lower()
        wr = winrates.get(wallet, {})
        trustworthy = bool(wr.get("trustworthy"))
        win_lb = parse_float(wr.get("win_rate_wilson_lb"), 0.0)
        roi = parse_float(wr.get("roi_reconstructed"), 0.0)
        profile_class = str(holder.get("profile_class", "unknown"))
        reasons: list[str] = []
        if usd >= cfg["whale_abnormal_mega_usd"]:
            reasons.append("超大额仓位")
        if profile_class == "unknown":
            reasons.append("未知画像大额账户")
        if trustworthy and win_lb >= cfg["whale_abnormal_win_lb"] and roi >= cfg["whale_abnormal_roi"]:
            reasons.append("高可信胜率且盈利率偏高")
        if not reasons:
            continue
        flagged.append(
            {
                "market_title": market_title,
                "side": side_name,
                "name": holder.get("name") or wallet[:10],
                "wallet": wallet,
                "usd": round(usd, 2),
                "profile_class": profile_class,
                "win_rate_wilson_lb": round(win_lb, 4) if trustworthy else None,
                "roi_reconstructed": round(roi, 4) if trustworthy else None,
                "reasons": reasons,
            }
        )
    return flagged


def build_whale_precheck(event: dict[str, Any], cfg: dict[str, float]) -> dict[str, Any]:
    from analyze_match_whales import analyze_event, attach_profiles_to_event, attach_winrate_to_event, rank_market_outcomes  # noqa: E402
    from binance_common import load_policy  # noqa: E402

    policy = load_policy(skill_root() / "templates" / "auto_trade_policy.yaml")
    holder_cfg = policy.get("holder_analysis", {})
    large_usd = parse_float(holder_cfg.get("whale_min_usd"), cfg["whale_large_holder_usd"])

    working = copy.deepcopy(event)
    profiles = attach_profiles_to_event(working, policy=policy, force=False)
    winrates = attach_winrate_to_event(
        working,
        data_dir=skill_root() / "data",
        min_sample=int(cfg["whale_winrate_min_sample"]),
        max_pages=int(cfg["whale_winrate_max_pages"]),
        ttl_days=cfg["whale_winrate_ttl_days"],
        soccer_only=True,
        force=False,
    )
    working = analyze_event(working, profiles=profiles, policy=policy, winrates=winrates)
    leans = rank_market_outcomes(working, use_weighted=True)
    working["leans"] = leans

    market_views: list[dict[str, Any]] = []
    abnormal_accounts: list[dict[str, Any]] = []
    for market in working.get("markets", []):
        if len(market.get("outcomes", [])) != 2:
            continue
        if str(market.get("market_type")) not in {"moneyline", "btts"}:
            continue
        yes = next((o for o in market["outcomes"] if str(o.get("name")).lower() == "yes"), market["outcomes"][0])
        no = next((o for o in market["outcomes"] if o is not yes), market["outcomes"][-1])
        yes_price = parse_float(yes.get("price"), 0.0)
        no_price = parse_float(no.get("price"), 0.0)
        yes_holders = summarize_holder_side(yes.get("top_holders", []), yes_price, winrates, large_usd)
        no_holders = summarize_holder_side(no.get("top_holders", []), no_price, winrates, large_usd)
        yes_view = {
            "weighted_usd": round(parse_float(yes.get("weighted_directional_usd"), parse_float(yes.get("directional_usd"), 0.0)), 2),
            "smart_money_usd": round(parse_float(yes.get("smart_money_usd"), 0.0), 2),
            "whale_usd": round(parse_float(yes.get("whale_usd"), 0.0), 2),
            "bot_usd": round(parse_float(yes.get("bot_usd"), 0.0), 2),
            "holders": yes_holders,
        }
        no_view = {
            "weighted_usd": round(parse_float(no.get("weighted_directional_usd"), parse_float(no.get("directional_usd"), 0.0)), 2),
            "smart_money_usd": round(parse_float(no.get("smart_money_usd"), 0.0), 2),
            "whale_usd": round(parse_float(no.get("whale_usd"), 0.0), 2),
            "bot_usd": round(parse_float(no.get("bot_usd"), 0.0), 2),
            "holders": no_holders,
        }
        verdict, reason = whale_follow_verdict(yes_view, no_view, cfg)
        title = str(market.get("group_item") or market.get("question") or "")
        view = {
            "market_title": title,
            "market_type": str(market.get("market_type")),
            "yes_price": round(yes_price, 4) if yes_price > 0 else None,
            "no_price": round(no_price, 4) if no_price > 0 else None,
            "yes": yes_view,
            "no": no_view,
            "follow_verdict": verdict,
            "reason": reason,
        }
        market_views.append(view)
        abnormal_accounts.extend(collect_abnormal_accounts(title, "Yes", yes.get("top_holders", []), yes_price, winrates, cfg))
        abnormal_accounts.extend(collect_abnormal_accounts(title, "No", no.get("top_holders", []), no_price, winrates, cfg))

    market_views.sort(key=lambda item: norm_key(item["market_title"]))
    abnormal_accounts.sort(key=lambda item: item["usd"], reverse=True)
    return {
        "called": True,
        "event_title": str(working.get("title", "")),
        "event_slug": str(working.get("slug", "")),
        "moneyline_views": [view for view in market_views if view["market_type"] == "moneyline"],
        "btts_views": [view for view in market_views if view["market_type"] == "btts"],
        "top_whale_leans": leans[:5],
        "abnormal_accounts": abnormal_accounts[:10],
        "trusted_wallets": sum(1 for item in winrates.values() if item.get("trustworthy")),
    }


def build_whale_prechecks(
    rows: list[dict[str, str]],
    event_map: dict[str, dict[str, Any]],
    cfg: dict[str, float],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        match = str(row.get("match") or f"{row.get('home', '')} vs. {row.get('away', '')}").strip()
        key = norm_key(match)
        event = event_map.get(key)
        if not event:
            out[key] = empty_whale_precheck("未找到对应的 Polymarket 赛事，无法执行巨鲸前置检查")
            continue
        try:
            out[key] = build_whale_precheck(event, cfg)
        except Exception as exc:  # noqa: BLE001
            out[key] = empty_whale_precheck(f"巨鲸前置检查失败：{exc}")
    return out


def find_btts_market_rows(markets: list[dict[str, str]], match: str) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    yes_row = None
    no_row = None
    mkey = norm_key(match)
    for row in markets:
        blob_match = norm_key(f"{row.get('topic_title')} {row.get('topic_question')}")
        if mkey and mkey not in blob_match:
            continue
        if norm_key(row.get("market_type")) != "btts":
            continue
        outcome = norm_key(row.get("outcome"))
        if outcome == "yes" and yes_row is None:
            yes_row = row
        if outcome == "no" and no_row is None:
            no_row = row
    return yes_row, no_row


def score_is_btts_yes(score: str) -> bool:
    parsed = parse_scores(score)
    if not parsed:
        return False
    home, away = parsed[0]
    return home > 0 and away > 0


def build_btts_market_overlay(
    markets: list[dict[str, str]],
    match: str,
    model_btts_yes: float,
    cfg: dict[str, float],
) -> dict[str, Any]:
    yes_row, no_row = find_btts_market_rows(markets, match)
    yes_price = parse_float((yes_row or {}).get("price"), 0.0)
    no_price = parse_float((no_row or {}).get("price"), 0.0)
    if yes_price <= 0 and no_price <= 0:
        return {
            "called": True,
            "available": False,
            "reason": "未找到 BTTS 市场价，无法做市场化比分调整",
        }
    market_yes = yes_price if yes_price > 0 else max(0.0, 1.0 - no_price)
    market_no = no_price if no_price > 0 else max(0.0, 1.0 - yes_price)
    gap = round(market_yes - model_btts_yes, 4)
    threshold = cfg["btts_market_adjust_threshold"]
    scale = cfg["btts_market_adjust_scale"]
    cap = cfg["btts_market_adjust_cap"]
    if abs(gap) < threshold:
        direction = "aligned"
        weight = 0.0
    elif gap > 0:
        direction = "support_btts_yes"
        weight = min(cap, abs(gap) * scale)
    else:
        direction = "support_btts_no"
        weight = min(cap, abs(gap) * scale)
    return {
        "called": True,
        "available": True,
        "market_yes_price": round(market_yes, 4),
        "market_no_price": round(market_no, 4),
        "model_yes_prob": round(model_btts_yes, 4),
        "gap": gap,
        "direction": direction,
        "weight": round(weight, 4),
        "reason": "BTTS 市场可用于微调双方进球型比分的优先级",
    }


def btts_adjusted_rank(score: str, prob: float, overlay: dict[str, Any]) -> float:
    if not overlay.get("available") or overlay.get("direction") == "aligned":
        return prob
    both_score = score_is_btts_yes(score)
    weight = parse_float(overlay.get("weight"), 0.0)
    if overlay.get("direction") == "support_btts_yes":
        mult = 1.0 + weight if both_score else max(0.1, 1.0 - weight * 0.65)
    else:
        mult = max(0.1, 1.0 - weight * 0.65) if both_score else 1.0 + weight
    return prob * mult


def score_row_sort_key(item: dict[str, Any]) -> tuple[float, float]:
    adjusted = parse_float(item.get("adjusted_rank_prob"), parse_float(item.get("prob"), 0.0))
    return (adjusted, parse_float(item.get("prob"), 0.0))


def find_whale_moneyline_view(
    whale_precheck: dict[str, Any],
    selection: str,
    home: str,
    away: str,
) -> dict[str, Any] | None:
    target = norm_key(selection)
    for view in whale_precheck.get("moneyline_views", []):
        title = norm_key(view.get("market_title"))
        if target == "draw":
            if title.startswith("draw"):
                return view
            continue
        if target == norm_key(home) and title == norm_key(home):
            return view
        if target == norm_key(away) and title == norm_key(away):
            return view
    return None


def attach_whale_context_to_candidates(
    candidates: list[dict[str, Any]],
    whale_precheck: dict[str, Any],
    home: str,
    away: str,
) -> None:
    if not whale_precheck.get("called"):
        return
    selection_map = {
        "home_moneyline": home,
        "draw_moneyline": "Draw",
        "away_moneyline": away,
    }
    for candidate in candidates:
        selection = selection_map.get(str(candidate.get("id")))
        if not selection:
            continue
        view = find_whale_moneyline_view(whale_precheck, selection, home, away)
        if not view:
            continue
        candidate["whale_follow_verdict"] = view.get("follow_verdict")
        candidate["whale_follow_reason"] = view.get("reason")
        candidate["whale_large_yes_usd"] = parse_float(view.get("yes", {}).get("holders", {}).get("large_total_usd"), 0.0)
        candidate["whale_large_no_usd"] = parse_float(view.get("no", {}).get("holders", {}).get("large_total_usd"), 0.0)


def find_market_row(markets: list[dict[str, str]], match: str, market_type: str, outcome_needles: list[str]) -> dict[str, str] | None:
    mkey = norm_key(match)
    needles = [norm_key(x) for x in outcome_needles if x]
    for row in markets:
        blob_match = norm_key(f"{row.get('topic_title')} {row.get('topic_question')}")
        if mkey and mkey not in blob_match:
            continue
        if market_type and norm_key(row.get("market_type")) != norm_key(market_type):
            continue
        blob = norm_key(f"{row.get('market_title')} {row.get('outcome')}")
        if all(n in blob for n in needles):
            return row
    return None


def market_candidate(
    markets: list[dict[str, str]],
    match: str,
    candidate_id: str,
    label: str,
    market_type: str,
    market_needles: list[str],
    outcome_needles: list[str],
    prob: float,
    entry_discount: float,
) -> dict[str, Any]:
    row = find_market_row(markets, match, market_type, [*market_needles, *outcome_needles])
    price = parse_float((row or {}).get("price"), 0.0)
    edge = prob - price if price > 0 else None
    max_price = max_entry(prob, entry_discount)
    if price <= 0:
        action = "watch_no_market"
    elif price <= max_price:
        action = "buy_candidate"
    elif price <= fair_price(prob):
        action = "risk_tolerant_candidate"
    else:
        action = "no_buy_price_high"
    return {
        "id": candidate_id,
        "label": label,
        "market_type": market_type,
        "market_title": (row or {}).get("market_title", " / ".join(market_needles)),
        "outcome": (row or {}).get("outcome", " / ".join(outcome_needles)),
        "prob": round(prob, 4),
        "fair_price": round(fair_price(prob), 4),
        "max_entry_price": max_price,
        "market_price": round(price, 4) if price > 0 else None,
        "edge": round(edge, 4) if edge is not None else None,
        "token_id": (row or {}).get("tokenId", ""),
        "market_source": (row or {}).get("market_source", "unknown"),
        "action": action,
    }


def market_candidate_from_row(
    candidate_id: str,
    label: str,
    market_type: str,
    row: dict[str, str] | None,
    prob: float,
    entry_discount: float,
) -> dict[str, Any]:
    price = parse_float((row or {}).get("price"), 0.0)
    edge = prob - price if price > 0 else None
    max_price = max_entry(prob, entry_discount)
    if price <= 0:
        action = "watch_no_market"
    elif price <= max_price:
        action = "buy_candidate"
    elif price <= fair_price(prob):
        action = "risk_tolerant_candidate"
    else:
        action = "no_buy_price_high"
    return {
        "id": candidate_id,
        "label": label,
        "market_type": market_type,
        "market_title": (row or {}).get("market_title", label),
        "outcome": (row or {}).get("outcome", "Yes"),
        "prob": round(prob, 4),
        "fair_price": round(fair_price(prob), 4),
        "max_entry_price": max_price,
        "market_price": round(price, 4) if price > 0 else None,
        "edge": round(edge, 4) if edge is not None else None,
        "token_id": (row or {}).get("tokenId", ""),
        "market_source": (row or {}).get("market_source", "unknown"),
        "action": action,
    }


def find_moneyline_row(markets: list[dict[str, str]], match: str, selection: str) -> dict[str, str] | None:
    mkey = norm_key(match)
    target = norm_key(selection)
    for row in markets:
        blob_match = norm_key(f"{row.get('topic_title')} {row.get('topic_question')}")
        if mkey and mkey not in blob_match:
            continue
        if norm_key(row.get("market_type")) != "moneyline":
            continue
        if norm_key(row.get("outcome")) != "yes":
            continue
        title = norm_key(row.get("market_title"))
        if target == "draw":
            if title.startswith("draw"):
                return row
            continue
        if title == target:
            return row
    return None


def clean_sheet_score_share(scores: list[tuple[int, int]], primary: str) -> float:
    if not scores or primary not in {"home", "away"}:
        return 0.0
    if primary == "home":
        clean = sum(1 for h, a in scores if h > a and a == 0)
    else:
        clean = sum(1 for h, a in scores if a > h and h == 0)
    return clean / len(scores)


def protective_1_1_gate(
    row: dict[str, Any],
    scores: list[tuple[int, int]],
    matrix: list[list[float]],
    one: dict[str, float],
    primary: str,
    p11: float,
    p11_market_price: float,
    cfg: dict[str, float],
) -> dict[str, Any]:
    bt = btts(matrix)
    win_gap = abs(one["home"] - one["away"])
    clean_share = clean_sheet_score_share(scores, primary)
    max_entry_price = max_entry(p11, cfg["pregame_scalp_entry_discount"])
    blockers: list[str] = []
    warnings: list[str] = []

    if p11 < cfg["min_protective_1_1_prob"]:
        blockers.append(f"1:1 模型概率 {p11:.3f} 低于门槛 {cfg['min_protective_1_1_prob']:.3f}")
    if bt["yes"] < cfg["min_btts_for_protective_1_1"]:
        blockers.append(f"BTTS {bt['yes']:.3f} 低于 1:1 保护门槛 {cfg['min_btts_for_protective_1_1']:.3f}")
    if win_gap > cfg["max_win_prob_gap_for_protective_1_1"]:
        blockers.append(f"强弱差过大，主客胜概率差 {win_gap:.3f} > {cfg['max_win_prob_gap_for_protective_1_1']:.3f}")
    if clean_share >= cfg["max_clean_sheet_score_share_for_1_1"]:
        blockers.append(f"用户比分簇偏零封（带 0 占比 {clean_share:.0%}），不适合用 1:1 替代")
    if p11_market_price > 0 and p11_market_price > max_entry_price:
        blockers.append(f"1:1 市价 {p11_market_price:.3f} 高于最高买入价 {max_entry_price:.3f}")
    elif p11_market_price <= 0:
        warnings.append("未取到 1:1 实时市价/token，只能观察")

    motivation = {
        "scoring_motivation_score": parse_float(row.get("scoring_motivation_score"), 0.0),
        "opponent_goal_threat": parse_float(row.get("opponent_goal_threat"), 0.0),
        "team_goals_for": row.get("team_goals_for", ""),
        "team_goals_against": row.get("team_goals_against", ""),
        "award_motivation": row.get("award_motivation", ""),
        "motivation_evidence": row.get("motivation_evidence", ""),
    }
    if motivation["opponent_goal_threat"] and motivation["opponent_goal_threat"] < cfg["min_manual_opp_goal_threat_for_1_1"]:
        warnings.append("手工录入的对手进球威胁偏低；即使价格便宜也只能小仓")

    return {
        "eligible": not blockers,
        "gate_status": "eligible" if not blockers else "blocked",
        "blockers": blockers,
        "warnings": warnings,
        "btts_yes": round(bt["yes"], 4),
        "win_prob_gap": round(win_gap, 4),
        "clean_sheet_score_share": round(clean_share, 4),
        "motivation": motivation,
    }


def apply_factor_overlays_to_protective(
    protective: dict[str, Any],
    factor_profile: dict[str, Any],
    cfg: dict[str, float],
) -> dict[str, Any]:
    result = dict(protective)
    result["blockers"] = list(protective.get("blockers", []))
    result["warnings"] = list(protective.get("warnings", []))
    result["max_entry_price"] = round(protective["max_entry_price"] * factor_profile["one_one_entry_multiplier"], 4)

    structural_bias = abs(factor_profile["structural_adjustment"])
    if structural_bias >= cfg["one_one_no_structural_bias_threshold"]:
        result["blockers"].append(
            f"结构因子偏向过强（|bias|={structural_bias:.2f}），1:1 不应作为主保护脚本"
        )
    elif structural_bias >= cfg["one_one_watch_structural_bias_threshold"]:
        result["warnings"].append(
            f"结构因子存在中等偏向（|bias|={structural_bias:.2f}），1:1 只宜观察或更低价格介入"
        )

    if factor_profile["manual_review_required"]:
        result["warnings"].append("弱因子层触发人工复核；1:1 不能直接升级为明确可做")
    if factor_profile["risk_flags"]:
        result["warnings"].append("风险标记：" + "、".join(factor_profile["risk_flags"]))

    market_price = parse_float(result.get("market_price"), 0.0)
    if market_price > 0 and market_price > result["max_entry_price"]:
        result["blockers"].append(
            f"弱因子修正后 1:1 市价 {market_price:.3f} 仍高于最高买入价 {result['max_entry_price']:.3f}"
        )

    result["eligible"] = not result["blockers"]
    result["gate_status"] = "eligible" if result["eligible"] else "blocked"
    return result


def finalize_one_one_strategy(
    protective: dict[str, Any],
    factor_profile: dict[str, Any],
) -> dict[str, Any]:
    blockers = list(protective.get("blockers", []))
    warnings = list(protective.get("warnings", []))
    market_missing = protective.get("market_price") in (None, 0, 0.0)
    if blockers:
        return {
            "verdict": "no",
            "reason": blockers[0],
            "max_entry_price": protective.get("max_entry_price"),
            "blockers": blockers,
            "warnings": warnings,
        }
    if factor_profile["manual_review_required"] or market_missing or warnings:
        reason = warnings[0] if warnings else "通过基础门槛，但仍需观察市场/风险再决定"
        return {
            "verdict": "watch",
            "reason": reason,
            "max_entry_price": protective.get("max_entry_price"),
            "blockers": blockers,
            "warnings": warnings,
        }
    return {
        "verdict": "yes",
        "reason": "BTTS、强弱差和比分簇都支持 1:1；且弱因子层未触发阻断",
        "max_entry_price": protective.get("max_entry_price"),
        "blockers": blockers,
        "warnings": warnings,
    }


def candidate_sort_key(candidate: dict[str, Any]) -> tuple[int, int, float, float]:
    action_rank = {
        "buy_candidate": 0,
        "risk_tolerant_candidate": 1,
        "watch_no_market": 2,
        "no_buy_price_high": 3,
    }
    family_rank = {
        "moneyline": 0,
        "total": 1,
        "spread": 2,
        "exact_score": 3,
    }
    whale_rank = {
        "follow_yes": 0,
        "split_watch": 1,
        "watch": 2,
        "follow_no": 3,
    }
    edge = candidate.get("edge")
    return (
        action_rank.get(str(candidate.get("action")), 9),
        family_rank.get(str(candidate.get("market_type")), 9),
        whale_rank.get(str(candidate.get("whale_follow_verdict", "")), 1),
        -float(edge if edge is not None else -9.0),
        -float(candidate.get("prob") or 0.0),
    )


def market_text(candidate: dict[str, Any]) -> str:
    price = candidate.get("market_price")
    fair = candidate.get("fair_price")
    edge = candidate.get("edge")
    if price is None:
        return f"{candidate['label']}（仅模型倾向，公允价 {fair:.3f}）"
    edge_text = f"{edge:+.3f}" if edge is not None else "n/a"
    return f"{candidate['label']} @ {price:.3f}（公允 {fair:.3f}，edge {edge_text}）"


def totals_lean(combo: dict[str, Any]) -> dict[str, Any]:
    over_25 = float(combo.get("over_2_5", 0.0))
    under_25 = round(1.0 - over_25, 4)
    under_35 = float(combo.get("under_3_5", 0.0))
    over_15 = float(combo.get("over_1_5", 0.0))
    between_2_3 = float(combo.get("between_1_5_and_3_5", 0.0))
    if over_25 >= 0.56:
        return {
            "label": "大 2.5",
            "prob": round(over_25, 4),
            "reason": "模型对 3+ 球给出正倾向",
        }
    if under_25 >= 0.56:
        return {
            "label": "小 2.5",
            "prob": under_25,
            "reason": "模型对 0-2 球更占优",
        }
    if over_15 >= 0.65 and under_35 >= 0.64:
        return {
            "label": "2-3 球簇",
            "prob": round(between_2_3, 4),
            "reason": "模型更集中在 2 或 3 球，不适合追极端大/小球",
        }
    return {
        "label": "总进球无明显单边优势",
        "prob": round(max(over_25, under_25), 4),
        "reason": "总进球更适合作为辅线，不做主买点",
    }


def build_today_card(
    match: str,
    home: str,
    away: str,
    score_rows: list[dict[str, Any]],
    combo: dict[str, Any],
    one_one_strategy: dict[str, Any],
) -> dict[str, Any]:
    candidates = sorted(combo.get("market_candidates", []), key=candidate_sort_key)
    moneyline = [c for c in candidates if c.get("market_type") == "moneyline"]
    priced_moneyline = [c for c in moneyline if c.get("market_price") is not None]
    best_moneyline = priced_moneyline[0] if priced_moneyline else (moneyline[0] if moneyline else None)
    ranked_scores = sorted(score_rows, key=score_row_sort_key, reverse=True)
    best_score = ranked_scores[0] if ranked_scores else None
    return {
        "match": match,
        "win_draw_loss": {
            "recommended": best_moneyline,
            "alternatives": moneyline[:3],
        },
        "totals": totals_lean(combo),
        "scoreline": {
            "primary": best_score,
            "alternatives": ranked_scores[:3],
        },
        "one_one": one_one_strategy,
        "actionable_candidates": [c for c in candidates if c.get("action") in {"buy_candidate", "risk_tolerant_candidate"}][:5],
        "teams": {"home": home, "away": away},
    }


def side_outcome(row: dict[str, Any], side: str) -> str:
    return f"{row.get('home') if side == 'home' else row.get('away')} Yes"


def reverse_after_sell(ev: dict[str, Any], cfg: dict[str, float], skip_token_id: str = "") -> dict[str, Any]:
    """Small reverse BUY intent after a profitable hedge/scoreline exit.

    The cloud auto-sell service may execute this only after a real profitable
    sell and only when the separate reverse-buy gate is enabled. It never
    creates the first position.
    """
    priority = ["primary_minus_1_5", "over_2_5", "primary_minus_2_5", "over_1_5"]
    candidates = ev.get("combo", {}).get("market_candidates", [])
    by_id = {c.get("id"): c for c in candidates if c.get("token_id") and str(c.get("token_id")) != str(skip_token_id)}
    chosen = next((by_id[x] for x in priority if x in by_id), None)
    if not chosen:
        primary = ev["primary_direction"]
        return {
            "mode": "notify_only",
            "market_type": "moneyline",
            "outcome": side_outcome(ev, primary) if primary in {"home", "away"} else "Draw Yes",
            "max_usdt": cfg["reverse_buy_max_usdt"],
            "reason": "卖出后仅提醒反向买回主剧本；缺少可执行 token，云端不自动买入",
        }
    return {
        "mode": "auto_guarded",
        "source": "reverse_after_sell",
        "token_id": chosen["token_id"],
        "market_type": chosen["market_type"],
        "market_title": chosen["market_title"],
        "outcome": chosen["outcome"],
        "max_usdt": cfg["reverse_buy_max_usdt"],
        "profit_fraction": cfg["reverse_buy_profit_fraction"],
        "min_profit_usdt": cfg["reverse_buy_min_profit_usdt"],
        "price": chosen.get("market_price"),
        "price_cap": chosen.get("fair_price"),
        "reason": "只在已卖出且有利润后，用利润的小部分反向买回主剧本；不创建第一笔仓位",
    }


def evaluate_row(
    row: dict[str, Any],
    markets: list[dict[str, str]],
    cfg: dict[str, float],
    factor_overrides: dict[str, dict[str, str]] | None = None,
    whale_precheck: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scores = parse_scores(row.get("predicted_scores", ""))
    home, away = row.get("home", ""), row.get("away", "")
    match = row.get("match") or f"{home} vs. {away}"
    primary = (row.get("primary_direction") or ("home" if scores and scores[0][0] >= scores[0][1] else "away")).strip().lower()
    if primary not in {"home", "away", "draw"}:
        primary = "home"
    factor_row = (factor_overrides or {}).get(factor_key(row.get("date", ""), match))
    factor_profile = build_factor_profile(str(row.get("date", "")), match, factor_row, cfg)
    whale_precheck = whale_precheck or empty_whale_precheck("未执行巨鲸前置检查")
    lam_h, lam_a, lambda_source = infer_lambdas(row, scores)
    lam_h = max(0.20, lam_h + factor_profile["lambda_home_delta"])
    lam_a = max(0.20, lam_a + factor_profile["lambda_away_delta"])
    if factor_profile["matched"] and (factor_profile["lambda_home_delta"] or factor_profile["lambda_away_delta"]):
        lambda_source = f"{lambda_source}+manual_factors"
    matrix = score_matrix(lam_h, lam_a, model="dixon-coles", rho=-0.08)
    one = one_x_two(matrix)
    bt = btts(matrix)
    btts_overlay = build_btts_market_overlay(markets, match, bt["yes"], cfg)
    side_prob = one.get(primary, 0.0) if primary in one else one["draw"]
    score_rows = []
    for s in scores:
        prob = exact_score_prob(matrix, s[0], s[1])
        market = find_market_row(markets, match, "exact_score", [score_text(s), "yes"])
        market_price = parse_float((market or {}).get("price"), 0.0)
        value_edge = prob - market_price if market_price > 0 else None
        adjusted_rank_prob = btts_adjusted_rank(score_text(s), prob, btts_overlay)
        score_rows.append(
            {
                "score": score_text(s),
                "prob": round(prob, 4),
                "adjusted_rank_prob": round(adjusted_rank_prob, 4),
                "fair_price": round(fair_price(prob), 4),
                "max_entry_price": round(max_entry(prob, cfg["exact_score_entry_discount"]) * factor_profile["score_entry_multiplier"], 4),
                "market_price": round(market_price, 4) if market_price > 0 else None,
                "edge": round(value_edge, 4) if value_edge is not None else None,
                "token_id": (market or {}).get("tokenId", ""),
            }
        )

    p11 = exact_score_prob(matrix, 1, 1)
    p11_market = find_market_row(markets, match, "exact_score", ["1:1", "yes"]) or find_market_row(markets, match, "exact_score", ["1", "1", "yes"])
    p11_market_price = parse_float((p11_market or {}).get("price"), 0.0)
    protective = {
        "score": "1:1",
        "prob": round(p11, 4),
        "fair_price": round(fair_price(p11), 4),
        "max_entry_price": max_entry(p11, cfg["pregame_scalp_entry_discount"]),
        "market_price": round(p11_market_price, 4) if p11_market_price > 0 else None,
        "token_id": (p11_market or {}).get("tokenId", ""),
        "purpose": "进球前/首个进球后择机卖出的保护性短线，不持有到结算",
    }
    protective.update(protective_1_1_gate(row, scores, matrix, one, primary, p11, p11_market_price, cfg))
    protective = apply_factor_overlays_to_protective(protective, factor_profile, cfg)
    one_one_strategy = finalize_one_one_strategy(protective, factor_profile)

    ou15 = over_under(matrix, 1.5)
    ou25 = over_under(matrix, 2.5)
    ou35 = over_under(matrix, 3.5)
    ou45 = over_under(matrix, 4.5)
    primary_team = home if primary == "home" else away if primary == "away" else ""
    primary_codes = team_code_candidates(primary_team)
    primary_code = primary_codes[0] if primary_codes else primary_team
    home_code = team_code_candidates(home)[0] if team_code_candidates(home) else home
    away_code = team_code_candidates(away)[0] if team_code_candidates(away) else away
    spread_side = primary if primary in {"home", "away"} else "home"
    market_candidates: list[dict[str, Any]] = []
    market_candidates.extend(
        [
            market_candidate_from_row(
                "home_moneyline",
                f"{home} 胜",
                "moneyline",
                find_moneyline_row(markets, match, home),
                one["home"],
                cfg["combo_entry_discount"],
            ),
            market_candidate_from_row(
                "draw_moneyline",
                "平",
                "moneyline",
                find_moneyline_row(markets, match, "Draw"),
                one["draw"],
                cfg["combo_entry_discount"],
            ),
            market_candidate_from_row(
                "away_moneyline",
                f"{away} 胜",
                "moneyline",
                find_moneyline_row(markets, match, away),
                one["away"],
                cfg["combo_entry_discount"],
            ),
        ]
    )
    if primary_team:
        market_candidates.extend(
            [
                market_candidate(
                    markets,
                    match,
                    "primary_minus_1_5",
                    f"{primary_team} -1.5",
                    "spread",
                    [f"{primary_team} (-1.5)"],
                    [primary_code],
                    win_by_margin_prob(matrix, spread_side, 2),
                    cfg["combo_entry_discount"],
                ),
                market_candidate(
                    markets,
                    match,
                    "primary_minus_2_5",
                    f"{primary_team} -2.5",
                    "spread",
                    [f"{primary_team} (-2.5)"],
                    [primary_code],
                    win_by_margin_prob(matrix, spread_side, 3),
                    cfg["combo_entry_discount"],
                ),
            ]
        )
    market_candidates.extend(
        [
            market_candidate(markets, match, "over_1_5", "Over 1.5", "total", ["O/U 1.5"], ["Over"], ou15["over"], cfg["combo_entry_discount"]),
            market_candidate(markets, match, "over_2_5", "Over 2.5", "total", ["O/U 2.5"], ["Over"], ou25["over"], cfg["combo_entry_discount"]),
            market_candidate(markets, match, "under_2_5", "Under 2.5", "total", ["O/U 2.5"], ["Under"], ou25["under"], cfg["combo_entry_discount"]),
            market_candidate(markets, match, "under_3_5", "Under 3.5", "total", ["O/U 3.5"], ["Under"], ou35["under"], cfg["combo_entry_discount"]),
            market_candidate(markets, match, "under_4_5", "Under 4.5", "total", ["O/U 4.5"], ["Under"], ou45["under"], cfg["combo_entry_discount"]),
        ]
    )
    attach_whale_context_to_candidates(market_candidates, whale_precheck, home, away)
    combo = {
        "primary_side": primary,
        "primary_win_prob": round(side_prob, 4),
        "home_win": round(one["home"], 4),
        "draw": round(one["draw"], 4),
        "away_win": round(one["away"], 4),
        "side_minus_1_prob": round(win_by_margin_prob(matrix, primary if primary in {"home", "away"} else "home", 2), 4),
        "over_1_5": round(ou15["over"], 4),
        "over_2_5": round(ou25["over"], 4),
        "under_3_5": round(ou35["under"], 4),
        "under_4_5": round(ou45["under"], 4),
        "between_1_5_and_3_5": round(total_between_prob(matrix, 1.5, 3.5), 4),
        "market_candidates": market_candidates,
    }

    top = []
    for i, j, p in top_scorelines(matrix, 6):
        score = f"{i}:{j}"
        top.append(
            {
                "score": score,
                "prob": round(p, 4),
                "adjusted_rank_prob": round(btts_adjusted_rank(score, p, btts_overlay), 4),
            }
        )
    top.sort(key=score_row_sort_key, reverse=True)
    predicted_ranked = sorted(score_rows, key=score_row_sort_key, reverse=True)
    if predicted_ranked:
        final_pick_score = predicted_ranked[0]["score"]
        backup_score_cluster = [item["score"] for item in predicted_ranked[1:4]]
    else:
        final_pick_score = top[0]["score"] if top else ""
        backup_score_cluster = [item["score"] for item in top[1:4]]

    verdict = "watch"
    reasons: list[str] = []
    if side_prob >= cfg["min_direction_prob"] and any(x["prob"] >= cfg["min_scoreline_prob"] for x in score_rows):
        verdict = "candidate_if_price_ok"
        reasons.append("大方向概率和目标比分概率达到候选门槛；等市场价低于 max_entry_price")
    else:
        reasons.append("概率未到自动候选，只保留观察/手动判断")
    if protective["eligible"]:
        reasons.append("1:1 保护性短线通过门槛，可进入卖出托管计划")
    else:
        reasons.append("1:1 不通过门槛：不作为本场营收主方案")
    if factor_profile["manual_review_required"]:
        reasons.append("弱因子层触发人工复核：高风险因子不允许直接升级")

    today_card = build_today_card(match, home, away, score_rows, combo, one_one_strategy)

    return {
        "date": row.get("date", ""),
        "match": match,
        "home": home,
        "away": away,
        "primary_direction": primary,
        "predicted_scores": [score_text(s) for s in scores],
        "lambda_home": round(lam_h, 3),
        "lambda_away": round(lam_a, 3),
        "lambda_source": lambda_source,
        "factor_summary": factor_profile["factor_summary"],
        "structural_adjustment": factor_profile["structural_adjustment"],
        "risk_penalty": factor_profile["risk_penalty"],
        "risk_flags": factor_profile["risk_flags"],
        "manual_review_required": factor_profile["manual_review_required"],
        "scorelines": score_rows,
        "protective_1_1": protective,
        "one_one_strategy": one_one_strategy,
        "combo": combo,
        "top_model_scorelines": top,
        "final_pick_score": final_pick_score,
        "backup_score_cluster": backup_score_cluster,
        "today_card": today_card,
        "verdict": verdict,
        "reasons": reasons,
        "notes": row.get("notes", ""),
        "whale_precheck": whale_precheck,
        "btts_overlay": btts_overlay,
    }


def build_sell_rules(evals: list[dict[str, Any]], cfg: dict[str, float]) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for ev in evals:
        match = ev["match"]
        primary = ev["primary_direction"]
        p11 = ev["protective_1_1"]
        reverse = reverse_after_sell(ev, cfg)
        if p11.get("eligible"):
            rules.append(
                {
                    "rule_id": f"{ev['date']}_{norm_key(match)}_protective_1_1",
                    "enabled": True,
                    "match": match,
                    "strategy_id": "daily_user_scoreline_protective_1_1",
                    "managed_market_types": ["exact_score"],
                    "managed_outcomes": ["1:1 Yes", "1 - 1 Yes", "1-1 Yes"],
                    "outcome_patterns": ["1:1 Yes", "1 - 1 Yes", "1-1"],
                    "token_ids": [p11["token_id"]] if p11.get("token_id") else [],
                    "management_authorized": True,
                    "allow_mechanical_stop": True,
                    "sell_pct": 100,
                    "target_profit_mult": cfg["protective_target_profit_mult"],
                    "time_exit_minute": int(cfg["protective_time_exit_minute"]),
                    "min_time_exit_mult": cfg["protective_min_time_exit_mult"],
                    "event_exit": {
                        "on_any_goal": True,
                        "min_event_profit_mult": cfg["protective_event_profit_mult"],
                        "sell_on_goal_even_without_profit": False,
                    },
                    "reverse_after_sell": reverse,
                    "notes": "云端托管：只在用户先手动买入后卖出；卖出盈利后可小额反向买入主剧本",
                }
            )
        for s in ev["scorelines"]:
            rules.append(
                {
                    "rule_id": f"{ev['date']}_{norm_key(match)}_score_{norm_key(s['score'])}",
                    "enabled": True,
                    "match": match,
                    "strategy_id": "daily_user_scoreline_exact_score",
                    "managed_market_types": ["exact_score"],
                    "managed_outcomes": [f"{s['score']} Yes", f"{s['score'].replace(':', ' - ')} Yes"],
                    "outcome_patterns": [s["score"], s["score"].replace(":", " - ")],
                    "token_ids": [s["token_id"]] if s.get("token_id") else [],
                    "management_authorized": True,
                    "allow_mechanical_stop": True,
                    "sell_pct": 100,
                    "target_profit_mult": cfg["exact_score_target_profit_mult"],
                    "time_exit_minute": int(cfg["exact_score_time_exit_minute"]),
                    "min_time_exit_mult": cfg["exact_score_min_time_exit_mult"],
                    "reverse_after_sell": reverse,
                    "notes": "目标比分攻击票；云端只按盈利/时间规则卖出，不自动买入",
                }
            )
        for c in ev.get("combo", {}).get("market_candidates", []):
            if not c.get("token_id"):
                continue
            if c.get("action") not in {"buy_candidate", "risk_tolerant_candidate"}:
                continue
            rules.append(
                {
                    "rule_id": f"{ev['date']}_{norm_key(match)}_{norm_key(c['id'])}",
                    "enabled": True,
                    "match": match,
                    "strategy_id": "daily_user_scoreline_combo_market",
                    "managed_market_types": [c["market_type"]],
                    "managed_outcomes": [str(c["outcome"]), str(c["label"])],
                    "outcome_patterns": [str(c["outcome"]), str(c["label"]), str(c["market_title"])],
                    "token_ids": [c["token_id"]],
                    "management_authorized": True,
                    "allow_mechanical_stop": True,
                    "sell_pct": 100,
                    "target_profit_mult": cfg["combo_target_profit_mult"],
                    "time_exit_minute": int(cfg["combo_time_exit_minute"]),
                    "min_time_exit_mult": cfg["combo_min_time_exit_mult"],
                    "reverse_after_sell": reverse_after_sell(ev, cfg, skip_token_id=str(c.get("token_id") or "")),
                    "notes": f"组合盘口托管：{c['label']}；云端先卖出，不创建第一笔仓位",
                }
            )
    return rules


def render_report(evals: list[dict[str, Any]], sell_plan_path: Path | None, external_sources: list[dict[str, Any]] | None = None) -> str:
    lines = [
        f"# 每日比分计划评估：{evals[0]['date'] if evals else ''}",
        "",
    ]
    if sell_plan_path:
        lines += [
            "> 本报告给本机买入评估和云端卖出托管规则。第一笔买入仍由用户手动操作；云端只托管卖出，并可在盈利卖出后用少量利润自动反向买入。",
            f"> 云端卖出计划：`{sell_plan_path}`",
            "",
        ]
    else:
        lines += [
            "> 本报告只用于本地评估，不生成或更新云端卖出计划。",
            "",
        ]
    if external_sources:
        enabled = [s for s in external_sources if str(s.get("enabled", "")).strip().lower() in {"1", "true", "yes", "on"}]
        lines += [
            "## 外部预测弱参考",
            "",
            "> X/博主内容只作为弱定性信号，不单独触发真钱交易；需要与盘口语义、价格、剧本和退出路径共同通过。",
            "",
        ]
        for s in enabled:
            lines.append(f"- {s.get('source_id')}: {s.get('url')}（weight={s.get('weight')}，cap={s.get('max_prob_adjustment')}）")
        lines.append("")
    for ev in evals:
        card = ev.get("today_card", {})
        wdl = card.get("win_draw_loss", {}).get("recommended")
        total_lean = card.get("totals", {})
        score_primary = card.get("scoreline", {}).get("primary")
        whale = ev.get("whale_precheck", {})
        btts_overlay = ev.get("btts_overlay", {})
        lines += [
            f"## {ev['match']}",
            "",
            "### 巨鲸前置检查",
            "",
        ]
        if whale.get("called"):
            lines.append(f"- 已调用巨鲸规则：可信钱包 {whale.get('trusted_wallets', 0)} 个")
            for view in whale.get("moneyline_views", []):
                yes_h = view.get("yes", {}).get("holders", {})
                no_h = view.get("no", {}).get("holders", {})
                lines.append(f"- {view.get('market_title')}：{view.get('follow_verdict')}；{view.get('reason')}")
                lines.append(
                    "  - Yes："
                    f"大额 {parse_float(yes_h.get('large_total_usd'), 0.0):.0f}U / "
                    f"可信 {int(parse_float(yes_h.get('trusted_count'), 0.0))} / "
                    f"胜率下界 {parse_float(yes_h.get('avg_trusted_win_lb'), 0.0):.3f} / "
                    f"ROI {parse_float(yes_h.get('avg_trusted_roi'), 0.0):+.3f}"
                )
                lines.append(
                    "  - No："
                    f"大额 {parse_float(no_h.get('large_total_usd'), 0.0):.0f}U / "
                    f"可信 {int(parse_float(no_h.get('trusted_count'), 0.0))} / "
                    f"胜率下界 {parse_float(no_h.get('avg_trusted_win_lb'), 0.0):.3f} / "
                    f"ROI {parse_float(no_h.get('avg_trusted_roi'), 0.0):+.3f}"
                )
            for view in whale.get("btts_views", []):
                lines.append(f"- BTTS 巨鲸：{view.get('follow_verdict')}；{view.get('reason')}")
            if whale.get("abnormal_accounts"):
                flagged = []
                for item in whale["abnormal_accounts"][:3]:
                    flagged.append(
                        f"{item.get('name')}[{item.get('side')}] {item.get('usd')}U "
                        f"({','.join(item.get('reasons', []))})"
                    )
                lines.append("- 异常账户：" + "；".join(flagged))
        else:
            lines.append(f"- 巨鲸前置检查未完成：{whale.get('reason', '未知原因')}")
        lines += [
            "",
            "### 今日先看",
            "",
        ]
        if wdl:
            lines.append(f"- 胜平负：{market_text(wdl)}；动作 `{wdl['action']}`")
        else:
            lines.append("- 胜平负：暂无可识别市场，先看模型方向")
        if total_lean:
            lines.append(
                f"- 总进球：{total_lean['label']}（概率 {total_lean['prob']:.3f}）；{total_lean['reason']}"
            )
        if btts_overlay.get("available"):
            lines.append(
                f"- BTTS 市场校准：市价 Yes {btts_overlay['market_yes_price']:.3f} / 模型 {btts_overlay['model_yes_prob']:.3f}；"
                f"方向 {btts_overlay['direction']}；权重 {btts_overlay['weight']:.3f}"
            )
        elif btts_overlay.get("called"):
            lines.append(f"- BTTS 市场校准：{btts_overlay.get('reason')}")
        if score_primary:
            lines.append(
                f"- 比分：{score_primary['score']}（模型概率 {score_primary['prob']:.3f}，排序概率 {parse_float(score_primary.get('adjusted_rank_prob'), score_primary['prob']):.3f}，最高买入价 {score_primary['max_entry_price']:.4f}）"
            )
        lines += [
            f"- 1:1：{ev['one_one_strategy']['verdict']}；最高买入价 {ev['one_one_strategy']['max_entry_price']:.4f}；{ev['one_one_strategy']['reason']}",
            "",
            f"- 用户比分：{', '.join(ev['predicted_scores'])}",
            f"- λ：主 {ev['lambda_home']} / 客 {ev['lambda_away']}（来源：{ev['lambda_source']}）",
            f"- 结论：{ev['verdict']}；{'；'.join(ev['reasons'])}",
            f"- 最终主比分：{ev['final_pick_score']}；次选比分簇：{', '.join(ev['backup_score_cluster']) if ev['backup_score_cluster'] else '无'}",
            f"- 1X2：主胜 {ev['combo']['home_win']:.3f} / 平 {ev['combo']['draw']:.3f} / 客胜 {ev['combo']['away_win']:.3f}",
            f"- 让1球方向概率：{ev['combo']['side_minus_1_prob']:.3f}",
            f"- 大1.5：{ev['combo']['over_1_5']:.3f}；大2.5：{ev['combo']['over_2_5']:.3f}；小3.5：{ev['combo']['under_3_5']:.3f}；小4.5：{ev['combo']['under_4_5']:.3f}；2或3球：{ev['combo']['between_1_5_and_3_5']:.3f}",
            f"- 弱因子层：结构修正 {ev['structural_adjustment']:+.3f} / 风险惩罚 {ev['risk_penalty']:.3f} / 人工复核 {'是' if ev['manual_review_required'] else '否'}",
            "",
        ]
        if ev.get("risk_flags"):
            lines.append("- 风险标记：" + "、".join(ev["risk_flags"]))
        one_one = ev["one_one_strategy"]
        lines += [
            f"- 1:1 策略 verdict：{one_one['verdict']}；最高买入价 {one_one['max_entry_price']:.4f}；原因：{one_one['reason']}",
        ]
        if one_one.get("blockers"):
            lines.append("  - 1:1 阻断：" + "；".join(one_one["blockers"]))
        if one_one.get("warnings"):
            lines.append("  - 1:1 提醒：" + "；".join(one_one["warnings"]))
        lines += [
            "",
            "| 目标比分 | 模型概率 | 排序概率 | 公允价 | 最高买入价 | 市价 | edge |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for s in ev["scorelines"]:
            market_price_text = "" if s["market_price"] is None else f"{s['market_price']:.4f}"
            edge_text = "" if s["edge"] is None else f"{s['edge']:+.4f}"
            lines.append(
                f"| {s['score']} | {s['prob']:.4f} | {parse_float(s.get('adjusted_rank_prob'), s['prob']):.4f} | "
                f"{s['fair_price']:.4f} | {s['max_entry_price']:.4f} | {market_price_text} | {edge_text} |"
            )
        p11 = ev["protective_1_1"]
        lines += [
            "",
            f"- 1:1 保护短线：{p11['gate_status']}；模型概率 {p11['prob']:.4f}，BTTS {p11['btts_yes']:.4f}，强弱差 {p11['win_prob_gap']:.4f}，带 0 比分簇 {p11['clean_sheet_score_share']:.0%}，最高买入价 {p11['max_entry_price']:.4f}；{p11['purpose']}",
        ]
        if p11.get("blockers"):
            lines.append("  - 阻断原因：" + "；".join(p11["blockers"]))
        if p11.get("warnings"):
            lines.append("  - 提醒：" + "；".join(p11["warnings"]))
        lines += [
            "",
            "| 组合盘口 | 模型概率 | 公允价 | 最高买入价 | 市价 | edge | 动作 | token |",
            "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
        ]
        for c in ev["combo"].get("market_candidates", []):
            market_price_text = "" if c["market_price"] is None else f"{c['market_price']:.4f}"
            edge_text = "" if c["edge"] is None else f"{c['edge']:+.4f}"
            token_short = str(c.get("token_id") or "")[:10]
            lines.append(
                f"| {c['label']} | {c['prob']:.4f} | {c['fair_price']:.4f} | {c['max_entry_price']:.4f} | "
                f"{market_price_text} | {edge_text} | {c['action']} | {token_short} |"
            )
        lines += [
            "- 模型最可能比分：" + " / ".join(
                f"{x['score']}={x['prob']:.3f}(排序{x.get('adjusted_rank_prob', x['prob']):.3f})"
                for x in ev["top_model_scorelines"]
            ),
            "",
        ]
    return "\n".join(lines)


def default_cfg() -> dict[str, float]:
    return {
        "exact_score_entry_discount": 0.88,
        "pregame_scalp_entry_discount": 0.86,
        "combo_entry_discount": 0.96,
        "max_structural_lambda_shift": 0.12,
        "max_score_entry_penalty": 0.08,
        "score_entry_penalty_per_bias": 0.10,
        "max_one_one_entry_penalty": 0.12,
        "one_one_entry_penalty_per_bias": 0.08,
        "one_one_entry_penalty_per_risk": 0.08,
        "max_confidence_delta": 0.08,
        "risk_flag_threshold": 2.0,
        "manual_review_risk_value": 2.0,
        "manual_review_risk_score": 0.45,
        "one_one_watch_structural_bias_threshold": 0.25,
        "one_one_no_structural_bias_threshold": 0.45,
        "min_direction_prob": 0.48,
        "min_scoreline_prob": 0.055,
        "min_protective_1_1_prob": 0.045,
        "min_btts_for_protective_1_1": 0.38,
        "max_win_prob_gap_for_protective_1_1": 0.55,
        "max_clean_sheet_score_share_for_1_1": 0.60,
        "min_manual_opp_goal_threat_for_1_1": 0.45,
        "protective_target_profit_mult": 1.12,
        "protective_event_profit_mult": 1.08,
        "protective_time_exit_minute": 30,
        "protective_min_time_exit_mult": 1.02,
        "reverse_buy_notify_usdt": 5,
        "reverse_buy_max_usdt": 20,
        "reverse_buy_profit_fraction": 0.35,
        "reverse_buy_min_profit_usdt": 5,
        "exact_score_target_profit_mult": 1.60,
        "exact_score_time_exit_minute": 75,
        "exact_score_min_time_exit_mult": 1.10,
        "combo_target_profit_mult": 1.25,
        "combo_time_exit_minute": 75,
        "combo_min_time_exit_mult": 1.05,
        "whale_follow_min_gap_usd": 50000.0,
        "whale_follow_min_trusted": 1.0,
        "whale_follow_min_win_lb": 0.55,
        "whale_follow_min_roi": 0.10,
        "whale_abnormal_holder_usd": 50000.0,
        "whale_abnormal_mega_usd": 200000.0,
        "whale_abnormal_win_lb": 0.70,
        "whale_abnormal_roi": 0.30,
        "whale_large_holder_usd": 20000.0,
        "whale_winrate_min_sample": 20.0,
        "whale_winrate_max_pages": 4.0,
        "whale_winrate_ttl_days": 7.0,
        "btts_market_adjust_threshold": 0.03,
        "btts_market_adjust_scale": 2.5,
        "btts_market_adjust_cap": 0.18,
    }


def load_external_sources(path: Path | None) -> list[dict[str, Any]]:
    if not path or not path.exists():
        return []
    return list(read_csv(path))


def resolve_date_csv(path: Path, date: str, prefix: str) -> Path:
    if path.exists():
        rows = read_csv(path)
        if any(str(r.get("date", "")).strip() == date for r in rows):
            return path
    alt = path.parent / f"{prefix}_{date}.csv"
    return alt if alt.exists() else path


def resolve_polymarket_path(path: Path | None, date: str) -> Path | None:
    if path and path.exists():
        return path
    candidate = skill_root() / "data" / "polymarket_events" / f"daily_{date}.json"
    return candidate if candidate.exists() else None


def write_outputs(
    evals: list[dict[str, Any]],
    sell_rules: list[dict[str, Any]],
    date: str,
    external_sources: list[dict[str, Any]] | None = None,
    *,
    local_only: bool = False,
) -> dict[str, Path]:
    root = skill_root()
    report_dir = root / "reports" / "scoreline_plans"
    trade_dir = root / "reports" / "trade_plans"
    sell_dir = root / "data" / "cloud_sell_plans"
    report_dir.mkdir(parents=True, exist_ok=True)
    trade_dir.mkdir(parents=True, exist_ok=True)
    trade_path = trade_dir / f"daily_scoreline_{date}.json"
    report_path = report_dir / f"daily_scoreline_{date}.md"
    result: dict[str, Path] = {"report": report_path, "trade": trade_path}
    sell_path: Path | None = None
    if not local_only:
        sell_dir.mkdir(parents=True, exist_ok=True)
        sell_plan = {
            "plan_date": date,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mode": "sell_only",
            "buy_execution": "local_or_manual_only",
            "rules": sell_rules,
        }
        sell_path = sell_dir / f"sell_plan_{date}.json"
        active_path = sell_dir / "active_sell_plan.json"
        sell_path.write_text(json.dumps(sell_plan, ensure_ascii=False, indent=2), encoding="utf-8")
        shutil.copyfile(sell_path, active_path)
        result["sell"] = sell_path
        result["active"] = active_path
    trade_path.write_text(
        json.dumps({"date": date, "mode": "local_eval_only", "external_sources": external_sources or [], "matches": evals}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    report_path.write_text(render_report(evals, sell_path, external_sources), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="每日比分观点评估 + 云端 sell-only plan 生成")
    ap.add_argument("--picks", type=Path, default=skill_root() / "templates" / "daily_scoreline_picks.csv")
    ap.add_argument("--date", required=True, help="只评估该日期（YYYY-MM-DD）")
    ap.add_argument("--binance-markets-csv", type=Path, help="可选：fetch_binance_prediction_markets.py 输出 CSV，用于填市价/token")
    ap.add_argument("--polymarket-json", type=Path, help="可选：daily_<date>.json 或单场事件 JSON，用于补公开市场价")
    ap.add_argument("--external-sources", type=Path, default=skill_root() / "templates" / "external_prediction_sources.csv")
    ap.add_argument("--factor-overrides", type=Path, default=skill_root() / "templates" / "manual_factor_overrides.csv")
    ap.add_argument("--local-only", action="store_true", help="只生成本地评估报告和 JSON，不写 sell plan / active_sell_plan")
    args = ap.parse_args(argv)

    picks_path = resolve_date_csv(args.picks, args.date, "daily_scoreline_picks_primary")
    factor_path = resolve_date_csv(args.factor_overrides, args.date, "manual_factor_overrides")
    rows = [r for r in read_csv(picks_path) if str(r.get("date", "")).strip() == args.date]
    if not rows:
        print(f"未找到 {args.date} 的比分观点：{picks_path}")
        return 1
    markets = market_lookup(args.binance_markets_csv)
    polymarket_path = resolve_polymarket_path(args.polymarket_json, args.date)
    markets.extend(polymarket_lookup(polymarket_path))
    external_sources = load_external_sources(args.external_sources)
    factor_overrides = load_factor_overrides(factor_path)
    cfg = default_cfg()
    event_map = load_polymarket_event_map(polymarket_path)
    whale_prechecks = build_whale_prechecks(rows, event_map, cfg)
    evals = []
    for r in rows:
        match = str(r.get("match") or f"{r.get('home', '')} vs. {r.get('away', '')}").strip()
        whale_precheck = whale_prechecks.get(norm_key(match), empty_whale_precheck("未找到本场巨鲸前置结果"))
        evals.append(evaluate_row(r, markets, cfg, factor_overrides, whale_precheck))
    rules = build_sell_rules(evals, cfg)
    paths = write_outputs(evals, rules, args.date, external_sources, local_only=args.local_only)
    print(f"已生成每日比分评估：{paths['report']}")
    print(f"已生成本机评估 JSON：{paths['trade']}")
    if not args.local_only:
        print(f"已生成云端 sell-only 计划：{paths['sell']}")
        print(f"已更新 active sell plan：{paths['active']}")
    else:
        print("本次为 local-only：未写入 sell plan / active_sell_plan")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
