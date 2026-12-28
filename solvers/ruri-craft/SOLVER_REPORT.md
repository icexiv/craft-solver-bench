# RURI-Craft G1 本地调研与跑通报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/ruri-craft/](../../adapters/ruri-craft/)。

- 调研对象：`KanoNoUta/ruri-crafting-model`（`v1.0.0-beta.1`）+ `KanoNoUta/ruri-crafting-framework`（`v0.1.0`，commit `6789d18a97cb46c4a400e1e6d6de5a893030eade`）
- 目标目录：`solvers/ruri-craft`
- 测试机器：NixOS Linux (`x86_64`)，AMD Ryzen 9 9950X3D2 (16C/32T)，.NET SDK `10.0.404`，Python `3.12.14`，`onnxruntime 1.27.1`（`CPUExecutionProvider`，单线程），`numpy 2.5.1`

---

## 1. 本地构建与跑通证据

所有仓库、权重、`.venv`、`.dotnet`、`.nuget` 和输出报告均隔离在 `solvers/ruri-craft/` 目录内（总计约 25 MB）：

- 权重文件（`weights/`，按 `metadata.json` 中的 `onnxSha256` 及 `solvers/manifest.json` 校验通过）：
  - `ruri-craft-g1.onnx`（1,815,378 B，SHA-256 `eac1b6dbe7f2963e57910200ae6692f1f969e04e9e1caf878195e74a472a02d3`）
  - `ruri-craft-g1.weights.pt`（1,828,784 B，SHA-256 `2888d2a3e29a88d4d093b08ef73e4a8facfe35ad1ba763a35940aa9e891b8c6a`）
  - `metadata.json`（13,909 B，SHA-256 `3e1c794cf1e16bd35de50d2a1e8472fdf4ba3b533b4f87bd1db4d1e912361bec`）
- C# 核心与工具链（`framework-repo/`）：
  - `Ruri.Core`、`Ruri.Crafting`、`tools/ModelBenchmark`、`tools/TeacherChecks`、`generator/Ruri.Crafting.TeacherData` **零 NuGet 外部依赖**（纯 .NET 10 BCL），离线编译均 0 Warning / 0 Error（`ModelBenchmark` 增量编译 0.98s，首次全量 2.84s）。
  - `TeacherChecks` 回归测试全数通过：Verifier 32 项、Policy 368 项、Search scheduling 17 项、Risk teacher 1,890 项（27 组宇宙高难族 / 27,648 条轨迹）、Hard sample 37136（13 步，minQuality=4560）。
- ONNX 离线推理跑通：
  - 官方 `model-repo/examples/predict.py` 输出 `DelicateSynthesis`（`actionId=12`，`predictedRemainingCalls=0.9852`，`uncalibratedValue=1.0000`）。
  - 官方 `framework-repo/scripts/benchmark_model.py` 在 24 个保存状态 × 2 随机种子 = 48 条续作轨迹上完整跑通，复现了发布页中的 `32/48` vs `32/48` 达标分布。
- 一键复现脚本：
  - 轻量冒烟（约 8 秒）：`./smoke.sh`（校验 SHA-256、编译 `ModelBenchmark`、运行 `predict.py`、运行不含 `torch` 的 `bench_pure_onnx.py` 和 24 题纯 C# `ModelBenchmark.dll`，全程用 GNU `time -v` 采样）。
  - 完整复现（含 `TeacherChecks` 和 48 轨迹 `benchmark_model.py`）：`./smoke.sh --full`。

---

## 2. 模型结构、原生搜索与混合回退机制

### 2.1 RURI-Craft G1 网络结构

代码见 `framework-repo/training/model.py` 与 `training/route_experts.py`，核对 `ruri-craft-g1.weights.pt` 张量如下：

- **双分支 MLP（`ExpertRoutedPolicyNet`）**：总可训练参数 **451,404**（另含 212 个标准化 buffer，共 451,616 个标量）：
  - `general` 分支（225,702 参数 + `InputNormalization(106)` 的 `mean`/`scale` buffer）：来自 `normalized-cosine` 第 179 轮；输入先经训练集统计标准化，再过 `Linear(106→512)→SiLU→LayerNorm→Dropout(0.02)→Linear(512→256)→SiLU→LayerNorm→Dropout(0.02)→Linear(256→128)→SiLU→LayerNorm→Dropout(0.02)`。
  - `expert` 分支（225,702 参数，**无** `InputNormalization`）：来自 `warm-cosine` 第 94 轮，主干宽度与激活完全相同。
  - 两个分支各自带三个输出头：`policy_head(128→36)`、`value_head(128→1→sigmoid)`、`remaining_steps_head(128→1→softplus)`。
- **路由与掩码**：
  - 依据第 20 维（0-based）特征 `craftState.isExpert > 0.5` 做 `torch.where` 选择输出。导出到 ONNX（opset 17，FP32，动态 batch）后，**`Where` 节点会无条件计算两个分支**，因此单次推理算力约等于单网 2 倍。
  - 合法动作由调用方以 `legal_mask[batch, 36]`（bool）传入，图内将非法位置 `policy_logits` 置为 `-10000.0`；推理时需再配合 `np.where(mask, logits, -inf)` 做 `argmax`，且空掩码必须停止。
- **106 维输入特征（FeatureEncoder v2）**：
  - `[0..15]`（16 维）：人物与配方数值（制作力/10000、加工力/10000、CP/2000、等级/100、职业 ID/20、配方等级/1000、耐久/200、进度/100000、品质上限/200000、四个 divider/modifier 除以 1000、`conditionFlags/65535`、`requiredQuality/200000`、`initialQuality/200000`）。
  - `[16..22]`（7 维）：布尔标志（`unlockedManipulation`、`specialist`、`canHq`、`requireHq`、`isExpert`、`isCollectable`、`hasEnhancedGoodCondition`）。
  - `[23..26]`（4 维）：当前耐久/进度/品质/剩余 CP 占上限比例。
  - `[27..37]`（11 维）：步号与各 Buff 剩余回合数（含 `carefulObservationLeft/3`、`expedienceSteps/4`、俭约/掌握/内静/崇敬/改革/阔步/最终确认/坚信）。
  - `[38..50]`（13 维）：一次性技能可用/激活状态与 Buff 激活布尔标志。
  - `[51..61]`（11 维）：当前球色 one-hot（`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`）。
  - `[62..98]`（37 维）：`previousAction` one-hot（36 个动作 + `UnknownOrNone`）。
  - `[99..105]`（7 维）：目标类型 one-hot（`CompleteOnly` / `MeetCollectableThreshold` / `MaximizeHqQuality` / `MaximizeExpectedQuality`）+ `qualityThreshold/max` + `qualityThresholdIsNull` + `requiredQuality/max`。

### 2.2 C# 原生搜索器与“模型优先 + 传统回退”现状

`src/Ruri.Crafting/Solvers/SolverRouter.cs` 实现了四条纯 C# 搜索路径（外加 `ExactPlanVerifier` 穷举所有正概率状态球/成功分支做全结果验证，以及 `SolverCache` LRU 缓存）：

1. **`GlobalCraftSearchSolver`（`GlobalParetoSearch`）**：普通配方且目标为 HQ/收藏品时使用。受 Raphael 启发的 Best-First Branch-and-Bound + 乐观品质上界（`QualityUpperBoundSolver`）+ 可完工下界（`ProgressFeasibilitySolver`）+ Pareto 支配剪枝。在线默认 `AllowStochastic=false`，只用确定性技能。
2. **`DeterministicBeamSearchSolver`**：普通仅完工或专家配方每步确定性基底使用。每层按“当前状态 + 记忆化最短可靠收尾路径”的保守 rollout 打分，保留 `BeamWidth`（在线 24）个节点。
3. **`ExpertPolicySolver`**：专家配方非随机路由时，对每个状态调用短预算 `DeterministicBeamSearchSolver`（节点上限 3000、单节点 ≤80ms）并按转移矩阵展开条件策略树（`ExpertTreeMaxDepth=14`，`ExpertTreeMaxNodes=400`）。
4. **`StochasticExpectimaxSolver`**：开启 `AllowStochastic` 或 `PreferProbabilityAnalysis` 时启用，迭代加深 Expectimax，支持 `Conservative` / `Balanced` / `Aggressive` 三种风险档位。
5. **离线教师专用模块（`generator/`）**：`VerifiedTeacherSolver`（多阶段搜索 + `VerifiedMacroRepair` 针对最高→低品质翻车做局部宏修复 + `VerifiedPolicySearch` + 全分支校验）与 `RiskAwareTeacher`（`CpuCosmicRollout-v2`：在 8 组手写启发式 `ExpertConditionPolicy` 候选里用 64 局筛出最优后，冻结策略跑 1,024 局独立蒙特卡洛并用 Wilson 95% 下界把关，仅允许用于 `cosmic-risk-catalog.json` 内的 224 个 6 级宇宙高难配方）。

**关键事实——公开仓库不包含“模型优先 + 传统回退”的在线执行代码**：
- `model-repo/README.md` 明确写到，模型优先 + 传统回退逻辑存在于作者未开源的本地 Dalamud 插件中（`pluginCompatibility.status = "not-integrated"`），尚未发布插件或完成实机验证。
- 公开的 `framework-repo` 里，`tools/ModelBenchmark/Program.cs` 只提供 `state` / `step` / `solve` 三个 JSONL RPC 操作；`scripts/benchmark_model.py` 把纯 G1 模型和纯 C# 搜索分开跑对照，没有内置混合回退器。
- 若在统一评测里要测“模型优先 + 传统回退”，需要在外层胶水里自行实现，而且**绝对不能拿 G1 输出的 `value` 作为放行/回退条件**（见下文实测探针：7.55 水道高难开局 G1 给 `value = 1.0`）。合理回退触发条件应是：模拟器校验非法 / 进度不可达（`CanPossiblyFinish == false`）/ 剩余步数异常或连续无进展 / 处于非覆盖的高难配方。

---

## 3. 实测性能与资源数据

所有数据均在 Linux x86_64 16C/32T 主机上使用 GNU `time -v` 实测（单线程 CPUExecutionProvider，无头无 GPU）。

### 3.1 进程级耗时、CPU 与峰值内存（`time -v`）

| 评测项 | 耗时 (Wall) | User / Sys | CPU 占用 | 峰值内存 Max RSS | 说明 |
| --- | --- | --- | --- | --- | --- |
| `predict.py`（纯 ONNX 单次推理） | 0.08 s | 0.06 / 0.01 s | 98% | **63,648 KB (62.2 MiB)** | 仅 `numpy` + `onnxruntime`，无 `torch` |
| `bench_pure_onnx.py`（2,400 次 ONNX + 3 项探针） | 1.56 s | 1.65 / 0.05 s | 109% | 111,404 KB (108.8 MiB) | 含子进程 `ModelBenchmark.dll` 与 1s 水道求解 |
| 纯 C# `ModelBenchmark.dll`（24 题 `solve`，1s/题） | 5.76 s | 6.17 / 0.08 s | 108% | **160,572 KB (156.8 MiB)** | 无 Python/ONNX，纯 .NET 10 原生搜索 |
| `TeacherChecks.dll`（全量回归测试） | 10.38 s | 10.74 / 0.07 s | 104% | 127,088 KB (124.1 MiB) | 含 27,648 条宇宙蒙特卡洛轨迹 |
| 官方 `benchmark_model.py`（48 轨迹完整对照） | 33.39 s | 34.66 / 0.50 s | 105% | 590,384 KB (576.5 MiB) | 因 `training/data.py` 顶层 `import torch` 拉高约 460 MiB RSS |

> 注：纯 CPU 推理部署只需 `onnxruntime` + `numpy`，真实进程 RSS 仅约 **62 MiB**，ONNX Session 首次加载耗时 **4.50 ms**。`benchmark_model.py` 峰值 576.5 MiB 是脚本导入 `training/data.py` 误拖入 `torch` 造成的假象。

### 3.2 单步决策延迟（24 题 `g1-cases.jsonl`，100 次重复 / 纯 ONNX 无 `torch`）

| 指标 | 中位数 (Median) | P95 | 均值 (Mean) |
| --- | --- | --- | --- |
| 完整决策（特征编码 + 合法掩码 + ONNX + argmax） | **0.0900 ms**（各题中位数之中位 0.0896 ms） | 0.1401 ms | 0.0977 ms |
| 仅 ONNX 前向（`session.run`） | **0.0354 ms** | 0.0441 ms | — |

### 3.3 24 题 × 2 种子 = 48 轨迹续作对照复现（`reports/continuation-benchmark.json`）

原生搜索器按 `ModelBenchmark/Program.cs` 配置：普通题用 `GlobalParetoSearch`，专家/宇宙题用 `DeterministicBeamSearch`（每步预算 1,000 ms、60,000 节点、深度 64、beam 24、`AllowStochastic=false`）。

| 分组 | 方法 | 达标 / 轨迹 | 完工数 | 单步中位耗时 | 单步 P95 | 累计决策算力 | 共同成功中位步数（30 对） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **全部 (48)** | G1 ONNX | **32 / 48** (66.7%) | 34 | **0.133 ms** | 0.416 ms | 0.081 s | **4.0 步** |
| **全部 (48)** | C# 原生搜索 | **32 / 48** (66.7%) | 32 | 70.47 ms | 520.61 ms | 24.56 s | **3.0 步** |
| 普通配方 (16) | G1 / 原生 | 15/16 vs **16/16** | 16 vs 16 | 0.208 vs 0.799 ms | 0.465 vs 1000.0 ms | 0.009 vs 6.11 s | — |
| 严格专家 (16) | G1 / 原生 | 15/16 vs **16/16** | 16 vs 16 | 0.168 vs 72.17 ms | 0.468 vs 249.9 ms | 0.029 vs 12.12 s | — |
| 宇宙概率 (16) | G1 / 原生 | **2/16** vs 0/16 | 2 vs 0 | 0.111 vs 402.65 ms | 0.256 vs 535.8 ms | 0.042 vs 6.33 s | — |

24 个相同起点的首步对照中位延迟：G1 为 **0.1356 ms**，C# 原生搜索为 **201.00 ms**（比值约 **1,482x**；其中宇宙组 8/8 原生全部 `TimedOut` 返回空动作）。但正如官方也承认的，**在共同成功的 30 对轨迹里，G1 中位多花 1 步（4 步 vs 3 步），在游戏里 1 个 GCD（2~3 秒）即可抹平决策速度优势**；G1 真正的收益点在于避免在线搜索卡顿以及在高难/随机场景下充当候选排序器。

### 3.4 专项边界探针实测结果（`reports/pure-onnx-smoke.json`）

1. **7.55「损毁的水道部件」探针**（rLvl 776，`conditionFlags=1523`，耐久 60，难度 11250，品质 31520，Lv100 属性 5865/5462/664）：
   - C# 模拟器接受该配方（`1523` 在白名单内），但 `DeterministicBeamSearchSolver`（1000 ms，`AllowStochastic=false`）**直接超时无解**（`status=TimedOut`, `action=0`, `elapsedMs=1005.14 ms`, `expandedNodes=0` —— 连根节点保守收尾/基线阶段就把 1s 预算吃光）。
   - G1 给出首步 `Reflect`，预测剩余 `26.77` 步，但 `value` 输出 **`1.0`** —— 实证了 `value` 头在高压困难局完全失真，不能用于判断是否可解。
2. **Lv100 + 内静 10 层 `TrainedFinesse` 探针**：
   - C# `GetLegalActions` 返回 29 个合法动作（含 `TrainedFinesse`, `actionId=109`）；G1 的 36 维动作掩码只有 28 个 `true`，**`TrainedFinesse` 被静默丢弃**。
3. **未知专家 `conditionFlags=2035` 探针**：
   - C# `ModelBenchmark` 严格拒绝执行，返回错误：`Ruleset ruri-1.1 has no modeled expert condition transitions`。

---

## 4. 版本支持、配方边界与断崖点

### 4.1 各版本与配方类型支持情况

| 配方大类 | C# 模拟器 (`ruri-1.1`) | C# 在线原生搜索 | G1 ONNX 模型 | 关键限制 |
| --- | --- | --- | --- | --- |
| **普通配方（5.x~7.x，flags=15）** | 支持 | 强（`GlobalParetoSearch` 16/16） | 较强（留出集 Top-1 92.79%，续作 15/16） | 普通出球固定用 `71/25/4%`（Lv63+），未区分 Lv90~100 终局高品质率下降 |
| **5.x/6.x 天穹街高难**（flags `115/483/499/435/627/995/1011`） | 支持（全部在 19 组 `ExpertProfiles` 内） | 仅确定性可解子集可用 | 有覆盖（`expertStrict` Top-1 78.97%，续作 15/16） | 缺 `TrainedFinesse`；依赖仓促/高速的高压老高难离线搜索容易超时 |
| **7.x 损毁的水道部件**（rLvl 776，flags `1523`） | 支持（`1523` 在表内，含 `Robust`） | **不可用**（1s 确定性 beam 直接超时 `action=0`） | 可推理但不可靠（缺 `TrainedFinesse`，`value=1.0` 失真） | 无专门训练样本覆盖证据，且 `Robust` 作为可观测球色与外部只读 UI 脱节 |
| **7.x 宇宙探索高难**（flags `243/435/515/995/1011/1459/1491/1523`） | 仅支持常规技能，**无临时任务技能** | **基本不可用**（0/16 达标，全 `TimedOut`） | 极弱（续作 **2/16** 达标，训练样本仅占少量） | 184/224 个 6 级宇宙配方带临时技能 `41269`（材料奇迹 `MaterialMiracle`），且 `46843`（宇宙稳手 `StellarSteadyHand`）同样未建模；仅白名单 224 配方参与风险教师 |
| **未来版本新 `ConditionsFlag` / 8.0 技能变动** | **断崖拒绝**（fail closed） | 拒绝 | 盲目输出（无内建校验） | 硬编码 19 组 `ExpertProfiles` 写死在 `ConditionModel.cs` |

### 4.2 源码级断崖点清单

1. **核心技能缺失与动作表不对称**：
   - **缺失 `TrainedFinesse`（工匠的神技，`actionId=109`）**：C# 规则引擎和 `CraftActionCatalog` 均支持该技能，但训练脚本 `ActionVocab.from_records()` 只收集训练集 `legalActions` 里出现过的技能，最终 G1 的 36 维词表里没有 `TrainedFinesse`（反而保留了冗余别名 `Groundwork2` `actionId=9`）。高难 10 层内静收尾阶段模型永远无法使用工匠的神技。
   - **完全未建模宇宙临时技能（`41269` 材料奇迹 `MaterialMiracle` 与 `46843` 宇宙稳手 `StellarSteadyHand`）**：`configs/cosmic-risk-catalog.json` 里 224 条 6 级宇宙高难配方有 184 条携带 `temporaryActionIds: [41269]`，但框架显式设置 `includesTemporaryActions = false` 并禁止建模。
2. **极度稀疏甚至零样本的动作（`metadata.json` 362,342 训练样本统计）**：
   - **0 样本（4 个）**：`DaringTouch` (0)、`QuickInnovation` (0)、`Observe` (0)、`CarefulObservation` (0)。模型对这 4 个在 7.x 高难极其关键的技能几乎不可能主动输出高 logit。
   - **极低样本**：`HeartAndSoul` (6)、`FinalAppraisal` (10)、`RefinedTouch` (74)、`ByregotsBlessing` (80)、`HastyTouch` (82)、`CarefulSynthesis` (89)、`TricksOfTheTrade` (96)。相反 `DelicateSynthesis` 独占 169,537 条（46.8%），呈现明显偏向“普通/速刷满级碾压配方”的数据分布。
3. **`Robust`（强结实）的可观测性假设冲突**：
   - `Ruri` 假设运行在游戏内存插件内，把 `Robust`（bit 10）当作可直接观测的第 11 种球色放进输入特征（第 61 维）和转移表（`Robust → Sturdy` 100%）。
   - 实际客户端 UI（以及外部只读方案如 `icexiv-craft`）屏幕上只显示为 `Sturdy`（结实），无法直接观测 `Robust`。直接喂外部状态时第 61 维恒为 0，在 `Flag=1363/1459/1491/1523` 上会产生分布偏移。
4. **等级压制公式使用 `ClassJobLevel` 而非 `rlvl`**：
   - `CraftSimulator.CalcProgress/CalcQuality` 判断条件是 `if (_craft.StatLevel <= _craft.CraftLevel)`，而 `RecipeExporter` 往 `CraftLevel` 填的是 `RecipeLevelTable.ClassJobLevel`（如 100），不是 `RecipeLevelTable.RowId`（如 740/776）。对满级做满级星级配方刚好能触发 `modifier`，但若出现跨小等级/非标准 `rlvl` 场景，会与 FF14 真实 `ParamGrow` 等级查表逻辑产生细微偏差。
5. **非专家出球概率写死 71/25/4%**：
   - `ConditionTransitionModel.NonExpert` 对 `statLevel >= 63` 一律采用 `Normal 71% / Good 25% / Excellent 4%`，未反映 Lv90~100 终局配方实测约 `86/12/2%` 的高品质率衰减。
6. **专家状态转移表硬编码且标明未做实机验证**：
   - `ConditionModel.cs` 的 19 组 `ExpertProfiles` 直接抄自 Artisan 的社区经验统计，未对新版本做实机重标定；任何未列出的 `ConditionsFlag` 直接报 `Unsupported`。
7. **`value` 预测不可用作置信度或胜率估计**：
   - 训练集几乎全是教师筛选通过的成功状态，缺乏失败轨迹负样本，导致高难/必败状态下 `value` 仍接近 `1.0`。

---

## 5. 接入统一题目源（`icexiv-craft`）的胶水接口方案

以 `icexiv-craft`（`craft-sim` 的 `ExpertRecipeSpec`、`CrafterProfile`、`CraftSimState`、`ExpertAction`）为参考题目模型，对接 RURI-Craft G1 有两条可行接入路径，推荐 **Path A（纯 ONNX 进程内推理）** 作为主评测路径，**Path B（C# `ModelBenchmark.dll` 桥接）** 作为对比其原生搜索器时的对照组。

### 5.1 推荐接口架构

- **Path A（评测 G1 策略模型本体 —— 零 .NET / 零 PyTorch 依赖）**：
  - 直接用 Rust `ort`（或轻量 Python `onnxruntime` + `numpy` worker）加载 `weights/ruri-craft-g1.onnx`，输入从 `icexiv-craft` 统一题目源实时编码的 `float32[1, 106]` 和 `bool[1, 36]`，单步推理延迟 <0.1 ms、RSS ~62 MiB。
  - **重要**：合法动作掩码必须由统一模拟器（`icexiv-craft::craft-sim`）计算后映射到 Ruri 36 维索引，再用统一模拟器执行一步并推进环境，才能与其他求解器（CraftZero / Artisan / Craftimizer / Raphael / BestCraft）在**完全一致的物理公式与随机种子**下公平评测。
- **Path B（评测 Ruri 原生 C# 搜索器或混合模式）**：
  - 复用已编译的 `ModelBenchmark.dll`（stdin/stdout JSONL 常驻子进程，每次请求 `{"op":"solve","craftState":...,"stepState":...,"goal":...,"timeMs":1000}`），进程常驻避免重复启动 .NET CLR（单次启动开销约 60~100 ms）。
  - 如需同时测 Ruri 声称的“模型优先 + 搜索回退”混合策略，可在胶水层做一层确定性安全网：先调用 G1 取 top-1 动作，若 G1 返回动作不在统一模拟器合法集合内，或在当前状态进度接近上限/耐久危险区（例如剩余步数触发安全阈值或无法在确定性收尾内完工）时，回退到 `ModelBenchmark.dll` 的 `solve`（或直接记录为 G1 失败，与纯 G1 分开统计）。

### 5.2 字段映射表（`icexiv-craft` → Ruri 106 维输入）

| `icexiv-craft` 字段 | Ruri `CraftState` / `StepState` / `Goal` 字段 | 映射规则与注意事项 |
| --- | --- | --- |
| `CrafterProfile.{craftsmanship, control, cp, level, job}` | `statCraftsmanship`, `statControl`, `statCP`, `statLevel`, `classJobId` | `DoHJob as u8` 与 Ruri `ClassJobId` 均为 `8..=15`，完全一致；属性需传含食药专家加成的最终值 |
| `CrafterProfile.{specialist, manipulation}` | `specialist`, `unlockedManipulation` | 直接映射；若装备 1.75x 卓越主手则置 `hasEnhancedGoodCondition=true`，否则 `false` |
| `ExpertRecipeSpec.{max_durability, max_progress, max_quality}` | `craftDurability`, `craftProgress`, `craftQualityMax` | 直接映射 |
| `ExpertRecipeSpec.{progress_divider, progress_modifier, quality_divider, quality_modifier}` | `craftProgressDivider` 等 4 字段 | 直接映射 |
| `ExpertRecipeSpec.recipe_level` (`rlvl`) | `craftLevel` | **注意**：Ruri `craftLevel` 填的是 `ClassJobLevel`（如 `100`/`90`/`80`），不是 `rlvl`（`776`），必须从配方表取 `ClassJobLevel` 传入，否则会破坏 `TrainedEye` 等级差与特征归一化尺度 |
| `ExpertRecipeSpec.{is_expert, conditions_flag, is_collectable}` | `isExpert`, `conditionFlags`, `isCollectable` | 普通配方 `conditionFlags=15`；高难配方直接传 EXD `ConditionsFlag`（如水道 `1523`） |
| `CraftSimState.{step, durability, progress, quality, cp}` | `index`, `durability`, `progress`, `quality`, `remainingCP` | 注意步号：`Ruri` `stepState.index` 为 **1-based**（开局 = 1），若上游为 0-based 需 `+1` |
| `ExpertBuffs.*` | `wasteNotSteps`, `manipulationSteps`, `innerQuietStacks`, `venerationSteps`, `innovationSteps`, `greatStridesSteps`, `muscleMemorySteps`, `expedienceSteps` (0/1), `carefulObservationLeft`, `heartAndSoulAvailable/has*`, `trainedPerfectionAvailable/has*`, `quickInnovationAvailable` | `icexiv-craft` 无 `FinalAppraisal`，对应 `finalAppraisalSteps=0`, `hasFinalAppraisal=false` |
| `CraftCondition`（10 种） | `stepState.condition`（11 种） | 10 种同名一对一映射；`Robust`（第 61 维）在外部观测下恒置 `0.0`（以 `Sturdy` 传入） |
| `ExpertCombo` / 上一步动作 | `stepState.previousAction` | 直接传上一步已执行动作名；若上一步是 `TrainedFinesse` 或 `StellarSteadyHand`（不在 Ruri 36 词表内），落入 `UnknownOrNone`（第 98 维） |
| 统一效用目标 (`infer_utility_profile`) | `goal.kind`, `goal.qualityThreshold`, `goal.requiredQuality` | 纯完工→`CompleteOnly`；硬门槛/收藏品/高难→`MeetCollectableThreshold`（填 `target_quality`）；普通满品 HQ→`MaximizeHqQuality`（`qualityThreshold=max_quality`） |

### 5.3 动作空间双向映射差异

| 差异项 | `icexiv-craft` (`ExpertAction`, 35) | Ruri G1 (`actionVocab`, 36) | 胶水处理方式 |
| --- | --- | --- | --- |
| `MasterMend` vs `MastersMend` | `MasterMend` | `MastersMend` (`id=300`, idx 22) | 名称显式映射 |
| `Groundwork2` (`id=9`, idx 6) | 无（与 `Groundwork` 同一技能） | 与 `Groundwork` (`id=6`, idx 4) 并存 | 在 `legal_mask` 中**始终屏蔽 `Groundwork2` (idx 6 = false)**，只保留 `Groundwork` (idx 4)，避免模型输出冗余动作 |
| `TrainedEye` (`id=112`, idx 18) | 无（高难不含） | 有 | 在高难/无该技能的统一题目里将 idx 18 置 `false`；普通低级题如允许则放开 |
| `FinalAppraisal` (`id=700`, idx 35) | 无 | 有（训练仅 10 样本） | `legal_mask[35] = false`（或按题目源技能集合决定） |
| `TrainedFinesse`（工匠的神技） | 有（bit 18） | **缺失** | G1 无法输出该技能，属于算法本身能力缺口，如实计入 Benchmark 成绩 |
| `StellarSteadyHand`（宇宙稳手） | 有（bit 34） | **缺失** | G1 与 Ruri C# 均无法输出，如实计入宇宙探索子集成绩 |

### 5.4 接入约束提醒

1. **不要重复标准化**：`general` 分支的 `mean/scale` 已烘焙进 ONNX 图内，胶水只需按 `metadata.json` 指定的固定分母缩放（如 `/10000`、`/2000`）。
2. **禁止读取未校准的 `value`**：只使用 `policy_logits`（经 `legal_mask` 掩码后 `argmax`）和可选的 `remaining_steps` 日志字段。
3. **版本校验**：加载模型前核对 `metadata.json` 中的 `contractId == "ruri-craft-features-v2-actions-36"` 与 `onnxSha256`。
