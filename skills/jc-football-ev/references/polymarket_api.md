# Polymarket API 接入规则

## 官方文档来源

- Introduction: https://docs.polymarket.com/api-reference/introduction
- Rate limits: https://docs.polymarket.com/api-reference/rate-limits
- Authentication: https://docs.polymarket.com/api-reference/authentication
- Clients and SDKs: https://docs.polymarket.com/api-reference/clients-sdks
- Geoblock: https://docs.polymarket.com/api-reference/geoblock

## 本 Skill 的使用边界

- Polymarket 在竞彩足球流程里只作为市场概率信号源，不直接作为下单策略。
- 默认只使用公开、无需认证的读取接口；不接收、不保存、不读取用户私钥、API secret、passphrase。
- 不把 Polymarket 价格直接等同于体彩可买概率；必须先和 Signana、Sporttery SP、球队信息、进球分布一起融合。
- 生成中国体彩方案时，仍以 Sporttery 当前页面/API 的 `单`、过关方式和 SP 为执行约束。

## API 面

- Gamma API: `https://gamma-api.polymarket.com`
  - 用于发现和浏览市场：events、markets、tags、series、sports、search、public profiles。
  - 本 Skill 优先用它查世界杯比赛事件、市场标题、outcomes、outcomePrices、volume、liquidity、market slug。
- Data API: `https://data-api.polymarket.com`
  - 用于用户仓位、成交、活动、持仓人、open interest、leaderboard、builder analytics。
  - 本 Skill 可用于公开 watchlist 钱包的当前世界杯持仓；只作为账户信号层，不读取、不保存用户自己的私钥或认证凭据。
- CLOB API: `https://clob.polymarket.com`
  - 公开读取：orderbook、price、midpoint、spread、price history。
  - 认证操作：下单、撤单、心跳、余额/allowance 等。
  - 本 Skill 只在需要更细价格时读取公开 orderbook/price，不发交易请求。
- Bridge API: `https://bridge.polymarket.com`
  - 充值/提现代理服务；竞彩足球 EV Skill 不使用。

## 公开读取流程

1. 用 Gamma 按 slug、sports/world-cup 页面或 search 找到事件。
2. 从事件的 `markets` 中读取：
   - `outcomes`
   - `outcomePrices`
   - `clobTokenIds`
   - `lastTradePrice`
   - `bestBid`
   - `bestAsk`
   - `volume`
   - `liquidity`
3. 如果只需要三项胜平负概率，优先用同一市场内的 `outcomePrices`。
4. 如果需要盘口更细的成交/盘口质量，再用 `clobTokenIds` 查 CLOB public endpoint。
5. 如果需要观察平台高手/机器人账户，用 Data API 读取公开 positions，并先用 `polymarket_accounts.md` 的过滤规则剔除安全单、对冲和做市噪音。
6. 对同一市场三项归一化：

```text
p_poly_norm_i = raw_price_i / sum(raw_price_all_outcomes_in_same_market)
```

6. 如果某一比赛只抓到一个 outcome 或不同市场的 outcome，不做归一化；标记为 `derived/partial`，进入人工复核。

## 常用只读检查命令

```bash
curl -sS 'https://gamma-api.polymarket.com/events?slug=<event-slug>'
curl -sS 'https://gamma-api.polymarket.com/events?limit=20&active=true'
curl -sS 'https://clob.polymarket.com/time'
curl -sS 'https://polymarket.com/api/geoblock'
```

注意：带 `?` 的 URL 在 zsh 中必须加引号，避免被当作 glob。

## Rate limit 策略

官方限制很宽，但本 Skill 按保守读取执行：

- Gamma `/events`: 官方上限为 500 req / 10s；本地脚本按不超过 1 req/s。
- Gamma `/markets`: 官方上限为 300 req / 10s；本地脚本按不超过 1 req/s。
- CLOB `/price`、`/book`、`/midpoint`: 官方上限高于 Gamma，但仍按缓存优先，不做紧循环。
- 每场比赛缓存一次 Gamma 事件结果；同一日同一 slug 不重复抓取，除非用户要求“刷新最新”。
- 如果出现 Cloudflare throttle、空响应、429、5xx，降低频率并保留上一次有效快照，不用失败响应覆盖概率。

## Authentication 边界

- Gamma API、Data API、CLOB 读取端点不需要认证。
- CLOB 交易端点需要 L2 `POLY_*` headers：
  - `POLY_ADDRESS`
  - `POLY_SIGNATURE`
  - `POLY_TIMESTAMP`
  - `POLY_API_KEY`
  - `POLY_PASSPHRASE`
- L1 用钱包私钥签 EIP-712 消息来创建/派生 API credentials；L2 用 API credentials 做 HMAC 请求签名。
- 即使有 L2 headers，创建订单仍需要用户本地签名订单 payload。
- 本 Skill 不生成、存储或要求这些凭据。若用户只是分析体彩，不进入认证路径。

## SDK 选择

- 官方 SDK:
  - TypeScript: `@polymarket/clob-client-v2`
  - Python: `py-clob-client-v2`
  - Rust: `polymarket_client_sdk_v2`
- 默认不把 SDK 加为本地依赖；读取市场概率时优先使用 Python 标准库或 `curl`。
- 只有在用户明确要做 Polymarket 交易自动化、且通过地理限制与合规检查后，才考虑 SDK 和认证流程。

## Geoblock 规则

- 下单前必须请求 `https://polymarket.com/api/geoblock`。
- 如果返回 `blocked=true`，或国家/地区属于 blocked/close-only，不允许生成 Polymarket 开仓/下单指令。
- 官方文档列出 `TW` 为 close-only；这意味着不能默认开新仓。即使公开市场数据可读，也只能把 Polymarket 当概率源。
- `geoblock` endpoint 位于 `polymarket.com`，不是 `gamma-api`、`data-api` 或 `clob` 域。

## 转译到中国体彩

- Polymarket 只提供市场概率，不解决体彩玩法可售性。
- 输出体彩方案前必须重新检查：
  - Sporttery SP 是否仍存在；
  - 对应玩法/盘口是否显示蓝色 `单`；
  - 只能过关的项目是否允许当前 2x1/3x1/混合过关；
  - 同场不同玩法不能在串关里当独立腿重复绑定同一赛果。
- 如果 Polymarket 强烈支持某一方向，但体彩 SP 低于 breakeven，标记为“概率高但负 EV”。
- 如果 Polymarket 看好平局/冷门，先找体彩里更合适的翻译：平、让平、让负、总进球、比分簇；没有可售或没有赔率优势就不强行买。
