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
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_scheduler import (  # noqa: E402
    BASE,
    DEFAULT_INTERACTIVE_RAM_GIB,
    CorePoolAllocator,
    HostCpuTopology,
    LptScheduler,
    WorkUnit,
    default_safe_max_cores,
    format_core_list,
    pin_self_to_cores,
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
    mission_strategy: str = "dualbox",
    time_budget_aware: bool = True,
) -> dict[str, NativeSolverSpec]:
    adapter_bin = qpath("adapters/icexiv-craft/target/release/adapter-icexiv")
    weights = qpath("solvers/icexiv-craft/weights/craft-rl-v1.icxv")
    tb_flag = "--time-budget-aware" if time_budget_aware else "--no-time-budget-aware"
    common = f"--mission-context {tb_flag} --mission-strategy {shlex.quote(mission_strategy)}"

    specs = [
        NativeSolverSpec(
            solver_id="icexiv-pure-rl-native-v2",
            solver_label="icexiv craft-rl-v1 (Pure RL · Native v2)",
            solver_cmd=f"{adapter_bin} --engine pure-rl --weights {weights} {common}",
            budget_ms=10,
            threads=1,
            est_ram_gib=0.20,
            est_unit_sec_per_ep=0.5,
        ),
        NativeSolverSpec(
            solver_id="icexiv-puct-20ms-native-v2",
            solver_label="icexiv craft-rl-v1 (PUCT 20ms · Native v2)",
            solver_cmd=f"{adapter_bin} --engine puct --budget-ms 20 --weights {weights} {common}",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=5.0,
        ),
        NativeSolverSpec(
            solver_id="icexiv-sh-det-20ms-native-v2",
            solver_label="icexiv craft-rl-v1 (SH-Det 20ms · Native v2)",
            solver_cmd=f"{adapter_bin} --engine sh-det --budget-ms 20 --weights {weights} {common}",
            budget_ms=20,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=5.0,
        ),
        NativeSolverSpec(
            solver_id="icexiv-sh-det-50ms-native-v2",
            solver_label="icexiv craft-rl-v1 (SH-Det 50ms · Native v2)",
            solver_cmd=f"{adapter_bin} --engine sh-det --budget-ms 50 --weights {weights} {common}",
            budget_ms=50,
            threads=1,
            est_ram_gib=0.25,
            est_unit_sec_per_ep=11.0,
        ),
    ]
    return {s.solver_id: s for s in specs}


def parse_args() -> argparse.Namespace:
    topo = HostCpuTopology.detect()
    p = argparse.ArgumentParser(
        description="Run Cosmic Exploration Pass 2 native Protocol v2 mission benchmarks."
    )
    p.add_argument(
        "--solvers",
        "--only-solvers",
        dest="solvers",
        default=None,
        help="Comma-separated native solver IDs (default: all 4 native v2 icexiv configs)",
    )
    p.add_argument("--list-solvers", action="store_true", help="List available native v2 solver IDs and exit")
    p.add_argument(
        "--profile-set",
        choices=tuple(PROFILE_SETS.keys()),
        default=None,
        help="Named gear profile suite: core3 (legacy 3), core4 (4 representative), or full16 (all 16 EXD tiers).",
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
        default="dualbox",
        choices=("dualbox", "bellman", "even_cap"),
        help="Native mission planner strategy passed to adapter-icexiv (default: dualbox)",
    )
    p.add_argument(
        "--no-time-budget-aware",
        action="store_true",
        help="Disable time-budget-aware horizon capping on 3-stage timed missions",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output root directory (default: {DEFAULT_OUT_DIR})",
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
    p.add_argument("--force", action="store_true", help="Re-run even if target JSON already exists")
    p.add_argument("--dry-run", action="store_true", help="Print planned Pass 2 jobs without executing")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    catalog = build_native_v2_catalog(
        mission_strategy=args.mission_strategy,
        time_budget_aware=not args.no_time_budget_aware,
    )

    if args.list_solvers:
        for s in catalog.values():
            print(f"{s.solver_id:30s} threads={s.threads} budget={s.budget_ms:3d}ms  {s.solver_label}")
        return 0

    if args.profiles:
        profiles = parse_csv_choices(args.profiles, VALID_PROFILES, "--profiles")
    elif args.profile_set:
        profiles = list(PROFILE_SETS[args.profile_set])
    else:
        profiles = list(DEFAULT_PROFILES)
    timings = parse_csv_choices(args.timings, VALID_TIMINGS, "--timings")
    env_salt = parse_env_salt(args.env_salt)

    if args.solvers:
        selected_ids = [x.strip() for x in args.solvers.split(",") if x.strip()]
        bad = [x for x in selected_ids if x not in catalog]
        if bad:
            raise SystemExit(f"ERROR: unknown native solver(s): {bad}; valid: {list(catalog.keys())}")
    else:
        selected_ids = list(catalog.keys())

    topo = HostCpuTopology.detect()
    allocator = CorePoolAllocator(
        max_cores=args.max_cores,
        topo=topo,
        homogeneous_ccd=0 if args.homogeneous_ccd else None,
    )

    print(
        f"[Pass2 Native] host={len(topo.all_physical_cores)}C/{topo.total_logical_cpus}T "
        f"(CCDs={[format_core_list(c) for c in topo.ccds]}) | "
        f"worker_pool={format_core_list(allocator.managed_cores)} ({allocator.capacity}C) | "
        f"control={format_core_list(allocator.control_cores)} | ram_budget={args.max_ram_gib:.1f}GiB | "
        f"profiles={profiles} | timings={timings} | solvers={selected_ids} | episodes={args.episodes}",
        flush=True,
    )

    units: list[WorkUnit] = []
    skipped = 0
    for prof in profiles:
        for timing in timings:
            for sid in selected_ids:
                spec = catalog[sid]
                out_path = args.out_dir / prof / timing / "native" / f"{sid}.json"
                if out_path.is_file() and out_path.stat().st_size > 0 and not args.force:
                    skipped += 1
                    continue
                units.append(
                    WorkUnit(
                        unit_id=f"{prof}/{timing}/native/{sid}",
                        group_key=f"{prof}/{timing}/native/{sid}",
                        solver_id=sid,
                        profile=prof,
                        case_keys=[],
                        req_cores=spec.threads,
                        est_ram_gib=spec.est_ram_gib,
                        est_wall_s=spec.est_unit_sec_per_ep * max(1, args.episodes),
                        payload={
                            "spec": spec,
                            "profile": prof,
                            "timing": timing,
                            "out_path": out_path,
                        },
                    )
                )

    print(
        f"[Pass2 Native] planned={len(units)} job(s), skipped_existing={skipped}",
        flush=True,
    )

    if args.dry_run:
        for u in sorted(units, key=lambda x: -x.est_wall_s):
            print(
                f"  - {u.unit_id} (cores={u.req_cores}, ram={u.est_ram_gib:.2f}GiB, "
                f"est={u.est_wall_s:.0f}s) -> {u.payload['out_path']}"
            )
        return 0

    if not units:
        print("[Pass2 Native] nothing to run (all target outputs exist; pass --force to rerun).", flush=True)
        return 0

    if not RUNNER.is_file():
        raise SystemExit(f"ERROR: bench-runner not found at {RUNNER}; build runner release first")

    if not args.no_pin:
        if allocator.control_logical_cpus:
            pin_self_to_cores(allocator.control_logical_cpus)
        else:
            print(
                "[Pass2 Native] WARN: no dedicated control cores (e.g. 16P full pool); "
                "skipping scheduler/runner control-core pinning.",
                flush=True,
            )

    stop_event = threading.Event()
    active_procs: set[subprocess.Popen[bytes]] = set()
    procs_lock = threading.Lock()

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

    def run_unit(unit: WorkUnit, pinned_cores: list[int]) -> tuple[bool, str, object]:
        if stop_event.is_set():
            return False, "cancelled", None
        spec: NativeSolverSpec = unit.payload["spec"]
        prof: str = unit.payload["profile"]
        timing: str = unit.payload["timing"]
        out_path: Path = unit.payload["out_path"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(f".json.tmp.{os.getpid()}")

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
            str(args.episodes),
            "--seed",
            str(args.seed),
            "--env-salt",
            f"0x{env_salt:016x}",
            "--max-steps",
            str(args.max_steps),
            "--budget-ms",
            str(spec.budget_ms),
            "--threads",
            str(spec.threads),
            "--prepare-timeout-ms",
            str(spec.prepare_timeout_ms),
            "--step-timeout-grace-ms",
            str(spec.step_timeout_grace_ms),
            "--solver-id",
            spec.solver_id,
            "--solver-label",
            spec.solver_label,
            "--solver-cmd",
            spec.solver_cmd,
            "--out",
            str(tmp_path),
        ]
        if args.only_missions:
            cmd.extend(["--only-missions", args.only_missions])
        if not args.no_pin and pinned_cores:
            cmd.extend(["--pin-cores", format_core_list(pinned_cores)])
        if not args.no_pin and allocator.control_logical_cpus:
            cmd.extend(["--runner-pin-cores", format_core_list(allocator.control_logical_cpus)])

        base_env = os.environ.copy()
        for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
            base_env.pop(k, None)
        base_env["BENCH_ROOT"] = str(BASE)

        t0 = time.monotonic()
        print(
            f"[START] {unit.unit_id} cores={format_core_list(pinned_cores) if not args.no_pin else 'unpinned'}",
            flush=True,
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE),
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        with procs_lock:
            active_procs.add(proc)
        try:
            _out_b, err_b = proc.communicate()
        finally:
            with procs_lock:
                active_procs.discard(proc)

        dt = time.monotonic() - t0
        if proc.returncode != 0 or not tmp_path.is_file():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            tail = err_b.decode("utf-8", errors="replace").strip().splitlines()[-5:]
            msg = f"rc={proc.returncode} ({dt:.1f}s): {' | '.join(tail)}"
            print(f"[FAIL]  {unit.unit_id} {msg}", file=sys.stderr, flush=True)
            return False, msg, None

        os.replace(tmp_path, out_path)
        print(f"[DONE]  {unit.unit_id} in {dt:.1f}s -> {out_path}", flush=True)
        return True, f"{dt:.1f}s", out_path

    t_all = time.monotonic()
    try:
        scheduler = LptScheduler(allocator, max_ram_gib=args.max_ram_gib)
        results = scheduler.run_all(units, run_unit)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    ok_cnt = sum(1 for r in results if r.ok)
    fail_cnt = len(results) - ok_cnt
    print(
        f"[Pass2 Native] finished in {time.monotonic() - t_all:.1f}s: ok={ok_cnt}, failed={fail_cnt}",
        flush=True,
    )
    return 0 if fail_cnt == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
