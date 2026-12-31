#!/usr/bin/env python3
"""L0 unit tests and L1 full-4-suite discrete-event simulation for scripts/schedulers/."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from bench_scheduler import (  # noqa: E402
    CorePoolAllocator,
    CorePoolSpec,
    ExecutionStage,
    HostCpuTopology,
    ScheduleProfile,
    WorkResult,
    WorkUnit,
    add_scheduler_args,
    get_policy,
    parse_scheduler_opts,
    should_use_persistent_worker,
    simulate_policy,
)
from run_cosmic_mission_suite import (  # noqa: E402
    PROFILE_SET_CORE4,
    PROFILE_SET_DOPT_12,
    PROFILE_SET_FULL16,
    PROFILE_SET_RES4_8,
    PROFILE_SETS,
)

FORBIDDEN_SOLVER_TOKENS = (
    "craftzero",
    "icexiv",
    "raphael",
    "craftimizer",
    "sirencraft",
    "artisan",
    "bestcraft",
    "ruri",
    "crafty",
    "fco",
    "teamcraft",
    "advancedtouch",
    "ffxiv-python-craft",
)


def make_9950x3d2_topo(*, with_prefcore: bool = True) -> HostCpuTopology:
    ccds = [list(range(0, 8)), list(range(8, 16))]
    siblings = {c: [c, c + 16] for c in range(16)}
    prefcore = (
        {
            0: 216, 1: 236, 2: 231, 3: 221, 4: 236, 5: 226, 6: 211, 7: 206,
            8: 196, 9: 186, 10: 191, 11: 176, 12: 201, 13: 181, 14: 171, 15: 166,
        }
        if with_prefcore
        else {}
    )
    return HostCpuTopology(
        ccds=ccds,
        all_physical_cores=list(range(16)),
        total_logical_cpus=32,
        siblings_by_phys=siblings,
        prefcore_ranking=prefcore,
    )


class TestZeroHardcodingStaticScan(unittest.TestCase):
    def test_no_solver_id_hardcoding_in_schedulers_and_unified_runner(self) -> None:
        targets = sorted((SCRIPTS_DIR / "schedulers").glob("*.py"))
        for extra in ("run_unified_suite.py", "run_perf_microbench.py"):
            cand = SCRIPTS_DIR / extra
            if cand.is_file():
                targets.append(cand)
        self.assertGreaterEqual(len(targets), 7)

        pattern = re.compile(
            r"\b(" + "|".join(re.escape(tok) for tok in FORBIDDEN_SOLVER_TOKENS) + r")\b",
            re.IGNORECASE,
        )
        hits: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                for m in pattern.finditer(line):
                    hits.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {m.group(0)}")
        self.assertEqual(hits, [], f"Forbidden solver ID literal(s) found: {hits}")


class TestScheduleProfileAndRegistry(unittest.TestCase):
    def test_from_hello_defaults_and_full(self) -> None:
        p_none = ScheduleProfile.from_hello(None)
        self.assertEqual(p_none.mode, "step")
        self.assertTrue(p_none.timing_sensitive)
        self.assertEqual(p_none.compute_profile, "standard")
        self.assertEqual(p_none.memory_profile, "low")
        self.assertFalse(p_none.prefers_isolated_process)

        p_legacy = ScheduleProfile.from_hello({"mode": "macro", "capabilities": {"macro_reads_good_bonus": False}})
        self.assertEqual(p_legacy.mode, "macro")
        self.assertTrue(p_legacy.timing_sensitive)
        self.assertEqual(p_legacy.compute_profile, "standard")
        self.assertEqual(p_legacy.memory_profile, "low")
        self.assertFalse(p_legacy.prefers_isolated_process)

        p_full = ScheduleProfile.from_hello(
            {
                "mode": "step",
                "capabilities": {
                    "timing_sensitive": False,
                    "compute_profile": "heavy_simd",
                    "memory_profile": "high",
                    "prefers_isolated_process": True,
                },
            }
        )
        self.assertFalse(p_full.timing_sensitive)
        self.assertEqual(p_full.compute_profile, "heavy_simd")
        self.assertEqual(p_full.memory_profile, "high")
        self.assertTrue(p_full.prefers_isolated_process)
        self.assertEqual(p_full.ram_floor_gib, 1.0)
        self.assertFalse(p_full.allows_persistent_worker)

        # Invalid enum gracefully falls back to conservative default
        p_bad = ScheduleProfile.from_hello(
            {"mode": "step", "capabilities": {"compute_profile": "bogus", "memory_profile": "huge"}}
        )
        self.assertEqual(p_bad.compute_profile, "standard")
        self.assertEqual(p_bad.memory_profile, "low")

    def test_registry_and_cli_args(self) -> None:
        ap = argparse.ArgumentParser()
        add_scheduler_args(ap)
        ns = ap.parse_args(
            ["--scheduler", "hetero-14p", "--scheduler-opt", "max_heavy_simd_cores=8", "--no-latency-calibration"]
        )
        self.assertEqual(ns.scheduler, "hetero-14p")
        self.assertEqual(parse_scheduler_opts(ns.scheduler_opt), {"max_heavy_simd_cores": "8"})
        self.assertTrue(ns.no_latency_calibration)
        pol = get_policy(ns.scheduler, ns.scheduler_opt)
        self.assertEqual(pol.option_int("max_heavy_simd_cores", 10), 8)

        with self.assertRaises(ValueError):
            parse_scheduler_opts(["malformed_opt"])
        with self.assertRaises(ValueError):
            get_policy("nonexistent-policy")

    def test_profile_sets_res4_8_and_dopt_12(self) -> None:
        self.assertEqual(len(PROFILE_SET_RES4_8), 8)
        self.assertEqual(len(set(PROFILE_SET_RES4_8)), 8)
        self.assertTrue(set(PROFILE_SET_RES4_8).issubset(set(PROFILE_SET_FULL16)))
        # Verify exact Resolution IV defining relation I = +MFST
        for p in PROFILE_SET_RES4_8:
            m = 1 if p.startswith("pen_") else -1
            f = 1 if "_fp_" in p else -1
            s = 1 if "_sp_" in p else -1
            t = 1 if p.endswith("_175") else -1
            self.assertEqual(m * f * s * t, 1, f"{p} violates I=+MFST")
        # Verify dopt_12 is 12 unique profiles and strict superset of CORE4
        self.assertEqual(len(PROFILE_SET_DOPT_12), 12)
        self.assertEqual(len(set(PROFILE_SET_DOPT_12)), 12)
        self.assertTrue(set(PROFILE_SET_CORE4).issubset(set(PROFILE_SET_DOPT_12)))
        self.assertIn("res4_8", PROFILE_SETS)
        self.assertIn("dopt_12", PROFILE_SETS)

    def test_persistent_worker_eligibility_uses_schedule_profile(self) -> None:
        p_ok = ScheduleProfile(memory_profile="low", prefers_isolated_process=False)
        p_iso = ScheduleProfile(memory_profile="low", prefers_isolated_process=True)
        p_hi = ScheduleProfile(memory_profile="high", prefers_isolated_process=False)
        self.assertTrue(should_use_persistent_worker(unit_count=4, schedule_profile=p_ok))
        self.assertFalse(should_use_persistent_worker(unit_count=1, schedule_profile=p_ok))
        self.assertFalse(should_use_persistent_worker(unit_count=4, schedule_profile=p_iso))
        self.assertFalse(should_use_persistent_worker(unit_count=4, schedule_profile=p_hi))


class TestTopologyAndCorePool(unittest.TestCase):
    def test_prefcore_and_fallback_physical_modes(self) -> None:
        topo = make_9950x3d2_topo(with_prefcore=True)
        p12 = CorePoolAllocator(max_cores=12, topo=topo)
        self.assertEqual(p12.capacity, 12)
        self.assertFalse(p12.allow_smt)
        self.assertEqual(p12.smt_cores, [])
        # Golden cores cpu1(236) and cpu4(236) must be in worker pool, not control
        self.assertIn(1, p12.managed_cores)
        self.assertIn(4, p12.managed_cores)
        self.assertEqual(len(p12.ccd_pools[0]), 6)
        self.assertEqual(len(p12.ccd_pools[1]), 6)
        self.assertEqual(p12.highest_prefcore_core(0), 1)

        p14 = CorePoolAllocator(max_cores=14, topo=topo)
        self.assertEqual(p14.capacity, 14)
        self.assertEqual(sorted(len(c) for c in p14.ccd_pools), [6, 8])

        p16 = CorePoolAllocator(max_cores=16, topo=topo)
        self.assertEqual(p16.capacity, 16)
        self.assertEqual(p16.control_cores, [])

        # Fallback without prefcore
        topo_no_pc = make_9950x3d2_topo(with_prefcore=False)
        p12_fb = CorePoolAllocator(max_cores=12, topo=topo_no_pc)
        self.assertEqual(p12_fb.ccd_pools, [[2, 3, 4, 5, 6, 7], [8, 9, 10, 11, 12, 13]])

        # Fallback without /sys
        topo_missing = HostCpuTopology.detect(sys_cpu_root=Path("/nonexistent/sys/cpu"))
        self.assertGreaterEqual(len(topo_missing.all_physical_cores), 1)

    def test_smt24_topology_tiered_allocation_and_zero_sibling_pairs(self) -> None:
        topo = make_9950x3d2_topo(with_prefcore=True)
        pool = CorePoolAllocator.from_spec(
            CorePoolSpec(target_slots=24, allow_smt=True, reserve_control_cores=False),
            topo=topo,
        )
        self.assertEqual(pool.capacity, 24)
        self.assertEqual(pool.primary_capacity, 16)
        self.assertEqual(len(pool.smt_cores), 8)
        # Top-4 prefcore per CCD: CCD0={1,4,2,5}->[17,18,20,21]; CCD1={12,8,10,9}->[24,25,26,28]
        self.assertEqual(pool.smt_ccd_pools[0], [17, 18, 20, 21])
        self.assertEqual(pool.smt_ccd_pools[1], [24, 25, 26, 28])

        # First 16 1T allocations MUST all come from primary physical cores
        allocs_1t: list[list[int]] = []
        for _ in range(16):
            c = pool.try_allocate(1)
            self.assertIsNotNone(c)
            assert c is not None
            self.assertFalse(pool.is_smt_sibling(c[0]))
            allocs_1t.append(c)
        # Next 8 1T allocations come from SMT siblings
        for _ in range(8):
            c = pool.try_allocate(1)
            self.assertIsNotNone(c)
            assert c is not None
            self.assertTrue(pool.is_smt_sibling(c[0]))
            allocs_1t.append(c)
        self.assertIsNone(pool.try_allocate(1))
        for c in allocs_1t:
            pool.release(c)

        # Multi-thread allocations (req=2 and req=4) under partial primary saturation MUST NEVER
        # receive two SMT siblings of the same physical core!
        for req in (2, 4):
            held: list[list[int]] = []
            # Occupy 6 primary cores on CCD0 & 6 on CCD1 first to force mixed primary+SMT allocations
            for _ in range(12):
                c = pool.try_allocate(1)
                assert c is not None
                held.append(c)
            while True:
                blk = pool.try_allocate(req)
                if blk is None:
                    break
                phys_ids = [pool.phys_of_core(x) for x in blk]
                self.assertEqual(
                    len(set(phys_ids)),
                    len(blk),
                    f"Same-physical-core sibling pair leaked into {req}T allocation: {blk}",
                )
                held.append(blk)
            for h in held:
                pool.release(h)


class TestCalibrationBitIdentity(unittest.TestCase):
    def test_smt24_post_calibrate_match_and_mismatch_detection(self) -> None:
        policy = get_policy("dual-pool-smt24")
        prof = ScheduleProfile(mode="step", timing_sensitive=False, compute_profile="memory_heavy")
        u_main = WorkUnit(
            unit_id="u_main",
            group_key="g1",
            solver_id="solver_a",
            profile="era_bis",
            case_keys=["rec1"],
            req_cores=1,
            est_ram_gib=0.3,
            est_wall_s=10.0,
            schedule_profile=prof,
        )
        u_calib = WorkUnit(
            unit_id="u_calib",
            group_key="g1",
            solver_id="solver_a",
            profile="era_bis",
            case_keys=["rec1"],
            req_cores=1,
            est_ram_gib=0.3,
            est_wall_s=2.0,
            exclusive_rss=True,
            schedule_profile=prof,
            is_calibration=True,
            calibration_meta={"target_kind": "single_recipe", "target_id": "rec1", "episode_range": [0, 5]},
        )
        stage_map = {
            "pool_d_smt24": ExecutionStage(
                stage_id="pool_d_smt24",
                units=[u_main],
                pool_spec=CorePoolSpec(target_slots=24, allow_smt=True),
                max_ram_gib=14.0,
                latency_contaminated=True,
            )
        }
        main_res = WorkResult(
            unit=u_main,
            ok=True,
            elapsed_s=10.0,
            pinned_cores=[17],
            message="ok",
            stage_id="pool_d_smt24",
            data={
                "target_id": "rec1",
                "step_ms_p50": 55.0,
                "episode_target_success": [1, 1, 0, 1, 1, 0, 1],
            },
        )
        # Case 1: 0-bit identical
        calib_ok = WorkResult(
            unit=u_calib,
            ok=True,
            elapsed_s=2.0,
            pinned_cores=[1],
            message="ok",
            stage_id="calib_1p",
            data={
                "target_kind": "single_recipe",
                "target_id": "rec1",
                "episode_range": [0, 5],
                "isolated_step_ms_p50": 40.0,
                "isolated_step_ms_p95": 60.0,
                "isolated_runner_mean_step_ms": 41.2,
                "episode_target_success": [1, 1, 0, 1, 1],
            },
        )
        sink_ok: dict[str, dict] = {}
        summary_ok = policy.post_calibrate([main_res], [calib_ok], sink_ok, stage_map=stage_map)
        self.assertTrue(summary_ok.ok)
        self.assertTrue(sink_ok["solver_a"]["latency_contaminated_by_smt"])
        cal_rec = sink_ok["solver_a"]["isolated_latency_calibration"]
        self.assertTrue(cal_rec["decision_bit_identical"])
        self.assertEqual(cal_rec["bit_mismatch_episodes"], [])
        self.assertAlmostEqual(cal_rec["pool_slowdown_ratio_p50"], 55.0 / 40.0, places=3)

        # Case 2: 1 episode diverges -> MUST flag bit mismatch!
        calib_bad = WorkResult(
            unit=u_calib,
            ok=True,
            elapsed_s=2.0,
            pinned_cores=[1],
            message="ok",
            stage_id="calib_1p",
            data={
                "target_kind": "single_recipe",
                "target_id": "rec1",
                "episode_range": [0, 5],
                "isolated_step_ms_p50": 40.0,
                "isolated_step_ms_p95": 60.0,
                "isolated_runner_mean_step_ms": 41.2,
                "episode_target_success": [1, 0, 0, 1, 1],  # ep 1 differs!
            },
        )
        sink_bad: dict[str, dict] = {}
        summary_bad = policy.post_calibrate([main_res], [calib_bad], sink_bad, stage_map=stage_map)
        self.assertFalse(summary_bad.ok)
        self.assertFalse(sink_bad["solver_a"]["isolated_latency_calibration"]["decision_bit_identical"])
        self.assertEqual(sink_bad["solver_a"]["isolated_latency_calibration"]["bit_mismatch_episodes"], [1])


class TestL1FullFourSuiteDiscreteSimulation(unittest.TestCase):
    """L1 full 4-suite discrete-event simulation (~4,230.92 core-min on 9950X3D2)."""

    @staticmethod
    def _build_synthetic_four_suite_workload() -> list[WorkUnit]:
        """Construct a realistic 4-suite workload matching measured 4,230.92 core-min mix.

        Mix breakdown (core-minutes, total = 4,230.92):
          - Pool T heavy_simd (1T, ~2,060 core-min across main/community/sweep/pass2)
          - Pool T heap_managed (2T/4T, ~760 core-min)
          - Pool T memory_heavy (4T, ~330 core-min, including 1 exclusive_rss unit)
          - Pool T standard (1T, ~160 core-min)
          - Pool D memory_heavy (1T, ~690 core-min, step mode)
          - Pool D heap_managed (1T/4T, ~180 core-min, step & macro)
          - Pool D standard/heavy_simd (1T, ~50.92 core-min, step & macro)
        """
        units: list[WorkUnit] = []
        uid = 0

        def add_batch(
            solver_id: str,
            count: int,
            total_core_min: float,
            req_cores: int,
            ram_gib: float,
            prof: ScheduleProfile,
            *,
            exclusive_first: bool = False,
        ) -> None:
            nonlocal uid
            per_unit_wall_s = (total_core_min * 60.0) / (count * req_cores)
            for i in range(count):
                uid += 1
                units.append(
                    WorkUnit(
                        unit_id=f"sim_{uid:04d}_{solver_id}_{i}",
                        group_key=f"grp_{solver_id}",
                        solver_id=solver_id,
                        profile="p0",
                        case_keys=[f"c{i}"],
                        req_cores=req_cores,
                        est_ram_gib=ram_gib,
                        est_wall_s=per_unit_wall_s,
                        exclusive_rss=(exclusive_first and i == 0),
                        schedule_profile=prof,
                    )
                )

        # Pool T (timing_sensitive=True): 3,310.00 core-min total
        add_batch(
            "s_t_simd_a", 160, 1180.0, 1, 0.25,
            ScheduleProfile("step", True, "heavy_simd", "low", False),
        )
        add_batch(
            "s_t_simd_b", 120, 880.0, 1, 0.25,
            ScheduleProfile("step", True, "heavy_simd", "low", False),
        )
        add_batch(
            "s_t_heap_2t", 80, 560.0, 2, 0.40,
            ScheduleProfile("step", True, "heap_managed", "low", False),
        )
        add_batch(
            "s_t_heap_4t", 16, 120.0, 4, 0.50,
            ScheduleProfile("macro", True, "heap_managed", "low", True),
        )
        add_batch(
            "s_t_heap_1t", 20, 80.0, 1, 0.35,
            ScheduleProfile("step", True, "heap_managed", "low", False),
        )
        add_batch(
            "s_t_mem_opt", 12, 165.0, 4, 4.0,
            ScheduleProfile("macro", True, "memory_heavy", "high", True),
            exclusive_first=True,
        )
        add_batch(
            "s_t_mem_bl", 12, 125.0, 4, 3.5,
            ScheduleProfile("macro", True, "memory_heavy", "high", True),
        )
        add_batch(
            "s_t_mem_dp", 6, 40.0, 1, 1.2,
            ScheduleProfile("macro", True, "memory_heavy", "high", True),
        )
        add_batch(
            "s_t_std", 40, 160.0, 1, 0.20,
            ScheduleProfile("step", True, "standard", "low", False),
        )

        # Pool D (timing_sensitive=False): 920.92 core-min total
        add_batch(
            "s_d_mem_512", 140, 620.0, 1, 0.30,
            ScheduleProfile("step", False, "memory_heavy", "low", False),
        )
        add_batch(
            "s_d_mem_0", 40, 70.0, 1, 0.20,
            ScheduleProfile("step", False, "memory_heavy", "low", False),
        )
        add_batch(
            "s_d_heap_1t", 30, 85.0, 1, 0.25,
            ScheduleProfile("step", False, "heap_managed", "low", False),
        )
        add_batch(
            "s_d_heap_4t_a", 16, 55.0, 4, 0.25,
            ScheduleProfile("step", False, "heap_managed", "low", False),
        )
        add_batch(
            "s_d_heap_4t_b", 12, 40.0, 4, 0.25,
            ScheduleProfile("step", False, "heap_managed", "low", False),
        )
        add_batch(
            "s_d_simd_fast", 16, 25.0, 1, 0.20,
            ScheduleProfile("step", False, "heavy_simd", "low", False),
        )
        add_batch(
            "s_d_std_fast", 16, 25.92, 1, 0.20,
            ScheduleProfile("step", False, "standard", "low", False),
        )

        total_cm = sum(u.est_wall_s * u.req_cores for u in units) / 60.0
        assert abs(total_cm - 4230.92) < 1e-3, f"expected 4230.92 core-min, got {total_cm}"
        return units

    def test_l1_all_four_policies_on_9950x3d2(self) -> None:
        topo = make_9950x3d2_topo(with_prefcore=True)
        units = self._build_synthetic_four_suite_workload()

        # 1) strict-12p
        r_strict = simulate_policy(policy=get_policy("strict-12p"), units=units, topo=topo, max_cores=12)
        self.assertEqual(r_strict.invariant_violations, [])
        self.assertLess(r_strict.total_allocation_rejections, 50)
        self.assertLessEqual(r_strict.total_wall_s / 60.0, 356.0)
        self.assertEqual(r_strict.stage_reports[0]["exclusive_start_times"], [0.0])
        self.assertLessEqual(r_strict.stage_reports[0]["max_active_slots"], 12)

        # 2) dual-pool-16p
        r_dp16 = simulate_policy(policy=get_policy("dual-pool-16p"), units=units, topo=topo, max_cores=12)
        self.assertEqual(r_dp16.invariant_violations, [])
        self.assertLess(r_dp16.total_allocation_rejections, 50)
        self.assertLessEqual(r_dp16.total_wall_s / 60.0, 342.0)
        self.assertEqual(r_dp16.stage_reports[0]["max_active_slots"], 12)
        self.assertEqual(r_dp16.stage_reports[1]["max_active_slots"], 16)

        # 3) dual-pool-smt24
        r_smt24 = simulate_policy(policy=get_policy("dual-pool-smt24"), units=units, topo=topo, max_cores=12)
        self.assertEqual(r_smt24.invariant_violations, [])
        self.assertLess(r_smt24.total_allocation_rejections, 50)
        self.assertLessEqual(r_smt24.total_wall_s / 60.0, 335.0)
        # Must emit 3 stages: pool_t_12p, pool_d_smt24, calib_1p (covering all 7 Pool D step solvers!)
        self.assertEqual([s["stage_id"] for s in r_smt24.stage_reports], ["pool_t_12p", "pool_d_smt24", "calib_1p"])
        self.assertFalse(r_smt24.stage_reports[0]["allow_smt"])
        self.assertTrue(r_smt24.stage_reports[1]["allow_smt"])
        self.assertLessEqual(r_smt24.stage_reports[1]["max_active_slots"], 24)
        self.assertEqual(r_smt24.stage_reports[2]["units"], 7)

        # 4) hetero-14p (pool_d=16p)
        r_het16 = simulate_policy(
            policy=get_policy("hetero-14p", {"pool_d_mode": "16p"}),
            units=units,
            topo=topo,
            max_cores=14,
        )
        self.assertEqual(r_het16.invariant_violations, [])
        self.assertLess(r_het16.total_allocation_rejections, 50)
        self.assertLessEqual(r_het16.total_wall_s / 60.0, 305.0)
        st0 = r_het16.stage_reports[0]
        self.assertLessEqual(st0["max_active_heavy_simd"], 10)
        self.assertLessEqual(st0["max_active_heavy_simd_per_ccd"], 5)
        self.assertLessEqual(st0["max_active_slots"], 14)

        # 5) hetero-14p (pool_d=smt24)
        r_het24 = simulate_policy(
            policy=get_policy("hetero-14p", {"pool_d_mode": "smt24"}),
            units=units,
            topo=topo,
            max_cores=14,
        )
        self.assertEqual(r_het24.invariant_violations, [])
        self.assertLess(r_het24.total_wall_s, r_het16.total_wall_s)

        summary = {
            r.policy_name if r is not r_het24 else "hetero-14p(smt24)": {
                "wall_min": round(r.total_wall_s / 60.0, 2),
                "rejections": r.total_allocation_rejections,
                "stages": [(s["stage_id"], round(s["wall_s"] / 60.0, 2), s["max_active_slots"]) for s in r.stage_reports],
            }
            for r in (r_strict, r_dp16, r_smt24, r_het16, r_het24)
        }
        print("\n[L1 Simulation Summary]", json.dumps(summary, indent=2))


class TestUnifiedDagAndResume(unittest.TestCase):
    def test_dag_acyclicity_dot_and_journal_resume(self) -> None:
        import tempfile
        import run_unified_suite as rus

        self.assertEqual(rus.parse_suites_arg("all"), list(rus.ALL_SUITES))
        self.assertEqual(rus.parse_suites_arg("main,cosmic,pass2"), ["main", "cosmic_sweep", "pass2_native"])

        g = rus.UnifiedDagGraph()
        g.add_node(rus.DagNode(node_id="main:s1", suite="main", kind="solve_single"))
        g.add_node(rus.DagNode(node_id="main:asm", suite="main", kind="assemble_report", deps={"main:s1"}, is_control_plane=True))
        g.add_node(rus.DagNode(node_id="comm:rpl", suite="community", kind="macro_replay", deps={"main:asm"}))
        g.add_node(rus.DagNode(node_id="w200:sl", suite="waterway200", kind="slice_export", deps={"main:asm"}, is_control_plane=True))
        g.finalize_edges()

        self.assertTrue(g.is_ready("main:s1"))
        self.assertFalse(g.is_ready("main:asm"))
        g.nodes["main:s1"].status = "done"
        self.assertTrue(g.is_ready("main:asm"))
        g.nodes["main:asm"].status = "done"
        self.assertTrue(g.is_ready("comm:rpl"))
        self.assertTrue(g.is_ready("w200:sl"))

        # Cycle detection
        cyc = rus.UnifiedDagGraph()
        cyc.add_node(rus.DagNode(node_id="a", suite="main", kind="solve_single", deps={"b"}))
        cyc.add_node(rus.DagNode(node_id="b", suite="main", kind="solve_single", deps={"a"}))
        with self.assertRaises(RuntimeError):
            cyc.finalize_edges()

        with tempfile.TemporaryDirectory(prefix="csb_test_dag_") as td:
            dot_path = Path(td) / "dag.dot"
            g.export_dot(dot_path)
            dot_txt = dot_path.read_text(encoding="utf-8")
            self.assertIn("digraph craft_solver_bench_unified", dot_txt)
            self.assertIn("->", dot_txt)

            state_file = Path(td) / "state.jsonl"
            j1 = rus.UnifiedRunJournal(state_file, enabled=True)
            j1.record("main:s1", "done")
            j1.record("main:asm", "done")
            j2 = rus.UnifiedRunJournal(state_file, enabled=True)
            loaded = j2.load()
            self.assertEqual(loaded, 2)
            self.assertIn("main:s1", j2.completed_nodes)
            self.assertIn("main:asm", j2.completed_nodes)


class TestMacosArm64AndPython39Compat(unittest.TestCase):
    def test_no_runtime_pep604_union_in_schedulers_and_microbench(self) -> None:
        import ast

        targets = sorted((SCRIPTS_DIR / "schedulers").glob("*.py"))
        mb = SCRIPTS_DIR / "run_perf_microbench.py"
        if mb.is_file():
            targets.append(mb)

        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            has_future = any(
                isinstance(n, ast.ImportFrom)
                and n.module == "__future__"
                and any(a.name == "annotations" for a in n.names)
                for n in tree.body[:10]
            )
            self.assertTrue(has_future, f"{path.name} must import annotations from __future__")
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for sub in ast.walk(node.value):
                        if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                            seg = ast.get_source_segment(src, node) or ""
                            if any(tok in seg for tok in ("None", "Callable", "WorkUnit", "PersistentWorkerPool")):
                                self.fail(f"Runtime PEP 604 '|' found in {path.name}:{node.lineno}: {seg}")

    def test_darwin_sysctl_pcore_detection_and_fallback(self) -> None:
        import subprocess as _sp
        from unittest import mock

        # Primary: hw.perflevel0.physicalcpu returns P-core count (e.g. 12 on M4 Max)
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch("os.cpu_count", return_value=16),
            mock.patch("schedulers.core_pool.subprocess.check_output", return_value="12\n") as m_co,
        ):
            topo = HostCpuTopology.detect(sys_cpu_root=Path("/nonexistent/sys/cpu"))
            self.assertEqual(len(topo.all_physical_cores), 12)
            self.assertEqual(topo.all_physical_cores, list(range(12)))
            self.assertEqual(topo.total_logical_cpus, 16)
            m_co.assert_called_once()
            self.assertIn("hw.perflevel0.physicalcpu", m_co.call_args[0][0])

        # Fallback: hw.perflevel0.physicalcpu fails -> falls back to hw.physicalcpu
        def fake_sysctl(cmd: list[str], **_kwargs):
            if "hw.perflevel0.physicalcpu" in cmd:
                raise _sp.CalledProcessError(1, cmd)
            if "hw.physicalcpu" in cmd:
                return "10\n"
            raise AssertionError(f"unexpected sysctl: {cmd}")

        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch("os.cpu_count", return_value=10),
            mock.patch("schedulers.core_pool.subprocess.check_output", side_effect=fake_sysctl),
        ):
            topo_fb = HostCpuTopology.detect(sys_cpu_root=Path("/nonexistent/sys/cpu"))
            self.assertEqual(len(topo_fb.all_physical_cores), 10)

    def test_non_linux_auto_no_pin(self) -> None:
        import io
        from contextlib import redirect_stderr
        from bench_scheduler import resolve_effective_no_pin

        buf = io.StringIO()
        with redirect_stderr(buf):
            self.assertTrue(resolve_effective_no_pin(False, platform="darwin", warn=True, prefix="[test]"))
        self.assertIn("Non-Linux platform (darwin)", buf.getvalue())
        self.assertIn("--no-pin", buf.getvalue())

        buf_linux = io.StringIO()
        with redirect_stderr(buf_linux):
            self.assertFalse(resolve_effective_no_pin(False, platform="linux", warn=True, prefix="[test]"))
            self.assertTrue(resolve_effective_no_pin(True, platform="linux", warn=True, prefix="[test]"))
        self.assertEqual(buf_linux.getvalue(), "")


class TestPerfMicrobenchAndVizOverlay(unittest.TestCase):
    def test_perf_microbench_dry_run_and_extractors(self) -> None:
        import io
        from contextlib import redirect_stdout
        import run_perf_microbench as rpm

        # Verify exclusive core selection picks highest-prefcore physical cores (zero SMT)
        topo = make_9950x3d2_topo(with_prefcore=True)
        w1, c1, cl1 = rpm.select_exclusive_cores(topo, 1)
        self.assertEqual(w1, [1])
        self.assertNotIn(1, c1)
        self.assertNotIn(1, cl1)
        self.assertNotIn(17, cl1)  # SMT sibling of core 1 must NOT be in control CPUs

        w4, c4, _ = rpm.select_exclusive_cores(topo, 4)
        self.assertEqual(w4, [1, 2, 4, 5])
        self.assertTrue(set(w4).isdisjoint(set(c4)))

        # Verify --dry-run runs cleanly across all/single/cosmic tracks with exact default recipes/cases
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = rpm.main(["--track", "all", "--dry-run"])
        self.assertEqual(rc, 0)
        out_txt = buf.getvalue()
        for rid in rpm.DEFAULT_SINGLE_RECIPES:
            self.assertIn(rid, out_txt)
        for ck in rpm.DEFAULT_COSMIC_CASES:
            self.assertIn(ck, out_txt)
        self.assertIn("isolated_1p=True", out_txt)

        # Verify report summarizers emit all required fields
        single_mock = {
            "meta": {"global_peak_rss_mib": 14.5},
            "per_recipe": [
                {
                    "id": "dt_7_0_normal_lv100",
                    "recipe_id": 35920,
                    "is_expert": False,
                    "supported": True,
                    "episodes_run": 8,
                    "mean_steps": 14.0,
                    "step_ms_mean": 4.2,
                    "step_ms_p50": 3.5,
                    "step_ms_p95": 8.0,
                    "runner_mean_step_ms": 4.4,
                    "runner_step_ms_p50": 3.7,
                    "runner_step_ms_p95": 8.2,
                    "prepare_ms": 0.12,
                    "peak_rss_mib": 12.5,
                    "iterations": 512,
                    "cpu_core_ms_per_recipe": 450.0,
                    "max_threads": 1,
                }
            ],
        }
        s_sum = rpm.summarize_single_report(
            single_mock,
            requested_recipes=["dt_7_0_normal_lv100"],
            episodes_per_recipe=8,
            configured_threads=1,
        )
        for k in (
            "step_ms_mean", "step_ms_p50", "step_ms_p95", "runner_mean_step_ms",
            "prepare_wall_ms_mean", "prepare_wall_ms_max", "peak_rss_mib",
            "iterations_mean", "cpu_core_ms", "threads",
        ):
            self.assertIn(k, s_sum)
            self.assertIsNotNone(s_sum[k], f"missing value for {k}")

        cosmic_mock = {
            "meta": {"global_peak_rss_mib": 18.0},
            "cases": [
                {
                    "case_key": rpm.DEFAULT_COSMIC_CASES[0],
                    "mission_id": "dt_7_51_auxesia_u1396_timed_ssh4",
                    "recipe_id": 38199,
                    "duty_action": "stellar_steady_hand",
                    "charge_cap": 4,
                    "supported": True,
                    "episodes_run": 2,
                    "peak_rss_mib": 18.0,
                    "cpu_core_ms": 620.0,
                    "max_threads": 1,
                    "episodes": [
                        {"steps": 20, "wall_ms": 100.0, "prepare_wall_ms": 0.5},
                        {"steps": 25, "wall_ms": 150.0, "prepare_wall_ms": 0.7},
                    ],
                }
            ],
        }
        c_sum = rpm.summarize_cosmic_sweep_report(
            cosmic_mock,
            profile=rpm.DEFAULT_COSMIC_PROFILE,
            requested_cases=[rpm.DEFAULT_COSMIC_CASES[0]],
            episodes_per_case=2,
            configured_threads=1,
        )
        self.assertAlmostEqual(c_sum["step_ms_mean"], 5.5, places=3)
        self.assertAlmostEqual(c_sum["runner_mean_step_ms"], 250.0 / 45.0, places=3)
        self.assertAlmostEqual(c_sum["prepare_wall_ms_max"], 0.7, places=3)
        self.assertAlmostEqual(c_sum["peak_rss_mib"], 18.0, places=3)
        self.assertEqual(c_sum["threads"], 1)

    def test_viz_perf_dir_overlay_and_fallback(self) -> None:
        import shutil
        import importlib.util

        tmp_root = Path("/tmp/csb-verify-perf")
        if tmp_root.exists():
            shutil.rmtree(tmp_root)
        tmp_root.mkdir(parents=True, exist_ok=True)
        try:
            perf_dir = tmp_root / "perf_1p"
            perf_dir.mkdir(parents=True, exist_ok=True)
            (perf_dir / "icexiv-puct-20ms.json").write_text(
                json.dumps(
                    {
                        "schema_version": "perf_microbench_v1",
                        "meta": {
                            "isolated_1p": True,
                            "solver_id": "icexiv-puct-20ms",
                            "solver_mode": "step",
                            "host_slug": "test-host-1p",
                            "host_info": {"cpu_model": "Test CPU 1P"},
                        },
                        "single": {
                            "step_ms_mean": 7.77,
                            "step_ms_p50": 5.55,
                            "step_ms_p95": 19.99,
                            "runner_mean_step_ms": 7.90,
                            "peak_rss_mib": 9.25,
                            "peak_rss_mib_mean": 8.90,
                        },
                        "cosmic": {
                            "step_ms_mean": 8.88,
                            "step_ms_p50": 6.66,
                            "step_ms_p95": 20.10,
                            "runner_mean_step_ms": 9.01,
                            "peak_rss_mib": 10.50,
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1) Test viz/generate_all.py overlay + missing-dir fallback
            viz_dir = REPO_ROOT / "viz"
            if str(viz_dir) not in sys.path:
                sys.path.insert(0, str(viz_dir))
            import generate_all as ga  # noqa: E402

            # Fallback when --perf-dir does not exist
            empty_recs, empty_meta = ga.load_perf_microbench(tmp_root / "nonexistent")
            self.assertEqual(empty_recs, {})
            mock_solvers_fb = [
                {
                    "id": "icexiv-puct-20ms",
                    "mode": "step",
                    "stats": {
                        "target_success_rate": 0.95,
                        "expert_target_success": 0.92,
                        "mean_latency_ms": 12.3,
                        "mean_step_ms": 12.3,
                        "peak_rss_mib_max": 25.0,
                        "peak_rss_mib_mean": 22.0,
                    },
                }
            ]
            fb_info = ga.apply_perf_microbench_overrides(mock_solvers_fb, empty_recs, empty_meta)
            self.assertFalse(fb_info["enabled"])
            self.assertEqual(mock_solvers_fb[0]["stats"]["perf_source"], "full_run")
            self.assertAlmostEqual(mock_solvers_fb[0]["stats"]["mean_latency_ms"], 12.3)
            self.assertAlmostEqual(mock_solvers_fb[0]["stats"]["peak_rss_mib_max"], 25.0)
            self.assertAlmostEqual(mock_solvers_fb[0]["stats"]["target_success_rate"], 0.95)

            # Overlay when --perf-dir exists
            recs, meta = ga.load_perf_microbench(perf_dir)
            mock_solvers_ov = [
                {
                    "id": "icexiv-puct-20ms",
                    "mode": "step",
                    "stats": {
                        "target_success_rate": 0.95,
                        "expert_target_success": 0.92,
                        "mean_latency_ms": 12.3,
                        "mean_step_ms": 12.3,
                        "peak_rss_mib_max": 25.0,
                        "peak_rss_mib_mean": 22.0,
                    },
                },
                {
                    "id": "unmatched-solver",
                    "mode": "step",
                    "stats": {
                        "target_success_rate": 0.80,
                        "expert_target_success": 0.70,
                        "mean_latency_ms": 15.0,
                        "mean_step_ms": 15.0,
                        "peak_rss_mib_max": 30.0,
                        "peak_rss_mib_mean": 28.0,
                    },
                },
            ]
            ov_info = ga.apply_perf_microbench_overrides(mock_solvers_ov, recs, meta)
            self.assertTrue(ov_info["enabled"])
            self.assertEqual(ov_info["matched_count"], 1)
            # Matched solver gets 1P latency & RSS, while scores stay strictly from full JSON!
            st0 = mock_solvers_ov[0]["stats"]
            self.assertEqual(st0["perf_source"], "1p_microbench")
            self.assertAlmostEqual(st0["mean_latency_ms"], 7.77)
            self.assertAlmostEqual(st0["peak_rss_mib_max"], 9.25)
            self.assertAlmostEqual(st0["target_success_rate"], 0.95)
            self.assertAlmostEqual(st0["expert_target_success"], 0.92)
            # Unmatched solver stays untouched
            st1 = mock_solvers_ov[1]["stats"]
            self.assertEqual(st1["perf_source"], "full_run")
            self.assertAlmostEqual(st1["mean_latency_ms"], 15.0)
            self.assertAlmostEqual(st1["peak_rss_mib_max"], 30.0)

            # 2) Test viz/generate_cosmic_report.py overlay + fallback (when matplotlib available)
            if importlib.util.find_spec("matplotlib") is not None:
                import generate_cosmic_report as gcr  # noqa: E402

                missions = gcr.load_dataset_missions(REPO_ROOT / "dataset/cosmic_missions_7x.json")
                sample_run = gcr.SolverPolicyRun(
                    pass_name="pass1_dp",
                    profile="pen_fp_sp_175",
                    timing="standard_live",
                    policy="dp_optimal",
                    solver_id="icexiv-puct-20ms",
                    base_solver_id="icexiv-puct-20ms",
                    solver_label="icexiv PUCT 20ms",
                    solver_mode="step",
                    episodes=30,
                    peak_rss_mib=33.0,
                    total_cpu_core_ms=5000.0,
                    source_path="mock.dp.json",
                    per_mission={
                        missions[0].id: gcr.MissionMetrics(
                            mission_id_str=missions[0].id,
                            unit_num=missions[0].mission_id,
                            mission_type=missions[0].mission_type,
                            supported=True,
                            unsupported_reason=None,
                            gold_rate=0.90,
                            silver_or_better_rate=0.95,
                            bronze_or_better_rate=1.0,
                            expected_score=870.0,
                        )
                    },
                )
                # Fallback with missing perf-dir
                c_fb_recs, c_fb_meta = gcr.load_perf_microbench(tmp_root / "nonexistent")
                c_fb_info = gcr.apply_perf_microbench_to_runs([sample_run], c_fb_recs, c_fb_meta)
                self.assertFalse(c_fb_info["enabled"])
                self.assertAlmostEqual(sample_run.peak_rss_mib, 33.0)
                fb_tables = tmp_root / "tables_fb"
                gcr.generate_csv_tables(fb_tables, missions, [sample_run], [], ["pen_fp_sp_175"], perf_info=c_fb_info)
                fb_hdr = (fb_tables / "cosmic_two_pass_overview.csv").read_text(encoding="utf-8").splitlines()[0]
                self.assertNotIn("perf_peak_rss_mib", fb_hdr)
                fb_md = tmp_root / "report_fb.md"
                gcr.generate_markdown_report(
                    report_path=fb_md,
                    missions=missions,
                    pass1_runs=[sample_run],
                    pass2_runs=[],
                    profiles=["pen_fp_sp_175"],
                    primary_profile="pen_fp_sp_175",
                    charts_rel_prefix="charts",
                    tables_rel_prefix="tables",
                    generated_charts={},
                    perf_info=c_fb_info,
                )
                self.assertNotIn("1P 独占性能微基准", fb_md.read_text(encoding="utf-8"))

                # Overlay with perf-dir
                c_recs, c_meta = gcr.load_perf_microbench(perf_dir)
                c_ov_info = gcr.apply_perf_microbench_to_runs([sample_run], c_recs, c_meta)
                self.assertTrue(c_ov_info["enabled"])
                self.assertEqual(sample_run.perf_source, "1p_microbench")
                self.assertAlmostEqual(sample_run.peak_rss_mib, 10.50)
                self.assertAlmostEqual(sample_run.step_ms_mean or 0.0, 8.88)
                # Score remains untouched!
                self.assertAlmostEqual(sample_run.per_mission[missions[0].id].gold_rate or 0.0, 0.90)
                ov_tables = tmp_root / "tables_ov"
                gcr.generate_csv_tables(ov_tables, missions, [sample_run], [], ["pen_fp_sp_175"], perf_info=c_ov_info)
                ov_csv = (ov_tables / "cosmic_two_pass_overview.csv").read_text(encoding="utf-8")
                self.assertIn("perf_peak_rss_mib", ov_csv.splitlines()[0])
                self.assertIn("1p_microbench", ov_csv)
                ov_md = tmp_root / "report_ov.md"
                gcr.generate_markdown_report(
                    report_path=ov_md,
                    missions=missions,
                    pass1_runs=[sample_run],
                    pass2_runs=[],
                    profiles=["pen_fp_sp_175"],
                    primary_profile="pen_fp_sp_175",
                    charts_rel_prefix="charts",
                    tables_rel_prefix="tables",
                    generated_charts={},
                    perf_info=c_ov_info,
                )
                ov_md_txt = ov_md.read_text(encoding="utf-8")
                self.assertIn("1P 独占性能微基准", ov_md_txt)
                self.assertIn("10.5", ov_md_txt)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
