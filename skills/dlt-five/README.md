# dlt-five 说明

工作区：`/Users/qjhwc/Desktop/世界杯`。禁止触碰 `/Users/qjhwc/Documents/世界杯`。

## 文件清单

- `SKILL.md`：五方案定义与合规红线（uniform / history_weighted / any_prize_coverage / high_hit_proven / paper_inspired_v4），声明调用桌面 dlt-local 精确覆盖引擎。
- `README.md`：本文件，命令与证据口径、回退。
- `model_v4_spec.json`：v4已训练冻结摘要（`MAX_STEPS=10`、窗口100即26004–26103、种子`20260911`、7头逻辑回归、Efraimidis-Spirakis解码、回顾性局限）。权重细节见`reports/local_dlt/skill5_v4/`。

计算引擎、规则、论文登记均复用 `skills/dlt-local/`，不复制到本目录：

- `skills/dlt-local/scripts/dlt.py`
- `skills/dlt-local/scripts/dlt_coverage.py`
- `skills/dlt-local/references/rules_v2.json`、`policy_v2.json`、`papers_v2.json`

## 运行命令（均在 `skills/dlt-local` 目录运行）

```bash
# 1. 同步快照
python3 -B scripts/dlt.py sync

# 2. 生成候选（前四方案走精确引擎；v4 按 model_v4_spec.json 占位，无票则留空）
python3 -B scripts/dlt.py generate --methods all --count 5 --snapshot <snapshot.json绝对路径>

# 仅四方案（回退/对照用，不含 v4）
python3 -B scripts/dlt.py generate --methods uniform,history_weighted,any_prize_coverage,high_hit_proven --count 5 --snapshot <snapshot.json绝对路径>

# 3. 离线复核冻结目录
python3 -B scripts/dlt.py replay <generate目录>

# 4. 无放回随机性审计
python3 -B scripts/dlt.py audit --snapshot <snapshot.json绝对路径> --seed 0 --replicates 999

# 5. 重算整组精确覆盖（不覆盖原候选）
python3 -B scripts/dlt.py coverage --run <冻结目录>
```

产物默认在项目 `reports/local_dlt/`。失败不覆盖旧产物，用上一份校验合格快照并注明陈旧性。

## 证据口径（三分开）

- 理论覆盖：精确引擎在公平均匀开奖假设下枚举的覆盖（`any_prize` / `high_hit` / `1/21425712`）。与历史表现无关。
- 历史回顾：`evaluate --profile research-v2` 的逐期对照与残差。回顾性残差不是预测能力；已查看期不能重命名为独立测试集。
- 前瞻冻结：`generate` + `replay` 冻结的候选目录（含执行源码、规则、政策、论文登记、输入与结果 hash）。SHA256 不是外部时间戳；跨代码/Python 版本拒绝自动重放。

展示时三类分栏，不合并排名，不挑最好种子，不隐藏未计算方法（含 v4 空值）。

## 回退

- 停用 v4 即回 4 方案：`generate` 时去掉 v4（用上面 `--methods uniform,history_weighted,any_prize_coverage,high_hit_proven`），或 `evaluate --profile legacy` 保留原两组对照。
- 不删除已有冻结报告；v4按`TRAINED_RETROSPECTIVE_NO_ADVANTAGE`展示，需走prove_v3前瞻。
- v4已训练，明细在`reports/local_dlt/skill5_v4/model_spec.json + tickets.json`，本skill只存冻结摘要。
