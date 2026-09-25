# 多源数据与模型融合

## 为什么升级

前几次分析的主要问题不是 EV 公式本身，而是概率输入太薄：

- 只用 Signana + Polymarket 的 1X2，无法可靠转译比分、总进球、半全场。
- 对让球胜平负的派生概率过多依赖人工判断，容易把 `[-1]让负`、`[-1]让平` 的实际含义和概率覆盖范围混淆。
- 娱乐比分票的高奖金额容易干扰判断，但准确比分需要独立的进球分布模型，不能从 1X2 直接拍脑袋。
- 第一日 7 张全中是锚点集中后的顺风结果，不代表同结构每天都稳定；后续错误多来自把上一日有效模式硬迁移到新盘口。

## 每日必须分层

1. **盘口层**：体彩 SP、单关/过关可用性、赔率变化。
2. **1X2 概率层**：Signana、Polymarket、其他市场/模型共识。
3. **账户信号层**：Polymarket watchlist 当前持仓；剔除安全单、做市噪音和明显对冲。
4. **强弱层**：Elo/SPI/排名差、近期状态、国际赛历史样本。
5. **进球分布层**：Poisson / Dixon-Coles / xG 转换，用于比分、总进球、让球胜平负。
6. **赛前信息层**：首发、伤停、轮换、出线压力、天气、旅行、场地。
7. **执行层**：只能买当前页面允许的玩法；不能用不可买的单关方案替代真实可买组合。

## 推荐外部数据源

- Sporttery live odds:
  - Page: `https://m.sporttery.cn/mjc/jsq/zqspf/`
  - API used by the local script: `https://webapi.sporttery.cn/gateway/uniform/football/getMatchCalculatorV1.qry`
  - Fetch all pools with `poolCode=hhad,had,crs,ttg,hafu`.
  - Always bypass Clash/system proxy for Sporttery; direct local China IP access is required when the site blocks foreign IPs.
  - Use `matchDate` to filter tomorrow's calendar fixtures. `businessDate` is the match-number date and can differ from kickoff date.
  - Record the exact single-buy marker per play/handicap. The visible blue `单` maps to the API audit fields stored in `single_marker_source`; do not assume another handicap or play in the same match is also single-buyable.
- Signana: `https://www.signana.com/worldcup/predictions`
  - 用 `$10000` 三项分配作为模型概率。`stake / 10000` 或 `stake / match_total` 才是输入概率；不要把页面投注金额当成中国体彩下注金额。
- Polymarket: `https://polymarket.com/sports/world-cup/games`
  - 用三项价格归一化成市场概率。
  - API 规则、限速、认证边界、geoblock 和只读接入流程见 `polymarket_api.md`。
  - 默认只读 Gamma/CLOB public data；不要把 Polymarket 页面投注或交易规模转成中国体彩下注金额。
- Polymarket account watchlist:
  - 账户过滤、机器人/高手分类和体彩转译规则见 `polymarket_accounts.md`。
  - 抓持仓：`python3 skills/jc-football-ev/scripts/fetch_polymarket_accounts.py --date <YYYY-MM-DD>`。
  - 合并到 slate：`python3 skills/jc-football-ev/scripts/enrich_with_account_signals.py --slate <slate.csv> --accounts data/polymarket_accounts_<YYYY-MM-DD>.csv --out <slate_accounts.csv>`。
  - 账户信号只调整置信和玩法优先级，不能覆盖蓝色 `单`、过关限制和足球逻辑。
- Opta Analyst / ESPN / FIFA / SofaScore / FotMob / Rotowire / SportsMole
  - 查球队新闻、预期首发、伤停、天气和赛前战术背景。
- ClubElo / World Football Elo / SPI 类模型
  - 提供强弱基线，不直接等同体彩可买概率。
- 主流博彩公司 1X2 均赔
  - 转成隐含概率并去水，作为 bookmaker consensus。

## 可参考 GitHub 项目

- `playmobil/worldcup-forecast`
  - Signana 的公开参考项目；日常不本地跑，只用结果页。
- `probberechts/soccerdata`
  - Python 足球数据抓取包，可抓 Club Elo、FBref、Football-Data、Sofascore、SoFIFA、Understat、WhoScored 等来源；适合后续本地自动化数据层。
- `statsbomb/open-data`
  - 免费 StatsBomb 事件数据；适合学习 xG/进球分布建模，但不保证覆盖今日世界杯赛程。
- `martineastwood/penaltyblog`
  - 足球赔率与 Poisson/Dixon-Coles 建模工具思路来源；可参考其建模框架。
- `JaseZiv/worldfootballR`
  - R 生态足球数据工具；适合作为数据源思路，不作为每日必跑依赖。

## 融合权重建议

默认只作为起点，实战按数据质量调整：

- Signana: 25%
- Polymarket normalized: 25%
- bookmaker consensus: 20%
- Opta/Elo/SPI 类强弱模型: 15%-20%
- Poisson/xG 派生概率: 20%
- 手动概率只用于截图玩法没有直接模型时，且必须标低置信。

当来源少于 2 个时，不允许自动进主仓；只能候选或小额攻击复核。

## 比分/总进球/让球转译

- 先得到主队进球均值 `lambda_home` 和客队进球均值 `lambda_away`。
- 用 Poisson 分布生成 0-7 球矩阵。
- 从比分矩阵聚合：
  - SPF: 主胜/平/客胜。
  - RQSPF: 按主队让/受球后聚合胜平负。
  - 总进球: 聚合总进球 0/1/2/3/4/5/6/7+。
  - 比分: 直接取对应格子，其他胜/平/负用尾部聚合。
- 如果没有进球均值，不要重推比分票；最多把比分作为娱乐票概率估算。

## 风险规则升级

- 单源正 EV 不进主仓。
- 高分歧正 EV 先进入人工复核，不自动下单。
- 账户信号不是数学概率源，只能作为 `account_signal_score` 小幅修正和玩法排序依据。
- 当前盘口账户与模型/市场共识同向时，可提高 SPF/RQSPF/ZJQ/BF 优先级；futures、做市和安全单账户只写备注。
- 赔率越高，越要求有进球分布或多源共识支持。
- 准确比分、半全场和 4x1+ 组合默认视为娱乐/攻击票，不纳入稳定收益目标。
- 每日推荐优先级：
  1. 多源中高置信、正 EV、可单关或 2x1 的主玩法；
  2. 多源支持且账户信号同向的可买主玩法；
  3. 同逻辑 2x1；
  4. 有进球分布支持的总进球/比分小额补充；
  5. 无正 EV 但用户接受风险时，给最接近稳健和搏一搏排序；否则空仓。
- 单场三项全包必须先做 Dutching 检查：只有三项都可单买且 `sum(1/SP) <= 1` 才能标记为理论保本；否则是锁定亏损或不可执行。
- 单场多玩法组合必须先定义剧本，再配资金：
  - 主剧本占主要资金，例如强队小胜、客队小胜、低总进球、热门不穿盘。
  - 比分和总进球只能作为主剧本的翻译或精确保护，不能各买各的。
  - `总进球0` 只保护 `0:0`；`比分1:1` 只保护 `1:1`；SPF `平` 才保护全部平局。
  - 若主剧本是 under 2.5，3球比分只能小额补尾，不能当核心。
  - 输出前必须列情景净盈亏表，避免看似分散实则同一结果高度集中。

## 外部预测/票单反向学习规则

当用户提供其他人的预测、截图票单、公众号/论坛方案时，可以吸收其“筛选因子”，但不能直接吸收其结论。

可吸收的弱信号：

- **三盘联动**：欧赔/市场胜负方向、亚指/让球深浅、大小球方向是否一致。三者一致时，可把候选置信度小幅上调；三者冲突时，进入人工复核或降低仓位。
- **盘口降温/升温**：强队胜赔回落、让球升盘、大小球升降可作为市场确认信号；但必须和 Polymarket/Signana/体彩 SP 对齐后才可进预算。
- **候选标签体系**：可以把外部的 `A/B/C` 理解为概率置信等级，把 `EV-保护` 理解为“概率够但收益偏低、只小额覆盖”，把 `EV-删除边缘` 理解为“不进主仓、除非与其他候选形成同逻辑保护”。
- **比分簇而不是孤立比分**：如果外部方案同时给出主推比分、次选比分、防冷比分，可把它视为一个比分簇；只有当比分簇和 Poisson/总进球/让球方向一致时，才允许小额补充。

不吸收的内容：

- 没有明确概率、SP、仓位和回撤控制的“EV”标签，不作为数学 EV。
- 赛后看似命中的准确比分，不反推为有效因子；准确比分命中率必须长期回测。
- 多场 3x1/4x1 比分大串默认视为娱乐票，不能进入稳定仓。
- “不可买胜负”“主胜稳”等外部执行结论必须重新用当前体彩可售玩法验证；中国体彩是否单关/可串以实时页面为准。

外部信号最多作为 `manual_prob` 或 `market_movement_adjustment` 的弱修正，通常不超过 `+/-0.02`；如果它和两项以上主数据源冲突，则只能进入观察清单。

## 外部模型报告审计规则

当外部材料是完整 Markdown 报告，而不是单张票或截图时，按“模型链路”审计，不按最终票单照抄。

可吸收：

- **官方快照时间**：记录其使用的 Sporttery 快照时间。晚版只在赔率、阵容、伤停、战意或模型概率有可解释变化时覆盖早版。
- **候选分层**：主线候选、路径保护、EV保护、小博候选、观察、禁入，可以映射到本 Skill 的稳定层/风险层/观察层。
- **样本充足门槛**：如果近赛或同类样本不足，比分和精确总进球即使显示正 EV，也默认降级为观察或娱乐，不进系统推荐。
- **命中率优先的主线**：稳定层先按命中概率和多源共识筛，再用 EV 排序；高 EV 低概率只允许进入风险层。
- **卡盘口概率**：让平或卡线分叉概率高时，深盘穿盘腿不得进入稳定层。
- **EV保护限额**：负 EV 保护只能覆盖已有主线的关键分叉，金额通常 2-4 元，不得扩大成主仓。

不吸收：

- 没有底层代码、JSON、概率公式的 EV 数字不能作为完全可复验事实，只能当候选排序参考。
- 只因为报告版本更晚就放大仓位或更换保护票；必须先做“版本差异审计”。
- `steady_favorite_shutdown`、小比分倾向等模型修正不能机械套用到强弱悬殊且仍有净胜球/出线压力的比赛；这类场景要保留大比分尾部。
- 对比分、总进球的正 EV 不自动转成系统票，除非 Poisson/xG、市场赔率和球队语境同时支持。
