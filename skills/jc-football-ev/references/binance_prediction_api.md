# Binance Prediction Markets API 接入规则

## 官方来源

- 公告（2026-06-08 上线）: https://www.binance.com/en/support/announcement/detail/1cfffee40a0d49c182e0b4366ea3f374
- FAQ: https://www.binance.com/en/support/faq/detail/5d6f65bc34ff40799b17d84e3630d1f0
- List Markets: https://developers.binance.com/docs/w3w_prediction/market-data/list-markets
- Get Quote: https://developers.binance.com/docs/w3w_prediction/trading/get-quote
- Place Order: https://developers.binance.com/docs/w3w_prediction/trading/place-order

## 开通前置条件

下单（非只读）前必须先在币安账户侧完成：

1. 完成身份认证（KYC）。
2. 创建 Prediction Account / Prediction Wallet，记录 `walletAddress` 和 `walletId`。
3. 开启 SAS（Sub-Account / Self-custody Authorization Service）授权，`place-order-bundle` 需要 SAS。
4. API Key 启用 **Prediction Trading** 权限；第一阶段只开这一个权限，不开自动转账/提现。
5. 建议绑定 IP 白名单。

只读市场数据（List Markets）也是签名端点，但只需要 API Key 的读取权限，不需要 SAS。

## 端点总览

| 用途 | 方法 | 路径 | 权限 | 备注 |
|---|---|---|---|---|
| 市场列表 | GET | `/sapi/v1/w3w/wallet/prediction/market/list` | 读取 | 分页，含 marketTopics → markets → outcomes → tokenId |
| 获取报价 | POST | `/sapi/v1/w3w/wallet/prediction/trade/get-quote` | PREDICTION_TRADE | 返回 `quoteId`，有效期 `expireAt` |
| 下单 | POST | `/sapi/v1/w3w/wallet/prediction/trade/place-order-bundle` | PREDICTION_TRADE + SAS | 用 `quoteId` 执行，返回 `orderId` |

Base URL 默认 `https://api.binance.com`，可用 `BINANCE_BASE_URL` 覆盖。

## 签名（标准 Binance SAPI SIGNED，默认 HMAC）

所有 SAPI 签名端点采用 HMAC-SHA256：

1. 组装请求参数（含 `timestamp` 毫秒，可选 `recvWindow`）。
2. 把参数拼成查询串 `queryString`（`urlencode`）。
3. `signature = HMAC_SHA256(secret=BINANCE_API_SECRET, msg=queryString)`，hex。
4. 把 `signature` 追加到查询串末尾。
5. Header 加 `X-MBX-APIKEY: <BINANCE_API_KEY>`。
6. GET/POST 均使用查询串方式，body 留空（POST 不带 form body）。

`.env` 配置：
- `BINANCE_API_KEY` / `BINANCE_API_SECRET`：币安 API 管理「系统生成」类型 key。
- `BINANCE_KEY_TYPE=HMAC`（默认即可）。

> 注：`binance_common.py` 在底层也兼容 `ED25519` / `RSA`（自行生成密钥），但当前不
> 主推；遇到币安服务维护无法创建 HMAC key 时再考虑切换。

`place-order-bundle` 额外需要 SAS：实际 SAS 头/签名由币安在开通 SAS 时下发的方式决定。本 skill 的 `binance_place_order.py` 预留 `BINANCE_SAS_TOKEN`/`extra headers` 注入点，真实下单前必须先用官方 FAQ 确认当前 SAS 头格式，再填入 `.env`。

## tokenId / 市场字段映射

List Markets 返回结构（节选）：

```text
marketTopics[]
  marketTopicId      # 比赛/话题
  slug, title, question
  endDate, status
  tradeVolume, liquidity, feeRateBps, slippageBps, chainId
  markets[]
    marketId
    externalId
    title            # 盘口标题，如 "UP" / "Morocco to advance"
    tradingStatus    # OPEN / ...
    decimalPrecision
    outcomes[]
      name           # YES / NO / 队名
      price          # 0-1，隐含概率
      chance         # 0-1
      tokenId        # 下单/报价用
      index
```

统一格式（本 skill 内部）：

```text
marketTopicId, marketId, tokenId, topic_title, market_title, outcome,
price, chance, liquidity, volume, end_date, status, fee_rate_bps, slippage_bps, chain_id
```

足球玩法识别（关键词，大小写不敏感）：

- Moneyline / Match winner / "to win" → `moneyline`
- Spread / Handicap / "-1.5" → `spread`
- O/U / Over/Under / Total goals → `total`
- "to advance" / "Team to Advance" / "qualify" → `team_to_advance`
- "exact score" / 比分形式 `2:1` → `exact_score`
- 点球 / "penalty shootout" → `penalty`

## Get Quote 参数

| 参数 | 说明 |
|---|---|
| walletAddress | Prediction 钱包地址 |
| tokenId | 目标 outcome 的 tokenId |
| side | `BUY` / `SELL` |
| amountIn | 输入金额，**wei，18 位小数**。`1 USDT = 1000000000000000000`。MARKET 最小约 1.5 USDT |
| orderType | `MARKET` / `LIMIT` |
| slippageBps | 滑点上限，basis points，1-10000 |
| priceLimit | LIMIT 必填，`> 0` |
| chainId | 默认 `56`（BSC） |
| feeRateBps | 默认 200 |
| fundingSource | `MPC` / `CEX`，默认 `MPC` |

返回关键字段：`quoteId`、`averagePrice`、`lastPrice`、`priceImpact`、`amountOut`、`minReceive`、`feeAmount`、`expireAt`。`expireAt` 之后报价作废，必须重新 quote。

## Place Order 参数

| 参数 | 说明 |
|---|---|
| walletAddress | 同上 |
| walletId | 钱包 ID |
| quoteId | 来自 Get Quote |
| timeInForce | MARKET→`FOK`，LIMIT→`GTC` |
| accountType | `SPOT` / `FUNDING` |
| orderType | `MARKET` / `LIMIT` |
| slippageBps | 同 quote |
| priceLimit | LIMIT 必填 |
| fundingSource | `MPC` / `CEX` |

返回 `orderId`。下单后必须查询持仓确认是否成交。

## 金额换算

- USDT → wei：`int(round(usdt * 1e18))`。
- wei → USDT：`wei / 1e18`。
- MARKET 单 `amountIn` 必须 ≥ 1.5 USDT（`1500000000000000000`），否则返回 `-9000 order amount too small`。

## 安全与合规边界

- 不把 key/secret/SAS token 写进代码、报告或日志；只记录 `orderId`、`quoteId`。
- 默认只开 Prediction Trading 权限，第一阶段不开自动转账。
- 默认 `trade_mode=monitor_only`；真实下单必须人工确认。
- 自动下单只允许白名单市场 + 小额，且必须通过 `auto_trade_guard.py` 全部检查。
- 调用频率：市场列表按 ≤1 req/2s 缓存；监控轮询间隔 ≥15s，避免触发风控/限频（每个端点 weight 200）。
- 地理/合规：下单前确认当前账户所在地允许使用 Prediction Markets；不确定时只做监控。
