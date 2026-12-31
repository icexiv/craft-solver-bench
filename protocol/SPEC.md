# Unified Craft Solver Benchmark Protocol (v1 / v2)

所有求解器适配器统一实现 **NDJSON over `stdin`/`stdout`** 协议：
- 每行一条独立 UTF-8 JSON 对象（`\n` 结尾，立即 flush）。
- 业务与调试日志只能输出到 `stderr`，`stdout` 严禁混入非 JSON 行。
- 统一评测器（`runner/`）持有唯一权威随机模拟器与固定种子流，所有求解器只负责返回动作名（`macro` 模式返回完整静态宏；`step` 模式每回合返回下一步动作名）。
- 所有带 `req_id` 的请求（`solve_macro`、`episode_start`、`step`、`episode_end`、`mission_start`、`mission_end`），适配器**必须原样回显非空整数 `req_id`**；`runner/` 严格校验 `resp.req_id == Some(req_id)`（省略或不匹配均判定为协议错误）。

---

## 1. 规范枚举名称

### 1.1 状态球（11 种可观测球色）
`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`

> 说明：`Robust`（强韧 / bit 10 = 1024）是 FF14 7.x 真实独立可观测状态球，当步效果与 `Sturdy` 相同（耐久消耗减半、向上取整），且下一步 100% 确定性转移至 `Sturdy`（与 `GoodOmen -> Good` 对称）。`runner/` 与协议直接透传真实可观测 `"Robust"`，不隐藏为 `"Sturdy"`。

### 1.2 动作名（FF14 英文 PascalCase，38 种）
- **35 核心动作**：
  `MuscleMemory`, `Reflect`, `BasicSynthesis`, `CarefulSynthesis`, `Groundwork`, `RapidSynthesis`, `IntensiveSynthesis`, `PrudentSynthesis`, `BasicTouch`, `StandardTouch`, `AdvancedTouch`, `PrudentTouch`, `PreparatoryTouch`, `HastyTouch`, `DaringTouch`, `PreciseTouch`, `RefinedTouch`, `ByregotsBlessing`, `TrainedFinesse`, `DelicateSynthesis`, `Veneration`, `Innovation`, `GreatStrides`, `Manipulation`, `WasteNot`, `WasteNot2`, `MasterMend`, `ImmaculateMend`, `Observe`, `TricksOfTheTrade`, `HeartAndSoul`, `CarefulObservation`, `TrainedPerfection`, `QuickInnovation`, `StellarSteadyHand`
- **3 扩展动作**：
  `FinalAppraisal`, `TrainedEye`, `MaterialMiracle`

> 常见别名转换由各适配器自行处理（如 `MastersMend` -> `MasterMend`、`WasteNotII` -> `WasteNot2`、`byregot_s_blessing` -> `ByregotsBlessing`、`Groundwork2` -> `Groundwork`）。

---

## 2. 题目对象 `case` 结构

常规单炉数据集 `dataset/recipes_2x_to_7x.json` 包含 45 道非宇宙配方（34 道常规/秘籍 + 11 道常规高难专家），宇宙探索任务数据集 `dataset/cosmic_missions_7x.json` 包含 10 个 `WKSMissionUnit`（14 道内嵌配方）。评测器向求解器下发的 `case`（对应 `runner/src/protocol.rs` 中 `ProtocolCase`）结构如下（以 `dt_7_55_aqueduct_5star` 在 `era_bis` 档位下的报文为例）：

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
> - `case.highlight_zone` 为可空字符串（`string | null`），非高亮聚焦区配方为 `null`。
> - `case.recipe.min_quality` 在协议层承载硬品质门槛（对应数据集中的 `required_quality` / `min_quality`）。
> - `case.recipe.condition_probs` 为 `map<string, number>`，键名来自 11 种可观测球色（`Poor` 由 `Excellent` 确定性触发，不参与随机抽样；`GoodOmen -> Good` 与 `Robust -> Sturdy` 均为 100% 确定性转移）。
> - 默认 `max_steps` 为 `250`（防死循环安全护栏）。评测输出 JSON 在 `meta.max_steps` 中记录本次步数上限，并在每道配方/用例结果中记录 `max_steps_hits`。

### 2.1 球色分布覆盖模式（`--orb-model-override <dataset|community>`）

默认 `--orb-model-override dataset` 使用数据集校准分布。传入 `--orb-model-override community`（记录在 `meta.orb_model_override` 中）时，覆盖规则如下：

1. **使用 `cn_live_755` 权重的 6.x / 7.x 常规配方（原 `86/12/2%` `standard_markov`）**：
   - 覆盖为经典社区 / Teamcraft 常规 `standard_markov` 分布（`Good -> Normal`、`Excellent -> Poor -> Normal`）：
     - 工匠等级 `>= 63`（含「品质保证」特性）：`Normal: 0.71`, `Good: 0.25`, `Excellent: 0.04`。
     - 工匠等级 `< 63`：`Normal: 0.76`, `Good: 0.20`, `Excellent: 0.04`。
2. **使用 `cn_live_755` 权重的 `flag = 1523` 高难配方（如 7.55 损毁的水道）**：
   - 保持真实 11 态可观测 `Robust` 机制不变（`conditions_flag = 1523`、`Robust -> Sturdy` 100%），仅将新鲜抽样权重覆盖为经典社区 r/ffxiv（`gid=1704064263` row 16）分布：
     - `Normal: 0.20`, `Good: 0.12`, `Centered: 0.15`, `Sturdy: 0.08`, `Pliant: 0.15`, `Malleable: 0.10`, `Primed: 0.10`, `Robust: 0.10`（总和 `1.00`）。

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
  "capabilities": {
    "mission_context": false,
    "time_budget_aware": false,
    "supports_stellar_steady_hand": false,
    "supports_material_miracle": "none",
    "macro_reads_good_bonus": false,
    "timing_sensitive": true,
    "compute_profile": "heap_managed",
    "memory_profile": "low",
    "prefers_isolated_process": false
  },
  "error": null
}
```

> 说明：
> - `capabilities` 为可选对象；缺省任何字段均按最保守语义处理（`mission_context: false`、`time_budget_aware: false`、`supports_stellar_steady_hand: true`、`supports_material_miracle: "full"`、`macro_reads_good_bonus: true`、`timing_sensitive: true`、`compute_profile: "standard"`、`memory_profile: "low"`、`prefers_isolated_process: false`），与既有 Protocol v1 适配器完全向后兼容：
>   - `supports_stellar_steady_hand`（`bool`，默认 `true`）：求解器是否实际消费 `stellar_steady_hand_charges` / `steady_hand_left` 并可能施放 `StellarSteadyHand`。
>   - `supports_material_miracle`（`"full" | "bool_only" | "none"`，默认 `"full"`）：`"full"` 表示消费整数充能次数；`"bool_only"` 表示仅在 `material_miracle_left == 0` 时读取 `material_miracle_charges > 0` 布尔可用位（如 CraftZero）；`"none"` 表示完全忽略 `MaterialMiracle`。
>   - `macro_reads_good_bonus`（`bool`，默认 `true`，仅 `mode == "macro"` 有意义）：静态宏求解期是否消费 `splendorous_good_bonus`（1.75× 高品质倍率）。声明 `false` 时，调度器可在配对的 `150`/`175` 档位间复用静态宏，并通过 `--reuse-macro-from` 在 Rust `SimEngine` 中分别按当前档位（含 1.75× 红球）完整真实回放全部局。
>   - `timing_sensitive`（`bool`，默认 `true`）：搜索终止条件、迭代深度或解质量是否受壁钟预算（`budget_ms` / `macro_budget_ms` / 硬超时边界）影响。`false` 表示严格定工量、固定深度、单次前向或确定性规则，CPU 主频或 SMT 仅影响耗时测量，对动作序列与结果 0 比特影响，允许进入高吞吐确定性池（Pool D）。
>   - `compute_profile`（`"heavy_simd" | "heap_managed" | "memory_heavy" | "standard"`，默认 `"standard"`）：主要微架构压力类型。`heavy_simd` 表示持续宽向量计算（如 AVX-512 `zmm` 密集内核，高核数易撞击封装 PPT 墙）；`heap_managed` 表示托管运行时（.NET CLR / Bun JSC）持续堆分配与 GC 压力；`memory_heavy` 表示活跃工作集超出私有 L2 并竞争 L3/DDR5 带宽；`standard` 表示标量或轻前向负载。
>   - `memory_profile`（`"low" | "high"`，默认 `"low"`）：单进程峰值内存量级。`high` 表示常规评测峰值 RSS ≥ 512 MiB 或具显著内存扩张风险，调度器据此执行大内存预算扣减与并发限流。
>   - `prefers_isolated_process`（`bool`，默认 `false`）：是否倾向每题/每用例独立启停子进程以释放大内存或静态全局状态。为 `true` 时退出常驻 `PersistentWorkerPool` 复用；为 `false` 且 `memory_profile == "low"` 时可由调度器自动纳入常驻池。
> - `device` 缺省时默认为 `"cpu"`；握手失败时返回 `{"ok":false,"mode":"step","error":"..."}`。

### 3.2 `macro` 模式（离线静态宏求解器）

```json
// Runner -> Adapter
{"op":"solve_macro","req_id":1,"case":{...},"budget_ms":15000}

// Adapter -> Runner (支持)
{"req_id":1,"ok":true,"supported":true,"actions":["MuscleMemory","Veneration","..."],"solve_wall_ms":142.5,"iterations":12345,"truncated":false,"timed_out":false,"notes":null,"error":null}

// Adapter -> Runner (预算/内存超时未产出完整宏 -> 计入 timeout_count，不误判为 broken)
{"req_id":1,"ok":true,"supported":true,"actions":[],"reason":"timeout","truncated":true,"timed_out":true,"solve_wall_ms":15000.0}

// Adapter -> Runner (明确不支持 -> 横轴断线)
{"req_id":1,"ok":true,"supported":false,"reason":"unsupported_lv100_trained_perfection_bug","actions":[]}
```

> 可选响应字段：
> - `solve_wall_ms`（`number | null`）：适配器自报求解耗时（ms）；runner 始终额外记录权威外部实测耗时 `runner_solve_wall_ms`。
> - `iterations`（`u64 | null`）：搜索迭代或状态数。
> - `truncated`（`bool | null`）、`timed_out`（`bool | null`）：当 `supported == true`、`actions` 为空且满足 `truncated == true` 或 `timed_out == true` 或 `reason == "timeout"` 时，runner 记入 `timeout_count` 且保持 `effective_status = "supported"`，不误判为 `broken(zero_progress_macro)`。
> - `notes`（`string | null`）、`error`（`string | null`）：附加诊断信息与错误原因。

### 3.3 `step` 模式（在线逐步决策求解器）

```json
// 1) 开局（Protocol v2 native 模式会额外附带 mission_context，v1 模式省略该键）
// Runner -> Adapter
{"op":"episode_start","req_id":10,"episode_id":"dt_7_55_aqueduct_5star#0","case":{...},"episode_seed":10001}
// Adapter -> Runner (支持)
{"req_id":10,"ok":true,"supported":true,"prepare_wall_ms":0.0,"notes":null,"error":null}
// Adapter -> Runner (不支持)
{"req_id":10,"ok":true,"supported":false,"reason":"requires_level_90"}
```

> **权威随机种子域分离派生（`sha256_domain_separated_v2`，见 `runner/src/rng.rs`）**：
> `episode_start.episode_seed` 仅作为求解器内部 RNG（如 MCTS/采样）的确定性种子，与 `runner/` 权威环境模拟器 RNG 通过 SHA-256 域分离隔离：
> 1. **逐配方基准种子（`EpisodeRng::derive_seed`）**：
>    - `base_ep_seed`：若 `ep < episode_seeds.len()` 取 `episode_seeds[ep]`，否则从 `SplitMix64::new(master_seed)` 连续调用 `ep + 1` 次 `next_u64()`。
>    - `recipe_key`：若 `recipe_id != 0` 取 `u64::from(recipe_id).wrapping_mul(0x9E3779B97F4A7C15)`，否则取 `fnv1a_64(case_id_utf8).wrapping_mul(0x9E3779B97F4A7C15)`。
>    - `dataset_ep_seed = SplitMix64::mix(base_ep_seed ^ recipe_key)`（直接执行 SplitMix64 终态混合，无前置 `+ GOLDEN_GAMMA` 加法）。
> 2. **SHA-256 域分离派生（`EpisodeRng::derive_isolated_seeds`）**：
>    - `env_ep_seed = u64::from_le_bytes(sha256("bench-runner-env-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8])`（仅 runner 内部使用，用于派生 `cond_rng` 与 `action_rng`）。
>    - `solver_ep_seed = u64::from_le_bytes(sha256("bench-solver-rng-v2:" || env_salt_le || dataset_ep_seed_le || case_id_utf8 || ep_idx_le)[0..8])`（下发为 `episode_start.episode_seed`）。
> 3. **Salt 与 `meta.env_salt_mode`**：
>    - 默认公开常量 `env_salt = 0x4943455849565632`（ASCII `"ICEXIVV2"`），确保跨求解器同随机流可复现；盲测时显式传入 `--random-env-salt` 或私有 `--env-salt`。
>    - 输出 `meta.seed_isolation` 固定为 `"sha256_domain_separated_v2"`；`meta.env_salt_mode` 在 `single`/`mission` 模式下取值为 `"fixed"` / `"custom"` / `"random"`，在 `cosmic-sweep` 模式下取值为 `"default_public_salt"` / `"custom_cli_salt"` / `"random_os_entropy"`。

```json
// 2) 每步决策（Protocol v2 native 模式会额外附带 mission_context，v1 模式省略该键）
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
    "material_miracle_left": 0,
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
> - `state.material_miracle_left` 的单位严格为**秒**（`0..=45`）：激活 `MaterialMiracle` 时置 `45`，此后每步按动作动画时长扣减 `2` 秒（Buff/功能类）或 `3` 秒（进展/品质/耐久类），归 `0` 时结束；适配器**严禁**将其当作剩余步数再乘以步时。
> - `step` 响应可选字段包括 `solve_wall_us`、`iterations`、`timed_out`、`truncated`、`solver_status`（如 `"TimedOut"`）、`reason`（如 `"timeout"` / `"no_action"` / `"no_solution"`）、`notes`、`error`。当适配器返回 `ok: true, action: null` 且携带超时标记时计入 `timeout_count`（不误记为 `illegal_count`）；携带 `reason: "no_action"` / `"no_solution"` 时按正常未完工中止。
> - `episode_end.outcome` 的 9 种枚举值：
>   1. `"completed"`：进展达 `max_progress` 且满足硬门槛品质要求。
>   2. `"failed_min_quality"`：进展达 `max_progress`，但最终品质低于硬门槛 `min_quality`。
>   3. `"failed"`：耐久归 `0` 且进展未满。
>   4. `"max_steps"`：达到 `max_steps`（或总动作数安全上限 `2 * max_steps`）。
>   5. `"no_legal_actions"`：非终局状态下无任何合法动作。
>   6. `"timeout"`：适配器优雅返回步内超时。
>   7. `"no_action"`：适配器优雅返回无解。
>   8. `"illegal_action"`：适配器返回 `ok: false`、未声明原因的 `action: null`、未知动作名或当前状态非法动作。
>   9. `"incomplete"`：兜底未完成状态。
>   > 注：单步 RPC 发生硬超时或协议/进程错误时，runner 会直接终止并重建子进程，不发送 `episode_end`。

### 3.4 `shutdown`

```json
// Runner -> Adapter
{"op":"shutdown"}
// Adapter -> Runner
{"ok":true}
```

---

## 4. 运行期约束、故障判定与 CLI 执行参数

### 4.1 支持状态与熔断规则

1. **三态支持判定（单炉模式）**：
   - **`unsupported`**：适配器在 `solve_macro` / `episode_start` 如实返回 `supported: false` 与 `reason`，不计入支持子集均值。
   - **`broken`（静默失效）**：适配器自报 `supported: true` 但命中以下任一条件时，保留原始 `supported: true` 及全部原始指标，同时标注 `effective_status: "broken"` 与 `broken_reason`：
     - `zero_progress_macro`：`macro` 模式下非超时返回空宏，或宏中不含任何进展技能（`BasicSynthesis` / `CarefulSynthesis` / `Groundwork` / `RapidSynthesis` / `IntensiveSynthesis` / `PrudentSynthesis` / `MuscleMemory` / `DelicateSynthesis`），且 `completion_rate == 0.0`。
     - `adapter_sim_zero_progress`：`notes` 含 `sim_completed=false` 与 `sim_progress=0/` 且 `completion_rate == 0.0`。
     - `illegal_actions_zero_progress`：`episodes_run > 0`、`completion_rate == 0.0`、`illegal_count >= episodes_run` 且 `mean_progress == 0.0`。
   - **`supported`（有效支持）**：正常接收并产出有效推进解（含品质未达标及超时截断空宏）。
2. **`prepare_timeout` 与进程拉起连续 2 次熔断（`cosmic-sweep` / `single` / `mission`）**：
   - 在 `cosmic-sweep` 的 `step` 模式下，同一 case 若连续 **2 局** 在 `episode_start` 阶段发生 `prepare_timeout_ms` 超时，runner 立即终止该 case 剩余局数的重复重试，将剩余局记为 `outcome = "prepare_timeout"`（`completed = false`，`timeouts = 1`），并**保持 `supported = true` 与完整局数分母**（不将运行期超时归类为 `unsupported`）。
   - 在 `single`、`mission`、`cosmic-sweep` 模式下，连续 **2 次** 子进程拉起或 `hello` 失败同样触发熔断（`spawn_circuit_breaker`），剩余局数记失败并保留分母。
3. **零改动上游算法与外部 `/proc` 采样**：
   - 适配器仅做格式与动作名转换，不修改上游求解算法。
   - `runner/src/proc_monitor.rs` 每 `sample_interval_ms`（默认 `50ms`）通过 `/proc/<pid>/task/*/children` 对求解器子树执行 O(子树进程数) 采样，读取 `/proc/<pid>/status`（`VmRSS`、`VmHWM`、`Threads`）与 `/proc/<pid>/stat`（`utime + stime + cutime + cstime`），并输出外部实测耗时 `runner_mean_step_ms` / `runner_step_ms_p50` / `runner_step_ms_p95` / `runner_solve_wall_ms`。常驻 `worker-loop` 模式下任务间对子进程树写入 `/proc/<pid>/clear_refs = 5` 重置内核 `VmHWM`。

### 4.2 `bench-runner` 关键 CLI 参数与子进程环境

`SolverClient::spawn_and_hello`（`runner/src/client.rs`）拉起适配器子进程时自动设置进程组 `setpgid(0, 0)` 并注入环境变量：
- `RAYON_NUM_THREADS=<threads>`
- `OMP_NUM_THREADS=1`
- `DOTNET_gcServer=0`

常用 CLI 参数（见 `runner/src/main.rs`）：

| 参数 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--mode <single\|mission\|cosmic-sweep\|cosmic-dp\|worker-loop>` | 自动推断 | 有 `--sweep-input` 默认 `cosmic-dp`，否则有 `--mission-dataset` 默认 `mission`，否则 `single`；`worker-loop` 从 stdin 消费 NDJSON `recipe_chunk`/`sweep_case` 任务并复用适配器进程 |
| `--episode-range <start..end>` | 无 | 仅 `single` 与 `mission` 模式；左闭右开局号区间（如 `0..50`、`15..30`），按全局局号派生相同随机种子（0 比特偏差），并输出分片合并所需的原始延迟数组（合并后移除） |
| `--profile` / `--gear-profile` | `era_bis` | 属性档位组、别名或 16 档键名（如 `pen_fp_sp_175`、`pen_no_ns_150`、`unm_no_ns_150`） |
| `--pin-cores <spec>` | 无 | 仅 Linux；解析如 `"2"`、`"2,3"`、`"8-11"`，在 `pre_exec` 阶段通过 `sched_setaffinity` 仅绑定求解器子进程树 |
| `--runner-pin-cores <spec>` | 无 | 仅 Linux；将 `bench-runner` 控制进程自身（含 `proc-monitor` / 管道读线程）固定到控制核；未传 `--pin-cores` 时子进程自动恢复原始亲和掩码 |
| `--probe-hello` | `false` | 仅执行一次 `hello` 握手并输出规范化 JSON（含补齐默认值的 `capabilities`），供编排脚本声明式探测能力 |
| `--reuse-macro-from <path>` | 无 | 仅 `cosmic-sweep` 的 `macro` 模式；命中映射时跳过 `solve_macro` RPC，直接在 Rust `SimEngine` 中按当前档位完整真实回放全部局 |
| `--only-recipes <id,...>` | 无 | 单炉或扫测模式下按配方 ID 过滤 |
| `--only-missions <id\|Utag,...>` | 无 | 任务、扫测或离线 DP 模式下按任务 ID / `U1067` 标签 / 数字编号过滤 |
| `--only-cases <case_key,...>` | 无 | 仅 `cosmic-sweep` 模式；按规范 case 键名分片执行（见 5.5 节） |
| `--isolate-per-recipe` | `false` | 每道配方 / 每个任务 / 每个 sweep case 独立启停子进程 |
| `--episodes-normal` / `--episodes-expert` | `20` / `50` | 单炉模式局数（批量套件 `run_benchmark_suite.py` 统一传 `30` / `200`） |
| `--episodes-mission` / `--episodes` (`--episodes-sweep`) | `50` / `50` | 在线任务模式与宇宙扫测模式局数 |
| `--budget-ms` / `--macro-budget-ms` | `50` / `15000` | 单步预算与单宏预算（ms） |
| `--prepare-timeout-ms` / `--hello-timeout-ms` | `60000` / `30000` | `episode_start`/`mission_start` 准备超时与 `hello` 握手超时（ms） |
| `--step-timeout-grace-ms` / `--macro-timeout-grace-ms` | `1000` / `5000` | 在预算之外附加的 RPC 硬超时宽限（ms） |
| `--max-steps` / `--threads` / `--seed` | `250` / `4` / `42` | 最大步数护栏、下发线程数与求解器基础种子 |
| `--duty-charge-cap <u8>` | 无 | 仅 `single` 模式；将单炉限定技能充能截断至 `min(orig, cap)` |
| `--env-salt` / `--random-env-salt` | `0x4943455849565632` | 域分离环境 salt（二者互斥） |
| `--orb-model-override <dataset\|community>` | `dataset` | 球色权重覆盖模式 |

---

## 5. 向后兼容的 Protocol v2 宇宙任务扩展（Cosmic Mission Track）

在保持上述 v1 单炉协议逐字节兼容的前提下，`bench-runner` 支持以 `--mode mission --mission-dataset <path>` 运行完整 `WKSMissionUnit` 原生任务调度（端到端模拟，第 2 回），以及以 `--mode cosmic-sweep` + `--mode cosmic-dp` 运行第 1 回单炉扫测与离线 Bellman DP（`理论最优 (DP)`）。两回均为离线模拟器评测（非游戏服实机），所有 v1 适配器无需任何修改即可参评。

### 5.1 握手能力声明（`hello.capabilities`）

```json
{
  "ok": true,
  "solver_id": "icexiv-sh-det-20ms",
  "solver_name": "icexiv craft-rl-v1 (SH-Det)",
  "mode": "step",
  "device": "cpu",
  "supported_actions": ["MuscleMemory", "..."],
  "version": "0.1.0",
  "capabilities": {
    "mission_context": true,
    "time_budget_aware": true
  }
}
```

- `mission_context`（`bool`，默认 `false`）：适配器是否支持 `mission_start` / `mission_end` 消息，并能消费 `episode_start` 与 `step` 中附带的 `mission_context` 对象。
- `time_budget_aware`（`bool`，默认 `false`）：适配器是否根据 `time_remaining_sec` 与 `timing_model` 调节步数上限或速度偏好。

### 5.2 任务级消息与上下文对象（仅 `native` 模式发送）

当 `--mission-policy` 解析为 `native`（`auto` 模式下适配器声明 `capabilities.mission_context == true`，或显式传入 `--mission-policy native`）时，消息结构严格对应 `runner/src/protocol.rs`：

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
       "name_zh": "俄匊斯零容错链任务示例",
       "name_en": "Oizys Chain Mission Example",
       "planet": "Oizys",
       "patch": "7.41",
       "category": "cosmic_chain_zero_retry",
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
   > 说明：`mission_spec` 中的 `bronze_score`、`silver_score`、`gold_score`（标准任务）与 `stages`（3 阶段超难任务，元素为 `{"stage", "threshold"?, "multiplier_pct", "recover_time_sec", "recover_charges"}`）均为 `Option` 字段，按 `skip_serializing_if = "Option::is_none"` 序列化。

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
     "bronze_score": null,
     "silver_score": null,
     "gold_score": null,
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
   > 说明：`time_remaining_sec` 在无限时任务中为 `null`；可选字段 `mission_score`、`current_stage`、`current_multiplier_pct`、`bronze_score`、`silver_score`、`gold_score`、`next_stage_threshold`、`stages`、`mission_type`、`craft_elapsed_sec` 在值为 `None` 时省略键。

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
       "rank": null,
       "stage_reached": 2
     }
   }
   // Adapter -> Runner
   {"req_id": 99, "ok": true, "error": null}
   ```
   - `mission_end.outcome` 的 5 种枚举值（`MissionOutcome`）：`"completed"`、`"blocked_at_intermediate"`、`"out_of_supply"`、`"time_expired"`、`"aborted_error"`。
   - `summary.rank`（仅标准任务非空）：`"failed"`、`"bronze"`、`"silver"`、`"gold"`；`summary.stage_reached`（仅 3 阶段超难任务非空）：`0` / `1` / `2`。

### 5.3 任务与扫测随机流域分离

全部宇宙模式沿用 `sha256_domain_separated_v2`：
- **在线任务（`--mode mission`）**：
  - 环境侧：`mission-runner-env-v2:`，输入 `env_salt_le || dataset_seed_le || mission_id_utf8 || ep_idx_le || craft_attempt_idx_le`。
  - 求解器侧：`mission-solver-rng-v2:`，同上格式下发为单炉 `episode_start.episode_seed`；`mission_start.mission_seed` 使用 `craft_attempt_idx = u64::MAX`。
  - 普通 HQ 掷骰侧：`mission-hq-roll-v2:`，仅用于 `normal_hq_*` 产出品（如 `U31` 成品 `36206`）按 `FF14_HQ_LOOKUP` 掷 HQ，不干扰球色与动作成功流。
- **第 1 回单炉扫测（`--mode cosmic-sweep`）**：
  - 环境侧：`cosmic-sweep-env-v1:`，输入 `env_salt_le || dataset_ep_seed_le || recipe_id_le || init_quality_le || ep_idx_le`。
  - 求解器侧：`cosmic-sweep-solver-v1:`，同上格式下发为 `episode_start.episode_seed`；同一 `(recipe_id, init_quality, ep_idx)` 跨不同充能档位 `c` 共享配对随机流。

### 5.4 外置包装策略、计时模型与计分规则

对 `capabilities.mission_context == false` 的 v1 适配器，runner 不发送任务消息，而按 `--mission-policy` 控制每炉可见充能上限并在每炉结束后按实际消耗量从任务充能池永久扣减：

| 策略 (`--mission-policy`) | 单炉可见充能规则 |
| :--- | :--- |
| `passthrough`（v1 默认） | 透传当前全部剩余充能 `remaining_duty_charges` |
| `even_cap` | 三阶段超难固定每炉上限 `min(remaining, 1)`；有限多炉/串行链按 `ceil(remaining / remaining_crafts_est)` 均分 |
| `cap_first` | 串行链仅给前置配方（`intermediate`）、多炉仅给第 1 炉；后续炉给 `0` |
| `cap_second` | 串行链仅给成品配方（`final`）、多炉从第 2 炉起给剩余充能；第 1 炉给 `0` |
| `zero_duty` | 所有炉次固定给 `0` |

- **计时模型**：`standard_live`（Buff `2.2s` / 制作 `3.2s` / 每炉 UI `5.0s`）与 `ideal_gcd`（`2.0s` / `3.0s` / `3.0s`），主时钟按整数毫秒累加。影子时钟计算规则为：`step` 模式首步思考窗口取 `craft_overhead_sec`，后续每步取上一步动作动画时长，超出部分累加至 `gcd_overrun_seconds`（次炉起 `episode_start` 超出 `craft_overhead_sec` 的部分同样计入超支并扣减首步窗口）；`macro` 模式对 `craft_idx > 0` 因充能变化触发缓存未命中的重算超出 `craft_overhead_sec` 的部分计入超支。
- **国服 7.55 计分规则（`official_cn_755_v1`，`runner/src/mission/scoring.rs`）**：
  - `expert_reqq_intermediate`：`+80`；`expert_reqq_final`：`+1000`。
  - `normal_hq_intermediate`：NQ `80` / HQ `250`；`normal_hq_final`：NQ `200` / HQ `800`。
  - `collectable_final`：收藏价值 `c = floor(final_quality / 10)` 与 `tier[i] = floor(max_quality * refin[i] / 1000)` 比较，依次得 `0 / 100 / 300 / 700 + (pct_int - high) * floor(300 / (100 - high))`。
  - 在线报告每局完整落盘 `episodes[].crafts[]`（`CraftEpisodeTrace`，含 `mission_elapsed_sec_at_finish`、`gcd_overrun_sec_at_finish`、`base_item_score`、`awarded_score`、`stage_advanced_to`、`time_refunded_sec`、`charges_refunded` 等），支持主时钟与影子时钟 100% 离线重算。
- **非法动作审查**：跨炉严禁透支充能池或误放另一种限定技能；`MissionResult.illegal_events`（与 `CosmicSweepCaseResult.illegal_events`）保留前 50 条拒绝事件。

### 5.5 第 1 回 `cosmic-sweep` 与 `cosmic-dp` 输出结构

- **规范 Case 键名格式**（用于 `--only-cases` 分片与 L3 缓存）：
  ```text
  r{recipe_id}__{profile_key}__iq{init_quality}__{duty_action}_c{charge_cap}
  ```
  示例：`r38199__e73_pen_no_ns_150__iq0__stellar_steady_hand_c6`。
- **`--mode cosmic-sweep` 输出（`schema_version: "cosmic_sweep_v1"`）**：
  - `meta`：包含求解器信息、数据集与档位、`episodes_per_case`、`seed_isolation`、`seed_domain_env`、`seed_domain_solver`、`env_salt_mode`、`macro_shadow_policy`（`"subsequent_uncached_solve_overrun"`）、`total_cases`/`supported_cases`/`unsupported_cases`、硬件与资源汇总。
  - `cases[]`（`CosmicSweepCaseResult`）：每个 `(recipe_id, profile_key, init_quality, duty_action, charge_cap)` 一条记录，含 `supported`、`unsupported_reason`、汇总指标、`/proc` 资源统计及完整逐局列表 `episodes[]`（`CosmicSweepEpisode`，含 `outcome`、`completed`、`quality`、`hq_prob`、`charges_used`、`standard_live_sim_sec`、`ideal_gcd_sim_sec`、`gcd_overrun_sec`、`gcd_overrun_subsequent_sec`、`prepare_wall_ms` 等）。
- **`--mode cosmic-dp` 输出（`schema_version: "cosmic_dp_v1"`）**：
  - `meta`：记录 `scoring_rule: "official_cn_755_v1"`、`dp_time_tick_ms: 200`、`dp_time_resolution_sec: 0.2`、源 sweep 路径与资源汇总、`dp_compute_wall_ms`。
  - `timings`：键为 `"standard_live"`、`"standard_live_shadow"`、`"ideal_gcd"` 三个计时视图块；每个视图块下的 `policies` 键为 `"dp_optimal"`、`"passthrough"`、`"even_cap"`、`"zero_duty"`、`"cap_first"`、`"cap_second"` 六种策略，各自包含 `summary`（`overall` / `by_category` / `by_mission_type`）与 `per_mission[]`（`CosmicDpMissionResult`，含 `gold_rate`、`silver_or_better_rate`、`bronze_or_better_rate`、`expected_score`、`stage1_rate`、`stage2_rate`、`avg_crafts`、`avg_charges_used`、`optimal_first_craft_c`、`optimal_policy_hint`）。
