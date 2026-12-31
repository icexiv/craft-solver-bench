"""Built-in pluggable ExecutionPolicy implementations.

Implements the four scheduling policies without any solver-ID string hardcoding:
  - `strict-12p`      (default): Single physical-core pool (12P on 16C hosts, zero SMT).
  - `dual-pool-16p`   : Stage 1 timing-sensitive -> 12P physical; Stage 2 insensitive -> 16P physical.
  - `dual-pool-smt24` : Stage 1 timing-sensitive -> 12P physical; Stage 2 insensitive -> 24T SMT;
                        Stage 3 mandatory exclusive 1P physical latency calibration + bit-identity check.
  - `hetero-14p`      : Stage 1 timing-sensitive -> 14P physical with `heavy_simd` capped at <=10 total
                        and <=5 per CCD (backfilled by non-SIMD profiles); Stage 2 insensitive -> 16P/24T.
"""

from __future__ import annotations

from typing import Any

from .base import (
    CalibrationFactory,
    CalibrationSummary,
    CorePoolSpec,
    ExecutionPolicy,
    ExecutionStage,
    ScheduleProfile,
    WorkResult,
    WorkUnit,
)
from .core_pool import CorePoolAllocator, HostCpuTopology, default_safe_max_cores


def _default_calibration_unit(
    solver_id: str,
    solver_units: list[WorkUnit],
    calib_episodes: int,
    calib_recipe: str,
) -> WorkUnit:
    """Generic fallback calibration WorkUnit used when no suite-specific factory is supplied."""
    rep = max(solver_units, key=lambda u: (u.est_wall_s, len(u.case_keys), u.unit_id))
    target_id = (
        calib_recipe
        if calib_recipe and calib_recipe != "auto"
        else (rep.case_keys[0] if rep.case_keys else rep.unit_id)
    )
    est_calib_s = max(1.0, min(12.0, rep.est_wall_s * 0.15))
    return WorkUnit(
        unit_id=f"calib1p::{solver_id}::{target_id}[0..{calib_episodes}]",
        group_key=rep.group_key,
        solver_id=solver_id,
        profile=rep.profile,
        case_keys=[target_id],
        req_cores=max(1, rep.req_cores),
        est_ram_gib=rep.est_ram_gib,
        est_wall_s=est_calib_s,
        exclusive_rss=True,
        payload=rep.payload,
        schedule_profile=rep.schedule_profile,
        is_calibration=True,
        calibration_meta={
            "target_kind": "single_recipe",
            "target_id": target_id,
            "episode_range": [0, calib_episodes],
        },
        suite=rep.suite,
    )


def _build_calibration_stage(
    pool_d_units: list[WorkUnit],
    topo: HostCpuTopology,
    *,
    max_ram_gib: float,
    calib_episodes: int,
    calib_recipe: str,
    calibration_factory: CalibrationFactory | None,
) -> ExecutionStage | None:
    """Collect unique step-mode solvers from Pool D and create an exclusive 1P calibration stage."""
    by_solver: dict[str, list[WorkUnit]] = {}
    for u in pool_d_units:
        if u.is_calibration:
            continue
        if u.schedule_profile.mode != "step":
            continue
        by_solver.setdefault(u.solver_id, []).append(u)

    if not by_solver:
        return None

    calib_units: list[WorkUnit] = []
    for sid in sorted(by_solver.keys()):
        sunits = by_solver[sid]
        cunit: WorkUnit | None = None
        if calibration_factory is not None:
            cunit = calibration_factory(sid, sunits, calib_episodes, calib_recipe)
        else:
            cunit = _default_calibration_unit(sid, sunits, calib_episodes, calib_recipe)
        if cunit is not None:
            cunit.is_calibration = True
            cunit.exclusive_rss = True
            calib_units.append(cunit)

    if not calib_units:
        return None

    max_req = max(max(1, u.req_cores) for u in calib_units)
    ccd0_cap = len(topo.ccds[0]) if topo.ccds else len(topo.all_physical_cores)
    target_slots = min(max(1, max_req), max(1, ccd0_cap))
    return ExecutionStage(
        stage_id="calib_1p",
        units=calib_units,
        pool_spec=CorePoolSpec(
            target_slots=target_slots,
            allow_smt=False,
            homogeneous_ccd=0,
            reserve_control_cores=True,
            prefer_high_perf_for_workers=True,
        ),
        max_ram_gib=max_ram_gib,
        exclusive_stage=True,
        latency_contaminated=False,
        notes=f"Exclusive 1P physical-pin latency calibration ({len(calib_units)} solver(s), ep=0..{calib_episodes})",
    )


def _compare_bit_identity(
    calib_payload: dict[str, Any],
    main_payload: dict[str, Any] | None,
) -> tuple[bool, list[int]]:
    """Compare per-episode decisions/outcomes between 1P isolated calibration and Pool D main run."""
    if not main_payload:
        return (True, [])

    kind = str(calib_payload.get("target_kind") or "single_recipe")
    mismatches: list[int] = []

    if kind == "single_recipe":
        c_vec = calib_payload.get("episode_target_success")
        m_vec = main_payload.get("episode_target_success")
        if isinstance(c_vec, list) and isinstance(m_vec, list):
            n = min(len(c_vec), len(m_vec))
            for i in range(n):
                if int(c_vec[i]) != int(m_vec[i]):
                    mismatches.append(i)
            # Also verify exact steps / quality if episode counts match identically
            if len(c_vec) == len(m_vec) and n > 0:
                c_steps = calib_payload.get("mean_steps")
                m_steps = main_payload.get("mean_steps")
                c_qual = calib_payload.get("mean_quality_ratio")
                m_qual = main_payload.get("mean_quality_ratio")
                if (
                    c_steps is not None
                    and m_steps is not None
                    and abs(float(c_steps) - float(m_steps)) > 1e-6
                ):
                    if not mismatches:
                        mismatches.append(-1)
                if (
                    c_qual is not None
                    and m_qual is not None
                    and abs(float(c_qual) - float(m_qual)) > 1e-6
                ):
                    if not mismatches:
                        mismatches.append(-1)
        return (len(mismatches) == 0, mismatches)

    if kind == "cosmic_sweep":
        c_eps = calib_payload.get("episodes")
        m_eps = main_payload.get("episodes")
        if isinstance(c_eps, list) and isinstance(m_eps, list):
            n = min(len(c_eps), len(m_eps))
            for i in range(n):
                ce, me = c_eps[i], m_eps[i]
                same = (
                    bool(ce.get("completed")) == bool(me.get("completed"))
                    and int(ce.get("quality") or 0) == int(me.get("quality") or 0)
                    and int(ce.get("charges_used") or 0) == int(me.get("charges_used") or 0)
                    and abs(
                        float(ce.get("standard_live_sim_sec") or 0.0)
                        - float(me.get("standard_live_sim_sec") or 0.0)
                    )
                    <= 1e-6
                )
                if not same:
                    mismatches.append(i)
        return (len(mismatches) == 0, mismatches)

    return (True, [])


def _percentile_sorted(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    idx = int((len(vals) - 1) * max(0.0, min(1.0, p)) + 0.5)
    return vals[min(idx, len(vals) - 1)]


def _extract_step_ms_stats(payload: dict[str, Any] | None) -> tuple[float, float, float]:
    """Return (p50_ms, p95_ms, mean_ms) from either single-recipe or cosmic-sweep payload."""
    if not payload:
        return (0.0, 0.0, 0.0)
    p50 = float(
        payload.get("isolated_step_ms_p50")
        or payload.get("runner_step_ms_p50")
        or payload.get("step_ms_p50")
        or 0.0
    )
    p95 = float(
        payload.get("isolated_step_ms_p95")
        or payload.get("runner_step_ms_p95")
        or payload.get("step_ms_p95")
        or 0.0
    )
    mean_v = float(
        payload.get("isolated_runner_mean_step_ms")
        or payload.get("runner_mean_step_ms")
        or payload.get("step_ms_mean")
        or 0.0
    )
    if p50 > 0.0 or mean_v > 0.0:
        return (p50, p95, mean_v if mean_v > 0.0 else p50)
    eps = payload.get("episodes")
    if isinstance(eps, list) and eps:
        per_ep = sorted(
            float(e.get("wall_ms") or 0.0) / max(1, int(e.get("steps") or 1))
            for e in eps
            if int(e.get("steps") or 0) > 0 and float(e.get("wall_ms") or 0.0) > 0.0
        )
        tot_w = sum(float(e.get("wall_ms") or 0.0) for e in eps)
        tot_s = sum(int(e.get("steps") or 0) for e in eps)
        if per_ep:
            return (
                _percentile_sorted(per_ep, 0.50),
                _percentile_sorted(per_ep, 0.95),
                (tot_w / tot_s) if tot_s > 0 else (sum(per_ep) / len(per_ep)),
            )
    return (0.0, 0.0, 0.0)


def _populate_post_calibration(
    policy_name: str,
    main_results: list[WorkResult],
    calib_results: list[WorkResult],
    report_meta_sink: dict[str, dict[str, Any]],
    stage_map: dict[str, ExecutionStage] | None,
    *,
    strict_bit_identity: bool = True,
) -> CalibrationSummary:
    """Attach scheduler metadata & isolated_latency_calibration records to `report_meta_sink`."""
    # Record execution pool & SMT contamination flags per solver from main results
    main_data_by_target: dict[tuple[str, str], dict[str, Any]] = {}
    for res in main_results:
        sid = res.unit.solver_id
        st = stage_map.get(res.stage_id) if stage_map else None
        contaminated = bool(st.latency_contaminated) if st is not None else False
        meta_entry = report_meta_sink.setdefault(sid, {})
        meta_entry["scheduler_policy"] = policy_name
        meta_entry["execution_pool"] = res.stage_id or meta_entry.get("execution_pool") or "default"
        meta_entry["latency_contaminated_by_smt"] = (
            bool(meta_entry.get("latency_contaminated_by_smt", False)) or contaminated
        )
        if isinstance(res.data, dict):
            # Accept either per-target dict under "targets" or direct target payload
            targets = res.data.get("targets")
            if isinstance(targets, dict):
                for tid, tpayload in targets.items():
                    if isinstance(tpayload, dict):
                        main_data_by_target[(sid, str(tid))] = tpayload
            elif "target_id" in res.data:
                main_data_by_target[(sid, str(res.data["target_id"]))] = res.data

    calibrated_solvers: dict[str, dict[str, Any]] = {}
    bit_mismatches: list[str] = []

    for cres in calib_results:
        sid = cres.unit.solver_id
        cmeta = dict(cres.unit.calibration_meta)
        cdata = cres.data if isinstance(cres.data, dict) else {}
        target_kind = str(cdata.get("target_kind") or cmeta.get("target_kind") or "single_recipe")
        target_id = str(cdata.get("target_id") or cmeta.get("target_id") or "")
        ep_range = list(cdata.get("episode_range") or cmeta.get("episode_range") or [0, 10])

        iso_p50, iso_p95, iso_runner_mean = _extract_step_ms_stats(cdata)

        main_payload = main_data_by_target.get((sid, target_id))
        if main_payload is None and isinstance(cdata.get("main_target_payload"), dict):
            main_payload = cdata["main_target_payload"]

        pool_p50, _pool_p95, _pool_mean = _extract_step_ms_stats(main_payload)
        slowdown_ratio = (pool_p50 / iso_p50) if (iso_p50 > 1e-9 and pool_p50 > 0.0) else None

        bit_ok, mismatch_eps = _compare_bit_identity(
            {**cdata, "target_kind": target_kind},
            main_payload,
        )
        if not cres.ok:
            bit_ok = False
            bit_mismatches.append(f"{sid}: calibration failed ({cres.message})")
        elif not bit_ok and strict_bit_identity:
            bit_mismatches.append(
                f"{sid}@{target_id}: bit mismatch on episode(s) {mismatch_eps}"
            )

        record: dict[str, Any] = {
            "method": "exclusive_1p_physical_pin",
            "pinned_cores": sorted(cres.pinned_cores),
            "target_kind": target_kind,
            "target_id": target_id,
            "episode_range": ep_range,
            "isolated_step_ms_p50": round(iso_p50, 3),
            "isolated_step_ms_p95": round(iso_p95, 3),
            "isolated_runner_mean_step_ms": round(iso_runner_mean, 3),
            "pool_step_ms_p50_same_target": round(pool_p50, 3) if pool_p50 > 0.0 else None,
            "pool_slowdown_ratio_p50": round(slowdown_ratio, 4) if slowdown_ratio is not None else None,
            "decision_bit_identical": bit_ok,
            "bit_mismatch_episodes": mismatch_eps,
        }
        calibrated_solvers[sid] = record
        meta_entry = report_meta_sink.setdefault(sid, {})
        meta_entry["scheduler_policy"] = policy_name
        meta_entry["isolated_latency_calibration"] = record

    return CalibrationSummary(
        policy_name=policy_name,
        calibrated_solvers=calibrated_solvers,
        bit_mismatches=bit_mismatches,
    )


class StrictPhysicalPolicy(ExecutionPolicy):
    """Default single-stage strict physical-core policy (12P on 16C hosts, zero SMT)."""

    name = "strict-12p"
    description = "Single physical-core pool (12P default, zero SMT, zero frequency drift)."

    def plan_pools(
        self,
        units: list[WorkUnit],
        topo: HostCpuTopology,
        *,
        max_cores: int | None = None,
        max_ram_gib: float = 14.0,
        homogeneous_ccd: int | None = None,
        enable_calibration: bool = True,
        calibration_factory: CalibrationFactory | None = None,
    ) -> list[ExecutionStage]:
        if not units:
            return []
        n_phys = len(topo.all_physical_cores)
        default_cores = max_cores if max_cores is not None else default_safe_max_cores(topo)
        slots = min(n_phys, self.option_int("cores", default_cores, min_value=1))
        return [
            ExecutionStage(
                stage_id=f"strict_{slots}p",
                units=list(units),
                pool_spec=CorePoolSpec(
                    target_slots=slots,
                    allow_smt=False,
                    homogeneous_ccd=homogeneous_ccd,
                    reserve_control_cores=(slots < n_phys),
                    prefer_high_perf_for_workers=True,
                ),
                max_ram_gib=max_ram_gib,
                latency_contaminated=False,
                notes=f"Strict {slots}P physical-core pool (zero SMT)",
            )
        ]

    def post_calibrate(
        self,
        main_results: list[WorkResult],
        calib_results: list[WorkResult],
        report_meta_sink: dict[str, dict[str, Any]],
        *,
        stage_map: dict[str, ExecutionStage] | None = None,
    ) -> CalibrationSummary:
        return _populate_post_calibration(
            self.name,
            main_results,
            calib_results,
            report_meta_sink,
            stage_map,
            strict_bit_identity=self.option_bool("strict_bit_identity", True),
        )


class DualPoolPhysicalPolicy(ExecutionPolicy):
    """Two-stage physical-core split: timing-sensitive on 12P, insensitive on full 16P."""

    name = "dual-pool-16p"
    description = "Stage 1 timing-sensitive on 12P physical; Stage 2 deterministic on 16P physical."

    def plan_pools(
        self,
        units: list[WorkUnit],
        topo: HostCpuTopology,
        *,
        max_cores: int | None = None,
        max_ram_gib: float = 14.0,
        homogeneous_ccd: int | None = None,
        enable_calibration: bool = True,
        calibration_factory: CalibrationFactory | None = None,
    ) -> list[ExecutionStage]:
        if not units:
            return []
        n_phys = len(topo.all_physical_cores)
        base_t = min(default_safe_max_cores(topo), max_cores) if max_cores is not None else default_safe_max_cores(topo)
        pool_t_cores = min(n_phys, self.option_int("pool_t_cores", base_t, min_value=1))
        pool_d_cores = min(n_phys, self.option_int("pool_d_cores", n_phys, min_value=1))
        calib_episodes = self.option_int("calib_episodes", 10, min_value=1)
        calib_recipe = self.option_str("calib_recipe", "auto")

        pool_t_units = [u for u in units if u.schedule_profile.timing_sensitive]
        pool_d_units = [u for u in units if not u.schedule_profile.timing_sensitive]

        stages: list[ExecutionStage] = []
        if pool_t_units:
            stages.append(
                ExecutionStage(
                    stage_id=f"pool_t_{pool_t_cores}p",
                    units=pool_t_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_t_cores,
                        allow_smt=False,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=(pool_t_cores < n_phys),
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    latency_contaminated=False,
                    notes=f"Pool T ({pool_t_cores}P physical, timing-sensitive)",
                )
            )
        if pool_d_units:
            stages.append(
                ExecutionStage(
                    stage_id=f"pool_d_{pool_d_cores}p",
                    units=pool_d_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_d_cores,
                        allow_smt=False,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=(pool_d_cores < n_phys),
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    latency_contaminated=False,
                    notes=f"Pool D ({pool_d_cores}P full physical, timing-insensitive)",
                )
            )
            if enable_calibration:
                cstage = _build_calibration_stage(
                    pool_d_units,
                    topo,
                    max_ram_gib=max_ram_gib,
                    calib_episodes=calib_episodes,
                    calib_recipe=calib_recipe,
                    calibration_factory=calibration_factory,
                )
                if cstage is not None:
                    stages.append(cstage)
        return stages

    def post_calibrate(
        self,
        main_results: list[WorkResult],
        calib_results: list[WorkResult],
        report_meta_sink: dict[str, dict[str, Any]],
        *,
        stage_map: dict[str, ExecutionStage] | None = None,
    ) -> CalibrationSummary:
        return _populate_post_calibration(
            self.name,
            main_results,
            calib_results,
            report_meta_sink,
            stage_map,
            strict_bit_identity=self.option_bool("strict_bit_identity", True),
        )


class DualPoolSmtPolicy(ExecutionPolicy):
    """Two-stage + calibration: Pool T on 12P physical, Pool D on 24T SMT + mandatory 1P calib."""

    name = "dual-pool-smt24"
    description = (
        "Stage 1 timing-sensitive on 12P physical; Stage 2 deterministic on 24T SMT; "
        "Stage 3 mandatory exclusive 1P physical latency calibration."
    )

    def plan_pools(
        self,
        units: list[WorkUnit],
        topo: HostCpuTopology,
        *,
        max_cores: int | None = None,
        max_ram_gib: float = 14.0,
        homogeneous_ccd: int | None = None,
        enable_calibration: bool = True,
        calibration_factory: CalibrationFactory | None = None,
    ) -> list[ExecutionStage]:
        if not units:
            return []
        n_phys = len(topo.all_physical_cores)
        base_t = min(default_safe_max_cores(topo), max_cores) if max_cores is not None else default_safe_max_cores(topo)
        pool_t_cores = min(n_phys, self.option_int("pool_t_cores", base_t, min_value=1))
        default_smt = min(topo.total_logical_cpus, max(n_phys, (n_phys * 3) // 2))
        pool_d_threads = min(
            topo.total_logical_cpus,
            self.option_int("pool_d_threads", default_smt, min_value=1),
        )
        calib_episodes = self.option_int("calib_episodes", 10, min_value=1)
        calib_recipe = self.option_str("calib_recipe", "auto")

        pool_t_units = [u for u in units if u.schedule_profile.timing_sensitive]
        pool_d_units = [u for u in units if not u.schedule_profile.timing_sensitive]

        stages: list[ExecutionStage] = []
        if pool_t_units:
            stages.append(
                ExecutionStage(
                    stage_id=f"pool_t_{pool_t_cores}p",
                    units=pool_t_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_t_cores,
                        allow_smt=False,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=(pool_t_cores < n_phys),
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    latency_contaminated=False,
                    notes=f"Pool T ({pool_t_cores}P physical, timing-sensitive, zero SMT)",
                )
            )
        if pool_d_units:
            uses_smt = pool_d_threads > n_phys
            stages.append(
                ExecutionStage(
                    stage_id=f"pool_d_smt{pool_d_threads}",
                    units=pool_d_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_d_threads,
                        allow_smt=uses_smt,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=False,
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    latency_contaminated=uses_smt,
                    notes=f"Pool D ({pool_d_threads}T = {n_phys}P + {max(0, pool_d_threads - n_phys)} SMT)",
                )
            )
            if enable_calibration:
                cstage = _build_calibration_stage(
                    pool_d_units,
                    topo,
                    max_ram_gib=max_ram_gib,
                    calib_episodes=calib_episodes,
                    calib_recipe=calib_recipe,
                    calibration_factory=calibration_factory,
                )
                if cstage is not None:
                    stages.append(cstage)
        return stages

    def post_calibrate(
        self,
        main_results: list[WorkResult],
        calib_results: list[WorkResult],
        report_meta_sink: dict[str, dict[str, Any]],
        *,
        stage_map: dict[str, ExecutionStage] | None = None,
    ) -> CalibrationSummary:
        return _populate_post_calibration(
            self.name,
            main_results,
            calib_results,
            report_meta_sink,
            stage_map,
            strict_bit_identity=self.option_bool("strict_bit_identity", True),
        )


class HeteroStaggeredPolicy(ExecutionPolicy):
    """Heterogeneous 14P Pool T (heavy_simd<=10 & <=5/CCD + non-SIMD backfill) + Pool D 16P/smt24."""

    name = "hetero-14p"
    description = (
        "Stage 1 timing-sensitive on 14P with heavy_simd<=10 (<=5/CCD) staggered with non-SIMD; "
        "Stage 2 deterministic on 16P or smt24."
    )

    def _tail_burst_allowed(self, pending_units: list[WorkUnit] | None) -> bool:
        if not self.option_bool("hetero_tail_burst", False):
            return False
        if not pending_units:
            return True
        return all(u.schedule_profile.compute_profile == "heavy_simd" for u in pending_units)

    def plan_pools(
        self,
        units: list[WorkUnit],
        topo: HostCpuTopology,
        *,
        max_cores: int | None = None,
        max_ram_gib: float = 14.0,
        homogeneous_ccd: int | None = None,
        enable_calibration: bool = True,
        calibration_factory: CalibrationFactory | None = None,
    ) -> list[ExecutionStage]:
        if not units:
            return []
        n_phys = len(topo.all_physical_cores)
        default_14p = min(n_phys, 14 if n_phys >= 16 else max(1, n_phys - 1))
        pool_t_cores = min(n_phys, self.option_int("pool_t_cores", default_14p, min_value=1))
        max_heavy_simd = self.option_int("max_heavy_simd_cores", min(10, pool_t_cores), min_value=1)
        default_per_ccd = max(1, (max_heavy_simd + max(1, len(topo.ccds)) - 1) // max(1, len(topo.ccds)))
        max_heavy_simd_per_ccd = self.option_int("max_heavy_simd_per_ccd", min(5, default_per_ccd), min_value=1)

        pool_d_mode = self.option_str("pool_d_mode", "16p").lower()
        if pool_d_mode not in ("16p", "smt24"):
            raise ValueError(f"hetero-14p option 'pool_d_mode' must be '16p' or 'smt24', got '{pool_d_mode}'")
        calib_episodes = self.option_int("calib_episodes", 10, min_value=1)
        calib_recipe = self.option_str("calib_recipe", "auto")

        pool_t_units = [u for u in units if u.schedule_profile.timing_sensitive]
        pool_d_units = [u for u in units if not u.schedule_profile.timing_sensitive]

        stages: list[ExecutionStage] = []
        if pool_t_units:
            stages.append(
                ExecutionStage(
                    stage_id=f"pool_t_{pool_t_cores}p_hetero",
                    units=pool_t_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_t_cores,
                        allow_smt=False,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=(pool_t_cores < n_phys),
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    concurrency_caps={"heavy_simd": max_heavy_simd},
                    per_ccd_caps={"heavy_simd": max_heavy_simd_per_ccd},
                    latency_contaminated=False,
                    notes=(
                        f"Pool T ({pool_t_cores}P hetero: heavy_simd<={max_heavy_simd}, "
                        f"per_ccd<={max_heavy_simd_per_ccd})"
                    ),
                )
            )
        if pool_d_units:
            if pool_d_mode == "smt24":
                default_smt = min(topo.total_logical_cpus, max(n_phys, (n_phys * 3) // 2))
                pool_d_slots = min(
                    topo.total_logical_cpus,
                    self.option_int("pool_d_threads", default_smt, min_value=1),
                )
                uses_smt = pool_d_slots > n_phys
                stage_id = f"pool_d_smt{pool_d_slots}"
            else:
                pool_d_slots = min(n_phys, self.option_int("pool_d_cores", n_phys, min_value=1))
                uses_smt = False
                stage_id = f"pool_d_{pool_d_slots}p"

            stages.append(
                ExecutionStage(
                    stage_id=stage_id,
                    units=pool_d_units,
                    pool_spec=CorePoolSpec(
                        target_slots=pool_d_slots,
                        allow_smt=uses_smt,
                        homogeneous_ccd=homogeneous_ccd,
                        reserve_control_cores=(not uses_smt and pool_d_slots < n_phys),
                        prefer_high_perf_for_workers=True,
                    ),
                    max_ram_gib=max_ram_gib,
                    latency_contaminated=uses_smt,
                    notes=f"Pool D ({stage_id}, timing-insensitive)",
                )
            )
            if enable_calibration and (uses_smt or self.option_bool("calibrate_16p", False)):
                cstage = _build_calibration_stage(
                    pool_d_units,
                    topo,
                    max_ram_gib=max_ram_gib,
                    calib_episodes=calib_episodes,
                    calib_recipe=calib_recipe,
                    calibration_factory=calibration_factory,
                )
                if cstage is not None:
                    stages.append(cstage)
        return stages

    def sort_key(self, unit: WorkUnit, stage: ExecutionStage) -> tuple[Any, ...]:
        """Dispatch 4T wide tasks first (zero CCD fragmentation), then saturate capped heavy_simd, then 2T/1T backfill."""
        is_capped = unit.schedule_profile.compute_profile in stage.concurrency_caps
        tier = 0 if unit.req_cores >= 4 else (1 if is_capped else 2)
        return (
            0 if unit.exclusive_rss else 1,
            -unit.priority_boost,
            tier,
            -max(1, unit.req_cores),
            -unit.est_wall_s,
            -unit.est_ram_gib,
            unit.unit_id,
        )

    def can_dispatch(
        self,
        unit: WorkUnit,
        active_units: list[WorkUnit],
        core_pool: CorePoolAllocator,
        stage: ExecutionStage,
        used_ram_gib: float,
        *,
        pending_units: list[WorkUnit] | None = None,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> bool:
        if stage.exclusive_stage and active_units:
            return False
        if any(a.exclusive_rss for a in active_units):
            return False
        if unit.exclusive_rss and active_units:
            return False
        if active_units and (used_ram_gib + unit.est_ram_gib > stage.max_ram_gib + 1e-6):
            return False

        profile = unit.schedule_profile.compute_profile
        # Keep at most one 4T non-SIMD block active while capped heavy_simd work is pending,
        # so heavy_simd stays near full cap (9-10 cores) instead of dropping to 6 cores.
        if (
            unit.req_cores >= 4
            and profile not in stage.concurrency_caps
            and stage.concurrency_caps
            and pending_units
            and any(u.schedule_profile.compute_profile in stage.concurrency_caps for u in pending_units)
        ):
            active_wide_uncapped = sum(
                1
                for a in active_units
                if a.req_cores >= 4 and a.schedule_profile.compute_profile not in stage.concurrency_caps
            )
            if active_wide_uncapped >= 1:
                return False

        if profile == "heavy_simd" and self._tail_burst_allowed(pending_units):
            return True

        cap = stage.concurrency_caps.get(profile)
        if cap is not None:
            active_same = sum(
                max(1, a.req_cores)
                for a in active_units
                if a.schedule_profile.compute_profile == profile
            )
            if active_same + max(1, unit.req_cores) > cap:
                return False

        per_ccd_cap = stage.per_ccd_caps.get(profile)
        if per_ccd_cap is not None and active_core_map is not None:
            req = max(1, unit.req_cores)
            has_eligible_ccd = False
            for ccd_idx, ccd_pool in enumerate(core_pool.ccd_pools):
                if not ccd_pool:
                    continue
                used_on_ccd = core_pool.active_ccd_cores_by_profile(
                    active_units, active_core_map, ccd_idx
                ).get(profile, 0)
                if used_on_ccd + req <= per_ccd_cap:
                    has_eligible_ccd = True
                    break
            if not has_eligible_ccd:
                return False

        return True

    def _pick_preferred_ccd(
        self,
        unit: WorkUnit,
        active_units: list[WorkUnit],
        core_pool: CorePoolAllocator,
        stage: ExecutionStage,
        *,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> int | None:
        n_ccds = len(core_pool.ccd_pools)
        if n_ccds <= 1:
            return 0 if n_ccds == 1 else None
        profile = unit.schedule_profile.compute_profile

        if profile == "heavy_simd" and active_core_map is not None:
            # Spread wide-vector thermal/power load evenly across CCDs
            ccd_loads = [
                (
                    core_pool.active_ccd_cores_by_profile(active_units, active_core_map, idx).get(
                        "heavy_simd", 0
                    ),
                    -len(core_pool.ccd_pools[idx]),
                    idx,
                )
                for idx in range(n_ccds)
                if core_pool.ccd_pools[idx]
            ]
            if ccd_loads:
                ccd_loads.sort()
                return ccd_loads[0][2]

        if profile == "heap_managed" and unit.req_cores >= 2:
            # Prefer largest even-aligned CCD (or CCD1 on symmetric) to minimize cross-CCD traffic
            candidates = sorted(
                (i for i in range(n_ccds) if len(core_pool.ccd_pools[i]) >= unit.req_cores),
                key=lambda i: (-(len(core_pool.ccd_pools[i]) // unit.req_cores), -i),
            )
            if candidates:
                return candidates[0]

        return None

    def allocate_cores(
        self,
        unit: WorkUnit,
        core_pool: CorePoolAllocator,
        active_units: list[WorkUnit],
        stage: ExecutionStage,
        *,
        pending_units: list[WorkUnit] | None = None,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> list[int] | None:
        profile = unit.schedule_profile.compute_profile
        burst = profile == "heavy_simd" and self._tail_burst_allowed(pending_units)
        prefer_ccd = self._pick_preferred_ccd(
            unit, active_units, core_pool, stage, active_core_map=active_core_map
        )
        forbidden = (
            None
            if burst
            else self._forbidden_ccds(
                unit, active_units, core_pool, stage, active_core_map=active_core_map
            )
        )
        return core_pool.try_allocate(
            unit.req_cores, prefer_ccd=prefer_ccd, forbidden_ccds=forbidden
        )

    def post_calibrate(
        self,
        main_results: list[WorkResult],
        calib_results: list[WorkResult],
        report_meta_sink: dict[str, dict[str, Any]],
        *,
        stage_map: dict[str, ExecutionStage] | None = None,
    ) -> CalibrationSummary:
        return _populate_post_calibration(
            self.name,
            main_results,
            calib_results,
            report_meta_sink,
            stage_map,
            strict_bit_identity=self.option_bool("strict_bit_identity", True),
        )
