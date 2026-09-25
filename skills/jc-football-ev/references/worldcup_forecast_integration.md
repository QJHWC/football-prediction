# worldcup-forecast 作为独立预测信号源：可行性评估 + 推荐方案

> 决策文档。回答一个具体问题：**`playmobil/worldcup-forecast` 能不能被"调用/引用"作为
> jc-football-ev 的独立预测信号源？最便宜的访问路径是哪条？**
>
> 配套阅读（不重复其内容，只引用）：
> - `improvement_proposals_2026.md` § 2（worldcup-forecast 借鉴清单）、§ 2.5（Signana 同源问题）
> - `external_analytics_sources.md` § 1（17 家评估）、§ 3.3/3.4（PELE / KU Leuven 二手 CSV）、§ 4.1（三桶融合）
>
> **本文所有 URL、HTTP 状态、CSV 字段、依赖清单均于 2026-06-30 实测**（curl / WebFetch 实跑，非引述）。
> 本文**不改任何 `.py / .yaml / SKILL.md`**，仅产出本文档 + 一个独立只读脚本 `scripts/fetch_model_ratings.py`。

---

## TL;DR（30 秒结论）

1. **能不能引用作为预测源？——能，但要看引用的是"哪条线"。**
   - `worldcup-forecast`（playmobil）**本体**作为"新的独立信号"**不值得接**：它唯一便宜的在线访问就是
     **Signana**，而 Signana **就是它的在线托管（已坐实同源）**——系统里现有的 `signana_prob` 已经
     代表了这条线，再接一遍**不增加任何独立性**；而本地 `pip install` 跑 PyMC 在 2C4G 服务器**不可行**。
   - **真正值得引用的是 `steodose/world-cup-2026`（路径 B）**：它是**另一条独立模型**（PELE+KU Leuven+Elo
     复合 + Poisson + Monte-Carlo），**不使用市场数据**、**不来自 playmobil**，把逐场胜/平/负概率
     **预解析成 CSV**，可直接 curl，**0 抓取成本**。
2. **最佳访问路径 = B（steodose 预解析 CSV）。** 主链接 `raw.githubusercontent.com`，镜像 `cdn.statically.io`，
   均已实测可达；脚本已写好并 `py_compile` + 真实抓取冒烟通过。
3. **Signana 与 worldcup-forecast 同源 = 是（已坐实）。** 所以"Signana 信号"与"worldcup-forecast 信号"
   是**同一个**，不能算两路独立。
4. **下一步**：把 `fetch_model_ratings.py` 输出的逐场概率，作为 `compute_probabilities()` 的
   **独立信号桶 3（强弱/评级派系）**，权重建议 0.20，**替换**原计划里"手动对三家评级做 logistic"的做法
   （更省事、含平局、随比赛结果滚动更新）。**等用户拍板再接，本轮不接主流程。**

---

## 1. 三条访问路径可行性矩阵（逐个实测）

| 路径 | 拿到什么 | 实测可达性 | 结构化程度 | 独立性 | 服务器成本 | 结论 |
|---|---|---|---|---|---|---|
| **A. Signana 在线版** | worldcup-forecast 模型的逐场胜/平/负 % | ✅ HTTP 200（530KB） | ❌ Next.js RSC 内嵌，**无公开 API**，需解析 `self.__next_f` 流 | ❌ **= worldcup-forecast 本身**（同源） | 抓取脆弱、随前端改版失效 | **不推荐**（脆弱 + 不增独立性） |
| **B. steodose 预解析 CSV** | 三家评级 + **逐场胜/平/负概率** + 夺冠/晋级 Monte-Carlo | ✅ **完全可用**（raw + statically 镜像双路） | ✅ **干净 CSV**，字段规整，含未来淘汰赛 | ✅ **独立于 Polymarket 与 Signana/playmobil** | **≈0**（curl 两个 <2KB / 7KB 文件） | **强烈推荐** |
| **C. 本地 pip 跑 wcforecast** | worldcup-forecast 本体全部能力（含锦标赛模拟） | 未在服务器装（按约束仅评估） | ✅ CLI 直接出概率 | ✅（市场不作输入） | ❌ **PyMC 栈太重**（见 § 4） | **服务器不可行**（仅强机可玩） |

### 1.1 路径 A — Signana 在线版（实测细节）

- `GET https://www.signana.com/worldcup/predictions` → **HTTP 200，text/html，约 530KB**。
- 是 **Next.js 应用**（geist 字体 + `_next/static` chunks），预测数据**没有独立 JSON API**，
  全部内嵌在 `self.__next_f.push(...)` 的 RSC 流里——**抓取要逆向前端结构，前端一改版就失效**。
- 页面 `<head>` 预加载的队徽来自 `polymarket-upload.s3.us-east-2.amazonaws.com`（**只是借用 Polymarket 的图床**，
  不代表把 Polymarket 当输入）。
- **页面里直接有一个指向 `https://github.com/playmobil/worldcup-forecast` 的链接**（标题"在 GitHub 查看开源"）。
- `worldcup-forecast` 的 README 也明写：**"🔗 实时在线版：signana.com/worldcup/predictions"**。
- → **路径 A 拿到的就是 worldcup-forecast 模型的结果**，且**没有便宜稳定的结构化入口**。

### 1.2 路径 B — steodose/world-cup-2026 预解析 CSV（实测细节，推荐）

仓库 `data/` 目录实测文件（GitHub Contents API 列目录）：

| 文件 | 大小 | 表头/内容 | 对我们的价值 |
|---|---|---|---|
| **`match_predictions.csv`** | 6.8KB | `match_no,date,venue,stage,group,team_a,team_b,p_a_win,p_draw,p_b_win,played,score_a,score_b` | **逐场胜/平/负概率**，含**未来淘汰赛**（实测 88 场，其中 12 场 `played=0` 带预测） |
| `ratings.csv` | 1.2KB | `team,elo,kuleuven,silver` | 三家独立国家队评级（silver 列 = Nate Silver PELE） |
| `pele_ratings.csv` | 0.5KB | `Code,WC PELE` | PELE 单列（与 ratings.csv 的 silver 列等价，3 字母代码） |
| `simulations.csv` | 4.8KB | `...,advance,round_of_16,...,final,champion` | 夺冠/各阶段晋级 Monte-Carlo 概率（48 队） |
| `fixtures.csv` / `groups.csv` / `results.csv` | — | 赛程 / 分组 / 已结算比分 | 元数据兜底 |

- **可达性双路实测**：
  - 主：`https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/<file>` → **200**。
  - 镜像：`https://cdn.statically.io/gh/steodose/world-cup-2026/main/data/<file>` → **200**（国内/受限网络兜底）。
  - 备注：`cdn.jsdelivr.net/gh/...` 实测当下返回 **503（No healthy backends）**，偶发不稳定，仅作第三备选。
- **活跃度**：最近提交 **2026-06-30（当天）**，commit message "Locked June 29 results"——**随比赛结果滚动锁定 + 重模拟**，
  未赛场次仍给前瞻概率（实测 R32 的 France–Sweden / Spain–Austria 等都带 `p_a_win/p_draw/p_b_win`）。
- **无认证、无限速**（GitHub CDN）。

### 1.3 路径 C — 本地 `pip install -e .` 跑 wcforecast（仅评估，未安装）

`worldcup-forecast/pyproject.toml` 实测依赖：

```toml
dependencies = ["numpy>=1.24","pandas>=2.0","scipy>=1.10","requests>=2.28",
                "pymc>=5","arviz>=0.16","scikit-learn>=1.5"]
[project.scripts]  wcforecast = "wcforecast.cli:main"
```

CLI：`wcforecast forecast` / `predict A B` / `validate` / `odds`；`pip install -e .`；Python ≥ 3.10。

- **为什么服务器不可行**：`pymc>=5` 会拉入 **PyTensor**（运行时 C 编译计算图）+ arviz + xarray + BLAS 等，
  安装体量约 **1.5–2.5GB**；首次 `predict` 要**编译模型图 + 跑 NUTS 采样**，在 **2 vCPU** 上单场动辄数分钟，
  **4G RAM + 2G swap** 下分层贝叶斯采样有 **OOM 风险**。这与 `improvement_proposals_2026.md` § 2.4 的结论一致：
  **"别本地跑 PyMC，直接用它的结果。"**
- **结论**：路径 C 仅在更强的机器上"可行但慢"，**在 Azure B2als_v2 上判定不可行**。本轮**不安装**。

---

## 2. 独立性核实（关键）

### 2.1 worldcup-forecast 是否独立于 Polymarket？——是

README § "市场基准" 原文：

> "Polymarket 和传统博彩公司赔率仅用于比较。根据设计中的独立性原则，**市场数据绝不会作为模型输入**。"

并且它并排报告两条轨道：`accuracy`（完整模型）与 `independent`（仅 Klement 结构先验、零市场数据）。
→ **它是一个真正的"市场无关"模型**。✅

### 2.2 Signana 是不是 worldcup-forecast 的在线版？——是（已坐实）

三条独立证据互相印证：
1. worldcup-forecast README 明写"实时在线版：signana.com/worldcup/predictions"。
2. Signana 预测页 HTML 里有指向 `github.com/playmobil/worldcup-forecast` 的"查看开源"链接。
3. Signana 页展示的逐场胜/平/负 % 与 README 的逐场表是同一套（如墨西哥–南非 63/24/12）。

→ **"Signana 信号" ≡ "worldcup-forecast 信号"**。系统里现有的 `signana_prob` 已经吃了这条线；
**再通过路径 A/C 接一遍 = 重复计数，不产生新独立性**。这与 `improvement_proposals_2026.md` § 2.5、
`external_analytics_sources.md` § 1 的判断一致。

### 2.3 steodose 是不是又一条独立线？——是（与 A/B 两家都不同源）

- steodose README 自述：**"a composite-ratings model and Monte-Carlo simulator"**，强度来自
  **KU Leuven(0.40) + Nate Silver PELE(0.40) + World Football Elo(0.20)** 的复合，再做 Poisson + Monte-Carlo。
- **它不调用、也不依赖 playmobil/worldcup-forecast。**
- **交叉验证证明是两个不同模型**：同一场墨西哥–南非，worldcup-forecast = **63/24/12**，steodose = **60/23/18**
  （`0.5981/0.2257/0.1761`）——同为 Poisson 思路但数值不同，**确属不同生成过程**。
- → steodose **独立于 Polymarket（无市场输入）**、**独立于 Signana/worldcup-forecast（不同模型、不同作者）**。✅

### 2.4 ⚠️ 一个必须避免的"伪独立/双重计数"陷阱

steodose 的 `match_predictions.csv` 是**从它自己的 `ratings.csv`（elo/kuleuven/silver）推导**出来的。
而 `external_analytics_sources.md` § 3.3/3.4/4.1 **本来就计划消费这三列**（做 `elo_prob/pele_prob/kuleuven_prob`）。
**因此不能同时把"逐场 match_predictions"和"三家评级各自 logistic"当成多个独立信号叠加**——它们是同一来源的两种表示。
**二选一**（推荐用 `match_predictions`，理由见 § 3.2）。

---

## 3. 推荐结论

### 3.1 能不能引用作为预测源：**YES（引用 steodose 路径 B），NO（不单独再接 worldcup-forecast 本体）**

- ✅ **引用 steodose 逐场概率**作为一条**真正独立于市场、且独立于现有 Signana 线**的模型信号——划算、稳定、含平局、随结果更新。
- ❌ **不要**为了"接 worldcup-forecast"而去抓 Signana（路径 A，脆弱且同源）或本地装 PyMC（路径 C，服务器跑不动）。
  现有 `signana_prob` 已经代表了 worldcup-forecast 这条线。

### 3.2 最佳访问路径 = B，具体 URL + curl 示例

```bash
# 逐场胜/平/负概率（含未来淘汰赛）—— 主源
curl -s 'https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/match_predictions.csv'

# 三家评级（备用 / 调试 / 做 logistic 兜底）
curl -s 'https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/ratings.csv'

# 受限网络兜底镜像（把 raw.githubusercontent.com/<repo>/main 换成下面前缀）
#   https://cdn.statically.io/gh/steodose/world-cup-2026/main/data/<file>
```

**推荐用 `match_predictions.csv`（而非自己对三家评级 logistic）的理由**：
1. 它**已经把 PELE+KU Leuven+Elo 复合好了**，省掉自己定权重、做标准化、调主场优势。
2. 它**内建平局概率** `p_draw`（自己 logistic 只能出胜/负两分）。
3. 它**随比赛结果滚动更新**（`played` 标志 + 条件化重模拟），淘汰赛对阵也实时给概率。

### 3.3 字段映射（steodose → 我们的 schema）

| steodose 字段 | 含义 | 映射到我们 | 说明 |
|---|---|---|---|
| `team_a` / `team_b` | 对阵双方（全名） | `home`/`away` | 需队名归一化（见 § 3.4） |
| `p_a_win` | team_a 取胜概率 | `model_ratings_prob`(home) | 进 `compute_probabilities()` 桶 3 |
| `p_draw` | 平局概率 | `model_ratings_prob`(draw) | 自己 logistic 拿不到的维度 |
| `p_b_win` | team_b 取胜概率 | `model_ratings_prob`(away) | — |
| `played` | 是否已结算 | 过滤标志 | 只取 `played=0` 的未来场入决策 |
| `stage` | group / ko | 阶段标注 | 淘汰赛对阵也可用 |
| `ratings.csv: elo/kuleuven/silver` | 三家评级 | `home_elo/away_elo` 等调试列 | **仅作兜底/调试，勿与 match_predictions 叠加计数** |

> 脚本 `fetch_model_ratings.py` 已把上述字段解析成统一 JSON，键名即 `p_a_win/p_draw/p_b_win/played/stage/...`，
> 并把 `silver` 列改名为 `pele`，队名做了归一化。

### 3.4 怎么融入现有评分（建议，等用户拍板）

承接 `external_analytics_sources.md` § 4.1 的三桶法，steodose 落在 **桶 3（强弱/评级派系）**：

```
独立信号桶 1 (模型/贝叶斯):  signana(worldcup-forecast) 0.30 + structural_anchor 0.10   = 0.40
独立信号桶 2 (市场/赔率):    poly_norm 0.20 + bookmaker_consensus 0.20                  = 0.40
独立信号桶 3 (强弱/评级):    model_ratings_prob  (steodose 逐场)                        = 0.20   ← 本文新增的接法
合计 1.00
```

要点：
- **桶 3 用 steodose 的 `match_predictions` 一项即可**（权重 0.20），**替换**原 § 4.1 里
  "elo 0.05 + pele 0.10 + kuleuven 0.05"的手动 logistic 方案——因为那三列正是 steodose 的复合输入，
  让 steodose 复合好的逐场概率直接代表整个桶 3，**避免 § 2.4 的双重计数**。
- **不进 `lean_score`**：本信号是**概率源**，不是巨鲸维度。它通过 `compute_probabilities()` 影响 `adj_prob`，
  再经 `EV = adj_prob × SP − 1` 影响 `decision`。**不要**碰 `score_whale_signals.py` / `analyze_match_whales.py` 的
  `lean_score` 公式。
- **三桶真正独立**：桶 1（worldcup-forecast/Signana）、桶 2（Polymarket+博彩共识）、桶 3（steodose 评级复合）
  分属三个不同生成过程，这才是 `improvement_proposals_2026.md` § 1.5 / § 4.3D 想要的"多源去共线"。
- **降级**：steodose 仓库若停更（commit > 7 天没动）或抓取失败 → 桶 3 留空，`compute_probabilities()` 现有的
  "缺源降级"逻辑照常工作；脚本已内建 raw→镜像自动回退。

---

## 4. 路径 C 不可行的量化依据（备查）

| 维度 | 现实 | 对 2C4G 的影响 |
|---|---|---|
| 安装体量 | `pymc>=5` + PyTensor + arviz + xarray + scikit-learn + BLAS | ≈ 1.5–2.5GB 磁盘/依赖 |
| 首次运行 | PyTensor 把模型编译成 C，再跑 NUTS 采样 | 编译 + 采样在 2 vCPU 上单场数分钟 |
| 内存 | 分层贝叶斯采样保留链/后验 | 4G + 2G swap 下有 OOM 风险 |
| 收益 | 结果 = Signana 已展示的那套 | 现有 `signana_prob` 已覆盖，无增量 |

→ **不在服务器安装**。如需 worldcup-forecast 本体的"独立轨道"概率，直接看 Signana 即可（已在系统内）。

---

## 5. 产出物清单（本轮）

1. **本文档** `references/worldcup_forecast_integration.md`（可行性矩阵 + 同源核实 + 字段映射 + 融入建议）。
2. **独立只读脚本** `scripts/fetch_model_ratings.py`：
   - 纯标准库；不 import 项目模块；不写现有数据文件；不接主流程。
   - `py_compile` 通过 + 真实抓取冒烟通过（48 队评级 / 88 场 / 12 场未赛）。
   - 用法：
     ```bash
     python3 scripts/fetch_model_ratings.py                      # 统一 JSON → stdout
     python3 scripts/fetch_model_ratings.py --out /tmp/m.json    # 写文件
     python3 scripts/fetch_model_ratings.py --predict France Senegal   # 查单场模型概率
     python3 scripts/fetch_model_ratings.py --mirror-first       # 受限网络先走镜像
     ```
   - 已处理队名归一化（`Cote d'Ivoire↔Ivory Coast`、`Korea Republic↔South Korea`、`Türkiye↔Turkey` 等）。

**未做（按约束）**：不改任何 `.py/.yaml/SKILL.md`；不接 `compute_probabilities()`；不建 timer；不在服务器装 PyMC。

---

## 6. 参考资料（2026-06-30 实测可核）

- worldcup-forecast 仓库：https://github.com/playmobil/worldcup-forecast
  - README（中文，含逐场表 + 依赖 + CLI）：https://raw.githubusercontent.com/playmobil/worldcup-forecast/main/README.md
  - pyproject.toml（PyMC 依赖）：https://raw.githubusercontent.com/playmobil/worldcup-forecast/main/pyproject.toml
  - 注：README 链接的 `docs/FINDINGS.md` 实测仍为 **404**，README 内表格即台账正文（与既有文档判断一致）。
- Signana 在线版（= worldcup-forecast 托管）：https://www.signana.com/worldcup/predictions
- steodose/world-cup-2026（推荐路径 B）：https://github.com/steodose/world-cup-2026
  - 逐场概率：https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/match_predictions.csv
  - 三家评级：https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/ratings.csv
  - Monte-Carlo：https://raw.githubusercontent.com/steodose/world-cup-2026/main/data/simulations.csv
  - 镜像前缀：https://cdn.statically.io/gh/steodose/world-cup-2026/main/data/
- 评级原始来源：eloratings.net（World Football Elo）、KU Leuven DTAI、Nate Silver PELE（Silver Bulletin）。
