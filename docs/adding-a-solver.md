# 如何接入新求解器

本文说明如何将新的 FF14 生产求解器接入 `craft-solver-bench`，并通过 `bench-runner` 完成单炉、宇宙扫测（第 1 回）与原生宇宙任务（第 2 回）评测。

---

## 1. 为什么采用进程隔离与 NDJSON 协议

`bench-runner` 不通过 FFI 或进程内动态库加载求解器，而是以独立子进程方式启动适配器，通过 `stdin`/`stdout` 的行分隔 JSON（NDJSON）通信。这样做有三个直接原因：

1. **跨语言零绑定成本**：无论是 Rust、C#/.NET、Python、Node.js/Bun 还是 C++，只要能按行读写标准输入输出即可接入，无需维护 ABI 绑定。
2. **进程级故障与资源隔离**：`runner/src/client.rs` 为适配器创建独立进程组（`setpgid(0, 0)`），单步或单宏超时、崩溃、死循环时可以直接 `SIGKILL` 整棵子进程树并重建；外部 `/proc` 采样与 `--pin-cores` 核绑定也能精确作用于求解器进程树而不影响评测器主控。
3. **许可证边界清晰**：各上游求解器协议涵盖 MIT、BSD-3-Clause、Apache-2.0、Zlib 与 AGPL-3.0；进程间通信避免将不同许可证代码强耦合进同一个可执行文件。

> 重要约束：`stdout` 仅允许输出合法的单行 UTF-8 JSON（每条以 `\n` 结尾并立即 `flush`），任何调试日志、模型加载提示、框架警告都必须输出到 `stderr`。

---

## 2. 选择 `macro` 还是 `step` 模式

求解器在 `hello` 响应中通过 `"mode"` 声明运行模式：

- **`macro`（离线静态宏）**：面向不依赖随机球色的静态宏求解器。每道配方发送一次 `solve_macro`，返回完整动作序列 `actions`，由 `runner` 在配对随机流下回放多局并统计结果。
- **`step`（在线逐步决策）**：面向能观察当前状态球、技能成败与剩余 CP/耐久的在线求解器。每局先发送 `episode_start`，再逐回合发送 `step`（附带当前完整状态 `state` 与 `legal_actions`），终局发送 `episode_end`。

### 消息流示意

```text
[macro 模式]
Runner ── hello ─────────────────────────────▶ Adapter
Runner ◀─ {ok, mode:"macro", ...} ──────────── Adapter
  for each recipe:
    Runner ── solve_macro (req_id, case) ────▶ Adapter
    Runner ◀─ {req_id, ok, supported, actions} Adapter
Runner ── shutdown ──────────────────────────▶ Adapter
Runner ◀─ {ok:true} ────────────────────────── Adapter

[step 模式（单炉 / 宇宙第 1 回扫测）]
Runner ── hello ─────────────────────────────▶ Adapter
Runner ◀─ {ok, mode:"step", ...} ───────────── Adapter
  for each episode:
    Runner ── episode_start (req_id, case) ──▶ Adapter
    Runner ◀─ {req_id, ok, supported} ──────── Adapter
    while not terminal:
      Runner ── step (req_id, state, legal) ─▶ Adapter
      Runner ◀─ {req_id, ok, action} ───────── Adapter
    Runner ── episode_end (req_id, outcome) ─▶ Adapter
    Runner ◀─ {req_id, ok:true} ────────────── Adapter
Runner ── shutdown ──────────────────────────▶ Adapter
Runner ◀─ {ok:true} ────────────────────────── Adapter
```

只实现上述 Protocol v1 协议的适配器，**无需任何改动**即可同时参加：
- 常规单炉 45 题评测（`--mode single`）；
- 宇宙探索第 1 回全员扫测与离线 Bellman DP（`--mode cosmic-sweep` + `--mode cosmic-dp`）；
- 宇宙探索外置包装策略任务模拟（`--mode mission --mission-policy passthrough|even_cap|cap_first|cap_second|zero_duty`）。

---

## 3. 进阶：接入 Protocol v2 宇宙任务上下文

如果求解器具备跨炉充能规划、动态补分或剩余时间感知能力，可在 Protocol v1 基础上向后兼容地扩展 Protocol v2，参加宇宙第 2 回原生调度 (v2) 端到端模拟（`--mode mission --mission-policy native`）：

1. **在 `hello` 响应中声明能力**：
   ```json
   "capabilities": {
     "mission_context": true,
     "time_budget_aware": true
   }
   ```
2. **处理任务生命周期消息**：
   - `mission_start`：携带 `mission_spec`（任务类型 `mission_type`、限时 `time_limit_sec`、限定技能与总充能、素材箱、交付要求、全部内嵌配方 `recipes`、计时参数 `timing_model`，以及标准任务的 `bronze_score`/`silver_score`/`gold_score` 或三阶段任务的 `stages`）。
   - `episode_start` 与 `step`：除原有字段外，额外附带只读对象 `mission_context`，包含当前库存 `inventory`、剩余素材箱 `remaining_supply`、剩余限定技能充能 `remaining_duty_charges`、已用/剩余任务时间 `mission_elapsed_sec`/`time_remaining_sec`、当前得分 `mission_score`、当前阶段 `current_stage` 与倍率 `current_multiplier_pct`、下一阶段阈值 `next_stage_threshold` 以及当前炉已耗时 `craft_elapsed_sec`。
   - `mission_end`：每局任务结束时发送，返回 `{"req_id": req_id, "ok": true}` 并清理任务级临时缓存。

完整 Rust 参考实现见 [adapters/icexiv-craft/src/main.rs](../adapters/icexiv-craft/src/main.rs)。

---

## 4. 最小 Python 适配器模板（支持 v1 `step` + 可选 v2）

下面是一份可直接运行、零外部依赖的最小 `step` 模式适配器模板（保存为例如 `adapters/my-solver/adapter.py` 并 `chmod +x`）。当传入 `--native-mission` 时会同时声明 Protocol v2 并读取 `mission_context`：

```python
#!/usr/bin/env python3
"""Minimal NDJSON v1/v2 step-mode solver adapter template for craft-solver-bench."""

import json
import sys
import time


class MinimalSolver:
    def __init__(self, native_mission: bool = False) -> None:
        self.native_mission = native_mission
        self.threads = 1
        self.default_budget_ms = 50
        self.episodes: dict[str, dict] = {}
        self.mission_spec: dict | None = None

    def is_supported_case(self, case: dict) -> tuple[bool, str | None]:
        # 示例：若求解器仅支持特定等级或机制，在这里明确返回 (False, reason)
        if case["recipe"]["max_progress"] <= 0:
            return False, "invalid_max_progress"
        return True, None

    def choose_action(
        self,
        case: dict,
        state: dict,
        legal_actions: list[str],
        budget_ms: int,
        mission_ctx: dict | None,
    ) -> str | None:
        if not legal_actions:
            return None

        # 可选：Protocol v2 下根据任务剩余时间或剩余充能调整策略
        if mission_ctx is not None:
            rem_time = mission_ctx.get("time_remaining_sec")
            if rem_time is not None and rem_time < 15.0:
                for fast_prog in ("Groundwork", "CarefulSynthesis", "BasicSynthesis"):
                    if fast_prog in legal_actions:
                        return fast_prog

        # 占位逻辑：替换为你的实际求解器推理/搜索调用
        for preferred in (
            "MuscleMemory",
            "Veneration",
            "Groundwork",
            "CarefulSynthesis",
            "BasicSynthesis",
        ):
            if preferred in legal_actions:
                return preferred
        return legal_actions[0]

    def handle(self, msg: dict) -> dict | None:
        op = msg.get("op")
        req_id = msg.get("req_id")

        if op == "hello":
            self.threads = max(1, int(msg.get("threads") or 1))
            self.default_budget_ms = int(msg.get("budget_ms") or 50)
            resp = {
                "ok": True,
                "solver_id": "my-solver",
                "solver_name": "My Solver (Minimal)",
                "mode": "step",
                "device": "cpu",
                "supported_actions": [
                    "MuscleMemory", "Veneration", "Groundwork",
                    "CarefulSynthesis", "BasicSynthesis",
                ],
                "version": "0.1.0",
                "error": None,
            }
            if self.native_mission:
                resp["capabilities"] = {
                    "mission_context": True,
                    "time_budget_aware": True,
                }
            return resp

        if op == "mission_start":
            spec = msg["mission_spec"]
            for entry in spec.get("recipes", []):
                ok, reason = self.is_supported_case(entry["case"])
                if not ok:
                    return {"req_id": req_id, "ok": True, "supported": False, "reason": reason, "error": None}
            self.mission_spec = spec
            return {"req_id": req_id, "ok": True, "supported": True, "reason": None, "error": None}

        if op == "mission_end":
            self.mission_spec = None
            return {"req_id": req_id, "ok": True, "error": None}

        if op == "episode_start":
            t0 = time.perf_counter()
            case = msg["case"]
            ok, reason = self.is_supported_case(case)
            if not ok:
                return {"req_id": req_id, "ok": True, "supported": False, "reason": reason, "error": None}
            self.episodes[msg["episode_id"]] = case
            return {
                "req_id": req_id,
                "ok": True,
                "supported": True,
                "prepare_wall_ms": (time.perf_counter() - t0) * 1000.0,
                "notes": None,
                "error": None,
            }

        if op == "step":
            t0 = time.perf_counter()
            ep_id = msg["episode_id"]
            case = self.episodes.get(ep_id)
            if case is None:
                return {"req_id": req_id, "ok": False, "action": None, "error": f"unknown episode_id: {ep_id}"}
            budget_ms = int(msg.get("budget_ms") or self.default_budget_ms)
            action = self.choose_action(
                case,
                msg["state"],
                msg["legal_actions"],
                budget_ms,
                msg.get("mission_context"),
            )
            wall_us = int((time.perf_counter() - t0) * 1_000_000)
            return {
                "req_id": req_id,
                "ok": True,
                "action": action,
                "solve_wall_us": wall_us,
                "iterations": None,
                "notes": None,
                "error": None,
            }

        if op == "episode_end":
            self.episodes.pop(msg.get("episode_id"), None)
            return {"req_id": req_id, "ok": True, "error": None}

        if op == "shutdown":
            return {"ok": True}

        return {"req_id": req_id, "ok": False, "error": f"unknown op: {op}"}


def main() -> None:
    native_mission = "--native-mission" in sys.argv[1:]
    solver = MinimalSolver(native_mission=native_mission)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": f"invalid json: {exc}"}) + "\n")
            sys.stdout.flush()
            continue

        resp = solver.handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        if msg.get("op") == "shutdown":
            break


if __name__ == "__main__":
    main()
```

---

## 5. 规范枚举速查（动作名与球色名）

详细语义与转移规则见 [protocol/SPEC.md](../protocol/SPEC.md) 第 1 节，以下是协议接受的全部规范名称（区分大小写）：

- **11 种状态球**：`Normal`, `Good`, `Excellent`, `Poor`, `Centered`, `Sturdy`, `Pliant`, `Malleable`, `Primed`, `GoodOmen`, `Robust`
- **35 核心动作**：`MuscleMemory`, `Reflect`, `BasicSynthesis`, `CarefulSynthesis`, `Groundwork`, `RapidSynthesis`, `IntensiveSynthesis`, `PrudentSynthesis`, `BasicTouch`, `StandardTouch`, `AdvancedTouch`, `PrudentTouch`, `PreparatoryTouch`, `HastyTouch`, `DaringTouch`, `PreciseTouch`, `RefinedTouch`, `ByregotsBlessing`, `TrainedFinesse`, `DelicateSynthesis`, `Veneration`, `Innovation`, `GreatStrides`, `Manipulation`, `WasteNot`, `WasteNot2`, `MasterMend`, `ImmaculateMend`, `Observe`, `TricksOfTheTrade`, `HeartAndSoul`, `CarefulObservation`, `TrainedPerfection`, `QuickInnovation`, `StellarSteadyHand`
- **3 扩展动作**：`FinalAppraisal`, `TrainedEye`, `MaterialMiracle`

> 注意：`state.material_miracle_left` 的单位是**秒**（`0..=45`，并非剩余步数）；激活 `MaterialMiracle` 时置 `45`，此后每步按动作动画时长扣减 `2` 秒或 `3` 秒。

---

## 6. 适配器实现注意事项

1. **严格回显 `req_id`**：凡请求中包含 `req_id`（`solve_macro`、`episode_start`、`step`、`episode_end`、`mission_start`、`mission_end`），响应必须原样回显整数 `req_id`；缺失或不匹配会被 `bench-runner` 判定为协议错误并杀死重建进程。
2. **区分“不支持”与“运行失败/超时”**：
   - 版本或机制明确不支持（例如仅支持 Lv100、不支持高难球色或不支持某限定技能）：在 `solve_macro` / `episode_start` / `mission_start` 返回 `{"req_id": ..., "ok": true, "supported": false, "reason": "<具体原因>"}`，评测器将其记为 `unsupported`，不计入支持子集均分。
   - 搜索预算用尽未产出动作/宏：不要返回 `ok: false` 或静默丢弃 `action`，而是返回 `ok: true, action: null`（或空 `actions: []`）并附加 `timed_out: true`（或 `truncated: true` / `reason: "timeout"`），评测器会记为 `timeout_count` 而不误记为非法动作或 `broken`。
   - 严禁修改上游求解器算法逻辑；适配器仅做输入输出格式与动作名映射。
3. **遵守线程与运行时环境变量**：
   - `bench-runner` 启动子进程时会自动注入 `RAYON_NUM_THREADS=<threads>`、`OMP_NUM_THREADS=1`、`DOTNET_gcServer=0`，并在 `hello.threads` 中下发线程上限。
   - 若使用 ONNX Runtime、PyTorch、OpenBLAS、C# `Parallel` 或自建线程池，请显式读取 `hello.threads`，不要私自开满宿主机全部核心，否则会在并发核绑定模式下触发线程争抢。
4. **遵守 `budget_ms` 与思考窗口**：
   - `bench-runner` 的单步硬超时为 `budget_ms + step_timeout_grace_ms`（默认宽限 `1000ms`），单宏硬超时为 `macro_budget_ms + macro_timeout_grace_ms`（默认宽限 `5000ms`）。建议在内部提前留出收尾余量。
   - 在宇宙限时任务中，单步墙钟超过上一步动作动画时长（`2.2s` / `3.2s`）或次炉 `episode_start` 准备超过 `5.0s` 的部分会累加到影子时钟 `gcd_overrun_seconds`。
5. **多炉缓存与内存控制**：
   - 在 `episode_end` 与 `mission_end` 时清理单局搜索树与临时状态，避免跨局内存持续增长导致外部 `/proc` 采样的峰值 RSS 失真。
   - 对于会在常驻进程中累积大型哈希表/状态表的求解器，在批量编排中启用 `--isolate-per-recipe`（每道配方/每个 case 独立启停进程）并在适配器提供 `--memory-limit-mib` 上限开关。

---

## 7. 接入验证与注册到评测套件

### 7.1 三步冒烟验证

确保已构建 `runner/target/release/bench-runner`，依次跑通单炉、宇宙第 1 回与宇宙第 2 回冒烟：

```bash
# 1) 常规单炉冒烟（仅跑 2 道代表配方，各 2 局）
./runner/target/release/bench-runner \
  --mode single \
  --dataset dataset/recipes_2x_to_7x.json \
  --profile era_bis \
  --only-recipes arr_2_0_patricians_coatee,dt_7_55_aqueduct_5star \
  --episodes-normal 2 --episodes-expert 2 \
  --solver-cmd "python3 adapters/my-solver/adapter.py" \
  --solver-id my-solver --solver-label "My Solver" \
  --out /tmp/smoke_single.json

# 2) 宇宙第 1 回冒烟（仅跑 U1067 串行链 2 局扫测 + 离线 DP）
./runner/target/release/bench-runner \
  --mode cosmic-sweep \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --profile pen_no_ns_150 \
  --only-missions U1067 --episodes 2 \
  --solver-cmd "python3 adapters/my-solver/adapter.py" \
  --solver-id my-solver --solver-label "My Solver" \
  --out /tmp/smoke_cosmic.sweep.json

./runner/target/release/bench-runner \
  --mode cosmic-dp \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --sweep-input /tmp/smoke_cosmic.sweep.json \
  --only-missions U1067 \
  --out /tmp/smoke_cosmic.dp.json

# 3) 宇宙第 2 回冒烟（仅限声明 capabilities.mission_context=true 的原生求解器）
./runner/target/release/bench-runner \
  --mode mission \
  --mission-dataset dataset/cosmic_missions_7x.json \
  --profile pen_no_ns_150 --timing-model standard_live \
  --mission-policy native --only-missions U1067 --episodes-mission 2 \
  --solver-cmd "python3 adapters/my-solver/adapter.py --native-mission" \
  --solver-id my-solver-native-v2 --solver-label "My Solver (Native v2)" \
  --out /tmp/smoke_pass2.json
```

检查输出 JSON 中 `illegal_count == 0`、`timeout_count == 0`，且 `per_recipe` / `cases` / `per_mission` 中的支持状态与预期一致。

### 7.2 注册到仓库清单与批量套件

冒烟通过后，按需把新求解器登记到以下文件：

1. **`solvers/manifest.json`**：登记上游仓库 URL、锁定 `commit` SHA、许可证与权重 SHA-256（供 `scripts/setup_solvers.sh` 拉取与核验）。
2. **`adapters/<solver-id>/`**：放置适配器代码与独立 `test_adapter.sh`，并在 `scripts/build_adapters.sh` 中增加构建目标。
3. **`scripts/run_benchmark_suite.py`**：在 `build_solver_catalog()` 中新增 `SolverSpec`（设置合理的 `wave`、`threads`、`budget_ms` / `macro_budget_ms`、`isolate_per_recipe`）。
4. **`scripts/run_cosmic_mission_suite.py`**：在 `build_cosmic_solver_catalog()` 中新增 `SolverSpec`（`scripts/run_cosmic_sweep_suite.py` 与 `scripts/calibrate_core_pinning.py` 复用同一份目录）。
5. **`scripts/run_cosmic_pass2_native.py`**（仅原生 Protocol v2 求解器）：在 `build_native_v2_catalog()` 中新增 `NativeSolverSpec`。
6. **`viz/generate_all.py` 与 `viz/generate_cosmic_report.py`**：按需在 `SOLVER_STYLE` 中补充显示名、配色与排序权重。
