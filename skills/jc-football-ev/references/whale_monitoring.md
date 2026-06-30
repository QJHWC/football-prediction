# 巨鲸 / 机器人资金流监控规则

## 目标

回答四个问题，而不是机器乱买：

1. 市场正在买什么（盘口大方向）。
2. 巨鲸/机器人正在买什么（重点钱包资金流方向）。
3. 价格是否还能追（性价比）。
4. 该买哪个盘口、买多少（仓位）。

## 监控两层数据

### A. Polymarket 钱包层（`monitor_whale_flows.py`）

数据源：`https://data-api.polymarket.com/positions`（公开只读，无需认证）。
监控对象在 `templates/whale_watchlist.csv`，字段：

```csv
wallet,label,type,priority,is_bot,is_market_maker,is_followable,weight,notes
```

账户分类与用法：

- **方向型巨鲸**（`type=directional_whale`, `is_followable=true`）：可参考方向。重点看 moneyline、spread、total、team to advance。
- **高频机器人**（`type=hft_bot`, `is_bot=true`, `is_followable=false`）：不跟单，只看资金流和盘口方向。
- **做市/对冲**（`type=market_maker`, `is_market_maker=true`, `is_followable=false`）：不复制仓位，只看是否突然撤单、换边、加仓。
- **安全单账户**（`type=safety`）：0.95-0.99 临结算单，默认剔除，不作为推荐依据。

每 15-30 秒抓一次快照，写入 `data/whale_snapshots/<match>/<ts>.json`，并对比上一快照。

### B. Binance Prediction 盘口层（`monitor_binance_market.py`）

数据源：`/sapi/v1/w3w/wallet/prediction/market/list`（签名只读）。
监控 `templates/binance_focus_markets.csv` 里的重点比赛/盘口，写入 `data/binance_market_snapshots/<match>/<ts>.json`。

每个快照记录：`price`、`chance`、`liquidity`、`volume`，并算出与上一快照的差值。

## 快照差分维度

对比两次快照：

```text
价格变化（price delta / pct）
成交量变化（volume delta，USD）
流动性变化（liquidity delta / pct）
重点钱包 current_value 变化（per wallet delta）
同方向加仓的重点账户数量
是否从 No 切到 Yes
是否从 Under 切到 Over
是否从某队晋级切换到另一队
```

## 异常触发条件

默认规则（可在 `templates/auto_trade_policy.yaml` 的 `abnormal_rules` 覆盖）：

```yaml
abnormal_rules:
  price_jump_pct_5min: 8
  volume_jump_usd_5min: 50000
  whale_position_delta_usd: 30000
  same_side_whale_count: 2
  liquidity_drop_pct_5min: 25
  late_stage_minutes_before_settlement: 30
```

任一规则命中即产生一条 `abnormal_event`：

```text
比赛：荷兰 vs 摩洛哥
市场：Team to Advance
方向：摩洛哥晋级
变化：3个重点账户同向加仓，合计 +72万
当前价格：0.525
建议：可跟 20U-40U，不追高超过 0.58
```

## 过滤噪音

- 机器人/做市账户的 delta 只计入“资金流方向”，不计入 `same_side_whale_count`（除非 `is_followable=true`）。
- 0.95+ 安全单的 delta 不触发跟随建议，只记录“市场临结算定价”。
- 快速买入后快速卖出（同一窗口内反向）视为对冲噪音，降权。
- 临结算 30 分钟内的极端价（≥0.95）默认进入 `X` 级，不追。

## 输出

`monitor_whale_flows.py` / `monitor_binance_market.py` 输出：

- 滚动时间线（控制台 + `reports/live_monitor/<match>_<date>.md`）：

```text
10:32:00 摩洛哥晋级 +12万
10:34:30 平局价格 0.41 -> 0.46
10:36:00 小2.5 0.84 -> 0.89
```

- `data/signal_snapshots/<match>/<ts>.json`：结构化异常事件，供 `score_whale_signals.py` 和 `generate_trade_plan.py` 消费。

## 与评分的衔接

监控只负责发现“异动”和“方向”，不直接决定买不买。
是否买、买多少由 `score_whale_signals.py`（信号评分）+ `generate_trade_plan.py`（仓位）+ `auto_trade_guard.py`（风控）共同决定。
