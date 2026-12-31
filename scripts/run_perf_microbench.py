#!/usr/bin/env python3
"""Standalone 1P exclusive performance & memory microbenchmark runner.

Measures uncontended latency (`step_ms`, `runner_mean_step_ms`, `prepare_wall_ms`),
iteration throughput, CPU core-time, and Peak RSS (`peak_rss_mib`) serially on a
representative subset of single-craft recipes and high-charge Cosmic cases with:
  - Strict serial execution (zero concurrent solvers);
  - Exclusive physical-core pinning on CCD0 top-prefcore core(s) (`req_cores`, zero SMT);
  - Control-plane isolation for Python orchestration and `bench-runner` (auto-disabled
    on non-Linux platforms via `resolve_effective_no_pin`).

Solver metadata, mode (`step` vs `macro`), and capabilities are discovered dynamically
from existing suite catalogs and live `bench-runner --probe-hello` handshakes; no solver
identifiers are hardcoded anywhere in this script.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from bench_scheduler import (  # noqa: E402
    BASE,
    ContentHasher,
    HostCpuTopology,
    ScheduleProfile,
    format_core_list,
    pin_self_to_cores,
    resolve_effective_no_pin,
)
import run_benchmark_suite as single_suite  # noqa: E402
import run_cosmic_mission_suite as cosmic_common  # noqa: E402
import run_cosmic_sweep_suite as sweep_suite  # noqa: E402

RUNNER = BASE / "runner/target/release/bench-runner"
SINGLE_DATASET = BASE / "dataset/recipes_2x_to_7x.json"
COSMIC_DATASET = BASE / "dataset/cosmic_missions_7x.json"

SCHEMA_VERSION_SOLVER = "perf_microbench_v1"
SCHEMA_VERSION_SUMMARY = "perf_microbench_summary_v1"

DEFAULT_SINGLE_PROFILE = "era_bis"
DEFAULT_SINGLE_RECIPES: tuple[str, ...] = (
    "dt_7_0_normal_lv100",
    "dt_7_55_aqueduct_5star",
    "ew_6_5_aetherial_arbor_expert",
    "shb_5_41_ishgard_p4_expert",
)

DEFAULT_COSMIC_PROFILE = "pen_fp_sp_175"
DEFAULT_COSMIC_CASES: tuple[str, ...] = (
    "r38199__e73_pen_fp_sp_175__iq0__stellar_steady_hand_c4",
    "r38200__e73_pen_fp_sp_175__iq0__material_miracle_c4",
)

DEFAULT_EPISODES_SINGLE = 8
DEFAULT_EPISODES_COSMIC = 5
DEFAULT_MAX_STEPS = 250


# -----------------------------------------------------------------------------
# Host detection & slug helpers
# -----------------------------------------------------------------------------


def _detect_cpu_model() -> str:
    if sys.platform == "linux":
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.is_file():
            try:
                for line in cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.lower().startswith("model name") and ":" in line:
                        val = line.split(":", 1)[1].strip()
                        if val:
                            return val
            except OSError:
                pass
    elif sys.platform == "darwin":
        for key in ("machdep.cpu.brand_string", "hw.model"):
            try:
                out = subprocess.check_output(
                    ["sysctl", "-n", key],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=3.0,
                ).strip()
                if out:
                    return out
            except (OSError, subprocess.SubprocessError):
                continue
    return platform.processor() or platform.machine() or "unknown-cpu"


def _detect_mem_total_mib() -> Optional[float]:
    if sys.platform == "linux":
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return round(int(parts[1]) / 1024.0, 2)
            except (OSError, ValueError):
                pass
    elif sys.platform == "darwin":
        try:
            raw = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            ).strip()
            return round(int(raw) / (1024.0 * 1024.0), 2)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None


def collect_host_info(topo: HostCpuTopology) -> dict[str, Any]:
    return {
        "hostname": platform.node() or "unknown",
        "os": sys.platform,
        "arch": platform.machine() or "unknown",
        "kernel": platform.release() or "",
        "cpu_model": _detect_cpu_model(),
        "physical_cores": len(topo.all_physical_cores),
        "logical_cpus": topo.total_logical_cpus,
        "mem_total_mib": _detect_mem_total_mib(),
    }


def make_host_slug(host_info: dict[str, Any]) -> str:
    cpu = str(host_info.get("cpu_model") or "host")
    cpu = re.sub(r"\b\d+-core\s+processor\b", "", cpu, flags=re.IGNORECASE)
    cpu = re.sub(r"\bprocessor\b|\bcpu\b|\(r\)|\(tm\)", "", cpu, flags=re.IGNORECASE)
    parts = [
        cpu.strip(),
        str(host_info.get("os") or sys.platform),
        str(host_info.get("arch") or platform.machine()),
    ]
    raw = "-".join(p for p in parts if p)
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return slug[:64] or "default"


# -----------------------------------------------------------------------------
# Core selection & statistics helpers
# -----------------------------------------------------------------------------


def select_exclusive_cores(
    topo: HostCpuTopology,
    req_cores: int,
) -> tuple[list[int], list[int], list[int]]:
    """Select `req_cores` highest-prefcore physical cores (zero SMT) + isolated control cores.

    Returns `(worker_phys_cores, control_phys_cores, control_logical_cpus)`.
    """
    req = max(1, min(req_cores, max(1, len(topo.all_physical_cores))))
    ranking = topo.prefcore_ranking

    if topo.ccds and len(topo.ccds[0]) >= req:
        cand = list(topo.ccds[0])
    else:
        cand = list(topo.all_physical_cores)

    if ranking:
        cand.sort(key=lambda c: (-ranking.get(c, 0), c))
    worker_cores = sorted(cand[:req])
    worker_set = set(worker_cores)

    control_phys = [c for c in topo.all_physical_cores if c not in worker_set]
    control_logical = sorted(
        {
            sib
            for phys in control_phys
            for sib in (topo.siblings_by_phys.get(phys) or [phys])
        }
    )
    return (worker_cores, control_phys, control_logical)


def _mean_nonnull(vals: list[Optional[float]]) -> Optional[float]:
    clean = [float(v) for v in vals if v is not None]
    return (sum(clean) / len(clean)) if clean else None


def _max_nonnull(vals: list[Optional[float]]) -> Optional[float]:
    clean = [float(v) for v in vals if v is not None]
    return max(clean) if clean else None


def _percentile_sorted(vals: list[float], p: float) -> Optional[float]:
    if not vals:
        return None
    idx = int((len(vals) - 1) * max(0.0, min(1.0, p)) + 0.5)
    return vals[min(idx, len(vals) - 1)]


def _round_opt(val: Optional[float], ndigits: int = 4) -> Optional[float]:
    return round(float(val), ndigits) if val is not None else None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# -----------------------------------------------------------------------------
# Result extractors (single & cosmic-sweep)
# -----------------------------------------------------------------------------


def summarize_single_report(
    report: dict[str, Any],
    *,
    requested_recipes: list[str],
    episodes_per_recipe: int,
    configured_threads: int,
) -> dict[str, Any]:
    rows = report.get("per_recipe") or []
    sup_rows = [r for r in rows if r.get("supported")]

    step_means = [float(r["step_ms_mean"]) for r in sup_rows if r.get("step_ms_mean") is not None]
    step_p50s = [float(r["step_ms_p50"]) for r in sup_rows if r.get("step_ms_p50") is not None]
    step_p95s = [float(r["step_ms_p95"]) for r in sup_rows if r.get("step_ms_p95") is not None]
    runner_means = [
        float(r["runner_mean_step_ms"])
        for r in sup_rows
        if r.get("runner_mean_step_ms") is not None
    ]
    runner_p50s = [
        float(r["runner_step_ms_p50"])
        for r in sup_rows
        if r.get("runner_step_ms_p50") is not None
    ]
    runner_p95s = [
        float(r["runner_step_ms_p95"])
        for r in sup_rows
        if r.get("runner_step_ms_p95") is not None
    ]
    prep_vals = [float(r["prepare_ms"]) for r in sup_rows if r.get("prepare_ms") is not None]
    solve_vals = [
        float(r["runner_solve_wall_ms"] if r.get("runner_solve_wall_ms") is not None else r["solve_wall_ms"])
        for r in sup_rows
        if (r.get("runner_solve_wall_ms") is not None or r.get("solve_wall_ms") is not None)
    ]
    rss_vals = [
        float(r["peak_rss_mib"])
        for r in sup_rows
        if r.get("peak_rss_mib") is not None and float(r["peak_rss_mib"]) > 0
    ]
    iter_vals = [
        float(r["iterations"])
        for r in sup_rows
        if r.get("iterations") is not None and float(r["iterations"]) > 0
    ]
    cpu_vals = [
        float(r["cpu_core_ms_per_recipe"])
        for r in sup_rows
        if r.get("cpu_core_ms_per_recipe") is not None
    ]
    thread_vals = [int(r["max_threads"]) for r in sup_rows if r.get("max_threads")]

    meta = report.get("meta") or {}
    peak_rss = max(rss_vals) if rss_vals else (
        float(meta["global_peak_rss_mib"]) if meta.get("global_peak_rss_mib") else None
    )

    per_recipe_summary = [
        {
            "id": r.get("id"),
            "recipe_id": r.get("recipe_id"),
            "is_expert": bool(r.get("is_expert")),
            "supported": bool(r.get("supported")),
            "episodes_run": int(r.get("episodes_run") or 0),
            "mean_steps": _round_opt(r.get("mean_steps"), 3),
            "step_ms_mean": _round_opt(r.get("step_ms_mean"), 4),
            "step_ms_p50": _round_opt(r.get("step_ms_p50"), 4),
            "step_ms_p95": _round_opt(r.get("step_ms_p95"), 4),
            "runner_mean_step_ms": _round_opt(r.get("runner_mean_step_ms"), 4),
            "prepare_wall_ms": _round_opt(r.get("prepare_ms"), 4),
            "solve_wall_ms": _round_opt(
                r.get("runner_solve_wall_ms")
                if r.get("runner_solve_wall_ms") is not None
                else r.get("solve_wall_ms"),
                4,
            ),
            "peak_rss_mib": _round_opt(r.get("peak_rss_mib"), 3),
            "iterations": r.get("iterations"),
            "cpu_core_ms": _round_opt(r.get("cpu_core_ms_per_recipe"), 2),
            "max_threads": int(r.get("max_threads") or configured_threads),
        }
        for r in rows
    ]

    return {
        "supported_recipes": len(sup_rows),
        "total_recipes": len(requested_recipes),
        "episodes_per_recipe": episodes_per_recipe,
        "step_ms_mean": _round_opt(_mean_nonnull(step_means), 4),
        "step_ms_p50": _round_opt(_mean_nonnull(step_p50s), 4),
        "step_ms_p95": _round_opt(_max_nonnull(step_p95s), 4),
        "runner_mean_step_ms": _round_opt(_mean_nonnull(runner_means), 4),
        "runner_step_ms_p50": _round_opt(_mean_nonnull(runner_p50s), 4),
        "runner_step_ms_p95": _round_opt(_max_nonnull(runner_p95s), 4),
        "prepare_wall_ms_mean": _round_opt(_mean_nonnull(prep_vals), 4),
        "prepare_wall_ms_max": _round_opt(_max_nonnull(prep_vals), 4),
        "solve_wall_ms_mean": _round_opt(_mean_nonnull(solve_vals), 4),
        "solve_wall_ms_max": _round_opt(_max_nonnull(solve_vals), 4),
        "peak_rss_mib": _round_opt(peak_rss, 3),
        "peak_rss_mib_mean": _round_opt(_mean_nonnull(rss_vals), 3),
        "iterations_mean": _round_opt(_mean_nonnull(iter_vals), 2),
        "cpu_core_ms": _round_opt(sum(cpu_vals) if cpu_vals else None, 2),
        "threads": max(thread_vals) if thread_vals else configured_threads,
        "per_recipe": per_recipe_summary,
    }


def summarize_cosmic_sweep_report(
    report: dict[str, Any],
    *,
    profile: str,
    requested_cases: list[str],
    episodes_per_case: int,
    configured_threads: int,
) -> dict[str, Any]:
    cases = report.get("cases") or []
    sup_cases = [c for c in cases if c.get("supported")]

    per_ep_step_ms: list[float] = []
    total_wall_ms = 0.0
    total_steps = 0
    prep_vals: list[float] = []
    solve_vals: list[float] = []
    rss_vals: list[float] = []
    iter_vals: list[float] = []
    cpu_vals: list[float] = []
    thread_vals: list[int] = []
    per_case_summary: list[dict[str, Any]] = []

    for c in cases:
        eps = c.get("episodes") or []
        c_step_samples: list[float] = []
        c_wall = 0.0
        c_steps = 0
        c_preps: list[float] = []
        for ep in eps:
            steps = int(ep.get("steps") or 0)
            wall = float(ep.get("wall_ms") or 0.0)
            if steps > 0 and wall > 0.0:
                c_step_samples.append(wall / steps)
                c_wall += wall
                c_steps += steps
            pw = ep.get("prepare_wall_ms")
            if pw is not None:
                c_preps.append(float(pw))
            it = ep.get("iterations")
            if it is not None and float(it) > 0:
                iter_vals.append(float(it))

        c_step_samples.sort()
        c_runner_step = (c_wall / c_steps) if c_steps > 0 else None
        macro_solve = c.get("macro_solve_wall_ms")

        if c.get("supported"):
            per_ep_step_ms.extend(c_step_samples)
            total_wall_ms += c_wall
            total_steps += c_steps
            prep_vals.extend(c_preps)
            if macro_solve is not None:
                solve_vals.append(float(macro_solve))
            elif c.get("mean_wall_ms") is not None:
                solve_vals.append(float(c["mean_wall_ms"]))
            if c.get("peak_rss_mib") is not None and float(c["peak_rss_mib"]) > 0:
                rss_vals.append(float(c["peak_rss_mib"]))
            if c.get("iterations") is not None and float(c["iterations"]) > 0:
                iter_vals.append(float(c["iterations"]))
            if c.get("cpu_core_ms") is not None:
                cpu_vals.append(float(c["cpu_core_ms"]))
            if c.get("max_threads"):
                thread_vals.append(int(c["max_threads"]))

        per_case_summary.append(
            {
                "case_key": c.get("case_key"),
                "mission_id": c.get("mission_id"),
                "recipe_id": c.get("recipe_id"),
                "duty_action": c.get("duty_action"),
                "charge_cap": c.get("charge_cap"),
                "supported": bool(c.get("supported")),
                "episodes_run": int(c.get("episodes_run") or len(eps)),
                "step_ms_mean": _round_opt(_mean_nonnull(c_step_samples), 4),
                "step_ms_p50": _round_opt(_percentile_sorted(c_step_samples, 0.50), 4),
                "step_ms_p95": _round_opt(_percentile_sorted(c_step_samples, 0.95), 4),
                "runner_mean_step_ms": _round_opt(c_runner_step, 4),
                "prepare_wall_ms_mean": _round_opt(_mean_nonnull(c_preps), 4),
                "prepare_wall_ms_max": _round_opt(_max_nonnull(c_preps), 4),
                "solve_wall_ms": _round_opt(float(macro_solve) if macro_solve is not None else None, 4),
                "peak_rss_mib": _round_opt(c.get("peak_rss_mib"), 3),
                "cpu_core_ms": _round_opt(c.get("cpu_core_ms"), 2),
                "max_threads": int(c.get("max_threads") or configured_threads),
            }
        )

    per_ep_step_ms.sort()
    runner_mean_step = (total_wall_ms / total_steps) if total_steps > 0 else None
    meta = report.get("meta") or {}
    peak_rss = max(rss_vals) if rss_vals else (
        float(meta["global_peak_rss_mib"]) if meta.get("global_peak_rss_mib") else None
    )

    return {
        "profile": profile,
        "supported_cases": len(sup_cases),
        "total_cases": len(requested_cases),
        "episodes_per_case": episodes_per_case,
        "step_ms_mean": _round_opt(_mean_nonnull(per_ep_step_ms), 4),
        "step_ms_p50": _round_opt(_percentile_sorted(per_ep_step_ms, 0.50), 4),
        "step_ms_p95": _round_opt(_percentile_sorted(per_ep_step_ms, 0.95), 4),
        "runner_mean_step_ms": _round_opt(runner_mean_step, 4),
        "prepare_wall_ms_mean": _round_opt(_mean_nonnull(prep_vals), 4),
        "prepare_wall_ms_max": _round_opt(_max_nonnull(prep_vals), 4),
        "solve_wall_ms_mean": _round_opt(_mean_nonnull(solve_vals), 4),
        "solve_wall_ms_max": _round_opt(_max_nonnull(solve_vals), 4),
        "peak_rss_mib": _round_opt(peak_rss, 3),
        "peak_rss_mib_mean": _round_opt(_mean_nonnull(rss_vals), 3),
        "iterations_mean": _round_opt(_mean_nonnull(iter_vals), 2),
        "cpu_core_ms": _round_opt(sum(cpu_vals) if cpu_vals else None, 2),
        "threads": max(thread_vals) if thread_vals else configured_threads,
        "per_case": per_case_summary,
    }


# -----------------------------------------------------------------------------
# Execution helpers
# -----------------------------------------------------------------------------


def _probe_hello(
    solver_cmd: str,
    threads: int,
    budget_ms: int,
    *,
    base_env: dict[str, str],
    no_pin: bool,
    runner_pin_cores: list[int],
) -> dict[str, Any]:
    cmd = [
        str(RUNNER),
        "--probe-hello",
        "--solver-cmd",
        solver_cmd,
        "--threads",
        str(max(1, threads)),
        "--budget-ms",
        str(budget_ms),
    ]
    if not no_pin and runner_pin_cores:
        cmd.extend(["--runner-pin-cores", format_core_list(runner_pin_cores)])
    proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
        raise RuntimeError(f"probe-hello failed: {' | '.join(err)}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("probe-hello returned empty stdout")
    return json.loads(lines[-1])


def _run_single_track(
    spec: single_suite.SolverSpec,
    *,
    recipes: list[str],
    episodes: int,
    profile: str,
    max_steps: int,
    pinned_cores: list[int],
    control_cores: list[int],
    no_pin: bool,
    base_env: dict[str, str],
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(prefix=f"csb_perf_s_{spec.solver_id}_", suffix=".json", delete=False) as tf:
        tmp_out = Path(tf.name)
    try:
        cmd = [
            str(RUNNER),
            "--mode",
            "single",
            "--dataset",
            str(SINGLE_DATASET),
            "--profile",
            profile,
            "--solver-cmd",
            spec.solver_cmd,
            "--solver-id",
            spec.solver_id,
            "--solver-label",
            spec.solver_label,
            "--episodes-normal",
            str(episodes),
            "--episodes-expert",
            str(episodes),
            "--budget-ms",
            str(spec.budget_ms),
            "--macro-budget-ms",
            str(spec.macro_budget_ms),
            "--threads",
            str(max(1, spec.threads)),
            "--max-steps",
            str(max_steps),
            "--prepare-timeout-ms",
            str(spec.prepare_timeout_ms),
            "--step-timeout-grace-ms",
            str(spec.step_timeout_grace_ms),
            "--only-recipes",
            ",".join(recipes),
            "--out",
            str(tmp_out),
        ]
        if spec.isolate_per_recipe:
            cmd.append("--isolate-per-recipe")
        if spec.max_sims is not None:
            cmd.extend(["--max-sims", str(spec.max_sims)])
        if not no_pin and pinned_cores:
            cmd.extend(["--pin-cores", format_core_list(pinned_cores)])
        if not no_pin and control_cores:
            cmd.extend(["--runner-pin-cores", format_core_list(control_cores)])

        proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
            raise RuntimeError(f"single microbench failed for {spec.solver_id}: {' | '.join(err)}")
        return json.loads(tmp_out.read_text(encoding="utf-8"))
    finally:
        tmp_out.unlink(missing_ok=True)


def _run_cosmic_track(
    spec: cosmic_common.SolverSpec,
    *,
    profile: str,
    case_keys: list[str],
    episodes: int,
    max_steps: int,
    pinned_cores: list[int],
    control_cores: list[int],
    no_pin: bool,
    base_env: dict[str, str],
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(prefix=f"csb_perf_c_{spec.solver_id}_", suffix=".json", delete=False) as tf:
        tmp_out = Path(tf.name)
    try:
        cmd = [
            str(RUNNER),
            "--mode",
            "cosmic-sweep",
            "--mission-dataset",
            str(COSMIC_DATASET),
            "--profile",
            profile,
            "--solver-cmd",
            spec.solver_cmd,
            "--solver-id",
            spec.solver_id,
            "--solver-label",
            spec.solver_label,
            "--episodes",
            str(episodes),
            "--budget-ms",
            str(spec.budget_ms),
            "--macro-budget-ms",
            str(spec.macro_budget_ms),
            "--threads",
            str(max(1, spec.threads)),
            "--max-steps",
            str(max_steps),
            "--prepare-timeout-ms",
            str(spec.prepare_timeout_ms),
            "--step-timeout-grace-ms",
            str(spec.step_timeout_grace_ms),
            "--only-cases",
            ",".join(case_keys),
            "--out",
            str(tmp_out),
        ]
        if spec.isolate_per_mission:
            cmd.append("--isolate-per-recipe")
        if not no_pin and pinned_cores:
            cmd.extend(["--pin-cores", format_core_list(pinned_cores)])
        if not no_pin and control_cores:
            cmd.extend(["--runner-pin-cores", format_core_list(control_cores)])

        proc = subprocess.run(cmd, cwd=str(BASE), env=base_env, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
            raise RuntimeError(f"cosmic microbench failed for {spec.solver_id}: {' | '.join(err)}")
        return json.loads(tmp_out.read_text(encoding="utf-8"))
    finally:
        tmp_out.unlink(missing_ok=True)


def _validate_datasets(
    single_recipes: list[str],
    cosmic_profile: str,
    cosmic_cases: list[str],
    tracks: list[str],
) -> None:
    if "single" in tracks:
        valid_single = set(single_suite.ALL_IDS)
        missing = [r for r in single_recipes if r not in valid_single]
        if missing:
            raise SystemExit(f"ERROR: unknown single recipe ID(s): {missing}")
    if "cosmic" in tracks:
        ds = json.loads(COSMIC_DATASET.read_text(encoding="utf-8"))
        derived = sweep_suite.derive_cosmic_sweep_cases(ds, cosmic_profile)
        valid_cases = {c.case_key for c in derived}
        missing = [c for c in cosmic_cases if c not in valid_cases]
        if missing:
            raise SystemExit(
                f"ERROR: unknown cosmic case_key(s) under profile '{cosmic_profile}': {missing}"
            )


def _existing_covers_tracks(path: Path, need_single: bool, need_cosmic: bool) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not (data.get("meta") or {}).get("isolated_1p"):
        return None
    if need_single and not isinstance(data.get("single"), dict):
        return None
    if need_cosmic and not isinstance(data.get("cosmic"), dict):
        return None
    return data


def _build_summary_payload(
    *,
    out_dir: Path,
    host_slug: str,
    host_info: dict[str, Any],
    sim_fingerprint: str,
    track: str,
    single_recipes: list[str],
    cosmic_profile: str,
    cosmic_cases: list[str],
    episodes_single: int,
    episodes_cosmic: int,
    solver_records: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for sid in sorted(solver_records.keys()):
        rec = solver_records[sid]
        meta = rec.get("meta") or {}
        compact[sid] = {
            "file": f"{sid}.json",
            "solver_label": meta.get("solver_label"),
            "solver_mode": meta.get("solver_mode"),
            "threads": meta.get("threads"),
            "pinned_cores": meta.get("pinned_cores"),
            "single": (
                {
                    k: rec["single"].get(k)
                    for k in (
                        "supported_recipes",
                        "total_recipes",
                        "step_ms_mean",
                        "step_ms_p50",
                        "step_ms_p95",
                        "runner_mean_step_ms",
                        "prepare_wall_ms_mean",
                        "prepare_wall_ms_max",
                        "solve_wall_ms_mean",
                        "solve_wall_ms_max",
                        "peak_rss_mib",
                        "iterations_mean",
                        "cpu_core_ms",
                        "threads",
                    )
                }
                if isinstance(rec.get("single"), dict)
                else None
            ),
            "cosmic": (
                {
                    k: rec["cosmic"].get(k)
                    for k in (
                        "profile",
                        "supported_cases",
                        "total_cases",
                        "step_ms_mean",
                        "step_ms_p50",
                        "step_ms_p95",
                        "runner_mean_step_ms",
                        "prepare_wall_ms_mean",
                        "prepare_wall_ms_max",
                        "solve_wall_ms_mean",
                        "solve_wall_ms_max",
                        "peak_rss_mib",
                        "iterations_mean",
                        "cpu_core_ms",
                        "threads",
                    )
                }
                if isinstance(rec.get("cosmic"), dict)
                else None
            ),
        }
    return {
        "schema_version": SCHEMA_VERSION_SUMMARY,
        "meta": {
            "isolated_1p": True,
            "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "host_slug": host_slug,
            "host_info": host_info,
            "sim_fingerprint": sim_fingerprint,
            "out_dir": str(out_dir),
            "track": track,
            "single_recipes": single_recipes,
            "cosmic_profile": cosmic_profile,
            "cosmic_cases": cosmic_cases,
            "episodes_single": episodes_single,
            "episodes_cosmic": episodes_cosmic,
            "solver_count": len(compact),
        },
        "solvers": compact,
    }


# -----------------------------------------------------------------------------
# CLI
# -----------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run standalone 1P exclusive performance & memory microbenchmarks serially.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument(
        "--solvers",
        type=str,
        default=None,
        help="Comma-separated solver IDs to benchmark (default: all catalog solvers for selected track).",
    )
    ap.add_argument(
        "--track",
        choices=("single", "cosmic", "all"),
        default="all",
        help="Track(s) to measure: single (4 rep recipes), cosmic (2 high-charge cases), or all.",
    )
    ap.add_argument(
        "--episodes-single",
        type=int,
        default=DEFAULT_EPISODES_SINGLE,
        help="Episodes per single-craft recipe for step-mode solvers (macro solvers always solve once).",
    )
    ap.add_argument(
        "--episodes-cosmic",
        type=int,
        default=DEFAULT_EPISODES_COSMIC,
        help="Episodes per cosmic sweep case for step-mode solvers (macro solvers always solve once).",
    )
    ap.add_argument(
        "--host-slug",
        type=str,
        default="auto",
        help="Host directory slug under results/perf_microbench/<host_slug> ('auto' derives from CPU/OS).",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory override (default: results/perf_microbench/<host_slug>).",
    )
    ap.add_argument(
        "--single-recipes",
        type=str,
        default=",".join(DEFAULT_SINGLE_RECIPES),
        help="Comma-separated representative single-craft recipe IDs.",
    )
    ap.add_argument(
        "--profile-single",
        type=str,
        default=DEFAULT_SINGLE_PROFILE,
        help="Crafter profile for single-craft track.",
    )
    ap.add_argument(
        "--cosmic-profile",
        type=str,
        default=DEFAULT_COSMIC_PROFILE,
        help="Gear profile for cosmic track.",
    )
    ap.add_argument(
        "--cosmic-cases",
        type=str,
        default=",".join(DEFAULT_COSMIC_CASES),
        help="Comma-separated canonical cosmic sweep case keys.",
    )
    ap.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help="Safety step cap per craft.",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Skip solvers whose existing JSON in --out-dir already covers the requested track(s).",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Force re-execution and overwrite existing solver JSONs (overrides --resume).",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the complete serial 1P execution plan without running bench-runner or writing files.",
    )
    ap.add_argument(
        "--no-pin",
        action="store_true",
        help="Disable Linux CPU core pinning (automatically enabled on non-Linux hosts).",
    )
    ap.add_argument(
        "--list-solvers",
        action="store_true",
        help="List available solver IDs from the catalogs and exit.",
    )
    return ap.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.episodes_single < 1 or args.episodes_cosmic < 1:
        raise SystemExit("ERROR: --episodes-single and --episodes-cosmic must be >= 1")

    topo = HostCpuTopology.detect()
    host_info = collect_host_info(topo)
    host_slug = make_host_slug(host_info) if (not args.host_slug or args.host_slug == "auto") else args.host_slug
    out_dir = args.out_dir if args.out_dir is not None else (BASE / "results/perf_microbench" / host_slug)
    no_pin = resolve_effective_no_pin(args.no_pin, prefix="[perf-microbench]")

    tracks = ["single", "cosmic"] if args.track == "all" else [args.track]
    single_recipes = [x.strip() for x in args.single_recipes.split(",") if x.strip()]
    cosmic_cases = [x.strip() for x in args.cosmic_cases.split(",") if x.strip()]
    _validate_datasets(single_recipes, args.cosmic_profile, cosmic_cases, tracks)

    n_phys = max(1, len(topo.all_physical_cores))
    single_catalog = single_suite.build_solver_catalog(max_cores=n_phys)
    cosmic_catalog = cosmic_common.build_cosmic_solver_catalog(max_cores=n_phys)

    if args.list_solvers:
        all_ids = list(dict.fromkeys(list(single_catalog.keys()) + list(cosmic_catalog.keys())))
        print(f"Available solvers ({len(all_ids)}):")
        for sid in all_ids:
            in_s = "single" if sid in single_catalog else "      "
            in_c = "cosmic" if sid in cosmic_catalog else "      "
            ref = single_catalog.get(sid) or cosmic_catalog[sid]
            print(f"  - {sid:26s} [{in_s} | {in_c}] threads={ref.threads}  {ref.solver_label}")
        return 0

    if args.track == "single":
        default_ids = list(single_catalog.keys())
    elif args.track == "cosmic":
        default_ids = list(cosmic_catalog.keys())
    else:
        default_ids = list(dict.fromkeys(list(single_catalog.keys()) + list(cosmic_catalog.keys())))

    if args.solvers:
        selected_ids = [x.strip() for x in args.solvers.split(",") if x.strip()]
        valid_union = set(single_catalog.keys()) | set(cosmic_catalog.keys())
        bad = [x for x in selected_ids if x not in valid_union]
        if bad:
            raise SystemExit(f"ERROR: unknown solver ID(s): {bad}")
    else:
        selected_ids = default_ids

    hasher = ContentHasher(BASE)
    sim_fp = hasher.sim_fingerprint(RUNNER)

    print(
        f"=== 1P Isolated Performance Microbench | host={host_slug} ({host_info['cpu_model']}, "
        f"{host_info['physical_cores']}P/{host_info['logical_cpus']}T) | track={args.track} | "
        f"solvers={len(selected_ids)} | ep_single={args.episodes_single} | ep_cosmic={args.episodes_cosmic} | "
        f"pin={'OFF (--no-pin)' if no_pin else 'ON (exclusive physical, zero SMT)'} | out={out_dir}"
        f"{' | DRY-RUN' if args.dry_run else ''} ===",
        flush=True,
    )
    if "single" in tracks:
        print(f"  Single recipes ({len(single_recipes)}, profile={args.profile_single}): {', '.join(single_recipes)}")
    if "cosmic" in tracks:
        print(f"  Cosmic cases ({len(cosmic_cases)}, profile={args.cosmic_profile}): {', '.join(cosmic_cases)}")

    plan_rows: list[dict[str, Any]] = []
    for sid in selected_ids:
        s_spec = single_catalog.get(sid) if "single" in tracks else None
        c_spec = cosmic_catalog.get(sid) if "cosmic" in tracks else None
        if s_spec is None and c_spec is None:
            continue
        req_threads = max(
            s_spec.threads if s_spec is not None else 1,
            c_spec.threads if c_spec is not None else 1,
        )
        worker_cores, control_phys, control_logical = select_exclusive_cores(topo, req_threads)
        solver_out = out_dir / f"{sid}.json"
        cached = (
            _existing_covers_tracks(solver_out, s_spec is not None, c_spec is not None)
            if (args.resume and not args.force)
            else None
        )
        plan_rows.append(
            {
                "solver_id": sid,
                "single_spec": s_spec,
                "cosmic_spec": c_spec,
                "req_threads": req_threads,
                "worker_cores": worker_cores,
                "control_phys": control_phys,
                "control_logical": control_logical,
                "out_path": solver_out,
                "cached": cached,
            }
        )

    if args.dry_run:
        print(f"\n[DRY-RUN] Serial execution plan ({len(plan_rows)} solver(s), isolated_1p=True, zero concurrency):")
        for idx, item in enumerate(plan_rows, 1):
            t_list = []
            if item["single_spec"] is not None:
                t_list.append(f"single({len(single_recipes)}r x {args.episodes_single}ep)")
            if item["cosmic_spec"] is not None:
                t_list.append(f"cosmic({len(cosmic_cases)}c x {args.episodes_cosmic}ep)")
            pin_s = (
                "no-pin"
                if no_pin
                else f"pin={format_core_list(item['worker_cores'])} ctrl={format_core_list(item['control_phys'])}"
            )
            status_s = "SKIP(resume)" if item["cached"] is not None else "RUN"
            print(
                f"  [{idx:02d}/{len(plan_rows):02d}] {status_s:12s} {item['solver_id']:26s} "
                f"req_cores={item['req_threads']} | {pin_s} | tracks={' + '.join(t_list)} -> {item['out_path']}"
            )
        print(f"[DRY-RUN] Summary target: {out_dir / 'summary.json'}")
        return 0

    if not RUNNER.is_file():
        print(f"ERROR: bench-runner release binary not found at {RUNNER}", file=sys.stderr)
        return 2

    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    out_dir.mkdir(parents=True, exist_ok=True)
    all_records: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    for idx, item in enumerate(plan_rows, 1):
        sid = item["solver_id"]
        s_spec = item["single_spec"]
        c_spec = item["cosmic_spec"]
        worker_cores = item["worker_cores"]
        control_logical = item["control_logical"]
        solver_out: Path = item["out_path"]

        if item["cached"] is not None:
            print(f"[{idx:02d}/{len(plan_rows):02d}] RESUME {sid} (loaded {solver_out})", flush=True)
            all_records[sid] = item["cached"]
            continue

        if not no_pin and control_logical:
            pin_self_to_cores(control_logical)

        ref_spec = s_spec or c_spec
        assert ref_spec is not None
        t0 = time.monotonic()
        try:
            hello = _probe_hello(
                ref_spec.solver_cmd,
                ref_spec.threads,
                ref_spec.budget_ms,
                base_env=base_env,
                no_pin=no_pin,
                runner_pin_cores=control_logical,
            )
            sched_prof = ScheduleProfile.from_hello(hello)
            is_macro = sched_prof.mode == "macro"
            ep_single_eff = 1 if is_macro else args.episodes_single
            ep_cosmic_eff = 1 if is_macro else args.episodes_cosmic

            single_summary: Optional[dict[str, Any]] = None
            if s_spec is not None:
                raw_single = _run_single_track(
                    s_spec,
                    recipes=single_recipes,
                    episodes=ep_single_eff,
                    profile=args.profile_single,
                    max_steps=args.max_steps,
                    pinned_cores=worker_cores,
                    control_cores=control_logical,
                    no_pin=no_pin,
                    base_env=base_env,
                )
                single_summary = summarize_single_report(
                    raw_single,
                    requested_recipes=single_recipes,
                    episodes_per_recipe=ep_single_eff,
                    configured_threads=s_spec.threads,
                )

            cosmic_summary: Optional[dict[str, Any]] = None
            if c_spec is not None:
                raw_cosmic = _run_cosmic_track(
                    c_spec,
                    profile=args.cosmic_profile,
                    case_keys=cosmic_cases,
                    episodes=ep_cosmic_eff,
                    max_steps=args.max_steps,
                    pinned_cores=worker_cores,
                    control_cores=control_logical,
                    no_pin=no_pin,
                    base_env=base_env,
                )
                cosmic_summary = summarize_cosmic_sweep_report(
                    raw_cosmic,
                    profile=args.cosmic_profile,
                    requested_cases=cosmic_cases,
                    episodes_per_case=ep_cosmic_eff,
                    configured_threads=c_spec.threads,
                )

            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION_SOLVER,
                "meta": {
                    "isolated_1p": True,
                    "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "solver_id": sid,
                    "solver_label": ref_spec.solver_label,
                    "solver_mode": sched_prof.mode,
                    "solver_version": str(hello.get("version") or ""),
                    "threads": item["req_threads"],
                    "pinned_cores": [] if no_pin else worker_cores,
                    "control_cores": [] if no_pin else item["control_phys"],
                    "no_pin": no_pin,
                    "schedule_profile": {
                        "mode": sched_prof.mode,
                        "timing_sensitive": sched_prof.timing_sensitive,
                        "compute_profile": sched_prof.compute_profile,
                        "memory_profile": sched_prof.memory_profile,
                        "prefers_isolated_process": sched_prof.prefers_isolated_process,
                    },
                    "host_slug": host_slug,
                    "host_info": host_info,
                    "sim_fingerprint": sim_fp,
                    "tracks_requested": tracks,
                    "single_profile": args.profile_single if s_spec is not None else None,
                    "single_recipes": single_recipes if s_spec is not None else [],
                    "cosmic_profile": args.cosmic_profile if c_spec is not None else None,
                    "cosmic_cases": cosmic_cases if c_spec is not None else [],
                    "episodes_single": ep_single_eff if s_spec is not None else 0,
                    "episodes_cosmic": ep_cosmic_eff if c_spec is not None else 0,
                    "wall_s": round(time.monotonic() - t0, 3),
                },
                "single": single_summary,
                "cosmic": cosmic_summary,
            }
            _atomic_write_json(solver_out, record)
            all_records[sid] = record

            s_rss = single_summary.get("peak_rss_mib") if single_summary else None
            s_lat = (
                (single_summary.get("solve_wall_ms_mean") if is_macro else single_summary.get("step_ms_mean"))
                if single_summary
                else None
            )
            print(
                f"[{idx:02d}/{len(plan_rows):02d}] DONE {sid:26s} mode={sched_prof.mode:5s} "
                f"lat={s_lat if s_lat is not None else '-'}ms rss={s_rss if s_rss is not None else '-'}MiB "
                f"wall={record['meta']['wall_s']:.2f}s -> {solver_out}",
                flush=True,
            )
        except Exception as exc:
            print(f"[{idx:02d}/{len(plan_rows):02d}] FAIL {sid}: {exc}", file=sys.stderr, flush=True)
            failures.append(f"{sid}: {exc}")

    # Include any pre-existing solver JSONs in out_dir when aggregating summary.json
    for p in sorted(out_dir.glob("*.json")):
        if p.name == "summary.json":
            continue
        sid = p.stem
        if sid not in all_records:
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and (loaded.get("meta") or {}).get("isolated_1p"):
                    all_records[sid] = loaded
            except (OSError, json.JSONDecodeError):
                pass

    summary = _build_summary_payload(
        out_dir=out_dir,
        host_slug=host_slug,
        host_info=host_info,
        sim_fingerprint=sim_fp,
        track=args.track,
        single_recipes=single_recipes,
        cosmic_profile=args.cosmic_profile,
        cosmic_cases=cosmic_cases,
        episodes_single=args.episodes_single,
        episodes_cosmic=args.episodes_cosmic,
        solver_records=all_records,
    )
    summary_path = out_dir / "summary.json"
    _atomic_write_json(summary_path, summary)
    print(f"\n[perf-microbench] Wrote summary ({len(all_records)} solver(s)) -> {summary_path}", flush=True)

    if failures:
        print(f"[perf-microbench] {len(failures)} failure(s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
