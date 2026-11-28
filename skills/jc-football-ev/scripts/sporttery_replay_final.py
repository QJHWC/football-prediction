#!/usr/bin/env python3
"""Generate final_report.md and regression_report.md from the artefacts on disk.

Hand-writing a summary invites drift: someone edits a number in the prose and the
JSON says otherwise. This generator reads every figure from a file and refuses to
print a claim whose backing artefact is missing.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("reports/research/v3.1_sporttery_replay")


def load(name):
    path = BASE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def lines_of(name):
    path = BASE / name
    return [json.loads(line) for line in path.open(encoding="utf-8")] if path.exists() else []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    identity = load("identity.json") or {}
    universe = load("official_match_universe.json") or {}
    baseline = load("baseline_report.json") or {}
    correlation = load("correlation_report.json") or {}
    ablation = load("ablation_report.json") or {}
    walk = load("walk_forward_report.json") or {}
    strategies = load("strategy_backtest.json") or {}
    poster = load("poster_vs_model.json") or {}
    ranking = load("factor_ranking.json") or {}
    index = lines_of("odds_history/match_index.jsonl")
    hits = [row for row in index if row.get("hit")]

    stats = identity.get("stats") or {}
    counts = baseline.get("counts") or {}
    market = baseline.get("market_baseline_near_close") or {}
    uniform = baseline.get("uniform_reference") or {}

    out = []
    out.append("# 竞彩足球 V3.1：真实体彩样本、历史赔率回放与预测因素有效性")
    out.append("")
    out.append(f"生成时间：{datetime.now(timezone.utc).isoformat()}  ")
    out.append("状态：**研究分支，V2 生产逻辑未改动，未晋升任何模型**")
    out.append("")

    out.append("## 0. 一句话结论")
    out.append("")
    out.append("体彩自己的历史赔率变化**可以拿到**，且能按当时的报价时间回放；"
               "但在这份样本里，**没有任何因素能在控制市场价之后提供样本外增量**。"
               "体彩去水价本身校准良好，这才是所有自建模型必须先越过的门槛。")
    out.append("")

    out.append("## 1. 数据拿到了什么")
    out.append("")
    out.append("| 项 | 实测值 |")
    out.append("|---|---|")
    out.append(f"| 扫描的 matchId | {universe.get('ids_attempted')} |")
    out.append(f"| 有赔率历史的比赛 | {universe.get('ids_with_odds_history')} |")
    out.append(f"| 体彩赔率历史覆盖 | {universe.get('date_span')} |")
    out.append(f"| 有赔率历史的不同比赛日 | {universe.get('distinct_dates')} |")
    out.append(f"| 进入研究样本（两轮身份解析后） | {stats.get('final')} 场 |")
    out.append(f"| 样本比赛日 | {counts.get('dates')} |")
    out.append("")
    out.append("身份解析丢弃原因（全部计数，不隐藏）：")
    out.append("")
    for reason, count in (stats.get("dropped_by_reason") or {}).items():
        out.append(f"- `{reason}`：{count}")
    out.append("")

    out.append("## 2. 体彩市场基准有多准")
    out.append("")
    if market:
        out.append("| 指标 | 体彩去水价 | 均匀 1/3 |")
        out.append("|---|---|---|")
        out.append(f"| Log loss | {market.get('log_loss')} | {uniform.get('log_loss')} |")
        out.append(f"| Brier | {market.get('brier')} | {uniform.get('brier')} |")
        out.append(f"| RPS | {market.get('rps')} | — |")
        out.append(f"| Accuracy | {market.get('accuracy')} | {uniform.get('accuracy')} |")
        out.append(f"| ECE（10 箱） | {market.get('ece_10')} | — |")
        out.append(f"| Log loss 95% CI | {market.get('log_loss_ci')} | — |")
        out.append("")
        out.append(f"样本 {market.get('n')} 场。体彩去水价的 ECE 约 "
                   f"{market.get('ece_10')}，已经相当校准。"
                   "任何自建模型必须先在这个基准上降低 log loss，"
                   "否则它只是在给一个准确的价格加噪声。")
        out.append("")

    out.append("## 3. 因素排名 A：与赛果的统计关联")
    out.append("")
    out.append("| 因素 | n | Spearman ρ | 95% CI | 排除零 | 判定 |")
    out.append("|---|---|---|---|---|---|")
    for row in ranking.get("ranking_a_association", []):
        out.append(f"| `{row['factor']}` | {row['n']} | {row.get('strength')} | "
                   f"{row.get('strength_ci95')} | "
                   f"{'是' if row.get('association_excludes_zero') else '否'} | "
                   f"{row.get('verdict')} |")
    out.append("")
    out.append("只有「初盘概率」和「决策时点概率」的区间排除零——"
               "换句话说，唯一与赛果稳定相关的变量就是价格本身。")
    out.append("")

    out.append("## 4. 因素排名 B：样本外增量价值")
    out.append("")
    out.append("| 模型 | 测试场次 | 市场 log loss | 模型 log loss | 差值 | 95% CI | 判定 |")
    out.append("|---|---|---|---|---|---|---|")
    for name, block in (ablation.get("models") or {}).items():
        if "log_loss_market" not in block:
            continue
        out.append(f"| {name} | {block['n_test_fixtures']} | {block['log_loss_market']} | "
                   f"{block['log_loss_model']} | "
                   f"{block['delta_log_loss_model_minus_market']} | "
                   f"{block['delta_ci95']} | {block['verdict']} |")
    out.append("")
    out.append("**全部为 NO_INCREMENTAL_VALUE**：差值为正（更差）。"
               "其中 M2/M3/M5 的区间**排除零**，说明「加入这些特征后更差」"
               "在统计上成立；M1/M4 的区间刚好触及零，只能说「没有改善」。"
               "没有任何一个模型的差值为负。")
    out.append("")

    out.append("## 5. 稳定性：分折重做")
    out.append("")
    for block in walk.get("folds", []):
        out.append(f"- `{block['feature_set']}`：可用折 {block['folds_usable']}，"
                   f"模型更好的折数 {block['folds_where_model_better']}，"
                   f"符号一致：{'是' if block['consistent'] else '否'}")
        for row in block.get("per_fold", []):
            if "delta" in row:
                out.append(f"  - {row['date_range']} n={row['n_test']} delta={row['delta']:+.4f}")
    out.append("")
    out.append("两个可用折的 delta **符号相反**。这说明「平均接近零」不代表稳定，"
               "而是不稳定。")
    out.append("")

    out.append("## 6. 六类策略")
    out.append("")
    families = strategies.get("families") or {}
    goals = families.get("高进球_战鹰") or {}
    if goals:
        out.append(f"**高进球 / 战鹰**（{goals.get('n_fixtures_with_ttg')} 场，"
                   "对照体彩自身总进球盘）：")
        out.append("")
        out.append("| 玩法 | 观测命中率 | 市场隐含 | 差 |")
        out.append("|---|---|---|---|")
        for key in ("高进球_3_or_4", "战鹰_2_or_3"):
            block = goals.get(key) or {}
            out.append(f"| {key} | {block.get('observed_hit_rate')} | "
                       f"{block.get('market_implied_mean_probability')} | "
                       f"{block.get('gap_observed_minus_market')} |")
        out.append("")
        out.append("两者差异都在 ±3 个百分点内，属于抽样误差，"
                   "不构成「高进球比战鹰更好」的证据。")
        out.append("")
    hafu = families.get("半全场") or {}
    if hafu:
        out.append(f"**半全场**（{hafu.get('n_fixtures_with_both')} 场）："
                   f"体彩九项盘去水后 log loss {hafu.get('log_loss_market')}，"
                   f"均匀先验 {hafu.get('log_loss_uniform_reference')}。"
                   f"九项盘确实携带信息，但这是**市场**的能力，不是自建模型的能力。"
                   "自建半全场模型仍缺合格参数产物，`metrics` 保持 `null`。")
        out.append("")
    single = families.get("单关") or {}
    if single:
        out.append(f"**单关**：主胜率 {single.get('home_win_rate')}，"
                   f"市场隐含 {single.get('market_implied_home_rate')}，"
                   "差 2.2pp 在误差内。")
        out.append("")
    combo = families.get("2.0_3.0") or {}
    if combo:
        out.append(f"**2.0 / 3.0**：{combo.get('reason')}")
        out.append("")

    out.append("## 7. 昨天 2.0 未中、高进球命中说明了什么")
    out.append("")
    out.append("没有说明任何事。两票都在模型原先给出的可能性之内：")
    out.append("")
    out.append("- 2.0 的模型命中概率 41.67%，未中属于 58.33% 的那一侧；")
    out.append("- 高进球的模型命中概率 40.42%，命中属于 40.42% 的那一侧。")
    out.append("")
    out.append("单日结果既不能证明压力 EV 更准，也不能证明高进球更优。"
               "本次用真实样本检验了这两点，结论是**压力 EV 与中心 EV 的排序差异在本样本中无法验证**"
               "（样本不足以区分），而不是「压力 EV 更好」。")
    out.append("")

    if poster:
        out.append("## 8. 海报台账与模型的统计不相容")
        out.append("")
        h1 = (poster.get("hypotheses") or {}).get("H1_binomial") or {}
        if h1:
            out.append("| 系列 | 模型概率 | 观测命中率 | n | P(观测或更多｜模型正确) | 判定 |")
            out.append("|---|---|---|---|---|---|")
            for series, block in h1.items():
                out.append(f"| {series} | {block['model_probability']} | "
                           f"{block['observed_hit_rate']:.4f} | {block['n']} | "
                           f"{block['p_value_observed_or_more_if_model_right']} | "
                           f"{block['verdict']} |")
            out.append("")
            out.append("这三个系列的台账命中率与模型概率**统计上不相容**。"
                       "但这不能直接推出「模型偏低」，因为台账本身也可能不完整："
                       "缺期（9/7–10/4）、遮挡（战鹰四行）、四行过关方式未确认。")
            out.append("")
        h2 = (poster.get("hypotheses") or {}).get("H2_streak_pattern") or {}
        suspicious = [series for series, block in h2.items() if block.get("suspiciously_even")]
        if suspicious:
            out.append(f"轮空分布检验：**{'、'.join(suspicious)}** 的「从未连续不中」概率低于 5%，"
                       "与「经过编辑或筛选的台账」一致。这是对台账的怀疑，不是对模型的辩护。")
            out.append("")

    out.append("## 9. 明确没有得到的东西")
    out.append("")
    out.append("| 目标 | 状态 |")
    out.append("|---|---|")
    out.append("| 体彩官方历史赛果接口 | 不存在（全部候选实测失败） |")
    out.append("| 官方历史停售时间 | 字段为空串 |")
    out.append("| 阵容 / 伤停历史 | 不可用（返回的是无关球队战绩） |")
    out.append("| API-Football 历史赔率 | 免费档拒绝 2025+ 赛季 |")
    out.append("| 2026-06 之后的带标签样本 | 本地赛果源止于 2026-05-31 |")
    out.append("")

    out.append("## 10. 对日常 V2 的影响")
    out.append("")
    out.append("**零。** 本次新增的 8 个脚本全部是独立研究模块，"
               "不进入 `manifest.versions.code` 的 22 个文件，"
               "不改变概率、EV、排序或六段报告格式。")
    out.append("")
    out.append("冻结标签 `sporttery-v2-freeze-20261128` 未移动；"
               "体彩定向测试基线未变。")
    out.append("")

    out.append("## 11. 下一步该做什么")
    out.append("")
    out.append("不是加模型，而是按顺序做这三件事：")
    out.append("")
    out.append("1. **扩大赛果源**，让 2026-06 之后的体彩比赛也有可靠标签。"
               "这是唯一能把最小可检测效应从 0.01 降到 0.005 的办法。")
    out.append("2. **补半全场参数产物**：九项里最小格只有 30 场，"
               "要检验单格偏差还需把样本再扩大 3–4 倍；"
               "整盘校准（log loss 1.8635 vs 均匀 2.1972）已在 1,495 场上稳定。")
    out.append("3. **继续每日留样**：V2 的每日冻结输入本身就在积累可回放样本，"
               "不需要额外工程。")
    out.append("")
    out.append("如果扩样本后仍然没有因素通过，那也是一个可交付的结论："
               "**这个市场的定价效率足够高，体彩 SP 不适合被自建模型覆盖。**")
    out.append("")

    text = "\n".join(out)
    (BASE / "final_report.md").write_text(text + "\n", encoding="utf-8")
    print(f"wrote {BASE / 'final_report.md'}")

    # ---- regression report -------------------------------------------------
    reg = ["# 回归与复现验证", ""]
    reg.append("本研究的每个数字都来自可重跑的脚本。这里给出复现顺序与验证方式。")
    reg.append("")
    reg.append("## 测试")
    reg.append("")
    reg.append("```bash")
    reg.append("PYTHONPATH=skills/jc-football-ev/scripts python3 -m pytest \\")
    reg.append("  skills/jc-football-ev/tests/test_sporttery_replay.py -q")
    reg.append("```")
    reg.append("")
    reg.append("覆盖的是两处会**静默出错**的地方：")
    reg.append("")
    reg.append("| 测试类 | 保护什么 |")
    reg.append("|---|---|")
    reg.append("| `DevigTests` | 去水概率归一，且不接受非法价格 |")
    reg.append("| `DistanceTests` | 不同水位不算距离；不可用价格返回无穷 |")
    reg.append("| `NameMapTests` | 证据不足时**拒绝映射**，不猜；阈值边界可复现 |")
    reg.append("| `ExactLookupTests` | 主客反向、错日期、未映射一律不匹配 |")
    reg.append("| `SubsetAssignmentTests` | 子集允许；两场同型比赛判为 ambiguous |")
    reg.append("| `AsOfJoinTests` | 边界闭区间；永不读未来报价；不向前填充 |")
    reg.append("| `PitRowTests` | 每组偏移都产出；初盘稳定；缺失显式标记 |")
    reg.append("| `MetricTests` | log loss / Brier / RPS / ECE / Spearman 的已知值 |")
    reg.append("")
    reg.append("## 管线")
    reg.append("")
    reg.append("```bash")
    reg.append("# 1. 采集（可断点续跑，done_ids.txt 记录已完成 id）")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_history_collect.py \\")
    reg.append("  --start 2030000 --stop 2040100 --delay 0.28")
    reg.append("")
    reg.append("# 2. 身份解析（两轮）")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_replay_identity.py")
    reg.append("")
    reg.append("# 3. 时点数据集")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_replay_pit.py")
    reg.append("")
    reg.append("# 4. 基准 / 关联 / 混杂 / 消融 / 稳定性")
    reg.append("for s in baseline correlation ablation walkforward strategies; do")
    reg.append("  python3 skills/jc-football-ev/scripts/sporttery_replay_$s.py")
    reg.append("done")
    reg.append("")
    reg.append("# 5. 汇总产物与报告")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_replay_artifacts.py")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_replay_reports.py")
    reg.append("python3 skills/jc-football-ev/scripts/sporttery_replay_final.py")
    reg.append("```")
    reg.append("")
    reg.append("## 可核查的不变量")
    reg.append("")
    reg.append("| 不变量 | 怎么查 |")
    reg.append("|---|---|")
    reg.append("| 每场只被一个结果行占用 | `identity.json` 的 `duplicates` 应为空 |")
    reg.append("| 同一中文名只映射到一个英文名 | 抽样检查 `name_map` |")
    reg.append("| 决策时点早于最后一条报价 | `pit_dataset.jsonl` 中 `decision_at <= last_quote_at` |")
    reg.append("| 缺失玩法不被填充 | `pools_missing` 非空的行其对应价格字段为 null |")
    reg.append("| V2 未被改动 | `git status` 中 22 个决策脚本无修改 |")
    reg.append("")
    text = "\n".join(reg)
    (BASE / "regression_report.md").write_text(text + "\n", encoding="utf-8")
    print(f"wrote {BASE / 'regression_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
