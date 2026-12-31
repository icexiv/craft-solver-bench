"""Core data structures and abstract ExecutionPolicy interface for pluggable scheduling.

This module consumes only declarative protocol capabilities (`hello.capabilities`) and
generic workload metadata; it never inspects or hardcodes solver identifiers.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

if TYPE_CHECKING:
    from .core_pool import CorePoolAllocator, HostCpuTopology

ComputeProfile = Literal["heavy_simd", "heap_managed", "memory_heavy", "standard"]
MemoryProfile = Literal["low", "high"]

VALID_COMPUTE_PROFILES: frozenset[str] = frozenset(
    {"heavy_simd", "heap_managed", "memory_heavy", "standard"}
)
VALID_MEMORY_PROFILES: frozenset[str] = frozenset({"low", "high"})


@dataclass(frozen=True)
class ScheduleProfile:
    """Scheduling profile derived purely from `hello.capabilities` (conservative defaults)."""

    mode: Literal["step", "macro"] = "step"
    timing_sensitive: bool = True
    compute_profile: ComputeProfile = "standard"
    memory_profile: MemoryProfile = "low"
    prefers_isolated_process: bool = False

    @classmethod
    def from_hello(cls, hello: dict[str, Any] | None) -> "ScheduleProfile":
        if not hello or not isinstance(hello, dict):
            return cls()
        caps = hello.get("capabilities")
        if not isinstance(caps, dict):
            caps = {}
        raw_mode = str(hello.get("mode") or "step")
        mode: Literal["step", "macro"] = "macro" if raw_mode == "macro" else "step"

        raw_cp = str(caps.get("compute_profile") or "standard")
        compute_profile: ComputeProfile = (
            raw_cp if raw_cp in VALID_COMPUTE_PROFILES else "standard"  # type: ignore[assignment]
        )
        raw_mp = str(caps.get("memory_profile") or "low")
        memory_profile: MemoryProfile = (
            raw_mp if raw_mp in VALID_MEMORY_PROFILES else "low"  # type: ignore[assignment]
        )
        return cls(
            mode=mode,
            timing_sensitive=bool(caps.get("timing_sensitive", True)),
            compute_profile=compute_profile,
            memory_profile=memory_profile,
            prefers_isolated_process=bool(caps.get("prefers_isolated_process", False)),
        )

    @property
    def ram_floor_gib(self) -> float:
        return 1.0 if self.memory_profile == "high" else 0.0

    @property
    def allows_persistent_worker(self) -> bool:
        return (not self.prefers_isolated_process) and (self.memory_profile == "low")


@dataclass
class WorkUnit:
    """Atomic schedulable execution unit shared across single-suite and unified DAG runners."""

    unit_id: str
    group_key: str
    solver_id: str
    profile: str
    case_keys: list[str]
    req_cores: int
    est_ram_gib: float
    est_wall_s: float
    exclusive_rss: bool = False
    payload: Any = field(default=None)
    schedule_profile: ScheduleProfile = field(default_factory=ScheduleProfile)
    priority_boost: float = 0.0
    is_calibration: bool = False
    calibration_meta: dict[str, Any] = field(default_factory=dict)
    suite: str = ""


@dataclass
class WorkResult:
    """Outcome of executing a single WorkUnit."""

    unit: WorkUnit
    ok: bool
    elapsed_s: float
    pinned_cores: list[int]
    message: str
    data: Any = None
    stage_id: str = ""


@dataclass(frozen=True)
class CorePoolSpec:
    """Declarative specification for constructing a stage-local CorePoolAllocator."""

    target_slots: int
    allow_smt: bool = False
    homogeneous_ccd: Optional[int] = None
    reserve_control_cores: bool = True
    prefer_high_perf_for_workers: bool = True


@dataclass
class ExecutionStage:
    """An ordered execution phase with its own core pool topology and concurrency caps."""

    stage_id: str
    units: list[WorkUnit]
    pool_spec: CorePoolSpec
    max_ram_gib: float
    concurrency_caps: dict[ComputeProfile, int] = field(default_factory=dict)
    per_ccd_caps: dict[ComputeProfile, int] = field(default_factory=dict)
    exclusive_stage: bool = False
    latency_contaminated: bool = False
    notes: str = ""


@dataclass
class CalibrationSummary:
    """Summary of isolated 1P latency calibration and bit-identity checks."""

    policy_name: str
    calibrated_solvers: dict[str, dict[str, Any]] = field(default_factory=dict)
    bit_mismatches: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.bit_mismatches


CalibrationFactory = Callable[[str, list[WorkUnit], int, str], Optional[WorkUnit]]


@dataclass
class SuiteDagPlan:
    """Shared plan object returned by single-suite planners for standalone or unified DAG execution."""

    suite: str
    units: list[WorkUnit]
    execute_fn: Callable[..., tuple[bool, str, Any]]
    on_complete: Optional[Callable[[WorkResult, int, int], Optional[list[WorkUnit]]]] = None
    calibration_factory: Optional[CalibrationFactory] = None
    finalize_fn: Optional[Callable[[dict[str, dict[str, Any]], list[tuple[str, str]]], int]] = None
    meta: dict[str, Any] = field(default_factory=dict)


class ExecutionPolicy(ABC):
    """Pluggable scheduling policy shared by single-suite runners and unified DAG runner."""

    name: str = "base"
    description: str = ""

    def __init__(self, options: dict[str, str] | None = None) -> None:
        self.options: dict[str, str] = dict(options or {})

    def option_int(self, key: str, default: int, *, min_value: int | None = None) -> int:
        raw = self.options.get(key)
        if raw is None or raw == "":
            return default
        try:
            val = int(raw)
        except ValueError as exc:
            raise ValueError(f"Scheduler option '{key}' expects int, got '{raw}'") from exc
        if min_value is not None and val < min_value:
            raise ValueError(f"Scheduler option '{key}' must be >= {min_value}, got {val}")
        return val

    def option_bool(self, key: str, default: bool) -> bool:
        raw = self.options.get(key)
        if raw is None or raw == "":
            return default
        norm = raw.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"Scheduler option '{key}' expects bool, got '{raw}'")

    def option_str(self, key: str, default: str) -> str:
        raw = self.options.get(key)
        return default if (raw is None or raw == "") else raw.strip()

    @abstractmethod
    def plan_pools(
        self,
        units: list[WorkUnit],
        topo: "HostCpuTopology",
        *,
        max_cores: int | None = None,
        max_ram_gib: float = 14.0,
        homogeneous_ccd: int | None = None,
        enable_calibration: bool = True,
        calibration_factory: CalibrationFactory | None = None,
    ) -> list[ExecutionStage]:
        """Partition WorkUnits into ordered execution stages with distinct core pools."""

    def sort_key(self, unit: WorkUnit, stage: ExecutionStage) -> tuple[Any, ...]:
        """Width-first LPT with exclusive_rss lifted to t=0."""
        return (
            0 if unit.exclusive_rss else 1,
            -unit.priority_boost,
            -max(1, unit.req_cores),
            -unit.est_wall_s,
            -unit.est_ram_gib,
            unit.unit_id,
        )

    def can_dispatch(
        self,
        unit: WorkUnit,
        active_units: list[WorkUnit],
        core_pool: "CorePoolAllocator",
        stage: ExecutionStage,
        used_ram_gib: float,
        *,
        pending_units: list[WorkUnit] | None = None,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> bool:
        """Check exclusivity, RAM budget, and compute_profile concurrency caps."""
        if stage.exclusive_stage and active_units:
            return False
        if any(a.exclusive_rss for a in active_units):
            return False
        if unit.exclusive_rss and active_units:
            return False
        if active_units and (used_ram_gib + unit.est_ram_gib > stage.max_ram_gib + 1e-6):
            return False
        profile = unit.schedule_profile.compute_profile
        cap = stage.concurrency_caps.get(profile)
        if cap is not None:
            active_same = sum(
                max(1, a.req_cores)
                for a in active_units
                if a.schedule_profile.compute_profile == profile
            )
            if active_same + max(1, unit.req_cores) > cap:
                return False
        return True

    def allocate_cores(
        self,
        unit: WorkUnit,
        core_pool: "CorePoolAllocator",
        active_units: list[WorkUnit],
        stage: ExecutionStage,
        *,
        pending_units: list[WorkUnit] | None = None,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> list[int] | None:
        """Allocate cores honoring CCD alignment and optional per-CCD profile caps."""
        prefer_ccd = self._pick_preferred_ccd(
            unit, active_units, core_pool, stage, active_core_map=active_core_map
        )
        forbidden = self._forbidden_ccds(
            unit, active_units, core_pool, stage, active_core_map=active_core_map
        )
        return core_pool.try_allocate(
            unit.req_cores, prefer_ccd=prefer_ccd, forbidden_ccds=forbidden
        )

    def _pick_preferred_ccd(
        self,
        unit: WorkUnit,
        active_units: list[WorkUnit],
        core_pool: "CorePoolAllocator",
        stage: ExecutionStage,
        *,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> int | None:
        return None

    def _forbidden_ccds(
        self,
        unit: WorkUnit,
        active_units: list[WorkUnit],
        core_pool: "CorePoolAllocator",
        stage: ExecutionStage,
        *,
        active_core_map: dict[str, list[int]] | None = None,
    ) -> set[int] | None:
        profile = unit.schedule_profile.compute_profile
        per_ccd_cap = stage.per_ccd_caps.get(profile)
        if per_ccd_cap is None or active_core_map is None:
            return None
        forbidden: set[int] = set()
        req = max(1, unit.req_cores)
        for ccd_idx in range(len(core_pool.ccd_pools)):
            used_on_ccd = core_pool.active_ccd_cores_by_profile(
                active_units, active_core_map, ccd_idx
            ).get(profile, 0)
            if used_on_ccd + req > per_ccd_cap:
                forbidden.add(ccd_idx)
        return forbidden or None

    def post_calibrate(
        self,
        main_results: list[WorkResult],
        calib_results: list[WorkResult],
        report_meta_sink: dict[str, dict[str, Any]],
        *,
        stage_map: dict[str, ExecutionStage] | None = None,
    ) -> CalibrationSummary:
        """Attach scheduler metadata, isolated 1P calibration stats, and bit-identity checks."""
        return CalibrationSummary(policy_name=self.name, calibrated_solvers={})
