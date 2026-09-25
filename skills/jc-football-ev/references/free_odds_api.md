# 免费外部赔率API（2026-09-09核实）

## 可用性与限制

- [API-Football官方定价](https://www.api-football.com/pricing/)列明免费100次/日，包含赛前赔率，免费赛季受限，无需信用卡。需要用户自行注册免费账号。
- [官方入门](https://www.api-football.com/news/post/how-to-get-started-with-api-football-the-complete-beginners-guide)规定使用 `x-apisports-key`，赔率由 `/odds` 提供，玩法目录由 `/odds/bets` 提供。不能将其他名字相似的APIFootball供应商混用。
- 免费计划存在不等于2026赛季可访问，也不等于目标比赛有半全场。先查目录、比赛和赔率，再确认完整九项。本轮无用户新密钥，未发起认证调用，实际覆盖未验证。
- [Odds-API.io](https://odds-api.io/)主页目前明确暂停发放新免费密钥；其文档仍有免费宣传，不据旧宣传承诺可注册。
- [The Odds API市场清单](https://the-odds-api.com/sports-odds-data/betting-markets.html)未列半全场联合市场；半场胜平负不能代替它。不为解决BQC而直接接入半场边际。

## 已实现入口

`scripts/sporttery_free_odds.py` 是隔离GET适配器，无SDK安装、自动重试、轮询或付费升级。每次最多1次请求；分页不自动消耗额度，导入遇多页明确阻断，不静默漏数据。可继续手动抓页留证，合并多页导入尚未实现。

2026-09-10用户授权一次保存后自动查询。`save-key` 无回显读取新数据密钥，保存于项目外 `~/.config/sporttery-reference/api-football.key`，目录0700、文件0600。这是本地明文文件，不是加密钥匙串；不要同步或提交它。脚本拒绝符号链接、宽松权限及覆盖既有密钥。`fetch` 默认自动读此唯一文件，不读环境密钥、`.env`、交易配置或系统钥匙串，不存请求头、不接收命令行明文密钥。`--prompt-key` 仍可单次覆盖且不保存。无已保存Key也未指定交互时，返回 `FREE_API_KEY_REQUIRED`，不发网络。助手只运行脚本，不读取密钥正文。

一次保存：

```bash
python3 -B '/Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_free_odds.py' save-key
```

之后日常fetch命令去掉 `--prompt-key` 即自动读取，不需要再次输入。保存不等于定时运行；不创建轮询或后台服务。更换/删除密钥需用户明确要求，不能静默覆盖。

用户在本地终端运行（无需向助手透露Key）：

```bash
python3 -B '/Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_free_odds.py' fetch --kind bets --prompt-key --out-dir '/Users/qjhwc/Documents/世界杯/reports/engineering/free_odds_captures'
```

同一命令 `--kind fixtures --date YYYY-MM-DD` 按UTC日期发现比赛，或 `--kind fixtures --fixture PROVIDER_ID` 核实单场；`--kind odds --fixture PROVIDER_ID` 获取赛前报价。PROVIDER_ID不是体彩场次编号；助手核实双方、赛事、开球时点、规则并准备映射，不能猜队名别名。

外部查询可加 `--proxy http://127.0.0.1:实际HTTP端口`，只允许显式本机代理且无代理凭据；不要猜Clash端口或改全局设置。默认直接连接。这个开关只影响新外部适配器，不能用于体彩，不修饰403为采集成功。旧Betfred/Polymarket适配器的网络方式未在本次改变。

## 导入与收益计算

保存目录中 `result.json` 是响应收据。助手准备映射，执行：

```text
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_free_odds.py import --catalog <玩法收据> --fixtures <比赛收据> --odds <赔率收据> --mapping <助手核验映射> --snapshot <官方冻结快照> --match-id <体彩销售日内编号> --out-dir <新工程目录>
```

映射必需 `fixture_id, official_match_id, home, away, event_home, event_away, kickoff, competition, provider_competition, rules_source_url, identity_evidence, identity_verified=true, rules_confirmed=true`。

目录中严格识别 `HT/FT Double` 等精确联合市场名称，不硬编码玩法ID。值接受 `Home/Draw/Away` 或 `1/X/2` 两段联合标签；未知命名拒绝并留原文。每庄家必须九项完整；不对两项归一化。书商各自并列，供应商不算额外独立来源，跨供应商转载关系未验证时保持 `upstream_verified=false`。

导入返回现有 `evidence` 文档；通过 `sporttery_htft_io.py replay --external-evidence <导入result.json> --source-artifact <导入result.json> --source-artifact <各原始收据> ...` 接现有概率及整票现金引擎。新行情不能回填旧决策时点。必须保留所有收据，不能只留派生九项。

API `update` 暂存 `provider_update_at/data_at`，不冒称每家书商实际更新时间，`quote_updated_at=null` 保留限制。完整原始响应有哈希和首次采集时间；元数据/规则/销售状态仍走现有时点检查。

购买资格始终关闭，压力无依据为空。代码接入、合成测试、真实免费权限验证、真实同场九项取回分别验收。

## 回退

停止调用此独立入口即可停用，不删除新收据，不回滚或改写账本。原本体彩、Betfred及Polymarket采集调用不受影响。
