# 老牌与历史 FF14 生产求解器调研报告

> 注：本文为上游求解器调研笔记；实际统一接入实现与基准评测结果见根目录 [REPORT.md](../../REPORT.md) 与 [adapters/legacy/](../../adapters/legacy/)。

调研目录：`solvers/classic-and-legacy`  
调研日期：2026-12-27  
运行环境：Linux x86_64，`rustc 1.97.1`、`g++ 15.3.0`、`bun 1.4.5`、`python3`；全程无头，所有克隆与构建产物均隔离在各自子目录内。

---

## 1. 总览与版本断崖对比

| 求解器 | 仓库 / 地址 | 语言与核心算法 | 最新提交与版本截止 | 最高 `rlvl` / 玩家等级 | 本地跑通 | 冒烟耗时 / Max RSS | 7.x 核心技能 | 高难球色 / 宇宙探索 | 统一 Benchmark 接入状态 |
|---|---|---|---|---|---|---|---|---|---|
| **Crafty** | `alostsock/crafty` | Rust，单人确定性 MCTS + 剪枝 | `ea4652f` (2026-04-30) **7.5** | `770` (表至 `799`) / Lv100 | 是（release CLI） | 0.14s / 13.7 MB | 确定性技能齐全（含巧夺天工/工匠绝技/精炼加工/快速改革） | **无任何球色**（纯通常态），无冒进/宇宙技能 | **已接入**（`adapters/legacy/crafty`，7.x 确定性宏 MCTS 基线） |
| **Teamcraft** | `ffxiv-teamcraft/crafting-solver` | TS，遗传算法（线性模式评估） | `75327ab` (2021-12-06) **6.0 初** | 依赖 `simulator@3.0.6` / Lv90 | 需锁旧版 `simulator@3.0.6`（`bun`） | 0.03s / 62.5 MB | 全缺（升级到 7.x `simulator@3.7.3` 直接导入崩溃） | 评估开 `run(true)` 忽略球色与概率，缺好兆头/强韧/宇宙技能 | **已接入**（`adapters/legacy/teamcraft`，作为 ≤6.0 历史对照并实测版本断崖） |
| **FCO** | `doxxx/ffxiv-craft-opt-web` (`ffxiv-solver`) | JS Web Worker GA (`yagal`)；另有 2013 Scala 2.0 原型 | `5e2dc8f` (2020-04-01) **5.21**；`4a3a91c` (2013-09) **2.0** | `480`（建议值表至 `520`）/ Lv80 | 是（`bun` `vm` 离线跑 `worker.js`） | 0.07s / 58.3 MB | 全缺（5.x 公式与技能体系） | 仅普/高/最高/低；无高难球色与宇宙探索 | **已接入**（`adapters/legacy/fco`，作为 ≤5.21 历史对照并实测版本断崖） |
| **FFxivPythonCraft** | `nyaoouo/FFxivPythonCraft` | Python，手写 4 阶段规则树 + Stage3 BFS | `78c958d` (2021-05-10) **5.31–5.41** | 仅 `{480, 511, 513}` / Lv80 | 是（stub 掉 Windows TTS/读球后独立运行） | 1.10s / 37.2 MB | 全缺（连 6.x 技能也没有） | 仅 5.x 天穹街 3/4 期球色；无好兆头/强韧/宇宙探索 | **已接入**（`adapters/legacy/ffxiv-python-craft`，仅覆盖 5.31–5.41 天穹街 2 题） |
| **AdvancedTouch** | `Vikingeets/advancedtouch` | C++17，多线程蒙特卡洛 GA（`solve`/`step`/`autostep`/`-p`） | `550712a` (2023-05-19) **6.4** | `650` / Lv90（硬截断 `>90`） | 是（GCC 15 原生编译） | 0.01s / 4.9 MB（`solve`）；0.10s / 7.3 MB（`-p`） | 全缺（无 Lv91–100 技能与配方表） | 有 6.3 辉煌工具/好兆头/5.x–6.x 高难球；缺强韧/宇宙探索 | **已接入**（`adapters/legacy/advancedtouch`，覆盖 ≤6.4 历史对照并实测 7.x 断崖） |
| **ffxiv-crafting-mcts** | `hantaoyin/ffxiv-crafting-mcts` | C++14，自写 MLP + UCT AlphaGo Zero 自博弈原型 | `4eb4791` (2019-11-17) **4.x -> 5.0 残缺** | 硬编码单个 70 级 3 星配方 | 是（GCC 15 原生编译，2s 限停） | 2.00s（限停）/ 97.5 MB | 全缺（含 5.2 已删的「新颖」） | 仅模拟 75% 通常 + 25% 高品质，无高难与宇宙机制 | **未接入**（单配方硬编码，无配方输入与推理接口） |
| **Thiria (Thal's Tools)** | `https://thiria.com/expert/` | 前端多线程 Emscripten C++/WASM (`multiexpert.wasm`, 113 KB) | `v7.58.39` (2026-12-26) **7.58** | Lv70–100（全量现网配方） | **未执行（闭源）** | — | 完整支持 7.x（含巧夺天工/冒进/宇宙工具 9+） | 完整支持（含强韧、好兆头、宇宙稳手、任务指令 2） | **未接入**（闭源 WASM，不纳入离线评测） |

---

## 2. 7.x 关键版本断崖对照点

为了在评测横轴上准确标定各老求解器的失效位置，下面列出 6.0 -> 7.5 之间最容易导致旧求解器直接失效或算错的机制节点：

1. **6.0 数值与技能体系重构（5.x 求解器的绝对断崖）**
   - 进展/品质基础公式由 5.x 的 `SuggestedCraftsmanship/SuggestedControl + LevelDifferenceFactors` 改为 `ProgressDivider/QualityDivider + ProgressModifier/QualityModifier`。
   - 移除主动技能「内静」（18 CP，上限 11 层），改为 11 级被动 0–10 层；移除「专心加工」「元素之美名」「元素之印记」；「闲静」由 24 CP / 100 效率改为 6 CP / 300 效率。
   - 新增「俭约制作」（Lv88）、「工匠的神技」（Lv90）、「专心致志」（Lv86 专家）与 6.0 重做的「上级加工」连击。
2. **6.3–6.4 高难/辉煌工具机制**
   - 新增「好兆头」（Good Omen，下回合必高品质）与辉煌主手高品质 1.75× 品质倍率。
3. **7.0 黄金的遗产核心技能与连击变动（6.x 求解器的绝对断崖）**
   - 等级上限 Lv90 -> Lv100，配方等级表突破 `rlvl 690`（7.5 已达 `rlvl 770+`）。
   - **删除「注视制作」「注视加工」**（`FocusedSynthesis` / `FocusedTouch`），将「观察 -> 18 CP 上级加工」并入「上级加工」连击。
   - 新增 Lv92「精炼加工」（`Refined Touch`，加工后连击额外 +1 层内静）、Lv94「精密制作」进展效率强化（100 -> 150）、Lv96「冒进」（`Daring Touch`，仓促成功触发「工匠的良机」`Expedience`）、Lv96「快速改革」（`Quick Innovation`，专家技能）、Lv98「巧夺天工」（`Immaculate Mend`，112 CP 回满全部耐久，俗称 7.x 大精修）、Lv100「工匠的绝技」（`Trained Perfection`，一次免耐久消耗）。
4. **7.21–7.5 宇宙探索与高难状态扩展**
   - 新增宇宙探索专属行动：「宇宙稳手」（`Stellar Steady Hand`）、「素材奇迹」（`Material Miracle` / 任务指令 2）。
   - 7.41 宇宙探索高难配方新增球色「强韧」（`Robust`，本步耐久减半且下步必「结实」`Sturdy`）；宇宙工具 9 阶段以上沿用高品质 1.75× 品质倍率。

---

## 3. 各求解器逐项核查

### 3.1 Crafty (`crafty/`)

- **源码与版本**：`alostsock/crafty`（commit `ea4652f`，2026-04-30 `update for 7.5`）。数据表 `crafty/data/Recipe.csv` 收录 14,909 条配方（最高 `rlvl 770`，含 480 条标记 `IsExpert=True` 的配方），`RecipeLevelTable.csv` 到 `799`。
- **算法与构建**：Rust 实现的单人确定性 MCTS（`crafty/src/simulator.rs`、`tree.rs`），在 `CraftState::set_available_moves`（`craft_state.rs:133-289`）中带有大量手工剪枝规则，并用 `rayon` 做多树并行池。
  - 编译注意点：`Cargo.lock` 锁在 `wasm-bindgen 0.2.84`，在 `rustc 1.97.1` 下报错要求 `>= 0.2.88`；执行 `cargo update -p wasm-bindgen --recursive` 升到 `0.2.131` 后顺利编出 `crafty/target/release/crafty`（1.3 MB）。
  - CLI 注意点：`cli/src/main.rs` 强绑定 `dialoguer` 交互式选配方与确认，无非交互命令行参数；此外 CLI 构造 `CraftOptions` 时直接用了 `..Default::default()`，导致 `use_manipulation` 默认是 `false`（实测也未开启掌握）。
- **本地冒烟**：通过 `crafty/smoke_crafty.py` 用 PTY 驱动 release CLI 跑 Lv100 `rlvl 690` 配方（5000/5000/650，100k iterations，`--seed 42`），搜索耗时 **0.131s**，整进程 **0.14s / 13.7 MB RSS**，输出 13 步合法序列并使用了 7.0 的 `Trained Perfection`。
- **精确断崖证据**：
  - 支持 7.0 确定性技能：`action.rs:200-239` 实现了 `RefinedTouch`、`DelicateSynthesisTraited` (150%)、`QuickInnovation`、`ImmaculateMend`、`TrainedPerfection`。
  - **完全不支持球色与概率技能**：`craft_state.rs` 里根本没有 `condition` 字段；`action.rs` 中将 `HastyTouch`、`RapidSynthesis`、`TricksOfTheTrade`、`FinalAppraisal`、`PreciseTouch`、`IntensiveSynthesis`、`DaringTouch` 全部注释掉，也无 `HeartAndSoul`、`CarefulObservation`、`StellarSteadyHand`、`MaterialMiracle`。即便 `Recipe.csv` 里有高难配方，它也只会按纯通常态做宏搜索。
  - **计算精度瑕疵**：`craft_context.rs:41-55` 用 `f32` 计算基础进展/品质系数，README 自承与游戏内存在轻微舍入误差。
- **接入状态**：**已通过 `adapters/legacy/crafty/` 纳入统一基准评测**，直接调用 `crafty` library crate（绕过交互式 CLI 并显式设置 `use_manipulation` / `use_delineation`），作为 7.x 确定性普通配方 MCTS 基线。

### 3.2 Teamcraft (`teamcraft/`)

- **源码与版本**：
  - `ffxiv-teamcraft/crafting-solver` 停更于 `75327ab`（2021-12-06 `chore: update to Endwalker`，`package.json` 版本号停在 `1.3.2`，`devDependencies` 为 `@ffxiv-teamcraft/simulator: ^3.0.6`）。
  - 同组织底层模拟器 `ffxiv-teamcraft/simulator` 仍在持续维护（`74e167a`，2026-04-29，v3.7.3，已包含 7.x 技能与 `StepState.ROBUST`）。
- **本地验证（`bun`）**：
  - 搭配现网 7.x `simulator@3.7.3` 运行 `crafting-solver/src/solver.ts` 直接抛出导入崩溃：`SyntaxError: Export named 'FocusedSynthesis' not found`。
  - 在 `teamcraft/smoke/` 中通过 `bun install` 锁定 `@ffxiv-teamcraft/simulator@3.0.6`（6.0 初版本）后，`smoke_teamcraft.ts` 可在 **0.03s / 62.5 MB RSS** 跑通 Lv90 `rlvl 560` 测试用例。
- **精确断崖证据**：
  - `src/solver.ts:10-11, 224, 244-245` 硬编码导入并使用 7.0 已删除的 `FocusedSynthesis`、`FocusedTouch`。
  - `src/solver.ts:235-238` 仍判断 `Buff.INNER_QUIET.stacks === 11`（5.x 规则，6.0 已改为 10 层上限），说明 2021 年末的 Endwalker 适配本身就未收尾。
  - 评估函数 `src/solver.ts:88, 117` 调用 `simulation.run(true)`（线性模式，跳过概率与球色校验），导致冒烟输出里直接混入无保护的 `HastyTouch`、`FocusedSynthesis`、`PreciseTouch`、`RapidSynthesis`，缺乏实际可用性。
  - 完全缺失所有 7.x 技能（`ImmaculateMend`、`RefinedTouch`、`TrainedPerfection`、`QuickInnovation`、`DaringTouch`、`StellarSteadyHand`、`MaterialMiracle`）以及 `GOOD_OMEN` / `ROBUST` 球色。
- **接入状态**：**已通过 `adapters/legacy/teamcraft/` 纳入统一基准评测**（锁定 `@ffxiv-teamcraft/simulator@3.0.6`），覆盖 2.x–6.0 历史对照并实测 6.x/7.x 版本断崖。

### 3.3 FCO (`fco/`)

- **源码与版本**：
  - `doxxx/ffxiv-craft-opt-web` 停更于 `5e2dc8f`（2020-04-01，`feat(actions): add support for Groundwork`），精确截止在 **Patch 5.21（暗影之逆焰中期）**。`app/data/recipedb/*.json` 共 8 个职业表，最高配方为 `rlvl 480`（天穹街二期 / 新伊修加德 80 级 3 星）；`ffxivcraftmodel.js` 中 `LevelTable` 最大键为 Lv80，`SuggestedCraftsmanship/SuggestedControl` 仅预填到 `520`。
  - `doxxx/ffxiv-solver` 停更于 `4a3a91c`（2013-09-23），是 FFXIV 2.0 重生之境时期的 Scala 遗传算法原型（`SimulationBase.scala` 仍保留「稳手」「渐进」「精修 II」、90% 成功率基础制作），无实际复用价值。
- **本地离线运行（`bun`）**：`app/js/solver/worker.js` 仅依赖纯 JS 文件（`String.js`、`yagal/*`、`seededrandom.js`、`actions.js`、`ffxivcraftmodel.js`、`easimple.js`、`eacomplex.js`），不依赖浏览器 DOM。通过 `fco/smoke_fco.js` 用 `vm` 沙箱提供 `importScripts`/`postMessage`，可在 `bun` 中完全离线跑通 Classic GA（Lv80 `rlvl 480`，40 代 × 100 种群，**0.07s / 58.3 MB RSS**，产出 16 步可行序列）。
- **精确断崖证据**：
  - `actions.js` 停留在 5.2：保留主动「内静」（18 CP）、元素技能（`brandOfTheElements`/`nameOfTheElements`）、「专心加工」、「注视制作/加工」，「闲静」仍为 24 CP / 100 效率；缺失全部 6.x 与 7.x 技能。
  - `ffxivcraftmodel.js:73-81` 使用 5.x 旧进展/品质公式；`ffxivcraftmodel.js:552-640` 仅支持 `Normal`/`Good`/`Excellent`/`Poor` 四态，完全不支持任何高难球色或 7.x 宇宙探索机制。
- **接入状态**：**已通过 `adapters/legacy/fco/` 纳入统一基准评测**，在 Bun 沙箱中离线运行经典 GA，覆盖 ≤5.21 历史配方并实测 6.0 后的断崖位置。

### 3.4 FFxivPythonCraft (`ffxiv-python-craft/`)

- **源码与版本**：`nyaoouo/FFxivPythonCraft`（最后提交 `78c958d`，2021-05-10，已归档停止维护）。
- **算法核查**：读完 `solver_v2/` 全部源码，确认为 **手写四阶段状态机规则树 + 阶段三有界 BFS**，并非通用搜索求解器，且**仅对应 5.31–5.41 天穹街 3/4 期，而非 6.x**：
  - `Stage1.py` / `Stage1_s4.py`：硬编码开局「闲静 -> 崇敬 + 高速制作」推满进度前一步，按球色（绿球插掌握/精修、红球集中加工/秘诀、黄球专心加工、紫球插长效 buff、深蓝球推进度）分流；CP < 300 或高速失败 > 3 次直接返回 `terminate`。
  - `Stage2.py`：硬编码用专心加工/俭约加工/仓促把内静叠到 8 层以上。
  - `Stage3.py`：以 8 秒限时做宽度优先搜索（BFS），动作集限定 `{阔步, 改革, 俭约, 观察}` 与 `{坯料加工, 集中加工, 俭约加工, 注视加工}`，假设后续全白球，并为收尾硬预留 `cpReq = 131`、`durReq = 21`。
  - `Stage4.py`：写死收尾连招 `[阔步, 改革, 观察, 注视加工, 阔步, 比尔格的祝福, 制作]`，并用硬编码的天穹街三档分数线 `[58000, 65000, 74000/77000]` 决定是否在比尔格前用「设计变动」赌红球。
- **脱离 ACT 独立运行评估**：
  - 入口 `FFxivCraftHelper.py` 依赖 ACT Triggernometry、Windows SAPI (`win32com.client`) 与游戏内存/OCR 读球（`FFxivCraftMem.py`），在 Linux 上直接运行会因 `win32com` 报错。
  - 但核心 `core/Simulator/*` 与 `solver_v2/stages/*` 为纯 Python。通过 `ffxiv-python-craft/smoke_pycraft.py` 注入 `TTS` 与 `GetBall` 桩模块并关闭 `MemoryFixStatus`/`Log`，**可在无 ACT、无 Windows 环境下完整跑通 5.3 天穹街 3 期高难配方**（`rlv=511`，50 耐久，11126/82400）：耗时 **1.10s / 37.2 MB RSS**，28 步走完 Stage 1–4 达到满进度、82400/82400 满品质。
- **精确断崖证据**：
  - `core/Simulator/Definitions.py:13-17` 中 `suggestProp` **全库只有 `{480, 511, 513}` 三条记录**，输入任何其他 `rlv`（哪怕 5.x 普通配方或 6.x 配方）都会 `KeyError`。
  - `core/Simulator/Skills.py` 完全停在 5.x（主动内静 11 层、专心加工、注视加工/制作、元素之美名/印记、24 CP 闲静；且 `Groundwork` 第 276 行存在将 `currentDurability < self.cp` 写反的明显 bug），**缺少全部 6.x 与 7.x 技能**。
  - `Balls.py` 仅覆盖 5.x 天穹街球色（白/红/蓝/绿/黄/深蓝/紫/彩/黑），不含 6.3「好兆头」、7.41「强韧」与宇宙探索机制。
- **接入状态**：**已通过 `adapters/legacy/ffxiv-python-craft/` 纳入统一基准评测**，仅对支持的 5.31–5.41 天穹街 2 道配方（`rlvl 511/513`）求解，其余配方明确上报 `supported=false`。

### 3.5 AdvancedTouch (`advancedtouch/`)

- **源码与版本**：`Vikingeets/advancedtouch`（commit `550712a`，2023-05-19 `Initial update for 6.4`，含 6.3 辉煌工具与 `rlvl 611` 高难球色支持）。
- **语言与构建**：C++11/17 + `rapidjson` 子模块（仓库仅附 VS `.sln/.vcxproj`，无 CMake/Makefile）。初始化 `rapidjson` 子模块后，在 GCC 15 下补齐三个缺失的标准头文件（`-include condition_variable -include cstring -include algorithm`）即可零改代码编译通过，产物 `advancedtouch/build/advancedtouch`（326 KB）。
- **功能与本地冒烟**：
  - 支持 `single`、`multi`、`solve`、`step`、`autostep` 五种模式，目标支持 `-q`（HQ 率）、`-m`（最大品质）、`-c`（收藏价值阈值）、`-p`（天穹街/收藏品分档积分）。
  - `solve` 冒烟（Lv9 CRP Ash Lumber，150 代 × 100 种群 × 50 模拟，4 线程）：**0.01s / 4.9 MB RSS**，100% 完成（默认 `examples/options.json` 5000 代全量跑完需 60.86s / 59.5 MB RSS）。
  - `-p` 积分模式冒烟（`examples/grade2-expert.json`，`rlvl 481`）：**0.10s / 7.3 MB RSS** 正常跑通；但如其 README 自身所言，纯 GA 在高难配方上很难稳定够到最低交货分档。
  - `autostep` 经验证可在 2s 内连续完成十余次步进模拟（`stepwise.cpp:643` 写了无退出条件的 `while (true)`，需外部超时中止）。
- **精确断崖证据**：
  - **截止点明确为 Patch 6.4 / Lv90**：`RecipeLevelTable.csv` 最高 `rlvl 650`，`levels.cpp:64` 中 `mainToRlvl` 硬写 `if (level > 90) level = 90`。
  - **缺全部 7.x 技能与 6.x 专家技能**：`craft.h:8-53` 保留了 7.0 已删的 `focusedSynthesis`/`focusedTouch`，缺「精炼加工」「冒进」「快速改革」「巧夺天工」「工匠的绝技」「精密制作 94 级 150% 特性」「观察 -> 上级加工连击」，也未实现 6.x 专家技能「专心致志」「设计变动」及宇宙探索技能。
  - **高难球色表硬编码**：`craft.cpp:150-175` 仅对 `rlvl == 611` 和 `rlvl == 513` 写了特定概率表，其他高难退回 5.21 球色；虽然有 `goodomen` 枚举与转换，但缺 7.41「强韧」（`Robust`）。
- **接入状态**：**已通过 `adapters/legacy/advancedtouch/` 纳入统一基准评测**，覆盖 ≤6.4 配方（含天穹街与 6.x 高难对照），7.x 配方因硬截断 Lv90 上报 `supported=false`。

### 3.6 ffxiv-crafting-mcts (`ffxiv-crafting-mcts/`)

- **源码与版本**：`hantaoyin/ffxiv-crafting-mcts`（2018-08-19 针对 4.x 红莲之狂潮首提交，2019-11-17 commit `4eb4791` 做过一次不完整的 5.0 适配）。单文件 C++14（`ffxiv-crafting-mcts.C`，1314 行），无第三方依赖；GCC 15 下仅需 `-include memory` 即可编译出 `ffxiv-crafting-mcts/build/ffxiv-crafting-mcts`（64 KB）。
- **本地冒烟**：`main()`（第 1306–1313 行）是无限自博弈训练循环 `for (;;) { driver.simulate(); driver.train(); }`，无命令行参数，也无模型存盘或推理模式。用 `timeout 2s` 验证可正常启动并进入 MCTS+MLP 循环（**2.00s / 97.5 MB RSS**，exit 124）。
- **无法适配 7.x 的硬性原因**：
  1. **单配方硬编码 + 拟合经验曲线**：`ffxiv-crafting-mcts.C:237-250` 将单一配方（Lv70 3 星 2 级意力幻药，540 CP / 70 耐久 / 5645 进展 / 37432 品质）写死为全局常量，品质计算直接用拟合二次公式 `1 + 0.01*c*(1 + 0.0001*c)` 乘以实测系数 `base_quality_coef`/`ig_quality_coef`，没有属性到进展/品质的游戏公式。
  2. **4.x/5.0 过期动作空间写死进神经网络维度**：`Action::NumActions = 29` 写死在 `MLP` 权重与 `std::array<double, 29>` 中，内含 5.2 已删的「新颖」（`Ingenuity`）、6.0 已删的主动「内静」「专心加工」「再利用」（`Reuse`）以及 7.0 已删的「注视制作/加工」，缺少 5.2 新增的「崇敬」「坯料制作」及全部 6.x/7.x 技能。
  3. **球色建模失真**：`RandomlyGenNextCondition`（第 118–134 行）实际上只按 75% 通常 / 25% 高品质采样，连最高品质都未采样，无任何高难与 7.x 状态。
  4. **工程上不可作为求解器调用**：单配方从零 CPU 训练需 4–5 天，无参数化输入、无权重加载、无在线求解接口。
- **接入结论**：**不接入**（纯 2018–2019 学术/学习型 AlphaGo Zero 原型）。

### 3.7 Thiria / Thal's Tools (`thiria/`)

- **只读调研结果**：直接请求 `https://thiria.com/expert/`、`./index.js?v=7.58.39`、`./expert.js?v=7.58.39`、`./multiexpert.js?v=7.58.39`、`./guide/` 与 `https://thiria.com/optimo/` 及 `multiexpert.wasm` 响应头，全程 HTTP 200 无反爬拦截，站点更新至 **`v7.58.39`（2026-12-26）**。
- **架构判定：100% 前端纯 WASM 多线程本地求解，无后端求解接口**：
  - Apache 响应头显式下发 `Cross-Origin-Opener-Policy: same-origin` 与 `Cross-Origin-Embedder-Policy: require-corp` 以启用 `SharedArrayBuffer`。
  - `index.js` 启动模块 Web Worker `expert.js`，由 Emscripten 胶水以 `same-origin` 方式拉取 `multiexpert.wasm`（体积仅 **116,082 字节 / 113 KB**，`content-type: application/wasm`），并拉起 `em-pthread` 线程池（`multiexpert.js`）在浏览器本地并行搜索。
  - `expert.js` 中 `cwrap` 导出了完整的步进求解 C ABI（`setVersion`、`setPlayer`、`setItem`、`setOptions`、`request_create`、`request_setConditionIndex`、`request_recommend`、`request_perform`、`request_simulate`、`request_getHasNormalFinisher`、`request_getHasPanicFinisher` 等）；未发现任何向外部 API 或服务器提交配方/求解状态的请求。
- **版本覆盖能力**：支持 **Patch 7.58** 完整规则，包括 Lv70–100 高难与普通配方、7.0 全技能（含巧夺天工/冒进/工匠的良机/快速改革/工匠的绝技）、专家技能（专心致志/设计变动）、宇宙探索技能（宇宙稳手/任务指令 2）、宇宙 9+ / 辉煌工具 1.75× 高品质倍率，以及「好兆头」「强韧」等全套高难球色。
- **离线接入评估**：虽然技术上是纯前端小体积 WASM，但该站**无公开源码仓库、无开源许可协议、仅以压缩混淆 JS + 编译后 WASM 闭源分发**。在公开评测仓中直接抽取或再分发闭源二进制既不合规也无法审计算法细节，因此**明确标注为闭源（Closed-Source WebAssembly），不纳入离线胶水层**，仅作网页人工对照参考。

---

## 4. 统一 Benchmark 接入汇总

`Crafty`、`AdvancedTouch`、`Teamcraft`、`FCO` 与 `FFxivPythonCraft` 均已通过 `adapters/legacy/` 纳入 20 求解器统一基准评测（在各自支持的版本区间内实际评测，超出版本边界按协议返回 `supported=false`），完整成绩见根目录 [REPORT.md](../../REPORT.md)：

| 状态 | 求解器 | 适配器与评测定位 |
|---|---|---|
| **已接入（7.x 确定性基线）** | **Crafty** | `adapters/legacy/crafty/`：直接调用 `crafty` crate，作为 7.x 确定性宏 MCTS 基线与 `raphael-rs`、`craftimizer`、`bestcraft` 同场对比。 |
| **已接入（≤6.4 历史对照）** | **AdvancedTouch** | `adapters/legacy/advancedtouch/`：覆盖 ≤6.4 配方（含部分 5.x/6.x 高难），7.x 上报 `supported=false`。 |
| **已接入（≤6.0 / ≤5.21 / 5.3–5.4 历史对照）** | **Teamcraft / FCO / FFxivPythonCraft** | `adapters/legacy/{teamcraft,fco,ffxiv-python-craft}/`：实测不同年代老求解器的历史覆盖区间与版本断崖表现。 |
| **未接入（闭源）** | **Thiria** | 纯前端 113 KB WASM 但无公开源码与开源许可，不纳入离线自动化评测。 |
| **未接入（单配方原型）** | **ffxiv-crafting-mcts** | 硬编码单一 70 级配方，无配方输入与推理接口，仅保留为参考仓库（`reference_only`）。 |

---

## 5. 冒烟验证汇总

执行 `bash solvers/classic-and-legacy/smoke.sh` 可一键复现全部 6 个可运行求解器的最小冒烟并输出耗时与 Max RSS（`smoke.sh` 实测汇总见下）：

| 用例 | 命令入口 | 耗时 (wall) | Max RSS | 退出码 |
|---|---|---:|---:|---:|
| `crafty (cli)` | `python3 crafty/smoke_crafty.py` | 0.14s | 13,732 KB (13.4 MiB) | 0 |
| `teamcraft (bun)` | `bun run teamcraft/smoke/smoke_teamcraft.ts` | 0.03s | 62,516 KB (61.1 MiB) | 0 |
| `fco (bun)` | `bun run fco/smoke_fco.js` | 0.07s | 58,264 KB (56.9 MiB) | 0 |
| `ffxiv-python-craft` | `python3 ffxiv-python-craft/smoke_pycraft.py` | 1.10s | 37,248 KB (36.4 MiB) | 0 |
| `advancedtouch (solve)` | `advancedtouch/build/advancedtouch solve ...` | 0.01s | 4,924 KB (4.8 MiB) | 0 |
| `advancedtouch (points)` | `advancedtouch/build/advancedtouch solve -p ...` | 0.10s | 7,252 KB (7.1 MiB) | 0 |
| `ffxiv-crafting-mcts (2s)` | `timeout 2s ffxiv-crafting-mcts/build/ffxiv-crafting-mcts` | 2.00s | 97,512 KB (95.2 MiB) | 124 (expected) |
