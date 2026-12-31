"""Host CPU topology detection and CCD-aware physical/SMT core pool allocator.

Preserves AMD `amd_pstate_prefcore_ranking` / ACPI CPPC `highest_perf` selection for
control cores and adds optional SMT sibling expansion (e.g., 24T = 16 primary physical
cores + 8 highest-prefcore SMT siblings) with strict physical-core isolation for multi-
thread tasks (`req_cores >= 2` never receives two siblings of the same physical core).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .base import CorePoolSpec, WorkUnit


def _parse_cpu_list(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            out.extend(range(int(a_s), int(b_s) + 1))
        else:
            out.append(int(part))
    return sorted(set(out))


def _read_cpu_prefcore_rank(cpu_dir: Path) -> int | None:
    """Read AMD pstate prefcore ranking or ACPI CPPC highest_perf for a CPU sysfs directory."""
    for rel in (
        "cpufreq/amd_pstate_prefcore_ranking",
        "amd_pstate_prefcore_ranking",
        "acpi_cppc/highest_perf",
    ):
        cand = cpu_dir / rel
        if not cand.is_file():
            continue
        try:
            raw = cand.read_text(encoding="utf-8", errors="ignore").strip()
            if raw:
                val = int(raw)
                if val > 0:
                    return val
        except (OSError, ValueError):
            continue
    return None


def format_core_list(cores: list[int]) -> str:
    return ",".join(str(c) for c in sorted(cores))


def pin_self_to_cores(cores: list[int]) -> bool:
    """Bind current Python scheduler process (and threads spawned afterwards) to control CPUs."""
    if not cores or not hasattr(os, "sched_setaffinity"):
        return False
    try:
        os.sched_setaffinity(0, set(cores))
        return True
    except OSError:
        return False


def resolve_effective_no_pin(
    requested_no_pin: bool,
    *,
    platform: Optional[str] = None,
    warn: bool = True,
    prefix: str = "[scheduler]",
) -> bool:
    """Automatically disable CPU core pinning on non-Linux platforms (e.g. macOS ARM64)."""
    if requested_no_pin:
        return True
    plat = platform if platform is not None else sys.platform
    if plat != "linux":
        if warn:
            print(
                f"{prefix} Non-Linux platform ({plat}) detected: automatically enabling --no-pin "
                "(skipping --pin-cores / --runner-pin-cores).",
                file=sys.stderr,
                flush=True,
            )
        return True
    return False


def _detect_darwin_physical_cores() -> Optional[int]:
    """Query macOS P-core physical count via sysctl (`hw.perflevel0.physicalcpu` -> `hw.physicalcpu`)."""
    for key in ("hw.perflevel0.physicalcpu", "hw.physicalcpu"):
        try:
            raw = subprocess.check_output(
                ["sysctl", "-n", key],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            ).strip()
            val = int(raw)
            if val > 0:
                return val
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


@dataclass(frozen=True)
class HostCpuTopology:
    """Physical cores grouped by L3/CCD domain, with optional SMT siblings & prefcore ranks."""

    ccds: list[list[int]]
    all_physical_cores: list[int]
    total_logical_cpus: int
    siblings_by_phys: dict[int, list[int]] = field(default_factory=dict)
    prefcore_ranking: dict[int, int] = field(default_factory=dict)

    @classmethod
    def detect(cls, sys_cpu_root: Path | None = None) -> "HostCpuTopology":
        sys_cpu = sys_cpu_root if sys_cpu_root is not None else Path("/sys/devices/system/cpu")
        physical_by_l3: dict[str, list[int]] = {}
        siblings_by_phys: dict[int, list[int]] = {}
        prefcore_ranking: dict[int, int] = {}
        seen_physical: set[int] = set()
        logical_count = os.cpu_count() or 1

        if sys_cpu.is_dir():
            cpu_dirs = sorted(
                (
                    p
                    for p in sys_cpu.iterdir()
                    if p.name.startswith("cpu") and p.name[3:].isdigit()
                ),
                key=lambda p: int(p.name[3:]),
            )
            for p in cpu_dirs:
                cid = int(p.name[3:])
                sib_file = p / "topology/thread_siblings_list"
                sibs = [cid]
                if sib_file.is_file():
                    raw = sib_file.read_text(encoding="utf-8", errors="ignore").strip()
                    parsed_sibs = _parse_cpu_list(raw)
                    if parsed_sibs:
                        sibs = parsed_sibs
                    first_sib = sibs[0]
                    if first_sib != cid:
                        continue
                if cid in seen_physical:
                    continue
                seen_physical.add(cid)
                siblings_by_phys[cid] = sibs

                rank = _read_cpu_prefcore_rank(p)
                if rank is not None:
                    prefcore_ranking[cid] = rank

                l3_file = p / "cache/index3/shared_cpu_list"
                if l3_file.is_file():
                    l3_key = l3_file.read_text(encoding="utf-8", errors="ignore").strip()
                else:
                    l3_key = "ccd0"
                physical_by_l3.setdefault(l3_key, []).append(cid)

        if not seen_physical:
            darwin_phys = _detect_darwin_physical_cores() if sys.platform == "darwin" else None
            n_phys = darwin_phys if (darwin_phys is not None and darwin_phys > 0) else max(1, logical_count // 2)
            phys = list(range(n_phys))
            return cls(
                ccds=[phys],
                all_physical_cores=phys,
                total_logical_cpus=max(logical_count, n_phys),
                siblings_by_phys={c: [c] for c in phys},
                prefcore_ranking={},
            )

        ccds = sorted((sorted(cores) for cores in physical_by_l3.values()), key=lambda xs: xs[0])
        all_phys = sorted(seen_physical)
        return cls(
            ccds=ccds,
            all_physical_cores=all_phys,
            total_logical_cpus=logical_count,
            siblings_by_phys=siblings_by_phys,
            prefcore_ranking=prefcore_ranking,
        )

    def highest_prefcore_core(self, ccd_idx: int = 0) -> int:
        """Return the highest-prefcore physical core on `ccd_idx` (tie-break: lowest core ID)."""
        if self.ccds and 0 <= ccd_idx < len(self.ccds) and self.ccds[ccd_idx]:
            cand = self.ccds[ccd_idx]
        else:
            cand = self.all_physical_cores
        if not cand:
            return 0
        if self.prefcore_ranking and all(c in self.prefcore_ranking for c in cand):
            return sorted(cand, key=lambda c: (-self.prefcore_ranking[c], c))[0]
        return cand[0]


def default_safe_max_cores(topo: HostCpuTopology | None = None) -> int:
    """Default interactive physical-core budget: 12 on 16-core dual-CCD hosts."""
    t = topo or HostCpuTopology.detect()
    n_phys = len(t.all_physical_cores)
    if n_phys >= 16:
        return 12
    if n_phys >= 8:
        return max(4, n_phys - 2)
    return max(1, n_phys - 1)


def _keep_highest_prefcore(cores: list[int], keep_count: int, ranking: dict[int, int]) -> list[int]:
    """Return `keep_count` highest-prefcore cores (lowest-ranked dropped to control plane)."""
    if keep_count <= 0:
        return []
    if keep_count >= len(cores):
        return sorted(cores)
    by_rank_asc = sorted(cores, key=lambda c: (ranking[c], c))
    dropped = set(by_rank_asc[: len(cores) - keep_count])
    return sorted(c for c in cores if c not in dropped)


class CorePoolAllocator:
    """CCD-aware core allocator supporting strict physical mode and controlled SMT mode.

    Physical mode (`allow_smt=False`):
      Strictly zero SMT siblings. Preserves prefcore-guided control core selection so high-
      boost cores remain in the worker pool while keeping aligned 8-core CCD blocks on
      asymmetric budgets (14P/15P) and symmetric 6+6 on 12P.

    SMT mode (`allow_smt=True`, e.g., `max_cores=24` on 16C/32T):
      Starts with physical primary cores (up to `len(topo.all_physical_cores)`), then adds
      `target - n_phys` SMT sibling threads evenly across CCDs from the highest-prefcore
      physical cores. Allocation follows two strict tiers:
        1) Always allocate free physical primary cores first;
        2) Fall back to SMT siblings only when insufficient physical primary cores are free;
        3) For `req_cores >= 2`, strictly forbid allocating two SMT siblings belonging to
           the same physical core to one task.
    """

    def __init__(
        self,
        max_cores: int | None = None,
        topo: HostCpuTopology | None = None,
        homogeneous_ccd: int | None = None,
        *,
        allow_smt: bool = False,
        reserve_control_cores: bool = True,
        prefer_high_perf_for_workers: bool = True,
    ) -> None:
        self.topo = topo or HostCpuTopology.detect()
        self.homogeneous_ccd = homogeneous_ccd
        self.allow_smt = bool(allow_smt)
        self.reserve_control_cores = bool(reserve_control_cores)
        self.prefer_high_perf_for_workers = bool(prefer_high_perf_for_workers)

        n_phys = len(self.topo.all_physical_cores)
        requested = max_cores if max_cores is not None else default_safe_max_cores(self.topo)
        requested = max(1, requested)

        if self.allow_smt:
            phys_budget = min(requested, n_phys)
            if self.reserve_control_cores and phys_budget == n_phys and n_phys > 1 and requested < n_phys:
                phys_budget = n_phys - 1
            smt_extra = max(0, requested - phys_budget)
        else:
            phys_budget = min(requested, n_phys)
            smt_extra = 0

        ranking = self.topo.prefcore_ranking
        has_prefcore = (
            self.prefer_high_perf_for_workers
            and bool(ranking)
            and all(c in ranking for c in self.topo.all_physical_cores)
        )

        ccd_pools: list[list[int]] = []
        if len(self.topo.ccds) == 2 and len(self.topo.ccds[0]) == 8 and len(self.topo.ccds[1]) == 8:
            c0, c1 = self.topo.ccds[0], self.topo.ccds[1]
            if phys_budget == 16:
                ccd_pools = [list(c0), list(c1)]
            elif has_prefcore:
                if phys_budget == 12:
                    ccd_pools = [
                        _keep_highest_prefcore(c0, 6, ranking),
                        _keep_highest_prefcore(c1, 6, ranking),
                    ]
                elif phys_budget == 14:
                    c0_low2 = sum(sorted(ranking[c] for c in c0)[:2])
                    c1_low2 = sum(sorted(ranking[c] for c in c1)[:2])
                    if c1_low2 <= c0_low2:
                        ccd_pools = [list(c0), _keep_highest_prefcore(c1, 6, ranking)]
                    else:
                        ccd_pools = [_keep_highest_prefcore(c0, 6, ranking), list(c1)]
                elif phys_budget == 15:
                    c0_min = min(ranking[c] for c in c0)
                    c1_min = min(ranking[c] for c in c1)
                    if c1_min <= c0_min:
                        ccd_pools = [list(c0), _keep_highest_prefcore(c1, 7, ranking)]
                    else:
                        ccd_pools = [_keep_highest_prefcore(c0, 7, ranking), list(c1)]
                else:
                    half_hi = min(8, (phys_budget + 1) // 2)
                    half_lo = phys_budget - half_hi
                    c0_avg = sum(ranking[c] for c in c0) / len(c0)
                    c1_avg = sum(ranking[c] for c in c1) / len(c1)
                    if c0_avg >= c1_avg:
                        ccd_pools = [
                            _keep_highest_prefcore(c0, half_hi, ranking),
                            _keep_highest_prefcore(c1, half_lo, ranking),
                        ]
                    else:
                        ccd_pools = [
                            _keep_highest_prefcore(c0, half_lo, ranking),
                            _keep_highest_prefcore(c1, half_hi, ranking),
                        ]
            else:
                if phys_budget == 12:
                    ccd_pools = [c0[2:8], c1[0:6]]
                elif phys_budget == 14:
                    ccd_pools = [c0[2:8], c1[0:8]]
                elif phys_budget == 15:
                    ccd_pools = [c0[1:8], c1[0:8]]
                else:
                    half1 = min(8, (phys_budget + 1) // 2)
                    half0 = min(7, phys_budget - half1)
                    start0 = max(1, 8 - half0)
                    ccd_pools = [c0[start0:8], c1[0:half1]]
        else:
            if has_prefcore and len(self.topo.ccds) > 0:
                all_ranked = sorted(
                    self.topo.all_physical_cores,
                    key=lambda c: (-ranking[c], c),
                )
                chosen_set = set(all_ranked[:phys_budget])
                ccd_pools = [sorted(c for c in ccd if c in chosen_set) for ccd in self.topo.ccds]
            else:
                rem = phys_budget
                for ccd in self.topo.ccds:
                    if rem <= 0:
                        ccd_pools.append([])
                        continue
                    take = min(len(ccd), rem)
                    ccd_pools.append(ccd[:take])
                    rem -= take

        if homogeneous_ccd is not None and 0 <= homogeneous_ccd < len(ccd_pools):
            ccd_pools = [
                pool if idx == homogeneous_ccd else []
                for idx, pool in enumerate(ccd_pools)
            ]

        # Build SMT sibling pools (only when allow_smt=True and smt_extra > 0)
        smt_ccd_pools: list[list[int]] = [[] for _ in ccd_pools]
        if self.allow_smt and smt_extra > 0:
            active_ccd_indices = [i for i, p in enumerate(ccd_pools) if p]
            if active_ccd_indices:
                # Candidate SMT siblings per CCD, ordered by highest prefcore first
                cands_by_ccd: dict[int, list[int]] = {}
                for idx in active_ccd_indices:
                    phys_ordered = sorted(
                        ccd_pools[idx],
                        key=lambda c: (-ranking.get(c, 0), c),
                    )
                    sibs_for_ccd: list[int] = []
                    for phys in phys_ordered:
                        sibs = self.topo.siblings_by_phys.get(phys) or [phys]
                        for s in sibs[1:]:
                            sibs_for_ccd.append(s)
                    cands_by_ccd[idx] = sibs_for_ccd

                # Round-robin across CCDs so SMT threads distribute evenly (e.g. 4 + 4 for 24T)
                remaining_smt = smt_extra
                while remaining_smt > 0:
                    progressed = False
                    for idx in active_ccd_indices:
                        if remaining_smt <= 0:
                            break
                        if cands_by_ccd[idx]:
                            smt_ccd_pools[idx].append(cands_by_ccd[idx].pop(0))
                            remaining_smt -= 1
                            progressed = True
                    if not progressed:
                        break
                for idx in active_ccd_indices:
                    smt_ccd_pools[idx].sort()

        self.ccd_pools: list[list[int]] = ccd_pools
        self.smt_ccd_pools: list[list[int]] = smt_ccd_pools
        self.primary_cores: list[int] = sorted(c for p in ccd_pools for c in p)
        self.smt_cores: list[int] = sorted(c for p in smt_ccd_pools for c in p)
        self.managed_cores: list[int] = sorted(self.primary_cores + self.smt_cores)

        # Lookup maps for O(1) physical-core & CCD resolution
        self._cpu_to_phys: dict[int, int] = {}
        self._cpu_to_ccd: dict[int, int] = {}
        for ccd_idx, phys_list in enumerate(self.topo.ccds):
            for phys in phys_list:
                sibs = self.topo.siblings_by_phys.get(phys) or [phys]
                for cpu in sibs:
                    self._cpu_to_phys[cpu] = phys
                    self._cpu_to_ccd[cpu] = ccd_idx
        self._smt_set: frozenset[int] = frozenset(self.smt_cores)

        managed_phys = {self._cpu_to_phys.get(c, c) for c in self.managed_cores}
        self.control_cores: list[int] = [
            c for c in self.topo.all_physical_cores if c not in managed_phys
        ]
        self.control_logical_cpus: list[int] = sorted(
            {
                sib
                for phys in self.control_cores
                for sib in (self.topo.siblings_by_phys.get(phys) or [phys])
            }
        )
        self._busy: set[int] = set()
        self._lock = threading.Lock()
        self.allocation_rejections: int = 0

    @classmethod
    def from_spec(
        cls,
        spec: "CorePoolSpec",
        topo: HostCpuTopology | None = None,
    ) -> "CorePoolAllocator":
        return cls(
            max_cores=spec.target_slots,
            topo=topo,
            homogeneous_ccd=spec.homogeneous_ccd,
            allow_smt=spec.allow_smt,
            reserve_control_cores=spec.reserve_control_cores,
            prefer_high_perf_for_workers=spec.prefer_high_perf_for_workers,
        )

    @property
    def capacity(self) -> int:
        return len(self.managed_cores)

    @property
    def primary_capacity(self) -> int:
        return len(self.primary_cores)

    def phys_of_core(self, cpu_id: int) -> int:
        return self._cpu_to_phys.get(cpu_id, cpu_id)

    def ccd_of_core(self, cpu_id: int) -> int:
        return self._cpu_to_ccd.get(cpu_id, 0)

    def is_smt_sibling(self, cpu_id: int) -> bool:
        return cpu_id in self._smt_set

    def highest_prefcore_core(self, ccd_idx: int = 0) -> int:
        if 0 <= ccd_idx < len(self.ccd_pools) and self.ccd_pools[ccd_idx]:
            cand = self.ccd_pools[ccd_idx]
        else:
            cand = self.primary_cores or self.managed_cores
        ranking = self.topo.prefcore_ranking
        if ranking and all(c in ranking for c in cand):
            return sorted(cand, key=lambda c: (-ranking[c], c))[0]
        return cand[0] if cand else 0

    @staticmethod
    def active_cores_by_profile(active_units: list["WorkUnit"]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for u in active_units:
            prof = u.schedule_profile.compute_profile
            counts[prof] = counts.get(prof, 0) + max(1, u.req_cores)
        return counts

    def active_ccd_cores_by_profile(
        self,
        active_units: list["WorkUnit"],
        active_core_map: dict[str, list[int]],
        ccd_idx: int,
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        for u in active_units:
            cores = active_core_map.get(u.unit_id) or []
            on_ccd = sum(1 for c in cores if self.ccd_of_core(c) == ccd_idx)
            if on_ccd > 0:
                prof = u.schedule_profile.compute_profile
                counts[prof] = counts.get(prof, 0) + on_ccd
        return counts

    def _ordered_ccds(
        self,
        req: int,
        prefer_ccd: int | None,
        forbidden_ccds: set[int] | None,
    ) -> list[int]:
        n_ccds = len(self.ccd_pools)
        forb = forbidden_ccds or set()
        if prefer_ccd is not None and 0 <= prefer_ccd < n_ccds:
            order = [prefer_ccd] + [i for i in range(n_ccds) if i != prefer_ccd]
        elif req == 1:
            order = sorted(
                range(n_ccds),
                key=lambda i: (len(self.ccd_pools[i]) % 2 == 0, len(self.ccd_pools[i]), i),
            )
        else:
            order = sorted(
                range(n_ccds),
                key=lambda i: (-len(self.ccd_pools[i]), -i),
            )
        return [i for i in order if i not in forb]

    def _try_allocate_primary_locked(self, req: int, ccd_order: list[int]) -> list[int] | None:
        if req == 1:
            for idx in ccd_order:
                pool = self.ccd_pools[idx]
                if not pool:
                    continue
                if len(pool) % 2 == 1 and pool[0] % 2 == 1 and pool[0] not in self._busy:
                    self._busy.add(pool[0])
                    return [pool[0]]
                for c in reversed(pool):
                    if c not in self._busy:
                        self._busy.add(c)
                        return [c]
            return None

        # Pass 1: req-aligned contiguous same-CCD block
        if req in (2, 4):
            for idx in ccd_order:
                pool = self.ccd_pools[idx]
                for i in range(0, len(pool) - req + 1):
                    start_c = pool[i]
                    if start_c % req != 0:
                        continue
                    cand = pool[i : i + req]
                    if cand[-1] - cand[0] == req - 1 and all(c not in self._busy for c in cand):
                        self._busy.update(cand)
                        return list(cand)

        # Pass 2: any contiguous same-CCD block (left-to-right)
        for idx in ccd_order:
            pool = self.ccd_pools[idx]
            free_run: list[int] = []
            for c in pool:
                if c not in self._busy:
                    free_run.append(c)
                    if len(free_run) == req:
                        self._busy.update(free_run)
                        return list(free_run)
                else:
                    free_run.clear()

        # Pass 3: non-contiguous free primary cores within a single CCD
        for idx in ccd_order:
            free_in_ccd = [c for c in self.ccd_pools[idx] if c not in self._busy]
            if len(free_in_ccd) >= req:
                chosen = free_in_ccd[:req]
                self._busy.update(chosen)
                return chosen

        # Pass 4: last resort when req > largest eligible single CCD size
        eligible_pools = [self.ccd_pools[i] for i in ccd_order]
        if eligible_pools and all(len(p) < req for p in eligible_pools):
            all_free = [c for p in eligible_pools for c in p if c not in self._busy]
            if len(all_free) >= req:
                chosen = all_free[:req]
                self._busy.update(chosen)
                return chosen

        return None

    def _try_allocate_with_smt_locked(self, req: int, ccd_order: list[int]) -> list[int] | None:
        """Tier 2 allocation using SMT siblings (strictly zero same-phys sibling pairs for req>=2)."""
        if not self.allow_smt or not self.smt_cores:
            return None

        if req == 1:
            # Prefer CCD with more free SMT threads (or prefer_ccd order)
            for idx in ccd_order:
                for c in self.smt_ccd_pools[idx]:
                    if c not in self._busy:
                        self._busy.add(c)
                        return [c]
            return None

        # For req >= 2: within a single CCD first, combine free primary cores + free SMT siblings
        # while strictly ensuring every logical CPU maps to a distinct physical core!
        for idx in ccd_order:
            chosen: list[int] = []
            used_phys: set[int] = set()
            for c in self.ccd_pools[idx]:
                if c not in self._busy:
                    p = self.phys_of_core(c)
                    if p not in used_phys:
                        chosen.append(c)
                        used_phys.add(p)
                        if len(chosen) == req:
                            break
            if len(chosen) < req:
                for c in self.smt_ccd_pools[idx]:
                    if c not in self._busy:
                        p = self.phys_of_core(c)
                        if p not in used_phys:
                            chosen.append(c)
                            used_phys.add(p)
                            if len(chosen) == req:
                                break
            if len(chosen) == req:
                self._busy.update(chosen)
                return chosen

        # Cross-CCD fallback only if no single CCD has enough distinct physical slots
        chosen = []
        used_phys = set()
        for idx in ccd_order:
            for c in self.ccd_pools[idx]:
                if c not in self._busy:
                    p = self.phys_of_core(c)
                    if p not in used_phys:
                        chosen.append(c)
                        used_phys.add(p)
                        if len(chosen) == req:
                            self._busy.update(chosen)
                            return chosen
        for idx in ccd_order:
            for c in self.smt_ccd_pools[idx]:
                if c not in self._busy:
                    p = self.phys_of_core(c)
                    if p not in used_phys:
                        chosen.append(c)
                        used_phys.add(p)
                        if len(chosen) == req:
                            self._busy.update(chosen)
                            return chosen

        return None

    def try_allocate(
        self,
        req_cores: int,
        prefer_ccd: int | None = None,
        forbidden_ccds: set[int] | None = None,
    ) -> list[int] | None:
        req = max(1, req_cores)
        with self._lock:
            ccd_order = self._ordered_ccds(req, prefer_ccd, forbidden_ccds)
            if not ccd_order:
                self.allocation_rejections += 1
                return None

            # Tier 1: primary physical cores strictly first
            res = self._try_allocate_primary_locked(req, ccd_order)
            if res is not None:
                return res

            # Tier 2: SMT siblings (if enabled), enforcing distinct physical cores for req >= 2
            res = self._try_allocate_with_smt_locked(req, ccd_order)
            if res is not None:
                return res

            # Count true fragmentation rejections: enough total free slots in eligible CCDs,
            # yet unable to form a valid allocation (e.g. CCD fragmentation or sibling conflict).
            eligible_free = sum(
                1
                for i in ccd_order
                for c in (self.ccd_pools[i] + self.smt_ccd_pools[i])
                if c not in self._busy
            )
            if eligible_free >= req:
                self.allocation_rejections += 1
            return None

    def try_allocate_exclusive_calibration(self, req_cores: int = 1, ccd_idx: int = 0) -> list[int] | None:
        """Allocate top-prefcore physical cores on `ccd_idx` only when entire pool is idle."""
        req = max(1, req_cores)
        with self._lock:
            if self._busy:
                return None
            pool = (
                list(self.ccd_pools[ccd_idx])
                if (0 <= ccd_idx < len(self.ccd_pools) and self.ccd_pools[ccd_idx])
                else list(self.primary_cores)
            )
            ranking = self.topo.prefcore_ranking
            if ranking:
                pool.sort(key=lambda c: (-ranking.get(c, 0), c))
            chosen = pool[: min(req, len(pool))]
            if not chosen:
                return None
            self._busy.update(chosen)
            return sorted(chosen)

    def release(self, cores: list[int]) -> None:
        with self._lock:
            for c in cores:
                self._busy.discard(c)

    def force_allocate_up_to(self, req_cores: int) -> list[int]:
        """Deadlock-guard allocation when req_cores > pool capacity (distinct physical cores)."""
        with self._lock:
            take = max(1, min(req_cores, len(self.primary_cores) or len(self.managed_cores)))
            source = self.primary_cores if self.primary_cores else self.managed_cores
            cores = list(source[:take])
            self._busy.update(cores)
            return cores
