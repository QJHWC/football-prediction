# 实时比分 / 进球事件源实测延迟（赛中引擎）

> 决策 + 实测文档。配套适配器：`scripts/fetch_live_score.py`（纯标准库，复用 `binance_common.get_json`）。
> 与 `external_analytics_sources.md` 的关系：那份评的是**赛前模型/分析源**（ESPN 仅列为 P2 兜底赛程）；
> 本文件补的是**赛中 in-play 进球延迟**这一全新维度——目标是秒级~十几秒级拿到进球，武装赛中"进球事件"策略。
>
> 实测时间：2026-06-30 13:0x UTC（东京 22:0x）。实测机：`<YOUR_SERVER>`（已脱敏，Ubuntu，Python 3.12.3，curl 8.5.0）。
> 第一原则：**数据源 = 最快 + 可直连 + 反爬低 + 零认证 + 纯标准库可解析**。

---

## TL;DR

- **最快最稳 P0 主源 = ESPN 隐藏 API**（`site.api.espn.com/.../soccer/fifa.world/scoreboard`）：
  东京服务器 **warm RTT 0.04–0.16s**，HTTP 200，**无认证、无反爬**，且**唯一直接带进球事件明细**
  （射手 + 分钟 + 类型「Goal / Goal - Header / Penalty」+ 乌龙/点球标志）。
- **备源 = FotMob 新端点**（`www.fotmob.com/api/data/matches?date=YYYYMMDD`）：
  **warm RTT 0.03–0.49s**，HTTP 200，**无需 x-mas 头**，与 ESPN 不同公司，作真正独立兜底；
  含比分 + 实时分钟 + 点球大战比分，但 board 不带射手（进球靠"比分变化"判定）。
- **拒绝 = Sofascore**（`api.sofascore.com`）：东京服务器**恒 403**（Akamai TLS 指纹反爬），
  带浏览器 UA / Referer / Origin 全套头仍 403，**标准库 urllib 无法绕过**（需 `curl_cffi`/`curl-impersonate`，违反"纯标准库"约束），故不纳入。
- **进球→可取到延迟**（实测口径，见 §3）：网络传输 < 1s（东京直连）；服务端刷新节奏 ESPN/FotMob 约 5–30s；
  叠加 12s 轮询，**典型从进球到适配器告警 ≈ 5–40s**。FotMob 已实测"分钟数随真实时钟推进"证明数据是真·实时（§3.2）。
- **轮询频率建议**：默认 **12s**（10–15s 区间）。ESPN 走 CDN 有缓存、FotMob 也快，10s 完全扛得住；赛末/淘汰赛关键 15–20min 可临时收紧到 8–10s。

---

## 1. 实测矩阵（东京服务器，curl 计时）

| 源 | 端点 | HTTP | warm RTT（3 次） | 体积 | 认证 | 反爬 | 进球事件明细 | 结论 |
|---|---|---|---|---|---|---|---|---|
| **ESPN** | `/apis/site/v2/sports/soccer/fifa.world/scoreboard` | 200 | **0.164 / 0.115 / 0.041s** | 40KB | 无 | 无 | ✅ 射手+分钟+类型 | **P0 主源** |
| ESPN summary | `/.../fifa.world/summary?event=<id>` | 200 | 0.256s | 424KB | 无 | 无 | ✅ 更细（解说流） | 单场富事件兜底 |
| **FotMob** | `/api/data/matches?date=YYYYMMDD` | 200 | **0.489 / 0.077 / 0.034s** | 13KB | 无 | 无（此端点） | ❌ 仅比分+分钟+点球 | **备源** |
| FotMob 旧 | `/api/matches?date=...` | **404** | — | （返回 SPA HTML） | — | — | — | 已失效（改版） |
| **Sofascore** | `/api/v1/sport/football/events/live` | **403** | 0.026–0.135s（全 403） | 48B | 无 | **Akamai TLS 指纹** | n/a | **拒绝**（标准库不可达） |

> 注：ESPN 第 3 次 0.041s 是命中 CDN 缓存的常态；冷启动（首个 TLS 握手）约 0.16–0.26s。
> Sofascore 的 403 很快返回——不是网络问题，是 WAF 在 TLS 握手层就按指纹拒绝了非真实浏览器客户端。

---

## 2. 各源字段与解析

### 2.1 ESPN（主源）

**入口**：`https://site.api.espn.com/apis/site/v2/sports/soccer/<league>/scoreboard[?dates=YYYYMMDD]`
- `<league>`：世界杯 = `fifa.world`；其它联赛 slug 如 `nor.1`/`swe.1`/`bra.1`/`usa.1`（适配器 `--league` 可换，便于赛中测试或扩展）。
- 不传 `dates` = 当天；传 `?dates=20260629` 可拉历史/指定日。

**关键字段路径**：
```
events[].id                                   # match id
events[].date                                 # 开球 ISO
events[].shortName                            # "NOR @ CIV"
events[].status.type.state                    # pre / in / post  → 归一 scheduled/live/finished
events[].status.type.shortDetail              # "Scheduled" / "HT" / "67'" / "FT" / "FT-Pens"
events[].status.displayClock                  # 实时分钟 "67'"（live 时有效）
events[].competitions[0].competitors[]        # homeAway / score / team.displayName / team.abbreviation
events[].competitions[0].competitors[].shootoutScore   # 点球大战比分（如有）
events[].competitions[0].details[]            # 事件流（进球/黄红牌）
  detail.scoringPlay (bool)                   # True = 进球
  detail.type.text                            # "Goal" / "Goal - Header" / "Penalty - Scored"
  detail.clock.displayValue                   # "29'" / "90'+5'"
  detail.team.id                              # → competitors 里映射缩写
  detail.athletesInvolved[0].displayName      # 射手
  detail.penaltyKick / ownGoal / shootout     # 标志
```

**实测样本**（已完赛事 `760487`，`?dates=20260629`）：Brazil 2-1 Japan，FT；
`details` 里抽出 3 个进球：`29' Kaishu Sano (Goal)` / `56' Casemiro (Goal - Header)` / `90'+5' Gabriel Martinelli (Goal)`。
→ 适配器把最后一个进球填入 `last_event`，单次模式即可拿到射手，无需历史比对。

**刷新节奏**：ESPN scoreboard 走 CDN，比分通常在真实进球后**数十秒内**更新；`details` 射手偶尔比比分略晚（要等确认）。
赛中以"比分变化"为主判据（最快），射手作 `last_event` 富化。

### 2.2 FotMob（备源）

**入口**：`https://www.fotmob.com/api/data/matches?date=YYYYMMDD`（**注意是 `/api/data/matches`，旧 `/api/matches` 已 404**）。

**关键字段路径**：
```
leagues[].name == "World Cup"                 # 适配器默认只取世界杯（--league 非 fifa.world 时取全部）
leagues[].matches[].id
leagues[].matches[].home/away.{name,longName,score,penScore}
leagues[].matches[].status.started/finished/cancelled   # → 归一状态
leagues[].matches[].status.scoreStr                      # "1 - 1"
leagues[].matches[].status.liveTime.short                # 实时分钟 "67'"（含 RTL/花体撇号，适配器已清洗）
leagues[].matches[].status.reason.short                  # "Pen" / "FT" / "AET"
leagues[].matches[].status.utcTime                       # 开球 UTC
```

**实测样本**（`date=20260630`）：Netherlands 1-1 Morocco，`reason.short=Pen`，点球 **2-3**（适配器输出 `home_pen/away_pen`）。
board 不含射手，故 `last_event=None`；赛中进球靠适配器的"比分变化"判定（合成事件，标 `team/minute/new_score`，无射手）。
如需射手可再调 FotMob `matchDetails`（本适配器未接，避免增重；射手用 ESPN 即可）。

### 2.3 Sofascore（拒绝，诚实标注）

- `api.sofascore.com/api/v1/sport/football/events/live` 在东京服务器**恒 403**。
- 已试：裸 curl、Chrome UA、UA + `Accept: application/json` + `Referer/Origin: sofascore.com` —— **全部 403**。
- 根因：Akamai WAF 按 **TLS 指纹（JA3）** 拒绝非真实浏览器；`urllib`/`requests` 改 header 无效，需 `curl_cffi` / `curl-impersonate` 模拟浏览器 TLS。
- 与"纯标准库"硬约束冲突，且 `external_analytics_sources.md` 已记录其国内域名被墙——**赛中实时源明确不选**。
  （它确实是业界更新最快的源之一 ~5–10s，但拿不到就是拿不到，不夸大。）

---

## 3. 进球延迟实证

### 3.1 网络传输延迟（已实测）
东京服务器到两源 warm RTT 均 **< 0.5s**（ESPN 常态 0.04–0.16s，FotMob 0.03–0.49s）。传输不是瓶颈。

### 3.2 数据新鲜度（已实测 = 真·实时）
对 FotMob 同一批 live 比赛**间隔 20s 连采 3 次**，分钟数随真实时钟推进：
```
poll1 13:08:17Z  Namungo 0-1  8'      | 多场 6'/7'
poll2 13:08:37Z  Namungo 0-1  8'      | 多场 7'/8'
poll3 13:08:57Z  Namungo 0-1  9'      | 多场 8'/9'
```
→ 证明 board 是**实时滚动**的（分钟与墙钟同步），不是缓存快照。适配器 `--watch` 实跑 4 轮（10s 间隔）追踪 Simba SC 0-0 / 17'→18'，无误报进球。

### 3.3 进球→可取到（口径与估计）
本次测试窗口内**未恰好撞上一粒新进球**（世界杯当天 3 场尚未开赛，借坦桑超 live 验证机制），故无法给出"硬实测"的单值。诚实拆解：
- **传输**：< 1s（§3.1 实测）。
- **服务端刷新**：ESPN/FotMob 经验节奏 **~5–30s**（行业常识 + §3.2 实时性佐证；非本次单粒进球计时）。
- **轮询采样**：默认 12s，期望多等 0–12s。
- **合计典型**：**进球后 ≈ 5–40s** 适配器告警；收紧到 8s 轮询可压到 ≈ 5–35s。
> 对照（不可用）：Sofascore/FotMob app 推送级 ~5–10s 最快，但 Sofascore 标准库拿不到。ESPN/FotMob HTTP 轮询对赛中"进球事件武装"已足够（秒级~十几秒级达标）。

### 3.4 轮询频率建议
- **默认 12s**（10–15s）。常规赛中段足够。
- **淘汰赛 60–75min 关键窗 / 补时**：临时 **8–10s**（ESPN CDN + FotMob 都扛得住，无封禁风险）。
- 不建议 < 5s：收益边际递减，且对 ESPN CDN 缓存粒度无意义。

---

## 4. 反爬 / 稳定性注意

| 源 | 反爬 | 注意 |
|---|---|---|
| ESPN | 无（公开 GET） | 偶发抖动/瞬时 5xx；适配器有 `get_json` 重试 + 切 FotMob 兜底。soccer 域的**球员深度 stats 半残**（见 `external_analytics_sources.md` §1 #16），但**比分/分钟/进球事件是全的**，本用途无碍。 |
| FotMob | 此端点无（`/api/data/matches` 直出 JSON） | FotMob **其它**端点（如部分 `matchDetails`）2024+ 加了 `x-mas` 头；本适配器只用免头的 `/api/data/matches`。端点曾改版（旧 `/api/matches` 已 404），需留意未来再变。 |
| Sofascore | **强（Akamai TLS 指纹）** | 标准库不可达，已拒绝。若未来非要用，须 `curl_cffi` + 代理，且违反纯标准库约束。 |

**通用**：两源都无 key，无单 IP 限频公开值；12s 轮询 + 单场盯盘，请求量极低，无封禁风险。东京服务器直连，**不需要也不要走代理**（与体彩"强制不走代理"一致；本源本就直连快）。

---

## 5. 适配器 `scripts/fetch_live_score.py`

纯标准库；复用 `binance_common.get_json`（导入失败回退内置等价实现）。主源 ESPN、备源 FotMob，**异常/空结果自动切源**。

**统一输出 schema**：
```
{ home, away, home_score, away_score, minute, status, last_event,
  source, match_id, status_detail, home_pen, away_pen, kickoff, fetched_at }
```
- `status` 归一：`scheduled / live / halftime / finished / cancelled`
- `last_event`（进球）：`{type, minute, team, player, penalty, own_goal, shootout, new_score}`（ESPN 带射手；FotMob 比分变化合成、无射手）
- "刚刚进球"判据：**两轮比分总和增加**（`detect_goal`）；点球大战只变 `penScore`、总分不变 → **不误报**（已单测）。

**常用命令**：
```bash
# 单次：查今天某场（队名匹配，主备自动切）
python3 skills/jc-football-ev/scripts/fetch_live_score.py --match "France Sweden"
python3 skills/jc-football-ev/scripts/fetch_live_score.py --id 760490 --compact
python3 skills/jc-football-ev/scripts/fetch_live_score.py --list           # 列今天世界杯全部

# 轮询：盯一场，比分变化即 ⚽ 告警（默认 12s）
python3 skills/jc-football-ev/scripts/fetch_live_score.py -m "France Sweden" --watch --interval 10 --until-final

# 指定源/联赛/日期
python3 skills/jc-football-ev/scripts/fetch_live_score.py --source fotmob -m "Netherlands Morocco"
python3 skills/jc-football-ev/scripts/fetch_live_score.py --date 20260629 -m "Japan Brazil"   # 历史回看
```

**冒烟测试记录（2026-06-30，东京服务器 + 本地）**：
- `py_compile` 通过（本地 + 服务器）。
- ESPN 主源：`--list` 出今天 3 场世界杯；历史 `Japan Brazil` 正确解析 2-1 + 射手 `Gabriel Martinelli 90'+5'`。
- FotMob 备源：`Netherlands Morocco` 1-1 + 点球 2-3 正确。
- 故障切换：ESPN 坏 slug → 自动切 FotMob 成功。
- `detect_goal` 单测：首轮不误报 / 主客队归属 / ESPN 射手 / 无变化 None / 点球大战不误报，全过。
- 实时 `--watch`：4 轮追踪 live 比赛、分钟推进、无误报。

> 适配器副本已 scp 到服务器 `/home/adminq/jc-football-ev/scripts/fetch_live_score.py`（仅供运行冒烟，**未接主流程、未建 systemd**）。

---

## 6. 不做 / 下一步

**本次不做**（按约束）：不改任何核心 `.py`；不接入主流程/`compute_probabilities`/`lean_score`；不建 systemd timer；不碰币安写接口。

**回测 GO 后建议**（留给下一阶段）：
1. 把 `fetch_live_score.py --watch` 的"进球事件"接到赛中引擎触发器（进球 → 重新评估 `live_trade_policy.yaml` 的阶段化盘口）。
2. 进球后用 ESPN `summary?event=<id>` 拉更细解说流（VAR/改判/伤停补时）。
3. 队名映射并入 `binance_common.TEAM_CN`（中文化推送）。
4. 若要射手级别的 FotMob 兜底，再接 `matchDetails`（带 x-mas 头方案）。
