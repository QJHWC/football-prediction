#!/usr/bin/env python3
"""下注资金管理 / 仓位公式计算器（Kelly / 分数 Kelly / 串关 / 互斥同场）。

纯标准库。与本技能既有约定一致：
- 体彩竞彩 SP 就是“小数赔率（欧赔）”：本金 1 元命中后连本带利返还 o 元；净赔率 b = o - 1。
- 单注 Kelly：f* = (b·p − q)/b = (p·o − 1)/(o − 1)，其中 q = 1 − p。
- edge（单位本金净期望）= p·o − 1 = b·p − q（与 SKILL.md 的 `EV = adj_prob × SP − 1` 同义）。
- 默认 quarter Kelly（--fraction 0.25），并对单票占款设硬上限 --cap（默认 0.25 = 25% 资金），
  对应 improvement_proposals_2026.md 的 `f_used = max(0, min(0.25, f_full × 0.25))`。
- 负 edge（f* < 0）→ 仓位 = 0，绝不下注。

重要诚实声明：本脚本只做“给定概率与赔率 → 该下多少”的数学，**不产生概率**。
真实命中概率应来自概率模型/多源融合：同目录 football_models.py 可由 λ/Elo/市场赔率产出
比分(BF)/胜平负(SPF)/总进球(ZJQ) 概率，把它的输出 p 代入本脚本即可（端到端衔接示例见
references/staking_math.md）。本脚本 --demo 中的示例概率仍是显式占位假设，不是预测；
串关相关性折扣（默认 0.90）是保守经验值，不是测得的相关系数。

子命令：
  single    单注 Kelly（edge / f* / 分数 Kelly 比例与金额）
  parlay    串关（2串1 / 3串1…）：联合概率、合并赔率、串关 Kelly 金额
  exclusive 同一场比赛多互斥结果同时下注（Smoczyński–Tomkins 精确解，如三项全包/对冲）
  implied   反推：你已经决定下 X 元，这对应多大 f*、需要多高的真实概率/edge 才算合理
  --demo    自检：跑通全部公式 + 今晚三张真实票算例，并断言关键数值
"""

from __future__ import annotations

import argparse
import json
import math
from typing import Any

EPS = 1e-12


# --------------------------------------------------------------------------
# 赔率解析：小数赔率（体彩 SP / 欧赔）为默认；附带美式 / 分数赔率换算
# --------------------------------------------------------------------------
def decimal_from_american(american: float) -> float:
    """美式赔率 → 小数赔率。+150 → 2.50；-200 → 1.50。"""
    if american > 0:
        return 1.0 + american / 100.0
    if american < 0:
        return 1.0 + 100.0 / abs(american)
    raise ValueError("美式赔率不能为 0")


def decimal_from_fractional(spec: str) -> float:
    """分数赔率 'n/m' → 小数赔率。5/2 → 3.50。"""
    num, _, den = spec.partition("/")
    n = float(num)
    d = float(den) if den else 1.0
    if d == 0:
        raise ValueError(f"分数赔率分母不能为 0: {spec}")
    return 1.0 + n / d


def parse_odds(value: str, fmt: str = "decimal") -> float:
    """把命令行赔率字符串按格式解析成小数赔率（decimal odds）。"""
    fmt = fmt.lower()
    if fmt in {"decimal", "dec", "sp", "体彩", "欧赔"}:
        o = float(value)
    elif fmt in {"american", "us", "美式"}:
        o = decimal_from_american(float(value))
    elif fmt in {"fractional", "frac", "分数"}:
        o = decimal_from_fractional(value)
    else:
        raise ValueError(f"未知赔率格式: {fmt}（应为 decimal / american / fractional）")
    if o <= 1.0:
        raise ValueError(f"小数赔率必须 > 1.0（含本金），得到 {o}")
    return o


def _check_prob(p: float) -> float:
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"概率必须在 [0,1]，得到 {p}")
    return p


# --------------------------------------------------------------------------
# 单注 Kelly
# --------------------------------------------------------------------------
def edge(p: float, decimal_odds: float) -> float:
    """单位本金净期望 = p·o − 1 = b·p − q。正=有边，负=负 EV。"""
    return p * decimal_odds - 1.0


def kelly_fraction(p: float, decimal_odds: float) -> float:
    """全 Kelly 比例 f* = (b·p − q)/b = (p·o − 1)/(o − 1)。可能为负（负 edge）。"""
    b = decimal_odds - 1.0
    q = 1.0 - p
    return (b * p - q) / b


def clamp_fraction(f_full: float, fraction: float, cap: float) -> float:
    """分数 Kelly + 硬上限 + 负 edge 归零：f_used = clamp(λ·f*, 0, cap)。"""
    if f_full <= 0.0:
        return 0.0
    return max(0.0, min(cap, fraction * f_full))


def log_growth(p: float, decimal_odds: float, f: float) -> float:
    """单注下注比例 f 时的期望对数增长率 g(f) = p·ln(1+f·b) + q·ln(1−f)。"""
    b = decimal_odds - 1.0
    q = 1.0 - p
    win = 1.0 + f * b
    lose = 1.0 - f
    if win <= 0.0 or lose <= 0.0:
        return float("-inf")
    return p * math.log(win) + q * math.log(lose)


def drawdown_probability(alpha: float, c: float) -> float:
    """连续(扩散)近似下，资金曾经回撤到初始的 α 比例的概率 ≈ α^((2−c)/c)。

    c = 实际使用的 Kelly 分数（f_used/f*）。c=1 全 Kelly → α；c=1/2 → α^3；c=1/4 → α^7。
    仅在 edge>0、独立重复同质下注、edge/方差恒定的理想化假设下成立。
    """
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha 必须在 (0,1)")
    if c <= 0.0:
        return 0.0
    if c >= 2.0:  # 过度下注，必然触及
        return 1.0
    return alpha ** ((2.0 - c) / c)


def single_bet(
    p: float,
    decimal_odds: float,
    bankroll: float,
    fraction: float = 0.25,
    cap: float = 0.25,
) -> dict[str, Any]:
    _check_prob(p)
    b = decimal_odds - 1.0
    e = edge(p, decimal_odds)
    f_full = kelly_fraction(p, decimal_odds)
    f_used = clamp_fraction(f_full, fraction, cap)
    c = (f_used / f_full) if f_full > EPS else 0.0
    g_full = log_growth(p, decimal_odds, max(0.0, min(f_full, 0.999999))) if f_full > 0 else 0.0
    g_used = log_growth(p, decimal_odds, f_used)
    return {
        "p": p,
        "decimal_odds": decimal_odds,
        "net_odds_b": b,
        "breakeven_prob": 1.0 / decimal_odds,
        "edge": e,
        "positive_edge": e > 0.0,
        "f_full_kelly": f_full,
        "kelly_fraction_lambda": fraction,
        "cap": cap,
        "f_used": f_used,
        "stake": round(bankroll * f_used, 2),
        "bankroll": bankroll,
        "used_kelly_c": c,
        "log_growth_full": g_full,
        "log_growth_used": g_used,
        "p_drawdown_to_50pct": drawdown_probability(0.5, c) if c > 0 else 0.0,
    }


# --------------------------------------------------------------------------
# 串关（parlay / 过关）：把整张串关当成一个合成单注
# --------------------------------------------------------------------------
def parlay(
    legs: list[tuple[float, float]],
    bankroll: float,
    fraction: float = 0.25,
    cap: float = 0.25,
    correlation: float = 0.90,
) -> dict[str, Any]:
    """legs = [(p_i, decimal_odds_i), ...]，假设各腿（近似）独立。

    联合命中概率 P = correlation_factor · Π p_i；合并小数赔率 O = Π o_i。
    correlation 为相关性折扣（默认 0.90，与 SKILL.md 2x1 约定一致）：
      - <1 表示保守地压低联合概率，吸收“同向腿残余正相关 + 自有概率估计误差”。
      - 体彩混合过关本就是“同逻辑不同场次”，强相关腿（如同场胜+大球）通常不可同串，
        因此默认折扣体现的是估计误差，而非真实结构相关。
    串关 Kelly：把 (P, O) 套用单注公式 f* = (P·O − 1)/(O − 1)。
    """
    if len(legs) < 2:
        raise ValueError("串关至少 2 腿")
    indep_p = 1.0
    combined_o = 1.0
    leg_rows = []
    for p, o in legs:
        _check_prob(p)
        if o <= 1.0:
            raise ValueError(f"小数赔率必须 > 1.0，得到 {o}")
        indep_p *= p
        combined_o *= o
        leg_rows.append({"p": p, "decimal_odds": o, "edge": edge(p, o)})
    joint_p = correlation * indep_p
    e = edge(joint_p, combined_o)
    f_full = kelly_fraction(joint_p, combined_o)
    f_used = clamp_fraction(f_full, fraction, cap)
    return {
        "n_legs": len(legs),
        "legs": leg_rows,
        "independent_joint_p": indep_p,
        "correlation_factor": correlation,
        "joint_p": joint_p,
        "combined_decimal_odds": combined_o,
        "breakeven_prob": 1.0 / combined_o,
        "edge": e,
        "positive_edge": e > 0.0,
        "f_full_kelly": f_full,
        "kelly_fraction_lambda": fraction,
        "cap": cap,
        "f_used": f_used,
        "stake": round(bankroll * f_used, 2),
        "bankroll": bankroll,
        # 对照：把 Π(1+EV_i) − 1 显式拆出，说明负腿相乘只会更负
        "product_one_plus_edge_minus_1": math.prod(1.0 + r["edge"] for r in leg_rows) - 1.0,
    }


# --------------------------------------------------------------------------
# 同一事件、多个互斥结果的同时下注（Smoczyński–Tomkins 精确解）
# 适用：单场 1X2 三项全包 / 对冲 / Dutching 的 Kelly 最优版本。
# --------------------------------------------------------------------------
def simultaneous_exclusive(
    outcomes: list[tuple[float, float]],
    bankroll: float = 1.0,
) -> dict[str, Any]:
    """outcomes = [(p_i, decimal_odds_i), ...]，互斥（最多命中一个）。

    最大化 Σ p_i·ln(reserve + f_i·o_i)。精确算法（Smoczyński & Tomkins, 2010）：
      1. 按 r_i = p_i·o_i 降序；
      2. 逐步纳入前 t 个，计算 reserve R_t = (1 − ΣP_t)/(1 − ΣQ_t)，ΣQ_t = Σ 1/o_i；
      3. 取最大的 t 使 r_t > R_t；该集合内 f_i = p_i − R/o_i，现金留存 = R。
    """
    items = [(p, o) for p, o in outcomes]
    for p, o in items:
        _check_prob(p)
        if o <= 1.0:
            raise ValueError(f"小数赔率必须 > 1.0，得到 {o}")
    order = sorted(range(len(items)), key=lambda i: items[i][0] * items[i][1], reverse=True)
    sum_p = 0.0
    sum_inv = 0.0
    t = 0
    reserve = 1.0
    for k, idx in enumerate(order, start=1):
        p_k, o_k = items[idx]
        new_sum_inv = sum_inv + 1.0 / o_k
        denom = 1.0 - new_sum_inv
        if denom <= EPS:
            # 再纳入会让 Σ(1/o) ≥ 1，无法保持正现金储备 → 停止扩展下注集合。
            break
        new_sum_p = sum_p + p_k
        r_k = (1.0 - new_sum_p) / denom
        if p_k * o_k > r_k + EPS:
            sum_p, sum_inv, t, reserve = new_sum_p, new_sum_inv, k, r_k
        else:
            break
    reserve = max(0.0, reserve)
    chosen = set(order[:t])
    rows = []
    total_f = 0.0
    for i, (p, o) in enumerate(items):
        f_i = max(0.0, p - reserve / o) if i in chosen else 0.0
        total_f += f_i
        rows.append(
            {
                "outcome_index": i,
                "p": p,
                "decimal_odds": o,
                "expected_return_rate_po": p * o,
                "f": f_i,
                "stake": round(bankroll * f_i, 2),
                "bet": i in chosen and f_i > EPS,
            }
        )
    return {
        "outcomes": rows,
        "cash_reserve_fraction": reserve,
        "cash_reserve": round(bankroll * reserve, 2),
        "total_staked_fraction": total_f,
        "total_staked": round(bankroll * total_f, 2),
        "bankroll": bankroll,
    }


# --------------------------------------------------------------------------
# 反推：你已决定下 stake 元，这对应多大 f* / 需要多高真实概率才合理？
# --------------------------------------------------------------------------
def implied_edge_for_stake(
    stake: float,
    bankroll: float,
    decimal_odds: float,
    fraction: float = 0.25,
) -> dict[str, Any]:
    """已选注额反推：f_used = stake/bankroll → f* = f_used/λ → edge = f*·b → p = (edge+1)/o。

    回答“要让这笔注额在 (quarter) Kelly 下站得住脚，真实命中率得有多高”，
    若所需概率远高于盘口隐含的盈亏平衡概率，则该注额属于过度下注 / 纯娱乐。
    """
    if bankroll <= 0:
        raise ValueError("bankroll 必须 > 0")
    b = decimal_odds - 1.0
    f_used = stake / bankroll
    f_full_required = f_used / fraction if fraction > 0 else float("inf")
    edge_required = f_full_required * b  # edge = f*·b
    p_required = (edge_required + 1.0) / decimal_odds
    return {
        "stake": stake,
        "bankroll": bankroll,
        "decimal_odds": decimal_odds,
        "kelly_fraction_lambda": fraction,
        "f_used": f_used,
        "f_full_required": f_full_required,
        "edge_required": edge_required,
        "breakeven_prob": 1.0 / decimal_odds,
        "p_required": p_required,
        "p_required_feasible": p_required <= 1.0,
    }


# --------------------------------------------------------------------------
# 文本渲染
# --------------------------------------------------------------------------
def _pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def render_single(r: dict[str, Any]) -> str:
    lines = [
        "== 单注 Kelly ==",
        f"概率 p={_pct(r['p'])}  小数赔率 o={r['decimal_odds']:.3f}  净赔率 b={r['net_odds_b']:.3f}",
        f"盈亏平衡概率(1/o)={_pct(r['breakeven_prob'])}  edge=p·o−1={r['edge']:+.4f}",
        f"全 Kelly f*={_pct(r['f_full_kelly'])}  λ={r['kelly_fraction_lambda']:g}  cap={_pct(r['cap'])}",
        f"建议比例 f_used={_pct(r['f_used'])}  →  注额={r['stake']:.2f} 元（本金 {r['bankroll']:.0f}）",
    ]
    if not r["positive_edge"]:
        lines.append("结论：edge ≤ 0 → 仓位 = 0，不下注。")
    else:
        lines.append(
            f"期望对数增长率 g_used={r['log_growth_used']:.5f}/注；"
            f"曾回撤到 50% 概率≈{_pct(r['p_drawdown_to_50pct'])}（扩散近似）"
        )
    return "\n".join(lines)


def render_parlay(r: dict[str, Any]) -> str:
    leg_str = "  +  ".join(
        f"[p={_pct(x['p'])}, o={x['decimal_odds']:.2f}, edge={x['edge']:+.3f}]" for x in r["legs"]
    )
    lines = [
        f"== 串关 {r['n_legs']}串1 ==",
        f"各腿：{leg_str}",
        f"独立联合概率 Πp={_pct(r['independent_joint_p'])}  "
        f"相关性折扣={r['correlation_factor']:g}  →  采用联合概率 P={_pct(r['joint_p'])}",
        f"合并赔率 O=Πo={r['combined_decimal_odds']:.3f}  盈亏平衡 1/O={_pct(r['breakeven_prob'])}",
        f"串关 edge=P·O−1={r['edge']:+.4f}  （核对 Π(1+EVᵢ)−1={r['product_one_plus_edge_minus_1']:+.4f}）",
        f"全 Kelly f*={_pct(r['f_full_kelly'])}  →  建议比例 f_used={_pct(r['f_used'])}  注额={r['stake']:.2f} 元",
    ]
    if not r["positive_edge"]:
        lines.append("结论：串关 edge ≤ 0 → 仓位 = 0，不值得（负腿相乘只会更负）。")
    return "\n".join(lines)


def render_exclusive(r: dict[str, Any]) -> str:
    lines = ["== 同场互斥结果同时下注（精确 Kelly）=="]
    for row in r["outcomes"]:
        tag = "下注" if row["bet"] else "不下"
        lines.append(
            f"结果#{row['outcome_index']}: p={_pct(row['p'])} o={row['decimal_odds']:.2f} "
            f"p·o={row['expected_return_rate_po']:.3f} → f={_pct(row['f'])} 注额={row['stake']:.2f} [{tag}]"
        )
    lines.append(
        f"现金留存={_pct(r['cash_reserve_fraction'])}（{r['cash_reserve']:.2f} 元）  "
        f"总下注={_pct(r['total_staked_fraction'])}（{r['total_staked']:.2f} 元）"
    )
    return "\n".join(lines)


def render_implied(r: dict[str, Any]) -> str:
    lines = [
        "== 反推：已选注额需要多大 edge ==",
        f"注额={r['stake']:.2f} 元 / 本金={r['bankroll']:.0f} → f_used={_pct(r['f_used'])}",
        f"在 λ={r['kelly_fraction_lambda']:g} 下需要全 Kelly f*={_pct(r['f_full_required'])}",
        f"即需要 edge≥{r['edge_required']:+.4f}，对应真实概率 p≥{_pct(r['p_required'])}"
        f"（盘口盈亏平衡仅 {_pct(r['breakeven_prob'])}）",
    ]
    if not r["p_required_feasible"]:
        lines.append("结论：所需概率 > 100%，数学上不可能 → 该注额是纯娱乐/严重过度下注。")
    return "\n".join(lines)


def _parse_pairs(spec: str, fmt: str) -> list[tuple[float, float]]:
    """'p:odds,p:odds' → [(p, decimal_odds), ...]。"""
    pairs = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        prob_s, _, odds_s = chunk.partition(":")
        pairs.append((float(prob_s), parse_odds(odds_s.strip(), fmt)))
    if not pairs:
        raise ValueError(f"无法解析: {spec}")
    return pairs


# --------------------------------------------------------------------------
# DEMO / 自检
# --------------------------------------------------------------------------
def run_demo() -> int:
    print("# staking_calc.py 自检 + 今晚算例\n")
    print("说明：概率均为显式占位假设（待 football_models.py 概率代入），不是预测。\n")

    # --- 公式自检（断言已知闭式解）---
    s = single_bet(0.6, 2.0, bankroll=300, fraction=0.25, cap=0.25)
    assert abs(s["edge"] - 0.2) < 1e-9, s["edge"]
    assert abs(s["f_full_kelly"] - 0.2) < 1e-9, s["f_full_kelly"]
    assert abs(s["f_used"] - 0.05) < 1e-9, s["f_used"]
    assert abs(s["stake"] - 15.0) < 1e-9, s["stake"]

    neg = single_bet(0.4, 2.0, bankroll=300)
    assert neg["edge"] < 0 and neg["f_used"] == 0.0 and neg["stake"] == 0.0

    par = parlay([(0.6, 2.0), (0.5, 2.0)], bankroll=300, fraction=0.25, cap=0.25, correlation=1.0)
    assert abs(par["independent_joint_p"] - 0.30) < 1e-9
    assert abs(par["combined_decimal_odds"] - 4.0) < 1e-9
    assert abs(par["edge"] - 0.2) < 1e-9
    assert abs(par["f_full_kelly"] - (0.2 / 3.0)) < 1e-9

    ex1 = simultaneous_exclusive([(0.6, 2.0), (0.4, 2.0)], bankroll=1.0)
    assert abs(ex1["outcomes"][0]["f"] - 0.2) < 1e-9, ex1
    assert ex1["outcomes"][1]["bet"] is False
    assert abs(ex1["cash_reserve_fraction"] - 0.8) < 1e-9

    ex2 = simultaneous_exclusive([(0.5, 2.5), (0.3, 4.0), (0.2, 6.0)], bankroll=1.0)
    fs = sorted(o["f"] for o in ex2["outcomes"])
    assert abs(fs[0] - 0.2) < 1e-9 and abs(fs[1] - 0.3) < 1e-9 and abs(fs[2] - 0.5) < 1e-9, ex2
    assert ex2["cash_reserve_fraction"] < 1e-9

    imp = implied_edge_for_stake(24, 300, 3.0, fraction=0.25)
    assert abs(imp["f_used"] - 0.08) < 1e-9
    assert abs(imp["edge_required"] - 0.64) < 1e-9
    assert abs(imp["p_required"] - (1.64 / 3.0)) < 1e-9

    assert abs(drawdown_probability(0.5, 1.0) - 0.5) < 1e-9
    assert abs(drawdown_probability(0.5, 0.5) - 0.125) < 1e-9
    assert abs(drawdown_probability(0.5, 0.25) - 0.0078125) < 1e-9
    print("[自检] 全部断言通过 ✓\n")

    bankroll = 300.0
    print("-" * 64)
    print("【票1】体彩比分票 BF（高赔率、低命中）—— 占位 SP=9.50，示例比分 2:1")
    print("盈亏平衡概率 = 1/9.50 = %.2f%%（即真实命中率要高于它才有边）" % (100 / 9.5))
    for p in (0.08, 0.105, 0.13):
        r = single_bet(p, 9.50, bankroll=bankroll, fraction=0.25, cap=0.25)
        verdict = "负EV→0仓" if not r["positive_edge"] else f"建议 {r['stake']:.2f} 元"
        print(f"  假设 p={p:.3f}: edge={r['edge']:+.3f}  f*={_pct(r['f_full_kelly'])}  → {verdict}")
    print("  诚实结论：BF 命中率通常 < 盈亏平衡，多为负 EV；即便给 +13% 边，1/4 Kelly 也只值约 1~2 元微仓。\n")

    print("-" * 64)
    print("【票2】2串1：合并赔率 O=3.0，用户实下 24 元")
    par2 = parlay([(0.60, 1.70), (0.58, 1.76)], bankroll=bankroll, correlation=0.90)
    print(render_parlay(par2))
    imp2 = implied_edge_for_stake(24, bankroll, 3.0, fraction=0.25)
    print(render_implied(imp2))
    print("  诚实结论：24 元 = 本金 8%，要 1/4 Kelly 站得住需真实 P≈54.7%（盘口仅隐含 33.3%，即 +64% 边），")
    print("            几乎不可能；24 元属娱乐/严重过度下注，Kelly 视角应在 0~2 元量级。\n")

    print("-" * 64)
    print("【票3】3串1：合并赔率 O=5.0，用户实下 10 元")
    par3 = parlay([(0.60, 1.70), (0.58, 1.72), (0.57, 1.71)], bankroll=bankroll, correlation=0.85)
    print(render_parlay(par3))
    imp3 = implied_edge_for_stake(10, bankroll, 5.0, fraction=0.25)
    print(render_implied(imp3))
    print("  诚实结论：3 腿相乘把 vig 与误差三重放大；10 元要 1/4 Kelly 站得住需真实 P≈30.7%（盘口仅 20%，+53% 边）。")
    print("            金额小、可当娱乐；但 Kelly 不会主动建议 3串1，正 EV 也方差极大。\n")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="下注资金管理 / 仓位公式计算器（Kelly / 分数 Kelly / 串关 / 互斥同场）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--demo", action="store_true", help="跑自检 + 今晚三张真实票算例")
    sub = parser.add_subparsers(dest="cmd")

    common_odds = dict(default="decimal", help="赔率格式 decimal(默认,体彩SP/欧赔) / american / fractional")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--json", action="store_true", help="以 JSON 输出（便于复算）")

    sp = sub.add_parser("single", help="单注 Kelly", parents=[shared])
    sp.add_argument("--prob", type=float, required=True, help="真实命中概率 p ∈ [0,1]")
    sp.add_argument("--odds", required=True, help="赔率（默认小数赔率/体彩 SP）")
    sp.add_argument("--odds-format", **common_odds)
    sp.add_argument("--bankroll", type=float, default=300.0)
    sp.add_argument("--fraction", type=float, default=0.25, help="Kelly 分数 λ（默认 0.25 = quarter Kelly）")
    sp.add_argument("--cap", type=float, default=0.25, help="单票占款硬上限（默认 0.25 = 25%% 资金）")

    pp = sub.add_parser("parlay", help="串关 2串1 / 3串1…", parents=[shared])
    pp.add_argument("--legs", required=True, help="各腿 'p:odds,p:odds[,...]'，如 0.6:1.7,0.58:1.76")
    pp.add_argument("--odds-format", **common_odds)
    pp.add_argument("--bankroll", type=float, default=300.0)
    pp.add_argument("--fraction", type=float, default=0.25)
    pp.add_argument("--cap", type=float, default=0.25)
    pp.add_argument("--correlation", type=float, default=0.90, help="相关性折扣（默认 0.90，与 SKILL.md 2x1 一致）")

    ep = sub.add_parser("exclusive", help="同场多互斥结果同时下注（精确 Kelly）", parents=[shared])
    ep.add_argument("--outcomes", required=True, help="各互斥结果 'p:odds,p:odds[,...]'")
    ep.add_argument("--odds-format", **common_odds)
    ep.add_argument("--bankroll", type=float, default=300.0)

    ip = sub.add_parser("implied", help="反推：已选注额需要多高 edge/概率", parents=[shared])
    ip.add_argument("--stake", type=float, required=True, help="你已决定下的注额（元）")
    ip.add_argument("--odds", required=True, help="（串关用合并赔率）小数赔率")
    ip.add_argument("--odds-format", **common_odds)
    ip.add_argument("--bankroll", type=float, default=300.0)
    ip.add_argument("--fraction", type=float, default=0.25)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.demo:
        return run_demo()

    if args.cmd == "single":
        r = single_bet(args.prob, parse_odds(args.odds, args.odds_format), args.bankroll, args.fraction, args.cap)
        print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else render_single(r))
        return 0
    if args.cmd == "parlay":
        legs = _parse_pairs(args.legs, args.odds_format)
        r = parlay(legs, args.bankroll, args.fraction, args.cap, args.correlation)
        print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else render_parlay(r))
        return 0
    if args.cmd == "exclusive":
        outs = _parse_pairs(args.outcomes, args.odds_format)
        r = simultaneous_exclusive(outs, args.bankroll)
        print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else render_exclusive(r))
        return 0
    if args.cmd == "implied":
        r = implied_edge_for_stake(args.stake, args.bankroll, parse_odds(args.odds, args.odds_format), args.fraction)
        print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else render_implied(r))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
