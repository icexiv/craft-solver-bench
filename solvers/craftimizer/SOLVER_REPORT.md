# Craftimizer (WorkingRobot/Craftimizer) 求解器调研与本地跑通报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/craftimizer/](../../adapters/craftimizer/)。

- 仓库：`https://github.com/WorkingRobot/Craftimizer`（浅克隆于 `repo/`，commit `47241ad`，插件版本 `2.11.0.2`）
- 测试环境：NixOS Linux，AMD Ryzen 9 9950X3D2 (16C/32T, AVX2/AVX-512/BMI2)，`nixpkgs#dotnet-sdk_10` (`10.0.404`)，全程无头运行。

---

## 1. 工程结构与依赖情况

`Craftimizer.sln` 中与求解相关的核心库已和 Dalamud 插件宿主完全解耦，可直接用纯 .NET 10 在 Linux x64 构建和运行：

| 工程 | SDK / TFM | 运行时依赖 | 是否依赖 Dalamud | Linux x64 可构建/运行 |
| :--- | :--- | :--- | :---: | :---: |
| `repo/Simulator/Craftimizer.Simulator.csproj` | `Microsoft.NET.Sdk` / `net10.0` | 无（仅编译期 `Meziantou.Analyzer`） | 否 | 是（0 警告 0 错误） |
| `repo/Solver/Craftimizer.Solver.csproj` | `Microsoft.NET.Sdk` / `net10.0` | `DotNext 6.1.0`、`Raphael.Net 5.0.0`、`Simulator` | 否 | 是（0 警告 0 错误） |
| `repo/Test/Craftimizer.Test.csproj` | `Microsoft.NET.Sdk` / `net10.0` | `MSTest 4.2.2`、`Simulator`、`Solver` | 否 | 是（20/20 通过，64 ms） |
| `repo/Craftimizer/Craftimizer.csproj` | `Dalamud.NET.Sdk/15.0.0` / `net10.0-windows` | Dalamud / Lumina / ImGui | 是 | 否（仅游戏插件外壳） |

补充核实：`Raphael.Net 5.0.0` NuGet 包内直接打包了跨平台原生动态库 `runtimes/linux-x64/native/libraphael_bindings.so`（仅动态链接 `libc.so.6` 与 `libgcc_s.so.1`），在 NixOS 上无需补丁即可直接运行 `SolverAlgorithm.Raphael`。

---

## 2. 全部 7 种求解模式原理

`Solver/SolverConfig.cs` 定义了 7 种 `SolverAlgorithm`，入口均在 `Solver/Solver.cs`：

### 公共 MCTS 内核（`Solver/MCTS.cs` + `Solver/Simulator.cs` + `Solver/SimulationNode.cs`）
- **树节点与 SIMD UCB**：子节点按 8 个一组存进 `NodeScoresBuffer.ScoresBatch`（`Vector256<float>` / `Vector256<int>`）。选择阶段用 AVX2/AVX-512 向量化计算修改版 UCB1：
  $$\text{eval} = (1 - w)\frac{s}{v} + w \cdot m + \sqrt{\frac{c \ln V}{v}}$$
  其中默认 $w = 0.1$（最大分权重，向历史最优路径倾斜）、$c = 4$；`Intrinsics.cs` 使用 `Avx512F.VL.ReciprocalSqrt14` / `Avx.ReciprocalSqrt` + `Avx2` 水平最大值与 `Bmi2.X64.ParallelBitDeposit` 位图抽样加速。
- **展开与 Playout**：每次展开一个随机未访问动作，随后从新状态用拒绝采样（`TryPickRolloutAction`）随机模拟至终局（完工、耐久归零、无可用动作或达到 `MaxStepCount`）。
- **Anytime 最优序列记录（`RecordBest`）**：每次 playout 只要终局得分高于 `bestScore`，就完整保存「树路径 + rollout 动作序列」；`Solution()` 直接返回历史得分最高的完整序列（不局限于浅层树干）。因为底层模拟器确定性执行，保存的序列可以精确复现。
- **评分函数（`SimulationNode.CalculateScoreForState`）**：纯字典序目标——**完工 > 品质（截断至 `QualityTarget`） > 步数更少**。未完工一律返回 `null`（计 0 分）；完工后基准分 `0.01`，剩余 `0.99` 中单步权重为 `0.99 / (QualityTarget + 1)`，保证品质严格压倒步数，且不再奖励剩余 CP/耐久。
- **动作宏组合**：动作池内置 4 个复合宏动作（`StandardTouchCombo`、`AdvancedTouchCombo`、`ObservedAdvancedTouchCombo`、`RefinedTouchCombo`）降低搜索深度，输出前由 `SanitizeCombo` 展开为原技能。

### 7 种模式对照

| 模式 | 代码入口 | 核心做法 | 默认用途 |
| :--- | :--- | :--- | :--- |
| `Oneshot` | `SearchOneshot` | 单线程跑一棵 MCTS（`Iterations` 轮，无解时延伸至 `MaxIterations`），直接取最优完整序列。 | 基准对比 |
| `OneshotForked` | `SearchOneshotForked` | 从初始状态并行跑 `ForkCount`（默认 `max(cores, 32)`）棵独立 MCTS（各分 `Iterations / ForkCount` 轮，独立 RNG），取 `MaxScore` 最高者。 | 快速单次全宏 |
| `Stepwise` | `SearchStepwise` | 逐回合推进：每步跑 1 棵 MCTS，取最优解的首动作执行，推进状态直到完工。 | 单线程逐帧规划 |
| `StepwiseForked` | `SearchStepwiseForked` | 逐回合推进：每步并行跑 `ForkCount` 棵 MCTS，取 `MaxScore` 最高者的首动作执行，重复直到完工。 | 多线程逐帧规划 |
| `StepwiseGenetic` | `SearchStepwiseGenetic` | 实质是 **Beam Search 风格的并行逐步 MCTS**：维护 `activeStates` 候选束（初始 1 个），每步将 `ForkCount` 个 MCTS 任务均匀分摊到当前候选束上并行搜索，按 `MaxScore` 取前 `FurcatedActionCount`（默认 `ForkCount / 2 = 16`）个推进 1 步组成下一层候选束（已完工的移入 `bestSims`），全部收敛后取最高分。 | 离线全宏默认模式（`RecipeNoteDefault`） |
| `NextActionForked` | `SearchNextActionForked` | 实时单步决策：枚举当前状态所有合法候选动作 $a_1 \dots a_n$，各自先执行一步得到后继状态，再为每个候选分别建一棵独立 MCTS 估计后续可达最优终局；若 $n > \text{PruneActionCount}$（默认线程数），先用 `ScreenBudgetPercent`（默认 33%）粗筛，保留前 $K$ 个候选再用剩余预算（支持 `MaxTimeMs` 墙钟硬上限）加深搜索；最后用 `TrimRotation` 贪心删掉冗余动作，按 `(Completed, Quality, -Steps)` 字典序选出最佳下一手。 | 游戏内实时助手默认模式（`SynthHelperDefault`，默认 `MaxTimeMs=2000`） |
| `Raphael` | `SearchRaphael` | 调用 `Raphael.Net`（Rust `raphael-rs` 的 C ABI 封装 `libraphael_bindings.so`）做确定性最优分支定界/A* 求解。**仅支持初始状态（`State.ActionCount == 0`）**，若中途调用会自动告警并回退到 `StepwiseGenetic`。 | 宏编辑器默认模式（`EditorDefault`） |

---

## 3. 随机球机制与各版本配方支持边界

### 关键核实：MCTS 树内是否模拟随机状态？

**结论：否。MCTS 树内完全没有随机分支（无 Chance Node），全部使用确定性 `SimulatorNoRandom`，实战高难完全依赖「每步从当前真实状态重算」。**

源码实锤：
1. `Solver/Simulator.cs:8`：`internal sealed class Simulator : SimulatorNoRandom`。
2. `Simulator/SimulatorNoRandom.cs:3-7`：
   - `RollSuccessRaw(int successRate) => successRate == 100;` —— 任何低于 100% 成功率的技能在求解器内部**必然失败**。
   - `GetNextRandomCondition() => Condition.Normal;` —— 随机转移一律返回 `Normal`。
3. `Simulator/Simulator.cs:163-173`（`StepCondition`）：仅保留 3 个确定性单步转移（`Excellent -> Poor`、`GoodOmen -> Good`、`Robust -> Sturdy`），其余所有球色下一步一律退化为 `Normal`。
4. `Craftimizer/Windows/SynthHelper.cs:631-664`：插件侧每执行一步技能后，通过 `GetCurrentState()` 读取游戏内存里的当前真实进度/品质/耐久/CP/球色/Buff，把新 `SimulationState` 喂给 `NextActionForked` 从头重算下一手（并且还会强制关闭 UI 的 `ConditionRandomness` 开关）。

因此，Craftimizer 在高难随机球上的策略本质是 **确定性前瞻重规划（Determinized Replanning）**：它能利用**当前这一步**的球色（例如当下是 `Good` 可打 `PreciseTouch`/`IntensiveSynthesis`/`TricksOfTheTrade`，当下是 `Pliant` 省一半 CP，当下是 `Robust` 能预见下一步必为 `Sturdy`，当下是 `GoodOmen` 能预见下一步必为 `Good`），但**对 2 步之后未来可能刷出的任何随机球色完全盲视**，也没有任何概率期望建模。

### 各场景支持程度与实现特征

| 场景 | 模拟器支持 | 求解器实测表现 | 机制说明 |
| :--- | :--- | :--- | :--- |
| **普通配方（5.x–7.x）** | 完整（含 7.0 100 级技能 `ImmaculateMend`、`RefinedTouch`、`QuickInnovation`、`TrainedPerfection`、`DaringTouch`、`DelicateSynthesis` 150 效率特性） | `Raphael` 可求最优宏；`StepwiseGenetic` 约 0.6s 满品完工；`NextActionForked` 单步 200ms 满品。 | 低耐久（`MaxDurability <= 45`）配方触发下方 `ImmaculateMend` 剪枝条件。 |
| **5.x/6.x 天穹街高难** | 球色完整（`Centered`/`Sturdy`/`Pliant`/`Malleable`/`Primed`/`GoodOmen` 均在 `Condition.cs`） | 确定性重规划表现有限。 | ① 求解器候选集不含成功率 <100% 的技能（`RapidSynthesis`、`HastyTouch`、`DaringTouch`）；② 树内不展开随机球期望；③ `Pliant` 下 `BaseAction.CouldUse` 按原始 CP 校验。 |
| **7.x 损毁的水道（100级5星高难，`rLvl=776`, `ConditionsFlag=1523`）** | 球色完整（含 `Condition.Robust = 1 << 10`，且实现 `Robust -> Sturdy` 转移与 50% 耐久消耗） | 实测 27 步完工（11677/11250），品质 `15761/31520`（50%）。 | 确定性无概率技能池在该配方的 CP/耐久预算下仅达到约 50% 品质。 |
| **7.x 宇宙探索（Cosmic Exploration）** | 支持 `Robust`、`GoodOmen`；插件层 `RecipeData.cs` 支持 `MaxAdjustableJobLevel` 等级同步与不截断收藏价值上限。 | 不含宇宙任务技能。 | ① `ActionType` 未包含 `StellarSteadyHand`（`Solver/RaphaelUtils.cs:55,96` 注释映射，`Solver.cs:179` 设为 `StellarSteadyHandCharges = 0`）；② `MaxDurability <= 45` 配方在 `StrictActions=true` 下不选用 `ImmaculateMend`。 |

### 代码级实现细节与边界记录（经 `harness verify-quirks` 验证）

1. **非 100% 成功率技能过滤**（`Solver/Simulator.cs:109-114, 233, 250`）：`CouldUseAction` 与 `ShouldUseAction` 开头包含 `if (!ctx.IsFullSuccess(entry.SuccessRate)) return false;`。在 `Centered`（+25%）下，`RapidSynthesis` (75%)、`HastyTouch` (85%)、`DaringTouch` (85%) 仍低于 100%，不进入候选集；`SimulatorNoRandom` 对非 100% 成功率动作按失败处理。
2. **`Pliant`（高效）CP 校验逻辑**（`Simulator/Actions/BaseAction.cs:58`）：`CouldUse` 检查 `s.CP >= CPCost(s)` 而非 `s.CalculateCPCost(...)`。在 `CP=60`、`Condition.Pliant` 下，`ImmaculateMend` 实际消耗 56 CP，但 `Simulator.Execute` 返回 `CannotUseAction`。
3. **`ImmaculateMend` / `MastersMend` 剪枝条件**（`Solver/Simulator.cs:284, 326-331`）：
   ```csharp
   var durability = ctx.DurabilityCost(entry.DurabilityCost); // 回复技能为 0
   if (action is ActionType.ImmaculateMend && (ctx.MaxDurability - durability <= 45 || ctx.HasManipulation))
       return false;
   if (action is ActionType.MastersMend && ctx.MaxDurability - durability < 25)
       return false;
   ```
   该条件使用技能耐久消耗 `durability`（回复技能为 0）而非当前剩余耐久 `ctx.Durability`，导致 `MaxDurability <= 45` 的配方在 `StrictActions=true` 下不选用 `ImmaculateMend`，`MaxDurability < 25` 不选用 `MastersMend`；同时 `ctx.HasManipulation` 激活时也过滤 `ImmaculateMend`。
4. **其余实现细节**：
   - `CarefulObservation` 在确定性模拟器下保持 `Normal`；`FinalAppraisal` 不在默认动作池中。
   - `ShouldUseAction` 在 `Solver/Simulator.cs:300` 规定 `Quality * 5 < MaxQuality` 时不提前完工。
   - `BaseComboAction.VerifyDurability2/3` 未计入 `Sturdy`/`Robust` 减半耗耐。
   - `ArenaBuffer.MaxSize = 32` 为固定上限（`Solver/ArenaBuffer.cs:9`）。
   - `SimulationInput` 计算 `BaseProgressGain`/`BaseQualityGain` 使用 `float`（`10f`、`0.01f`）运算。

---

## 4. 本地构建与冒烟实测数据

### 可复现命令与路径
- 冒烟工程：`harness/CraftimizerHarness.csproj`、`harness/Program.cs`
- 一键脚本：`smoke.sh`（自动将 `DOTNET_CLI_HOME`、`NUGET_PACKAGES`、`XDG_*` 全部隔离在当前目录，通过 `nix shell nixpkgs#dotnet-sdk_10` 构建并用 GNU `time -v` 采样）

```bash
./solvers/craftimizer/smoke.sh
```

### 实测结果（`SEED=42`, `THREADS=8`, Release x64）

| 运行项 | 测试配方 / 场景 | 结果 | 墙钟时间 | User / Sys | CPU 占用 | 峰值 RSS |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| `stepwise-genetic` | Boonewa Soda（100级普通，P4950/Q7200/D80，100k iter/step） | 完工，P 5223/4950，Q 7473/7200 (100% HQ)，14 步 | `0.65s`（求解 `607.60ms`） | `4.09s / 0.05s` | `635%` | `95,660 KB` (~93.4 MiB) |
| `next-action-forked` | Boonewa Soda 逐步执行 17 步（`MaxTimeMs=200ms`/步） | 完工，P 5036/4950，Q 8183/7200 (100% HQ)，17 步（均 `215.7ms`/步，最大 `287.7ms`） | `3.80s`（求解 `3695.12ms`） | `13.26s / 0.39s` | `359%` | `585,912 KB` (~572.2 MiB) |
| `next-action-expert` | 7.55 损毁的水道部件（`rLvl=776`, `ConditionsFlag=1523`, 真实随机球逐步执行 27 步，`MaxTimeMs=250ms`/步） | 完工，P 11677/11250，**Q 15761/31520 (50.0%)**，27 步（均 `274.6ms`/步，最大 `379.1ms`） | `7.46s`（求解 `7422.81ms`） | `26.94s / 0.46s` | `367%` | `400,124 KB` (~390.7 MiB) |
| `raphael` | Boonewa Soda（`libraphael_bindings.so`，`Adversarial=false`） | 完工，P 5036/4950，Q 7242/7200 (100% HQ)，12 步 | `1.04s`（求解 `1006.87ms`） | `2.85s / 0.12s` | `286%` | `123,752 KB` (~120.9 MiB) |
| `verify-quirks` | 4 项源码边界行为实测验证 | 4/4 复现确认（Pliant CP 校验、Centered 非 100% 技能判定、Robust->Sturdy 转移、D=35 `ImmaculateMend` 剪枝） | `0.06s` | `0.05s / 0.01s` | `96%` | `39,072 KB` (~38.2 MiB) |

内存观察：`NextActionForked` 在时间预算模式（`MaxTimeMs > 0`）下将迭代上限设为 `int.MaxValue`，且同时为所有合法候选动作各持有一棵独立的 `MCTS` 树直到本步结束，短时间内大量分配 `ArenaNode` 导致峰值 RSS 飙升到 400–585 MiB（远高于 `StepwiseGenetic` 的 ~93 MiB）。批量并发跑评测时需控制进程并发度或合理收紧 `MaxTimeMs` / `Iterations`。

---

## 5. 接入统一题目源（`icexiv-craft`）的胶水方案

### 进程通信模式
建议采用 **常驻子进程 JSON-Lines（stdin/stdout）**，避免每次决策承受 .NET JIT 预热与进程启动开销（单次冷启动约 40–60 ms，且 `NextActionForked` 需按步高频调用）：
- 支持两种请求：`solve_macro`（调用 `StepwiseGenetic` 或 `Raphael`，返回整条动作列表）和 `next_action`（接收当前 `ExpertState` 快照，调用 `NextActionForked` 返回首动作 `Actions[0]` 与搜索耗时）。
- 在线评测流程的环境步进**必须统一由评测端权威模拟器驱动**，不要用 Craftimizer 自己的 `Simulator` 来评判或抽球，这样才能避免受 `BaseAction.CouldUse`（Pliant Bug）和球色概率差异干扰。

### 字段映射表（`icexiv-craft` -> `Craftimizer.Simulator`）

| `icexiv-craft` (`craft-sim`) | `Craftimizer.Simulator` | 转换注意事项 |
| :--- | :--- | :--- |
| `CrafterProfile` (`craftsmanship`, `control`, `cp`, `level`, `can_use_manipulation`, `is_specialist`, `splendorous`) | `CharacterStats` | 一一对应；`HasSplendorousBuff` 对应辉煌主手 1.75x `Good` 品质倍率。 |
| `ExpertRecipeSpec` (`is_expert`, `recipe_level`, `max_progress`, `max_quality`, `max_durability`, `conditions_flag`, `progress_div/mod`, `quality_div/mod`, `target_quality`) | `RecipeInfo` | `ClassJobLevel` 需填对应 `RecipeLevelTable.ClassJobLevel`（非 `rLvl`）；`CollectableTargetQuality` 填 `target_quality`（若要求冲满品则置 `null`）。 |
| `ExpertState` (`progress`, `quality`, `durability`, `cp`, `step`, `condition`, `buffs`, `combo`, `used_heart_and_soul`, `used_quick_innovation`, `used_trained_perfection`, `careful_observation_used`) | `SimulationState` | **关键对齐**：`StepCount` 从 0 开始（第 1 步 `IsFirstStep` 为 `StepCount == 0`），`ActionCount` 仅用于 `MaxStepCount` 截断；全部 11 种可观测 `Condition`（含 `Robust` 强韧）直接 1:1 映射；`ActiveEffects` 写入 12 个 Buff 剩余层数/布尔值；`ActionStates.Combo` 按 `None / UsedBasicTouch / AdvancedTouch` 映射。 |
| 统一协议动作（38 动作） | `ActionType`（36 原动作 + 4 组合） | 36 个技能一一映射；**`StellarSteadyHand` 与 `MaterialMiracle` 无对应项**（评测元数据按实记录）；返回动作前经 `SanitizeCombo` 展开，确保只回传原技能名。 |
| `CraftActionMask` | `SolverConfig.ActionPool` | 按掩码过滤 `RandomizedActionPool` / `DeterministicActionPool`；若掩码开启了 `RapidSynthesis`/`HastyTouch`/`DaringTouch`，可一并传入但需在报告元数据标注 Craftimizer 求解器内部会将其静默忽略。 |

### 评测公平性建议
- **作为基线组别**：
  - 普通配方全宏组：测 `StepwiseGenetic`（与 `Raphael` 模式对照）。
  - 高难/实时步进组：测 `NextActionForked`（固定 `MaxTimeMs`，如 `200ms` / `500ms` / `2000ms`，显式记录 `MaxThreadCount` 和 `MaxStepCount`，避免高难 35–45 步被默认 `MaxStepCount=30` 截断！）。
- **关于不改上游源码原则**：评测上游原生表现时**不要修补 `repo/`**，保留 `Pliant` CP Bug 与 `D<=45` `ImmaculateMend` Bug 作为上游真实能力画像；若未来要做「修复版对照实验」，另开独立配置标记区分。
