# jc-football-ev 提准方案 2026

> 决策文档，**不含代码改动**。看完之后由用户拍板要不要做、做哪些、什么时候做。
> 来源全部用真实 URL 标注，可逐条复核。

---

## 实战验证：SYS-RSA-CAN-073（2026-06-29，净 +1016）

南非 vs 加拿大三玩法组合命中：
- 客胜（加拿大）+ 0:1 比分 + 总进球 1
- 同剧本三方向，体现"完整三源 + 风险容忍 + 同剧本"是最优结构
- 反例：06-24~06-28 多日空仓反而避免猜测下注，验证"无 edge 时不开仓"

**启动 CLV 回溯（P0）前提**：先归档 06-24~06-28 的 sporttery slate，不要直接删（已 mv 到 data/_archive/）。

---

## TL;DR（2 分钟决策版）

- 当前系统的数据已经足够多，但**多源融合层薄、对照基准缺、聪明钱缺历史背书**——下一阶段提准重点不是再加 4 个数据源，而是把现有信号"互相校验"和"事后回溯"打通。
- **EV 公式不用改**：现在的 `EV = adj_prob × SP - 1` 就是正确的"raw EV"。
  真正缺的是 **CLV（Closing Line Value）回溯审计** 和 **fractional Kelly 仓位**——前者验证"你的概率有没有比市场更准"，后者把仓位与置信度挂钩。
- **playmobil/worldcup-forecast** 不要本地跑（PyMC 太重），但要借鉴它的 **3 件事**：
  1. 结构化先验作为"市场无关基线"（Klement 思路）；
  2. **walk-forward + paired bootstrap 显著性**作为"任何新信号要进系统的门槛"；
  3. README 里那张"什么有效什么没用"的诚实台账——我们自己也要建一份本地版。
- **巨鲸的"上届记录"** 用 Polymarket Data API 完全可以做：`/trades + /positions + /closed-positions` 拉历史 PnL，但**样本极小（10–20 场结算市场）**，所以只能当"额外排序信号"，不能当主仓决策依据。
- **每晚 20:30 自动生成"明天比赛方案"** 工程上就是新增一个 systemd timer（`OnCalendar=*-*-* 12:30:00 UTC`），把现有的 `daily_world_cup_scan.py --with-profiles --push` + 一个新的"明日方案汇总"步骤串起来——**建议替换 `jc-daily-analysis`，不要叠加**，否则推送噪音翻倍。
- 优先级路线图见文末第 7 节。**P0（本周）**：CLV 审计 + 20:30 timer + fractional Kelly；**P1（一周内）**：ClubElo + The Odds API 共识基准；**P2（待定）**：聪明钱历史 PnL 回溯 + 本地 Poisson 进球分布。

---

## 1. 当前系统盘点

### 1.1 已经在用的数据源

| 数据源 | 用途 | 接入方式 | 评估 |
|---|---|---|---|
| Polymarket Gamma API | 事件/markets/outcomePrices/volume/liquidity/24h 价差 | `fetch_polymarket_event.py`、`daily_world_cup_scan.py` | **强**，公开免认证，世界杯流动性也够 |
| Polymarket Data API | 顶级持仓 `/holders`、钱包 `/value`、`/positions` | `fetch_market_holders.py`、`profile_wallets.py` | **强**，但只看"当前"快照，缺历史 PnL 维度 |
| Polymarket CLOB API | 公开 `book/midpoint/spread/price` | 目前只在 `polymarket_api.md` 提及，未常态化使用 | **可选**，未真正接入 |
| Signana | 1X2 模型概率（$10000 stake 三分） | 截图 + `signana_stakes_to_probs.py` | **中**，是 `worldcup-forecast` 同一作者运营的展示页，模型与本项目同源，存在共线性风险 |
| 中国体彩 Sporttery | 5 种玩法 SP、单关/过关、`单` 标记 | `fetch_sporttery_odds.py`（强制不走代理） | **强**，唯一的"执行端真实赔率" |
| 币安 Prediction API | 盘口/Quote/Order，目前等维护 | `binance_*` 系列 | **暂未真实下单**，纸面流程已铺好 |
| 飞书 webhook | 通知通道 | `notify.py` | **强**，国内直连稳定 |
| 白鹿 LLM（bailu-apex-25b） | 翻译/重排 | `summarize_and_push.py` + `jc-llm-summary.timer` | **辅助**，不决策 |

### 1.2 信号维度（现有评分体系）

引用 `references/whale_monitoring.md` 的 `lean_score`：

- 35% × 加权顺向 USD 占比
- 15% × 聪明钱奖励
- 15% × 流动性
- 10% × 24h 价格方向一致
- 10% × 价格性价比
- 10% × 对冲干净度
- 5% × 机器人占比惩罚

钱包六分类：`smart_money / directional_whale / hft_bot / market_maker / safety_farmer / unknown`，
权重 1.00 / 0.80 / 0.10 / 0.05 / 0.05 / 0.40。

### 1.3 现有 EV/概率融合规则（`jc_ev.py`）

- 来源加权：`manual 0.35 / signana 0.25 / poly 0.25 / opta 0.20 / elo 0.15 / bookmaker 0.20 / poisson 0.20 / xg 0.20`，但实际**很少有 4+ 源同时存在**，大多数比赛只有 Signana + Polymarket（共线性高）。
- 双源时：`base_prob = 0.45 × signana + 0.55 × poly_norm`，分歧惩罚 `min(0.04, 0.35 × |signana − poly|)`。
- EV 公式：`EV = adj_prob × Sporttery_SP − 1`，2x1 加 `0.90` 相关性折扣。

### 1.4 现有定时任务（服务器 systemd）

- `jc-whale-daily.timer` 每 30 秒：高频异动
- `jc-daily-scan.timer` 每 4 小时：硬数据扫描 + 推送
- `jc-daily-analysis.timer` 每 12 小时：全画像扫描 + 推送
- `jc-llm-summary.timer` 主扫描后：LLM 中文简报

### 1.5 短板自评

1. **概率层共线**：Signana 和 Polymarket 共线（Signana 同作者公开模型 + 市场参考），双源加权≠两个独立信号。
2. **缺事后审计**：现在系统从来不回看"我下单的价格 vs 临结算价"——也就是没有 CLV 报表。
3. **巨鲸"聪明"是当前定义**：smart_money 用的是"组合 ≥ $30k + 历史 PnL > 0"，但 PnL 历史只从 `/positions` 算当前未平仓盈亏，**没有累积已结算盈亏**。
4. **仓位不是 Kelly**：`generate_trade_plan.py` 是按 `signal_score` 比例分配桶预算（70% 主仓 / 30% 攻击），没有"概率边际 × 凯利分数"的 sizing。
5. **没有冠军/晋级模型**：所有判断是"逐场 1X2"，没有结构化先验或锦标赛 Monte Carlo。

---

## 2. playmobil/worldcup-forecast 借鉴清单

### 2.1 项目本身的诚实底色

来源：[README.md](https://github.com/playmobil/worldcup-forecast/blob/main/README.md)、[docs/DESIGN.md](https://github.com/playmobil/worldcup-forecast/blob/main/docs/DESIGN.md)。
（注：仓库中 `docs/FINDINGS.md` 实际不存在，README 内的"诚实发现"表就是台账正文。）

项目核心结论摘抄（带链接以便复核）：

> "经过穷尽式搜索后，模型已经位于结构效率前沿，而博彩市场非常难以击败。"
> "16 场已结算，收益很大程度上来自异常高的平局率（16 场里有 8 场打平）；
> 两场平局大冷门占了盈利约七成。对着庄家约 5.9% 的水位，该策略整体期望可能为负。"

即作者**自己都不声称击败市场**。这是这个项目最大的价值——它把那些常见的"看起来有用"的想法逐一证伪了。

### 2.2 诚实台账（README 表格摘抄）

| 想法 | 项目结论 |
|---|---|
| 无泄漏 Elo（K=40）+ 结构先验 | ✅ 稳健基线 |
| 温度校准 + 中立场平局提升 | ✅ 小幅但显著 |
| 模型平均（Bayesian + Elo-logit） | ✅ 降低方差 |
| 阵容身价作为强度锚点 | ✅ 强弱悬殊比赛与敏锐市场距离缩小约 30% |
| FIFA vs Elo 锚点 | ➖ 平手 |
| 额外特征（状态、休息、洲际足联） | ➖ 没有显著收益 |
| 历史交手记录（H2H） | ❌ 控制强度后几乎为零 |
| Dixon-Coles 低比分修正 | ❌ 本数据集上 rho ≈ 0 |
| LightGBM + isotonic 校准 | ❌ 稀疏数据上过拟合，显著更差 |

### 2.3 建议借鉴（具体到本项目）

| 借鉴点 | 怎么用 | 不复制原因 |
|---|---|---|
| **结构化"独立轨道"** | 维护一个"市场无关"的基线概率：`structural_p = standardize( FIFA_z + log_squad_value_z + climate_inverted_U + host )`。仅一次性输入 2026 快照，不需要 PyMC | 不复制 Klement 因素就只剩"跟市场" |
| **walk-forward + paired bootstrap 显著性** | 任何新加的信号（Elo 项、共识赔率、Polymarket account 等）都必须在历史世界杯/欧洲杯样本上做样本外评分；只有 95% CI 不跨 0 才采纳 | 防止我们也把 LightGBM 那种伪 alpha 搬进来 |
| **诚实台账**（FINDINGS） | 在 `references/` 里建一份 `local_findings_ledger.md`，每个新加进系统的因子都登记入账："采纳/平手/拒绝 + log-loss 差异 + CI" | 否则一年后会忘记哪些是有效的 |
| **校准（temperature scaling + 中立场平局提升）** | 当所有概率融合完后，做一次温度缩放：`p_calibrated = softmax(log(p) / T)`，T 用历史样本做最大似然拟合 | 直接用 Bayesian 后验不现实，但一个标量 T 几乎是免费午餐 |

### 2.4 **不要**借鉴的部分

- **PyMC 分层贝叶斯 Poisson**：在 Azure B2als_v2（2 vCPU + 4G RAM + 2G swap）上跑非平凡的 PyMC `fit()` 是煎熬。本地用 `worldcup-forecast` 的概率结果（即 Signana 页面）即可。
- **LightGBM/集成学习**：作者亲自证伪，过拟合在国家队稀疏数据上很严重。
- **历史交手记录（H2H）**：控制强度后几乎为零；现在系统也没用，继续不用。
- **Dixon-Coles ρ**：作者证伪在国际队数据上 ρ≈0；如果以后要做 Poisson 进球分布，直接用普通独立 Poisson 就好。

### 2.5 Signana 与本项目的关系（必须明确的事）

Signana 公开页（[signana.com/worldcup/predictions](https://www.signana.com/worldcup/predictions)）就是 `worldcup-forecast` 同一作者运营的展示。也就是说当我们的系统同时用 Signana 概率和"独立模型"时，**两者并不真正独立**。

**推论**：
- 现在 `base_prob = 0.45 × signana + 0.55 × poly_norm` **不是两个独立信号**——它是一个"模型 vs 市场"的对比，且模型来自 playmobil/worldcup-forecast 这一家。
- 真正的多源应该是 **Signana（playmobil）+ Polymarket 共识 + Bookmaker 共识 + ClubElo 派生 + 我们自己的 structural anchor**，至少 3 个数据生成过程独立。

---

## 3. 数据源扩充建议（可行性 + 成本）

每条按【实施成本：0/低/中/高】+【提准潜力：低/中/高】打分。

### 3.1 ClubElo（国际队 Elo 派生）

- **来源**：[`http://api.clubelo.com/YYYY-MM-DD`](http://clubelo.com/API)、[`http://api.clubelo.com/CLUBNAME`](http://clubelo.com/API)
- **数据**：每日 TSV，无认证。
- **注意**：ClubElo 主要是**俱乐部** Elo；国家队 Elo 在 [eloratings.net/World.tsv](https://www.eloratings.net/World.tsv)（无官方 JSON API，但 TSV 直接可下，无认证；参考 [`steodose/world-cup-2026/fetch_ratings.py`](https://github.com/steodose/world-cup-2026/blob/main/fetch_ratings.py)）。
- **怎么进入系统**：每日一次抓全表，按 队 → Elo 写入 `data/elo_ratings_<date>.csv`；用 logistic：`p_home = 1 / (1 + 10^((elo_away - elo_home - HFA) / 400))`。然后作为 `elo_prob` 列进入 `jc_ev.py` 的现有融合（占 15%）。
- **成本**：0–低（10–30 行 Python，一个 cron）。
- **潜力**：中。Elo 本身在 `worldcup-forecast` FINDINGS 里被验证为"稳健基线"，加进去后能给 Polymarket/Signana 提供一个**真正独立**的第三方对照。

### 3.2 The Odds API（多家博彩公司共识赔率，devig 后作 bookmaker consensus）

- **来源**：[https://the-odds-api.com/](https://the-odds-api.com/)
- **免费层**：500 credits / 月。**注意 credits ≠ requests**：每次请求消耗 `markets × regions` credits。世界杯每天 0–4 场，单次拉 `h2h, totals, spreads` × `eu, uk` = 6 credits/请求，每天 1 次 → 月 ≈ 180 credits，正好够用。([the-odds-api.com 文档](https://the-odds-api.com/liveapi/guides/v4/api-error-codes.html)；[OddsPapi 解析](https://oddspapi.io/blog/the-odds-api-free-tier-limits/))
- **限制**：免费层不含 historical 数据（×10 倍 credits）；免费层基本是 soft books（PaddyPower、Bet365 等），sharps（Pinnacle）需付费。
- **怎么进入系统**：每天一次拉"明天的 1X2 + 大小球"，devig 公式 `p_i = 1/odds_i / sum(1/odds_j)`，多家平均后作为 `bookmaker_consensus_prob` 列进入 `jc_ev.py`。
- **成本**：低（注册 + 1 个抓取脚本）。
- **潜力**：中-高。这是除 Polymarket 之外**真正的市场共识**，且和 Polymarket 不同源——能戳破单一交易所的偏差。

### 3.3 Polymarket CLOB API（实时盘口深度、最近成交）

- **来源**：[docs.polymarket.com/trading/orderbook](https://docs.polymarket.com/trading/orderbook)、`GET https://clob.polymarket.com/book?token_id=...`、`POST /books` 批量。
- **公开 + 无认证**（读取端）。同样有 WebSocket `wss://ws-subscriptions-clob.polymarket.com/ws/market`。
- **加值**：可以判断"top-5 levels 总深度"。如果 < $100，价格不可靠（参考 [polymarkets.co.il 指南](https://polymarkets.co.il/en/bots/polymarket-clob-orderbook-api/)）。也能拿 `last_trade_price` 和 `tick_size_change`（≥0.96 时 tick 变化）来做盘口质量过滤。
- **怎么进入系统**：在 `daily_world_cup_scan.py` 抓 outcomes 时附加 `top5_depth_usd` 和 `bid_ask_spread`；阈值低于设定值则把该 row 标 `low_liquidity`，自动降级到观察。
- **成本**：低（已在 `polymarket_api.md` 提及，没有阻塞）。
- **潜力**：中。主要解决"低流动性导致 Polymarket 价格漂移"的伪信号。

### 3.4 martj42/international_results（历史对决数据）

- **来源**：[github.com/martj42/international_results](https://github.com/martj42/international_results) 主分支 `results.csv` 直链（CC0，1872–2026，~49,000 场）。
- **价值**：用来**回测**，不直接进系统决策。可用于：
  - 校准温度参数 T；
  - paired bootstrap 显著性检验任何新加因子；
  - 训练（如以后做）一个本地 Poisson `(lambda_home, lambda_away)`。
- **成本**：0（直接 `pd.read_csv` 即可）。
- **潜力**：低（直接提准）/ 高（作为验证基础设施）。
- **注意**：playmobil/worldcup-forecast 已经用了这个数据，所以**不要把它当成"独立第四个源"**——只用于本地审计。

### 3.5 Sofascore / FotMob（伤停、首发、xG）

- **来源**：均为**未授权的私有 API**。需要 `curl_cffi` 做 TLS 指纹冒充 Chrome（参考 [pseudo-r/Public-Sofascore-API](https://github.com/pseudo-r/public-sofascore-api)、[pseudo-r/Public-FotMob-API](https://github.com/pseudo-r/Public-FotMob-API)、[Kirill52300/sofascore_api](https://github.com/Kirill52300/sofascore_api)）。
- **数据**：首发阵容、伤停、最近 5 场 xG。
- **怎么进入系统**：仅作为 `news_adjustment` 的硬证据来源（±0.03 量级，封顶 ±0.08）；不要把 xG 当成独立模型概率源用。
- **成本**：中（依赖 `curl_cffi`，反爬不稳定，做不到 24/7 可用）。
- **潜力**：中。`worldcup-forecast` FINDINGS 已经说"额外特征（状态、休息）➖ 没有显著收益"，所以期望不要太高。
- **风险**：抓取不稳定 + 法律灰色地带；优先级建议为 P2。

### 3.6 unofficial worldcupelo.com（备选 Elo 路线）

- **来源**：[github.com/adamtpang/worldcupelo](https://github.com/adamtpang/worldcupelo) 提供 `GET /api/rankings`、`GET /api/match/[t1]/[t2]?venue=neutral` 等无 key endpoint。
- **价值**：现成的对决预测端点，省去自己写 logistic 转换。
- **风险**：第三方维护，2026 后是否还在线不可保证。建议作为 `clubelo + eloratings.net` 的"对照参考"，不当主源。

### 3.7 **不建议加**的数据源（明确）

- ❌ Twitter / Telegram 群情绪 / "传言帖子"——用户已明确拒绝。
- ❌ 任何要 Selenium / Playwright 长时间常驻的源（Azure B2als_v2 跑不动）。
- ❌ 任何要付费数据（除非用户决定升级 The Odds API 到 $30/月 sharp tier）。
- ❌ 重新实现 PyMC Bayesian Poisson——直接用 Signana 结果。
- ❌ H2H 历史交手——`worldcup-forecast` 已经证伪。

---

## 4. EV 计算建议（最佳实践）

### 4.1 当前公式没问题，但只是"决策的一半"

现有 `jc_ev.py` 里：

```text
adj_prob = base_prob - uncertainty_penalty + news_adjustment + ...
EV = adj_prob × Sporttery_SP - 1
```

这就是 **`p × payout - 1`**（用户问题里的第一种）。数学上是对的。它**回答的是"这一票期望赚多少"**，不回答两件事：
1. **该买多少**（仓位）。
2. **我估的 `p` 到底准不准**（事后审计）。

### 4.2 三件互补的东西

| 概念 | 公式 | 回答什么 | 在本项目里的角色 |
|---|---|---|---|
| **Raw EV** | `EV = p × payout − 1` | "这一票期望几何？" | **决策入口**——保留现状 |
| **Kelly Criterion** | `f* = (b × p − q) / b`，`b = SP − 1` | "该投多少？" | **仓位**——把 `signal_score 比例` 换成 fractional Kelly |
| **CLV (Closing Line Value)** | `CLV = log(p_我的入场价 / p_临结算价)` 或 `(close_price − entry_price) / entry_price` | "我的概率有没有比市场更准？" | **审计**——下单后 24h 跑一次回溯，写报表 |

引用 [MarketMath: CLV 指南](https://marketmath.io/blog/closing-line-value)：

> "你的 200 把胜率大多是噪音，你的 200 把平均 CLV 是信号。
> 流程是：先 devig 找真实隐含概率 → 用 EV 判断是否有边 → 用 Kelly 决定仓位 → 用 CLV 验证边是真的。"

引用 [PredictEngine: Polymarket CLV](https://www.predictengine.ai/blog/polymarket-closing-line-value)：

> "Polymarket CLV 阈值参考：+2-5 cents 表示真实可持续优势；500+ 笔交易后正 CLV 几乎必然对应正 P&L。"

引用 [Compare n' Bet: Advanced Kelly](https://comparenbet.org/guide-advanced-kelly)：

> "Full Kelly 仅在边的估计**确知**时最优。考虑估计误差后，最优分数变为 `f_opt ≈ f_kelly / (1 + (σ_e/e)²)`。
> 当噪声与边相当时，half Kelly 是贝叶斯意义上的最优——不只是保守。
> 大多数零售下注者：quarter Kelly。"

### 4.3 落到本项目的具体建议

**A. Raw EV** —— 保持不变。`jc_ev.py` 里现有的 `EV = adj_prob × SP - 1` 不动。

**B. Fractional Kelly 替换"signal_score 比例分配"**

- 现在 `generate_trade_plan.py` 里：
  ```text
  raw = bucket_budget × (signal_score / total_signal_score)
  ```
  这把高 signal_score 给高金额，但完全没考虑 odds 大小。
- 建议改为：
  ```text
  f_full = (adj_prob × (SP - 1) - (1 - adj_prob)) / (SP - 1)
  f_used = max(0, min(0.25, f_full × 0.25))      # quarter Kelly + 25% 上限
  stake = bankroll × f_used
  ```
  默认 `quarter Kelly`，且单票仓位不超过 25% 当日预算（这条已经在 `SKILL.md` 里以"单一 outcome 不超过 35% 总预算"形式存在，可以收紧到 25%）。
- 出现负 `f_full`（即负 EV）时仓位 = 0；不要"风险容忍"层拿 Kelly 加权。

**C. CLV 审计**（事后）

- 每天结算之后：抓出昨天系统给过推荐的所有 outcome，找到它的 Polymarket `last_trade_price` 在结算前 15 分钟的均值，与我们的 `adj_prob` 反推的"理论价"做差。
- 输出一个滚动 `clv_ledger.csv`：`date, match, outcome, entry_p, close_p, clv_pct, decision`。
- **阈值**：连续 30 天平均 CLV ≥ +2% → 当前模型有边可继续放大仓位；连续 30 天平均 CLV < 0 → 强烈预警，降仓位 50%。

**D. 多源融合的"独立性"修正**

- 现在 `0.45 × signana + 0.55 × poly` 假设两者独立。鉴于 Signana 是 playmobil 的展示页（Polymarket 是它的市场基准），**真正独立的对照应该是 The Odds API devig consensus**。
- 建议在 `compute_probabilities()` 的来源加权层面把权重重排：

  ```text
  独立信号桶 1 (模型): signana(0.40) + structural_anchor(0.10)      # 内部相关，合并到 0.40
  独立信号桶 2 (市场): poly_norm(0.30) + bookmaker_devig(0.30)       # 内部相关，合并到 0.40
  独立信号桶 3 (强弱): elo_logit(0.20)                                # 独立
  ```

- 三桶平均后再做温度校准 `p_cal = softmax(log(p)/T)`。

**E. 校准（temperature scaling）**

- 用 martj42 历史 + 近 2 届世界杯/欧洲杯样本拟合标量 T；通常 0.9–1.2。
- 这是 [worldcup-forecast DESIGN](https://github.com/playmobil/worldcup-forecast/blob/main/docs/DESIGN.md) 里 ✅ "稳健基线"之一。

### 4.4 总结一句话

> **EV 不变 + Quarter Kelly 仓位 + CLV 事后审计 + 独立信号桶 + 温度校准** 这五件配套，是当前业界（[MarketMath](https://marketmath.io/blog/closing-line-value)、[Olympus Bets](https://app.olympus-bets.com/guides/closing-line-value)、[EdgeSlip](https://edgeslip.com/articles/positive-ev-sports-betting)）共识的"专业级"流程。**任何一件单独做都是局部解，五件齐了才是闭环。**

---

## 5. "上一轮 Scale 历史记录"的处理建议

用户说的"上一轮 Scale 巨鲸"，最可能的两种解读：

### 5.1 解读 A：上届世界杯 2022 这些钱包的 PnL

- **可行性**：Polymarket 2022 卡塔尔世界杯的市场是有的（彼时还不是主流，但 32 强、淘汰赛、Final 都有结算市场），可以用 `data-api.polymarket.com/closed-positions?user=<wallet>` 拿到。
- **现实**：2022 年 Polymarket 体量比 2026 小约一个数量级，**这批"重点钱包"里很多 2022 年根本不存在或者没有 Polymarket 持仓**。统计有效样本可能只有 5–15 个 wallet。
- **结论**：作为"参考信号"可以做，作为"主仓决策依据"不行。

### 5.2 解读 B：本届世界杯已结算的 32 强赛阶段巨鲸命中率

- **可行性高**：2026 世界杯小组赛 + 1/16（截止本文）已经有 16+ 场已结算。每场我们都有 top holders 快照（系统已经在跑）。
- **数据**：对每个钱包累积 `已结算市场的 PnL`，分母用"该钱包当时下的 USD 金额"。
- **更强信号**：如果一个钱包在 8/10 已结算市场都站对方向，那它的"smart_money" 标签就不是"组合大 + 当前未平仓正 PnL"猜的，而是"已结算样本里 80% 准"实测的。

### 5.3 推荐做法

| 步骤 | 内容 | 成本 |
|---|---|---|
| 1 | 拉每个监控钱包的 `/trades` 全历史，过滤 `eventSlug` 包含 `fifwc` 或 `wc-2022` 的 | 低（API 公开） |
| 2 | 用 `/closed-positions?user=` 拿已结算的盈亏 | 低 |
| 3 | 对每钱包算两个分数：`historical_hit_rate = wins / total_closed`、`historical_roi = sum(realized_pnl) / sum(stake)` | 低 |
| 4 | 把这两个分数写入 `data/whale_profiles/<wallet>.json` 的扩展字段 `historical_perf` | 低 |
| 5 | 在 `analyze_event` 的 `lean_score` 计算时，对 `historical_hit_rate ≥ 0.6 + sample ≥ 8` 的钱包 USD **再 ×1.2 加权**；对 `historical_roi < 0 + sample ≥ 8` 的 ×0.5 减权 | 低 |
| 6 | 每周一次更新历史 PnL，不要每天跑（API 友好） | 0 |

### 5.4 风险与边界

- **小样本偏差**：8 场已结算市场命中 6 场（75%）听起来很高，但 95% 置信区间是 35%–97%。所以**至少要求样本 ≥ 8、命中率 ≥ 0.6**，且加权系数最多 ×1.2，绝不要 ×2.0。
- **幸存者偏差**：仓位大的钱包更容易被纳入 top holders，自然过滤掉一些"输大了消失的"钱包。
- **聪明钱也输**：[zenhodl 的研究](https://zenhodl.net/blog/mispriced-lines-across-venues) 指出 Polymarket 是"低门槛但参与者更专业"的市场——但即使专业玩家在世界杯单场预测上也并不显著优于市场。
- **不要写"巨鲸跟单百分百赚钱"**——按用户约束。

### 5.5 一句话

历史 PnL 验证**值得做**，但当 **`lean_score` 的小修正项**（±20%），不当主仓信号；优先级 **P2**（在 CLV 审计和 Kelly 之后）。

---

## 6. 每晚 20:30 Asia/Shanghai 自动方案生成

### 6.1 时间换算

- `20:30 Asia/Shanghai = 12:30 UTC`
- systemd timer `OnCalendar` 默认 UTC（除非 `Persistent=true` + 系统时区）。

### 6.2 与现有 timer 的关系

| 现有 | 周期 | 用途 | 与 20:30 方案 |
|---|---|---|---|
| `jc-whale-daily.timer` | 每 30 秒 | 巨鲸高频异动 | **保留**，独立流程 |
| `jc-daily-scan.timer` | 每 4 小时 | 硬数据扫描 + 推送 | **保留**，但调整推送级别（见下） |
| `jc-daily-analysis.timer` | 每 12 小时 | 全画像扫描 + 推送 | **建议替换**为 `jc-tomorrow-plan.timer` |
| `jc-llm-summary.timer` | 主扫描后 | LLM 中文简报 | **保留** |

**理由**：12 小时 timer 两次推送中至少一次是凌晨没人看；20:30 一次正好"晚饭后看明天"。如果用户既要早班又要晚班，可以叠加（但建议先替换观察一周）。

### 6.3 systemd unit + timer 推荐配置

```ini
# /etc/systemd/system/jc-tomorrow-plan.service
[Unit]
Description=jc-football-ev tomorrow plan generation (20:30 Asia/Shanghai)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=qjhwc
WorkingDirectory=/home/qjhwc/jc-football-ev/scripts
Environment=TZ=Asia/Shanghai
ExecStart=/usr/bin/python3 daily_world_cup_scan.py --with-profiles --push --write-matches-csv
ExecStart=/usr/bin/python3 generate_tomorrow_brief.py
# generate_tomorrow_brief.py 是新增脚本（本提案不实现），它做的事：
#   1. 读 data/polymarket_events/daily_<tomorrow>.json
#   2. 对每场 leans[0]，拼接体彩可买性（read sporttery csv 如果存在）
#   3. 写 reports/trade_plans/tomorrow_<date>.md + 推一条飞书 interactive card
StandardOutput=journal
StandardError=journal
```

```ini
# /etc/systemd/system/jc-tomorrow-plan.timer
[Unit]
Description=Run jc-tomorrow-plan every day at 20:30 Asia/Shanghai

[Timer]
# 12:30 UTC == 20:30 +08:00；服务器 systemd 默认 UTC OnCalendar
OnCalendar=*-*-* 12:30:00 UTC
Persistent=true     # 错过一次开机后立刻补跑
Unit=jc-tomorrow-plan.service

[Install]
WantedBy=timers.target
```

启用：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jc-tomorrow-plan.timer
sudo systemctl list-timers jc-tomorrow-plan*
```

### 6.4 飞书卡片内容建议（"明天买什么"）

每场一个 section（已经有 `summarize_and_push.py` 类似的 LLM 简报模板，可复用）：

```text
🌙 [明日方案] 7-02 比赛 N 场

⚽ 比利时 vs 摩洛哥 (UTC 18:00 / 02:00 北京次日)
  推荐：让球胜平负 [-1] 让负 / 25U
  Polymarket：摩洛哥 0.43（24h +0.04）
  Bookmaker devig：摩洛哥 0.41
  ClubElo：摩洛哥 win ≈ 0.39
  巨鲸：3 个 smart_money 顺向 +$72k，lean_score 0.72
  EV（按体彩 SP=4.20）：+0.36 ✅
  Kelly 1/4 仓位：≈ 25U（建议）
  不买理由：N/A

🚫 不推荐：荷兰 vs 日本（市场分歧大、巨鲸对冲明显）
   - 摩 vs 比 Yes 摩晋级 0.52 (距盘口 +0.95，临结算)
```

### 6.5 容错与降级

- **如果 Polymarket Gamma 抓不到明天的赛事**（早班 API 抖动）→ 推一条"今天扫描失败，请手动点 Skill 跑"。
- **如果体彩页面还没出明天 SP**（一般凌晨更新）→ 推 Polymarket 共识，不推体彩计划。这一点 SKILL.md 里已经有"先 skeleton 后 enrich"的规定。
- **如果飞书推送失败** → 写到 `reports/trade_plans/tomorrow_<date>.md` 即可，下次 LLM 简报 timer 会再尝试。

---

## 7. 优先级路线图

> 假设当前是 2026-06-30，世界杯还有约 2 周可调整窗口。

### 7.1 P0（本周，1–3 天）

| 任务 | 描述 | 预估 |
|---|---|---|
| **20:30 systemd timer** | 按第 6 节落地 `jc-tomorrow-plan.timer`，替换 `jc-daily-analysis.timer`；保留一周观察 | 半天 |
| **CLV 审计基础** | 新增 `clv_ledger.csv` + 一个 `scripts/audit_clv.py`（不在本提案实现），每天跑结算前 15 分钟的 Polymarket `last_trade_price` 对照昨日推荐的入场价 | 1 天 |
| **Quarter Kelly 仓位** | 在 `generate_trade_plan.py` 的 `allocate()` 里增加 `f_used = 0.25 × ((adj_prob × (SP-1) - (1-adj_prob)) / (SP-1))`；保留现有 signal_score 桶作为上限 | 半天 |
| **一份本地诚实台账** | 在 `references/local_findings_ledger.md` 起底（与本提案分开），每加一个因子写一条 | 0.5 天 |

### 7.2 P1（一周内，3–7 天）

| 任务 | 描述 | 预估 |
|---|---|---|
| **ClubElo / eloratings.net 接入** | 每天抓一次 TSV，转成 `elo_prob` 列；进入 `compute_probabilities()` 的桶 3 | 1 天 |
| **The Odds API devig consensus** | 注册免费 key（500 credits/月），每天 1 次抓 `h2h, totals` × `eu, uk`，devig 写 `bookmaker_consensus_prob` | 1 天 |
| **Polymarket CLOB 流动性过滤** | 在 `daily_world_cup_scan.py` 抓 outcome 时附 `top5_depth_usd`；< $100 自动降级到观察 | 0.5 天 |
| **温度校准** | 用 martj42 + 2022/2024 样本拟合 T；放在 `compute_probabilities()` 末尾 | 1 天 |
| **独立信号桶重组** | 重排 `compute_probabilities()` 的权重为"模型/市场/强弱"三桶，每桶内归一 | 0.5 天 |

### 7.3 P2（待定，1–2 周外）

| 任务 | 描述 | 备注 |
|---|---|---|
| **聪明钱历史 PnL 回溯** | 第 5 节方案；±20% 加权修正 | 样本小，期望提准有限 |
| **本地 Poisson 进球分布** | 给比分/总进球玩法提供"独立模型概率"——只用 `lambda = goals_per_match` 的简单 Poisson，不做 Dixon-Coles | 仅当用户继续在玩 BF/ZJQ 时再做 |
| **Sofascore / FotMob 伤停接入** | 仅为 `news_adjustment`，反爬不稳定 | `worldcup-forecast` 表明额外特征收益小 |
| **币安 Prediction 真实下单** | 等币安解决维护 + 我们 CLV ≥ +2% 持续 30 天后启动 | 必须人工 `confirm` 模式 |

### 7.4 不做（明确）

- ❌ 本地 PyMC 分层贝叶斯（B2als_v2 跑不动 + 没收益）
- ❌ LightGBM/集成（FINDINGS 已证伪）
- ❌ Twitter/Telegram 情绪
- ❌ H2H 历史交手
- ❌ Dixon-Coles ρ
- ❌ 任何"巨鲸跟单 100% 赚钱"的承诺式表述

---

## 8. 参考资料（按章节）

### worldcup-forecast / Klement
- README: https://github.com/playmobil/worldcup-forecast/blob/main/README.md
- DESIGN: https://github.com/playmobil/worldcup-forecast/blob/main/docs/DESIGN.md
- Signana（同作者展示页）: https://www.signana.com/worldcup/predictions
- Klement Substack: https://klementoninvesting.substack.com/p/fifa-world-cup-predictions
- Bloomberg Línea 报道: https://www.bloomberglinea.com/english/qatar-2022-who-will-win-the-world-cup-according-to-a-successful-economic-model/

### Polymarket API
- Introduction: https://docs.polymarket.com/api-reference/introduction
- CLOB orderbook: https://docs.polymarket.com/trading/orderbook
- Get order book: https://docs.polymarket.com/api-reference/market-data/get-order-book
- Get trades for a user: https://docs.polymarket.com/api-reference/core/get-trades-for-a-user-or-markets
- Data API 实战指南: https://polymarkets.co.il/en/api/polymarket-data-api/
- 钱包追踪示例: https://www.tradetheoutcome.com/how-to-build-a-polymarket-wallet-tracker-using-the-public-api/

### Elo / 历史数据
- ClubElo API（俱乐部）: http://clubelo.com/API
- eloratings.net World.tsv（国家队）: https://www.eloratings.net/World.tsv
- steodose/world-cup-2026 fetch_ratings.py 参考实现: https://github.com/steodose/world-cup-2026/blob/main/fetch_ratings.py
- adamtpang/worldcupelo（第三方国家队 API）: https://github.com/adamtpang/worldcupelo
- martj42/international_results: https://github.com/martj42/international_results

### 多源赔率 / 共识
- The Odds API（500 credits/月免费）: https://the-odds-api.com/
- The Odds API 免费层细则: https://oddspapi.io/blog/the-odds-api-free-tier-limits/
- 比较 4 家 Odds API 厂商: https://oddspapi.io/blog/odds-api-pricing-2026-comparison/

### EV / Kelly / CLV
- MarketMath CLV 指南: https://marketmath.io/blog/closing-line-value
- MarketMath Value Betting: https://marketmath.io/blog/value-betting
- Olympus Bets CLV 2026: https://app.olympus-bets.com/guides/closing-line-value
- EdgeSlip Positive EV: https://edgeslip.com/articles/positive-ev-sports-betting
- Compare n' Bet Advanced Kelly: https://comparenbet.org/guide-advanced-kelly
- Wikipedia Kelly criterion: https://en.wikipedia.org/wiki/Kelly_Criterion
- PredictEngine Polymarket CLV: https://www.predictengine.ai/blog/polymarket-closing-line-value
- ZenHodl Mispriced Lines: https://zenhodl.net/blog/mispriced-lines-across-venues

### Sofascore / FotMob（伤停/首发）
- pseudo-r/Public-Sofascore-API: https://github.com/pseudo-r/public-sofascore-api
- pseudo-r/Public-FotMob-API: https://github.com/pseudo-r/Public-FotMob-API
- Kirill52300/sofascore_api: https://github.com/Kirill52300/sofascore_api
- pseudo-r/sportly: https://github.com/pseudo-r/sportly

### 预测市场效率
- Polymarket Brier score 90k 预测: https://marginalrevolution.com/marginalrevolution/2025/10/prediction-markets-are-very-accurate.html
- StatsBet 预测市场 vs 庄家对比: https://statsbet.org/blog/prediction-markets-vs-sportsbooks
- StatsBet Brier 校准研究: https://statsbet.org/blog/prediction-market-odds-efficiency

---

## 9. 结束语

本提案的所有改动**都不会立即让 EV 暴涨**——基于 [`worldcup-forecast/README`](https://github.com/playmobil/worldcup-forecast/blob/main/README.md) 的结论：单场国际队预测里大约一半结果是运气，市场已经做得非常好。

提准的现实路径是：
1. **少做"再加一个模型"**，多做"互相校验" + "事后审计"。
2. **CLV** 告诉你模型是否真的有边；**Kelly** 控制你被运气打多狠；**温度校准** + **独立信号桶** 让概率本身不要过度自信。
3. 把这些基础设施跑 30 天，再讨论"该不该开真实自动下单"——目前所有 `binance_*` 脚本默认 `monitor_only` 是对的。

如果用户想 100% 决断的版本：
- **现在就做**：20:30 timer + Quarter Kelly + CLV ledger（3 件 P0）。
- **本月底做**：ClubElo + The Odds API + 温度校准 + 信号桶（4 件 P1）。
- **观察 30 天后再说**：聪明钱历史 PnL、Sofascore 伤停、Poisson 进球分布。

剩下的我们留到下一轮聊。
