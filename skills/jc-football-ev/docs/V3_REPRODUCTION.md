# jc-football-ev V3.0 复现说明

所有命令在仓库根目录（`/Users/qjhwc/Desktop/世界杯`）执行。

## 0. 环境

| 项 | 版本 |
|---|---|
| Python | 3.14.2 |
| numpy | 2.3.5 |
| scipy | 1.18.1 |
| pandas | 3.0.6 |
| scikit-learn | 1.9.1 |
| pytest | 9.1.1 |

测试需要 `PYTHONPATH=skills/jc-football-ev/scripts`，否则 6 个半全场测试文件
会在导入 `sporttery_local` 时报 `ModuleNotFoundError`。

## 1. 数据层

### 1.1 抓取俱乐部数据

```sh
sh reports/engineering/v3_fetch_club_data.sh
```

逐文件追加状态到
`skills/jc-football-ev/data/research_v3/raw/club_fetch_status.jsonl`。

### 1.2 建库

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_club_data.py build \
  --out reports/engineering/v3_club_build.json
python3 -B skills/jc-football-ev/scripts/sporttery_club_data.py inventory \
  --out reports/research/v3/artifacts/club_inventory.json
```

期望：`rows=91820, files=272, ht_available=91720, odds_1x2=91701, totals=39887, teams=528`。

`club_sources` 表记录每文件的 `sha256`、`rows`、`skipped`（**仅真正丢弃的行**）
与完整 `issues` JSON。校验由 `test_club_sources_registry_matches_disk_checksums` 承担。

### 1.3 数据质量

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_data_quality.py \
  --out reports/research/v3/artifacts/data_quality_audit.json --include-features
```

期望：两域 `status=pass`、`invariant_failures=[]`、`leakage.status=pass`、
`elo_replay_max_abs_diff=0.0`、`non_finite_values=0`。

## 2. 特征

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_features.py --domain club \
  --out reports/engineering/v3_features_probe.json
```

期望：30 特征、`leakage_probe.status=pass`、`perturbation_failures=[]`、
`replay_mismatch_count=0`。

编号检查（不依赖第三方）：

```sh
python3 -B - <<'PY'
import sys; sys.path.insert(0,'skills/jc-football-ev/scripts')
import sporttery_club_data as C, sporttery_features as F
rows = F.build_features(C.load_club_matches(), 'club')
for name in ('form_points_home', 'form_diff', 'sot_diff'):
    values = [r['features'][name] for r in rows]
    print(name, 'distinct', len(set(values)))
PY
```

`form_points_home` 必须有多于 1 个不同取值；若退化为常数，说明 form 窗口
退化了（历史缺陷，已修复并加回归测试）。

## 3. 回测

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_walkforward.py \
  --out reports/research/v3/artifacts/walkforward_expanding.json --scheme expanding

python3 -B skills/jc-football-ev/scripts/sporttery_walkforward.py \
  --out reports/research/v3/artifacts/walkforward_rolling5.json --scheme rolling_5

python3 -B skills/jc-football-ev/scripts/sporttery_walkforward.py \
  --out reports/research/v3/artifacts/walkforward_international.json \
  --scheme expanding --domain international \
  --models frequency,elo,elo_tuned,market,poisson,dixon_coles,knn
```

`--scheme` 传未知值会抛 `UNKNOWN_SCHEME`（不再是静默回退到 expanding）。

## 4. 半全场

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_htft_model.py backtest \
  --out reports/research/v3/artifacts/htft_backtest.json
```

## 5. 诊断

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_uncertainty.py \
  --artifact reports/research/v3/artifacts/walkforward_expanding.json \
  --out reports/research/v3/artifacts/uncertainty_club_expanding.json --drift
```

## 6. 晋升门

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_promotion.py \
  --artifact club_expanding=reports/research/v3/artifacts/walkforward_expanding.json \
  --artifact club_rolling5=reports/research/v3/artifacts/walkforward_rolling5.json \
  --artifact international_expanding=reports/research/v3/artifacts/walkforward_international.json \
  --out reports/research/v3/artifacts/promotion_gate.json
```

## 7. 冻结快照离线回归

```sh
python3 -B skills/jc-football-ev/scripts/sporttery_regression.py \
  --out reports/research/v3/artifacts/snapshot_regression_20261126.json
```

期望 10 项全 pass、`exit_code=0`、`blocked=[]`、`failed=[]`、`no_mutation.changed=[]`。
该工具拒绝写入 `data/local_sporttery/` 与 `reports/local_sporttery/`。

## 8. 测试

```sh
PYTHONPATH=skills/jc-football-ev/scripts python3 -m pytest skills/jc-football-ev/tests -q
```

实测逐文件（`PYTHONPATH=skills/jc-football-ev/scripts python3 -m pytest <file> -q`）：

| 文件 | 项数 | 文件 | 项数 |
|---|---|---|---|
| `test_sporttery_features_models` | 29 | `test_sporttery_htft_model` | 14 |
| `test_sporttery_walkforward` | 26 | `test_sporttery_calibration_v3` | 14 |
| `test_sporttery_data_layer` | 18 | `test_sporttery_sources` | 13 |
| `test_sporttery_exposure` | 17 | `test_sporttery_promotion_gate` | 13 |
| `test_sporttery_uncertainty` | 15 | `test_sporttery_regression` | 12 |
| `test_sporttery_dixon_coles` | 5 | `test_sporttery_devig` | 8 |
| `test_sporttery_elo` | 5 | `test_sporttery_calibration` | 3 |

合计 **192 passed / 0 failed**（14 个本轮新增的测试文件，逐文件实测）。
全库合计 **609 收集 / 602 passed / 7 failed / 263 subtests passed**。

**基线**：全库存在 7 个失败，全部在未改动的 legacy 交易测试
（`test_auto_trade_lessons.py` 3、`test_domain_execution_safety.py` 3、
`test_pre_goal_scalp_strategy.py` 1）。这 7 个在 HEAD `f499885` 上同样失败，
验证方式是在 HEAD 上 `git worktree add --detach` 建干净检出后直接跑（7 failed /
22 passed，与工作区完全一致）。这些模块与 V3 代码零共享路径。

## 9. 产物清单

`reports/research/v3/artifacts/` 下应有：

```
club_inventory.json                     international_inventory.json
data_quality_audit.json                 promotion_gate.json
htft_backtest.json                      htft_second_half_check.json
snapshot_regression_20261126.json       uncertainty_club_expanding.json
uncertainty_club_expanding_drift.json   walkforward_expanding.json
walkforward_rolling5.json               walkforward_international.json
```

`season_split_manifest.json` 曾存在，**2026-11-27 已删除**：它只含 15 季（缺 2019-20）、
无生成代码、逐赛季 `row_hash` 用当前代码无法复算，且没有任何报告或测试引用它。
它是早期残留，详情见 `reports/research/v3/dataset_manifest.md` 第 6.1 节。

早期存在的重复产物 `walkforward_rolling_5.json` 已删除：它保存的是 form 特征
修复**之前**的数字（knn 1.02206、random_forest 1.02627），与现行
`walkforward_rolling5.json`（knn 1.02155、random_forest 1.02651）不一致。
保留它会让两份 artifact 给出不同口径，因此不保留。唯一口径是
`walkforward_rolling5.json`。
