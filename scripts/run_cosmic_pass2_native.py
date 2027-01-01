#!/usr/bin/env python3
"""
Orchestrate Cosmic Exploration Pass 2: native Protocol v2 mission-aware online evaluation.

Runs `bench-runner --mode mission --mission-policy native` against
`dataset/cosmic_missions_7x.json` for native Protocol v2 solvers (currently the
`icexiv-craft` native mission planner variants), reusing `bench_scheduler.py`
for CCD-aware physical-core pinning (`--pin-cores`, no SMT) and global resource budgeting.

Default outputs land in (ignored by .gitignore):
  results/cosmic_mission/<profile>/<timing>/native/<solver_id>.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_scheduler import (  # noqa: E402
    BASE,
    CACHE_FORMAT_VERSION,
    DEFAULT_CACHE_ROOT,
    DEFAULT_INTERACTIVE_RAM_GIB,
    CaseCache,
    ContentHasher,
    CorePoolAllocator,
    HostCpuTopology,
    LptScheduler,
    ScheduleProfile,
    SuiteDagPlan,
    WorkUnit,
    add_scheduler_args,
    default_safe_max_cores,
    format_core_list,
    get_policy,
    pin_self_to_cores,
    resolve_effective_no_pin,
    run_with_policy,
)
from run_cosmic_mission_suite import (  # noqa: E402
    DEFAULT_ENV_SALT,
    DEFAULT_MAX_STEPS,
    DEFAULT_PROFILES,
    DEFAULT_TIMINGS,
    MISSION_DATASET,
    PROFILE_SETS,
    RUNNER,
    VALID_PROFILES,
    VALID_TIMINGS,
    parse_csv_choices,
    parse_env_salt,
    qpath,
)

DEFAULT_OUT_DIR = BASE / "results/cosmic_mission"
_MISSION_CHUNK_AUX_KEYS = ("chunk_episode_range", "raw_step_reported_ms", "raw_step_runner_ms")


def _rust_percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    raw = (len(sorted_vals) - 1) * max(0.0, min(1.0, p))
    idx = int(raw + 0.5)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


def _strip_mission_aux(m: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in m.items() if k not in _MISSION_CHUNK_AUX_KEYS}


def merge_mission_chunks(
    mission_entry: dict[str, Any],
    chunks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Losslessly merge episode-range chunks of one mission matching `runner/src/mission/engine.rs`."""
    if len(chunks) == 1:
        return _strip_mission_aux(chunks[0])

    ordered = sorted(chunks, key=lambda c: (c.get("chunk_episode_range") or [0, 0])[0])
    if any(not c.get("supported") for c in ordered):
        unsup = next(c for c in ordered if not c.get("supported"))
        return _strip_mission_aux(unsup)

    episodes: list[dict[str, Any]] = []
    for c in ordered:
        episodes.extend(c.get("episodes") or [])
    episodes.sort(key=lambda e: int(e.get("episode_idx") or 0))

    n = len(episodes)
    nf = float(max(1, n))

    def is_gold(r: str | None) -> bool:
        return r == "gold"

    def is_silver_or_better(r: str | None) -> bool:
        return r in ("gold", "silver")

    def is_bronze_or_better(r: str | None) -> bool:
        return r in ("gold", "silver", "bronze")

    gold_rate = sum(1 for e in episodes if is_gold(e.get("rank"))) / nf
    silver_or_better_rate = sum(1 for e in episodes if is_silver_or_better(e.get("rank"))) / nf
    bronze_or_better_rate = sum(1 for e in episodes if is_bronze_or_better(e.get("rank"))) / nf
    mission_completion_rate = sum(1 for e in episodes if e.get("mission_completed")) / nf
    mission_fail_rate = sum(1 for e in episodes if not e.get("mission_completed")) / nf
    first_round_gold_rate = sum(1 for e in episodes if e.get("first_round_gold")) / nf
    spare_recovery_gold_rate = sum(1 for e in episodes if e.get("spare_recovery_gold")) / nf
    mean_mission_score = sum(float(e.get("mission_score") or 0) for e in episodes) / nf
    rt_score_mean = sum(float(e.get("realtime_adjusted_mission_score") or 0) for e in episodes) / nf
    stage1_clear_rate = sum(1 for e in episodes if e.get("stage1_cleared")) / nf
    stage2_clear_rate = sum(1 for e in episodes if e.get("stage2_cleared")) / nf
    mean_time_unlocked = sum(float(e.get("total_time_unlocked_sec") or 0) for e in episodes) / nf
    mean_charges_unlocked = sum(float(e.get("total_charges_unlocked") or 0) for e in episodes) / nf
    intermediate_block_rate = sum(1 for e in episodes if e.get("blocked_at_intermediate")) / nf
    out_of_supply_rate = sum(1 for e in episodes if e.get("outcome") == "out_of_supply") / nf
    all_max_quality_rate = sum(1 for e in episodes if e.get("all_max_quality")) / nf
    attempted_crafts_mean = sum(float(e.get("attempted_crafts") or 0) for e in episodes) / nf
    completed_crafts_mean = sum(float(e.get("completed_crafts") or 0) for e in episodes) / nf
    total_completed_crafts_mean = sum(float(e.get("total_completed_crafts") or 0) for e in episodes) / nf
    max_quality_crafts_mean = sum(float(e.get("max_quality_crafts") or 0) for e in episodes) / nf
    cum_q_sum_mean = sum(float(e.get("cumulative_quality_ratio_sum") or 0.0) for e in episodes) / nf
    final_mean_q = (
        sum(
            (float(e.get("cumulative_quality_ratio_sum") or 0.0) / float(e["completed_crafts"]))
            if int(e.get("completed_crafts") or 0) > 0
            else 0.0
            for e in episodes
        )
        / nf
    )

    max_idx = max((len(e.get("crafts") or []) for e in episodes), default=0)
    per_craft_mq: list[float] = []
    per_craft_spent: list[float] = []
    for idx in range(max_idx):
        cnt = 0
        mq = 0
        spent_sum = 0.0
        for e in episodes:
            crafts = e.get("crafts") or []
            if idx < len(crafts):
                a = crafts[idx]
                cnt += 1
                if a.get("max_quality_reached"):
                    mq += 1
                spent_sum += float(a.get("duty_charges_spent") or 0)
        denom = float(max(1, cnt))
        per_craft_mq.append(mq / denom)
        per_craft_spent.append(spent_sum / denom)

    per_recipe_stats: list[dict[str, Any]] = []
    for rec in mission_entry.get("recipes") or []:
        rid = int(rec["recipe_id"])
        role = rec["role"]
        attempts = 0
        completions = 0
        max_q_hits = 0
        q_ratio_sum = 0.0
        spent_sum = 0.0
        ep_reaching = 0
        for e in episodes:
            reached = False
            for a in e.get("crafts") or []:
                if int(a.get("recipe_id") or 0) == rid and a.get("role") == role:
                    reached = True
                    attempts += 1
                    if a.get("in_game_completed"):
                        completions += 1
                    if a.get("max_quality_reached"):
                        max_q_hits += 1
                    q_ratio_sum += float(a.get("quality_ratio") or 0.0)
                    spent_sum += float(a.get("duty_charges_spent") or 0)
            if reached:
                ep_reaching += 1
        att_denom = float(max(1, attempts))
        per_recipe_stats.append(
            {
                "recipe_id": rid,
                "role": role,
                "attempts": attempts,
                "completions": completions,
                "arrival_rate": ep_reaching / nf,
                "completion_rate": (completions / att_denom) if attempts > 0 else 0.0,
                "max_quality_rate": (max_q_hits / att_denom) if attempts > 0 else 0.0,
                "mean_quality_ratio": (q_ratio_sum / att_denom) if attempts > 0 else 0.0,
                "mean_duty_charges_spent": (spent_sum / att_denom) if attempts > 0 else 0.0,
            }
        )

    duty_spent_mean = sum(float(e.get("duty_charges_spent") or 0) for e in episodes) / nf
    duty_wasted_mean = sum(float(e.get("duty_charges_wasted") or 0) for e in episodes) / nf
    supply_consumed_mean = sum(float(e.get("supply_consumed") or 0) for e in episodes) / nf
    to_aborted_mean = sum(float(e.get("timeout_aborted_crafts") or 0) for e in episodes) / nf
    to_abort_rate = sum(1 for e in episodes if int(e.get("timeout_aborted_crafts") or 0) > 0) / nf
    mean_elapsed = sum(float(e.get("mission_elapsed_sec") or 0.0) for e in episodes) / nf

    tot_att = 0
    tot_sim_sec = 0.0
    tot_steps = 0
    tot_macro_skip = 0
    tot_macro_skip_duty = 0
    illegal_count = 0
    timeout_count = 0
    max_steps_hits = 0
    for e in episodes:
        for a in e.get("crafts") or []:
            tot_att += 1
            tot_sim_sec += float(a.get("craft_sim_seconds") or 0.0)
            tot_steps += int(a.get("steps") or 0)
            tot_macro_skip += int(a.get("macro_skipped") or 0)
            tot_macro_skip_duty += int(a.get("macro_skipped_duty_actions") or 0)
            if a.get("illegal"):
                illegal_count += 1
            if a.get("timeout"):
                timeout_count += 1
            if a.get("max_steps_hit"):
                max_steps_hits += 1
    att_f = float(max(1, tot_att))

    raw_rep: list[float] = []
    raw_run: list[float] = []
    for c in ordered:
        raw_rep.extend(float(x) for x in (c.get("raw_step_reported_ms") or []))
        raw_run.extend(float(x) for x in (c.get("raw_step_runner_ms") or []))
    if raw_rep:
        step_ms_mean = sum(raw_rep) / len(raw_rep)
    else:
        step_ms_mean = sum(float(c.get("step_ms_mean") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf
    if raw_run:
        raw_run.sort()
        runner_mean_step_ms = sum(raw_run) / len(raw_run)
        runner_step_ms_p50 = _rust_percentile(raw_run, 0.50)
        runner_step_ms_p95 = _rust_percentile(raw_run, 0.95)
    else:
        runner_mean_step_ms = sum(float(c.get("runner_mean_step_ms") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf
        runner_step_ms_p50 = sum(float(c.get("runner_step_ms_p50") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf
        runner_step_ms_p95 = sum(float(c.get("runner_step_ms_p95") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf

    illegal_events: list[dict[str, Any]] = []
    for c in ordered:
        for ev in c.get("illegal_events") or []:
            if len(illegal_events) < 50:
                illegal_events.append(ev)

    merged = _strip_mission_aux(ordered[0])
    merged.update(
        {
            "episodes_run": n,
            "gold_rate": gold_rate,
            "silver_or_better_rate": silver_or_better_rate,
            "bronze_or_better_rate": bronze_or_better_rate,
            "mission_fail_rate": mission_fail_rate,
            "first_round_gold_rate": first_round_gold_rate,
            "spare_recovery_gold_rate": spare_recovery_gold_rate,
            "mean_mission_score": mean_mission_score,
            "realtime_adjusted_mission_score_mean": rt_score_mean,
            "stage1_clear_rate": stage1_clear_rate,
            "stage2_clear_rate": stage2_clear_rate,
            "mean_total_time_unlocked_sec": mean_time_unlocked,
            "mean_total_charges_unlocked": mean_charges_unlocked,
            "mission_completion_rate": mission_completion_rate,
            "intermediate_block_rate": intermediate_block_rate,
            "out_of_supply_rate": out_of_supply_rate,
            "all_max_quality_rate": all_max_quality_rate,
            "attempted_crafts_mean": attempted_crafts_mean,
            "completed_crafts_mean": completed_crafts_mean,
            "total_completed_crafts_mean": total_completed_crafts_mean,
            "max_quality_crafts_mean": max_quality_crafts_mean,
            "cumulative_quality_ratio_sum_mean": cum_q_sum_mean,
            "final_mean_quality_ratio": final_mean_q,
            "per_craft_max_quality_rates": per_craft_mq,
            "per_craft_duty_charges_spent_mean": per_craft_spent,
            "per_recipe_stats": per_recipe_stats,
            "duty_charges_spent_mean": duty_spent_mean,
            "duty_charges_wasted_mean": duty_wasted_mean,
            "supply_consumed_mean": supply_consumed_mean,
            "timeout_aborted_crafts_mean": to_aborted_mean,
            "timeout_abort_rate": to_abort_rate,
            "mean_mission_elapsed_sec": mean_elapsed,
            "mean_craft_sim_seconds": (tot_sim_sec / att_f) if tot_att > 0 else 0.0,
            "mean_craft_steps": (tot_steps / att_f) if tot_att > 0 else 0.0,
            "gcd_overrun_seconds_mean": sum(float(e.get("gcd_overrun_seconds") or 0.0) for e in episodes) / nf,
            "realtime_adjusted_completed_crafts_mean": sum(float(e.get("realtime_adjusted_completed_crafts") or 0) for e in episodes) / nf,
            "realtime_adjusted_max_quality_crafts_mean": sum(float(e.get("realtime_adjusted_max_quality_crafts") or 0) for e in episodes) / nf,
            "realtime_adjusted_quality_sum_mean": sum(float(e.get("realtime_adjusted_quality_sum") or 0.0) for e in episodes) / nf,
            "step_ms_mean": step_ms_mean,
            "runner_mean_step_ms": runner_mean_step_ms,
            "runner_step_ms_p50": runner_step_ms_p50,
            "runner_step_ms_p95": runner_step_ms_p95,
            "macro_cache_hits": sum(int(c.get("macro_cache_hits") or 0) for c in ordered),
            "macro_cache_misses": sum(int(c.get("macro_cache_misses") or 0) for c in ordered),
            "macro_skipped_actions_mean": (tot_macro_skip / att_f) if tot_att > 0 else 0.0,
            "macro_skipped_duty_actions_mean": (tot_macro_skip_duty / att_f) if tot_att > 0 else 0.0,
            "illegal_count": illegal_count,
            "illegal_events": illegal_events,
            "timeout_count": timeout_count,
            "max_steps_hits": max_steps_hits,
            "peak_rss_mib": max((float(c.get("peak_rss_mib") or 0.0) for c in ordered), default=0.0),
            "cpu_core_ms_per_mission": sum(float(c.get("cpu_core_ms_per_mission") or 0.0) for c in ordered),
            "cpu_pct": sum(float(c.get("cpu_pct") or 0.0) * int(c.get("episodes_run") or 0) for c in ordered) / nf,
            "max_threads": max((int(c.get("max_threads") or 0) for c in ordered), default=0),
            "episodes": episodes,
        }
    )
    return merged


def summarize_mission_group(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Mirror `runner/src/mission/engine.rs::summarize_group` exactly."""
    mc = len(items)
    sup = [m for m in items if m.get("supported")]
    sc = len(sup)
    uc = mc - sc
    sf = float(max(1, sc))
    std_sup = [m for m in sup if m.get("mission_type") != "score_timed_3stage"]
    timed_sup = [m for m in sup if m.get("mission_type") == "score_timed_3stage"]

    def mean_of(key: str) -> float:
        return (sum(float(m.get(key) or 0.0) for m in sup) / sf) if sc > 0 else 0.0

    def mean_sub(subset: list[dict[str, Any]], key: str) -> float:
        return (sum(float(m.get(key) or 0.0) for m in subset) / len(subset)) if subset else 0.0

    return {
        "mission_count": mc,
        "supported_count": sc,
        "unsupported_count": uc,
        "mean_mission_completion_rate": mean_of("mission_completion_rate"),
        "mean_mission_fail_rate": mean_of("mission_fail_rate"),
        "mean_gold_rate": mean_sub(std_sup, "gold_rate"),
        "mean_silver_or_better_rate": mean_sub(std_sup, "silver_or_better_rate"),
        "mean_bronze_or_better_rate": mean_sub(std_sup, "bronze_or_better_rate"),
        "mean_mission_score": mean_of("mean_mission_score"),
        "mean_realtime_adjusted_mission_score": mean_of("realtime_adjusted_mission_score_mean"),
        "mean_stage1_clear_rate": mean_sub(timed_sup, "stage1_clear_rate"),
        "mean_stage2_clear_rate": mean_sub(timed_sup, "stage2_clear_rate"),
        "mean_intermediate_block_rate": mean_of("intermediate_block_rate"),
        "mean_all_max_quality_rate": mean_of("all_max_quality_rate"),
        "mean_completed_crafts": mean_of("completed_crafts_mean"),
        "mean_max_quality_crafts": mean_of("max_quality_crafts_mean"),
        "mean_cumulative_quality_ratio_sum": mean_of("cumulative_quality_ratio_sum_mean"),
        "mean_timeout_abort_rate": mean_of("timeout_abort_rate"),
        "mean_duty_charges_wasted": mean_of("duty_charges_wasted_mean"),
        "mean_gcd_overrun_seconds": mean_of("gcd_overrun_seconds_mean"),
        "mean_realtime_adjusted_completed_crafts": mean_of("realtime_adjusted_completed_crafts_mean"),
        "mean_realtime_adjusted_max_quality_crafts": mean_of("realtime_adjusted_max_quality_crafts_mean"),
        "mean_realtime_adjusted_quality_sum": mean_of("realtime_adjusted_quality_sum_mean"),
        "max_peak_rss_mib": max((float(m.get("peak_rss_mib") or 0.0) for m in items), default=0.0),
        "total_cpu_core_ms": sum(float(m.get("cpu_core_ms_per_mission") or 0.0) for m in items),
        "max_threads": max((int(m.get("max_threads") or 0) for m in items), default=0),
    }


def assemble_mission_report(
    base_meta: dict[str, Any],
    per_mission: list[dict[str, Any]],
    total_wall_ms: float,
    only_missions: list[str] | None,
) -> dict[str, Any]:
    by_cat: dict[str, list[dict[str, Any]]] = {}
    by_type: dict[str, list[dict[str, Any]]] = {}
    for m in per_mission:
        by_cat.setdefault(m["category"], []).append(m)
        by_type.setdefault(m["mission_type"], []).append(m)

    meta = dict(base_meta)
    meta["only_missions"] = only_missions
    meta["total_wall_ms"] = round(total_wall_ms, 3)
    meta["global_peak_rss_mib"] = max((float(m.get("peak_rss_mib") or 0.0) for m in per_mission), default=0.0)
    meta["total_cpu_core_ms"] = sum(float(m.get("cpu_core_ms_per_mission") or 0.0) for m in per_mission)
    meta["total_cpu_core_hours"] = meta["total_cpu_core_ms"] / 3_600_000.0

    return {
        "meta": meta,
        "summary": {
            "overall": summarize_mission_group(per_mission),
            "by_category": {k: summarize_mission_group(v) for k, v in sorted(by_cat.items())},
            "by_mission_type": {k: summarize_mission_group(v) for k, v in sorted(by_type.items())},
        },
        "per_mission": per_mission,
    }


@dataclass(frozen=True)
class NativeSolverSpec:
    solver_id: str
    solver_label: str
    solver_cmd: str
    budget_ms: int = 20
    threads: int = 1
    est_ram_gib: float = 0.25
    est_unit_sec_per_ep: float = 1.5
    prepare_timeout_ms: int = 90000
    step_timeout_grace_ms: int = 3000


def build_native_v2_catalog(
    *,
    mission_strategy: str = "all",
    time_budget_aware: bool = False,
) -> dict[str, NativeSolverSpec]:
    _ = time_budget_aware  # upstream icexiv-craft Cosmic scheduling is strictly timeless
    adapter_bin = qpath("adapters/icexiv-craft/target/release/adapter-icexiv")
    weights = qpath("solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv")
    dualbox_flags = "--mission-context --mission-strategy dualbox"
    cap1_flags = "--mission-context --mission-strategy cap1-litas1"

    dualbox_specs = [
        NativeSolverSpec(
            solver_id="icexiv-pure-rl-native-v2",
            solver_label="icexiv craft-rl-v1-1231 (Pure RL · DualBox)",
            solver_cmd=f"{adapter_bin} --engine pure-rl --weights {weights} {dualbox_flags}",
            budget_ms=10,
            threads=1,
            est_ram_gib=0.20,
            est_unit_sec_per_ep=0.5,
        ),
        NativeSolverSpec(
            solver_id="icexiv-puct-20ms-native-v2",
            solver_label="icexiv craft-rl-v1-1231 (PUCT 20ms · DualBox)",
            solver_cmd=f"{adapter_bin} --engine puct --budget-ms 20 --weights {weights} {dualbox_flags}",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=5.0,
        ),
        NativeSolverSpec(
            solver_id="icexiv-sh-det-20ms-native-v2",
            solver_label="icexiv craft-rl-v1-1231 (SH-Det 20ms · DualBox)",
            solver_cmd=f"{adapter_bin} --engine sh-det --budget-ms 20 --weights {weights} {dualbox_flags}",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=5.0,
        ),
        NativeSolverSpec(
            solver_id="icexiv-sh-det-50ms-native-v2",
            solver_label="icexiv craft-rl-v1-1231 (SH-Det 50ms · DualBox)",
            solver_cmd=f"{adapter_bin} --engine sh-det --budget-ms 50 --weights {weights} {dualbox_flags}",
            budget_ms=50,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=11.0,
        ),
    ]
    cap1_specs = [
        NativeSolverSpec(
            solver_id="icexiv-puct-20ms-cap1-litas1",
            solver_label="icexiv craft-rl-v1-1231 (PUCT 20ms · cap1-litas1)",
            solver_cmd=f"{adapter_bin} --engine puct --budget-ms 20 --weights {weights} {cap1_flags}",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=5.0,
        ),
        NativeSolverSpec(
            solver_id="icexiv-pure-rl-cap1-litas1",
            solver_label="icexiv craft-rl-v1-1231 (Pure RL · cap1-litas1)",
            solver_cmd=f"{adapter_bin} --engine pure-rl --weights {weights} {cap1_flags}",
            budget_ms=10,
            threads=1,
            est_ram_gib=0.20,
            est_unit_sec_per_ep=0.5,
        ),
    ]

    if mission_strategy == "dualbox":
        specs = dualbox_specs
    elif mission_strategy == "cap1-litas1":
        specs = cap1_specs
    else:
        specs = dualbox_specs + cap1_specs
    return {s.solver_id: s for s in specs}


def parse_args() -> argparse.Namespace:
    topo = HostCpuTopology.detect()
    p = argparse.ArgumentParser(
        description="Run Cosmic Exploration Pass 2 native Protocol v2 mission benchmarks (task-level + L3 cache)."
    )
    p.add_argument(
        "--solvers",
        "--only-solvers",
        dest="solvers",
        default=None,
        help="Comma-separated native solver IDs (default: all 6 upstream DualBox + cap1-litas1 configs)",
    )
    p.add_argument("--list-solvers", action="store_true", help="List available native v2 solver IDs and exit")
    p.add_argument(
        "--profile-set",
        choices=tuple(PROFILE_SETS.keys()),
        default=None,
        help="Named gear profile suite: core3, core4, res4_8, dopt_12, or full16.",
    )
    p.add_argument(
        "--profiles",
        default=None,
        help=f"Comma-separated gear profiles (overrides --profile-set; default: {','.join(DEFAULT_PROFILES)})",
    )
    p.add_argument(
        "--timings",
        default=",".join(DEFAULT_TIMINGS),
        help=f"Comma-separated timing models (default: {','.join(DEFAULT_TIMINGS)})",
    )
    p.add_argument("--episodes", type=int, default=30, help="Mission episodes per mission (default: 30)")
    p.add_argument(
        "--timed3-chunk-episodes",
        type=int,
        default=15,
        help="Episode chunk size for 3-stage timed missions U1395/U1396/U1397 (default: 15 -> 2x15; 0 disables).",
    )
    p.add_argument("--seed", type=int, default=42, help="Base RNG seed (default: 42)")
    p.add_argument(
        "--env-salt",
        default=f"0x{DEFAULT_ENV_SALT:016x}",
        help=f"64-bit environment RNG salt (default: 0x{DEFAULT_ENV_SALT:016x})",
    )
    p.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="Max steps per craft (default: 250)")
    p.add_argument(
        "--only-missions",
        default=None,
        help="Optional comma-separated mission filter (id, U-tag, or numeric mission_id)",
    )
    p.add_argument(
        "--mission-strategy",
        default="all",
        choices=("all", "dualbox", "cap1-litas1"),
        help="Subset of upstream Cosmic modes to include: all (4 DualBox + 2 cap1-litas1), dualbox, or cap1-litas1 (default: all)",
    )
    p.add_argument(
        "--no-time-budget-aware",
        action="store_true",
        help="Deprecated no-op retained for CLI compatibility (upstream icexiv-craft Cosmic scheduling is timeless)",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output root directory (default: {DEFAULT_OUT_DIR})",
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_ROOT,
        help=f"L3 content-addressable cache root (default: {DEFAULT_CACHE_ROOT})",
    )
    p.add_argument("--no-cache", action="store_true", help="Disable L3 cosmic_pass2_chunk cache.")
    p.add_argument(
        "--prune-cache-days",
        type=float,
        default=None,
        help="Delete cached files older than N days before running.",
    )
    p.add_argument(
        "--max-cores",
        type=int,
        default=default_safe_max_cores(topo),
        help=f"Physical core budget (default: {default_safe_max_cores(topo)})",
    )
    p.add_argument(
        "--max-ram-gib",
        type=float,
        default=DEFAULT_INTERACTIVE_RAM_GIB,
        help=f"RAM budget in GiB (default: {DEFAULT_INTERACTIVE_RAM_GIB:.1f})",
    )
    p.add_argument("--no-pin", action="store_true", help="Disable child --pin-cores physical affinity")
    p.add_argument(
        "--homogeneous-ccd",
        action="store_true",
        help="Restrict worker core pool to CCD0 only (for homogeneous latency measurements)",
    )
    p.add_argument("--force", action="store_true", help="Re-run even if target JSON or L3 cache already exists")
    p.add_argument("--dry-run", action="store_true", help="Print planned Pass 2 units without executing")
    add_scheduler_args(p)
    return p.parse_args()


def estimate_pass2_mission_weight(mission: dict[str, Any]) -> float:
    """Calibrated per-episode runtime weight by mission structure (zero mission-ID hardcoding).

    Dual-craft chains (`fixed_chain`: intermediate + final, e.g. U1065/U31 with 2 supply boxes
    or U586/U1067 with 1 box) execute 2-4 crafts per episode and were previously underestimated
    by 12.8x under the flat 0.055 weight.
    """
    mtype = str(mission.get("mission_type") or "")
    n_recipes = max(1, len(mission.get("recipes") or []))
    min_supply = min(
        (int(s.get("initial_qty") or 1) for s in (mission.get("supply_items") or [])),
        default=1,
    )
    if mtype == "score_timed_3stage":
        return 1.25
    if mtype == "fixed_chain":
        return 0.65 if min_supply >= 2 else 0.35
    if mtype == "limited_multi_score":
        return 0.32 if min_supply >= 2 else 0.18
    if mtype == "fixed_multi":
        return 0.16
    return 0.25 * n_recipes


def _select_missions(ds: dict[str, Any], only_missions: list[str] | None) -> list[dict[str, Any]]:
    missions = ds.get("missions") or []
    if not only_missions:
        return list(missions)
    out = []
    for m in missions:
        utag = f"U{m['mission_id']}"
        if any(f == m["id"] or f.lower() == utag.lower() or f == str(m["mission_id"]) for f in only_missions):
            out.append(m)
    return out


def compute_pass2_chunk_hash(
    *,
    runner_sha: str,
    spec: NativeSolverSpec,
    norm_args: list[str],
    adapter_sha: str,
    weights_sha: str | None,
    ds: dict[str, Any],
    mission: dict[str, Any],
    profile: str,
    timing: str,
    ep_range: tuple[int, int],
    max_steps: int,
    seed: int,
    env_salt: int,
) -> str:
    profiles_table = ds.get("player_stat_profiles") or {}
    profile_aliases = ds.get("profile_aliases") or {}
    canon_prof = profile_aliases.get(profile, profile)
    sp_map = mission.get("stat_profiles") or {}
    pkey = sp_map.get(canon_prof, sp_map.get(profile, canon_prof))
    key_dict = {
        "cache_format": CACHE_FORMAT_VERSION,
        "suite_kind": "cosmic_pass2_chunk",
        "runner_bin_sha256": runner_sha,
        "solver_id": spec.solver_id,
        "solver_cmd_args": norm_args,
        "adapter_tree_sha256": adapter_sha,
        "model_weights_sha256": weights_sha,
        "threads": spec.threads,
        "budget_ms": spec.budget_ms,
        "profile_key": pkey,
        "crafter": profiles_table.get(pkey) or {},
        "timing_model": timing,
        "timing_params": (ds.get("timing_models") or {}).get(timing) or {},
        "mission_payload": mission,
        "dataset_seed_protocol": ds.get("seed_protocol") or {},
        "episode_range": [ep_range[0], ep_range[1]],
        "max_steps": max_steps,
        "seed": seed,
        "env_salt": hex(env_salt),
    }
    return CaseCache.compute_hash(key_dict)


def probe_pass2_solver_hello(
    spec: NativeSolverSpec,
    *,
    base_env: dict[str, str],
    runner_pin_cores: list[int] | None = None,
) -> dict[str, Any] | None:
    """Probe live adapter `hello` via `bench-runner --probe-hello`."""
    if not RUNNER.is_file():
        return None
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


def plan_pass2_native_dag(
    cfg: argparse.Namespace,
    probed_hello: dict[str, dict[str, Any]],
    cache: CaseCache,
    hasher: ContentHasher,
    *,
    catalog: dict[str, NativeSolverSpec] | None = None,
    profiles: list[str] | None = None,
    timings: list[str] | None = None,
    selected_ids: list[str] | None = None,
    only_missions_list: list[str] | None = None,
    env_salt: int | None = None,
    base_env: dict[str, str] | None = None,
    stop_event: threading.Event | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> SuiteDagPlan:
    """Pure planner returning a SuiteDagPlan for Pass 2 Native (shared with run_unified_suite.py)."""
    if catalog is None:
        catalog = build_native_v2_catalog(
            mission_strategy=getattr(cfg, "mission_strategy", "all"),
            time_budget_aware=False,
        )
    if profiles is None:
        if getattr(cfg, "profiles", None):
            profiles = parse_csv_choices(cfg.profiles, VALID_PROFILES, "--profiles")
        elif getattr(cfg, "profile_set", None):
            profiles = list(PROFILE_SETS[cfg.profile_set])
        else:
            profiles = list(DEFAULT_PROFILES)
    if timings is None:
        timings = parse_csv_choices(
            getattr(cfg, "timings", ",".join(DEFAULT_TIMINGS)), VALID_TIMINGS, "--timings"
        )
    if env_salt is None:
        raw_salt = getattr(cfg, "env_salt", f"0x{DEFAULT_ENV_SALT:016x}")
        env_salt = raw_salt if isinstance(raw_salt, int) else parse_env_salt(str(raw_salt))
    if only_missions_list is None:
        om = getattr(cfg, "only_missions", None)
        only_missions_list = [x.strip() for x in om.split(",") if x.strip()] if om else None
    if selected_ids is None:
        solv_arg = getattr(cfg, "solvers", None)
        if solv_arg:
            selected_ids = [x.strip() for x in solv_arg.split(",") if x.strip()]
            bad = [x for x in selected_ids if x not in catalog]
            if bad:
                raise SystemExit(
                    f"ERROR: unknown native solver(s): {bad}; valid: {list(catalog.keys())}"
                )
        else:
            selected_ids = list(catalog.keys())

    episodes = int(getattr(cfg, "episodes", 30))
    timed3_chunk_episodes = int(getattr(cfg, "timed3_chunk_episodes", 15))
    seed = int(getattr(cfg, "seed", 42))
    max_steps = int(getattr(cfg, "max_steps", DEFAULT_MAX_STEPS))
    out_dir = Path(getattr(cfg, "out_dir", DEFAULT_OUT_DIR))
    no_cache = bool(getattr(cfg, "no_cache", False))
    force = bool(getattr(cfg, "force", False))
    no_pin = resolve_effective_no_pin(
        bool(getattr(cfg, "no_pin", False)),
        prefix="[Pass2 Native]",
    )

    ds = json.loads(MISSION_DATASET.read_text(encoding="utf-8"))
    selected_missions = _select_missions(ds, only_missions_list)
    if not selected_missions:
        raise SystemExit("ERROR: no missions matched --only-missions filter")
    mission_by_id = {m["id"]: m for m in selected_missions}

    runner_sha = hasher.sim_fingerprint(RUNNER)
    solver_fps = {sid: hasher.fingerprint_solver_cmd(catalog[sid].solver_cmd) for sid in selected_ids}
    if base_env is None:
        base_env = os.environ.copy()
        for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
            base_env.pop(k, None)
        base_env["BENCH_ROOT"] = str(BASE)

    report_groups: dict[str, dict[str, Any]] = {}
    units: list[WorkUnit] = []
    skipped_reports = 0
    cached_chunks = 0
    planned_chunks = 0

    for prof in profiles:
        for timing in timings:
            for sid in selected_ids:
                spec = catalog[sid]
                sched_prof = ScheduleProfile.from_hello(probed_hello.get(sid))
                out_path = out_dir / prof / timing / "native" / f"{sid}.json"
                if out_path.is_file() and out_path.stat().st_size > 0 and not force:
                    skipped_reports += 1
                    continue

                gkey = f"{prof}/{timing}/native/{sid}"
                norm_args, adapter_sha, weights_sha = solver_fps[sid]
                chunks_by_mid: dict[str, list[dict[str, Any]]] = {}
                expected_chunks: dict[str, int] = {}
                chunk_hashes: dict[tuple[str, tuple[int, int]], str] = {}

                for m in selected_missions:
                    mid = m["id"]
                    is_timed3 = m.get("mission_type") == "score_timed_3stage"
                    chunk_sz = timed3_chunk_episodes
                    if is_timed3 and chunk_sz > 0 and episodes > chunk_sz:
                        ranges = [
                            (s, min(s + chunk_sz, episodes))
                            for s in range(0, episodes, chunk_sz)
                        ]
                    else:
                        ranges = [(0, episodes)]
                    expected_chunks[mid] = len(ranges)

                    for rng in ranges:
                        planned_chunks += 1
                        h = compute_pass2_chunk_hash(
                            runner_sha=runner_sha,
                            spec=spec,
                            norm_args=norm_args,
                            adapter_sha=adapter_sha,
                            weights_sha=weights_sha,
                            ds=ds,
                            mission=m,
                            profile=prof,
                            timing=timing,
                            ep_range=rng,
                            max_steps=max_steps,
                            seed=seed,
                            env_salt=env_salt,
                        )
                        chunk_hashes[(mid, rng)] = h
                        cached = (
                            cache.get("cosmic_pass2_chunk", sid, h)
                            if (not force and not no_cache)
                            else None
                        )
                        if cached is not None:
                            chunks_by_mid.setdefault(mid, []).append(cached)
                            cached_chunks += 1
                            continue

                        ep_cnt = rng[1] - rng[0]
                        is_ranged = len(ranges) > 1
                        weight = estimate_pass2_mission_weight(m)
                        units.append(
                            WorkUnit(
                                unit_id=f"pass2::{gkey}#U{m['mission_id']}[{rng[0]}..{rng[1]}]",
                                group_key=gkey,
                                solver_id=sid,
                                profile=prof,
                                case_keys=[f"{mid}:{rng[0]}..{rng[1]}"],
                                req_cores=spec.threads,
                                est_ram_gib=max(spec.est_ram_gib, sched_prof.ram_floor_gib),
                                est_wall_s=max(1.0, spec.est_unit_sec_per_ep * ep_cnt * weight),
                                schedule_profile=sched_prof,
                                suite="pass2_native",
                                payload={
                                    "spec": spec,
                                    "profile": prof,
                                    "timing": timing,
                                    "mission_id": mid,
                                    "mission_unit_tag": f"U{m['mission_id']}",
                                    "ep_range": rng if is_ranged else None,
                                    "cache_range": rng,
                                },
                            )
                        )

                report_groups[gkey] = {
                    "spec": spec,
                    "profile": prof,
                    "timing": timing,
                    "out_path": out_path,
                    "mission_ids": [m["id"] for m in selected_missions],
                    "chunks_by_mid": chunks_by_mid,
                    "expected_chunks": expected_chunks,
                    "chunk_hashes": chunk_hashes,
                    "base_meta": None,
                    "total_wall_ms": 0.0,
                    "lock": threading.Lock(),
                    "failed": False,
                }

    _stop = stop_event or threading.Event()
    _procs = active_procs if active_procs is not None else set()
    _plock = procs_lock or threading.Lock()

    def build_calibration_unit(
        solver_id: str,
        solver_units: list[WorkUnit],
        calib_episodes: int,
        calib_recipe: str,
    ) -> WorkUnit | None:
        if not solver_units:
            return None
        rep = max(
            solver_units,
            key=lambda u: (
                1 if u.payload.get("mission_unit_tag") in ("U1396", "U1395", "U1397") else 0,
                u.est_wall_s,
                u.unit_id,
            ),
        )
        ep_end = min(calib_episodes, episodes)
        spec_c: NativeSolverSpec = rep.payload["spec"]
        return WorkUnit(
            unit_id=f"calib1p::pass2::{rep.group_key}#{rep.payload['mission_unit_tag']}[0..{ep_end}]",
            group_key=rep.group_key,
            solver_id=solver_id,
            profile=rep.profile,
            case_keys=[f"{rep.payload['mission_id']}:0..{ep_end}"],
            req_cores=spec_c.threads,
            est_ram_gib=rep.est_ram_gib,
            est_wall_s=max(1.0, rep.est_wall_s * (ep_end / max(1, episodes))),
            exclusive_rss=True,
            schedule_profile=rep.schedule_profile,
            is_calibration=True,
            calibration_meta={
                "target_kind": "mission_native",
                "target_id": rep.payload["mission_id"],
                "episode_range": [0, ep_end],
            },
            suite="pass2_native",
            payload={
                **rep.payload,
                "ep_range": (0, ep_end),
                "is_calibration": True,
            },
        )

    def execute_unit(
        unit: WorkUnit,
        pinned_cores: list[int],
        stage: Any = None,
        _worker_pool: Any = None,
        ctrl_cores: list[int] | None = None,
    ) -> tuple[bool, str, object]:
        if _stop.is_set():
            return False, "cancelled", None
        spec: NativeSolverSpec = unit.payload["spec"]
        prof: str = unit.payload["profile"]
        timing: str = unit.payload["timing"]
        mid: str = unit.payload["mission_id"]
        ep_range: tuple[int, int] | None = unit.payload["ep_range"]
        cache_range: tuple[int, int] = unit.payload["cache_range"]
        g = report_groups[unit.group_key]

        with tempfile.NamedTemporaryFile(
            prefix=f"pass2_unit_{spec.solver_id}_", suffix=".json", delete=False
        ) as tf:
            tmp_path = Path(tf.name)

        grace_ms = (
            max(spec.step_timeout_grace_ms, 5000)
            if (stage is not None and getattr(stage, "latency_contaminated", False))
            else spec.step_timeout_grace_ms
        )
        cmd = [
            str(RUNNER),
            "--mode",
            "mission",
            "--mission-dataset",
            str(MISSION_DATASET),
            "--profile",
            prof,
            "--timing-model",
            timing,
            "--mission-policy",
            "native",
            "--episodes-mission",
            str(episodes),
            "--seed",
            str(seed),
            "--env-salt",
            f"0x{env_salt:016x}",
            "--max-steps",
            str(max_steps),
            "--budget-ms",
            str(spec.budget_ms),
            "--threads",
            str(spec.threads),
            "--prepare-timeout-ms",
            str(spec.prepare_timeout_ms),
            "--step-timeout-grace-ms",
            str(grace_ms),
            "--solver-id",
            spec.solver_id,
            "--solver-label",
            spec.solver_label,
            "--solver-cmd",
            spec.solver_cmd,
            "--only-missions",
            mid,
            "--out",
            str(tmp_path),
        ]
        if ep_range is not None:
            cmd.extend(["--episode-range", f"{ep_range[0]}..{ep_range[1]}"])
        if not no_pin and pinned_cores:
            cmd.extend(["--pin-cores", format_core_list(pinned_cores)])
        if not no_pin and ctrl_cores:
            cmd.extend(["--runner-pin-cores", format_core_list(ctrl_cores)])

        t0 = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE),
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        with _plock:
            _procs.add(proc)
        try:
            _out_b, err_b = proc.communicate()
        finally:
            with _plock:
                _procs.discard(proc)

        dt = time.monotonic() - t0
        try:
            if proc.returncode != 0 or not tmp_path.is_file():
                with g["lock"]:
                    g["failed"] = True
                tail = err_b.decode("utf-8", errors="replace").strip().splitlines()[-5:]
                msg = f"rc={proc.returncode} ({dt:.1f}s): {' | '.join(tail)}"
                print(f"[FAIL]  {unit.unit_id} {msg}", file=sys.stderr, flush=True)
                return False, msg, None

            rep = json.loads(tmp_path.read_text(encoding="utf-8"))
            rep_meta = rep.get("meta") or {}
            m_row = (rep.get("per_mission") or [None])[0]
            if m_row is None:
                if not unit.is_calibration:
                    with g["lock"]:
                        g["failed"] = True
                return False, "empty per_mission", None
            if unit.is_calibration:
                calib_data = {
                    "target_kind": "mission_native",
                    "target_id": mid,
                    "episode_range": list(ep_range) if ep_range else [0, int(m_row.get("episodes_run") or 0)],
                    "isolated_step_ms_p50": float(m_row.get("runner_step_ms_p50") or m_row.get("step_ms_mean") or 0.0),
                    "isolated_step_ms_p95": float(m_row.get("runner_step_ms_p95") or m_row.get("step_ms_mean") or 0.0),
                    "isolated_runner_mean_step_ms": float(m_row.get("runner_mean_step_ms") or m_row.get("step_ms_mean") or 0.0),
                }
                return True, f"calib1p {mid} cores={format_core_list(pinned_cores)}", calib_data
            with g["lock"]:
                if g["base_meta"] is None:
                    g["base_meta"] = rep_meta
                g["total_wall_ms"] += float(rep_meta.get("total_wall_ms") or 0.0)
                g["chunks_by_mid"].setdefault(mid, []).append(m_row)
            h = g["chunk_hashes"].get((mid, cache_range))
            if h is not None and not no_cache:
                cache.put(
                    "cosmic_pass2_chunk",
                    spec.solver_id,
                    h,
                    m_row,
                    cache_meta={"meta": rep_meta, "mission_id": mid, "ep_range": list(cache_range)},
                )
            return True, f"cores={format_core_list(pinned_cores)}", None
        finally:
            tmp_path.unlink(missing_ok=True)

    def assemble_one_group(
        gkey: str,
        scheduler_meta: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        g = report_groups[gkey]
        if g["failed"]:
            return (False, "chunk failure")
        per_mission: list[dict[str, Any]] = []
        missing_m: list[str] = []
        for mid in g["mission_ids"]:
            ch = g["chunks_by_mid"].get(mid) or []
            if len(ch) != g["expected_chunks"][mid]:
                missing_m.append(f"{mid}({len(ch)}/{g['expected_chunks'][mid]})")
                continue
            per_mission.append(merge_mission_chunks(mission_by_id[mid], ch))
        if missing_m:
            return (False, f"incomplete mission chunks: {', '.join(missing_m[:4])}")

        base_meta = g["base_meta"]
        if base_meta is None:
            for (mid, rng), h in g["chunk_hashes"].items():
                cpath = cache.entry_path("cosmic_pass2_chunk", g["spec"].solver_id, h)
                try:
                    cmeta = json.loads(cpath.read_text(encoding="utf-8")).get("cache_meta", {}).get("meta")
                    if isinstance(cmeta, dict):
                        base_meta = dict(cmeta)
                        break
                except (OSError, json.JSONDecodeError):
                    continue
        if base_meta is None:
            return (False, "missing report metadata")

        report = assemble_mission_report(
            base_meta=base_meta,
            per_mission=per_mission,
            total_wall_ms=g["total_wall_ms"],
            only_missions=only_missions_list,
        )
        if scheduler_meta:
            report["meta"].update(scheduler_meta)
        out_path: Path = g["out_path"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
        tmp_out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_out, out_path)
        return (True, str(out_path))

    def finalize_all(
        report_meta_by_solver: dict[str, dict[str, Any]],
        failures: list[tuple[str, str]],
    ) -> int:
        assembled = 0
        for gkey, g in report_groups.items():
            sid = g["spec"].solver_id
            ok_a, msg_a = assemble_one_group(gkey, report_meta_by_solver.get(sid))
            if ok_a:
                assembled += 1
                print(f"[DONE]  {gkey} -> {msg_a}", flush=True)
            else:
                if not g["failed"]:
                    failures.append((gkey, msg_a))
        return assembled

    return SuiteDagPlan(
        suite="pass2_native",
        units=units,
        execute_fn=execute_unit,
        calibration_factory=build_calibration_unit,
        finalize_fn=finalize_all,
        meta={
            "report_groups": report_groups,
            "assemble_one_group": assemble_one_group,
            "profiles": profiles,
            "timings": timings,
            "selected_ids": selected_ids,
            "selected_missions": selected_missions,
            "skipped_reports": skipped_reports,
            "cached_chunks": cached_chunks,
            "planned_chunks": planned_chunks,
        },
    )


def main() -> int:
    args = parse_args()
    args.no_pin = resolve_effective_no_pin(args.no_pin, prefix="[Pass2 Native]")
    catalog = build_native_v2_catalog(
        mission_strategy=args.mission_strategy,
        time_budget_aware=not args.no_time_budget_aware,
    )

    if args.list_solvers:
        for s in catalog.values():
            print(f"{s.solver_id:30s} threads={s.threads} budget={s.budget_ms:3d}ms  {s.solver_label}")
        return 0

    policy = get_policy(args.scheduler, args.scheduler_opt)
    if args.solvers:
        selected_ids = [x.strip() for x in args.solvers.split(",") if x.strip()]
        bad = [x for x in selected_ids if x not in catalog]
        if bad:
            raise SystemExit(f"ERROR: unknown native solver(s): {bad}; valid: {list(catalog.keys())}")
    else:
        selected_ids = list(catalog.keys())

    topo = HostCpuTopology.detect()
    cache = CaseCache(cache_root=args.cache_dir, enabled=(not args.no_cache))
    if args.prune_cache_days is not None:
        removed = cache.prune_older_than_days(args.prune_cache_days)
        print(f"[Pass2 Native] pruned {removed} cache file(s) older than {args.prune_cache_days} days", flush=True)
    hasher = ContentHasher(BASE)

    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    probed_hello: dict[str, dict[str, Any]] = {}
    if RUNNER.is_file():
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(selected_ids)))) as pex:
            fmap = {
                pex.submit(probe_pass2_solver_hello, catalog[sid], base_env=base_env): sid
                for sid in selected_ids
            }
            for fut, sid in fmap.items():
                h_res = fut.result()
                if h_res is not None:
                    probed_hello[sid] = h_res

    stop_event = threading.Event()
    active_procs: set[subprocess.Popen[bytes]] = set()
    procs_lock = threading.Lock()

    plan = plan_pass2_native_dag(
        args,
        probed_hello,
        cache,
        hasher,
        catalog=catalog,
        selected_ids=selected_ids,
        base_env=base_env,
        stop_event=stop_event,
        active_procs=active_procs,
        procs_lock=procs_lock,
    )
    m = plan.meta
    report_groups = m["report_groups"]
    units = plan.units

    print(
        f"[Pass2 Native] host={len(topo.all_physical_cores)}C/{topo.total_logical_cpus}T "
        f"(CCDs={[format_core_list(c) for c in topo.ccds]}) | scheduler={policy.name} | "
        f"ram_budget={args.max_ram_gib:.1f}GiB | profiles={len(m['profiles'])} | "
        f"timings={m['timings']} | solvers={selected_ids} | missions={len(m['selected_missions'])} | "
        f"episodes={args.episodes} | timed3_chunk={args.timed3_chunk_episodes}",
        flush=True,
    )
    print(
        f"[Pass2 Native] reports={len(report_groups)} (skipped_existing={m['skipped_reports']}) | "
        f"chunks={m['planned_chunks']} (L3 cached={m['cached_chunks']}, to_run={len(units)})",
        flush=True,
    )

    if args.dry_run:
        stages = policy.plan_pools(
            units,
            topo,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            homogeneous_ccd=0 if args.homogeneous_ccd else None,
            enable_calibration=not args.no_latency_calibration,
        )
        for st in stages:
            print(f"  [STAGE] {st.stage_id} ({len(st.units)} units, slots={st.pool_spec.target_slots}, smt={st.pool_spec.allow_smt})")
            for u in sorted(st.units, key=lambda x: policy.sort_key(x, st))[:40]:
                print(
                    f"    - {u.unit_id:64s} (cores={u.req_cores}, ram={u.est_ram_gib:.2f}GiB, est={u.est_wall_s:.1f}s)"
                )
            if len(st.units) > 40:
                print(f"    ... ({len(st.units) - 40} more work units)")
        return 0

    if not report_groups:
        print("[Pass2 Native] nothing to run (all target outputs exist; pass --force to rerun).", flush=True)
        return 0

    if units and not RUNNER.is_file():
        raise SystemExit(f"ERROR: bench-runner not found at {RUNNER}; build runner release first")

    def _sig_handler(_signum: int, _frame: object) -> None:
        stop_event.set()
        with procs_lock:
            for p in list(active_procs):
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                except OSError:
                    pass

    prev_int = signal.signal(signal.SIGINT, _sig_handler)
    prev_term = signal.signal(signal.SIGTERM, _sig_handler)

    t_all = time.monotonic()
    failures: list[tuple[str, str]] = []
    report_meta_by_solver: dict[str, dict[str, Any]] = {}
    try:
        if units:
            def on_done(res, done_n: int, tot_n: int) -> None:
                mark = "OK" if res.ok else "FAIL"
                print(
                    f"  [{done_n:3d}/{tot_n}] [{mark}] {res.unit.unit_id:58s} "
                    f"({res.elapsed_s:6.1f}s) {res.message}",
                    flush=True,
                )
                if not res.ok:
                    failures.append((res.unit.unit_id, res.message))

            summary = run_with_policy(
                policy=policy,
                units=units,
                topo=topo,
                execute_fn=plan.execute_fn,
                max_cores=args.max_cores,
                max_ram_gib=args.max_ram_gib,
                homogeneous_ccd=0 if args.homogeneous_ccd else None,
                enable_calibration=not args.no_latency_calibration,
                calibration_factory=plan.calibration_factory,
                on_complete=on_done,
                no_pin=args.no_pin,
            )
            report_meta_by_solver = summary.report_meta_by_solver
            if not summary.calibration.ok:
                for mm in summary.calibration.bit_mismatches:
                    failures.append(("calibration", mm))
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    assembled = plan.finalize_fn(report_meta_by_solver, failures) if plan.finalize_fn else 0
    print(
        f"[Pass2 Native] finished in {time.monotonic() - t_all:.1f}s: "
        f"assembled={assembled}/{len(report_groups)}, failures={len(failures)}",
        flush=True,
    )
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
