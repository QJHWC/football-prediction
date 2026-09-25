#!/usr/bin/env python3
"""足球比分 / 进球数概率模型（独立泊松 + Dixon-Coles + 双变量泊松），纯标准库。

这是一个**独立只读计算脚本**：不导入项目其它模块、不接入主流程、不写任何
现有数据文件、不发起任何网络请求（除非显式 import 本脚本后自己去取数）。
它把"两队预期进球 λ"作为输入，产出整套可下注的概率：

  - 比分矩阵（score matrix）：P(主队进 i 球, 客队进 j 球)
  - 任意精确比分概率（竞彩"比分/BF"）
  - 总进球分布 P(总进球 = n) 与 over/under（竞彩"总进球/ZJQ" + 大小球盘口）
  - 胜平负 1X2（竞彩"胜平负/SPF"，含让球前的原生概率）
  - 双方进球 BTTS（both teams to score）

λ 的来源（三选一，全部在本脚本内可算，诚实标注假设）：
  1) 直接给：--home-lambda / --away-lambda
  2) 由 Elo 反推：--home-elo / --away-elo（+ --home-adv 主场加成、--total-goals 先验总进球）
  3) 由市场反推：
       a. 大小球盘口 + 胜平负赔率：--total-line / --over-odds / --under-odds /
          --home-ml / --away-ml / --draw-ml （American 或 decimal 赔率）
          → 用大小球定总进球 μ，用胜平负定净胜球期望（supremacy）s，
            λ_home=(μ+s)/2，λ_away=(μ-s)/2。
       b. 直接给胜平负概率：--p-home / --p-draw / --p-away
          （可来自 scripts/fetch_model_ratings.py 的独立模型；若再给 --total-line/--over-odds
            则用 μ+s 法，否则对 (λ_home,λ_away) 做二维拟合复现 1X2）

模型开关：
  --model independent | dixon-coles | bivariate
  --rho      Dixon-Coles 低比分相关修正系数（默认 0；只能使用离线拟合值）
  --lambda3  双变量泊松的公共协方差项（>0 表示两队进球正相关；仅 bivariate 用）

理论与公式详见同目录 references/football_probability_models.md。

用法示例：
  python3 football_models.py --home-lambda 1.4 --away-lambda 1.1 \
          --home CIV --away NOR --bets 1:1,1:2 --totals 2,3,4,5
  python3 football_models.py --home-elo 1850 --away-elo 1805 --total-goals 2.6
  python3 football_models.py --total-line 2.5 --over-odds -110 --under-odds -110 \
          --home-ml +255 --away-ml +115 --draw-ml +240 --home CIV --away NOR
  python3 football_models.py --p-home 0.255 --p-draw 0.248 --p-away 0.498  # 仅 1X2 拟合
  python3 football_models.py --demo        # 自检（数学性质 + 反推round-trip）

仅依赖 Python 标准库（>=3.9）。所有数据来源/假设由调用方提供并自行标注。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Optional

DEFAULT_MAX_GOALS = 10
DEFAULT_DC_RHO = 0.0            # 生产基线不手写低比分修正；候选 bundle 必须携带拟合值
DEFAULT_TOTAL_GOALS = None      # Elo 路径必须显式给出 point-in-time 拟合的总进球参数
DEFAULT_HOME_ADV_ELO = 0.0      # 中立场默认 0；东道主/真实主场可给 +60~+100


# ==========================================================================
# 1. 泊松基元
# ==========================================================================
def poisson_pmf(k: int, lam: float) -> float:
    """P(X=k)，X ~ Poisson(lam)。lam=0 时退化为点质量在 0。"""
    if lam < 0:
        raise ValueError(f"lambda 不能为负：{lam}")
    if lam == 0.0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * lam ** k / math.factorial(k)


def poisson_sf_ge(k: int, lam: float) -> float:
    """P(X >= k)，X ~ Poisson(lam)。用 1 - CDF(k-1) 计算。"""
    if k <= 0:
        return 1.0
    cdf = sum(poisson_pmf(i, lam) for i in range(k))
    return max(0.0, 1.0 - cdf)


# ==========================================================================
# 2. 比分矩阵（三种模型）
# ==========================================================================
def dixon_coles_tau(x: int, y: int, lam_h: float, lam_a: float, rho: float) -> float:
    """Dixon-Coles 低比分相关修正因子 τ_{λ,μ}(x,y)（Dixon & Coles, 1997）。

    仅对 (0,0)/(0,1)/(1,0)/(1,1) 四个低比分单元 ≠ 1：
      τ(0,0)=1-λ_h·λ_a·ρ,  τ(0,1)=1+λ_h·ρ,
      τ(1,0)=1+λ_a·ρ,      τ(1,1)=1-ρ,  其余=1
    ρ<0 会抬高 0:0 与 1:1、压低 1:0 与 0:1（独立泊松对平局/低比分系统性低估）。
    """
    if x == 0 and y == 0:
        return 1.0 - lam_h * lam_a * rho
    if x == 0 and y == 1:
        return 1.0 + lam_h * rho
    if x == 1 and y == 0:
        return 1.0 + lam_a * rho
    if x == 1 and y == 1:
        return 1.0 - rho
    return 1.0


def _bivariate_pmf(x: int, y: int, lam1: float, lam2: float, lam3: float) -> float:
    """双变量泊松 P(X=x,Y=y)（Karlis & Ntzoufras, 2003）。

    X=W1+W3, Y=W2+W3, Wi~Poisson(lam_i) 独立；边际均值 = lam1+lam3, lam2+lam3。
    Cov(X,Y)=lam3 >= 0（只能建模正相关）。
      P(x,y)=e^{-(l1+l2+l3)}·(l1^x/x!)·(l2^y/y!)·Σ_{k=0}^{min(x,y)} C(x,k)C(y,k)k!(l3/(l1 l2))^k
    """
    if lam1 <= 0 or lam2 <= 0:
        # 退化：lam3 等于某个边际时，对应分量恒为协方差项
        base = math.exp(-(lam1 + lam2 + lam3))
        return base if (x == 0 and y == 0) else 0.0
    pref = math.exp(-(lam1 + lam2 + lam3)) * lam1 ** x / math.factorial(x) * lam2 ** y / math.factorial(y)
    s = 0.0
    for k in range(min(x, y) + 1):
        s += (math.comb(x, k) * math.comb(y, k) * math.factorial(k)
              * (lam3 / (lam1 * lam2)) ** k)
    return pref * s


def score_matrix(
    lam_home: float,
    lam_away: float,
    max_goals: int = DEFAULT_MAX_GOALS,
    model: str = "independent",
    rho: float = 0.0,
    lambda3: float = 0.0,
) -> list[list[float]]:
    """返回 (max_goals+1)×(max_goals+1) 的比分概率矩阵，行=主队进球，列=客队进球。

    截断到 max_goals 后整体归一化为和=1（尾部质量在 λ<=3、max_goals=10 时 <1e-4）。
    """
    n = max_goals
    if model == "bivariate":
        if lambda3 < 0:
            raise ValueError("bivariate 模型要求 lambda3 >= 0")
        if lambda3 > min(lam_home, lam_away):
            raise ValueError("lambda3 不能超过 min(lam_home, lam_away)")
        lam1, lam2 = lam_home - lambda3, lam_away - lambda3
        m = [[_bivariate_pmf(i, j, lam1, lam2, lambda3) for j in range(n + 1)]
             for i in range(n + 1)]
    else:
        m = [[poisson_pmf(i, lam_home) * poisson_pmf(j, lam_away) for j in range(n + 1)]
             for i in range(n + 1)]
        if model == "dixon-coles" and rho != 0.0:
            for i in (0, 1):
                for j in (0, 1):
                    m[i][j] *= dixon_coles_tau(i, j, lam_home, lam_away, rho)
        elif model not in ("independent", "dixon-coles"):
            raise ValueError(f"未知 model={model}")
    total = sum(sum(row) for row in m)
    if total <= 0:
        raise ValueError("矩阵归一化失败（总质量为 0）")
    return [[v / total for v in row] for row in m]


# ==========================================================================
# 3. 由矩阵导出各类盘口概率
# ==========================================================================
def exact_score_prob(matrix: list[list[float]], home_goals: int, away_goals: int) -> float:
    n = len(matrix) - 1
    if home_goals > n or away_goals > n:
        return 0.0
    return matrix[home_goals][away_goals]


def one_x_two(matrix: list[list[float]]) -> dict[str, float]:
    """胜平负（主队视角）：home=主胜, draw=平, away=客胜。"""
    home = draw = away = 0.0
    for i, row in enumerate(matrix):
        for j, v in enumerate(row):
            if i > j:
                home += v
            elif i == j:
                draw += v
            else:
                away += v
    return {"home": home, "draw": draw, "away": away}


def total_goals_distribution(matrix: list[list[float]]) -> dict[int, float]:
    """P(总进球 = n)（竞彩"总进球"是精确总进球，不是大小球）。"""
    dist: dict[int, float] = {}
    for i, row in enumerate(matrix):
        for j, v in enumerate(row):
            dist[i + j] = dist.get(i + j, 0.0) + v
    return dist


def over_under(matrix: list[list[float]], line: float) -> dict[str, float]:
    """大小球。half-line（x.5）无走盘；整数线给出 over/push/under 三档。"""
    dist = total_goals_distribution(matrix)
    over = under = push = 0.0
    for n, p in dist.items():
        if n > line:
            over += p
        elif n < line:
            under += p
        else:
            push += p
    return {"line": line, "over": over, "under": under, "push": push}


def btts(matrix: list[list[float]]) -> dict[str, float]:
    """双方进球（both teams to score）：yes=两队都进球。"""
    n = len(matrix) - 1
    p_home_zero = sum(matrix[0][j] for j in range(n + 1))
    p_away_zero = sum(matrix[i][0] for i in range(n + 1))
    p_both_zero = matrix[0][0]
    yes = 1.0 - p_home_zero - p_away_zero + p_both_zero
    return {"yes": max(0.0, yes), "no": min(1.0, p_home_zero + p_away_zero - p_both_zero)}


def handicap_one_x_two(
    matrix: list[list[float]],
    home_handicap: float,
) -> dict[str, float]:
    """体彩让球胜平负（RQSPF）。

    ``home_handicap`` 按体彩主队视角解释，例如 ``-1`` 表示主队最终进球减一。
    只有整数让球才会有非零让平概率；函数保留浮点输入是为了对异常上游数据
    fail-closed，而不是把亚洲半球盘伪装成 RQSPF。
    """
    if not math.isfinite(home_handicap):
        raise ValueError("home_handicap 必须是有限数")
    home = draw = away = 0.0
    for home_goals, row in enumerate(matrix):
        for away_goals, probability in enumerate(row):
            adjusted = home_goals + home_handicap - away_goals
            if adjusted > 1e-12:
                home += probability
            elif adjusted < -1e-12:
                away += probability
            else:
                draw += probability
    return {"home": home, "draw": draw, "away": away}


def spread_cover(
    matrix: list[list[float]],
    side: str,
    line: float,
) -> dict[str, float]:
    """返回让球一侧的 win/push/lose 概率。

    ``line`` 始终属于所选 side；如 ``side='home', line=-1.5`` 表示主队让
    1.5 球。该定义避免旧实现把 ``abs(line)`` 当阈值、进而错误处理正负号。
    """
    if side not in {"home", "away"}:
        raise ValueError("side 必须是 home 或 away")
    if not math.isfinite(line):
        raise ValueError("line 必须是有限数")
    win = push = lose = 0.0
    for home_goals, row in enumerate(matrix):
        for away_goals, probability in enumerate(row):
            adjusted = (
                home_goals + line - away_goals
                if side == "home"
                else away_goals + line - home_goals
            )
            if adjusted > 1e-12:
                win += probability
            elif adjusted < -1e-12:
                lose += probability
            else:
                push += probability
    return {"win": win, "push": push, "lose": lose}


def top_scorelines(matrix: list[list[float]], top_n: int = 8) -> list[tuple[int, int, float]]:
    cells = [(i, j, v) for i, row in enumerate(matrix) for j, v in enumerate(row)]
    cells.sort(key=lambda t: t[2], reverse=True)
    return cells[:top_n]


# ==========================================================================
# 4. 赔率工具（American / decimal → 概率，去抽水 de-vig）
# ==========================================================================
def american_to_prob(odds: float) -> float:
    """美式赔率 → 隐含概率（含抽水）。+150→0.4；-200→0.667。"""
    if odds == 0:
        raise ValueError("American odds 不能为 0")
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return (-odds) / ((-odds) + 100.0)


def decimal_to_prob(odds: float) -> float:
    if odds <= 1.0:
        raise ValueError(f"decimal odds 必须 >1：{odds}")
    return 1.0 / odds


def odds_to_prob(odds: float, fmt: str) -> float:
    return american_to_prob(odds) if fmt == "american" else decimal_to_prob(odds)


def devig(probs: list[float]) -> list[float]:
    """按比例归一去抽水（normalize / proportional de-vig）。"""
    s = sum(probs)
    if s <= 0:
        raise ValueError("概率和必须 >0")
    return [p / s for p in probs]


# ==========================================================================
# 5. λ 反推
# ==========================================================================
def _bisect(func, lo: float, hi: float, target: float, iters: int = 100) -> float:
    """func 在 [lo,hi] 单调递增；解 func(x)=target。"""
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        if func(mid) < target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def mu_from_over(total_line: float, p_over: float) -> float:
    """由大小球（去抽水后的 P(over)）反推总进球 μ=λ_home+λ_away。

    总进球 T~Poisson(μ)（独立泊松下两队之和仍是泊松，精确成立）。
    half-line=x.5 时 P(over)=P(T>=ceil(line))，关于 μ 单调递增，二分求解。
    """
    k = math.ceil(total_line)
    return _bisect(lambda mu: poisson_sf_ge(k, mu), 0.02, 18.0, p_over)


def supremacy_from_ratio(
    mu: float,
    home_share: float,
    model: str = "independent",
    rho: float = 0.0,
    max_goals: int = DEFAULT_MAX_GOALS,
) -> float:
    """给定总进球 μ 与"非平局里的主胜占比" home/(home+away)，反推净胜球期望 s。

    s = λ_home - λ_away，关于 home_share 单调递增，二分求解。
    """
    def share(s: float) -> float:
        lh, la = (mu + s) / 2.0, (mu - s) / 2.0
        if lh <= 0 or la <= 0:
            return 0.0 if s < 0 else 1.0
        r = one_x_two(score_matrix(lh, la, max_goals, model, rho))
        denom = r["home"] + r["away"]
        return r["home"] / denom if denom > 0 else 0.5
    s = _bisect(share, -mu + 1e-4, mu - 1e-4, home_share)
    return s


def lambdas_from_market(
    total_line: float,
    p_over: float,
    p_home: float,
    p_away: float,
    model: str = "independent",
    rho: float = 0.0,
    max_goals: int = DEFAULT_MAX_GOALS,
) -> dict[str, float]:
    """大小球定 μ、胜平负定 s 的联合反推（p_* 须已去抽水）。"""
    mu = mu_from_over(total_line, p_over)
    home_share = p_home / (p_home + p_away)
    s = supremacy_from_ratio(mu, home_share, model, rho, max_goals)
    return {"lam_home": (mu + s) / 2.0, "lam_away": (mu - s) / 2.0, "mu": mu, "supremacy": s}


def lambdas_from_1x2_fit(
    p_home: float,
    p_draw: float,
    p_away: float,
    model: str = "independent",
    rho: float = 0.0,
    max_goals: int = DEFAULT_MAX_GOALS,
) -> dict[str, float]:
    """仅有胜平负概率（已去抽水）时，对 (λ_home,λ_away) 做二维网格拟合复现 1X2。

    无总进球约束 → 用最小二乘逼近三个结果。粗网格→细化两步，纯标准库、确定性。
    """
    targets = (p_home, p_draw, p_away)

    def sse(lh: float, la: float) -> float:
        r = one_x_two(score_matrix(lh, la, max_goals, model, rho))
        return ((r["home"] - targets[0]) ** 2
                + (r["draw"] - targets[1]) ** 2
                + (r["away"] - targets[2]) ** 2)

    def search(lo: float, hi: float, step: float, center=None, span=None):
        best, best_err = (1.0, 1.0), float("inf")
        h_lo, h_hi = lo, hi
        a_lo, a_hi = lo, hi
        if center is not None and span is not None:
            h_lo, h_hi = max(0.05, center[0] - span), center[0] + span
            a_lo, a_hi = max(0.05, center[1] - span), center[1] + span
        ih = h_lo
        while ih <= h_hi + 1e-9:
            ia = a_lo
            while ia <= a_hi + 1e-9:
                e = sse(ih, ia)
                if e < best_err:
                    best_err, best = e, (ih, ia)
                ia += step
            ih += step
        return best, best_err

    coarse, _ = search(0.1, 4.5, 0.1)
    fine, err = search(0.0, 0.0, 0.01, center=coarse, span=0.15)
    lh, la = fine
    return {"lam_home": lh, "lam_away": la, "mu": lh + la, "supremacy": lh - la, "fit_sse": err}


def elo_win_prob_excl_draw(home_elo: float, away_elo: float, home_adv: float = 0.0) -> float:
    """Elo → 不含平局的主胜占比 p = 1/(1+10^{-(ΔElo)/400})，ΔElo 含主场加成。"""
    d = (home_elo + home_adv) - away_elo
    return 1.0 / (1.0 + 10.0 ** (-d / 400.0))


def lambdas_from_elo(
    home_elo: float,
    away_elo: float,
    home_adv: float = DEFAULT_HOME_ADV_ELO,
    total_goals: float | None = DEFAULT_TOTAL_GOALS,
    model: str = "independent",
    rho: float = 0.0,
    max_goals: int = DEFAULT_MAX_GOALS,
) -> dict[str, float]:
    """Elo + 总进球先验 → λ。

    假设链：Elo 差 → logistic 给"非平局主胜占比" → 配合显式总进球参数 μ，
    用 supremacy_from_ratio 反解 s → λ_home=(μ+s)/2, λ_away=(μ-s)/2。
    注意：Elo 只决定强弱差（净胜球），不决定进球总量。调用方必须提供从训练
    窗口或独立进球模型得到的 ``total_goals``，禁止使用固定常数冒充拟合参数。
    """
    if total_goals is None or not math.isfinite(total_goals) or total_goals <= 0:
        raise ValueError("Elo 路径要求显式、正且有限的 total_goals")
    p = elo_win_prob_excl_draw(home_elo, away_elo, home_adv)
    s = supremacy_from_ratio(total_goals, p, model, rho, max_goals)
    return {
        "lam_home": (total_goals + s) / 2.0,
        "lam_away": (total_goals - s) / 2.0,
        "mu": total_goals,
        "supremacy": s,
        "elo_home_share_excl_draw": p,
    }


# ==========================================================================
# 6. 报告渲染
# ==========================================================================
def build_report(
    lam_home: float,
    lam_away: float,
    *,
    home: str = "HOME",
    away: str = "AWAY",
    model: str = "independent",
    rho: float = 0.0,
    lambda3: float = 0.0,
    max_goals: int = DEFAULT_MAX_GOALS,
    bets: Optional[list[tuple[int, int]]] = None,
    totals: Optional[list[int]] = None,
    ou_lines: Optional[list[float]] = None,
    method: str = "direct",
    extra: Optional[dict] = None,
) -> dict:
    matrix = score_matrix(lam_home, lam_away, max_goals, model, rho, lambda3)
    res = one_x_two(matrix)
    tg = total_goals_distribution(matrix)
    report = {
        "method": method,
        "model": model,
        "teams": {"home": home, "away": away},
        "lambda": {"home": round(lam_home, 4), "away": round(lam_away, 4)},
        "mu_total": round(lam_home + lam_away, 4),
        "supremacy": round(lam_home - lam_away, 4),
        "params": {"rho": rho if model == "dixon-coles" else None,
                   "lambda3": lambda3 if model == "bivariate" else None,
                   "max_goals": max_goals},
        "one_x_two": {k: round(v, 4) for k, v in res.items()},
        "btts": {k: round(v, 4) for k, v in btts(matrix).items()},
        "top_scorelines": [{"score": f"{i}:{j}", "prob": round(v, 4)} for i, j, v in top_scorelines(matrix)],
        "total_goals_distribution": {str(n): round(tg.get(n, 0.0), 4) for n in range(0, max_goals + 1) if tg.get(n, 0.0) >= 5e-4},
    }
    if ou_lines:
        report["over_under"] = [{**over_under(matrix, ln), "over": round(over_under(matrix, ln)["over"], 4),
                                 "under": round(over_under(matrix, ln)["under"], 4)} for ln in ou_lines]
    if bets:
        report["requested_scores"] = [
            {"score": f"{i}:{j}", "prob": round(exact_score_prob(matrix, i, j), 4)} for i, j in bets
        ]
    if totals:
        report["requested_totals"] = [
            {"total": n, "prob": round(tg.get(n, 0.0), 4)} for n in totals
        ]
    if extra:
        report["derivation"] = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in extra.items()}
    return report


def render_text(report: dict) -> str:
    t = report["teams"]
    lam = report["lambda"]
    lines = []
    lines.append(f"对阵: {t['home']} (主) vs {t['away']} (客)   模型={report['model']}  方法={report['method']}")
    rho = report["params"].get("rho")
    l3 = report["params"].get("lambda3")
    suffix = (f"  rho={rho}" if rho is not None else "") + (f"  lambda3={l3}" if l3 else "")
    lines.append(f"λ_home={lam['home']}  λ_away={lam['away']}  (μ={report['mu_total']}, 净胜球期望 s={report['supremacy']}){suffix}")
    if "derivation" in report:
        lines.append("  反推中间量: " + ", ".join(f"{k}={v}" for k, v in report["derivation"].items()))
    o = report["one_x_two"]
    lines.append(f"胜平负 1X2:  主胜={o['home']*100:.2f}%  平={o['draw']*100:.2f}%  客胜={o['away']*100:.2f}%")
    b = report["btts"]
    lines.append(f"双方进球 BTTS:  是={b['yes']*100:.2f}%  否={b['no']*100:.2f}%")
    if "over_under" in report:
        ou = "   ".join(f"O/U{x['line']}: 大={x['over']*100:.1f}% 小={x['under']*100:.1f}%"
                        + (f" 走盘={x['push']*100:.1f}%" if x.get("push", 0) > 1e-6 else "")
                        for x in report["over_under"])
        lines.append("大小球:  " + ou)
    lines.append("最可能比分 TOP: " + "  ".join(f"{s['score']}={s['prob']*100:.1f}%" for s in report["top_scorelines"]))
    if "requested_scores" in report:
        lines.append("【所选比分】 " + "  ".join(f"{s['score']}={s['prob']*100:.2f}%" for s in report["requested_scores"]))
    if "requested_totals" in report:
        lines.append("【所选总进球(精确)】 " + "  ".join(f"{x['total']}球={x['prob']*100:.2f}%" for x in report["requested_totals"]))
    tg = report["total_goals_distribution"]
    lines.append("总进球分布: " + "  ".join(f"{n}={float(p)*100:.1f}%" for n, p in tg.items()))
    return "\n".join(lines)


# ==========================================================================
# 7. CLI 解析
# ==========================================================================
def _parse_bets(text: str) -> list[tuple[int, int]]:
    out = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        sep = ":" if ":" in chunk else ("-" if "-" in chunk else None)
        if sep is None:
            raise ValueError(f"比分格式应为 i:j，收到 {chunk!r}")
        a, b = chunk.split(sep, 1)
        out.append((int(a), int(b)))
    return out


def _parse_ints(text: str) -> list[int]:
    return [int(x) for x in text.split(",") if x.strip() != ""]


def _parse_floats(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip() != ""]


def resolve_lambdas(args) -> tuple[float, float, str, dict]:
    """按优先级决定 λ：显式 λ > Elo > 市场赔率 > 直接给概率。返回 (lh, la, method, extra)。"""
    model, rho, max_goals = args.model, args.rho, args.max_goals

    if args.home_lambda is not None and args.away_lambda is not None:
        return args.home_lambda, args.away_lambda, "direct", {}

    if args.home_elo is not None and args.away_elo is not None:
        if args.total_goals is None:
            raise SystemExit("Elo 路径必须显式提供 --total-goals（训练窗口拟合值）")
        r = lambdas_from_elo(args.home_elo, args.away_elo, args.home_adv,
                             args.total_goals, model, rho, max_goals)
        return r["lam_home"], r["lam_away"], "from-elo", {
            "elo_home_share_excl_draw": r["elo_home_share_excl_draw"],
            "mu_prior": r["mu"], "supremacy": r["supremacy"]}

    have_ou = args.total_line is not None and args.over_odds is not None
    have_ml = args.home_ml is not None and args.away_ml is not None
    have_probs = args.p_home is not None and args.p_away is not None

    # 市场：大小球 + 胜平负赔率
    if have_ou and have_ml:
        fmt = args.odds_format
        p_over_raw = odds_to_prob(args.over_odds, fmt)
        if args.under_odds is not None:
            p_under_raw = odds_to_prob(args.under_odds, fmt)
            p_over = devig([p_over_raw, p_under_raw])[0]
        else:
            p_over = p_over_raw
        ml = [odds_to_prob(args.home_ml, fmt), odds_to_prob(args.away_ml, fmt)]
        if args.draw_ml is not None:
            ml.append(odds_to_prob(args.draw_ml, fmt))
        dv = devig(ml)
        p_home, p_away = dv[0], dv[1]
        r = lambdas_from_market(args.total_line, p_over, p_home, p_away, model, rho, max_goals)
        return r["lam_home"], r["lam_away"], "from-market(ou+1x2)", {
            "p_over_devig": p_over, "p_home_devig": p_home, "p_away_devig": p_away,
            "mu": r["mu"], "supremacy": r["supremacy"]}

    # 直接给概率（如 steodose 模型）
    if have_probs:
        p_draw = args.p_draw if args.p_draw is not None else max(0.0, 1.0 - args.p_home - args.p_away)
        dv = devig([args.p_home, p_draw, args.p_away])
        p_home, p_draw, p_away = dv
        if have_ou:
            fmt = args.odds_format
            p_over_raw = odds_to_prob(args.over_odds, fmt)
            if args.under_odds is not None:
                p_over = devig([p_over_raw, odds_to_prob(args.under_odds, fmt)])[0]
            else:
                p_over = p_over_raw
            r = lambdas_from_market(args.total_line, p_over, p_home, p_away, model, rho, max_goals)
            method = "from-probs(+ou)"
            extra = {"p_over_devig": p_over, "mu": r["mu"], "supremacy": r["supremacy"]}
        else:
            r = lambdas_from_1x2_fit(p_home, p_draw, p_away, model, rho, max_goals)
            method = "from-probs(1x2-fit)"
            extra = {"fit_sse": r.get("fit_sse"), "supremacy": r["supremacy"]}
        return r["lam_home"], r["lam_away"], method, extra

    raise SystemExit(
        "未提供足够输入。请给以下之一：\n"
        "  --home-lambda/--away-lambda\n"
        "  --home-elo/--away-elo\n"
        "  --total-line/--over-odds(+--under-odds) 与 --home-ml/--away-ml(+--draw-ml)\n"
        "  --p-home/--p-away(+--p-draw)（可选叠加 --total-line/--over-odds）\n"
        "或运行 --demo 自检。"
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="足球比分/进球数概率模型（泊松+Dixon-Coles+双变量泊松，纯标准库）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--home", default="HOME", help="主队名（仅用于展示）")
    p.add_argument("--away", default="AWAY", help="客队名（仅用于展示）")

    g_l = p.add_argument_group("λ 直接输入")
    g_l.add_argument("--home-lambda", type=float, help="主队预期进球 λ")
    g_l.add_argument("--away-lambda", type=float, help="客队预期进球 λ")

    g_e = p.add_argument_group("λ 由 Elo 反推")
    g_e.add_argument("--home-elo", type=float, help="主队 Elo")
    g_e.add_argument("--away-elo", type=float, help="客队 Elo")
    g_e.add_argument("--home-adv", type=float, default=DEFAULT_HOME_ADV_ELO,
                     help=f"主场 Elo 加成（默认 {DEFAULT_HOME_ADV_ELO}=中立；真实主场可 +60~+100）")
    g_e.add_argument("--total-goals", type=float, default=DEFAULT_TOTAL_GOALS,
                     help="Elo 路径的总进球参数 μ（必须显式提供训练窗口拟合值）")

    g_m = p.add_argument_group("λ 由市场赔率反推")
    g_m.add_argument("--total-line", type=float, help="大小球盘口线，如 2.5")
    g_m.add_argument("--over-odds", type=float, help="大球赔率")
    g_m.add_argument("--under-odds", type=float, help="小球赔率（给了才去抽水）")
    g_m.add_argument("--home-ml", type=float, help="主胜赔率（moneyline）")
    g_m.add_argument("--away-ml", type=float, help="客胜赔率")
    g_m.add_argument("--draw-ml", type=float, help="平局赔率")
    g_m.add_argument("--odds-format", choices=["american", "decimal"], default="american",
                     help="赔率格式（默认 american）")

    g_p = p.add_argument_group("λ 由胜平负概率反推（如 steodose 模型）")
    g_p.add_argument("--p-home", type=float, help="主胜概率")
    g_p.add_argument("--p-draw", type=float, help="平局概率")
    g_p.add_argument("--p-away", type=float, help="客胜概率")

    g_model = p.add_argument_group("模型与输出")
    g_model.add_argument("--model", choices=["independent", "dixon-coles", "bivariate"],
                         default="independent", help="比分矩阵模型（默认 independent）")
    g_model.add_argument("--rho", type=float, default=DEFAULT_DC_RHO,
                         help=f"Dixon-Coles 低比分相关系数（默认 {DEFAULT_DC_RHO}，<0 抬高 0:0/1:1）")
    g_model.add_argument("--lambda3", type=float, default=0.0, help="双变量泊松公共协方差项（>=0）")
    g_model.add_argument("--max-goals", type=int, default=DEFAULT_MAX_GOALS, help="矩阵每边最大进球数")
    g_model.add_argument("--bets", help="要算的比分，逗号分隔，如 1:1,1:2")
    g_model.add_argument("--totals", help="要算的精确总进球，逗号分隔，如 2,3,4,5")
    g_model.add_argument("--ou-lines", help="要算的大小球线，逗号分隔，如 1.5,2.5,3.5")
    g_model.add_argument("--json", action="store_true", help="输出 JSON（默认人类可读文本）")
    p.add_argument("--demo", action="store_true", help="运行自检（数学性质 + 反推 round-trip）")
    return p


# ==========================================================================
# 8. 自检
# ==========================================================================
def run_demo() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        status = "PASS" if ok else "FAIL"
        print(f"  [{status}] {name}" + (f"  ({detail})" if detail else ""))
        if not ok:
            failures.append(name)

    print("== football_models 自检 ==")

    # (1) 泊松 pmf 已知值：Poisson(2) 在 k=1 = 2 e^-2 ≈ 0.270671
    check("poisson_pmf(1, 2.0)≈0.270671", abs(poisson_pmf(1, 2.0) - 0.27067) < 1e-4,
          f"{poisson_pmf(1, 2.0):.6f}")

    # (2) 矩阵归一
    m = score_matrix(1.6, 1.1, 12, "independent")
    tot = sum(sum(r) for r in m)
    check("independent 矩阵和=1", abs(tot - 1.0) < 1e-9, f"sum={tot:.10f}")

    # (3) 对称性：λ 相等 → 主胜=客胜，平局对称
    r = one_x_two(score_matrix(1.3, 1.3, 12, "independent"))
    check("对称 λ → 主胜=客胜", abs(r["home"] - r["away"]) < 1e-9, f"Δ={r['home']-r['away']:.2e}")
    check("1X2 和=1", abs(r["home"] + r["draw"] + r["away"] - 1.0) < 1e-9)

    # (4) Dixon-Coles：ρ<0 抬高 0:0/1:1、压低 1:0/0:1，且仍归一
    mi = score_matrix(1.4, 1.2, 12, "independent")
    md = score_matrix(1.4, 1.2, 12, "dixon-coles", rho=-0.1)
    check("DC 矩阵和=1", abs(sum(sum(x) for x in md) - 1.0) < 1e-9)
    check("DC(ρ<0) 抬高 0:0", md[0][0] > mi[0][0], f"{mi[0][0]:.4f}→{md[0][0]:.4f}")
    check("DC(ρ<0) 抬高 1:1", md[1][1] > mi[1][1], f"{mi[1][1]:.4f}→{md[1][1]:.4f}")
    check("DC(ρ<0) 压低 1:0", md[1][0] < mi[1][0], f"{mi[1][0]:.4f}→{md[1][0]:.4f}")
    check("DC 提高平局总概率", one_x_two(md)["draw"] > one_x_two(mi)["draw"])

    # (5) 双变量泊松：λ3=0 应≈独立；λ3>0 应产生正协方差（draw 上升）
    mb0 = score_matrix(1.5, 1.2, 12, "bivariate", lambda3=0.0)
    check("bivariate(λ3=0)≈independent", abs(mb0[1][1] - mi_cell(1.5, 1.2)) < 1e-6,
          f"{mb0[1][1]:.6f}")
    mb = score_matrix(1.5, 1.2, 12, "bivariate", lambda3=0.4)
    cov0 = _covariance(score_matrix(1.5, 1.2, 12, "independent"))
    covb = _covariance(mb)
    check("bivariate(λ3>0) 产生正协方差", covb > cov0 + 1e-3, f"{cov0:.3f}→{covb:.3f}")

    # (6) 总进球分布与 1X2、BTTS 自洽（和=1）
    tg = total_goals_distribution(mi)
    check("总进球分布和=1", abs(sum(tg.values()) - 1.0) < 1e-9)
    bt = btts(mi)
    check("BTTS 和=1", abs(bt["yes"] + bt["no"] - 1.0) < 1e-9)

    # (7) 赔率工具
    check("american +150→0.4", abs(american_to_prob(150) - 0.4) < 1e-9)
    check("american -200→0.6667", abs(american_to_prob(-200) - (2/3)) < 1e-9)
    check("decimal 2.5→0.4", abs(decimal_to_prob(2.5) - 0.4) < 1e-9)

    # (8) 反推 round-trip：构造 λ → 算市场量 → 反推 → 复原
    lh0, la0 = 1.7, 0.95
    mu0, s0 = lh0 + la0, lh0 - la0
    p_over = poisson_sf_ge(3, mu0)             # P(T>=3)，line=2.5
    rr = one_x_two(score_matrix(lh0, la0, 12, "independent"))
    p_home_share = rr["home"] / (rr["home"] + rr["away"])
    mu_hat = mu_from_over(2.5, p_over)
    s_hat = supremacy_from_ratio(mu_hat, p_home_share)
    check("反推 μ round-trip", abs(mu_hat - mu0) < 2e-3, f"{mu0:.3f}→{mu_hat:.3f}")
    check("反推 s round-trip", abs(s_hat - s0) < 5e-3, f"{s0:.3f}→{s_hat:.3f}")

    # (9) Elo：相等 Elo + 0 加成 → 主胜占比=0.5 → s≈0
    re = lambdas_from_elo(1800, 1800, 0.0, 2.6)
    check("Elo 相等 → s≈0", abs(re["supremacy"]) < 5e-3, f"s={re['supremacy']:.4f}")

    # (10) 1X2 拟合：构造 λ→1X2→拟合复原
    fit = lambdas_from_1x2_fit(rr["home"], rr["draw"], rr["away"])
    check("1X2 拟合复原 λ_home", abs(fit["lam_home"] - lh0) < 0.05, f"{lh0:.2f}→{fit['lam_home']:.3f}")
    check("1X2 拟合复原 λ_away", abs(fit["lam_away"] - la0) < 0.05, f"{la0:.2f}→{fit['lam_away']:.3f}")

    print()
    if failures:
        print(f"自检失败 {len(failures)} 项：{failures}")
        return 1
    print("全部自检通过 ✓")
    return 0


def mi_cell(lh: float, la: float) -> float:
    return poisson_pmf(1, lh) * poisson_pmf(1, la)


def _covariance(matrix: list[list[float]]) -> float:
    ex = ey = exy = 0.0
    for i, row in enumerate(matrix):
        for j, v in enumerate(row):
            ex += i * v
            ey += j * v
            exy += i * j * v
    return exy - ex * ey


# ==========================================================================
# 9. main
# ==========================================================================
def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.demo:
        return run_demo()

    lam_home, lam_away, method, extra = resolve_lambdas(args)
    if lam_home <= 0 or lam_away <= 0:
        raise SystemExit(f"反推得到非正 λ（λ_home={lam_home:.4f}, λ_away={lam_away:.4f}），请检查输入。")

    bets = _parse_bets(args.bets) if args.bets else None
    totals = _parse_ints(args.totals) if args.totals else None
    ou_lines = _parse_floats(args.ou_lines) if args.ou_lines else [1.5, 2.5, 3.5]

    report = build_report(
        lam_home, lam_away, home=args.home, away=args.away,
        model=args.model, rho=args.rho, lambda3=args.lambda3, max_goals=args.max_goals,
        bets=bets, totals=totals, ou_lines=ou_lines, method=method, extra=extra,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
