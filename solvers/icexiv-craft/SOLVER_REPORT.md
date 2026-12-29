# icexiv-craft 上游求解器调研报告

> 注：本文为上游求解器技术说明；实际统一接入实现与 `6b0e8f1` 主基准评测结果见根目录 [REPORT.md](../../REPORT.md)、[protocol/SPEC.md](../../protocol/SPEC.md) 与 [adapters/icexiv-craft/](../../adapters/icexiv-craft/)。

本报告基于对 `icexiv-craft`（默认仓内路径 `solvers/icexiv-craft/repo`，可通过 `ICEXIV_CRAFT_DIR` 覆盖，当前锁定 `main @ 6b0e8f1140324e664f636beb4e23e4dc4817a7ad`）的只读源码分析与离线配方快照解析完成。

---

## 一、仓库结构与核心 Crate 分层

`icexiv-craft` 是一个纯 Rust（`#![forbid(unsafe_code)]`，Rust edition 2024）Workspace，核心求解链路按依赖自底向上拆为 4 个库 crate 与 2 个可执行程序：

| 组件 | 路径 | 职责与依赖特征 |
| :--- | :--- | :--- |
| `craft-sim` | `crates/craft-sim` | 纯 FF14 制作物理模拟器、38 动作规则、11 种可观测状态球（含 `Robust` 强韧，`Robust -> Sturdy` 100% 确定性转移）与实机校准转移模型（`StandardMarkov` / `ExpertMarkov`）、48 个 EXD 非标准 `ConditionsFlag` 表、统一四维效用函数与工匠档案。仅依赖 `serde` / `serde_json`，无 RL/GUI 依赖。 |
| `craft-rl` | `crates/craft-rl` | `ICXV`（abi=1，FP16）权重解析与校验、128 维物理不变特征编码、零堆分配栈上运行时多 ISA SIMD 自动派发（`pulp`）ResMLP 前向推理、显式 Chance-Node DAG 搜索与置换表（TT）、跨步搜索树复用、MIT 独立纯进展完工预言机 `ProgressFinishOracle`、在线求解器 `ExpertOnlineSolver`（`RlPuct` / `RlShDet` / `PureRl` / `HeuristicMcts`）与 `ModelManifest` 校验。 |
| `rl-models` | `crates/rl-models` | 远程模型清单拉取、双镜像（`cdn.icexiv.top` + GitHub Release）下载与 SHA-256 / 体积 / ABI 校验、基于 `mtime + size` 的权重探测与原子热切换（`RlWeightsWatcher`）。 |
| `craft-session` | `crates/craft-session` | 基于 `icexiv-data` 的 FFXIV SqPack 实时解码与离线 gzip 二进制快照（`recipes.icexiv.gz`）、按画面上限反查配方与等级同步计算、实时视觉状态追踪。 |
| `icexiv-craft-rl` | `apps/icexiv-craft-rl` | CPU RL 训练/评测 CLI，含 `train`、`eval`、`bench-solvers`、`perf-bench`、`export-recipes` 与 `model_manifest` 校验工具。 |
| `icexiv-craft-helper` + `local-api` | `apps/icexiv-craft-helper`, `crates/local-api` | egui 外部只读桌面助手与 `127.0.0.1` 只读 HTTP/WS 状态广播服务（`GET /v1/health`, `/v1/state`, `/v1/bindings`）。 |

---

## 二、正式模型权重与求解模式

### 2.1 模型权重清单

正式发布模型资产托管在 GitHub Release `model-v1`，由 `scripts/setup_solvers.sh` 拉取至 `solvers/icexiv-craft/weights/craft-rl-v1.icxv`：

| 权重文件 | 格式 | 网络维度 (`in / H / B / A / VH`) | 参数量 | 文件大小 | 校验和与覆盖范围 |
| :--- | :---: | :---: | ---: | ---: | :--- |
| `solvers/icexiv-craft/weights/craft-rl-v1.icxv` | `ICXV` abi=1 FP16 (`PreLnSiLU`) | `128 / 192 / 3 / 38 / 8` | 257,518 | 522,032 B (509.8 KiB) | 覆盖 2.x–7.x 全版本常规/秘籍/收藏品/专家高难/宇宙探索配方与完整 38 动作（含 `FinalAppraisal`、`TrainedEye`、`MaterialMiracle`、`StellarSteadyHand`）。SHA-256: `89c2706bff044cdb38f8a70aff5123ea63cb18fae8145d5271f05e482261bf3a`，FNV-1a: `0521ad1744f066ce`。 |

- 下载地址：`https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv`
- 推理使用 `pulp` 运行时 SIMD 自动派发（默认通用构建即支持 AVX-512 / AVX2 / NEON），无需编译期指定 `RUSTFLAGS="-C target-cpu=native"`；在 Ryzen 9 9950X3D2 实测单叶纯推理约 `6.11 μs`，适配器 `Pure RL` 单步均值约 `0.03–0.06 ms`。
- **与 `ICXV` abi=1 权重的兼容说明**：`craft-rl-v1.icxv` 的 128 维输入特征为 10 槽球色编码，在 `6b0e8f1` 中，神经网络编码器通过 `condition_index(CraftCondition::Robust) = 5` 将可观测 `Robust` 映射至 `Sturdy` 特征槽以保持权重兼容；同时模拟物理引擎与树搜索（`RlShDet` / `RlPuct` / `HeuristicMcts`）均精确执行 11 态 `Robust -> Sturdy (100%)` 转移与半耐久规则。

### 2.2 求解模式与核心组件

`craft-rl` 提供 4 种求解模式（带权重时默认支持 `RlShDet`、`RlPuct` 与 `PureRl`，无权重时回退 `HeuristicMcts`）：

1. **`RlShDet`（RL + Time-Adaptive Sequential Halving）**
   - 基于固定容量 Arena 上的显式 Chance-Node DAG 搜索与置换表（TT），支持单炉跨步搜索树复用；
   - 根节点对按先验排序的候选动作执行分阶段 Sequential Halving（`ICXV` 默认 `c_scale = 0.30`），内部决策节点采用 `DualPuct`；
   - 双轨无偏回传：`U_raw` 以 `gamma = 1.0` 无折扣回传，综合目标为 `U_raw - λ(u) * E_steps`；支持固定模拟预算 `max_sims` 或墙钟时间预算 `budget_ms`。
2. **`RlPuct`（RL + 显式 Chance-Node DAG PUCT）**
   - 共享同一显式 Chance-Node DAG、置换表与跨步树复用基础设施，决策节点回传采用无最大化偏置的 `DecisionBackupMode::SampleMean`。
3. **`PureRl`（零搜索策略网络）**
   - 单次 ResMLP 前向推理（`Auto` 模式下最多 2 次：先以保守 `u` 探测胜率，再映射 `u_eff` 重算策略），在合法动作掩码与安全护栏下直接输出动作。
4. **`HeuristicMcts`（无权重对照）**
   - 纯手工规则价值/先验评估器 + Expecti-MCTS + 确定性斩杀收尾路径。

**核心搜索与安全组件**：
- **`ProgressFinishOracle`**：独立 MIT 纯进展完工预言机，仅使用最坏 `Normal` 球色下的 100% 确定性纯进展与续航动作（保留当前步球色与 `GoodOmen -> Good`）及拉格朗日上界，提供可行性判定（`can_finish`）、根节点与低余量安全动作掩码（`safe_action_mask`）以及达标后的确定性最短完工收尾序列（`find_min_step_finish_sequence`）。
- **多档目标预设（`CollectibleGoalMode`）**：支持 `MultiTier`（默认，保留收藏/宇宙探索三档阶梯权重）与 `TopTier`（最高档硬门槛）。
- **速度偏好调度（`SpeedPreferenceMode`）与步数上限**：默认 `Auto` 根据当前胜率与达标进度自适应调度步数惩罚系数 `λ(u)`；`ExpertSolverConfig::max_steps_limit` 默认为 `None`（不设人工步数截断）。

---

## 三、`craft-sim` 模拟器与配方数据覆盖

### 3.1 动作集合（38 个）与球色转移模型

- **完整 38 动作（与统一基准模拟器 1:1 对齐）**：
  - 作业类（8）：`MuscleMemory`, `BasicSynthesis`, `CarefulSynthesis`, `Groundwork`, `RapidSynthesis`, `IntensiveSynthesis`, `PrudentSynthesis`, `DelicateSynthesis`
  - 加工类（13）：`Reflect`, `BasicTouch`, `StandardTouch`, `AdvancedTouch`, `PrudentTouch`, `PreparatoryTouch`, `HastyTouch`, `DaringTouch`, `PreciseTouch`, `RefinedTouch`, `ByregotsBlessing`, `TrainedFinesse`, `TrainedEye`
  - Buff/续航类（11）：`Veneration`, `Innovation`, `GreatStrides`, `Manipulation`, `WasteNot`, `WasteNot2`, `MasterMend`, `ImmaculateMend`, `Observe`, `TricksOfTheTrade`, `FinalAppraisal`
  - 专精/绝技类（4）：`HeartAndSoul`, `CarefulObservation`, `TrainedPerfection`, `QuickInnovation`
  - 宇宙探索任务技（2）：`StellarSteadyHand`（Action ID `46843`）、`MaterialMiracle`（Action ID `41269`）
- **11 种可观测状态球（`CraftCondition`）**：`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`（强韧，本步耐久减半且下一步 100% 转为 `Sturdy`）。
- **3 种随机球色转移模型（`OrbTransitionModel`）**：
  1. `LegacyIid`：静态 i.i.d. 分布 + 确定性 `Excellent -> Poor`、`GoodOmen -> Good`、`Robust -> Sturdy`。
  2. `StandardMarkov`：常规 4 球精确转移（`Good -> Normal` 100%、`Excellent -> Poor` 100%、`Poor -> Normal` 100%，`Normal` 下抽 `{Normal, Good, Excellent}`）。
  3. `ExpertMarkov`：高难专家球色马尔可夫转移（常规步按配方 `ConditionWeights` 抽样；`GoodOmen -> Good` 100%、`Robust -> Sturdy` 100%，无隐状态）。
- **48 个非标准 `ConditionsFlag`**：完整收录 `rlvl 481..776` 全部 48 个非标准位掩码。

### 3.2 统一评测接入路径

`adapters/icexiv-craft/` 以独立薄 Rust crate 直接只读依赖 `solvers/icexiv-craft/repo/crates/{craft-sim,craft-rl}`，实现统一 NDJSON v1 `stdin/stdout` 逐步协议（单进程常驻、一次加载 `solvers/icexiv-craft/weights/craft-rl-v1.icxv`，可通过 `--weights` 或 `ICEXIV_CRAFT_WEIGHTS` 覆盖）：

- 支持 `--engine <pure-rl|sh-det|puct|heuristic>`、`--budget-ms`、`--max-sims`、`--threads`、`--speed-pref`、`--collectible-goal <multi-tier|top-tier>`、`--no-adaptive-time` 与 `--c-scale`；
- 单炉内复用同一 `ExpertOnlineSolver` 实例以启用跨步 DAG 树复用（`enable_tree_reuse: true`、`max_steps_limit: None`），跨局通过 `reset_search_cache()` 清空搜索树缓存，无跨局状态残留。

---

## 四、统一评测协议与数据集引用

- 统一评测协议规范：[protocol/SPEC.md](../../protocol/SPEC.md)
- 45 题 2.x–7.x 数据集说明：[dataset/DATASET_REPORT.md](../../dataset/DATASET_REPORT.md)
- 综合评测报告：[REPORT.md](../../REPORT.md)
