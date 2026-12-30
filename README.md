# craft-solver-bench

面向《最终幻想 14》（FFXIV）的离线生产求解算法基准测试套件，包含**两套独立、无重叠的评测体系**：

1. **常规单炉评测（45 道非宇宙配方，[完整报告](docs/reports/single-craft.md)）**：覆盖 2.0（ARR, Lv50）至 7.55（DT, Lv100）共 **45 道互异非宇宙配方**（34 道常规/秘籍 + 11 道常规高难专家），对 22 个求解器配置（来自 12 个开源/社区项目）执行统一单炉测试，并附带社区球色权重敏感性对照与 7.55 水道 200 局高精对照。
2. **宇宙探索任务评测（10 个 `WKSMissionUnit` / 14 道配方，[完整报告](docs/reports/cosmic-mission.md)）**：面向 7.21–7.51 宇宙探索任务体系，使用国服 7.55 实测计分与阶段返还规则以及 EXD 16 档全正交配装（`禁断 × 食药 × 专家 × 1.75× 主手`），在离线模拟器上分两回同尺评测——第 1 回（`理论最优 (DP)`）对全部 15 个活跃求解器执行 `(recipe, c)` 单炉扫测并由 Rust 离线 Bellman DP 计算理论最优跨炉分配；第 2 回（`原生调度 (v2)`）对原生支持 Protocol v2 任务上下文的求解器执行原生任务调度（端到端模拟）。

所有求解器通过统一的 NDJSON（`stdin`/`stdout`）进程隔离协议接入同一套 Rust 评测模拟器（`runner/`），按客户端可观测的 **11 种状态球**（含 `Robust` 强韧与 `Robust -> Sturdy` 100% 确定性转移）、统一 `max_steps = 250` 安全上限和 SHA-256 域分离配对随机流（`sha256_domain_separated_v2`）运行，并在外部通过 `/proc` 统一采集峰值内存 RSS、CPU 核时与步延迟。

## 全量求解器能力总览（常规单炉 + 高难 + 宇宙探索 `era_bis`）

下图将全部 22 个求解器在两套独立评测体系中的表现汇总到同一视图（共 14 列，每列严格单指标）：左侧 10 列为 45 道常规单炉目标达标率（6 个常规版本段 + 4 个专家高难区），右侧 4 列以蓝色虚线独立分隔，分列展示 10 个宇宙探索任务在同期 `era_bis`（`pen_fp_ns_150`）档位下的 7 标准任务金星率（`理论最优 (DP)` vs `原生调度 (v2)`）与 3 阶段超难任务均总分（`理论最优 (DP)` vs `原生调度 (v2)`）；两回均为离线模拟器评测（非游戏服实机）。

![全量求解器分版本、高难与宇宙探索能力总览热力图](viz/charts/fig6_zone_heatmap.png)

## 常规单炉评测概览（45 道非宇宙配方）

- **全集与高难达标率**：在统一 30 普通 / 200 高难局、`era_bis` 同期属性下，`CraftZero v2 512` 全集达标率 **98.7%** / 高难 11 题 **95.6%**，`CraftZero v2 Pure Net` 全集 **98.1%** / 高难 **94.5%**，`SirenCraft 2-ply` 全集 **97.9%** / 高难 **96.2%**，`icexiv` 三档在线搜索（`SH-Det 50ms / 20ms`、`PUCT 20ms`）全集 **97.6% / 97.5% / 97.2%**（高难 **93.0% / 92.9% / 91.7%**）。
- **资源开销权衡**：纯策略网络 `icexiv Pure RL` 单步延迟 **0.03 ms**、峰值内存 **5.4 MiB**、高难达标率 **86.0%**；叠加 20–50ms 在线搜索后峰值内存保持在 **7.8–9.9 MiB**；`CraftZero v2 Pure Net` 单步延迟 **3.98 ms**、峰值内存 **15.2 MiB**；`SirenCraft 2-ply`（单线程 C#/.NET 10）单步延迟 **0.47 ms**、高难单局 CPU **30 ms/局**、峰值内存 **111.5 MiB**；无表 `CraftZero v2 512`（单线程）单步延迟 **30.4 ms**、峰值内存 **112.7 MiB**；确定性求宏工具 `Raphael-RS Optimal` 峰值内存 **304.1 MiB**。
- **真实品质规则得分与敏感性**：按 FF14 官方 HQ 概率与收藏品阶梯得分（`mean_utility`），`CraftZero v2 512` 为 **98.8%**、`SirenCraft 2-ply` 为 **98.7%**、`CraftZero v2 Pure Net` 为 **98.6%**、`icexiv` 四档位于 **96.9%–98.4%**、`Artisan Standard` 在 34 道常规配方上为 **98.7%**；`dataset` 与 `community` 两套球色权重下 11 个核心求解器排序一致（高难 10 求解器平均绝对变化仅 **0.4 pp**）。
- **完整数据与图表**：22 求解器总榜、Paired Bootstrap（`B=4000`）+ Holm-Bonferroni 检验、7.55 水道 200 局配对 McNemar 对照与全部 9 张图表见 **[docs/reports/single-craft.md](docs/reports/single-craft.md)**，交互式离线看板见 **[viz/dashboard.html](viz/dashboard.html)**。

![2.0-7.55 双轨目标达标率时间轴](viz/charts/fig1_hero_timeline_target_success.png)

## 宇宙探索任务评测概览（10 任务 / 16 档）

- **高区分度主档（`pen_no_ns_150` · 禁断 · 无食药 · 非专 · 1.5×）**：第 1 回离线 Bellman DP（`dp_optimal`）下，`SirenCraft 2-ply` 标准 7 题金星率 **78.7%** / 3 阶段超难 **10433 分**，`CraftZero v2 512` **78.7% / 11166 分**，`CraftZero v2 Pure Net` **77.0% / 10982 分**，`icexiv SH-Det 50ms` **71.5% / 10911 分**，`icexiv PUCT 20ms` **71.3% / 11460 分**，`icexiv Pure RL` **65.4% / 10724 分**，`Artisan Expert`（6/7）**47.6% / 8402 分**。
- **第 2 回原生调度 (v2) 逼近度**：顶配 `pen_fp_sp_175` 上 `icexiv PUCT 20ms` 原生任务调度（端到端模拟）标准 **100.0%**、超难 **16656 分**（达离线 DP 上限 16965 的 **98.2%**）；主档 `pen_no_ns_150` 达 **68.6% / 10917 分**（达理论上限的 **95.3%**），全部 16 档超 GCD 折损均为 `0.000s`。
- **16 档配装提升优先级**：在 5 家代表性高难求解器上，**禁断**（`+29.4 pp / +5658 分`）与**食药**（`+20.8 pp / +3569 分`）是最大的两项属性杠杆，其次为**专家证**（`+9.3 pp / +1189 分`）与 **1.75× 主手**（`+4.4 pp / +1707 分`，在三阶段超难上 1.75× 红球倍率收益高于专家证）；无食药吃紧档位开启专家证的金星率收益明显高于满食药档位。
- **完整数据与图表**：15 家求解器明细、逐任务热力图、充能策略消融、16 档配装速查格、配装升级阶梯图与 `prepare_timeout` 统计见 **[docs/reports/cosmic-mission.md](docs/reports/cosmic-mission.md)**。

![宇宙探索两回核心对比](viz/cosmic_charts/fig_c1_two_pass_comparison.png)

## 文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| [docs/reports/single-craft.md](docs/reports/single-craft.md) | 常规单炉 45 题完整评测报告（含核心结论、22 求解器总榜、统计检验与 9 张图表） |
| [docs/reports/cosmic-mission.md](docs/reports/cosmic-mission.md) | 宇宙探索任务两回评测报告（含核心结论、标准 7 题、3 阶段超难、16 档配装速查与 6 张图表） |
| [docs/evaluation.md](docs/evaluation.md) | 评测方案与方法说明：常规单炉 45 题、宇宙探索两回体系、国服 7.55 计分、16 档配装与核绑定调度 |
| [docs/adding-a-solver.md](docs/adding-a-solver.md) | 如何接入新求解器：NDJSON 协议流程、Python 最小模板、Protocol v2 任务上下文与冒烟验证 |
| [protocol/SPEC.md](protocol/SPEC.md) | NDJSON 通信协议规范（v1 单炉 + v2 宇宙任务扩展、CLI 约定与输出结构） |
| [dataset/DATASET_REPORT.md](dataset/DATASET_REPORT.md) | 配方与任务数据集说明、EXD 来源核验与属性档位明细 |
| [viz/dashboard.html](viz/dashboard.html) | 常规单炉交互式离线看板（单文件，可直接在浏览器打开） |

结构化数据表位于 `results/tables/`（常规单炉：[overall_summary.csv](results/tables/overall_summary.csv) ｜ [by_zone_target_success.csv](results/tables/by_zone_target_success.csv) ｜ [per_recipe_matrix.csv](results/tables/per_recipe_matrix.csv) ｜ [statistical_tests.csv](results/tables/statistical_tests.csv) ｜ [orb_sensitivity.csv](results/tables/orb_sensitivity.csv)）与 `results/cosmic_tables/`（宇宙任务：[cosmic_two_pass_overview.csv](results/cosmic_tables/cosmic_two_pass_overview.csv) ｜ [cosmic_standard_7_summary.csv](results/cosmic_tables/cosmic_standard_7_summary.csv) ｜ [cosmic_timed_3_summary.csv](results/cosmic_tables/cosmic_timed_3_summary.csv) ｜ [cosmic_per_mission_detail.csv](results/cosmic_tables/cosmic_per_mission_detail.csv) ｜ [cosmic_pass1_policy_ablation.csv](results/cosmic_tables/cosmic_pass1_policy_ablation.csv) ｜ [cosmic_16tier_factor_effects.csv](results/cosmic_tables/cosmic_16tier_factor_effects.csv)）。

## 仓库目录结构

```text
.
├── docs/                  # 评测方案（evaluation.md）、接入指南（adding-a-solver.md）与完整报告（reports/）
│   └── reports/           # single-craft.md（常规单炉 45 题）与 cosmic-mission.md（宇宙探索两回）
├── protocol/              # NDJSON v1/v2 通信协议规范（SPEC.md）
├── dataset/               # 常规 45 题、宇宙 10 任务（14 配方）、16 档装备组件 JSON 及校验/构建脚本
├── runner/                # Rust 评测引擎（单炉、宇宙扫测、离线 Bellman DP、在线任务与 /proc 采样）
├── adapters/              # 各求解器 NDJSON 适配器与冒烟脚本
├── solvers/               # 上游仓库与权重锁定清单（manifest.json）、调研记录与独立冒烟脚本
├── scripts/               # 拉取、构建、核绑定校准、L1/L2/L3 批量编排与结果脱敏脚本
├── results/tables/        # 常规单炉汇总与统计 CSV
├── results/cosmic_tables/ # 宇宙探索任务汇总与 16 档因子效应 CSV
└── viz/                   # 共享视觉主题（theme.py）、常规与宇宙报告/图表生成脚本、图表文件与离线看板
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
python3 scripts/calibrate_core_pinning.py --max-cores 12 --solvers icexiv-sh-det-50ms,craftimizer-step-50ms,craftzero-v2-512
```

### 3. 常规单炉评测（45 题）与出图

```bash
# 主基准（22 求解器 × 45 配方，30 普通 / 200 高难，dataset 球色）-> results/final/
python3 scripts/run_benchmark_suite.py --suite main

# 社区球色敏感性对照（11 求解器 × 45 配方，community 权重）-> results/sensitivity_community/
python3 scripts/run_benchmark_suite.py --suite community

# 7.55 水道 200 局高精对照（8 求解器 × dataset/community）-> results/waterway_200ep/
python3 scripts/run_benchmark_suite.py --suite waterway200

# 生成常规 9 张 SVG/PNG 图表、5 份 CSV、docs/reports/single-craft.md 与 viz/dashboard.html
python3 viz/generate_all.py
```

单求解器单炉直跑示例：

```bash
./runner/target/release/bench-runner \
  --mode single \
  --dataset dataset/recipes_2x_to_7x.json \
  --profile era_bis \
  --episodes-normal 30 --episodes-expert 200 \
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

#### 第 2 回：原生调度 (v2)（原生任务调度·端到端模拟）

```bash
# 批量编排（4 组原生 Protocol v2 配置，支持 --profile-set core3|core4|full16）
python3 scripts/run_cosmic_pass2_native.py --profile-set core4 --dry-run
python3 scripts/run_cosmic_pass2_native.py --profile-set full16 --episodes 30 --timings standard_live

# 单求解器直跑原生任务调度模拟器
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

`viz/generate_cosmic_report.py` 强制使用 `matplotlib` 的 `Agg` 后端，不依赖显示服务器，不会弹出 GUI 窗口，默认生成 `docs/reports/cosmic-mission.md`、6 份 CSV 与 6 张高清 PNG：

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

本仓库默认采用根目录 [LICENSE](LICENSE) 中的 **MIT License**；静态链接上游 AGPL-3.0 crate 的两个目录分别附带 GNU AGPL-3.0 协议文本：`adapters/bestcraft/`（[LICENSE](adapters/bestcraft/LICENSE)）与 `solvers/bestcraft/harness/`（[LICENSE](solvers/bestcraft/harness/LICENSE)）。各上游项目与权重协议详见 [solvers/manifest.json](solvers/manifest.json)。

配方与任务数值整理自 [XIVAPI v2](https://v2.xivapi.com/)、[GarlandTools](https://www.garlandtools.org/)、国服 7.55 EXD 数据与社区实测球色分布，不含任何游戏二进制、贴图或音频资源。

FINAL FANTASY is a registered trademark of Square Enix Holdings Co., Ltd.  
FINAL FANTASY XIV © SQUARE ENIX. 本项目为独立非官方基准测试工具，与 Square Enix 无任何隶属或背书关系。
