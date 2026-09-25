# 自动交易策略与风控

## 核心原则

```text
市场已经定价到 0.95 以上，不追。
巨鲸同向但价格太贵，只观察。
巨鲸同向 + 价格还合理 + 足球逻辑一致，可以跟。
多个市场互相印证，优先买更宽的盘口（晋级/大小球/胜平负），不盲买比分。
默认先选更稳、更宽、退出更清晰的方案，不为了多赚去压更薄盘口。
同一剧本里，更薄的高回报线只能做第二选择，不能反客为主。
```

自动购买必须最后上线。第一版只做：巨鲸监控 + 币安行情抓取 + 一键生成买入建议 + 人工确认下单。

## 信号评分模型（`score_whale_signals.py`）

每个可买选项生成 `signal_score`（0-1），由 6 个维度加权：

| 维度 | 权重 | 说明 |
|---|---:|---|
| 市场概率 | 25% | 当前价格代表的隐含概率 |
| 巨鲸同向 | 25% | 多个重点账户同方向加仓 |
| 盘口变化 | 15% | 价格突然上升/下降 |
| 成交量变化 | 15% | 短时间成交量异常 |
| 足球逻辑 | 10% | 战术、伤停、场面、赛制（人工输入 0-1） |
| 价格性价比 | 10% | 是否已经太贵（越贵越低） |

分层：

- `A`：可买主仓（signal_score ≥ 0.70 且未临结算极端价）
- `B`：小仓跟随（0.55-0.70）
- `C`：观察（0.40-0.55）
- `D`：不买（< 0.40）
- `X`：盘口太贵 / 临结算（price ≥ 0.95 或距结算 < late_stage 分钟），不追，覆盖其它分层

## 推荐排序（不再只看 EV）

1. 是否能买（市场 OPEN、有流动性、白名单内）
2. 是否属于更稳 / 更宽 / 更好退出的表达
3. 当前市场大方向
4. 巨鲸是否同向
5. 盘口有没有突然变化
6. 足球剧本是否一致
7. 价格是否太贵
8. EV 是否还能接受
9. 仓位是否过重

## 五种交易模式

`templates/auto_trade_policy.yaml` 的 `trade_mode`：

### Mode 0 — `monitor_only`
只输出建议，不下单。默认模式。

### Mode 1 — `paper`
纸面交易：记录如果真实执行会怎样（模拟买入价、模拟份额），赛后复盘盈亏。不触碰真实 API 下单。

### Mode 2 — `confirm`
系统生成下单命令，调 `Get Quote`，显示价格/滑点/预估份额，必须用户输入 `yes` 才调 `Place Order`：

```text
准备买入：
比赛：荷兰 vs 摩洛哥
玩法：最终晋级
盘口：Team to Advance
选项：摩洛哥
金额：30U
当前报价：0.525
最大滑点：2%

是否执行？yes/no
```

### Mode 3 — `auto_guarded`
只允许白名单市场 + 小额自动执行，且必须通过 `auto_trade_guard.py` 全部检查：

```yaml
auto_guard:
  max_order_usdt: 20
  max_match_exposure_usdt: 80
  max_daily_loss_usdt: 100
  max_slippage_bps: 200
  cooldown_seconds: 90
  require_signal_grade: A
```

### Mode 4 — `auto_restricted`
限制自动化：只允许卖出、减仓、撤单、提醒，不允许新买入。适用于事故后观察期、模型升级期、用户暂停买入但允许风险管理的场景。

## 2026-07-01 事故经验：自动化分级规则

这次事故暴露的问题不是“不能自动化”，而是自动化必须先证明自己有资格自动：

1. **盘口语义硬校验**：任何真钱自动买入必须保存 `topic_title/topic_question/semantic_market_type`。`Halftime Result`、`leading at halftime`、`More Markets`、`Exact Score`、`Spread`、`O/U`、`BTTS` 不能伪装成全场 `moneyline`。
2. **单一异动不是买入理由**：巨鲸、盘口价格、成交量、流动性变化只可作为辅助信号；只有流动性下降或成交异动时，只记录/摘要，不生成买入计划。
3. **必须有剧本和退出路径**：自动买入要同时记录 `strategy_script` 与 `exit_plan`，说明为什么买、什么情况止盈、什么情况止损/失效。
4. **同场互斥限制**：同一场全场胜平负 `Yes` 自动仓位最多 1 个；发现同场互斥组合时整单拒绝。
5. **手动仓位默认不托管**：`source=manual_position_sync` 的仓位只记录和提醒，不自动卖出；除非显式开启 `position_management.auto_sell_manual_positions=true`，且该仓位有退出计划。
6. **止损需确认，不一刀切**：价格跌破止损线只是进入 `stop-watch`；至少连续多轮报价确认，且剧本失效/流动性可成交时才允许自动止损。`O/U Under` 这类剧本未被推翻时优先提醒或分批减仓。
7. **事故沉淀为候选规则**：每次错误交易要写入复盘报告和候选规则；经日志回放/测试验证后，再升级为硬风控。

### 专项剧本不是永久禁止

`exact_score`、`penalty`、`first_to_score` 这类窄盘口默认仍不进普通自动买入白名单；但如果满足以下条件，可以作为**专项剧本候选**进入 `monitor_only/paper/confirm`：

- `market_type` 在 `auto_allowed.specialty_allowed_markets` 内；
- 订单显式带 `specialty_script=true` 和 `strategy_id`；
- 有可复盘的 `strategy_script`、`exit_plan`、盘口语义字段和多信号来源；
- 不能把专项盘口伪装成全场 `moneyline`；
- 未经过回测/重放前，不应直接升级为真钱 `auto_guarded`。

当前已落地的专项剧本：`pre_goal_draw_scoreline_scalp`。它只研究 0-0 未进球前的 `draw` / `1:1` 时间价值短线，目标是进球前止盈离场；任意进球即剧本失效，不持有到结算。

## 云端 sell-only 托管计划

用户手动或本机评估后买入的比分/组合仓位，可以通过 `data/cloud_sell_plans/active_sell_plan.json` 交给云端卖出管理器托管。边界如下：

- `auto_sell_manager.py` 可以读取 sell plan 中的 `target_profit_mult`、`event_exit`、`time_exit_minute` 等卖出条件。
- sell plan 的 `management_authorized=true` 只授权**卖出该规则匹配的仓位**，不代表开启全局手动仓位托管。
- sell plan 中的 `reverse_after_sell` 只生成 `REVERSE_BUY_SIGNAL` 记录/提醒，**不会自动买入**。
- 真卖仍需要运行 sell manager 且显式传 `--allow-real-sell`；自动买入服务和真钱买入开关保持独立关闭。
- 本机每日评估入口：`scripts/daily_scoreline_evaluator.py --date YYYY-MM-DD`。

## 下单前风控检查（`auto_trade_guard.py`）

每次下单前检查，全部通过才放行：

1. 市场是否在白名单；窄盘口只有命中 `specialty_allowed_markets` 且带专项剧本时才放行。
1b. 盘口语义是否可证明且未命中禁止关键词。
1c. 是否有明确交易剧本。
1d. 是否有退出计划。
1e. 是否有多信号确认，且不是单纯流动性/成交异动。
2. 选项是否和推荐一致。
3. 当前价格是否超过追价上限。
4. 滑点是否超过限制。
5. 单场总敞口是否超限。
6. 当日亏损是否超限。
7. 是否已经买过同方向（去重/冷却）。
7b. 是否已有同场互斥胜平负 Yes 持仓。
8. 是否处于临结算极端价（≥0.95）。
9. API quote 是否过期（`expireAt`）。
10. 下单后是否成功同步仓位。

## 策略输出格式（固定）

```text
比赛：
玩法：
盘口：
选项：
当前价格：
市场概率：
巨鲸信号：
是否异常调动：
推荐动作：
建议金额：
最大亏损：
止盈/减仓条件：
不买理由：
已扫描市场族：
落选市场：
更稳线 / 更优线：
推荐迁移说明：
卖出紧迫度：
挂单上限：
```

示例：

```text
比赛：荷兰 vs 摩洛哥
玩法：最终晋级
盘口：Team to Advance
选项：摩洛哥晋级
当前价格：0.525
巨鲸信号：强，多个账户临场加仓
推荐动作：跟随小仓
建议金额：30U
追价上限：0.58
止盈：价格到 0.70 卖出一半
止损：价格跌破 0.42 或大户反向换边
```

## 上线顺序（强制）

1. 先接 Binance 市场数据。
2. 再做巨鲸资金流监控。
3. 再做交易计划生成。
4. 再做纸面交易 2-3 天。
5. 再开人工确认下单。
6. 最后才开小额自动下单。

任何阶段未稳定，不允许跳到下一阶段开放真实/自动下单。
