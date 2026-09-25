# 半全场：可计算不等于可购买

## 使用范围与状态

现有审核CLI自动为含BQC的原票附加 `reference_calculations`，不替换旧概率。
工程版本为 `sporttery-htft/v1-reference`。旧全场、旧冻结重放和资金内核继续保留。

| probability_scope | 概率输入 | 购买资格 |
| --- | --- | --- |
| external_market_reference | 外部同场、正常90分钟半场/全场联合市场 | false |
| sporttery_self_reference | 同一官方快照完整九项SP比例去水 | false |
| team_model_shadow | 完整全场比分分布和有数据来源的条件半场分配产物 | false |

记录 `calculation_status`（completed/coverage_only/blocked）、`input_complete`、`evidence_status`、`price_basis`、`reason_codes`、`missing_inputs`、`purchase_eligible`。
`metrics` 是确认分配的票面情景，不代表已兑奖；`actual_metrics` 始终为空。
金额/分配未确认时，只保留事件覆盖率和有明确输入的 `scenario_metrics`，不能自动创建一张假定金额的票。

报告仍按购买建议、全部原票、相对前二、待确认事项顺序。六列表按外部参考、自身参考、自建影子分组。不同来源不自动融合，不挑最高EV。
研究排序只在同口径、同来源且有合格压力的集合中进行；不足两票不补齐。没有可比票保留原因，不删行。

## 数据契约

外部输入仍放 `evidence.matches[].references`，设置 `kind: htft_market`，不是旧模型的泊松参数。
除 `source/source_url/lineage/uses_sporttery:false`，还需明确：

- 官方 `official_match_id`、销售日内 `match_id`，主客顺序；`kickoff`、`competition`、`identity_verified` 和 `identity_evidence`。青年队、晋级等事件不能按简称合并。
- `market_id`、`market_type: half_time_full_time`、`settlement_scope: regulation_90`、`rules_confirmed` 和 `rules_source_url`。
- `observed_at/fetched_at/first_seen_at/known_at/quote_updated_at`、上游 `upstream_id/upstream_verified`、原文 `content_sha256`。未知字段为空，不能填当前时间伪造历史首次获取。
- 原始报价、价格类型、采集收据；汇总数字不等于HTTP原文。不同来源版本只是评估记录，不是另一笔购票。

九项顺序：胜胜、胜平、胜负、平胜、平平、平负、负胜、负平、负负。第一个字是半场，第二个是全场，均为主队视角。

| quote_type | quotes 值及限制 |
| --- | --- |
| decimal_nine / fractional_nine | 完整九项十进制/分数赔率。先转十进制，再比例去水；缺一项就停止此路径 |
| binary_bid_ask | 精确联合事件的bid/ask、bid_size/ask_size、fetched_at；active必须true，取双边中点，不用网页百分比或最后成交冒充 |
| exchange_back_lay | 每项back/lay、back_size/lay_size、fetched_at；倒数形成价格区间和中点，不称置信区间 |
| joint_probabilities | 明确有依据的联合概率，附probability_method；不是两组边际概率 |

同上游重复九项去重；同上游互斥的多个精确二元事件可合成“选中+其他”，不同报价时点/重复事件冲突拒绝。
不对部分庄家赔率归一化。完整二元九项质量不为1时不自动投影；选中事件概率和超过1也拒绝。
九格可导出全场胜平负，但不能导出精确比分、整数让球或总进球。OTHER内只要对任何参与票的返奖不再等价，停止那次共同风险计算，不清空单票结果。

## 时间、压力及金额

工程过滤政策随manifest冻结：庄家与官方快照最多30分钟；庄家/官方采集偏移最多10分钟；盘口收据最多60秒，盘口/官方及各事件盘口偏移最多60秒；双边正深度，价差最多5个百分点。
缺关键时点、原文或上游证明时可以保留诊断/有限重建，但不标当前合格。未来获取、开赛后数据或身份/口径冲突不进入原时点计算。

资金计算复用 `sporttery_payoffs.prepare_ticket/settle_prepared/distribution_metrics`。区分 `audit_official_sp` 与 `captured_ticket_sp`；后者为截图记录价格，不是已认证出票。外部报价仅产生概率，不替换体彩中奖SP、不把未发生的外部交易手续费扣到体彩回款。
中心和压力分别执行；压力只有有来源的完整合法替代分布才可计算。压力异常不清空中心；没有压力为null。每情景保存完整现金、回本、盈利和零返奖指标。
自建参数来自有时间证据的半场/全场历史记录，按进球份额估计；逐场留一只作为影响敏感性，不称置信区间。无数据不填常数；无半场敏感性时保留中心、压力缺项。比分尾部检验沿用实际尾质量及最大总回款计算的EV误差上界。

## 可执行入口

以下路径均为本项目脚本；尖括号是助手准备的文件，不要求用户编写JSON。

```bash
# 显式导入旧辅助证据，输出独立import目录，缺失时点不会被补造
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py import-legacy \
  --artifact <冻结辅助证据绝对路径> --snapshot <原snapshot.json> --out-dir <新的engineering目录>

# 新代码对旧输入的有限重建；不会获取后来赔率，也不写业务账本
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py replay \
  --run-dir <原冻结目录> --external-evidence <import目录/result.json> \
  --source-artifact <原辅助证据绝对路径> --out-dir <新的engineering目录>
# 朋友截图SP使用 --price-basis captured_ticket_sp；不需要外部输入时省略相关参数。

# 公开页面匿名GET，显式空代理；403/超时存收据，不绕过限制
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py capture \
  --url https://www.betfred.com/sports/football/event/36630854 --out-dir <新的engineering目录>
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py import-capture \
  --receipt <capture目录/result.json> --mapping <助手核验的比赛及规则映射.json> \
  --snapshot <官方snapshot.json> --match-id 周三014 --out-dir <新的engineering目录>

# 仅发现公开市场，不把半场赛果当成半全场；准确匹配后才抓YES盘口
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py discover \
  --query 'Estudiantes Corinthians half time full time' --out-dir <新的engineering目录>
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py capture-binary \
  --mapping <核验的精确联合事件映射.json> --snapshot <官方snapshot.json> \
  --match-id 周三014 --out-dir <新的engineering目录>

# 可选半场参数；records含比赛身份、kickoff/final_at/known_at、来源、half_time/score_90
python3 -B /Users/qjhwc/Documents/世界杯/skills/jc-football-ev/scripts/sporttery_htft_io.py fit-half \
  --input <历史records.json> --cutoff <带时区的训练截止时间> --competition <赛事名称> \
  --out-dir <新的engineering目录>
```

`capture-binary`映射还需 `verified_question` 与 `joint_outcome`；程序核对真实YES token和市场活动状态，保存metadata/book两份收据。复制导入的参数产物到 `evidence.htft_parameters[match_id]`，重放支持从 `--external-evidence` 显式携带；必须提供对应赛事和截止时点，不能用欧洲历史代替沙特赛事。
新计算默认开启，可通过 `evidence.htft_options.enabled:false` 或重放 `--disable-reference` 关闭；`shadow_enabled:false` 单独关闭自建路线。关闭不删除新证据/旧记录。

Betfred数字转录导入成功、当前HTTP成功、自动解析完整九项是三个不同验收层次。2026-09-09本机Betfred公开直连403、Polymarket公开发现超时，均未取得新的有效自动报价；不可宣称稳定实时采集完成。Binance/Predict.fun按实际上游去重；Predict.fun/Betfair认证API本轮不配置、不取旧凭证，公开页面/合法转录另标覆盖状态。

## 冻结与结算

重建报告保留原决策时点和实际重算时刻，附父目录/哈希及 `not_an_original_published_forecast:true`。新代码、输入、原文/素材收据进入新manifest；历史原图缺失不能补造。
半全场只有全场比分时返回 `HALF_TIME_RESULT_MISSING`，补齐半场后可重新预览；既有追加式结算修订接口保留原事件。普通最终赛果使用原共享资金内核，不因概率来源多了一份而多记收益。退款不记命中，未确认特殊规则不按正常比赛猜算。
工程测试不证明概率校准；外部参考路线可独立申请样本外晋升，不以自建模型存在为前提。
