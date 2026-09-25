# 外部足球分析机构评估（jc-football-ev 增量数据源）

> 决策文档，**不含代码改动**。配套阅读：
> - `improvement_proposals_2026.md`（ClubElo / The Odds API / 温度校准 / Kelly / CLV 已写过，本文件只引用）
> - `pre_match_sporttery_workflow.md`（体彩赛前 T-24h → T-30min 时间表）
> - `live_trading_workflow.md`（币安赛中阶段化交易剧本）
> - **`live_score_sources.md`（赛中比分/进球 — ESPN P0 + FotMob 备源，`fetch_live_score.py`）**
> - `data_sources.md`（现有数据源清单与融合权重）
>
> 评估时间：2026-06-30。所有 URL 当时可核。

---

## TL;DR（1 分钟版）

- 共评估 **17 家**（含 1 个聚合 SDK），按"国内能直连 + 免费 + 与 Polymarket/Signana 真独立"三条筛，最终：
  - **P0（本周可接）3 家**：ClubElo / eloratings.net、The Odds API、**PELE（Silver Bulletin）二手 CSV**
  - **P1（一周内）3 家**：Understat、FBref（降级走 Apify/手动 cookie）、KU Leuven DTAI 二手 CSV
  - **P2（候选）3 家**：StatsBomb open-data（仅回测）、Football-Data.org（元数据）、ESPN 隐藏 API（仅赛程）
  - **拒绝 8 家**：Opta/Stats Perform、Wyscout、InStat、Sportradar、Bet365/Pinnacle 直连、WhoScored、所有"Opta Twitter"类社媒、Sportmonks/API-Football 付费 API
- **三大事实更正**（与用户原表不同）：
  1. **538/FiveThirtyEight SPI 已于 2023 年停更**（FiveThirtyEight 改组、Nate Silver 离职 Disney），现在只有静态历史 CSV。真正在跑的是 Nate Silver 的新模型 **PELE**（Predictive Elo with Lineup Equilibria）。参考 [fromthebyline.substack.com 报道](https://fromthebyline.substack.com/p/fivethirtyeight-is-dead-long-live)、[natesilver.net/p/world-cup-2026-odds-predictions](https://www.natesilver.net/p/world-cup-2026-odds-predictions)。
  2. **ClubElo 只覆盖俱乐部，不覆盖国家队**。世界杯要的是**国家队 Elo**，应改用 [eloratings.net/World.tsv](https://www.eloratings.net/World.tsv)。`improvement_proposals_2026.md` 第 3.1 节已经写过这一点，但用户原表里仍混称"538 SPI / ClubElo"——本文件正式区分。
  3. **FBref 2026 年起加 Cloudflare**，`requests` 一律 403，`soccerdata 1.9.0` 改走 Selenium（headless 模式仍可能挡 Turnstile），在 Azure B2als_v2（2 vCPU + 4G RAM + 2G swap）上跑 Chromium 不可行。FBref 必须降级到"Apify Actor 代抓"或"浏览器 cookie 手动注入 + 7 req/min"。来源：[soccerdata #916 issue](https://github.com/probberechts/soccerdata/issues/916)、[Sports-Reference bot policy（10 req/min）](https://www.sports-reference.com/bot-traffic.html)。
- **最大新发现**：[`steodose/world-cup-2026`](https://github.com/steodose/world-cup-2026) 这个开源仓库已经把 **eloratings.net + KU Leuven DTAI + Nate Silver PELE** 三家国家队模型预解析成 `data/ratings.csv` 和 `data/pele_ratings.csv`，每场跑完后 commit 一次。**直接 `curl` 它的 raw 文件**就能拿到 3 路独立国家队评级——不需要自己写 scraper，不需要 selenium，无认证。这是本评估带来的最大成本节省点。

---

## 1. 评估矩阵（17 家）

> 列定义：
> - **免费/可用**：是否有零成本路径拿到原始数据。
> - **国内直连**：在中国大陆电信/联通 IP（不走代理）能否访问主域名/API。
> - **与 Poly/Signana 独立**：数据生成过程是否真正独立于 Polymarket 市场和 Signana 模型（playmobil/worldcup-forecast 同源）。
> - **能用什么**：对 jc-football-ev 实际能贡献的字段。
> - **优先级**：P0=本周做、P1=一周内、P2=候选、拒绝=本评估不接。

| # | 机构 | 免费/可用 | 国内直连 | 与 Poly/Signana 独立 | 数据类型 | 我们能用什么 | 优先级 |
|---|---|---|---|---|---|---|---|
| 1 | **Opta (Stats Perform)** | ❌ 企业 B2B，无个人 API | n/a | ✅（独立采集） | xG / xT / 传球网络 / 球员追踪 / 7.2 PB 历史 | 经由 FBref / Understat / Sofascore **间接复用**派生指标（xG / xGA），不直连 | 拒绝 |
| 2 | **FBref (Sports Reference)** | ⚠️ 免费网页，2026 起 Cloudflare 反爬 | ✅（域名通） | ✅（数据来自 Opta + StatsBomb 授权，非市场） | 球队/球员季度统计、xG/xGA 趋势、近 N 场表现 | 赛前阵容深度、季度 xG/xGA 对比 | **P1**（Apify/手动 cookie 降级） |
| 3 | **StatsBomb open-data** | ✅ GitHub 免费 JSON（带 freeze frame） | ✅（GitHub raw 可达） | ✅ | 1990/2018/2022 世界杯 + 50+ 历史联赛事件数据 | 仅做温度校准 / 回测 / 比分分布拟合；**不实时** | P2 |
| 4 | **Wyscout (Hudl)** | ❌ 个人 €299–399/年但**不含 API**，API 走企业销售 | n/a | ✅ | 高级事件数据 + 球员追踪 | 不可用 | 拒绝 |
| 5 | **InStat (Hudl)** | ❌ 2021 被 Hudl 收购，与 Wyscout 合并 | n/a | ✅ | 同上 | 不可用 | 拒绝 |
| 6 | **Understat** | ✅ HTML 内嵌 JSON，无反爬，`understatapi 0.7.1` 维护中 | ⚠️（俄国域，未确认稳定；建议先 ping 验证） | ✅（独立 xG 模型） | 6 大欧战联赛 xG 历史 + 实时（2014/15 起） | 球员/球队季度 xG/xGA 趋势——但**没有国家队数据**，仅给俱乐部背景用 | **P1**（仅俱乐部背景，世界杯辅助有限） |
| 7 | **Sofascore** | ⚠️ 私有 API，Akamai WAF + TLS 指纹，需 `curl_cffi` | ❌（域名被墙） | ✅ | 首发、伤停、xG、player rating、momentum graph | 赛前 T-1h 首发确认；只能用 wrapper 代抓 | **P1**（需代理 + wrapper + 反爬监控） |
| 8 | **FotMob** | ⚠️ 旧 `/api/matches` 已 404；**新** `/api/data/matches` 仍可用（仅比分+分钟，无 x-mas） | ⚠️ | ✅ | 历史上同 Sofascore | **赛中比分备源**（`fetch_live_score.py`）；首发/matchDetails 仍要 x-mas | **P0 备源（in-play 比分）** / P1 首发待验证 |
| 9 | **FiveThirtyEight SPI** | ⚠️ **2023 年已停更**；GitHub 仓 `fivethirtyeight/data/soccer-spi` 仅历史 CSV | ✅（GitHub） | ✅ | 俱乐部 SPI + 国家队 SPI（截止 2023-06） | **只能做历史回测**，不可作 2026 决策源 | 拒绝（事实变更） |
| 10 | **PELE (Silver Bulletin)** | ✅ 网页公开；二手 CSV 在 [`steodose/world-cup-2026/data/pele_ratings.csv`](https://github.com/steodose/world-cup-2026/blob/main/data/pele_ratings.csv) | ✅（GitHub raw） | ✅（Nate Silver 自有，含 Transfermarkt 身价 + 球员年龄） | 全 211 FIFA 队伍的 PELE & Tilt 评级，1872 起 | **2026 世界杯 48 队最权威的独立第三方评级**；直接进 `elo_prob` 桶 | **P0**（替代原表中"538 SPI"位置） |
| 11 | **KU Leuven DTAI（学术模型）** | ✅ 网页 + 二手 CSV 在 [`steodose/world-cup-2026/data/ratings.csv`](https://github.com/steodose/world-cup-2026/blob/main/data/ratings.csv) `kuleuven` 列 | ✅（GitHub raw） | ✅（学术界 Lars Maaløe / Maaike Van Roy 团队） | 国家队 Elo+Poisson 复合评级 | 第三路国家队独立评级，与 PELE 平行 | **P1**（最便宜的多源补强） |
| 12 | **ClubElo (clubelo.com)** | ✅ `api.clubelo.com/YYYY-MM-DD` 公开 TSV | ✅ | ✅ | **仅俱乐部**（英冠/英超/德甲/西甲/…），无国家队 | 世界杯期间**不直接可用**；可用作球员俱乐部背景（如 PSG 当下 Elo→法国队球员形态参考） | **P2**（俱乐部背景项） |
| 13 | **eloratings.net (World Football Elo)** | ✅ `https://www.eloratings.net/World.tsv` 无认证 | ✅ | ✅ | 国家队 Elo 历史 + 当下 | 直接进 `elo_prob` logistic 转换；与 PELE/KU Leuven 三路对照 | **P0**（替代原表中"ClubElo 国家队"误用） |
| 14 | **The Odds API** | ✅ 免费 500 credits/月（≠ requests，cost = markets × regions） | ✅ | ✅（多家博彩 devig，不是 Polymarket） | h2h / spreads / totals 多家共识赔率 | devig 后作 `bookmaker_consensus_prob`；真正多源校准 | **P0** |
| 15 | **Football-Data.org** | ✅ v4 免费 10 req/min、含 `WC`（世界杯）competition | ✅ | ✅（元数据，不冲突） | 赛程、积分榜、回合阶段、球队信息 | 比赛元数据补全；解决比赛日抓不到时的兜底 | P2 |
| 16 | **ESPN 隐藏 API（site.api.espn.com）** | ✅ 公开 GET、无认证、`fifa.world` 路径 | ✅（一般可达，偶尔抖动） | ✅ | **赛中**：比分/时钟/keyEvents/角球点球射门控球；赛前：赛程 | **赛中 P0 主源**（`fetch_live_score.py`）；不做 1X2 概率源 | **P0（in-play）** / P2（仅赛程元数据） |
| 17 | **Bet365 / Pinnacle 锐赔直连** | ❌ 需账号 + 私有 API + 地区限制 | ❌ | ✅（真锐价） | 真锐价 | 通过 The Odds API **间接**拿（Odds API 免费层基本是 soft books，sharp 要付费层） | P0 间接（不单算行） |

> 不列入的明确弃选：
> - **Sportradar / Sportmonks / API-Football / TheStatsAPI / Highlightly**——全部商业付费起（€29–€1300/月），**与"零成本独立轨道"目标冲突**。仅在用户决定升级预算时再评。
> - **WhoScored**——Opta 旗下，反爬比 FBref 更严，且数据基本是 Opta 派生（已经能从 FBref 拿）。
> - **OptaJoe / Opta 官方 Twitter / Tactical Twitter** 等社媒账号——按用户原则一律不纳入。
> - **soccerdata Python 包**——**这不是机构，是聚合 SDK**。它本身把 FBref/ClubElo/Sofascore/Understat/FotMob/Football-Data 等都封装了一遍，是**实现层**而非数据源。本文件后续 P1/P2 接入时会用到 `soccerdata` 作为客户端库。

---

## 2. 三档优先级实施路线图

> 时间假设：今天 2026-06-30，世界杯余下淘汰赛约 2 周窗口。

### 2.1 P0（本周接，0–3 天可见效）

| 序号 | 机构 | 工作量 | 价值 | 与 `improvement_proposals_2026.md` 关系 |
|---|---|---|---|---|
| P0-A | **eloratings.net World.tsv（国家队 Elo）** | 0.5 天（TSV → CSV 缓存） | 替代原"ClubElo 误用"，给 jc_ev.py 的 `elo_prob` 列提供真国家队数据 | 已在第 3.1 节列为 P1；本文件**升级到 P0**（因为 P0-B/C 共用同一桶） |
| P0-B | **The Odds API devig 共识** | 1 天 | 真·多源市场基线，戳破 Polymarket 单一交易所偏差 | 已在第 3.2 节列为 P1；本文件**升级到 P0** |
| P0-C | **PELE（Silver Bulletin）二手 CSV** | 0.5 天（GitHub raw 直拉） | **替代用户原表中的"538 SPI"**；Silver 重写的国家队模型，含球员身价 + 年龄 | 新增（improvement_proposals 未覆盖） |

**为什么 P0-A/B/C 一起做**：三者都是给 `compute_probabilities()` 的**信号桶 3（强弱）** 喂料，三家都独立于 Polymarket/Signana，且都是免费 + 国内直连。一次性接通比分批接更划算（一份 schema、一份 cron、一份缓存层）。

### 2.2 P1（一周内）

| 序号 | 机构 | 工作量 | 价值 | 风险 |
|---|---|---|---|---|
| P1-A | **KU Leuven DTAI 二手 CSV** | 0.3 天（同样 GitHub raw） | 第 4 路国家队评级，与 PELE/eloratings/Polymarket 都不同源 | 二手仓库可能停更（已被 steodose 维护到当前世界杯，期间稳定） |
| P1-B | **FBref（Apify Actor 或手动 cookie）** | 1.5–2 天 | 球队赛季 xG/xGA、近 5 场表现、阵容深度 | Cloudflare Turnstile，headless Selenium 在小服务器跑不动；**强烈建议走 [Apify FBref Scraper](https://apify.com/store?search=fbref) 一次性 $5 抓 100 队** |
| P1-C | **Understat（俱乐部 xG 背景）** | 1 天 | 球员俱乐部赛季 xG 状态——例如姆巴佩 PSG xG 趋势，可作"球员形态"弱信号 | 国家队比赛**不直接可用**；只在球员背景层 |
| P1-D | **Sofascore + FotMob 首发/伤停 wrapper** | 1.5 天 | T-1h 首发确认；唯一能拿到"实际首发"的免费来源 | 国内域名被墙 + Akamai 反爬；必须走代理 + `curl_cffi`（与体彩"强制不走代理"冲突，需要单独路由策略） |

### 2.3 P2（候选，1–2 周外或观察后再评）

| 序号 | 机构 | 用法 | 备注 |
|---|---|---|---|
| P2-A | **StatsBomb open-data** | 仅作温度校准 T 拟合 + Poisson `lambda` 训练 + 历史 paired bootstrap 检验 | **不含 2026 世界杯**（最新到 2022 卡塔尔）；按 [statsbomb/open-data](https://github.com/statsbomb/open-data) attribution 规则使用 |
| P2-B | **Football-Data.org（WC competition）** | 兜底元数据：当 Polymarket Gamma 抖动抓不到明天赛程时 | 10 req/min 充裕；免费层不含球员/lineups |
| P2-C | **ESPN site.api.espn.com（fifa.world）** | 第三方兜底赛程查询、即时比分备用 | soccer 域的 athlete stats 是残的；不做模型源 |
| P2-D | **ClubElo（俱乐部）** | 等世界杯结束、回到俱乐部赛季时再上 | 当前世界杯期间**不直接给国家队预测加分** |

### 2.4 拒绝接入（明确）

- ❌ **Opta / Stats Perform 原数据**——企业付费（参考 [statsperform.com FAQ](https://www.statsperform.com/faqs/stats-perform-faqs-pricing-licensing/) "no self-serve plan"）。
- ❌ **Wyscout / InStat**——Hudl 旗下，个人 €299–399/年套餐**不含 API**，API 走企业销售。
- ❌ **Sportradar / Sportmonks / API-Football**——付费起（最低 €29/月，足球完整数据要 €99+）。
- ❌ **Bet365 / Pinnacle 直连**——需账号、地区受限、ToS 不允许程序化抓取。Pinnacle 锐价**仅在 The Odds API $30/月+ tier** 出现。
- ❌ **任何 "Opta Twitter / Tactical Twitter / 论坛情绪 / 必中帖"**——用户多次明确拒绝；与 `live_trading_workflow.md` L20 和 `pre_match_sporttery_workflow.md` S14 一致。

---

## 3. P0/P1 机构详细接入（API / curl / 集成点 / 限速 / 降级）

### 3.1 P0-A：eloratings.net World.tsv（国家队 Elo）

**API 入口**：

```
GET https://www.eloratings.net/World.tsv
```

无认证、无 query 参数。返回**无表头** TSV，列顺序为 `rank | rank_alt | country_code | elo_rating | …`。参考 [`steodose/world-cup-2026/fetch_ratings.py`](https://github.com/steodose/world-cup-2026/blob/main/fetch_ratings.py)（开源参考实现，约 60 行）。

**curl 示例**：

```bash
curl -s 'https://www.eloratings.net/World.tsv' \
  | awk -F'\t' 'NF>3 && $3~/^[A-Z]+$/ {print $3","$4}' \
  > data/elo_national_$(date -u +%F).csv
```

输出形如：

```csv
ARG,2150
ESP,2110
FRA,2080
BRA,2065
...
```

**与 jc-football-ev 哪些脚本对接**：

- **`scripts/daily_world_cup_scan.py`**：在 `enrich_with_account_signals` 之后加一步 `attach_elo()`，把每场对阵的 `home_elo / away_elo` 写入 slate CSV 的 `home_elo` / `away_elo` 两列；用 logistic 算出 `elo_prob`：
  ```
  p_home = 1 / (1 + 10 ** ((elo_away - elo_home - HFA) / 400))
  ```
  其中 HFA 在小组赛中立场设 0，淘汰赛按场地决定（如 MetLife、SoFi、Estadio Azteca 各自的主队加成）。
- **`scripts/jc_ev.py`**：`ADDITIONAL_PROB_FIELDS` 已经有 `elo_prob` 列（权重 0.15），可直接消费。

**限速 / 缓存策略**：每日 1 次（小组赛 / 淘汰赛期间数据每天才更新一次）；缓存到 `data/elo_national_<date>.csv`；同日重复请求走本地文件。

**失败兜底**：[`steodose/world-cup-2026/fetch_ratings.py`](https://github.com/steodose/world-cup-2026/blob/main/fetch_ratings.py) 里已有 "scrape 失败 → fallback table"（硬编码的 48 队 baseline），可直接搬。

---

### 3.2 P0-B：The Odds API（多家博彩 devig 共识）

**API 入口**（v4）：

```
GET https://api.the-odds-api.com/v4/sports/{sport}/odds/?apiKey={key}&regions={regions}&markets={markets}&oddsFormat=decimal
```

世界杯 `sport` 值在赛事进行中为 `soccer_fifa_world_cup`（先用 `/v4/sports?apiKey=` 查 active key 确认）。参考 [the-odds-api.com/liveapi/guides/v4/](https://the-odds-api.com/liveapi/guides/v4/)。

**curl 示例**（查明天世界杯比赛的 h2h + totals）：

```bash
# Step 1: 探活 sport key
curl -s "https://api.the-odds-api.com/v4/sports?apiKey=${ODDS_API_KEY}" \
  | jq -r '.[] | select(.key|contains("fifa_world_cup")) | .key'

# Step 2: 拉 h2h + totals × eu,uk (cost = 2×2 = 4 credits)
curl -s "https://api.the-odds-api.com/v4/sports/soccer_fifa_world_cup/odds/?apiKey=${ODDS_API_KEY}&regions=eu,uk&markets=h2h,totals&oddsFormat=decimal" \
  > data/odds_api_$(date -u +%F).json
```

**配额管理**：免费 500 credits/月；按 `markets × regions` 扣 credits（非按 request）。
- 每天 1 次 `h2h × eu,uk` = **2 credits/天** → 月 ≈ 60，留 440 给手动调试。
- 加 `totals × eu,uk` = **4 credits/天** → 月 ≈ 120，仍宽松。
- **不要拉 historical**（10× 倍率，免费层基本一周烧完）。
- 响应头 `x-requests-remaining` 跟踪剩余。

**devig 公式**：

```
raw_p_i  = 1 / decimal_odd_i
total    = sum(raw_p_j over outcomes)
devig_p_i = raw_p_i / total                    # 单家
consensus_p_i = mean(devig_p_i across bookmakers)  # 跨家平均
```

**与脚本对接**：
- **新增 `scripts/fetch_odds_api.py`**（本评估**不实现**，仅设计）：每天 12:30 UTC（20:30 北京）跑一次，把每场 `bookmaker_consensus_prob`（home / draw / away）写到 slate。
- **`jc_ev.py`**：`ADDITIONAL_PROB_FIELDS` 已有 `bookmaker_consensus_prob`（权重 0.20）。

**失败兜底**：
- 配额耗尽（429）→ 当天 `bookmaker_consensus_prob` 留空；`compute_probabilities()` 已经支持"缺源时降级到双源/单源"逻辑。
- Sport 未开放（赛季间隔）→ 探活时 sport key 不在列表中，直接跳过当天。

**与已有提案的关系**：`improvement_proposals_2026.md` 第 3.2 节已详写，**本文件不复述**。

---

### 3.3 P0-C：PELE（Silver Bulletin）二手 CSV

**数据入口**（推荐路线 = GitHub raw 二手仓）：

```
https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/pele_ratings.csv
```

仓库维护者：[steodose](https://github.com/steodose)（公开开源，2026 赛事期间定期 commit）。该 CSV 结构：

```csv
team,pele
Argentina,2078
Spain,2074
France,2055
...
```

**为什么不直连 Silver Bulletin**：
- 原始 PELE 网页是 Substack，含付费墙（部分明细仅订阅可见）。
- 公开页 [natesilver.net/p/pele-international-football-rankings-soccer-ratings-projections](https://www.natesilver.net/p/pele-international-football-rankings-soccer-ratings-projections) 渲染在 React 中，需 selenium。
- **steodose 的二手 CSV 已经做完所有提取 + 标准化**，加 attribution 即可。

**curl 示例**：

```bash
curl -s 'https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/pele_ratings.csv' \
  > data/pele_$(date -u +%F).csv
```

**与脚本对接**：
- 同 P0-A：在 `daily_world_cup_scan.py` 的 `attach_elo()` 步骤里同时读 `pele_ratings.csv`，写 `home_pele / away_pele` 两列。
- 用同样 logistic（PELE 单位也是 Elo-style 400 分段）：
  ```
  p_home_pele = 1 / (1 + 10 ** ((away_pele - home_pele - HFA) / 400))
  ```
- 在 `jc_ev.py` 的 `ADDITIONAL_PROB_FIELDS` 里加一项 `pele_prob`（建议权重 0.15，与 `elo_prob` 平级；如果同时也接 KU Leuven 则三家各 0.10）。**这是少数需要在 `jc_ev.py` 加字段的接入**——但**根据用户约束本文件不改 .py**，所以本节只描述目标 schema。

**限速**：GitHub raw 走 CDN，不限速；建议每日 1 次同 P0-A。

**失败兜底**：
- 二手仓库停更（commits 超 7 天没动） → 报警 + 降级到只用 `elo_prob`。
- 仓库下线 → 切换到 `eloratings.net` 单源（之前就是这么用的）。

**Attribution 要求**：在 `reports/trade_plans/tomorrow_<date>.md` 推送时注明 `PELE rating data via steodose/world-cup-2026 (Silver Bulletin)`，符合 Substack 转引惯例。

---

### 3.4 P1-A：KU Leuven DTAI 二手 CSV

**数据入口**：

```
https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/ratings.csv
```

CSV 表头：`team,elo,kuleuven,silver`——一次性拿到三家国家队评级（**eloratings + KU Leuven + PELE**）。
来源参考：[`steodose/world-cup-2026` README](https://github.com/steodose/world-cup-2026/blob/main/README.md)、[commit d3badc9 "Add Nate Silver PELE as third rating source"](https://github.com/steodose/world-cup-2026/commit/d3badc92f3ad6b9dc39f0e914ccdbbb54c801ccf)。

**curl 示例**：

```bash
curl -s 'https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/ratings.csv' \
  > data/national_ratings_$(date -u +%F).csv
```

> 实务建议：P0-A / P0-C / P1-A **合并成一个文件**就够了——直接拉这个 `ratings.csv` 一次拿三家。原 P0-A 的 World.tsv 仅作"二手仓库挂掉"时的 fallback。

**与脚本对接**：同 P0-C。`fetch_national_ratings.py`（新脚本，本文件不实现，仅设计）按表头拆出 `elo / kuleuven / silver` 三列。

**KU Leuven 模型背景**：比利时鲁汶大学 DTAI（Declarative Languages and AI）研究组的足球预测模型，学术圈认可度高。引用：[KU Leuven Soccer Lab 主页](https://people.cs.kuleuven.be/~jesse.davis/) 提及该模型，但学校官方不开 API。

**限速 / 兜底**：同 P0-A / P0-C。

---

### 3.5 P1-B：FBref（Cloudflare 降级方案）

**官方 API**：无。FBref 明确声明 [不提供 API](https://www.sports-reference.com/bot-traffic.html)，且数据来源是 Opta + StatsBomb 授权。

**2026 年现状**：
- 直接 `requests` → 403 Cloudflare。
- `soccerdata 1.9.0` 改用 Selenium，但 headless 模式被 Cloudflare Turnstile 拦（见 [soccerdata #916](https://github.com/probberechts/soccerdata/issues/916)）。
- 官方限速：**10 req/min**，超出会被关入"jail"24h。

**推荐路径（按成本递增）**：

1. **手动 cookie 注入（0 成本）**：
   - 用本地 Chrome 访问 fbref.com，从 DevTools 拷出 `cf_clearance` cookie。
   - 写入 `headers={'Cookie': 'cf_clearance=...; '}` 后用 `requests` 抓，cookie 24h 有效。
   - **问题**：需要每天手动更新一次，无法做无人值守 cron。

2. **Apify FBref Scraper（推荐）**：
   - Apify Store 有现成 FBref actor（按 compute unit 计费，约 $0.25/1000 页）。
   - 一次性抓 48 队当前赛季数据 ≈ $0.5–1.0。
   - 接口示例：[Apify docs](https://docs.apify.com/api/v2)。
   - **优势**：完全无人值守，绕过 Cloudflare 是 Apify 平台职责。

3. **soccerdata + 远程 Selenium**（不推荐）：
   - 本地起 Selenium Grid → 让 Azure 服务器走 RPC 调本地。
   - 在 B2als_v2 上跑 Chromium 会 OOM。

**curl 示例（手动 cookie 路径）**：

```bash
# 假设浏览器拷出的 cookie 已存到 $FBREF_CF
curl -s -H "User-Agent: Mozilla/5.0 ..." \
     -H "Cookie: cf_clearance=${FBREF_CF};" \
     "https://fbref.com/en/comps/1/stats/World-Cup-Stats" \
  | python3 -c 'import sys; from bs4 import BeautifulSoup; ...'
```

**能拿到什么**：
- 球队赛季 xG / xGA / 控球 / 射门次数。
- 球员近 5 场 90 分钟出场数据（用于评估"主力是否疲劳/轮换"）。
- 国家队页面（如 `https://fbref.com/en/squads/{team_id}/`）有当届世界杯历届出场名单。

**与脚本对接**：仅作**赛前阵容深度** + **季度 xG/xGA 对比** 弱信号，写入 `news_adjustment` 列（封顶 ±0.04）。**不当独立概率源**。

**限速**：**严格 ≤ 7 req/min**（比官方 10 留 30% 缓冲）；超出立刻入 jail。

**失败兜底**：
- Cloudflare 拦截 / cookie 过期 → 当天 FBref 数据缺失，整列 NaN；`compute_probabilities()` 已经能跑下去（只丢失一个弱信号）。
- Apify 余额耗尽 → 同上。

---

### 3.6 P1-C：Understat（俱乐部 xG 背景）

**API 入口**：无官方 API，HTML 里嵌 JSON。最简单：

```bash
pip install understatapi
```

```python
from understatapi import UnderstatClient
with UnderstatClient() as us:
    team = us.team(team="Manchester_City").get_match_data(season="2025")
    player = us.player(player="2371").get_match_data()  # Haaland
```

或 [`probberechts/soccerdata`](https://soccerdata.readthedocs.io/en/stable/reference/understat.html) 也封装好。

**直接 curl 示例**（无需 wrapper）：

```bash
# Match-level data
curl -s -H "User-Agent: Mozilla/5.0 ..." \
     -H "X-Requested-With: XMLHttpRequest" \
     'https://understat.com/getMatchData/22356' \
  | jq '.shots.h'   # 主队所有射门 + xG
```

参考 [soccerdata commit #907 fix](https://github.com/probberechts/soccerdata/commit/61c071b60ab8f8f16accdbe591634514cc3a9ab5)（2026 年迁移到 `/getStatData`、`/getLeagueData`、`/getMatchData` 端点）。

**国内直连说明**：Understat 是俄罗斯背景的网站，**没有 Cloudflare / Akamai 反爬**（[Scraperly 2026 评估](https://scraperly.com/scrape/understat)），但中国大陆直连**未确认稳定**——建议接入前先 `curl https://understat.com/league/EPL` 探活 5 次，看丢包率。

**能拿到什么**：
- **6 大欧战联赛**（EPL / La Liga / Bundesliga / Serie A / Ligue 1 / RPL）2014/15 起的 xG / xA / 射门图。
- **不含国家队数据** —— 这是用户原表里没特别区分的盲点。世界杯期间，Understat 的价值仅是"球员在俱乐部最近 5 场 xG 状态"，作为球员 form 的弱信号。

**与脚本对接**：仅做 `news_adjustment` 弱信号（球员俱乐部 form ≠ 国家队 form）。**不能进入 `pele_prob / elo_prob / kuleuven_prob` 这一类独立概率桶**。

**限速**：自我节流 **8 req/min**（即 ~6 秒/次），见 [Scraperly 推荐](https://scraperly.com/scrape/understat)。

**失败兜底**：直连失败时直接弃用，不影响主流程。

---

### 3.7 P1-D：Sofascore + FotMob（T-1h 首发/伤停）

**数据入口**：

| 来源 | Base URL | 认证 | 反爬 |
|---|---|---|---|
| Sofascore | `https://api.sofascore.com/api/v1/` | 无 | Akamai WAF + TLS 指纹（必须 `curl_cffi`） |
| FotMob | `https://www.fotmob.com/api/` | 无 | 较松，但 2026 加了 `x-mas` 客户端生成 header |

**Sofascore wrapper（推荐）**：
- [`pysofascore` 0.3.0](https://pypi.org/project/pysofascore/)（2026-04 维护，基于 `curl_cffi`）。
- [`pseudo-r/Public-Sofascore-API`](https://github.com/pseudo-r/Public-Sofascore-API)（含 Django REST proxy 可独立部署）。
- [`pseudo-r/sportly`](https://github.com/pseudo-r/sportly)（多源 SDK，含 Sofascore + FotMob + ESPN）。

**FotMob wrapper**：
- [`pseudo-r/Public-FotMob-API`](https://github.com/pseudo-r/Public-FotMob-API)（2026-03 commit，提供 `get_matches_by_date(date)` / `get_match_details(match_id)`）。

**curl 示例**（Sofascore，需 `curl-impersonate` 或 `curl_cffi`）：

```bash
# 标准 curl 一律 403；必须用 curl-impersonate
curl-impersonate-chrome \
  -s 'https://api.sofascore.com/api/v1/event/11352523/lineups' \
  | jq '.home.players[] | select(.substitute==false) | .player.name'
```

```bash
# FotMob（标准 curl 可以，但要带 fake User-Agent）
curl -s -H 'User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36' \
     'https://www.fotmob.com/api/matchDetails?matchId=4310531' \
  | jq '.general.startTimeUTC, .content.lineup.lineup[0].players[0][].name'
```

**与脚本对接**：
- 仅作 **T-1h 首发确认信号** 写入 `lineup_adjustment` 列（jc_ev.py 已有，封顶 ±0.08）。
- **不当独立概率源**——Sofascore 的 xG 实际是 SofaScore 自有模型，不与 Opta 同源，但样本和方法不透明。

**国内访问**：
- Sofascore：**域名被墙**（与 Facebook / Instagram 同列被 Great Firewall block，参考 [2026 中国 blocked apps 列表](https://www.travelchinacheaper.com/index-blocked-websites-in-china)）。
- FotMob：**域名访问不稳**，时通时不通。
- **解决方案**：把 Sofascore/FotMob 抓取放到一个**单独的代理路由**——与体彩"强制不走代理"分开。具体：
  - 体彩 / 飞书 / Binance 走直连。
  - Sofascore / FotMob 走 Clash/Shadowsocks 代理（与 Polymarket 同一条代理出口）。
  - 用环境变量 `PROXY_FOR_SOFASCORE=http://...:7890` 显式分发。

**限速**：
- Sofascore：≤ 30 req/min（pysofascore 内置 exponential backoff）。
- FotMob：≤ 60 req/min（无明确限制，但保守）。

**失败兜底**：
- 抓不到首发 → 用 FotMob 的 `matchFacts` 作备份。
- 两家都抓不到 → `lineup_adjustment` 为 0，T-1h 判定逻辑（见 `pre_match_sporttery_workflow.md` § 2.3）改为人工复核。

---

## 4. 与现有体系的集成点

> 本节描述**目标 schema 与权重设计**——具体 .py 改动不在本文件实现。

### 4.1 `compute_probabilities()` 信号桶重组（与 improvement_proposals § 4.3D 一致）

`improvement_proposals_2026.md` 第 4.3D 节提出的三桶法在加入本文件 P0/P1 后变为：

```
独立信号桶 1 (模型派系):
  - signana                          0.30
  - structural_anchor (Klement)      0.10
  桶内权重之和：0.40

独立信号桶 2 (市场派系):
  - poly_norm                        0.20
  - bookmaker_consensus_prob (P0-B)  0.20
  桶内权重之和：0.40

独立信号桶 3 (强弱派系):
  - elo_prob (eloratings.net, P0-A)    0.05
  - pele_prob (Silver, P0-C)           0.10
  - kuleuven_prob (KU Leuven, P1-A)    0.05
  桶内权重之和：0.20

合计：1.00
```

**为什么这样分**：
- 桶 1（模型）：playmobil/worldcup-forecast 同源，必须合并权重避免双重计数。
- 桶 2（市场）：Polymarket 与 The Odds API 都是"市场"，但前者是预测市场、后者是博彩共识，**生成过程独立**——所以同桶但不需要共线惩罚。
- 桶 3（强弱）：三家国家队评级**完全独立**——eloratings.net 是纯结果驱动 Elo；PELE 含 Transfermarkt 身价 + 球员年龄；KU Leuven DTAI 是 Poisson + Elo 复合学术模型。**这是本评估带来的最大独立性升级**。

### 4.2 是否替换 `football_logic` 的 0.5 手动值

**当前**（参考 `data_sources.md` 第 7 节 + `jc_ev.py` 第 308 行）：
- 手动 `manual_prob` 默认 0.35 权重，仅在多源不可用时兜底。
- "football_logic" 本来就不是 `jc_ev.py` 的一个字段——用户原文应是指"在没有模型的场次手动估的概率"。

**建议**：保持 `manual_prob` 现状（仅在 1 源时使用，权重 0.35）。**不要把 PELE/ClubElo 综合值伪装成 `manual_prob`**——这会绕过 `source_count >= 2` 的多源校验。直接进 `ADDITIONAL_PROB_FIELDS`。

### 4.3 与 `analyze_match_whales.py` / `score_whale_signals.py` 的关系

本文件接入的所有数据源**不直接进入 `lean_score` 公式**（见 `whale_monitoring.md` 第 1 节加权）。它们只通过 `compute_probabilities()` 影响 `adj_prob`，再通过 `EV = adj_prob × SP - 1` 影响 `decision` 字段。

唯一例外：**P1-D 的 Sofascore/FotMob 首发确认** 应当**触发 `enrich_with_account_signals.py` 的"首发反向→降级为观察"** 逻辑——这条已经在 `live_trading_workflow.md` L5/L6 和 `pre_match_sporttery_workflow.md` § 2.3 写过。

### 4.4 写入 slate 的新列（建议 schema）

为后续 .py 改动准备的列名（**本评估不创建文件，仅记录**）：

```
# 现有列：signana_prob, polymarket_raw_prob, manual_prob, sporttery_sp,
#         news_adjustment, lineup_adjustment, market_movement_adjustment,
#         account_signal_score, ...

# P0/P1 新增建议：
elo_prob                  # P0-A: eloratings.net → logistic
pele_prob                 # P0-C: PELE → logistic
kuleuven_prob             # P1-A: KU Leuven → logistic
bookmaker_consensus_prob  # P0-B: The Odds API devig
home_elo, away_elo        # 调试可见
home_pele, away_pele      # 调试可见
home_kuleuven, away_kuleuven  # 调试可见
```

`jc_ev.py` 的 `ADDITIONAL_PROB_FIELDS` 已经定义了 `elo_prob` / `bookmaker_consensus_prob`，只需**追加 `pele_prob` 与 `kuleuven_prob`**。

### 4.5 不重复 `improvement_proposals_2026.md` 已有内容

本文件**仅引用**以下章节，不复制：
- 第 2 节 playmobil/worldcup-forecast 借鉴清单
- 第 3.1 节 ClubElo / eloratings.net 接入（本文件 P0-A 补充"为什么升级到 P0"）
- 第 3.2 节 The Odds API（本文件 P0-B 补充 sport key 探活）
- 第 4 节 EV / Kelly / CLV 三件套
- 第 5 节 聪明钱历史 PnL
- 第 6 节 20:30 timer
- 第 7 节 优先级路线图

---

## 5. 关于 Opta 的诚实说明

**事实**：
- Opta（Stats Perform 旗下）核心数据**完全是企业付费**。参考 [statsperform.com FAQ](https://www.statsperform.com/faqs/stats-perform-faqs-pricing-licensing/)：
  > "Stats Perform's products and pricing are tailored to meet the requirements of large and small enterprise-level clients. As our solutions and services are designed for organisations rather than individual use, please contact our expert sales team for a customised quote."
- 零售/开发者**拿不到原数据**；推算下来最便宜的企业方案也是 €250+/月（参考 [sportmonks 2026 对比](https://www.sportmonks.com/football-api/alternatives/)）。

**但是 Opta 的派生指标在 FBref / Understat 上能间接看到**：
- **FBref 公开页面里的 xG / xGA / 高质量射门次数等列**——其数据源是 **Opta + StatsBomb 授权**（FBref 官网底部明示）。这意味着我们通过 P1-B 抓 FBref 时，**间接复用了 Opta 的一部分 Opta-级别的派生指标**。
- **Sofascore / FotMob 的 xG**——是它们**自己的模型**，不与 Opta 同源；可以作为"另一家"对比，但**不能等同于 Opta xG**。
- **StatsBomb open-data 的 xG**——StatsBomb 自家模型（与 Opta 不同），方法学公开。

**所以本评估的表述统一为**：

> "经由 FBref / Understat / StatsBomb 间接复用 Opta 派生指标（仅限 xG/xGA/射门质量等公开维度），不直连 Opta API。"

**不要承诺**：
- ❌ "接入 Opta" / "Opta 数据"
- ❌ "Opta xG"（FBref 上的 xG 实际是经过 FBref 二次组织的、可能与 Opta 原值有细微出入）
- ❌ "Opta Twitter / OptaJoe / Opta Analyst 推文/帖子"（社媒，按用户原则一律拒绝）

**可以承诺**：
- ✅ "FBref 上的 Opta 系派生指标"
- ✅ "三家独立 xG 模型（FBref/Opta 系、Sofascore 自模、StatsBomb 自模）的对比"

---

## 6. 落地清单（按用户"完成回复"格式预先汇总）

### 评估覆盖
- 共 17 家机构 / 数据源
- P0：3 家（eloratings.net、The Odds API、PELE 二手 CSV）
- P1：4 家（KU Leuven、FBref 降级、Understat、Sofascore+FotMob 合并）
- P2：4 家（StatsBomb、Football-Data.org、ESPN 隐藏 API、ClubElo 俱乐部）
- 拒绝：8 家（Opta、Wyscout、InStat、Sportradar、Sportmonks、API-Football、Bet365/Pinnacle 直连、所有社媒）

### 最推荐的 3 家（理由）
1. **PELE（Silver Bulletin）二手 CSV** —— 替代用户原表中"538 SPI（已死）"位置；Nate Silver 重写的国家队模型，含球员身价；通过 [steodose/world-cup-2026](https://github.com/steodose/world-cup-2026) 直接 GET，**0 抓取成本**。
2. **The Odds API devig 共识** —— 唯一真正的"市场独立第二轨道"；500 credits 免费层足够每天 1 次 h2h+totals × eu,uk。
3. **eloratings.net World.tsv（国家队 Elo）** —— 替代用户原表中"ClubElo 误用国家队"位置；TSV 无认证、国内直连、5 行 awk 就能解析。

### 用户下一步该看哪 3 节
- **§ 1 评估矩阵**：17 家全表，国内直连标注完整。
- **§ 2 三档优先级路线图**：P0/P1/P2 + 拒绝清单 + 实施天数估算。
- **§ 3.3 P0-C PELE 接入**：本评估最大新发现的详细 curl + 二手仓库定位。

---

## 7. 参考资料（全部真实可核 URL）

### 评估与对比类
- FiveThirtyEight 关停报道：https://fromthebyline.substack.com/p/fivethirtyeight-is-dead-long-live
- FiveThirtyEight SPI 历史评估：https://www.transferscience.com/p/how-good-really-was-fivethirtyeights
- 2026 足球 API 全景对比：https://www.sportmonks.com/football-api/alternatives/
- 2026 Odds API 对比：https://oddspapi.io/blog/odds-api-pricing-2026-comparison/
- Best Football APIs 2026（Highlightly 撰）：https://highlightly.net/blogs/best-football-apis-in-2026

### P0 / P1 数据源官方页
- The Odds API v4 文档：https://the-odds-api.com/liveapi/guides/v4/
- The Odds API 免费层细则：https://oddspapi.io/blog/the-odds-api-free-tier-limits/
- eloratings.net：https://www.eloratings.net/
- eloratings World.tsv：https://www.eloratings.net/World.tsv
- ClubElo API：http://clubelo.com/API
- Nate Silver PELE 介绍：https://www.natesilver.net/p/pele-international-football-rankings-soccer-ratings-projections
- Nate Silver PELE 方法学：https://www.natesilver.net/p/pele-methodology
- Nate Silver 2026 世界杯预测：https://www.natesilver.net/p/world-cup-2026-odds-predictions
- steodose/world-cup-2026（PELE/KU Leuven/Elo 三源二手 CSV）：https://github.com/steodose/world-cup-2026
  - 三源融合 commit：https://github.com/steodose/world-cup-2026/commit/d3badc92f3ad6b9dc39f0e914ccdbbb54c801ccf
  - fetch_ratings.py 参考实现：https://github.com/steodose/world-cup-2026/blob/main/fetch_ratings.py
- Understat（无官方文档，社区入口）：
  - 抓取指南 2026：https://scraperly.com/scrape/understat
  - `understatapi` PyPI：https://pypi.org/project/understatapi/
  - `understat` PyPI：https://pypi.org/project/understat/
  - soccerdata Understat 修复 commit：https://github.com/probberechts/soccerdata/commit/61c071b60ab8f8f16accdbe591634514cc3a9ab5
- FBref 反爬现状：
  - Sports-Reference bot policy：https://www.sports-reference.com/bot-traffic.html
  - soccerdata Cloudflare issue #916：https://github.com/probberechts/soccerdata/issues/916
  - soccerdata 1.9.0 fix commit：https://github.com/probberechts/soccerdata/commit/7d1622daf85c62eb317a772ec7bccb5b43739e0c
  - soccerdata FBref 文档：https://soccerdata.readthedocs.io/en/stable/reference/fbref.html
- Sofascore wrapper：
  - `pseudo-r/Public-Sofascore-API`：https://github.com/pseudo-r/Public-Sofascore-API
  - `pysofascore` PyPI：https://pypi.org/project/pysofascore/
  - `pseudo-r/sportly` Sofascore 文档：https://github.com/pseudo-r/sportly/blob/master/docs/sofascore/README.md
- FotMob wrapper：
  - `pseudo-r/Public-FotMob-API`：https://github.com/pseudo-r/Public-FotMob-API
  - `pseudo-r/sportly` FotMob 文档：https://github.com/pseudo-r/sportly/blob/master/docs/fotmob/README.md

### P2 / 参考类
- StatsBomb open-data 主仓：https://github.com/statsbomb/open-data
- StatsBomb open-data competitions.json：https://github.com/statsbomb/open-data/blob/master/data/competitions.json
- `statsbombpy` 客户端：https://github.com/statsbomb/statsbombpy
- Football-Data.org v4 文档：https://docs.football-data.org/general/v4/policies.html
- Football-Data.org 注册：https://www.football-data.org/client/register
- ESPN 隐藏 API：
  - `pseudo-r/Public-ESPN-API`：https://github.com/pseudo-r/Public-ESPN-API
  - `bennyrad/Public-ESPN-API`：https://github.com/bennyrad/Public-ESPN-API
  - ScrapeCreators 教程：https://scrapecreators.com/blog/espn-api-sports-data
  - sportsdataverse WC 端点：https://js.sportsdataverse.org/docs/wc/reference/web

### Opta / Wyscout / InStat（拒绝接入，仅供参考）
- Stats Perform 价格 FAQ：https://www.statsperform.com/faqs/stats-perform-faqs-pricing-licensing/
- Wyscout 价格：https://www.hudl.com/en_gb/products/wyscout/pricing
- Wyscout Data API：https://www.hudl.com/en_gb/products/wyscout/data-api
- Hudl 收购 Wyscout/InStat 报道：https://360scouting.com/wyscout-alternatives/
- Opta Alternative 评测（TheStatsAPI）：https://www.thestatsapi.com/compare/opta-alternative

### 反爬 / 网络访问
- 中国大陆 2026 blocked 应用列表：https://www.travelchinacheaper.com/index-blocked-websites-in-china
- VPNMentor 2026 国内访问指南：https://www.vpnmentor.com/blog/country-access/4-ways-unblock-sites-china-youre-already/
- Cloudflare bypass 2026 综述：https://use-apify.com/blog/how-to-bypass-cloudflare-web-scraping
- curl_cffi 文档：https://curl-cffi.readthedocs.io/en/stable/

### 工程参考
- `probberechts/soccerdata` 主仓：https://github.com/probberechts/soccerdata
- soccerdata 完整文档：https://soccerdata.readthedocs.io/en/stable/

---

## 8. 不做（明确）

- ❌ 不修改任何 `.py`（本文件全程**仅设计**，目标 schema 在 § 4.4 列出）
- ❌ 不创建新 systemd timer（与 `improvement_proposals_2026.md` § 6 已有的 20:30 timer 一致）
- ❌ 不重复 `improvement_proposals_2026.md` 已有的 ClubElo / Odds API / 温度校准 / Kelly / CLV 章节——只引用
- ❌ 不引入需要付费/翻墙的数据源作为 P0/P1（Sofascore/FotMob 走代理是事实，但仅放在 P1 且明确风险）
- ❌ 不写社交媒体情绪 / 论坛传言 / Opta Twitter / "必中"帖（与 `live_trading_workflow.md` L20 / `pre_match_sporttery_workflow.md` S14 / 用户多次明确约束一致）
- ❌ 不承诺"接入 Opta"——仅承诺"经由 FBref 间接复用 Opta 派生指标"
- ❌ 不把 PELE / KU Leuven 单独包装成"自研模型"——保留 Silver Bulletin / KU Leuven DTAI 的 attribution

---

## 9. 赛中实时比分 / 进球延迟（新维度，详见专文）

> 本文件 §1 评的是**赛前模型/分析源**（ESPN 当时只列为 P2 兜底赛程、Sofascore/FotMob 列为 P1 首发源）。
> **赛中"in-play 进球延迟"是另一条目标**（秒级~十几秒拿到进球，武装赛中策略），已在东京服务器实测并单列：
> **见 `references/live_score_sources.md` + 适配器 `scripts/fetch_live_score.py`（纯标准库）。**

2026-06-30 东京服务器实测结论（一句话版）：

- **最快最稳 P0 = ESPN 隐藏 API**（`fifa.world/scoreboard`，warm RTT 0.04–0.16s，无认证无反爬，**唯一直出进球射手+分钟+类型**）——
  这**修正**了 §1 #16 对 ESPN"仅赛程兜底"的定位：就**赛中比分/分钟/进球事件**而言它是最优源，只是球员深度 stats 仍残。
- **备源 = FotMob `/api/data/matches`**（warm RTT 0.03–0.49s，无需 x-mas，独立公司兜底；旧 `/api/matches` 已 404）。
- **Sofascore 赛中实时明确拒绝**：东京服务器恒 403（Akamai TLS 指纹），标准库不可达——与 §3.7 把它列为 P1 首发源不矛盾（首发可手动/代理一次性取，赛中高频轮询则拿不到）。
- 进球→适配器告警典型 **≈ 5–40s**（传输 <1s 实测 + 服务端刷新 ~5–30s + 12s 轮询）；轮询建议 10–15s（默认 12s）。
