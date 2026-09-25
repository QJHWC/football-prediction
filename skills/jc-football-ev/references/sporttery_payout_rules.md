# 体彩资金纯内核 T02：规则范围与调用契约

**版本：`sporttery-normal/v1`；核查日：2026-09-09。**

实现仅使用标准库，不读文件、环境变量或凭证，不联网，不出票，不写账本。
`ready` 只表示展开票面的资金计算通过，**不是销售资格通过，也不是购买建议**。
主线程负责比赛、玩法、官方可售、语义、概率及最终结果的证据核验。

## 1. 规则来源和确定的适用范围

本次使用 `curl --noproxy '*' --proxy ''` 只读直连公开说明。中文旧页面按
GB18030 解码；没有调用赔率或交易接口，也没有把新闻里的取消推断为官方无效。

| 来源 | 已采用的范围 | 保留的边界 |
|---|---|---|
| [官方奖金计算说明](https://www.sporttery.cn/help/273604.html?gid=2) | 每2元基础注先算固定SP连乘、按分位规则处理，再加总乘倍数；单注奖限按1场10万、2/3场20万、4/5场50万、6场以上100万元 | 本版本实现页面的字面舍入分支；没有真实兑奖样本证明所有小数边界与终端完全一致 |
| [单场胜平负规则](https://www.sporttery.cn/help/60333.html?gid=2) | 基础注2元；使用原投注时固定SP；无效认定由官方负责 | 页面里的旧倍数、金额限制不能覆盖后续公告；不自动使用旧浮动奖金制度 |
| [2019年倍数调整](https://www.sporttery.cn/help/474607.html?gid=82) | 多倍投票上限50倍；1倍为未追加倍数的基础投注 | 不自动将超50倍历史方案拆成多张实票 |
| [2020年金额调整](https://www.sporttery.cn/help/611854.html?1603450834) | 2020-11-01起单票金额不超过6000元 | 不据此声称已核验实名制、用户其他投注或门店销售情况 |
| [官方取消说明](https://m.sporttery.cn/bzzx/20210118/3002863.html?gid=7) | 官方无效单关退本金；串关删除无效腿，仍按原投注时其余腿SP计算；剩一腿也可计算 | 全部串关腿无效、无效腿引起约束奖限变化暂不支持 |

最高关数按[官方自由过关说明](https://www.sporttery.cn/help/249715.html?gid=2)：
SPF/RQSPF最多8关、ZJQ最多6关、BF/BQC最多4关；混合票使用其中最低限制。
`SYSTEM_SIZES`与项目已有离线系统过关表保持一致，并检查实际展开完整性；
它不代替当前官方 `allUpList` 和单关可售属性检查。

该版本的规则时间范围从2020-11-01开始；`issued_at`转北京时间后判定。
未知历史制度、税后、费用、折扣、返利、胆拖、未列入的串法与任意不同倍数配置均不支持。
未来规则变化须新增版本，不原地改旧规则含义。

### 第三位为5后还有非零数字，不能使用通常的银行家舍入

上述奖金说明分支只检查小数第三位与第二位奇偶，没有写“后续数字为零”这一条件。
本版本明确实施该**字面算法**：第三位0至4截去，6至9进一分；第三位5时第二位偶数截去、奇数进一分，后续位不参与比较。

| 原值（元） | 本版本（元） | `ROUND_HALF_EVEN`（元） |
|---|---:|---:|
| 8.425 | 8.42 | 8.42 |
| 8.4259 | **8.42** | **8.43** |
| 8.435001 | 8.44 | 8.44 |
| 8.105742 = 2 × 1.37 × 1.71 × 1.73 | **8.10** | **8.11** |

算法ID：`third_digit_5_cent_parity_truncate_suffix/v1`。这不是把规则默认为
`ROUND_HALF_EVEN`；也不宣称已经完成真实出票/兑奖对账。若后续官方解释不同，
新增规则版本和差异记录，不能改写旧冻结金额。

官方示例：四注分别为5.78、4.82、5.11、8.43元，再乘5倍，得到**120.70元**。
先把未舍入的总额相加再乘倍数会得到120.6725元，不能替代上述步骤。
奖限作用于每一份2元基础注，之后再乘倍数，不对整票最终返奖重复封顶。

## 2. 三个稳定API

```python
class RuleScopeError(ValueError):
    code: str
    message: str

prepare_ticket(ticket: dict, rule_profile="sporttery-normal/v1") -> dict
settle_prepared(prepared: dict, selection_states: list) -> dict
distribution_metrics(cost_cents: int, states: list[dict]) -> dict
```

另提供纯函数 `round_unit_prize_cents(amount_yuan) -> int`，只舍入不封顶。
调用方捕获 `RuleScopeError`，用 `.code` 作原因码；失败时不生成金额/EV的假零值。

### prepare_ticket

兼容现有审核结果中的 `selections.sp`、`components.selections`、
`multiplier`、`cost_yuan`、`pass_type`。不接受未经展开的 `legs` 代替基础注。

```python
ticket = {
    "pass_type": "Single", "multiplier": 1, "cost_yuan": 4,
    "selections": [
        {"match_id": "A", "play": "SPF", "outcome": "主胜", "handicap": 0, "sp": "1.60"},
        {"match_id": "A", "play": "SPF", "outcome": "平", "handicap": 0, "sp": "3.00"},
    ],
    "components": [{"selections": [0]}, {"selections": [1]}],
}
p = prepare_ticket(ticket)
# status='ready', pricing_mode='scenario', tax_basis='pre_tax', cost_cents=400
# components[i]: selection_indices, multiplier, cost_cents, unit_gross_cents,
#                raw_unit_gross_yuan, rounded_unit_gross_cents, unit_cap_cents,
#                cap_applied, sp_product_decimal
```

输入SP优先传原始十进制字符串；兼容现有float时使用 `Decimal(str(sp))`，
不能据此恢复float之前已经丢失的原始字符精度。
`sp_product`仅用于核对审核SP，允许1e-12相对浮点尾差；绝不用于替代逐腿连乘。
`gross_if_wins_yuan`等旧缓存估算不参与计算。

总额必须严格等于 `200分 × 基础注数 × 倍数`。不接受不足一分的金额、NaN、
Infinity、布尔金额、重复基础注、重复串关比赛、未展开复选、未使用选择、未知串法。
不能默认为倍数1；必须提供倍数，以及 `cost_yuan` 或整数 `cost_cents`，两者都有时必须一致。
如果组件提供了自己的倍数，必须与整票倍数相同；不自动拆票或创造配比。

`prepared`可JSON往返；调用者必须原样传递。完整性SHA256用于发现意外改变，
**不是签名、可信时间证明或数据真实性证明**。输入字典及后续状态不被函数修改。

### 实际出票模式

默认 `pricing_mode='scenario'`，始终使用 `sp`，即使行中存在 `issued_sp`。
显式 `pricing_mode='issued'` 时必须全部提供：

```python
ticket["actual_ticket_id"] = "实际票据ID"
ticket["issued_at"] = "2026-09-08T18:00:00+08:00"
ticket["pricing_mode"] = "issued"
ticket["selections"][0]["issued_sp"] = "该行实际出票SP"
# 每一个选择都需 issued_sp；audit sp 仍保留用于复核。
```

该模式只计算出票价对应金额，`actual_payment_verified=False` 始终保留；
“算出应返奖”不等于“核实实收”。不读取税务、购票账户和正式账本。

### settle_prepared

```python
r = settle_prepared(p, ["won", "lost"])
# prize_cents=320, refund_cents=0, return_cents=320, net_cents=-80
# components 是逐注计算收据，不只提供总金额。
```

同一个真实赛果产生所有选择状态。内核拒绝同一玩法池两项同时命中，
但跨玩法包含关系由统一比分分布/结果解析器负责，不能在调用端独立抽每个选项。

无效状态可写成带证据对象，也可先将证据放到
`ticket['official_voids'][match_id]`，然后传字符串 `'void'`：

```python
void_state = {
    "state": "void",
    "evidence": {
        "status": "official_void", "match_id": "A",
        "source_url": "https://www.sporttery.cn/具体官方公告",
        "observed_at": "2026-09-09T12:00:00+08:00",
        "content_sha256": "实际原文SHA256，64位小写十六进制",
    },
}
```

状态证明必须指向具体HTTPS官方页面、有时区时间及内容摘要，且场次一致。
支持 `sporttery.cn` / `lottery.gov.cn` 本域及子域；不是通过URL文字就证明真实，
调用方仍须保留并核对原文。本模块只检查证据契约，不会联网认证。
这里的 `official_void` 表示整场被官方认定无效，不能用于部分玩法失效。
同一场任一选项为void时，其余已选选项也必须为void。

- 单关官方无效：`W=0, F=该注本金`；不计中奖。
- 部分串关腿官方无效：去除该腿；剩余全部命中才产生W，否则为0；不退一份虚构的“该腿本金”。
- 系统票仍保留原基础注各自的身份、金额和乘数，不因删腿后重合而合并。
- **全部串关腿无效**：`ALL_VOID_PARLAY_UNVERIFIED`，当前说明未明确这个边界，停止判断。
- **删腿使约束奖限发生变化**：`VOID_CAP_UNVERIFIED`；返奖低于两种奖限或奖限档一致时可计算，否则停止。

退款是应退金额计算，不表示已经收到退款或仍在实际退票办理期限内。

### distribution_metrics

```python
metrics = distribution_metrics(400, [
    {"probability": .5, "prize_cents": 320, "refund_cents": 0},
    {"probability": .3, "prize_cents": 600, "refund_cents": 0},
    {"probability": .2, "prize_cents": 0, "refund_cents": 0},
])
# hit=.8, recovery=.3, profit=.3, zero_prize=.2, EV=-.15
```

令C为成本、W为中奖返奖、F为非中奖退款、Q=W+F：

| 字段 | 定义 |
|---|---|
| `hit_probability` | P(W>0) |
| `recovery_probability` | P(W>=C) |
| `profit_probability` | P(W>C) |
| `zero_prize_probability` | P(W=0) |
| `cash_recovery_probability` | P(Q>=C) |
| `cash_profit_probability` | P(Q>C) |
| `zero_return_probability` | P(Q=0) |
| `ev` | E[Q]/C - 1，税前、含退款 |
| `prize_ev` | E[W]/C - 1，不含退款 |

全额退款时hit=0、recovery=0、cash_recovery=1、profit=0、EV=0。
回款期望允许小数分，它是概率期望不是一笔支付金额；实际逐状态金额始终是整数分。
概率及指标对外使用JSON兼容float，内部用独立Decimal上下文。
概率质量偏差超过1e-12直接阻断；容差内归一化明确记录原质量及归一化标记，不静默修复错误分布。
不构造取消概率；只含正常赛果的分布应在报告标记“条件于比赛正常有效”。

组合模块在**同一个共享赛果状态**内累加各票W/F/C，再调用此函数；
不得逐票相乘回本率或零回款率。函数允许组合总成本超过单张票限制；
各原票必须先通过 `prepare_ticket` 的物理票面金额校验。

## 3. 停止条件和验收

关键异常码：`COST_MISMATCH`、`MULTIPLIER_LIMIT`、`TICKET_AMOUNT_LIMIT`、
`COMPONENT_EXPANSION_MISMATCH`、`SP_PRODUCT_MISMATCH`、`TAX_SCOPE_UNVERIFIED`、
`VOID_EVIDENCE_MISSING`、`SELECTION_STATE_CONFLICT`、`PROBABILITY_MASS_INVALID`、
`PREPARED_INTEGRITY_ERROR`。异常不是负EV；主线程保留空金额/空EV及原因。

只运行专属离线测试：

```bash
python3 -B -m unittest discover -s skills/jc-football-ev/tests -p 'test_sporttery_payoffs.py' -v
```

测试使用合成票和合成官方状态证明，**不是实际购票/官方取消个案证据**。
覆盖4元算例、120.70元逐注对账、回本等号、第三位5后非零、舍入先于倍数、
各档奖限、合法倍数比例不变、6000元边界、无效退款非命中、删腿及系统票、
错误输入阻断、不可变输入、JSON重放、仅标准库导入和无运行时I/O。

没有运行主线程回归或写正式账本；本模块验收不证明比赛概率准确或模型盈利。
