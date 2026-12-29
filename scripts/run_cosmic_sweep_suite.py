#!/usr/bin/env python3
"""
Orchestrate Cosmic Exploration Pass 1:
  1) Single-craft `(recipe_id, init_quality, c)` sweep via `bench-runner --mode cosmic-sweep`
  2) Decoupled offline Bellman DP evaluation via `bench-runner --mode cosmic-dp`
     (reusing `runner/src/mission/scoring.rs` CN 7.55 rules across standard_live,
      standard_live_shadow, and ideal_gcd x dp_optimal / passthrough / even_cap / zero_duty / cap_first / cap_second)

Supports all 13 active 7.x solvers x 3 gear profiles (`current_lv100_175tool`, `era_bis`, `era_bis_bare`),
with resumable execution (`--resume` default on, `--force` to rerun), wave-based core/RAM throttling,
and automatic DP generation immediately after each sweep finishes.

Default outputs land in (ignored by .gitignore):
  results/cosmic_sweep/<profile>/<solver_id>.sweep.json
  results/cosmic_sweep/<profile>/<solver_id>.dp.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# Reuse exact solver catalog & host detection from run_cosmic_mission_suite.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_cosmic_mission_suite import (  # noqa: E402
    BASE,
    DEFAULT_ENV_SALT,
    DEFAULT_MAX_STEPS,
    DEFAULT_PROFILES,
    MISSION_DATASET,
    RUNNER,
    VALID_PROFILES,
    WAVE_ORDER,
    SolverSpec,
    build_cosmic_solver_catalog,
    default_max_cores,
    detect_host_ram_gib,
    parse_csv_choices,
    parse_env_salt,
)

DEFAULT_OUT_DIR = BASE / "results/cosmic_sweep"


@dataclass(frozen=True)
class PlannedSweepJob:
    job_key: str
    spec: SolverSpec
    profile: str
    sweep_path: Path
    dp_path: Path
    only_missions: list[str] | None
    only_recipes: list[str] | None


def is_valid_json_file(path: Path, expected_schema: str) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("meta", {}).get("schema_version") == expected_schema
    except (OSError, json.JSONDecodeError):
        return False


def build_sweep_cmd(
    job: PlannedSweepJob,
    *,
    episodes: int,
    max_steps: int,
    env_salt: int,
    orb_model: str,
) -> list[str]:
    s = job.spec
    cmd = [
        str(RUNNER),
        "--mode",
        "cosmic-sweep",
        "--mission-dataset",
        str(MISSION_DATASET),
        "--profile",
        job.profile,
        "--solver-cmd",
        s.solver_cmd,
        "--solver-id",
        s.solver_id,
        "--solver-label",
        s.solver_label,
        "--episodes",
        str(episodes),
        "--budget-ms",
        str(s.budget_ms),
        "--macro-budget-ms",
        str(s.macro_budget_ms),
        "--prepare-timeout-ms",
        str(s.prepare_timeout_ms),
        "--step-timeout-grace-ms",
        str(s.step_timeout_grace_ms),
        "--macro-timeout-grace-ms",
        str(s.macro_timeout_grace_ms),
        "--threads",
        str(s.threads),
        "--max-steps",
        str(max_steps),
        "--env-salt",
        hex(env_salt),
        "--orb-model-override",
        orb_model,
        "--out",
        str(job.sweep_path),
    ]
    if s.isolate_per_mission:
        cmd.append("--isolate-per-recipe")
    if job.only_missions:
        cmd.extend(["--only-missions", ",".join(job.only_missions)])
    if job.only_recipes:
        cmd.extend(["--only-recipes", ",".join(job.only_recipes)])
    return cmd


def build_dp_cmd(job: PlannedSweepJob) -> list[str]:
    cmd = [
        str(RUNNER),
        "--mode",
        "cosmic-dp",
        "--mission-dataset",
        str(MISSION_DATASET),
        "--sweep-input",
        str(job.sweep_path),
        "--out",
        str(job.dp_path),
    ]
    if job.only_missions:
        cmd.extend(["--only-missions", ",".join(job.only_missions)])
    return cmd


def run_single_job(
    job: PlannedSweepJob,
    *,
    episodes: int,
    max_steps: int,
    env_salt: int,
    orb_model: str,
    resume: bool,
    force: bool,
    dp_only: bool,
) -> tuple[str, bool, float, str]:
    t0 = time.monotonic()
    job.sweep_path.parent.mkdir(parents=True, exist_ok=True)
    job.dp_path.parent.mkdir(parents=True, exist_ok=True)

    sweep_ready = (not force) and resume and is_valid_json_file(job.sweep_path, "cosmic_sweep_v1")
    dp_ready = (not force) and resume and is_valid_json_file(job.dp_path, "cosmic_dp_v1")

    if sweep_ready and dp_ready:
        return (job.job_key, True, 0.0, "SKIP (sweep+dp cached)")

    env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        env.pop(k, None)
    env["BENCH_ROOT"] = str(BASE)

    if not sweep_ready:
        if dp_only:
            return (job.job_key, False, 0.0, f"ERROR: missing sweep file {job.sweep_path}")
        cmd_sweep = build_sweep_cmd(
            job,
            episodes=episodes,
            max_steps=max_steps,
            env_salt=env_salt,
            orb_model=orb_model,
        )
        proc = subprocess.run(cmd_sweep, cwd=str(BASE), env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
            return (
                job.job_key,
                False,
                time.monotonic() - t0,
                f"SWEEP FAILED (rc={proc.returncode}): {' | '.join(err)}",
            )

    cmd_dp = build_dp_cmd(job)
    proc_dp = subprocess.run(cmd_dp, cwd=str(BASE), env=env, capture_output=True, text=True)
    elapsed = time.monotonic() - t0
    if proc_dp.returncode != 0:
        err = (proc_dp.stderr or proc_dp.stdout or "").strip().splitlines()[-8:]
        return (
            job.job_key,
            False,
            elapsed,
            f"DP FAILED (rc={proc_dp.returncode}): {' | '.join(err)}",
        )

    last_line = (proc_dp.stderr or "").strip().splitlines()
    summary_line = last_line[-1] if last_line else "OK"
    tag = "DP-ONLY" if sweep_ready else "SWEEP+DP"
    return (job.job_key, True, elapsed, f"{tag} OK | {summary_line}")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Orchestrate Cosmic Exploration Pass 1 sweep + offline Bellman DP evaluation."
    )
    ap.add_argument(
        "--solvers",
        "--only-solvers",
        dest="solvers",
        default=None,
        help="Comma-separated solver IDs to run (default: all 13 active 7.x solvers).",
    )
    ap.add_argument(
        "--profiles",
        default=",".join(DEFAULT_PROFILES),
        help=f"Comma-separated gear profiles (default: {','.join(DEFAULT_PROFILES)}).",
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
        "--max-cores",
        type=int,
        default=default_max_cores(),
        help="Maximum concurrent CPU threads budget across parallel jobs.",
    )
    ap.add_argument(
        "--max-ram-gib",
        type=float,
        default=min(22.0, detect_host_ram_gib() * 0.8),
        help="Maximum concurrent estimated RAM budget in GiB.",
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
        help="Skip already-completed valid sweep/dp JSON outputs (default: True).",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Force rerun even when valid sweep/dp JSON outputs already exist.",
    )
    ap.add_argument(
        "--dp-only",
        action="store_true",
        help="Only recompute offline DP JSONs from existing sweep JSONs.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned wave schedule and commands without executing.",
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
                f"  - {sid:24s} wave={s.wave:2s} threads={s.threads} "
                f"ram~{s.est_ram_gib:.2f}GiB  label={s.solver_label}"
            )
        return 0

    profiles = parse_csv_choices(args.profiles, VALID_PROFILES, "--profiles")
    if args.solvers:
        solver_ids = parse_csv_choices(args.solvers, tuple(catalog.keys()), "--solvers")
    else:
        solver_ids = list(catalog.keys())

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

    jobs: list[PlannedSweepJob] = []
    for profile in profiles:
        for sid in solver_ids:
            spec = catalog[sid]
            prof_dir = args.out_dir / profile
            jobs.append(
                PlannedSweepJob(
                    job_key=f"{profile}/{sid}",
                    spec=spec,
                    profile=profile,
                    sweep_path=prof_dir / f"{sid}.sweep.json",
                    dp_path=prof_dir / f"{sid}.dp.json",
                    only_missions=only_missions,
                    only_recipes=only_recipes,
                )
            )

    # Group by wave for clean resource isolation (e.g. Wave D CraftZero solo, Wave B2 Raphael Optimal solo)
    by_wave: dict[str, list[PlannedSweepJob]] = {w: [] for w in WAVE_ORDER}
    for j in jobs:
        by_wave.setdefault(j.spec.wave, []).append(j)

    print(
        f"[cosmic-sweep-suite] total_jobs={len(jobs)} | solvers={len(solver_ids)} | "
        f"profiles={profiles} | episodes={args.episodes} | "
        f"max_cores={args.max_cores} | max_ram_gib={args.max_ram_gib:.1f} | out={args.out_dir}"
    )

    if args.dry_run:
        for w in WAVE_ORDER:
            wjobs = by_wave.get(w, [])
            if not wjobs:
                continue
            max_par = 1
            sample = wjobs[0].spec
            if w not in ("B2", "D"):
                by_cpu = max(1, args.max_cores // max(1, sample.threads))
                by_ram = max(1, int(args.max_ram_gib // max(0.2, sample.est_ram_gib)))
                max_par = max(1, min(by_cpu, by_ram, len(wjobs)))
            print(f"\n=== Wave {w} ({len(wjobs)} jobs, max_parallel={max_par}) ===")
            for j in wjobs:
                cached = args.resume and (not args.force) and is_valid_json_file(
                    j.sweep_path, "cosmic_sweep_v1"
                ) and is_valid_json_file(j.dp_path, "cosmic_dp_v1")
                status = "CACHED" if cached else "RUN"
                print(f"  [{status:6s}] {j.job_key:44s} -> {j.sweep_path.name}, {j.dp_path.name}")
        return 0

    if not RUNNER.is_file():
        print(f"ERROR: bench-runner release binary not found at {RUNNER}", file=sys.stderr)
        print("Build it with: cd runner && unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE && cargo build --release", file=sys.stderr)
        return 2

    signal.signal(signal.SIGINT, signal.default_int_handler)

    t_suite0 = time.monotonic()
    failures: list[tuple[str, str]] = []
    completed = 0

    for w in WAVE_ORDER:
        wjobs = by_wave.get(w, [])
        if not wjobs:
            continue
        sample = wjobs[0].spec
        if w in ("B2", "D"):
            max_workers = 1
        else:
            by_cpu = max(1, args.max_cores // max(1, sample.threads))
            by_ram = max(1, int(args.max_ram_gib // max(0.2, sample.est_ram_gib)))
            max_workers = max(1, min(by_cpu, by_ram, len(wjobs)))

        print(f"\n>>> Starting Wave {w}: {len(wjobs)} job(s), workers={max_workers}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(
                    run_single_job,
                    j,
                    episodes=args.episodes,
                    max_steps=args.max_steps,
                    env_salt=env_salt,
                    orb_model=args.orb_model,
                    resume=args.resume,
                    force=args.force,
                    dp_only=args.dp_only,
                ): j
                for j in wjobs
            }
            for fut in concurrent.futures.as_completed(futs):
                key, ok, elapsed, msg = fut.result()
                completed += 1
                mark = "OK" if ok else "FAIL"
                print(f"  [{completed:3d}/{len(jobs)}] [{mark}] {key:42s} ({elapsed:6.1f}s) {msg}")
                if not ok:
                    failures.append((key, msg))

    total_sec = time.monotonic() - t_suite0
    print(
        f"\n[cosmic-sweep-suite] finished {completed}/{len(jobs)} jobs in {total_sec:.1f}s | failures={len(failures)}"
    )
    if failures:
        for k, m in failures:
            print(f"  FAILED: {k}: {m}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
