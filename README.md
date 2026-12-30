# craft-solver-bench

面向《最终幻想 14》（FFXIV）的离线生产求解算法基准测试套件，包含**两套独立、无重叠的评测体系**：

1. **常规单炉评测（45 道非宇宙配方，[REPORT.md](REPORT.md)）**：覆盖 2.0（ARR, Lv50）至 7.55（DT, Lv100）共 **45 道互异非宇宙配方**（34 道常规/秘籍 + 11 道常规高难专家），对 20 个求解器配置（来自 11 个开源/社区项目）执行统一单炉测试，并附带社区球色权重敏感性对照与 7.55 水道 200 局高精对照。
2. **宇宙探索任务评测（10 个 `WKSMissionUnit` / 14 道配方，[COSMIC_MISSION_REPORT.md](COSMIC_MISSION_REPORT.md)）**：面向 7.21–7.51 宇宙探索任务体系，使用国服 7.55 实测计分与阶段返还规则以及 EXD 16 档全正交配装（`禁断 × 食药 × 专家 × 1.75× 主手`），分两回同尺评测——第 1 回对全部 13 个活跃求解器执行 `(recipe, c)` 单炉扫测并由 Rust 离线 Bellman DP 计算理论最优跨炉分配；第 2 回对原生支持 Protocol v2 任务上下文的求解器执行在线端到端实测。

所有求解器通过统一的 NDJSON（`stdin`/`stdout`）进程隔离协议接入同一套 Rust 评测模拟器（`runner/`），按客户端可观测的 **11 种状态球**（含 `Robust` 强韧与 `Robust -> Sturdy` 100% 确定性转移）、统一 `max_steps = 250` 安全上限和 SHA-256 域分离配对随机流（`sha256_domain_separated_v2`）运行，并在外部通过 `/proc` 统一采集峰值内存 RSS、CPU 核时与步延迟。

## 文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| [docs/evaluation.md](docs/evaluation.md) | 评测方案与方法说明：常规单炉 45 题、宇宙探索两回体系、国服 7.55 计分、16 档配装与核绑定调度 |
| [docs/adding-a-solver.md](docs/adding-a-solver.md) | 如何接入新求解器：NDJSON 协议流程、Python 最小模板、Protocol v2 任务上下文与冒烟验证 |
| [protocol/SPEC.md](protocol/SPEC.md) | NDJSON 通信协议规范（v1 单炉 + v2 宇宙任务扩展、CLI 约定与输出结构） |
| [dataset/DATASET_REPORT.md](dataset/DATASET_REPORT.md) | 配方与任务数据集说明、EXD 来源核验与属性档位明细 |
| [REPORT.md](REPORT.md) | 常规单炉 45 题完整评测报告（含 9 张图表与统计检验） |
| [COSMIC_MISSION_REPORT.md](COSMIC_MISSION_REPORT.md) | 宇宙探索任务两回评测报告（含标准 7 题、3 阶段超难与 16 档因子效应） |
| [viz/dashboard.html](viz/dashboard.html) | 常规单炉交互式离线看板（单文件，可直接在浏览器打开） |

结构化数据表位于 `results/tables/`（常规单炉：[overall_summary.csv](results/tables/overall_summary.csv) ｜ [by_zone_target_success.csv](results/tables/by_zone_target_success.csv) ｜ [per_recipe_matrix.csv](results/tables/per_recipe_matrix.csv) ｜ [statistical_tests.csv](results/tables/statistical_tests.csv) ｜ [orb_sensitivity.csv](results/tables/orb_sensitivity.csv)）与 `results/cosmic_tables/`（宇宙任务：[cosmic_two_pass_overview.csv](results/cosmic_tables/cosmic_two_pass_overview.csv) ｜ [cosmic_standard_7_summary.csv](results/cosmic_tables/cosmic_standard_7_summary.csv) ｜ [cosmic_timed_3_summary.csv](results/cosmic_tables/cosmic_timed_3_summary.csv) ｜ [cosmic_per_mission_detail.csv](results/cosmic_tables/cosmic_per_mission_detail.csv) ｜ [cosmic_pass1_policy_ablation.csv](results/cosmic_tables/cosmic_pass1_policy_ablation.csv) ｜ [cosmic_16tier_factor_effects.csv](results/cosmic_tables/cosmic_16tier_factor_effects.csv)）。

## 常规单炉核心评测结果（45 道非宇宙配方）

测试集按 `is_expert` 与版本划分为 10 个互不重叠分区（34 道常规/秘籍 + 11 道常规高难专家，采用同期 `era_bis` 属性、统一 **30 普通 / 50 高难** 局数与 `max_steps = 250`）。“有效 / 失效 / 不支持”列区分正常支持（`supported`）、0 进展失效（`broken`）与明确不支持（`unsupported`）。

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

详细统计检验（Paired Bootstrap `B=4000` + Holm-Bonferroni 校正）、7.55 水道 200 局配对 McNemar 对照、社区球色敏感性结果与全部 9 张图表见 [REPORT.md](REPORT.md)。

![2.0-7.55 双轨目标达标率时间轴](viz/charts/fig1_hero_timeline_target_success.png)

## 宇宙探索任务两回核心结果摘要（10 任务 / 16 档）

采用国服 7.55 真实计分（`official_cn_755_v1`）、`standard_live` 主计时档与每用例 30 局采样，在 16 档 EXD 全正交配装上完成全员 13 家第 1 回扫测 + Rust 离线 Bellman DP（208 组 / 8,320 用例）与 4 组 `icexiv` 原生 Protocol v2 第 2 回在线实测（64 组 / 19,200 任务局）。下表展示 4 个代表性核心档位的「7 标准任务金星率 / 3 阶段超难均总分」摘要（第 2 回在线实测列于括号外斜线后）：

| 装备档位 | `icexiv SH-Det 50ms` (回1 DP / 回2 原生) | `icexiv PUCT 20ms` (回1 DP / 回2 原生) | `icexiv Pure RL` (回1 DP / 回2 原生) | `CraftZero 192` (回1 DP) | `Artisan Expert` (回1 DP, 6/7) | `Raphael-RS Optimal` (回1 DP) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`pen_fp_sp_175`**（禁断·食药·专家·1.75×） | 99.9% / 100.0% · 16564 / 16206 | 99.9% / 100.0% · 16965 / 16656 | 99.9% / 99.0% · 16048 / 15856 | 96.9% · 16219 | 90.8% · 10679 | 42.8% · 11009 |
| **`pen_fp_ns_150`**（禁断·食药·非专·1.5×） | 97.3% / 95.7% · 14243 / 13800 | 96.2% / 95.7% · 14859 / 14378 | 95.2% / 91.0% · 13998 / 13393 | 93.8% · 14348 | 69.1% · 10242 | 47.1% · 7965 |
| **`pen_no_ns_150`**（禁断·无食药·非专·1.5×） | 71.5% / 69.0% · 10911 / 10489 | 71.3% / 68.6% · 11460 / 10917 | 65.4% / 63.8% · 10724 / 9982 | 64.5% · 9530 | 47.6% · 8402 | 29.4% · 4365 |
| **`unm_fp_sp_150`**（无禁断·食药·专家·1.5×） | 74.7% / 70.5% · 10360 / 10051 | 71.5% / 70.5% · 10850 / 10396 | 69.2% / 64.8% · 9817 / 9643 | 65.1% · 8921 | 48.8% · 7473 | 30.8% · 3893 |

- **16 档四因子边际净增益（13 家第 1 回 `dp_optimal` 均值）**：禁断 **+21.3 pp / +4520 分**、食药 **+15.7 pp / +2854 分**、专家证 **+5.0 pp / +1145 分**、1.75× 主手 **+3.4 pp / +1393 分**，`食药 × 专家` 交互项为 **-2.0 pp**。
- 全部 13 家求解器明细、逐任务热力图、充能策略消融、影子时钟对照、`prepare_timeout` 统计及全部 6 张图表见 [COSMIC_MISSION_REPORT.md](COSMIC_MISSION_REPORT.md)。

![宇宙探索两回核心对比](viz/cosmic_charts/fig_c1_two_pass_comparison.png)

## 仓库目录结构

```text
.
├── docs/                  # 评测方案说明（evaluation.md）与新求解器接入说明（adding-a-solver.md）
├── protocol/              # NDJSON v1/v2 通信协议规范（SPEC.md）
├── dataset/               # 常规 45 题、宇宙 10 任务（14 配方）、16 档装备组件 JSON 及校验/构建脚本
├── runner/                # Rust 评测引擎（单炉、宇宙扫测、离线 Bellman DP、在线任务与 /proc 采样）
├── adapters/              # 各求解器 NDJSON 适配器与冒烟脚本
├── solvers/               # 上游仓库与权重锁定清单（manifest.json）、调研记录与独立冒烟脚本
├── scripts/               # 拉取、构建、核绑定校准、L1/L2/L3 批量编排与结果脱敏脚本
├── results/tables/        # 常规单炉汇总与统计 CSV
├── results/cosmic_tables/ # 宇宙探索任务汇总与 16 档因子效应 CSV
└── viz/                   # 常规与宇宙报告/图表生成脚本、图表文件与离线看板
```

上游源码仓库、预训练权重、原始结果 JSON（`results/final/`、`results/cosmic_sweep/`、`results/cosmic_mission/` 等）及 L3 增量缓存（`results/.case_cache/`）不提交至仓库；上游版本通过 [solvers/manifest.json](solvers/manifest.json) 锁定 commit SHA 与文件 SHA-256。

## 常用命令速查

### 1. 环境准备与构建

```bash
# 校验常规单炉与宇宙任务数据集（仅依赖 Python 3 标准库）
python3 dataset/validate_dataset.py
python3 dataset/validate_cosmic_missions.py

# 拉取上游求解器源码与权重（不覆盖已有本地目录；可设 ICEXIV_CRAFT_DIR 复用本地检出）
./scripts/setup_solvers.sh --list
./scripts/setup_solvers.sh

# 构建 bench-runner 与全部适配器（Nix 环境可用 nix develop 或 nix develop .#full）
./scripts/build_adapters.sh --list
./scripts/build_adapters.sh --all

# 单独构建 bench-runner（NixOS 下可先清理包装层链接环境变量）
cd runner && unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE && cargo build --release
```

### 2. 30 秒物理核绑定校准

批量并发跑测前，先在宿主机上运行一次 30 秒三阶段校准（CCD0 单槽 vs CCD1 单槽 vs 满载物理核），验证延迟与搜索迭代漂移是否满足门禁（`p50 < 2%`、`iterations < 2%`、`p95 < 5%`），结果写入 `results/.host_calibration.json`：

```bash
python3 scripts/calibrate_core_pinning.py
# 自定义物理核上限或探测求解器
python3 scripts/calibrate_core_pinning.py --max-cores 12 --solvers icexiv-sh-det-50ms,craftimizer-step-50ms,craftzero-192
```

### 3. 常规单炉评测（45 题）与出图

```bash
# 主基准（20 求解器 × 45 配方，30 普通 / 50 高难，dataset 球色）-> results/final/
python3 scripts/run_benchmark_suite.py --suite main

# 社区球色敏感性对照（9 求解器 × 45 配方，community 权重）-> results/sensitivity_community/
python3 scripts/run_benchmark_suite.py --suite community

# 7.55 水道 200 局高精对照（6 求解器 × dataset/community）-> results/waterway_200ep/
python3 scripts/run_benchmark_suite.py --suite waterway200

# 生成常规 9 张 SVG/PNG 图表、5 份 CSV、REPORT.md 与 viz/dashboard.html
python3 viz/generate_all.py
```

单求解器单炉直跑示例：

```bash
./runner/target/release/bench-runner \
  --mode single \
  --dataset dataset/recipes_2x_to_7x.json \
  --profile era_bis \
  --episodes-normal 30 --episodes-expert 50 \
  --pin-cores 2 \
  --solver-cmd "./adapters/icexiv-craft/target/release/adapter-icexiv --engine sh-det --budget-ms 20" \
  --solver-id icexiv-sh-det-20ms --solver-label "icexiv craft-rl-v1 (SH-Det 20ms)" \
  --out /tmp/single_smoke.json
```

### 4. 宇宙探索任务评测（两回体系）与无头出图

#### 第 1 回：全员 `(recipe, c)` 单炉扫测 + 离线 Bellman DP

批量编排默认启用 L1 全局 LPT 调度、L2 物理核独占绑定（自动排除 SMT 超线程）和 L3 Case 级内容哈希增量缓存（`results/.case_cache/`）：

```bash
# 预览调度计划与缓存命中情况
python3 scripts/run_cosmic_sweep_suite.py --profile-set core4 --dry-run

# 运行代表性 4 档或完整 16 档全正交扫测 + 自动产出离线 Bellman DP（默认开启增量缓存 --resume）
python3 scripts/run_cosmic_sweep_suite.py --profile-set core4 --episodes 30
python3 scripts/run_cosmic_sweep_suite.py --profile-set full16 --episodes 30 --max-cores 12 --max-ram-gib 14.0

# 仅根据已有 sweep JSON 重算离线 DP（毫秒级）
python3 scripts/run_cosmic_sweep_suite.py --profile-set full16 --dp-only

# 缓存管理：清理超过 30 天未访问的缓存，或强制跳过缓存重跑
python3 scripts/run_cosmic_sweep_suite.py --prune-cache-days 30 --dry-run
python3 scripts/run_cosmic_sweep_suite.py --profiles pen_no_ns_150 --solvers icexiv-pure-rl --force
```

单求解器直跑 `cosmic-sweep` 与 `cosmic-dp`：

```bash
./runner/target/release/bench-runner \
  --mode cosmic-sweep \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --profile pen_no_ns_150 --episodes 30 \
  --solver-cmd "./adapters/icexiv-craft/target/release/adapter-icexiv --engine pure-rl" \
  --solver-id icexiv-pure-rl --solver-label "icexiv craft-rl-v1 (Pure RL)" \
  --out /tmp/icexiv-pure-rl.sweep.json

./runner/target/release/bench-runner \
  --mode cosmic-dp \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --sweep-input /tmp/icexiv-pure-rl.sweep.json \
  --out /tmp/icexiv-pure-rl.dp.json
```

#### 第 2 回：原生 Protocol v2 在线实测

```bash
# 批量编排（4 组原生 Protocol v2 配置，支持 --profile-set core3|core4|full16）
python3 scripts/run_cosmic_pass2_native.py --profile-set core4 --dry-run
python3 scripts/run_cosmic_pass2_native.py --profile-set full16 --episodes 30 --timings standard_live

# 单求解器直跑在线任务模拟器
./runner/target/release/bench-runner \
  --mode mission \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --profile pen_no_ns_150 --timing-model standard_live --mission-policy native \
  --episodes-mission 30 \
  --solver-cmd "./adapters/icexiv-craft/target/release/adapter-icexiv --engine sh-det --budget-ms 20 --mission-context" \
  --solver-id icexiv-sh-det-20ms-native-v2 --solver-label "icexiv craft-rl-v1 (SH-Det 20ms · Native v2)" \
  --out /tmp/pass2_native.json
```

#### 无头生成宇宙任务报告、CSV 与图表

`viz/generate_cosmic_report.py` 强制使用 `matplotlib` 的 `Agg` 后端，不依赖显示服务器，不会弹出 GUI 窗口：

```bash
python3 viz/generate_cosmic_report.py \
  --dp-dir results/cosmic_sweep \
  --online-dir results/cosmic_mission \
  --primary-profile pen_no_ns_150
```

如需对外归档原始结果 JSON，可先运行脱敏脚本剥离本机路径与主机名（不改动任何实测指标）：

```bash
python3 scripts/sanitize_results.py          # 预览
python3 scripts/sanitize_results.py --in-place
```

## 许可证与非官方声明

本仓库默认采用根目录 [LICENSE](LICENSE) 中的 **MIT License**；静态链接上游 AGPL-3.0 crate 的三个目录分别附带 GNU AGPL-3.0 协议文本：`adapters/craftzero/`（[LICENSE](adapters/craftzero/LICENSE)）、`adapters/bestcraft/`（[LICENSE](adapters/bestcraft/LICENSE)）与 `solvers/bestcraft/harness/`（[LICENSE](solvers/bestcraft/harness/LICENSE)）。各上游项目与权重协议详见 [solvers/manifest.json](solvers/manifest.json)。

配方与任务数值整理自 [XIVAPI v2](https://v2.xivapi.com/)、[GarlandTools](https://www.garlandtools.org/)、国服 7.55 EXD 数据与社区实测球色分布，不含任何游戏二进制、贴图或音频资源。

FINAL FANTASY is a registered trademark of Square Enix Holdings Co., Ltd.  
FINAL FANTASY XIV © SQUARE ENIX. 本项目为独立非官方基准测试工具，与 Square Enix 无任何隶属或背书关系。
