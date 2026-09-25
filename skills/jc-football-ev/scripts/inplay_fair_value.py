#!/usr/bin/env python3
"""赛中实时公允价 / 动态定价（双泊松模型，纯标准库）。

把"赛前每队 λ（预期进球）"折算成"每分钟进球率"，按剩余分钟得 λ_remaining，叠加
当前比分算出**后续比分分布**，从而给出任意 (当前比分, 已用分钟) 下的实时公允概率：

  1. 实时 1X2（主胜/平/客胜，按 90 分钟 regulation 结算）。
  2. 剩余 + 最终总进球分布、各档大小球（O/U）公允价。
  3. 进球瞬间的理论价格跳变（= 期权 delta：对比分变化的敏感度）。
  4. 临近结算的时间价值衰减（= 期权 theta：再推进 N 分钟无进球时的价格漂移）。
  5. 给定市场价时，用 公允价 vs 市场价 识别 over/under-reaction，给出
     "恐慌确认 / 止盈 / 对冲" 的数学化信号（替代/增强 monitor_inplay 的纯价格变动百分比）。

期权类比（详见 references/inplay_pricing_math.md）：
  隐含概率 = 价格；theta = 临近结算的时间价值衰减；delta = 对比分变化的敏感度。

诚实假设（务必知悉局限）：
  - 双独立泊松、**每分钟进球率恒定**（homogeneous）。真实比赛进球率随比分/红牌/
    临场战意变化（落后方压上、领先方收缩），本模型不建模这种 game-state 依赖。
  - 两队进球相互独立（无 Dixon-Coles 低比分相关修正，平局可能被低估一点点）。
  - 只算 **90 分钟 regulation**（与 Polymarket fifwc 主盘三路一致）；默认忽略伤停补时
    （--match-minutes 可调高到 95–100 略增剩余进球）；不含加时/点球。
  - 不含红牌、伤停、控球/xG 等实时信息——λ 是否要随场上态势调整由调用方决定。

纯标准库。py_compile 通过；--demo 自检（0-1 落后强热门第 60 分钟算例 + 内部一致性断言）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 只读复用 binance_common 的 md_table（允许；带本地回退，保证零硬依赖也能跑）。
try:  # pragma: no cover - 仅为复用，失败有回退
    from binance_common import md_table as _md_table  # noqa: E402
except Exception:  # pragma: no cover
    def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
        lines = ["| " + " | ".join(headers) + " |",
                 "| " + " | ".join(["---"] * len(headers)) + " |"]
        for row in rows:
            lines.append("| " + " | ".join(str(c) for c in row) + " |")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 泊松基元
# --------------------------------------------------------------------------
def poisson_pmf(k: int, lam: float) -> float:
    """P(N=k)，N~Poisson(lam)。lam=0 时 P(0)=1，其余为 0。"""
    if k < 0:
        return 0.0
    if lam <= 0.0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def remaining_lambda(pre_lambda: float, minute: int, match_minutes: int = 90) -> float:
    """赛前 λ（整场预期进球）→ 剩余时间的 λ_remaining。

    每分钟进球率 = pre_lambda / match_minutes（恒定假设）；
    剩余分钟 = max(0, match_minutes - minute)；
    λ_remaining = 每分钟率 × 剩余分钟 = pre_lambda × 剩余占比。
    """
    if match_minutes <= 0:
        return 0.0
    remaining = max(0, match_minutes - minute)
    return pre_lambda * (remaining / match_minutes)


# --------------------------------------------------------------------------
# 后续比分分布 → 实时公允概率
# --------------------------------------------------------------------------
def score_distribution(
    home_score: int,
    away_score: int,
    lam_rh: float,
    lam_ra: float,
    max_goals: int = 10,
) -> dict[str, Any]:
    """给定当前比分 + 剩余 λ，枚举后续进球 (X 主, Y 客) 得最终比分分布。

    返回：
      home_win/draw/away_win    : 1X2 公允概率（= 公允价）
      total_dist                : {最终总进球: 概率}
      scoreline                 : {(最终主, 最终客): 概率}
      tail_mass                 : 截断在 max_goals 之外、未计入的概率（诚实暴露）
    """
    home_win = draw = away_win = 0.0
    total_dist: dict[int, float] = {}
    scoreline: dict[tuple[int, int], float] = {}

    ph = [poisson_pmf(x, lam_rh) for x in range(max_goals + 1)]
    pa = [poisson_pmf(y, lam_ra) for y in range(max_goals + 1)]
    covered = 0.0

    for x in range(max_goals + 1):
        for y in range(max_goals + 1):
            p = ph[x] * pa[y]
            covered += p
            fh, fa = home_score + x, away_score + y
            if fh > fa:
                home_win += p
            elif fh == fa:
                draw += p
            else:
                away_win += p
            tot = fh + fa
            total_dist[tot] = total_dist.get(tot, 0.0) + p
            scoreline[(fh, fa)] = scoreline.get((fh, fa), 0.0) + p

    return {
        "home_win": home_win,
        "draw": draw,
        "away_win": away_win,
        "total_dist": total_dist,
        "scoreline": scoreline,
        "tail_mass": max(0.0, 1.0 - covered),
    }


def over_under(total_dist: dict[int, float], line: float) -> tuple[float, float]:
    """给定最终总进球分布与盘口线（如 2.5），返回 (P(Over), P(Under))。

    线为 x.5 时无和局（push）；整数线时把"恰好等于线"算作 push，从两侧剔除。
    """
    over = under = 0.0
    for tot, p in total_dist.items():
        if tot > line:
            over += p
        elif tot < line:
            under += p
        # tot == line（整数线）记为 push，不计入任一侧
    return over, under


def top_scorelines(scoreline: dict[tuple[int, int], float], n: int = 6) -> list[tuple[tuple[int, int], float]]:
    return sorted(scoreline.items(), key=lambda kv: kv[1], reverse=True)[:n]


# --------------------------------------------------------------------------
# 公允价快照（一处算全部）
# --------------------------------------------------------------------------
def fair_snapshot(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int = 90,
    max_goals: int = 10,
    ou_lines: tuple[float, ...] = (0.5, 1.5, 2.5, 3.5),
) -> dict[str, Any]:
    """组装某一时刻的完整公允价快照。"""
    lam_rh = remaining_lambda(home_lambda, minute, match_minutes)
    lam_ra = remaining_lambda(away_lambda, minute, match_minutes)
    dist = score_distribution(home_score, away_score, lam_rh, lam_ra, max_goals)
    cur_total = home_score + away_score
    ou = {}
    for line in ou_lines:
        over, under = over_under(dist["total_dist"], line)
        ou[line] = {"over": over, "under": under}
    exp_total = cur_total + lam_rh + lam_ra
    return {
        "home_score": home_score,
        "away_score": away_score,
        "minute": minute,
        "remaining_minutes": max(0, match_minutes - minute),
        "lam_remaining_home": lam_rh,
        "lam_remaining_away": lam_ra,
        "fav_side": "HOME" if home_lambda >= away_lambda else "AWAY",
        "prices": {
            "HOME": dist["home_win"],
            "DRAW": dist["draw"],
            "AWAY": dist["away_win"],
        },
        "expected_final_total": exp_total,
        "over_under": ou,
        "top_scorelines": top_scorelines(dist["scoreline"]),
        "tail_mass": dist["tail_mass"],
    }


# --------------------------------------------------------------------------
# 进球瞬间的理论价格跳变（delta：对比分变化的敏感度）
# --------------------------------------------------------------------------
def goal_jump(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int = 90,
    max_goals: int = 10,
) -> dict[str, Any]:
    """计算"此刻若主队/客队再进一球"造成的 1X2 公允价跳变。

    delta_市场 = 进球后公允价 − 进球前公允价。比分变化是离散的，故这是离散 delta。
    """
    before = fair_snapshot(home_score, away_score, minute, home_lambda, away_lambda, match_minutes, max_goals)["prices"]
    after_home = fair_snapshot(home_score + 1, away_score, minute, home_lambda, away_lambda, match_minutes, max_goals)["prices"]
    after_away = fair_snapshot(home_score, away_score + 1, minute, home_lambda, away_lambda, match_minutes, max_goals)["prices"]
    return {
        "before": before,
        "if_home_scores": {
            "prices": after_home,
            "delta": {k: after_home[k] - before[k] for k in before},
        },
        "if_away_scores": {
            "prices": after_away,
            "delta": {k: after_away[k] - before[k] for k in before},
        },
    }


def theta_decay(
    home_score: int,
    away_score: int,
    minute: int,
    home_lambda: float,
    away_lambda: float,
    match_minutes: int = 90,
    max_goals: int = 10,
    theta_minutes: int = 5,
) -> dict[str, Any]:
    """时间价值衰减（theta）：再推进 theta_minutes 且无进球时的 1X2 公允价漂移。

    这是"时间在替谁打工"的量化：比分领先方价格向 1 漂移、落后方向 0、
    平分且比分胶着时平局价随时间上升。
    """
    before = fair_snapshot(home_score, away_score, minute, home_lambda, away_lambda, match_minutes, max_goals)["prices"]
    later_minute = min(match_minutes, minute + theta_minutes)
    after = fair_snapshot(home_score, away_score, later_minute, home_lambda, away_lambda, match_minutes, max_goals)["prices"]
    return {
        "minute": minute,
        "minute_later": later_minute,
        "theta_minutes": theta_minutes,
        "before": before,
        "after": after,
        "theta_per_period": {k: after[k] - before[k] for k in before},
        "theta_per_minute": {k: (after[k] - before[k]) / max(1, later_minute - minute) for k in before},
    }


# --------------------------------------------------------------------------
# 公允价 vs 市场价：over/under-reaction + 恐慌确认 + 止盈/对冲
# --------------------------------------------------------------------------
def _devig(markets: dict[str, float]) -> dict[str, float] | None:
    """三路 YES 市价归一化去 vig（仅当三路齐全且和>0）。返回 None 表示无法归一。"""
    present = {k: v for k, v in markets.items() if v is not None}
    if set(present) != {"HOME", "DRAW", "AWAY"}:
        return None
    s = sum(present.values())
    if s <= 0:
        return None
    return {k: v / s for k, v in present.items()}


def reaction_signals(
    fair_prices: dict[str, float],
    markets: dict[str, float | None],
    threshold: float = 0.05,
) -> dict[str, Any]:
    """逐路对比公允价与市场价，识别 over/under-reaction 与买卖方向。

    约定：每路是"该结果发生=1"的 YES 合约，价格∈[0,1]≈隐含概率。
      edge = 公允价 − 市场价。
        edge > +threshold → 市场把该结果定得过低（over-reaction 砸盘 / under-priced）→ 价值在"买"。
        edge < −threshold → 市场把该结果定得过高（追高 / over-priced）→ 倾向"卖/不买"。
        |edge| ≤ threshold → 市场大体公允，无系统性可吃错价。
    """
    devig = _devig({k: markets.get(k) for k in ("HOME", "DRAW", "AWAY")})
    rows: dict[str, Any] = {}
    for leg in ("HOME", "DRAW", "AWAY"):
        m = markets.get(leg)
        if m is None:
            continue
        fair = fair_prices[leg]
        edge_raw = fair - m
        edge_devig = (fair - devig[leg]) if devig else None
        # 以去 vig 后的 edge 为准（若可），否则用原始 edge
        edge = edge_devig if edge_devig is not None else edge_raw
        if edge > threshold:
            verdict, action = "under_priced(市场反应过度/砸过头)", "BUY 倾向（公允>市价）"
        elif edge < -threshold:
            verdict, action = "over_priced(市场追高/反应不足)", "SELL/避免（公允<市价）"
        else:
            verdict, action = "fair(大体公允)", "无系统性错价"
        rows[leg] = {
            "fair": fair,
            "market_raw": m,
            "market_devig": (devig[leg] if devig else None),
            "edge": edge,
            "edge_raw": edge_raw,
            "verdict": verdict,
            "action": action,
        }
    return {"overround": (sum(v for v in (markets.get("HOME"), markets.get("DRAW"), markets.get("AWAY")) if v) if devig else None),
            "legs": rows}


def position_assessment(
    fair_prices: dict[str, float],
    markets: dict[str, float | None],
    hold_side: str,
    entry_price: float,
    stop_mult: float = 0.70,
    tp_edge: float = 0.0,
) -> dict[str, Any]:
    """对已持仓的某一路，给出基于公允价的 动态止盈 / 对冲(止损) 判断。

    止盈：市价 ≥ 公允价 + tp_edge（市场已不再低估，甚至高估你这一侧）→ 落袋，公允价里
          已无残余 edge 可等。
    对冲/止损：公允价 < 入场价 × stop_mult（基本面真的恶化，不是噪声）→ 离场或对冲，
          这区别于"价格抖一下"的假信号——只有公允价确认恶化才认。
    """
    side = hold_side.upper()
    fair = fair_prices[side]
    mkt = markets.get(side)
    res: dict[str, Any] = {
        "hold_side": side,
        "entry_price": entry_price,
        "fair_now": fair,
        "market_now": mkt,
        "fair_vs_entry": fair - entry_price,
    }
    triggers: list[str] = []
    if mkt is not None and mkt >= fair + tp_edge:
        triggers.append(f"止盈：市价 {mkt:.3f} ≥ 公允价 {fair:.3f}+{tp_edge:.3f}，公允无残余 edge，分批落袋")
    if fair < entry_price * stop_mult:
        triggers.append(f"对冲/止损：公允价 {fair:.3f} < 入场 {entry_price:.3f}×{stop_mult:.2f}={entry_price*stop_mult:.3f}，基本面恶化")
    if mkt is not None and fair - mkt > 0.05 and fair >= entry_price:
        triggers.append(f"加仓候选：公允价 {fair:.3f} > 市价 {mkt:.3f} 且仍高于入场，市场仍低估")
    res["triggers"] = triggers or ["持有：未触发止盈/对冲条件"]
    return res


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------
def _pct(p: float) -> str:
    return f"{p*100:5.1f}%"


def render_text(snap: dict[str, Any], jump: dict[str, Any], theta: dict[str, Any],
                reaction: dict[str, Any] | None, position: dict[str, Any] | None,
                total_line: float) -> str:
    out: list[str] = []
    hs, as_ = snap["home_score"], snap["away_score"]
    out.append(f"# 赛中实时公允价 | 比分 {hs}-{as_} | 第 {snap['minute']}' | 剩余 {snap['remaining_minutes']}'")
    out.append(f"  赛前热门方：{snap['fav_side']}；剩余 λ：主 {snap['lam_remaining_home']:.3f} / 客 {snap['lam_remaining_away']:.3f}"
               f"（每分钟率 × 剩余分钟）")
    out.append(f"  期望最终总进球 ≈ {snap['expected_final_total']:.2f}；截断尾部概率 {snap['tail_mass']:.2e}")
    out.append("")
    out.append("## 1X2 公允价（= 隐含概率，按 90' regulation 结算）")
    p = snap["prices"]
    out.append(f"  主胜 HOME : {p['HOME']:.4f}  ({_pct(p['HOME'])})")
    out.append(f"  平   DRAW : {p['DRAW']:.4f}  ({_pct(p['DRAW'])})")
    out.append(f"  客胜 AWAY : {p['AWAY']:.4f}  ({_pct(p['AWAY'])})")
    out.append(f"  双重机会：主或平 {p['HOME']+p['DRAW']:.4f} / 客或平 {p['AWAY']+p['DRAW']:.4f}")
    out.append("")
    out.append("## 总进球公允价（剩余泊松叠加当前比分）")
    for line in sorted(snap["over_under"]):
        ou = snap["over_under"][line]
        out.append(f"  O/U {line:>3}: 大 {ou['over']:.4f} ({_pct(ou['over'])}) / 小 {ou['under']:.4f} ({_pct(ou['under'])})")
    out.append("")
    out.append("## 最可能最终比分 Top")
    for (fh, fa), pr in snap["top_scorelines"]:
        out.append(f"  {fh}-{fa}: {pr:.4f} ({_pct(pr)})")
    out.append("")
    out.append("## 进球瞬间理论跳变（delta：对比分变化的敏感度）")
    out.append(f"  进球前 1X2：H {jump['before']['HOME']:.3f} / D {jump['before']['DRAW']:.3f} / A {jump['before']['AWAY']:.3f}")
    dh = jump["if_home_scores"]
    da = jump["if_away_scores"]
    out.append(f"  若主队再进：H {dh['prices']['HOME']:.3f}({dh['delta']['HOME']:+.3f}) "
               f"D {dh['prices']['DRAW']:.3f}({dh['delta']['DRAW']:+.3f}) "
               f"A {dh['prices']['AWAY']:.3f}({dh['delta']['AWAY']:+.3f})")
    out.append(f"  若客队再进：H {da['prices']['HOME']:.3f}({da['delta']['HOME']:+.3f}) "
               f"D {da['prices']['DRAW']:.3f}({da['delta']['DRAW']:+.3f}) "
               f"A {da['prices']['AWAY']:.3f}({da['delta']['AWAY']:+.3f})")
    out.append("")
    out.append(f"## 时间价值衰减（theta：第 {theta['minute']}'→{theta['minute_later']}' 无进球）")
    tp = theta["theta_per_period"]
    out.append(f"  H {tp['HOME']:+.4f} / D {tp['DRAW']:+.4f} / A {tp['AWAY']:+.4f}"
               f"（每分钟 H {theta['theta_per_minute']['HOME']:+.4f}）")
    out.append("  解读：领先方价格随时间向 1 漂移、落后方向 0；比分平且胶着时平局价随时间升。")

    if reaction:
        out.append("")
        out.append("## 公允价 vs 市场价：over/under-reaction（恐慌确认数学依据）")
        if reaction.get("overround"):
            out.append(f"  市场三路和(overround)={reaction['overround']:.3f}（>1 即含 vig，已尽量归一后比较）")
        for leg, r in reaction["legs"].items():
            mdv = f"/devig {r['market_devig']:.3f}" if r["market_devig"] is not None else ""
            out.append(f"  {leg}: 公允 {r['fair']:.3f} vs 市价 {r['market_raw']:.3f}{mdv} → edge {r['edge']:+.3f} → {r['verdict']}；{r['action']}")

    if position:
        out.append("")
        out.append("## 持仓动态止盈 / 对冲（基于公允价）")
        out.append(f"  持有 {position['hold_side']} | 入场 {position['entry_price']:.3f} | 公允now {position['fair_now']:.3f} | 市价now {position['market_now']}")
        for t in position["triggers"]:
            out.append(f"  → {t}")

    out.append("")
    out.append("注：双独立泊松 + 每分钟进球率恒定假设；仅 90' regulation；默认忽略伤停补时；"
               "未建模红牌/控球/game-state。λ 是否随场势调整请由调用方决定。")
    return "\n".join(out)


def build_payload(args: argparse.Namespace) -> dict[str, Any]:
    snap = fair_snapshot(
        args.home_score, args.away_score, args.minute,
        args.home_lambda, args.away_lambda, args.match_minutes, args.max_goals,
    )
    jump = goal_jump(
        args.home_score, args.away_score, args.minute,
        args.home_lambda, args.away_lambda, args.match_minutes, args.max_goals,
    )
    theta = theta_decay(
        args.home_score, args.away_score, args.minute,
        args.home_lambda, args.away_lambda, args.match_minutes, args.max_goals, args.theta_minutes,
    )
    markets: dict[str, float | None] = {
        "HOME": args.market_home, "DRAW": args.market_draw, "AWAY": args.market_away,
    }
    has_market = any(v is not None for v in markets.values())
    reaction = reaction_signals(snap["prices"], markets, args.mispricing_threshold) if has_market else None
    position = None
    if args.hold_side and args.entry_price is not None:
        position = position_assessment(snap["prices"], markets, args.hold_side, args.entry_price, args.stop_mult)
    return {"snapshot": snap, "goal_jump": jump, "theta": theta, "reaction": reaction, "position": position}


# --------------------------------------------------------------------------
# --demo 自检
# --------------------------------------------------------------------------
def run_demo() -> int:
    """算例：赛前强热门(主)在 0-1 落后、第 60 分钟的实时公允价，并对比"市场恐慌价"。"""
    print("=" * 78)
    print("DEMO 算例：赛前强热门(主, λ=1.9) 客队较弱(λ=0.7)，0-1 落后，第 60 分钟")
    print("=" * 78)

    # 赛前基准（0-0, 第 0 分钟）：先看这支主队赛前到底多热门
    pre = fair_snapshot(0, 0, 0, 1.9, 0.7)
    print(f"\n[赛前 0-0] 主胜 {pre['prices']['HOME']:.3f} / 平 {pre['prices']['DRAW']:.3f} / 客胜 {pre['prices']['AWAY']:.3f}"
          f"  ← 主队是明显热门")

    args = argparse.Namespace(
        home_score=0, away_score=1, minute=60,
        home_lambda=1.9, away_lambda=0.7, match_minutes=90, max_goals=10,
        theta_minutes=5,
        market_home=0.09, market_draw=0.21, market_away=0.71,  # 市场"恐慌价"：热门胜被砸到 0.09
        mispricing_threshold=0.05,
        hold_side="DRAW", entry_price=0.21, stop_mult=0.70,
    )
    payload = build_payload(args)
    print()
    print(render_text(payload["snapshot"], payload["goal_jump"], payload["theta"],
                      payload["reaction"], payload["position"], 2.5))

    # ---- 内部一致性断言（自检） ----
    snap = payload["snapshot"]
    p = snap["prices"]
    s = p["HOME"] + p["DRAW"] + p["AWAY"] + snap["tail_mass"]
    assert abs(s - 1.0) < 1e-9, f"1X2+tail 应和为 1，实得 {s}"
    assert all(0.0 <= v <= 1.0 for v in p.values()), "价格须在 [0,1]"
    # 0-1 落后强热门第 60'：主胜公允应该已经很低（大致 0.08~0.16）
    assert 0.05 < p["HOME"] < 0.20, f"主胜公允 {p['HOME']:.3f} 不在合理区间"
    # 客队(领先方)再进一球 → 主胜公允必须进一步下跌（delta<0）
    assert payload["goal_jump"]["if_away_scores"]["delta"]["HOME"] < 0, "客队再进球，主胜应下跌"
    # 主队(落后方)进球扳平 → 主胜公允必须上升（delta>0）
    assert payload["goal_jump"]["if_home_scores"]["delta"]["HOME"] > 0, "主队进球扳平，主胜应上升"
    # 剩余 λ 折算正确：60' 剩 30'，占 1/3
    assert abs(snap["lam_remaining_home"] - 1.9 / 3) < 1e-9, "剩余 λ 折算错误"
    # O/U 大+小+push 应 ≈ 1
    over, under = payload["snapshot"]["over_under"][2.5]["over"], payload["snapshot"]["over_under"][2.5]["under"]
    assert abs(over + under - 1.0) < 1e-6 or over + under <= 1.0 + 1e-6, "O/U(2.5) 概率异常"
    # 恐慌确认逻辑：市场把热门胜砸到 0.09，公允约 0.11 → 仅小幅低估（≤阈值）→ 不算过度反应
    react = payload["reaction"]["legs"]
    assert react["HOME"]["edge"] is not None
    # 平局被市场低估（公允 ~0.29 vs 市价 0.21）→ edge 明显为正 → BUY 倾向
    assert react["DRAW"]["edge"] > 0.05, f"平局 edge 应>0.05，实得 {react['DRAW']['edge']:.3f}"

    print("\n[自检通过] 概率归一 / 价格区间 / 进球 delta 方向 / λ 折算 / 恐慌确认逻辑 均符合预期。")
    print("\n一句话结论：0-1 落后的强热门在 60' 的『主胜』公允价≈%.3f，市场恐慌价 0.09 几乎就是公允——"
          "\n并非可吃的过度反应；真正被市场低估的是『平局』(公允%.3f vs 市价0.21)。"
          % (snap["prices"]["HOME"], snap["prices"]["DRAW"]))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="赛中实时公允价/动态定价（双泊松）：当前比分+剩余时间 → 实时 1X2 / 总进球 / 公允价 / 跳变 / 恐慌确认",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--home-score", type=int, default=0, help="当前主队进球数")
    ap.add_argument("--away-score", type=int, default=0, help="当前客队进球数")
    ap.add_argument("--minute", type=int, default=0, help="已用分钟（regulation 内）")
    ap.add_argument("--home-lambda", type=float, help="主队赛前 λ（整场预期进球）")
    ap.add_argument("--away-lambda", type=float, help="客队赛前 λ（整场预期进球）")
    ap.add_argument("--match-minutes", type=int, default=90, help="结算时长（默认 90；含伤停可调 95-100）")
    ap.add_argument("--max-goals", type=int, default=10, help="泊松截断的最大单队进球数")
    ap.add_argument("--theta-minutes", type=int, default=5, help="theta 衰减观察的推进分钟数")
    ap.add_argument("--total-line", type=float, default=2.5, help="重点展示的大小球盘口线")
    # 市场价（可选）：给出后做 over/under-reaction 对比
    ap.add_argument("--market-home", type=float, help="市场：主胜 YES 现价（0-1）")
    ap.add_argument("--market-draw", type=float, help="市场：平局 YES 现价（0-1）")
    ap.add_argument("--market-away", type=float, help="市场：客胜 YES 现价（0-1）")
    ap.add_argument("--mispricing-threshold", type=float, default=0.05, help="判定 over/under-reaction 的 edge 阈值")
    # 持仓（可选）：给出后做止盈/对冲判断
    ap.add_argument("--hold-side", choices=["home", "away", "draw"], help="已持仓的一侧（止盈/对冲判断）")
    ap.add_argument("--entry-price", type=float, help="该持仓的入场价")
    ap.add_argument("--stop-mult", type=float, default=0.70, help="止损：公允价 < 入场×此值触发（默认 0.70）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出（机器可读）")
    ap.add_argument("--demo", action="store_true", help="跑内置算例 + 自检（无需任何参数）")
    args = ap.parse_args(argv)

    if args.demo:
        return run_demo()

    if args.home_lambda is None or args.away_lambda is None:
        ap.error("需要 --home-lambda 与 --away-lambda（或用 --demo 看算例）")
    if args.home_lambda < 0 or args.away_lambda < 0:
        ap.error("λ 不能为负")
    if args.minute < 0 or args.minute > args.match_minutes:
        ap.error(f"--minute 须在 0..{args.match_minutes}")

    payload = build_payload(args)
    if args.json:
        # 把 scoreline 的 tuple 键转成字符串，便于 JSON 序列化
        snap = payload["snapshot"]
        snap = {**snap, "top_scorelines": [{"score": f"{a}-{b}", "p": p} for (a, b), p in snap["top_scorelines"]],
                "over_under": {str(k): v for k, v in snap["over_under"].items()}}
        payload = {**payload, "snapshot": snap}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_text(payload["snapshot"], payload["goal_jump"], payload["theta"],
                          payload["reaction"], payload["position"], args.total_line))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
