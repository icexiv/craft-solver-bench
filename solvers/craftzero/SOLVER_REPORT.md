# CraftZero (`Loskh/CraftZero`) 调研与本地跑通报告

> 注：本文为上游求解器调研笔记；实际统一接入见 [adapters/craftzero/](../../adapters/craftzero/)（直接调用 Rust crate，支持 `max_steps=250`），基准评测结果见根目录 [REPORT.md](../../REPORT.md)。

- **目标目录**：`solvers/craftzero`
- **仓库版本**：`main` @ `eed6694`（推理代码与 `v1.1.0` tag `14c4ed2` 一致，仅新增 README 与协议变更）
- **模型权重**：`weights/exit44_soup.safetensors`（15,060,383 bytes，fp32，3,763,754 参数，SHA-256 `98a499591031e8ea509fdd6dde1a6556e2fc12c9879144ad5c4a2ec7b8c7a918`）
- **开源协议**：主体代码 **AGPL-3.0**；权重文件 **CC BY-NC-SA 4.0**；内置改编的 `raphael-sim` / `raphael-solver` 保留 **Apache-2.0**

---

## 1. 本地构建与跑通验证

### 编译环境与命令

- 主机：NixOS Linux（AMD Ryzen 9 9950X3D2 16C/32T，支持 AVX-512，`rustc 1.97.1` / `cargo 1.97.1`）
- **NixOS 构建注意**：当前会话的 FHS 包装层注入了 `NIX_LDFLAGS=-L/usr/lib -L/usr/lib32`，会把 `build-script` 链接到 `/usr/lib/libc.so.6`（glibc 2.44）并与 Rust 工具链的 glibc 2.42 冲突。编译前需 unset `NIX_CFLAGS_COMPILE`、`NIX_CFLAGS_LINK`、`NIX_LDFLAGS`。
- 实际构建命令（启用本机 AVX-512 FMA 自动向量化，产物全部落在目标目录 `target/`）：

```sh
cd solvers/craftzero/repo/inference
env -u NIX_CFLAGS_COMPILE -u NIX_CFLAGS_LINK -u NIX_LDFLAGS \
  RUSTFLAGS="-C target-cpu=native" \
  CARGO_TARGET_DIR=../../target \
  TMPDIR=../../tmp \
  cargo build --release --bin craftzero-serve --bin craftzero-bench
```

- **编译产物**：
  - `target/release/craftzero-serve`（6.6 MB，含内嵌 gzip 配方表与 ACT 悬浮窗资源）
  - `target/release/craftzero-bench`（4.4 MB，离线对拍与评测 CLI）
  - 耗时：15.75s，零警告、零错误。
- **单元测试**：`cargo test -p craftzero-core -p craftzero-nn -p craftzero-search -p craftzero-serve -p raphael-sim` 全部通过（含 `craftzero-serve` 9/9、`raphael-sim` 61/61、`craftzero-core` & `craftzero-search` 全绿）。

### 冒烟测试脚本（`smoke.sh`）

脚本位于 `solvers/craftzero/smoke.sh`（无头运行，不拉起任何 GUI 窗口，退出时发送 `SIGINT` 触发优雅关闭并清理临时磁盘缓存）：

1. 启动 `craftzero-serve`（`--host 127.0.0.1 --port 18765 --sims 512 --threads 0 --no-log`），由 GNU `time -v` 统计整进程资源。
2. `GET /health`：返回 `status: "ok"`，确认加载 `exit44_soup`（`encoder: "C"`, `input_dim: 131`, `num_actions: 38`, `rules_version: "7.x-20261226.1"`, `catalog_recipes: 13892`）。
3. `GET /recipes/lookup?recipe_id=38246`：命中 7.x 损毁的水道高难配方（`rlvl=776`, `is_expert=true`, `conditions_flag=1523`, `dur=60`, `prog=11250`, `qual=31520`）。
4. `POST /advise` 请求 1（水道高难 `38246`，`step=0`，专家证开启，冷启动）：返回动作 `34`（`QuickInnovation`），`can_finish=true`，`sims_executed=512`，`prepare_ms=3870.1ms`，`elapsed_ms=4657.0ms`。
5. `POST /advise` 请求 2（水道高难 `38246`，`step=1` 高效球，热缓存）：返回动作 `22`（`Manipulation`），`cache_hit=true`，`prepare_ms=0.0ms`，`elapsed_ms=214.5ms`。
6. `POST /advise` 请求 3（7.x 宇宙高难 `37520`，`stellar_steady_hand_charges=1`，`material_miracle_available=true`，`schema_version=4`）：返回动作 `19`（`Reflect`），`condition_source="community:6,19"`，`miracle_available_effective=true`，`prepare_ms=23111.2ms`（首跑在 13.69s–23.11s 之间波动），搜索耗时 `~211ms`。
7. `SIGINT` 干净退出，退出码 `0`。

---

## 2. 实测耗时、内存与 CPU

以下均在 Ryzen 9 9950X3D2 上使用 `target-cpu=native` 原生 release 二进制实测。

### 整进程资源（`smoke.sh`，`sims=512`，`threads=0`）

| 指标 | 实测值 | 说明 |
| --- | --- | --- |
| 空载常驻内存（`VmRSS` / `VmHWM`） | 23.7 MB / 37.1 MB | 仅加载 15 MB 权重与 13,892 条内嵌配方 |
| 空载线程数（`threads=8`） | 33 | 32 Tokio worker + 主线程（预计算启动后扩至 42） |
| 满载线程数（`threads=0`） | 69 | 32 Tokio + 32 Rayon 全局池 + 异步缓存/证书线程 |
| 峰值内存（`Maximum resident set size`） | **5,981,164 KB（≈5.70 GiB）** | 同时驻留 `38246(specialist)` 与 `37520(specialist+ssh=1)` 两套 Raphael 预计算表 |
| `CZSC0003` 磁盘缓存体积 | 243 MB（`38246`）/ 665 MB（`37520`） | Zstd 压缩后的持久化 DP 表 |

### 分场景冷启动 / 磁盘重载 / 热态单步延迟

| 场景（参数） | `threads` | `sims` | `prepare_ms` | 总 `elapsed_ms` | 决策来源 | 备注 |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| 7.x 普通 `36062`（`dur=35`, 非专家） | 8 | 192 | 618.8 | 726.5 | `search` | 增量 RSS ≈ +84 MB |
| 7.x 普通 `36062`（热缓存） | 0 | 192 | 0.0 | **19.3** | `search` | 单步 MCTS 搜索 |
| 5.x 天穹街高难 `34473`（Lv80, 专家） | 8 | 192 | 915.7 | 1063.7 | `search` | `community:73`，增量 RSS ≈ +134 MB |
| 6.x 无人岛高难 `35699`（Lv90, 非专家） | 8 | 192 | 1189.5 | 1413.3 | `search` | `community:61`，增量 RSS ≈ +172 MB |
| 自定义离线配方（`recipe_id=null`, 非专家） | 8 | 192 | 1702.4 | 1926.9 | `search` | `match=reported`, `cond=teamcraft` |
| 7.x 水道高难 `38246`（非专家, 冷启动） | 8 | 192 | 1626.2 | 1874.7 | `search` | 增量 RSS ≈ +234 MB |
| 7.x 水道高难 `38246`（非专家, 热缓存） | 8 | 192 | 0.0 | **83.5** | `search` | 单步 MCTS 搜索 |
| 7.x 水道高难 `38246`（非专家, 热缓存） | 8 | 512 | 0.0 | **121.9** | `search` | 单步 MCTS 搜索 |
| 7.x 水道高难 `38246`（专家, 冷启动） | 0 | 512 | 3870–4336 | 4657–5187 | `search` | `qub=14634 < 31520` |
| 7.x 水道高难 `38246`（专家, 磁盘缓存重载） | 0 | 192 | **334.5** | 915.0 | `search` | 比冷计算快 ~12× |
| 7.x 水道高难 `38246`（专家, 热缓存） | 0 | 512 | 0.0 | **204–214** | `search` | 单步 MCTS 搜索 |
| 7.x 宇宙高难 `37520`（专家+稳手 1+奇迹, 冷启动） | 0 | 512 | 13691–23111 | 13897–23322 | `search` | `ssh=1` 导致 DP 表急剧膨胀 |
| 7.x 宇宙高难 `37520`（专家+稳手 1, 磁盘重载） | 0 | 192 | **1078.4** | 1098.8 | `search` | 加载 665 MB `.czcache` |
| 等级压制普通配方（Lv100 做 Lv80） | 0 | 192 | 90.5 | 90.5 | `opener` | 直接出 `TrainedEye` (`sims=0`) |
| 超 `u16` 品质配方（`quality=70000`） | 8 | 192 | 0.0 | 20.9 | `search` | Oracle 静默降级为 `None`（见第 4 节） |

**性能特征总结**：
- 热态单步搜索非常快（`sims=192` 下 20–85 ms，`sims=512` 下 120–215 ms），神经网络本身纯 Rust SIMD 开销很小。
- 真正的耗时与内存大头是 **Raphael `PersistentSolver` 预计算表**（尤其是 `specialist=true` 叠加 `stellar_steady_hand_charges > 0` 与高 CP 时，`extra_cp_headroom` 自动扩表会让单个场景吃掉 1–4 GB 内存与 10–20s 预计算时间）。开启磁盘缓存后，二次重载降至 0.3–1.1s。

---

## 3. 核心算法实现细节

### 3.1 神经网络（`craftzero-nn/src/safetensors_mlp.rs`, `craftzero-core/src/encoder.rs`）

- **结构**：`CraftResNetMLP`（schema `cz-v4.1`，hidden=512，6 个 Pre-LN 残差块，`SiLU` 激活）：
  - 输入投影：`Linear(131 → 512) → LayerNorm → SiLU`
  - 6 × `ResMLPBlock`：`x + Linear(SiLU(Linear(LayerNorm(x))))`
  - `final_norm` 后接 4 个 2 层头（`512 → 256 → SiLU → out`）：
    - `policy_head`：38 维动作 logits；经合法掩码 softmax，且默认对 `CarefulObservation` 施加 `-25.0` logit 抑制（当存在其他合法动作时）。
    - `value_head`：`sigmoid(logit) → p_success ∈ [0, 1]`（达标概率）。
    - `aux_head`：2 维输出，仅第 2 维有效：`sigmoid(aux[1]) → expected_quality_ratio ∈ [0, 1]`。
    - `rem_steps_head`：`softplus(raw).clamp(0, 120) → rem_steps`（预计剩余步数）。
- **价值合成**：
  - 若 Raphael `step_lb` 有效（`1..255`），取 `eff_rem = max(rem_steps, slb)`；
  - `V = clamp(p_success * clamp(1 - 0.001 * (step + eff_rem), 0, 1), 0, 1)`；
  - 叶节点若触发 `oracle.hard_bounds()`（终局、1 步必败残局、或已达标且 `FinishSolver` 证明必可收尾），直接覆写为精确值。
- **131 维输入编码（Encoder `C`）**：
  - `[0..14]`：进度/品质/耐久/CP 比例与按 `10×base` 归一化的剩余量、工次与开局标记、`base/max` 比值。
  - `[14..22]`：配方最大耐久/CP/对数进展品质、`material_miracle_available`、`specialist`、`miracle_remaining_seconds / 45`、初始稳手层数。
  - `[22..33]`：当前球色 11 维 one-hot。
  - `[33..44]`：当前配方基础 11 球概率分布。
  - `[44..70]`：内静层数及满层标志、8 个计时 Buff（坚信/俭约/崇敬/改革/阔步/掌握/最终确认/宇宙稳手）的归一化剩余回合与开关标志、绝技/专心/快改/剩余设计变动次数/剩余稳手层数/良机标志。
  - `[70..74]`：4 维连击 one-hot（None / BasicTouch / StandardTouch / Observe）。
  - `[74..88]`：有效耐久、进展/品质总倍率、安全推进所需耐久与 CP 余量、一步完结标志、7 类特殊球标志。
  - `[88..92]`：工匠等级、等级差、`TrainedEye` 合法性、初期品质比。
  - `[92..99]`：7 维常量兼容槽（`[0, 1, 0, 0, 0.50, 0.75, 1.00]`，对齐旧模型权重）。
  - `[99..108]`：9 项单步预览增益（制作/模范/坯料/高速/加工/坯料加工/比尔格/精密进展/精密品质）。
  - `[108..120]`：目标品质比例与 Raphael $O(1)$ 查表指标（`has_metrics`, `can_finish`, `qub/tq`, `(tq-qub)/tq`, `(tq-qub)/(10*base_q)`, `can_finish && qub>=tq`, `slb/40`, `slb_valid`, `finish_progress_ub/rem_prog`）。
  - `[120..131]`：按参考动作（`BasicTouch`）推演的下一步 11 球转移分布。

### 3.2 Gumbel Sequential Halving Chance-Node MCTS（`craftzero-search/src/{config,mcts,nodes}.rs`）

- **默认搜索参数**：
  - `num_simulations`：服务端默认 `512`（单次请求可在 `1..=2048` 覆盖；内部训练/评测常用 `192`）。
  - `gumbel_max_considered`：`12`（`sims < 128` 时降为 `8`）。
  - `gumbel_c_visit = 50.0`，`gumbel_c_scale = 1.0`，低 Q 值自适应放大 `gumbel_q_low_threshold = 0.10` / `gumbel_q_scale_cap = 10.0`。
  - 内部树选择：`c_puct = 1.5`，`fpu_reduction = 0.2`，`eval_batch_size = 8`，`virtual_loss = 0.15`。
  - 缓存与复用：`reuse_tree = true`，`use_transposition_table = true`（上限 `65,536` 节点），`step_penalty = 0.001`。
- **关键机制**：
  - **根节点预算分配**：使用 floor halving 严格耗尽请求预算（例如 `limit=12, budget=192 → (12, 64), (6, 64), (3, 64)`）；在线推理关闭噪声（`temperature=0.0, add_noise=false`）。
  - **显式 Chance 节点**：每个动作展开为 `ChanceNode`，枚举（动作成败分支 × 下一步球色分布）；对于有失败率的技能先按成/败分组优先覆盖未访问组，再用低方差赤字规则 `argmax_i (p_i * N - n_i)` 选择分支。
  - **备份规则**：Chance 节点按已访问子节点的条件概率加权期望更新；Decision 节点全动作均被访问后取 `max_a Q`，否则取 `max(best_q, mean_q)`。
  - **安全掩码与规则约束**：展开/选择前调用 `FinishSolver.safe_action_mask()` 剔除执行后无法在纯白球下保证推满进展的动作（零炸锅约束）；`enforce_hs_consume=true` 强制在非红/彩球且专心致志激活时立即消费；`prune_irrelevant_fa=true` 剪掉不会爆进展时的无意义最终确认。

### 3.3 决策链路与 Raphael 证书接管条件（`craftzero-search/src/{session,decision,handoff}.rs`）

每次 `/advise` 按严格顺序依次尝试 4 层：

1. **终局判断（`terminal`）**：`progress >= max_progress`、`durability <= 0` 或 `step >= 80` → 直接返回 `terminal: true, action: null`。
2. **固定规则（`opener` / `finish`，`sims=0`）**：
   - 未达目标品质且 `TrainedEye` 合法且用后仍 `can_finish` → 直接返回 `TrainedEye`。
   - 已达 `target_quality` → 优先找单步 100% 完结技能，否则调用 `FinishSolver.find_finish_sequence()` 执行纯进展收尾。
3. **Raphael 严格接管（`mpc_handoff`，仅 `live` 请求启用，`sims=0`）**：
   - **开局异步证书（`AsyncCertificateProbe`）**：首次见到场景时在后台单线程独立 `PersistentSolver` 搜索全路线（`max_nodes=1,200,000`，`timeout_ms=2500`），且必须通过 `robust_dominated(limit=512)` 全随机分支最坏球色校验才生效。
   - **炉中探针**：同时满足 `!heart_and_soul_active`、`can_finish && qub >= target_quality`、`step_lb <= 12`（若 `ssh >= 2` 则 `<= 8`）且不在冷却期内时，调用 `MidstateSolver.solve_from`（`max_nodes=25,000`，`timeout_ms=15`；普通含黑球配方先试 `adversarial` 求解器再试普通求解器），再通过 `robust_dominated(limit=128, max_ms=5.0)` 校验，通过即锁定整段确定性后缀。
   - **有利球色步数压缩（`try_compress_step`）**：已锁定的路线遇到 Good/Excellent/Pliant/Sturdy/Malleable/Primed 且剩余工次 ≥ 2 时，在 `12 ms` 预算内尝试用更短步数且同样通过 `robust_dominated` 的路线替换。
4. **神经引导搜索（`search`）**：上述均未接管时执行 Gumbel Chance-Node MCTS。

---

## 4. 版本支持范围与不支持边界

### 配方与玩法覆盖

| 类别 | 内置目录 | 模拟器与规则 | 球色概率校准 | 训练分布与实测表现 |
| --- | --- | --- | --- | --- |
| 普通配方（Lv50–100） | 完整（13,892 条，`rlvl 0..799`） | 完整（含 `TrainedEye`、4 球强制回退白球） | `default_condition_probs` + 宇宙四球特判 | Lv100 覆盖充分；`job_level < 50`、`quality=0`、`max_level_scaling != 0` 未进入训练池 |
| 5.x 天穹街高难（Lv80） | 56 条（`rlvl 481, 511–516`） | 完整 | `conditions.rs` 已收录 Grade 2/3/4 实测表 | 规则与接口可跑通，但 `exit44_soup` 主采样偏重 Lv100，旧版本仅少量覆盖 |
| 6.x 无人岛/肝武高难（Lv90） | 48 条（`rlvl 611, 621, 641–644`） | 完整 | `conditions.rs` 已收录无人岛与 6.x 肝武共 10 组 | 同上，可跑通但非核心门控集 |
| 7.x 损毁的水道高难（Lv100） | 8 条（`38246..38253`, `rlvl=776`, `flag=1523`） | 完整支持 1523 全部球色含 `Robust=10` | **未收录进社区表**，回退到 `teamcraft` 近似均匀分布 | 接口跑通正常；但 `Robust` 在 CraftZero 中是可观测球色而非隐状态 HMM |
| 7.x 宇宙探索（月/法/奥/奥克） | 1,584 条（含 432 高难、184 条带稳手） | 完整支持 `StellarSteadyHand`、`MaterialMiracle`、专家 3 技 | 收录 50 组社区实测表 + `MIRACLE_DIST` 6 球覆写 | **核心训练与门控主战场**（`val_7x` 18 组均来自 7.x Lv100） |

### 明确不支持或会触发退化的边界

1. **`u16` 数值上限静默退化**：`ScenarioOracle::new_with_cache` 判断 `progress/target_quality/durability/cp <= 65535`。任意一项超过 `65535` 时 `handle_norm` 变为 `None`，不会报错，但 `qub` 坍塌为当前品质、`slb` 恒为 `255`，神经网络 12 维符号特征失真，Raphael 接管彻底关闭；`progress > 65535` 时还会失去 `CoreFinishSolver` 加速。
2. **80 步硬截断**：`build_context` 将 `max_steps` 写死为 `80`，`state.step >= 80` 直接按终局返回 `action: null`。
3. **HTTP 层不支持传入自定义球色概率分布**：`/advise` 仅接受 `conditions_flag` 位掩码，具体概率由 `calibrated()` 查表写死（无法注入自定义转移矩阵、无法传入 `RobustHmm` 连续结实计数 `sturdy_streak`、无法关闭普通四球的 `force_normal`）。
4. **单阈值目标函数**：优化目标为 `P(quality >= target_quality) * (1 - 0.001 * step)`（未达标即 0 分），不支持收藏品多档期望收益最大化或“尽量拉高连续品质”目标。
5. **专家制作图与设计变动限制**：HTTP 协议没有 `delineations` 字段，内部固定为 `3`；`CarefulObservation` 在网络先验中被 `-25.0` 硬抑制，除唯一合法动作外几乎不会被选中。
6. **Raphael 原生表不含 `MaterialMiracle` 与 `FinalAppraisal`**：两者仅在 CraftZero 模拟器与外层前缀搜索（`solve_with_final_appraisal` 最多 2 层深度 / 24 次子调用）中处理，不参与 `PersistentSolver` 的 QUB/SLB 预计算。
7. **并发与内存上限**：`craftzero-serve` 用单把全局 `Mutex<InferenceEngine>` 串行处理请求，无并发推理能力；内部场景缓存上限 `MAX_SCENARIO_CACHE = 8`，但在 `specialist=true` 且 `ssh > 0` 的高难配方下，仅 2 个场景即可吃到 ~5.7 GiB RSS，连续切换 8 个此类场景有 OOM 风险。

### 离线自定义配方调用能力

- **不受固定 catalog 限制**：`POST /advise` 支持 `recipe_id: null` 并传入任意自定义 `durability / progress / quality / dividers / modifiers / rlvl / conditions_flag / stats / state`；若不传 `rlvl`，系统会先按 11 字段签名反查内嵌目录，未命中则退回 `level_table(job_level)` 猜测。
- **两层差异**：
  - 通过 **HTTP 服务** 只能传自定义配方数值，不能自定义 `condition_probs`（受 `calibrated()` 控制）。
  - 通过 **Rust crate**（`craftzero-core` + `craftzero-nn` + `craftzero-search`）可直接构造 `RecipeSpec` 并填入任意 `condition_probs`、`force_normal` 与 `max_steps`，完全脱离内嵌 catalog。
- **分布外风险**：模型权重针对 Lv50–100（主体为 Lv100 7.x 装备数值）训练，在低等级或极端数值比例下先验质量会下降，更多依赖 MCTS 与 Raphael 兜底。

---

## 5. 精确输入输出协议与接入统一 Benchmark 建议

### HTTP 协议要点

- `GET /health`：检查服务状态与模型/规则版本。
- `GET /recipes/lookup`：按 `recipe_id` / `item_id` / `job_id`（兼容 `0..=7` 与 `8..=15`）/ 三维参数反查配方。
- `POST /advise`：
  - 请求必填：`recipe`、`stats`、`state`；推荐固定携带 `"schema_version": 4`、独立 `"craft_id"`、`"state_source": "live"`（或单步无状态评测用 `"preview"`，注意 `"preview"` 会关闭 `StrictHandoffController` 与树复用！）、`"starting_quality"`、`"target_quality"`、`"sims"`（`1..=2048`）、`"observed_action"`（支持 `0..=37` 或技能名）。
  - 响应字段：`action`（`0..=37` 或 `null`）、`terminal`、`can_finish`、`sims`、`sims_executed`、`elapsed_ms`、`heads`（含 `value / p_success / rem_steps / expected_quality_ratio / qub / slb / root_value`）、`candidates`（top 8 含 `prob / prior / q_value / visits / is_safe`）、`meta`（含 `decision_source`: `"terminal" | "opener" | "finish" | "mpc_handoff" | "search"`、`condition_source`、`cache_hit`、`prepare_ms`）。
  - 校验失败返回 `422`，内部异常返回 `500`。

#### 球色枚举 ID（`0..=10`）

| ID | 名称 | 说明 | ID | 名称 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `0` | `Normal` | 通常 | `6` | `Pliant` | 高效（CP 减半） |
| `7` | `Malleable` | 大进展（进展 1.5×） | `1` | `Good` | 高品质 |
| `2` | `Excellent` | 最高品质（下步必 Poor） | `8` | `Primed` | 长持续（Buff +2） |
| `3` | `Poor` | 低品质 | `9` | `GoodOmen` | 好兆头（下步必 Good） |
| `4` | `Centered` | 安定（成功率 +25%） | `10` | `Robust` | 强结实（耐久减半，下步必 Sturdy） |
| `5` | `Sturdy` | 结实（耐久减半） | | | |

动作 ID `0..=37` 完整表见 `repo/docs/serve-api.md`。

### 接入 `icexiv-craft` 统一 Benchmark 题目源的适配器建议

对照 `$ICEXIV_CRAFT_DIR/crates/craft-sim/src/{types,sim,profile}.rs`，给出以下具体接入方案：

1. **隔离方式优先选子进程（兼顾协议与许可隔离）**
   - CraftZero 为 **AGPL-3.0** + 权重 **CC BY-NC-SA 4.0**，而 `icexiv-craft` 为 **MIT**。评测胶水层应以**独立子进程**方式调用 CraftZero，不要把 CraftZero crate 直接依赖进 `icexiv-craft` 主 workspace。
   - **路线 A（最快落地）**：直接拉起本机 `target/release/craftzero-serve`，Benchmark runner 通过 `http://127.0.0.1:<port>/advise` 逐回合对话。缺点是无法向 CraftZero 注入题目源自定义的 `condition_probs`，且单进程只能串行跑局。
   - **路线 B（严谨评测推荐）**：在 `solvers/craftzero/` 下写一个独立的轻量 Rust CLI 适配器（类似 `craftzero-bench`），从 stdin/stdout 读统一 JSONL 题目与回合状态，直接调用 `craftzero-core/nn/search`：
     - 可直接把 Benchmark 题目源的精确 `ConditionWeights` 写入 `RecipeSpec.condition_probs` 与 `force_normal`，消除不同球色先验带来的评测偏差；
     - 可按题目分组复用 `Arc<MidstateSolver>` + `oracle.fork_worker()`，参考 `craftzero-bench` 用 `std::thread::scope` 开多 OS 线程并行跑多种子（切勿在外层 Rayon 中持写锁调用 `PersistentSolver`，会死锁）；
     - 每组题目跑完立刻 `drop(oracle)` 释放数 GB 的 `BumpPool`，避免服务端 8 场景 LRU 常驻爆内存。
2. **动作空间对齐（35 vs 38）**
   - `icexiv-craft` 的 `ExpertAction` 为 35 动作，比 CraftZero 少 `FinalAppraisal (29)`、`TrainedEye (36)`、`MaterialMiracle (37)`。
   - 若统一评测集限定 35 动作：在 `state` 中保持 `material_miracle_available=false`、`material_miracle_remaining_seconds=0.0`；若评测非高难低级配方或需禁用最终确认/神速，在适配器层屏蔽动作 29/36（或在评测模拟器侧决定是否开放 `FinalAppraisal`）。
   - 注意命名差异：`MastersMend` ↔ `MasterMend`、`WasteNotII` ↔ `WasteNot2`；建议全程用数值 ID 映射表，避免字符串拼写分歧。
3. **球色与零作弊信息隔离（非常关键）**
   - `icexiv-craft` 为 10 球（`0..=9`），对 7.x `flag=1523` 的 `Robust` 采用隐状态 `RobustHmm`，玩家与求解器只能观测到 `Sturdy`（不提前知道是否为强结实首回合）。
   - 适配器映射状态时，**严禁将评测环境的隐藏 `Robust` 状态转成 `condition=10` 传给 CraftZero**，必须按实机可观测界面统一传 `condition=5 (Sturdy)`，否则 CraftZero 会获得其他求解器没有的“预知下一回合必结实”优势。
4. **会话模式与缓存参数**
   - 走 HTTP 完整对局评测时，必须设置 `"state_source": "live"` 并为每局分配唯一 `"craft_id"`，同时每步回传上一步实际执行的 `"observed_action"`；不要误用 `"preview"`（会禁用树复用与 Raphael `mpc_handoff`，显著拉低真实表现）。
   - 批量评测开启 `--cache-dir <bench_cache>` 并合理设置 `--threads 4..8`（避免 32 核下 Tokio 与 Rayon 线程过度争抢），且务必按 `(recipe, stats, target_quality)` 聚类排序后再依次请求，最大化复用预计算表。
5. **目标值设定**
   - CraftZero 需要明确标量 `target_quality`：对于标准满品质/高难达线题直接传 `recipe.quality` 或对应档位线；若对比多档收藏品期望分数，需要注明 CraftZero 属于单阈值目标求解器，并在同一 `target_quality` 设定下记录其达成率、爆锅率、平均步数与单步 P50/P95 延迟。
