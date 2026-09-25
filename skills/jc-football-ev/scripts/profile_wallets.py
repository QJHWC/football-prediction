#!/usr/bin/env python3
"""Profile Polymarket wallets using settled soccer-event history.

For each wallet, fetches:
  - /value?user=<addr>   -> current portfolio USD
  - /positions?user=<addr> -> current exposure, focus and hedge/bot detection
  - /closed-positions     -> settled soccer PnL/ROI/entry price and event-level
                             Wilson lower bound

Classifies into: smart_money / directional_whale / hft_bot / market_maker /
unknown.  Current-position ``cashPnl`` is retained only as a valuation
observation and is never evidence of historical skill.

Disk cache: data/whale_profiles/<wallet>.json with TTL (profile_cache_hours).
Re-running within TTL skips network calls.

CLI:
  python3 profile_wallets.py --wallets 0xabc... 0xdef... --limit 5
  python3 profile_wallets.py --from-event <event_with_holders.json>
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from binance_common import get_json, load_policy, md_table, skill_root
from wallet_signal_integrity import (
    SCHEMA_VERSION,
    history_multiplier,
    summarize_settled_soccer_history,
)

DATA_API = "https://data-api.polymarket.com"
PAGE_SIZE = 50
PROFILE_SCHEMA_VERSION = 2


def parse_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def cache_path(data_dir: Path, wallet: str) -> Path:
    return data_dir / "whale_profiles" / f"{wallet.lower()}.json"


def fresh_cache(path: Path, ttl_hours: float) -> dict[str, Any] | None:
    if not path.exists():
        return None
    age_h = (time.time() - path.stat().st_mtime) / 3600.0
    if age_h > ttl_hours:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("profile_schema_version") != PROFILE_SCHEMA_VERSION:
            return None
        return payload
    except (OSError, json.JSONDecodeError):
        return None


def fetch_value(wallet: str) -> float:
    try:
        data = get_json(f"{DATA_API}/value?user={wallet}", timeout=15, retries=1)
        if isinstance(data, list) and data:
            return parse_float(data[0].get("value"))
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def fetch_positions(wallet: str, limit: int = 500) -> list[dict[str, Any]]:
    try:
        data = get_json(
            f"{DATA_API}/positions?user={wallet}&limit={limit}&sortBy=CURRENT&sortDirection=DESC",
            timeout=20,
            retries=1,
        )
        if isinstance(data, list):
            return data
    except Exception:  # noqa: BLE001
        pass
    return []


def fetch_closed_positions(wallet: str, max_pages: int = 6, sleep: float = 0.2) -> list[dict[str, Any]]:
    """Fetch paginated settled history from the public read-only Data API."""

    rows: list[dict[str, Any]] = []
    for page in range(max(0, max_pages)):
        offset = page * PAGE_SIZE
        data = get_json(
            f"{DATA_API}/closed-positions?user={wallet}&limit={PAGE_SIZE}&offset={offset}",
            timeout=20,
            retries=1,
        )
        if not isinstance(data, list):
            raise RuntimeError("closed-positions API returned an unexpected payload")
        if not data:
            break
        rows.extend(data)
        if len(data) < PAGE_SIZE:
            break
        time.sleep(sleep)
    return rows


# 上限护栏：单条仓位价值超过此值视为 negRisk 异常，忽略
MAX_REASONABLE_POSITION_USD = 5_000_000


def summarize_positions(positions: list[dict[str, Any]]) -> dict[str, Any]:
    by_condition: dict[str, dict[str, float]] = {}
    world_cup_value = 0.0
    sports_keywords = ("fifwc", "world-cup", "fifa", "world cup")
    current_open_cash_pnl = 0.0
    total_value = 0.0
    distinct_events = set()
    safety_positions = 0
    abnormal_positions = 0
    for p in positions:
        cur_val = parse_float(p.get("currentValue"))
        if cur_val > MAX_REASONABLE_POSITION_USD:
            abnormal_positions += 1
            continue
        cond = str(p.get("conditionId") or "")
        outcome = str(p.get("outcome") or "")
        slug = str(p.get("slug") or "").lower()
        event_slug = str(p.get("eventSlug") or "").lower()
        title = str(p.get("title") or "").lower()
        blob = f"{slug} {event_slug} {title}"
        if any(k in blob for k in sports_keywords):
            world_cup_value += cur_val
        current_open_cash_pnl += parse_float(p.get("cashPnl"))
        total_value += cur_val
        cur_price = parse_float(p.get("curPrice"))
        avg_price = parse_float(p.get("avgPrice"))
        if max(cur_price, avg_price) >= 0.95:
            safety_positions += 1
        ev = str(p.get("eventId") or p.get("eventSlug") or "")
        if ev:
            distinct_events.add(ev)
        if cond:
            entry = by_condition.setdefault(cond, {"Yes": 0.0, "No": 0.0, "other": 0.0})
            key = outcome if outcome in {"Yes", "No"} else "other"
            entry[key] += cur_val
    return {
        "position_count": len(positions),
        "distinct_event_count": len(distinct_events),
        "by_condition": by_condition,
        "world_cup_value_usd": round(world_cup_value, 2),
        "total_value_from_positions": round(total_value, 2),
        "current_open_cash_pnl_usd": round(current_open_cash_pnl, 2),
        "current_open_cash_pnl_is_capability_evidence": False,
        "safety_position_count": safety_positions,
        "abnormal_position_count": abnormal_positions,
        "positions_truncated": len(positions) >= 500,
    }


def classify(profile: dict[str, Any], policy: dict[str, Any]) -> tuple[str, float, list[str]]:
    """Return (class, follow_weight 0-1, notes)."""
    cfg = policy.get("holder_analysis", {})
    bot_n = int(cfg.get("bot_market_count", 150))
    min_events = int(cfg.get("smart_money_min_soccer_events", 20))
    sm_pnl = parse_float(
        cfg.get("smart_money_min_historical_soccer_pnl_usd", cfg.get("smart_money_min_pnl_usd", 5000))
    )
    sm_roi = parse_float(cfg.get("smart_money_min_soccer_roi", 0.02))
    sm_wilson = parse_float(cfg.get("smart_money_min_soccer_wilson_lb", 0.50))
    sm_max_entry = parse_float(cfg.get("smart_money_max_entry_price", 0.90))
    sm_max_hedged_ratio = parse_float(cfg.get("smart_money_max_hedged_event_ratio", 0.20))
    sm_value = parse_float(cfg.get("smart_money_min_value_usd", 30000))
    sm_max_mkts = int(cfg.get("smart_money_max_market_count", 60))
    wc_focus = parse_float(cfg.get("worldcup_focus_min_ratio", 0.20))
    hedge_min = parse_float(cfg.get("hedger_min_both_sides_usd", 1000))

    notes: list[str] = []
    by_cond = profile.get("by_condition", {})
    hedger_conds = [c for c, sides in by_cond.items() if sides.get("Yes", 0) >= hedge_min and sides.get("No", 0) >= hedge_min]
    hedger_ratio = (len(hedger_conds) / max(len(by_cond), 1)) if by_cond else 0.0
    pos_count = profile.get("position_count", 0)
    distinct_evt = profile.get("distinct_event_count", 0)
    total_value = profile.get("value_usd") or profile.get("total_value_from_positions", 0)
    wc_value = profile.get("world_cup_value_usd", 0)
    wc_ratio = (wc_value / total_value) if total_value > 0 else 0.0
    safety = profile.get("safety_position_count", 0)
    safety_ratio = safety / max(pos_count, 1)
    history_n = int(parse_float(profile.get("soccer_settled_event_count")))
    history_pnl = parse_float(profile.get("soccer_pnl_usd"))
    history_roi = parse_float(profile.get("soccer_roi"))
    history_wilson = parse_float(profile.get("soccer_win_rate_wilson_lb"))
    entry_price = parse_float(profile.get("soccer_entry_price_weighted"), 1.0)
    hedged_events = int(parse_float(profile.get("soccer_hedged_event_count")))
    hedged_ratio = hedged_events / history_n if history_n > 0 else 0.0
    history_sufficient = bool(
        history_n >= min_events
        and profile.get("historical_sample_sufficient") is True
        and profile.get("history_data_status") == "complete"
    )
    history_qualified = bool(
        history_sufficient
        and history_pnl >= sm_pnl
        and history_roi >= sm_roi
        and history_wilson >= sm_wilson
        and entry_price <= sm_max_entry
        and hedged_ratio <= sm_max_hedged_ratio
    )

    if hedger_ratio >= 0.30 and pos_count >= 30:
        notes.append(f"对冲市场比例 {hedger_ratio:.0%}")
        return "market_maker", 0.0, notes
    if distinct_evt >= bot_n:
        notes.append(f"覆盖事件 {distinct_evt}")
        return "hft_bot", 0.0, notes
    if profile.get("abnormal_position_count", 0) > 0:
        notes.append(f"含 {profile['abnormal_position_count']} 条 negRisk 异常仓位，跳过判定")
        return "unknown", 0.0, notes
    if safety_ratio >= 0.40 and pos_count >= 10:
        notes.append(f"安全单比例 {safety_ratio:.0%}")
        return "safety_farmer", 0.0, notes
    if history_qualified and total_value >= sm_value and pos_count <= sm_max_mkts and wc_ratio >= wc_focus:
        notes.append(
            f"足球已结算 {history_n} 事件，PnL ${history_pnl:,.0f}，"
            f"ROI {history_roi:.1%}，Wilson下界 {history_wilson:.1%}，"
            f"入场均价 {entry_price:.3f}，对冲事件 {hedged_ratio:.0%}"
        )
        return "smart_money", 1.00, notes
    if total_value >= sm_value and wc_ratio >= wc_focus:
        history_note = (
            f"足球历史 {history_n} 事件 / PnL ${history_pnl:,.0f} / Wilson {history_wilson:.1%}"
            if history_n
            else "足球已结算样本不足"
        )
        notes.append(f"组合 ${total_value:,.0f}，WC占比 {wc_ratio:.0%}；{history_note}")
        return "directional_whale", 0.65, notes
    notes.append(
        f"组合 ${total_value:,.0f}，足球已结算 {history_n} 事件，"
        f"历史PnL ${history_pnl:,.0f}（当前 cashPnl 不作能力证据）"
    )
    return "unknown", 0.0, notes


def profile_wallet(
    wallet: str,
    data_dir: Path,
    ttl_hours: float,
    force: bool = False,
    *,
    history_max_pages: int = 6,
    min_history_sample: int = 20,
) -> dict[str, Any]:
    wallet = wallet.lower()
    path = cache_path(data_dir, wallet)
    if not force:
        cached = fresh_cache(path, ttl_hours)
        if cached:
            cached["_cached"] = True
            return cached
    value = fetch_value(wallet)
    time.sleep(0.2)
    positions = fetch_positions(wallet)
    summary = summarize_positions(positions)
    try:
        closed_positions = fetch_closed_positions(wallet, max_pages=history_max_pages)
        history = summarize_settled_soccer_history(
            closed_positions,
            min_sample=min_history_sample,
            include_event_samples=True,
        )
        history_complete = len(closed_positions) < max(0, history_max_pages) * PAGE_SIZE
        history["history_data_status"] = "complete" if history_complete else "truncated"
        history["history_pages_limit"] = history_max_pages
        if not history_complete:
            history["historical_sample_sufficient"] = False
            history["history_quality_reason"] = "closed_positions_pagination_truncated"
    except Exception as exc:  # noqa: BLE001 - fail closed: never infer skill
        history = summarize_settled_soccer_history(
            [],
            min_sample=min_history_sample,
            include_event_samples=True,
        )
        history["history_data_status"] = "unavailable"
        history["history_quality_reason"] = str(exc)
        history["historical_sample_sufficient"] = False
    history["history_observation_multiplier"] = history_multiplier(history, min_history_sample)
    summary.update(history)
    summary["value_usd"] = value
    summary["wallet"] = wallet
    summary["fetched_at"] = int(time.time())
    summary["profile_schema_version"] = PROFILE_SCHEMA_VERSION
    summary["wallet_signal_schema_version"] = SCHEMA_VERSION
    summary["_cached"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def profile_many(
    wallets: list[str],
    data_dir: Path,
    ttl_hours: float,
    sleep: float = 0.4,
    force: bool = False,
    *,
    history_max_pages: int = 6,
    min_history_sample: int = 20,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i, w in enumerate(wallets):
        try:
            profile = profile_wallet(
                w,
                data_dir,
                ttl_hours,
                force=force,
                history_max_pages=history_max_pages,
                min_history_sample=min_history_sample,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"warn: {w} 画像失败 {exc}", file=sys.stderr)
            continue
        out[w.lower()] = profile
        if not profile.get("_cached"):
            time.sleep(sleep)
        if i and i % 25 == 0:
            print(f"  画像进度 {i}/{len(wallets)}")
    return out


def render_profile_table(profiles: dict[str, dict[str, Any]], policy: dict[str, Any], limit: int = 20) -> str:
    rows = []
    for wallet, prof in sorted(profiles.items(), key=lambda kv: kv[1].get("value_usd", 0), reverse=True)[:limit]:
        cls, weight, notes = classify(prof, policy)
        rows.append([
            wallet[:10] + "..." + wallet[-4:],
            f"${prof.get('value_usd', 0):,.0f}",
            prof.get("position_count", 0),
            prof.get("distinct_event_count", 0),
            f"${prof.get('world_cup_value_usd', 0):,.0f}",
            prof.get("soccer_settled_event_count", 0),
            f"${prof.get('soccer_pnl_usd', 0):,.0f}",
            f"{parse_float(prof.get('soccer_roi')):.1%}",
            f"{parse_float(prof.get('soccer_win_rate_wilson_lb')):.1%}",
            f"{parse_float(prof.get('soccer_entry_price_weighted')):.3f}",
            prof.get("history_data_status", "unknown"),
            cls,
            f"{weight:.2f}",
            ("; ".join(notes))[:40],
        ])
    return md_table(
        [
            "钱包",
            "组合",
            "当前仓位",
            "当前事件",
            "WC值",
            "足球结算事件",
            "历史PnL",
            "历史ROI",
            "Wilson下界",
            "入场均价",
            "历史状态",
            "类型",
            "观察权重",
            "备注",
        ],
        rows,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Profile Polymarket wallets and classify smart money.")
    parser.add_argument("--wallets", nargs="*", default=[], help="Explicit wallet addresses")
    parser.add_argument("--from-event", type=Path, help="event_with_holders.json — extract wallets from top_holders")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--force", action="store_true", help="Ignore cache TTL")
    parser.add_argument("--history-max-pages", type=int, default=6, help="closed-positions 最大翻页数（每页50）")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    policy = load_policy(args.policy)
    holder_cfg = policy.get("holder_analysis", {})
    ttl = parse_float(holder_cfg.get("profile_cache_hours", 12))
    min_history_sample = int(holder_cfg.get("smart_money_min_soccer_events", 20))

    wallets: list[str] = list(args.wallets)
    if args.from_event:
        event = json.loads(args.from_event.read_text(encoding="utf-8"))
        for m in event.get("markets", []):
            for o in m.get("outcomes", []):
                for h in o.get("top_holders", []):
                    if h.get("wallet"):
                        wallets.append(h["wallet"])
    wallets = sorted({w.lower() for w in wallets if w})
    if not wallets:
        print("没有传入钱包。提供 --wallets 或 --from-event。", file=sys.stderr)
        return 1
    print(f"开始画像 {len(wallets)} 个钱包（TTL {ttl}h）…")
    profiles = profile_many(
        wallets,
        args.data_dir,
        ttl_hours=ttl,
        force=args.force,
        history_max_pages=args.history_max_pages,
        min_history_sample=min_history_sample,
    )
    print(f"完成 {len(profiles)} 个画像。")
    print(render_profile_table(profiles, policy, limit=args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
