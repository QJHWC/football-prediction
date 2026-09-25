# 本地体彩可信计算与历史验证

版本：2026-09-09；当前入口 `sporttery-trust-review/v2-shadow`。

## 当前行为

只审核原票，不选号改票、下注、加注或追损。固定顺序：购买建议（允许0）→全部原票→相对前二及不足→待确认。
当前新概率尚无严格真实样本外验证，购买权限锁定；工程测试、正EV、正ROI都不能自动解锁。
`build_review/build_mentor` 的 v1 数值函数保留用于旧冻结回放，不能被助手直接调用来绕过 v2 门控。

|层|文件|职责|
|---|---|---|
|入口|`sporttery_local.py`、`sporttery_mentor.py`|读取原票与官方快照；旧估算另存；调用可信审核|
|门控|`sporttery_trust.py`|数据/语义/模型/价值分层，生成报告与不可覆盖运行目录|
|资金|`sporttery_payoffs.py`|Decimal逐注计算、整数分、奖限、适用退款；不判断购买|
|概率|`sporttery_probability.py`|市场拟合影子分布、全玩法一致性、尾界、完整情景；不自动拟合球队|
|共同风险|`sporttery_portfolio.py`|同一真实比赛在所有原票只产生一个赛果；精确枚举，不分配资金|
|证据|`sporttery_evidence.py`|比赛/原方案/决策身份、来源DAG、显式UTC、素材哈希与历史分级|
|账本|`sporttery_ledger.py`|纯追加式模拟/真实事件、可追溯修订、并发头校验；无默认写入|
|复盘|`sporttery_settlement.py`|最终赛果与逐注情景；默认只预览，不写正式账本|
|验证|`sporttery_validation.py`|时间隔离、校准评分、相关块配对比较、排名稳定性、晋升门|
|球队候选|`sporttery_team_model.py`|独立攻防泊松、时间衰减、主场因素；无体彩SP；始终影子|
|研究CLI|`sporttery_research.py`|明确输入、明确研究输出目录；不联网、不发布模型、不写资金账本|
|离线检查|`run_sporttery_checks.py`|只发现体彩测试；审计守卫拒绝网络/子进程/临时目录外写入|

## 金额与概率不能混称

令 C 为整票成本，W 为中奖返奖，F 为退款，Q=W+F。默认税前、无费用。

- `hit_probability = P(W>0)`；`recovery_probability = P(W>=C)`；`profit_probability = P(W>C)`。
- `zero_prize_probability = P(W=0)`；资金回收 `P(Q>=C)`；零回款 `P(Q=0)`。
- `ev = E[Q]/C-1`；`prize_ev = E[W]/C-1`。退款不是命中。
- 赛前没有取消概率模型，整票EV标注以正常有效比赛为条件。不偷偷给取消概率赋零并宣称已估计。
- 单选 `1/SP` 是回本所需概率门槛，不是整票实际回本概率。
- 审核SP和出票SP分开；默认基础注情景不代表用户投注。真实票必须提供明确票号、出票时间、逐注本金/SP及相应收据。
- 规则未知、非线性费用或税务范围不完整时停止相应金额结论。完整规则、舍入及无效范围见 `sporttery_payout_rules.md`。

4元回归例：主胜2元/SP1.60/p0.50，平局2元/SP3/p0.30。回款分布为320分/50%、600分/30%、0分/20%；有返奖80%、回本30%、盈利30%、零返奖20%、EV=-15%。

## 概率来源与压力

市场直接去水、市场比分拟合、独立球队模型、最终影子分布分别记录，不叫“真实概率”。同组比例去水满足 `p_i*SP_i-1 = 1/sum(1/SP)-1`，不能自证选项优势。

同一份原始响应/相同报价转载、带父节点的派生值不会新增独立投票；未知上游按一个组处理，不宣称独立性。λ与BTTS从同一矩阵派生时只算同一链。

所有全场玩法由同一比分矩阵推导，混合先作用于完整矩阵，不再逐玩法覆盖SPF。尾部按明确上界扩展；要求遗漏质量<=1e-10且对应整票EV误差界<=1e-6，否则停止。7+与其他比分归集到正式选项。

压力情景是完整来源矩阵及λ±10%的政策敏感性，不是95%置信区间。每个情景重算整票，保存最差情景ID。来源/参数的可信统计范围要由后续验证决定，不凭当天输赢调整。

半全场采用给定全场进球后的二项拆分联合近似，不是半场/全场独立相乘；保持全场边际，但未验证适用性，不能购买。今后引入DC或其他结构时需重新核对联合模型。

半全场的市场参考不依赖上述自建近似。新增 `reference_calculations` 独立保存体彩自身/外部市场/自建影子三种计算，继续保持BQC购买锁。`sporttery_portfolio` 已支持完整九格、满足所有消费者返奖等价性的“选中+其他”、以及全场比分条件半场分配状态。具体接口、质量政策及当前自动采集限制见 [半全场参考接入](sporttery_htft_reference.md)。

精确状态上限100000；单票完整压力组合上限1000。超限停止，不静默随机抽样或丢失情景。

## 时间、身份与冻结

- 存储UTC；展示北京时间；销售日与实际开球日分别保留。官方永久比赛ID不可用单独“周二008”代替。
- 同方案换图片不改原方案身份；同标题换方案生成新内容ID。新赔率、新代码或新证据生成新决策，不覆盖旧目录。
- 观察节点记录 provider/market_id/upstream_id/parents、data_at/published_at/first_seen_at/fetched_at/known_at、原文SHA256。
- `observed_at` 是旧采集声明，不能改名冒充首次获取。HTTP Date不是报价发布时间。后补历史只可有限研究。
- 当前抓取器可记录实际响应文本/字节哈希和请求、获取时刻；旧快照没有的字段保持缺失。
- 当前采集收据中的 `known_at/first_seen_at/fetched_at` 对应本次真实获取时间；不能用外部传入的旧时钟覆盖。顶层与收据同名时间冲突时停止，不任意选一个。
- `--poster ticket_id=/absolute/path`、`--source-artifact /absolute/path` 为显式读取许可；不追踪JSON中任意路径、不读相邻目录或凭证。
- 若已有采集时间凭据，另传 `--artifact-receipts <凭据.json>`：`artifacts` 数组每行包含 `path/sha256/source/first_seen_at/known_at`。仅为已经显式指定的素材补充有来源的时间；复制进新目录时原样保留，不用mtime或当前时间伪造历史。
- 新目录保存原文/图片副本、当前代码副本及 `manifest.json`，绑定输入、预测、版本、环境。哈希证明完整性，不是可信时间戳服务或真实性认证。
- 清点与复盘共用最终 `manifest.json`；同时存在冲突旧清单则拒绝。`history` 也参与绑定，缺失非空历史不能退成null。清点会重验本地素材，不只相信摘要文字。
- 每一串关决策早于最早一腿开赛，特征/拟合资料不晚于决策。时间矛盾使整个证据链停止；不能只删除不利的未来节点然后继续声称严格PIT。

历史分级：`strict_pit`（所需信息均有可核对记录）、`limited_reconstruction`（有限研究）、`poster_only`（仅展示历史）。登记全部收到的原票，包括未推荐、未确认、不可计算项；不因缺概率就丢行。

## 结构化停止原因

`data_status`、`model_status`、`value_status`与最终权限分开。常见原因：

`ODDS_STALE`、`SALE_STATE_STALE`、`MATCH_AMBIGUOUS`、`ORIENTATION_UNCONFIRMED`、`SELECTION_SEMANTICS_PENDING`、`STAKE_OR_PASS_MISSING`、`EVIDENCE_INSUFFICIENT`、`MODEL_UNSUPPORTED`、`MODEL_SHADOW_ONLY`、`BQC_UNVALIDATED`、`PROBABILITY_INCOHERENT`、`RULE_SCOPE_UNVERIFIED`、`EV_NOT_POSITIVE`、`STRESS_NOT_PASSED`、`CALCULATION_FAILED`。

金额内核错误另保存其具体 `code` 与原文。计算失败清空金额/EV，不保留早先候选；文案改字不影响资格。数据完整不是可买，相对前二不是可买。

## 离线用法

以下从项目根目录执行；路径由助手根据实际素材填写，不要求用户编写JSON。

```bash
python3 -B skills/jc-football-ev/scripts/sporttery_mentor.py \
  --plan <原票> --snapshot <官方快照> --evidence <证据> \
  --annotations <语义确认> --history <海报历史> --out-dir <新报告目录>

python3 -B skills/jc-football-ev/scripts/sporttery_research.py inventory \
  --run-dir <旧冻结目录> --out-dir reports/engineering

python3 -B skills/jc-football-ev/scripts/sporttery_research.py verify-freeze \
  --run-dir <含manifest的新冻结目录> --out-dir reports/engineering

python3 -B skills/jc-football-ev/scripts/sporttery_settlement.py \
  --run-dir <冻结目录> --results <带来源最终赛果> --out-dir <新预览目录>

python3 -B skills/jc-football-ev/scripts/run_sporttery_checks.py \
  --result reports/engineering/<未存在的检查结果>.json
```

`sporttery_research.py` 还支持 `score / split / compare / promotion / stability / fit-team / predict-team / ledger-check`，均采用 `--input <明确输入> --out-dir <研究目录>`。失败输出blocked，不补默认概率。具体输入见对应模块docstring及合成测试构造器。

## 账本修订与对账

默认赛后CLI只存预览。旧 `settlement_ledger.json` 与历史运行目录禁止作为写入目标。旧 `--ledger` 仅供显式非正式 v1 情景实验；不可承接v2或实际现金记录。

新 `sporttery_ledger.py` 的 `make_event/rebuild_ledger/append_event/summarize_ledger` 为纯函数。持久化需显式新路径、allowlist、`expected_head`并发校验。`simulation` 与 `actual`严格分开；同一方案买两张实票不能去重为一笔；同一实票重复导入不增加收益。

`cash_preview.json` 可附 `simulation_events`，只是未提交的情景事件草稿；CLI不会自动写入。v2复盘先用最终manifest核对review、mentor及全部素材，篡改赔率、预测或推荐会停止。研究CLI冻结实际首次读入并用于计算的对象，避免文件随后变化污染重放依据。

v2草稿的 `plan_id` 直接使用已验证清单里的原票身份，`decision_id` 使用最终清单摘要；不能从展开后的组件另算一个不相容身份。只绑定输入、没有绑定预测输出的初步清单不能用于结算。

修订必须引用 `supersedes`、记录原因和证据，汇总只采当前有效版本；历史事件不删不改。真实正返奖需实收票据，不能用模型计算额填入。代码回退不是账本回滚；停写、切换只读视图或追加补偿事件。

## 历史验证与晋升

过去训练→之后校准/选门槛→再之后测试；同一真实比赛的所有海报和玩法不能跨分割。拟合、压力、融合、门槛都需截止时间和预注册证据。测试用于调参后标污染，不能继续叫独立测试。

至少输出：Brier、log loss、可靠性分箱/样本数；总成本加权ROI、回本/零回款预测误差、时间回撤、收益集中；分开比赛/海报/基础注/销售日。真实与模拟不混合。同口径配对比较，缺任何一边覆盖不得忽略后作比较。

不确定性使用训练区间决定的时间块，跨日同场关联块合并；记录随机种子、次数、协议及原样本摘要。只有一个销售日时不给可靠区间，退化重采样也不晋升。达到某个票数不是有效性的证明。

球队候选使用明确攻防强度、时间权重、主场/中立场和可识别性检查；拒绝待审核体彩SP与未来字段。冷启动、数据不足、秩不足、未收敛返回不支持；不生成高精度假数。文本只能提取事实，不能凭语言描述加概率。

`promotion_gate` 即使资料齐全也只返回人工发布资格，`automatic_activation=False`；需同口径独立测试概率评分、校准、规则、范围及稳定性复核，不能以正ROI或工程测试数解锁。目前没有真实逐票对账及足够严格PIT样本，所有模型保留影子。

## 发布与回退

只增加当前本地入口与纯计算模块，不移动旧交易模块、不安装依赖、不启动服务。旧函数的数值回放测试保持；当前CLI输出v2并另存legacy证据。回退可以禁用v2展示或影子候选，但不得恢复已知不可靠的购买路径，也不得删除新账本事件。
