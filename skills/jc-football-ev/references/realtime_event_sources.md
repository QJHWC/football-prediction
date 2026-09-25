# 赛中实时事件数据源（in-play）

> **主文档已迁移至 [`live_score_sources.md`](live_score_sources.md)**（东京实测延迟、主备切换、轮询建议、冒烟结果）。
> 适配器：`scripts/fetch_live_score.py`（ESPN 主源 + FotMob `/api/data/matches` 备源）。
> 配套：`live_trading_workflow.md`、`templates/live_trade_policy.yaml`

## 快速索引

| 用途 | 源 | 脚本 |
|---|---|---|
| 比分 / 分钟 / 进球射手 | ESPN scoreboard（P0） | `fetch_live_score.py --match "France Sweden"` |
| 备源兜底 | FotMob `/api/data/matches` | `--source fotmob` 或主源失败自动切换 |
| 角球 / 射门 / 控球（非轮询主路径） | ESPN `summary?event=` | 待 `fetch_match_stats.py` 按需拉 |
| 实时 xG | Sofascore | 标准库不可达（403），见 `live_score_sources.md` |

**秒级抢跑**仍靠盘口 + 巨鲸；数据 API 回答「发生了什么」（典型 5–40s）。

## CLI（与适配器一致）

```bash
cd skills/jc-football-ev/scripts
python3 fetch_live_score.py --list
python3 fetch_live_score.py --match "France Sweden" --watch
python3 fetch_live_score.py --id 760490
```

## ESPN summary（深度 stats，60s 按需）

```bash
curl -s 'https://site.api.espn.com/apis/site/v2/sports/soccer/fifa.world/summary?event=EVENT_ID'
```

`keyEvents` → 红牌/进球分钟；`boxscore` → `wonCorners` / `penaltyKickGoals` / `possessionPct`。
