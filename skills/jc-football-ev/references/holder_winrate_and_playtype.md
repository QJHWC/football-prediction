# 推送能力盘点 + 持仓者胜率反查 + 玩法优先级（设计文档）

> 决策/设计文档，**不改任何 .py / .yaml / SKILL.md**。本文件只回答用户三个问题，附一个独立只读原型 `scripts/fetch_wallet_winrate.py`（已 py_compile + 真实接口跑通，**未接入主流程**）。
> 配套阅读，**不复述**其全文：
> - `improvement_proposals_2026.md` —— CLV / Quarter Kelly / EV / 聪明钱历史 PnL（§5）/ 20:30 timer 的战略级单一来源。
> - `whale_monitoring.md` —— 巨鲸/机器人监控规则、lean_score 公式、六分类权重。
> - `live_trading_workflow.md` / `pre_match_sporttery_workflow.md` —— 币安赛中 / 体彩赛前阶段化时间表与纪律。
> - `external_analytics_sources.md` —— 跨平台/第三方数据源评估（含 The Odds API、CLOB 深度）。
>
> 实测时间：2026-06-30，服务器 `<YOUR_SERVER>`（已脱敏），全部 Polymarket 只读 curl。

---

## 第 1 部分：推送能力盘点 + 缺口

### 1.1 当前**实际会推送**的事件类型（代码 + 服务器双确认）

事件类型由 `notify.py` 的 `event_type` 决定，`.env` 的 `NOTIFY_EVENTS` 为空 = 全部放行；当前 `NOTIFY_CHANNELS=feishu`（只飞书）。

| event_type | 触发内容 | 触发条件（代码） | 来源 | 当前是否在跑 | 频率 |
|---|---|---|---|---|---|
| `abnormal` | 巨鲸**仓位价值**异动 | 单钱包 `current_value` 两快照差 ≥ `whale_position_delta_usd`(=30000U)，或同向可跟随钱包数 ≥ `same_side_whale_count`(=2)；≥0.95 安全单剔除 | `monitor_whale_flows.py:219` / `monitor_daily_whales.py:59` | ✅ `jc-whale-daily.service`（enabled） | 每 30s |
| `abnormal` | 币安**盘口**突变 | 价格 ≥8%/5min，或成交量 ≥$50k/5min，或流动性 跌 ≥25%/5min（`abnormal_rules`） | `monitor_binance_market.py:171` | ❌ `jc-binance-monitor.service` **disabled** | 未跑 |
| `plan` | 巨鲸方向分析卡片 | `analyze_match_whales.py --push`，渲染 top-N lean_score 飞书卡 | `analyze_match_whales.py:341` | ✅ 经 daily scan | 每 4h / 12h |
| `plan` | 交易方案 | `generate_trade_plan.py` 产出 A/B 级可买信号才推 | `generate_trade_plan.py:280` | ⚠️ 按需 | 按需 |
| `plan` | 赛前简报（LLM） | `summarize_and_push.py` 读最新 daily JSON → 白鹿 LLM 重排 | `summarize_and_push.py:116` | ✅ `jc-llm-summary.timer` | 每 4h |
| `confirm` | 待确认下单 | `binance_place_order.py` 且 `mode=confirm` | `binance_place_order.py:135` | ❌ `trade_mode=monitor_only` | 不触发 |
| `order` | 下单成功 / 失败 | 真实下单返回 | `binance_place_order.py:150/168` | ❌ 同上 | 不触发 |

服务器 `systemctl list-timers jc-*` 实测：`jc-whale-daily`(30s) + `jc-daily-scan`(4h) + `jc-daily-analysis`(12h) + `jc-llm-summary`(4h) 在跑；`jc-binance-monitor` **disabled**。

**一句话现状**：今天真正在手机上响的只有两类 —— **Polymarket 巨鲸仓位异动（每 30s）** 和**定时巨鲸方向/简报（4–12h）**。`confirm/order` 因 `monitor_only` 不触发，币安盘口异动因服务 disabled 不触发。

### 1.2 是否做到了"实时推送各大平台突然的异常资金变动"？

**部分做到，且不是真·实时、不是真·各大平台。** 诚实拆解：

- ✅ 覆盖：Polymarket 巨鲸**持仓估值**变化（30s 快照差分）。
- ⚠️ 机制：是 **30s 轮询 `/positions` 的快照差分**，不是流式 tick。一个在 30s 内快进快出、净额≈0 的大单**完全隐身**（`diff_and_flag` 只比较两快照的 `current_value` 净差）。
- ❌ 币安盘口异动当前**没在跑**（服务 disabled）——所以"各大平台"目前**事实上只有 Polymarket 一家**。

**缺口（按重要性）**：

1. **突发大额单笔成交流（最该补）**：现在只看"持仓净值差"，看不到"谁刚砸了一笔大的"。实测 `/activity?user=<wallet>` 返回逐笔 `side`(BUY/SELL)/`size`/`usdcSize`/`price`/`timestamp`，能抓单笔大单。**建议**：对 watchlist + 动态 top-holders 轮询 `/activity`，规则 `单笔 usdcSize ≥ $15000`（比持仓差阈值小，因为是单笔），或 `60s 内同向净 BUY ≥ $30000` → 触发 `abnormal`。
2. **跨平台同一比赛资金背离**：Polymarket 与币安各写各的 `signal_snapshots`，从不在同一条规则里对比。**建议**新增 `abnormal` 子类 `cross_venue_divergence`：同一 match，Polymarket smart_money 加权净流向某侧 ≥$30k/5min，而币安同侧价格反向 ≥ `price_jump_pct_5min` → 推送。前置条件：先把 `jc-binance-monitor` 启用。
3. **CLOB 盘口深度突变**：现在只监控币安流动性，没监控 Polymarket CLOB 深度。**建议** `GET https://clob.polymarket.com/book?token_id=<asset>`，规则：top-5 深度跌 ≥50% 或买卖价差骤宽 → 标 `low_liquidity`/异动。（与 `external_analytics_sources.md` §CLOB、`improvement_proposals_2026.md` §3.3 呼应，不重复。）
4. **换边 / 新进 top holder 离散事件**：`whale_monitoring.md`"快照差分维度"列了"从 No 切到 Yes / 换晋级方 / 新进大户"，但 `diff_and_flag` 实际只算了 USD 净差与同向簇，没把"换边""新进前 20"作为独立事件。**建议**在 diff 里加这两类离散信号。
5. **真正的"各大平台"**：博彩盘口移动（The Odds API）属于另一条轨道，见 `external_analytics_sources.md`，此处不展开。

> 以上全部为**新增可选监控 / 新增 `abnormal_rules` 键**的设计，不动现有脚本；落地与否等用户拍板。

---

## 第 2 部分：持仓者胜率反查（核心）

### 2.1 可行性：**已用服务器只读 curl 实测，可行**

`/closed-positions?user=<wallet>` 公开免认证，返回钱包**已结算**仓位。实测真实返回字段：

```
proxyWallet, conditionId, asset, outcome, outcomeIndex,
avgPrice, totalBought, curPrice, realizedPnl,
title, slug, eventSlug, endDate, timestamp, oppositeOutcome, ...
```

实测结论（关键，决定怎么算）：

- **胜负编码在 `curPrice`**：已结算市场里 `curPrice=1.0` = 持有的 outcome **赢**，`curPrice=0.0` = **输**。
- **`realizedPnl` 不能用来判胜负**：它只有在钱包"赎回/卖出"后才非零。实测 `brazilwinworldcup` 14 条赢单 `realizedPnl=0` 但 `curPrice=1`（持有到结算未赎回）；而已赎回的 `TB14` 赢单 `realizedPnl≈份额×(1-avgPrice)`。→ **胜负一律看 `curPrice`**。
- **每页上限 50，按时间倒序**：`limit=500` 仍只回 50；用 `&offset=50/100/150…` 翻页（实测 `TB14` 翻到 offset=150 仍满 50 条，>198 笔历史）。
- **限流宽松**：6 次快速 `/value` 全 200；保持 0.2–0.4s 间隔即可。
- 配套接口：`/value?user=`（组合 USD）、`/positions?user=`（未平仓，含 `cashPnl`/`redeemable`）、`/holders?market=<conditionId>`（某 outcome 顶级持仓，已有 `fetch_market_holders.py`）。

**实测真实数字（原型 `fetch_wallet_winrate.py --max-pages 4`，2026-06-30）**：

| 钱包 | 画像 | 已结算 | 赢 | 输 | 原始胜率 | Wilson下界 | 重构ROI | 足球样本 | 足球胜率 | 设计系数 | 可信? |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:--:|
| `0xae2b…`(TB14) | smart_money | 198 | 177 | 21 | 89.4% | **84.3%** | +105% | 32 | 93.8% | 1.30 | ✅ |
| `0x10a6…`(rabbitfoot1) | hft_bot | 199 | 155 | 44 | 77.9% | **71.6%** | +48% | 121 | 65.3% | 1.30 | ✅ |
| `0x55a8…`(brazilwinworldcup) | unknown | 14 | 14 | 0 | 100.0% | **78.5%** | +342% | 14 | 100.0% | **1.00** | ❌ |

> 注意第三行：买平局 YES **14/14 全中**、ROI +342%，看起来神，但样本 14 < 门槛 20 → 设计系数**保持 1.0 不加权**，Wilson 下界也把"100%"压到 78.5%。小样本护栏按预期生效。

### 2.2 设计：对一场比赛每个 outcome 算"聪明钱共识方向"

```
对某场 match：
  for each market.outcome:
    1) /holders?market=<conditionId>&limit=20   → 拿 top 持仓钱包（已有 fetch_market_holders）
    2) for each wallet:
         翻页 /closed-positions → 用 curPrice 算 win/loss
         → win_rate、Wilson 下界、重构 ROI、样本量 n、足球子样本
         （足球过滤：eventSlug 含 fifwc）
    3) 质量加权：
         - n_settled < 门槛(默认20) 或 机器人/做市 → 系数 1.0 或降权，不参与
         - 够样本 → 按 Wilson 下界给系数 ∈ [0.5, 1.3]（绝不 ×2）
    4) 聚合：本侧 Σ(钱包顺向 USD × 画像权重 × 胜率系数)
            → 与对侧比 → 输出"聪明钱共识方向 + 强度"
```

强度只取**可信钱包**（过样本门槛）聚合；不可信钱包仅展示、不计入共识。原型已实现 `aggregate_consensus()`。

### 2.3 与 `profile_wallets.classify` 的关系：**扩展，不替换**

现状：`classify()`（`profile_wallets.py:134`）用 `/positions` 的 `cashPnl`（**当前未平仓**浮盈）+ 组合值 + 世界杯占比，分 6 类。它衡量的是"现在持有什么、账面赚没赚"，**没有已结算战绩维度**（`improvement_proposals_2026.md` §1.5 第 3 点已指出）。

**方案（明确）**：新增 `win_rate` 维度，作为**置信度修正**，不新增类、不改 `cashPnl` 逻辑：

1. 在 `data/whale_profiles/<wallet>.json` **追加**字段（独立 TTL，建议每周一次，因结算史变化慢且翻页贵）：
   ```
   historical_settled_count, historical_win_rate, win_rate_wilson_lb,
   historical_roi, soccer_settled_count, soccer_win_rate, winrate_fetched_at
   ```
2. `classify()` 主类（smart_money 等）**保持不变**；新增一个纯函数 `winrate_multiplier(profile)`（原型已给设计版）：样本不足→1.0；够样本按 Wilson 下界给 [0.5,1.3]。
3. 在 `analyze_match_whales.analyze_event` 里，把该系数乘进 `weighted_directional_usd`（**仅设计**，本文件不改 .py）。`CLASS_WEIGHT` 与现有 lean_score 公式不动，向后兼容。

**为什么扩展不替换**：`cashPnl`（当前浮盈）与 `win_rate`（已结算史）是两件事；小样本让 `win_rate` 单独不可靠；保留旧行为不破坏 `daily_world_cup_scan` 既有产出。

### 2.4 陷阱警告（务必，诚实）

- **小样本偏差**：10 场 7 胜的 95% CI 极宽。**门槛**：已结算 n ≥ 20（足球子样本更理想 ≥ 15），且用 **Wilson 下界**而非原始胜率排序。实证：14/14 的原始 100% 被压到 78.5%。
- **幸存者偏差**：top-holders 是"当下大持仓"，输爆离场的钱包不在名单里；叠加 `/closed-positions` 50 条/页 + 倒序，只翻几页只看到近期、还可能漏掉完整败绩。
- **近期运气 / regime**：2026 R32 是平局潮（`improvement_proposals_2026.md` 记 16 场 8 平），所以"买平局"的钱包近窗必然好看——这是赛制运气不是 edge。连 `TB14` 的 89% 也是近窗，不等于前瞻胜率。
- **机器人/做市不可跟**：`rabbitfoot1` 近 199 笔 77.9%，但它是多体育 O/U 高频 bot；高胜率来自 churn + 选择窗口，**整体剔除**，不计入胜率信号。
- **重构 ROI 偏乐观**：`sum(份额×(curPrice-avgPrice))/cost` 假设持有到结算、无中途卖出，会高估真实 ROI；只当粗略参考。
- **不能用单钱包决策**：必须聚合 ≥ K 个独立、可信、同向的钱包；任何单钱包都不触发主仓。
- **不承诺稳赚**：单场国际赛约一半是运气（worldcup-forecast 结论）。胜率只做**再排序修正项，封顶 ±30%**，绝不作主仓触发；战略层处置见 `improvement_proposals_2026.md` §5（本文件不复述）。

### 2.5 最小只读原型 `scripts/fetch_wallet_winrate.py`

纯标准库；只读；不写项目数据目录；**未接入主流程**。已本地 + 服务器 `py_compile` 通过，并对真实钱包跑通（见 2.1 表）。

```bash
# 直接传钱包
python3 scripts/fetch_wallet_winrate.py \
  --wallets 0xae2b0aaea325a32870f56ff19df3b87acaa190ea 0x55a8afad18833b5104c9d195175734991d617245 \
  --max-pages 4 --min-sample 20

# 只看足球 / 从文件读 / 导出 JSON
python3 scripts/fetch_wallet_winrate.py --wallets-file wallets.txt --soccer-only --json out.json
```

输出：每钱包 win/loss/win_rate/Wilson 下界/重构 ROI/足球子样本/设计系数/是否可信 + 一行聚合共识。

---

## 第 3 部分：玩法优先级决策框架

> 不复述两份工作流的全文，只提炼"**该买哪个玩法**"的决策树。核心已被用户认同：**多市场互相印证时优先买更宽的盘口；价格 ≥0.95 不追；不盲买比分。**

### 3.0 第 0 层：先选平台（决定可买玩法集合）

| | 币安 Prediction | 中国体彩 |
|---|---|---|
| 交易时机 | 赛前 + **赛中可买可卖/止盈止损** | **仅赛前固定票**，出票不可改 |
| 结算 | 按玩法（含晋级/加时/点球） | **只算 90 分钟含伤停补时**，淘汰赛也是 |
| 独有玩法 | `team_to_advance` / `extra_time` / `penalty` / `first_to_score` | 无（这些**体彩买不了**） |

→ 想买"晋级/加时/点球"或要赛中调仓 → **只能币安**。体彩只能把判断映射回 SPF/RQSPF 的 90 分钟可结算结果。

### 3.1 第 1 层：按"你最有把握的那件事"选玩法（宽 → 窄）

排序总原则：**宽盘口 > 窄盘口**。`team_to_advance / total / moneyline`（宽）> `spread`（中）> `exact_score`（窄）。宽盘口"对的方式更多"，命中率调整后的回报更高；比分是彩票，只做微仓补充。

| 你最有把握的判断 | 币安首选 | 体彩首选（映射 90min） | 价格门槛 | 明确不买 |
|---|---|---|---|---|
| 某队会**晋级**（但不确定怎么晋级） | `team_to_advance` | 无 → 退而求 SPF 胜 / RQSPF 让负·让平（注意：平局会输，≠晋级） | <0.95；<0.75 才主仓 | `exact_score` |
| **90 分钟胜负** | `moneyline` | SPF 胜/平/负 | <0.85 主仓 | `spread` -1.5/-2 大仓 |
| **赢球幅度/让球** | `spread` | RQSPF（写实际让球 `[-1]`） | <0.85 | 深盘 -2 当稳仓 |
| **进球环境**（大/小球） | `total` O/U | ZJQ 低球 1/2/3 | Under <0.85 主仓 | ZJQ 5+ 高球 |
| 淘汰赛**拖入加时/点球** | `extra_time`/`penalty`（仅赛中 60'+、距结算 >20min） | **不可买 → 留币安** | <0.80 主仓；≥0.90 不追 | ≥0.95 追入 |
| **具体比分**（须配合主剧本） | `exact_score` 微仓 | BF 微仓（只买与主剧本一致比分） | — | 独立大仓买比分 |

### 3.2 第 2 层：用"多市场印证 + 巨鲸/胜率"收敛到一个买点

1. 看 `lean_score` + 第 2 部分聚合的"聪明钱共识方向"，确认哪个 outcome 的**可信钱包同向 + 价格未透支**。
2. **多市场印证时买更宽的那个**：若 `team_to_advance / moneyline / total` 都指向同一队/同一剧本，买其中**仍便宜（<0.95）的最宽盘口**，不买窄比分。
3. **价格阶梯**（与 `live_trading_workflow.md`、`auto_trade_policy.late_stage_price=0.95` 一致）：≥0.95 任何时段不买；≥0.90 不上大仓。
4. 比分/点球/加时只在"主剧本已被更宽盘口覆盖"之后，作微仓补充。

### 3.3 实例走一遍：United States vs Bosnia（R32，2026-07-01，real prices from daily scan）

实测价格：USA 90 分钟胜 **0.715**、平局 **0.185**、波黑胜 ≈0.10；USA 是明确热门（co-host，小组头名）。`team_to_advance USA` 本扫描快照未含，但因其覆盖 90 分钟胜 + 加时 + 点球，币安上应高于 0.715（示意 ~0.85）。

判断："**USA 大概率晋级，但淘汰赛单场可能被拖紧/进加时，赢球幅度不确定。**"

走决策树：
- 第 0 层：要表达"晋级" → **币安** `team_to_advance`；体彩买不了晋级。
- 第 1 层：最有把握的是"晋级"不是"赢几个" → 选**最宽**的 `team_to_advance`，**不**买 USA `spread -1.5`（怕 1:0 小胜），**不**买 `exact_score 2:0`。
- 第 2 层：
  - 若 `team_to_advance USA` < 0.95 且可信钱包同向 → **主买它**（覆盖 90min 胜 + 加时 + 点球，最宽）。
  - 若它已 ≥0.95（晋级被定价完）→ **不追**；转看是否有"平局 0.185 / 小球 Under"的便宜对冲，或直接跳过。注意：若发现一堆钱包在买平局且很便宜，记住实测的 `brazilwinworldcup` 教训——平局潮 regime 下的"买平局神迹"是运气，只可小仓对冲。
- 体彩侧：买不了"USA 晋级"。只能 SPF USA 胜（**但平局就输，即使 USA 后面点球晋级**）——所以若你只信"晋级"而不信"90 分钟内赢"，**体彩这场要么接受 SPF 胜的子风险、要么放弃**，把晋级判断留给币安。这正是"币安⇄体彩玩法对应表"（`pre_match_sporttery_workflow.md` §4）的意义。

一句话结论：**这场买"USA 晋级（币安 `team_to_advance`，<0.95 才上）"，不买比分、不买深让球；体彩无对应玩法则宁可空这场。**
