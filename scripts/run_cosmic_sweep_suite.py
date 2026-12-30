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
    WorkUnit,
    default_safe_max_cores,
    estimate_craftzero_case_ram_gib,
    estimate_craftzero_case_threads,
    estimate_craftzero_oracle_prep_sec,
    format_core_list,
    merge_sweep_cases_to_report,
    pin_self_to_cores,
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


def estimate_case_wall_s(spec: SolverSpec, case_info: DerivedCaseInfo, episodes: int) -> float:
    sid = spec.solver_id
    if sid == "craftzero-v2-0":
        return max(0.05, episodes * 0.004)
    if sid.startswith("craftzero-v2-"):
        return estimate_craftzero_oracle_prep_sec(case_info.ssh_charges, sid) + episodes * 35.0 * 0.035
    if sid.startswith("craftzero"):
        return estimate_craftzero_oracle_prep_sec(case_info.ssh_charges, sid) + episodes * 33.0 * 0.025
    if sid in ("icexiv-pure-rl", "ruri-g1-onnx"):
        return max(0.05, episodes * 0.004)
    if sid.startswith("sirencraft"):
        return max(0.2, episodes * 0.06)
    if sid.startswith("artisan"):
        return max(0.2, episodes * 0.08)
    if sid.startswith("raphael") or sid == "craftimizer-macro":
        return 6.0 if case_info.charge_cap <= 1 else 14.0
    # Timed step search solvers
    eff_step_ms = spec.budget_ms * (0.55 if "puct" in sid else 0.85)
    return max(0.5, episodes * 33.0 * eff_step_ms / 1000.0)


def build_shards_for_job(
    spec: SolverSpec,
    profile: str,
    missing_cases: list[DerivedCaseInfo],
    *,
    episodes: int,
    max_cores: int,
) -> list[WorkUnit]:
    """Partition uncached cases into sticky LPT work units (same case episodes never split)."""
    if not missing_cases:
        return []

    sid = spec.solver_id
    units: list[WorkUnit] = []
    group_key = f"{profile}/{sid}"

    if sid == "craftzero-v2-0":
        # Ultra-fast pure-net (<2s per profile): run all missing cases in one 1T unit
        units.append(
            WorkUnit(
                unit_id=f"{group_key}#all",
                group_key=group_key,
                solver_id=sid,
                profile=profile,
                case_keys=[c.case_key for c in missing_cases],
                req_cores=1,
                est_ram_gib=0.20,
                est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in missing_cases),
                payload={"threads": 1, "cases": missing_cases},
            )
        )
        return units

    if sid.startswith("craftzero-v2-"):
        # Table-free CraftZero v2: 1T, ~0.30 GiB RAM, no ssh table explosion -> balanced 4-case shards
        ordered = sorted(missing_cases, key=lambda c: (c.recipe_id, c.charge_cap))
        chunk_sz = 4
        for idx in range(0, len(ordered), chunk_sz):
            grp = ordered[idx : idx + chunk_sz]
            units.append(
                WorkUnit(
                    unit_id=f"{group_key}#s{idx // chunk_sz}",
                    group_key=group_key,
                    solver_id=sid,
                    profile=profile,
                    case_keys=[c.case_key for c in grp],
                    req_cores=1,
                    est_ram_gib=estimate_craftzero_case_ram_gib(0, sid),
                    est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in grp),
                    payload={"threads": 1, "cases": grp},
                )
            )
        return units

    if sid.startswith("craftzero"):
        # Legacy table-mode CraftZero: heavy ssh>=3 cases become 1-case shards at the front (4T, dynamic RAM);
        # lighter ssh<=2 cases group into 2-4 case shards ordered by (recipe_id, c) at 2T.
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
                    est_wall_s=estimate_case_wall_s(spec, c, episodes),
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
                    est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in grp),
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
                est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in missing_cases),
                payload={"threads": min(spec.threads, max_cores), "cases": missing_cases},
            )
        )
        return units

    if sid == "raphael-optimal":
        # Exclusive RSS measurement for Raphael Exact Optimal
        units.append(
            WorkUnit(
                unit_id=f"{group_key}#all",
                group_key=group_key,
                solver_id=sid,
                profile=profile,
                case_keys=[c.case_key for c in missing_cases],
                req_cores=min(spec.threads, max_cores),
                est_ram_gib=spec.est_ram_gib,
                est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in missing_cases),
                exclusive_rss=True,
                payload={"threads": min(spec.threads, max_cores), "cases": missing_cases},
            )
        )
        return units

    # Search / macro solvers (icexiv-sh-det-*, icexiv-puct-*, icexiv-heuristic-*, craftimizer-*, raphael-backload):
    # Split into balanced shards of ~4-5 cases so all 12 physical cores stay saturated with minimal tail.
    target_chunk = 4 if episodes >= 20 else max(4, len(missing_cases))
    if sid in ("raphael-backload", "craftimizer-macro"):
        target_chunk = 10
    ordered = sorted(missing_cases, key=lambda c: (-estimate_case_wall_s(spec, c, episodes), c.case_key))
    for idx in range(0, len(ordered), target_chunk):
        grp = ordered[idx : idx + target_chunk]
        t_req = min(spec.threads, max_cores)
        units.append(
            WorkUnit(
                unit_id=f"{group_key}#s{idx // target_chunk}",
                group_key=group_key,
                solver_id=sid,
                profile=profile,
                case_keys=[c.case_key for c in grp],
                req_cores=t_req,
                est_ram_gib=spec.est_ram_gib,
                est_wall_s=sum(estimate_case_wall_s(spec, c, episodes) for c in grp),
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
    runner_sha = hasher.sha256_file(RUNNER) if RUNNER.is_file() else "dry-run-no-runner"
    solver_fps: dict[str, tuple[list[str], str, str | None]] = {
        sid: hasher.fingerprint_solver_cmd(catalog[sid].solver_cmd) for sid in solver_ids
    }

    # Plan all (profile, solver_id) groups and check L3 case cache
    group_info: dict[str, dict[str, Any]] = {}
    all_units: list[WorkUnit] = []
    total_cases_planned = 0
    total_cases_cached = 0

    for profile in profiles:
        derived_cases = derive_cosmic_sweep_cases(
            ds, profile, only_missions=only_missions, only_recipes=only_recipes
        )
        for sid in solver_ids:
            spec = catalog[sid]
            group_key = f"{profile}/{sid}"
            norm_args, adapter_sha, weights_sha = solver_fps[sid]
            prof_dir = args.out_dir / profile
            sweep_path = prof_dir / f"{sid}.sweep.json"
            dp_path = prof_dir / f"{sid}.dp.json"

            cases_by_key: dict[str, dict[str, Any]] = {}
            hashes_by_key: dict[str, str] = {}
            missing: list[DerivedCaseInfo] = []

            for cinfo in derived_cases:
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
                else:
                    missing.append(cinfo)

            group_info[group_key] = {
                "profile": profile,
                "spec": spec,
                "sweep_path": sweep_path,
                "dp_path": dp_path,
                "ordered_keys": [c.case_key for c in derived_cases],
                "cases_by_key": cases_by_key,
                "hashes_by_key": hashes_by_key,
                "base_meta": None,
                "wall_ms": 0.0,
                "lock": threading.Lock(),
                "failed": False,
            }

            if not args.dp_only:
                all_units.extend(
                    build_shards_for_job(
                        spec, profile, missing, episodes=args.episodes, max_cores=args.max_cores
                    )
                )

    print(
        f"[cosmic-sweep-suite] groups={len(group_info)} | cases={total_cases_planned} "
        f"(L3 cached={total_cases_cached}, to_run={total_cases_planned - total_cases_cached}) | "
        f"L1_units={len(all_units)} | L2_cores={core_pool.managed_cores} "
        f"(control={core_pool.control_cores}) | max_ram={args.max_ram_gib:.1f}GiB | out={args.out_dir}"
    )

    if args.dry_run:
        ordered_units = sorted(all_units, key=lambda u: (-u.est_wall_s, -u.est_ram_gib, u.unit_id))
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

    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    def execute_unit(unit: WorkUnit, cores: list[int]) -> tuple[bool, str, Any]:
        g = group_info[unit.group_key]
        spec: SolverSpec = g["spec"]
        threads_req = int(unit.payload["threads"])

        with tempfile.NamedTemporaryFile(
            prefix=f"cosmic_shard_{spec.solver_id}_", suffix=".json", delete=False
        ) as tf:
            tmp_out = Path(tf.name)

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

        try:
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
            return (True, f"cases={len(shard_cases)} cores={format_core_list(cores)}", None)
        finally:
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass

    t_suite0 = time.monotonic()
    failures: list[tuple[str, str]] = []

    if all_units:
        scheduler = LptScheduler(core_pool=core_pool, max_ram_gib=args.max_ram_gib)

        def on_done(res, done_n: int, tot_n: int) -> None:
            mark = "OK" if res.ok else "FAIL"
            print(
                f"  [{done_n:3d}/{tot_n}] [{mark}] {res.unit.unit_id:50s} "
                f"({res.elapsed_s:6.1f}s) {res.message}",
                flush=True,
            )
            if not res.ok:
                failures.append((res.unit.unit_id, res.message))

        scheduler.run_all(all_units, execute_unit, on_complete=on_done)

    # Assemble complete sweep JSONs from cache + new shard results and run offline DP
    for group_key, g in group_info.items():
        if g["failed"]:
            continue
        spec: SolverSpec = g["spec"]
        sweep_path: Path = g["sweep_path"]
        dp_path: Path = g["dp_path"]
        sweep_path.parent.mkdir(parents=True, exist_ok=True)

        if not args.dp_only:
            missing_after = [k for k in g["ordered_keys"] if k not in g["cases_by_key"]]
            if missing_after:
                failures.append((group_key, f"missing {len(missing_after)} case(s) after sweep"))
                continue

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
                    base_meta = {
                        "schema_version": "cosmic_sweep_v1",
                        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "solver_id": spec.solver_id,
                        "solver_label": spec.solver_label,
                        "solver_name": cmeta.get("solver_name") or spec.solver_label,
                        "solver_mode": cmeta.get("solver_mode") or "step",
                        "solver_device": cmeta.get("solver_device") or "cpu",
                        "solver_version": cmeta.get("solver_version") or "cached",
                        "solver_capabilities": cmeta.get("solver_capabilities") or {"mission_context": False},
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
                # Explicitly normalize shard-merged metadata so --only-cases shards never drop
                # top-level filters or race on per-shard thread counts.
                base_meta = dict(base_meta)
                base_meta["only_missions"] = only_missions
                base_meta["only_recipes"] = only_recipes
                base_meta["threads"] = spec.threads
                base_meta.setdefault("force_specialist", False)
                base_meta.setdefault("condition_model_override", None)
                base_meta.setdefault("macro_shadow_policy", "subsequent_uncached_solve_overrun")

            # Preserve clear wall-time semantics: distinguish freshly executed shard time vs cached replay
            total_wall_ms = g["wall_ms"] if g["base_meta"] is not None else 0.0
            merged = merge_sweep_cases_to_report(
                base_meta=base_meta,
                ordered_case_keys=g["ordered_keys"],
                cases_by_key=g["cases_by_key"],
                total_wall_ms=total_wall_ms,
            )
            merged["meta"]["assembled_from_l3_cache_only"] = g["base_meta"] is None
            tmp_sw = sweep_path.with_suffix(f".json.tmp.{os.getpid()}")
            tmp_sw.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_sw, sweep_path)

        if not sweep_path.is_file():
            failures.append((group_key, f"missing sweep JSON {sweep_path}"))
            continue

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
            failures.append((group_key, f"DP failed: {' | '.join(err)}"))
        else:
            last = (proc_dp.stderr or "").strip().splitlines()
            print(f"  [DP OK] {group_key:42s} {last[-1] if last else ''}")

    total_sec = time.monotonic() - t_suite0
    print(
        f"\n[cosmic-sweep-suite] finished {len(group_info)} group(s) in {total_sec:.2f}s "
        f"(L3 cached={total_cases_cached}/{total_cases_planned}) | failures={len(failures)}"
    )
    if failures:
        for k, m in failures:
            print(f"  FAILED: {k}: {m}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
