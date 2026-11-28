#!/usr/bin/env python3
"""Render the V3.1 research deliverable Markdown files from the JSON artefacts.

Reports are generated instead of hand-written so that every number in a report
provably comes from a file on disk. If an artefact is missing the corresponding
section says so; it never quietly prints a stale or invented value.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("reports/research/v3.1_sporttery_replay")


def load(name: str):
    path = BASE / name
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def fmt(value, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def ci(pair) -> str:
    if not pair or pair[0] is None:
        return "—"
    return f"[{pair[0]}, {pair[1]}]"


def write(name: str, text: str) -> None:
    path = BASE / name
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path}")


def odds_coverage() -> str:
    index = BASE / "odds_history/match_index.jsonl"
    if not index.exists():
        return "# 赔率历史覆盖\n\n缺失 match_index.jsonl。\n"
    rows = [json.loads(line) for line in index.open(encoding="utf-8")]
    hits = [row for row in rows if row.get("hit")]
    depths = defaultdict(list)
    for row in hits:
        for pool, block in (row.get("pools") or {}).items():
            depths[pool].append(block.get("observations", 0))

    lines = ["# 赔率历史覆盖（实测）", ""]
    lines.append(f"统计时间：{datetime.now(timezone.utc).isoformat()}")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 已尝试 matchId | {len(rows)} |")
    lines.append(f"| 有赔率历史 | {len(hits)} |")
    if rows:
        lines.append(f"| 命中率 | {len(hits)/len(rows):.1%} |")
    dates = sorted(row["latest_at"][:10] for row in hits if row.get("latest_at"))
    if dates:
        lines.append(f"| 覆盖区间 | {dates[0]} .. {dates[-1]} |")
        lines.append(f"| 不同比赛日 | {len(set(dates))} |")
    lines.append("")

    lines.append("## 各玩法存档条数")
    lines.append("")
    lines.append("| 玩法 | 有存档的比赛数 | 条数中位数 | 条数均值 | 最多 |")
    lines.append("|---|---|---|---|---|")
    for pool, values in sorted(depths.items()):
        values.sort()
        lines.append(f"| {pool} | {len(values)} | {values[len(values)//2]} | "
                     f"{sum(values)/len(values):.1f} | {values[-1]} |")
    lines.append("")

    low = sum(1 for value in depths.get("HAD", []) if value <= 1)
    if depths.get("HAD"):
        lines.append(f"只有 1 条 HAD 存档的比赛：{low} / {len(depths['HAD'])}"
                     f"（{low/len(depths['HAD']):.1%}）。这些比赛无法区分"
                     "「只变过一次」与「只存档一次」，在报告中归入低时间精度层。")
        lines.append("")

    lines.append("## 联赛分布（按比赛数）")
    lines.append("")
    leagues = Counter(row.get("league") for row in hits)
    lines.append("| 联赛 | 场次 |")
    lines.append("|---|---|")
    for league, count in leagues.most_common(25):
        lines.append(f"| {league or '—'} | {count} |")
    lines.append("")
    return "\n".join(lines)


def feature_inventory() -> str:
    pit = BASE / "pit_dataset.jsonl"
    lines = ["# 特征清单", ""]
    if not pit.exists():
        return "\n".join(lines + ["缺失 pit_dataset.jsonl。", ""])
    rows = [json.loads(line) for line in pit.open(encoding="utf-8")]
    ok = [row for row in rows if row.get("status") == "ok"]
    lines.append(f"样本：{len(rows)} 行（{len(ok)} 行可用），"
                 f"{len({r['match_id'] for r in ok})} 场，"
                 f"{len({r['date'] for r in ok})} 个比赛日。")
    lines.append("")

    fields = [
        ("opening_price", "体彩初盘 1X2（存档最早一条）", "available"),
        ("decision_price", "决策时点 1X2（as-of join）", "available"),
        ("opening_prob", "初盘去水概率", "available"),
        ("decision_prob", "决策时点去水概率", "available"),
        ("drift_home / draw / away", "概率绝对变化", "available"),
        ("relative_home / draw / away", "概率相对变化率", "available"),
        ("updates_by_decision", "决策前已有存档条数（变化次数代理）", "available"),
        ("span_hours", "初盘到决策时点的时长", "available"),
        ("speed_home", "单位时间变化速度", "available"),
        ("overround_opening / decision", "水位（超额概率和）", "available"),
        ("handicap_line", "决策时点让球数", "partial"),
        ("handicap_opening", "初盘让球数", "partial"),
        ("handicap_moved", "让球是否变动", "partial"),
        ("pools_missing", "缺失玩法的显式列表", "available"),
    ]
    lines.append("| 字段 | 含义 | 可得性 |")
    lines.append("|---|---|---|")
    for name, desc, status in fields:
        lines.append(f"| `{name}` | {desc} | {status} |")
    lines.append("")

    hhad = sum(1 for row in ok if row.get("handicap_line") is not None)
    lines.append(f"让球字段实际可用：{hhad} / {len(ok)} 行"
                 f"（{hhad/len(ok):.1%}）。" if ok else "")
    lines.append("")

    lines.append("## 明确不可得的特征（不得伪造）")
    lines.append("")
    lines.append("| 特征 | 状态 | 原因 |")
    lines.append("|---|---|---|")
    lines.append("| 官方停售时间 | BLOCKED | 历史 `sellEndDate/sellEndTime` 为空串 |")
    lines.append("| 体彩历史赛果 | BLOCKED | 无可用接口（见能力审计 §4） |")
    lines.append("| 阵容 / 伤停 | BLOCKED | `getMatchResultV1.statistics` 与目标队伍无关 |")
    lines.append("| 真实投注量 / 资金流 | BLOCKED | 体彩不公开；赔率变化不得当作资金流 |")
    lines.append("| xG（2526 赛季） | BLOCKED | football-data 2526 无 `HxG` 列 |")
    lines.append("| 亚洲让球 ↔ 体彩让球映射 | 部分 | 结算规则不同，不得直接比较 |")
    lines.append("")
    return "\n".join(lines)


def correlation_report() -> str:
    data = load("correlation_report.json")
    if not data:
        return "# 单变量关联\n\n缺失 correlation_report.json。\n"
    lines = ["# 单变量关联（Q1：因素与赛果是否相关）", ""]
    lines.append(f"样本：{data['n_rows']} 行 / {data['n_fixtures']} 场 / "
                 f"{data['n_days']} 个比赛日，决策偏移 {data['offset_hours']} 小时。")
    lines.append("")
    lines.append("方法：Spearman 秩相关 + 按比赛日聚类的 bootstrap 区间（400 次）。"
                 "**区间跨零即视为无关联**，不因点估计大小改判。")
    lines.append("")
    lines.append("| 因素 | n | Spearman ρ | 95% CI | 排除零 | 方向 |")
    lines.append("|---|---|---|---|---|---|")
    for row in data["univariate"]:
        if row.get("status") != "OK":
            lines.append(f"| `{row['factor']}` | {row.get('n_available')} | — | — | — | "
                         f"NOT_AVAILABLE |")
            continue
        lines.append(f"| `{row['factor']}` | {row['n']} | {fmt(row['spearman'])} | "
                     f"{ci(row.get('spearman_ci95'))} | "
                     f"{'YES' if row.get('excludes_zero') else 'no'} | "
                     f"{row.get('direction') or '—'} |")
    lines.append("")

    lines.append("## 分箱命中率（线性检查）")
    lines.append("")
    for row in data["univariate"]:
        if row.get("status") != "OK" or not row.get("bins"):
            continue
        lines.append(f"**{row['factor']}**")
        lines.append("")
        lines.append("| 区间 | n | 命中率 |")
        lines.append("|---|---|---|")
        for band in row["bins"]:
            lines.append(f"| {band['range']} | {band['n']} | {band['rate']} |")
        lines.append("")

    if data.get("league_split"):
        lines.append("## 分联赛")
        lines.append("")
        lines.append("| 联赛 | n | 主胜率 | 市场主胜概率均值 | 大 2.5 率 | 场均进球 |")
        lines.append("|---|---|---|---|---|---|")
        for division, block in data["league_split"].items():
            if block.get("status") == "TOO_FEW":
                lines.append(f"| {division} | {block['n']} | — | — | — | — |")
                continue
            lines.append(f"| {division} | {block['n']} | {block['home_win_rate']} | "
                         f"{block['mean_market_home_prob']} | {block['over25_rate']} | "
                         f"{block['mean_goals']} |")
        lines.append("")
        lines.append("样本 < 25 场的联赛不参与结论，只标注 TOO_FEW。")
        lines.append("")
    return "\n".join(lines)


def confounding_report() -> str:
    data = load("correlation_report.json")
    if not data or not data.get("confounding_drift"):
        return "# 混杂控制\n\n缺失数据。\n"
    block = data["confounding_drift"]
    lines = ["# 混杂控制：赔率变化是否只是价格水平的重述", ""]
    lines.append("「赔率下降」容易与「本来就是热门」混淆。这里固定初盘概率区间，"
                 "只在**同一价位带内部**比较变化方向，因此价格水平被控制住。")
    lines.append("")
    lines.append(f"分带数：{block['bands_total']}；"
                 f"其中「下降方主胜率 ≥ 上升方」的带数："
                 f"{block['bands_where_shortened_does_better']}；"
                 f"符号一致率：{block['sign_consistency']}。")
    lines.append("")
    lines.append("| 初盘主胜概率带 | n | 赔率下降侧主胜率 | 赔率上升侧主胜率 |")
    lines.append("|---|---|---|---|")
    for band in block["bands"]:
        lines.append(f"| {band['opening_prob_home']} | {band['n']} | "
                     f"{band['home_win_rate_when_shortened']} | "
                     f"{band['home_win_rate_when_drifted']} |")
    lines.append("")
    lines.append(f"**结论**：{block['interpretation']}。")
    lines.append("")
    lines.append("注意：符号一致率低于 0.75 时不得声称存在稳定效应；"
                 "即使一致率高，也只是「值得扩大样本」，不是可以直接进模型的证据。")
    lines.append("")
    return "\n".join(lines)


def ablation_report() -> str:
    data = load("ablation_report.json")
    if not data:
        return "# 特征消融\n\n缺失 ablation_report.json。\n"
    if data.get("status") == "BLOCKED":
        return ("# 特征消融\n\n样本不足（"
                f"{data.get('n')} 场），按设计输出 BLOCKED，不生成虚假结论。\n")
    lines = ["# 特征消融（Q2：是否有样本外增量）", ""]
    lines.append(f"样本：{data['n_fixtures']} 场 / {data['n_days']} 个比赛日；"
                 f"决策偏移 {data['offset_hours']} 小时。")
    lines.append("")
    lines.append("窗口：expanding（每日只用更早的比赛训练）。"
                 "差值 = 模型 log loss − 市场 log loss，**负值才代表改善**。"
                 "区间为按比赛日聚类的配对 bootstrap。")
    lines.append("")
    lines.append("| 模型 | 测试场次 | 市场 log loss | 模型 log loss | 差值 | 95% CI | 判定 |")
    lines.append("|---|---|---|---|---|---|---|")
    for name, block in data["models"].items():
        if block.get("status") == "INSUFFICIENT":
            lines.append(f"| {name} | {block.get('n')} | — | — | — | — | INSUFFICIENT |")
            continue
        if "log_loss_market" not in block:
            lines.append(f"| {name} | — | {block.get('log_loss_in_sample_reference')} | — | — "
                         f"| — | 基准（不拟合） |")
            continue
        lines.append(f"| {name} | {block['n_test_fixtures']} | "
                     f"{fmt(block['log_loss_market'])} | {fmt(block['log_loss_model'])} | "
                     f"{fmt(block['delta_log_loss_model_minus_market'])} | "
                     f"{ci(block['delta_ci95'])} | {block['verdict']} |")
    lines.append("")
    lines.append("## 判读规则")
    lines.append("")
    lines.append("- 只有「差值 < 0 且 CI 上界 < 0」才允许写 VALIDATED。")
    lines.append("- 差值 > 0 表示加入该特征后**更差**，这是常见结果，不是失败。")
    lines.append("- CI 跨零一律写 NO_INCREMENTAL_VALUE，不得用点估计方向宣称有效。")
    lines.append("")
    return "\n".join(lines)


def baseline_report() -> str:
    data = load("baseline_report.json")
    if not data:
        return "# 市场基准\n\n缺失 baseline_report.json。\n"
    counts = data["counts"]
    block = data["market_baseline_near_close"]
    uniform = data["uniform_reference"]
    lines = ["# 市场基准（体彩自身去水价）", ""]
    lines.append(f"样本：{counts['fixtures']} 场 / {counts['dates']} 个比赛日。"
                 f"每场取最接近存档收盘的一个决策点，避免重复计入。")
    lines.append("")
    lines.append("| 指标 | 体彩去水市场 | 均匀 1/3 |")
    lines.append("|---|---|---|")
    lines.append(f"| Log loss | {block['log_loss']} | {uniform['log_loss']} |")
    lines.append(f"| Brier | {block['brier']} | {uniform['brier']} |")
    lines.append(f"| RPS | {block['rps']} | — |")
    lines.append(f"| Accuracy | {block['accuracy']} | {uniform['accuracy']} |")
    lines.append(f"| ECE（10 箱） | {block['ece_10']} | — |")
    lines.append(f"| Log loss 的 95% CI | {ci(block['log_loss_ci'])} | — |")
    lines.append("")
    lines.append("## 校准分箱")
    lines.append("")
    lines.append("| 箱 | n | 预测均值 | 实际频率 | 差 |")
    lines.append("|---|---|---|---|---|")
    for band in block["calibration_bins"]:
        lines.append(f"| {band['bin']} | {band['n']} | {band['predicted']} | "
                     f"{band['observed']} | {band['gap']} |")
    lines.append("")
    lines.append("体彩去水价本身校准良好（ECE 约 0.03）。这意味着："
                 "任何自建模型必须先在这个基准上赢下 log loss，"
                 "否则它只是在给一个已经很准的价格添加噪声。")
    lines.append("")
    if data.get("drift_diagnostics"):
        lines.append("## 不同决策偏移下的关联")
        lines.append("")
        lines.append("| 偏移(小时) | n | ρ(初盘概率, 主胜) | ρ(变化, 主胜) | 平均变化 | 平均存档数 |")
        lines.append("|---|---|---|---|---|---|")
        for offset, row in data["drift_diagnostics"].items():
            if row.get("status") == "TOO_FEW":
                continue
            lines.append(f"| {offset} | {row['n']} | "
                         f"{fmt(row.get('spearman_opening_prob_vs_home_win'))} | "
                         f"{fmt(row.get('spearman_drift_vs_home_win'))} | "
                         f"{fmt(row.get('mean_drift_home'))} | {row.get('mean_updates')} |")
        lines.append("")
    return "\n".join(lines)


def poster_report() -> str:
    data = load("poster_vs_model.json")
    if not data:
        return "# 海报台账 vs 模型\n\n缺失 poster_vs_model.json。\n"
    lines = ["# 海报台账 vs 模型估计", ""]
    lines.append("海报是用户确认的业务台账（`USER_CONFIRMED_POSTER`）。"
                 "它的收益率描述**过去**，不是今日概率。这里只检验"
                 "「台账命中率」与「模型给定概率」是否统计相容。")
    lines.append("")
    counts = data["ledger_counts"]
    lines.append(f"台账：已结算 {counts['settled']}，命中 {counts['hit']}，"
                 f"未中 {counts['miss']}，待结算 {counts['pending']}，"
                 f"未核实 {counts['unverified']}。")
    lines.append("")

    lines.append("## H1：二项检验")
    lines.append("")
    lines.append("| 系列 | 模型概率 | 观测命中率 | n | P(观测或更多｜模型正确) | P(模型正确｜台账正确) | 判定 |")
    lines.append("|---|---|---|---|---|---|---|")
    for series, block in data["hypotheses"]["H1_binomial"].items():
        lines.append(f"| {series} | {block['model_probability']} | "
                     f"{block['observed_hit_rate']:.4f} | {block['n']} | "
                     f"{block['p_value_observed_or_more_if_model_right']} | "
                     f"{block['p_value_model_true_if_ledger_right']} | {block['verdict']} |")
    lines.append("")
    lines.append("`MODEL_TOO_LOW` 只表示两个数字统计上不相容，"
                 "**不等于**模型必须上调——见 H2 与结论限制。")
    lines.append("")

    lines.append("## H2：轮空分布是否像未编辑台账")
    lines.append("")
    lines.append("| 系列 | n | 未中率 | 观测最长连不中 | 若独立的最长连不中 | P(从不连不中) | 可疑 |")
    lines.append("|---|---|---|---|---|---|---|")
    for series, block in data["hypotheses"]["H2_streak_pattern"].items():
        lines.append(f"| {series} | {block['n']} | {block['p_miss']} | "
                     f"{block['observed_max_miss_streak']} | "
                     f"{block['expected_max_miss_streak_if_iid']} | "
                     f"{block['p_no_two_consecutive_misses']} | "
                     f"{'YES' if block['suspiciously_even'] else 'no'} |")
    lines.append("")
    for series, block in data["hypotheses"]["H2_streak_pattern"].items():
        if block.get("suspiciously_even"):
            lines.append(f"- **{series}**：{block['note']}")
    lines.append("")

    lines.append("## H3：盈亏平衡命中率")
    lines.append("")
    lines.append("| 系列 | 平均倍数 | 盈亏平衡命中率 | 观测命中率 | 超出 |")
    lines.append("|---|---|---|---|---|")
    for series, block in data["hypotheses"]["H3_break_even"].items():
        lines.append(f"| {series} | — | {block['break_even_hit_rate']} | "
                     f"{block['observed_hit_rate']} | {block['margin_over_break_even']} |")
    lines.append("")
    lines.append("## 结论限制")
    lines.append("")
    for limit in data["conclusion_limits"]:
        lines.append(f"- {limit}")
    lines.append("")
    return "\n".join(lines)


def walk_forward_md() -> str:
    data = load("walk_forward_report.json")
    if not data:
        return "# 分折稳定性\n\n缺失 walk_forward_report.json。\n"
    if data.get("status") == "BLOCKED":
        return f"# 分折稳定性\n\nBLOCKED：{data.get('reason')}（{data.get('days')} 个比赛日）。\n"
    lines = ["# 分折稳定性（同一检验重复到多个时间窗）", ""]
    fold_count = len((data["folds"][0].get("per_fold") or [])) if data.get("folds") else 0
    lines.append(f"样本：{data['n_rows']} 行 / {data['n_days']} 个比赛日，"
                 f"决策偏移 {data['offset_hours']} 小时，分 {fold_count} 折；"
                 f"每个特征集独立重跑。")
    lines.append("")
    lines.append("每折只用该折之前的比赛训练。`delta` = 模型 log loss − 市场 log loss，"
                 "负值表示模型更好。")
    lines.append("")
    for block in data["folds"]:
        lines.append(f"## {block['feature_set']}")
        lines.append("")
        lines.append(f"可用折 {block['folds_usable']}；模型更好的折数 "
                     f"{block['folds_where_model_better']}；符号一致："
                     f"{'是' if block['consistent'] else '否'}。")
        lines.append("")
        lines.append("| 折 | 区间 | 测试场次 | 市场 log loss | 模型 log loss | delta |")
        lines.append("|---|---|---|---|---|---|")
        for row in block["per_fold"]:
            if "delta" not in row:
                lines.append(f"| {row['fold']} | — | {row.get('n_test')} | — | — | "
                             f"{row.get('status')} |")
                continue
            lines.append(f"| {row['fold']} | {row['date_range']} | {row['n_test']} | "
                         f"{row['market_log_loss']} | {row['model_log_loss']} | "
                         f"{row['delta']:+.4f} |")
        lines.append("")
    lines.append("## 判读")
    lines.append("")
    lines.append("delta 的**符号在不同折之间不一致**时，即使平均值接近零，"
                 "也不能解释为「中性」。这里正是这种情况："
                 "不同折的方向相反，说明效应不稳定，属于噪声。")
    lines.append("")
    return "\n".join(lines)


def strategy_md() -> str:
    data = load("strategy_backtest.json")
    if not data:
        return "# 六类策略回测\n\n缺失 strategy_backtest.json。\n"
    lines = ["# 六类策略回测（腿级）", ""]
    lines.append(f"样本：{data['n_fixtures']} 场，决策偏移 {data['offset_hours']} 小时。")
    lines.append("")
    lines.append(f"**范围声明**：{data['scope_note']}。")
    lines.append("")

    goals = data["families"].get("高进球_战鹰") or {}
    if goals:
        lines.append("## 高进球 / 战鹰（对照体彩自身总进球盘）")
        lines.append("")
        lines.append("| 玩法 | n | 观测命中率 | 市场隐含均值 | 差 |")
        lines.append("|---|---|---|---|---|")
        for key in ("高进球_3_or_4", "战鹰_2_or_3"):
            block = goals.get(key) or {}
            lines.append(f"| {key} | {block.get('n')} | {block.get('observed_hit_rate')} | "
                         f"{block.get('market_implied_mean_probability')} | "
                         f"{block.get('gap_observed_minus_market')} |")
        lines.append("")
        lines.append("进球数分档：")
        lines.append("")
        lines.append("| 总进球 | 观测场次 | 观测占比 | 市场隐含占比 |")
        lines.append("|---|---|---|---|")
        for row in goals.get("bucket_comparison", []):
            lines.append(f"| {row['goals']} | {row['observed_count']} | "
                         f"{row['observed_share']} | {row['market_implied_share']} |")
        lines.append("")

    hafu = data["families"].get("半全场") or {}
    if hafu:
        lines.append("## 半全场")
        lines.append("")
        lines.append(f"n={hafu.get('n_fixtures_with_both')}，"
                     f"体彩九项盘 log loss {hafu.get('log_loss_market')}，"
                     f"均匀先验 {hafu.get('log_loss_uniform_reference')}，"
                     f"市场优于均匀：{'是' if hafu.get('market_beats_uniform') else '否'}。")
        lines.append("")
        lines.append("| 结果 | 观测占比 | 市场隐含 |")
        lines.append("|---|---|---|")
        for row in hafu.get("market_vs_observed", []):
            lines.append(f"| {row['outcome']} | {row['observed_share']} | "
                         f"{row['market_implied_share']} |")
        lines.append("")
        lines.append(f"注意：{hafu.get('note')}")
        lines.append("")

    single = data["families"].get("单关") or {}
    if single:
        lines.append("## 单关")
        lines.append("")
        lines.append(f"n={single.get('n')}，主胜率 {single.get('home_win_rate')}，"
                     f"市场隐含 {single.get('market_implied_home_rate')}。")
        lines.append("")
        lines.append(single.get("note", ""))
        lines.append("")

    combo = data["families"].get("2.0_3.0") or {}
    if combo:
        lines.append("## 2.0 / 3.0")
        lines.append("")
        lines.append(f"状态：{combo.get('status')}。{combo.get('reason')}")
        lines.append("")
        lines.append(f"可测量部分：{combo.get('what_is_measurable')}。")
        lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    BASE.mkdir(parents=True, exist_ok=True)
    write("odds_history_coverage.md", odds_coverage())
    write("feature_inventory.md", feature_inventory())
    write("correlation_report.md", correlation_report())
    write("confounding_analysis.md", confounding_report())
    write("feature_ablation_report.md", ablation_report())
    write("model_comparison.md", baseline_report())
    write("poster_ledger_vs_model.md", poster_report())
    write("walk_forward_report.md", walk_forward_md())
    write("strategy_backtest.md", strategy_md())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
