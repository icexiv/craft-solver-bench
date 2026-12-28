# BestCraft (`Tnze/ffxiv-best-craft`) 原生求解器调研与实测报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/bestcraft/](../../adapters/bestcraft/)。

## 1. 版本与构建信息

- **仓库**：`https://github.com/Tnze/ffxiv-best-craft`（浅克隆至 `repo/`，commit `28a119f886995e0bf2dffe65d6faa81c41cb6b27`，2026-10-04）
- **核心库**：`repo/src-libs`（crate 名 `app-libs`，Rust edition 2024，**AGPL-3.0-or-later**）
- **底层模拟器**：`ffxiv-crafting v7.4.5`（crates.io，MIT）
- **多维数组依赖**：`micro_ndarray v0.6.1`
- **内嵌 Raphael 版本（仅记录，不重复评测）**：`raphael-solver` / `raphael-sim` 锁定在 `KonaeAkira/raphael-rs` `tag = v0.28.6`（commit `411168605989d573d89f2d71c01acac9f099e55a`），`src-libs/src/solver/raphael.rs` 封装了 `MacroSolver` 并映射了含 `StellarSteadyHand` 在内的 35 个技能。
- **测试环境**：Linux x86_64（NixOS），AMD Ryzen 9 9950X3D2（16 核 32 线程），29 GiB 物理内存，`rustc 1.97.1` / `cargo 1.97.1`，GNU Time 1.10。

### 无头构建与跑通说明

- `harness/` 为独立的最小无头 Rust CLI（`bestcraft-cli`），仅通过 `path = "../repo/src-libs"` 依赖 `app-libs`，不编译 Tauri GUI 或 WASM 目标；所有构建产物位于 `target/`（通过 `CARGO_TARGET_DIR` 隔离）。
- **编译注意项**：
  1. `repo/src-libs/Cargo.toml` 使用了 `serde = { workspace = true }`，Cargo 会解析父工作区 `repo/Cargo.toml` 及其成员 `src-wasm/Cargo.toml`；后者声明了 `cargo-features = ["per-package-target"]`，因此在 stable Rust 上需要设置 `RUSTC_BOOTSTRAP=1` 才能解析工作区清单。
  2. 在 NixOS FHS 包装环境下，需 `unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE LD_LIBRARY_PATH`，避免 proc-macro / build-script 误链接 `/usr/lib/libc.so.6`。
- **构建产物**：`target/release/bestcraft-cli`（release + LTO，694 KiB，干净编译 5.86s）。
- **一键复现**：执行 `./smoke.sh`，完整 GNU `time -v` 原始日志输出至 `smoke_results.log`。

---

## 2. 三种原生求解器算法与实现细节

### 2.1 深度优先搜索（`depth_first_search_solver.rs`）

- **接口**：`solve(status: Status, maximum_depth: usize, specialist: bool) -> Vec<Actions>`
- **算法**：固定深度上限 `maximum_depth` 的朴素暴力搜索，动作池为 `ACTION_LIST`（32 个技能）。目标按 `Score` 字典序最大化 `(progress, quality, -steps)`。
  - 原生端使用显式栈 + 机会式多线程：用 `AtomicUsize`（初值 `num_cpus - 1`）控制并发数，每当有空闲槽位就在未完成节点直接 `std::thread::spawn` 一个新 OS 线程。
  - WASM 端退化为单线程递归。
- **源码实测发现的 4 个缺陷**：
  1. **原始 OS 线程风暴**：没有线程池，子线程结束后归还计数，父节点继续循环 `std::thread::spawn` 并把所有 `JoinHandle` 堆在局部 `Vec` 里直到最后统一 `join`。32 核下 `depth=6` 导致内核态 `System time` 高达 **61.79s**（用户态仅 19.66s），峰值 RSS 飙到 **1.56 GiB**。
  2. **子线程错误剪枝导致非确定性丢解**：子线程入口初始化 `let mut best_score = Score::from(&status);`（第 36 行），循环内剪枝条件为 `best_score.quality != new_s.recipe.quality || best_score.steps >= new_s.step as u16`（第 55 行）。如果某个子线程恰好在 `TrainedEye`（已满品质，`step = 1`）之后被 spawn，其 `best_score.quality == recipe.quality` 且 `best_score.steps == 1`，导致所有深度 `>= 2` 的子节点被立刻剪光。实测同一输入 `dfs-lv80-d3` 两次运行分别得到 `trained_eye -> basic_synthesis -> groundwork`（100% HQ）和 `reflect -> groundwork -> delicate_synthesis`（12% HQ）。
  3. **`FinalAppraisal` 过滤条件写反**：第 48 行 `!matches!(next_action, Actions::FinalAppraisal if status.buffs.final_appraisal == 0)` 导致无 Buff 时禁止释放「最终确认」，实际上在初始状态下永远不可用。
  4. **`QuickInnovation` 未受 `specialist` 开关控制**：只对 `HeartAndSoul` 检查了 `specialist`，导致 `specialist=false` 时仍会选出「快速改革」（实测 `dfs-lv80-d4` 产出 `quick_innovation -> trained_eye -> basic_synthesis -> groundwork`）。

### 2.2 普通推进 / 不推品质求解器（`normal_progress_solver.rs`）

- **接口**：`solve(status: Status, maximum_depth: usize, specialist: bool) -> Vec<Actions>`（Tauri 中叫 `nq_solve`）
- **算法**：单线程纯递归 DFS，动作池为 `SKILL_LIST`（18 个技能），找满足 `progress == difficulty` 的最少步数序列；未找到返回空 `Vec`。
- **限制与实现问题**：
  - 无记忆化、无迭代加深、无最优步数剪枝：即便在第 1 个分支就找到 4 步解，仍会穷尽整棵树直到 `maximum_depth`。
  - 有效分支因子约 11–12，每加 1 层深度耗时增长 ~11–12 倍（实测 `rlv=740`：`d5` 7.3ms → `d6` 78.6ms → `d7` 933.2ms），但内存极低（峰值 RSS 恒定 ~2.2–2.5 MiB）。
  - `SKILL_LIST` 中混入了纯品质技能 `TrainedEye`（250 CP、0 进展）和 `TrainedFinesse`（需 10 层内静），白白增加分支数。

### 2.3 闲静 DP 求解器（`reflect_solver.rs`）

- **接口**：`solve(status: Status, use_manipulation: bool, use_waste_not: usize, use_observe: bool) -> Vec<Actions>`
- **算法**：将生产强行拆分为两个串行阶段的自顶向下记忆化 DP，不允许加工与作业交叉：
  1. **品质阶段（`QualitySolver`）**：动作池 `TOUCH_SKILLS`（17 个技能），最大化可获得的品质增量（次选步数更少），转移时调用 `ProgressSolver::inner_read(&new_s)` 检查剩余 `(durability, cp, buffs)` 是否足够推满剩余进展。
  2. **进展阶段（`ProgressSolver`）**：动作池 `SYNTH_SKILLS`（12 个技能），最大化可推进展。
  - `solve()` 先从初始状态跑一遍 `read_all(&status)`，若首步允许「闲静」则再跑一遍 `Reflect` 后的 `read_all(&s)`（复用同一张 DP 表），按 `Score` 取优。
  - 注意：`TOUCH_SKILLS` 中**不含** `DelicateSynthesis`、`MuscleMemory`、`HeartAndSoul`、`QuickInnovation`、`TrainedEye`；`SYNTH_SKILLS` 中**不含** `Manipulation` 和 `MastersMend`（尽管 `ProgressSolver` 的数组维度里有 `manipulation`，它只能继承品质阶段残留的掌握层数，不能在进展阶段新开掌握）。
  - 无法原生处理「坚信」起手（需 先进展 → 品质 → 进展 三段式），桌面端只能让用户手打坚信起手到差一步完工后再挂 `QualitySolver` 追算。

#### 内存占用机制（为何 README 推荐 16 GiB 内存）

`QualitySolver::new` 和 `ProgressSolver::new` 在初始化时直接调用 `std::alloc::alloc_zeroed` 一次性分配两张**稠密多维扁平数组**：

- 结构体实测大小：`size_of::<Actions>() == 1`，`size_of::<Option<Actions>>() == 1`（枚举从 `= 1` 起利用 niche 优化，零字节即 `None`），`size_of::<Status>() == 96`。
- 单个 DP 槽位 `SolverSlot<T>`：
  - `QualitySolver` 使用 `SolverSlot<u32>` = `u32(4) + u16(2) + Option<Actions>(1) + bool(1)` = **8 字节**。
  - `ProgressSolver` 使用 `SolverSlot<u16>` = `u16(2) + u16(2) + Option<Actions>(1) + bool(1)` = **6 字节**。
- **9 维品质表精确字节数**（占总内存 ~99.2%）：
  ```text
  Q_dims = [
      4,                      // combo: None / Observed / BasicTouched / StandardTouched
      11,                     // inner_quiet: 0..=10
      5,                      // innovation: 0..=4
      4,                      // great_strides: 0..=3
      mn * 8 + 1,             // manipulation: 1 (关) 或 9 (开)
      wn_passed + 1,          // waste_not: 实际为 use_waste_not + 2（见下方 +1 冗余）
      3,                      // trained_perfection: 固定 3（仅用 0/1，浪费 50%）
      du / 5 + 1,             // durability / 5
      cp + 1,                 // craft_points: 0..=max_cp
  ]
  Q_bytes = 21,120 × (mn * 8 + 1) × (use_waste_not + 2) × (du / 5 + 1) × (cp + 1)
  ```
- **7 维进展表精确字节数**（占总内存 ~0.8%）：
  ```text
  P_dims  = [obz + 1, 5, mn * 8 + 1, use_waste_not + 2, 3, du / 5 + 1, cp + 1]
  P_bytes = 90 × (obz + 1) × (mn * 8 + 1) × (use_waste_not + 2) × (du / 5 + 1) × (cp + 1)
  ```
- **三处放大内存的实现细节**：
  1. `reflect_solver::solve()` 第 30 行传给 `QualitySolver::new` 的是 `(0 + 1).max(use_waste_not + 1)`，而 `QualitySolver::new` 内部又 `+ 1`：导致关闭俭约（`use_waste_not = 0`）时仍分配 `wn_dim = 2`（翻倍），开启长期俭约（`8`）时分配 `wn_dim = 10`；Tauri 桌面端 `create_solver` 更是直接硬编码 `8 + 1`（`wn_dim = 10`）。
  2. `trained_perfection` 维度写死为 `3`，但运行时只出现 `0` 和 `1`，白白多占 50% 内存。
  3. **`QualitySolver::read()` 强行触发大面积缺页提交**：因为 DP 状态里不含当前品质，为了寻找“在满足剩余品质需求 `max_addon` 下步数更少”的方案，`read()` 在每一步都遍历 `for cp in 0..=s.craft_points { for du in 1..=s.durability { self.inner_read(&new_s); } }`。这导致即使在 Linux 惰性分页下，也会把全表 12%–22%（Lv90/99）甚至 ~45%（Lv100，触发 `tp=1` 切片）的虚拟页真正提交为物理 RSS。
- **典型高配参数下的虚拟分配量**：

| 参数 (`du`, `cp`, `mn`, `wn`, `obz`) | 品质表 Q | 进展表 P | 合计虚拟分配 |
| :--- | ---: | ---: | ---: |
| `du=40, cp=250, mn=F, wn=0, obz=F` | 91.00 MiB | 0.39 MiB | **91.39 MiB** |
| `du=70, cp=650, mn=F, wn=0, obz=T` | 393.37 MiB | 3.35 MiB | **396.72 MiB** |
| `du=70, cp=650, mn=F, wn=8, obz=T` | 1,966.83 MiB | 16.76 MiB | **1.94 GiB** |
| `du=70, cp=650, mn=T, wn=0, obz=T` | 3,540.29 MiB | 30.17 MiB | **3.49 GiB** |
| `du=70, cp=650, mn=T, wn=8, obz=T` | 17,701.45 MiB | 150.86 MiB | **17.43 GiB** |
| `du=70, cp=700, mn=T, wn=8, obz=T` | 19,061.00 MiB | 162.45 MiB | **18.77 GiB** |
| `du=80, cp=750, mn=T, wn=8, obz=T` | 23,143.30 MiB | 197.24 MiB | **22.79 GiB** |

这就是 README 要求最低 8 GiB / 推荐 16 GiB 内存、以及 Web/WASM 版（`--max-memory=4GiB`）在 `DpSolver.vue` 中直接禁用「掌握」「俭约」「坚信」复选框的直接原因。

#### 实测暴露的 100 级严重缺陷（`TrainedPerfection` 缺失已用标记）

- `QualitySolver::get()` 和 `ProgressSolver::get()` 只把 `s.buffs.trained_perfection`（当前是否激活，0/1）编入数组索引，**完全遗漏了 `s.limits.trained_perfection_used`（本炉是否已用过，0/1）**。
- 当工匠等级 `== 100`（解锁「工匠的绝技」）时：DP 表在 `tp=0` 槽位记录了“在此释放 `TrainedPerfection` 最优”。实际推演 `read_all()` 在用过并消耗掉绝技后，`buffs.trained_perfection` 回到 `0` 但 `limits.trained_perfection_used` 为 `1`；`read()` 再次命中同一 `tp=0` 槽位并推荐第二次 `TrainedPerfection`，`Solver::read_all()` 检查 `is_action_allowed` 报 `TrainedPerfectionUsed` 后**直接 `break` 中断**，导致所有 100 级测试全部返回半截失败手法（`completed=false`）。
- 将工匠等级降到 `90` 或 `99`（未解锁绝技）后，全部案例立刻正常 100% 完工。
- 另有两处边界问题：若状态球为 `Condition::Primed`（长持续，Buff +2 回合），`innovation=6` / `great_strides=5` / `manipulation=10` 会直接触发数组越界 panic；`solve()` 第 48 行将已拼接首步 `Reflect` 的 `result2` 传给已执行过 `Reflect` 的状态 `s` 做 `simulate`（仅靠 `simulate` 静默忽略非法技能才没影响结果）。

---

## 3. 实测资源数据（GNU `time -v`）

以下数据均来自本机 release 模式运行 `./smoke.sh` 及补充深度梯度测试（原始日志见 `smoke_results.log`）。

### 3.1 DFS 与 NQ（普通推进）

| 求解器 | 样本 | 参数 | 耗时 (ms) | User / Sys (s) | CPU% | 峰值 RSS | 结果 |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `dfs` | Lv80 `rlv=517` (Lv100 工匠) | `depth=3` | 12.89 | 0.01 / 0.04 | 492% | 2.05 MiB | 完工 3 步，12% HQ（竞态丢掉神速；另一次运行 15.25ms 得 100% HQ） |
| `dfs` | Lv80 `rlv=517` (Lv100 工匠) | `depth=4` | 87.96 | 0.07 / 0.37 | 509% | 9.14 MiB | 完工 4 步，100% HQ（`specialist=false` 仍误用 `quick_innovation`） |
| `dfs` | 7.x 3星 `rlv=740` (9000/18700/70) | `depth=5` | 605.18 | 0.87 / 2.46 | 550% | 74.71 MiB | 未完工（6520/9000），仅 5 步且内核态占 74% |
| `dfs` | 7.x 3星 `rlv=740` (9000/18700/70) | `depth=6` | 15,771.97 | 19.66 / 61.79 | 516% | **1,601.39 MiB** | 未完工（6520/9000），原始线程频繁创建导致 1.56 GiB RSS 与 61.8s 内核耗时 |
| `nq` | 7.0 0星 `rlv=690` (6600/12000/80) | `depth=5` | 6.23 | 0.00 / 0.00 | 100% | 2.15 MiB | 未完工（需 6 步） |
| `nq` | 7.0 0星 `rlv=690` (6600/12000/80) | `depth=6` | 77.32 | 0.07 / 0.00 | 100% | 2.15 MiB | **完工 6 步**（`muscle_memory -> veneration -> careful -> 3x groundwork`） |
| `nq` | 7.x 3星 `rlv=740` (9000/18700/70) | `depth=6` | 77.05 | 0.07 / 0.00 | 100% | 2.31 MiB | 未完工（6 步内无解） |
| `nq` | 7.x 3星 `rlv=740` (9000/18700/70) | `depth=7` | 933.17 | 0.93 / 0.00 | 99% | 2.14 MiB | 未完工（7 步内无解，耗时较 `d6` 扩大 12.1×） |

### 3.2 闲静 DP（`reflect_solver`）内存随参数增长实测

为安全控制宿主内存（避免同时开启 `mn=true, wn=8` + 70 耐久高 CP 触发 17–23 GiB 分配），按 `du / cp / mn / wn / level` 分梯度实测如下：

| 样本与等级 | `du` / `cp` | `mn` / `wn` / `obz` | 理论虚拟分配 | 实测峰值 RSS | RSS / 虚拟 | 耗时 (ms) | CPU% | 步数与结果 |
| :--- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | :--- |
| Lv90 `rlv=560` 半耐久 | 40 / 300 | F / 0 / F | 109.59 MiB | 25.11 MiB | 22.9% | 26.36 | 96% | 12 步，完工 100% HQ |
| Lv90 `rlv=580` 6.x 2星 | 70 / 500 | F / 0 / T | 305.31 MiB | 64.66 MiB | 21.2% | 145.72 | 99% | 22 步，完工 91% HQ |
| Lv90 `rlv=580` 6.x 2星 | 70 / 600 | F / 0 / T | 366.25 MiB | 79.14 MiB | 21.6% | 207.68 | 99% | 23 步，完工 100% HQ |
| Lv90 `rlv=580` 6.x 2星 | 70 / 600 | F / 8 / T | 1,831.24 MiB | 295.87 MiB | 16.2% | 1,764.79 | 99% | 20 步，完工 100% HQ |
| Lv90 `rlv=580` 6.x 2星 | 70 / 600 | T / 0 / T | 3,296.23 MiB | 410.39 MiB | 12.5% | 2,529.01 | 99% | 23 步，完工 100% HQ |
| Lv90 `rlv=580` 6.x 2星 | 70 / 400 | T / 4 / F | 6,570.07 MiB | 542.14 MiB | 8.3% | 1,259.74 | 99% | 16 步，完工 28% HQ |
| Lv99 `rlv=690` 7.0 0星 | 80 / 600 | F / 0 / T | 415.08 MiB | 103.26 MiB | 24.9% | 462.64 | 99% | 23 步，完工 100% HQ |
| Lv100 `rlv=740` 7.x 3星 | 70 / 650 | F / 0 / T | 396.72 MiB | **178.35 MiB** | **45.0%** | 914.20 | 99% | 11 步中断（**未完工**，`TrainedPerfection` 缺陷） |
| 7.55 水道 `rlv=776` (Lv99 规避) | 60 / 650 | F / 0 / T | 343.82 MiB | 77.89 MiB | 22.7% | 216.38 | 99% | 28 步，完工但品质仅 **8,760 / 31,520**（7% HQ） |

**规律小结**：
- `reflect_solver` 严格单线程（~99% CPU），虚拟分配量与 `(mn*8+1) × (wn+2) × (du/5+1) × (cp+1)` 精确成线性正比。
- Linux 惰性分页下，Lv90/99 实际提交 RSS 约占虚拟分配的 8%–25%（因为 `tp=1,2` 与部分 buff 组合不可达）；但 Lv100 会额外触碰 `tp=1` 切片，RSS 占比翻倍至 ~45%（按此比例，开启 `mn=true, wn=8` 的 18–23 GiB 分配在 Lv100 下物理 RSS 可达 6–10 GiB，且 Windows 会按全额虚拟提交检查内存）。

---

## 4. 版本、配方支持边界与断崖点

必须严格区分 **底层模拟器（`ffxiv-crafting v7.4.5`）** 与 **三个原生求解器（`src-libs/src/solver/`）**：

| 场景 / 配方类别 | `ffxiv-crafting v7.4.5` 模拟器 | 原生求解器（DFS / NQ / Reflect DP） | 说明 |
| :--- | :--- | :--- | :--- |
| **5.x / 6.x / 7.0–7.4 普通配方** | 支持（内置 `rlv` 表覆盖至 `770`） | **部分支持** | `reflect_solver` 在 Lv≤99 可稳定产出 100% HQ 完整宏；Lv100 触发 `TrainedPerfection` 缺陷中断；DFS/NQ 仅限 ≤6 步短配方。 |
| **5.x 天穹街高难**（`rlv 481, 511–516`） | 内置表与 11 球枚举均有（但 `ConditionIterator` 权重硬编码全 0.1） | **不支持随机球** | 原生求解器全部假设全程静态球色（白球），且不搜索随机技能，无法利用高难球色。 |
| **6.x 高难**（`rlv 611, 621, 641–644`） | 内置表与 11 球枚举均有 | **不支持随机球** | 同上，仅能输出静态白球下限宏。 |
| **7.55 损毁的水道部件**（`rlv=776`, 11250/31520/60, flag=1523） | 内置 `data::recipe_level_table(776)` 为**占位行**（6600/12000/70, flag=15）；仅支持外部手动构造 `Recipe` + `Caches` | **不可用** | 即使外部注入真实数值并用 Lv99 规避绝技缺陷，白球 `reflect_solver` 仅能推到 8,760 / 31,520 品质（距目标差 72%）。 |
| **7.2–7.4 宇宙探索（WKS）** | 内置 `rlv 702–769` 含 1523/1491/1363 等 flag，支持 `Robust` 球与 7.4 `StellarSteadyHand` 技能 | **不支持** | 三个原生求解器的技能列表均**不含 `StellarSteadyHand`**，也无随机球/三档收藏效用建模。 |

### 不支持的技能、球色与机制清单

1. **所有原生求解器完全不支持的技能**：
   - 概率/随机球技能：`RapidSynthesis`（高速制作）、`HastyTouch`（仓促）、`DaringTouch`（冒进）、`CarefulObservation`（设计变动）。
   - 7.4 宇宙探索技能：`StellarSteadyHand`（宇宙稳手）。
   - 依赖红/彩球触发的技能（`PreciseTouch`、`IntensiveSynthesis`、`TricksOfTheTrade`）：虽在 DFS（及部分在 `ProgressSolver`）列表里，但因初始 `Normal` 状态在搜索中永不转移，实际均被 `is_action_allowed` 过滤（除非专心致志激活，而 `reflect_solver` 根本不含 `HeartAndSoul`）。
2. **`reflect_solver` 品质阶段额外缺失的技能**：`MuscleMemory`（坚信）、`DelicateSynthesis`（精密制作）、`HeartAndSoul`（专心致志）、`QuickInnovation`（快速改革）、`TrainedEye`（神速技巧）、`FinalAppraisal`（最终确认）。
3. **底层模拟器缺失的特性**：
   - 不支持肝武/宇宙工具主手被动（`splendorous_good_bonus`：高品质 1.75× 品质倍率，`Condition::touch_ratio()` 写死 `1.5`）。
   - `ConditionIterator` 对所有高难球（Centered/Sturdy/Pliant/Malleable/Primed/GoodOmen/Robust/Good）一律硬编码概率 `0.1`，不符合游戏真实分布。
   - `Caches::new` 与 `calc_synthesis`/`calc_touch` 使用 `f32` 中间转换，极端边界可能与游戏精确整数截断有 ±1 误差；`TrainedEye` 直接 `self.quality += self.recipe.quality` 未做上限截断，初品 > 0 时会导致 `high_quality_probability()` 返回 `None`。
4. **明确的性能与稳定性断崖点**：
   - **DFS**：`maximum_depth >= 6` 触发线程风暴与指数爆炸（`d6` 15.8s / 1.56 GiB RSS），无法用于常规 15–25 步满级配方。
   - **NQ**：`maximum_depth >= 7` 单线程进入秒级（`d7` 0.93s，`d8` 预计 >10s），无剪枝。
   - **Reflect DP**：
     - `mn=true && wn=8` 在 70–80 耐久、650–750 CP 下虚拟内存达 **17.4–22.8 GiB**，8 GiB 机器必 OOM / 猛吃 Swap；
     - `crafter_level == 100` 触发 `TrainedPerfection` 状态键缺失，稳定中断无解；
     - 初始球色为 `Condition::Primed` 会直接数组越界 panic。

---

## 5. 接入 `icexiv-craft` 统一题目源的胶水方案

### 5.1 进程隔离与许可证边界

`app-libs` 采用 **AGPL-3.0-or-later** 许可，而 `icexiv-craft` 为 **MIT**。评测框架不应把 `app-libs` 直接静态链接进 `icexiv-craft` 内部 crate，而应以独立子进程方式调用 `target/release/bestcraft-cli`（JSON 输入/输出，本目录 `harness/` 已实现 `--spec-json <file> --json` 原型，如 `harness/sample_waterway.json`）。

### 5.2 字段与动作映射

将 `icexiv-craft` 的 `ExpertRecipeSpec` 转为 `ffxiv_crafting::Status` 时，建议按以下规则映射：

| `ExpertRecipeSpec`（统一题目源） | `ffxiv_crafting::Status` 映射方式 | 注意事项 |
| :--- | :--- | :--- |
| `max_progress`, `max_durability` | `recipe.difficulty as u16`, `recipe.durability` | 若 `max_progress > 65535` 直接判 `unsupported`。 |
| `target_quality` / `max_quality` | `recipe.quality = target_quality.unwrap_or(max_quality)` | 原生求解器不支持多档收藏/连续效用权重，只能把单目标门槛映射为 `recipe.quality`。 |
| `base_progress`, `base_quality` | 构造 `Status::new` 后**直接覆盖** `status.caches = Caches { base_synth: base_progress as f32, base_touch: base_quality as f32 }` | 绕过 `ffxiv-crafting` 内置 `recipe_level_table` 缺失 7.55 数据（如 `rlv=776` 占位行）及 `f32` 公式漂移。 |
| `job_level`, `max_cp` | `attributes.level`, `attributes.craft_points` | 若要评测 `reflect_solver` 在 Lv100 配方的“理论静态上界”，需显式标注或用 `level = 99`（禁绝技）与 `level = 100`（原版复现缺陷）分列记录；若评测原版则保持 `level = 100` 如实计失败。 |
| `conditions` / `is_expert` | 仅固定 `status.condition = Condition::Normal` | 切勿把实时 `Primed`/`Good` 球直接喂给原生求解器（`Primed` 会导致 `reflect_solver` panic，`Good` 会被 DFS 当作全程红球）。 |
| `stellar_steady_hand_charges`, `splendorous_good_bonus` | 写入 `limits.stellar_steady_hand_charged`（原生求解器均忽略）；`splendorous_good_bonus` 无对应字段 | 报告中标注 `ignored`。 |
| 动作名输出 | `Actions -> &str`（snake_case，如 `byregot_s_blessing`、`waste_not_ii`、`masters_mend`） | 胶水层按表一对一映射回 `icexiv_craft::ExpertAction`（注意 `byregot_s_blessing` -> `ByregotsBlessing`、`waste_not_ii` -> `WasteNot2`、`masters_mend` -> `MasterMend`、`trained_eye` 需在评测器确认是否支持）。 |

### 5.3 Benchmark 路由与防 OOM 保护

1. **定位**：BestCraft 原生求解器只应作为 **静态确定性宏（白球）参考基线** 参与常规/低级/纯推进子集对比；对高难随机球与宇宙探索（如 7.55 水道 `rlv=776`），原生算法仅产出“无随机球确定性下界”，不具备在线步进重规划能力（在线步进时不能把非 Normal 球直接传给它们）。
2. **内存熔断**：调用 `reflect_solver::solve` 前，必须先用 `estimate_reflect_dp_bytes(du, cp, mn, wn, obz)` 检查 `total_table_bytes`，超过预算（例如单任务上限 4 GiB）直接返回 `skipped_oom_guard` 或降级为 `mn=false, wn=0`（~400 MiB），防止压垮评测机。
3. **深度与超时熔断**：`dfs` 限制 `maximum_depth <= 5`（或加子进程硬超时 10s），`nq` 限制 `maximum_depth <= 6`（纯完工短题），避免指数爆炸拖慢整批评测。
