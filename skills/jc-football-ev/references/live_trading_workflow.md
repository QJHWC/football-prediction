# 币安预测市场 — 赛前/赛中/赛后实时交易工作流

> 本文件只覆盖 **币安 Prediction Markets**（可双向交易、可卖出、可调仓）。
> 体彩"赛前固定票"工作流请看 `pre_match_sporttery_workflow.md`。
> 战略级提案（CLV / Quarter Kelly / ClubElo / 20:30 timer / 温度校准 / 信号桶重组）见
> `improvement_proposals_2026.md`，本文件不复述。

## 评审摘要（来自 2026-06-30 用户双轨方案）

| # | 条目 | 处置 | 理由 |
|---|---|---|---|
| L1 | 币安/体彩核心分工：币安可实时交易、体彩仅赛前出票 | 采纳 | 这是物理事实，作为整套工作流的顶层约束。 |
| L2 | 赛前 24h 建立 4 个剧本 A/B/C/D（强队赢 / 90 分钟平 / 弱队冷 / 大球乱战） | 采纳 | 剧本化决策能强制覆盖晋级和加时分支，是币安独有的优势。 |
| L3 | 4 剧本 → 可买盘口映射（moneyline / spread / total / team_to_advance / penalty / exact_score / first_to_score） | 采纳 | 与 `binance_prediction_api.md` 玩法关键词一致，统一术语。 |
| L4 | 赛前 6–8h 找市场错位（Polymarket / Binance / Signana / 体彩 SP / 大户） | 采纳 | 与现有 `lean_score` 多源对照思路一致，加进剧本前置环节。 |
| L5 | 赛前 1h 首发确认后才加主仓 | 采纳 | 首发是硬证据，与 SKILL.md "current team context before final recommendations" 一致。 |
| L6 | 首发反向 → 降级为观察 | 采纳 | 与 SKILL.md "If a thesis is not supported, do not force" 一致。 |
| L7 | 开场 0–10 分钟只观察、不急买 | 采纳 | 落到 `live_trade_policy.yaml.kickoff_buffer_min=10` 和 `opening_window_0_10.buy_blocked=true`。 |
| L8 | 10–25 分钟 A：强队控场未进 → 买胜 / 晋级，不买 -1.5 | 采纳 | 与"先宽盘口再窄盘口"既有原则一致。 |
| L9 | 10–25 分钟 B：双方节奏慢 → 小 2.5；价格 ≥ 0.85 不追大仓 | 修改后采纳 | 0.85 仅允许小仓（≤ 单仓上限 30 U），≥ 0.90 不追，≥ 0.95 由 `late_stage_price` 接管不买。 |
| L10 | 10–25 分钟 C：弱队反击 → 强队不穿盘 / 弱队受让 / 平 / 小球 | 采纳 | 与已有"反热剧本"对应，进入 RQSPF / total / draw 候选。 |
| L11 | 25–45 分钟三分支（0:0 慢 / 0:0 强队狂攻 / 1:0 退守） | 采纳 | 直接转写成阶段决策表。 |
| L12 | 中场重新定价表（0:0 / 1:0 / 1:1 / 2:0 / 0:1 冷门） | 采纳 | 中场是币安最大重新定价窗口，列成对照表方便人工/规则参考。 |
| L13 | 60–75 分钟仍平 → 90 分钟平 / 加时 Yes / 点球 Yes / 小 2.5 | 修改后采纳 | 追加约束：价格 < 0.80 才可上加时 Yes 主仓；0.80–0.90 限小仓；≥ 0.95 不买；并要求距结算 > 20 分钟，避免滑点/锁单。 |
| L14 | 价格阶梯：0.62 可考虑 / 0.85 小仓 / 0.99 不买 | 采纳 | 直接落 `live_trade_policy.yaml` 三段阈值，0.95+ 与 `auto_trade_policy.late_stage_price` 协同。 |
| L15 | 75 分钟以后分批锁利润（卖 30–50%） | 采纳 | 落 `take_profit_ladder` 阶梯，配合 `auto_trade_policy.md` "止盈/减仓条件"。 |
| L16 | 75 分钟以后反向小博（点球 Yes 0.98 / 小 2.5 0.99 不追，可极小买反方向） | 修改后采纳 | 仅作"娱乐对冲"使用，单笔 ≤ 5 U，每场最多 1 张反向票，不计入主仓评估。 |
| L17 | 赛中 10 条固定纪律（0-10 不乱买 / ≥0.90 不追大仓 / ≥0.95 不买 / 每次买入要有退出条件 / 每场 2-3 个核心方向 / 先宽后窄 / 先 total/advance/spread 再 exact_score / 大户只做方向 / 盈利仓分批卖 / 同剧本不无限叠仓） | 采纳 | 全部对齐现有 `auto_trade_policy.yaml.late_stage_price=0.95` 与 `whale_monitoring.md` 的"巨鲸只做方向"。 |
| L18 | Binance 实时交易输出格式（含 卖出止盈 / 止损 / 不买理由） | 采纳 | 在 `auto_trade_policy.md` 输出格式之上**补充赛中"卖出/分批"动作字段**，不替换。 |
| L19 | 币安 = 交易赔率变化，不只猜结果 | 采纳 | 写进核心原则。 |
| L20 | "传言 / 论坛情绪 / Twitter 情绪"信号 | 拒绝 | 与 SKILL.md "Ignore unsupported 必中、emotional picks" 及用户先前明确拒绝冲突；仅保留"硬证据型公共讨论"作弱信号。 |
| L21 | CLV / Quarter Kelly / 温度校准 / 信号桶重组 / ClubElo / 20:30 timer | 已在路线图 | 见 `improvement_proposals_2026.md`，本文件不复述。 |

---

## 1. 核心分工原则

```
币安 Prediction Markets = 赛中实时交易（可买可卖、追价/止盈/止损）
体彩竞彩足球           = 赛前固定票（不可赛中调整）
Polymarket             = 概率与巨鲸资金流参考源（不直接执行）
```

**币安第一原则**：交易的是"赔率变化"，不是"最终结果"。先建立**剧本**，再让市场报价**进入/退出剧本**，而不是猜谁赢。

每个市场最终只买一类东西：**与你的剧本一致 + 价格未透支 + 有合理的退出路径**。

### 1.1 赛中事件输入（程序化）

| 层 | 来源 | 延迟角色 |
|---|---|---|
| 秒级 | 币安盘口 + Polymarket 巨鲸 | 恐慌/抢跑代理 |
| 10–15s | ESPN `fetch_live_score.py` | 确认事件类型（进球/红牌/分钟） |
| 60s | ESPN summary / Sofascore P1 | 角球、射门、控球、xG |

详见 `live_score_sources.md`。`monitor_inplay.py` 将消费 `fetch_live_score.py` 的 `--watch` 进球告警输出。

## 2. 赛前阶段（T-24h → T-30min）

### 2.1 T-24h：建立 4 个剧本

每场比赛必须先拆 4 个剧本，并把每个剧本映射到币安可买的盘口（术语与 `binance_prediction_api.md` 一致）：

| 剧本 | 描述 | 主要候选盘口 |
|---|---|---|
| A | 强队常规时间赢 | `moneyline` 强队胜、`team_to_advance` 强队晋级、`spread` 强队 -1（淘汰赛慎用 -2） |
| B | 90 分钟平 → 进入加时/点球 | `moneyline` 平、`total` Under 2.5、`extra_time` Yes、`penalty` Yes |
| C | 弱队爆冷 | `moneyline` 弱队胜、`spread` 弱队受让、`team_to_advance` 弱队晋级、`moneyline` 强队不穿盘（draw + 弱胜组合） |
| D | 大球乱战 | `total` Over 2.5/3.5、`btts` Yes、`first_to_score` 较有力一方 |

只允许 1 个主剧本 + 1 个对冲剧本。第三个起进入观察清单。

### 2.2 T-6h ~ T-8h：找市场错位

对照 5 个数据面：

1. **Polymarket** 1X2 / 晋级 / total 共识价 + 24h 价差
2. **Binance** 同盘口当前价 + 流动性
3. **Signana** 模型概率（$10000 stake 分布）
4. **体彩 SP**（同一比赛的执行端定价）
5. **顶级持仓画像**（`analyze_match_whales.py --with-profiles`）

典型错位特征（任一命中即升级到"重点观察"）：

- Polymarket 与 Binance 同盘口隐含概率差距 ≥ 5 pct
- 体彩 SP 反推概率与市场共识差距 ≥ 5 pct
- 顶级持仓（smart_money 加权）≥ 2 个钱包顺向于某个"看似冷"的方向
- 总进球持续被压（Over → Under 价格向 Under 倾斜 24h ≥ 8%）

→ **不要直接顺着热门方向买**；优先考虑剧本 B / C 中的派生盘口（强队不穿盘、弱队受让、Under、平局）。

### 2.3 T-1h：首发确认 → 加主仓 / 降级

只在以下信息**齐备**时才把仓位升到"主仓"等级：

- 首发门将、中卫组合、核心中场、前锋是否轮换
- 是否五后卫 / 是否防守反击
- 天气、场地、伤停补充

判定：

- 首发与原剧本一致 → 允许主仓上限（按 `auto_trade_policy.yaml.auto_guard` + 本文件 `phase_exposure`）
- 首发反向 / 关键缺阵 → 直接**降级为观察**，不允许新开主仓；已开的仓位可保留，但不追加

## 3. 赛中阶段化决策剧本

> 本节阈值是"决策表"，工程实现见 `templates/live_trade_policy.yaml`。
> 任何与 `auto_trade_policy.yaml.late_stage_price=0.95`、`auto_guard.max_order_usdt`
> 冲突的，**以 `auto_trade_policy.yaml` 为准**；本文件只在它的基础上补"阶段化约束"。

### 3.1 0–10 分钟（开场缓冲）

**只观察，不买。** 对应 `opening_window_0_10.buy_blocked: true`。

观察重点：压迫强度、控球质量（是否倒脚）、禁区触球、射门质量、裁判尺度、是否早黄牌、边路是否被打穿、门将状态。

例外：仅当出现**明显错价**（同盘口在 60 秒内价格反向 ≥ 8% 且巨鲸顺向 ≥ 2 个）才允许提早小仓买入；金额受 `phase_exposure.early_0_25` 约束。

### 3.1b 0-0 未进球前 draw / 1:1 短线专项剧本

对应脚本：`scripts/pre_goal_scalp_strategy.py`；配置：`live_trade_policy.yaml.pre_goal_draw_scoreline_scalp`。

这个剧本来自 2026-07-01 的新经验：不是简单判断谁会赢，而是先判断**强队赢面是否足够大**，再判断强队/球员是否有进球动机（净胜球、金靴、必须争胜、争大力神杯等）。如果市场在 0-0 时给 `draw` 或 `1:1` 低价，而模型显示"再等几分钟无进球"会推高这些盘口，就只做一段**进球前时间价值短线**。

这里必须再拆成两个不同子策略，不能混为一谈：

#### 子策略 A：弱势方先进球后卖出（默认更可靠）

- 适用：强弱分明，但弱势方并非完全没进球能力
- 核心：买的不是“1:1 会不会最终打出”，而是**弱势方先进球后 `1:1` 价格会不会被市场迅速抬高**
- 这类场景里，**弱势方首球**通常比**强势方首球**更能抬高 `1:1`

#### 子策略 B：强强对话 / 接近均势，任意首球后卖出

- 适用：两队都强、实力接近、BTTS 高、零封簇不重
- 核心：因为双方都具备较强进球能力，**任意一方首球后**，市场都会开始追 `1:1` 的回补分支
- 但这不是默认策略，必须先证明“任意首球分支都不差”

#### 两个子策略共同的计算要求

入场前先算三组值，不能只凭感觉：

- `P_pre`：当前 `0:0` 状态下 `1:1` 的公允概率
- `P_home_first_goal`：若主队先变成 `1:0`，`1:1` 的公允概率
- `P_away_first_goal`：若客队先变成 `0:1`，`1:1` 的公允概率

判定规则：

- 若只有 `P_away_first_goal` 明显高于 `P_pre`，而 `P_home_first_goal` 不高甚至更差  
  → 只允许用 **子策略 A（弱势方先进球后卖）**
- 若 `P_home_first_goal` 与 `P_away_first_goal` 都明显高于 `P_pre`  
  → 才允许用 **子策略 B（任意首球后卖）**

`Brazil vs. Norway` 这场就是反例与样例并存：

- 赛前 `P_pre(1:1)` 约 **0.102**
- `20' 0:0` 时：
  - 若 Brazil 先进球，`P_home_first_goal` 约 **0.079**
  - 若 Norway 先进球，`P_away_first_goal` 约 **0.148**
  - 说明 **早段不能说“任意一队进球后卖”**；更接近 **子策略 A**
- `63' 0:0` 时：
  - `P_pre` 约 **0.075**
  - 若 Brazil 先进球，约 **0.128**
  - 若 Norway 先进球，约 **0.238**
  - 到了这个阶段，**两种首球都能抬高 `1:1`**，但弱势方首球仍然更强

所以：  
**“任意一队进球后卖出”不是通用真理，它受比分时间和强弱结构影响。**

硬条件：

- 当前比分必须是 0-0，且不晚于 `max_entry_minute`。
- `favorite_win_prob`、`home_lambda/away_lambda`、`scoring_motivation_score` 或明确动机证据必须齐全；系统不能臆造奖项/战意。
- `draw` / `1:1` 必须有价格和流动性；只选目标涨幅更高的一个，赔率高只作为同等预期下的次级排序。
- 还必须结合市场结构过滤：
  - `BTTS Yes/No`
  - `Under 2.5 / Under 3.5`
  - `0:0` 与 `1:1` 的价格、流动性、总份额/深度
  如果市场已经明显重压 `0:0`、`Under` 深度极强，而 `BTTS` 被压得很低，则不能把 `1:1` 当成默认保护仓。
- `max_goal_risk_before_exit` 控制持有窗口内先丢进球的风险；高进球动机不等于无脑买，它同时提高"没来得及卖就进球"的风险。
- 退出计划固定：目标价卖出、到时卖出、任意进球立即退出/强提醒；**不持有到结算**。

默认状态：`mode=monitor_only`。若要升级，顺序必须是 paper 重放 → confirm → 小额 auto_guarded；不能因为命中"金靴/大力神杯动机"就直接真钱自动买。

### 3.1c 每日用户比分观点 → 本机评估 / 云端只卖

对应脚本：`scripts/daily_scoreline_evaluator.py`；输入模板：`templates/daily_scoreline_picks.csv`；云端卖出计划：`data/cloud_sell_plans/active_sell_plan.json`。

职责拆分：

- **本机负责买入前评估**：读取用户给的明日比分（如 `2:0|3:0|2:1`），用比分概率模型计算 1X2、让 1 球、总进球区间、目标比分公允价和最高可接受买入价。
- **云端默认只负责卖出**：`auto_sell_manager.py --sell-plan data/cloud_sell_plans/active_sell_plan.json` 读取卖出托管规则；第一笔买入必须由用户手动完成。若同时开启 `--allow-real-reverse-buy`、`.env AUTO_REVERSE_BUY_ALLOW_REAL=1` 且 sell plan 的 `reverse_after_sell.mode=auto_guarded`，则只允许在盈利卖出后用利润小部分反向买回主剧本。
- **1:1 保护仓规则**：若买入 1:1，是为了 0-0 阶段或首个进球后的价格弹性，不是持有到结算；达到目标收益、首球后已有利润、或到时间阈值时卖出。
- **目标比分攻击票规则**：用户选定的比分（如 2:0、3:0、2:1）只在价格低于 `max_entry_price` 时才进入候选；云端按盈利倍数/时间阈值卖出。

命令：

```bash
python3 scripts/daily_scoreline_evaluator.py --date 2026-07-02
```

生成：

- `reports/scoreline_plans/daily_scoreline_2026-07-02.md`
- `reports/trade_plans/daily_scoreline_2026-07-02.json`
- `data/cloud_sell_plans/sell_plan_2026-07-02.json`
- `data/cloud_sell_plans/active_sell_plan.json`

注意：这个流程不会绕过 `AUTO_TRADE_ALLOW_REAL=0`，也不会开启自动买入。若要让云端真实卖出，仍需单独启动 sell manager 并传 `--allow-real-sell`。

### 3.2 10–25 分钟（第一波布局）

| 场上态势 | 候选盘口 | 价格上限 | 不买 |
|---|---|---|---|
| 强队控场但未进 | `moneyline` 强队胜、`team_to_advance` 强队晋级 | ≤ 0.85 进小仓，≤ 0.75 可主仓 | `spread` 强队 -1.5 / -2（怕赢不大胜） |
| 双方节奏慢、射门少 | `total` Under 2.5 | ≤ 0.80 主仓，0.80–0.85 小仓，≥ 0.85 不追大仓 | `total` Over 3.5 |
| 弱队反击有威胁 | `moneyline` 强队不穿盘 + `draw`、`spread` 弱队受让、`total` Under | ≤ 0.65 主仓，0.65–0.80 小仓 | `moneyline` 强队胜大仓 / `spread` 强队 -2 |

### 3.3 25–45 分钟（半场前布局）

| 比分/态势 | 主方向 | 不买 |
|---|---|---|
| 0:0 节奏慢 | `total` Under 2.5、`half_time_draw`、`moneyline` 平、`extra_time` Yes（淘汰赛） | `total` Over 大仓 |
| 0:0 强队狂攻 | `moneyline` 强队胜小仓、`team_to_advance` 强队晋级、`first_to_score` 强队 | 盲买"平局"大仓 |
| 1:0 领先方退守 | `total` Under 2.5、领先队 `moneyline` 不败、领先队 `team_to_advance` 晋级 | `total` Over 2.5、落后队 `moneyline` 胜、`exact_score` 极端比分 |

### 3.4 中场（重新定价窗口）

**币安的最佳重新定价窗口。** 列成对照表：

| 半场比分 | 优先方向 | 不追 |
|---|---|---|
| 0:0 | `total` Under 2.5、`moneyline` draw、`extra_time` Yes（淘汰赛） | exact_score 大比分 |
| 1:0 | `total` Under 2.5、领先队 `moneyline` 不败 | 落后队 `moneyline` 胜大仓 |
| 1:1 | `moneyline` draw、`extra_time` Yes、`penalty` Yes（淘汰赛） | exact_score 0:1 |
| 2:0 | `team_to_advance` 领先队晋级（已贵时不追） | exact_score 高比分追买 |
| 0:1 冷门领先 | 强队 `team_to_advance` 小仓、弱队 `spread` 受让保留 | 强队 `moneyline` 胜大仓 |

中场前已盈利的仓位优先**分批卖** 30% 留仓（见 § 4.2）。

#### 3.4a 强强对话 0:0 的主动加仓提醒

如果满足以下特征：

- 两队都是强队 / 接近强队，赛前不是单边碾压盘
- 半场或 45'–65' 仍然 `0:0`
- 场面没有被某一方明显打穿
- `Under 3.5` 这类**更稳线**仍有正常流动性且价格未极端过热

则系统不应只说“可以买”，而必须**主动检查你当前仓位是否过小**。

默认提醒规则：

- 若 `更稳线` 已经被确认为主推荐，但当前持仓 **低于该场稳定预算的 40%**，必须明确提醒：
  - `当前更稳线仓位偏小，可考虑加仓`
- 若该场进入 60'+ 仍 `0:0`，且 `Under 3.5` 仍未达到极端价，提醒级别进一步上升：
  - `这类强强 0:0 已经证明比赛不相上下，稳定线仓位不足，不应只拿象征性仓位`

本条的核心不是“无脑重仓”，而是防止出现：

- 系统已判断 `Under 3.5` 是更稳主线
- 但只下了一个过小的象征性仓位
- 结果方向对了，却因为仓位太小错失主要盈利

因此以后此类场景，输出里必须写：

- `当前更稳线是否仓位不足`
- `是否建议补到主仓`
- `建议补仓后的总仓位区间`

### 3.4b 总分线迁移规则（解决“小 3.5 / 小 2.5”切换歧义）

同一场比赛里，`total` 推荐不允许只报一个自己记得的 line。必须先把**当前可见的全部 `x.5` line**过一遍，再区分：

- **更稳线**：命中率最高、覆盖更宽的那条 line
- **更优性价比线**：在当前分钟/比分下，赔率回报与公允概率最匹配的那条 line

本工作流默认是**稳定盈利优先**，不是追求单笔多赚。因此：

- 如果 `更稳线` 仍可买、价格没有过热、流动性正常，**默认主推荐必须先给更稳线**
- `更优性价比线` 只能作为第二选择 / 可选增强，不得仅因为回报更高就顶替更稳线
- 只有当更稳线已经**明显过热 / 无流动性 / 不可成交 / 与剧本不一致**时，才允许更薄的 line 升为主推荐

常见情况（稳定优先口径）：

- `44' 0:0`：`小 3.5` 往往是**更稳线**；若 `小 2.5` 价格仍不贵，可能已经是**更优性价比线**
- `HT/52' 0:0`：随着剩余时间减少，`小 2.5` 可能从"候选"升级为**次选增强**；只有 `小 3.5` 已过热或不可执行时，`小 2.5` 才升为主推荐
- `60'+ 仍 0:0`：若 `小 2.5` 已过热，而 `平局 / 晋级加时 / BTTS No` 更便宜，就不应机械继续推 `小 2.5`

强制说明规则：

1. 如果最后主推 `小 2.5`，但 `小 3.5` 仍可买，必须写清：
   - `小 3.5 = 更稳`
   - `小 2.5 = 更优性价比`
   - 以及**为什么没有选更稳线做主推**（例如更稳线已明显过热）
2. 如果从 earlier state 的 `小 3.5` 切到 later state 的 `小 2.5`，必须写：
   - **具体分钟**
   - **具体比分**
   - **为什么切换**（剩余预期进球下降 / 小 3.5 太贵 / 小 3.5 无法成交 / 小 2.5 才是唯一仍可执行的稳定方案）
3. 如果无法拿到当前总分各 line 实时报价，只能给：
   - `最稳候选`
   - `最优候选`
   - `等待价格确认`
   不能伪装成已经完成 line 比较。

### 3.5 45–60 分钟（验证剧本）

只在剧本"被验证"后才加仓。例如：

- 0:0 + 防守球员被换上 → 加 `total` Under 加时
- 1:0 + 领先方换上时间型球员 → 加 `total` Under、加领先队不败
- 1:1 + 双方都换上后腰 → 加 `extra_time` Yes（淘汰赛）

剧本被推翻（如 0:0 突然 0:1）→ 进入 § 3.7 反向止损或弃单。

### 3.6 60–75 分钟（淘汰赛关键窗口）

**适用于淘汰赛**：60 分钟仍平时，加时/点球候选才被激活。

价格阶梯：

| 当前价 | 处置 |
|---|---|
| ≤ 0.62 | 可主仓（受 `phase_exposure.second_60` 上限） |
| 0.62 – 0.80 | 小仓 |
| 0.80 – 0.90 | 不追大仓；只允许"分仓加 1 注小仓" |
| 0.90 – 0.95 | 不买（除非已持仓在补对冲，对冲单 ≤ 单仓上限 30%） |
| ≥ 0.95 | 不买（由 `auto_trade_policy.late_stage_price` 接管，进入 X 级） |

附加约束：**距结算 > 20 分钟** 才允许新开主仓，避免滑点/锁单 / 报价过期（`expireAt`）。

### 3.7 75+ 分钟：只做两类交易

**A. 锁利润（首选）**：

- 赛前/上半场买入的 `total` Under、`moneyline` draw、`extra_time` Yes 已大涨 → **分批止盈**
- 默认阶梯（见 `live_trade_policy.yaml.take_profit_ladder`）：
  - 涨到入场价 × 1.4 → 卖 30%
  - 涨到入场价 × 1.7 → 再卖 30%
  - 涨到 ≥ 0.90 → 全部卖出（避免临结算滑点）

**B. 反向小博（可选 / 娱乐型）**：

只在市场极端时使用，仓位受严格限制：

- `penalty` Yes 已 ≥ 0.98 / `total` Under ≥ 0.99 / `moneyline` draw ≥ 0.99 → **不追正向**
- 允许极小仓反方向（如 `extra_time` 前绝杀 No、`total` Over 小额、`next_goal` 落后方）
- **每场最多 1 张反向票，单笔 ≤ 5 U**（`reverse_dabble_max_usdt`）
- **不计入 lean_score 主仓评估**；亏损不补回风险池（见 SKILL.md 已有的"never refill risk budget" 原则）

### 3.7b 卖出紧迫度规则（解决“挂太高卖慢了”）

卖出前先做分类，不允许只说“卖”，必须先判断是：

- **立即卖出**
- **可拖一点**

#### A. 立即卖出

满足任一条就按 **立即卖出** 处理，不挂高价慢等：

1. **窄盘口**：`exact_score`、薄流动性 `spread`、薄流动性 `first_to_score`
2. **时间衰减快**：60' 以后、而且仓位价值主要靠“剩余时间 + 尚未发生的事件”
3. **剧本已经弱化/失效**：例如 `1:1` 在 65' 仍是 `0:0`，需要两队都进球才能兑现
4. **已进入卖出窗口但利润不深**：小赚 / 小亏 / 回本附近，优先保执行，不为多卖 2-5 个点去赌流动性
5. **同类更稳仓已在手里**：比如同时有 `team_to_advance`、`under 3.5`，那 `exact_score 1:1` / `moneyline 90分钟胜` 应优先退出

执行规则：

- 优先 **立刻成交**
- 不挂超过当前可卖价太多的价格
- 若做分批，也应在 **30–90 秒** 内完成，不允许长时间排队

#### B. 可拖一点

只有满足以下特征，才允许 `可拖一点`：

1. **宽盘口**：`team_to_advance`、`total`、主流 `moneyline`
2. **流动性足够**
3. **剧本仍然成立**
4. **仓位不是强时间衰减型**
5. **已有合理利润垫**

执行规则：

- 允许先挂一个略优价格
- 但必须给 **时间上限**（默认 60–180 秒）
- 到时未成交 → 立刻按可成交价卖

#### C. 这次事故写成明确样例

`Brazil vs. Norway`

- `BRA 1:1 NOR | Yes`：属于 **立即卖出**
  - 原因：`exact_score` + 60'后 + 时间衰减快 + 需要后续两队都进球
- `Brazil | Yes（90 分钟胜）`：在 65'+ 仍 `0:0` 时，也偏 **立即卖出**
  - 原因：90 分钟窗口快速缩短，且同场已有更宽的 `Brazil to advance`
- `Brazil to advance`：通常属于 **可拖一点**
  - 原因：更宽盘口，可覆盖加时/点球
- `Under 3.5`：通常属于 **可拖一点**
  - 原因：宽盘口、剧本与时间方向一致

## 4. 赛中 10 条固定纪律

1. **不在 0–10 分钟乱买**（`opening_window_0_10.buy_blocked=true`）。
2. **不追 ≥ 0.90 的大仓**（与 `late_stage_price=0.95` 协同：0.90 是大仓上限，0.95 是任何买入上限）。
3. **不追 ≥ 0.95 的临结算单**（与 `auto_trade_policy.yaml` 完全一致）。
4. **每次买入必须有退出条件**（止盈价 / 止损价 / 巨鲸反向条件 至少一条）。
5. **每场最多 2–3 个核心方向**（`max_core_directions_per_match=3`）。
6. **先宽盘口（`team_to_advance` / `total` / `moneyline`）后窄盘口（`exact_score`）**。
7. **先 `total` / `team_to_advance` / `spread`，最后才考虑 `exact_score`**。
8. **大户信号只做方向，不复制金额**（见 `whale_monitoring.md`）。
9. **已经盈利的仓位必须分批卖**（见 § 3.7）。
10. **同一剧本不能无限叠仓**（与 SKILL.md "single outcome ≤ 35% budget" 协同；本文件叠加"同剧本累计 ≤ 单场预算 60%"）。

## 5. 推荐排序（与现有保持一致）

> 本节不重复 `auto_trade_policy.md` 已有的 8 步排序。
> 在那 8 步基础上，赛中阶段还要再叠加："是否处于允许买入的阶段" → "价格阶梯是否允许该仓位级别"。

完整顺序：

1. 是否能买（市场 OPEN、有流动性、白名单内、阶段允许）
2. 当前市场大方向
3. 巨鲸是否同向（含 smart_money 加权）
4. 盘口有没有突然变化
5. 足球剧本是否一致（剧本 A/B/C/D）
6. 价格阶梯允许的仓位级别（见 § 3.6 与 `live_trade_policy.yaml`）
7. EV 是否还能接受
8. 仓位是否过重（叠加"同剧本 ≤ 60% 单场预算"）

## 6. 输出格式（在 `auto_trade_policy.md` 之上补"赛中字段"）

固定输出块，统一 `玩法 + 盘口 + 选项` 用词：

```
比赛：
时间 / 比分：             # 例：65 分钟 / 1:1
玩法：                    # moneyline / spread / total / team_to_advance / exact_score / penalty / extra_time
盘口：                    # 与 binance_prediction_api.md 关键词一致
选项：
当前价格：
市场概率：
巨鲸信号：               # 强/中/弱 + 顺向钱包数 + smart_money_usd
是否异常调动：           # abnormal_event id 或 N/A
剧本对齐：               # 剧本 A/B/C/D 中的哪一个
推荐动作：               # 主仓 / 小仓 / 观察 / 分批卖 X% / 反向小博 / 不买
建议金额：               # USDT
追价上限：
止盈：                    # 阶梯价 1.4× / 1.7× / 0.90 全清
止损：                    # 价格阈值 + 大户反向条件
不买理由：               # 阶段缓冲 / 价格透支 / 剧本反向 / 流动性不足
已扫描市场族：           # 9 个市场族的检查摘要，不可省略
落选市场：               # 至少列出排在已选项之前的落选族及原因
更稳线 / 更优线：        # total / spread 必填；若相同可写“相同”
推荐迁移说明：           # 同一场里从 A 线切到 B 线时必填；否则写 N/A
```

补充：Binance 足球市场默认完整结构（由用户确认，除非当前 UI 明确缺失）：

- 晋级球队：主队晋级 / 客队晋级
- 全场胜平负：主胜 / 平 / 客胜，各自 `Yes/No`
- 精准比分：`0:0` 至 `3:3` + `other score`，每个都有 `Yes/No`
- 总分盘：`0.5` 至 `8.5`，每条都是 `Over/Under`
- 双方皆得分：`Yes/No`
- 半场结果：主胜 / 平 / 客胜，各自 `Yes/No`
- 让分盘：`-1.5` 至 `-5.5`，每条扫描主队侧 / 客队侧
- 角球：仅 `8.5 Over/Under`
- 率先进球：主队 / 客队 / 都不进球

若本次 live 页面没有展示其中某族或某 line，必须在输出里标成：

- `已确认购买项`
- `未确认购买项`

不能因为没展开到就默认不存在。

示例：

```
比赛：荷兰 vs 摩洛哥
时间 / 比分：65 分钟 / 1:1
玩法：team_to_advance
盘口：Team to Advance
选项：摩洛哥晋级
当前价格：0.52
巨鲸信号：强，3 个 smart_money 顺向加仓 +$72k
剧本对齐：剧本 C（弱队爆冷）
推荐动作：小仓买入
建议金额：30 U
追价上限：0.58
止盈：价格到 0.70 卖 30%，到 0.85 再卖 30%，≥ 0.90 清仓
止损：价格跌破 0.42 或大户反向换边
不买理由：N/A
```

## 7. 与其它文件的关系

- 阈值/纪律工程值 → `templates/live_trade_policy.yaml`（不与 `auto_trade_policy.yaml` 重复）
- 报价 / 下单流程（`Get Quote → Place Order`）→ `binance_prediction_api.md`
- 信号评分 / 巨鲸画像 → `whale_monitoring.md`、`auto_trade_policy.md`
- 战略级提升路线图 → `improvement_proposals_2026.md`（不在本文件复述）

## 8. 不做（明确）

- ❌ "传言 / 论坛 / Twitter 情绪"信号（与 SKILL.md "ignore 必中/emotional picks" 一致）
- ❌ 在 0–10 分钟内开主仓（除非 60 秒内 ≥ 8% 错价 + 多个 smart_money 顺向）
- ❌ 在价格 ≥ 0.95 追入（任何时段）
- ❌ 在距结算 < 20 分钟开新主仓
- ❌ 单场超过 3 个核心方向 / 同剧本超过单场预算 60%
- ❌ 把反向小博票计入主仓评估或风险池补仓

## 9. 赛中阈值配置说明（`templates/live_trade_policy.yaml`）

> 本节解释 `live_trade_policy.yaml` 每个字段含义。该文件由 skill 内置的简化 YAML
> 解析器 `binance_common.load_policy` 读取（仅支持两层嵌套 + 列表 + 标量）。写入约束：
> **内联注释前必须 ≥2 个空格；父级键名后不能写内联注释；列表必须放在二级子键下**
> （如 `in_play_market_priority.order`），否则赛中循环读不到。改动后务必用
> `python3 -c "from binance_common import load_policy; print(load_policy('templates/live_trade_policy.yaml'))"` 验证。

### 9.1 触发与执行（核心：比分优先 + 盘口确认，没恐慌就撤单）

`panic_confirm` —— 进球/红牌等比分事件发生后，必须在盘口上拿到"足够证据"才执行，否则撤单、不做无效买卖：

| 字段 | 默认 | 含义 |
|---|---|---|
| `require_goal_event` | true | 比分优先：先有比分事件才进入恐慌确认 |
| `window_seconds` | 120 | 事件后多少秒内观察盘口反应 |
| `min_price_move_pct` | 6 | 窗口内价格反向变动 ≥6% 才算"真恐慌" |
| `min_smart_money_confirm` | 2 | 盘口确认：≥2 个 smart_money 顺向 |
| `min_volume_jump_usd` | 50000 | 或窗口内成交量激增 ≥ 此值 |
| `no_panic_cancel` | true | 超时无恐慌证据 → 撤掉挂单/不执行 |
| `cancel_cooldown_seconds` | 60 | 撤单后冷却秒数，避免来回挂撤 |

执行模式由 `trade_mode_in_play` 控制（默认 `monitor_only`；小额全自动用 `auto_guarded`，受 `auto_trade_policy.yaml.auto_guard` 限额约束）。

### 9.2 阶段最大敞口 `phase_exposure`（USDT）

单场预算内分阶段封顶，与 `auto_guard.max_match_exposure_usdt` 协同（取更严者）：

| 阶段 | 默认 | 说明 |
|---|---|---|
| `pregame` | 100 | 赛前总仓 |
| `early_0_25` | 30 | 0–25 分钟（含 0–10 缓冲期，基本只观察） |
| `mid_25_45` | 80 | 25–45 分钟（半场前布局） |
| `halftime` | 80 | 中场（最大重新定价窗口） |
| `second_60` | 80 | 下半场 45–75 分钟（含 60–75 淘汰赛关键窗口） |
| `late_75` | 40 | 75+ 分钟（基本只允许止盈或微仓反向） |

### 9.3 价格阶梯与追价上限 `price_ladder` / `chase_cap`

- `price_ladder`：按仓位级别的入场价上限（主仓 ≤0.80、小仓 ≤0.90、晋级/加时主仓 ≤0.62），`no_buy_cap=0.95` 与 `auto_trade_policy.late_stage_price` 一致。
- `chase_cap`：追价红线 —— `no_chase_big_position_price=0.90`（≥0.90 不追大仓，只允许微仓补对冲）、`no_buy_price=0.95`（≥0.95 任何买入都不追）、`hedge_max_pct_of_position=30`（0.90–0.95 仅允许对冲单 ≤ 持仓 30%）。

### 9.4 分批止盈 / 止损 `take_profit_ladder` / `stop_loss`

- `take_profit_ladder`（分批止盈，扁平多键，解析器不支持 list-of-dict）：`tp1_mult=1.4` 卖 `tp1_sell_pct=30%` → `tp2_mult=1.7` 再卖 `tp2_sell_pct=30%` → 价格 `tp3_price_gte=0.90` 时 `tp3_sell_pct=100%` 全清。
- `stop_loss`：`avg_price_mult=0.70`（价格跌破 avgPrice×0.70，即回撤 `drawdown_pct=30%`）或 `whale_reverse_exit=true`（大户反向换边即离场）；`hard_stop_minutes_before_settlement=10`（距结算 <10 分钟未盈利无条件清仓）。

### 9.5 抄底强队 `reload_favorite`

落后强队/平局留结算仓的入场条件：`enabled=true`、价格跌破 `price_drop_below=0.45`、剩余时间 `min_minutes_remaining>20` 分钟、单仓 ≤ `max_usdt=30`、需 `require_smart_money_hold=true`（smart_money 仍持有/未反向才算足够证据）、`keep_for_settlement=true`（默认留结算，不参与分批止盈）。

### 9.6 其它字段（沿用既有）

`opening_window_0_10`（0–10 缓冲期与错价例外）、`late_window_60_75`（60–75 加时/点球阶梯）、`max_core_directions_per_match=3`、`max_same_script_exposure_pct=60`、`reverse_dabble`（75+ 反向小博，单笔 ≤5U、每场 ≤1 张、不进主仓评估）、`in_play_market_priority.order`（盘口优先级）、`allowed_in_play_markets.markets` / `blocked_in_play_markets.markets`（赛中盘口白/黑名单）、`execution_constraints`（报价过期 8 秒重报）。

> 任何字段与 `auto_trade_policy.yaml` 冲突时，一律以后者为准（`late_stage_price=0.95`、`auto_guard` 限额）。
