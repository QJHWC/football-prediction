---
name: dlt-five
description: 大乐透本地五方案研究：复用桌面 dlt-local 精确覆盖引擎，对比 uniform / history_weighted / any_prize_coverage / high_hit_proven / paper_inspired_v4。用户要五方案候选、v4 占位对照或回放时使用；不复制第三方代码，不做 EV/奖金，不自动购彩，不训练模型。
---

# DLT 五方案（占位 v4）

工作区限定 `/Users/qjhwc/Desktop/世界杯`。禁止触碰 `/Users/qjhwc/Documents/世界杯`。

本 skill 不自带开奖计算引擎。所有随机性、覆盖、审计计算一律调用桌面 `dlt-local` 精确覆盖引擎：

- 引擎路径：`skills/dlt-local/scripts/dlt.py`（同项目 sibling，不复制、不 fork 逻辑）
- 精确引擎文件：`skills/dlt-local/scripts/dlt_coverage.py`（`evaluate_portfolio` / `optimize_any_prize` / `proven_high_hit`）
- 规则/政策/论文登记：`skills/dlt-local/references/rules_v2.json`、`policy_v2.json`、`papers_v2.json`
- 本目录仅新增 `model_v4_spec.json` 占位定义 + 说明文档，不新增计算代码。

## 五方案定义

1. `uniform`：均匀无放回随机基线，不使用历史。
2. `history_weighted`：目标日期之前最近 100 期合格开奖“号码频数+1”偏好抽样。只是选择偏好，不是开奖概率，不提高一等奖概率。不足 100 条记 `HISTORY_LT_100`。
3. `any_prize_coverage`：桌面精确引擎 `optimize_any_prize` 在固定预算（固定 8 启动、合计最多 128 次精确评估，含传入均匀基线）内找到的最好候选。只称“预算内最好”，不称全局最优。
4. `high_hit_proven`：桌面精确引擎 `proven_high_hit` 的指定较高命中构造（同一注前区>=3 且后区>=1）。5 组前区互不重叠并集上界 `22505/1020272`，不是任意奖/回报/预测最优。
5. `paper_inspired_v4`：占位方案。定义见本目录 `model_v4_spec.json`（`MAX_STEPS=10`、窗口 100、种子 `20260911`）。当前状态一律为占位/未训练：`generate` 时如 v4 无可用票组则保持空值并注明缺项，不猜参数、不伪造票号。本 skill 不训练模型，训练由另一代理负责。

一等奖单注理论概率均为 `1/21425712`（公平独立开奖假设），5 注不同组合为 `5/21425712`。算法不改变该概率。

## 聊天工作流（助手操作，用户不写 JSON）

1. `sync` 取快照（在 `skills/dlt-local` 目录运行，产物在项目 `reports/local_dlt/`）。
2. `generate` 取五方案候选，前四方案走 dlt-local，v4 按 spec 占位处理。
3. 展示 `report.md`，理论覆盖 / 历史实际命中 / 预测增量分开，不排综合冠军。
4. `replay` 离线复核冻结目录；`audit` / `coverage` 按需重算。详见本目录 `README.md`。

## 合规红线

- 不复制、不执行第三方代码（含 `Keras神经网络预测大乐透彩票的实现_高楷程.pdf` 相关实现、高楷程 2022 缺失架构不猜测，保持 `PAPER_SPEC_INCOMPLETE` 口径）。
- 不输出 EV、ROI、奖金预测、回本概率、中奖优势。仅做第 26014 期起 13 种条件到 7 奖级的命中映射，不涉金额。
- 不自动购买、不下单、不做购票账本。`score` 仅为研究命中评分。
- 目标期未确认写“下次开奖候选（期号未确认）”，不得期号加 1。截止日当天开奖保守排除。
- 本 skill 不训练、不拟合 v4 权重。任何训练请求转交另一代理，本 skill 只读写占位 spec 与冻结报告。
