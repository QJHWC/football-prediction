# jc-football-ev V3.0 架构

本文件描述**已建成并已运行**的架构，不是计划。空想层一律不列入。

## 1. 分层

| 层 | 模块 | 状态 |
|---|---|---|
| 数据采集 | `sporttery_club_data.py`、`fetch_club_data.sh` | 已运行，272 文件 / 91,820 行 |
| 数据审计 | `sporttery_data_quality.py` | 已运行，两域 pass |
| 特征 | `sporttery_features.py` | 已运行，30 特征，泄漏探针 pass |
| 概率基石 | `sporttery_probability.py`、`sporttery_devig.py` | V2 既有，未改动语义 |
| 研究模型 | `sporttery_research_models.py` | 已运行，11 个模型（10 独立/融合 + 1 市场基线） |
| 时间序评估 | `sporttery_walkforward.py` | 已运行，三种方案 |
| 校准 | `sporttery_calibration.py` | 已运行，4 种方法 |
| 半全场 | `sporttery_htft_model.py` | 已运行，SHADOW |
| 不确定性 | `sporttery_uncertainty.py` | 已运行，CI + 漂移 |
| 晋升门 | `sporttery_promotion.py` | 已运行，0 通过 |
| 来源登记 | `sporttery_sources.py` | 已运行，独立性降级 |
| 敞口 | `sporttery_exposure.py` | 已运行，单位/成本/叙事 |
| 离线回归 | `sporttery_regression.py` | 已运行，10 项 pass |
| 生产层 | `sporttery_local/mentor/trust/payoffs/portfolio/settlement/ledger` | V2 原样，V3 未触碰 |

## 2. 数据流

```
raw/club/*.csv (272)
        │  sporttery_club_data.build()
        ▼
international.db ──┬─ matches   (50,092 国际赛, 35,722 可靠)
                   ├─ odds      (889, 723 已映射)
                   └─ club_matches (91,820, 16 季, 528 队)
        │  sporttery_features.build_features(domain)
        ▼
30 特征 + label + lambda + market
        │  sporttery_walkforward (按赛季切分)
        ▼
pooled predictions ──► metrics ──► paired bootstrap vs market
        │
        ├─► sporttery_uncertainty (CI / 排名 / PSI)
        └─► sporttery_promotion   (5 门 → 0 promote)
```

## 3. 三个硬性边界

1. **SHADOW**：所有 V3 模型 `PURCHASE_ELIGIBLE=False`，晋升门 `automatic_activation=False`。
   任何 promote_candidate 也仍需用户书面确认。
2. **因果**：特征按**比赛日分组**推进，同日比赛互不可见。由 `leakage_probe` 的
   Elo 重放 + 扰动测试持续验证（两域 `replay_max_abs_diff = 0.0`）。
3. **不伪造**：俱乐部源无 xG，国际赛仅 283 行可映射 xG，所以不做 xG 模型
   （`XG_MODEL_STATUS="blocked_no_xg_source"`）；
   缺市场就不给 vs_market 数字（输出 `blocked`）；缺行数就跳过窗口并登记。

## 4. 评估协议要点

| 项 | 取值 | 理由 |
|---|---|---|
| 切分 | 按赛季严格时间序 | 足球有强季节结构，随机切分泄漏未来 |
| 训练/验证/测试 | 三段隔离 | 超参只从验证集选 |
| 行数下限 | 400 / 100 / 100 | 防出「训练2场测试1场」的假窗口 |
| 对比基准 | 去水市场（Shin） | 唯一有外部效度的基线 |
| 比较总体 | 双方共同评分的窗口 | 防把两个不同总体相减 |
| 重采样单位 | 窗口 | 同季比赛不独立 |

## 5. 与 V2 的关系

V2 的生产链（`sporttery_local` → `mentor` → `trust` → `portfolio` → `settlement`）
未改动一行逻辑。V3 只新增研究模块与数据，不接管任何决策。2026-11-26 的六票结论
由离线回归（10 项 pass）证明未被影响。
