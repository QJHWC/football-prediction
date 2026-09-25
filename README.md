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

## Linux.do

感谢 [LINUX DO](https://linux.do) 社区提供开放的技术交流环境。README 顶部保留 LINUX DO 徽章，点击即可进入社区。该链接用于社区交流指引，不表示 LINUX DO 对本项目提供官方背书、担保或商业授权。

## License

CC BY-NC 4.0（署名-非商业性使用）。仅限个人学习研究，**不可商用**，详见 `LICENSE`。
