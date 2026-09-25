#!/usr/bin/env python3
"""赛中情绪交易"大脑"：进球武装 → 盘口恐慌确认 → 决策意图（抄底强队/平、止盈、撤单）。

这是赛中引擎的事件驱动循环，区别于定时轮询的 monitor_binance_market.py。它把
两层证据组合成"足够证据才动手"：

  1. 比分优先：先用最快实时源（fetch_live_score：ESPN 主 / FotMob 备）拿到
     进球/红牌等比分事件 → "武装"策略。
  2. 盘口确认：进球后在 panic_confirm.window_seconds 窗口内观察 Polymarket 盘口
     是否真出现恐慌式反向波动（≥ min_price_move_pct%）→ 才"确认"。
  3. 没恐慌就撤单：窗口超时仍无恐慌证据 → 产出撤单意图、进入冷却，杜绝无效买卖。

安全边界（重要）：
  - 本脚本【绝不】直接调用真实下单接口。它只产出"决策意图"，写入
    data/inplay_intents/<slug>.jsonl 与事件日志 data/inplay_events/<slug>.jsonl，
    并推送飞书。真实执行仍需人工/单独运行 binance_place_order.py（带 --allow-real-*
    与 SAS 闸门）。这保证"先 paper 验证再放开真钱"。
  - trade_mode_in_play 默认 monitor_only；即便 auto_guarded 也只把意图标为 pending，
    不在本进程内触发真实成交。

复用：fetch_live_score（get_matches/match_filter/detect_goal）、
      fetch_polymarket_event（fetch_event/normalize_event）、
      binance_common（load_policy/load_env/skill_root）、notify。

用法：
  # 单轮冒烟（赛前应为 watching、无意图）
  python3 monitor_inplay.py --slug fifwc-fra-swe-2026-06-30 --once
  # 盯一场（赛中事件驱动）
  python3 monitor_inplay.py --slug fifwc-nld-mar-2026-06-29 --watch --interval 12
  # 批量（复用 daily_matches.csv 的 slug 列）
  python3 monitor_inplay.py --matches-csv ../templates/daily_matches.csv --watch

仅依赖标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_common import load_env, load_policy, skill_root  # noqa: E402
from fetch_polymarket_event import fetch_event, normalize_event  # noqa: E402
from fetch_live_score import get_matches, match_filter, detect_goal  # noqa: E402

try:
    from notify import notify  # noqa: E402
except Exception:  # pragma: no cover
    def notify(*_args, **_kwargs) -> None:  # type: ignore
        return None


# --------------------------------------------------------------------------
# 阶段判定（与 live_trade_policy.yaml.phase_exposure 的键对应）
# --------------------------------------------------------------------------
def parse_minute(minute_str: str | None) -> int:
    """把 ESPN/FotMob 的分钟串（如 "67'"、"45'+2'"、"90+5"）解析成整数分钟。"""
    if not minute_str:
        return 0
    s = str(minute_str).replace("'", "").strip()
    if not s:
        return 0
    nums = re.findall(r"\d+", s)
    if not nums:
        return 0
    total = int(nums[0])
    if "+" in s and len(nums) > 1:
        total += int(nums[1])
    return total


def phase_from_minute(minute: int, status: str) -> str:
    """返回 phase_exposure 的键名。"""
    if status == "halftime":
        return "halftime"
    if minute <= 0:
        return "pregame"
    if minute <= 25:
        return "early_0_25"
    if minute <= 45:
        return "mid_25_45"
    if minute <= 75:
        return "second_60"
    return "late_75"


# --------------------------------------------------------------------------
# 盘口解析（Polymarket moneyline 三路：每路是独立 YES 市场）
# --------------------------------------------------------------------------
def _first_word(name: str) -> str:
    return (name or "").strip().split()[0] if (name or "").strip() else ""


def pick_moneyline(event: dict[str, Any], home: str, away: str) -> dict[str, Any] | None:
    """从 normalize_event 的 markets 里挑出 moneyline 三路（HOME/AWAY/DRAW）。

    返回 {"HOME": leg, "AWAY": leg, "DRAW": leg, "fav_key": "HOME"/"AWAY"}，
    leg = {"token", "price", "name", "question"}。任一路缺失返回 None。
    """
    hw, aw = _first_word(home), _first_word(away)
    legs: dict[str, dict[str, Any]] = {}
    for m in event.get("markets", []) or []:
        q = (m.get("question") or "").lower()
        outs = m.get("outcomes") or []
        if not outs:
            continue
        yes = outs[0]  # YES = 该结果发生
        leg = {
            "token": yes.get("clob_token_id", ""),
            "price": current_price(m, yes),
            "name": m.get("group_item") or m.get("question", ""),
            "question": m.get("question", ""),
        }
        if "draw" in q or "tie" in q:
            legs.setdefault("DRAW", leg)
        elif hw and hw.lower() in q:
            legs.setdefault("HOME", leg)
        elif aw and aw.lower() in q:
            legs.setdefault("AWAY", leg)
    if not all(k in legs for k in ("HOME", "AWAY", "DRAW")):
        return None
    legs["fav_key"] = "HOME" if legs["HOME"]["price"] >= legs["AWAY"]["price"] else "AWAY"
    return legs


def current_price(market: dict[str, Any], outcome: dict[str, Any]) -> float:
    """现价：优先盘口中值(best_bid/ask)，回退 last_trade_price，再回退 outcome.price。"""
    bid = market.get("best_bid") or 0.0
    ask = market.get("best_ask") or 0.0
    if bid > 0 and ask > 0:
        return round((bid + ask) / 2.0, 4)
    ltp = market.get("last_trade_price") or 0.0
    if ltp > 0:
        return round(ltp, 4)
    return round(outcome.get("price") or 0.0, 4)


# --------------------------------------------------------------------------
# 仓位/价格约束（沿用 live_trade_policy.yaml + auto_trade_policy.late_stage_price）
# --------------------------------------------------------------------------
def clamp_amount_by_price(amount: float, price: float, policy: dict[str, Any]) -> tuple[float, str]:
    """按价格阶梯收敛下单金额。返回 (允许金额, 原因)。"""
    ladder = policy.get("price_ladder", {})
    no_buy = ladder.get("no_buy_cap", 0.95)
    main_cap = ladder.get("in_play_main_cap", 0.80)
    small_cap = ladder.get("small_position_cap", 0.90)
    if price >= no_buy:
        return 0.0, f"现价 {price} ≥ 不买线 {no_buy}"
    if price >= small_cap:
        return 0.0, f"现价 {price} ≥ 小仓上限 {small_cap}（仅允许对冲，不主动开仓）"
    if price > main_cap:
        return round(min(amount, 20.0), 2), f"现价 {price} 处 {main_cap}-{small_cap} 区间，限小仓 ≤20U"
    return round(amount, 2), "价格在主仓区间"


# --------------------------------------------------------------------------
# 决策：弱队进球 → 恐慌确认 → 抄底强队+平 / 撤单
# --------------------------------------------------------------------------
def decide_panic(state: dict[str, Any], legs: dict[str, Any], policy: dict[str, Any], now_ts: float) -> dict[str, Any]:
    """对已 armed 的状态做盘口恐慌确认。返回决策 dict（含 verdict 与意图列表）。"""
    pc = policy.get("panic_confirm", {})
    window = pc.get("window_seconds", 120)
    min_move = pc.get("min_price_move_pct", 6) / 100.0
    fav_key = state.get("fav_key", "HOME")
    baseline = state.get("armed_baseline", {})
    armed_event = state.get("armed_event", {})
    elapsed = now_ts - state.get("armed_at_ts", now_ts)

    base_fav = baseline.get(fav_key, 0.0)
    cur_fav = legs[fav_key]["price"]
    move = base_fav - cur_fav  # favorite 失球后应下跌（正值=确实跌）

    goal_team = (armed_event.get("team") or "").lower()
    fav_name = legs[fav_key]["name"].lower()
    dog_scored = goal_team and goal_team not in fav_name  # 进球方不是热门 = 热门落后

    result: dict[str, Any] = {
        "verdict": "waiting",
        "elapsed": round(elapsed, 1),
        "fav_price_move": round(move, 4),
        "intents": [],
    }

    # 热门进球（顺势）：不做情绪逆向，提示复核止盈
    if not dog_scored:
        result["verdict"] = "favorite_scored_hold"
        return result

    # 弱队进球 + 热门价反向下跌达阈值 → 恐慌确认
    if move >= min_move:
        result["verdict"] = "panic_confirmed"
        result["intents"] = build_reload_intents(state, legs, policy)
        return result

    # 窗口超时仍无恐慌 → 撤单/不动
    if elapsed >= window:
        result["verdict"] = "no_panic_cancel" if pc.get("no_panic_cancel", True) else "no_panic_skip"
        if result["verdict"] == "no_panic_cancel":
            result["intents"] = [{
                "action": "CANCEL",
                "reason": f"进球后 {window}s 内盘口未现恐慌（fav 仅动 {move:+.3f}），撤掉挂单/不执行",
            }]
    return result


def build_reload_intents(state: dict[str, Any], legs: dict[str, Any], policy: dict[str, Any]) -> list[dict[str, Any]]:
    """恐慌确认后：抄底强队 moneyline + 小仓平局（情绪逆向）。受 reload_favorite 约束。"""
    rf = policy.get("reload_favorite", {})
    phase = state.get("phase", "second_60")
    phase_cap = policy.get("phase_exposure", {}).get(phase, 40)
    fav_key = state.get("fav_key", "HOME")
    fav_leg = legs[fav_key]
    draw_leg = legs["DRAW"]
    minute = state.get("minute", 0)
    remaining = max(0, 90 - minute)

    intents: list[dict[str, Any]] = []
    if not rf.get("enabled", True):
        return intents
    if remaining < rf.get("min_minutes_remaining", 20):
        intents.append({"action": "SKIP", "reason": f"剩余 {remaining} 分 < 抄底所需 {rf.get('min_minutes_remaining', 20)} 分"})
        return intents

    # 回测门控①：仅对"赛前明显热门"抄底（荷兰 0.41 这类非强热门失球后抄底亏，NO-GO）
    pregame_fav = state.get("pregame_fav_price") or state.get("armed_baseline", {}).get(fav_key, 0.0)
    min_pregame = rf.get("min_pregame_fav", 0.50)
    if pregame_fav < min_pregame:
        intents.append({"action": "SKIP", "reason": f"赛前热门价 {pregame_fav:.3f} < {min_pregame}（非强热门，回测无 edge，不抄底）"})
        return intents

    # 抄底强队：跌破 price_drop_below 才算"打折足够"，但低于 min_price_floor 是接飞刀（荷兰跌到0.095）
    drop_below = rf.get("price_drop_below", 0.45)
    floor = rf.get("min_price_floor", 0.20)
    if fav_leg["price"] < floor:
        intents.append({"action": "SKIP", "reason": f"强队现价 {fav_leg['price']} < 地板 {floor}（深度落后接飞刀，回测亏，不抄）"})
    elif fav_leg["price"] <= drop_below:
        amount = min(rf.get("max_usdt", 30), phase_cap)
        amt, why = clamp_amount_by_price(amount, fav_leg["price"], policy)
        if amt > 0:
            intents.append({
                "action": "BUY", "market_type": "moneyline", "outcome": fav_leg["name"],
                "token_id": fav_leg["token"], "price": fav_leg["price"], "amount_usdt": amt,
                "keep_for_settlement": rf.get("keep_for_settlement", True),
                "reason": f"弱队进球致强队打折至 {fav_leg['price']}（≤{drop_below}），恐慌确认后抄底（{why}）",
            })
    else:
        intents.append({"action": "SKIP", "reason": f"强队现价 {fav_leg['price']} 未跌破 {drop_below}，不抄底"})

    # 小仓平局（吃情绪回摆 / 留结算）
    draw_amount = min(20.0, phase_cap)
    amt_d, why_d = clamp_amount_by_price(draw_amount, draw_leg["price"], policy)
    if amt_d > 0:
        intents.append({
            "action": "BUY", "market_type": "draw", "outcome": draw_leg["name"],
            "token_id": draw_leg["token"], "price": draw_leg["price"], "amount_usdt": round(amt_d * 0.5, 2),
            "keep_for_settlement": True,
            "reason": f"情绪逆向：弱队进球后小仓平局（{why_d}）",
        })
    return intents


# --------------------------------------------------------------------------
# 状态持久化 + 落盘
# --------------------------------------------------------------------------
def state_path(data_dir: Path, slug: str) -> Path:
    return data_dir / "inplay_state" / f"{slug}.json"


def load_state(data_dir: Path, slug: str) -> dict[str, Any]:
    p = state_path(data_dir, slug)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"slug": slug, "status": "watching", "last_score": None, "fav_key": None}


def save_state(data_dir: Path, slug: str, state: dict[str, Any]) -> None:
    p = state_path(data_dir, slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def append_jsonl(data_dir: Path, sub: str, slug: str, record: dict[str, Any]) -> None:
    p = data_dir / sub / f"{slug}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _now() -> float:
    return time.time()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 单轮
# --------------------------------------------------------------------------
def run_cycle(slug: str, policy: dict[str, Any], env: dict[str, str], data_dir: Path, mode: str, verbose: bool = True) -> dict[str, Any]:
    """对一场比赛跑一轮：取比分+盘口 → 状态机 → 落盘/推送意图。返回本轮快照。"""
    state = load_state(data_dir, slug)
    now_ts = _now()

    # 冷却中：直接返回
    if state.get("status") == "cooldown" and now_ts < state.get("cooldown_until_ts", 0):
        if verbose:
            print(f"[{slug}] 冷却中（剩 {state['cooldown_until_ts'] - now_ts:.0f}s）")
        return {"slug": slug, "status": "cooldown"}

    # 1. 盘口
    try:
        ev_norm = normalize_event(fetch_event(slug))
    except Exception as exc:  # noqa: BLE001
        if verbose:
            print(f"[{slug}] 盘口拉取失败：{exc}")
        return {"slug": slug, "error": f"event:{exc}"}
    home, away = ev_norm.get("home", ""), ev_norm.get("away", "")
    legs = pick_moneyline(ev_norm, home, away)
    if not legs:
        if verbose:
            print(f"[{slug}] 未解析到 moneyline 三路，跳过")
        return {"slug": slug, "error": "no_moneyline"}

    # 2. 实时比分
    matches, used, errors = get_matches("auto", "fifa.world", None, 10)
    targets = match_filter(matches, f"{home} {away}", None)
    score = targets[0] if targets else None
    minute = parse_minute(score.get("minute")) if score else 0
    status = score.get("status") if score else "scheduled"
    phase = phase_from_minute(minute, status)

    state["fav_key"] = legs["fav_key"]
    state["phase"] = phase
    state["minute"] = minute
    # 记录赛前热门价（reload_favorite.min_pregame_fav 门控用）；仅开赛前/极早期首次记录
    if state.get("pregame_fav_price") is None and (status == "scheduled" or minute <= 1):
        state["pregame_fav_price"] = legs[legs["fav_key"]]["price"]

    snapshot = {
        "ts": int(now_ts * 1000), "iso": _now_iso(), "slug": slug,
        "home": home, "away": away, "minute": minute, "phase": phase,
        "status": status, "score_src": used,
        "prices": {k: legs[k]["price"] for k in ("HOME", "AWAY", "DRAW")},
        "fav_key": legs["fav_key"],
    }

    # 3. 进球检测
    prev_score = tuple(state["last_score"]) if state.get("last_score") else None
    goal = detect_goal(prev_score, score) if score else None
    if score:
        state["last_score"] = [score.get("home_score") or 0, score.get("away_score") or 0]

    decision: dict[str, Any] = {"verdict": state.get("status", "watching")}

    # 4. 状态机
    if goal and state.get("status") in (None, "watching"):
        state["status"] = "armed"
        state["armed_at_ts"] = now_ts
        state["armed_event"] = goal
        state["armed_baseline"] = {k: legs[k]["price"] for k in ("HOME", "AWAY", "DRAW")}
        decision = {"verdict": "armed", "event": goal}
        line = f"⚽ 武装：{goal.get('team')} {goal.get('minute') or ''} → {goal.get('new_score')}（{home} vs {away}）"
        append_jsonl(data_dir, "inplay_events", slug, {**snapshot, "event": "armed", "goal": goal})
        notify(f"[赛中武装] {home} vs {away}", line, "abnormal", env=env or None, card_summary="进球/红牌事件触发赛中武装", card_color="orange")
        if verbose:
            print(f"[{slug}] {line}")
    elif state.get("status") == "armed":
        decision = decide_panic(state, legs, policy, now_ts)
        append_jsonl(data_dir, "inplay_events", slug, {**snapshot, "event": "panic_check", "decision": decision})
        for intent in decision.get("intents", []):
            intent.update({"ts": int(now_ts * 1000), "slug": slug, "match": f"{home} vs {away}", "mode": mode,
                           "minute": minute, "phase": phase, "status": "pending"})
            append_jsonl(data_dir, "inplay_intents", slug, intent)
        if decision["verdict"] in ("panic_confirmed", "no_panic_cancel", "favorite_scored_hold"):
            # 结束本次武装周期，进入冷却
            cooldown = policy.get("panic_confirm", {}).get("cancel_cooldown_seconds", 60)
            state["status"] = "cooldown"
            state["cooldown_until_ts"] = now_ts + cooldown
            _push_decision(home, away, decision, env)
        if verbose:
            print(f"[{slug}] 恐慌确认={decision['verdict']} fav动={decision.get('fav_price_move')} 意图={len(decision.get('intents', []))}")
    else:
        if verbose:
            print(f"[{slug}] {home} {snapshot['prices']['HOME']} / 平 {snapshot['prices']['DRAW']} / {away} {snapshot['prices']['AWAY']} | {minute}' {status} | 监视中")

    save_state(data_dir, slug, state)
    return {**snapshot, "decision": decision}


def _push_decision(home: str, away: str, decision: dict[str, Any], env: dict[str, str]) -> None:
    intents = decision.get("intents", [])
    actionable = [i for i in intents if i.get("action") in ("BUY", "SELL", "CANCEL")]
    if not actionable:
        return
    lines = [f"{i['action']} {i.get('outcome', '')} {i.get('amount_usdt', i.get('reason', ''))}".strip() for i in actionable]
    color = "red" if decision["verdict"] == "panic_confirmed" else "grey"
    notify(
        f"[赛中决策·{decision['verdict']}] {home} vs {away}",
        "\n".join(f"· {i.get('reason', '')}" for i in actionable),
        "abnormal", env=env or None,
        card_fields=[{"label": i["action"], "value": i.get("reason", "")} for i in actionable],
        card_summary="赛中恐慌确认意图（需人工/单独执行 binance_place_order）",
        card_color=color,
    )


def read_slugs_csv(path: Path) -> list[str]:
    """读 CSV 第一列里的 Polymarket slug。

    daily_matches.csv 第一列是队名（给 monitor_whale_flows --match 用），不是 slug；
    本函数只保留"像 slug"的行（含 '-' 且无空格），队名行跳过并提示，避免静默失败。
    """
    slugs: list[str] = []
    skipped: list[str] = []
    if not path.exists():
        return slugs
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.lower() in ("slug", "match"):
            continue
        first = line.split(",")[0].strip()
        if " " in first or "-" not in first:
            skipped.append(first)
            continue
        slugs.append(first)
    if skipped:
        print(f"# 跳过 {len(skipped)} 行非 slug（如 {skipped[0]!r}）：monitor_inplay 需 Polymarket slug，"
              f"请改用 --slugs 直传或提供含 slug 列的 CSV。", file=sys.stderr)
    return slugs


def read_slugs_daily_json(data_dir: Path, max_age_hours: float = 36.0) -> list[str]:
    """从 daily_world_cup_scan 产物里读取仍值得盯的 Polymarket slug。

    这用于服务器 systemd 常驻：不再把今晚三场写死在 unit 里。daily scan/analysis
    每次更新 ``data/polymarket_events/daily_*.json`` 后，本脚本下一轮会自动拿到新的
    今日/明日比赛。已开赛超过约一场时长的 slug 会被剔除，避免长期空转。
    """
    root = data_dir / "polymarket_events"
    files = sorted(root.glob("daily_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    now = datetime.now(timezone.utc)
    slugs: list[str] = []
    seen: set[str] = set()
    for path in files[:4]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in payload.get("results", []) or []:
            event = item.get("event", item)
            slug = event.get("slug") or event.get("event_slug")
            if not slug or slug in seen:
                continue
            start = event.get("start_time") or event.get("startTime") or ""
            if start:
                try:
                    dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    age_h = (now - dt).total_seconds() / 3600.0
                    if age_h > max_age_hours:
                        continue
                except ValueError:
                    pass
            seen.add(slug)
            slugs.append(slug)
    return slugs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="赛中情绪交易大脑：进球武装→盘口恐慌确认→决策意图（只产意图，不真实下单）")
    ap.add_argument("--slug", help="单场 Polymarket event slug，如 fifwc-nld-mar-2026-06-29")
    ap.add_argument("--slugs", nargs="*", help="批量：直接传多个 slug（推荐的批量入口）")
    ap.add_argument("--matches-csv", type=Path, help="批量：含 slug 列的 CSV（注意 daily_matches.csv 是队名列，不适用）")
    ap.add_argument("--from-daily-json", action="store_true", help="从 data/polymarket_events/daily_*.json 自动读取未结束比赛 slug")
    ap.add_argument("--daily-json-max-age-hours", type=float, default=36.0, help="读取 daily json 时保留开赛后多少小时内的比赛")
    ap.add_argument("--policy", type=Path, default=skill_root() / "templates" / "live_trade_policy.yaml")
    ap.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    ap.add_argument("--mode", choices=["monitor_only", "paper", "confirm", "auto_restricted", "auto_guarded"], help="覆盖 trade_mode_in_play")
    ap.add_argument("--watch", action="store_true", help="持续轮询")
    ap.add_argument("--once", action="store_true", help="只跑一轮（冒烟）")
    ap.add_argument("--interval", type=int, help="轮询间隔秒（默认取策略或 12）")
    ap.add_argument("--max-polls", type=int, help="最多轮询次数")
    ap.add_argument("--env", type=Path, default=None)
    args = ap.parse_args(argv)

    policy = load_policy(args.policy)
    mode = args.mode or policy.get("trade_mode_in_play", "monitor_only")
    interval = args.interval or policy.get("panic_confirm", {}).get("window_seconds", 12)
    if interval > 30:
        interval = 15  # 赛中轮询不宜过疏
    env = load_env(args.env) if mode in {"confirm", "auto_guarded"} else {}

    slugs: list[str] = []
    if args.slug:
        slugs = [args.slug]
    elif args.slugs:
        slugs = list(args.slugs)
    elif args.matches_csv:
        slugs = read_slugs_csv(args.matches_csv)
    elif args.from_daily_json:
        slugs = read_slugs_daily_json(args.data_dir, args.daily_json_max_age_hours)
    if not slugs and not (args.watch and args.from_daily_json):
        print("请提供 --slug / --slugs（推荐批量）/ --matches-csv（含 slug 列）。")
        return 1

    print(f"# monitor_inplay 模式={mode} 间隔={interval}s 场次={len(slugs)}")
    print("# 安全：本进程只产出决策意图（落盘 data/inplay_intents + 推送），不触发真实成交。")

    if args.once or not args.watch:
        for slug in slugs:
            run_cycle(slug, policy, env, args.data_dir, mode)
        return 0

    polls = 0
    try:
        while True:
            polls += 1
            if args.from_daily_json:
                slugs = read_slugs_daily_json(args.data_dir, args.daily_json_max_age_hours)
                if not slugs:
                    print("# 暂无 daily json slug，等待下一轮。")
                    time.sleep(interval)
                    continue
            for slug in slugs:
                try:
                    run_cycle(slug, policy, env, args.data_dir, mode)
                except Exception as exc:  # noqa: BLE001
                    print(f"[{slug}] 本轮异常：{exc}")
            if args.max_polls and polls >= args.max_polls:
                print(f"# 达到 max-polls={args.max_polls}，停止。")
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n# monitor_inplay 已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
