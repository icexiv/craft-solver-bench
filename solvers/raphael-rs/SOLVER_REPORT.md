# Raphael-RS 本地调研与实测报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/raphael-rs/](../../adapters/raphael-rs/)。

## 1. 环境与构建记录

- **仓库**：`https://github.com/KonaeAkira/raphael-rs`（浅克隆至 `repo/`，默认分支 `preview`，commit `f3a22ba`）
- **工具链**：NixOS Linux，`rustc 1.97.1` / `cargo 1.97.1`，高于项目 MSRV (`1.92.0`)，无需额外拉取 toolchain 或消耗 `/nix` 空间（`rust-toolchain.toml` 指定的 nightly 仅用于 Web/WASM GUI，Native CLI 使用 stable 即可）。
- **测试环境硬件**：Linux x86_64（16 核 32 线程），29 GiB 内存，GNU `time -v`。
- **NixOS 构建注意**：当前 shell 继承了 FHS wrapper 注入的 `NIX_LDFLAGS=-L/usr/lib -L/usr/lib32` 等变量，会导致 proc-macro build script 误链接 `/usr/lib/libc.so.6` 并报 `GLIBC_PRIVATE` 符号错误。构建前清除 `NIX_LDFLAGS` / `NIX_CFLAGS_LINK` / `NIX_CFLAGS_COMPILE` 即可正常编译。
- **构建命令与产物**（仅编译 `raphael-cli`，未编译 `raphael-gui`）：

```bash
cd solvers/raphael-rs/repo
env -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE \
  CARGO_TARGET_DIR=../target \
  cargo build --release --package raphael-cli
```

- Release（`opt-level=3`, `lto="fat"`, `codegen-units=1`）编译耗时 **18.11 s**。
- 产物路径：`target/release/raphael-cli`（9.0 MiB，版本 `0.2.2`）；`repo/` 占 17 MiB，`target/` 占 217 MiB。
- 复现脚本：`./smoke.sh`（默认 10 组用例，约 25 s，峰值 RSS ~1.94 GiB）；`./smoke.sh --stress` 额外运行 `37520` 全搜索高内存压力用例（峰值 RSS 6.82 GiB）。

---

## 2. 核心算法与关键选项

`raphael-solver` 是一个确定性静态宏的**精确最优求解器**。对所有能完成 100% 进展的宏，按词典序严格优化：
1. 品质（截断至 `max_quality`，越高越好）
2. 步数（越少越好）
3. 总耗时秒数（越短越好）

### 2.1 三段式搜索结构

1. **`QualityUbSolver`（CP 维度松弛 DP，求品质上界）**
   - 把耐久按最优回耐技能（`MasterMend` / `Manipulation` / `ImmaculateMend` 中最低的“每 5 耐久 CP 成本”）直接折算为 CP，并将 `Manipulation` 与 `TrainedPerfection` 的最大可省耐久一次性折成 CP、`MuscleMemory` 折成最大单次进展增量。
   - 按 `cp` 从小到大（步长 2）并行填表，状态键为 `(effects, compressed_unreliable_quality)`，每个状态保存一条 **`QualityCurve`**（按 30% base progress 量化、最多 1024 档，用 bitmask + 递增单调值数组紧凑存储“给定剩余进展需求时的最大可得品质”）。
   - `HeartAndSoul`（可通过 `TricksOfTheTrade` 回复 CP）、`QuickInnovation`（0 CP 0 耐久）和 `StellarSteadyHand` 剩余次数破坏了 CP 单调递减，因此按 `(heart_and_soul, quick_innovation)` 4 层 × `stellar_steady_hand_charges`（`0..=max_charges`）分层计算。

2. **`StepLbSolver`（步数维度松弛 DP，求满品步数下界）**
   - 仅当初始状态的 `quality_upper_bound >= max_quality`（即存在达到目标品质的可能）时才启用；若连满品都达不到，直接跳过。
   - 松弛掉 CP 限制（`cp = 1000`）并简化状态空间（`GreatStrides`/`WasteNot` 视为永不过期、`TrainedPerfection`/`QuickInnovation` 无限次、`Innovation`/`Veneration` 同激活时取较大值、关闭 `adversarial`），按剩余步数预算 `steps_budget` 逐层扩展并在主搜索需要更大步数预算时按需 `extend_precompute`。

3. **`MacroSolver`（批量并行 Best-First A* + Branch-and-Bound + SIMD Pareto 剪枝）**
   - `SearchQueue` 用 `SearchScore = (quality_upper_bound, !steps_lower_bound, !duration_lower_bound, !current_steps, !current_duration)` 打包为 `u64` 排序，每次弹出最高分数的整批节点并行展开（展开时仅存 8 字节 `SearchNode(parent_idx: 58bit, action: 6bit)`，从 `initial_state` 重放动作还原完整 `SimulationState` 以换取极低队列内存开销）。
   - 动作空间为 37 个 `ActionCombo`（将 `BasicTouch->StandardTouch->AdvancedTouch`、`Observe->AdvancedTouch`、`BasicTouch->RefinedTouch`、`HeartAndSoul+Precise/Intensive/Tricks` 打包为原子连击，从而消除中间连击状态）。
   - **`ParetoFront`**：按 `(progress, effects_key)` 分桶，桶内用 CP 二叉分裂树（叶上限 200）+ 128 位 `wide::u32x4` SIMD 掩码减法一次判定 4 维支配关系 `(cp, durability, quality, quality + unreliable_quality, 部分低位 effects)`，剔除被支配状态。
   - 一旦找到合法完工解，提升 `min_accepted_score` 并直接丢弃队列中所有更低分桶。

### 2.2 关键选项机制

| 选项 | 作用机制与代价 |
| --- | --- |
| `--adversarial` | 保底抗黑球（100% 稳定）。模拟最坏球序（利用游戏内 `Excellent -> Poor -> Normal` 至少间隔 3 步的规则），在未受 `AdversarialGuard`（前 1–2 步已打过品质技能或起手前 2 步）保护时按 `Poor`（0.5×）计算保底品质，并用 `unreliable_quality` 追踪相邻两步至多吃一次黑球的差额。会扩大 `QualityUbSolver` 状态数（约 2.5–3×）并显著降低可保底品质。 |
| `--backload-progress` | 一旦进展 > 0 就把 `special_quality_state` 置为 `Forbidden` 并清空品质类 Buff，强制“先推品质、最后集中推进展”（`DelicateSynthesis` 仍可作为最后一个品质+进展动作）。大幅压缩搜索空间（高难高 CP 场景可降内存 10–20×），代价是可能多 1–3 步或少少量品质。 |
| `--heart-and-soul` / `--quick-innovation` | 开启专精技能 `HeartAndSoul`（配合 `PreciseTouch`/`IntensiveSynthesis`/`TricksOfTheTrade`）与 `QuickInnovation`（不推进回合的 1 回合改革）。两者使 `QualityUbSolver` 变为 4 倍分层计算，状态数与内存通常增长 4–5×。 |
| `--stellar-steady-hand <N>` | 宇宙探索限定技能（CLI 端 `.min(3)` 截断，crate 内部为 `u8`）。开启 3 回合 +50% 成功率 Buff，使原本被禁用的 `RapidSynthesis` / `HastyTouch` / `DaringTouch` 达到 100% 成功率并解锁进入搜索；同时向 `Effects` 引入 `charges`、`duration` 和 `expedience` 三个维度，DP 状态数随 `N` 线性放大。 |
| `--custom-recipe` + `--override-base-increases` | 允许脱离内置配方表，直接输入任意 `max_progress / max_quality / max_durability / is_expert` 以及 `job_level / base_progress / base_quality`。 |

---

## 3. 实测结果与资源数据

以下数据来自运行 `./smoke.sh --stress`（32 线程默认配置，GNU `time -v` 实测）以及补充的 `37506` 宇宙稳手次数缩放测试：

| 用例 | 配方与选项 | 进展 / 品质 | 步数 / 耗时(s) | Wall (s) | CPU% | 峰值 RSS | `QUB` 状态 / `SLB` 状态 / 入队节点 |
| --- | --- | --- | --- | ---: | ---: | ---: | --- |
| `7.0_normal_35829_default` | 7.0 普通 35829 (4900/4800/620) | 6887/6600, 12022/12000 | 21 / 57s | 1.16 | 1973% | **472.8 MiB** | 0.93M / 1.29M / 19.13M |
| `7.0_normal_35829_backload` | 同上 + `--backload-progress` | 6653/6600, 12181/12000 | 23 / 62s | 0.91 | 2020% | **241.4 MiB** | 0.95M / 1.48M / 2.41M |
| `7.0_normal_35829_adversarial` | 同上 + `--adversarial` | 6649/6600, 11827/12000 | 34 / 97s | 3.40 | 2176% | **624.2 MiB** | 2.56M / 2.82M / 15.88M |
| `7.4_master_37839_lowcp_default` | 7.4 秘籍 37839 (5811/5461/649, 无初期) | 10100/10040, 12890/21200 | 26 / 71s | 1.84 | 2409% | **191.8 MiB** | 0.99M / 0 / 6.21M |
| `7.4_master_37839_lowcp_specialist` | 同上 + `--heart-and-soul --quick-innovation` | 10101/10040, 14078/21200 | 30 / 82s | 11.30 | 1561% | **1007.9 MiB** | 4.19M / 0 / 48.67M |
| `7.4_master_37839_highcp_maxq` | 7.4 秘籍 37839 (5811/5576/776, initQ=5221) | 10147/10040, 21261/21200 | 27 / 74s | 4.12 | 1528% | **1985.5 MiB** | 1.20M / 1.89M / 129.55M |
| `7.x_cosmic_ex_37520_backload` | 宇宙高难 37520 (5855/5424/776) + backload | 9706/9700, 17345/17300 | 26 / 69s | 1.53 | 1633% | **323.8 MiB** | 1.21M / 1.66M / 6.64M |
| `7.x_cosmic_ex_37520_backload_ssh1` | 同上 + `--stellar-steady-hand 1` | 9710/9700, 17470/17300 | 22 / 58s | 2.29 | 2054% | **913.8 MiB** | 4.44M / 4.71M / 0.12M |
| `7.x_cosmic_ex_37520_full_stress` | 宇宙高难 37520 (5855/5424/776) 全搜索 | 9755/9700, 17705/17300 | 25 / 66s | 15.42 | 1296% | **6984.8 MiB** | 1.17M / 1.65M / **590.82M** |
| `7.55_waterway_expert_38246` | 7.55 损毁的水道部件 38246 (5855/5424/776) | 11375/11250, **16251/31520** | 32 / 88s | 0.60 | 2350% | **154.8 MiB** | 1.21M / 0 / 0.50M |
| `custom_recipe_override_waterway` | `--custom-recipe 776 11250 31520 60 1` + override | 11375/11250, **16251/31520** | 32 / 88s | 0.58 | 2338% | **154.5 MiB** | 1.21M / 0 / 0.50M |
| `5.41_ishgard_expert_34473_lv80` | 5.41 天穹街高难 34473 (Lv80, 2780/2780/620) | 5130/5059, **7298/15474** | 24 / 64s | 0.21 | 2238% | **72.2 MiB** | 0.84M / 0 / 0.05M |

补充测试：宇宙探索 `37506`（5855/5424/776）上 `--stellar-steady-hand` 次数缩放：
- `ssh=0`：0.31 s，**86.5 MiB**（QUB 0.66M / SLB 0.33M）
- `ssh=1`：0.82 s，**301.7 MiB**（QUB 2.11M / SLB 1.16M，3.5× 内存）
- `ssh=2`：1.21 s，**406.1 MiB**（QUB 3.29M / SLB 1.74M，4.7× 内存）
- `ssh=3`：1.66 s，**631.6 MiB**（QUB 4.34M / SLB 2.13M，7.3× 内存）

补充测试：`38246`（损毁的水道部件）开启专精 `--heart-and-soul --quick-innovation`：
- 2.31 s，**625.8 MiB**，品质仅提升至 **17662 / 31520（56.0%）**，仍远低于 31500 交货门槛。

### 内存随难度增长的规律

1. **最大内存炸点在“高 CP + 刚好能满品 + 未开 backload”**：`37520` 在 776 CP 下可以压线满品，此时 `StepLbSolver` 因松弛了 CP 与 Buff 时长，步数下界比真实最优步数偏松 1–2 步，导致大量 `(quality_ub = 17300, steps_lb)` 相同分数的中间状态涌入 `SearchQueue`。实测入队 **5.91 亿**个 8 字节 `SearchNode`（`processed_nodes = 2772 万`），峰值 RSS 飙到 **6.82 GiB**（而开启 `--backload-progress` 后直接降到 **323.8 MiB**，下降 21.6×，仅多 1 步）。
2. **达不到满品反而极省内存**：如 `38246`（154.8 MiB）和 `34473`（72.2 MiB），因为 `QualityUbSolver` 判定无法满品，直接跳过 `StepLbSolver` 且只需定位最高品质单峰，搜索队列极小。
3. **额外状态位造成乘法级 DP 膨胀**：`heart_and_soul + quick_innovation`（×4）、`adversarial`（×2.5–3）、`stellar_steady_hand`（每加 1 次约 +1–1.5M QUB 状态）会直接放大两个 DP 表体积；若与高 CP 全搜索叠加（参考 `raphael-solver/tests/00_edge_cases.rs` 的 `high_max_stellar_steady_hand_charges`：`ssh=4` 时 QUB 15.2M + SLB 20.2M + 入队 52.7M 节点），单次求解即可轻松突破数 GB 甚至 10+ GB 内存。
4. **多核利用率**：Rayon 并行度很高（32 线程下多数场景 CPU 占用 1500%–2400%），但在大队列分配/释放阶段（如 `37520` 全搜索）受内存带宽与桶锁竞争限制降至 ~1300%。

---

## 4. 支持边界与断崖点

### 4.1 配方与参数覆盖情况

| 类别 | 内置 `raphael-data` | 自定义参数输入 | 实际可用性 |
| --- | --- | --- | --- |
| 5.x / 6.x / 7.x 普通 & 秘籍配方 | 完整覆盖（含至 7.4/7.55 共 800 条 `RLVLS`） | 支持 `--custom-recipe` + `--override-base-increases` 或直接构造 `raphael_sim::Settings` | **强项**：可稳定求出全局确定性最优静态宏 |
| 5.x 天穹街高难（如 `34473`） | 仅存数值与 `is_expert: true`，**丢失 `ConditionsFlag`** | 数值可输入，球色分布无法输入 | **不可用**：静态宏满配仅 7298/15474（47.2%） |
| 7.55 损毁的水道高难（如 `38246`） | 同上，收录于 `recipes.rs`（rLvl 776） | 数值可输入，球色分布无法输入 | **不可用**：静态宏仅 16251/31520（51.6%），开专精也仅 17662/31520（56.0%），远低于 31500 门槛 |
| 7.x 宇宙探索（含 `StellarSteadyHand`） | 完整收录 `STELLAR_MISSIONS` 与稳手次数（如 `37520`, `37506`） | 支持 `--stellar-steady-hand`（CLI 上限截断 3，crate 支持 `u8`） | **部分强项**：数值足够用静态宏+宇宙稳手压线的任务表现极好（如 `37520` 22 步满品）；强依赖高难特球/仓促博弈的极难任务仍不适用 |

### 4.2 确定性静态宏的硬边界与断崖

1. **球色建模缺失**：`raphael_sim::Condition` 仅定义 4 种状态（`Normal` / `Good` / `Excellent` / `Poor`）；高难 6 种特殊球（`Centered` 安定、`Sturdy` 结实、`Pliant` 高效、`Malleable` 大进展、`Primed` 长持续、`GoodOmen` 好兆头）在模拟器、数据提取器与求解器中均不存在。`Recipe.is_expert` 在整个代码库中**唯一的作用就是禁用 `TrainedEye`**。
2. **非 100% 技能硬拒绝**：`RapidSynthesis`、`HastyTouch`、`DaringTouch` 在 `precondition` 中硬编码检查 `stellar_steady_hand() != 0`，否则直接返回 `ActionError::UnreliableAction`。高难核心技能 `CarefulObservation`（设计变动）未实现。
3. **不支持残局/在线续算**：`MacroSolver::solve` 写死了从 `SimulationState::new` 起步，无法从任意制作中状态（剩余耐久/CP/Buff/实时球色）在线求下一步动作；也不支持肝武/宇宙工具的 `Good 1.75×` 被动，也不支持多档收藏/宇宙三档期望效用目标。
4. **数值与接口硬限**：
   - `Settings` 的 `max_progress`、`max_quality`、`base_progress`、`base_quality`、`max_cp`、`max_durability` 均为 `u16`（上限 65535）。
   - `raphael-cli` 在 `NoSolution` 时直接 `panic!`（退出码 101），且强制 `allow_non_max_quality_solutions = true`；无法通过 CLI 参数设置超时或内存上限。
   - CLI 下 `--stellar-steady-hand` 会执行 `.min(3)`，而游戏内已有 4 次稳手场景（见 `raphael-solver` 单元测试 `high_max_stellar_steady_hand_charges`）。

---

## 5. 接入统一题目源的胶水方案

结合 `icexiv-craft` 的统一题目规格（`ExpertRecipeSpec`），提供两条接入路径，**基准评测推荐优先用 Rust crate 直连，快速脚本对比可用 CLI 封装**。

### 5.1 方案 A：Rust crate 直接接入（推荐）

直接通过 path dependency 引入 `raphael-sim` 和 `raphael-solver`（零 `raphael-data` / `raphael-gui` 依赖，免进程启动开销）：

- **输入映射（`ExpertRecipeSpec` -> `raphael_solver::SolverSettings`）**：
  - `max_progress`, `max_quality`（有 `target_quality` 时取 `target_quality.saturating_sub(initial_quality)`）, `max_durability`, `base_progress`, `base_quality`, `max_cp` -> `u16::try_from(...)`
  - `job_level` -> `job_level`
  - `stellar_steady_hand_charges` -> `stellar_steady_hand_charges`（不截断）
  - `allowed_actions`：从 `ActionMask::all()` 出发，按 `manipulation_unlocked`、`specialist`（控制 `HeartAndSoul` + `QuickInnovation`）、`is_expert || job_level < recipe_job_level + 10`（控制 `TrainedEye`）移位剔除。
  - **显式丢弃并标记为不支持的字段**：`conditions`（非标准 `ConditionsFlag`）、`splendorous_good_bonus`、`quality_tiers` / `utility_weights`（多档效用）、`CarefulObservation`。
- **运行时控制**：
  - 通过 `AtomicFlag` 挂独立定时器线程实现硬超时中断（返回 `SolverException::Interrupted`），避免高难满品全搜索卡死或 OOM。
  - 在评测 harness 中同时记录 `backload_progress = false`（精确最优基线）与 `backload_progress = true`（低内存工程模式），并通过 `solver.runtime_stats()` 直接采样节点数与 DP 状态数。
- **输出映射**：
  - 将返回的 `Vec<raphael_sim::Action>` 逐一映射到 `icexiv_craft::ExpertAction`（34 个通用/专精/宇宙动作完全 1:1 对应；`raphael_sim::Action::TrainedEye` 单独处理或在高难基准中已禁用），再送入统一模拟器（`icexiv-craft::craft-sim`）做多随机种子回放评测（含普通球序与高难特球序下的真实成功率、平均品质、档位达成率）。

### 5.2 方案 B：CLI 胶水调用（适合零编译跨语言 benchmark 脚本）

无需写 Rust 代码即可直接用 `target/release/raphael-cli` 喂任意自定义题目：

```bash
target/release/raphael-cli solve \
  --custom-recipe <RLVL> <MAX_PROGRESS> <MAX_QUALITY> <MAX_DURABILITY> <IS_EXPERT_0_OR_1> \
  --override-base-increases <JOB_LEVEL> <BASE_PROGRESS> <BASE_QUALITY> \
  --stats 0 0 <MAX_CP> \
  --level <JOB_LEVEL> \
  [--manipulation] [--heart-and-soul --quick-innovation] \
  [--stellar-steady-hand <0..3>] [--initial-quality <IQ>] [--target-quality <TQ>] \
  [--adversarial] [--backload-progress] [--threads <N>] \
  --output-variables final_quality steps duration actions action_ids \
  --output-field-separator $'\t'
```

- **解析注意点**：
  - `actions` 和 `action_ids` 字段虽然未在 `--help` 中完整写明（`action_ids` 在源码 `solve.rs:344` 可用），但输出均带双引号包装（如 `"[Reflect, ...]"`），配合 `--output-field-separator $'\t'` 可稳定切列解析。
  - 外层脚本必须用 `timeout`（以及必要时的 `systemd-run --scope -p MemoryMax=...`）兜底，并将非零退出码（尤其 exit 101 `Failed to solve`）归类为 `NoSolution`。
