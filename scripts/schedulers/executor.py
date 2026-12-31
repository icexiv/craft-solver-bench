"""Multi-stage policy executor, PersistentWorkerPool governance, and discrete-event simulator.

Executes `ExecutionStage` sequences planned by any `ExecutionPolicy`, reusing width-first
LPT ordering, `CorePoolAllocator` (physical & SMT), file-backed `PersistentWorkerPool`
with immediate per-solver teardown on completion, and exclusive 1P latency calibration.
"""

from __future__ import annotations

import collections
import concurrent.futures
import heapq
import json
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .base import (
    CalibrationFactory,
    CalibrationSummary,
    ExecutionPolicy,
    ExecutionStage,
    ScheduleProfile,
    WorkResult,
    WorkUnit,
)
from .core_pool import (
    CorePoolAllocator,
    HostCpuTopology,
    format_core_list,
    pin_self_to_cores,
    resolve_effective_no_pin,
)

DEFAULT_INTERACTIVE_RAM_GIB = 14.0


def should_use_persistent_worker(
    *,
    isolate_per_unit: bool = False,
    est_ram_gib: float = 0.25,
    unit_count: int = 2,
    max_ram_gib: float = 1.0,
    schedule_profile: ScheduleProfile | None = None,
) -> bool:
    """Protocol-driven persistent worker-loop eligibility (zero solver-ID whitelisting)."""
    if schedule_profile is not None:
        if schedule_profile.prefers_isolated_process or schedule_profile.memory_profile == "high":
            return False
    return (not isolate_per_unit) and (est_ram_gib <= max_ram_gib) and (unit_count > 1)


class PersistentWorkerPool:
    """Thread-safe pool of long-lived `bench-runner --mode worker-loop` processes.

    Safety & memory governance:
      - Worker stderr is redirected to a per-worker temp file (never `subprocess.PIPE`),
        eliminating any 64 KiB pipe-buffer deadlock while preserving tail diagnostics.
      - `close_solver(solver_id)` tears down all idle workers immediately when a solver's
        remaining unit count hits zero.
      - Global idle workers are bounded by `max_idle_workers` with LRU eviction.
    """

    def __init__(
        self,
        runner_bin: Path,
        base_dir: Path,
        base_env: dict[str, str],
        runner_pin_cores: list[int] | None = None,
        max_idle_workers: int = 8,
    ) -> None:
        self.runner_bin = runner_bin
        self.base_dir = base_dir
        self.base_env = dict(base_env)
        self.runner_pin_cores = list(runner_pin_cores) if runner_pin_cores else None
        self.max_idle_workers = max(0, int(max_idle_workers))
        self._lock = threading.Lock()
        self._idle_lru: collections.OrderedDict[
            subprocess.Popen[str], tuple[str, tuple[int, ...], int]
        ] = collections.OrderedDict()
        self._idle_by_key: dict[tuple[str, tuple[int, ...], int], list[subprocess.Popen[str]]] = {}
        self._all: set[subprocess.Popen[str]] = set()
        self._stderr_paths: dict[subprocess.Popen[str], Path] = {}
        self.tasks_served: int = 0
        self.workers_spawned: int = 0
        self.workers_evicted: int = 0
        self.workers_closed_by_solver: int = 0

    def idle_count(self) -> int:
        with self._lock:
            return len(self._idle_lru)

    def _spawn_worker(
        self,
        *,
        solver_id: str,
        solver_cmd: str,
        threads: int,
        budget_ms: int,
        macro_budget_ms: int,
        max_sims: int | None,
        seed: int,
        pinned_cores: list[int] | None,
    ) -> subprocess.Popen[str]:
        cmd = [
            str(self.runner_bin),
            "--mode",
            "worker-loop",
            "--solver-cmd",
            solver_cmd,
            "--threads",
            str(max(1, threads)),
            "--budget-ms",
            str(budget_ms),
            "--macro-budget-ms",
            str(macro_budget_ms),
            "--seed",
            str(seed),
        ]
        if max_sims is not None:
            cmd.extend(["--max-sims", str(max_sims)])
        if pinned_cores:
            cmd.extend(["--pin-cores", format_core_list(pinned_cores)])
        if self.runner_pin_cores:
            cmd.extend(["--runner-pin-cores", format_core_list(self.runner_pin_cores)])

        safe_sid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in solver_id)
        stderr_tf = tempfile.NamedTemporaryFile(
            mode="w+",
            prefix=f"csb_worker_{safe_sid}_",
            suffix=".stderr.log",
            encoding="utf-8",
            delete=False,
        )
        stderr_path = Path(stderr_tf.name)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.base_dir),
                env=self.base_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_tf,
                text=True,
                bufsize=1,
            )
        except Exception:
            stderr_tf.close()
            stderr_path.unlink(missing_ok=True)
            raise
        finally:
            stderr_tf.close()

        with self._lock:
            self._all.add(proc)
            self._stderr_paths[proc] = stderr_path
            self.workers_spawned += 1
        return proc

    def _read_stderr_tail(self, proc: subprocess.Popen[str], max_lines: int = 10) -> list[str]:
        with self._lock:
            path = self._stderr_paths.get(proc)
        if path is None or not path.is_file():
            return []
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16384), os.SEEK_SET)
                tail_text = f.read().decode("utf-8", errors="replace")
            return [ln for ln in tail_text.strip().splitlines() if ln][-max_lines:]
        except OSError:
            return []

    def _unlink_stderr(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            path = self._stderr_paths.pop(proc, None)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _graceful_close_worker(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._all.discard(proc)
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"kind":"shutdown"}\n')
                proc.stdin.flush()
                proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.readline()
                proc.wait(timeout=3.0)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        self._unlink_stderr(proc)

    def _kill_worker(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._all.discard(proc)
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        self._unlink_stderr(proc)

    def _return_to_idle(
        self,
        pool_key: tuple[str, tuple[int, ...], int],
        proc: subprocess.Popen[str],
    ) -> None:
        evicted: list[subprocess.Popen[str]] = []
        with self._lock:
            if self.max_idle_workers <= 0:
                evicted.append(proc)
            else:
                self._idle_by_key.setdefault(pool_key, []).append(proc)
                self._idle_lru[proc] = pool_key
                self._idle_lru.move_to_end(proc)
                while len(self._idle_lru) > self.max_idle_workers:
                    old_proc, old_key = self._idle_lru.popitem(last=False)
                    bucket = self._idle_by_key.get(old_key)
                    if bucket:
                        try:
                            bucket.remove(old_proc)
                        except ValueError:
                            pass
                        if not bucket:
                            self._idle_by_key.pop(old_key, None)
                    evicted.append(old_proc)
                    self.workers_evicted += 1
        for p in evicted:
            self._graceful_close_worker(p)

    def close_solver(self, solver_id: str) -> int:
        """Immediately shut down all idle workers belonging to `solver_id`."""
        to_close: list[subprocess.Popen[str]] = []
        with self._lock:
            for p, pkey in list(self._idle_lru.items()):
                if pkey[0] == solver_id:
                    self._idle_lru.pop(p, None)
                    bucket = self._idle_by_key.get(pkey)
                    if bucket:
                        try:
                            bucket.remove(p)
                        except ValueError:
                            pass
                        if not bucket:
                            self._idle_by_key.pop(pkey, None)
                    to_close.append(p)
            self.workers_closed_by_solver += len(to_close)
        for p in to_close:
            self._graceful_close_worker(p)
        return len(to_close)

    def run_task(
        self,
        *,
        solver_id: str,
        solver_cmd: str,
        threads: int,
        budget_ms: int,
        macro_budget_ms: int,
        max_sims: int | None,
        seed: int,
        pinned_cores: list[int] | None,
        task_payload: dict[str, Any],
    ) -> tuple[bool, str]:
        core_key = tuple(sorted(pinned_cores)) if pinned_cores else ()
        pool_key = (solver_id, core_key, max(1, threads))
        proc: subprocess.Popen[str] | None = None
        dead_procs: list[subprocess.Popen[str]] = []

        with self._lock:
            bucket = self._idle_by_key.get(pool_key)
            while bucket:
                cand = bucket.pop()
                self._idle_lru.pop(cand, None)
                if cand.poll() is None:
                    proc = cand
                    break
                self._all.discard(cand)
                dead_procs.append(cand)
            if bucket is not None and not bucket:
                self._idle_by_key.pop(pool_key, None)

        for dp in dead_procs:
            self._unlink_stderr(dp)

        if proc is None:
            proc = self._spawn_worker(
                solver_id=solver_id,
                solver_cmd=solver_cmd,
                threads=threads,
                budget_ms=budget_ms,
                macro_budget_ms=macro_budget_ms,
                max_sims=max_sims,
                seed=seed,
                pinned_cores=pinned_cores,
            )

        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(task_payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            reply_line = proc.stdout.readline()
            if not reply_line:
                err_tail = self._read_stderr_tail(proc, max_lines=10)
                self._kill_worker(proc)
                return (False, f"worker-loop EOF: {' | '.join(err_tail)}")
            reply = json.loads(reply_line)
            if not reply.get("ok"):
                err_msg = str(reply.get("error") or "unknown worker-loop error")
                if proc.poll() is None:
                    self._return_to_idle(pool_key, proc)
                else:
                    self._kill_worker(proc)
                return (False, err_msg)
            with self._lock:
                self.tasks_served += 1
            self._return_to_idle(pool_key, proc)
            return (True, "worker-loop")
        except Exception as exc:
            self._kill_worker(proc)
            return (False, f"worker-loop exception: {exc}")

    def close_all(self) -> None:
        with self._lock:
            procs = list(self._all)
            self._idle_lru.clear()
            self._idle_by_key.clear()
            self._all.clear()
        for proc in procs:
            self._graceful_close_worker(proc)


class LptScheduler:
    """Backward-compatible single-stage width-first LPT scheduler."""

    def __init__(
        self,
        core_pool: CorePoolAllocator,
        max_ram_gib: float = DEFAULT_INTERACTIVE_RAM_GIB,
        worker_pool: PersistentWorkerPool | None = None,
    ) -> None:
        self.core_pool = core_pool
        self.max_ram_gib = max(1.0, max_ram_gib)
        self.worker_pool = worker_pool

    @staticmethod
    def sort_key(u: WorkUnit) -> tuple[int, float, int, float, float, str]:
        return (
            0 if u.exclusive_rss else 1,
            -u.priority_boost,
            -max(1, u.req_cores),
            -u.est_wall_s,
            -u.est_ram_gib,
            u.unit_id,
        )

    def run_all(
        self,
        units: list[WorkUnit],
        execute_fn: Callable[[WorkUnit, list[int]], tuple[bool, str, Any]],
        on_complete: Callable[[WorkResult, int, int], list[WorkUnit] | None] | None = None,
    ) -> list[WorkResult]:
        from .policies import StrictPhysicalPolicy

        policy = StrictPhysicalPolicy()
        stage = ExecutionStage(
            stage_id="lpt_single",
            units=list(units),
            pool_spec=self._infer_spec(),
            max_ram_gib=self.max_ram_gib,
        )
        return _execute_stage(
            stage=stage,
            policy=policy,
            core_pool=self.core_pool,
            execute_fn=lambda u, cores, _st, _wp, _ctrl: execute_fn(u, cores),
            on_complete=on_complete,
            worker_pool=self.worker_pool,
        )

    def _infer_spec(self):
        from .base import CorePoolSpec

        return CorePoolSpec(
            target_slots=self.core_pool.capacity,
            allow_smt=self.core_pool.allow_smt,
            homogeneous_ccd=self.core_pool.homogeneous_ccd,
            reserve_control_cores=self.core_pool.reserve_control_cores,
            prefer_high_perf_for_workers=self.core_pool.prefer_high_perf_for_workers,
        )


StageExecuteFn = Callable[
    [WorkUnit, list[int], ExecutionStage, Optional[PersistentWorkerPool], Optional[list[int]]],
    tuple[bool, str, Any],
]


@dataclass
class StageExecutionStats:
    stage_id: str
    units_run: int
    ok_count: int
    fail_count: int
    elapsed_s: float
    pool_capacity: int
    allow_smt: bool
    managed_cores: list[int]
    control_cores: list[int]
    allocation_rejections: int
    latency_contaminated: bool


@dataclass
class PolicyRunSummary:
    policy_name: str
    results: list[WorkResult]
    calib_results: list[WorkResult]
    stage_stats: list[StageExecutionStats]
    calibration: CalibrationSummary
    report_meta_by_solver: dict[str, dict[str, Any]] = field(default_factory=dict)


def _execute_stage(
    *,
    stage: ExecutionStage,
    policy: ExecutionPolicy,
    core_pool: CorePoolAllocator,
    execute_fn: StageExecuteFn,
    on_complete: Callable[[WorkResult, int, int], list[WorkUnit] | None] | None = None,
    worker_pool: PersistentWorkerPool | None = None,
    defer_to_later_stage: Callable[[WorkUnit], bool] | None = None,
    deferred_sink: list[WorkUnit] | None = None,
    ctrl_cores: list[int] | None = None,
    progress_offset: int = 0,
    progress_total_ref: list[int] | None = None,
) -> list[WorkResult]:
    if not stage.units:
        return []

    pending = sorted(stage.units, key=lambda u: policy.sort_key(u, stage))
    local_total = len(pending)
    results: list[WorkResult] = []
    used_ram = 0.0
    active_units: list[WorkUnit] = []
    active_core_map: dict[str, list[int]] = {}

    remaining_by_solver: dict[str, int] = {}
    for u in pending:
        remaining_by_solver[u.solver_id] = remaining_by_solver.get(u.solver_id, 0) + 1

    cond = threading.Condition()
    max_workers = 1 if stage.exclusive_stage else max(1, core_pool.capacity)

    def _worker(unit: WorkUnit, cores: list[int]) -> None:
        nonlocal used_ram, local_total
        t0 = time.monotonic()
        try:
            ok, msg, data = execute_fn(unit, cores, stage, worker_pool, ctrl_cores)
        except Exception as exc:  # pragma: no cover - defensive guard
            ok, msg, data = False, f"EXCEPTION: {exc}", None
        elapsed = time.monotonic() - t0
        res = WorkResult(
            unit=unit,
            ok=ok,
            elapsed_s=elapsed,
            pinned_cores=cores,
            message=msg,
            data=data,
            stage_id=stage.stage_id,
        )
        core_pool.release(cores)
        with cond:
            used_ram = max(0.0, used_ram - unit.est_ram_gib)
            results.append(res)
            done_so_far = progress_offset + len(results)
            tot_now = progress_total_ref[0] if progress_total_ref is not None else local_total

        followups: list[WorkUnit] | None = None
        if on_complete is not None:
            followups = on_complete(res, done_so_far, tot_now)

        solver_to_close: str | None = None
        with cond:
            if followups:
                stay_here: list[WorkUnit] = []
                for fu in followups:
                    if defer_to_later_stage is not None and defer_to_later_stage(fu):
                        if deferred_sink is not None:
                            deferred_sink.append(fu)
                    else:
                        stay_here.append(fu)
                if stay_here:
                    pending.extend(stay_here)
                    pending.sort(key=lambda u: policy.sort_key(u, stage))
                    local_total += len(stay_here)
                    if progress_total_ref is not None:
                        progress_total_ref[0] += len(stay_here)
                    for fu in stay_here:
                        remaining_by_solver[fu.solver_id] = (
                            remaining_by_solver.get(fu.solver_id, 0) + 1
                        )
            rem_after = remaining_by_solver.get(unit.solver_id, 1) - 1
            remaining_by_solver[unit.solver_id] = max(0, rem_after)
            if rem_after <= 0 and worker_pool is not None:
                solver_to_close = unit.solver_id
            active_units[:] = [a for a in active_units if a.unit_id != unit.unit_id]
            active_core_map.pop(unit.unit_id, None)
            cond.notify_all()
        if solver_to_close is not None and worker_pool is not None:
            worker_pool.close_solver(solver_to_close)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs: list[concurrent.futures.Future[None]] = []
        with cond:
            while pending or active_units:
                dispatched = False
                failed_alloc_shapes: set[tuple[int, str]] = set()
                idx = 0
                while idx < len(pending):
                    u = pending[idx]
                    shape = (max(1, u.req_cores), u.schedule_profile.compute_profile)
                    if shape in failed_alloc_shapes:
                        idx += 1
                        continue
                    if not policy.can_dispatch(
                        u,
                        active_units,
                        core_pool,
                        stage,
                        used_ram,
                        pending_units=pending,
                        active_core_map=active_core_map,
                    ):
                        idx += 1
                        continue
                    if stage.exclusive_stage:
                        cores = core_pool.try_allocate_exclusive_calibration(
                            u.req_cores, ccd_idx=stage.pool_spec.homogeneous_ccd or 0
                        )
                    else:
                        cores = policy.allocate_cores(
                            u,
                            core_pool,
                            active_units,
                            stage,
                            pending_units=pending,
                            active_core_map=active_core_map,
                        )
                    if cores is None:
                        failed_alloc_shapes.add(shape)
                        idx += 1
                        continue
                    pending.pop(idx)
                    used_ram += u.est_ram_gib
                    active_units.append(u)
                    active_core_map[u.unit_id] = cores
                    failed_alloc_shapes.clear()
                    futs.append(pool.submit(_worker, u, cores))
                    dispatched = True
                    if stage.exclusive_stage or u.exclusive_rss:
                        break
                    continue

                if not dispatched:
                    if not active_units and pending:
                        u = pending.pop(0)
                        cores = core_pool.force_allocate_up_to(u.req_cores)
                        used_ram += u.est_ram_gib
                        active_units.append(u)
                        active_core_map[u.unit_id] = cores
                        futs.append(pool.submit(_worker, u, cores))
                    elif active_units:
                        cond.wait(timeout=0.5)
        for f in futs:
            f.result()

    return results


def run_with_policy(
    *,
    policy: ExecutionPolicy,
    units: list[WorkUnit],
    topo: HostCpuTopology,
    execute_fn: StageExecuteFn,
    max_cores: int | None = None,
    max_ram_gib: float = DEFAULT_INTERACTIVE_RAM_GIB,
    homogeneous_ccd: int | None = None,
    enable_calibration: bool = True,
    calibration_factory: CalibrationFactory | None = None,
    on_complete: Callable[[WorkResult, int, int], list[WorkUnit] | None] | None = None,
    on_stage_start: Callable[[ExecutionStage, CorePoolAllocator], None] | None = None,
    worker_pool_factory: Callable[[CorePoolAllocator, list[int] | None], PersistentWorkerPool | None]
    | None = None,
    no_pin: bool = False,
) -> PolicyRunSummary:
    """Plan stages with `policy`, run them sequentially, and finalize calibration metadata."""
    no_pin = resolve_effective_no_pin(no_pin, warn=False)
    stages = policy.plan_pools(
        units,
        topo,
        max_cores=max_cores,
        max_ram_gib=max_ram_gib,
        homogeneous_ccd=homogeneous_ccd,
        enable_calibration=enable_calibration,
        calibration_factory=calibration_factory,
    )
    stage_map = {st.stage_id: st for st in stages}
    main_results: list[WorkResult] = []
    calib_results: list[WorkResult] = []
    stage_stats: list[StageExecutionStats] = []
    deferred_pool_d: list[WorkUnit] = []
    has_pool_d_stage = any(st.stage_id.startswith("pool_d_") for st in stages)

    progress_total_ref = [sum(len(st.units) for st in stages)]
    progress_offset = 0

    for st in stages:
        if st.stage_id.startswith("pool_d_") and deferred_pool_d:
            st.units.extend(deferred_pool_d)
            progress_total_ref[0] += len(deferred_pool_d)
            deferred_pool_d.clear()

        core_pool = CorePoolAllocator.from_spec(st.pool_spec, topo=topo)
        ctrl_cores = (
            core_pool.control_logical_cpus
            if (not no_pin and core_pool.control_logical_cpus)
            else None
        )
        if not no_pin and ctrl_cores:
            pin_self_to_cores(ctrl_cores)

        if on_stage_start is not None:
            on_stage_start(st, core_pool)

        worker_pool = (
            None
            if (st.exclusive_stage or worker_pool_factory is None)
            else worker_pool_factory(core_pool, ctrl_cores)
        )

        # If Stage 1 (Pool T) dynamically enqueues timing-insensitive follow-ups and a Pool D
        # stage follows, defer them to Pool D so Pool T experiences zero extra contention.
        defer_pred = None
        if st.stage_id.startswith("pool_t_") and has_pool_d_stage:
            defer_pred = lambda fu: not fu.schedule_profile.timing_sensitive

        t0 = time.monotonic()
        try:
            st_results = _execute_stage(
                stage=st,
                policy=policy,
                core_pool=core_pool,
                execute_fn=execute_fn,
                on_complete=on_complete,
                worker_pool=worker_pool,
                defer_to_later_stage=defer_pred,
                deferred_sink=deferred_pool_d,
                ctrl_cores=ctrl_cores,
                progress_offset=progress_offset,
                progress_total_ref=progress_total_ref,
            )
        finally:
            if worker_pool is not None:
                worker_pool.close_all()
        elapsed = time.monotonic() - t0
        progress_offset += len(st_results)

        if st.exclusive_stage:
            calib_results.extend(st_results)
        else:
            main_results.extend(st_results)

        stage_stats.append(
            StageExecutionStats(
                stage_id=st.stage_id,
                units_run=len(st_results),
                ok_count=sum(1 for r in st_results if r.ok),
                fail_count=sum(1 for r in st_results if not r.ok),
                elapsed_s=elapsed,
                pool_capacity=core_pool.capacity,
                allow_smt=core_pool.allow_smt,
                managed_cores=list(core_pool.managed_cores),
                control_cores=list(core_pool.control_cores),
                allocation_rejections=core_pool.allocation_rejections,
                latency_contaminated=st.latency_contaminated,
            )
        )

    report_meta_sink: dict[str, dict[str, Any]] = {}
    calib_summary = policy.post_calibrate(
        main_results, calib_results, report_meta_sink, stage_map=stage_map
    )
    return PolicyRunSummary(
        policy_name=policy.name,
        results=main_results,
        calib_results=calib_results,
        stage_stats=stage_stats,
        calibration=calib_summary,
        report_meta_by_solver=report_meta_sink,
    )


# -----------------------------------------------------------------------------
# L1 Discrete-Event Policy Simulator (uses identical policy & CorePoolAllocator)
# -----------------------------------------------------------------------------


@dataclass
class SimulationReport:
    policy_name: str
    total_wall_s: float
    total_core_s: float
    idle_core_s: float
    total_allocation_rejections: int
    stage_reports: list[dict[str, Any]]
    invariant_violations: list[str]


def simulate_policy(
    *,
    policy: ExecutionPolicy,
    units: list[WorkUnit],
    topo: HostCpuTopology,
    max_cores: int | None = None,
    max_ram_gib: float = DEFAULT_INTERACTIVE_RAM_GIB,
    homogeneous_ccd: int | None = None,
    enable_calibration: bool = True,
    smt_slot_slowdown: float = 1.25,
) -> SimulationReport:
    """Zero-execution discrete-event simulation verifying invariants, rejections & wall time.

    Uses the exact production `ExecutionPolicy` (`plan_pools`, `sort_key`, `can_dispatch`,
    `allocate_cores`) and `CorePoolAllocator` (physical & SMT). When a task runs on an SMT
    sibling thread, its simulated duration is scaled by `smt_slot_slowdown` (default 1.25x)
    to model realistic Zen 5 SMT throughput (~1.30x-1.35x effective throughput for 24T vs 16P).
    """
    stages = policy.plan_pools(
        units,
        topo,
        max_cores=max_cores,
        max_ram_gib=max_ram_gib,
        homogeneous_ccd=homogeneous_ccd,
        enable_calibration=enable_calibration,
    )
    total_wall = 0.0
    total_core_s = 0.0
    total_idle_core_s = 0.0
    total_rejections = 0
    stage_reports: list[dict[str, Any]] = []
    violations: list[str] = []

    for st in stages:
        core_pool = CorePoolAllocator.from_spec(st.pool_spec, topo=topo)
        pending = sorted(st.units, key=lambda u: policy.sort_key(u, st))
        now = 0.0
        used_ram = 0.0
        active_units: list[WorkUnit] = []
        active_core_map: dict[str, list[int]] = {}
        # Min-heap of (finish_time, seq, unit, cores)
        events: list[tuple[float, int, WorkUnit, list[int]]] = []
        seq = 0
        max_active_slots = 0
        max_active_heavy_simd = 0
        max_active_heavy_simd_per_ccd = 0
        stage_core_s = 0.0
        excl_start_times: list[float] = []

        while pending or events:
            # Dispatch everything eligible at `now`
            failed_alloc_shapes: set[tuple[int, str]] = set()
            idx = 0
            while idx < len(pending):
                u = pending[idx]
                shape = (max(1, u.req_cores), u.schedule_profile.compute_profile)
                if shape in failed_alloc_shapes:
                    idx += 1
                    continue
                if not policy.can_dispatch(
                    u,
                    active_units,
                    core_pool,
                    st,
                    used_ram,
                    pending_units=pending,
                    active_core_map=active_core_map,
                ):
                    idx += 1
                    continue
                if st.exclusive_stage:
                    cores = core_pool.try_allocate_exclusive_calibration(
                        u.req_cores, ccd_idx=st.pool_spec.homogeneous_ccd or 0
                    )
                else:
                    cores = policy.allocate_cores(
                        u,
                        core_pool,
                        active_units,
                        st,
                        pending_units=pending,
                        active_core_map=active_core_map,
                    )
                if cores is None:
                    failed_alloc_shapes.add(shape)
                    idx += 1
                    continue
                pending.pop(idx)
                used_ram += u.est_ram_gib
                active_units.append(u)
                active_core_map[u.unit_id] = cores
                failed_alloc_shapes.clear()
                if u.exclusive_rss and not st.exclusive_stage:
                    excl_start_times.append(now)

                # Check per-task & stage invariants immediately
                if not st.pool_spec.allow_smt and any(core_pool.is_smt_sibling(c) for c in cores):
                    violations.append(f"{st.stage_id}: SMT core assigned in non-SMT stage ({cores})")
                if len(cores) >= 2:
                    phys_set = {core_pool.phys_of_core(c) for c in cores}
                    if len(phys_set) != len(cores):
                        violations.append(
                            f"{st.stage_id}: sibling pair assigned to multi-thread unit {u.unit_id}: {cores}"
                        )
                if st.stage_id.startswith("pool_t_") and not u.schedule_profile.timing_sensitive:
                    violations.append(f"{st.stage_id}: timing_sensitive=False leaked into Pool T ({u.unit_id})")
                if st.stage_id.startswith("pool_d_") and u.schedule_profile.timing_sensitive:
                    violations.append(f"{st.stage_id}: timing_sensitive=True leaked into Pool D ({u.unit_id})")

                active_slots = sum(len(cs) for cs in active_core_map.values())
                max_active_slots = max(max_active_slots, active_slots)
                if active_slots > core_pool.capacity:
                    violations.append(
                        f"{st.stage_id}: active slots {active_slots} > capacity {core_pool.capacity}"
                    )

                hs_total = sum(
                    len(active_core_map[a.unit_id])
                    for a in active_units
                    if a.schedule_profile.compute_profile == "heavy_simd"
                )
                max_active_heavy_simd = max(max_active_heavy_simd, hs_total)
                hs_cap = st.concurrency_caps.get("heavy_simd")
                if hs_cap is not None and hs_total > hs_cap and not policy.option_bool("hetero_tail_burst", False):
                    violations.append(f"{st.stage_id}: heavy_simd {hs_total} > cap {hs_cap}")
                hs_ccd_cap = st.per_ccd_caps.get("heavy_simd")
                for ccd_idx in range(len(core_pool.ccd_pools)):
                    c_hs = core_pool.active_ccd_cores_by_profile(
                        active_units, active_core_map, ccd_idx
                    ).get("heavy_simd", 0)
                    max_active_heavy_simd_per_ccd = max(max_active_heavy_simd_per_ccd, c_hs)
                    if (
                        hs_ccd_cap is not None
                        and c_hs > hs_ccd_cap
                        and not policy.option_bool("hetero_tail_burst", False)
                    ):
                        violations.append(
                            f"{st.stage_id}: CCD{ccd_idx} heavy_simd {c_hs} > cap {hs_ccd_cap}"
                        )

                # Duration model: scale slightly when any allocated thread is SMT sibling or its
                # sibling is simultaneously busy.
                dur = max(0.01, float(u.est_wall_s))
                if st.pool_spec.allow_smt:
                    busy_phys = [core_pool.phys_of_core(c) for cs in active_core_map.values() for c in cs]
                    phys_counts = collections.Counter(busy_phys)
                    if any(phys_counts[core_pool.phys_of_core(c)] > 1 for c in cores):
                        dur *= smt_slot_slowdown
                stage_core_s += dur * len(cores)
                seq += 1
                heapq.heappush(events, (now + dur, seq, u, cores))
                if st.exclusive_stage or u.exclusive_rss:
                    break

            if not events and pending:
                # Deadlock guard
                u = pending.pop(0)
                cores = core_pool.force_allocate_up_to(u.req_cores)
                used_ram += u.est_ram_gib
                active_units.append(u)
                active_core_map[u.unit_id] = cores
                dur = max(0.01, float(u.est_wall_s))
                stage_core_s += dur * len(cores)
                seq += 1
                heapq.heappush(events, (now + dur, seq, u, cores))

            if events:
                next_t = events[0][0]
                now = next_t
                while events and events[0][0] <= now + 1e-9:
                    _ft, _sq, done_u, done_cores = heapq.heappop(events)
                    core_pool.release(done_cores)
                    used_ram = max(0.0, used_ram - done_u.est_ram_gib)
                    active_units = [a for a in active_units if a.unit_id != done_u.unit_id]
                    active_core_map.pop(done_u.unit_id, None)

        stage_idle = max(0.0, now * core_pool.capacity - stage_core_s)
        total_wall += now
        total_core_s += stage_core_s
        total_idle_core_s += stage_idle
        total_rejections += core_pool.allocation_rejections
        stage_reports.append(
            {
                "stage_id": st.stage_id,
                "units": len(st.units),
                "capacity": core_pool.capacity,
                "allow_smt": core_pool.allow_smt,
                "wall_s": round(now, 2),
                "idle_core_s": round(stage_idle, 2),
                "max_active_slots": max_active_slots,
                "max_active_heavy_simd": max_active_heavy_simd,
                "max_active_heavy_simd_per_ccd": max_active_heavy_simd_per_ccd,
                "allocation_rejections": core_pool.allocation_rejections,
                "exclusive_start_times": excl_start_times,
                "exclusive_stage": st.exclusive_stage,
            }
        )

    return SimulationReport(
        policy_name=policy.name,
        total_wall_s=round(total_wall, 2),
        total_core_s=round(total_core_s, 2),
        idle_core_s=round(total_idle_core_s, 2),
        total_allocation_rejections=total_rejections,
        stage_reports=stage_reports,
        invariant_violations=violations,
    )
