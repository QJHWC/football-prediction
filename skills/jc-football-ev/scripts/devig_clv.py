#!/usr/bin/env python3
"""市场定价 / 去抽水 / CLV / 对冲 / 套利 计算器（纯标准库，离线可跑）。

这是一个**独立新增脚本**，不修改任何现有 .py/.yaml/.md。它把
`references/market_pricing_math.md` 里的公式做成可复算的 CLI 工具，覆盖：

  1. devig  —— 多家赔率 → 去抽水真实概率（multiplicative / Shin / power 三法）+ overround/vig，
               可选 `--vs` 传另一市场概率（如 Polymarket）算逐项 EV 与"错价方向"。
  2. clv    —— 下注价 + 收盘价 → CLV 四度量（赔率版 / 对数版 / no-vig 概率版 / EV 版）。
  3. hedge  —— 第一腿本金 + 两市场赔率/价 → 等额锁定额 H、锁定盈亏、保本/锁利变体、盈亏表。
  4. arb    —— 多结果最优赔率 → Σ(1/O)<1 套利判定 + 分配额 + 利润率。

赔率格式（`--format auto|american|decimal|price`，默认 auto）：
  - 美式 moneyline：如 +255 / -340（ESPN odds[].moneyline 用这种）。
  - 小数赔率：如 3.55（体彩 SP / 欧洲盘）。
  - 价格 price：0–1（Polymarket / 币安），等价隐含概率，小数赔率 = 1/price。
  auto 规则：含 "." → 小数；带正负号或 |整数|≥100 → 美式；0<值<1 → 价格；其余 → 小数。

自检：
  python3 devig_clv.py --demo          # 跑通用算例 + 今晚三场（自带快照，可复算）
  python3 -m py_compile devig_clv.py   # 仅编译检查

用法举例：
  # 去抽水：DraftKings 法国/平/瑞典（美式），三法都看，并与 Polymarket 比错价
  python3 devig_clv.py devig --odds "-340,+500,+950" --labels "法国,平,瑞典" \
      --method all --vs "0.765,0.155,0.075" --vs-format price

  # 体彩 SP（小数）去抽水
  python3 devig_clv.py devig --odds "1.85,3.40,4.20" --labels "主,平,客"

  # CLV：你在 2.10 下注，收盘 1.95（同结果，同口径）
  python3 devig_clv.py clv --bet-odds 2.10 --close-odds 1.95
  # CLV（no-vig/EV 版）：给整场下注盘与收盘盘 + 你押第 0 个结果
  python3 devig_clv.py clv --bet-book "2.10,3.4,3.6" --close-book "1.95,3.5,3.9" --index 0

  # 对冲：体彩押主胜 100 元 @2.40，去币安/PM 押"非主胜" @1.85（价 0.5405）
  python3 devig_clv.py hedge --stake 100 --odds1 2.40 --odds2 1.85
  python3 devig_clv.py hedge --stake 100 --odds1 2.40 --odds2 0.5405 --format2 price

  # 套利：三家最优赔率全包，总投 1000
  python3 devig_clv.py arb --odds "3.92,3.51,2.20" --total 1000

仅依赖 Python 标准库（>=3.9）。按项目约定，**只读复用** binance_common.md_table；
导入失败则回退到等价的本地实现，保证脚本独立可跑。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any

# --------------------------------------------------------------------------
# 只读复用 binance_common.md_table（同目录，纯标准库）。导入失败回退本地实现。
# 不导入/不依赖任何会发起网络或下单的东西——本脚本是纯离线数学工具。
# --------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from binance_common import md_table  # type: ignore
except Exception:  # pragma: no cover - 脱离项目时回退
    def md_table(headers: list[str], rows: list[list[Any]]) -> str:
        lines = ["| " + " | ".join(headers) + " |",
                 "| " + " | ".join(["---"] * len(headers)) + " |"]
        for row in rows:
            lines.append("| " + " | ".join(str(c) for c in row) + " |")
        return "\n".join(lines)


# ==========================================================================
# 赔率解析与换算
# ==========================================================================
def american_to_decimal(a: float) -> float:
    """美式赔率 → 小数赔率。a>0: 1+a/100；a<0: 1+100/|a|。"""
    a = float(a)
    if a == 0:
        raise ValueError("美式赔率不能为 0")
    return 1.0 + (a / 100.0 if a > 0 else 100.0 / abs(a))


def price_to_decimal(c: float) -> float:
    """价格(概率, 0<c<1) → 小数赔率 1/c。"""
    c = float(c)
    if not (0.0 < c < 1.0):
        raise ValueError(f"价格必须在 (0,1)，收到 {c}")
    return 1.0 / c


def detect_format(token: str) -> str:
    """auto 判定单个 token 的赔率格式。"""
    t = token.strip()
    if t == "":
        raise ValueError("空赔率")
    if "." in t:
        val = float(t)
        # 0<val<1 视为价格；>1 视为小数赔率
        return "price" if 0.0 < val < 1.0 else "decimal"
    if t[0] in "+-":
        return "american"
    val = float(t)
    if abs(val) >= 100:
        return "american"
    if 0 < val < 1:
        return "price"
    return "decimal"


def to_decimal(token: str, fmt: str = "auto") -> float:
    """把一个赔率 token 按格式转成小数赔率。"""
    t = str(token).strip()
    use = detect_format(t) if fmt == "auto" else fmt
    if use == "american":
        return american_to_decimal(float(t))
    if use == "price":
        return price_to_decimal(float(t))
    if use == "decimal":
        d = float(t)
        if d <= 1.0:
            raise ValueError(f"小数赔率必须 >1，收到 {d}（是否应为 price 格式？）")
        return d
    raise ValueError(f"未知赔率格式 {use}")


def parse_list(text: str, fmt: str = "auto") -> list[float]:
    """逗号分隔赔率串 → 小数赔率列表。"""
    toks = [t for t in text.replace(" ", "").split(",") if t != ""]
    if not toks:
        raise ValueError("赔率列表为空")
    return [to_decimal(t, fmt) for t in toks]


def parse_probs(text: str, fmt: str = "price") -> list[float]:
    """把 --vs 串解析成概率列表。fmt=price/prob 直接当概率；其它当赔率取倒数。"""
    toks = [t for t in text.replace(" ", "").split(",") if t != ""]
    if fmt in ("price", "prob"):
        return [float(t) for t in toks]
    return [1.0 / to_decimal(t, fmt) for t in toks]


# ==========================================================================
# Overround / vig
# ==========================================================================
def implied_probs(odds: list[float]) -> list[float]:
    return [1.0 / o for o in odds]


def booksum(odds: list[float]) -> float:
    return sum(implied_probs(odds))


def margins(odds: list[float]) -> dict[str, float]:
    b = booksum(odds)
    return {
        "booksum": b,                 # B = Σ 1/O
        "overround": b - 1.0,         # B − 1（相对公平多收）
        "hold": 1.0 - 1.0 / b,        # 1 − 1/B（实际留存）
    }


# ==========================================================================
# 去抽水 devig 三法
# ==========================================================================
def devig_multiplicative(odds: list[float]) -> dict[str, Any]:
    inv = implied_probs(odds)
    b = sum(inv)
    return {"method": "multiplicative", "probs": [x / b for x in inv], "param": None}


def devig_power(odds: list[float], iters: int = 200) -> dict[str, Any]:
    """p_i = r_i^k，解 k 使 Σ r_i^k = 1。Σ 关于 k 单调递减，二分。"""
    inv = implied_probs(odds)
    lo, hi = 0.0, 200.0
    for _ in range(iters):
        k = 0.5 * (lo + hi)
        s = sum(x ** k for x in inv)
        if s > 1.0:
            lo = k
        else:
            hi = k
    k = 0.5 * (lo + hi)
    return {"method": "power", "probs": [x ** k for x in inv], "param": k}


def devig_shin(odds: list[float], iters: int = 200) -> dict[str, Any]:
    """Shin(1992) 内幕模型：p_i(z)=(sqrt(z²+4(1−z)r_i²/B)−z)/(2(1−z))，解 z 使 Σp_i=1。

    Σp_i(z) 关于 z 单调（z=0 时和=√B>1；z→1 时和=(Σr_i²)/B<1），二分必收敛。
    """
    inv = implied_probs(odds)
    b = sum(inv)

    def probs_of(z: float) -> list[float]:
        denom = 2.0 * (1.0 - z)
        return [(math.sqrt(z * z + 4.0 * (1.0 - z) * (r * r) / b) - z) / denom for r in inv]

    lo, hi = 0.0, 1.0 - 1e-9
    for _ in range(iters):
        z = 0.5 * (lo + hi)
        s = sum(probs_of(z))
        if s > 1.0:
            lo = z
        else:
            hi = z
    z = 0.5 * (lo + hi)
    return {"method": "shin", "probs": probs_of(z), "param": z}


DEVIG_FUNCS = {
    "multiplicative": devig_multiplicative,
    "shin": devig_shin,
    "power": devig_power,
}


def devig(odds: list[float], method: str = "multiplicative") -> dict[str, Any]:
    if method == "all":
        return {m: DEVIG_FUNCS[m](odds) for m in ("multiplicative", "shin", "power")}
    if method not in DEVIG_FUNCS:
        raise ValueError(f"未知 devig 方法 {method}")
    return DEVIG_FUNCS[method](odds)


def fair_odds(probs: list[float]) -> list[float]:
    return [(1.0 / p if p > 0 else float("inf")) for p in probs]


# ==========================================================================
# CLV
# ==========================================================================
def clv_simple(o_bet: float, o_close: float) -> dict[str, float]:
    """只看赔率：clv_odds_pct = O_bet/O_close − 1；clv_log = ln(O_bet/O_close)。"""
    return {
        "clv_odds_pct": o_bet / o_close - 1.0,
        "clv_log": math.log(o_bet / o_close),
    }


def clv_full(
    o_bet: float,
    o_close: float,
    p_bet_novig: float | None = None,
    p_close_novig: float | None = None,
) -> dict[str, float]:
    """完整 CLV：在赔率版基础上，若给出 no-vig 概率则补概率版与 EV 版（金标准）。"""
    out = clv_simple(o_bet, o_close)
    if p_close_novig is not None:
        out["clv_ev"] = o_bet * p_close_novig - 1.0           # 金标准：按收盘真值算我入场价 EV
        out["p_close_novig"] = p_close_novig
    if p_bet_novig is not None and p_close_novig is not None:
        out["clv_novig_pp"] = (p_close_novig - p_bet_novig) * 100.0
        out["p_bet_novig"] = p_bet_novig
    return out


# ==========================================================================
# 对冲（二选一）
# ==========================================================================
def hedge_payoff(stake: float, o1: float, o2: float, h: float) -> dict[str, float]:
    """给定第二腿本金 h，返回两种结果净盈亏。"""
    return {
        "profit_if_x": stake * (o1 - 1.0) - h,      # 第一腿结果 X 命中
        "profit_if_not_x": h * (o2 - 1.0) - stake,  # 互补结果命中
    }


def hedge(stake: float, o1: float, o2: float) -> dict[str, Any]:
    """第一腿押 X：本金 stake @ o1。第二腿押"非 X" @ o2。给三种对冲方案。"""
    h_equal = stake * o1 / o2
    locked = stake * o1 * (o2 - 1.0) / o2 - stake          # 等额锁定盈亏（两结果相等）
    h_lock_principal = stake / (o2 - 1.0)                  # 非 X 命中时不亏本金
    h_lock_profit = stake * (o1 - 1.0)                     # X 命中时净利归零（全部套现既得利润）
    arb_like = (1.0 / o1 + 1.0 / o2) < 1.0
    return {
        "stake": stake, "o1": o1, "o2": o2,
        "h_equal": h_equal,
        "locked_profit": locked,
        "locked_is_positive": locked > 0,
        "is_arbitrage": arb_like,           # 等价于锁定正利润
        "payoff_at_equal": hedge_payoff(stake, o1, o2, h_equal),
        "h_lock_principal": h_lock_principal,
        "payoff_lock_principal": hedge_payoff(stake, o1, o2, h_lock_principal),
        "h_lock_profit": h_lock_profit,
        "payoff_lock_profit": hedge_payoff(stake, o1, o2, h_lock_profit),
    }


# ==========================================================================
# 套利（n 选一全包）
# ==========================================================================
def arbitrage(odds: list[float], total: float = 1.0) -> dict[str, Any]:
    inv = implied_probs(odds)
    b = sum(inv)
    exists = b < 1.0
    stakes = [total * (x / b) for x in inv]
    payout = total / b
    return {
        "odds": odds,
        "booksum": b,
        "arb_exists": exists,
        "profit_rate": 1.0 / b - 1.0,         # 可正可负（负=非套利，全包必亏）
        "total": total,
        "stakes": stakes,
        "guaranteed_return": payout,          # 任一结果回报
        "guaranteed_profit": payout - total,
    }


# ==========================================================================
# 渲染
# ==========================================================================
def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def render_devig(odds: list[float], labels: list[str], method: str,
                 vs: list[float] | None) -> str:
    m = margins(odds)
    lines = [
        f"# 去抽水 devig（{len(odds)} 个结果）",
        "",
        f"- 输入小数赔率: {[round(o, 4) for o in odds]}",
        f"- booksum B = {m['booksum']:.4f} | overround(B−1) = {_pct(m['overround'])} "
        f"| hold(1−1/B) = {_pct(m['hold'])}",
        "",
    ]
    results = devig(odds, method)
    if method != "all":
        results = {method: results}

    headers = ["结果", "小数赔率"]
    method_order = [k for k in ("multiplicative", "shin", "power") if k in results]
    name_cn = {"multiplicative": "乘法", "shin": "Shin", "power": "power"}
    headers += [name_cn[k] for k in method_order]
    headers += ["公平赔率(乘法)"]
    if vs is not None:
        headers += ["对照(vs)", "差(乘法−vs)", "EV@输入赔率"]

    mult_probs = results.get("multiplicative", devig_multiplicative(odds))["probs"]
    fair = fair_odds(mult_probs)
    vs_norm = None
    if vs is not None:
        s = sum(vs)
        vs_norm = [x / s for x in vs] if s > 0 else vs

    rows = []
    for i, lb in enumerate(labels):
        row = [lb, f"{odds[i]:.4f}"]
        for k in method_order:
            row.append(_pct(results[k]["probs"][i]))
        row.append(f"{fair[i]:.3f}")
        if vs_norm is not None:
            ev = vs_norm[i] * odds[i] - 1.0
            row += [_pct(vs_norm[i]), f"{(mult_probs[i] - vs_norm[i]) * 100:+.1f}pp", f"{ev * 100:+.1f}%"]
        rows.append(row)

    lines.append(md_table(headers, rows))

    params = []
    if "shin" in results and results["shin"]["param"] is not None:
        params.append(f"Shin z(内幕比例)={results['shin']['param']:.4f}")
    if "power" in results and results["power"]["param"] is not None:
        params.append(f"power k={results['power']['param']:.4f}")
    if params:
        lines += ["", "- 参数: " + " | ".join(params)]
    if vs is not None:
        lines += [
            "",
            "- 错价方向: 「差(乘法−vs)」>0 表示本盘 devig 比对照更看好该结果；"
            "「EV@输入赔率」用对照概率当真值评估按输入赔率下注的期望（>0 才有边）。",
        ]
    return "\n".join(lines)


def render_clv(res: dict[str, float]) -> str:
    lines = ["# CLV（收盘线价值）", ""]
    if "clv_odds_pct" in res:
        lines.append(f"- 赔率版 clv_odds_pct = {res['clv_odds_pct'] * 100:+.2f}%  （>0=拿到比收盘更长的价）")
    if "clv_log" in res:
        lines.append(f"- 对数版 clv_log     = {res['clv_log']:+.4f}")
    if "clv_novig_pp" in res:
        lines.append(f"- 概率版 clv_novig_pp = {res['clv_novig_pp']:+.2f}pp  （市场往我这边移动的概率点）")
    if "clv_ev" in res:
        lines.append(f"- EV 版★ clv_ev      = {res['clv_ev'] * 100:+.2f}%  （按收盘 no-vig 真值算我入场价 EV；>0=击败收盘线）")
    lines.append("")
    verdict = "击败收盘线 ✅" if res.get("clv_ev", res.get("clv_odds_pct", 0)) > 0 else "未击败收盘线 ⚠️"
    lines.append(f"- 判定: {verdict}")
    return "\n".join(lines)


def render_hedge(h: dict[str, Any]) -> str:
    pe = h["payoff_at_equal"]
    pp = h["payoff_lock_principal"]
    pf = h["payoff_lock_profit"]
    lines = [
        "# 对冲（二选一）",
        "",
        f"- 第一腿: 押 X，本金 {h['stake']:.2f} @ O1={h['o1']:.4f}",
        f"- 第二腿: 押「非 X」 @ O2={h['o2']:.4f}",
        f"- 套利式锁定正利润? {'是 ✅ (1/O1+1/O2<1)' if h['is_arbitrage'] else '否（锁定为付费保险）'}",
        "",
        "## 方案 A：等额锁定 / 最小后悔  H = S·O1/O2",
        f"- 对冲额 H = {h['h_equal']:.2f}",
        f"- 锁定盈亏（两结果相等）= {h['locked_profit']:+.2f}",
        f"  · X 命中: {pe['profit_if_x']:+.2f} | 非 X 命中: {pe['profit_if_not_x']:+.2f}",
        "",
        "## 方案 B：只保本金  H = S/(O2−1)",
        f"- 对冲额 H = {h['h_lock_principal']:.2f}",
        f"  · X 命中: {pp['profit_if_x']:+.2f} | 非 X 命中: {pp['profit_if_not_x']:+.2f}（≈0，本金保住）",
        "",
        "## 方案 C：锁死既得利润  H = S·(O1−1)",
        f"- 对冲额 H = {h['h_lock_profit']:.2f}",
        f"  · X 命中: {pf['profit_if_x']:+.2f}（≈0）| 非 X 命中: {pf['profit_if_not_x']:+.2f}",
        "",
        "- 注：以上未扣买卖价差/手续费/汇率；体彩腿不可卖、仅赛前（见 references/market_pricing_math.md §7.5）。",
    ]
    return "\n".join(lines)


def render_arb(a: dict[str, Any]) -> str:
    lines = [
        "# 套利判定（n 选一全包）",
        "",
        f"- 输入小数赔率: {[round(o, 4) for o in a['odds']]}",
        f"- booksum Σ(1/O) = {a['booksum']:.4f}  →  {'存在套利 ✅' if a['arb_exists'] else '无套利（全包必亏）❌'}",
        f"- 利润率 = {a['profit_rate'] * 100:+.2f}%",
        "",
        f"- 总投入 {a['total']:.2f} 的分配（锁定等额回报 {a['guaranteed_return']:.2f}，净 {a['guaranteed_profit']:+.2f}）:",
    ]
    for i, s in enumerate(a["stakes"]):
        lines.append(f"  · 结果{i}: 下注 {s:.2f} @ {a['odds'][i]:.4f}")
    lines.append("")
    lines.append("- 注：判真套利须用可执行 ask 价并扣费/限额/汇率（见 §8.4）；显示 mid 价的 Σ<1 常是伪套利。")
    return "\n".join(lines)


# ==========================================================================
# DEMO（通用算例 + 今晚三场快照）
# ==========================================================================
# 今晚三场快照（2026-06-30 晚, 北京）：DraftKings 1X2 来自 ESPN scoreboard
# odds[].moneyline/drawOdds.moneyLine（美式）；Polymarket 为各结果 Yes 的 mid。
# 仅作可复算样例，可能已过期。
TONIGHT = [
    ("科特迪瓦 vs 挪威", ["科特迪瓦", "平", "挪威"], ["+255", "+240", "+115"], [0.255, 0.285, 0.455]),
    ("法国 vs 瑞典", ["法国", "平", "瑞典"], ["-340", "+500", "+950"], [0.765, 0.155, 0.075]),
    ("墨西哥 vs 厄瓜多尔", ["墨西哥", "平", "厄瓜多尔"], ["+130", "+185", "+295"], [0.435, 0.335, 0.235]),
]


def run_demo() -> int:
    print("=" * 72)
    print("DEMO 1/4 · devig 三法 + 与 Polymarket 对照（体彩/币安/PM 通用）")
    print("=" * 72)
    for title, labels, am, pm in TONIGHT:
        odds = [to_decimal(x, "american") for x in am]
        print()
        print(f"### {title}")
        print(render_devig(odds, labels, "all", pm))

    print()
    print("=" * 72)
    print("DEMO 2/4 · CLV 四度量")
    print("=" * 72)
    # 赔率版：2.10 下注，收盘 1.95
    print(render_clv(clv_simple(2.10, 1.95)))
    print()
    # EV/概率版：整场下注盘 vs 收盘盘，押第 0 个结果，乘法 devig
    bet_book = [2.10, 3.40, 3.60]
    close_book = [1.95, 3.50, 3.90]
    p_bet = devig_multiplicative(bet_book)["probs"][0]
    p_close = devig_multiplicative(close_book)["probs"][0]
    print(render_clv(clv_full(bet_book[0], close_book[0], p_bet, p_close)))

    print()
    print("=" * 72)
    print("DEMO 3/4 · 对冲（体彩押主胜 100@2.40，反向腿 @1.85）")
    print("=" * 72)
    print(render_hedge(hedge(100.0, 2.40, 1.85)))

    print()
    print("=" * 72)
    print("DEMO 4/4 · 套利（Polymarket CIV/NOR 三 Yes mid 价取倒数全包，总投 1000）")
    print("=" * 72)
    civ = [price_to_decimal(c) for c in (0.255, 0.285, 0.455)]
    print(render_arb(arbitrage(civ, 1000.0)))
    print()
    print("（注：上为 mid 价的伪套利演示，Σ=0.995<1 仅因 mid；ask 价大概率回到 ≥1。）")
    return 0


# ==========================================================================
# CLI
# ==========================================================================
def cmd_devig(args: argparse.Namespace) -> int:
    odds = parse_list(args.odds, args.format)
    labels = (args.labels.split(",") if args.labels else [f"结果{i}" for i in range(len(odds))])
    if len(labels) != len(odds):
        print(f"error: labels 数量({len(labels)})与赔率数量({len(odds)})不一致", file=sys.stderr)
        return 2
    vs = parse_probs(args.vs, args.vs_format) if args.vs else None
    if vs is not None and len(vs) != len(odds):
        print(f"error: --vs 数量({len(vs)})与赔率数量({len(odds)})不一致", file=sys.stderr)
        return 2
    if args.json:
        res = devig(odds, args.method)
        out = {"odds": odds, "labels": labels, "margins": margins(odds), "devig": res}
        if vs is not None:
            s = sum(vs)
            vs_norm = [x / s for x in vs]
            out["vs_norm"] = vs_norm
            out["ev_at_odds"] = [vs_norm[i] * odds[i] - 1.0 for i in range(len(odds))]
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(render_devig(odds, labels, args.method, vs))
    return 0


def cmd_clv(args: argparse.Namespace) -> int:
    if args.bet_book and args.close_book:
        bet = parse_list(args.bet_book, args.format)
        close = parse_list(args.close_book, args.format)
        idx = args.index
        if not (0 <= idx < len(bet)) or len(bet) != len(close):
            print("error: --index 越界或两盘长度不一致", file=sys.stderr)
            return 2
        p_bet = devig_multiplicative(bet)["probs"][idx]
        p_close = devig_multiplicative(close)["probs"][idx]
        res = clv_full(bet[idx], close[idx], p_bet, p_close)
    elif args.bet_odds is not None and args.close_odds is not None:
        o_bet = to_decimal(args.bet_odds, args.format)
        o_close = to_decimal(args.close_odds, args.format)
        res = clv_simple(o_bet, o_close)
    else:
        print("error: 需要 (--bet-odds 与 --close-odds) 或 (--bet-book 与 --close-book)", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_clv(res))
    return 0


def cmd_hedge(args: argparse.Namespace) -> int:
    o1 = to_decimal(args.odds1, args.format)
    o2 = to_decimal(args.odds2, args.format2 or args.format)
    res = hedge(args.stake, o1, o2)
    if args.hedge_stake is not None:
        res["payoff_at_custom"] = hedge_payoff(args.stake, o1, o2, args.hedge_stake)
        res["custom_hedge_stake"] = args.hedge_stake
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_hedge(res))
        if args.hedge_stake is not None:
            p = res["payoff_at_custom"]
            print(f"\n## 自定义对冲额 H={args.hedge_stake:.2f}")
            print(f"  · X 命中: {p['profit_if_x']:+.2f} | 非 X 命中: {p['profit_if_not_x']:+.2f}")
    return 0


def cmd_arb(args: argparse.Namespace) -> int:
    odds = parse_list(args.odds, args.format)
    res = arbitrage(odds, args.total)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_arb(res))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="市场定价/去抽水/CLV/对冲/套利 计算器（纯标准库）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--demo", action="store_true", help="跑通用算例 + 今晚三场快照后退出")
    sub = p.add_subparsers(dest="cmd")

    d = sub.add_parser("devig", help="多家赔率 → 去抽水真实概率 + vig")
    d.add_argument("--odds", required=True, help="逗号分隔赔率，如 '-340,+500,+950' 或 '1.85,3.4,4.2'")
    d.add_argument("--labels", help="逗号分隔结果名（数量需与赔率一致）")
    d.add_argument("--method", choices=["multiplicative", "shin", "power", "all"], default="all")
    d.add_argument("--format", default="auto", choices=["auto", "american", "decimal", "price"])
    d.add_argument("--vs", help="对照概率/价格（逗号分隔），如 Polymarket '0.765,0.155,0.075'")
    d.add_argument("--vs-format", default="price", choices=["price", "prob", "decimal", "american"])
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_devig)

    c = sub.add_parser("clv", help="下注价 + 收盘价 → CLV 四度量")
    c.add_argument("--bet-odds", help="你下注拿到的赔率（同结果）")
    c.add_argument("--close-odds", help="临收盘赔率（同结果）")
    c.add_argument("--bet-book", help="下注时整场盘（逗号分隔），用于 no-vig/EV 版")
    c.add_argument("--close-book", help="收盘时整场盘（逗号分隔）")
    c.add_argument("--index", type=int, default=0, help="你押的结果在盘里的下标（默认0）")
    c.add_argument("--format", default="auto", choices=["auto", "american", "decimal", "price"])
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_clv)

    h = sub.add_parser("hedge", help="第一腿本金 + 两市场赔率 → 对冲额与锁定盈亏")
    h.add_argument("--stake", type=float, required=True, help="第一腿本金 S")
    h.add_argument("--odds1", required=True, help="第一腿赔率 O1（押 X）")
    h.add_argument("--odds2", required=True, help="第二腿赔率 O2（押非 X）")
    h.add_argument("--format", default="auto", choices=["auto", "american", "decimal", "price"])
    h.add_argument("--format2", choices=["auto", "american", "decimal", "price"],
                   help="第二腿单独格式（默认同 --format，便于 O2 用 price）")
    h.add_argument("--hedge-stake", type=float, help="额外查看任意对冲额 H 的盈亏")
    h.add_argument("--json", action="store_true")
    h.set_defaults(func=cmd_hedge)

    a = sub.add_parser("arb", help="多结果最优赔率 → 套利判定 + 分配额")
    a.add_argument("--odds", required=True, help="逗号分隔最优赔率")
    a.add_argument("--total", type=float, default=1.0, help="总投入（默认1）")
    a.add_argument("--format", default="auto", choices=["auto", "american", "decimal", "price"])
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_arb)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.demo:
        return run_demo()
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except (ValueError, ZeroDivisionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
