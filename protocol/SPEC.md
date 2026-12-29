# Unified Craft Solver Benchmark Protocol (v1)

所有求解器适配器统一实现 **NDJSON over `stdin`/`stdout`** 协议：
- 每行一条独立 UTF-8 JSON 对象（`\n` 结尾，立即 flush）。
- 业务/调试日志只能输出到 `stderr`，`stdout` 严禁混入非 JSON 行。
- 统一评测器（`runner/`）持有唯一权威随机模拟器与固定种子流，所有求解器只负责返回动作名（`macro` 模式返回完整静态宏；`step` 模式每回合返回下一步动作名）。
- 所有带 `req_id` 的请求（`solve_macro`、`episode_start`、`step`、`episode_end`），适配器**必须原样回显非空整数 `req_id`**；`runner/` 严格校验 `resp.req_id == Some(req_id)`（省略或不匹配均判定为协议错误）。

---

## 1. 规范枚举名称

### 1.1 状态球（11 种可观测球色）
`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`

> 说明：`Robust`（强韧 / bit 10 = 1024）是 FF14 7.x 真实独立可观测状态球，当步效果与 `Sturdy` 相同（耐久消耗减半、向上取整），且下一步 100% 确定性转移至 `Sturdy`（与 `GoodOmen -> Good` 对称）。`runner/` 与协议直接透传真实可观测 `"Robust"`，不隐藏为 `"Sturdy"`，亦不再发送 `sturdy_streak`。

### 1.2 动作名（FF14 英文 PascalCase，38 种）
- **35 核心动作**：
  `MuscleMemory`, `Reflect`, `BasicSynthesis`, `CarefulSynthesis`, `Groundwork`, `RapidSynthesis`, `IntensiveSynthesis`, `PrudentSynthesis`, `BasicTouch`, `StandardTouch`, `AdvancedTouch`, `PrudentTouch`, `PreparatoryTouch`, `HastyTouch`, `DaringTouch`, `PreciseTouch`, `RefinedTouch`, `ByregotsBlessing`, `TrainedFinesse`, `DelicateSynthesis`, `Veneration`, `Innovation`, `GreatStrides`, `Manipulation`, `WasteNot`, `WasteNot2`, `MasterMend`, `ImmaculateMend`, `Observe`, `TricksOfTheTrade`, `HeartAndSoul`, `CarefulObservation`, `TrainedPerfection`, `QuickInnovation`, `StellarSteadyHand`
- **3 扩展动作**：
  `FinalAppraisal`, `TrainedEye`, `MaterialMiracle`

> 常见别名转换由各适配器自行处理（如 `MastersMend` -> `MasterMend`、`WasteNotII` -> `WasteNot2`、`byregot_s_blessing` -> `ByregotsBlessing`、`Groundwork2` -> `Groundwork`）。

---

## 2. 题目对象 `case` 结构（与 `dataset/recipes_2x_to_7x.json` 一致）

评测器向求解器下发的 `case` 包含（以下为真实数据集 `dt_7_55_aqueduct_5star` 在 `era_bis` 档位下的完整协议报文）：
```json
{
  "id": "dt_7_55_aqueduct_5star",
  "recipe_id": 38247,
  "name_zh": "7.55 损毁的水道 5★ 高难组件（裁衣/锻铁/炼金同参数合并）",
  "name_en": "7.55 Crumbling Aqueduct 5★ Expert Component (WVR/BSM/ALC merged)",
  "patch": "7.55",
  "expansion": "7.x",
  "category": "expert_aqueduct",
  "highlight_zone": "7.x 损毁的水道高难",
  "recipe": {
    "job": "BSM",
    "recipe_level": 776,
    "class_job_level": 100,
    "stars": 5,
    "max_progress": 11250,
    "max_quality": 31520,
    "target_quality": 31500,
    "min_quality": 31500,
    "grade_thresholds": [31500, 31500, 31500],
    "initial_quality": 0,
    "max_durability": 60,
    "progress_divider": 180,
    "quality_divider": 180,
    "progress_modifier": 100,
    "quality_modifier": 100,
    "is_expert": true,
    "is_collectable": false,
    "is_cosmic": false,
    "can_hq": false,
    "conditions_flag": 1523,
    "condition_model": "iid",
    "condition_probs": {
      "Centered": 0.1341,
      "Good": 0.1331,
      "Malleable": 0.0945,
      "Normal": 0.1835,
      "Pliant": 0.1458,
      "Primed": 0.1092,
      "Robust": 0.0924,
      "Sturdy": 0.1074
    },
    "stellar_steady_hand_charges": 0,
    "material_miracle_charges": 0
  },
  "crafter": {
    "profile_name": "era_bis",
    "level": 100,
    "craftsmanship": 5811,
    "control": 5576,
    "max_cp": 776,
    "manipulation": true,
    "specialist": false,
    "splendorous_good_bonus": false,
    "base_progress": 324,
    "base_quality": 344
  },
  "max_steps": 250
}
```

> 字段类型与约束：
> - `case.highlight_zone` 为可空字符串（`string | null`），非重点聚焦区配方为 `null`。
> - `case.recipe.condition_probs` 为 `map<string, number>`，键名来自 11 种可观测球色（`Poor` 由 `Excellent` 确定性触发，不参与随机抽样；`GoodOmen -> Good` 与 `Robust -> Sturdy` 均为 100% 确定性转移）。
> - 默认 `max_steps` 为 `250`（仅作防死循环的极端安全护栏，避免截断真实游戏中合法的百步内长局）。评测输出 JSON 在 `meta.max_steps` 中记录本次步数上限，并在每道配方结果中记录 `max_steps_hits`（触发上限的局数）。

### 2.1 球色分布覆盖模式（`--orb-model-override <dataset|community>`）

默认 `--orb-model-override dataset` 使用数据集原始校准分布。为支持脱离 `icexiv-craft:cn_live_755` 校准权重的敏感性对照，`bench-runner` 支持 `--orb-model-override community`（记录在 `meta.orb_model_override` 中），其精确覆盖规则如下：

1. **常规 6.x / 7.x 配方（原 `cn_live_755` 86 / 12 / 2% `standard_markov`）**：
   - 覆盖为经典社区 / Teamcraft 常规 `standard_markov` 分布（`Good -> Normal`、`Excellent -> Poor -> Normal`）：
     - 工匠等级 `>= 63`（含「品质保证」特性，6.x/7.x 默认）：`Normal: 0.71`, `Good: 0.25`, `Excellent: 0.04`（与 4.x/5.x 数据集及 Teamcraft/Ruri 一致）。
     - 工匠等级 `< 63`（无「品质保证」特性）：`Normal: 0.76`, `Good: 0.20`, `Excellent: 0.04`（与 2.x/3.x 数据集一致）。
2. **使用 `cn_live_755` 权重的 `flag=1523` 高难配方（如 7.55 损毁的水道）**：
   - 保持真实 11 态可观测 `Robust` 机制不变（`conditions_flag = 1523`、`Robust -> Sturdy (100%)`），仅将新抽权重覆盖为经典社区 r/ffxiv（`gid=1704064263` row 16 / Artisan / CraftZero / Ruri）`flag=1523` 分布：
     - `Normal: 0.20`, `Good: 0.12`, `Centered: 0.15`, `Sturdy: 0.08`, `Pliant: 0.15`, `Malleable: 0.10`, `Primed: 0.10`, `Robust: 0.10`（总和 `1.00`）。
   - 7.41 Oizys EX+ III 在数据集默认即使用上述社区 row 16 权重，其余非 1523 社区高难表配方（`expert_markov`）与 2.x–5.x 常规配方保持不变。

---

## 3. 消息交互流程

### 3.1 `hello`（启动握手）
```json
// Runner -> Adapter
{"op":"hello","protocol_version":1,"threads":4,"budget_ms":50,"max_sims":null,"seed":42,"solver_args":{}}

// Adapter -> Runner
{
  "ok": true,
  "solver_id": "craftimizer-step",
  "solver_name": "Craftimizer (NextActionForked)",
  "mode": "step",
  "device": "cpu",
  "supported_actions": ["MuscleMemory", "..."],
  "version": "2.11.0.2",
  "error": null
}
```
> 失败时返回 `{"ok":false,"mode":"step","error":"..."}`（`error` 为可选诊断字符串）。

### 3.2 `macro` 模式（离线静态宏求解器）
```json
// Runner -> Adapter
{"op":"solve_macro","req_id":1,"case":{...},"budget_ms":10000}

// Adapter -> Runner (支持)
{"req_id":1,"ok":true,"supported":true,"actions":["MuscleMemory","Veneration","..."],"solve_wall_ms":142.5,"iterations":12345,"truncated":false,"timed_out":false,"notes":null,"error":null}

// Adapter -> Runner (预算/内存超时未产出完整宏 -> 计入 timeout_count，不误判为 broken)
{"req_id":1,"ok":true,"supported":true,"actions":[],"reason":"timeout","truncated":true,"timed_out":true,"solve_wall_ms":15000.0}

// Adapter -> Runner (明确不支持该版本/配方/机制 -> 横轴断线)
{"req_id":1,"ok":true,"supported":false,"reason":"unsupported_lv100_trained_perfection_bug","actions":[]}
```
> 可选响应字段说明：
> - `solve_wall_ms`（`number | null`）：适配器自报求解耗时（ms）；runner 始终额外记录权威外部实测耗时 `runner_solve_wall_ms`。
> - `iterations`（`u64 | null`）：求解器搜索迭代/状态数。
> - `truncated`（`bool | null`）、`timed_out`（`bool | null`）：当 `supported == true`、`actions` 为空且 `truncated == true` 或 `timed_out == true` 或 `reason == "timeout"` 时，runner 记 `timeout_count = 1` 且保持 `effective_status = "supported"`，不误判为 `broken(zero_progress_macro)`。
> - `notes`（`string | null`）、`error`（`string | null`）：附加诊断说明与错误信息。

### 3.3 `step` 模式（在线逐步决策求解器）
```json
// 1) 开局
// Runner -> Adapter
{"op":"episode_start","req_id":10,"episode_id":"dt_7_55_aqueduct_5star#0","case":{...},"episode_seed":10001}
// Adapter -> Runner (支持)
{"req_id":10,"ok":true,"supported":true,"prepare_wall_ms":0.0,"notes":null,"error":null}
// Adapter -> Runner (不支持 -> 横轴断线)
{"req_id":10,"ok":true,"supported":false,"reason":"requires_level_90"}
```

> **权威随机种子域分离派生（`sha256_domain_separated_v2`，与 `runner/src/rng.rs` 逐字节一致）**：
> `episode_start.episode_seed` **仅作为求解器自身内部 RNG（如 MCTS/采样）的确定性种子使用**，与 `runner/` 权威环境模拟器 RNG 通过 SHA-256 域分离隔离。
> 1. **逐配方基准种子（`EpisodeRng::derive_seed`）**：
>    - `base_ep_seed`：若 `ep < episode_seeds.len()` 取 `episode_seeds[ep]`，否则从 `SplitMix64::new(master_seed)` 连续调用 `ep + 1` 次 `next_u64()`。
>    - `recipe_key`：若 `recipe_id != 0` 取 `u64::from(recipe_id).wrapping_mul(0x9E3779B97F4A7C15)`，否则取 `fnv1a_64(case_id_utf8).wrapping_mul(0x9E3779B97F4A7C15)`。
>    - `dataset_ep_seed = SplitMix64::mix(base_ep_seed ^ recipe_key)`（直接执行 SplitMix64 终态混合，**无前置 `+ GOLDEN_GAMMA` 加法**）。
> 2. **SHA-256 域分离派生（`EpisodeRng::derive_isolated_seeds`）**：
>    - `env_ep_seed = u64::from_le_bytes(sha256("bench-runner-env-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8])`（仅 runner 内部使用，用于派生 `cond_rng` 与 `action_rng`）。
>    - `solver_ep_seed = u64::from_le_bytes(sha256("bench-solver-rng-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8])`（下发为 `episode_start.episode_seed`；同样包含 `env_salt_le`、8 字节小端 `dataset_ep_seed_le`、UTF-8 字符串 `case_id_utf8`（如 `"dt_7_55_aqueduct_5star"`）与 8 字节小端 `ep_idx_le`）。
> 3. **安全边界披露**：
>    - 默认固定公开常量 `env_salt = 0x4943455849565632`（ASCII `"ICEXIVV2"`），用于保证跨求解器同随机流公平可复现，仅防求解器与环境 RNG 无意耦合；在公开固定 salt 下，读取源码者可本地复现随机流。
>    - 若需对抗级盲测（防止求解器预测未来球色或技能成败掷骰），运行 `bench-runner` 时必须传入 `--random-env-salt`（或私有 `--env-salt`）。
>    - 评测结果 `meta` 记录 `seed_isolation: "sha256_domain_separated_v2"` 与 `env_salt_mode`（`"fixed"` / `"custom"` / `"random"`）。

```json

// 2) 每步决策
// Runner -> Adapter
{
  "op": "step",
  "req_id": 11,
  "episode_id": "dt_7_55_aqueduct_5star#0",
  "budget_ms": 50,
  "state": {
    "step": 1,
    "durability": 60,
    "progress": 0,
    "quality": 0,
    "cp": 776,
    "condition": "Normal",
    "steady_hand_left": 0,
    "steady_hand_charges": 0,
    "material_miracle_left": 0, // 单位：秒（0..=45）；激活 MaterialMiracle 时置 45，此后每步按动作动画时长扣减 2 或 3 秒
    "material_miracle_charges": 0,
    "previous_action": null,
    "buffs": {
      "inner_quiet": 0,
      "waste_not": 0,
      "innovation": 0,
      "veneration": 0,
      "great_strides": 0,
      "muscle_memory": 0,
      "manipulation": 0,
      "final_appraisal": 0,
      "combo": "None",
      "expedience": false,
      "trained_perfection_available": true,
      "trained_perfection_active": false,
      "heart_and_soul_available": false,
      "heart_and_soul_active": false,
      "quick_innovation_available": false,
      "careful_observation_charges": 0
    }
  },
  "legal_actions": ["MuscleMemory", "Reflect", "..."]
}

// Adapter -> Runner
{"req_id":11,"ok":true,"action":"MuscleMemory","solve_wall_us":1250,"iterations":512,"notes":null,"error":null}

// 3) 终局
// Runner -> Adapter
{"op":"episode_end","req_id":55,"episode_id":"dt_7_55_aqueduct_5star#0","outcome":"completed","final_progress":11250,"final_quality":31520}
// Adapter -> Runner（必须回显匹配 req_id 且 ok=true）
{"req_id":55,"ok":true,"error":null}
```

> `state` 与 `episode_end` 补充约定：
> - `state.material_miracle_left` 的单位严格为**秒**（取值 `0..=45`）：激活 `MaterialMiracle` 时置 `45`，此后每执行一步动作按该动作动画时长扣减 `2` 秒（Buff/功能类）或 `3` 秒（进展/品质/耐久类），归 `0` 时结束；适配器**严禁**将其当作剩余步数再乘以步时。
> - `step` 响应可选字段包括 `solve_wall_us`（`u64 | null`，适配器自报微秒耗时；runner 额外记录权威外部实测 `runner_mean_step_ms`）、`iterations`（`u64 | null`）、`timed_out`（`bool | null`）、`truncated`（`bool | null`）、`solver_status`（`string | null`，如 `"TimedOut"`）、`reason`（`string | null`，如 `"timeout"` / `"no_action"`）、`notes`（`string | null`）、`error`（`string | null`）。当适配器优雅返回 `ok: true, action: null` 且携带超时标记（`timed_out: true` / `truncated: true` / `solver_status: "TimedOut"` / `reason: "timeout"`）时计入 `timeout_count`（不误记为 `illegal_count`）；携带无解标记（`reason: "no_action"` / `"no_solution"`）时按正常未完工中止且不计为非法动作。
> - `episode_end.outcome` 的 9 种枚举值：
>   1. `"completed"`：进展达到 `max_progress` 且满足游戏内完成条件（含硬门槛品质要求）。
>   2. `"failed_min_quality"`：进展达到 `max_progress`，但最终品质低于硬门槛 `min_quality`。
>   3. `"failed"`：耐久归 `0` 且进展未满（炸炉）。
>   4. `"max_steps"`：达到 `max_steps`（或动作总数安全护栏）。
>   5. `"no_legal_actions"`：非终局状态下无任何合法动作可执行。
>   6. `"timeout"`：适配器优雅返回步内超时（`ok: true, action: null` 伴随超时字段）。
>   7. `"no_action"`：适配器优雅返回无可用/无解动作（`ok: true, action: null` 伴随 `reason: "no_action"` / `"no_solution"`）。
>   8. `"illegal_action"`：适配器返回 `ok: false`、未声明原因的 `action: null`、未知动作名或当前状态不合法动作。
>   9. `"incomplete"`：未命中上述明确终态时的兜底状态。
>   > 注：单步 RPC 发生硬超时（`"timeout"`）或协议/进程错误（`"protocol_error"`）时，stdout 流可能失步，runner 会直接终止并重建子进程，不发送 `episode_end`。

### 3.4 `shutdown`
```json
// Runner -> Adapter
{"op":"shutdown"}
// Adapter -> Runner
{"ok":true}
```

---

## 4. 公平性与支持判定准则

1. **区分「不支持（断线 `supported: false`）」、「静默失效（`effective_status: "broken"`）」与「有效支持（`effective_status: "supported"`）」**：
   - 版本硬截断（如 FCO 截断 5.21/Lv80、Teamcraft 截断 6.0、AdvancedTouch 截断 6.4/Lv90、FFxivPythonCraft 仅支持 5.31–5.41 天穹街两配方）、求解器硬门槛（如 Artisan `ExpertSolver` 拒绝 `<Lv90` 或非高难配方、Artisan `StandardSolver` 拒绝高难配方、Crafty/BestCraft 拒绝随机球或不支持 `Lv100` 等级）：适配器**如实返回 `supported: false` + 精确 `reason`**，对应 `effective_status: "unsupported"`，在图表中该区间断线，不强行算 0%。
   - **静默失效（`effective_status: "broken"`）**：当适配器自报 `supported: true`，但在权威评测中出现以下无效解特征时，保留原 `supported: true` 及全部原始指标不变，同时标注 `effective_status: "broken"` 与 `broken_reason`：
     - `zero_progress_macro`：`macro` 模式下返回空宏（非超时截断）或宏中不含任何进展技能（`BasicSynthesis` / `CarefulSynthesis` / `Groundwork` / `RapidSynthesis` / `IntensiveSynthesis` / `PrudentSynthesis` / `MuscleMemory` / `DelicateSynthesis`），且 `completion_rate == 0.0`（例如 BestCraft DP 在 Lv100 7.x 配方上的已知缺陷）。
     - `adapter_sim_zero_progress`：适配器返回的 `notes` 明确包含 `sim_completed=false` 与 `sim_progress=0/`，且 runner 实测 `completion_rate == 0.0`。
     - `illegal_actions_zero_progress`：`episodes_run > 0`、`completion_rate == 0.0`、`illegal_count >= episodes_run` 且 `mean_progress == 0.0`（全非法动作或 `macro` RPC 协议/进程崩溃）。
     - 汇总 `summary` 同时输出 `recipes_effective_supported` 与 `recipes_broken`，便于报告直接区分“真支持 vs 静默失效 vs 明确不支持”。
   - **能正常接收并输出有效推进解，但品质未达目标**（如 Raphael-RS 静态宏在 7.55 水道只打到 39.2% 品质、Craftimizer 在水道打到 50% 品质、RURI-Craft G1 在水道/宇宙输出动作但达不到目标品质）：记为 **`supported: true`、`effective_status: "supported"` + 真实实测达标率/品质比**，直观展示效果差距；宏求解器在预算内触发内部超时返回空宏（`truncated: true` / `timed_out: true` / `reason: "timeout"`）时记 `timeout_count = 1` 并保持 `effective_status: "supported"`。
2. **绝不修改上游算法逻辑**：适配器只做数据格式与动作名转换，不替上游修复算法缺陷（如 Craftimizer 的 `Pliant` / `D<=45` Bug、BestCraft DP 的 Lv100 Bug、RURI 缺失 `TrainedFinesse` 均按上游原样评测）。
3. **系统资源采样与外部耗时**：由 `runner/` 统一在外部通过 `/proc/<pid>/status`（`VmRSS`/`VmHWM`/`Threads`）与 `/proc/<pid>/stat`（`utime`/`stime`）按题目采样（并对大内存/缓存型求解器支持按题独立进程或显式缓存清理），同时输出兼容自报耗时（`step_ms_mean` / `solve_wall_ms`）与权威外部实测耗时（`runner_mean_step_ms` / `runner_solve_wall_ms`）及逐局达标向量（`episode_target_success`），确保所有求解器在同一套操作系统测量口径下对比。

---

## 5. 向后兼容的 NDJSON v2 宇宙任务扩展（Cosmic Mission Track）

在完整保持上述 v1 单炉协议逐字节兼容的前提下，`bench-runner` 支持以 `--mission-dataset <path>`（或 `--mode mission --mission-dataset <path>`）运行完整 `WKSMissionUnit` 任务级评测。所有现有 v1 适配器无需任何修改即可直接参评。

### 5.1 握手能力声明（`hello.capabilities`）

`hello` 响应允许附加可选字段 `capabilities`（v1 适配器缺省时全部默认为 `false`）：

```json
{
  "ok": true,
  "solver_id": "icexiv-mission",
  "solver_name": "icexiv (Mission-Aware)",
  "mode": "step",
  "device": "cpu",
  "supported_actions": ["MuscleMemory", "..."],
  "version": "1.0.0",
  "capabilities": {
    "mission_context": true,
    "time_budget_aware": true
  }
}
```

- `mission_context`（`bool`，默认 `false`）：适配器是否支持 `mission_start` / `mission_end` 消息，并能读取 `episode_start` 与 `step` 中附带的 `mission_context` 对象。
- `time_budget_aware`（`bool`，默认 `false`）：适配器是否根据任务剩余时间（`time_remaining_sec`）和计时模型参数调节步数与品质策略。

### 5.2 任务级消息与上下文对象（仅 `native` 模式发送）

当 `--mission-policy` 解析为 `native`（`auto` 模式下适配器声明 `capabilities.mission_context == true`，或显式传入 `--mission-policy native`）时：

1. **`mission_start`（每局任务开始前）**：
   ```json
   // Runner -> Adapter
   {
     "op": "mission_start",
     "req_id": 1,
     "mission_episode_id": "dt_7_41_oizys_u1067_chain_ssh1_zero_retry#0",
     "mission_id": "dt_7_41_oizys_u1067_chain_ssh1_zero_retry",
     "mission_unit_id": 1067,
     "mission_spec": {
       "id": "dt_7_41_oizys_u1067_chain_ssh1_zero_retry",
       "mission_id": 1067,
       "mission_type": "fixed_chain",
       "time_limit_sec": 480,
       "duty_action": "stellar_steady_hand",
       "total_duty_charges": 1,
       "supply_items": [{"item_id": 48233, "name_en": "Cosmic Container", "name_zh": "宇宙探索用素材箱", "initial_qty": 1}],
       "deliverables": [{"item_id": 49922, "name_en": "Oizys Quasicoke", "name_zh": "俄匊斯生物焦炭", "required_qty": 1}],
       "recipes": [{"role": "intermediate", "item_id": 49878, "amount_result": 1, "ingredients": [...], "case": {...}}, "..."],
       "timing_model": {"model_name": "standard_live", "buff_sec": 2.2, "action_sec": 3.2, "craft_overhead_sec": 5.0},
       "bronze_score": 0,
       "silver_score": 1000,
       "gold_score": 1080
     },
     "mission_seed": 123456789
   }
   // Adapter -> Runner
   {"req_id": 1, "ok": true, "supported": true, "reason": null, "error": null}
   ```
2. **只读 `mission_context` 字段（附加于 `episode_start` 与每回合 `step`）**：
   ```json
   "mission_context": {
     "mission_id": "dt_7_51_auxesia_u1396_timed_ssh4",
     "mission_unit_id": 1396,
     "mission_episode_idx": 0,
     "craft_attempt_idx": 1,
     "recipe_role": "repeatable",
     "recipe_id": 38199,
     "remaining_supply": {"48233": 997},
     "inventory": {"48233": 997, "52542": 1},
     "remaining_duty_charges": 5,
     "duty_action": "stellar_steady_hand",
     "total_duty_charges": 6,
     "time_limit_sec": 420,
     "mission_elapsed_sec": 62.4,
     "time_remaining_sec": 357.6,
     "completed_crafts": 1,
     "max_quality_crafts": 1,
     "deliverables_completed": 1,
     "deliverables_required": 0,
     "timing_model": {"model_name": "standard_live", "buff_sec": 2.2, "action_sec": 3.2, "craft_overhead_sec": 5.0},
     "mission_score": 1000,
     "current_stage": 1,
     "current_multiplier_pct": 150,
     "next_stage_threshold": 2500,
     "stages": [
       {"stage": 0, "threshold": 1000, "multiplier_pct": 100, "recover_time_sec": 180, "recover_charges": 2},
       {"stage": 1, "threshold": 2500, "multiplier_pct": 150, "recover_time_sec": 360, "recover_charges": 6},
       {"stage": 2, "multiplier_pct": 200, "recover_time_sec": 0, "recover_charges": 0}
     ],
     "mission_type": "score_timed_3stage",
     "craft_elapsed_sec": 0.0
   }
   ```
   > 说明：`mission_context` 透传国服 7.55 实测可观测任务状态（库存、剩余充能、任务时钟、已完成炉数与交付数，以及可选的实测计分字段 `mission_score`、`current_stage`、`current_multiplier_pct`、`bronze_score`、`silver_score`、`gold_score`、`next_stage_threshold`、`stages`、`mission_type`、`craft_elapsed_sec`，均按 `skip_serializing_if = "Option::is_none"` 保持向后兼容）。`mission_start.mission_spec` 同样包含可选的 `bronze_score`/`silver_score`/`gold_score`（标准任务）与 `stages`（3 阶段超难任务）。
3. **`mission_end`（每局任务结束后）**：
   ```json
   // Runner -> Adapter
   {
     "op": "mission_end",
     "req_id": 99,
     "mission_episode_id": "dt_7_51_auxesia_u1396_timed_ssh4#0",
     "mission_id": "dt_7_51_auxesia_u1396_timed_ssh4",
     "outcome": "time_expired",
     "summary": {
       "deliverables_completed": 4,
       "deliverables_required": 0,
       "attempted_crafts": 5,
       "completed_crafts": 4,
       "max_quality_crafts": 4,
       "cumulative_quality_ratio_sum": 4.0,
       "timeout_aborted_crafts": 1,
       "duty_charges_spent": 4,
       "duty_charges_wasted": 8,
       "mission_elapsed_sec": 780.0,
       "gcd_overrun_seconds": 0.0,
       "mission_score": 6500,
       "stage_reached": 2
     }
   }
   // Adapter -> Runner
   {"req_id": 99, "ok": true, "error": null}
   ```

### 5.3 任务随机流域分离

任务赛道沿用 `sha256_domain_separated_v2`，使用独立域前缀：
- 环境侧：`mission-runner-env-v2:`，输入为 `env_salt_le || dataset_seed_le || mission_id_utf8 || ep_idx_le || craft_attempt_idx_le`。
- 求解器侧：`mission-solver-rng-v2:`，同上格式下发为单炉 `episode_start.episode_seed`；`mission_start.mission_seed` 使用 `craft_attempt_idx = u64::MAX`。
- 普通 HQ 判定侧：`mission-hq-roll-v2:`，仅用于 `normal_hq_*` 产出品（如 `U31` 成品 `36206`）按 `FF14_HQ_LOOKUP` 掷 HQ，不干扰球色与技能成功率随机流。

### 5.4 统一外置包装策略（用于全部 v1 适配器）

对所有 `capabilities.mission_context == false` 的 v1 适配器（含 `step` 与 `macro` 两种模式），runner 不发送 `mission_start`/`mission_end`/`mission_context`，而是按 `--mission-policy` 统一分配每炉可见充能上限，并在每炉结束按实际消耗量从任务总充能池永久扣减：

| 策略 (`--mission-policy`) | 单炉可见充能规则 | 适用定位 |
| :--- | :--- | :--- |
| `passthrough`（v1 默认） | 透传任务当前全部剩余充能 `remaining_duty_charges` | 测量不限制单炉用量时的真实行为 |
| `even_cap` | 限时 3 阶段超难为**单炉固定上限 1 次**（`min(remaining, 1)`，用于防止单炉透支与宏求解器充能状态空间爆炸）；有限多炉/串行链按 `ceil(remaining / remaining_crafts_est)` 均分 | 统一均匀/固定上限节流对照基线 |
| `cap_first` | 串行链仅给前置配方（`intermediate`）、多炉仅给第 1 炉；后续炉给 `0` | 充能集中前置炉对照 |
| `cap_second` | 串行链仅给成品配方（`final`）、多炉从第 2 炉起释放剩余充能；第 1 炉给 `0` | 充能留给后续炉对照 |
| `zero_duty` | 所有炉次固定给 `0` | 无限定技能下界基线 |

- **`macro` 模式缓存与任务内重算**：同一任务内按 `(recipe_id, effective_ssh_charges, effective_mm_charges, profile_key, specialist)` 缓存正常 `solve_macro` 结果，并在任务时钟、库存状态机与随机球引擎下逐炉回放（瞬态 RPC/进程错误不写入缓存；求解器自报超时单独短路且不计入正常 `macro_cache_hits`）。`MissionResult.macro_solve_wall_ms` 汇总缓存未命中的宏求解墙钟耗时；对 `craft_idx > 0` 因剩余充能变化触发的缓存未命中 `solve_macro`，其墙钟耗时超过 `craft_overhead_sec` 的部分计入影子时钟 `gcd_overrun_seconds`。
- **计时模型与超 GCD 影子时钟**：支持 `--timing-model standard_live`（Buff `2.2s` / 制作 `3.2s` / 每炉 UI 开销 `5.0s`，默认）与 `ideal_gcd`（`2.0s` / `3.0s` / `3.0s`）。任务主时钟以整数毫秒精确累计与判界，避免浮点舍入误差。`step` 模式按物理思考窗口对齐影子时钟：首步思考窗口为 `craft_overhead_sec`，之后每步思考窗口为上一步动作动画时长 `prev_window_sec`，单步墙钟超出部分 `(step_wall_sec - prev_window_sec).max(0)` 累加至 `gcd_overrun_seconds`；对 `craft_idx > 0` 的 `episode_start` 墙钟耗时超出 `craft_overhead_sec` 的部分同样计入 `gcd_overrun_seconds`（同时扣减首步剩余窗口），并独立输出影子时钟指标 `realtime_adjusted_*`（3 阶段超难任务下影子时钟独立运行同一套过段延长与倍率状态机，慢求解器未及时过段时不享受后续延时与倍率）。
- **官方国服 7.55 计分与阶段恢复规则（`official_cn_755_v1`）**：
  - 计分引擎位于独立纯函数模块 `runner/src/mission/scoring.rs`；同时每局落盘完整逐炉原始轨迹 `episodes[].crafts[]`（含 `mission_elapsed_sec_at_finish` 与 `gcd_overrun_sec_at_finish`），支持主时钟分数与影子时钟 `realtime_adjusted_mission_score` 的 100% 离线重算。
  - 标准银/金星任务（7 题）：达基础交纳条件且 `mission_score >= gold_score` 时提前以 `gold` 停时；未达金星且仍有备箱原料与剩余时间时自动继续补分（包括 `U31`/`U1065` 自动开启第 2 轮 `intermediate -> final`）。
  - 3 阶段超难任务（`U1395`/`U1396`/`U1397`）：每完成一炉成品按当前阶段倍率（`100%`/`150%`/`200%`）计分，过段后立刻叠加 EXD `WKSMissionToDoRecover` 对应延长时间与限定技能充能（充能池不截断回初始上限，如 `U1396` 过 Stage 2 后最高可达 `4+2+6=12` 次）。
- **非法动作审查**：跨炉严禁透支任务充能池或误放另一种限定技能；`MissionResult.illegal_events` 记录前 50 条拒绝事件（含 `mission_id`、`episode_idx`、`craft_idx`、`step`、`attempted_action`、`reason`），离线宏额外统计 `macro_skipped_duty_actions_mean`。
- **逐炉与按配方统计口径**：`per_craft_max_quality_rates[i]` 与 `per_craft_duty_charges_spent_mean[i]` 的分母为实际进入第 `i` 炉（`craft_attempt_idx == i`）的局数（条件统计）；在可重试串行链（如 `U31`/`U1065`）上同一序号可能对应重试前置或成品，需区分各配方表现时以 `per_recipe_stats`（按 `(recipe_id, role)` 统计 `arrival_rate`、`completion_rate`、`max_quality_rate`、`mean_quality_ratio`、`mean_duty_charges_spent`）为准。
