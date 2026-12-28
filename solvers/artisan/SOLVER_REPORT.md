# Artisan 内置求解器调研与无头实测报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/artisan/](../../adapters/artisan/)。

- 上游仓库：`PunishXIV/Artisan`
- 调研提交：`516afcbaa5dd7434f029cf68791183c49da6e1aa`（`2026-12-11`，版本 `5.0.3.0`）
- 本地目录：`solvers/artisan`
- 运行环境：NixOS Linux，`nix shell nixpkgs#dotnet-sdk_10`（SDK `10.0.404` / Runtime `10.0.15`），32 逻辑核，全程无头

---

## 1. 仓库结构与独立构建难度

`Artisan.sln` 中没有独立的 Simulator 或 Tests 工程，仅包含插件主工程 `Artisan/Artisan.csproj`（目标 `net10.0-windows`、`LangVersion=preview`、`AllowUnsafeBlocks=true`）以及 `PunishLib` / `KamiToolKit` / `raphael-rs` 子模块。

但 `Artisan/CraftingLogic/` 内部解耦度较好，核心求解与模拟逻辑仅集中在 17 个源码文件中：

- 核心状态与模拟：`CraftData/Condition.cs`、`ISolver.cs`、`State.cs`、`Calculations.cs`、`Simulator.cs`、`SolverThreads.cs`、`SolverUtils.cs`、`RawInformation/Character/Buffs.cs`、`RawInformation/Character/Skills.cs`
- 内置求解器：`Solvers/StandardSolver.cs`、`StandardSolverLookahead.cs`、`StandardSolverPlanner.cs`、`ExpertSolver.cs`、`ExpertSolverLookahead.cs`、`ExpertSolverProfiles.cs`、`ExpertSolverSettings.cs`、`ProgressOnlySolver.cs`

脱离 Dalamud / ECommons / Lumina / ImGui 只需一套很小的桩代码（`harness/Stubs.cs`，约 290 行）：

1. **Lumina 技能表最小替换**：`Skills.cs` 的 `SkillActionMap` 静态构造器与 `Simulator.MinLevel()` / `SheetExtensions.StandardCPCost()` 只依赖 38 个生产技能的 `ClassJobLevel` 和基础 CP 消耗；用内存字典填入 7.x 精确等级与 CP 表即可让 `Skills.cs` 原封不动编译初始化。
2. **宿主配置与资源字符串**：`P.Config`（约 15 个求解开关字段）、`RecipeConfig`（4 个宇宙探索每配方字段）、`SolversStrings` / `SettingsStrings` / `ExpertSolverStrings` / `SimulatorStrings` 占位字符串。
3. **非求解路径的冷引用**：`Simulator.cs` 中仅 UI 预览函数 `SimulatorResult` / `GetStartingQuality` / `CannotUseAction` 引用了 `Theme`、`ImGuiColors`、`Svc.Log`、`RecipeNoteRecipeData`、`Crafting.DelineationCount()` 和 `Lumina.Excel.Sheets.Recipe`，提供空壳类型即可让全部 17 个上游源文件**零修改**直接编译为跨平台 Linux `net10.0` 程序。

本地 `repo/` 保持完全干净未改动。

---

## 2. 内置求解器原理与参数

Artisan `5.0.2+` 对两套内置求解器都加入了 Lookahead（前瞻搜索），目前共有 5 个 `ISolverDefinition`：

### 2.1 `StandardSolver`（普通 / 收藏品配方）

由三层叠加组成（`Solve()` 入口在 `StandardSolver.cs:54`）：

1. **规则层（`SolveByRules`）**：
   - 有状态（记录 `_manipulationUsed`、`_wasteNotUsed`、`_qualityStarted`、`_venereationUsed`、`_trainedEyeUsed`、`_materialMiracleUses` 及当前缓存计划 `_plan`）。
   - 基本策略：开局优先 `TrainedEye` / `MuscleMemory`（或 `Reflect`），接着上 `Manipulation` / `Veneration` / `WasteNot2` 推进至接近完工（用 `FinalAppraisal` 防爆进度），再开 `Innovation` 叠 `PreparatoryTouch` / 连击 / `PrudentTouch`，最后 `GreatStrides` + `ByregotsBlessing` 收尾；若激活 `MaterialMiracle` 则回退委托给内部的 `ExpertSolver` 实例。
2. **单步前瞻 + 整局束搜索规划器（`StandardSolverLookahead` + `StandardSolverPlanner`）**：
   - `StandardSolverLookahead.Improve()` 先检查当前状态是否严格命中已缓存的 `_plan`（`SamePlace` 比对进度/品质/耐久/CP/球色/全部 Buff 与连击），命中则 O(1) 直接返回下一步。
   - 未命中（首次规划或随机球偏离预期）时：
     - 先做 **1 步前瞻（1-ply rollout）**：对 30 个候选动作（过滤无效动作后）各用规则层打完剩余局，评估得分（默认后续全是 Normal，且 `ChancyFails = 0.99f` 令概率技能必失败，仅当前动作按成功率算期望）。
     - 若品质未达标，再调用 `StandardSolverPlanner.Plan()` 做 **整局 Beam Search**：
       - 借鉴 `raphael-rs` 思路，构建轻量值类型 `PState`（跳过 `Simulator` 堆分配），预计算 4 张 DP 乐观界表：`QualityBound`（按 CP+折算耐久预算）、`ProgressCost`（最小进度 CP+耐久成本）、`StepQuality`（按步数）、`ProgressSteps`（最少进度步数）。
       - 每层展开 26 个确定性动作（不含概率技能、开局技、专家技、宇宙技能），按 `(Progress, Buffs, Combo, Cond, TP)` 分组做 **Pareto 支配剪枝**（`RemoveDominated`），保留前 `BeamWidth` 个状态，排序键为 `(可达品质上界, -估计总步数, 剩余预算裕度)`。
       - 默认参数：`BeamWidth = 1024`（首次规划），`ReplanWidth = 256`（中途偏离重规划），`MaxDepth = 60`；DP 模型按 `CraftKey` 缓存最多 4 个，计划按 `(CraftKey, PState, Width)` 缓存最多 50,000 条，`Scratch` 缓冲区通过 `ConcurrentBag` 复用最多 4 份。
     - 规划出的动作序列会用真实 `Simulator.Execute` 重放校验（`Replay`），仅当严格优于 1 步前瞻和旧计划残余时才采纳。
3. **动态开局选择（`StandardOpener.Dynamic`）**：
   - 仅在第 1 步且 `MuscleMemory` 与 `Reflect` 均可用时触发。
   - 在共享随机数下对两个开局各做 `OpenerSamples = 24` 次随机球完整对局（含完整 Lookahead/Planner），按平均分择优并缓存结果（`Openers` 最多 256 条）。

### 2.2 `ExpertSolver`（高难随机球配方）

由规则状态机 + 多设定 Profile + 蒙特卡洛前瞻构成：

1. **规则层（`ExpertSolver.SolveNextStep`）**：
   - **本身基本无状态**（但会直接改写 `StepState.ExpertEmergency` 和 `StepState.ExpertMiracleTrigger` 两个字段）。
   - 分四阶段：`Opener`（第 1 步，默认 `QuickInnovation` + `Reflect` 或 `MuscleMemory`）→ `MuMe`（利用坚信窗口抢进度）→ `Mid`（分为 `PreQuality` 攒 10 层内静与达标进度、`StartQuality` 耐久/起手管理、`Quality` 在改革/阔步窗口堆品质）→ `FinishQuality`（检测能否直接比尔格达标）→ `FinishProgress`（收尾作业与低 CP 兜底）。
   - 可通过 `ExpertSolverProfiles.ExpertProfile` / `ExpertSolverSettings` 配置约 40 个细粒度启发式开关（`OpenerAction`、`WhenToForceProgress`、`MidUseTP`、`PQWasteNot`、`PQPrimedManip`、`MaxMaterialMiracleUses`、`MaxSteadyUses`、`ImmacMissingDura`、`ManipClipTurns`、`RapidSynthYoloAllowed` 等）。
2. **蒙特卡洛前瞻（`ExpertSolverLookahead.Improve`）**：
   - 对 29 个候选动作（排除开局技、专家技、宇宙探索技能）采用 **Common Random Numbers (CRN)** 共享随机序列进行两阶段筛选：
     - 阶段 1（粗筛）：所有合理候选动作在 `screen = Clamp(Samples / 4, 4, Samples)`（默认 8）条轨迹上并行 rollout（每条最长 `MaxPlayoutSteps = 60` 步，后续由 `ExpertSolver.SolveNextStep` 规则层打完）。
     - 阶段 2（精评）：仅取阶段 1 均值高于规则基线的前 `Finalists = 4` 名候选，跑满 `Samples = 32` 条轨迹。
   - **替换判据**：仅当配对差值均值 `Gain > MinimumGain`（`0.002 * QualityWeight`，即约 0.2% 目标品质）且 `Gain > Confidence * SE`（默认 `Confidence = 2.5` 倍标准误）时才覆盖规则层动作。
   - **评分函数**：完工房档 `1_000_000` > 未达最低品质档 `10_000` > 未完工进度分 `0..1000`；完工后若存在收藏品三档线，品质分按 `0.8 * 达档比例 + 0.2 * 平滑品质比例` 计算，再减去动画耗时秒数。
   - **线程控制**：共享 `SolverThreads.Background` 自定义低优先级（`BelowNormal`）调度器，线程数 `Clamp(ProcessorCount / 4, 2, 4)`；`Parallel.For` 的 `MaxDegreeOfParallelism = Clamp(ProcessorCount / 4, 1, 4)`。在 32 核机器上固定为 4 个工作线程。

### 2.3 其他内置求解器简述

- `ProgressOnlySolver`：极简规则，只管快速完成进度（用于首次制作解锁简易制作）。
- `MacroSolver`：回放用户宏，支持按球色跳过/替换、高品质自动升级集中加工/集中制作，宏结束后回退到优先级最高的内置求解器。
- `RaphaelSolver`：并非独立 C# 算法，而是调用同目录外部二进制 `raphael-cli.bin` 求解后缓存为 `MacroSolver`（无解时回退到 `StandardSolver` / `ExpertSolver`）。

---

## 3. 支持范围与失效边界

### 3.1 支持矩阵

| 类别 | 求解器 | 支持情况 | 说明 |
| --- | --- | --- | --- |
| 普通 / 收藏品配方（Lv1–100） | `StandardSolver` | 完整支持 | 规则 + 1024 束搜索在随机球下表现强劲；未解锁掌握也能运行 |
| 5.x / 6.x 天穹街高难（如 `flags=115`） | `ExpertSolver` | 完整支持（需角色 ≥90 级） | `CraftState.IshgardExpert` + `MaxIshgardRecipes` 控制冲满或冲三档 |
| 7.x 损毁的水道 / 常规高难（含 `Robust`/`GoodOmen`） | `ExpertSolver` | 支持（但无 `Pliant` 配方明显吃紧） | `Condition` 已完整包含全部 11 种状态及 `Robust -> Sturdy`、`GoodOmen -> Good` 强制转移 |
| 7.x 宇宙探索 & 任务技能 | `ExpertSolver` / `StandardSolver` | 支持 | 已内置 `IsCosmic`、`SplendorCosmic`（1.75x 好球）、`MaterialMiracle`（45s 计时与 6 球均匀随机）与 `SteadyHand`（3 步 100% 成功） |
| 专家证技能（`CarefulObservation`/`HeartAndSoul`/`QuickInnovation`） | `ExpertSolver` / `StandardSolver` | 部分支持 | 仅由规则层触发；**不进入** `StandardSolverPlanner` 和 `ExpertSolverLookahead` 的候选动作集 |

### 3.2 明确边界、断崖与源码中发现的问题

1. **高难等级硬门槛**：`ExpertSolverDefinition.Flavours()` 在 `StatLevel < 90` 或 `!UnlockedManipulation` 时直接拒绝启用（意味着 80 级号做 5.x 天穹街高难会被定义层拦截，90–100 级号做 5.x/6.x/7.x 高难可正常使用）。
2. **未收录球色掩码静默退化**：`CraftState.ExpertConditionOdds` 仅硬编码了 19 组实测 `ConditionFlags` 概率表（`0, 19, 35, 67, 115, 131, 243, 259, 435, 483, 499, 515, 627, 995, 1011, 1363, 1459, 1491, 1523`）。如果接入的新 7.x 配方出现未收录的掩码且未手动填入 `CraftConditionProbabilities`，会静默回落到 `ExpertConditionOdds[0]`（100% Normal），导致 `ExpertSolverLookahead` 失效。
3. **无 `Pliant`（高效）高难断崖**：默认 `ExpertSolverSettings` 中 `PQWasteNot = Never`、`OpenerAction = Reflect`、`WhenToForceProgress = BeforeQuality`，高度依赖高效球触发半价掌握/精修。在无高效的紧缩 7.x 高难（`flags=1459`）下，纯规则层实测完工率跌到 70%（30% 爆耐久），开启 Lookahead 后可拉回 90–100%，但离冲满品质仍有明显差距，且需要针对无高效配方手调 Profile（例如启用 `PQWasteNot = NoPliant`、`OpenerAction = MuMe`）。
4. **Lookahead 的盲区**：
   - `ExpertSolverLookahead` 在第 1 步、`MaterialMiracleActive` 期间、以及规则层决定使用专家技/宇宙技能时完全不介入。
   - `StandardSolverPlanner` 在 `CraftExpert` 或 `MissionHasMaterialMiracle` 或非四基础球色（N/G/E/P）或 `CraftProgress > 100_000` 时返回 `null`；不搜索任何概率技能与专家技。
5. **跨进程随机数不可复现**：`ExpertSolverLookahead.Rolls()`（第 188 行）与 `StandardSolverLookahead.BestOpener()`（第 116 行）均使用 `HashCode.Combine(...)` 生成 `Random` 种子。.NET 10 每次进程启动都会随机化 `HashCode` 哈希盐，因此同配方同外部种子在两次独立进程中 Lookahead 抽样轨迹不同（单进程内可复现）。
6. **内置模拟器与规则细节偏差**（若统一评测外部权威模拟器需注意）：
   - `Simulator.BaseProgress`/`BaseQuality` 用 `StatLevel <= CraftLevel` 和 `float` 除法判断是否乘 `ProgressModifier`/`QualityModifier`，与游戏按 `clvl <= rlvl` 整除的精确公式在边界属性下可能差 1 点。
   - `Simulator.HasDurabilityCost()` 遗漏了 `Skills.DaringTouch`（但 `GetDurabilityCost` 中有 10 耐久），导致在 Artisan 自带模拟器里 `DaringTouch` 不会消耗 `TrainedPerfectionActive`。
   - `Simulator.Execute()` 第 329 行仅对 `FinalAppraisal` 和 `HeartAndSoul` 保持 `Condition` 不变，漏掉了 `QuickInnovation`，因此模拟中用快速改革会错误地推进球色。
   - `ExpertSolver.cs` 第 988 行将 `effectiveDura` 与 `Skills.RapidSynthesis.StandardCPCost()`（为 `0`）比较；第 513/695/895 行用 `Skills.AdvancedTouch.StandardCPCost()`（非连击值 `46`，而代码注释按连击值 `18` 估算）。

---

## 4. 构建与无头冒烟实测

### 4.1 复现命令

```bash
cd solvers/artisan
./smoke.sh --seeds 10 --trace
# 单独测 Standard 或 Expert 的隔离资源占用：
./smoke.sh --only standard --seeds 10
./smoke.sh --only expert --seeds 10
```

`smoke.sh` 自动将 `DOTNET_CLI_HOME` 与 `NUGET_PACKAGES` 隔离到当前目录 `.dotnet/` 与 `.nuget/packages/`，无全局 `dotnet` 时自动通过 `nix shell nixpkgs#dotnet-sdk_10` 构建并运行（0 NuGet 外部依赖，首次 Release 构建约 1.2s）。

### 4.2 测试题目设定

- **`Standard_7x_NormalOnly` / `Standard_7x_RandomCond`**：Lv100 3 星普通 HQ 配方（难度 7500 / 品质 16500 / 耐久 70，除数 170/150，修正 90/75；人物作业 5380 / 加工 5100 / CP 640，Lv100，有掌握，非专家）。
- **`Expert_7x_Pliant1523`**：7.x 紧缩高难配方（取自真实 7.x `rlvl`：难度 11250 / 品质 31520 / 耐久 80，除数 180/180，修正 100/100，三档线 18000/24000/31520，`ConditionFlags=1523` 含高效+Robust；人物 5400/5150/640，专家+辉煌/宇宙主手）。
- **`Expert_7x_NoPliant1459`**：同上数值，但 `ConditionFlags=1459`（无高效球），用于验证无 `Pliant` 断崖。
- **`Cosmic_Expert_MM+SH`**：7.x 宇宙探索高难（难度 9000 / 品质 20000 / 耐久 60，170/150 除数，90/75 修正，`ConditionFlags=1491`，启用 `MaterialMiracle` ×1 + `SteadyHand` ×2）。

### 4.3 实测性能与质量结果

| 场景 | 求解器配置 | 样本数 | 完工率 | 达标率 (HQ/Q3) | 平均品质 | 平均步数 | 首局冷启动 (ms) | 均局耗时 (ms) | 单步均值 (ms) | 单步 P50 (ms) | 单步 P95 (ms) | 单步 Max (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Standard_7x_NormalOnly` | `StandardSolver(rules)` | 1 | 100.0% | 0.0% | 8108 | 23.0 | 5.32 | 5.32 | 0.143 | 0.002 | 0.195 | 2.57 |
| `Standard_7x_RandomCond` | `StandardSolver(rules)` | 10 | 100.0% | 0.0% | 10990 | 24.2 | 0.08 | 0.05 | 0.002 | 0.001 | 0.004 | 0.01 |
| `Standard_7x_NormalOnly` | `StandardSolver(lookahead+beam1024)` | 1 | 100.0% | 0.0% | 13227 | 29.0 | 271.87 | 271.87 | 9.372 | 0.002 | 0.131 | 270.74 |
| `Standard_7x_RandomCond` | `StandardSolver(lookahead+beam1024)` | 10 | 100.0% | 80.0% | 16317 | 27.9 | 186.28 | 65.77 | 2.357 | 0.002 | 14.346 | 117.81 |
| `Standard_7x_RandomCond` | `StandardSolver(dynamic+lookahead)` | 5 | 100.0% | 100.0% | 16500 | 27.2 | 531.98 | 121.69 | 4.474 | 0.000 | 5.407 | 508.49 |
| `Expert_7x_Pliant1523` | `ExpertSolver(rules)` | 10 | 100.0% | 0.0% | 26445 | 55.0 | 2.93 | 0.33 | 0.005 | 0.000 | 0.000 | 1.27 |
| `Expert_7x_Pliant1523` | `ExpertSolver(lookahead32)` | 10 | 100.0% | 20.0% | 26661 | 58.6 | 51.02 | 42.45 | 0.724 | 0.629 | 1.499 | 9.10 |
| `Expert_7x_NoPliant1459` | `ExpertSolver(rules)` | 10 | 70.0% | 0.0% | 18512 | 54.3 | 0.05 | 0.02 | 0.000 | 0.000 | 0.000 | 0.00 |
| `Expert_7x_NoPliant1459` | `ExpertSolver(lookahead32)` | 10 | 90–100% | 0.0% | 20900 | 49.8 | 30.96 | 37.61 | 0.668–0.755 | 0.575 | 2.315 | 12.31 |
| `Cosmic_Expert_MM+SH` | `ExpertSolver(lookahead32,MM+SH)` | 5 | 100.0% | 100.0% | 20000 | 46.0 | 6.56 | 11.15 | 0.242 | 0.23 | 0.60 | 1.80 |

### 4.4 内存、CPU 与线程占用（独立进程实测）

| 进程模式 | 峰值 RSS (`VmHWM`) | 托管堆 (`GC.GetTotalMemory`) | OS 线程数 | 总 CPU 耗时 (User / Sys) |
| --- | ---: | ---: | ---: | ---: |
| 仅 `StandardSolver` 全部用例 | `102.59 MiB` | `19.15 MiB` | 15（含 .NET 运行时线程 + 4 个 `SolverThreads.Background`） | `3038.7 ms` (`2635.9 / 402.8`) |
| 仅 `ExpertSolver` 全部用例 | `93.12 MiB` | `8.76 MiB` | 14（同上） | `3706.9 ms` (`3521.1 / 185.8`) |
| 合并全量冒烟 | `113.59 MiB` | `54.11 MiB` | 15 | `5181.8 ms` (`5089.5 / 92.3`) |

延迟特征：
- `StandardSolver(lookahead+beam1024)` 的延迟呈明显双峰：首次建表 + 1024 宽束搜索集中在第 2 步（约 `200–365 ms`），随后命中计划时单步 P50 仅 `0.002 ms`；遇到好球/最高品质偏离时触发 256 宽重规划（`P95 ~11–14 ms`）。`Dynamic` 开局首次需要 48 次对局评估（约 `450–530 ms`），随后命中缓存。
- `ExpertSolver(lookahead32)` 每步独立蒙特卡洛前瞻，耗时平稳（单步 `0.6–1.8 ms`，整局 50 步约 `35–100 ms`），冷启动几乎无额外建表开销。

---

## 5. 脱离 Dalamud 接入统一题目源的胶水方案

要将 Artisan 的 `StandardSolver` 与 `ExpertSolver` 接入 `craft-solver-bench` 统一评测框架，建议直接复用 `harness/` 现有的**零修改上游编译 + 最小 `Stubs.cs`** 方案，对外封装为一个无头 CLI Worker（通过 `stdin/stdout` JSON Lines 或单次命令通信）：

### 5.1 权威模拟器归属

- **不要**用 Artisan 自己的 `Simulator.Execute` 作为评测裁判（见 3.2 节中 `BaseProgress` 浮点/等级判断、`DaringTouch` 未清 `TrainedPerfection`、`QuickInnovation` 误推进球色等差异）。
- 统一评测框架持有权威状态机，每步将当前题目静态信息（`CraftState` 字段）与当前步状态（`StepState` 字段）传给 Artisan Worker，仅调用 `solver.Solve(craft, step)` 取回 `Skills`（转换为标准 FFXIV Action ID 如 `100001`、`19004`、`46843`）交由外部权威模拟器推进。

### 5.2 状态同步与生命周期要点

1. **会话模式（长驻进程 + per-episode 实例）**：
   - `.NET 10` 单次进程冷启动与 JIT 开销约 `200–400 ms`，评测大批量题目时必须保持单个 `ArtisanHeadless` 进程长驻，通过 NDJSON 协议收发 `init_craft` / `step` / `reset` 消息。
   - **每局必须 `new StandardSolver()` 或 `new ExpertSolver()`**：
     - `StandardSolver` 内部有私有字段（`_manipulationUsed`、`_wasteNotUsed`、`_plan` 等），并且依赖 `step.PrevComboAction` 逐步更新状态，不能跨局复用实例，也不能跳步调用。
     - `ExpertSolver` 会直接修改入参 `step.ExpertEmergency` 和 `step.ExpertMiracleTrigger`，胶水层需要在会话内跨步保留这两个布尔标记，否则每次从外部新建 `StepState` 会把它们清零，改变紧急兜底与 `MaterialMiracle` 触发行为。
2. **题目字段映射**：
   - 必填静态字段：`StatCraftsmanship`、`StatControl`、`StatCP`、`StatLevel`、`UnlockedManipulation`、`Specialist`、`SplendorCosmic`、`CraftLevel`、`CraftDurability`、`CraftProgress`、`CraftProgressDivider`、`CraftProgressModifier`、`CraftQualityDivider`、`CraftQualityModifier`、`CraftQualityMax`、`CraftQualityMin1/2/3`、`CraftRequiredQuality`、`CraftHQ`、`CraftCollectible`、`CraftExpert`、`IshgardExpert`、`IsCosmic`、`ConditionFlags`、`CraftConditionProbabilities`、`MissionHasMaterialMiracle`、`MissionHasSteadyHand`、`InitialQuality`。
   - **强烈建议始终显式传入 `CraftConditionProbabilities`**（长度 11，按 `Condition` 枚举索引 0..10），避免未收录的 `ConditionFlags` 回落到 100% Normal。
3. **缓存隔离与可控参数**：
   - `StandardSolverPlanner` 的 `Models` 与 `Plans`、`StandardSolverLookahead` 的 `Openers` 均为进程级静态缓存。若要测严格冷启动耗时，需通过反射清空这三个私有 `ConcurrentDictionary`（或为 benchmark 提供 `--clear-cache` 选项）；若测稳态吞吐，可保留缓存。
   - 可通过 `internal` 友元或同程序集直接调节实验超参：`StandardSolverPlanner.BeamWidth` / `ReplanWidth` / `Enabled`、`StandardSolverLookahead.OpenerSamples`、`ExpertSolverLookahead.Samples` / `Finalists` / `Confidence`，以及 `P.Config` / `ExpertProfile` 配置项。
   - 若要消除跨进程随机种子漂移，可在统一基准对比时固定在单个长驻进程内跑完整个种子集，或在对比前记录该差异。
