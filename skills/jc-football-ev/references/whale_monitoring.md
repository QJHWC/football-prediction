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

监控只负责发现"异动"和"方向"，不直接决定买不买。
是否买、买多少由 `score_whale_signals.py`（信号评分）+ `generate_trade_plan.py`（仓位）+ `auto_trade_guard.py`（风控）共同决定。

## 顶级持仓者动态发现（替代固定 watchlist）

`templates/whale_watchlist.csv` 是历史固定名单，作为兼容保留。新流程**不再依赖固定名单**，而是按比赛动态发现 + 钱包画像分类：

```
fetch_polymarket_event.py     # 拿某场赛事全部 markets + conditionId
  ↓
fetch_market_holders.py       # /holders?market=<cid>&limit=20，每 outcome 顶级持仓
  ↓
profile_wallets.py            # /value /positions 反查，分类 smart/whale/bot/MM/safety
  ↓
analyze_match_whales.py       # 加权计算 顺向/对冲/聪明钱 → lean_score
  ↓
daily_world_cup_scan.py       # 一天所有场次一次性跑，去重画像缓存
```

`templates/auto_trade_policy.yaml` 的 `holder_analysis` 节控制阈值：whale_min_usd、bot_market_count、smart_money_min_pnl_usd、profile_cache_hours 等。

钱包画像分类与顺向资金权重（`analyze_event` 使用）：

| 类别 | 含义 | 顺向权重 |
|---|---:|---:|
| smart_money | 仓位集中世界杯 + 历史正 PnL + 组合 ≥ $30k | 1.00 |
| directional_whale | 仓位集中世界杯但 PnL 一般 | 0.80 |
| unknown | 信息不足 | 0.40 |
| safety_farmer | 安全单（≥0.95）比例 ≥ 40% | 0.05 |
| hft_bot | 覆盖 > 80 个不同事件 | 0.10 |
| market_maker | 同市场 Yes+No 对冲比例 ≥ 30% | 0.05 |

`analyze_match_whales.py --with-profiles`（以及 `daily_world_cup_scan.py --with-profiles`）触发画像反查，并用 `weighted_directional_usd` 替代 `directional_usd` 进入 `lean_score`。lean_score 公式：

- 35% × 加权顺向占比
- 15% × 聪明钱奖励（smart_money_usd 越多越强）
- 15% × 流动性
- 10% × 24h 价格方向一致
- 10% × 价格性价比（越便宜越高）
- 10% × 对冲干净度（无对冲钱包给满分）
- 5% × 机器人占比惩罚（越多 bot 越扣）

画像缓存：`data/whale_profiles/<wallet>.json`，TTL 默认 12 小时，同一天复跑零额外请求。

## 自动场次清单

`daily_world_cup_scan.py --write-matches-csv` 会把当天 Asia/Shanghai 命中的所有主赛事队名写入 `templates/daily_matches.csv`，供 `monitor_daily_whales.py` 高频监控使用。仍允许手填覆盖。

## 消息推送（`notify.py`）

放服务器上时，关键事件推送到手机。`.env` 配置：

- `NOTIFY_CHANNELS`：`feishu` 首选（国内直连）。备用 `telegram`、`serverchan`。
- `NOTIFY_EVENTS`：`abnormal,plan,confirm,order`（留空=全部）。
- 各渠道凭据：`FEISHU_WEBHOOK`(+`FEISHU_SECRET`)、`TELEGRAM_BOT_TOKEN`+`TELEGRAM_CHAT_ID`、`SERVERCHAN_KEY`。

推送点：盘口/巨鲸异动（`abnormal`）、交易方案（`plan`）、人工确认下单（`confirm`）、下单结果（`order`）。失败只打 warning，绝不中断主链路。

飞书 interactive 卡片：lean_score 自适应 header 颜色（红/橙/蓝），两列网格字段，纯文本摘要。

## LLM 摘要（与主链路解耦）

`summarize_and_push.py` 是独立脚本，由 `jc-llm-summary.timer` 定时调用：读最新 `daily_<date>.json` → 调白鹿 LLM（`bailu-apex-25b`）→ 推一条 `[赛前简报]` 飞书卡片。约束：

- LLM 只翻译/重排，不改数字、不加买卖建议
- 失败/慢都不影响主扫描（主扫描早已推完硬数据）
- `.env` 的 `LLM_ENABLED=false` 可一键关闭

测试：`python3 scripts/notify.py --title 测试 --text hello`
