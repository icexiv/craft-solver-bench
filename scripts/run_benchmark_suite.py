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
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, replace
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
    DEFAULT_INTERACTIVE_RAM_GIB,
    CorePoolAllocator,
    HostCpuTopology,
    default_safe_max_cores,
    format_core_list,
    pin_self_to_cores,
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
        raphael_backload_mib = min(6144, max(1024, int(max_ram_gib * 1024 * 0.35)))
        raphael_optimal_mib = min(8192, max(1024, int(max_ram_gib * 1024 * 0.50)))

    specs = [
        # Wave A: Fast & Low-RAM solvers (9)
        SolverSpec(
            solver_id="icexiv-pure-rl",
            solver_label="icexiv craft-rl-v1 (Pure RL)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine pure-rl --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1.icxv')}"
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
            isolate_per_recipe=True,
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
            solver_label="icexiv craft-rl-v1 (SH-Det 20ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine sh-det --budget-ms 20 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1.icxv')}"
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
            solver_label="icexiv craft-rl-v1 (SH-Det 50ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine sh-det --budget-ms 50 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1.icxv')}"
            ),
            wave="C2",
            budget_ms=50,
            threads=1,
            n_shards=12,
            shard_workers=12,
        ),
        SolverSpec(
            solver_id="icexiv-puct-20ms",
            solver_label="icexiv craft-rl-v1 (PUCT 20ms)",
            solver_cmd=(
                f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} "
                f"--engine puct --budget-ms 20 --weights {qpath('solvers/icexiv-craft/weights/craft-rl-v1.icxv')}"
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
        # Wave A: CraftZero v2 Pure Net (sims=0, Mode::Pure, 1T, ~20 MiB RSS)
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
    pin_cores: list[int] | None = None,
    runner_pin_cores: list[int] | None = None,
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
    if spec.max_sims is not None:
        cmd.extend(["--max-sims", str(spec.max_sims)])
    if pin_cores:
        cmd.extend(["--pin-cores", format_core_list(pin_cores)])
    if runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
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


def _scale_wave_jobs(
    wave_code: str,
    jobs: list[PlannedJob],
    *,
    max_cores: int,
    max_ram_gib: float,
) -> tuple[int, list[PlannedJob]]:
    """Compute safe (wave_concurrency, scaled_jobs) respecting --max-cores and --max-ram-gib."""
    if not jobs:
        return 1, []

    if wave_code == "A":
        by_cpu = max(1, max_cores // 4) if max_cores >= 8 else max(1, max_cores // 2)
        by_ram = max(1, int(max_ram_gib // 1.0))
        conc = max(1, min(6, len(jobs), by_cpu, by_ram))
        return conc, jobs

    if wave_code == "B1":
        conc = 2 if (len(jobs) >= 2 and max_cores >= 8 and max_ram_gib >= 12.0) else 1
        return conc, jobs

    if wave_code == "B2":
        return 1, jobs

    if wave_code in ("C1", "C2"):
        conc = 2 if (len(jobs) >= 2 and max_cores >= 8) else 1
        cores_per_job = max(1, max_cores // conc)
        scaled = [
            replace(
                j,
                n_shards=max(1, min(j.n_shards, cores_per_job)),
                shard_workers=max(1, min(j.shard_workers, cores_per_job)),
            )
            for j in jobs
        ]
        return conc, scaled

    if wave_code == "C3":
        if max_cores >= 24 and max_ram_gib >= 6.0 and len(jobs) >= 2:
            return 2, jobs
        conc = 2 if (len(jobs) >= 2 and max_cores >= 6 and max_ram_gib >= 4.0) else 1
        cores_per_job = max(1, max_cores // conc)
        ram_per_job = max(0.5, (max_ram_gib * 0.75) / conc)
        scaled = []
        for j in jobs:
            by_cpu = max(1, cores_per_job // max(1, j.spec.threads))
            by_ram = max(1, int(ram_per_job / 0.35))
            n = max(1, min(j.n_shards, by_cpu, by_ram))
            scaled.append(replace(j, n_shards=n, shard_workers=n))
        return conc, scaled

    if wave_code == "D":
        # Table-free CraftZero v2 peak RSS is <0.30 GiB per 1T shard
        by_ram = max(1, int(max_ram_gib // 0.40))
        scaled = []
        for j in jobs:
            by_cpu = max(1, max_cores // max(1, j.spec.threads))
            n = max(1, min(j.n_shards, by_cpu, by_ram))
            scaled.append(replace(j, n_shards=n, shard_workers=n))
        return 1, scaled

    return 1, jobs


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
        return _scale_wave_jobs(wave_code, jobs, max_cores=max_cores, max_ram_gib=max_ram_gib)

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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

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

    only_filter = (
        {tok.strip() for tok in args.only.split(",") if tok.strip()}
        if args.only
        else None
    )
    episodes_expert = (
        args.episodes_expert
        if args.episodes_expert is not None
        else 200
    )

    out_dir, shard_dir, log_dir, waves = build_suite_waves(
        args.suite,
        only_filter,
        args.orb_model,
        max_cores=args.max_cores,
        max_ram_gib=args.max_ram_gib,
        raphael_memory_limit_mib=args.raphael_memory_limit_mib,
        out_dir_override=args.out_dir,
    )
    total_jobs = sum(len(jobs) for _, _, jobs in waves)
    if total_jobs == 0:
        print(f"No jobs selected for suite '{args.suite}' (only={args.only}).", flush=True)
        return 0

    print(
        f"=== Suite '{args.suite}' | jobs={total_jobs} | recipes={len(ALL_IDS)} "
        f"| episodes={args.episodes_normal}/{episodes_expert} | max_steps={args.max_steps} "
        f"| budget={args.max_cores}C/{args.max_ram_gib:.1f}GiB "
        f"| env_salt={args.env_salt} (0x{args.env_salt:016x}) | out={out_dir} "
        f"{'| DRY-RUN' if args.dry_run else ''} ===",
        flush=True,
    )

    if not args.dry_run:
        preflight_check_executables(waves)
        out_dir.mkdir(parents=True, exist_ok=True)
        shard_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)

    core_pool = None if args.no_pin else CorePoolAllocator(max_cores=args.max_cores, topo=HostCpuTopology.detect())
    if core_pool is not None and not args.dry_run:
        if core_pool.control_logical_cpus:
            pin_self_to_cores(core_pool.control_logical_cpus)
        else:
            print(
                "[WARN] core_pool has no dedicated control cores (e.g. 16P full pool); "
                "skipping scheduler/runner control-core pinning.",
                flush=True,
            )
    t0 = time.monotonic()
    for wave_name, concurrency, jobs in waves:
        run_wave_jobs(
            wave_name,
            jobs,
            max_concurrent_jobs=concurrency,
            suite=args.suite,
            shard_dir=shard_dir,
            log_dir=log_dir,
            episodes_normal=args.episodes_normal,
            episodes_expert=episodes_expert,
            max_steps=args.max_steps,
            env_salt=args.env_salt,
            profile=args.profile,
            force=args.force,
            dry_run=args.dry_run,
            full_community=args.full_community,
            force_rerun_waterway200=args.force_rerun_waterway200,
            core_pool=core_pool,
        )

    if args.dry_run:
        print(f"\n=== DRY-RUN COMPLETE ({total_jobs} jobs planned for suite '{args.suite}') ===", flush=True)
    else:
        print(
            f"\n=== SUITE '{args.suite}' COMPLETE ({total_jobs} jobs in {time.monotonic() - t0:.1f}s) ===",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
