#!/usr/bin/env python3
"""
Orchestrate Cosmic Exploration full-mission (WKSMissionUnit) multi-solver benchmarks.

Runs bench-runner in --mode mission against dataset/cosmic_missions_7x.json across
configurable gear profiles, timing models, and duty-charge policies:
  - Profiles (default): current_lv100_175tool, era_bis, era_bis_bare
  - Timings  (default): standard_live (optional ideal_gcd sensitivity check)
  - Policies (default): passthrough, even_cap, zero_duty
                        (optional --chain-ablation adds cap_first & cap_second on 4 sequential chains)

Outputs land in:
  results/cosmic_mission/<profile>/<timing>/<policy>/<solver_id>.json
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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_scheduler import (  # noqa: E402
    DEFAULT_INTERACTIVE_RAM_GIB,
    DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB,
    DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB,
    CorePoolAllocator,
    HostCpuTopology,
    default_safe_max_cores,
    format_core_list,
    pin_self_to_cores,
    resolve_effective_no_pin,
)

BASE = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
RUNNER = BASE / "runner/target/release/bench-runner"
MISSION_DATASET = BASE / "dataset/cosmic_missions_7x.json"

DEFAULT_MAX_STEPS = 250
DEFAULT_ENV_SALT = 0x4943455849565632  # ASCII "ICEXIVV2"

PROFILE_SET_CORE3 = ("current_lv100_175tool", "era_bis", "era_bis_bare")
PROFILE_SET_CORE4 = ("pen_fp_sp_175", "pen_fp_ns_150", "pen_no_ns_150", "unm_fp_sp_150")
PROFILE_SET_RES4_8 = (
    "unm_no_ns_150",
    "unm_no_sp_175",
    "unm_fp_ns_175",
    "unm_fp_sp_150",
    "pen_no_ns_175",
    "pen_no_sp_150",
    "pen_fp_ns_150",
    "pen_fp_sp_175",
)
PROFILE_SET_FULL16 = (
    "unm_no_ns_150",
    "unm_no_ns_175",
    "unm_no_sp_150",
    "unm_no_sp_175",
    "unm_fp_ns_150",
    "unm_fp_ns_175",
    "unm_fp_sp_150",
    "unm_fp_sp_175",
    "pen_no_ns_150",
    "pen_no_ns_175",
    "pen_no_sp_150",
    "pen_no_sp_175",
    "pen_fp_ns_150",
    "pen_fp_ns_175",
    "pen_fp_sp_150",
    "pen_fp_sp_175",
)
_DOPT12_EXCLUDED = frozenset(
    {"unm_no_ns_150", "unm_fp_sp_175", "pen_no_sp_150", "pen_fp_ns_175"}
)
PROFILE_SET_DOPT_12 = tuple(p for p in PROFILE_SET_FULL16 if p not in _DOPT12_EXCLUDED)
PROFILE_SETS: dict[str, tuple[str, ...]] = {
    "core3": PROFILE_SET_CORE3,
    "core4": PROFILE_SET_CORE4,
    "res4_8": PROFILE_SET_RES4_8,
    "dopt_12": PROFILE_SET_DOPT_12,
    "full16": PROFILE_SET_FULL16,
}

VALID_PROFILES = PROFILE_SET_CORE3 + PROFILE_SET_FULL16
VALID_TIMINGS = ("standard_live", "ideal_gcd")
VALID_POLICIES = ("auto", "native", "passthrough", "even_cap", "cap_first", "cap_second", "zero_duty")

DEFAULT_PROFILES = PROFILE_SET_CORE3
DEFAULT_TIMINGS = ("standard_live",)
DEFAULT_POLICIES = ("passthrough", "even_cap", "zero_duty")


def load_mission_metadata() -> tuple[list[str], list[str]]:
    data = json.loads(MISSION_DATASET.read_text(encoding="utf-8"))
    all_ids = [m["id"] for m in data["missions"]]
    chain_ids = [m["id"] for m in data["missions"] if m.get("mission_type") == "fixed_chain"]
    return all_ids, chain_ids


def default_max_cores() -> int:
    return default_safe_max_cores()


def detect_host_ram_gib() -> float:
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
    isolate_per_mission: bool = False
    prepare_timeout_ms: int = 90000
    step_timeout_grace_ms: int = 2000
    macro_timeout_grace_ms: int = 5000
    est_ram_gib: float = 0.25


def build_cosmic_solver_catalog(
    *,
    max_cores: int = 24,
    max_ram_gib: float = 24.0,
    raphael_memory_limit_mib: int | None = None,
) -> dict[str, SolverSpec]:
    raphael_threads = max(1, min(4, max_cores))
    craftzero_v2_weights = qpath("solvers/craftzero/weights/craftzero-v2-1230.safetensors")
    craftimizer_macro_threads = max(1, min(4, max_cores))
    craftimizer_step_threads = max(1, min(2, max_cores))
    artisan_threads = max(1, min(4, max_cores))

    if raphael_memory_limit_mib is not None:
        raphael_backload_mib = max(256, raphael_memory_limit_mib)
        raphael_optimal_mib = max(256, raphael_memory_limit_mib)
    else:
        # Fixed canonical memory limits decoupled from --max-ram-gib so interactive (14 GiB)
        # and overnight (20 GiB) runs share identical L3 & macro_solve cache keys.
        raphael_backload_mib = DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB
        raphael_optimal_mib = DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB

    specs = [
        # Wave A: Fast & low-RAM solvers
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
            est_ram_gib=0.15,
        ),
        SolverSpec(
            solver_id="ruri-g1-onnx",
            solver_label="RURI-Craft G1 (ONNX)",
            solver_cmd=qpath("adapters/ruri-craft/ruri-g1-onnx"),
            wave="A",
            budget_ms=10,
            threads=1,
            est_ram_gib=0.20,
        ),
        SolverSpec(
            solver_id="sirencraft-2ply",
            solver_label="SirenCraft (2-ply Expectimax)",
            solver_cmd=f"{qpath('adapters/sirencraft/run.sh')} --depth 2",
            wave="A",
            budget_ms=50,
            threads=1,
            est_ram_gib=0.25,
        ),
        SolverSpec(
            solver_id="artisan-expert",
            solver_label="Artisan (ExpertSolver)",
            solver_cmd=f"{qpath('adapters/artisan/run.sh')} --solver expert",
            wave="A",
            budget_ms=200,
            threads=artisan_threads,
            est_ram_gib=0.25,
        ),
        SolverSpec(
            solver_id="artisan-standard",
            solver_label="Artisan (StandardSolver)",
            solver_cmd=f"{qpath('adapters/artisan/run.sh')} --solver standard",
            wave="A",
            budget_ms=500,
            threads=artisan_threads,
            est_ram_gib=0.25,
        ),
        # Wave B1: Static macro solvers (moderate RAM)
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
            isolate_per_mission=True,
            est_ram_gib=min(3.8, max(1.5, raphael_backload_mib / 1024.0)),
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
            isolate_per_mission=False,
            est_ram_gib=0.50,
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
            isolate_per_mission=True,
            est_ram_gib=min(4.0, max(2.0, raphael_optimal_mib / 1024.0)),
        ),
        # Wave C1: Low-RAM search solvers (pair 1)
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
            est_ram_gib=0.20,
        ),
        SolverSpec(
            solver_id="icexiv-heuristic-20ms",
            solver_label="icexiv-craft (Heuristic MCTS 20ms)",
            solver_cmd=f"{qpath('adapters/icexiv-craft/target/release/adapter-icexiv')} --engine heuristic --budget-ms 20",
            wave="C1",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.20,
        ),
        # Wave C2: Low-RAM search solvers (pair 2)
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
            est_ram_gib=0.20,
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
            est_ram_gib=0.20,
        ),
        # Wave C3: Medium-RAM step search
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
            est_ram_gib=0.40,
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
            est_ram_gib=0.20,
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
            est_ram_gib=0.30,
        ),
    ]
    return {s.solver_id: s for s in specs}


WAVE_ORDER = ("A", "B1", "B2", "C1", "C2", "C3", "D")


@dataclass(frozen=True)
class PlannedMissionJob:
    job_key: str
    spec: SolverSpec
    profile: str
    timing: str
    policy: str
    out_path: Path
    only_missions: list[str] | None


def parse_csv_choices(raw: str, valid: tuple[str, ...], flag_name: str) -> list[str]:
    items = [x.strip() for x in raw.split(",") if x.strip()]
    if not items:
        raise SystemExit(f"ERROR: {flag_name} cannot be empty")
    bad = [x for x in items if x not in valid]
    if bad:
        raise SystemExit(f"ERROR: invalid {flag_name} value(s): {bad}; valid: {list(valid)}")
    # Preserve order, deduplicate
    dedup: list[str] = []
    for x in items:
        if x not in dedup:
            dedup.append(x)
    return dedup


def parse_env_salt(raw: str) -> int:
    s = raw.strip()
    if s.lower().startswith("0x"):
        return int(s, 16)
    return int(s, 10)


def build_runner_cmd(
    job: PlannedMissionJob,
    *,
    episodes: int,
    max_steps: int,
    env_salt: int,
    orb_model: str,
    pin_cores: list[int] | None = None,
    runner_pin_cores: list[int] | None = None,
) -> list[str]:
    s = job.spec
    cmd = [
        str(RUNNER),
        "--mode",
        "mission",
        "--mission-dataset",
        str(MISSION_DATASET),
        "--profile",
        job.profile,
        "--timing-model",
        job.timing,
        "--mission-policy",
        job.policy,
        "--solver-cmd",
        s.solver_cmd,
        "--solver-id",
        s.solver_id,
        "--solver-label",
        s.solver_label,
        "--episodes-mission",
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
        f"0x{env_salt:016x}",
        "--orb-model-override",
        orb_model,
        "--out",
        str(job.out_path),
    ]
    if s.isolate_per_mission:
        cmd.append("--isolate-per-recipe")
    if job.only_missions:
        cmd.extend(["--only-missions", ",".join(job.only_missions)])
    if pin_cores:
        cmd.extend(["--pin-cores", format_core_list(pin_cores)])
    if runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
    return cmd


def check_executables(jobs: list[PlannedMissionJob], *, dry_run: bool) -> None:
    missing: list[str] = []
    if not (RUNNER.is_file() and os.access(RUNNER, os.X_OK)):
        missing.append(f"bench-runner: {RUNNER}")

    checked: set[str] = set()
    for job in jobs:
        argv = shlex.split(job.spec.solver_cmd)
        if not argv:
            missing.append(f"{job.spec.solver_id}: empty solver_cmd")
            continue
        exe = argv[0]
        if exe in checked:
            continue
        checked.add(exe)
        p = Path(exe)
        if not (p.is_file() and os.access(p, os.X_OK)):
            missing.append(f"{job.spec.solver_id}: {exe}")

    if missing:
        lines = "\n  - ".join(missing)
        if dry_run:
            print(f"[DRY-RUN WARN] Missing or non-executable binaries:\n  - {lines}", file=sys.stderr)
        else:
            raise SystemExit(
                f"ERROR: missing or non-executable benchmark binaries:\n  - {lines}\n"
                f"Run `./scripts/setup_solvers.sh` and `./scripts/build_adapters.sh` first."
            )


def wave_concurrency(wave: str, wave_jobs: list[PlannedMissionJob], max_cores: int, max_ram_gib: float) -> int:
    if not wave_jobs:
        return 1
    if wave == "B2":
        return 1
    max_threads = max(j.spec.threads for j in wave_jobs)
    max_ram = max(j.spec.est_ram_gib for j in wave_jobs)
    by_cpu = max(1, max_cores // max(1, max_threads))
    by_ram = max(1, int(max_ram_gib // max(0.25, max_ram)))
    cap = 1 if wave == "D" and max_ram_gib < 8.0 else min(by_cpu, by_ram, len(wave_jobs))
    return max(1, cap)


def execute_job(
    job: PlannedMissionJob,
    *,
    log_dir: Path,
    episodes: int,
    max_steps: int,
    env_salt: int,
    orb_model: str,
    force: bool,
    dry_run: bool,
    core_pool: CorePoolAllocator | None = None,
    no_pin: bool = False,
) -> tuple[str, str]:
    if job.out_path.exists() and not force:
        return job.job_key, f"[SKIP] {job.job_key} -> {job.out_path}"

    ctrl_cores = (
        core_pool.control_logical_cpus
        if (core_pool is not None and not no_pin and core_pool.control_logical_cpus)
        else None
    )
    if dry_run:
        cmd = build_runner_cmd(
            job,
            episodes=episodes,
            max_steps=max_steps,
            env_salt=env_salt,
            orb_model=orb_model,
            runner_pin_cores=ctrl_cores,
        )
        return job.job_key, f"[DRY-RUN] {job.job_key} -> {job.out_path}\n  cmd: {' '.join(shlex.quote(c) for c in cmd)}"

    allocated: list[int] | None = None
    if core_pool is not None:
        while allocated is None:
            allocated = core_pool.try_allocate(job.spec.threads)
            if allocated is None:
                time.sleep(0.05)

    try:
        cmd = build_runner_cmd(
            job,
            episodes=episodes,
            max_steps=max_steps,
            env_salt=env_salt,
            orb_model=orb_model,
            pin_cores=None if no_pin else allocated,
            runner_pin_cores=ctrl_cores,
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_key = job.job_key.replace("/", "__")
        log_path = log_dir / f"{safe_key}.log"
        t0 = time.monotonic()
        with log_path.open("w", encoding="utf-8") as logf:
            proc = subprocess.run(cmd, stdout=logf, stderr=subprocess.STDOUT)
        dt = time.monotonic() - t0
        if proc.returncode != 0:
            tail = ""
            try:
                tail_lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-10:]
                tail = "\n".join(tail_lines)
            except OSError:
                pass
            raise RuntimeError(
                f"{job.job_key} failed (rc={proc.returncode}) after {dt:.1f}s; log={log_path}\n{tail}"
            )
    finally:
        if core_pool is not None and allocated is not None:
            core_pool.release(allocated)

    rep = json.loads(job.out_path.read_text(encoding="utf-8"))
    ov = rep["summary"]["overall"]
    pin_tag = f" | cores={format_core_list(allocated)}" if (allocated and not no_pin) else ""
    msg = (
        f"[DONE] {job.job_key} in {dt:.1f}s | sup={ov['supported_count']}/{ov['mission_count']} "
        f"| comp={ov['mean_mission_completion_rate'] * 100:.1f}% "
        f"| maxq={ov['mean_max_quality_crafts']:.2f} "
        f"| rt_maxq={ov['mean_realtime_adjusted_max_quality_crafts']:.2f} "
        f"| rss={ov['max_peak_rss_mib']:.1f}MiB{pin_tag}"
    )
    return job.job_key, msg


def main() -> int:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    ap = argparse.ArgumentParser(
        description="Orchestrate Cosmic Exploration full-mission benchmark suite across solvers, profiles, timings, and policies."
    )
    ap.add_argument(
        "--profiles",
        default=",".join(DEFAULT_PROFILES),
        help=f"Comma-separated gear profiles (default: {','.join(DEFAULT_PROFILES)}; choices: {','.join(VALID_PROFILES)})",
    )
    ap.add_argument(
        "--timings",
        default=",".join(DEFAULT_TIMINGS),
        help=f"Comma-separated timing models (default: {','.join(DEFAULT_TIMINGS)}; choices: {','.join(VALID_TIMINGS)})",
    )
    ap.add_argument(
        "--policies",
        default=",".join(DEFAULT_POLICIES),
        help=f"Comma-separated mission policies (default: {','.join(DEFAULT_POLICIES)}; choices: {','.join(VALID_POLICIES)})",
    )
    ap.add_argument(
        "--chain-ablation",
        action="store_true",
        help="Also schedule cap_first and cap_second ablations restricted to the 4 sequential_chain missions.",
    )
    ap.add_argument("--only-solvers", default=None, help="Comma-separated solver IDs to run (default: all active cosmic solvers)")
    ap.add_argument("--only-missions", default=None, help="Comma-separated mission IDs or unit tags (e.g. U1067,U1396)")
    ap.add_argument("--episodes", type=int, default=50, help="Episodes per mission (default: 50)")
    ap.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="Max steps per craft safety guard (default: 250)")
    ap.add_argument("--env-salt", default=f"0x{DEFAULT_ENV_SALT:016x}", help="Environment RNG salt (decimal or 0x hex)")
    ap.add_argument("--orb-model", default="dataset", choices=("dataset", "community"), help="Orb condition model override (default: dataset)")
    ap.add_argument("--max-cores", type=int, default=default_max_cores(), help="Max exclusive physical CPU cores (no SMT)")
    ap.add_argument("--max-ram-gib", type=float, default=detect_host_ram_gib(), help="Max RAM budget in GiB")
    ap.add_argument(
        "--homogeneous-ccd",
        type=int,
        default=None,
        choices=(0, 1),
        help="Restrict all pinned workers to a single CCD (0 or 1) for strict timing parity.",
    )
    ap.add_argument("--no-pin", action="store_true", help="Disable L2 child --pin-cores / --runner-pin-cores pinning")
    ap.add_argument("--raphael-memory-limit-mib", type=int, default=None, help="Explicit memory limit MiB for Raphael-RS")
    ap.add_argument("--out-dir", type=Path, default=BASE / "results/cosmic_mission", help="Output root directory")
    ap.add_argument("--force", action="store_true", help="Re-run jobs even if output JSON already exists")
    ap.add_argument("--dry-run", action="store_true", help="Print planned execution matrix and commands without running")
    ap.add_argument("--list-solvers", action="store_true", help="List available cosmic solver configurations and exit")

    args = ap.parse_args()

    catalog = build_cosmic_solver_catalog(
        max_cores=max(1, args.max_cores),
        max_ram_gib=max(1.0, args.max_ram_gib),
        raphael_memory_limit_mib=args.raphael_memory_limit_mib,
    )

    if args.list_solvers:
        print(f"Cosmic Mission Solver Catalog ({len(catalog)} configs):")
        for sid, spec in catalog.items():
            print(
                f"  - {sid:24s} [Wave {spec.wave:2s}] threads={spec.threads} "
                f"budget={spec.budget_ms}ms macro={spec.macro_budget_ms}ms | {spec.solver_label}"
            )
        return 0

    profiles = parse_csv_choices(args.profiles, VALID_PROFILES, "--profiles")
    timings = parse_csv_choices(args.timings, VALID_TIMINGS, "--timings")
    policies = parse_csv_choices(args.policies, VALID_POLICIES, "--policies")
    env_salt = parse_env_salt(args.env_salt)

    if args.only_solvers:
        selected_ids = [s.strip() for s in args.only_solvers.split(",") if s.strip()]
        unknown = [s for s in selected_ids if s not in catalog]
        if unknown:
            raise SystemExit(f"ERROR: unknown solver ID(s): {unknown}. Run --list-solvers.")
    else:
        selected_ids = list(catalog.keys())

    _, chain_mission_ids = load_mission_metadata()
    user_missions = (
        [m.strip() for m in args.only_missions.split(",") if m.strip()]
        if args.only_missions
        else None
    )

    # Plan all jobs grouped by wave
    jobs_by_wave: dict[str, list[PlannedMissionJob]] = {w: [] for w in WAVE_ORDER}
    for profile in profiles:
        for timing in timings:
            policy_entries: list[tuple[str, list[str] | None]] = [(p, user_missions) for p in policies]
            if args.chain_ablation:
                for ab_pol in ("cap_first", "cap_second"):
                    if ab_pol not in policies:
                        ab_missions = (
                            [m for m in user_missions if m in chain_mission_ids]
                            if user_missions
                            else list(chain_mission_ids)
                        )
                        if ab_missions:
                            policy_entries.append((ab_pol, ab_missions))

            for policy, mission_filter in policy_entries:
                for sid in selected_ids:
                    spec = catalog[sid]
                    out_path = args.out_dir / profile / timing / policy / f"{sid}.json"
                    job_key = f"{profile}/{timing}/{policy}/{sid}"
                    jobs_by_wave[spec.wave].append(
                        PlannedMissionJob(
                            job_key=job_key,
                            spec=spec,
                            profile=profile,
                            timing=timing,
                            policy=policy,
                            out_path=out_path,
                            only_missions=mission_filter,
                        )
                    )

    all_jobs = [j for w in WAVE_ORDER for j in jobs_by_wave[w]]
    if not all_jobs:
        print("No jobs planned.")
        return 0

    check_executables(all_jobs, dry_run=args.dry_run)

    topo = HostCpuTopology.detect()
    args.no_pin = resolve_effective_no_pin(args.no_pin, prefix="[cosmic-mission-suite]")
    core_pool = CorePoolAllocator(
        max_cores=max(1, args.max_cores),
        topo=topo,
        homogeneous_ccd=args.homogeneous_ccd,
    )
    if not args.no_pin and not args.dry_run and core_pool.control_logical_cpus:
        pin_self_to_cores(core_pool.control_logical_cpus)

    print(
        f"Cosmic Mission Suite Plan: {len(all_jobs)} job(s) | "
        f"solvers={len(selected_ids)} | profiles={profiles} | timings={timings} | policies={policies}"
        f"{' + chain_ablation(cap_first,cap_second)' if args.chain_ablation else ''} | "
        f"episodes={args.episodes} | orb={args.orb_model} | "
        f"L2_cores={core_pool.managed_cores} (control={core_pool.control_cores}) | max_ram={args.max_ram_gib:.1f}GiB",
        flush=True,
    )

    log_dir = args.out_dir / "logs"
    failures: list[str] = []
    suite_t0 = time.monotonic()

    for wave in WAVE_ORDER:
        wjobs = jobs_by_wave[wave]
        if not wjobs:
            continue
        workers = wave_concurrency(wave, wjobs, max(1, core_pool.capacity), max(1.0, args.max_ram_gib))
        print(f"\n=== Wave {wave}: {len(wjobs)} job(s), concurrency={workers} ===", flush=True)
        if args.dry_run or workers == 1:
            for job in wjobs:
                try:
                    _, line = execute_job(
                        job,
                        log_dir=log_dir,
                        episodes=args.episodes,
                        max_steps=args.max_steps,
                        env_salt=env_salt,
                        orb_model=args.orb_model,
                        force=args.force,
                        dry_run=args.dry_run,
                        core_pool=core_pool,
                        no_pin=args.no_pin,
                    )
                    print(line, flush=True)
                except Exception as exc:
                    print(f"[FAIL] {exc}", file=sys.stderr, flush=True)
                    failures.append(str(exc))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {
                    ex.submit(
                        execute_job,
                        job,
                        log_dir=log_dir,
                        episodes=args.episodes,
                        max_steps=args.max_steps,
                        env_salt=env_salt,
                        orb_model=args.orb_model,
                        force=args.force,
                        dry_run=args.dry_run,
                        core_pool=core_pool,
                        no_pin=args.no_pin,
                    ): job
                    for job in wjobs
                }
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        _, line = fut.result()
                        print(line, flush=True)
                    except Exception as exc:
                        print(f"[FAIL] {exc}", file=sys.stderr, flush=True)
                        failures.append(str(exc))

    elapsed = time.monotonic() - suite_t0
    if failures:
        print(f"\nSuite finished with {len(failures)} failure(s) in {elapsed:.1f}s.", file=sys.stderr)
        return 1
    print(f"\nSuite completed cleanly ({len(all_jobs)} job(s)) in {elapsed:.1f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
