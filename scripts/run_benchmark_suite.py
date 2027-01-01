#!/usr/bin/env python3
"""
Orchestrate the FFXIV 2.x -> 7.55 crafting solver benchmark suites.

Supports three reproducible suites:
  - main        : All 21 solvers x 45 distinct non-cosmic recipes, unified 30 normal / 200 expert
                  episodes, max_steps=250, orb_model=dataset, v2 env-salt -> results/final/
  - community   : 10 core solvers x 45 recipes, 30 normal / 200 expert, max_steps=250,
                  orb_model=community (classic community weights with 11-state observable Robust) -> results/sensitivity_community/
  - waterway200 : Top 7 solvers x dt_7_55_aqueduct_5star (200 expert episodes, max_steps=250),
                  both dataset (cn_live_755) and community (r/ffxiv row 16) rounds -> results/waterway_200ep/

Adapts CPU/RAM wave concurrency and shard counts automatically to the host (configurable via
--max-cores, --max-ram-gib, --raphael-memory-limit-mib) so latency and Peak RSS measurements
remain uncontended without OOM, runs preflight executable checks, and merges shards preserving
all per-recipe and summary fields (including effective_status, broken_reason, max_steps_hits,
episode_target_success, runner_mean_step_ms, CPU/RSS/latency).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
RUNNER = BASE / "runner/target/release/bench-runner"
DATASET = BASE / "dataset/recipes_2x_to_7x.json"

DEFAULT_MAX_STEPS = 250
DEFAULT_ENV_SALT = 0x4943455849565632  # 5279139433698186802, ASCII "ICEXIVV2" (matches runner DEFAULT_ENV_SALT)
WATERWAY_RECIPE_ID = "dt_7_55_aqueduct_5star"

with open(DATASET, "r", encoding="utf-8") as _f:
    DS: dict[str, Any] = json.load(_f)

ALL_RECIPES: list[dict[str, Any]] = DS["recipes"]
ALL_IDS: list[str] = [r["id"] for r in ALL_RECIPES]
RECIPE_INDEX: dict[str, int] = {rid: idx for idx, rid in enumerate(ALL_IDS)}
RECIPE_BY_ID: dict[str, dict[str, Any]] = {r["id"]: r for r in ALL_RECIPES}


def recipe_changes_under_community_orb(r: dict[str, Any]) -> bool:
    """Mirror `runner/src/sim/condition.rs::from_dataset_spec_with_override(Community)`."""
    model = r.get("condition_transition_model") or ""
    if model == "deterministic_normal":
        return False
    probs = r.get("condition_probs") or {}
    if model == "standard_markov":
        good = float(probs.get("Good") or 0.0)
        if 0.0 < good <= 0.15:
            return True
    eff_flag = int(r.get("effective_conditions_flag") or r.get("conditions_flag") or 0)
    if eff_flag == 1523:
        if (
            abs(float(probs.get("Normal") or 0.0) - 0.1835) < 0.01
            and abs(float(probs.get("Robust") or 0.0) - 0.0924) < 0.01
        ):
            return True
    return False


COMMUNITY_CHANGED_IDS: list[str] = [
    r["id"] for r in ALL_RECIPES if recipe_changes_under_community_orb(r)
]
COMMUNITY_UNCHANGED_IDS: list[str] = [
    r["id"] for r in ALL_RECIPES if not recipe_changes_under_community_orb(r)
]

COMMUNITY_SOLVERS: tuple[str, ...] = (
    "craftzero-v2-512",
    "craftzero-v2-0",
    "sirencraft-2ply",
    "icexiv-puct-20ms",
    "icexiv-sh-det-50ms",
    "icexiv-sh-det-20ms",
    "icexiv-pure-rl",
    "icexiv-heuristic-20ms",
    "artisan-expert",
    "artisan-standard",
    "raphael-optimal",
)

WATERWAY200_SOLVERS: tuple[str, ...] = (
    "craftzero-v2-512",
    "craftzero-v2-0",
    "sirencraft-2ply",
    "icexiv-puct-20ms",
    "icexiv-sh-det-50ms",
    "icexiv-sh-det-20ms",
    "icexiv-pure-rl",
    "artisan-expert",
)


sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_scheduler import (  # noqa: E402
    CACHE_FORMAT_VERSION,
    DEFAULT_CACHE_ROOT,
    DEFAULT_INTERACTIVE_RAM_GIB,
    DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB,
    DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB,
    CaseCache,
    ContentHasher,
    CorePoolAllocator,
    HostCpuTopology,
    LptScheduler,
    MacroSolveCache,
    PersistentWorkerPool,
    ScheduleProfile,
    SuiteDagPlan,
    WorkUnit,
    add_scheduler_args,
    default_safe_max_cores,
    extract_macro_crafter_stats,
    extract_macro_recipe_core_params,
    format_core_list,
    get_policy,
    pin_self_to_cores,
    resolve_effective_no_pin,
    run_with_policy,
    should_use_persistent_worker,
)


def default_max_cores() -> int:
    return default_safe_max_cores()


def detect_host_ram_gib() -> float:
    """Safe default concurrent RAM budget (avoids jittery instantaneous MemAvailable)."""
    return DEFAULT_INTERACTIVE_RAM_GIB


def qpath(rel: str) -> str:
    return shlex.quote(str(BASE / rel))


@dataclass(frozen=True)
class SolverSpec:
    solver_id: str
    solver_label: str
    solver_cmd: str
    wave: str
    budget_ms: int = 50
    macro_budget_ms: int = 15000
    threads: int = 4
    isolate_per_recipe: bool = False
    prepare_timeout_ms: int = 90000
    step_timeout_grace_ms: int = 2000
    max_sims: int | None = None
    n_shards: int = 1
    shard_workers: int = 1


def build_solver_catalog(
    *,
    max_cores: int = 24,
    max_ram_gib: float = 24.0,
    raphael_memory_limit_mib: int | None = None,
) -> dict[str, SolverSpec]:
    raphael_threads = max(1, min(4, max_cores))
    craftzero_v2_weights = qpath("solvers/craftzero/weights/craftzero-v2-1230.safetensors")
    craftimizer_macro_threads = max(1, min(4, max_cores))
    craftimizer_step_threads = max(1, min(2, max_cores))

    if raphael_memory_limit_mib is not None:
        raphael_backload_mib = max(256, raphael_memory_limit_mib)
        raphael_optimal_mib = max(256, raphael_memory_limit_mib)
    else:
        # Fixed canonical memory limits decoupled from --max-ram-gib so interactive (14 GiB)
        # and overnight (20 GiB) runs share identical L3 & macro_solve cache keys.
        raphael_backload_mib = DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB
        raphael_optimal_mib = DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB

    specs = [
        # Wave A: Fast & Low-RAM solvers (9)
        SolverSpec(
            solver_id="icexiv-pure-rl",
            solver_label="icexiv craft-rl-v1-1231 (Pure RL)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine pure-rl --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv')}"
            ),
            wave="A",
            budget_ms=10,
            threads=1,
        ),
        SolverSpec(
            solver_id="ruri-g1-onnx",
            solver_label="RURI-Craft G1 (ONNX)",
            solver_cmd=qpath("adapters/ruri-craft/ruri-g1-onnx"),
            wave="A",
            budget_ms=10,
            threads=1,
        ),
        SolverSpec(
            solver_id="sirencraft-2ply",
            solver_label="SirenCraft (2-ply Expectimax)",
            solver_cmd=f"{qpath('adapters/sirencraft/run.sh')} --depth 2",
            wave="A",
            budget_ms=50,
            threads=1,
        ),
        SolverSpec(
            solver_id="artisan-expert",
            solver_label="Artisan (ExpertSolver)",
            solver_cmd=f"{qpath('adapters/artisan/run.sh')} --solver expert",
            wave="A",
            budget_ms=200,
            threads=max(1, min(4, max_cores)),
        ),
        SolverSpec(
            solver_id="artisan-standard",
            solver_label="Artisan (StandardSolver)",
            solver_cmd=f"{qpath('adapters/artisan/run.sh')} --solver standard",
            wave="A",
            budget_ms=500,
            threads=max(1, min(4, max_cores)),
        ),
        SolverSpec(
            solver_id="ffxiv-python-craft",
            solver_label="FFxivPythonCraft (5.3-5.4 ACT)",
            solver_cmd=qpath("adapters/legacy/ffxiv-python-craft/run.sh"),
            wave="A",
            budget_ms=500,
            threads=1,
        ),
        SolverSpec(
            solver_id="fco",
            solver_label="FCO (<=5.21 Classic GA)",
            solver_cmd=qpath("adapters/legacy/fco/run.sh"),
            wave="A",
            macro_budget_ms=10000,
            threads=1,
        ),
        SolverSpec(
            solver_id="teamcraft",
            solver_label="Teamcraft (<=6.0 GA)",
            solver_cmd=qpath("adapters/legacy/teamcraft/run.sh"),
            wave="A",
            macro_budget_ms=10000,
            threads=1,
        ),
        SolverSpec(
            solver_id="advancedtouch",
            solver_label="AdvancedTouch (<=6.4 GA)",
            solver_cmd=qpath("adapters/legacy/advancedtouch/run.sh"),
            wave="A",
            macro_budget_ms=12000,
            threads=max(1, min(4, max_cores)),
        ),
        SolverSpec(
            solver_id="crafty",
            solver_label="Crafty (7.5 Det. MCTS)",
            solver_cmd=qpath("adapters/legacy/crafty/run.sh"),
            wave="A",
            macro_budget_ms=10000,
            threads=max(1, min(4, max_cores)),
            isolate_per_recipe=True,
        ),
        # Wave B1: Isolated static macro solvers
        SolverSpec(
            solver_id="raphael-backload",
            solver_label="Raphael-RS (Backload)",
            solver_cmd=(
                f"{qpath('adapters/raphael-rs/target/release/adapter-raphael')} "
                f"--backload --threads {raphael_threads} --memory-limit-mib {raphael_backload_mib}"
            ),
            wave="B1",
            macro_budget_ms=20000,
            threads=raphael_threads,
            isolate_per_recipe=True,
        ),
        SolverSpec(
            solver_id="bestcraft-dp",
            solver_label="BestCraft (Reflect DP)",
            solver_cmd=f"{qpath('adapters/bestcraft/adapter-bestcraft')} --mode reflect-dp",
            wave="B1",
            macro_budget_ms=15000,
            threads=1,
            isolate_per_recipe=True,
            n_shards=6,
            shard_workers=6,
        ),
        SolverSpec(
            solver_id="craftimizer-macro",
            solver_label="Craftimizer (StepwiseGenetic)",
            solver_cmd=(
                f"{qpath('adapters/craftimizer/run.sh')} "
                f"--mode macro --threads {craftimizer_macro_threads} --max-steps 60"
            ),
            wave="B1",
            macro_budget_ms=15000,
            threads=craftimizer_macro_threads,
            isolate_per_recipe=False,
        ),
        # Wave B2: Raphael Exact Optimal solo (zero RAM contention)
        SolverSpec(
            solver_id="raphael-optimal",
            solver_label="Raphael-RS (Exact Optimal)",
            solver_cmd=(
                f"{qpath('adapters/raphael-rs/target/release/adapter-raphael')} "
                f"--threads {raphael_threads} --memory-limit-mib {raphael_optimal_mib}"
            ),
            wave="B2",
            macro_budget_ms=20000,
            threads=raphael_threads,
            isolate_per_recipe=True,
        ),
        # Wave C1: Low-RAM sharded search pair 1
        SolverSpec(
            solver_id="icexiv-sh-det-20ms",
            solver_label="icexiv craft-rl-v1-1231 (SH-Det 20ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine sh-det --budget-ms 20 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv')}"
            ),
            wave="C1",
            budget_ms=20,
            threads=1,
            n_shards=12,
            shard_workers=12,
        ),
        SolverSpec(
            solver_id="icexiv-heuristic-20ms",
            solver_label="icexiv-craft (Heuristic MCTS 20ms)",
            solver_cmd=f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} --engine heuristic --budget-ms 20",
            wave="C1",
            budget_ms=20,
            threads=1,
            n_shards=12,
            shard_workers=12,
        ),
        # Wave C2: Low-RAM sharded search pair 2
        SolverSpec(
            solver_id="icexiv-sh-det-50ms",
            solver_label="icexiv craft-rl-v1-1231 (SH-Det 50ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine sh-det --budget-ms 50 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv')}"
            ),
            wave="C2",
            budget_ms=50,
            threads=1,
            n_shards=12,
            shard_workers=12,
        ),
        SolverSpec(
            solver_id="icexiv-puct-20ms",
            solver_label="icexiv craft-rl-v1-1231 (PUCT 20ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine puct --budget-ms 20 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv')}"
            ),
            wave="C2",
            budget_ms=20,
            threads=1,
            n_shards=12,
            shard_workers=12,
        ),
        # Wave C3: Medium-RAM (~160 MiB/shard) sharded search pair
        SolverSpec(
            solver_id="craftimizer-step-50ms",
            solver_label="Craftimizer (NextActionForked 50ms)",
            solver_cmd=(
                f"{qpath('adapters/craftimizer/run.sh')} "
                f"--mode step --budget-ms 50 --threads {craftimizer_step_threads} --max-steps 60"
            ),
            wave="C3",
            budget_ms=50,
            threads=craftimizer_step_threads,
            n_shards=8,
            shard_workers=8,
        ),
        SolverSpec(
            solver_id="ruri-cs-search",
            solver_label="RURI-Craft (C# Search 150ms)",
            solver_cmd=f"{qpath('adapters/ruri-craft/ruri-cs-search')} --budget-ms 150 --force-budget-ms",
            wave="C3",
            budget_ms=150,
            threads=1,
            n_shards=8,
            shard_workers=8,
        ),
        # Wave A: CraftZero v2 Pure Net (sims=0, Mode::Pure, 1T, ~20 MiB RSS, ~475s total -> 6 shards)
        SolverSpec(
            solver_id="craftzero-v2-0",
            solver_label="CraftZero v2 (Pure Net)",
            solver_cmd=(
                f"{qpath('adapters/craftzero/target/release/adapter-craftzero')} "
                f"--sims 0 --weights {craftzero_v2_weights}"
            ),
            wave="A",
            budget_ms=5000,
            threads=1,
            prepare_timeout_ms=30000,
            step_timeout_grace_ms=5000,
            n_shards=6,
            shard_workers=6,
        ),
        # Wave D: CraftZero v2 512 (v8-tablefree-default, 1T, ~30-150 MiB RSS)
        SolverSpec(
            solver_id="craftzero-v2-512",
            solver_label="CraftZero v2 (Table-Free Gumbel 512)",
            solver_cmd=(
                f"{qpath('adapters/craftzero/target/release/adapter-craftzero')} "
                f"--sims 512 --weights {craftzero_v2_weights}"
            ),
            wave="D",
            budget_ms=5000,
            threads=1,
            prepare_timeout_ms=60000,
            step_timeout_grace_ms=10000,
            n_shards=12,
            shard_workers=12,
        ),
    ]
    return {s.solver_id: s for s in specs}


SOLVER_CATALOG: dict[str, SolverSpec] = build_solver_catalog()


def make_shards(recipe_ids: list[str], n: int) -> list[list[str]]:
    """Split recipe_ids into n balanced shards (equal expert & late-era high-CP distribution)."""
    n = max(1, min(n, len(recipe_ids)))
    if n == 1:
        return [list(recipe_ids)]

    experts = [rid for rid in recipe_ids if RECIPE_BY_ID[rid].get("is_expert")]
    normals = [rid for rid in recipe_ids if not RECIPE_BY_ID[rid].get("is_expert")]
    # Reverse so heaviest late-7.x recipes are distributed first in snake order
    experts.reverse()
    normals.reverse()

    shards: list[list[str]] = [[] for _ in range(n)]
    for idx, rid in enumerate(experts):
        cycle, pos = divmod(idx, n)
        bucket = pos if cycle % 2 == 0 else (n - 1 - pos)
        shards[bucket].append(rid)

    expert_counts = [len(s) for s in shards]
    for rid in normals:
        bucket = min(range(n), key=lambda i: (len(shards[i]), expert_counts[i], i))
        shards[bucket].append(rid)

    return [sorted(s, key=lambda r: RECIPE_INDEX[r]) for s in shards if s]


def build_runner_cmd(
    spec: SolverSpec,
    out_path: Path,
    *,
    episodes_normal: int,
    episodes_expert: int,
    max_steps: int,
    orb_model_override: str,
    env_salt: int,
    profile: str = "era_bis",
    only_recipes: list[str] | None = None,
    episode_range: tuple[int, int] | None = None,
    pin_cores: list[int] | None = None,
    runner_pin_cores: list[int] | None = None,
    reuse_macro_from: Path | None = None,
    reused_macro_meta: Path | None = None,
) -> list[str]:
    cmd = [
        str(RUNNER),
        "--dataset", str(DATASET),
        "--profile", profile,
        "--solver-id", spec.solver_id,
        "--solver-label", spec.solver_label,
        "--solver-cmd", spec.solver_cmd,
        "--episodes-normal", str(episodes_normal),
        "--episodes-expert", str(episodes_expert),
        "--max-steps", str(max_steps),
        "--orb-model-override", orb_model_override,
        "--budget-ms", str(spec.budget_ms),
        "--macro-budget-ms", str(spec.macro_budget_ms),
        "--threads", str(spec.threads),
        "--prepare-timeout-ms", str(spec.prepare_timeout_ms),
        "--step-timeout-grace-ms", str(spec.step_timeout_grace_ms),
        "--out", str(out_path),
    ]
    if env_salt != DEFAULT_ENV_SALT:
        cmd.extend(["--env-salt", f"0x{env_salt:016x}"])
    if spec.isolate_per_recipe:
        cmd.append("--isolate-per-recipe")
    if only_recipes:
        cmd.extend(["--only-recipes", ",".join(only_recipes)])
    if episode_range is not None:
        cmd.extend(["--episode-range", f"{episode_range[0]}..{episode_range[1]}"])
    if spec.max_sims is not None:
        cmd.extend(["--max-sims", str(spec.max_sims)])
    if pin_cores:
        cmd.extend(["--pin-cores", format_core_list(pin_cores)])
    if runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
    if reuse_macro_from is not None:
        cmd.extend(["--reuse-macro-from", str(reuse_macro_from)])
    if reused_macro_meta is not None:
        cmd.extend(["--reused-macro-meta", str(reused_macro_meta)])
    return cmd


def run_runner(cmd: list[str], job_key: str, log_path: Path) -> tuple[str, int, float]:
    t0 = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as lf:
        lf.write(f"# CMD: {shlex.join(cmd)}\n")
        lf.flush()
        proc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT)
    dt = time.monotonic() - t0
    return job_key, proc.returncode, dt


def _row_effective_status(r: dict[str, Any]) -> str:
    es = r.get("effective_status")
    if isinstance(es, str) and es:
        return es
    if not r.get("supported"):
        return "unsupported"
    if r.get("broken_reason"):
        return "broken"
    return "supported"


def _row_is_broken(r: dict[str, Any]) -> bool:
    es = _row_effective_status(r).lower()
    return es == "broken" or bool(r.get("broken_reason"))


def _row_is_effective_supported(r: dict[str, Any]) -> bool:
    return bool(r.get("supported")) and not _row_is_broken(r)


def recompute_group_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Recompute GroupSummary matching runner/src/evaluator.rs (preserving optional extended fields)."""
    has_runner_step_ms = any("runner_mean_step_ms" in r for r in rows)

    recipe_count = len(rows)
    if recipe_count == 0:
        empty: dict[str, Any] = {
            "recipe_count": 0,
            "supported_count": 0,
            "unsupported_count": 0,
            "recipes_effective_supported": 0,
            "recipes_broken": 0,
            "support_rate": 0.0,
            "mean_completion_rate": 0.0,
            "mean_in_game_success_rate": 0.0,
            "mean_target_success_rate": 0.0,
            "mean_any_tier_rate": 0.0,
            "mean_quality_ratio": 0.0,
            "mean_hq_prob": 0.0,
            "mean_hq_prob_can_hq": 0.0,
            "mean_utility": 0.0,
            "mean_steps": 0.0,
            "mean_prepare_ms": 0.0,
            "mean_episode_wall_ms": 0.0,
            "mean_step_ms": 0.0,
            "max_peak_rss_mib": 0.0,
            "mean_peak_rss_mib": 0.0,
            "total_cpu_core_ms": 0.0,
            "mean_cpu_pct": 0.0,
            "max_threads": 0,
            "total_illegal_count": 0,
            "total_timeout_count": 0,
            "total_max_steps_hits": 0,
        }
        if has_runner_step_ms:
            empty["runner_mean_step_ms"] = 0.0
        return empty

    sup = [r for r in rows if r.get("supported")]
    eff_sup = [r for r in rows if _row_is_effective_supported(r)]
    broken = [r for r in rows if _row_is_broken(r)]

    supported_count = len(sup)
    unsupported_count = recipe_count - supported_count
    recipes_effective_supported = len(eff_sup)
    recipes_broken = len(broken)

    max_peak_rss_mib = max((float(r.get("peak_rss_mib") or 0.0) for r in rows), default=0.0)
    total_cpu_core_ms = sum(float(r.get("cpu_core_ms_per_recipe") or 0.0) for r in rows)
    max_threads = max((int(r.get("max_threads") or 0) for r in rows), default=0)
    total_illegal_count = sum(int(r.get("illegal_count") or 0) for r in rows)
    total_timeout_count = sum(int(r.get("timeout_count") or 0) for r in rows)
    total_max_steps_hits = sum(int(r.get("max_steps_hits") or 0) for r in rows)

    def avg_over(subset: list[dict[str, Any]], key: str) -> float:
        if not subset:
            return 0.0
        vals = [float(r[key]) for r in subset if r.get(key) is not None]
        return sum(vals) / len(subset) if vals else 0.0

    can_hq_sup = [r for r in sup if r.get("can_hq")]
    mean_hq_prob_can_hq = (
        sum(float(r.get("mean_hq_prob") or 0.0) for r in can_hq_sup) / len(can_hq_sup)
        if can_hq_sup
        else 0.0
    )

    out: dict[str, Any] = {
        "recipe_count": recipe_count,
        "supported_count": supported_count,
        "unsupported_count": unsupported_count,
        "recipes_effective_supported": recipes_effective_supported,
        "recipes_broken": recipes_broken,
        "support_rate": supported_count / recipe_count,
        "mean_completion_rate": avg_over(sup, "completion_rate"),
        "mean_in_game_success_rate": avg_over(sup, "in_game_success_rate"),
        "mean_target_success_rate": avg_over(sup, "target_success_rate"),
        "mean_any_tier_rate": avg_over(sup, "any_tier_rate"),
        "mean_quality_ratio": avg_over(sup, "mean_quality_ratio"),
        "mean_hq_prob": avg_over(sup, "mean_hq_prob"),
        "mean_hq_prob_can_hq": mean_hq_prob_can_hq,
        "mean_utility": avg_over(sup, "mean_utility"),
        "mean_steps": avg_over(sup, "mean_steps"),
        "mean_prepare_ms": avg_over(sup, "prepare_ms"),
        "mean_episode_wall_ms": avg_over(sup, "episode_wall_ms_mean"),
        "mean_step_ms": avg_over(sup, "step_ms_mean"),
        "max_peak_rss_mib": max_peak_rss_mib,
        "mean_peak_rss_mib": avg_over(sup, "peak_rss_mib"),
        "total_cpu_core_ms": total_cpu_core_ms,
        "mean_cpu_pct": avg_over(sup, "cpu_pct"),
        "max_threads": max_threads,
        "total_illegal_count": total_illegal_count,
        "total_timeout_count": total_timeout_count,
        "total_max_steps_hits": total_max_steps_hits,
    }
    if has_runner_step_ms:
        out["runner_mean_step_ms"] = avg_over(sup, "runner_mean_step_ms")
    return out


_CHUNK_AUX_KEYS = (
    "chunk_episode_range",
    "raw_step_ms",
    "raw_runner_step_ms",
    "raw_iterations_sum",
    "raw_iterations_steps",
    "raw_prepare_ms_sum",
    "raw_prepare_samples",
    "raw_progress_sum",
)


def strip_chunk_aux_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _CHUNK_AUX_KEYS}


def _rust_percentile(sorted_vals: list[float], p: float) -> float:
    """Match `runner/src/evaluator.rs::percentile` (`((len - 1) * p).round()`)."""
    if not sorted_vals:
        return 0.0
    p_clamped = max(0.0, min(1.0, p))
    # Rust f64::round rounds half away from zero
    raw = (len(sorted_vals) - 1) * p_clamped
    idx = int(raw + 0.5)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


def merge_recipe_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Losslessly merge episode-range chunks of one recipe into a canonical RecipeResult row."""
    if len(chunks) == 1:
        return strip_chunk_aux_fields(chunks[0])

    ordered = sorted(
        chunks,
        key=lambda c: (c.get("chunk_episode_range") or [0, 0])[0],
    )
    first = ordered[0]
    if any(not c.get("supported") for c in ordered):
        unsup = next(c for c in ordered if not c.get("supported"))
        return strip_chunk_aux_fields(unsup)

    total_ep = sum(int(c.get("episodes_run") or 0) for c in ordered)
    nf = float(max(1, total_ep))

    def wavg(key: str) -> float:
        return sum(float(c.get(key) or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf

    ep_target: list[int] = []
    for c in ordered:
        ep_target.extend(int(x) for x in (c.get("episode_target_success") or []))

    all_step_ms: list[float] = []
    all_runner_ms: list[float] = []
    for c in ordered:
        all_step_ms.extend(float(x) for x in (c.get("raw_step_ms") or []))
        all_runner_ms.extend(float(x) for x in (c.get("raw_runner_step_ms") or []))

    if all_step_ms:
        all_step_ms.sort()
        step_ms_mean = sum(all_step_ms) / len(all_step_ms)
        step_ms_p50 = _rust_percentile(all_step_ms, 0.50)
        step_ms_p95 = _rust_percentile(all_step_ms, 0.95)
    else:
        step_ms_mean = wavg("step_ms_mean")
        step_ms_p50 = wavg("step_ms_p50")
        step_ms_p95 = wavg("step_ms_p95")

    if all_runner_ms:
        all_runner_ms.sort()
        runner_mean_step_ms = sum(all_runner_ms) / len(all_runner_ms)
        runner_step_ms_p50 = _rust_percentile(all_runner_ms, 0.50)
        runner_step_ms_p95 = _rust_percentile(all_runner_ms, 0.95)
    else:
        runner_mean_step_ms = wavg("runner_mean_step_ms")
        runner_step_ms_p50 = wavg("runner_step_ms_p50")
        runner_step_ms_p95 = wavg("runner_step_ms_p95")

    iter_sum = sum(int(c.get("raw_iterations_sum") or 0) for c in ordered if c.get("raw_iterations_sum") is not None)
    iter_steps = sum(int(c.get("raw_iterations_steps") or 0) for c in ordered if c.get("raw_iterations_steps") is not None)
    if iter_steps > 0:
        iterations: int | None = iter_sum // iter_steps
    elif any(c.get("iterations") is not None for c in ordered):
        vals = [int(c["iterations"]) for c in ordered if c.get("iterations") is not None]
        iterations = sum(vals) // len(vals)
    else:
        iterations = None

    prep_samples = sum(int(c.get("raw_prepare_samples") or 0) for c in ordered)
    if prep_samples > 0:
        prepare_ms = sum(float(c.get("raw_prepare_ms_sum") or 0.0) for c in ordered) / prep_samples
    else:
        prepare_ms = wavg("prepare_ms")

    total_cpu_ms = sum(float(c.get("cpu_core_ms_per_recipe") or 0.0) for c in ordered)
    total_wall_est = sum(float(c.get("episode_wall_ms_mean") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered)
    cpu_pct = (total_cpu_ms / total_wall_est * 100.0) if total_wall_est > 0.001 else wavg("cpu_pct")

    merged = strip_chunk_aux_fields(first)
    merged["episodes_run"] = total_ep
    merged["episode_target_success"] = ep_target
    merged["completion_rate"] = wavg("completion_rate")
    merged["in_game_success_rate"] = wavg("in_game_success_rate")
    merged["target_success_rate"] = wavg("target_success_rate")
    merged["top_tier_rate"] = merged["target_success_rate"]
    merged["any_tier_rate"] = wavg("any_tier_rate")
    merged["mean_tier_reached"] = wavg("mean_tier_reached")
    merged["mean_quality_ratio"] = wavg("mean_quality_ratio")
    merged["mean_hq_prob"] = wavg("mean_hq_prob")
    merged["mean_utility"] = wavg("mean_utility")
    merged["mean_steps"] = wavg("mean_steps")
    merged["max_steps_hits"] = sum(int(c.get("max_steps_hits") or 0) for c in ordered)
    merged["prepare_ms"] = prepare_ms
    merged["iterations"] = iterations
    merged["episode_wall_ms_mean"] = wavg("episode_wall_ms_mean")
    merged["step_ms_mean"] = step_ms_mean
    merged["step_ms_p50"] = step_ms_p50
    merged["step_ms_p95"] = step_ms_p95
    merged["runner_mean_step_ms"] = runner_mean_step_ms
    merged["runner_step_ms_p50"] = runner_step_ms_p50
    merged["runner_step_ms_p95"] = runner_step_ms_p95
    merged["peak_rss_mib"] = max((float(c.get("peak_rss_mib") or 0.0) for c in ordered), default=0.0)
    merged["cpu_core_ms_per_recipe"] = total_cpu_ms
    merged["cpu_pct"] = cpu_pct
    merged["max_threads"] = max((int(c.get("max_threads") or 0) for c in ordered), default=0)
    merged["illegal_count"] = sum(int(c.get("illegal_count") or 0) for c in ordered)
    merged["timeout_count"] = sum(int(c.get("timeout_count") or 0) for c in ordered)
    merged["macro_skipped_actions_mean"] = wavg("macro_skipped_actions_mean")

    # Re-evaluate effective_status / broken_reason across the full merged episodes
    mean_progress = sum(float(c.get("raw_progress_sum") or 0.0) for c in ordered) / nf
    if (
        total_ep > 0
        and merged["completion_rate"] == 0.0
        and merged["illegal_count"] >= total_ep
        and mean_progress == 0.0
    ):
        merged["effective_status"] = "broken"
        merged["broken_reason"] = "illegal_actions_zero_progress"
    elif any(c.get("effective_status") == "broken" for c in ordered) and merged["completion_rate"] == 0.0:
        brk = next(c for c in ordered if c.get("effective_status") == "broken")
        merged["effective_status"] = "broken"
        merged["broken_reason"] = brk.get("broken_reason")
    else:
        merged["effective_status"] = "supported"
        merged["broken_reason"] = None
    return merged


def resolve_effective_single_condition(
    recipe: dict[str, Any],
    profile: str,
    orb_model_override: str,
) -> tuple[str, dict[str, float]]:
    """Compute effective (condition_model, condition_probs) matching `runner/src/sim/condition.rs`.

    Embedding the *effective* condition distribution (rather than the `dataset`/`community` label)
    into the L3 cache key allows the 30 unchanged recipes in `community` and both scenarios of
    `waterway200` to hit `main` L3 cache automatically with zero special-case logic.
    """
    model = str(recipe.get("condition_transition_model") or "iid")
    raw_probs = {k: float(v) for k, v in (recipe.get("condition_probs") or {}).items()}
    profiles_table = DS.get("player_stat_profiles") or {}
    sp_map = recipe.get("stat_profiles") or {}
    pkey = sp_map.get(profile, profile)
    prof_obj = profiles_table.get(pkey) or {}
    crafter_level = int(prof_obj.get("level") or 100)
    rlvl = int(recipe.get("rlvl") or recipe.get("recipe_level") or 0)
    eff_flag = int(recipe.get("effective_conditions_flag") or recipe.get("conditions_flag") or 0)

    if orb_model_override == "community" and model != "deterministic_normal":
        if model == "standard_markov":
            raw_good = raw_probs.get("Good", 0.0)
            if 0.0 < raw_good <= 0.15:
                if crafter_level >= 63:
                    return ("standard_markov", {"Normal": 0.71, "Good": 0.25, "Excellent": 0.04})
                return ("standard_markov", {"Normal": 0.76, "Good": 0.20, "Excellent": 0.04})
        if (
            eff_flag == 1523
            and abs(raw_probs.get("Normal", 0.0) - 0.1835) < 0.01
            and abs(raw_probs.get("Robust", 0.0) - 0.0924) < 0.01
        ):
            return (
                "iid",
                {
                    "Normal": 0.20,
                    "Good": 0.12,
                    "Centered": 0.15,
                    "Sturdy": 0.08,
                    "Pliant": 0.15,
                    "Malleable": 0.10,
                    "Primed": 0.10,
                    "Robust": 0.10,
                },
            )

    if model == "standard_markov" and crafter_level >= 63 and rlvl < 560:
        cur_good = raw_probs.get("Good", 0.0)
        if 0.15 < cur_good < 0.24:
            exc = raw_probs.get("Excellent", 0.04)
            raw_probs = {
                "Normal": round(max(0.0, 1.0 - 0.25 - exc), 6),
                "Good": 0.25,
                "Excellent": exc,
            }
    return (model, raw_probs)


def compute_single_chunk_cache_hash(
    *,
    runner_sha: str,
    spec: SolverSpec,
    norm_args: list[str],
    adapter_sha: str,
    weights_sha: str | None,
    recipe: dict[str, Any],
    profile: str,
    orb_model_override: str,
    ep_range: tuple[int, int],
    max_steps: int,
    env_salt: int,
) -> str:
    eff_model, eff_probs = resolve_effective_single_condition(recipe, profile, orb_model_override)
    profiles_table = DS.get("player_stat_profiles") or {}
    sp_map = recipe.get("stat_profiles") or {}
    pkey = sp_map.get(profile, profile)
    prof_obj = profiles_table.get(pkey) or {}
    key_dict = {
        "cache_format": CACHE_FORMAT_VERSION,
        "suite_kind": "single_chunk",
        "runner_bin_sha256": runner_sha,
        "solver_id": spec.solver_id,
        "solver_cmd_args": norm_args,
        "adapter_tree_sha256": adapter_sha,
        "model_weights_sha256": weights_sha,
        "threads": spec.threads,
        "budget_ms": spec.budget_ms,
        "macro_budget_ms": spec.macro_budget_ms,
        "max_sims": spec.max_sims,
        "isolate_per_recipe": spec.isolate_per_recipe,
        "episode_range": [ep_range[0], ep_range[1]],
        "max_steps": max_steps,
        "env_salt": hex(env_salt),
        "dataset_seed_protocol": DS.get("seed_protocol", {}),
        "effective_case_payload": {
            "id": recipe["id"],
            "recipe_id": recipe.get("recipe_id"),
            "max_progress": recipe.get("max_progress"),
            "max_quality": recipe.get("max_quality"),
            "durability": recipe.get("durability"),
            "is_expert": recipe.get("is_expert", False),
            "conditions_flag": recipe.get("effective_conditions_flag", recipe.get("conditions_flag")),
            "effective_condition_model": eff_model,
            "effective_condition_probs": eff_probs,
            "crafter_profile_key": pkey,
            "crafter": prof_obj,
        },
    }
    return CaseCache.compute_hash(key_dict)


def compute_single_macro_solve_hash(
    *,
    spec: SolverSpec,
    norm_args: list[str],
    adapter_sha: str,
    weights_sha: str | None,
    recipe: dict[str, Any],
    profile: str,
    max_steps: int,
    macro_reads_good_bonus: bool,
    seed: int = 42,
) -> str:
    """Content hash for persistent `macro_solve` cache in single-craft suites.

    Decoupled from `episodes`, `env_salt`, `orb_model_override`, `runner_bin_sha256`,
    and `splendorous_good_bonus` (when `macro_reads_good_bonus=False`) so `community`
    static macro solvers replay in milliseconds with zero re-solve.
    """
    profiles_table = DS.get("player_stat_profiles") or {}
    sp_map = recipe.get("stat_profiles") or {}
    pkey = sp_map.get(profile, profile)
    prof_obj = profiles_table.get(pkey) or {}
    recipe_core = extract_macro_recipe_core_params(recipe)
    crafter_stats = extract_macro_crafter_stats(
        prof_obj,
        include_good_bonus=macro_reads_good_bonus,
        specialist_required=bool(recipe.get("is_specialist_required", False)),
    )
    eff_ssh = int(recipe.get("stellar_steady_hand_charges") or 0)
    eff_mm = int(recipe.get("material_miracle_charges") or 0)
    return MacroSolveCache.compute_hash(
        solver_id=spec.solver_id,
        norm_args=norm_args,
        adapter_sha=adapter_sha,
        weights_sha=weights_sha,
        macro_budget_ms=spec.macro_budget_ms,
        threads=spec.threads,
        recipe_core_params=recipe_core,
        crafter_stats=crafter_stats,
        effective_ssh=eff_ssh,
        effective_mm=eff_mm,
        max_steps=max_steps,
        seed=seed,
    )


def make_single_reused_macro_entry(row: dict[str, Any]) -> dict[str, Any]:
    """Build a `ReusedMacroEntry` payload from a completed single-craft macro `RecipeResult`."""
    is_timeout = bool(
        row.get("supported")
        and not (row.get("macro_actions") or [])
        and int(row.get("timeout_count") or 0) > 0
    )
    return {
        "supported": bool(row.get("supported")),
        "unsupported_reason": row.get("unsupported_reason"),
        "actions": list(row.get("macro_actions") or []),
        "solve_wall_ms": row.get("solve_wall_ms"),
        "runner_solve_wall_ms": row.get("runner_solve_wall_ms"),
        "iterations": row.get("iterations"),
        "timed_out": True if is_timeout else None,
        "truncated": True if is_timeout else None,
        "reason": "timeout" if is_timeout else None,
        "peak_rss_mib": row.get("peak_rss_mib"),
    }


def probe_single_solver_hello(
    spec: SolverSpec,
    *,
    base_env: dict[str, str],
    runner_pin_cores: list[int] | None = None,
) -> dict[str, Any] | None:
    """Probe live adapter `hello` via `bench-runner --probe-hello` (zero solver_id hardcoding)."""
    cmd = [
        str(RUNNER),
        "--probe-hello",
        "--solver-cmd",
        spec.solver_cmd,
        "--threads",
        str(max(1, spec.threads)),
        "--budget-ms",
        str(spec.budget_ms),
    ]
    if runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
    try:
        proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True, timeout=60.0)
        if proc.returncode != 0:
            return None
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        return json.loads(lines[-1]) if lines else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def estimate_single_unit_ram_gib(spec: SolverSpec) -> float:
    sid = spec.solver_id
    if sid == "raphael-optimal":
        return 4.5
    if sid == "raphael-backload":
        return 3.5
    if sid == "bestcraft-dp":
        return 1.2
    if sid in ("craftimizer-step-50ms", "craftimizer-macro", "ruri-cs-search", "craftzero-v2-512"):
        return 0.35
    return 0.25


def estimate_single_chunk_wall_s(
    spec: SolverSpec,
    recipe_ids: list[str],
    ep_count: int,
    *,
    episodes_normal: int | None = None,
    episodes_expert: int | None = None,
) -> float:
    sid = spec.solver_id
    n_r = len(recipe_ids)
    if episodes_normal is not None and episodes_expert is not None:
        total_eps = sum(
            episodes_expert if RECIPE_BY_ID[r].get("is_expert") else episodes_normal
            for r in recipe_ids
        )
    else:
        total_eps = n_r * ep_count

    if sid == "craftzero-v2-0":
        # Measured 475.2s across 3,220 eps (~0.148 s/ep); previously underestimated 10.6x.
        return max(1.0, total_eps * 0.148)
    if sid in ("icexiv-pure-rl", "ruri-g1-onnx"):
        return max(0.5, total_eps * 0.005)
    if sid == "craftzero-v2-512":
        # Measured ~208s per 50ep expert chunk (~4.1s/ep expert, ~1.2s/ep normal); previously 3.8x low.
        if episodes_normal is not None and episodes_expert is not None:
            est = sum(
                (episodes_expert * 3.8) if RECIPE_BY_ID[r].get("is_expert") else (episodes_normal * 1.1)
                for r in recipe_ids
            )
            return max(2.0, est)
        return max(2.0, total_eps * 3.6)
    if sid == "bestcraft-dp":
        # Measured 486.4s across 45 recipes (~10.8s/recipe); previously underestimated 4.32x.
        return max(5.0, n_r * 10.8)
    if sid in ("raphael-optimal", "raphael-backload", "craftimizer-macro"):
        return max(5.0, n_r * 3.5)
    if sid == "ruri-cs-search":
        return max(2.0, total_eps * 3.5)
    if sid == "craftimizer-step-50ms":
        return max(2.0, total_eps * 1.8)
    if sid.startswith("icexiv-"):
        eff = spec.budget_ms * (0.55 if "puct" in sid else 0.90)
        return max(1.0, total_eps * 35.0 * eff / 1000.0)
    return max(1.0, total_eps * 0.15)


def assemble_single_report(
    meta: dict[str, Any],
    all_rows: list[dict[str, Any]],
    expected_ids: list[str],
    out_path: Path,
) -> None:
    """Write a canonical single-craft benchmark report with recomputed group summaries."""
    all_rows = sorted(all_rows, key=lambda r: RECIPE_INDEX[r["id"]])
    meta_out = dict(meta)
    meta_out["only_recipes"] = None if expected_ids == ALL_IDS else list(expected_ids)

    by_exp: dict[str, list[dict[str, Any]]] = {}
    by_cat: dict[str, list[dict[str, Any]]] = {}
    by_zone: dict[str, list[dict[str, Any]]] = {}
    for r in all_rows:
        by_exp.setdefault(r["expansion"], []).append(r)
        by_cat.setdefault(r["category"], []).append(r)
        if r.get("highlight_zone"):
            by_zone.setdefault(r["highlight_zone"], []).append(r)

    overall_stats = recompute_group_stats(all_rows)
    merged = {
        "meta": meta_out,
        "summary": {
            "recipes_effective_supported": overall_stats["recipes_effective_supported"],
            "recipes_broken": overall_stats["recipes_broken"],
            "overall": overall_stats,
            "by_expansion": {k: recompute_group_stats(v) for k, v in sorted(by_exp.items())},
            "by_category": {k: recompute_group_stats(v) for k, v in sorted(by_cat.items())},
            "by_highlight_zone": {k: recompute_group_stats(v) for k, v in sorted(by_zone.items())},
        },
        "per_recipe": all_rows,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(f".json.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, out_path)


def _load_matching_single_report(
    src_path: Path,
    *,
    episodes_normal: int,
    episodes_expert: int,
    max_steps: int,
    profile: str,
    required_ids: list[str],
) -> dict[str, Any] | None:
    if not src_path.is_file():
        return None
    try:
        data = json.loads(src_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    meta = data.get("meta") or {}
    if (
        meta.get("profile") != profile
        or int(meta.get("max_steps") or 0) != max_steps
        or int(meta.get("episodes_normal") or 0) != episodes_normal
        or int(meta.get("episodes_expert") or 0) != episodes_expert
    ):
        return None
    rows_by_id = {r["id"]: r for r in data.get("per_recipe") or []}
    for rid in required_ids:
        if rid not in rows_by_id:
            return None
        r = rows_by_id[rid]
        exp_ep = episodes_expert if RECIPE_BY_ID[rid].get("is_expert") else episodes_normal
        if r.get("supported") and int(r.get("episodes_run") or 0) != exp_ep:
            return None
    return data


def try_slice_waterway200_from_existing(
    job: PlannedJob,
    *,
    episodes_normal: int,
    episodes_expert: int,
    max_steps: int,
    profile: str,
    final_dir: Path | None = None,
    community_dir: Path | None = None,
) -> bool:
    """Slice `dt_7_55_aqueduct_5star` from results/final or results/sensitivity_community (zero rerun)."""
    src_dir = (
        (final_dir or (BASE / "results/final"))
        if job.orb_model_override == "dataset"
        else (community_dir or (BASE / "results/sensitivity_community"))
    )
    src_path = src_dir / f"{job.spec.solver_id}.json"
    src = _load_matching_single_report(
        src_path,
        episodes_normal=episodes_normal,
        episodes_expert=episodes_expert,
        max_steps=max_steps,
        profile=profile,
        required_ids=[WATERWAY_RECIPE_ID],
    )
    if src is None:
        return False
    row = next(r for r in src["per_recipe"] if r["id"] == WATERWAY_RECIPE_ID)
    meta = dict(src["meta"])
    meta["orb_model_override"] = job.orb_model_override
    meta["only_recipes"] = [WATERWAY_RECIPE_ID]
    meta["total_wall_ms"] = float(row.get("episode_wall_ms_mean") or 0.0) * float(row.get("episodes_run") or 0)
    meta["global_peak_rss_mib"] = float(row.get("peak_rss_mib") or 0.0)
    meta["total_cpu_core_ms"] = float(row.get("cpu_core_ms_per_recipe") or 0.0)
    meta["total_cpu_core_hours"] = meta["total_cpu_core_ms"] / 3_600_000.0
    assemble_single_report(meta, [dict(row)], [WATERWAY_RECIPE_ID], job.out_path)
    return True


def merge_shards(
    job_key: str,
    shard_paths: list[Path],
    out_path: Path,
    expected_ids: list[str],
    extra_rows: list[dict[str, Any]] | None = None,
) -> None:
    """Merge per-shard runner outputs while preserving every per_recipe field verbatim."""
    datas = [json.loads(p.read_text(encoding="utf-8")) for p in shard_paths]
    all_rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for d in datas:
        for row in d["per_recipe"]:
            rid = row["id"]
            if rid in seen:
                raise RuntimeError(f"{job_key}: duplicate recipe '{rid}' across shards")
            seen.add(rid)
            # Keep every field emitted by bench-runner (e.g. episode_target_success, runner_mean_step_ms)
            all_rows.append(dict(row))
    if extra_rows:
        for row in extra_rows:
            rid = row["id"]
            if rid in seen:
                raise RuntimeError(f"{job_key}: duplicate recipe '{rid}' in reused rows")
            seen.add(rid)
            all_rows.append(dict(row))

    all_rows.sort(key=lambda r: RECIPE_INDEX[r["id"]])
    if len(all_rows) != len(expected_ids) or seen != set(expected_ids):
        missing = sorted(set(expected_ids) - seen)
        extra = sorted(seen - set(expected_ids))
        raise RuntimeError(
            f"{job_key}: shard merge mismatch (got {len(all_rows)}/{len(expected_ids)}, "
            f"missing={missing}, extra={extra})"
        )

    meta = dict(datas[0]["meta"])
    meta["sharded_count"] = len(datas)
    meta["total_wall_ms"] = sum(float(d["meta"].get("total_wall_ms") or 0.0) for d in datas)
    meta["global_peak_rss_mib"] = max(
        (float(r.get("peak_rss_mib") or 0.0) for r in all_rows),
        default=0.0,
    )
    meta["total_cpu_core_ms"] = sum(float(r.get("cpu_core_ms_per_recipe") or 0.0) for r in all_rows)
    meta["total_cpu_core_hours"] = meta["total_cpu_core_ms"] / 3_600_000.0
    assemble_single_report(meta, all_rows, expected_ids, out_path)


def format_done_line(job_key: str, dt: float, out_path: Path) -> str:
    d = json.loads(out_path.read_text(encoding="utf-8"))
    ov = recompute_group_stats(d["per_recipe"])
    broken_str = f" broken={ov['recipes_broken']}" if ov["recipes_broken"] else ""
    ms_hits_str = f" max_steps_hits={ov['total_max_steps_hits']}" if ov["total_max_steps_hits"] else ""
    return (
        f"[DONE] {job_key} in {dt:.1f}s | sup={ov['supported_count']}/{ov['recipe_count']} "
        f"(eff={ov['recipes_effective_supported']}{broken_str}) | comp={ov['mean_completion_rate'] * 100:.1f}% "
        f"| tgt={ov['mean_target_success_rate'] * 100:.1f}% "
        f"| rss_max={ov['max_peak_rss_mib']:.1f}MiB{ms_hits_str}"
    )


@dataclass(frozen=True)
class PlannedJob:
    job_key: str
    spec: SolverSpec
    out_path: Path
    orb_model_override: str
    recipe_ids: list[str]
    n_shards: int
    shard_workers: int


def preflight_check_executables(waves: list[tuple[str, int, list[PlannedJob]]]) -> None:
    """Verify bench-runner and every selected solver entrypoint exist and are executable."""
    missing: list[str] = []
    if not (RUNNER.is_file() and os.access(RUNNER, os.X_OK)):
        missing.append(f"bench-runner: {RUNNER}")

    checked_bins: set[str] = set()
    for _, _, jobs in waves:
        for job in jobs:
            argv = shlex.split(job.spec.solver_cmd)
            if not argv:
                missing.append(f"{job.spec.solver_id}: empty solver_cmd")
                continue
            exe = argv[0]
            if exe in checked_bins:
                continue
            checked_bins.add(exe)
            p = Path(exe)
            if not (p.is_file() and os.access(p, os.X_OK)):
                missing.append(f"{job.spec.solver_id}: {exe}")

    if missing:
        lines = "\n  - ".join(missing)
        raise SystemExit(
            f"ERROR: missing or non-executable benchmark binaries:\n  - {lines}\n"
            f"Run `./scripts/setup_solvers.sh` and `./scripts/build_adapters.sh` first."
        )


def execute_single_job(
    job: PlannedJob,
    *,
    suite: str = "main",
    shard_dir: Path,
    log_dir: Path,
    episodes_normal: int,
    episodes_expert: int,
    max_steps: int,
    env_salt: int,
    profile: str,
    force: bool,
    dry_run: bool,
    full_community: bool = False,
    force_rerun_waterway200: bool = False,
    core_pool: CorePoolAllocator | None = None,
) -> None:
    if job.out_path.exists() and not force:
        print(f"[SKIP] {job.job_key} -> {job.out_path} (already exists; pass --force to rerun)", flush=True)
        return

    # Waterway200 zero-rerun view export from results/final & results/sensitivity_community
    if suite == "waterway200" and not force_rerun_waterway200:
        if dry_run:
            src_dir = (BASE / "results/final") if job.orb_model_override == "dataset" else (BASE / "results/sensitivity_community")
            src_ok = _load_matching_single_report(
                src_dir / f"{job.spec.solver_id}.json",
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                profile=profile,
                required_ids=[WATERWAY_RECIPE_ID],
            ) is not None
            if src_ok:
                print(f"  [DRY-RUN SLICE] {job.job_key} <- {src_dir / (job.spec.solver_id + '.json')} -> {job.out_path}", flush=True)
                return
        else:
            t0 = time.monotonic()
            if try_slice_waterway200_from_existing(
                job,
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                profile=profile,
            ):
                print(f"[SLICE] {format_done_line(job.job_key, time.monotonic() - t0, job.out_path)}", flush=True)
                return

    # Community zero-bias dedup: run only the 15 orb-changed recipes and merge 30 unchanged from results/final
    active_recipe_ids = list(job.recipe_ids)
    reused_unchanged_rows: list[dict[str, Any]] | None = None
    if (
        suite == "community"
        and not full_community
        and job.orb_model_override == "community"
        and job.recipe_ids == ALL_IDS
        and env_salt == DEFAULT_ENV_SALT
    ):
        final_src = _load_matching_single_report(
            BASE / "results/final" / f"{job.spec.solver_id}.json",
            episodes_normal=episodes_normal,
            episodes_expert=episodes_expert,
            max_steps=max_steps,
            profile=profile,
            required_ids=COMMUNITY_UNCHANGED_IDS,
        )
        if final_src is not None:
            unchanged_set = set(COMMUNITY_UNCHANGED_IDS)
            reused_unchanged_rows = [
                dict(r) for r in final_src["per_recipe"] if r["id"] in unchanged_set
            ]
            active_recipe_ids = list(COMMUNITY_CHANGED_IDS)

    n_shards = max(1, min(job.n_shards, len(active_recipe_ids)))
    is_subset = active_recipe_ids != ALL_IDS

    def _run_with_pin(
        cmd_builder,
        tag: str,
        lp: Path,
    ) -> tuple[str, int, float]:
        allocated: list[int] | None = None
        if core_pool is not None:
            while allocated is None:
                allocated = core_pool.try_allocate(job.spec.threads)
                if allocated is None:
                    time.sleep(0.05)
        try:
            return run_runner(cmd_builder(allocated), tag, lp)
        finally:
            if core_pool is not None and allocated is not None:
                core_pool.release(allocated)

    if n_shards == 1:
        target_out = (shard_dir / f"{job.job_key}_changed15.json") if reused_unchanged_rows is not None else job.out_path
        cmd = build_runner_cmd(
            job.spec,
            target_out,
            episodes_normal=episodes_normal,
            episodes_expert=episodes_expert,
            max_steps=max_steps,
            orb_model_override=job.orb_model_override,
            env_salt=env_salt,
            profile=profile,
            only_recipes=active_recipe_ids if is_subset else None,
        )
        if dry_run:
            reuse_note = f" + merge {len(reused_unchanged_rows)} from final" if reused_unchanged_rows else ""
            print(f"  [DRY-RUN] {job.job_key} (1 proc, threads={job.spec.threads}, recipes={len(active_recipe_ids)}{reuse_note})", flush=True)
            print(f"    {shlex.join(cmd)}", flush=True)
            return

        reuse_note = f", +merge {len(reused_unchanged_rows)} unchanged from final" if reused_unchanged_rows else ""
        print(f"[START] {job.job_key} (recipes={len(active_recipe_ids)}, orb={job.orb_model_override}{reuse_note})", flush=True)
        log_path = log_dir / f"{job.job_key}.log"
        ctrl_cores = core_pool.control_logical_cpus if core_pool is not None else None
        if reused_unchanged_rows is not None:
            shard_dir.mkdir(parents=True, exist_ok=True)
        _, rc, dt = _run_with_pin(
            lambda pin: build_runner_cmd(
                job.spec,
                target_out,
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                orb_model_override=job.orb_model_override,
                env_salt=env_salt,
                profile=profile,
                only_recipes=active_recipe_ids if is_subset else None,
                pin_cores=pin,
                runner_pin_cores=ctrl_cores,
            ),
            job.job_key,
            log_path,
        )
        if rc != 0:
            raise RuntimeError(f"Job '{job.job_key}' failed with rc={rc} (see {log_path})")
        if reused_unchanged_rows is not None:
            merge_shards(job.job_key, [target_out], job.out_path, job.recipe_ids, extra_rows=reused_unchanged_rows)
        print(format_done_line(job.job_key, dt, job.out_path), flush=True)
        return

    shards = make_shards(active_recipe_ids, n_shards)
    shard_paths = [shard_dir / f"{job.job_key}_s{i}.json" for i in range(len(shards))]
    shard_workers = max(1, min(job.shard_workers, len(shards)))

    if dry_run:
        sizes = [len(s) for s in shards]
        exp_sizes = [sum(1 for r in s if RECIPE_BY_ID[r].get("is_expert")) for s in shards]
        reuse_note = f" + merge {len(reused_unchanged_rows)} from final" if reused_unchanged_rows else ""
        print(
            f"  [DRY-RUN SHARDED] {job.job_key} ({len(shards)} shards, shard_workers={shard_workers}, "
            f"threads/shard={job.spec.threads}, recipes/shard={sizes}, experts/shard={exp_sizes}{reuse_note}) -> {job.out_path}",
            flush=True,
        )
        sample_cmd = build_runner_cmd(
            job.spec,
            shard_paths[0],
            episodes_normal=episodes_normal,
            episodes_expert=episodes_expert,
            max_steps=max_steps,
            orb_model_override=job.orb_model_override,
            env_salt=env_salt,
            profile=profile,
            only_recipes=shards[0],
        )
        print(f"    [shard 0/{len(shards)}] {shlex.join(sample_cmd)}", flush=True)
        return

    shard_dir.mkdir(parents=True, exist_ok=True)
    reuse_note = f", +merge {len(reused_unchanged_rows)} unchanged from final" if reused_unchanged_rows else ""
    print(
        f"[START SHARDED] {job.job_key} ({len(shards)} shards, concurrency={shard_workers}, "
        f"threads/shard={job.spec.threads}, orb={job.orb_model_override}{reuse_note})",
        flush=True,
    )
    t0 = time.monotonic()
    ctrl_cores = core_pool.control_logical_cpus if core_pool is not None else None
    with concurrent.futures.ThreadPoolExecutor(max_workers=shard_workers) as ex:
        futs: dict[concurrent.futures.Future[tuple[str, int, float]], tuple[int, Path]] = {}
        for i, ids in enumerate(shards):
            sp = shard_paths[i]
            lp = log_dir / f"{job.job_key}_s{i}.log"
            fut = ex.submit(
                _run_with_pin,
                lambda pin, sp=sp, ids=ids: build_runner_cmd(
                    job.spec,
                    sp,
                    episodes_normal=episodes_normal,
                    episodes_expert=episodes_expert,
                    max_steps=max_steps,
                    orb_model_override=job.orb_model_override,
                    env_salt=env_salt,
                    profile=profile,
                    only_recipes=ids,
                    pin_cores=pin,
                    runner_pin_cores=ctrl_cores,
                ),
                f"{job.job_key}#s{i}",
                lp,
            )
            futs[fut] = (i, lp)

        failures: list[str] = []
        for fut in concurrent.futures.as_completed(futs):
            shard_idx, lp = futs[fut]
            sid, rc, dt = fut.result()
            if rc != 0:
                failures.append(f"{sid} rc={rc} ({lp})")

    if failures:
        raise RuntimeError(f"Sharded job '{job.job_key}' failed: {'; '.join(failures)}")

    merge_shards(job.job_key, shard_paths, job.out_path, job.recipe_ids, extra_rows=reused_unchanged_rows)
    print(format_done_line(job.job_key, time.monotonic() - t0, job.out_path), flush=True)


def run_wave_jobs(
    wave_name: str,
    jobs: list[PlannedJob],
    max_concurrent_jobs: int,
    **kwargs: Any,
) -> None:
    if not jobs:
        return
    dry_run = kwargs["dry_run"]
    print(f"\n=== {wave_name} ({len(jobs)} job(s), max_concurrent_jobs={max_concurrent_jobs}) ===", flush=True)
    if dry_run or max_concurrent_jobs <= 1 or len(jobs) == 1:
        for job in jobs:
            execute_single_job(job, **kwargs)
        return

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_concurrent_jobs) as ex:
        fut_map = {ex.submit(execute_single_job, job, **kwargs): job.job_key for job in jobs}
        errors: list[str] = []
        for fut in concurrent.futures.as_completed(fut_map):
            jkey = fut_map[fut]
            try:
                fut.result()
            except Exception as exc:
                errors.append(f"{jkey}: {exc}")
        if errors:
            raise RuntimeError(f"Wave '{wave_name}' failed:\n  " + "\n  ".join(errors))


def build_suite_waves(
    suite: str,
    only_filter: set[str] | None,
    orb_filter: str | None,
    *,
    max_cores: int,
    max_ram_gib: float,
    raphael_memory_limit_mib: int | None,
    out_dir_override: Path | None = None,
) -> tuple[Path, Path, Path, list[tuple[str, int, list[PlannedJob]]]]:
    """Return (out_dir, shard_dir, log_dir, waves) where each wave is (name, concurrency, jobs)."""
    catalog = build_solver_catalog(
        max_cores=max_cores,
        max_ram_gib=max_ram_gib,
        raphael_memory_limit_mib=raphael_memory_limit_mib,
    )

    if suite == "main":
        out_dir = out_dir_override or (BASE / "results/final")
        shard_dir = (out_dir_override / "_shards") if out_dir_override else (BASE / "results/shards/main")
        log_dir = (out_dir_override / "_logs") if out_dir_override else (BASE / "results/logs/main")
        allowed = set(catalog.keys())
        orb_model = orb_filter or "dataset"
        recipe_ids = ALL_IDS
    elif suite == "community":
        out_dir = out_dir_override or (BASE / "results/sensitivity_community")
        shard_dir = (out_dir_override / "_shards") if out_dir_override else (BASE / "results/shards/community")
        log_dir = (out_dir_override / "_logs") if out_dir_override else (BASE / "results/logs/community")
        allowed = set(COMMUNITY_SOLVERS)
        orb_model = orb_filter or "community"
        recipe_ids = ALL_IDS
    elif suite == "waterway200":
        out_dir = out_dir_override or (BASE / "results/waterway_200ep")
        shard_dir = (out_dir_override / "_shards") if out_dir_override else (BASE / "results/shards/waterway200")
        log_dir = (out_dir_override / "_logs") if out_dir_override else (BASE / "results/logs/waterway200")
        if WATERWAY_RECIPE_ID not in RECIPE_BY_ID:
            raise RuntimeError(f"Expected waterway recipe '{WATERWAY_RECIPE_ID}' in {DATASET}")
        orb_models = [orb_filter] if orb_filter else ["dataset", "community"]

        if only_filter:
            valid_tokens = set(WATERWAY200_SOLVERS) | {
                f"{sid}__{om}" for sid in WATERWAY200_SOLVERS for om in ("dataset", "community")
            }
            unknown = sorted(only_filter - valid_tokens)
            if unknown:
                raise SystemExit(
                    f"Unknown --only solver(s) for suite 'waterway200': {', '.join(unknown)}. "
                    f"Valid: {', '.join(WATERWAY200_SOLVERS)} (or <id>__dataset / <id>__community)"
                )

        fast_jobs: list[PlannedJob] = []
        for om in orb_models:
            for sid in WATERWAY200_SOLVERS:
                jkey = f"{sid}__{om}"
                if only_filter and (sid not in only_filter and jkey not in only_filter):
                    continue
                spec = catalog[sid]
                job = PlannedJob(
                    job_key=jkey,
                    spec=spec,
                    out_path=out_dir / f"{jkey}.json",
                    orb_model_override=om,
                    recipe_ids=[WATERWAY_RECIPE_ID],
                    n_shards=1,
                    shard_workers=1,
                )
                fast_jobs.append(job)

        w1_conc = max(1, min(6, len(fast_jobs) or 1, max(1, max_cores // 2)))
        waves = [
            ("Wave W1: Waterway 200ep Top Solvers (dataset + community)", w1_conc, fast_jobs),
        ]
        return out_dir, shard_dir, log_dir, waves
    else:
        raise SystemExit(f"Unsupported suite: {suite}")

    if only_filter:
        unknown = sorted(only_filter - allowed)
        if unknown:
            raise SystemExit(
                f"Unknown --only solver(s) for suite '{suite}': {', '.join(unknown)}. "
                f"Valid: {', '.join(sorted(allowed))}"
            )
        selected = allowed & only_filter
    else:
        selected = allowed

    def make_jobs_for_wave(wave_code: str) -> tuple[int, list[PlannedJob]]:
        # Preserve each SolverSpec's native n_shards / shard_workers directly without legacy
        # Wave-era truncation; LptScheduler + CorePoolAllocator govern global concurrency.
        jobs: list[PlannedJob] = []
        for spec in catalog.values():
            if spec.wave == wave_code and spec.solver_id in selected:
                jobs.append(
                    PlannedJob(
                        job_key=spec.solver_id,
                        spec=spec,
                        out_path=out_dir / f"{spec.solver_id}.json",
                        orb_model_override=orb_model,
                        recipe_ids=recipe_ids,
                        n_shards=spec.n_shards,
                        shard_workers=spec.shard_workers,
                    )
                )
        return max(1, len(jobs)), jobs

    wave_defs = [
        ("A", "Wave A: Fast & Legacy Solvers"),
        ("B1", "Wave B1: Isolated Static Macro Solvers"),
        ("B2", "Wave B2: Raphael Exact Optimal (solo, isolated RSS)"),
        ("C1", "Wave C1: Sharded Low-RAM Search Pair 1"),
        ("C2", "Wave C2: Sharded Low-RAM Search Pair 2"),
        ("C3", "Wave C3: Sharded Medium-RAM Search Pair"),
        ("D", "Wave D: CraftZero v2 512"),
    ]
    waves: list[tuple[str, int, list[PlannedJob]]] = []
    for code, title in wave_defs:
        conc, wjobs = make_jobs_for_wave(code)
        waves.append((title, conc, wjobs))
    return out_dir, shard_dir, log_dir, waves


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Orchestrate the FFXIV 2.x -> 7.55 crafting solver benchmark suites.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--suite",
        choices=("main", "community", "waterway200"),
        default="main",
        help="Benchmark suite to run: main (22 solvers, dataset orbs -> results/final), "
        "community (11 core solvers, community orbs -> results/sensitivity_community), "
        "waterway200 (top 8 solvers x 200ep on dt_7_55_aqueduct_5star, dataset + community -> results/waterway_200ep).",
    )
    parser.add_argument(
        "--only",
        type=str,
        default=None,
        help="Comma-separated solver IDs to run selectively (e.g. craftzero-v2-512,craftzero-v2-0,icexiv-puct-20ms; "
        "in waterway200 also accepts <solver_id>__dataset or <solver_id>__community).",
    )
    parser.add_argument(
        "--orb-model",
        choices=("dataset", "community"),
        default=None,
        help="Optional orb model override filter (defaults to dataset for main, community for community, both for waterway200).",
    )
    parser.add_argument(
        "--episodes-normal",
        type=int,
        default=30,
        help="Unified episodes per non-expert recipe.",
    )
    parser.add_argument(
        "--episodes-expert",
        type=int,
        default=None,
        help="Unified episodes per expert recipe (defaults to 200 for all suites).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help="Maximum step limit per episode passed to bench-runner.",
    )
    parser.add_argument(
        "--env-salt",
        type=lambda s: int(s, 0),
        default=DEFAULT_ENV_SALT,
        help="Runner v2 RNG domain-separation salt in decimal or 0x hex (default 0x4943455849565632 = 5279139433698186802).",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default="era_bis",
        help="Player stat profile group or key.",
    )
    parser.add_argument(
        "--max-cores",
        type=int,
        default=default_max_cores(),
        help="Maximum logical CPU cores budget used to scale wave concurrency and shard counts.",
    )
    parser.add_argument(
        "--max-ram-gib",
        type=float,
        default=detect_host_ram_gib(),
        help="Available RAM budget in GiB used to scale heavy-memory waves and Raphael limits.",
    )
    parser.add_argument(
        "--raphael-memory-limit-mib",
        type=int,
        default=None,
        help="Explicit --memory-limit-mib override passed to raphael-backload and raphael-optimal.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Optional output directory override (defaults to suite-specific results/ path).",
    )
    parser.add_argument(
        "--full-community",
        action="store_true",
        help="Run all 45 recipes in community suite instead of only the 15 orb-changed recipes merged with results/final.",
    )
    parser.add_argument(
        "--force-rerun-waterway200",
        action="store_true",
        help="Force running bench-runner for waterway200 instead of slicing from results/final and results/sensitivity_community.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_ROOT,
        help="L3 content-addressable chunk cache root directory.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable L3 single_chunk and macro_solve cache reads and writes.",
    )
    parser.add_argument(
        "--prune-cache-days",
        type=float,
        default=None,
        help="Delete cached files older than N days before running.",
    )
    parser.add_argument(
        "--episode-chunk-size",
        type=int,
        default=50,
        help="Episode chunk size for 200-episode expert recipes on sharded search solvers (0 disables chunking).",
    )
    parser.add_argument(
        "--no-worker-pool",
        action="store_true",
        help="Disable persistent worker-loop reuse for .NET / Python+.NET adapters.",
    )
    parser.add_argument(
        "--no-pin",
        action="store_true",
        help="Disable L2 child physical-core pinning.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output JSON files instead of skipping them.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned waves, shard layouts, and bench-runner commands without executing.",
    )
    parser.add_argument(
        "--list-solvers",
        action="store_true",
        help="List all solver IDs included in the selected --suite and exit.",
    )
    add_scheduler_args(parser)
    return parser.parse_args(argv)


def plan_single_suite_dag(
    cfg: argparse.Namespace,
    probed_hello: dict[str, dict[str, Any]],
    cache: CaseCache,
    hasher: ContentHasher,
    *,
    macro_cache: MacroSolveCache | None = None,
    base_env: dict[str, str] | None = None,
    final_dir: Path | None = None,
    community_dir: Path | None = None,
    defer_cross_suite_reuse: bool = False,
) -> SuiteDagPlan:
    """Pure planner returning a SuiteDagPlan for main/community/waterway200 suites."""
    suite = str(getattr(cfg, "suite", "main"))
    only_raw = getattr(cfg, "only", None)
    only_filter = (
        {tok.strip() for tok in only_raw.split(",") if tok.strip()}
        if isinstance(only_raw, str) and only_raw
        else (set(only_raw) if isinstance(only_raw, (set, list, tuple)) else None)
    )
    episodes_normal = int(getattr(cfg, "episodes_normal", 30))
    ep_exp_raw = getattr(cfg, "episodes_expert", None)
    episodes_expert = int(ep_exp_raw) if ep_exp_raw is not None else 200
    max_steps = int(getattr(cfg, "max_steps", DEFAULT_MAX_STEPS))
    env_salt = int(getattr(cfg, "env_salt", DEFAULT_ENV_SALT))
    profile = str(getattr(cfg, "profile", "era_bis"))
    max_cores = int(getattr(cfg, "max_cores", default_max_cores()))
    max_ram_gib = float(getattr(cfg, "max_ram_gib", detect_host_ram_gib()))
    raphael_mem = getattr(cfg, "raphael_memory_limit_mib", None)
    out_dir_override = getattr(cfg, "out_dir", None)
    orb_model = getattr(cfg, "orb_model", None)
    full_community = bool(getattr(cfg, "full_community", False))
    force_rerun_waterway200 = bool(getattr(cfg, "force_rerun_waterway200", False))
    no_cache = bool(getattr(cfg, "no_cache", False))
    episode_chunk_size = int(getattr(cfg, "episode_chunk_size", 50))
    no_worker_pool = bool(getattr(cfg, "no_worker_pool", False))
    no_pin = resolve_effective_no_pin(
        bool(getattr(cfg, "no_pin", False)),
        prefix="[benchmark-suite]",
    )
    force = bool(getattr(cfg, "force", False))
    dry_run = bool(getattr(cfg, "dry_run", False))

    if macro_cache is None:
        macro_cache = MacroSolveCache(cache_root=cache.cache_root, enabled=(not no_cache))

    eff_final_dir = final_dir or (BASE / "results/final")
    eff_community_dir = community_dir or (BASE / "results/sensitivity_community")

    out_dir, shard_dir, log_dir, waves = build_suite_waves(
        suite,
        only_filter,
        orb_model,
        max_cores=max_cores,
        max_ram_gib=max_ram_gib,
        raphael_memory_limit_mib=raphael_mem,
        out_dir_override=out_dir_override,
    )
    all_jobs: list[PlannedJob] = [job for _, _, jobs in waves for job in jobs]

    if base_env is None:
        base_env = os.environ.copy()
        for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
            base_env.pop(k, None)
        base_env["BENCH_ROOT"] = str(BASE)

    runner_sha = hasher.sim_fingerprint(RUNNER)
    solver_fps: dict[str, tuple[list[str], str, str | None]] = {}
    for job in all_jobs:
        if job.spec.solver_id not in solver_fps:
            solver_fps[job.spec.solver_id] = hasher.fingerprint_solver_cmd(job.spec.solver_cmd)

    job_states: dict[str, dict[str, Any]] = {}
    lpt_units: list[WorkUnit] = []
    macro_replay_jobs: list[tuple[str, dict[str, dict[str, Any]], dict[str, Any] | None]] = []
    deferred_macro_replays: dict[str, list[str]] = {}
    waterway_slice_jobs: list[PlannedJob] = []
    skipped_jobs: list[PlannedJob] = []
    cached_chunks_total = 0
    macro_cached_recipes_total = 0
    planned_chunks_total = 0

    for job in all_jobs:
        if job.out_path.exists() and not force:
            skipped_jobs.append(job)
            continue

        # Waterway200 zero-rerun slice export
        if suite == "waterway200" and not force_rerun_waterway200:
            if defer_cross_suite_reuse:
                waterway_slice_jobs.append(job)
                continue
            src_dir = eff_final_dir if job.orb_model_override == "dataset" else eff_community_dir
            src_ok = (
                _load_matching_single_report(
                    src_dir / f"{job.spec.solver_id}.json",
                    episodes_normal=episodes_normal,
                    episodes_expert=episodes_expert,
                    max_steps=max_steps,
                    profile=profile,
                    required_ids=[WATERWAY_RECIPE_ID],
                )
                is not None
            )
            if src_ok:
                waterway_slice_jobs.append(job)
                continue

        active_recipe_ids = list(job.recipe_ids)
        reused_unchanged_rows: dict[str, dict[str, Any]] = {}
        deferred_unchanged_ids: list[str] = []
        if (
            suite == "community"
            and not full_community
            and job.orb_model_override == "community"
            and job.recipe_ids == ALL_IDS
            and env_salt == DEFAULT_ENV_SALT
        ):
            final_src = _load_matching_single_report(
                eff_final_dir / f"{job.spec.solver_id}.json",
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                profile=profile,
                required_ids=COMMUNITY_UNCHANGED_IDS,
            )
            if final_src is not None:
                unchanged_set = set(COMMUNITY_UNCHANGED_IDS)
                for r in final_src["per_recipe"]:
                    if r["id"] in unchanged_set:
                        reused_unchanged_rows[r["id"]] = dict(r)
                active_recipe_ids = list(COMMUNITY_CHANGED_IDS)
            elif defer_cross_suite_reuse:
                deferred_unchanged_ids = list(COMMUNITY_UNCHANGED_IDS)
                active_recipe_ids = list(COMMUNITY_CHANGED_IDS)

        norm_args, adapter_sha, weights_sha = solver_fps[job.spec.solver_id]
        chunks_by_recipe: dict[str, list[dict[str, Any]]] = {
            rid: [row] for rid, row in reused_unchanged_rows.items()
        }
        expected_chunks_by_recipe: dict[str, int] = {
            rid: 1 for rid in reused_unchanged_rows
        }
        for rid in deferred_unchanged_ids:
            expected_chunks_by_recipe[rid] = 1
        missing_full_recipes: list[str] = []
        chunk_hashes: dict[tuple[str, tuple[int, int]], str] = {}
        macro_hashes: dict[str, str] = {}
        macro_replay_entries: dict[str, dict[str, Any]] = {}
        hello_j = probed_hello.get(job.spec.solver_id)
        macro_replay_hello: dict[str, Any] | None = hello_j

        sched_prof = ScheduleProfile.from_hello(hello_j)
        is_macro_solver = sched_prof.mode == "macro"
        caps_j = (hello_j.get("capabilities") or {}) if hello_j else {}
        macro_reads_good_bonus = bool(caps_j.get("macro_reads_good_bonus", True))
        eff_isolate = bool(job.spec.isolate_per_recipe or sched_prof.prefers_isolated_process)
        unit_ram = max(estimate_single_unit_ram_gib(job.spec), sched_prof.ram_floor_gib)

        use_ep_chunking = (
            episode_chunk_size > 0
            and job.spec.n_shards > 1
            and episodes_expert > episode_chunk_size
            and not is_macro_solver
            and not eff_isolate
        )

        final_macro_rows: dict[str, dict[str, Any]] = {}
        if is_macro_solver and suite == "community" and not force and not no_cache:
            final_src_m = _load_matching_single_report(
                eff_final_dir / f"{job.spec.solver_id}.json",
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                profile=profile,
                required_ids=[],
            )
            if final_src_m is not None:
                for row_f in final_src_m.get("per_recipe") or []:
                    if row_f.get("macro_actions") is not None or not row_f.get("supported"):
                        final_macro_rows[row_f["id"]] = row_f

        for rid in active_recipe_ids:
            rec = RECIPE_BY_ID[rid]
            is_exp = bool(rec.get("is_expert"))
            tot_ep = episodes_expert if is_exp else episodes_normal
            if is_macro_solver:
                mhash = compute_single_macro_solve_hash(
                    spec=job.spec,
                    norm_args=norm_args,
                    adapter_sha=adapter_sha,
                    weights_sha=weights_sha,
                    recipe=rec,
                    profile=profile,
                    max_steps=max_steps,
                    macro_reads_good_bonus=macro_reads_good_bonus,
                )
                macro_hashes[rid] = mhash
            if use_ep_chunking and is_exp:
                ranges = [
                    (s, min(s + episode_chunk_size, tot_ep))
                    for s in range(0, tot_ep, episode_chunk_size)
                ]
                expected_chunks_by_recipe[rid] = len(ranges)
                for rng in ranges:
                    planned_chunks_total += 1
                    h = compute_single_chunk_cache_hash(
                        runner_sha=runner_sha,
                        spec=job.spec,
                        norm_args=norm_args,
                        adapter_sha=adapter_sha,
                        weights_sha=weights_sha,
                        recipe=rec,
                        profile=profile,
                        orb_model_override=job.orb_model_override,
                        ep_range=rng,
                        max_steps=max_steps,
                        env_salt=env_salt,
                    )
                    chunk_hashes[(rid, rng)] = h
                    cached = (
                        cache.get("single_chunk", job.spec.solver_id, h)
                        if (not force and not no_cache)
                        else None
                    )
                    if cached is not None:
                        chunks_by_recipe.setdefault(rid, []).append(cached)
                        cached_chunks_total += 1
                    else:
                        lpt_units.append(
                            WorkUnit(
                                unit_id=f"{suite}::{job.job_key}#{rid}[{rng[0]}..{rng[1]}]",
                                group_key=f"{suite}::{job.job_key}",
                                solver_id=job.spec.solver_id,
                                profile=profile,
                                case_keys=[f"{rid}:{rng[0]}..{rng[1]}"],
                                req_cores=min(job.spec.threads, max_cores),
                                est_ram_gib=unit_ram,
                                est_wall_s=estimate_single_chunk_wall_s(job.spec, [rid], rng[1] - rng[0]),
                                exclusive_rss=(job.spec.solver_id == "raphael-optimal"),
                                schedule_profile=sched_prof,
                                suite=suite,
                                payload={
                                    "job": job,
                                    "recipes": [rid],
                                    "ep_range": rng,
                                },
                            )
                        )
            else:
                rng = (0, tot_ep)
                expected_chunks_by_recipe[rid] = 1
                planned_chunks_total += 1
                h = compute_single_chunk_cache_hash(
                    runner_sha=runner_sha,
                    spec=job.spec,
                    norm_args=norm_args,
                    adapter_sha=adapter_sha,
                    weights_sha=weights_sha,
                    recipe=rec,
                    profile=profile,
                    orb_model_override=job.orb_model_override,
                    ep_range=rng,
                    max_steps=max_steps,
                    env_salt=env_salt,
                )
                chunk_hashes[(rid, rng)] = h
                cached = (
                    cache.get("single_chunk", job.spec.solver_id, h)
                    if (not force and not no_cache)
                    else None
                )
                if cached is not None:
                    chunks_by_recipe.setdefault(rid, []).append(cached)
                    cached_chunks_total += 1
                elif is_macro_solver and not force and not no_cache:
                    mhash = macro_hashes[rid]
                    mhit = macro_cache.get(job.spec.solver_id, mhash)
                    if mhit is not None:
                        entry, saved_h = mhit
                        macro_replay_entries[rid] = entry
                        if saved_h and macro_replay_hello is None:
                            macro_replay_hello = saved_h
                        macro_cached_recipes_total += 1
                    elif rid in final_macro_rows:
                        entry = make_single_reused_macro_entry(final_macro_rows[rid])
                        macro_replay_entries[rid] = entry
                        macro_cache.put(
                            job.spec.solver_id,
                            mhash,
                            entry,
                            solver_hello=hello_j,
                            cache_meta={"recipe_id": rid, "seeded_from": str(eff_final_dir)},
                        )
                        macro_cached_recipes_total += 1
                    elif defer_cross_suite_reuse and suite == "community" and not macro_reads_good_bonus:
                        deferred_macro_replays.setdefault(job.job_key, []).append(rid)
                    else:
                        missing_full_recipes.append(rid)
                else:
                    missing_full_recipes.append(rid)

        if macro_replay_entries:
            macro_replay_jobs.append((f"{suite}::{job.job_key}", macro_replay_entries, macro_replay_hello))

        if missing_full_recipes:
            est_total_missing = estimate_single_chunk_wall_s(
                job.spec,
                missing_full_recipes,
                episodes_expert,
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
            )
            n_sh = max(1, min(job.n_shards, len(missing_full_recipes)))
            # Auto-split monolithic single-chunk tasks (>180s) into <=150s shards (generic, zero solver-ID check)
            if (
                n_sh == 1
                and est_total_missing > 180.0
                and len(missing_full_recipes) > 1
                and not (job.spec.solver_id == "raphael-optimal")
            ):
                n_sh = min(len(missing_full_recipes), max(2, int(math.ceil(est_total_missing / 150.0))))
            r_shards = make_shards(missing_full_recipes, n_sh) if n_sh > 1 else [missing_full_recipes]
            for s_idx, r_list in enumerate(r_shards):
                ep_est = max(
                    (episodes_expert if RECIPE_BY_ID[r].get("is_expert") else episodes_normal)
                    for r in r_list
                )
                lpt_units.append(
                    WorkUnit(
                        unit_id=(
                            f"{suite}::{job.job_key}#s{s_idx}"
                            if len(r_shards) > 1
                            else f"{suite}::{job.job_key}#all"
                        ),
                        group_key=f"{suite}::{job.job_key}",
                        solver_id=job.spec.solver_id,
                        profile=profile,
                        case_keys=list(r_list),
                        req_cores=min(job.spec.threads, max_cores),
                        est_ram_gib=unit_ram,
                        est_wall_s=estimate_single_chunk_wall_s(
                            job.spec,
                            r_list,
                            ep_est,
                            episodes_normal=episodes_normal,
                            episodes_expert=episodes_expert,
                        ),
                        exclusive_rss=(job.spec.solver_id == "raphael-optimal"),
                        schedule_profile=sched_prof,
                        suite=suite,
                        payload={
                            "job": job,
                            "recipes": r_list,
                            "ep_range": None,
                        },
                    )
                )

        job_states[f"{suite}::{job.job_key}"] = {
            "job": job,
            "chunks_by_recipe": chunks_by_recipe,
            "expected_chunks": expected_chunks_by_recipe,
            "chunk_hashes": chunk_hashes,
            "macro_hashes": macro_hashes,
            "deferred_unchanged_ids": deferred_unchanged_ids,
            "base_meta": None,
            "total_wall_ms": 0.0,
            "units_run": 0,
            "lock": threading.Lock(),
            "failed": False,
        }

    units_per_solver: dict[str, int] = {}
    for u in lpt_units:
        units_per_solver[u.solver_id] = units_per_solver.get(u.solver_id, 0) + 1

    def run_single_macro_replay(
        gkey: str,
        reuse_map: dict[str, dict[str, Any]],
        hello_meta: dict[str, Any] | None,
        ctrl_cores: list[int] | None = None,
    ) -> tuple[str, bool, str]:
        st = job_states[gkey]
        job: PlannedJob = st["job"]
        with tempfile.NamedTemporaryFile(
            prefix=f"single_macro_map_{job.spec.solver_id}_", suffix=".json", delete=False
        ) as mf:
            map_path = Path(mf.name)
        with tempfile.NamedTemporaryFile(
            prefix=f"single_macro_out_{job.spec.solver_id}_", suffix=".json", delete=False
        ) as of:
            out_path_tmp = Path(of.name)
        meta_path: Path | None = None
        try:
            map_path.write_text(json.dumps(reuse_map, ensure_ascii=False), encoding="utf-8")
            if hello_meta is not None:
                with tempfile.NamedTemporaryFile(
                    prefix=f"single_macro_meta_{job.spec.solver_id}_", suffix=".json", delete=False
                ) as hmf:
                    meta_path = Path(hmf.name)
                meta_path.write_text(json.dumps(hello_meta, ensure_ascii=False), encoding="utf-8")
            cmd = build_runner_cmd(
                job.spec,
                out_path_tmp,
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                orb_model_override=job.orb_model_override,
                env_salt=env_salt,
                profile=profile,
                only_recipes=list(reuse_map.keys()),
                runner_pin_cores=ctrl_cores,
                reuse_macro_from=map_path,
                reused_macro_meta=meta_path,
            )
            proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
            if proc.returncode != 0 or not out_path_tmp.is_file():
                err = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
                with st["lock"]:
                    st["failed"] = True
                return (gkey, False, f"macro replay rc={proc.returncode}: {' | '.join(err)}")
            data = json.loads(out_path_tmp.read_text(encoding="utf-8"))
            with st["lock"]:
                if st["base_meta"] is None:
                    st["base_meta"] = data.get("meta")
                st["total_wall_ms"] += float((data.get("meta") or {}).get("total_wall_ms") or 0.0)
                for row in data.get("per_recipe") or []:
                    rid = row["id"]
                    st["chunks_by_recipe"].setdefault(rid, []).append(row)
                    rng_key = (
                        0,
                        episodes_expert if RECIPE_BY_ID[rid].get("is_expert") else episodes_normal,
                    )
                    h = st["chunk_hashes"].get((rid, rng_key))
                    if h is not None and not no_cache:
                        cache.put(
                            "single_chunk",
                            job.spec.solver_id,
                            h,
                            row,
                            cache_meta={
                                "solver_id": job.spec.solver_id,
                                "recipe_id": rid,
                                "ep_range": list(rng_key),
                                "meta": data.get("meta"),
                                "reused_macro": True,
                            },
                        )
            return (gkey, True, f"replayed {len(reuse_map)} static macro recipe(s) [0-cold-start]")
        finally:
            map_path.unlink(missing_ok=True)
            out_path_tmp.unlink(missing_ok=True)
            if meta_path is not None:
                meta_path.unlink(missing_ok=True)

    def build_calibration_unit(
        solver_id: str,
        solver_units: list[WorkUnit],
        calib_episodes: int,
        calib_recipe: str,
    ) -> WorkUnit | None:
        # Pick highest-difficulty recipe (max_progress * max_quality, preferring expert)
        candidate_rids: list[tuple[PlannedJob, str]] = []
        seen_r: set[str] = set()
        for u in solver_units:
            if not isinstance(u.payload, dict) or "job" not in u.payload:
                continue
            job_u: PlannedJob = u.payload["job"]
            for rid in u.payload.get("recipes") or []:
                if rid not in seen_r and rid in RECIPE_BY_ID:
                    seen_r.add(rid)
                    candidate_rids.append((job_u, rid))
        if not candidate_rids:
            return None
        chosen_pair: tuple[PlannedJob, str] | None = None
        if calib_recipe and calib_recipe != "auto":
            for pair in candidate_rids:
                if pair[1] == calib_recipe:
                    chosen_pair = pair
                    break
        if chosen_pair is None:
            chosen_pair = max(
                candidate_rids,
                key=lambda p: (
                    1 if RECIPE_BY_ID[p[1]].get("is_expert") else 0,
                    int(RECIPE_BY_ID[p[1]].get("max_progress") or 0)
                    * int(RECIPE_BY_ID[p[1]].get("max_quality") or 0),
                    p[1],
                ),
            )
        job_c, rid_c = chosen_pair
        is_exp = bool(RECIPE_BY_ID[rid_c].get("is_expert"))
        ep_end = min(calib_episodes, episodes_expert if is_exp else episodes_normal)
        sched_prof = ScheduleProfile.from_hello(probed_hello.get(solver_id))
        return WorkUnit(
            unit_id=f"calib1p::{suite}::{job_c.job_key}#{rid_c}[0..{ep_end}]",
            group_key=f"{suite}::{job_c.job_key}",
            solver_id=solver_id,
            profile=profile,
            case_keys=[f"{rid_c}:0..{ep_end}"],
            req_cores=1 if job_c.spec.threads == 1 else min(job_c.spec.threads, max_cores),
            est_ram_gib=max(estimate_single_unit_ram_gib(job_c.spec), sched_prof.ram_floor_gib),
            est_wall_s=max(1.0, estimate_single_chunk_wall_s(job_c.spec, [rid_c], ep_end)),
            exclusive_rss=True,
            schedule_profile=sched_prof,
            is_calibration=True,
            calibration_meta={
                "target_kind": "single_recipe",
                "target_id": rid_c,
                "episode_range": [0, ep_end],
            },
            suite=suite,
            payload={
                "job": job_c,
                "recipes": [rid_c],
                "ep_range": (0, ep_end),
                "is_calibration": True,
            },
        )

    def execute_lpt_unit(
        unit: WorkUnit,
        pinned_cores: list[int],
        stage: Any = None,
        worker_pool: PersistentWorkerPool | None = None,
        ctrl_cores: list[int] | None = None,
    ) -> tuple[bool, str, Any]:
        job: PlannedJob = unit.payload["job"]
        r_list: list[str] = unit.payload["recipes"]
        ep_range: tuple[int, int] | None = unit.payload["ep_range"]
        st = job_states[unit.group_key]
        is_subset = r_list != ALL_IDS

        with tempfile.NamedTemporaryFile(
            prefix=f"bench_unit_{job.spec.solver_id}_", suffix=".json", delete=False
        ) as tf:
            tmp_out = Path(tf.name)
        safe_tag = (
            unit.unit_id.replace("/", "_")
            .replace("::", "_")
            .replace("#", "_")
            .replace("[", "_")
            .replace("]", "")
            .replace("..", "-")
        )
        lp = log_dir / f"{safe_tag}.log"

        # Exclusive 1P latency calibration execution (never uses worker_pool, never mutates chunks_by_recipe)
        if unit.is_calibration:
            try:
                cmd = build_runner_cmd(
                    job.spec,
                    tmp_out,
                    episodes_normal=episodes_normal,
                    episodes_expert=episodes_expert,
                    max_steps=max_steps,
                    orb_model_override=job.orb_model_override,
                    env_salt=env_salt,
                    profile=profile,
                    only_recipes=r_list,
                    episode_range=ep_range,
                    pin_cores=None if no_pin else pinned_cores,
                    runner_pin_cores=None if no_pin else ctrl_cores,
                )
                _, rc, _dt = run_runner(cmd, unit.unit_id, lp)
                if rc != 0 or not tmp_out.is_file():
                    return (False, f"calib rc={rc} ({lp})", None)
                data = json.loads(tmp_out.read_text(encoding="utf-8"))
                rows = data.get("per_recipe") or []
                if not rows:
                    return (False, "calib empty per_recipe", None)
                row = rows[0]
                rid = row["id"]
                main_payload: dict[str, Any] | None = None
                with st["lock"]:
                    main_chunks = list(st["chunks_by_recipe"].get(rid) or [])
                if main_chunks:
                    main_payload = merge_recipe_chunks(main_chunks)
                calib_data = {
                    "target_kind": "single_recipe",
                    "target_id": rid,
                    "episode_range": list(ep_range) if ep_range else [0, int(row.get("episodes_run") or 0)],
                    "isolated_step_ms_p50": float(row.get("runner_step_ms_p50") or row.get("step_ms_p50") or 0.0),
                    "isolated_step_ms_p95": float(row.get("runner_step_ms_p95") or row.get("step_ms_p95") or 0.0),
                    "isolated_runner_mean_step_ms": float(row.get("runner_mean_step_ms") or row.get("step_ms_mean") or 0.0),
                    "episode_target_success": list(row.get("episode_target_success") or []),
                    "mean_steps": float(row.get("mean_steps") or 0.0),
                    "mean_quality_ratio": float(row.get("mean_quality_ratio") or 0.0),
                    "main_target_payload": main_payload,
                }
                return (
                    True,
                    f"calib1p {rid} ep={ep_range} p50={calib_data['isolated_step_ms_p50']:.2f}ms cores={format_core_list(pinned_cores)}",
                    calib_data,
                )
            finally:
                tmp_out.unlink(missing_ok=True)

        eff_isolate = bool(job.spec.isolate_per_recipe or unit.schedule_profile.prefers_isolated_process)
        use_pool = (
            (not no_worker_pool)
            and worker_pool is not None
            and should_use_persistent_worker(
                isolate_per_unit=eff_isolate,
                est_ram_gib=unit.est_ram_gib,
                unit_count=units_per_solver.get(job.spec.solver_id, 1),
                schedule_profile=unit.schedule_profile,
            )
        )
        grace_ms = (
            max(job.spec.step_timeout_grace_ms, 5000)
            if (stage is not None and getattr(stage, "latency_contaminated", False))
            else job.spec.step_timeout_grace_ms
        )
        try:
            if use_pool and worker_pool is not None:
                task_payload = {
                    "kind": "recipe_chunk",
                    "task_id": unit.unit_id,
                    "dataset": str(DATASET),
                    "profile": profile,
                    "solver_id": job.spec.solver_id,
                    "solver_label": job.spec.solver_label,
                    "episodes_normal": episodes_normal,
                    "episodes_expert": episodes_expert,
                    "only_recipes": r_list if is_subset else None,
                    "episode_range": list(ep_range) if ep_range is not None else None,
                    "max_steps": max_steps,
                    "orb_model_override": job.orb_model_override,
                    "env_salt": env_salt if env_salt != DEFAULT_ENV_SALT else None,
                    "budget_ms": job.spec.budget_ms,
                    "macro_budget_ms": job.spec.macro_budget_ms,
                    "prepare_timeout_ms": job.spec.prepare_timeout_ms,
                    "step_timeout_grace_ms": grace_ms,
                    "out": str(tmp_out),
                }
                ok_w, msg_w = worker_pool.run_task(
                    solver_id=job.spec.solver_id,
                    solver_cmd=job.spec.solver_cmd,
                    threads=job.spec.threads,
                    budget_ms=job.spec.budget_ms,
                    macro_budget_ms=job.spec.macro_budget_ms,
                    max_sims=job.spec.max_sims,
                    seed=42,
                    pinned_cores=None if no_pin else pinned_cores,
                    task_payload=task_payload,
                )
                if not ok_w or not tmp_out.is_file():
                    with st["lock"]:
                        st["failed"] = True
                    return (False, f"worker-loop failed: {msg_w}", None)
            else:
                spec_eff = job.spec
                if grace_ms != job.spec.step_timeout_grace_ms:
                    spec_eff = SolverSpec(**{**job.spec.__dict__, "step_timeout_grace_ms": grace_ms})
                cmd = build_runner_cmd(
                    spec_eff,
                    tmp_out,
                    episodes_normal=episodes_normal,
                    episodes_expert=episodes_expert,
                    max_steps=max_steps,
                    orb_model_override=job.orb_model_override,
                    env_salt=env_salt,
                    profile=profile,
                    only_recipes=r_list if is_subset else None,
                    episode_range=ep_range,
                    pin_cores=None if no_pin else pinned_cores,
                    runner_pin_cores=None if no_pin else ctrl_cores,
                )
                _, rc, _dt = run_runner(cmd, unit.unit_id, lp)
                if rc != 0 or not tmp_out.is_file():
                    with st["lock"]:
                        st["failed"] = True
                    return (False, f"rc={rc} ({lp})", None)
            data = json.loads(tmp_out.read_text(encoding="utf-8"))
            with st["lock"]:
                if st["base_meta"] is None:
                    st["base_meta"] = data.get("meta")
                st["total_wall_ms"] += float((data.get("meta") or {}).get("total_wall_ms") or 0.0)
                st["units_run"] += 1
                for row in data.get("per_recipe") or []:
                    rid = row["id"]
                    st["chunks_by_recipe"].setdefault(rid, []).append(row)
                    rng_key = (
                        ep_range
                        if ep_range is not None
                        else (0, episodes_expert if RECIPE_BY_ID[rid].get("is_expert") else episodes_normal)
                    )
                    h = st["chunk_hashes"].get((rid, rng_key))
                    if h is not None and not no_cache:
                        cache.put(
                            "single_chunk",
                            job.spec.solver_id,
                            h,
                            row,
                            cache_meta={
                                "solver_id": job.spec.solver_id,
                                "recipe_id": rid,
                                "ep_range": list(rng_key),
                                "meta": data.get("meta"),
                            },
                        )
                    if not no_cache and (data.get("meta") or {}).get("solver_mode") == "macro":
                        mhash = st["macro_hashes"].get(rid)
                        if mhash is not None:
                            macro_cache.put(
                                job.spec.solver_id,
                                mhash,
                                make_single_reused_macro_entry(row),
                                solver_hello=probed_hello.get(job.spec.solver_id),
                                cache_meta={"recipe_id": rid, "profile": profile},
                            )
            pool_tag = " [pool]" if use_pool else ""
            return (
                True,
                f"recipes={len(r_list)} range={ep_range} cores={format_core_list(pinned_cores)}{pool_tag}",
                None,
            )
        finally:
            tmp_out.unlink(missing_ok=True)

    def assemble_one_job(
        gkey: str,
        scheduler_meta: dict[str, Any] | None = None,
        *,
        elapsed_ref_t0: float | None = None,
    ) -> tuple[bool, str]:
        st = job_states[gkey]
        if st["failed"]:
            return (False, "chunk failure")
        job: PlannedJob = st["job"]

        # Pull deferred 30 unchanged rows from main output when community runs after main in unified DAG
        if st["deferred_unchanged_ids"]:
            final_src = _load_matching_single_report(
                eff_final_dir / f"{job.spec.solver_id}.json",
                episodes_normal=episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=max_steps,
                profile=profile,
                required_ids=st["deferred_unchanged_ids"],
            )
            if final_src is not None:
                need = set(st["deferred_unchanged_ids"])
                with st["lock"]:
                    for row_f in final_src["per_recipe"]:
                        if row_f["id"] in need and not st["chunks_by_recipe"].get(row_f["id"]):
                            st["chunks_by_recipe"][row_f["id"]] = [dict(row_f)]

        merged_rows: list[dict[str, Any]] = []
        missing_r: list[str] = []
        for rid in job.recipe_ids:
            chunks = st["chunks_by_recipe"].get(rid) or []
            exp_n = st["expected_chunks"].get(rid, 1)
            if len(chunks) != exp_n:
                missing_r.append(f"{rid}({len(chunks)}/{exp_n})")
                continue
            merged_rows.append(merge_recipe_chunks(chunks))
        if missing_r:
            return (False, f"incomplete chunks: {', '.join(missing_r[:5])}")

        base_meta = st["base_meta"]
        if base_meta is None:
            for (rid, rng_k), h in st["chunk_hashes"].items():
                cpath = cache.entry_path("single_chunk", job.spec.solver_id, h)
                try:
                    cmeta = json.loads(cpath.read_text(encoding="utf-8")).get("cache_meta", {}).get("meta")
                    if isinstance(cmeta, dict):
                        base_meta = dict(cmeta)
                        break
                except (OSError, json.JSONDecodeError):
                    continue
        if base_meta is None:
            base_meta = {
                "schema_version": "1.0.0",
                "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "solver_id": job.spec.solver_id,
                "solver_label": job.spec.solver_label,
                "solver_name": job.spec.solver_label,
                "solver_mode": "step",
                "solver_device": "cpu",
                "solver_version": "cached",
                "solver_cmd": job.spec.solver_cmd,
                "dataset_path": str(DATASET),
                "profile": profile,
                "episodes_normal": episodes_normal,
                "episodes_expert": episodes_expert,
                "max_steps": max_steps,
                "seed_isolation": "sha256_domain_separated_v2",
                "env_salt_mode": "fixed" if env_salt == DEFAULT_ENV_SALT else "custom",
                "orb_model_override": job.orb_model_override,
                "duty_charge_cap": None,
                "budget_ms": job.spec.budget_ms,
                "macro_budget_ms": job.spec.macro_budget_ms,
                "threads": job.spec.threads,
                "isolate_per_recipe": job.spec.isolate_per_recipe,
                "only_recipes": None if job.recipe_ids == ALL_IDS else list(job.recipe_ids),
                "hardware": {},
            }
        else:
            base_meta = dict(base_meta)
            base_meta["orb_model_override"] = job.orb_model_override

        base_meta["sharded_count"] = max(1, st["units_run"])
        base_meta["total_wall_ms"] = st["total_wall_ms"]
        base_meta["global_peak_rss_mib"] = max(
            (float(r.get("peak_rss_mib") or 0.0) for r in merged_rows),
            default=0.0,
        )
        base_meta["total_cpu_core_ms"] = sum(
            float(r.get("cpu_core_ms_per_recipe") or 0.0) for r in merged_rows
        )
        base_meta["total_cpu_core_hours"] = base_meta["total_cpu_core_ms"] / 3_600_000.0
        if scheduler_meta:
            base_meta.update(scheduler_meta)
        assemble_single_report(base_meta, merged_rows, job.recipe_ids, job.out_path)
        dt_now = (time.monotonic() - elapsed_ref_t0) if elapsed_ref_t0 is not None else 0.0
        return (True, format_done_line(job.job_key, dt_now, job.out_path))

    def finalize_all(
        report_meta_by_solver: dict[str, dict[str, Any]],
        failures: list[tuple[str, str]],
        *,
        t0_ref: float | None = None,
    ) -> int:
        assembled = 0
        for gkey, st in job_states.items():
            sid = st["job"].spec.solver_id
            ok_a, msg_a = assemble_one_job(
                gkey, report_meta_by_solver.get(sid), elapsed_ref_t0=t0_ref
            )
            if ok_a:
                assembled += 1
                print(msg_a, flush=True)
            else:
                if not st["failed"]:
                    failures.append((gkey, msg_a))
        return assembled

    return SuiteDagPlan(
        suite=suite,
        units=lpt_units,
        execute_fn=execute_lpt_unit,
        calibration_factory=build_calibration_unit,
        finalize_fn=finalize_all,
        meta={
            "out_dir": out_dir,
            "shard_dir": shard_dir,
            "log_dir": log_dir,
            "waves": waves,
            "all_jobs": all_jobs,
            "skipped_jobs": skipped_jobs,
            "waterway_slice_jobs": waterway_slice_jobs,
            "job_states": job_states,
            "macro_replay_jobs": macro_replay_jobs,
            "deferred_macro_replays": deferred_macro_replays,
            "run_single_macro_replay": run_single_macro_replay,
            "assemble_one_job": assemble_one_job,
            "cached_chunks_total": cached_chunks_total,
            "macro_cached_recipes_total": macro_cached_recipes_total,
            "planned_chunks_total": planned_chunks_total,
            "episodes_normal": episodes_normal,
            "episodes_expert": episodes_expert,
            "max_steps": max_steps,
            "profile": profile,
            "eff_final_dir": eff_final_dir,
            "eff_community_dir": eff_community_dir,
            "base_env": base_env,
        },
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    args.no_pin = resolve_effective_no_pin(args.no_pin, prefix="[benchmark-suite]")

    if args.max_cores < 1:
        raise SystemExit("--max-cores must be >= 1")
    if args.max_ram_gib <= 0:
        raise SystemExit("--max-ram-gib must be > 0")

    if args.list_solvers:
        if args.suite == "main":
            ids = list(SOLVER_CATALOG.keys())
        elif args.suite == "community":
            ids = list(COMMUNITY_SOLVERS)
        else:
            ids = list(WATERWAY200_SOLVERS)
        print(f"Suite '{args.suite}' ({len(ids)} solvers): {', '.join(ids)}")
        return 0

    policy = get_policy(args.scheduler, args.scheduler_opt)
    only_filter = (
        {tok.strip() for tok in args.only.split(",") if tok.strip()}
        if args.only
        else None
    )
    episodes_expert = args.episodes_expert if args.episodes_expert is not None else 200

    out_dir, shard_dir, log_dir, waves = build_suite_waves(
        args.suite,
        only_filter,
        args.orb_model,
        max_cores=args.max_cores,
        max_ram_gib=args.max_ram_gib,
        raphael_memory_limit_mib=args.raphael_memory_limit_mib,
        out_dir_override=args.out_dir,
    )
    all_jobs: list[PlannedJob] = [job for _, _, jobs in waves for job in jobs]
    total_jobs = len(all_jobs)
    if total_jobs == 0:
        print(f"No jobs selected for suite '{args.suite}' (only={args.only}).", flush=True)
        return 0

    print(
        f"=== Suite '{args.suite}' | jobs={total_jobs} | recipes={len(ALL_IDS)} "
        f"| episodes={args.episodes_normal}/{episodes_expert} | max_steps={args.max_steps} "
        f"| scheduler={policy.name} | budget={args.max_cores}C/{args.max_ram_gib:.1f}GiB "
        f"| ep_chunk={args.episode_chunk_size} | cache={'OFF' if args.no_cache else str(args.cache_dir)} "
        f"| env_salt={args.env_salt} (0x{args.env_salt:016x}) | out={out_dir} "
        f"{'| DRY-RUN' if args.dry_run else ''} ===",
        flush=True,
    )

    if not args.dry_run:
        preflight_check_executables(waves)
        out_dir.mkdir(parents=True, exist_ok=True)
        shard_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)

    topo = HostCpuTopology.detect()
    cache = CaseCache(cache_root=args.cache_dir, enabled=(not args.no_cache))
    macro_cache = MacroSolveCache(cache_root=args.cache_dir, enabled=(not args.no_cache))
    if args.prune_cache_days is not None:
        removed = cache.prune_older_than_days(args.prune_cache_days)
        print(f"[cache] pruned {removed} cache file(s) older than {args.prune_cache_days} days", flush=True)

    hasher = ContentHasher(BASE)
    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    probed_hello: dict[str, dict[str, Any]] = {}
    if RUNNER.is_file():
        unique_specs: dict[str, SolverSpec] = {}
        for job in all_jobs:
            if not (job.out_path.exists() and not args.force):
                unique_specs.setdefault(job.spec.solver_id, job.spec)
        if unique_specs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(unique_specs))) as pex:
                fmap = {
                    pex.submit(
                        probe_single_solver_hello,
                        sp,
                        base_env=base_env,
                    ): sid
                    for sid, sp in unique_specs.items()
                }
                for fut, sid in fmap.items():
                    h_res = fut.result()
                    if h_res is not None:
                        probed_hello[sid] = h_res

    t0 = time.monotonic()
    plan = plan_single_suite_dag(
        args,
        probed_hello,
        cache,
        hasher,
        macro_cache=macro_cache,
        base_env=base_env,
    )
    pm = plan.meta
    for sk in pm["skipped_jobs"]:
        print(f"[SKIP] {sk.job_key} -> {sk.out_path} (already exists; pass --force to rerun)", flush=True)
    for wj in pm["waterway_slice_jobs"]:
        if args.dry_run:
            src_dir = pm["eff_final_dir"] if wj.orb_model_override == "dataset" else pm["eff_community_dir"]
            print(f"  [DRY-RUN SLICE] {wj.job_key} <- {src_dir / (wj.spec.solver_id + '.json')} -> {wj.out_path}", flush=True)
        else:
            ts = time.monotonic()
            if try_slice_waterway200_from_existing(
                wj,
                episodes_normal=args.episodes_normal,
                episodes_expert=episodes_expert,
                max_steps=args.max_steps,
                profile=args.profile,
                final_dir=pm["eff_final_dir"],
                community_dir=pm["eff_community_dir"],
            ):
                print(f"[SLICE] {format_done_line(wj.job_key, time.monotonic() - ts, wj.out_path)}", flush=True)

    lpt_units = plan.units
    print(
        f"[SCHED:{policy.name}] unified_units={len(lpt_units)} | chunks={pm['planned_chunks_total']} "
        f"(L3 cached={pm['cached_chunks_total']}, macro_cached={pm['macro_cached_recipes_total']})",
        flush=True,
    )

    if args.dry_run:
        stages = policy.plan_pools(
            lpt_units,
            topo,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            enable_calibration=not args.no_latency_calibration,
            calibration_factory=plan.calibration_factory,
        )
        for st in stages:
            print(
                f"  [STAGE] {st.stage_id:20s} units={len(st.units):3d} slots={st.pool_spec.target_slots} "
                f"smt={st.pool_spec.allow_smt} excl={st.exclusive_stage}",
                flush=True,
            )
            ordered = sorted(st.units, key=lambda x: policy.sort_key(x, st))
            for i, u in enumerate(ordered[:40], 1):
                ex = " [EXCL-RSS]" if u.exclusive_rss else ""
                print(
                    f"    [{i:3d}] {u.unit_id:54s} cores={u.req_cores} ram={u.est_ram_gib:4.2f}GiB "
                    f"est={u.est_wall_s:6.1f}s{ex}",
                    flush=True,
                )
            if len(ordered) > 40:
                print(f"    ... ({len(ordered) - 40} more work units)", flush=True)
        print(f"\n=== DRY-RUN COMPLETE ({len(lpt_units)} units planned for suite '{args.suite}') ===", flush=True)
        return 0

    failures: list[tuple[str, str]] = []
    macro_replay_jobs = pm["macro_replay_jobs"]
    if macro_replay_jobs:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(8, max(1, len(macro_replay_jobs)))
        ) as rex:
            futs = [
                rex.submit(pm["run_single_macro_replay"], jk, rmap, hmeta)
                for jk, rmap, hmeta in macro_replay_jobs
            ]
            for fut in concurrent.futures.as_completed(futs):
                jk, ok_r, msg_r = fut.result()
                if not ok_r:
                    failures.append((jk, msg_r))
                    print(f"  [MACRO-REPLAY FAIL] {jk}: {msg_r}", file=sys.stderr, flush=True)
                else:
                    print(f"  [MACRO-REPLAY OK]   {jk:42s} {msg_r}", flush=True)

    report_meta_by_solver: dict[str, dict[str, Any]] = {}
    if lpt_units:
        def on_done(res, done_n: int, tot_n: int) -> None:
            mark = "OK" if res.ok else "FAIL"
            print(
                f"  [{done_n:3d}/{tot_n}] [{mark}] {res.unit.unit_id:52s} "
                f"({res.elapsed_s:6.1f}s) {res.message}",
                flush=True,
            )
            if not res.ok:
                failures.append((res.unit.unit_id, res.message))

        def on_stage_start(st, cp) -> None:
            print(
                f"[STAGE] {st.stage_id} | units={len(st.units)} | slots={cp.capacity} "
                f"(smt={cp.allow_smt}, cores={cp.managed_cores}, control={cp.control_cores})",
                flush=True,
            )

        def wp_factory(cp, ctrl) -> PersistentWorkerPool | None:
            if args.no_worker_pool:
                return None
            return PersistentWorkerPool(
                RUNNER,
                BASE,
                base_env,
                runner_pin_cores=ctrl,
                max_idle_workers=max(4, min(12, cp.capacity)),
            )

        summary = run_with_policy(
            policy=policy,
            units=lpt_units,
            topo=topo,
            execute_fn=plan.execute_fn,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            enable_calibration=not args.no_latency_calibration,
            calibration_factory=plan.calibration_factory,
            on_complete=on_done,
            on_stage_start=on_stage_start,
            worker_pool_factory=wp_factory,
            no_pin=args.no_pin,
        )
        report_meta_by_solver = summary.report_meta_by_solver
        if not summary.calibration.ok:
            for mm in summary.calibration.bit_mismatches:
                print(f"[CALIB-MISMATCH] {mm}", file=sys.stderr, flush=True)
                failures.append(("calibration", mm))

    for gkey, st in pm["job_states"].items():
        sid = st["job"].spec.solver_id
        ok_a, msg_a = pm["assemble_one_job"](
            gkey, report_meta_by_solver.get(sid), elapsed_ref_t0=t0
        )
        if ok_a:
            print(msg_a, flush=True)
        elif not st["failed"]:
            failures.append((gkey, msg_a))

    if failures:
        for k, msg in failures:
            print(f"[FAIL] {k}: {msg}", file=sys.stderr, flush=True)
        return 1

    print(
        f"\n=== SUITE '{args.suite}' COMPLETE ({total_jobs} jobs in {time.monotonic() - t0:.1f}s) ===",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
