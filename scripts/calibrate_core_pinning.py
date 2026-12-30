#!/usr/bin/env python3
"""
30-second three-phase core pinning & latency drift calibration for craft-solver-bench.

Compares isolated single-core / single-slot execution on CCD0 vs CCD1 vs full 12-core
concurrent load on `dt_7_55_aqueduct_5star` (or a chosen recipe) across representative solvers:
  - icexiv-sh-det-50ms (1T timed search)
  - craftimizer-step-50ms (2T .NET timed search)
  - craftzero-v2-512 (fixed 512-sim table-free neural MCTS)

Gate thresholds (one-sided degradation gates):
  - drift(step_ms_p50) < +2.0%
  - drift(iterations_mean) > -2.0% (when reported by solver)
  - drift(step_ms_p95) < +5.0%

Writes machine-readable calibration results to `results/.host_calibration.json`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_scheduler import (  # noqa: E402
    BASE,
    CorePoolAllocator,
    HostCpuTopology,
    default_safe_max_cores,
    format_core_list,
    pin_self_to_cores,
)
from run_cosmic_mission_suite import RUNNER, build_cosmic_solver_catalog  # noqa: E402

DATASET = BASE / "dataset/recipes_2x_to_7x.json"
DEFAULT_OUT = BASE / "results/.host_calibration.json"
DEFAULT_RECIPE = "dt_7_55_aqueduct_5star"


def run_probe(
    solver_id: str,
    solver_cmd: str,
    *,
    budget_ms: int,
    threads: int,
    cores: list[int],
    runner_pin_cores: list[int] | None,
    recipe_id: str,
    episodes: int,
    prepare_timeout_ms: int = 90000,
    step_timeout_grace_ms: int = 5000,
) -> dict[str, Any]:
    env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        env.pop(k, None)
    env["BENCH_ROOT"] = str(BASE)

    with tempfile.NamedTemporaryFile(prefix=f"cal_{solver_id}_", suffix=".json", delete=False) as tf:
        out_path = Path(tf.name)

    cmd = [
        str(RUNNER),
        "--dataset",
        str(DATASET),
        "--profile",
        "era_bis",
        "--solver-cmd",
        solver_cmd,
        "--solver-id",
        solver_id,
        "--solver-label",
        solver_id,
        "--episodes-normal",
        str(episodes),
        "--episodes-expert",
        str(episodes),
        "--only-recipes",
        recipe_id,
        "--budget-ms",
        str(budget_ms),
        "--threads",
        str(threads),
        "--prepare-timeout-ms",
        str(prepare_timeout_ms),
        "--step-timeout-grace-ms",
        str(step_timeout_grace_ms),
        "--max-steps",
        "120",
        "--pin-cores",
        format_core_list(cores),
        "--out",
        str(out_path),
    ]
    if runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(BASE), env=env, capture_output=True, text=True)
        wall_s = time.monotonic() - t0
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
            return {"ok": False, "cores": cores, "wall_s": wall_s, "error": " | ".join(err)}
        rep = json.loads(out_path.read_text(encoding="utf-8"))
        row = rep["per_recipe"][0]
        raw_iters = row.get("iterations")
        if raw_iters is None:
            raw_iters = row.get("iterations_mean")
        if raw_iters is None:
            raw_iters = row.get("mean_iterations")
        return {
            "ok": True,
            "cores": cores,
            "wall_s": round(wall_s, 3),
            "step_ms_p50": float(row.get("runner_step_ms_p50") or row.get("step_ms_p50") or 0.0),
            "step_ms_p95": float(row.get("runner_step_ms_p95") or row.get("step_ms_p95") or 0.0),
            "step_ms_mean": float(row.get("runner_step_ms_mean") or row.get("step_ms_mean") or 0.0),
            "iterations_mean": float(raw_iters) if raw_iters is not None else None,
            "mean_steps": float(row.get("mean_steps") or 0.0),
            "target_success_rate": float(row.get("target_success_rate") or 0.0),
            "peak_rss_mib": float(row.get("peak_rss_mib") or 0.0),
            "cpu_pct": float(row.get("cpu_pct") or 0.0),
        }
    finally:
        out_path.unlink(missing_ok=True)


def pct_drift(val: float, base: float) -> float:
    if base <= 1e-9:
        return 0.0
    return ((val - base) / base) * 100.0


def parse_args() -> argparse.Namespace:
    topo = HostCpuTopology.detect()
    ap = argparse.ArgumentParser(description="30-second CCD0 vs CCD1 vs full-load core pinning calibration.")
    ap.add_argument("--recipe", default=DEFAULT_RECIPE, help=f"Expert recipe ID (default: {DEFAULT_RECIPE}).")
    ap.add_argument("--episodes", type=int, default=8, help="Episodes per probe (default: 8 for low-variance p50/p95).")
    ap.add_argument(
        "--max-cores",
        type=int,
        default=default_safe_max_cores(topo),
        help="Target concurrent physical-core count for Phase C (default: 12 on 9950X3D2).",
    )
    ap.add_argument(
        "--solvers",
        default="icexiv-sh-det-50ms,craftimizer-step-50ms,craftzero-v2-512",
        help="Comma-separated probe solvers (default: icexiv-sh-det-50ms,craftimizer-step-50ms,craftzero-v2-512).",
    )
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"Output JSON path (default: {DEFAULT_OUT}).")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not RUNNER.is_file():
        print(f"ERROR: release bench-runner not found at {RUNNER}", file=sys.stderr)
        return 2

    t_all0 = time.monotonic()
    topo = HostCpuTopology.detect()
    pool = CorePoolAllocator(max_cores=args.max_cores, topo=topo)
    if pool.control_logical_cpus:
        pin_self_to_cores(pool.control_logical_cpus)
    else:
        print("[calibrate] WARN: no dedicated control cores; skipping control-core pinning.")
    catalog = build_cosmic_solver_catalog(max_cores=args.max_cores, max_ram_gib=14.0)

    probe_ids = [s.strip() for s in args.solvers.split(",") if s.strip()]
    results: dict[str, Any] = {}

    print(
        f"[calibrate] host_phys_cores={len(topo.all_physical_cores)} ccds={topo.ccds} | "
        f"pool={pool.managed_cores} (control={pool.control_cores}, ctrl_logical={pool.control_logical_cpus}) | "
        f"recipe={args.recipe} ep={args.episodes}"
    )

    for sid in probe_ids:
        if sid not in catalog:
            print(f"[calibrate] SKIP unknown solver '{sid}'")
            continue
        spec = catalog[sid]
        # Use 1T for 1T solvers, 2T for Craftimizer/CraftZero (ssh=0) during calibration
        req_t = 1 if spec.threads == 1 else 2
        probe_pool_a = CorePoolAllocator(max_cores=args.max_cores, topo=topo)
        c0 = probe_pool_a.try_allocate(req_t, prefer_ccd=0) or pool.managed_cores[:req_t]
        probe_pool_b = CorePoolAllocator(max_cores=args.max_cores, topo=topo)
        c1 = probe_pool_b.try_allocate(req_t, prefer_ccd=1 if len(pool.ccd_pools) >= 2 else 0) or c0

        print(f"\n=== Calibrating {sid} ({req_t}T, budget={spec.budget_ms}ms) ===")
        pa = run_probe(
            sid,
            spec.solver_cmd,
            budget_ms=spec.budget_ms,
            threads=req_t,
            cores=c0,
            runner_pin_cores=pool.control_logical_cpus,
            recipe_id=args.recipe,
            episodes=args.episodes,
            prepare_timeout_ms=spec.prepare_timeout_ms,
            step_timeout_grace_ms=spec.step_timeout_grace_ms,
        )
        pb = run_probe(
            sid,
            spec.solver_cmd,
            budget_ms=spec.budget_ms,
            threads=req_t,
            cores=c1,
            runner_pin_cores=pool.control_logical_cpus,
            recipe_id=args.recipe,
            episodes=args.episodes,
            prepare_timeout_ms=spec.prepare_timeout_ms,
            step_timeout_grace_ms=spec.step_timeout_grace_ms,
        )

        # Phase C: pack all available managed cores across both CCDs concurrently with same-type slots
        phase_c_slots: list[list[int]] = []
        tmp_pool = CorePoolAllocator(max_cores=args.max_cores, topo=topo)
        # Cap legacy table-mode CraftZero concurrent slots to 4 during calibration; table-free v2 is 1T/<0.3 GiB
        max_slots = 4 if (sid.startswith("craftzero") and "-v2-" not in sid) else (pool.capacity // req_t)
        for _ in range(max(1, max_slots)):
            blk = tmp_pool.try_allocate(req_t)
            if blk is None:
                break
            phase_c_slots.append(blk)

        pc_runs: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(phase_c_slots)) as ex:
            futs = [
                ex.submit(
                    run_probe,
                    sid,
                    spec.solver_cmd,
                    budget_ms=spec.budget_ms,
                    threads=req_t,
                    cores=slot,
                    runner_pin_cores=pool.control_logical_cpus,
                    recipe_id=args.recipe,
                    episodes=args.episodes,
                    prepare_timeout_ms=spec.prepare_timeout_ms,
                    step_timeout_grace_ms=spec.step_timeout_grace_ms,
                )
                for slot in phase_c_slots
            ]
            for f in futs:
                pc_runs.append(f.result())

        ok_c = [r for r in pc_runs if r.get("ok")]
        probes_ok = bool(
            pa.get("ok")
            and pb.get("ok")
            and len(ok_c) == len(phase_c_slots)
            and float(pa.get("step_ms_p50") or 0.0) > 0.0
        )
        base_p50 = float(pa.get("step_ms_p50") or 0.0) if pa.get("ok") else 0.0
        base_p95 = float(pa.get("step_ms_p95") or 0.0) if pa.get("ok") else 0.0
        ccd1_p50 = float(pb.get("step_ms_p50") or 0.0) if pb.get("ok") else 0.0
        ccd1_p95 = float(pb.get("step_ms_p95") or 0.0) if pb.get("ok") else 0.0
        load_p50_med = statistics.median([r["step_ms_p50"] for r in ok_c]) if ok_c else 0.0
        load_p95_med = statistics.median([r["step_ms_p95"] for r in ok_c]) if ok_c else 0.0

        base_iter = pa.get("iterations_mean") if pa.get("ok") else None
        ok_c_iters = [r["iterations_mean"] for r in ok_c if r.get("iterations_mean") is not None]
        load_iter_med = statistics.median(ok_c_iters) if ok_c_iters else None
        if base_iter is not None and base_iter > 0.0 and load_iter_med is not None:
            load_iter_drift: float | None = pct_drift(load_iter_med, base_iter)
            # One-sided degradation gate: only a drop > 2% signals search-throughput contention
            passed_iter = load_iter_drift > -2.0
        else:
            load_iter_drift = None
            passed_iter = True

        ccd_p50_drift = pct_drift(ccd1_p50, base_p50)
        load_p50_drift = pct_drift(load_p50_med, base_p50)
        load_p95_drift = pct_drift(load_p95_med, base_p95)
        # One-sided degradation gates: faster-than-baseline negative drift is never congestion
        passed_p50 = probes_ok and load_p50_drift < 2.0
        passed_p95 = probes_ok and load_p95_drift < 5.0
        gate_passed = probes_ok and passed_p50 and passed_p95 and passed_iter

        iter_note = f" iter_drift={load_iter_drift:+.2f}%" if load_iter_drift is not None else ""
        print(
            f"  Phase A (CCD0 {c0}): ok={pa.get('ok')} p50={base_p50:.2f}ms p95={base_p95:.2f}ms ({pa.get('wall_s', 0):.1f}s)\n"
            f"  Phase B (CCD1 {c1}): ok={pb.get('ok')} p50={ccd1_p50:.2f}ms ({ccd_p50_drift:+.2f}%) p95={ccd1_p95:.2f}ms ({pb.get('wall_s', 0):.1f}s)\n"
            f"  Phase C ({len(ok_c)}/{len(phase_c_slots)} ok, {len(phase_c_slots)}x{req_t}T={len(phase_c_slots)*req_t}C): "
            f"p50_med={load_p50_med:.2f}ms ({load_p50_drift:+.2f}%) p95_med={load_p95_med:.2f}ms ({load_p95_drift:+.2f}%){iter_note} "
            f"| gate={'PASS' if gate_passed else ('FAIL' if not probes_ok else 'WARN')}"
        )

        results[sid] = {
            "req_cores": req_t,
            "probes_ok": probes_ok,
            "phase_a_ccd0": pa,
            "phase_b_ccd1": pb,
            "phase_c_concurrent": {
                "slots": phase_c_slots,
                "total_cores_loaded": len(phase_c_slots) * req_t,
                "ok_count": len(ok_c),
                "runs": pc_runs,
                "p50_median_ms": round(load_p50_med, 3),
                "p95_median_ms": round(load_p95_med, 3),
                "iterations_median": round(load_iter_med, 2) if load_iter_med is not None else None,
            },
            "ccd1_vs_ccd0_p50_drift_pct": round(ccd_p50_drift, 3),
            "load_vs_ccd0_p50_drift_pct": round(load_p50_drift, 3),
            "load_vs_ccd0_p95_drift_pct": round(load_p95_drift, 3),
            "load_vs_ccd0_iterations_drift_pct": round(load_iter_drift, 3) if load_iter_drift is not None else None,
            "gate_p50_lt_2pct": passed_p50,
            "gate_p95_lt_5pct": passed_p95,
            "gate_iterations_lt_2pct": passed_iter,
            "gate_passed": gate_passed,
        }

    # Recommend safe core budget & homogeneous-ccd flag
    any_ccd_skew = any(
        abs(v["ccd1_vs_ccd0_p50_drift_pct"]) >= 2.0 for v in results.values()
    )
    all_load_ok = bool(results) and all(v["gate_passed"] for v in results.values())
    rec_cores = args.max_cores if all_load_ok else max(4, args.max_cores - 2)

    report = {
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total_wall_s": round(time.monotonic() - t_all0, 2),
        "recipe_id": args.recipe,
        "episodes": args.episodes,
        "host_topology": {
            "ccds": topo.ccds,
            "all_physical_cores": topo.all_physical_cores,
            "total_logical_cpus": topo.total_logical_cpus,
        },
        "tested_pool": {
            "managed_cores": pool.managed_cores,
            "control_cores": pool.control_cores,
            "max_cores": args.max_cores,
        },
        "recommendation": {
            "safe_max_cores": rec_cores,
            "safe_max_ram_gib": 14.0,
            "recommend_homogeneous_ccd_for_strict_latency": any_ccd_skew,
            "all_gates_passed": all_load_ok,
        },
        "solvers": results,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(f".json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, args.out)
    print(
        f"\n[calibrate] done in {report['total_wall_s']:.1f}s -> {args.out} | "
        f"safe_max_cores={rec_cores} | ccd_skew={any_ccd_skew} | all_gates_passed={all_load_ok}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
