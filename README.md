# 本地彩票研究（体彩店方案审核 + 大乐透多方案对照）

[![LINUX DO](https://img.shields.io/badge/LINUX-DO-F6B003?style=for-the-badge&logo=linux&logoColor=white)](https://linux.do) [![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)

本地优先的研究型项目：**赛前审核体彩店方案** + **大乐透多方案数学对照**。不承诺稳定盈利，不做自动购彩、不执行交易。

> 风险提示：彩票为负期望游戏，历史回顾 ≠ 预测能力。本项目只做数学计算与证据留痕，不提供购买建议、不保证收益。

## 包含什么

- `skills/jc-football-ev/`：竞彩足球本地店铺方案评估（赛前、直连体彩官方、冻结证据、赛后复盘）。默认不调用交易/钱包/通知/云端执行。
- `skills/dlt-local/`：大乐透本地研究（均匀随机 / 历史频率偏好 / 精确覆盖 / 可证高命中构造 / 论文影子 / 无放回审计）。独立标准库入口 `scripts/dlt.py`。
- `skills/dlt-five/`：五方案流程说明（前四官方 + v4 启发模型摘要）。
- `tools/ev_calculator.py`：小型的本地票据 EV / 组合敞口计算器。
- `AGENTS.md`：项目路由（体彩走 jc-football-ev，大乐透走 dlt-local）。
- `CREDENTIAL_ROTATION_CHECKLIST.md`：凭据轮换流程（不含任何真实凭据）。

## 不包含什么（已从开源排除）

- `jp_bian.pem`、`skills/jc-football-ev/.env`、服务器笔记、真实票据、钱包缓存、订单日志。
- `/data/**`（仅白名单 `data/examples/`、`data/fixtures/` 可进）。
- `/reports/**`（本地运行产物，单个 `outcomes.jsonl` 可达数百 MB，不适合进 Git）。
- `*.pdf`、`REMOTE_JP_SERVER_NOTES.md`、`.cursor/`。

参考文档中出现过的服务器地址已脱敏为 `<YOUR_SERVER>`。

## 快速开始

```bash
# 1) 体彩店方案审核（赛前、只读）
python3 skills/jc-football-ev/scripts/sporttery_local.py
python3 skills/jc-football-ev/scripts/sporttery_local.py \
  --plan data/examples/shop_plan.example.json \
  --evidence data/examples/evidence.example.json

# 2) 大乐透多方案（需先 sync 快照）
python3 -B skills/dlt-local/scripts/dlt.py sync
python3 -B skills/dlt-local/scripts/dlt.py generate --methods all --count 5 --snapshot <snapshot.json绝对路径>
python3 -B skills/dlt-local/scripts/dlt.py replay <generate目录>

# 3) EV 小工具
python3 tools/ev_calculator.py --tickets <tickets.csv>
```

模板与示例输入见 `skills/jc-football-ev/templates/`（`*.example.json/csv/yaml`）。

## 安全红线

- 真实 `.env`、私钥（`*.pem/*.key`）绝不提交；新私钥权限 `600`，不复制到项目目录。
- 四个真钱闸门默认 `0`：`AUTO_TRADE_ALLOW_REAL`、`AUTO_TRADE_ALLOW_INPLAY_REAL`、`AUTO_REVERSE_BUY_ALLOW_REAL`、`AUTO_SELL_ALLOW_REAL`。
- 体彩官方域名必须直连（空代理），失败就报告失败，不自动回退代理。
- 前瞻须先冻结后验证；SHA256 只是完整性校验，不是外部时间戳。

## 证据口径（三分开）

- 理论覆盖：均匀开奖假设下的精确枚举，与历史表现无关。
- 历史回顾：逐期对照残差，回顾性残差不是预测能力。
- 前瞻冻结：`generate` + `replay` 冻结目录（含源码/规则/输入/结果 hash）。

## 体彩方案审核（jc-football-ev）要点

详细规则见 `skills/jc-football-ev/SKILL.md` 与 `skills/jc-football-ev/references/`。

**玩法由选项决定，不由海报系列名决定。** 「半全场」标题下的 `010胜` 仍是普通胜平负主胜；「单关」标题下的 `006胜胜` 才是半全场 BQC。解析实现见 `scripts/sporttery_local.py` 的 `infer_play` / `canonical_selection`。

**多选默认等额分配**（`USER_CONFIRMED_EQUAL_STAKE`）。1000 元两选各 500，三选需按 2 元基础注舍入为 334/334/332，合计恒等于本金。

**金额三口径分开**：`POSTER_REFERENCE`（海报参考）／`OFFICIAL_SP_SCENARIO`（官方 SP 条件返奖）／`LOCKED_TICKET_RETURN`（真实票据锁定 SP）。海报收益仅为快速参考，不等于到账金额。

**历史统计双口径**（`scripts/sporttery_skip_streaks.py`）：

- 已观察：只算本地有明确日期与方案的已结算记录。
- 修正：把已确认缺失失败期次补进分母。确认缺失期次按 **MISS 且返奖 0** 计，因此增加失败期次**只会降低**净收益与 ROI，绝不增加总返奖。
- 修正收益是「每期统一本金」的重构情景，**不是账户真实盈亏**。

**轮空语义**：海报数字是截至该行的连续未中期数，不得相加。缺失期次用两套独立算法交叉核对（区间取最大 skip ／ skip 链自洽），两者一致才采信。

**数据时效**：快照抓取时间 ≠ 单项报价更新时间。抓取新鲜只解决「抓取动作是否过时」，不解决各玩法报价自身陈旧。比赛仍在售且报价超阈值时应重抓；已停售或开赛则只保留赛前证据，禁止赛后重算。

## 测试

```bash
PYTHONPATH=skills/jc-football-ev/scripts python3 -m pytest skills/jc-football-ev/tests -q
```

当前基线：**936 passed, 7 failed, 317 subtests**。

7 项失败为既有的 Binance / Polymarket 遗留用例（`test_auto_trade_lessons`、`test_domain_execution_safety`、`test_pre_goal_scalp_strategy`），与体彩模块无关，未在本次发布中修复或跳过。

体彩定向子集：`-k "sporttery or ev_consistency"` → **867 passed**。

## 已知局限

- BQC（半全场）独立模型缺 `half_time_parameter_artifact`，**正式中心 EV 与压力 EV 保持 `null`**；只提供外部九项、体彩自身去水与自建影子三条参考路线，均不开放购买。
- 概率为 `sporttery-coherent-poisson` 影子路径，未经严格样本外晋升，购买门控始终锁定。
- 压力 EV 是来源与参数敏感性情景的极值，**不是统计置信区间**。
- 历史修正命中率（如 42.17%）依赖「缺失期次每期统一本金」假设，且更早期次方案无法还原，**不得当作完整历史或已验证结论**。
- 外部多家报价常经同一聚合器，有效独立来源通常为 **1**。

## Linux.do

感谢 [LINUX DO](https://linux.do) 社区提供开放的技术交流环境。README 顶部保留 LINUX DO 徽章，点击即可进入社区。该链接用于社区交流指引，不表示 LINUX DO 对本项目提供官方背书、担保或商业授权。

## License

CC BY-NC 4.0（署名-非商业性使用）。仅限个人学习研究，**不可商用**，详见 `LICENSE`。
