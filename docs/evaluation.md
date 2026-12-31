# 评测方案与方法说明

`craft-solver-bench` 由两套独立、无重叠的评测体系组成：

1. **常规单炉评测**（45 道非宇宙配方，覆盖 2.0–7.55）：衡量求解器在单次生产内的完工能力、品质达标率、资源占用与延迟。
2. **宇宙探索任务评测**（10 个 `WKSMissionUnit` / 14 道配方，覆盖 7.21–7.51）：衡量求解器在共享限定技能充能、串行依赖、双箱补分与三阶段限时返还规则下的整任务得分表现。

两套体系共用同一套 Rust 权威模拟器（`runner/src/sim/`）、统一进程隔离协议（`protocol/SPEC.md`）以及外部 `/proc` 资源采样器，确保所有求解器在完全相同的物理规则、随机序列和测量口径下受测。

---

## 1. 常规单炉评测（45 题）

### 1.1 配方抽样与分区结构

数据集 `dataset/recipes_2x_to_7x.json` 包含 45 道互异非宇宙配方（数值参数零重复），按资料片与 `is_expert` 分为 10 个互不重叠分区：

- **常规与秘籍配方（34 道）**：2.x（5）、3.x（6）、4.x（5）、5.x（4）、6.x（6）、7.x（8），覆盖 Lv50–Lv100 不同技能集边界（如 Lv50/60 无「掌握」、Lv50 无「坚信/闲静」）。
- **常规高难专家配方（11 道）**：5.x 天穹街（3）、5.51 辉煌工具（3）、6.x 莫雯/水城（4）、7.55 损毁的水道 5★ 代表配方 `dt_7_55_aqueduct_5star`（1，裁衣 `38251` / 锻铁 `38247` / 炼金 `38252` 数值参数完全一致，合并为单代表题并附带 200 局高精对照以降低单题方差）。

默认属性档位为各时期对应的 `era_bis`（同期合理禁断 + 同期 HQ 食药，共 18 档），同时提供统一的 `current_lv100` 档位用于对照仅支持 Lv100 的求解器。标准主评测统一执行 **普通 30 局 / 高难 200 局**，步数安全上限 `max_steps = 250`。

### 1.2 11 态状态球转移与社区球色对照

模拟器按 FF14 客户端可直接观测的 **11 种状态球** 推进状态：`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`。

- **`standard_markov`（常规 4 球）**：`Normal` 按配方权重抽样 `{Normal, Good, Excellent}`；`Good -> Normal`、`Excellent -> Poor`、`Poor -> Normal` 均为 100% 确定性转移。
- **`expert_markov`（高难 11 态）**：常规步按配方 `condition_probs` 抽样；`GoodOmen -> Good` 与 `Robust -> Sturdy` 均为 100% 确定性转移；`Robust` 当步耐久消耗减半（与 `Sturdy` 相同），直接透传可观测名 `"Robust"`，不做隐状态假设；无 `Poor` 状态。
- **球色权重敏感性对照（`--orb-model-override community`）**：默认 `dataset` 口径在 6.x/7.x 常规配方及 7.55 水道（`ConditionsFlag = 1523`）上采用国服 7.55 校准权重（`cn_live_755`）；因其中被测求解器之一（`icexiv-craft`）与默认模拟器共享该校准权重，且国服实机抓包原始日志不在本仓库内，套件提供 `--suite community` 与 `--suite waterway200`，将上述权重切换为经典社区标准权重（Lv63+ 常规 `71/25/4%`、Lv1–62 `76/20/4%`；`flag = 1523` 改为 r/ffxiv `gid=1704064263` row 16 权重 `Normal 0.20 / Good 0.12 / Centered 0.15 / Sturdy 0.08 / Pliant 0.15 / Malleable 0.10 / Primed 0.10 / Robust 0.10`，仍完整保留 `Robust -> Sturdy`），检验排名对球色权重的敏感度。

### 1.3 SHA-256 域分离配对随机流

所有求解器在同一道配方、同一局号上面对完全一致的状态球与技能成败序列（配对公共随机数），同时将环境随机数与求解器内部随机数通过 `sha256_domain_separated_v2` 隔离：

- **基准种子**：由 `master_seed = 20260755` 衍生的 `episode_seeds[ep]` 与 `recipe_id`（或 `case_id` 的 FNV-1a 哈希）经 `SplitMix64::mix` 混洗得到 `dataset_ep_seed`。
- **双路域分离**：
  - 环境侧（不下发）：`sha256("bench-runner-env-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8]`，用于驱动球色抽样（`cond_rng`）和技能成败判定（`action_rng`）。
  - 求解器侧（下发为 `episode_start.episode_seed`）：`sha256("bench-solver-rng-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8]`，仅用于求解器内部随机性复现。
- **Salt 边界**：公开基准使用固定公开常量 `env_salt = 0x4943455849565632`（ASCII `"ICEXIVV2"`）以保证跨求解器同随机流可复现；如需对抗级盲测，显式传入 `--random-env-salt` 或私有 `--env-salt`。

### 1.4 四类配方目标计分

除基础的完工率与严格二元目标达标率（`target_success_rate`）外，`runner/src/sim/utility.rs` 按游戏内四类目标（`ObjectiveType`）计算统一规则综合得分 `mean_utility ∈ [0, 1]`（未完工统一记 `0`）：

| 目标类型 (`objective_type`) | 适用配方 | `utility` 与达标判定 |
| :--- | :--- | :--- |
| `hq_max_quality` | 可 HQ 的常规与秘籍配方 | 查官方非线性 HQ 概率表 `FF14_HQ_LOOKUP[floor(Q / Q_max * 100)] / 100`（`0.01..=1.00`）；不可 HQ 时达标记 `1.0`，否则取 `Q / Q_max` |
| `hard_threshold` | 7.55 水道等硬品质门槛配方 | `Q >= min_quality` 记 `1.0`，低于门槛在游戏内直接失败并记 `0.0` |
| `collectable_tiers` | 天穹街、辉煌工具、莫雯等分档收藏品 | 按 `grade_thresholds = [t1, t2, t3]` 阶梯计分：3 档互异时每档 `+1/3`，2 档（`t2 == t3`）时每档 `+1/2`，同时输出保底率（`any_tier_rate`）与顶档率（`target_success_rate`） |
| `cosmic_collectable` | 宇宙探索单炉收藏品（独立单炉复用） | 同 `collectable_tiers` 阶梯规则（完整宇宙任务计分改由 `scoring.rs` 的国服 7.55 规则处理） |

### 1.5 外部资源采样与统计检验

- **外部 `/proc` 监控**：`runner/src/proc_monitor.rs` 每 `50ms`（`--sample-interval-ms`，支持 CLI 覆盖）通过 `/proc/<pid>/task/*/children` 对求解器子进程树执行 O(子树) 采样（不含全系统 `/proc` 遍历），读取 `/proc/<pid>/status`（`VmRSS`、`VmHWM`、`Threads`）与 `/proc/<pid>/stat`（`utime + stime + cutime + cstime`），确保短命孙进程退出的 CPU 时间一并归入统计；同时记录求解器自报耗时与 runner 外部实测步延迟（`runner_mean_step_ms` / `p50` / `p95`）。
- **统计检验**：
  - 单炉区间估计采用配方级 Bootstrap 95% CI（单题时退化为 Wilson 95% CI）。
  - 求解器成对比较采用 **Paired Bootstrap**（`B = 4000`）双侧检验，并对同作用域下的多组比较施加 **Holm-Bonferroni** 逐步校正，避免多重比较假阳性。
  - 7.55 水道 200 局高精对照利用逐局配对达标向量（`episode_target_success`），执行 **精确配对 McNemar 检验** + Holm-Bonferroni 校正（`m = 4`）。

---

## 2. 宇宙探索任务评测（10 任务 / 14 配方）

### 2.1 为何独立于单炉评测

宇宙探索任务（`WKSMissionUnit`）的决策目标与约束与单炉生产存在本质差异，不能用单炉品质率替代：

- **跨炉共享限定技能充能池**：任务初始给出有限次数的「奇迹之材」（`MaterialMiracle`）或「宇宙稳手」（`StellarSteadyHand`），多炉共享且跨炉消耗不可恢复（三阶段超难除外）。单炉贪心花光充能会导致后续炉次崩盘。
- **串行依赖链与零容错**：例如 `U586`、`U1067` 仅给 1 份素材箱，必须先以硬门槛做出半成品再做成品，半成品一旦炸炉或未达门槛即阻塞整局（`blocked_at_intermediate`）。
- **双箱提前金星停时与备箱补分**：`U31`、`U1065`、`U582`、`U1060` 给出 2 份素材箱。第一轮已满足交付且分数达到 `gold_score` 时立刻以金星停时；若首轮未达金星且剩余原料与时间足够，则自动消耗备箱补做一轮争取翻盘。
- **三阶段限时过段返还与倍率阶跃**：`U1395`、`U1396`、`U1397` 原料充裕（`supply = 999`）但有严格倒计时。任务分 `Stage 0 / 1 / 2`，单炉得分依次乘以 `1.0× / 1.5× / 2.0×`；达到当前阶段阈值时立刻追加 EXD `WKSMissionToDoRecover` 规定的延长时间与限定技能充能（充能池不截断回初始上限，例如 `U1396` 初始 4 次，过 Stage 1 返 +2、过 Stage 2 返 +6，累计可用 12 次）。

数据集 `dataset/cosmic_missions_7x.json` 涵盖 10 个刻木匠（CRP）代表任务（共 14 道内嵌配方）：

| 任务编号 | 类别 (`mission_type`) | 限时 | 原料箱 | 限定技能 | 计分阈值 / 阶段规则 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `U31` | `fixed_chain` | 420s | 2 | 奇迹之材 ×1 | 银 560 / 金 880（半成品专家 + 成品普通 HQ） |
| `U586` | `fixed_chain` | 450s | 1 | 奇迹之材 ×1 | 银 1000 / 金 1080（零容错双硬门槛） |
| `U1065` | `fixed_chain` | 无 | 2 | 宇宙稳手 ×1 | 银 980 / 金 1080（半成品专家 + 成品收藏品） |
| `U1067` | `fixed_chain` | 480s | 1 | 宇宙稳手 ×1 | 银 1000 / 金 1080（零容错双硬门槛） |
| `U582` | `limited_multi_score` | 无 | 2 | 奇迹之材 ×1 | 铜 400 / 银 850 / 金 1000（专家收藏品） |
| `U1060` | `limited_multi_score` | 无 | 2 | 宇宙稳手 ×1 | 铜 400 / 银 800 / 金 1000（专家收藏品） |
| `U1392` | `fixed_multi` | 无 | 2 | 宇宙稳手 ×2 | 银 1800 / 金 2000（非高难固定 2 炉收藏品） |
| `U1395` | `score_timed_3stage` | 300s | 999 | 奇迹之材 ×2 | S0→S1 阈值 1000（+180s/+2充能）；S1→S2 阈值 2500（+300s/+2充能） |
| `U1396` | `score_timed_3stage` | 240s | 999 | 宇宙稳手 ×4 | S0→S1 阈值 1000（+180s/+2充能）；S1→S2 阈值 2500（+360s/+6充能） |
| `U1397` | `score_timed_3stage` | 420s | 999 | 奇迹之材 ×4 | S0→S1 阈值 2000（+150s/+1充能）；S1→S2 阈值 3500（+330s/+3充能） |

### 2.2 国服 7.55 真实计分规则与轨迹解耦

单炉基础分由独立纯函数模块 `runner/src/mission/scoring.rs`（规则标识 `official_cn_755_v1`）按 EXD `item_eval_kind` 计算（未完工或低于 `required_quality` 均得 `0` 分）：

- **专家硬门槛半成品**（`expert_reqq_intermediate`）：`+80`。
- **专家硬门槛成品**（`expert_reqq_final`）：`+1000`。
- **普通 HQ 半成品 / 成品**（`normal_hq_intermediate` / `normal_hq_final`）：独立 HQ 掷骰流（域前缀 `mission-hq-roll-v2:`，不干扰球色与动作成功流）按 `FF14_HQ_LOOKUP` 判定 HQ，半成品 NQ `80` / HQ `250`，成品 NQ `200` / HQ `800`。
- **收藏品成品**（`collectable_final`）：取收藏价值 `c = floor(final_quality / 10)` 与 EXD `CollectablesShopRefine` 比例三元组 `refin = [low, mid, high]`（宇宙任务为 `[50, 60, 85]`）对应的三档阈值 `tier[i] = floor(max_quality * refin[i] / 1000)`：
  - `c < tier[0]`：`0` 分；
  - `tier[0] <= c < tier[1]`：`100` 分；
  - `tier[1] <= c < tier[2]`：`300` 分；
  - `c >= tier[2]`：按整百分品质比 `pct_int = min(floor(final_quality * 100 / max_quality), 100)` 与步长 `step = floor(300 / (100 - high))` 步进计分：`700 + (pct_int - high) * step`（对 `high = 85`，`step = 20`，覆盖 `700..=1000`）。

所有在线任务评测在输出 JSON 中完整落盘每局的逐炉原始轨迹 `episodes[].crafts[]`（包含 `final_progress`、`final_quality`、`hq_prob`、`hq_rolled`、`mission_elapsed_sec_at_finish`、`gcd_overrun_sec_at_finish` 等字段），计分与模拟彻底解耦，可 100% 离线重算或做规则敏感性分析。

### 2.3 两回同尺评测结构

为了在不修改任何第三方求解器源码的前提下，公平比较“单炉求解能力”与“原生任务调度能力”，宇宙探索采用两回结构，且两回共用同一套 `runner/src/mission/scoring.rs` 计分与阶段返还规则：

- **第 1 回（全员同尺：`(recipe, c)` 单炉扫测 + 离线 Bellman DP）**：
  1. `bench-runner --mode cosmic-sweep` 对全部 15 个活跃 7.x 求解器，按 `(recipe_id, init_quality, duty_action, c)` 扫测合法充能上限 `c ∈ 0..=C_max`（标准任务 `C_max = total_charges`；三阶段超难取实用单炉上限：`MaterialMiracle` 上限 `4`、`StellarSteadyHand` 上限 `6`），记录每局完工、品质、HQ 概率、耗充能、动画时长与超 GCD 超支时间。同一 `(recipe_id, init_quality, ep_idx)` 跨不同 `c` 共用配对随机流（域前缀 `cosmic-sweep-env-v1:` / `cosmic-sweep-solver-v1:`）。
  2. `bench-runner --mode cosmic-dp` 将单炉经验样本压缩为精确概率桶（零蒙特卡洛二次方差），在 **`200ms` 离散时间步长**（`DP_TIME_TICK_MS = 200`）上执行倒推 Bellman DP——`standard_live`（`2.2s / 3.2s / 5.0s`）与 `ideal_gcd`（`2.0s / 3.0s / 3.0s`）恰好全是 `200ms` 的整数倍，因此每炉时长**零离散舍入误差**。
  3. 单次 `cosmic-dp` 同步产出 3 个计时视图（`standard_live`、`standard_live_shadow`、`ideal_gcd`）× 6 种跨炉充能策略：理论最优分配 `dp_optimal`（标准 7 题按 `金星率 > 银星及以上率 > 铜星及以上率 > 均分 > 少用充能` 字典序寻优；三阶段超难按 `期望总分 > S2 率 > S1 率 > 少用充能` 寻优）以及 `passthrough`、`even_cap`、`zero_duty`、`cap_first`、`cap_second` 固定基线。对宏求解器 0 步超时退化场景，DP 同步镜像在线引擎的防空转中止保护。
- **第 2 回（原生调度 (v2)：原生任务调度端到端模拟）**：
  - 两回均为离线模拟器评测（非游戏服实机）。对在 `hello` 中声明 `capabilities.mission_context: true` 的 Protocol v2 求解器（当前为 `icexiv-*-native-v2`），运行 `bench-runner --mode mission --mission-policy native`，在离线任务状态机模拟器上接收 `mission_start`、`episode_start.mission_context`、`step.mission_context` 与 `mission_end`，验证其自主跨炉充能规划、动态补分与限时节奏控制的端到端模拟表现，与第 1 回 `理论最优 (DP)` 并列同台对比。

### 2.4 计时模型与影子时钟

| 计时档位 | Buff/功能动作 | 进展/品质/耐久动作 | 每炉 UI 开销 | 说明 |
| :--- | :---: | :---: | :---: | :--- |
| `standard_live`（主档） | `2.2s` | `3.2s` | `5.0s` | 贴近国服/国际服实机客户端操作节拍 |
| `ideal_gcd`（对照档） | `2.0s` | `3.0s` | `3.0s` | 零网络延迟理论下界 |
| `standard_live_shadow`（影子时钟） | `2.2s` | `3.2s` | `5.0s` + 超支 | 在 `standard_live` 基础上计入思考超 GCD 与炉间重建超支 |

主时钟按整数毫秒精确累加。影子时钟用于量化求解器在限时任务中的实时思考超支折损：

- **`step` 模式**：第 1 步可用思考窗口为 `craft_overhead_sec`（`5.0s`），后续每步可用思考窗口为上一步动作动画时长 `prev_window_sec`（`2.2s` 或 `3.2s`），单步墙钟超出部分 `(step_wall_sec - prev_window_sec).max(0)` 计入 `gcd_overrun_seconds`；对任务内第 2 炉起（`craft_idx > 0`），`episode_start` 准备耗时超出 `craft_overhead_sec` 的部分同样计入超支，并相应扣减首步剩余窗口。
- **`macro` 模式**：任务内首次遇到新 `(recipe_id, effective_ssh, effective_mm, profile, specialist)` 且 `craft_idx > 0` 时，因充能变化触发缓存未命中的 `solve_macro` 重算耗时超出 `craft_overhead_sec` 的部分计入影子时钟超支。
- 在三阶段超难任务上，影子时钟独立运行同一套过段延长与倍率状态机——若超支导致未能在原时限内过段，则不会获得后续延长时间与高倍率，折损真实反映在 `realtime_adjusted_mission_score` 与 `standard_live_shadow` 结果中。

### 2.5 16 档 EXD 全正交配装与分层报告

宇宙探索的装备属性由 `dataset/gear_components_7x.json` 从国服 7.55 本地 SqPack EXD 与 XIVAPI v2（100% 数值一致）组件化构建，覆盖 `7.1-7.21`（探求永恒 i720 + 黑星石 i690，白板等价 7.2 革新者橙票）与 `7.3-7.55`（金拇指/雀翎 i750，白板等价 7.4 星际科技橙票）两个时期，形成 **`2 × 2 × 2 × 2 = 16` 档全正交笛卡尔积**：

| 正交因子 | 取值 | EXD 数值定义 |
| :--- | :--- | :--- |
| **禁断** | `unm` / `pen` | `unm`：0 魔晶石白板（7.1 `5078/4521/534`，7.3 `5404/4808/550`）；`pen`：同期标准禁断（7.1 中配 `5425/5098/628`，7.3 60 孔满禁断 `5811/5461/649`） |
| **食药** | `no` / `fp` | 按 EXD `ItemFood` 精确公式 `min(floor(pre_stat * pct / 100), cap)` 计算：7.1 用犎牛牛排 HQ（`+5% 加工≤97, +26% CP≤92`）+ 魔匠药液 HQ（`+6% CP≤27`）；7.3 用椒麻鳗鱼 HQ（`+5% 加工≤115, +26% CP≤100`）+ 魔匠药液 HQ |
| **专家证** | `ns` / `sp` | 刻木匠之证（`+20 作业 / +20 加工 / +15 CP`），并解锁 `HeartAndSoul`、`CarefulObservation`（×3）、`QuickInnovation` |
| **1.75× 主手** | `150` / `175` | 采用模型 A（纯 `splendorous_good_bonus` 高品质 1.75× 开关），隔离红球倍率净效应，避免混入跨星球主手白字差异 |

套件保留三个常用别名映射：`era_bis_bare → pen_no_ns_150`、`era_bis → pen_fp_ns_150`、`current_lv100_175tool → pen_fp_ns_175`，并提供 5 个预设档组：

- `core3`：`current_lv100_175tool`、`era_bis`、`era_bis_bare`（传统 3 档）。
- `core4`：`pen_fp_sp_175`、`pen_fp_ns_150`、`pen_no_ns_150`、`unm_fp_sp_150`（4 档代表）。
- `res4_8`（Resolution IV 半分式 8 档，定义关系 $I = +MFST$，较 `full16` 省 50% 核时）：`unm_no_ns_150`、`unm_no_sp_175`、`unm_fp_ns_175`、`unm_fp_sp_150`、`pen_no_ns_175`、`pen_no_sp_150`、`pen_fp_ns_150`、`pen_fp_sp_175`。
- `dopt_12`（D-最优 12 档，`core4` 严格超集，解混 `MFS` 三因子交互，省 25% 核时）：`full16` 剔除 `unm_no_ns_150`、`unm_fp_sp_175`、`pen_no_sp_150`、`pen_fp_ns_175`。
- `full16`：全部 16 档全正交笛卡尔积。

在 [docs/reports/cosmic-mission.md](reports/cosmic-mission.md) 中采用分层展示：
- 当档位数 `> 4`（例如完整 16 档跑测）时，主表聚焦 `core4` 代表档位以保持可读性；
- 全部 16 档明细写入 `results/cosmic_tables/cosmic_two_pass_overview.csv`，并通过二级章节、16 档 EXD 配装速查表（`fig_c5_gear_lookup_4x4.png`）、四因子边际净增益、`食药 × 专家` 2×2 交互效应与升级阶梯图（`cosmic_16tier_factor_effects.csv`、`fig_c6_upgrade_ladder.png`）定量拆解每个配装因子的真实贡献。

---

## 3. 性能调度、增量缓存与公平性保障

评测执行链解耦为三层：
1. **第一层（题库与配装元数据）**：`dataset/*.json` 定义配方参数、球色模型、宇宙任务与配装档组（`core3` / `core4` / `res4_8` / `dopt_12` / `full16`）。
2. **第二层（协议 `hello.capabilities` 调度画像）**：各适配器在 `hello` 握手阶段声明 4 个可选硬件/时序属性，缺省按最保守值补齐，调度层仅消费协议画像，不按求解器 ID 硬编码分支：
   - `timing_sensitive`（`bool`，默认 `true`）：解质量或终止条件是否依赖壁钟预算或硬超时边界；`false` 表示严格定工量/固定深度/单次前向，可安全进入高吞吐确定性池（Pool D）。
   - `compute_profile`（`"heavy_simd" | "heap_managed" | "memory_heavy" | "standard"`，默认 `"standard"`）：主要微架构压力类型（宽向量 PPT 墙、托管堆 GC 带宽、大工作集 L3/DDR5 竞争或轻标量）。
   - `memory_profile`（`"low" | "high"`，默认 `"low"`）：单进程峰值 RSS 量级（`high` 表示 ≥ 512 MiB 或具内存扩张风险）。
   - `prefers_isolated_process`（`bool`，默认 `false`）：是否倾向每题/每用例独立启停子进程；`false` 且 `memory_profile == "low"` 时可自动纳入常驻 `PersistentWorkerPool`。
3. **第三层（可插拔调度器与跨套件统一 DAG）**：核心实现位于 `scripts/schedulers/`（`scripts/bench_scheduler.py` 完整重导出兼容接口），所有单套件脚本与统一编排器 `scripts/run_unified_suite.py` 共用同一套 `ExecutionPolicy` 插件体系。

### 3.1 L2 核心池、可插拔调度器与 1P 延迟校准

- **硬件拓扑与 `prefcore` 选核**：`HostCpuTopology` 读取 `/sys/devices/system/cpu/cpu*/topology/thread_siblings_list`、L3 `shared_cpu_list` 及 `cpufreq/amd_pstate_prefcore_ranking`（回退 `acpi_cppc/highest_perf`）。`CorePoolAllocator` 在物理核模式下严禁 SMT 兄弟，优先将低 `prefcore` 核划为 `control_cores`，把高体质核（如 Ryzen 9 9950X3D2 的 `cpu1=236`、`cpu4=236`）留给求解器池；在 `allow_smt=True` 模式下按每 CCD 最高 `prefcore` 挑选物理核开启 SMT 兄弟（如 `24T = 16 物理主核 + 8 SMT 兄弟`），分配时始终优先物理主核，且对 `req_cores >= 2` 严禁将同物理核的 SMT 兄弟对分配给同一任务。
- **4 个内置可插拔调度器（`--scheduler` / `--scheduler-opt` / `--no-latency-calibration`）**：

| 插件名 (`--scheduler`) | 阶段与核心池 | 关键规则与报告口径 |
| :--- | :--- | :--- |
| `strict-12p`（默认） | 单阶段 `12P` 物理池（`6+6`，保留 4 控制核，零 SMT） | 零频偏、零 SMT；`--max-cores N` 直接覆盖物理核数 |
| `dual-pool-16p` | 阶段 1 `Pool T`（`timing_sensitive=true` → `12P` 物理）；阶段 2 `Pool D`（`timing_sensitive=false` → `16P` 物理满载） | Pool T 零频偏；Pool D 0 比特偏差并可选附加 1P 校准分片 |
| `dual-pool-smt24` | 阶段 1 `Pool T`（`12P` 物理）；阶段 2 `Pool D`（`24T = 16P + 8 SMT`）；阶段 3 `calib_1p` | 对全部 Pool D 步进求解器强制执行独占 `1P` 物理核（CCD0 最高 `prefcore` 核）校准，主跑延迟字段原样保留，顶层 `meta` 写入 `latency_contaminated_by_smt: true` 与 `isolated_latency_calibration`（含 `isolated_step_ms_p50/p95`、`pool_slowdown_ratio_p50` 及逐局 `decision_bit_identical` 0 比特断言；出现任意分歧即返回非零退出码） |
| `hetero-14p` | 阶段 1 `Pool T`（`14P` 物理，保留 2 控制核）；阶段 2 `Pool D`（`16P` 或 `pool_d_mode=smt24`） | Pool T 通过异构错峰限制 `heavy_simd <= 10` 且单 CCD `<= 5`（支持 `--scheduler-opt max_heavy_simd_cores=N` 调档），同时每时刻最多并发 1 个 `4T` 非 SIMD 块并以 `2T`/`1T` 非 SIMD 填满剩余核位，压低宽向量全核降频 |

- **单向退化校准门禁**：`scripts/calibrate_core_pinning.py`（默认 `episodes = 8`）在 `dt_7_55_aqueduct_5star` 上执行 CCD0 单槽、CCD1 单槽与并发满载三阶段探测，校验 `drift(step_ms_p50) < +2.0%`、`drift(step_ms_p95) < +5.0%` 与 `drift(iterations) > -2.0%`。

### 3.2 跨套件统一 DAG 编排器（`scripts/run_unified_suite.py`）

`scripts/run_unified_suite.py` 复用 `run_benchmark_suite.py`、`run_cosmic_sweep_suite.py` 与 `run_cosmic_pass2_native.py` 抽出的共享纯计划函数，将 `main`、`community`、`waterway200`、`cosmic_sweep`（含 `_150 → _175` 宏回放与 `cosmic-dp`）与 `pass2_native` 合并为统一 `DagNode` 依赖图，消除跨套件尾部排空与串行栅栏：

- **跨套件零重复边**：`main` 落盘后直接向 `community` 供应 30 道未变题与 `macro_solve` 持久缓存；`main`/`community` 任一求解器组装完毕后，控制面立即在 `< 10ms` 内切片导出 `waterway200`；宇宙扫测 `_150` 规范宏就绪后流式触发 `_175` 回放与 `cosmic-dp`。
- **三级断点续跑与输出隔离**：结合已落盘 JSON、L3 `.case_cache` 与 `<out_root>/.unified_runs/<run_id>/state.jsonl` 原子日志支持中断续跑；`--out-root <dir>` 可将全部产物与缓存完全隔离于现役 `results/` 之外。
- **典型用法**：
  ```bash
  # 预览全 5 套件统一 DAG 并导出 Graphviz 拓扑图
  python3 scripts/run_unified_suite.py --suites all --profile-set res4_8 --scheduler hetero-14p --dry-run --dag-dot /tmp/unified.dot

  # 使用双池 SMT24（含强制 1P 延迟校准与 0 比特校验）执行 core4 套件
  python3 scripts/run_unified_suite.py --suites all --profile-set core4 --scheduler dual-pool-smt24
  ```

### 3.3 L1 宽度优先 LPT 调度、模拟核心指纹与持久化 `macro_solve` 缓存

- **L1 宽度优先 LPT 调度与 `t = 0` 独占优先**：`LptScheduler` 在 `(CorePoolAllocator, max_ram_gib)` 双约束下按 `(exclusive_rss 置首, -req_cores 宽度优先, -est_wall_s, -est_ram_gib)` 全局动态派发，无僵硬 Wave 栅栏：
  - `exclusive_rss = True` 任务（如单炉 `raphael-optimal` 或宇宙扫测规范校准档 `--calibrate-rss-profile pen_fp_sp_150`）在 `t = 0` 空池时立即独占启动，避免尾部饿死与双次排空；
  - `4T`/`2T` 宽任务优先于 `1T` 派发，使 `12P (6+6)` 与 `15P (7+8)` 下宽任务始终有充足的 `1T`/`2T` 任务填充残余核心，消除尾部核碎片；
  - 重步进任务采用蛇形 2-case / 细粒度分片，防止高耗时用例集中打包形成单块长尾。
- **L3 内容哈希增量缓存与模拟核心指纹**：各套件按单用例/分片计算 SHA-256 指纹，缓存于 `results/.case_cache/<suite_kind>/<solver_id>/<hash[0..2]>/<hash>.json`（临时文件 + `os.replace` 原子写入，全部主套件均支持 `--prune-cache-days` 清理）。
  - **模拟核心指纹（`bench-runner --sim-fingerprint`）**：由 `runner/build.rs` 在编译期对模拟核心源码树（`runner/src/sim/**`、`runner/src/rng.rs`、`runner/src/mission/{dataset,scoring,rng}.rs`）计算 SHA-256 并嵌入二进制；`ContentHasher` 将该指纹写入 `runner_bin_sha256` 键，确保修改监控、DP、协议日志或 `worker-loop` 等非模拟逻辑时不会击穿既有 L3 缓存。
  - **固定宏求解器默认内存上限**：`raphael-optimal` 默认 `6144 MiB`、`raphael-backload` 默认 `5120 MiB`（支持 `--raphael-memory-limit-mib` 显式覆盖），与 `--max-ram-gib` 解耦，交互档（`14 GiB`）与过夜档（`20 GiB`）完全共享缓存键。
  - 其余哈希维度完整纳入 `cache_format`、`suite_kind`、`solver_id`、`solver_cmd_args`、`adapter_tree_sha256`、`model_weights_sha256`、`solver_args`、`threads`、`budget_ms`、`macro_budget_ms`、`max_sims`、`isolate_per_case`、`force_specialist`、`condition_model_override`、`dataset_seed_protocol`、`dataset_timing_models`、完整 `case_payload`（含 `max_steps`）、`episodes`、`seed`、`env_salt`、`orb_model_override` 与 `duty_charge_cap`。
- **独立持久化 `macro_solve` 缓存**：静态宏求解输出独立落盘于 `results/.case_cache/macro_solve/<solver_id>/<hash>.json`，键仅含 `(solver_fp, macro_budget_ms, threads, max_steps, seed, recipe_core_params, crafter_stats[按 macro_reads_good_bonus 决定是否含 splendorous_good_bonus], effective_ssh, effective_mm)`，与 `episodes`、`env_salt`、`orb_model_override` 及 `1.75×` 开关解耦。单炉套件（`--suite community`）与宇宙扫测命中后，通过 `bench-runner --reuse-macro-from` + `--reused-macro-meta` 在纯 Rust `SimEngine` 中跳过适配器冷启直接完成全量随机局回放。

### 3.4 等价去重与零偏差调度加速

所有外部求解器均保持标准原版编译参数（`scripts/build_adapters.sh` 仅使用标准 `cargo build --release` / `dotnet build -c Release`，不注入 `-C target-cpu=native` 等非标准补丁）。评测框架侧的所有提速均满足 **0 比特决策与结果等价**：

1. **求解器无关等价去重（单炉套件）**：
   - **社区球色敏感性（`--suite community`）**：`runner/src/sim/condition.rs` 中 `OrbModelOverride::Community` 仅改写 15 道配方的球色权重（14 道 `cn_live_755` 常规 `standard_markov` + 1 道 `flag = 1523` 高难 `dt_7_55_aqueduct_5star`）。默认仅重跑该 15 道配方，其余 30 道球色分布与随机流完全未变的配方直接从 `results/final/<solver_id>.json` 合并（缺失时自动回退全跑）；同时 L3 `single_chunk` 缓存直接对生效的 `condition_probs` 求哈希，天然复用未变题。传入 `--full-community` 可强制全跑 45 题。
   - **水道 200 局高精对照（`--suite waterway200`）**：`dt_7_55_aqueduct_5star` 在 `main` 与 `community` 中均已按 200 局同种子评测，默认直接从 `results/final` 与 `results/sensitivity_community` 切片导出同格式报告（缺失时自动回退运行）。传入 `--force-rerun-waterway200` 可强制独立重跑。
2. **基于 `hello.capabilities` 的声明式能力去重（宇宙第 1 回扫测）**：
   - `run_cosmic_sweep_suite.py` 在调度前通过 `bench-runner --probe-hello` 向各适配器实时握手读取规范化 `hello.capabilities`（绝不按求解器名称硬编码特判；缺省字段按最保守全支持处理）：
     - `supports_stellar_steady_hand == false` 或 `supports_material_miracle == "none"`：对应限定技能仅执行 `c = 0`，完成后克隆到 `c > 0`（更新 `case_key`/`charge_cap` 且不重复计入 CPU 核时）。
     - `mode == "macro"` 且 `macro_reads_good_bonus == false`（如 `raphael-optimal`、`raphael-backload`、`craftimizer-macro`）：配对的 `150` / `175` 档位（除 `splendorous_good_bonus` 外其余工匠属性完全一致）仅求解最小独立宏集合，随后通过 `bench-runner --reuse-macro-from` 在 Rust `SimEngine` 中按各自真实档位（含 1.75× 高品质倍率）完整回放全部局。
     - `supports_material_miracle == "bool_only"`（如 `craftzero` 仅在 `material_miracle_left == 0` 时读取 `material_miracle_charges > 0`）：仅对 `c_max >= 2` 且全量预估并行墙钟 `>= 3 ×` 链关键路径时启用升序动态链（链头高优先级 `+1000s`），当 `c = k`（`k >= 1`）观察到 `mm_idle_exhausted_episodes == 0` 时克隆跳过 `c > k`；对 `c_max = 1` 配方及小规模测试自动退化为全并行打包。
     - **不对 `raphael-*` 做降序 `c` 跳过**：实证发现高充能 `c` 下分支搜索可能触及内存上限而低充能 `c` 反而可求得更优解，因此对声明 `supports_stellar_steady_hand: true` 的宏求解器始终逐档独立求解全部 `c = 0..=C_max`。
   - **一键无跳过复现命令**：传入 `--no-capability-dedup` 即可关闭全部声明式能力去重、全量运行每一个 `(profile, recipe, c)` 用例：
     ```bash
     python3 scripts/run_cosmic_sweep_suite.py --profile-set full16 --no-capability-dedup --no-cache
     ```
3. **细粒度局级/任务级分片与通用常驻 Worker 池**：
   - `bench-runner --episode-range <start..end>` 按全局局号派生完全一致的随机种子；单炉套件将 11 道 200 局高难按 `4 × 50` 局切块并合并原始步延迟数组以精确重建跨块 `p50`/`p95`；宇宙第 2 回按任务拆块并将 3 个三阶段限时重任务（`U1395`/`U1396`/`U1397`）按 `2 × 15` 局切分合并，全部统一接入 `LptScheduler` 与 L3 `CaseCache`。
   - **通用属性驱动常驻池（零求解器名白名单）**：对未声明每案隔离（`isolate_per_unit == False`）、低/中内存（`est_ram_gib <= 1.0 GiB`）且存在多于 1 个 `WorkUnit` 的求解器，调度器自动通过 `bench-runner --mode worker-loop` 复用同槽位常驻进程（涵盖 `.NET`、`Python+.NET`、`craftzero-v2` 与 `icexiv` 等多块求解器）。任务间对子进程树写入 `/proc/<pid>/clear_refs = 5` 重置内核 `VmHWM`，出错自动 `kill_tree` 隔离重启；worker stderr 重定向至独立临时日志文件消除 64 KiB 管道阻塞风险；任一求解器剩余任务归零即触发 `close_solver()` 释放其全部空闲进程，同时对全局空闲进程数实施 LRU 上限驱逐以控制物理内存驻留。高内存隔离求解器（`raphael-*`、`bestcraft-dp`）保持每案进程级隔离。传入 `--no-worker-pool` 可回退单次拉起模式。

### 3.5 分数评测与 1P 独占性能/内存微基准解耦

全量分数/达标率评测追求大样本统计精度，而步延迟与峰值内存（`peak_rss_mib`）对并发争用、全核睿频回落和 SMT 干扰高度敏感。框架按 `hello.capabilities.timing_sensitive` 将求解器分为两类，并把性能/内存测量从全量分数跑测中解耦：

- **定工量/确定性求解器（`timing_sensitive = false`）**：固定模拟次数、固定搜索深度或纯网络单次前向，决策逻辑与墙钟耗时无关。在跨平台与跨核心池（含 `SMT24`）的 12,880 局配对实证中，达标率与逐局动作序列保持 **0 比特差异**；此类求解器的全量分数评测可在高吞吐核池或异构机器（含 macOS ARM64）安全并行执行。
- **墙钟限时求解器（`timing_sensitive = true`）**：在 `budget_ms` / `macro_budget_ms` 时限内动态展开搜索，搜索节点数与单核主频正相关；全量分数评测须在统一基准机上按无降频物理核池（如 `strict-12p`）运行。
- **独立 1P 独占性能与内存微基准（`scripts/run_perf_microbench.py`）**：在基准机上零并发串行逐个测量固定代表题集——单炉 4 题（`dt_7_0_normal_lv100`、`dt_7_55_aqueduct_5star`、`ew_6_5_aetherial_arbor_expert`、`shb_5_41_ishgard_p4_expert`，默认 `8` 局，宏求解器每题仅解 `1` 次）与宇宙高充能 2 案（`pen_fp_sp_175` 下 `U1396 c=4` 与 `U1397 c=4`，默认 `5` 局）。单线程求解器独占 CCD0 最高 `prefcore` 的 `1P` 物理核，多线程求解器独占整机 `req_cores` 物理核，零 SMT 且控制面严格隔离至其余核。产物按 `<solver_id>.json` 与 `summary.json` 写入 `results/perf_microbench/<host_slug>/`（含 `meta.isolated_1p = true`、`host_info`、`sim_fingerprint` 与 `step_ms_mean/p50/p95`、`runner_mean_step_ms`、`prepare_wall_ms_mean/max`、`peak_rss_mib`、`iterations_mean`、`cpu_core_ms`、`threads`）。
- **可视化可选消费与跨平台调度兼容**：
  - `viz/generate_all.py` 与 `viz/generate_cosmic_report.py` 支持可选 `--perf-dir <path>`（默认探测 `results/perf_microbench/default`，目录不存在时 100% 回退全量 JSON 内置指标）。命中时延迟/内存列与 Pareto/资源图优先使用 1P 独占微基准并标注来源，达标率与得分仍严格来自全量分数 JSON。
  - 在 macOS ARM64（`darwin`）上，调度层自动通过 `sysctl -n hw.perflevel0.physicalcpu`（回退 `hw.physicalcpu`）识别 P-core 物理核数，并自动启用 `--no-pin` 跳过 Linux 专属的 `--pin-cores` / `--runner-pin-cores` 绑核参数。
- **典型用法**：
  ```bash
  # 预览全员 1P 独占性能微基准串行计划（不执行求解）
  python3 scripts/run_perf_microbench.py --track all --dry-run

  # 在目标基准机上串行采集并落盘至指定主机目录
  python3 scripts/run_perf_microbench.py --track all --host-slug 9950x3d2-linux --resume

  # 报告生成时叠加 1P 独占微基准延迟与内存（达标率/得分仍取自全量分数 JSON）
  python3 viz/generate_all.py --perf-dir results/perf_microbench/9950x3d2-linux
  python3 viz/generate_cosmic_report.py --perf-dir results/perf_microbench/9950x3d2-linux
  ```

### 3.6 异常熔断与客观中立原则

- **`prepare_timeout` 连续 2 次熔断**：在 `cosmic-sweep` 的 `step` 模式下，若同一 case 连续 2 局在 `episode_start` 阶段触及 `prepare_timeout_ms`（如高充能下初始化耗时超过时限），runner 终止该 case 剩余局数的重复重试，将剩余局记为 `outcome = "prepare_timeout"`（`completed = false`，`timeouts = 1`），并**保留 `supported = true` 与完整分母**，避免将运行期超时归类为“不支持”而改变支持子集分母。进程连续 2 次拉起失败同样触发 `spawn_circuit_breaker` 并保留分母。
- **零改动上游算法与中立披露**：所有适配器仅负责数据格式与动作名转换，不修改任何上游求解器算法逻辑；在报告中如实披露每个求解器的线程数、时间预算、内存上限、版本适用范围以及部分覆盖子集口径，不做主观评价。
