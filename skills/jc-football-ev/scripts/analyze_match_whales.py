#!/usr/bin/env python3
"""Whale concentration + cross-outcome hedging analysis for one match.

Combines:
  - Polymarket event JSON (price, 24h move, volume, liquidity, FIFA pre-match)
  - Top holders per outcome (Data API /holders)

Computes for each outcome:
  - whale_concentration: top-N share / total open interest
  - usd_value of top-N (top_holders_total_shares * price)
  - hedger_count: how many wallets appear in BOTH this outcome and the
    opposing outcome (likely market makers / hedgers, downweighted)
  - directional_count: top wallets appearing only on this side
  - new_top_count (informational): rendered later when comparing snapshots

Final per-outcome ``wallet_observation_score`` uses only cleaned wallet-position
imbalance.  Price, 24h move, liquidity and volume are one market-context
lineage and are displayed without being counted as independent evidence.
``lean_score`` is retained only as a compatibility alias, never a probability.

Emits a markdown report + JSON summary suitable for a Server酱 push.

可选赛前维度（均默认关闭、失败优雅降级、不影响默认行为与定时流程）：
  --with-model-anchor  附加 steodose 胜/平/负概率作独立对照；只标一致/背离，
                       不修改资金观察分或 fair probability。
  --with-winrate       反查按 event 去重的足球结算 PnL/ROI/入场价/Wilson 下界。
                       只允许合格方向钱包使用，bot/MM/unknown/hedge 一律不放大；
                       样本不足系数=1.0。输出仍为 auxiliary / NO-BET。

CLI:
  python3 analyze_match_whales.py --slug fifwc-civ-nor-2026-06-30
  python3 analyze_match_whales.py --slug fifwc-civ-nor-2026-06-30 --with-model-anchor
  python3 analyze_match_whales.py --slug fifwc-civ-nor-2026-06-30 --with-profiles --with-winrate
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from binance_common import load_policy, md_table, skill_root, slug as path_slug, translate_match_title, translate_text
from fetch_polymarket_event import fetch_event, normalize_event
from fetch_market_holders import attach_holders_to_event
from notify import notify
from profile_wallets import classify, profile_many
from wallet_signal_integrity import (
    auxiliary_signal_metadata,
    classify_event_wallet_roles,
    normalize_wallet,
)


# 钱包分类 → 顺向资金权重（无画像时统一 1.0）
CLASS_WEIGHT = {
    "smart_money": 1.00,
    "directional_whale": 0.65,
    "unknown": 0.00,
    "hft_bot": 0.00,
    "market_maker": 0.00,
    "safety_farmer": 0.00,
}
SMART_CLASSES = {"smart_money"}
WHALE_CLASSES = {"smart_money", "directional_whale"}
BOT_CLASSES = {"hft_bot", "market_maker", "safety_farmer"}

# --------------------------------------------------------------------------
# steodose 模型"公允价锚点"参数（仅 --with-model-anchor 生效）
# 说明：edge = 模型对"巨鲸所选方向"的公允概率 − 该方向市场价。
#   edge >  ANCHOR_DEADZONE → 市场低估了巨鲸方向、且模型认同 → 小幅加分。
#   edge < -ANCHOR_DEADZONE → 巨鲸在押模型不看好的一侧 → 只标 needs_review
#                              （可能爆冷前兆；模型只当锚点不抓爆冷）+ 轻微减分。
#   |edge| 落在死区内 → 视为市场与模型基本一致，不调分。
# 任何"拿不到模型概率 / 非 moneyline 玩法"都零调整降级，不影响原 lean_score。
ANCHOR_CAP = 0.10          # lean_score 调整封顶（用户决策：加成上限要小）
ANCHOR_SCALE = 0.5         # edge → 调整量的缩放（edge=0.20 即触顶 0.10）
ANCHOR_DEADZONE = 0.04     # |edge| < 此值不调分（市场≈模型）
ANCHOR_NEG_CAP = 0.05      # 逆模型方向的减分更保守（爆冷可能成立，不重罚）


def parse_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _classify_holder(holder: dict[str, Any], profiles: dict[str, dict[str, Any]] | None, policy: dict[str, Any]) -> tuple[str, float]:
    """Apply profile classification; missing profiles fail closed."""
    if not profiles:
        return "unknown", CLASS_WEIGHT["unknown"]
    w = normalize_wallet(holder.get("wallet"))
    prof = profiles.get(w)
    if not prof:
        return "unknown", CLASS_WEIGHT["unknown"]
    cls, _weight, _notes = classify(prof, policy)
    return cls, CLASS_WEIGHT.get(cls, 0.0)


def _winrate_mult_for(
    holder: dict[str, Any],
    winrates: dict[str, dict[str, Any]] | None,
    *,
    profile_class: str,
    portfolio_role: str,
) -> float:
    """取该钱包的历史胜率再排序系数（封顶 ±30%），并把胜率字段标到 holder 上。

    winrates 为空、或该钱包无可用胜率（含样本不足）时一律返回 1.0（不加权），
    因此 --with-winrate 关闭时对 weighted_directional_usd 完全无影响。
    诚实提醒：单钱包不可决策；小样本/近窗运气/幸存者偏差见 fetch_wallet_winrate.py。
    """
    if profile_class not in WHALE_CLASSES or portfolio_role != "directional":
        holder["winrate_applied"] = False
        holder["winrate_exclusion_reason"] = f"profile={profile_class},role={portfolio_role}"
        return 1.0
    if not winrates:
        return 1.0
    wr = winrates.get(normalize_wallet(holder.get("wallet")))
    if not wr:
        return 1.0
    holder["winrate_settled_soccer_events"] = wr.get("soccer_settled_event_count", wr.get("settled"))
    holder["winrate_wilson_lb"] = wr.get("soccer_win_rate_wilson_lb", wr.get("win_rate_wilson_lb"))
    holder["winrate_trustworthy"] = wr.get("trustworthy")
    if not wr.get("trustworthy"):
        holder["winrate_applied"] = False
        holder["winrate_exclusion_reason"] = "settled_soccer_event_sample_insufficient_or_incomplete"
        return 1.0
    mult = parse_float(wr.get("winrate_multiplier_design"))
    mult = max(0.8, min(1.2, mult or 1.0))
    holder["winrate_multiplier"] = mult
    holder["winrate_applied"] = True
    return mult


def analyze_event(event: dict[str, Any], profiles: dict[str, dict[str, Any]] | None = None, policy: dict[str, Any] | None = None, winrates: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Classify event-level portfolios before counting directional holdings."""

    policy = policy or {}
    profile_classes: dict[str, str] = {}
    for market in event.get("markets", []):
        for outcome in market.get("outcomes", []):
            for holder in outcome.get("top_holders", []):
                cls, weight = _classify_holder(holder, profiles, policy)
                wallet = normalize_wallet(holder.get("wallet"))
                holder["profile_class"] = cls
                holder["profile_weight"] = weight
                if wallet:
                    profile_classes[wallet] = cls

    portfolio_roles = classify_event_wallet_roles(event, profile_classes)
    event["wallet_portfolio_roles"] = list(portfolio_roles.values())
    event["wallet_signal_metadata"] = auxiliary_signal_metadata(
        reason="top_holder_positions_are_stock_not_verified_flow"
    )

    for market in event.get("markets", []):
        outcomes = market.get("outcomes", [])
        if len(outcomes) != 2:
            continue
        yes, no = outcomes[0], outcomes[1]
        yes_wallets = {normalize_wallet(h["wallet"]): h["amount"] for h in yes.get("top_holders", [])}
        no_wallets = {normalize_wallet(h["wallet"]): h["amount"] for h in no.get("top_holders", [])}
        hedgers = set(yes_wallets) & set(no_wallets)
        for side, opp in ((yes, no), (no, yes)):
            holders = side.get("top_holders", [])
            opp_addrs = {normalize_wallet(h["wallet"]) for h in opp.get("top_holders", [])}
            price = parse_float(side.get("price"))
            directional_usd = 0.0
            hedger_usd = 0.0
            smart_usd = 0.0
            whale_usd = 0.0
            bot_usd = 0.0
            safety_usd = 0.0
            arbitrage_usd = 0.0
            unknown_usd = 0.0
            weighted_usd = 0.0
            directional_count = 0
            qualified_directional_count = 0
            hedger_count = 0
            smart_count = 0
            for h in holders:
                amt = parse_float(h.get("amount"))
                usd = amt * price
                wallet = normalize_wallet(h.get("wallet"))
                cls = str(h.get("profile_class") or "unknown")
                weight = parse_float(h.get("profile_weight"))
                role_info = portfolio_roles.get(
                    wallet,
                    {
                        "portfolio_role": "unknown",
                        "directional_eligible": False,
                        "role_flags": [],
                    },
                )
                role = str(role_info.get("portfolio_role") or "unknown")
                h["portfolio_role"] = role
                h["portfolio_role_flags"] = role_info.get("role_flags", [])
                h["directional_eligible"] = bool(role_info.get("directional_eligible"))
                h["usd"] = round(usd, 2)
                if wallet in opp_addrs or role in {"portfolio_hedge", "market_maker"}:
                    hedger_usd += usd
                    hedger_count += 1
                    if role in {"market_maker", "hft_bot"} or cls in BOT_CLASSES:
                        bot_usd += usd
                    continue
                if role == "arbitrage":
                    arbitrage_usd += usd
                    hedger_usd += usd
                    hedger_count += 1
                    continue
                if role == "safety":
                    safety_usd += usd
                    continue
                if role == "hft_bot" or cls in BOT_CLASSES:
                    bot_usd += usd
                    continue
                if role != "directional":
                    unknown_usd += usd
                    continue
                directional_usd += usd
                directional_count += 1
                if cls not in WHALE_CLASSES:
                    unknown_usd += usd
                    h["directional_weight_exclusion_reason"] = "wallet_profile_not_qualified"
                    continue
                qualified_directional_count += 1
                wr_mult = _winrate_mult_for(
                    h,
                    winrates,
                    profile_class=cls,
                    portfolio_role=role,
                )
                weighted_usd += usd * weight * wr_mult
                if cls in SMART_CLASSES:
                    smart_usd += usd
                    smart_count += 1
                if cls in WHALE_CLASSES:
                    whale_usd += usd
                if cls in BOT_CLASSES:
                    bot_usd += usd
            side["directional_usd"] = round(directional_usd, 2)
            side["hedger_usd"] = round(hedger_usd, 2)
            side["smart_money_usd"] = round(smart_usd, 2)
            side["whale_usd"] = round(whale_usd, 2)
            side["bot_usd"] = round(bot_usd, 2)
            side["safety_usd"] = round(safety_usd, 2)
            side["arbitrage_usd"] = round(arbitrage_usd, 2)
            side["unknown_profile_usd"] = round(unknown_usd, 2)
            side["weighted_directional_usd"] = round(weighted_usd, 2)
            side["directional_count"] = directional_count
            side["qualified_directional_count"] = qualified_directional_count
            side["hedger_count"] = hedger_count
            side["smart_count"] = smart_count
        market["hedger_wallets"] = sorted(hedgers)
        market["holder_lineage"] = "polymarket_top_holder_position_stock"
        market["holder_data_status"] = [
            outcome.get("top_holders_observation", {}).get("status", "unknown")
            for outcome in outcomes
        ]
    return event


def attach_profiles_to_event(event: dict[str, Any], policy: dict[str, Any] | None = None, force: bool = False) -> dict[str, dict[str, Any]]:
    """从 event 的 top_holders 抽出所有钱包做画像反查，返回 wallet → profile dict。"""
    policy = policy or load_policy(skill_root() / "templates" / "auto_trade_policy.yaml")
    holder_cfg = policy.get("holder_analysis", {})
    ttl = parse_float(holder_cfg.get("profile_cache_hours", 12))
    min_history_sample = int(holder_cfg.get("smart_money_min_soccer_events", 20))
    wallets: set[str] = set()
    discovery: dict[str, list[dict[str, Any]]] = {}
    for m in event.get("markets", []):
        for o in m.get("outcomes", []):
            for h in o.get("top_holders", []):
                if h.get("wallet"):
                    wallet = normalize_wallet(h["wallet"])
                    wallets.add(wallet)
                    provenance = h.get("provenance")
                    if isinstance(provenance, dict):
                        discovery.setdefault(wallet, []).append(provenance)
    if not wallets:
        return {}
    data_dir = skill_root() / "data"
    profiles = profile_many(
        sorted(wallets),
        data_dir,
        ttl_hours=ttl,
        force=force,
        min_history_sample=min_history_sample,
    )
    for wallet, profile in profiles.items():
        profile["discovery_provenance"] = discovery.get(wallet, [])
    return profiles


def attach_winrate_to_event(
    event: dict[str, Any],
    *,
    data_dir: Path | None = None,
    min_sample: int = 20,
    max_pages: int = 4,
    ttl_days: float = 7.0,
    soccer_only: bool = False,
    sleep: float = 0.3,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """对 event 内所有 top_holders 钱包反查历史已结算胜率，返回 wallet → summary。

    - 复用只读原型 fetch_wallet_winrate 的 fetch_closed_positions + summarize_wallet。
    - 磁盘缓存 data/whale_winrate/<wallet>.json，独立 TTL（默认 7 天）：结算史变化慢、
      翻页昂贵，故缓存比画像更久。删除该目录即可完全回退本维度。
    - 延迟 import；导入失败或单钱包反查失败都跳过、绝不抛出，保证主流程不被拖垮。

    诚实提醒：胜率仅作 ±30% 封顶的再排序系数；样本<min_sample 的钱包系数=1.0；
    单钱包/机器人/近窗运气/幸存者偏差不可决策（见 holder_winrate_and_playtype.md §2.4）。
    """
    try:
        from fetch_wallet_winrate import fetch_closed_positions, summarize_wallet
    except Exception as exc:  # noqa: BLE001
        print(f"  [winrate] 无法导入 fetch_wallet_winrate，跳过胜率维度：{exc}", file=sys.stderr)
        return {}
    data_dir = data_dir or (skill_root() / "data")
    cache_dir = data_dir / "whale_winrate"
    cache_dir.mkdir(parents=True, exist_ok=True)
    wallets: set[str] = set()
    for m in event.get("markets", []):
        for o in m.get("outcomes", []):
            for h in o.get("top_holders", []):
                if h.get("wallet"):
                    wallets.add(h["wallet"].lower())
    out: dict[str, dict[str, Any]] = {}
    ttl_sec = max(0.0, ttl_days) * 86400.0
    wallet_list = sorted(wallets)
    for i, w in enumerate(wallet_list, 1):
        cache_fp = cache_dir / f"{w}.json"
        if not force and cache_fp.exists() and (time.time() - cache_fp.stat().st_mtime) < ttl_sec:
            try:
                out[w] = json.loads(cache_fp.read_text(encoding="utf-8"))
                continue
            except (OSError, json.JSONDecodeError):
                pass  # 缓存损坏则重新反查
        try:
            rows = fetch_closed_positions(w, max_pages, sleep)
            summary = summarize_wallet(
                w,
                rows,
                soccer_only,
                min_sample,
                history_complete=len(rows) < max(0, max_pages) * 50,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  [winrate] {w[:10]}… 反查失败，跳过：{exc}", file=sys.stderr)
            continue
        summary["winrate_fetched_at"] = int(time.time())
        try:
            cache_fp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass  # 写缓存失败不影响本次使用
        out[w] = summary
        if i % 20 == 0:
            print(f"  [winrate] 进度 {i}/{len(wallet_list)}", file=sys.stderr)
        time.sleep(sleep)
    return out


def rank_market_outcomes(event: dict[str, Any], use_weighted: bool = True) -> list[dict[str, Any]]:
    """Rank auxiliary wallet-position observations.

    Price, 24h change, liquidity and volume are retained as one market-context
    lineage.  They are not added as independent votes.  ``lean_score`` remains
    as a compatibility alias for ``wallet_observation_score`` and is never a
    probability.
    """

    leans: list[dict[str, Any]] = []
    key = "weighted_directional_usd" if use_weighted else "directional_usd"
    for market in event.get("markets", []):
        outcomes = market.get("outcomes", [])
        if len(outcomes) != 2:
            continue
        a, b = outcomes
        a_dir = parse_float(a.get(key))
        b_dir = parse_float(b.get(key))
        price_change = parse_float(market.get("one_day_price_change"))
        chosen, other = (a, b) if a_dir >= b_dir else (b, a)
        chosen_dir = parse_float(chosen.get(key))
        other_dir = parse_float(other.get(key))
        gap = chosen_dir - other_dir
        wallet_imbalance = 0.0
        if a_dir + b_dir > 0:
            wallet_imbalance = max(0.0, min(1.0, gap / (a_dir + b_dir)))
        raw_total = sum(
            parse_float(chosen.get(field))
            for field in (
                "directional_usd",
                "hedger_usd",
                "bot_usd",
                "safety_usd",
                "arbitrage_usd",
            )
        )
        excluded = sum(
            parse_float(chosen.get(field))
            for field in ("hedger_usd", "bot_usd", "safety_usd", "arbitrage_usd")
        )
        portfolio_cleanliness = max(0.0, 1.0 - excluded / raw_total) if raw_total > 0 else 0.0
        score = round(wallet_imbalance * portfolio_cleanliness, 4)
        qualified_count = int(chosen.get("qualified_directional_count", 0)) if use_weighted else int(
            chosen.get("directional_count", 0)
        )
        evidence_status = (
            "qualified_wallet_observation"
            if chosen_dir > 0 and qualified_count > 0
            else "no_qualified_directional_wallets"
        )
        aux = auxiliary_signal_metadata(reason="wallet_factor_not_promoted")
        leans.append(
            {
                "market_title": market.get("group_item") or market.get("question", ""),
                "sports_market_type": market.get("sports_market_type"),
                "market_type": market.get("market_type"),
                "outcome": chosen["name"],
                "price": chosen["price"],
                "directional_usd": chosen.get("directional_usd"),
                "weighted_directional_usd": chosen.get("weighted_directional_usd"),
                "smart_money_usd": chosen.get("smart_money_usd"),
                "whale_usd": chosen.get("whale_usd"),
                "bot_usd": chosen.get("bot_usd"),
                "hedger_usd": chosen.get("hedger_usd"),
                "opp_directional_usd": other.get("directional_usd"),
                "opp_weighted_usd": other.get("weighted_directional_usd"),
                "opp_smart_money_usd": other.get("smart_money_usd"),
                "gap_usd": round(gap, 2),
                "one_day_price_change": price_change,
                "liquidity": market.get("liquidity"),
                "volume24hr": market.get("volume24hr"),
                "wallet_observation_score": score,
                "lean_score": score,
                "score_label": "资金观察分",
                "score_semantics": "wallet_position_imbalance_not_probability",
                "wallet_imbalance_component": round(wallet_imbalance, 4),
                "portfolio_cleanliness": round(portfolio_cleanliness, 4),
                "evidence_status": evidence_status,
                "directional_count": chosen.get("directional_count", 0),
                "qualified_directional_count": qualified_count,
                "hedger_count": chosen.get("hedger_count", 0),
                "smart_count": chosen.get("smart_count", 0),
                "top_holders": chosen.get("top_holders", [])[:5],
                "source_semantics": "top_holder_position_stock_not_verified_trade_flow",
                "verified_flow_usd": 0.0,
                "market_context": {
                    "lineage": "polymarket_market",
                    "fields": ["price", "one_day_price_change", "liquidity", "volume24hr"],
                    "independent_vote_weight": 0.0,
                },
                "wallet_lineage": {
                    "lineage": "polymarket_top_holder_positions",
                    "fields": [
                        "weighted_directional_usd",
                        "smart_money_usd",
                        "bot_usd",
                        "hedger_usd",
                    ],
                    "independent_vote_count": 1,
                },
                **aux,
            }
        )
    leans.sort(key=lambda row: row["wallet_observation_score"], reverse=True)
    return leans


# --------------------------------------------------------------------------
# steodose 模型"公允价锚点"（仅 --with-model-anchor 生效；独立于赛中引擎）
# --------------------------------------------------------------------------
def load_model_payload(timeout: float = 20.0, mirror_first: bool = False) -> dict[str, Any] | None:
    """拉 steodose 独立模型逐场概率；任何失败都返回 None（锚点维度优雅降级）。

    延迟 import，复用只读脚本 fetch_model_ratings 的 build_payload（含 raw→镜像回退）。
    """
    try:
        from fetch_model_ratings import build_payload, PRIMARY_BASE, MIRROR_BASES
    except Exception as exc:  # noqa: BLE001
        print(f"  [anchor] 无法导入 fetch_model_ratings，跳过模型锚点：{exc}", file=sys.stderr)
        return None
    bases = ([*MIRROR_BASES, PRIMARY_BASE] if mirror_first else [PRIMARY_BASE, *MIRROR_BASES])
    try:
        return build_payload(bases, timeout)
    except Exception as exc:  # noqa: BLE001
        print(f"  [anchor] 模型概率抓取失败，跳过模型锚点：{exc}", file=sys.stderr)
        return None


def model_fair_for_match(payload: dict[str, Any] | None, home: str, away: str) -> dict[str, Any] | None:
    """从 match_predictions 找该对阵，返回以 home 为视角的 {home_win, draw, away_win}。

    只用 match_predictions（已把 PELE+KU Leuven+Elo 复合好、含平局），不走评级 logistic
    兜底（无平局、易误导）。找不到对阵或概率缺失 → None（让锚点对该场降级）。
    """
    if not payload:
        return None
    try:
        from fetch_model_ratings import match_key
    except Exception:  # noqa: BLE001
        return None
    kh, ka = match_key(home), match_key(away)
    if not kh or not ka or kh == ka:
        return None
    want = frozenset({kh, ka})
    for m in payload.get("match_predictions", []):
        mk_a, mk_b = match_key(m.get("team_a", "")), match_key(m.get("team_b", ""))
        if frozenset({mk_a, mk_b}) != want:
            continue
        pa, pd, pb = m.get("p_a_win"), m.get("p_draw"), m.get("p_b_win")
        if pa is None or pd is None or pb is None:
            return None
        if mk_a == kh:  # CSV 的 team_a 正好是我们的 home
            return {"home_win": float(pa), "draw": float(pd), "away_win": float(pb), "stage": m.get("stage"), "played": m.get("played")}
        return {"home_win": float(pb), "draw": float(pd), "away_win": float(pa), "stage": m.get("stage"), "played": m.get("played")}
    return None


def _anchor_yes_fair(market_title: str, fair: dict[str, Any], home: str, away: str) -> float | None:
    """该 moneyline 市场 'Yes' 方向（= market_title 实体取胜，或 Draw）的模型公允概率。"""
    try:
        from fetch_model_ratings import match_key
    except Exception:  # noqa: BLE001
        return None
    t = (market_title or "").lower()
    if "draw" in t:
        return fair.get("draw")
    mk = match_key(market_title)
    if mk and mk == match_key(home):
        return fair.get("home_win")
    if mk and mk == match_key(away):
        return fair.get("away_win")
    return None


def apply_model_anchor(event: dict[str, Any], leans: list[dict[str, Any]], payload: dict[str, Any] | None, *, cap: float = ANCHOR_CAP) -> list[dict[str, Any]]:
    """Attach independent model context without changing the wallet score."""

    home, away = event.get("home", ""), event.get("away", "")
    fair = model_fair_for_match(payload, home, away)
    for l in leans:
        l["lean_score_base"] = l.get("lean_score")
        l["anchor_adjust"] = 0.0
        l["model_context_affects_wallet_score"] = False
        l["needs_review"] = False
        smt = (l.get("sports_market_type") or "").lower()
        if smt != "moneyline":
            l["anchor_flag"] = "not_applicable"  # 模型仅给胜/平/负，其它玩法不锚定
            continue
        if not fair:
            l["anchor_flag"] = "no_model_data"
            continue
        yes_fair = _anchor_yes_fair(l.get("market_title", ""), fair, home, away)
        if yes_fair is None:
            l["anchor_flag"] = "team_unmatched"
            continue
        price = parse_float(l.get("price"))
        is_yes = str(l.get("outcome", "")).strip().lower() == "yes"
        chosen_fair = yes_fair if is_yes else (1.0 - yes_fair)
        edge = chosen_fair - price  # 模型 − 市场（巨鲸所选方向）
        l["model_fair"] = round(chosen_fair, 4)
        l["model_edge"] = round(edge, 4)
        if edge >= ANCHOR_DEADZONE:
            l["anchor_flag"] = "model_confirms"
        elif edge <= -ANCHOR_DEADZONE:
            l["anchor_flag"] = "review_divergence"
            l["needs_review"] = True
        else:
            l["anchor_flag"] = "aligned"
    leans.sort(key=lambda row: row.get("wallet_observation_score", 0), reverse=True)
    return leans


def render_report(event: dict[str, Any], leans: list[dict[str, Any]]) -> str:
    lines = [
        f"# 巨鲸资金倾向分析：{event['title']}",
        "",
        f"- slug: {event['slug']}",
        f"- 开赛: {event['start_time']}",
        f"- 总流动性 {event['liquidity']:,.0f}，24h成交 {event['volume24hr']:,.0f}，竞争度 {event['competitive']:.3f}",
        "- 语义：仅辅助钱包观察，默认 NO-BET；资金观察分不是概率，不调整 fair probability。",
        "- lineage：price / 24h change / liquidity / volume 同属 Polymarket market context，不重复计票。",
        "",
    ]
    if event.get("context_description"):
        lines += ["## 赛前分析（FIFA）", "", event["context_description"], ""]
    lines += ["## 资金观察排序（每市场最强方向）", ""]
    table_rows = [
        [
            translate_text(l["market_title"])[:24],
            translate_text(l["outcome"]),
            l["price"],
            f"{l['one_day_price_change']:+.3f}",
            f"${parse_float(l['directional_usd']):,.0f}",
            f"${parse_float(l.get('smart_money_usd')):,.0f}",
            f"${parse_float(l.get('bot_usd')):,.0f}",
            f"${parse_float(l['opp_directional_usd']):,.0f}",
            f"${parse_float(l['hedger_usd']):,.0f}",
            l.get("smart_count", 0),
            l["hedger_count"],
            l["lean_score"],
        ]
        for l in leans
    ]
    lines.append(md_table(["市场", "倾向", "price", "24h", "顺向$", "聪明钱$", "机器人$", "逆向$", "对冲$", "聪#", "对冲#", "资金观察分"], table_rows))

    anchored = [l for l in leans if l.get("anchor_flag")]
    if anchored:
        lines += ["", "## 模型公允价对照（独立 lineage，不修改资金观察分）", ""]
        anchor_rows = [
            [
                translate_text(l.get("market_title") or "")[:20],
                translate_text(l.get("outcome", "")),
                l.get("price", ""),
                l.get("model_fair", "-"),
                (f"{l['model_edge']:+.3f}" if isinstance(l.get("model_edge"), (int, float)) else "-"),
                l.get("anchor_flag", "-"),
                l.get("lean_score_base", "-"),
                l.get("lean_score", "-"),
            ]
            for l in anchored
        ]
        lines.append(md_table(["市场", "倾向", "市场价", "模型公允价", "edge", "flag", "资金观察分", "对照后观察分"], anchor_rows))
        reviews = [l for l in leans if l.get("needs_review")]
        if reviews:
            lines.append("")
            lines.append("> ⚠️ **人工复核**：以下方向巨鲸押在模型不看好的一侧（可能爆冷前兆，也可能是噪音——模型只当锚点不抓爆冷）：")
            for l in reviews:
                lines.append(
                    f">   - {l.get('market_title')} → {l.get('outcome')}"
                    f"（市场价 {l.get('price')} vs 模型公允价 {l.get('model_fair')}，edge {l.get('model_edge')}）"
                )
        lines.append("")
        lines.append("> 说明：edge = 独立模型概率 − 市场价，仅用于人工对照；不会修改资金观察分或 fair probability。")

    lines += ["", "## 关键持仓明细（含画像）", ""]
    for l in leans[:6]:
        review_tag = " ⚠️需人工复核" if l.get("needs_review") else ""
        lines.append(f"### {l['market_title']} → {l['outcome']}（price {l['price']}, 资金观察分 {l['lean_score']}）{review_tag}")
        rows = [
            [
                (h.get("name") or h["wallet"][:10])[:18],
                h["wallet"][:10] + "..." + h["wallet"][-4:],
                f"{h['amount']:,.0f}",
                f"${h['amount'] * parse_float(l['price']):,.0f}",
                h.get("profile_class", "-"),
                f"{h.get('profile_weight', 1.0):.2f}",
            ]
            for h in l["top_holders"]
        ]
        lines.append(md_table(["昵称", "钱包", "份额", "估值", "画像", "权重"], rows))
        lines.append("")
    return "\n".join(lines)


def _fmt_money(n: float) -> str:
    n = float(n or 0)
    if abs(n) >= 1_000_000:
        return f"${n / 1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"${n / 1_000:.1f}k"
    return f"${n:.0f}"


def _color_for_score(score: float) -> str:
    """≥0.65 红 / ≥0.55 橙 / 其余蓝。与 summarize_and_push.color_for_score 同语义。"""
    if score >= 0.65:
        return "red"
    if score >= 0.55:
        return "orange"
    return "blue"


def _build_card_fields(leans: list[dict[str, Any]], top_n: int = 3) -> list[tuple[str, str]]:
    """渲染 top-N lean 为飞书卡片字段网格（与 summarize_and_push.build_fields 同风格）。"""
    fields: list[tuple[str, str]] = []
    for i, l in enumerate(leans[:top_n], 1):
        market = translate_text(l.get("market_title") or "")[:24]
        outcome = translate_text(l.get("outcome", ""))
        price = l.get("price", "")
        change = parse_float(l.get("one_day_price_change"))
        dir_usd = _fmt_money(l.get("directional_usd", 0))
        opp_usd = _fmt_money(l.get("opp_directional_usd", 0))
        score = parse_float(l.get("lean_score", 0))
        fields.append((
            f"{i}. {market}",
            f"观察 {outcome}\n价 {price}  24h {change:+.3f}\n顺 {dir_usd}  逆 {opp_usd}\n资金观察分 {score:.3f} · NO-BET",
        ))
    return fields


def push_summary(event: dict[str, Any], leans: list[dict[str, Any]], top_n: int = 3) -> None:
    if not leans:
        return
    cn_title = translate_match_title(event.get("title", ""))
    title = f"[巨鲸方向分析] {cn_title}"

    text_top = f"**开赛** {event.get('start_time', '')}"
    if event.get("liquidity"):
        text_top += f"  ·  **流动性** {_fmt_money(event['liquidity'])}"
    if event.get("volume24hr"):
        text_top += f"  ·  **24h成交** {_fmt_money(event['volume24hr'])}"

    fields = _build_card_fields(leans, top_n=top_n)

    summary_lines: list[str] = []
    for i, l in enumerate(leans[:top_n], 1):
        market = translate_text(l.get("market_title") or "")[:24]
        smart = _fmt_money(parse_float(l.get("smart_money_usd")))
        bot = _fmt_money(parse_float(l.get("bot_usd")))
        hedger = _fmt_money(parse_float(l.get("hedger_usd")))
        summary_lines.append(f"{i}. {market} 聪明钱 {smart} / 机器人 {bot} / 对冲 {hedger}")
    summary = "\n".join(summary_lines)

    header_color = "blue"

    notify(
        title=title,
        text=text_top,
        event_type="plan",
        card_fields=fields,
        card_summary=f"辅助钱包观察，不改 fair probability，默认 NO-BET\n{summary}",
        card_color=header_color,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Whale-direction analysis for a single Polymarket match.")
    parser.add_argument("--slug", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--push", action="store_true", help="Send a Feishu summary push")
    parser.add_argument("--with-profiles", action="store_true", help="反查钱包画像，应用聪明钱/机器人加权")
    parser.add_argument("--force-profile", action="store_true", help="忽略画像缓存 TTL，强制刷新")
    # —— 可选赛前维度 A：steodose 模型公允价锚点（默认关，失败降级，仅动 lean_score 排序）——
    parser.add_argument("--with-model-anchor", action="store_true", help="附加 steodose 独立模型对照；不修改资金观察分")
    parser.add_argument("--model-anchor-cap", type=float, default=ANCHOR_CAP, help="兼容参数；模型对照不再调整资金观察分")
    parser.add_argument("--model-anchor-mirror-first", action="store_true", help="模型 CSV 先走镜像（国内/受限网络）")
    # —— 可选赛前维度 B：持仓者历史胜率系数（默认关，翻页较慢）——
    parser.add_argument("--with-winrate", action="store_true", help="附加按 event 去重的足球结算历史；仅合格方向钱包可用，封顶 [0.8,1.2]")
    parser.add_argument("--winrate-min-sample", type=int, default=20, help="计入历史质量所需的最小已结算足球 event 数")
    parser.add_argument("--winrate-max-pages", type=int, default=4, help="每钱包 /closed-positions 最多翻页数（每页 50，默认 4）")
    parser.add_argument("--winrate-ttl-days", type=float, default=7.0, help="胜率缓存有效天数（默认 7，结算史变化慢）")
    parser.add_argument("--winrate-soccer-only", action="store_true", help="只统计 fifwc/世界杯已结算仓位")
    parser.add_argument("--force-winrate", action="store_true", help="忽略胜率缓存 TTL，强制刷新")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    try:
        event = normalize_event(fetch_event(args.slug))
        time.sleep(0.3)
        event = attach_holders_to_event(event, limit=min(args.limit, 20))
        policy = load_policy(skill_root() / "templates" / "auto_trade_policy.yaml")
        profiles = None
        if args.with_profiles:
            print("反查钱包画像（首次较慢，TTL 内复用缓存）…")
            profiles = attach_profiles_to_event(event, policy=policy, force=args.force_profile)
            print(f"  完成 {len(profiles)} 个画像")
        winrates = None
        if args.with_winrate:
            print("反查 top holders 历史已结算胜率（翻页较慢，TTL 内复用缓存）…")
            winrates = attach_winrate_to_event(
                event,
                min_sample=args.winrate_min_sample,
                max_pages=args.winrate_max_pages,
                ttl_days=args.winrate_ttl_days,
                soccer_only=args.winrate_soccer_only,
                force=args.force_winrate,
            )
            trusted = sum(1 for v in winrates.values() if v.get("trustworthy"))
            print(f"  完成 {len(winrates)} 个钱包胜率（达样本门槛 {trusted} 个，其余系数=1.0）")
        event = analyze_event(event, profiles=profiles, policy=policy, winrates=winrates)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2

    leans = rank_market_outcomes(event, use_weighted=bool(args.with_profiles or args.with_winrate))
    if args.with_model_anchor:
        print("拉取 steodose 模型公允价做只读对照（不修改资金观察分）…")
        payload = load_model_payload(mirror_first=args.model_anchor_mirror_first)
        apply_model_anchor(event, leans, payload, cap=args.model_anchor_cap)
        confirms = sum(1 for l in leans if l.get("anchor_flag") == "model_confirms")
        flagged = sum(1 for l in leans if l.get("needs_review"))
        suffix = "（未取到模型数据，已降级为零调整）" if not payload else ""
        print(f"  锚点完成：模型确认 {confirms} 项、需人工复核 {flagged} 项{suffix}")
    event["leans"] = leans
    event["auxiliary_wallet_evidence"] = {
        **auxiliary_signal_metadata(reason="wallet_factor_not_promoted"),
        "score_field": "wallet_observation_score",
        "compatibility_alias": "lean_score",
        "score_label": "资金观察分",
    }

    out_path = args.out or (skill_root() / "data" / "polymarket_events" / f"{path_slug(args.slug)}_analysis.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"分析 JSON: {out_path}")

    report = render_report(event, leans)
    report_path = args.report or (skill_root() / "reports" / "trade_plans" / f"{path_slug(args.slug)}_whales.md")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    print(f"报告: {report_path}")
    print()
    print(report)

    if args.push:
        push_summary(event, leans)
        print("\n(已发送 飞书 摘要推送)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
