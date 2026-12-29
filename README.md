# craft-solver-bench

面向《最终幻想 14》（FFXIV）的离线生产求解算法基准测试套件，现分为**两套独立、零重叠的评测体系**：

1. **常规单炉能力评测（45 道非宇宙配方，[REPORT.md](REPORT.md)）**：覆盖 2.0（ARR, Lv50）到 7.55（DT, Lv100）共 **45 道互异非宇宙配方**（34 道常规/秘籍 + 11 道常规专家高难）与 **20 个求解器配置**（来自 11 个开源/社区项目），含社区球色权重敏感性对照与 7.55 水道 200 局高精对照。
2. **宇宙探索任务评测（10 个 `WKSMissionUnit` / 14 道配方，`COSMIC_MISSION_REPORT.md`）**：独立承载 7.21–7.51 宇宙探索体系，采用**两回结构**——第 1 回对全员执行 `(recipe, c)` 单炉扫测 + 复用同一套国服 7.55 真实计分引擎的离线 Bellman DP 理论最优分配；第 2 回对原生支持任务上下文的求解器执行在线端到端实测。

所有求解器通过统一的 NDJSON（`stdin`/`stdout`）适配器协议接入同一套 Rust 评测模拟器（`runner/`），按 FF14 客户端可观测的 **11 种状态球**（含 `Robust` 强韧，`Robust -> Sturdy` 100% 确定性转移，无隐状态假设），在相同的同期毕业属性档位（`era_bis`）、统一局数（**30 普通 / 50 高难**）、统一步数上限（**`max_steps = 250`**，全集累计触顶 0 次）和域分离随机流（`sha256_domain_separated_v2`；默认公开跑分使用固定公开 salt `"ICEXIVV2"` 以保证跨求解器同随机流可复现，盲测可显式传入 `--random-env-salt` 或私有 `--env-salt`）下运行，记录完工率、目标达标率、按品质规则综合得分、平均品质比、步数、延迟、单局/单宏 CPU 核时与峰值内存 RSS。除默认球色权重口径（6.x/7.x 常规及 `flag=1523` 采用 `cn_live_755` 校准权重）外，套件还包含 **社区标准权重敏感性对照**（同样保留 11 态可观测 `Robust`）与 **7.55 水道 200 局高精对照**。

- 完整评测报告：[REPORT.md](REPORT.md)
- 配方数据集与数据来源说明：[dataset/DATASET_REPORT.md](dataset/DATASET_REPORT.md)
- 适配器通信协议说明：[protocol/SPEC.md](protocol/SPEC.md)
- 交互式离线看板（单文件，可直接浏览器打开）：[viz/dashboard.html](viz/dashboard.html)
- 结构化汇总与统计表：[overall_summary.csv](results/tables/overall_summary.csv) ｜ [by_zone_target_success.csv](results/tables/by_zone_target_success.csv) ｜ [per_recipe_matrix.csv](results/tables/per_recipe_matrix.csv) ｜ [statistical_tests.csv](results/tables/statistical_tests.csv) ｜ [orb_sensitivity.csv](results/tables/orb_sensitivity.csv)

## 常规单炉核心评测结果（45 道非宇宙配方）

测试集按 `is_expert` 与版本划分为互不重叠的 **10 个分区**（**34 道常规/秘籍配方**：2.x 5 / 3.x 6 / 4.x 5 / 5.x 4 / 6.x 6 / 7.x 8；**11 道常规高难专家配方**：5.x 天穹街 3 / 5.51 辉煌工具 3 / 6.x 莫雯水城 4 / 7.55 水道代表配方 `dt_7_55_aqueduct_5star` 1，裁衣/锻铁/炼金三职业数值一致）。“有效 / 失效 / 不支持”列区分正常支持（`supported`）、0 进展失效（`broken`，如返回不含进展动作的宏或全部对局非法动作 0 进展）与明确不支持（`unsupported`）。

| 求解器 | 模式 | 有效 / 失效 / 不支持 | 完工率 | 目标达标率 | 规则得分 | 高难 (11道) | 高难均步数 | 峰值 RSS (最大) | 平均延迟 | 单局/单宏 CPU |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **icexiv craft-rl-v1 (SH-Det 50ms)** | `step` | 45 / 0 / 0 | 99.9% | **97.6%** | 98.5% | **93.3%** | 44.7 | 10.2 MiB | 31 ms/步 | 933 ms/局 |
| **icexiv craft-rl-v1 (SH-Det 20ms)** | `step` | 45 / 0 / 0 | 100.0% | **97.3%** | 98.2% | **91.8%** | 45.0 | 7.9 MiB | 12 ms/步 | 377 ms/局 |
| **icexiv craft-rl-v1 (PUCT 20ms)** | `step` | 45 / 0 / 0 | 99.8% | **97.0%** | 97.9% | **90.9%** | 45.1 | 7.8 MiB | 7.3 ms/步 | 207 ms/局 |
| **CraftZero 192** | `step` | 45 / 0 / 0 | 100.0% | **95.7%** | 96.4% | **89.3%** | 41.5 | 1.49 GiB | 17 ms/步 | 637 ms/局 |
| **icexiv craft-rl-v1 (Pure RL)** | `step` | 45 / 0 / 0 | 99.9% | **94.5%** | 97.2% | **86.7%** | 43.6 | 5.4 MiB | 0.03 ms/步 | 0.91 ms/局 |
| **icexiv Heuristic 20ms** | `step` | 45 / 0 / 0 | 100.0% | **86.3%** | 92.0% | **62.9%** | 38.4 | 23.8 MiB | 20 ms/步 | 499 ms/局 |
| **Craftimizer Step 50ms** | `step` | 45 / 0 / 0 | 92.4% | **49.4%** | 63.2% | **0.9%** | 26.5 | 171.4 MiB | 62 ms/步 | 1.98 s/局 |
| **Raphael-RS Optimal** | `macro` | 45 / 0 / 0 | 99.7% | **62.3%** | 75.8% | **0.0%** | 23.0 | 304.1 MiB | 1.96 s/宏 | 4.30 s/宏 |
| **Raphael-RS Backload** | `macro` | 45 / 0 / 0 | 100.0% | **60.4%** | 75.1% | **0.0%** | 25.2 | 206.3 MiB | 1.36 s/宏 | 2.92 s/宏 |
| **Craftimizer Macro** | `macro` | 45 / 0 / 0 | 95.6% | **51.8%** | 67.0% | **0.0%** | 17.4 | 247.9 MiB | 2.04 s/宏 | 6.28 s/宏 |
| **BestCraft DP** | `macro` | 41 / 4 / 0 | 68.9% | **44.7%** | 57.0% | **0.0%** | 16.2 | 976.9 MiB | 5.16 s/宏 | 4.38 s/宏 |
| **RURI C# Search** | `step` | 45 / 0 / 0 | 75.6% | **37.3%** | 55.6% | **0.0%** | — | 150.9 MiB | 128 ms/步 | 1.86 s/局 |
| **RURI G1 ONNX** | `step` | 45 / 0 / 0 | 2.3% | **0.3%** | 1.0% | **0.0%** | 23.4 | 64.4 MiB | 0.14 ms/步 | 2.3 ms/局 |
| **Artisan Standard** | `step` | 34 / 0 / 11 | 99.5% | **91.4%** | 98.7% | — | — | 162.8 MiB | 2.3 ms/步 | 47 ms/局 |
| **AdvancedTouch (<=6.4)** | `macro` | 30 / 2 / 13 | 80.6% | **52.5%** | 61.9% | 0.0% (7/11) | 11.0 | 29.1 MiB | 625 ms/宏 | 468 ms/宏 |
| **Crafty MCTS** | `macro` | 34 / 0 / 11 | 100.0% | **52.1%** | 76.5% | — | — | 22.0 MiB | 798 ms/宏 | 2.17 s/宏 |
| **Artisan Expert** | `step` | 5 / 0 / 40 | 100.0% | **47.2%** | 51.2% | 47.2% (5/11) | 57.3 | 104.5 MiB | 2.3 ms/步 | 155 ms/局 |
| **FCO (<=5.21)** | `macro` | 8 / 11 / 26 | 5.3% | **5.3%** | 5.3% | — | — | 85.6 MiB | 192 ms/宏 | 210 ms/宏 |
| **Teamcraft (<=6.0)** | `macro` | 12 / 9 / 24 | 11.4% | **3.3%** | 6.4% | — | — | 85.2 MiB | 422 ms/宏 | 380 ms/宏 |
| **FFxivPythonCraft (5.3-5.4)** | `step` | 2 / 0 / 43 | 0.0% | **0.0%** | 0.0% | 0.0% (2/11) | 10.2 | 31.5 MiB | 10 ms/步 | 99 ms/局 |

### 主要实测结果与配置说明

- **各求解器评测配置与边界披露**：主基准采用 `era_bis` 同期属性档位（全部 45 道非宇宙配方 `specialist=false`、`splendorous_good_bonus=false` 且玩家与配方同级，38 动作中 `HeartAndSoul`、`CarefulObservation`、`QuickInnovation`、`TrainedEye` 及宇宙任务限定技能未触发）；`icexiv-craft` 锁定提交 `6b0e8f1`（11 态可观测 `Robust`，单线程，权重 `craft-rl-v1.icxv` 覆盖 2.x–7.x 全版本，509.8 KiB FP16）；`CraftZero 192` 使用 `--sims 192 --threads 4`（服务端默认 `512`，评测开放 `max_steps=250`，目标为单阈值 `target_quality`，权重主要针对 7.x Lv100 训练）；`Artisan Standard` / `Expert` 使用默认 Lookahead（4 线程）；`Craftimizer Step` 为 `2 线程 / 50ms/步 / 60 步搜索上限`；`RURI C# Search` 为单线程 `150ms/步` 上限；`BestCraft DP` 为单线程 `use_waste_not=0` 与 `15s` 超时；`Raphael-RS` 为 `4 线程 / 20s` 超时。
- **全集 45 题与高难 11 题统计检验（Paired Bootstrap `B=4000`，Holm-Bonferroni 校正）**：全集 45 题上，`icexiv craft-rl-v1 (SH-Det 50ms)`（**97.6%**，`+1.9pp`，`p_holm = 0.0040`）与 `SH-Det 20ms`（**97.3%**，`+1.6pp`，`p_holm = 0.0270`）校正后显著高于 `CraftZero 192`（**95.7%**），`PUCT 20ms`（**97.0%**，`+1.3pp`，`p_holm = 0.1300`）名义显著、校正后不显著；高难 11 题上，`SH-Det 50ms`（**93.3%**，`+4.0pp`，`p_holm = 0.0840`）名义显著、`SH-Det 20ms`（**91.8%**，`+2.5pp`，`p_holm = 0.3024`）、`PUCT 20ms`（**90.9%**，`+1.6pp`，`p_holm = 0.7308`）与 `Pure RL`（**86.7%**，`-2.5pp`，`p_holm = 0.5744`）与 `CraftZero 192`（**89.3%**）校正后不可分辨；三档 `icexiv` 搜索之间两两统计不可分辨。各自峰值内存 / 高难单局 CPU 为：`SH-Det 50ms` `10.2 MiB / 1.99s/局`、`SH-Det 20ms` `7.9 MiB / 808ms/局`、`PUCT 20ms` `7.8 MiB / 425ms/局`、`Pure RL` `5.4 MiB / 1.7ms/局`、`CraftZero 192`（4 线程）`1.49 GiB / 907ms/局`（详见 [statistical_tests.csv](results/tables/statistical_tests.csv)）。
- **7.55 水道 200 局高精对照（精确配对 McNemar + Holm-Bonferroni `m=4`）**：在 `dt_7_55_aqueduct_5star` 上使用同一组 200 个配对种子（累计 0 次触顶），`dataset` / `community` 达标率分别为：`icexiv SH-Det 20ms` **98.0% / 97.5%**、`SH-Det 50ms` **97.5% / 97.0%**、`PUCT 20ms` **97.5% / 96.0%**、`Pure RL` **97.5% / 94.0%**、`CraftZero 192` **95.5% / 95.0%**、`Artisan Expert` **32.0% / 23.0%**。将全部 4 个 `icexiv` 配置对比 `CraftZero 192` 按球色口径分别执行 Holm-Bonferroni 校正（`m=4`），`dataset` 下 4 组 `p_holm` 为 `0.5000–0.8672`，`community` 下 4 组 `p_holm` 为 `0.7188–1.0000`，在 200 局样本量下均未达 `α=0.05` 统计显著。
- **球色权重敏感性**：将 6.x/7.x 常规及 `flag=1523` 的 `cn_live_755` 校准权重替换为 `community` 社区标准权重（两套口径均完整保留 11 态可观测 `Robust -> Sturdy`）后，8 个支持高难的核心求解器中神经求解器高难变化均不显著（在 `[-0.5, +0.7]pp` 以内：`SH-Det 50ms` `93.1%`、`SH-Det 20ms` `92.2%`、`PUCT 20ms` `91.6%`、`CraftZero 192` `89.3%`、`Pure RL` `86.2%`）；常规配方因社区权重红/彩球率更高，`Artisan Standard` 从 `91.4%` 升至 `98.5%`（详见 [orb_sensitivity.csv](results/tables/orb_sensitivity.csv)）。
- **按配方真实品质规则综合得分（`mean_utility`）与多档收藏品分层**：套件按 3 类目标真实游戏规则计分（30 道 HQ 配方查官方非线性 HQ 概率表；11 道多档收藏品按 2/3 档阶梯得分；4 道硬门槛高难低于 `min_quality` 归 0）。在该口径下，`icexiv Pure RL` 为全集 **97.2%** / 高难 **90.2%**，`CraftZero 192`（单阈值目标）为 **96.4% / 89.8%**；`Artisan Standard` 为 `91.4% → 98.7%`，`Raphael-RS Optimal` 为 `62.3% → 75.8%`；11 道多档收藏品上，`icexiv SH-Det 50ms` 保底率 **99.5%**、金档率 **97.8%**（`PUCT 20ms` 保底率 **99.6%**、金档率 **97.3%**），`Artisan Expert` 在其覆盖的 2 道多档题上取得 **84.0% 金档 / 100.0% 保底 / 94.0% 规则分**（详见图 9 与 [overall_summary.csv](results/tables/overall_summary.csv)）。
- **异常与边界记录**：`BestCraft DP` 在 7.x 共 9 道非宇宙配方中有 **4 道**（3 道常规 + 1 道高难）返回不含进展动作的 0 进展宏（标为 `broken`），其余 **5 道** 触及 15s 单宏超时；`RURI C# Search` 在全部 11 道高难（550 局）上均触及 `150ms/步` 时限超时终止（`timeout_count = 550, illegal_count = 0`）；本基准仅在完美状态下评测纯求解器算法，不覆盖游戏内实时 OCR 或状态追踪误差。

### 评测结果图表（全套 9 张）

#### 1. 2.0–7.55 双轨目标达标率时间轴

上轨为 34 道常规与秘籍配方（按 6 个版本段汇总），下轨为 11 道常规高难专家配方，展示各求解器跨版本覆盖范围、达标率与版本边界。

![2.0-7.55 双轨目标达标率时间轴](viz/charts/fig1_hero_timeline_target_success.png)

#### 2. 全量 20 求解器 × 45 配方三态全景矩阵

逐配方呈现全部 20 个求解器的有效支持达标率、0 进展失效（`B` 标记）与明确不支持状态，右侧汇总有效覆盖题数、品质规则得分、高难均值与峰值内存。

![全量 20 求解器 × 45 配方三态全景矩阵](viz/charts/fig2_all_solvers_faceted_timeline.png)

#### 3. 四大常规高难区完工率、平均品质比与最终达标率拆解

按 5.x 天穹街、5.51 辉煌工具、6.x 莫雯/水城与 7.55 损毁的水道 4 个常规高难分区，拆解完工率、平均品质比与最终达标率。

![四大常规高难区完工率、平均品质比与最终达标率拆解](viz/charts/fig3_completion_and_quality_timeline.png)

#### 4. 10 分区数值热力图与高难达标率–峰值内存 Pareto 前沿

左侧给出全量 20 个求解器在 10 个互不重叠分区上的数值达标率；右侧以对数横轴对照 11 道高难达标率（含 95% CI 误差棒）与峰值内存占用。

![10 分区数值热力图与高难达标率-峰值内存 Pareto 前沿](viz/charts/fig6_zone_heatmap_and_pareto.png)

#### 5. 按配方真实品质规则综合得分（`mean_utility`）与多档收藏品分层

对比严格二元达标率与按游戏内真实规则计分（HQ 非线性概率表、2/3 档收藏品阶梯得分、硬门槛归零），并拆解 11 道多档题的金档率、保底率与 3 类目标分项表现。

![按配方真实品质规则综合得分与多档收藏品分层](viz/charts/fig9_objective_scoring_and_tiers.png)

#### 6. 高难多维成本 Pareto 前沿与 11 题步数分布

分别从峰值内存、CPU 核时（在线 `/局` · 静态宏 `/宏`）、有效高难平均步数三个成本维度绘制高难达标率前沿，并展示头部求解器在 11 道高难配方上的步数盒须分布。

![高难多维成本 Pareto 前沿与 11 题步数分布](viz/charts/fig7_multi_metric_pareto.png)

#### 7. 球色权重敏感性对照与 7.55 水道 200 局高精测试

左侧检验默认 `cn_live_755` 校准权重切换为社区标准权重（均含 11 态可观测 `Robust`）后 9 个核心求解器的排序稳定性；右侧展示 `dt_7_55_aqueduct_5star` 200 局配对测试的 Wilson 95% CI 与全部 4 组 Holm-Bonferroni 配对 McNemar 检验结果。

![球色权重敏感性对照与 7.55 水道 200 局高精测试](viz/charts/fig8_sensitivity_and_waterway.png)

#### 8. 10 版本里程碑峰值内存 RSS 时间轴

以对数纵轴追踪代表求解器跨 2.x–7.55 共 10 个版本与高难里程碑的进程峰值内存（RSS）。

![10 版本里程碑峰值内存 RSS 时间轴](viz/charts/fig4_memory_rss_timeline.png)

#### 9. 10 版本里程碑求解延迟与 CPU 核时时间轴

上图对照在线求解器的单步延迟（ms/步）与静态宏求解器的整宏耗时（ms/宏），下图按模式区分单局（ms/局）与单宏（ms/宏）CPU 核时。

![10 版本里程碑求解延迟与 CPU 核时时间轴](viz/charts/fig5_latency_and_cpu_timeline.png)

## 仓库目录结构

```text
.
├── dataset/        # 45 道非宇宙单炉配方 + 10 个宇宙任务（14 配方）数据集 JSON、离线校验快照、构建与校验脚本
├── protocol/       # 统一 NDJSON v1/v2 适配器协议说明
├── runner/         # Rust 基准测试驱动、模拟器、宇宙任务引擎与离线 DP 评估器、/proc 资源监控
├── adapters/       # 各求解器的 NDJSON 适配器代码与冒烟脚本
├── solvers/        # 上游仓库与权重清单（manifest.json）、各求解器调研笔记与独立冒烟脚本
├── scripts/        # 上游拉取（setup_solvers.sh）、一键构建（build_adapters.sh）、批量评测与结果脱敏脚本
├── results/tables/ # 汇总、分区、逐配方、统计显著性与球色敏感性 CSV 数据表
└── viz/            # 图表/报告/看板生成脚本（generate_all.py）、9 张 SVG/PNG 图表与离线看板
```

上游求解器源码仓库、预训练模型权重和单求解器原始结果 JSON（`results/final/*.json`、`results/sensitivity_community/*.json`、`results/waterway_200ep/*.json`）不直接提交到本仓库；上游版本通过 [solvers/manifest.json](solvers/manifest.json) 精确锁定到 commit SHA 和文件 SHA-256，可按需本地拉取并重跑。

## 快速复现

### 1. 校验数据集

仅依赖 Python 3 标准库，无需拉取上游仓库即可运行基础校验：

```bash
python3 dataset/validate_dataset.py
```

### 2. 拉取上游求解器源码与模型权重

```bash
# 查看清单中的全部上游仓库、锁定 commit 与权重校验和
./scripts/setup_solvers.sh --list

# 拉取全部默认上游仓库（含 solvers/icexiv-craft/repo）与模型权重，绝不覆盖本地已有目录
./scripts/setup_solvers.sh
```

若本地已有 `icexiv-craft` 检出目录，可设置环境变量 `ICEXIV_CRAFT_DIR=/path/to/icexiv-craft` 让脚本自动在 `solvers/icexiv-craft/repo` 建立符号链接，而无需重复克隆。

### 3. 构建 `bench-runner` 与全部适配器

使用 Nix 时，可在仓库根目录执行 `nix develop`（基础 Rust / Python / `librsvg` 环境）或 `nix develop .#full`（额外包含 .NET 10 SDK、Bun、GCC）：

```bash
# 查看全部构建目标
./scripts/build_adapters.sh --list

# 一键构建 bench-runner 与全部适配器（也可用 --only runner,icexiv-craft,... 按需构建）
./scripts/build_adapters.sh --all
```

各求解器适配器按语言分别依赖对应工具链：
- **Rust**：`runner`、`icexiv-craft`、`craftzero`、`raphael-rs`、`bestcraft`（通过 `adapters/bestcraft/build.sh` 设置 `RUSTC_BOOTSTRAP=1`）、`crafty`
- **.NET 10 SDK**：`artisan`、`craftimizer`、`ruri-cs-search`
- **Bun**：`fco`、`teamcraft`
- **Python 3 + `onnxruntime` + `numpy`**：`ruri-g1-onnx`（依赖见 [adapters/ruri-craft/requirements.txt](adapters/ruri-craft/requirements.txt)）
- **C++ 编译器（GCC/g++）**：`advancedtouch`

如需运行 `bench-runner` 单元测试与对拍测试（需已拉取 `raphael-rs` 和 `icexiv-craft`）：

```bash
cd runner
# NixOS 下若遇到 GLIBC_PRIVATE 链接错误，先清掉包装层注入的链接器环境变量：
unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE
cargo test
```

每个适配器目录下都配有对应的 `test_adapter.sh`（历史求解器在 `adapters/legacy/test_adapters.sh`）。

### 4. 运行评测、重新出图与结果脱敏

构建完成后按顺序执行三套基准（不要并行启动多个 `run_benchmark_suite.py`，避免延迟与内存争抢），再重新生成图表、表格、报告和看板：

```bash
# 1) 主基准（20 求解器 × 45 非宇宙配方，30 普通 / 50 高难，max_steps=250，dataset 球色）-> results/final/
python3 scripts/run_benchmark_suite.py --suite main

# 2) 社区球色敏感性对照（9 求解器 × 45 非宇宙配方，community 权重 · 保留 11 态 Robust）-> results/sensitivity_community/
python3 scripts/run_benchmark_suite.py --suite community

# 3) 7.55 水道 200 局高精对照（6 求解器 × dataset/community 两轮）-> results/waterway_200ep/
python3 scripts/run_benchmark_suite.py --suite waterway200

# 从三套结果 JSON 生成 9 张 SVG/PNG 图表、5 份 CSV、REPORT.md、viz/dashboard.html 和本地 viz/report.html
python3 viz/generate_all.py
```

### 5. Cosmic Mission Track（宇宙探索任务独立赛道）

全部宇宙探索内容已独立拆分至 `dataset/cosmic_missions_7x.json`（10 个刻木匠 `WKSMissionUnit` 任务、14 道内嵌配方），采用两回评测结构：
- **第 1 回（全员 `(recipe, c)` 单炉扫测 + 离线 Bellman DP 最优分配）**：对所有求解器逐个扫测 14 道配方在合法充能档位下的单炉表现并落盘，再由 Rust 离线 DP 评估器（复用同一套国服 7.55 真实计分引擎）计算每家求解器的理论最优跨炉分配与基线对照。
- **第 2 回（原生任务上下文在线实测）**：针对原生支持 NDJSON v2 任务上下文的求解器运行完整在线任务模拟器。

```bash
# 离线校验宇宙任务数据集
python3 dataset/validate_cosmic_missions.py

# 第 1 回：全员 (recipe, c) 单炉扫测 -> 离线 Bellman DP 最优分配（同时产出 standard_live / standard_live_shadow / ideal_gcd）
./runner/target/release/bench-runner \
  --mode cosmic-sweep \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --gear-profile era_bis \
  --episodes 50 \
  --solver-cmd "..." --solver-id my-solver --solver-label "My Solver" --out /tmp/my-solver.sweep.json

./runner/target/release/bench-runner \
  --mode cosmic-dp \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --sweep-input /tmp/my-solver.sweep.json \
  --out /tmp/my-solver.dp.json

# 第 1 回批量编排（13 求解器 × 3 档装备，支持 --dry-run / --list-solvers / --solvers / --profiles / --episodes / --resume）
python3 scripts/run_cosmic_sweep_suite.py --dry-run

# 第 2 回：完整宇宙任务在线评测（支持 current_lv100_175tool / era_bis / era_bis_bare、standard_live / ideal_gcd 与 5 种统一包装策略 + NDJSON v2 native）
./runner/target/release/bench-runner \
  --mode mission \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --profile era_bis_bare \
  --timing-model standard_live \
  --mission-policy even_cap \
  --episodes-mission 50 \
  --solver-cmd "..." --solver-id my-solver --solver-label "My Solver" --out /tmp/cosmic_mission.json

# 第 2 回批量编排（支持 --dry-run / --list-solvers / --profiles / --timings / --policies / --only-solvers）
python3 scripts/run_cosmic_mission_suite.py --dry-run
```

任务协议扩展细节见 [protocol/SPEC.md](protocol/SPEC.md) 第 5 节，数据构建与校验细节见 [dataset/DATASET_REPORT.md](dataset/DATASET_REPORT.md)。

如需将本地生成的原始结果 JSON 归档或对外分享，可先运行脱敏脚本剥离 `meta.solver_cmd`、`meta.dataset_path` 中的本机绝对路径和 `meta.hardware.hostname`（不改动任何测量数据）：

```bash
# 默认 dry-run 预览将修改的文件；确认无误后加 --in-place 写回
python3 scripts/sanitize_results.py
python3 scripts/sanitize_results.py --in-place
```

## 许可证说明

本仓库采用 **核心 MIT + AGPL-3.0 绑定目录单独标注** 的方式：

- **默认协议（MIT）**：除下方明确列出的 AGPL-3.0 目录外，本仓库其余全部文件（`runner/`、`protocol/`、`dataset/`、`viz/`、`scripts/` 及其他适配器）均采用根目录 [LICENSE](LICENSE) 中的 **MIT License**。
- **AGPL-3.0 目录**：以下目录在编译期静态链接了上游 AGPL-3.0 Rust crate，分别附带完整 GNU AGPL-3.0 协议文本：
  - `adapters/craftzero/`（[LICENSE](adapters/craftzero/LICENSE)）
  - `adapters/bestcraft/`（[LICENSE](adapters/bestcraft/LICENSE)）
  - `solvers/bestcraft/harness/`（[LICENSE](solvers/bestcraft/harness/LICENSE)）

上游求解器仓库与模型权重各自遵循原项目协议（详见 [solvers/manifest.json](solvers/manifest.json)）：

| 上游项目 | 协议 | 说明 |
| :--- | :--- | :--- |
| `Loskh/CraftZero` | 代码 AGPL-3.0；权重 CC BY-NC-SA 4.0 | 权重含非商业条款，不入库，仅由脚本按官方 Release 下载 |
| `Tnze/ffxiv-best-craft` | AGPL-3.0 | 适配器静态链接其 `src-libs` |
| `PunishXIV/Artisan` | BSD-3-Clause | 适配器直接编译上游 C# 求解源码 |
| `WorkingRobot/Craftimizer` | MIT | C# `ProjectReference` 引用 |
| `KonaeAkira/raphael-rs` | Apache-2.0 | Rust crate 依赖 |
| `KanoNoUta/ruri-crafting-{framework,model}` | Apache-2.0 | ONNX 推理与 C# 子进程桥接 |
| `icexiv/icexiv-craft` | MIT | Rust crate 依赖 |
| `alostsock/crafty` | MIT | Rust crate 依赖 |
| `Vikingeets/advancedtouch` | BSD-3-Clause | 子进程调用本地编译后的二进制 |
| `ffxiv-teamcraft/{crafting-solver,simulator}` | MIT | Bun 运行期调用 |
| `doxxx/ffxiv-craft-opt-web` | Zlib | Bun `vm` 沙箱运行 `worker.js` |
| `nyaoouo/FFxivPythonCraft` | 上游未提供 LICENSE | 仅运行期动态 import 本地用户自行 clone 的仓库，本仓不含上游代码 |

## 数据来源与非官方声明

`dataset/recipes_2x_to_7x.json` 中的配方数值整理自 [XIVAPI v2](https://v2.xivapi.com/)、[GarlandTools](https://www.garlandtools.org/) 与社区公开实测的状态球分布，不含任何游戏二进制文件、图标、贴图或音频资源。

FINAL FANTASY is a registered trademark of Square Enix Holdings Co., Ltd.  
FINAL FANTASY XIV © SQUARE ENIX. 本项目为独立非官方基准测试工具，与 Square Enix 无任何隶属或背书关系。
