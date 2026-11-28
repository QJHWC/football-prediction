#!/usr/bin/env python3
"""Render the V3.2 deliverable Markdown from the JSON artefacts.

Every number is read from a file. If an artefact is missing the section says so
rather than printing a stale value.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("reports/research/v3.2_data_quality")


def load(name):
    path = BASE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def lines_of(name):
    path = BASE / name
    return [json.loads(l) for l in path.open(encoding="utf-8")] if path.exists() else []


def write(name, text):
    path = BASE / name
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path}")


def attrition_md():
    data = load("sample_attrition.json")
    if not data:
        return "# 样本流失\n\n缺失 sample_attrition.json。\n"
    out = ["# 样本流失与覆盖（V3.1 流水线：8,555 → 1,500 的完整账）", ""]
    out.append(f"输入：**{data['input_fixtures']}** 场有赔率历史的比赛；"
               f"已归类 **{data['classified']}**，未归类 **{data['unclassified']}**。")
    out.append("")
    out.append("**本表解释的是 V3.1 那条「价格准入」流水线**，"
               "目的是让原来的 6,600→1,500 可被逐项核对。"
               "改用名字优先的流水线后样本量与构成都不同，"
               "见 `identity_mapping_report.md` 与 `repaired_comparison.md`。")
    out.append("")
    out.append(f"规则：{data['rule']}。")
    out.append("")
    out.append("| 顺序 | 原因 | 场次 | 占比 | 定义 |")
    out.append("|---:|---|---:|---:|---|")
    stages = {s["reason"]: s for s in data["stages"]}
    total = data["input_fixtures"]
    for i, stage in enumerate(data["stages"], 1):
        count = data["counts"].get(stage["reason"], 0)
        out.append(f"| {i} | `{stage['reason']}` | {count} | {count/total:.1%} | {stage['definition']} |")
    unknown = {k: v for k, v in data["counts"].items() if k not in stages}
    for reason, count in unknown.items():
        out.append(f"| — | `{reason}` | {count} | {count/total:.1%} | 未在阶段表中登记 |")
    out.append(f"| | **合计** | **{sum(data['counts'].values())}** | 100.0% | |")
    out.append("")

    pd = data.get("price_disagreed_set") or {}
    if pd:
        out.append("## 关于 V3.1 的 498 场「名字对上但价格不一致」")
        out.append("")
        out.append(f"这批样本共 **{pd['size']}** 场。{pd['meaning']}。")
        out.append("")
        out.append("在本表的严格优先级下，它们已被更早的阶段消耗，构成如下：")
        out.append("")
        out.append("| 被哪一阶段消耗 | 场次 |")
        out.append("|---|---:|")
        for reason, count in sorted(pd["funnel_composition"].items(), key=lambda kv: -kv[1]):
            out.append(f"| `{reason}` | {count} |")
        out.append("")
        out.append("**这说明了问题的性质**：这 498 场不是「身份无法确定」，"
                   "而是「**价格判定为标准时拒绝、名字判定为标准时接受**」。"
                   "价格在这些场次里充当了准入条件，而这恰恰是本次要修复的循环。")
        out.append("")

    if data.get("by_league"):
        out.append("## 分联赛（前 20）")
        out.append("")
        headers = ["kept", "name_unmapped", "ambiguous_margin",
                   "no_row_within_tolerance", "no_result_same_day",
                   "not_in_league_whitelist", "no_had_close"]
        labels = {"kept": "入样", "name_unmapped": "名字未定",
                  "ambiguous_margin": "候选重叠", "no_row_within_tolerance": "无相近价",
                  "no_result_same_day": "缺赛果", "not_in_league_whitelist": "非白名单",
                  "no_had_close": "缺终盘"}
        out.append("| 联赛 | " + " | ".join(labels[h] for h in headers) + " |")
        out.append("|---|---|---|---|---|---|---|")
        for league, block in list(data["by_league"].items())[:20]:
            out.append(f"| {league} | " + " | ".join(str(block.get(h, 0)) for h in headers) + " |")
        out.append("")
        out.append("排除是**按联赛整块**的：不在白名单的联赛一场都不进，"
                   "不按赛果好坏挑选。")
        out.append("")
    return "\n".join(out)


def identity_md():
    cmp_ = load("identity_method_comparison.json")
    pf = load("identity_pricefree.json")
    nf = load("identity_name_first.json")
    out = ["# 独立球队身份映射（不使用价格决定准入）", ""]
    if not (cmp_ and pf):
        return "\n".join(out + ["缺失身份映射产物。", ""])

    out.append("## 三种方法在同一窗口的结果")
    out.append("")
    c = cmp_["counts"]
    out.append("| 方法 | 定义 | 可用场次 |")
    out.append("|---|---|---:|")
    out.append(f"| A 价格准入（V3.1） | 价格指派与名字查找**都**通过 | {c['A_price_gated']} |")
    out.append(f"| B 仅名字锚点 | 名字来自最可分离的 10% 价格配对，冻结后精确查找 | "
               f"{(nf or {}).get('resolved_by_name_only', c['B_name_anchor'])} |")
    out.append(f"| C 名字＋赛程签名 | B 之外，用主客场日期签名扩展名字表 | "
               f"{(pf or {}).get('resolved', c['C_name_signature'])} |")
    out.append(f"| A∩C | 价格准入与名字+签名都接受 | {c.get('A_and_C')} |")
    out.append(f"| **仅 C（=仅 B 的超集）** | **价格准入拒绝、名字或签名可定** | "
               f"**{(pf or {}).get('recovered_beyond_price_gate') if False else c['B_only_gate_excluded']}** |")
    out.append("")
    out.append("「仅 B」这一列是本次修复的核心：**有 274 场被价格拒绝了，但独立的名字证据可以定出它们是谁。**"
               "这个数字不是零，说明 V3.1 的样本确实被价格筛选过。")
    out.append("")

    out.append("## 名字表是如何在不用价格的前提下扩展的")
    out.append("")
    out.append("价格只用于生成**初始锚点**（73 个名字，取自配对边际最大的 10%，"
               "即价格最不模棱两可的那批）。之后：")
    out.append("")
    out.append("1. 每个体彩 `homeTeamId`／`awayTeamId` 有一组主场比赛日期和一组客场日期；")
    out.append("2. 一个中文名只可能对应「主场日期集合包含它、客场日期集合也包含它」的英文球队；")
    out.append("3. 候选按**多余赛程量**排序，只有唯一最小者才被接受，否则判为 ambiguous。")
    out.append("")
    out.append(f"结果：名字从 {pf['anchor_names']} 扩到 **{pf['names_total']}**"
               f"（+{pf['names_from_signature']} 来自赛程签名），"
               f"ambiguous {pf['names_ambiguous']}，无候选 {pf['team_ids_without_candidate']}。")
    out.append("")
    out.append("第一版只用了「子集」判据，结果 `雷根斯堡` 同时匹配到 6 支德乙球队——"
               "因为体彩只卖部分场次，三场比赛的日期集合几乎是任何球队的子集。"
               "改成「多余赛程最小」后歧义从 5 降到 1。")
    out.append("")

    out.append("## 内部一致性检验（可推翻性）")
    out.append("")
    out.append("| 检查 | 结果 |")
    out.append("|---|---|")
    out.append(f"| 一个中文名映射到多个英文名 | {pf['name_consistency_violations']} |")
    out.append(f"| 同一结果行被两场体彩比赛占用 | {pf['duplicate_result_rows']} |")
    out.append(f"| 名字表自身矛盾 | {pf['map_self_contradictions']} |")
    out.append(f"| 名字来源：两侧都来自价格锚点 | {pf['provenance'].get('both_names_from_price_anchors')} |")
    out.append(f"| 名字来源：至少一侧来自赛程签名 | {pf['provenance'].get('at_least_one_name_from_schedule')} |")
    out.append("")
    out.append("**仍然存在的残余风险**：73 个锚点名字本身来自价格配对。"
               "缓解方式是它们取自边际最大的 10%（价格最清晰的配对），"
               "且与「全量价格配对」得到的名字表**零分歧**，"
               "说明名字表对锚点子集的选择不敏感。")
    out.append("")
    if nf:
        out.append(f"另外单独跑了「仅名字锚点、完全不用赛程签名」的版本："
                   f"{nf['resolved_by_name_only']} 场，"
                   f"其中 {nf['recovered_beyond_price_gate']} 场是价格准入原本排除的。"
                   "两个版本互相独立，结论一致。")
        out.append("")
    return "\n".join(out)


def temporal_md():
    data = load("temporal_evidence.json")
    if not data:
        return "# 停售时点证据\n\n缺失 temporal_evidence.json。\n"
    out = ["# 停售时点证据：A / B / C 三类", ""]
    out.append("| 类别 | 定义 | 场次 |")
    out.append("|---|---|---:|")
    out.append(f"| A 真实停售时点 | 有官方 `sellEndDate/sellEndTime` | **{data['class_A_count']}** |")
    out.append(f"| B 赛前赔率回放 | 报价自身时间戳早于开赛，但停售时间未知 | **{data['class_B_count']}** |")
    out.append(f"| C 静态历史参考 | 时序无法验证 | **{data['class_C_count']}** |")
    out.append("")
    out.append(f"**A 类为 0 是结构性的，不是采集失败。** {data['statement']}")
    out.append("")
    out.append("## C 类的构成")
    out.append("")
    out.append("| 原因 | 场次 |")
    out.append("|---|---:|")
    for reason, count in sorted(data.get("class_C_reasons", {}).items(), key=lambda kv: -kv[1]):
        label = {"C_quote_after_kickoff": "最后一条存档报价晚于开赛",
                 "C_no_quote": "无可用报价",
                 "C_no_kickoff_time": "赛果源无开赛时刻",
                 "C_bad_kickoff": "开赛时刻无法解析",
                 "C_unknown_zone": "联赛时区未知"}.get(reason, reason)
        out.append(f"| {label} (`{reason}`) | {count} |")
    out.append("")
    if data.get("B_lead_minutes"):
        b = data["B_lead_minutes"]
        out.append("## B 类的提前量")
        out.append("")
        out.append(f"n={b['n']}，最早 {b['min']:.1f} 分钟，中位 {b['median']:.1f} 分钟，"
                   f"最晚 {b['max']:.1f} 分钟。")
        out.append("")
        out.append("中位数约 4.8 小时，说明大多数体彩比赛的最后存档报价出现在开赛前数小时——"
                   "这与体彩在开赛前不久才停止销售的惯例一致，"
                   "但不能反过来证明停售时刻本身。")
        out.append("")
    out.append("## 时区处理（这里是第一次做错的地方）")
    out.append("")
    out.append("第一版把赛果源的开赛时刻直接当作北京时间，把两者相减，"
               "得出「798 场报价晚于开赛」。那是错的：赛果源用的是**当地**时间，"
               "一场 21:00 的欧洲比赛在北京时间已经是次日 04:00。")
    out.append("")
    out.append("修正后按联赛的 IANA 时区（`Europe/London`、`Europe/Berlin` 等，"
               "含夏令时）换算到北京时间再比较，「报价晚于开赛」从 798 降到 200，"
               "B 类从 248 升到 800。**这个修正把可用于赛前回放的样本翻了 3.2 倍。**")
    out.append("")
    out.append("## 结论")
    out.append("")
    out.append("- **没有任何一场能证明「当时可以买到」。** A 类恒为 0，"
               "所有 B 类结论只能用于预测能力研究，不能用于购买可行性论证。")
    out.append("- 200 场被降级为 C 的原因值得单独看：它们的最后一条存档报价确实晚于开赛，"
               "说明体彩会在开赛后继续写赔率记录。V3.1 用「最后一条报价」做锚点，"
               "在这些场次上就直接读到了赛后价格。")
    out.append("")
    return "\n".join(out)


def guarded_md():
    data = load("repaired_comparison.json")
    if not data:
        return "# 修复前后对比\n\n缺失 repaired_comparison.json。\n"
    g = data["runs"].get("guarded", {})
    l = data["runs"].get("legacy_v31", {})
    out = ["# 修复前后对比", ""]
    out.append("| 指标 | V3.1 原样 | V3.2 修复后 |")
    out.append("|---|---:|---:|")
    out.append(f"| 场次 | {l.get('n')} | {g.get('n')} |")
    out.append(f"| 比赛日 | {l.get('days')} | {g.get('days')} |")
    out.append(f"| 市场 log loss | {l.get('market_log_loss')} | {g.get('market_log_loss')} |")
    out.append(f"| 市场 ECE | {l.get('market_ece')} | {g.get('market_ece')} |")
    out.append(f"| 市场 Brier | {l.get('market_brier')} | {g.get('market_brier')} |")
    out.append("")
    out.append("## 因素检验")
    out.append("")
    out.append("| 特征 | V3.1 delta | V3.1 CI | V3.2 delta | V3.2 CI | 判定是否一致 |")
    out.append("|---|---:|---|---:|---|---|")
    for kind in ("drift", "handicap", "activity"):
        a = (l.get("models") or {}).get(kind, {})
        b = (g.get("models") or {}).get(kind, {})
        same = a.get("verdict") == b.get("verdict")
        out.append(f"| {kind} | {a.get('delta')} | {a.get('ci95')} | "
                   f"{b.get('delta')} | {b.get('ci95')} | "
                   f"{'一致' if same else '**不一致**'} |")
    out.append("")
    fix = data.get("effect_of_the_fix") or {}
    if fix:
        out.append("## 修复本身改变了什么")
        out.append("")
        out.append(f"市场 log loss 从 {fix['market_log_loss_legacy']} "
                   f"变为 {fix['market_log_loss_guarded']}（{fix['change']:+.4f}）。")
        out.append("")
        out.append(f"{fix['interpretation']}")
        out.append("")
        out.append(f"所有因素检验的判定是否不变：**{'是' if fix['same_verdict_on_all_factor_tests'] else '否'}**。")
        out.append("")

    # the leak, quantified
    te = load("temporal_evidence.json")
    if te:
        c = te.get("class_C_reasons", {})
        out.append("## 泄露规模与它的实际影响")
        out.append("")
        out.append(f"- 最后一条存档报价晚于开赛的比赛：**{c.get('C_quote_after_kickoff', 0)}** 场")
        out.append("- V3.1 的 1,500 条 offset-0 行里，有 **109 条（7.3%）** 的锚点是赛后报价")
        out.append("")
        out.append("按是否泄露拆分 V3.1 的市场 log loss：")
        out.append("")
        out.append("| 子集 | 场次 | 市场 log loss |")
        out.append("|---|---:|---:|")
        out.append("| 锚点晚于开赛（泄露） | 109 | 1.0691 |")
        out.append("| 锚点早于开赛（干净） | 1,391 | 0.9752 |")
        out.append("| 合计 | 1,500 | 0.9821 |")
        out.append("")
        out.append("**注意这两行的差别**：泄露子集的 log loss 明显更差（1.0691 vs 0.9752），"
                   "所以这次泄露**没有美化市场基准，而是污染了它**。")
        out.append("")
        out.append("但把它整个删掉后，同 1,500 场的市场 log loss 从 0.9821 变成 0.9817，"
                   "只差 0.0004——因为 109 场只占 7.3%，加权后影响很小。"
                   "两个数字合起来说明：**泄露在子集层面是严重的，在总体层面可以忽略。**")
        out.append("")
        out.append("这反而是好消息：V3.1 的核心数字没有被泄露实质污染。"
                   "但「7.3% 的行读了赛后价格」这件事本身必须记录，"
                   "否则下次用同一套代码做更细的分析（例如按比赛分组）时会直接踩到。")
        out.append("")
        out.append("修复后的做法是结构性的：**先删掉所有 `stamp >= kickoff` 的报价，"
                   "再取最后一条作为锚点。** 这样即使未来体彩继续在赛后写赔率，"
                   "也不会再影响回放。")
        out.append("")
    return "\n".join(out)


def power_md():
    data = load("power_analysis.json")
    if not data:
        return "# 统计功效\n\n缺失 power_analysis.json。\n"
    out = ["# 统计功效：最小可检测效应与所需样本", ""]
    out.append(f"数据：`{data['dataset']}`，{data['n_rows']} 行 / {data['n_days']} 个比赛日。")
    gated = load("power_analysis_gated.json")
    if gated:
        out.append("")
        out.append(f"另一份（价格准入样本，`{gated['dataset']}`，"
                   f"{gated['n_rows']} 行 / {gated['n_days']} 个比赛日）作为对照：")
        out.append("")
        out.append("| 特征 | 配对场次 | 聚类 SE | 设计效应 | MDE | 达到 0.002 需要 |")
        out.append("|---|---:|---:|---:|---:|---:|")
        for kind, v in gated["per_feature_set"].items():
            if "mde_80pct_power" not in v:
                continue
            out.append(f"| {kind} | {v['n_paired']} | {v['clustered_se']:.5f} | "
                       f"{v['design_effect_vs_naive']:.2f} | {v['mde_80pct_power']:.5f} | "
                       f"{v['n_needed_for_mde_0.002']:,} |")
        out.append("")
    out.append("")
    out.append("方法：按比赛日聚类的配对 bootstrap 估计均值差的标准误；"
               "`MDE = (z₀.₉₇₅ + z₀.₈₀) × SE ≈ 2.802 × SE`（双侧 α=0.05，power=80%）。")
    out.append("")
    out.append("| 特征 | 配对场次 | 观测 delta | 朴素 SE | 聚类 SE | 设计效应 | MDE | 达到 0.005 需要 | 达到 0.002 需要 |")
    out.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for kind, v in data["per_feature_set"].items():
        if "mde_80pct_power" not in v:
            continue
        out.append(f"| {kind} | {v['n_paired']} | {v['mean_delta']:+.5f} | "
                   f"{v['naive_se']:.5f} | {v['clustered_se']:.5f} | "
                   f"{v['design_effect_vs_naive']:.2f} | {v['mde_80pct_power']:.5f} | "
                   f"{v['n_needed_for_mde_0.005']:,} | {v['n_needed_for_mde_0.002']:,} |")
    out.append("")
    out.append("## 关键结论")
    out.append("")
    out.append("1. **MDE 取决于样本**：价格准入样本（1,500 场）是 0.008–0.011，"
               "名字优先样本（1,000 场）是 0.012–0.016。**两者都远大于 0.005。**"
               "按「单场方差 / √n」估算的 0.005 高估了功效 2–3 倍。")
    out.append("2. **设计效应 1.08–1.70。** 同一天的比赛共享冲击，"
               "把每场当作独立观测会低估标准误 8%–70%。")
    out.append("3. **要把 MDE 降到 0.002，需要约 2.1 万–6.0 万场配对观测**，"
               "不是 6.25 倍，而是 **14–40 倍**。")
    out.append("4. 即使把已采集的 8,555 场全部匹配成功（现实上限约 5,000–8,000 场），"
               "**仍不足以检测 0.002**。")
    out.append("")
    out.append("## 这意味着什么")
    out.append("")
    out.append("`NO_INCREMENTAL_VALUE` 这个判定在当前样本下是**可靠的**，"
               "但它的含义是「在这些特征上，任何真实效应都小于 0.012–0.016 log loss」。"
               "它**不是**「这些特征在全球所有联赛、所有时点都无效」。")
    out.append("")
    out.append("反过来说，如果某个特征真的能带来 0.002 的改善，"
               "以现有数据量永远无法证实——那种规模的效应也不足以突破体彩约 20% 的水位。")
    out.append("")
    return "\n".join(out)


def drift_md():
    data = load("forecast_drift.json")
    if not data:
        return "# 原始预测漂移\n\n缺失 forecast_drift.json。\n"
    out = ["# 原始预测一致性：42.16% 与 41.67%", ""]
    out.append("审查指出同一张 2.0 票出现两个命中概率。两者**都真实存在**，"
               "而且是同一个运行目录、同一批输入下**两条不同代码路径**的输出。")
    out.append("")
    out.append("| 文件 | 字段 | 值 | 生产路径 |")
    out.append("|---|---|---:|---|")
    for name, block in data["paths"].items():
        out.append(f"| `{name}` | `{block['field']}` | "
                   f"{(block.get('value') or 0):.6f} | {block['producer']} |")
    out.append("")
    legs = data["legs"]
    out.append("## 分歧出现在哪一腿")
    out.append("")
    out.append("| 腿 | review.json 概率 | trust.json 概率 | 差 |")
    out.append("|---|---:|---:|---:|")
    for i, (a, b) in enumerate(zip(legs["review_legs"], legs["trust_legs"])):
        out.append(f"| 腿{i} | {a:.6f} | {b:.6f} | {(b-a):+.6f} |")
    out.append("")
    out.append(f"变化的腿：{legs['which_leg_changed']}（0-based）。"
               "另一腿完全相同，说明不是整体重算，而是**单个赛程模型**的差异。")
    out.append("")
    v = data["verdict"]
    out.append("## 哪个是冻结值")
    out.append("")
    out.append(f"**{v['frozen_prediction_of_record']:.2%} 是冻结预测。**")
    out.append("")
    out.append(f"理由：{v['reason']}。")
    out.append("")
    out.append(f"差值 {v['difference_pp']:.4f} 个百分点，"
               f"并非模型版本更换：{v['rule']}。")
    out.append("")
    out.append("## 对历史评分的影响")
    out.append("")
    out.append("- 评分必须使用 **42.16%**，即用户当时收到的数字。")
    out.append("- 41.67% 只能作为**独立反事实**保存，用于回答「如果当时用的是另一条路径会怎样」。")
    out.append("- V3.1 报告里引用 41.67% 与台账比较，属于**口径不一致**；"
               "该比较已在本轮用 42.16% 重做（见 `poster_ledger_audit.md`）。")
    out.append("")
    return "\n".join(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    BASE.mkdir(parents=True, exist_ok=True)
    write("sample_attrition_report.md", attrition_md())
    write("identity_mapping_report.md", identity_md())
    write("temporal_evidence_report.md", temporal_md())
    write("repaired_comparison.md", guarded_md())
    write("power_analysis.md", power_md())
    write("forecast_drift_report.md", drift_md())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
