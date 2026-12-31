#!/usr/bin/env python3
"""
Orchestrate Cosmic Exploration Pass 1:
  1) Single-craft `(recipe_id, init_quality, c)` sweep via `bench-runner --mode cosmic-sweep`
     scheduled globally across solvers and profiles via L1 LPT sharding, L2 CCD-aware
     physical-core pinning (no SMT), and L3 content-addressable `.case_cache` incremental reuse.
  2) Decoupled offline Bellman DP evaluation via `bench-runner --mode cosmic-dp`
     (reusing `runner/src/mission/scoring.rs` CN 7.55 rules across standard_live,
      standard_live_shadow, and ideal_gcd x 6 offline policies).

Default outputs land in (ignored by .gitignore):
  results/cosmic_sweep/<profile>/<solver_id>.sweep.json
  results/cosmic_sweep/<profile>/<solver_id>.dp.json
  results/.case_cache/cosmic_sweep/<solver_id>/<hash[0..2]>/<hash>.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import json
import os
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
    MacroSolveCache,
    PersistentWorkerPool,
    WorkUnit,
    default_safe_max_cores,
    estimate_craftzero_case_ram_gib,
    estimate_craftzero_case_threads,
    estimate_craftzero_oracle_prep_sec,
    extract_macro_crafter_stats,
    extract_macro_recipe_core_params,
    format_core_list,
    merge_sweep_cases_to_report,
    pin_self_to_cores,
    should_use_persistent_worker,
)
from run_cosmic_mission_suite import (  # noqa: E402
    DEFAULT_ENV_SALT,
    DEFAULT_MAX_STEPS,
    DEFAULT_PROFILES,
    MISSION_DATASET,
    PROFILE_SETS,
    RUNNER,
    VALID_PROFILES,
    SolverSpec,
    build_cosmic_solver_catalog,
    parse_csv_choices,
    parse_env_salt,
)

DEFAULT_OUT_DIR = BASE / "results/cosmic_sweep"


@dataclass(frozen=True)
class DerivedCaseInfo:
    case_key: str
    mission_id: str
    mission_unit_id: int
    recipe_id: int
    profile_key: str
    duty_action: str
    charge_cap: int
    ssh_charges: int
    mm_charges: int
    canonical_payload: dict[str, Any]


def sweep_max_charges_for_mission(m: dict[str, Any]) -> int:
    da = m["duty_action"]
    total_pool = int(da["total_charges"]) + sum(int(s.get("recover_charges", 0)) for s in m.get("stages", []))
    if m.get("mission_type") == "score_timed_3stage":
        if da["action"] == "material_miracle":
            return min(total_pool, 4)
        return min(total_pool, 6)
    return int(da["total_charges"])


def derive_cosmic_sweep_cases(
    ds: dict[str, Any],
    profile: str,
    only_missions: list[str] | None = None,
    only_recipes: list[str] | None = None,
) -> list[DerivedCaseInfo]:
    """Mirror `runner/src/mission/sweep.rs::derive_sweep_cases` for L1 sharding & L3 hashing."""
    out: list[DerivedCaseInfo] = []
    seen: set[str] = set()
    profiles_table = ds.get("player_stat_profiles", {})
    profile_aliases = ds.get("profile_aliases", {})
    canonical_profile = profile_aliases.get(profile, profile)

    for m in ds.get("missions", []):
        if only_missions:
            unit_tag = f"U{m['mission_id']}"
            if not any(
                f == m["id"] or f.lower() == unit_tag.lower() or f == str(m["mission_id"])
                for f in only_missions
            ):
                continue

        sp_map = m.get("stat_profiles", {})
        profile_key = sp_map.get(canonical_profile, sp_map.get(profile, canonical_profile))
        prof_obj = profiles_table.get(profile_key, {})
        c_max = sweep_max_charges_for_mission(m)
        duty_action = m["duty_action"]["action"]

        for r in m.get("recipes", []):
            rid = int(r["recipe_id"])
            if only_recipes:
                if not any(f == r["id"] or f == str(rid) for f in only_recipes):
                    continue
            init_q = int(r.get("initial_quality", 0))
            for c in range(c_max + 1):
                key = f"r{rid}__{profile_key}__iq{init_q}__{duty_action}_c{c}"
                if key in seen:
                    continue
                seen.add(key)
                ssh_c = c if duty_action == "stellar_steady_hand" else 0
                mm_c = c if duty_action == "material_miracle" else 0
                canonical_payload = {
                    "recipe_id": rid,
                    "recipe_level": r.get("rlvl") or r.get("recipe_level"),
                    "class_job_level": r.get("class_job_level"),
                    "stars": r.get("stars", 0),
                    "max_progress": r.get("max_progress"),
                    "max_quality": r.get("max_quality"),
                    "required_quality": r.get("required_quality", 0),
                    "min_quality": r.get("min_quality", 0),
                    "target_quality": r.get("target_quality", r.get("max_quality")),
                    "objective_type": r.get("objective_type"),
                    "grade_thresholds": r.get("grade_thresholds"),
                    "refin_thresholds": r.get("refin_thresholds"),
                    "initial_quality": init_q,
                    "durability": r.get("durability"),
                    "progress_divider": r.get("progress_divider"),
                    "quality_divider": r.get("quality_divider"),
                    "progress_modifier": r.get("progress_modifier"),
                    "quality_modifier": r.get("quality_modifier"),
                    "required_craftsmanship": r.get("required_craftsmanship", 0),
                    "required_control": r.get("required_control", 0),
                    "is_expert": r.get("is_expert", False),
                    "is_cosmic": r.get("is_cosmic", True),
                    "always_collectable": r.get("always_collectable", False),
                    "can_hq": r.get("can_hq", False),
                    "is_specialist_required": r.get("is_specialist_required", False),
                    "conditions_flag": r.get("effective_conditions_flag", r.get("conditions_flag")),
                    "condition_transition_model": r.get("condition_transition_model"),
                    "condition_probs": r.get("condition_probs"),
                    "stellar_steady_hand_charges": ssh_c,
                    "material_miracle_charges": mm_c,
                    "crafter_profile_key": profile_key,
                    "crafter": {
                        "level": prof_obj.get("level"),
                        "craftsmanship": prof_obj.get("craftsmanship"),
                        "control": prof_obj.get("control"),
                        "cp": prof_obj.get("cp"),
                        "manipulation": prof_obj.get("manipulation"),
                        "specialist": bool(prof_obj.get("specialist")) or bool(r.get("is_specialist_required", False)),
                        "splendorous_good_bonus": prof_obj.get("splendorous_good_bonus", False),
                    },
                }
                out.append(
                    DerivedCaseInfo(
                        case_key=key,
                        mission_id=m["id"],
                        mission_unit_id=int(m["mission_id"]),
                        recipe_id=rid,
                        profile_key=profile_key,
                        duty_action=duty_action,
                        charge_cap=c,
                        ssh_charges=ssh_c,
                        mm_charges=mm_c,
                        canonical_payload=canonical_payload,
                    )
                )
    return out


def compute_sweep_case_hash(
    *,
    runner_sha: str,
    spec: SolverSpec,
    norm_args: list[str],
    adapter_sha: str,
    weights_sha: str | None,
    threads: int,
    case_info: DerivedCaseInfo,
    episodes: int,
    max_steps: int,
    env_salt: int,
    orb_model: str,
    seed_protocol: dict[str, Any],
    timing_models: dict[str, Any],
    force_specialist: bool = False,
    condition_model_override: str | None = None,
    seed: int = 42,
) -> str:
    key_dict = {
        "cache_format": CACHE_FORMAT_VERSION,
        "suite_kind": "cosmic_sweep",
        "runner_bin_sha256": runner_sha,
        "solver_id": spec.solver_id,
        "solver_cmd_args": norm_args,
        "adapter_tree_sha256": adapter_sha,
        "model_weights_sha256": weights_sha,
        "solver_args": {},
        "threads": threads,
        "budget_ms": spec.budget_ms,
        "macro_budget_ms": spec.macro_budget_ms,
        "max_sims": None,
        "isolate_per_case": spec.isolate_per_mission,
        "force_specialist": force_specialist,
        "condition_model_override": condition_model_override,
        "dataset_seed_protocol": seed_protocol,
        "dataset_timing_models": timing_models,
        "case_payload": {**case_info.canonical_payload, "max_steps": max_steps},
        "episodes": episodes,
        "seed": seed,
        "env_salt": hex(env_salt),
        "orb_model_override": orb_model,
        "duty_charge_cap": None,
    }
    return CaseCache.compute_hash(key_dict)


def probe_solver_hello(
    spec: SolverSpec,
    *,
    base_env: dict[str, str],
    runner_pin_cores: list[int] | None = None,
) -> dict[str, Any]:
    """Probe live adapter `hello` response via `bench-runner --probe-hello` (zero solver_id hardcoding)."""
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
    proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
        raise RuntimeError(f"probe-hello failed for {spec.solver_id}: {' | '.join(err)}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError(f"probe-hello returned empty stdout for {spec.solver_id}")
    return json.loads(lines[-1])


def clone_sweep_case_result(src_case: dict[str, Any], dst_cinfo: DerivedCaseInfo) -> dict[str, Any]:
    """Zero-bias clone of a sweep case result to an equivalent charge cap `c`."""
    cloned = copy.deepcopy(src_case)
    cloned["case_key"] = dst_cinfo.case_key
    cloned["charge_cap"] = dst_cinfo.charge_cap
    cloned["cpu_core_ms"] = 0.0
    cloned["cpu_pct"] = 0.0
    for ep in cloned.get("episodes") or []:
        ep["charges_cap"] = dst_cinfo.charge_cap
    return cloned


def make_reused_macro_entry(src_case: dict[str, Any]) -> dict[str, Any]:
    """Build a `ReusedMacroEntry` payload for `bench-runner --reuse-macro-from`."""
    eps = src_case.get("episodes") or []
    is_timeout = bool(
        src_case.get("supported")
        and not (src_case.get("macro_actions") or [])
        and eps
        and all(ep.get("outcome") == "timeout" for ep in eps)
    )
    return {
        "supported": bool(src_case.get("supported")),
        "unsupported_reason": src_case.get("unsupported_reason"),
        "actions": list(src_case.get("macro_actions") or []),
        "solve_wall_ms": src_case.get("macro_solve_wall_ms"),
        "timed_out": True if is_timeout else None,
        "truncated": True if is_timeout else None,
        "reason": "timeout" if is_timeout else None,
        "peak_rss_mib": src_case.get("peak_rss_mib"),
    }


def compute_sweep_macro_solve_hash(
    *,
    spec: SolverSpec,
    norm_args: list[str],
    adapter_sha: str,
    weights_sha: str | None,
    threads: int,
    case_info: DerivedCaseInfo,
    max_steps: int,
    supports_ssh: bool,
    mm_support: str,
    macro_reads_good_bonus: bool,
    seed: int = 42,
) -> str:
    """Content hash for persistent `macro_solve` cache (decoupled from episodes/salt/orb/1.75x)."""
    payload = case_info.canonical_payload
    recipe_core = extract_macro_recipe_core_params(payload)
    crafter_stats = extract_macro_crafter_stats(
        payload.get("crafter") or {},
        include_good_bonus=macro_reads_good_bonus,
        specialist_required=bool(payload.get("is_specialist_required", False)),
    )
    eff_ssh = case_info.ssh_charges if supports_ssh else 0
    eff_mm = case_info.mm_charges if mm_support != "none" else 0
    return MacroSolveCache.compute_hash(
        solver_id=spec.solver_id,
        norm_args=norm_args,
        adapter_sha=adapter_sha,
        weights_sha=weights_sha,
        macro_budget_ms=spec.macro_budget_ms,
        threads=threads,
        recipe_core_params=recipe_core,
        crafter_stats=crafter_stats,
        effective_ssh=eff_ssh,
        effective_mm=eff_mm,
        max_steps=max_steps,
        seed=seed,
    )


def _snake_pack_cases(
    cases: list[DerivedCaseInfo],
    est_fn,
    max_per_shard: int,
) -> list[list[DerivedCaseInfo]]:
    """Snake-pack cases sorted descending by estimated runtime to avoid mega-shards."""
    if not cases:
        return []
    cap = max(1, max_per_shard)
    n_shards = (len(cases) + cap - 1) // cap
    if n_shards <= 1:
        return [list(cases)]
    ordered = sorted(cases, key=lambda c: (-est_fn(c), c.case_key))
    buckets: list[list[DerivedCaseInfo]] = [[] for _ in range(n_shards)]
    for idx, c in enumerate(ordered):
        cycle, pos = divmod(idx, n_shards)
        b_idx = pos if (cycle % 2 == 0) else (n_shards - 1 - pos)
        buckets[b_idx].append(c)
    return [b for b in buckets if b]


def estimate_case_wall_s(spec: SolverSpec, case_info: DerivedCaseInfo, episodes: int) -> float:
    sid = spec.solver_id
    pkey = case_info.profile_key
    prof_mult = 1.35 if "unm_" in pkey else (1.20 if "_no_" in pkey else 1.0)
    max_prog = float(case_info.canonical_payload.get("max_progress") or 8000.0)
    prog_mult = max(0.65, min(1.80, max_prog / 8000.0))

    if sid == "craftzero-v2-0":
        # Measured ~4.05 ms/step x ~33 steps/ep (~125-220s per 30ep profile); previously 40.7x low.
        return max(0.1, episodes * 33.0 * 0.0041 * prof_mult * prog_mult)
    if sid.startswith("craftzero-v2-"):
        return (
            estimate_craftzero_oracle_prep_sec(case_info.ssh_charges, sid)
            + episodes * 35.0 * 0.046 * prof_mult * prog_mult
        )
    if sid.startswith("craftzero"):
        return (
            estimate_craftzero_oracle_prep_sec(case_info.ssh_charges, sid)
            + episodes * 33.0 * 0.025 * prof_mult * prog_mult
        )
    if sid in ("icexiv-pure-rl", "ruri-g1-onnx"):
        return max(0.05, episodes * 0.004)
    if sid.startswith("sirencraft"):
        return max(0.2, episodes * 0.06 * prof_mult)
    if sid.startswith("artisan"):
        return max(0.2, episodes * 0.08 * prof_mult)
    if sid.startswith("raphael") or sid == "craftimizer-macro":
        base = 6.0 if case_info.charge_cap <= 1 else 14.0
        return base * prof_mult * prog_mult
    # Timed step search solvers
    eff_step_ms = spec.budget_ms * (0.55 if "puct" in sid else 0.85)
    return max(0.5, episodes * 33.0 * eff_step_ms / 1000.0 * prof_mult * prog_mult)


def build_shards_for_job(
    spec: SolverSpec,
    profile: str,
    missing_cases: list[DerivedCaseInfo],
    *,
    episodes: int,
    max_cores: int,
    calibrate_rss_profile: str = "pen_fp_sp_150",
) -> list[WorkUnit]:
    """Partition uncached cases into balanced LPT work units (same case episodes never split)."""
    if not missing_cases:
        return []

    sid = spec.solver_id
    units: list[WorkUnit] = []
    group_key = f"{profile}/{sid}"
    est_fn = lambda c: estimate_case_wall_s(spec, c, episodes)

    if sid == "craftzero-v2-0":
        # ~125-220s per 30ep profile: snake-pack into ~8-case shards (~35-50s each) instead of a 220s monolith.
        chunk_sz = 8 if (episodes >= 20 and len(missing_cases) > 8) else len(missing_cases)
        for idx, grp in enumerate(_snake_pack_cases(missing_cases, est_fn, chunk_sz)):
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#s{idx}" if chunk_sz < len(missing_cases) else f"{group_key}#all",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in grp],
                    req_cores=1,
                    est_ram_gib=0.20,
                    est_wall_s=sum(est_fn(c) for c in grp),
                    payload={"threads": 1, "cases": grp},
                )
            )
        return units

    if sid.startswith("craftzero-v2-"):
        # Table-free CraftZero v2: 1T, ~0.30 GiB RAM -> 2-case snake-packed shards eliminate 555s mega-blocks.
        chunk_sz = 2 if episodes >= 20 else 4
        for idx, grp in enumerate(_snake_pack_cases(missing_cases, est_fn, chunk_sz)):
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#s{idx}",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in grp],
                    req_cores=1,
                    est_ram_gib=estimate_craftzero_case_ram_gib(0, sid),
                    est_wall_s=sum(est_fn(c) for c in grp),
                    payload={"threads": 1, "cases": grp},
                )
            )
        return units

    if sid.startswith("craftzero"):
        # Legacy table-mode CraftZero: heavy ssh>=3 cases become 1-case shards at the front (4T, dynamic RAM);
        # lighter ssh<=2 cases group into 2-3 case shards ordered by (recipe_id, c) at 2T.
        heavy = [c for c in missing_cases if c.ssh_charges >= 3]
        light = sorted(
            [c for c in missing_cases if c.ssh_charges <= 2],
            key=lambda c: (c.recipe_id, c.charge_cap),
        )
        for idx, c in enumerate(heavy):
            t_req = estimate_craftzero_case_threads(c.ssh_charges, max_cores, sid)
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#heavy{idx}({c.case_key})",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key],
                    req_cores=t_req,
                    est_ram_gib=estimate_craftzero_case_ram_gib(c.ssh_charges, sid),
                    est_wall_s=est_fn(c),
                    payload={"threads": t_req, "cases": [c]},
                )
            )
        chunk_sz = 3
        for idx in range(0, len(light), chunk_sz):
            grp = light[idx : idx + chunk_sz]
            max_ssh = max(c.ssh_charges for c in grp)
            t_req = estimate_craftzero_case_threads(max_ssh, max_cores, sid)
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#light{idx // chunk_sz}",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in grp],
                    req_cores=t_req,
                    est_ram_gib=estimate_craftzero_case_ram_gib(max_ssh, sid),
                    est_wall_s=sum(est_fn(c) for c in grp),
                    payload={"threads": t_req, "cases": grp},
                )
            )
        return units

    if sid in ("icexiv-pure-rl", "ruri-g1-onnx", "artisan-expert", "artisan-standard", "sirencraft-2ply"):
        # Fast (<60s per profile): run all missing cases in one unit to avoid repeated process startup / JIT overhead
        units.append(
            WorkUnit(
                unit_id=f"{group_key}#all",
                group_key=group_key,
                solver_id=sid,
                profile=profile,
                case_keys=[c.case_key for c in missing_cases],
                req_cores=min(spec.threads, max_cores),
                est_ram_gib=spec.est_ram_gib,
                est_wall_s=sum(est_fn(c) for c in missing_cases),
                payload={"threads": min(spec.threads, max_cores), "cases": missing_cases},
            )
        )
        return units

    if sid == "raphael-optimal":
        # Keep exclusive RSS measurement only on the canonical calibration profile (default: pen_fp_sp_150);
        # run the remaining profiles concurrently under RAM budget (est_ram_gib=4.0).
        if profile == calibrate_rss_profile:
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#all",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in missing_cases],
                    req_cores=min(spec.threads, max_cores),
                    est_ram_gib=spec.est_ram_gib,
                    est_wall_s=sum(est_fn(c) for c in missing_cases),
                    exclusive_rss=True,
                    payload={"threads": min(spec.threads, max_cores), "cases": missing_cases},
                )
            )
            return units
        target_chunk = 10
        for idx, grp in enumerate(_snake_pack_cases(missing_cases, est_fn, target_chunk)):
            t_req = min(spec.threads, max_cores)
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#s{idx}",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in grp],
                    req_cores=t_req,
                    est_ram_gib=4.0,
                    est_wall_s=sum(est_fn(c) for c in grp),
                    exclusive_rss=False,
                    payload={"threads": t_req, "cases": grp},
                )
            )
        return units

    # Search / macro solvers: snake-pack into 2-case shards for heavy step search (eliminating
    # 632s descending 4-case mega-blocks), 4-case snake shards for lighter search, 10-case for macro.
    max_case_est = max(est_fn(c) for c in missing_cases)
    if sid in ("raphael-backload", "craftimizer-macro"):
        target_chunk = 10
    elif episodes >= 20 and max_case_est >= 40.0:
        target_chunk = 2
    elif episodes >= 20:
        target_chunk = 4
    else:
        target_chunk = max(4, len(missing_cases))

    for idx, grp in enumerate(_snake_pack_cases(missing_cases, est_fn, target_chunk)):
        t_req = min(spec.threads, max_cores)
        units.append(
            WorkUnit(
                unit_id=f"{group_key}#s{idx}",
                group_key=group_key,
                solver_id=sid,
                profile=profile,
                case_keys=[c.case_key for c in grp],
                req_cores=t_req,
                est_ram_gib=spec.est_ram_gib,
                est_wall_s=sum(est_fn(c) for c in grp),
                payload={"threads": t_req, "cases": grp},
            )
        )
    return units


def parse_args() -> argparse.Namespace:
    topo = HostCpuTopology.detect()
    ap = argparse.ArgumentParser(
        description="Orchestrate Cosmic Exploration Pass 1 sweep + offline Bellman DP with L1/L2/L3 tuning."
    )
    ap.add_argument(
        "--solvers",
        "--only-solvers",
        dest="solvers",
        default=None,
        help="Comma-separated solver IDs to run (default: all 13 active 7.x solvers).",
    )
    ap.add_argument(
        "--profile-set",
        choices=tuple(PROFILE_SETS.keys()),
        default=None,
        help="Named gear profile suite: core3 (legacy 3), core4 (4 representative), or full16 (all 16 EXD tiers).",
    )
    ap.add_argument(
        "--profiles",
        default=None,
        help=f"Comma-separated gear profiles (overrides --profile-set; default: {','.join(DEFAULT_PROFILES)}).",
    )
    ap.add_argument(
        "--episodes",
        type=int,
        default=50,
        help="Episodes per (recipe, init_quality, c) sweep case (default: 50).",
    )
    ap.add_argument(
        "--only-missions",
        default=None,
        help="Optional comma-separated mission IDs or unit tags (e.g. U1067,U1396).",
    )
    ap.add_argument(
        "--only-recipes",
        default=None,
        help="Optional comma-separated recipe IDs to sweep.",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output root directory (default: {DEFAULT_OUT_DIR}).",
    )
    ap.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_ROOT,
        help=f"L3 content-addressable case cache root (default: {DEFAULT_CACHE_ROOT}).",
    )
    ap.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable L3 .case_cache reads and writes.",
    )
    ap.add_argument(
        "--prune-cache-days",
        type=float,
        default=None,
        help="Delete cached case files older than N days before running.",
    )
    ap.add_argument(
        "--max-cores",
        type=int,
        default=default_safe_max_cores(topo),
        help="Exclusive physical-core budget (no SMT; 9950X3D2 default: 12 interactive, 14 overnight).",
    )
    ap.add_argument(
        "--max-ram-gib",
        type=float,
        default=DEFAULT_INTERACTIVE_RAM_GIB,
        help=f"Concurrent RAM budget in GiB (default: {DEFAULT_INTERACTIVE_RAM_GIB}; overnight: 20.0).",
    )
    ap.add_argument(
        "--homogeneous-ccd",
        type=int,
        default=None,
        choices=(0, 1),
        help="Restrict all pinned workers to a single CCD (0 or 1) for strict timing parity.",
    )
    ap.add_argument(
        "--no-pin",
        action="store_true",
        help="Disable L2 child physical-core pinning.",
    )
    ap.add_argument(
        "--raphael-memory-limit-mib",
        type=int,
        default=None,
        help="Optional override for Raphael-RS memory limit (MiB).",
    )
    ap.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Per-craft max_steps safety guard (default: {DEFAULT_MAX_STEPS}).",
    )
    ap.add_argument(
        "--env-salt",
        default=hex(DEFAULT_ENV_SALT),
        help="Environment salt (hex or decimal; default public salt 0x4943455849565632).",
    )
    ap.add_argument(
        "--orb-model",
        choices=("dataset", "community"),
        default="dataset",
        help="Orb condition distribution override (default: dataset).",
    )
    ap.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Reuse valid L3 case cache and completed sweep/dp JSON outputs (default: True).",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Ignore existing L3 case cache and force re-execution of all cases.",
    )
    ap.add_argument(
        "--dp-only",
        action="store_true",
        help="Only recompute offline DP JSONs from existing sweep JSONs.",
    )
    ap.add_argument(
        "--no-capability-dedup",
        action="store_true",
        help="Disable declarative hello.capabilities zero-bias deduplication and run every (profile, recipe, c) case directly.",
    )
    ap.add_argument(
        "--calibrate-rss-profile",
        default="pen_fp_sp_150",
        help="Single representative canonical profile that retains exclusive_rss=True for raphael-optimal (default: pen_fp_sp_150).",
    )
    ap.add_argument(
        "--no-worker-pool",
        action="store_true",
        help="Disable persistent worker-loop reuse for .NET / Python+.NET adapters.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned L1/L2/L3 schedule without executing.",
    )
    ap.add_argument(
        "--list-solvers",
        action="store_true",
        help="List all 13 configured cosmic solvers and exit.",
    )
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    catalog = build_cosmic_solver_catalog(
        max_cores=args.max_cores,
        max_ram_gib=args.max_ram_gib,
        raphael_memory_limit_mib=args.raphael_memory_limit_mib,
    )

    if args.list_solvers:
        print(f"Configured Cosmic Pass 1 solvers ({len(catalog)}):")
        for sid, s in catalog.items():
            print(
                f"  - {sid:24s} threads={s.threads} "
                f"ram~{s.est_ram_gib:.2f}GiB  label={s.solver_label}"
            )
        return 0

    cache = CaseCache(cache_root=args.cache_dir, enabled=(not args.no_cache))
    macro_cache = MacroSolveCache(cache_root=args.cache_dir, enabled=(not args.no_cache))
    if args.prune_cache_days is not None:
        removed = cache.prune_older_than_days(args.prune_cache_days)
        print(f"[cosmic-sweep-suite] pruned {removed} cache file(s) older than {args.prune_cache_days} days")

    if args.profiles:
        profiles = parse_csv_choices(args.profiles, VALID_PROFILES, "--profiles")
    elif args.profile_set:
        profiles = list(PROFILE_SETS[args.profile_set])
    else:
        profiles = list(DEFAULT_PROFILES)
    solver_ids = (
        parse_csv_choices(args.solvers, tuple(catalog.keys()), "--solvers")
        if args.solvers
        else list(catalog.keys())
    )
    only_missions = (
        [x.strip() for x in args.only_missions.split(",") if x.strip()]
        if args.only_missions
        else None
    )
    only_recipes = (
        [x.strip() for x in args.only_recipes.split(",") if x.strip()]
        if args.only_recipes
        else None
    )
    env_salt = parse_env_salt(args.env_salt)

    ds = json.loads(MISSION_DATASET.read_text(encoding="utf-8"))
    topo = HostCpuTopology.detect()
    core_pool = CorePoolAllocator(
        max_cores=args.max_cores,
        topo=topo,
        homogeneous_ccd=args.homogeneous_ccd,
    )

    if not args.dry_run and not RUNNER.is_file():
        print(f"ERROR: bench-runner release binary not found at {RUNNER}", file=sys.stderr)
        return 2

    hasher = ContentHasher(BASE)
    runner_sha = hasher.sim_fingerprint(RUNNER)
    solver_fps: dict[str, tuple[list[str], str, str | None]] = {
        sid: hasher.fingerprint_solver_cmd(catalog[sid].solver_cmd) for sid in solver_ids
    }

    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    # Probe live adapter hello.capabilities via bench-runner --probe-hello (never hardcode by solver_id)
    probed_hello: dict[str, dict[str, Any]] = {}
    if not args.dp_only and RUNNER.is_file():
        probe_ctrl = core_pool.control_logical_cpus if (not args.no_pin and core_pool.control_logical_cpus) else None
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(solver_ids)))) as pex:
            fmap = {
                pex.submit(probe_solver_hello, catalog[sid], base_env=base_env, runner_pin_cores=probe_ctrl): sid
                for sid in solver_ids
            }
            for fut, sid in fmap.items():
                try:
                    probed_hello[sid] = fut.result()
                except Exception:
                    if not args.dry_run:
                        raise

    # Plan all (profile, solver_id) groups and check L3 case cache
    group_info: dict[str, dict[str, Any]] = {}
    all_units: list[WorkUnit] = []
    total_cases_planned = 0
    total_cases_cached = 0
    total_cases_macro_cached = 0
    total_cases_dedup_clones = 0
    total_cases_macro_replays = 0
    total_cases_bool_only_deferred = 0
    cached_macro_replay_batches: dict[str, dict[str, dict[str, Any]]] = {}
    macro_replay_hellos: dict[str, dict[str, Any]] = {}
    macro_hashes_by_group: dict[str, dict[str, str]] = {}

    derived_by_profile: dict[str, list[DerivedCaseInfo]] = {
        profile: derive_cosmic_sweep_cases(
            ds, profile, only_missions=only_missions, only_recipes=only_recipes
        )
        for profile in profiles
    }

    # Pre-initialize group_info and check L3 cache for all (profile, solver_id)
    for profile in profiles:
        derived_cases = derived_by_profile[profile]
        for sid in solver_ids:
            spec = catalog[sid]
            group_key = f"{profile}/{sid}"
            norm_args, adapter_sha, weights_sha = solver_fps[sid]
            prof_dir = args.out_dir / profile
            sweep_path = prof_dir / f"{sid}.sweep.json"
            dp_path = prof_dir / f"{sid}.dp.json"

            cases_by_key: dict[str, dict[str, Any]] = {}
            hashes_by_key: dict[str, str] = {}
            cinfo_by_key: dict[str, DerivedCaseInfo] = {}

            for cinfo in derived_cases:
                cinfo_by_key[cinfo.case_key] = cinfo
                t_eff = (
                    estimate_craftzero_case_threads(cinfo.ssh_charges, args.max_cores, sid)
                    if sid.startswith("craftzero")
                    else min(spec.threads, args.max_cores)
                )
                digest = compute_sweep_case_hash(
                    runner_sha=runner_sha,
                    spec=spec,
                    norm_args=norm_args,
                    adapter_sha=adapter_sha,
                    weights_sha=weights_sha,
                    threads=t_eff,
                    case_info=cinfo,
                    episodes=args.episodes,
                    max_steps=args.max_steps,
                    env_salt=env_salt,
                    orb_model=args.orb_model,
                    seed_protocol=ds.get("seed_protocol", {}),
                    timing_models=ds.get("timing_models", {}),
                )
                hashes_by_key[cinfo.case_key] = digest
                total_cases_planned += 1
                cached_case = (
                    cache.get("cosmic_sweep", sid, digest)
                    if (args.resume and not args.force and not args.no_cache)
                    else None
                )
                if cached_case is not None:
                    cases_by_key[cinfo.case_key] = cached_case
                    total_cases_cached += 1

            group_info[group_key] = {
                "profile": profile,
                "spec": spec,
                "sweep_path": sweep_path,
                "dp_path": dp_path,
                "ordered_keys": [c.case_key for c in derived_cases],
                "cinfo_by_key": cinfo_by_key,
                "cases_by_key": cases_by_key,
                "hashes_by_key": hashes_by_key,
                "base_meta": None,
                "wall_ms": 0.0,
                "lock": threading.Lock(),
                "failed": False,
            }

    # Declarative capability-based dedup structures (keyed solely by hello.mode & hello.capabilities)
    # 1) Direct clone map: (src_group_key, src_case_key) -> list[(dst_group_key, dst_cinfo)]
    clone_dependents: dict[tuple[str, str], list[tuple[str, DerivedCaseInfo]]] = {}
    # 2) Macro replay map (for !macro_reads_good_bonus):
    #    (src_group_key, src_case_key) -> list[(dst_group_key, dst_cinfo)]
    macro_replay_dependents: dict[tuple[str, str], list[tuple[str, DerivedCaseInfo]]] = {}
    # 3) Ascending bool_only MM chains: (group_key, case_key) -> list[DerivedCaseInfo] (remaining c > current)
    bool_only_mm_chains: dict[tuple[str, str], list[DerivedCaseInfo]] = {}
    # Deferred candidate multi-step bool_only chains (evaluated against total work scale before emitting)
    candidate_mm_chains: list[tuple[str, SolverSpec, str, DerivedCaseInfo, list[DerivedCaseInfo]]] = []
    deferred_bool_only_normal: dict[tuple[str, str], tuple[SolverSpec, list[DerivedCaseInfo]]] = {}

    def _try_hit_macro_cache(
        gkey: str,
        spec: SolverSpec,
        cinfo: DerivedCaseInfo,
        supports_ssh: bool,
        mm_support: str,
        macro_reads_good_bonus: bool,
    ) -> bool:
        nonlocal total_cases_macro_cached
        sid = spec.solver_id
        norm_args, adapter_sha, weights_sha = solver_fps[sid]
        t_eff = min(spec.threads, args.max_cores)
        mhash = compute_sweep_macro_solve_hash(
            spec=spec,
            norm_args=norm_args,
            adapter_sha=adapter_sha,
            weights_sha=weights_sha,
            threads=t_eff,
            case_info=cinfo,
            max_steps=args.max_steps,
            supports_ssh=supports_ssh,
            mm_support=mm_support,
            macro_reads_good_bonus=macro_reads_good_bonus,
        )
        macro_hashes_by_group.setdefault(gkey, {})[cinfo.case_key] = mhash
        if not (args.resume and not args.force and not args.no_cache):
            return False
        hit = macro_cache.get(sid, mhash)
        if hit is None:
            return False
        entry, saved_hello = hit
        cached_macro_replay_batches.setdefault(gkey, {})[cinfo.case_key] = entry
        if saved_hello and sid not in macro_replay_hellos:
            macro_replay_hellos[sid] = saved_hello
        total_cases_macro_cached += 1
        return True

    if not args.dp_only:
        for sid in solver_ids:
            spec = catalog[sid]
            hello = probed_hello.get(sid)
            if args.no_capability_dedup or hello is None:
                is_macro_mode = bool(hello and str(hello.get("mode") or "") == "macro")
                caps = (hello.get("capabilities") or {}) if hello else {}
                supports_ssh = bool(caps.get("supports_stellar_steady_hand", True))
                mm_support = str(caps.get("supports_material_miracle", "full"))
                macro_reads_good_bonus = bool(caps.get("macro_reads_good_bonus", True))
                for profile in profiles:
                    gkey = f"{profile}/{sid}"
                    g = group_info[gkey]
                    missing = []
                    for k in g["ordered_keys"]:
                        if k in g["cases_by_key"]:
                            continue
                        cinfo = g["cinfo_by_key"][k]
                        if is_macro_mode and _try_hit_macro_cache(
                            gkey, spec, cinfo, supports_ssh, mm_support, macro_reads_good_bonus
                        ):
                            continue
                        missing.append(cinfo)
                    all_units.extend(
                        build_shards_for_job(
                            spec,
                            profile,
                            missing,
                            episodes=args.episodes,
                            max_cores=args.max_cores,
                            calibrate_rss_profile=args.calibrate_rss_profile,
                        )
                    )
                continue

            mode = str(hello.get("mode") or "step")
            caps = hello.get("capabilities") or {}
            supports_ssh = bool(caps.get("supports_stellar_steady_hand", True))
            mm_support = str(caps.get("supports_material_miracle", "full"))
            macro_reads_good_bonus = bool(caps.get("macro_reads_good_bonus", True))

            if mode == "macro" and not macro_reads_good_bonus:
                # Group across ALL selected profiles by canonical macro equivalence key:
                # identical (recipe_id, init_quality, crafter stats excluding splendorous_good_bonus,
                # duty_action, effective_ssh_charges, effective_mm_charges).
                # Note: NEVER skip descending SSH charge caps on SSH-capable solvers (e.g. raphael)
                # because higher c may hit memory limits while lower c finds optimal solutions.
                eq_groups: dict[tuple[Any, ...], list[tuple[str, DerivedCaseInfo]]] = {}
                for profile in profiles:
                    gkey = f"{profile}/{sid}"
                    for cinfo in derived_by_profile[profile]:
                        eff_ssh = cinfo.ssh_charges if supports_ssh else 0
                        eff_mm = cinfo.mm_charges if mm_support != "none" else 0
                        crafter_no_good = {
                            k: v
                            for k, v in (cinfo.canonical_payload.get("crafter") or {}).items()
                            if k != "splendorous_good_bonus"
                        }
                        eq_key = (
                            cinfo.recipe_id,
                            int(cinfo.canonical_payload.get("initial_quality") or 0),
                            json.dumps(crafter_no_good, sort_keys=True),
                            cinfo.duty_action,
                            eff_ssh,
                            eff_mm,
                        )
                        eq_groups.setdefault(eq_key, []).append((gkey, cinfo))

                missing_by_group: dict[str, list[DerivedCaseInfo]] = {
                    f"{p}/{sid}": [] for p in profiles
                }
                for members in eq_groups.values():
                    # Prefer non-splendorous (_150) & smallest charge_cap as canonical macro solver case
                    members_sorted = sorted(
                        members,
                        key=lambda it: (
                            bool((it[1].canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False)),
                            it[1].charge_cap,
                            it[0],
                        ),
                    )
                    src_gkey, src_cinfo = members_sorted[0]
                    src_g = group_info[src_gkey]
                    deps_missing = [
                        (dg, dc)
                        for (dg, dc) in members_sorted[1:]
                        if dc.case_key not in group_info[dg]["cases_by_key"]
                    ]
                    src_cached = src_g["cases_by_key"].get(src_cinfo.case_key)
                    # Check standalone persistent macro_solve cache first!
                    # If canonical hits macro_solve cache, replay ALL missing members (canonical + dependents)
                    # directly via Rust SimEngine with zero solver cold-start.
                    src_macro_hit = False
                    if src_cached is None:
                        src_macro_hit = _try_hit_macro_cache(
                            src_gkey,
                            spec,
                            src_cinfo,
                            supports_ssh,
                            mm_support,
                            macro_reads_good_bonus,
                        )
                        if src_macro_hit:
                            entry = cached_macro_replay_batches[src_gkey][src_cinfo.case_key]
                            for dg, dc in deps_missing:
                                cached_macro_replay_batches.setdefault(dg, {})[dc.case_key] = entry
                                total_cases_macro_cached += 1
                            continue

                    if deps_missing:
                        # Even if canonical was in cosmic_sweep cache, check macro_solve cache for dependents
                        unresolved_deps: list[tuple[str, DerivedCaseInfo]] = []
                        for dg, dc in deps_missing:
                            if _try_hit_macro_cache(
                                dg, spec, dc, supports_ssh, mm_support, macro_reads_good_bonus
                            ):
                                continue
                            unresolved_deps.append((dg, dc))
                        if unresolved_deps:
                            macro_replay_dependents[(src_gkey, src_cinfo.case_key)] = unresolved_deps
                            total_cases_macro_replays += len(unresolved_deps)
                            deps_missing = unresolved_deps
                        else:
                            deps_missing = []

                    # If canonical is cached from a legacy entry without macro_actions AND dependents
                    # with different splendorous_good_bonus need real replay, re-solve canonical once.
                    need_replay_actions = any(
                        bool((dc.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
                        != bool((src_cinfo.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
                        for (_, dc) in deps_missing
                    )
                    if src_cached is None or (
                        need_replay_actions
                        and src_cached.get("supported")
                        and src_cached.get("macro_actions") is None
                    ):
                        if src_cached is not None:
                            # Invalidate legacy entry lacking macro_actions from in-memory map
                            del src_g["cases_by_key"][src_cinfo.case_key]
                            total_cases_cached = max(0, total_cases_cached - 1)
                        missing_by_group[src_gkey].append(src_cinfo)

                for profile in profiles:
                    gkey = f"{profile}/{sid}"
                    all_units.extend(
                        build_shards_for_job(
                            spec,
                            profile,
                            missing_by_group[gkey],
                            episodes=args.episodes,
                            max_cores=args.max_cores,
                            calibrate_rss_profile=args.calibrate_rss_profile,
                        )
                    )
            else:
                # Step mode (or macro mode with macro_reads_good_bonus=True)
                for profile in profiles:
                    gkey = f"{profile}/{sid}"
                    g = group_info[gkey]
                    derived_cases = derived_by_profile[profile]
                    by_recipe_duty: dict[tuple[int, int, str], list[DerivedCaseInfo]] = {}
                    for cinfo in derived_cases:
                        rk = (
                            cinfo.recipe_id,
                            int(cinfo.canonical_payload.get("initial_quality") or 0),
                            cinfo.duty_action,
                        )
                        by_recipe_duty.setdefault(rk, []).append(cinfo)

                    normal_missing: list[DerivedCaseInfo] = []
                    for (_rid, _iq, duty), clist in by_recipe_duty.items():
                        clist_sorted = sorted(clist, key=lambda x: x.charge_cap)
                        unsupported_duty = (
                            (duty == "stellar_steady_hand" and not supports_ssh)
                            or (duty == "material_miracle" and mm_support == "none")
                        )
                        if unsupported_duty and clist_sorted[0].charge_cap == 0:
                            c0 = clist_sorted[0]
                            deps_missing = [
                                (gkey, dc)
                                for dc in clist_sorted[1:]
                                if dc.case_key not in g["cases_by_key"]
                            ]
                            if deps_missing:
                                clone_dependents[(gkey, c0.case_key)] = deps_missing
                                total_cases_dedup_clones += len(deps_missing)
                            if c0.case_key not in g["cases_by_key"]:
                                if not (
                                    mode == "macro"
                                    and _try_hit_macro_cache(
                                        gkey, spec, c0, supports_ssh, mm_support, macro_reads_good_bonus
                                    )
                                ):
                                    normal_missing.append(c0)
                        elif duty == "material_miracle" and mm_support == "bool_only":
                            # c=0 runs independently; c=1..c_max run in ascending chain only when tail_cs
                            # is non-empty (fixing the c_max=1 160-unit cold-start fragmentation bug!).
                            chain_pos: list[DerivedCaseInfo] = []
                            for cinfo in clist_sorted:
                                if cinfo.charge_cap == 0:
                                    if cinfo.case_key not in g["cases_by_key"]:
                                        normal_missing.append(cinfo)
                                else:
                                    chain_pos.append(cinfo)
                            # Walk ascending c >= 1 through cache hits first
                            start_idx = None
                            for idx_c, cinfo in enumerate(chain_pos):
                                cached = g["cases_by_key"].get(cinfo.case_key)
                                if cached is not None:
                                    if (
                                        cached.get("supported")
                                        and cached.get("mm_idle_exhausted_episodes") == 0
                                    ):
                                        rem = [
                                            (gkey, dc)
                                            for dc in chain_pos[idx_c + 1 :]
                                            if dc.case_key not in g["cases_by_key"]
                                        ]
                                        if rem:
                                            clone_dependents[(gkey, cinfo.case_key)] = rem
                                            total_cases_dedup_clones += len(rem)
                                        start_idx = None
                                        break
                                else:
                                    start_idx = idx_c
                                    break
                            if start_idx is not None:
                                head_c = chain_pos[start_idx]
                                tail_cs = [
                                    dc
                                    for dc in chain_pos[start_idx + 1 :]
                                    if dc.case_key not in g["cases_by_key"]
                                ]
                                if not tail_cs:
                                    # c_max=1 (e.g. U31/U586/U582) has no c>=2 follow-up -> pack normally!
                                    normal_missing.append(head_c)
                                else:
                                    candidate_mm_chains.append((gkey, spec, profile, head_c, tail_cs))
                        else:
                            for cinfo in clist_sorted:
                                if cinfo.case_key not in g["cases_by_key"]:
                                    if not (
                                        mode == "macro"
                                        and _try_hit_macro_cache(
                                            gkey, spec, cinfo, supports_ssh, mm_support, macro_reads_good_bonus
                                        )
                                    ):
                                        normal_missing.append(cinfo)

                    if mm_support == "bool_only":
                        deferred_bool_only_normal[(profile, gkey)] = (spec, normal_missing)
                    else:
                        all_units.extend(
                            build_shards_for_job(
                                spec,
                                profile,
                                normal_missing,
                                episodes=args.episodes,
                                max_cores=args.max_cores,
                                calibrate_rss_profile=args.calibrate_rss_profile,
                            )
                        )

        # Decide whether bool_only MM serial chains are worthwhile vs full parallelism:
        # On small-scale runs (`total_est_wall_s / cores < 3 * chain_critical_path_s`),
        # disable serial chains to prevent a 300s serial tail; on full-scale runs, boost
        # chain heads by +1000s so chains launch early and finish well before tail.
        if candidate_mm_chains:
            max_chain_crit_s = max(
                sum(estimate_case_wall_s(sp, c, args.episodes) for c in [hc] + tcs)
                for (_, sp, _, hc, tcs) in candidate_mm_chains
            )
            chain_total_work_s = sum(
                sum(estimate_case_wall_s(sp, c, args.episodes) for c in [hc] + tcs)
                for (_, sp, _, hc, tcs) in candidate_mm_chains
            )
            deferred_normal_work_s = sum(
                estimate_case_wall_s(sp, c, args.episodes)
                for (sp, clist) in deferred_bool_only_normal.values()
                for c in clist
            )
            total_est_wall_s = (
                sum(u.est_wall_s * max(1, u.req_cores) for u in all_units)
                + deferred_normal_work_s
                + chain_total_work_s
            )
            use_serial_chains = (
                total_est_wall_s / max(1, core_pool.capacity) >= 3.0 * max_chain_crit_s
            )
            if use_serial_chains:
                for gkey, spec, profile, head_c, tail_cs in candidate_mm_chains:
                    sid = spec.solver_id
                    bool_only_mm_chains[(gkey, head_c.case_key)] = tail_cs
                    total_cases_bool_only_deferred += len(tail_cs)
                    t_req = (
                        estimate_craftzero_case_threads(head_c.ssh_charges, args.max_cores, sid)
                        if sid.startswith("craftzero")
                        else min(spec.threads, args.max_cores)
                    )
                    est_ram = (
                        estimate_craftzero_case_ram_gib(head_c.ssh_charges, sid)
                        if sid.startswith("craftzero")
                        else spec.est_ram_gib
                    )
                    all_units.append(
                        WorkUnit(
                            unit_id=f"{gkey}#mm_chain({head_c.case_key})",
                            group_key=gkey,
                            solver_id=sid,
                            profile=profile,
                            case_keys=[head_c.case_key],
                            req_cores=t_req,
                            est_ram_gib=est_ram,
                            est_wall_s=estimate_case_wall_s(spec, head_c, args.episodes) + 1000.0,
                            payload={"threads": t_req, "cases": [head_c], "mm_chain": True},
                        )
                    )
            else:
                # Auto-degrade to full parallel sharding for small-scale runs
                for gkey, spec, profile, head_c, tail_cs in candidate_mm_chains:
                    entry = deferred_bool_only_normal.setdefault((profile, gkey), (spec, []))
                    entry[1].append(head_c)
                    entry[1].extend(tail_cs)

        for (profile, _gkey), (spec, cases_flat) in deferred_bool_only_normal.items():
            all_units.extend(
                build_shards_for_job(
                    spec,
                    profile,
                    cases_flat,
                    episodes=args.episodes,
                    max_cores=args.max_cores,
                    calibrate_rss_profile=args.calibrate_rss_profile,
                )
            )

    print(
        f"[cosmic-sweep-suite] groups={len(group_info)} | cases={total_cases_planned} "
        f"(L3 cached={total_cases_cached}, macro_cached={total_cases_macro_cached}, "
        f"cap_clones={total_cases_dedup_clones}, "
        f"macro_replays={total_cases_macro_replays}, mm_bool_deferred={total_cases_bool_only_deferred}, "
        f"to_run={sum(len(u.case_keys) for u in all_units)}) | "
        f"L1_units={len(all_units)} | L2_cores={core_pool.managed_cores} "
        f"(control={core_pool.control_cores}) | max_ram={args.max_ram_gib:.1f}GiB | "
        f"cap_dedup={'OFF' if args.no_capability_dedup else 'ON'} | out={args.out_dir}"
    )

    if args.dry_run:
        ordered_units = sorted(all_units, key=LptScheduler.sort_key)
        for i, u in enumerate(ordered_units[:40], 1):
            ex = " [EXCL-RSS]" if u.exclusive_rss else ""
            print(
                f"  [{i:3d}] {u.unit_id:56s} cores={u.req_cores} ram={u.est_ram_gib:4.1f}GiB "
                f"est={u.est_wall_s:6.1f}s cases={len(u.case_keys)}{ex}"
            )
        if len(ordered_units) > 40:
            print(f"  ... ({len(ordered_units) - 40} more work units)")
        return 0

    signal.signal(signal.SIGINT, signal.default_int_handler)

    if not args.no_pin:
        if core_pool.control_logical_cpus:
            pin_self_to_cores(core_pool.control_logical_cpus)
        else:
            print(
                "[cosmic-sweep-suite] WARN: no dedicated control cores (e.g. 16P full pool); "
                "skipping scheduler/runner control-core pinning.",
                flush=True,
            )

    ctrl_for_pool = core_pool.control_logical_cpus if (not args.no_pin and core_pool.control_logical_cpus) else None
    worker_pool = (
        None
        if args.no_worker_pool
        else PersistentWorkerPool(
            RUNNER,
            BASE,
            base_env,
            runner_pin_cores=ctrl_for_pool,
            max_idle_workers=max(4, min(12, core_pool.capacity)),
        )
    )
    units_per_solver: dict[str, int] = {}
    for u in all_units:
        units_per_solver[u.solver_id] = units_per_solver.get(u.solver_id, 0) + 1
    for (gkey_c, _ck_c), tail_c in bool_only_mm_chains.items():
        sid_c = group_info[gkey_c]["spec"].solver_id
        units_per_solver[sid_c] = units_per_solver.get(sid_c, 0) + len(tail_c)

    def execute_unit(unit: WorkUnit, cores: list[int]) -> tuple[bool, str, Any]:
        g = group_info[unit.group_key]
        spec: SolverSpec = g["spec"]
        threads_req = int(unit.payload["threads"])

        with tempfile.NamedTemporaryFile(
            prefix=f"cosmic_shard_{spec.solver_id}_", suffix=".json", delete=False
        ) as tf:
            tmp_out = Path(tf.name)

        use_pool = (
            worker_pool is not None
            and should_use_persistent_worker(
                isolate_per_unit=spec.isolate_per_mission,
                est_ram_gib=unit.est_ram_gib,
                unit_count=units_per_solver.get(spec.solver_id, 1),
            )
        )
        try:
            if use_pool:
                task_payload = {
                    "kind": "sweep_case",
                    "task_id": unit.unit_id,
                    "mission_dataset": str(MISSION_DATASET),
                    "profile": unit.profile,
                    "solver_id": spec.solver_id,
                    "solver_label": spec.solver_label,
                    "episodes": args.episodes,
                    "only_cases": list(unit.case_keys),
                    "max_steps": args.max_steps,
                    "orb_model_override": args.orb_model,
                    "env_salt": env_salt,
                    "budget_ms": spec.budget_ms,
                    "macro_budget_ms": spec.macro_budget_ms,
                    "prepare_timeout_ms": spec.prepare_timeout_ms,
                    "step_timeout_grace_ms": spec.step_timeout_grace_ms,
                    "macro_timeout_grace_ms": spec.macro_timeout_grace_ms,
                    "out": str(tmp_out),
                }
                ok_w, msg_w = worker_pool.run_task(
                    solver_id=spec.solver_id,
                    solver_cmd=spec.solver_cmd,
                    threads=threads_req,
                    budget_ms=spec.budget_ms,
                    macro_budget_ms=spec.macro_budget_ms,
                    max_sims=None,
                    seed=42,
                    pinned_cores=None if args.no_pin else cores,
                    task_payload=task_payload,
                )
                if not ok_w or not tmp_out.is_file():
                    with g["lock"]:
                        g["failed"] = True
                    return (False, f"worker-loop failed: {msg_w}", None)
            else:
                cmd = [
                    str(RUNNER),
                    "--mode",
                    "cosmic-sweep",
                    "--mission-dataset",
                    str(MISSION_DATASET),
                    "--profile",
                    unit.profile,
                    "--solver-cmd",
                    spec.solver_cmd,
                    "--solver-id",
                    spec.solver_id,
                    "--solver-label",
                    spec.solver_label,
                    "--episodes",
                    str(args.episodes),
                    "--budget-ms",
                    str(spec.budget_ms),
                    "--macro-budget-ms",
                    str(spec.macro_budget_ms),
                    "--prepare-timeout-ms",
                    str(spec.prepare_timeout_ms),
                    "--step-timeout-grace-ms",
                    str(spec.step_timeout_grace_ms),
                    "--macro-timeout-grace-ms",
                    str(spec.macro_timeout_grace_ms),
                    "--threads",
                    str(threads_req),
                    "--max-steps",
                    str(args.max_steps),
                    "--env-salt",
                    hex(env_salt),
                    "--orb-model-override",
                    args.orb_model,
                    "--only-cases",
                    ",".join(unit.case_keys),
                    "--out",
                    str(tmp_out),
                ]
                if spec.isolate_per_mission:
                    cmd.append("--isolate-per-recipe")
                if not args.no_pin and cores:
                    cmd.extend(["--pin-cores", format_core_list(cores)])
                if not args.no_pin and core_pool.control_logical_cpus:
                    cmd.extend(["--runner-pin-cores", format_core_list(core_pool.control_logical_cpus)])

                proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
                    with g["lock"]:
                        g["failed"] = True
                    return (False, f"rc={proc.returncode}: {' | '.join(err)}", None)

            shard = json.loads(tmp_out.read_text(encoding="utf-8"))
            shard_meta = shard.get("meta", {})
            shard_cases = shard.get("cases", [])
            with g["lock"]:
                if g["base_meta"] is None:
                    g["base_meta"] = shard_meta
                g["wall_ms"] += float(shard_meta.get("total_wall_ms") or 0.0)
                for c_res in shard_cases:
                    ck = c_res["case_key"]
                    g["cases_by_key"][ck] = c_res
                    digest = g["hashes_by_key"].get(ck)
                    if digest is not None and not args.no_cache:
                        cache.put(
                            "cosmic_sweep",
                            spec.solver_id,
                            digest,
                            c_res,
                            cache_meta={
                                "solver_id": spec.solver_id,
                                "solver_label": spec.solver_label,
                                "solver_name": shard_meta.get("solver_name"),
                                "solver_mode": shard_meta.get("solver_mode"),
                                "solver_device": shard_meta.get("solver_device"),
                                "solver_version": shard_meta.get("solver_version"),
                                "solver_capabilities": shard_meta.get("solver_capabilities"),
                                "hardware": shard_meta.get("hardware"),
                                "profile": unit.profile,
                                "case_key": ck,
                            },
                        )
                    # Persist solved static macros to standalone macro_solve cache (decoupled from episodes/salt/orb/1.75x)
                    if not args.no_cache and shard_meta.get("solver_mode") == "macro":
                        mhash = (macro_hashes_by_group.get(unit.group_key) or {}).get(ck)
                        if mhash is None:
                            cinfo_m = g["cinfo_by_key"].get(ck)
                            if cinfo_m is not None:
                                h_info = probed_hello.get(spec.solver_id) or {}
                                caps_m = h_info.get("capabilities") or shard_meta.get("solver_capabilities") or {}
                                norm_a, ad_sha, w_sha = solver_fps[spec.solver_id]
                                mhash = compute_sweep_macro_solve_hash(
                                    spec=spec,
                                    norm_args=norm_a,
                                    adapter_sha=ad_sha,
                                    weights_sha=w_sha,
                                    threads=threads_req,
                                    case_info=cinfo_m,
                                    max_steps=args.max_steps,
                                    supports_ssh=bool(caps_m.get("supports_stellar_steady_hand", True)),
                                    mm_support=str(caps_m.get("supports_material_miracle", "full")),
                                    macro_reads_good_bonus=bool(caps_m.get("macro_reads_good_bonus", True)),
                                )
                        if mhash is not None:
                            macro_cache.put(
                                spec.solver_id,
                                mhash,
                                make_reused_macro_entry(c_res),
                                solver_hello=probed_hello.get(spec.solver_id),
                                cache_meta={"profile": unit.profile, "case_key": ck},
                            )
            pool_tag = " [pool]" if use_pool else ""
            return (True, f"cases={len(shard_cases)} cores={format_core_list(cores)}{pool_tag}", None)
        finally:
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass

    t_suite0 = time.monotonic()
    failures: list[tuple[str, str]] = []
    mm_bool_skipped_total = 0

    def _store_cloned_case(dst_gkey: str, dst_cinfo: DerivedCaseInfo, src_case: dict[str, Any]) -> None:
        dg = group_info[dst_gkey]
        cloned = clone_sweep_case_result(src_case, dst_cinfo)
        with dg["lock"]:
            dg["cases_by_key"][dst_cinfo.case_key] = cloned
        digest = dg["hashes_by_key"].get(dst_cinfo.case_key)
        if digest is not None and not args.no_cache:
            dspec: SolverSpec = dg["spec"]
            cache.put(
                "cosmic_sweep",
                dspec.solver_id,
                digest,
                cloned,
                cache_meta={
                    "solver_id": dspec.solver_id,
                    "solver_label": dspec.solver_label,
                    "profile": dg["profile"],
                    "case_key": dst_cinfo.case_key,
                    "cloned_from": src_case.get("case_key"),
                },
            )

    if all_units:
        scheduler = LptScheduler(
            core_pool=core_pool,
            max_ram_gib=args.max_ram_gib,
            worker_pool=worker_pool,
        )

        def on_done(res, done_n: int, tot_n: int) -> list[WorkUnit] | None:
            nonlocal mm_bool_skipped_total
            mark = "OK" if res.ok else "FAIL"
            print(
                f"  [{done_n:3d}/{tot_n}] [{mark}] {res.unit.unit_id:50s} "
                f"({res.elapsed_s:6.1f}s) {res.message}",
                flush=True,
            )
            if not res.ok:
                failures.append((res.unit.unit_id, res.message))
                return None

            # Check if this completed unit is part of an ascending bool_only MM chain
            if res.unit.payload and res.unit.payload.get("mm_chain") and len(res.unit.case_keys) == 1:
                ck = res.unit.case_keys[0]
                chain_key = (res.unit.group_key, ck)
                tail_cs = bool_only_mm_chains.pop(chain_key, None)
                if tail_cs:
                    g = group_info[res.unit.group_key]
                    with g["lock"]:
                        c_res = g["cases_by_key"].get(ck)
                    if (
                        c_res is not None
                        and c_res.get("supported")
                        and c_res.get("mm_idle_exhausted_episodes") == 0
                    ):
                        # Zero-bias saturation: solver never observed (mm_left==0 && mm_charges==0)
                        for dc in tail_cs:
                            _store_cloned_case(res.unit.group_key, dc, c_res)
                        mm_bool_skipped_total += len(tail_cs)
                        print(
                            f"    [MM-SAT] {res.unit.group_key} {ck}: mm_idle_exhausted=0 -> cloned {len(tail_cs)} higher-c case(s)",
                            flush=True,
                        )
                        return None
                    # Otherwise dynamically enqueue the next c level immediately (zero barrier)
                    next_c = tail_cs[0]
                    rest_cs = tail_cs[1:]
                    if rest_cs:
                        bool_only_mm_chains[(res.unit.group_key, next_c.case_key)] = rest_cs
                    spec_u: SolverSpec = g["spec"]
                    sid_u = spec_u.solver_id
                    t_req = (
                        estimate_craftzero_case_threads(next_c.ssh_charges, args.max_cores, sid_u)
                        if sid_u.startswith("craftzero")
                        else min(spec_u.threads, args.max_cores)
                    )
                    est_ram = (
                        estimate_craftzero_case_ram_gib(next_c.ssh_charges, sid_u)
                        if sid_u.startswith("craftzero")
                        else spec_u.est_ram_gib
                    )
                    return [
                        WorkUnit(
                            unit_id=f"{res.unit.group_key}#mm_chain({next_c.case_key})",
                            group_key=res.unit.group_key,
                            solver_id=sid_u,
                            profile=res.unit.profile,
                            case_keys=[next_c.case_key],
                            req_cores=t_req,
                            est_ram_gib=est_ram,
                            est_wall_s=estimate_case_wall_s(spec_u, next_c, args.episodes) + 1000.0,
                            payload={"threads": t_req, "cases": [next_c], "mm_chain": True},
                        )
                    ]
            return None

        try:
            scheduler.run_all(all_units, execute_unit, on_complete=on_done)
        finally:
            if worker_pool is not None:
                worker_pool.close_all()
    elif worker_pool is not None:
        worker_pool.close_all()

    # Materialize direct capability clones (from both freshly run and L3-cached canonical cases)
    if not args.dp_only and clone_dependents:
        for (src_gkey, src_ck), dep_list in clone_dependents.items():
            src_g = group_info[src_gkey]
            if src_g["failed"]:
                continue
            src_case = src_g["cases_by_key"].get(src_ck)
            if src_case is None:
                continue
            for dst_gkey, dst_cinfo in dep_list:
                _store_cloned_case(dst_gkey, dst_cinfo, src_case)

    # Materialize macro reuse (both persistent macro_solve cache hits and canonical->175x dependents)
    # via real Rust SimEngine replay (`--reuse-macro-from` + `--reused-macro-meta`, zero cold-start!)
    if not args.dp_only and (macro_replay_dependents or cached_macro_replay_batches):
        replay_batches: dict[str, dict[str, dict[str, Any]]] = {
            gk: dict(rmap) for gk, rmap in cached_macro_replay_batches.items()
        }
        for (src_gkey, src_ck), dep_list in macro_replay_dependents.items():
            src_g = group_info[src_gkey]
            if src_g["failed"]:
                continue
            src_case = src_g["cases_by_key"].get(src_ck)
            if src_case is None:
                continue
            src_cinfo = src_g["cinfo_by_key"][src_ck]
            src_good_bonus = bool((src_cinfo.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
            for dst_gkey, dst_cinfo in dep_list:
                dst_good_bonus = bool((dst_cinfo.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
                if not src_case.get("supported"):
                    _store_cloned_case(dst_gkey, dst_cinfo, src_case)
                elif dst_good_bonus == src_good_bonus and src_case.get("macro_actions") is None:
                    # Same profile & legacy cache without macro_actions -> identical replay
                    _store_cloned_case(dst_gkey, dst_cinfo, src_case)
                else:
                    replay_batches.setdefault(dst_gkey, {})[dst_cinfo.case_key] = make_reused_macro_entry(src_case)

        def _run_macro_replay_batch(dst_gkey: str, reuse_map: dict[str, dict[str, Any]]) -> tuple[str, bool, str]:
            dg = group_info[dst_gkey]
            dspec: SolverSpec = dg["spec"]
            with tempfile.NamedTemporaryFile(
                prefix=f"macro_reuse_map_{dspec.solver_id}_", suffix=".json", delete=False
            ) as mf:
                map_path = Path(mf.name)
            with tempfile.NamedTemporaryFile(
                prefix=f"macro_replay_out_{dspec.solver_id}_", suffix=".json", delete=False
            ) as of:
                out_path = Path(of.name)
            meta_path: Path | None = None
            hello_meta = probed_hello.get(dspec.solver_id) or macro_replay_hellos.get(dspec.solver_id)
            try:
                map_path.write_text(json.dumps(reuse_map, ensure_ascii=False), encoding="utf-8")
                if hello_meta is not None:
                    with tempfile.NamedTemporaryFile(
                        prefix=f"macro_reuse_meta_{dspec.solver_id}_", suffix=".json", delete=False
                    ) as hmf:
                        meta_path = Path(hmf.name)
                    meta_path.write_text(json.dumps(hello_meta, ensure_ascii=False), encoding="utf-8")
                cmd = [
                    str(RUNNER),
                    "--mode",
                    "cosmic-sweep",
                    "--mission-dataset",
                    str(MISSION_DATASET),
                    "--profile",
                    dg["profile"],
                    "--solver-cmd",
                    dspec.solver_cmd,
                    "--solver-id",
                    dspec.solver_id,
                    "--solver-label",
                    dspec.solver_label,
                    "--episodes",
                    str(args.episodes),
                    "--budget-ms",
                    str(dspec.budget_ms),
                    "--macro-budget-ms",
                    str(dspec.macro_budget_ms),
                    "--threads",
                    str(min(dspec.threads, args.max_cores)),
                    "--max-steps",
                    str(args.max_steps),
                    "--env-salt",
                    hex(env_salt),
                    "--orb-model-override",
                    args.orb_model,
                    "--only-cases",
                    ",".join(reuse_map.keys()),
                    "--reuse-macro-from",
                    str(map_path),
                    "--out",
                    str(out_path),
                ]
                if meta_path is not None:
                    cmd.extend(["--reused-macro-meta", str(meta_path)])
                if not args.no_pin and core_pool.control_logical_cpus:
                    cmd.extend(["--runner-pin-cores", format_core_list(core_pool.control_logical_cpus)])
                proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
                    with dg["lock"]:
                        dg["failed"] = True
                    return (dst_gkey, False, f"macro replay rc={proc.returncode}: {' | '.join(err)}")
                rep = json.loads(out_path.read_text(encoding="utf-8"))
                rep_meta = rep.get("meta", {})
                with dg["lock"]:
                    if dg["base_meta"] is None:
                        dg["base_meta"] = rep_meta
                    for c_res in rep.get("cases", []):
                        ck = c_res["case_key"]
                        dg["cases_by_key"][ck] = c_res
                        digest = dg["hashes_by_key"].get(ck)
                        if digest is not None and not args.no_cache:
                            cache.put(
                                "cosmic_sweep",
                                dspec.solver_id,
                                digest,
                                c_res,
                                cache_meta={
                                    "solver_id": dspec.solver_id,
                                    "solver_label": dspec.solver_label,
                                    "solver_name": rep_meta.get("solver_name"),
                                    "solver_mode": rep_meta.get("solver_mode"),
                                    "solver_device": rep_meta.get("solver_device"),
                                    "solver_version": rep_meta.get("solver_version"),
                                    "solver_capabilities": rep_meta.get("solver_capabilities"),
                                    "hardware": rep_meta.get("hardware"),
                                    "profile": dg["profile"],
                                    "case_key": ck,
                                    "reused_macro": True,
                                },
                            )
                return (dst_gkey, True, f"replayed {len(reuse_map)} macro case(s)")
            finally:
                map_path.unlink(missing_ok=True)
                out_path.unlink(missing_ok=True)
                if meta_path is not None:
                    meta_path.unlink(missing_ok=True)

        if replay_batches:
            max_rw = min(8, max(1, core_pool.capacity), len(replay_batches))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_rw) as rex:
                futs = [
                    rex.submit(_run_macro_replay_batch, dg_k, rmap)
                    for dg_k, rmap in replay_batches.items()
                ]
                for fut in concurrent.futures.as_completed(futs):
                    dg_k, ok_r, msg_r = fut.result()
                    if not ok_r:
                        failures.append((dg_k, msg_r))
                        print(f"  [REPLAY FAIL] {dg_k}: {msg_r}", file=sys.stderr, flush=True)
                    else:
                        print(f"  [REPLAY OK]   {dg_k:42s} {msg_r}", flush=True)

    # Assemble complete sweep JSONs from cache + new shard results and run offline DP in parallel
    def _assemble_and_dp(group_key: str, g: dict[str, Any]) -> tuple[str, bool, str]:
        if g["failed"]:
            return (group_key, False, "skipped due to sweep failure")
        spec: SolverSpec = g["spec"]
        sweep_path: Path = g["sweep_path"]
        dp_path: Path = g["dp_path"]
        sweep_path.parent.mkdir(parents=True, exist_ok=True)

        if not args.dp_only:
            missing_after = [k for k in g["ordered_keys"] if k not in g["cases_by_key"]]
            if missing_after:
                return (group_key, False, f"missing {len(missing_after)} case(s) after sweep")

            base_meta = g["base_meta"]
            if base_meta is None:
                # 100% L3 cache hit: synthesize meta from existing sweep or cache metadata
                if sweep_path.is_file():
                    try:
                        base_meta = json.loads(sweep_path.read_text(encoding="utf-8")).get("meta")
                    except (OSError, json.JSONDecodeError):
                        base_meta = None
                if base_meta is None:
                    # Read solver metadata safely from first available cached entry
                    cmeta: dict[str, Any] = {}
                    for cand_k in g["ordered_keys"]:
                        cand_h = g["hashes_by_key"].get(cand_k)
                        if not cand_h:
                            continue
                        cpath = cache.entry_path("cosmic_sweep", spec.solver_id, cand_h)
                        try:
                            cmeta = json.loads(cpath.read_text(encoding="utf-8")).get("cache_meta", {})
                            if cmeta:
                                break
                        except (OSError, json.JSONDecodeError):
                            continue
                    probed = probed_hello.get(spec.solver_id) or {}
                    base_meta = {
                        "schema_version": "cosmic_sweep_v1",
                        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "solver_id": spec.solver_id,
                        "solver_label": spec.solver_label,
                        "solver_name": cmeta.get("solver_name") or probed.get("solver_name") or spec.solver_label,
                        "solver_mode": cmeta.get("solver_mode") or probed.get("mode") or "step",
                        "solver_device": cmeta.get("solver_device") or probed.get("device") or "cpu",
                        "solver_version": cmeta.get("solver_version") or probed.get("version") or "cached",
                        "solver_capabilities": cmeta.get("solver_capabilities")
                        or probed.get("capabilities")
                        or {"mission_context": False},
                        "solver_cmd": spec.solver_cmd,
                        "mission_dataset_path": str(MISSION_DATASET),
                        "profile": g["profile"],
                        "episodes_per_case": args.episodes,
                        "max_steps": args.max_steps,
                        "seed_isolation": "sha256_domain_separated_v2",
                        "seed_domain_env": "cosmic-sweep-env-v1:",
                        "seed_domain_solver": "cosmic-sweep-solver-v1:",
                        "env_salt_mode": "default_public_salt" if env_salt == DEFAULT_ENV_SALT else "custom_cli_salt",
                        "orb_model_override": args.orb_model,
                        "budget_ms": spec.budget_ms,
                        "macro_budget_ms": spec.macro_budget_ms,
                        "threads": spec.threads,
                        "isolate_per_case": spec.isolate_per_mission,
                        "force_specialist": False,
                        "condition_model_override": None,
                        "macro_shadow_policy": "subsequent_uncached_solve_overrun",
                        "only_missions": only_missions,
                        "only_recipes": only_recipes,
                        "hardware": cmeta.get("hardware") or {
                            "cpu_model": "",
                            "cpu_logical_cores": os.cpu_count() or 1,
                            "mem_total_mib": 0.0,
                            "hostname": "",
                            "kernel": "",
                        },
                    }
            else:
                base_meta = dict(base_meta)
                base_meta["only_missions"] = only_missions
                base_meta["only_recipes"] = only_recipes
                base_meta["threads"] = spec.threads
                base_meta.setdefault("force_specialist", False)
                base_meta.setdefault("condition_model_override", None)
                base_meta.setdefault("macro_shadow_policy", "subsequent_uncached_solve_overrun")

            total_wall_ms = g["wall_ms"] if g["base_meta"] is not None else 0.0
            merged = merge_sweep_cases_to_report(
                base_meta=base_meta,
                ordered_case_keys=g["ordered_keys"],
                cases_by_key=g["cases_by_key"],
                total_wall_ms=total_wall_ms,
            )
            merged["meta"]["assembled_from_l3_cache_only"] = g["base_meta"] is None
            tmp_sw = sweep_path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
            tmp_sw.write_text(json.dumps(merged, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_sw, sweep_path)

        if not sweep_path.is_file():
            return (group_key, False, f"missing sweep JSON {sweep_path}")

        cmd_dp = [
            str(RUNNER),
            "--mode",
            "cosmic-dp",
            "--mission-dataset",
            str(MISSION_DATASET),
            "--sweep-input",
            str(sweep_path),
            "--out",
            str(dp_path),
        ]
        if only_missions:
            cmd_dp.extend(["--only-missions", ",".join(only_missions)])
        proc_dp = subprocess.run(cmd_dp, cwd=str(BASE), env=base_env, capture_output=True, text=True)
        if proc_dp.returncode != 0:
            err = (proc_dp.stderr or proc_dp.stdout or "").strip().splitlines()[-4:]
            return (group_key, False, f"DP failed: {' | '.join(err)}")
        last = (proc_dp.stderr or "").strip().splitlines()
        return (group_key, True, last[-1] if last else "")

    dp_workers = min(12, max(1, core_pool.capacity), max(1, len(group_info)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=dp_workers) as dp_ex:
        dp_futs = [
            dp_ex.submit(_assemble_and_dp, gk, gv)
            for gk, gv in group_info.items()
            if not gv["failed"]
        ]
        for fut in concurrent.futures.as_completed(dp_futs):
            gk, ok_dp, msg_dp = fut.result()
            if not ok_dp:
                failures.append((gk, msg_dp))
            else:
                print(f"  [DP OK] {gk:42s} {msg_dp}", flush=True)

    total_sec = time.monotonic() - t_suite0
    print(
        f"\n[cosmic-sweep-suite] finished {len(group_info)} group(s) in {total_sec:.2f}s "
        f"(L3 cached={total_cases_cached}/{total_cases_planned}, cap_clones={total_cases_dedup_clones}, "
        f"macro_replays={total_cases_macro_replays}, mm_bool_sat_skipped={mm_bool_skipped_total}) "
        f"| failures={len(failures)}"
    )
    if failures:
        for k, m in failures:
            print(f"  FAILED: {k}: {m}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
