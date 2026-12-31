#!/usr/bin/env python3
"""
Shared L1/L2/L3 performance scheduling and content-addressable case cache for
craft-solver-bench (used by run_cosmic_sweep_suite.py and run_benchmark_suite.py).

Layers implemented:
  - L1: Case/shard-level LPT (Longest Processing Time) global scheduler without rigid Wave barriers.
  - L2: CCD-aware physical-core bitmap allocator (no SMT siblings; 9950X3D2 default 12 cores
        CCD0=[2..7] + CCD1=[8..13], reserving 0,1,14,15; overnight 14 cores; atomic same-CCD
        2T/4T allocation; dynamic CraftZero RAM & thread sizing by ssh charges).
  - L3: Content-addressable per-case SHA-256 cache under
        `results/.case_cache/<suite_kind>/<solver_id>/<hash[0..2]>/<hash>.json`
        with atomic `.tmp.<pid>` + `os.replace()` writes and `--prune-cache-days`.
"""

from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

BASE = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
CACHE_FORMAT_VERSION = "bench-case-cache-2026-12-v2"
MACRO_CACHE_FORMAT_VERSION = "bench-macro-solve-cache-2026-12-v1"
DEFAULT_CACHE_ROOT = BASE / "results/.case_cache"
DEFAULT_INTERACTIVE_RAM_GIB = 14.0
DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB = 6144
DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB = 5120

# -----------------------------------------------------------------------------
# L2: Host CPU Topology Detection & CCD-Aware CorePoolAllocator
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class HostCpuTopology:
    """Physical cores grouped by L3/CCD domain (SMT siblings strictly excluded)."""

    ccds: list[list[int]]
    all_physical_cores: list[int]
    total_logical_cpus: int
    siblings_by_phys: dict[int, list[int]] = field(default_factory=dict)
    prefcore_ranking: dict[int, int] = field(default_factory=dict)

    @classmethod
    def detect(cls) -> "HostCpuTopology":
        sys_cpu = Path("/sys/devices/system/cpu")
        physical_by_l3: dict[str, list[int]] = {}
        siblings_by_phys: dict[int, list[int]] = {}
        prefcore_ranking: dict[int, int] = {}
        seen_physical: set[int] = set()
        logical_count = os.cpu_count() or 1

        if sys_cpu.is_dir():
            cpu_dirs = sorted(
                (p for p in sys_cpu.iterdir() if p.name.startswith("cpu") and p.name[3:].isdigit()),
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
                        # Skip SMT sibling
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
            phys = list(range(max(1, logical_count // 2)))
            return cls(
                ccds=[phys],
                all_physical_cores=phys,
                total_logical_cpus=logical_count,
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


def default_safe_max_cores(topo: HostCpuTopology | None = None) -> int:
    """Default interactive physical-core budget: 12 on 16-core dual-CCD 9950X3D2."""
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
    # Drop lowest ranking first (tie-break: lower core id dropped first to spare high-end alignment).
    by_rank_asc = sorted(cores, key=lambda c: (ranking[c], c))
    dropped = set(by_rank_asc[: len(cores) - keep_count])
    return sorted(c for c in cores if c not in dropped)


class CorePoolAllocator:
    """CCD-aware exclusive physical-core allocator (strictly zero SMT siblings).

    When `amd_pstate_prefcore_ranking` / `acpi_cppc/highest_perf` is available in sysfs,
    control cores are selected from the lowest-ranked physical cores while preserving
    full 8-core 4T/2T CCD alignment on asymmetric 14P/15P budgets and returning top-ranked
    cores (e.g. cpu1=236 on 9950X3D2) to the solver pool. When prefcore telemetry is absent,
    falls back to the legacy core ordering:
      - 12P: CCD0=[2..7], CCD1=[8..13], control=[0,1,14,15]
      - 14P: CCD0=[2..7], CCD1=[8..15], control=[0,1]
      - 15P: CCD0=[1..7], CCD1=[8..15], control=[0]
      - 16P: CCD0=[0..7], CCD1=[8..15], control=[]
    Opposite-ends packing: 4T/2T prefer the largest CCD pool left-to-right aligned; 1T fills
    the smaller/odd CCD pool first from the opposite end.
    """

    def __init__(
        self,
        max_cores: int | None = None,
        topo: HostCpuTopology | None = None,
        homogeneous_ccd: int | None = None,
    ) -> None:
        self.topo = topo or HostCpuTopology.detect()
        self.homogeneous_ccd = homogeneous_ccd
        budget = max_cores if max_cores is not None else default_safe_max_cores(self.topo)
        budget = max(1, min(budget, len(self.topo.all_physical_cores)))

        ranking = self.topo.prefcore_ranking
        has_prefcore = bool(ranking) and all(c in ranking for c in self.topo.all_physical_cores)

        ccd_pools: list[list[int]] = []
        if len(self.topo.ccds) == 2 and len(self.topo.ccds[0]) == 8 and len(self.topo.ccds[1]) == 8:
            c0, c1 = self.topo.ccds[0], self.topo.ccds[1]
            if budget == 16:
                ccd_pools = [list(c0), list(c1)]
            elif has_prefcore:
                if budget == 12:
                    # Symmetric 6+6 preserves balanced 96 MiB L3 pressure per CCD while dropping
                    # the 2 lowest-ranked cores per CCD to control_cores.
                    ccd_pools = [
                        _keep_highest_prefcore(c0, 6, ranking),
                        _keep_highest_prefcore(c1, 6, ranking),
                    ]
                elif budget == 14:
                    # Asymmetric 8+6: keep all 2 control cores on the same weaker CCD so the
                    # stronger CCD retains a complete 8-core (2x4T / 4x2T) aligned block.
                    c0_low2 = sum(sorted(ranking[c] for c in c0)[:2])
                    c1_low2 = sum(sorted(ranking[c] for c in c1)[:2])
                    if c1_low2 <= c0_low2:
                        ccd_pools = [list(c0), _keep_highest_prefcore(c1, 6, ranking)]
                    else:
                        ccd_pools = [_keep_highest_prefcore(c0, 6, ranking), list(c1)]
                elif budget == 15:
                    # Asymmetric 8+7: drop the single lowest-ranked core globally so the other
                    # CCD retains a complete 8-core (2x4T / 4x2T) aligned block.
                    c0_min = min(ranking[c] for c in c0)
                    c1_min = min(ranking[c] for c in c1)
                    if c1_min <= c0_min:
                        ccd_pools = [list(c0), _keep_highest_prefcore(c1, 7, ranking)]
                    else:
                        ccd_pools = [_keep_highest_prefcore(c0, 7, ranking), list(c1)]
                else:
                    half_hi = min(8, (budget + 1) // 2)
                    half_lo = budget - half_hi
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
                if budget == 12:
                    ccd_pools = [c0[2:8], c1[0:6]]  # [2..7] + [8..13], reserving 0,1,14,15
                elif budget == 14:
                    ccd_pools = [c0[2:8], c1[0:8]]  # 6+8 asymmetric: [2..7] + [8..15], reserving 0,1
                elif budget == 15:
                    ccd_pools = [c0[1:8], c1[0:8]]  # 7+8 asymmetric: [1..7] + [8..15], reserving 0
                else:
                    # For any other budget < 16, prefer CCD1 and high-end of CCD0, never assigning core 0.
                    half1 = min(8, (budget + 1) // 2)
                    half0 = min(7, budget - half1)
                    start0 = max(1, 8 - half0)
                    ccd_pools = [c0[start0:8], c1[0:half1]]
        else:
            if has_prefcore and len(self.topo.ccds) > 0:
                # Select top `budget` cores globally by prefcore while grouping by CCD.
                all_ranked = sorted(
                    self.topo.all_physical_cores,
                    key=lambda c: (-ranking[c], c),
                )
                chosen_set = set(all_ranked[:budget])
                ccd_pools = [sorted(c for c in ccd if c in chosen_set) for ccd in self.topo.ccds]
            else:
                rem = budget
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

        self.ccd_pools: list[list[int]] = ccd_pools
        self.managed_cores: list[int] = sorted(c for p in ccd_pools for c in p)
        managed_set = set(self.managed_cores)
        self.control_cores: list[int] = [c for c in self.topo.all_physical_cores if c not in managed_set]
        # Control physical cores plus their SMT siblings: 100% disjoint from solver physical cores & SMT siblings.
        self.control_logical_cpus: list[int] = sorted(
            {
                sib
                for phys in self.control_cores
                for sib in (self.topo.siblings_by_phys.get(phys) or [phys])
            }
        )
        self._busy: set[int] = set()
        self._lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return len(self.managed_cores)

    def try_allocate(self, req_cores: int, prefer_ccd: int | None = None) -> list[int] | None:
        req = max(1, req_cores)
        with self._lock:
            n_ccds = len(self.ccd_pools)
            if prefer_ccd is not None and 0 <= prefer_ccd < n_ccds:
                ccd_order = [prefer_ccd] + [i for i in range(n_ccds) if i != prefer_ccd]
            elif req == 1:
                # 1T opposite-ends packing: fill odd-sized or smaller CCD first so any complete
                # 8-core CCD stays intact for 4T/2T slots.
                ccd_order = sorted(
                    range(n_ccds),
                    key=lambda i: (len(self.ccd_pools[i]) % 2 == 0, len(self.ccd_pools[i]), i),
                )
            else:
                # 2T/4T prefer the largest CCD pool (e.g. intact 8-core CCD) first, opposite from 1T.
                ccd_order = sorted(
                    range(n_ccds),
                    key=lambda i: (-len(self.ccd_pools[i]), -i),
                )

            if req == 1:
                for idx in ccd_order:
                    pool = self.ccd_pools[idx]
                    if not pool:
                        continue
                    # Consume odd-aligned leading orphan core first (e.g. core 1 in 15P [1..7])
                    if len(pool) % 2 == 1 and pool[0] % 2 == 1 and pool[0] not in self._busy:
                        self._busy.add(pool[0])
                        return [pool[0]]
                    for c in reversed(pool):
                        if c not in self._busy:
                            self._busy.add(c)
                            return [c]
                return None

            # Pass 1: req-aligned contiguous same-CCD block (e.g. [8..11], [12..15], [4..7] for 4T;
            # [8,9],[10,11],[12,13],[14,15],[2,3],[4,5],[6,7] for 2T)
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

            # Pass 3: non-contiguous free cores within a single CCD
            for idx in ccd_order:
                free_in_ccd = [c for c in self.ccd_pools[idx] if c not in self._busy]
                if len(free_in_ccd) >= req:
                    chosen = free_in_ccd[:req]
                    self._busy.update(chosen)
                    return chosen

            # Pass 4: last resort when req > largest single CCD size (e.g. small host)
            if all(len(p) < req for p in self.ccd_pools):
                all_free = [c for c in self.managed_cores if c not in self._busy]
                if len(all_free) >= req:
                    chosen = all_free[:req]
                    self._busy.update(chosen)
                    return chosen

            return None

    def release(self, cores: list[int]) -> None:
        with self._lock:
            for c in cores:
                self._busy.discard(c)

    def force_allocate_up_to(self, req_cores: int) -> list[int]:
        """Deadlock-guard allocation (acquires lock cleanly) when req_cores > pool capacity."""
        with self._lock:
            take = max(1, min(req_cores, len(self.managed_cores)))
            cores = list(self.managed_cores[:take])
            self._busy.update(cores)
            return cores


# -----------------------------------------------------------------------------
# Dynamic CraftZero RAM & Thread Sizing by ssh charges
# -----------------------------------------------------------------------------


def estimate_craftzero_case_ram_gib(ssh_charges: int, solver_id: str = "") -> float:
    if not solver_id or "-v2-" in solver_id:
        return 0.30
    if ssh_charges <= 0:
        return 0.7
    if ssh_charges == 1:
        return 1.7
    if ssh_charges == 2:
        return 2.6
    if ssh_charges <= 4:
        return 3.6
    return 4.8


def estimate_craftzero_case_threads(ssh_charges: int, max_cores: int, solver_id: str = "") -> int:
    if not solver_id or "-v2-" in solver_id:
        return 1
    if ssh_charges >= 3:
        return max(1, min(4, max_cores))
    return max(1, min(2, max_cores))


def estimate_craftzero_oracle_prep_sec(ssh_charges: int, solver_id: str = "") -> float:
    if not solver_id or "-v2-" in solver_id:
        return 0.1
    return {0: 2.5, 1: 10.0, 2: 22.0, 3: 30.0, 4: 36.0, 5: 43.0}.get(ssh_charges, 49.0)


# -----------------------------------------------------------------------------
# L3: Content-Addressable Case Cache
# -----------------------------------------------------------------------------


class ContentHasher:
    """Memoized file / directory / adapter-tree SHA-256 digest helper."""

    def __init__(self, base_dir: Path = BASE) -> None:
        self.base_dir = base_dir
        self._file_cache: dict[str, str] = {}
        self._tree_cache: dict[str, str] = {}
        self._sim_fp_cache: dict[str, str] = {}
        self._lock = threading.Lock()

    def sim_fingerprint(self, runner_bin: Path) -> str:
        """Query compile-time simulation-core fingerprint via `bench-runner --sim-fingerprint`.

        Replaces coarse full-binary SHA-256 so non-simulation changes (proc_monitor, dp,
        worker_loop, CLI logging) do not invalidate L3 caches. Falls back to `sha256_file`
        only if the binary lacks `--sim-fingerprint`.
        """
        if not runner_bin.is_file():
            return "dry-run-no-runner"
        resolved = str(runner_bin.resolve())
        with self._lock:
            cached = self._sim_fp_cache.get(resolved)
            if cached is not None:
                return cached
        digest: str | None = None
        try:
            proc = subprocess.run(
                [str(runner_bin), "--sim-fingerprint"],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            if proc.returncode == 0:
                cand = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
                if len(cand) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in cand):
                    digest = f"sim-fp:{cand.lower()}"
        except (OSError, subprocess.SubprocessError):
            digest = None
        if digest is None:
            digest = self.sha256_file(runner_bin)
        with self._lock:
            self._sim_fp_cache[resolved] = digest
        return digest

    def sha256_file(self, path: Path) -> str:
        resolved = str(path.resolve())
        with self._lock:
            cached = self._file_cache.get(resolved)
            if cached is not None:
                return cached
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
        with self._lock:
            self._file_cache[resolved] = digest
        return digest

    _SKIP_DIRS = frozenset({"target", "bin", "obj", "__pycache__", ".git", ".venv", "node_modules"})

    def sha256_tree(self, paths: list[Path]) -> str:
        key = "|".join(str(p.resolve()) for p in paths)
        with self._lock:
            cached = self._tree_cache.get(key)
            if cached is not None:
                return cached

        files: list[Path] = []
        skip_dirs = self._SKIP_DIRS
        for p in paths:
            if p.is_file():
                files.append(p)
            elif p.is_dir():
                for root, dirnames, filenames in os.walk(p):
                    dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
                    root_path = Path(root)
                    for fname in sorted(filenames):
                        fpath = root_path / fname
                        if fpath.is_file():
                            files.append(fpath)

        h = hashlib.sha256()
        for f in sorted(set(files), key=lambda x: str(x)):
            try:
                rel = str(f.resolve().relative_to(self.base_dir.resolve()))
            except ValueError:
                rel = f.name
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(self.sha256_file(f).encode("ascii"))
            h.update(b"\n")
        digest = h.hexdigest()
        with self._lock:
            self._tree_cache[key] = digest
        return digest

    def fingerprint_solver_cmd(self, solver_cmd: str) -> tuple[list[str], str, str | None]:
        """Return (normalized_args, adapter_tree_sha256, model_weights_sha256)."""
        tokens = shlex.split(solver_cmd)
        if not tokens:
            return ([], hashlib.sha256(b"").hexdigest(), None)

        exe = Path(tokens[0])
        args = tokens[1:]
        norm_args: list[str] = []
        weights_path: Path | None = None

        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--weights" and i + 1 < len(args):
                weights_path = Path(args[i + 1])
                norm_args.append("--weights")
                norm_args.append("<weights>")
                i += 2
                continue
            if tok.startswith("--weights="):
                weights_path = Path(tok.split("=", 1)[1])
                norm_args.append("--weights")
                norm_args.append("<weights>")
                i += 1
                continue
            try:
                p = Path(tok)
                if p.is_absolute() and str(p).startswith(str(self.base_dir)):
                    norm_args.append(str(p.relative_to(self.base_dir)))
                else:
                    norm_args.append(tok)
            except OSError:
                norm_args.append(tok)
            i += 1

        # Default weights discovery for adapters whose weights are resolved implicitly or via env
        if weights_path is None:
            exe_s = str(exe)
            if "adapter-icexiv" in exe_s or "icexiv-craft" in exe_s:
                env_w = os.environ.get("ICEXIV_CRAFT_WEIGHTS")
                if env_w and Path(env_w).is_file():
                    weights_path = Path(env_w)
                else:
                    cand = self.base_dir / "solvers/icexiv-craft/weights/craft-rl-v1.icxv"
                    if cand.is_file():
                        weights_path = cand
            elif "craftzero" in exe_s:
                for rel in (
                    "solvers/craftzero/weights/craftzero-v2-1230.safetensors",
                    "solvers/craftzero/weights/exit44_soup.safetensors",
                ):
                    cand = self.base_dir / rel
                    if cand.is_file():
                        weights_path = cand
                        break
            elif "ruri-g1-onnx" in exe_s:
                for cand in (
                    self.base_dir / "solvers/ruri-craft/weights",
                    self.base_dir / "solvers/ruri-craft/model-repo",
                ):
                    if cand.exists():
                        weights_path = cand
                        break
            elif "sirencraft" in exe_s:
                cand = self.base_dir / "solvers/sirencraft/repo/data/solver/expert.net"
                if cand.is_file():
                    weights_path = cand

        # Adapter fingerprint: direct binary hash for Rust release binaries; for scripts/.NET/Python
        # hash adapter tree PLUS the corresponding upstream solver source tree + manifest so upstream
        # patches always invalidate L3 cache.
        if exe.is_file() and ("target/release/" in str(exe) or exe.suffix in ("", ".bin") and not _is_text_script(exe)):
            adapter_hash = self.sha256_file(exe)
        elif exe.is_file():
            hash_roots: list[Path] = [exe.parent]
            manifest = self.base_dir / "solvers/manifest.json"
            if manifest.is_file():
                hash_roots.append(manifest)
            exe_s = str(exe)
            upstream_candidates: list[Path] = []
            if "craftimizer" in exe_s:
                upstream_candidates.append(self.base_dir / "solvers/craftimizer/repo")
            elif "artisan" in exe_s:
                upstream_candidates.append(self.base_dir / "solvers/artisan/repo")
            elif "ruri-craft" in exe_s or "ruri-" in exe_s:
                upstream_candidates.append(self.base_dir / "solvers/ruri-craft/framework-repo")
                upstream_candidates.append(self.base_dir / "solvers/ruri-craft/repo")
            elif "sirencraft" in exe_s:
                upstream_candidates.append(self.base_dir / "solvers/sirencraft/repo/src")
                upstream_candidates.append(self.base_dir / "solvers/sirencraft/repo/data")
            for up in upstream_candidates:
                if up.exists():
                    hash_roots.append(up)
            adapter_hash = self.sha256_tree(hash_roots)
        else:
            adapter_hash = hashlib.sha256(solver_cmd.encode("utf-8")).hexdigest()

        weights_hash: str | None = None
        if weights_path is not None:
            if weights_path.is_file():
                weights_hash = self.sha256_file(weights_path)
            elif weights_path.is_dir():
                weights_hash = self.sha256_tree([weights_path])

        return (norm_args, adapter_hash, weights_hash)


def _is_text_script(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(4)
        return head.startswith(b"#!")
    except OSError:
        return False


class CaseCache:
    """Content-addressable per-case cache with atomic write & age-based pruning."""

    def __init__(self, cache_root: Path = DEFAULT_CACHE_ROOT, enabled: bool = True) -> None:
        self.cache_root = cache_root
        self.enabled = enabled

    @staticmethod
    def compute_hash(key_dict: dict[str, Any]) -> str:
        payload = json.dumps(key_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def entry_path(self, suite_kind: str, solver_id: str, digest: str) -> Path:
        return self.cache_root / suite_kind / solver_id / digest[:2] / f"{digest}.json"

    def get(self, suite_kind: str, solver_id: str, digest: str) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        path = self.entry_path(suite_kind, solver_id, digest)
        try:
            st = path.stat()
        except OSError:
            return None
        if st.st_size == 0:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("cache_hash") == digest and "case_result" in data:
                # Lazy mtime touch (>24h stale) for LRU pruning without hot inode dirtying
                if (time.time() - st.st_mtime) > 86400.0:
                    try:
                        os.utime(path, None)
                    except OSError:
                        pass
                return data["case_result"]
        except (OSError, json.JSONDecodeError):
            return None
        return None

    def put(
        self,
        suite_kind: str,
        solver_id: str,
        digest: str,
        case_result: dict[str, Any],
        cache_meta: dict[str, Any] | None = None,
    ) -> Path | None:
        if not self.enabled:
            return None
        path = self.entry_path(suite_kind, solver_id, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
        record = {
            "cache_format": CACHE_FORMAT_VERSION,
            "cache_hash": digest,
            "saved_at_unix": round(time.time(), 3),
            "cache_meta": cache_meta or {},
            "case_result": case_result,
        }
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return path

    def prune_older_than_days(self, days: float) -> int:
        if days <= 0 or not self.cache_root.is_dir():
            return 0
        cutoff = time.time() - days * 86400.0
        removed = 0
        for p in self.cache_root.rglob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
        return removed


# -----------------------------------------------------------------------------
# Standalone Persistent `macro_solve` Cache
# -----------------------------------------------------------------------------


def extract_macro_recipe_core_params(recipe_dict: dict[str, Any]) -> dict[str, Any]:
    """Extract deterministic recipe parameters that affect static macro solving."""
    return {
        "recipe_id": recipe_dict.get("recipe_id"),
        "recipe_level": recipe_dict.get("rlvl") or recipe_dict.get("recipe_level"),
        "class_job_level": recipe_dict.get("class_job_level"),
        "stars": recipe_dict.get("stars", 0),
        "max_progress": recipe_dict.get("max_progress"),
        "max_quality": recipe_dict.get("max_quality"),
        "target_quality": recipe_dict.get("target_quality", recipe_dict.get("max_quality")),
        "min_quality": recipe_dict.get("min_quality", recipe_dict.get("required_quality", 0)),
        "grade_thresholds": recipe_dict.get("grade_thresholds"),
        "initial_quality": int(recipe_dict.get("initial_quality") or 0),
        "durability": recipe_dict.get("durability"),
        "progress_divider": recipe_dict.get("progress_divider"),
        "quality_divider": recipe_dict.get("quality_divider"),
        "progress_modifier": recipe_dict.get("progress_modifier"),
        "quality_modifier": recipe_dict.get("quality_modifier"),
        "is_expert": bool(recipe_dict.get("is_expert", False)),
        "is_cosmic": bool(recipe_dict.get("is_cosmic", False)),
        "can_hq": bool(recipe_dict.get("can_hq", False)),
        "always_collectable": bool(recipe_dict.get("always_collectable", False)),
    }


def extract_macro_crafter_stats(
    crafter_dict: dict[str, Any],
    *,
    include_good_bonus: bool,
    specialist_required: bool = False,
) -> dict[str, Any]:
    """Extract crafter stats for macro_solve key, omitting splendorous_good_bonus when unused."""
    stats: dict[str, Any] = {
        "level": crafter_dict.get("level"),
        "craftsmanship": crafter_dict.get("craftsmanship"),
        "control": crafter_dict.get("control"),
        "cp": crafter_dict.get("cp"),
        "manipulation": bool(crafter_dict.get("manipulation", False)),
        "specialist": bool(crafter_dict.get("specialist", False)) or bool(specialist_required),
    }
    if include_good_bonus:
        stats["splendorous_good_bonus"] = bool(crafter_dict.get("splendorous_good_bonus", False))
    return stats


class MacroSolveCache:
    """Persistent content-addressable cache for static macro solve outputs.

    Stored under `results/.case_cache/macro_solve/<solver_id>/<hash>.json`.
    Keys depend solely on `(solver_fp, macro_budget_ms, threads, recipe_core_params,
    crafter_stats_excluding_good_bonus_if_unused, effective_ssh, effective_mm)` and are
    completely decoupled from `episodes`, `env_salt`, `orb_model_override`, `timing_models`,
    `runner_bin_sha256`, and `1.75x` good-bonus toggles (when `macro_reads_good_bonus=False`).
    """

    def __init__(self, cache_root: Path = DEFAULT_CACHE_ROOT, enabled: bool = True) -> None:
        self.cache_root = cache_root
        self.enabled = enabled

    @staticmethod
    def compute_hash(
        *,
        solver_id: str,
        norm_args: list[str],
        adapter_sha: str,
        weights_sha: str | None,
        macro_budget_ms: int,
        threads: int,
        recipe_core_params: dict[str, Any],
        crafter_stats: dict[str, Any],
        effective_ssh: int,
        effective_mm: int,
        max_steps: int = 250,
        seed: int = 42,
    ) -> str:
        key_dict = {
            "cache_format": MACRO_CACHE_FORMAT_VERSION,
            "solver_id": solver_id,
            "solver_cmd_args": norm_args,
            "adapter_tree_sha256": adapter_sha,
            "model_weights_sha256": weights_sha,
            "macro_budget_ms": int(macro_budget_ms),
            "threads": int(threads),
            "max_steps": int(max_steps),
            "seed": int(seed),
            "recipe_core_params": recipe_core_params,
            "crafter_stats": crafter_stats,
            "effective_ssh": int(effective_ssh),
            "effective_mm": int(effective_mm),
        }
        return CaseCache.compute_hash(key_dict)

    def entry_path(self, solver_id: str, digest: str) -> Path:
        return self.cache_root / "macro_solve" / solver_id / f"{digest}.json"

    def get(
        self, solver_id: str, digest: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
        if not self.enabled:
            return None
        path = self.entry_path(solver_id, digest)
        try:
            st = path.stat()
        except OSError:
            return None
        if st.st_size == 0:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("cache_hash") == digest and isinstance(data.get("entry"), dict):
                if (time.time() - st.st_mtime) > 86400.0:
                    try:
                        os.utime(path, None)
                    except OSError:
                        pass
                hello = data.get("solver_hello")
                return (data["entry"], hello if isinstance(hello, dict) else None)
        except (OSError, json.JSONDecodeError):
            return None
        return None

    def put(
        self,
        solver_id: str,
        digest: str,
        entry: dict[str, Any],
        *,
        solver_hello: dict[str, Any] | None = None,
        cache_meta: dict[str, Any] | None = None,
    ) -> Path | None:
        if not self.enabled:
            return None
        path = self.entry_path(solver_id, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
        record: dict[str, Any] = {
            "cache_format": MACRO_CACHE_FORMAT_VERSION,
            "cache_hash": digest,
            "saved_at_unix": round(time.time(), 3),
            "cache_meta": cache_meta or {},
            "entry": entry,
        }
        if solver_hello is not None:
            record["solver_hello"] = solver_hello
        tmp.write_text(json.dumps(record, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return path


# -----------------------------------------------------------------------------
# L1: Unified Global (CorePool, RamBudget) LPT Scheduler
# -----------------------------------------------------------------------------


@dataclass
class WorkUnit:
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


@dataclass
class WorkResult:
    unit: WorkUnit
    ok: bool
    elapsed_s: float
    pinned_cores: list[int]
    message: str
    data: Any = None


class LptScheduler:
    """Global width-first LPT scheduler over (CorePoolAllocator, max_ram_gib).

    Scheduling order:
      1) `exclusive_rss` units first (launches immediately at t=0 without double pool drain);
      2) Width-first (`-req_cores`: 4T -> 2T -> 1T) so wide tasks never strand at the tail on
         6+6 (12P) or 7+8 (15P) topologies without 1T/2T backfill;
      3) Longest Processing Time (`-est_wall_s`, `-est_ram_gib`, `unit_id`) within each width tier.
    """

    def __init__(
        self,
        core_pool: CorePoolAllocator,
        max_ram_gib: float = DEFAULT_INTERACTIVE_RAM_GIB,
        worker_pool: "PersistentWorkerPool | None" = None,
    ) -> None:
        self.core_pool = core_pool
        self.max_ram_gib = max(1.0, max_ram_gib)
        self.worker_pool = worker_pool

    @staticmethod
    def sort_key(u: WorkUnit) -> tuple[int, int, float, float, str]:
        return (
            0 if u.exclusive_rss else 1,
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
        if not units:
            return []

        pending = sorted(units, key=self.sort_key)
        total = len(pending)
        results: list[WorkResult] = []
        used_ram = 0.0
        active_count = 0
        exclusive_active = False

        remaining_by_solver: dict[str, int] = {}
        for u in pending:
            remaining_by_solver[u.solver_id] = remaining_by_solver.get(u.solver_id, 0) + 1

        cond = threading.Condition()
        max_workers = max(1, self.core_pool.capacity)

        def _worker(unit: WorkUnit, cores: list[int]) -> None:
            nonlocal used_ram, active_count, exclusive_active, total
            t0 = time.monotonic()
            try:
                ok, msg, data = execute_fn(unit, cores)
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
            )
            self.core_pool.release(cores)
            with cond:
                used_ram = max(0.0, used_ram - unit.est_ram_gib)
                results.append(res)
                done_so_far = len(results)
                tot_now = total
            # Run on_complete before decrementing active_count / solver remaining count so
            # dynamically enqueued follow-up units (e.g. bool_only MM chains) cannot race with
            # exit or premature solver pool eviction.
            followups: list[WorkUnit] | None = None
            if on_complete is not None:
                followups = on_complete(res, done_so_far, tot_now)
            solver_to_close: str | None = None
            with cond:
                if followups:
                    pending.extend(followups)
                    pending.sort(key=self.sort_key)
                    total += len(followups)
                    for fu in followups:
                        remaining_by_solver[fu.solver_id] = (
                            remaining_by_solver.get(fu.solver_id, 0) + 1
                        )
                rem_after = remaining_by_solver.get(unit.solver_id, 1) - 1
                remaining_by_solver[unit.solver_id] = max(0, rem_after)
                if rem_after <= 0 and self.worker_pool is not None:
                    solver_to_close = unit.solver_id
                active_count -= 1
                if unit.exclusive_rss:
                    exclusive_active = False
                cond.notify_all()
            if solver_to_close is not None and self.worker_pool is not None:
                self.worker_pool.close_solver(solver_to_close)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs: list[concurrent.futures.Future[None]] = []
            with cond:
                while pending or active_count > 0:
                    dispatched = False
                    if not exclusive_active:
                        idx = 0
                        while idx < len(pending):
                            u = pending[idx]
                            if u.exclusive_rss and active_count > 0:
                                idx += 1
                                continue
                            # Allow a single heavy unit whose est_ram_gib > max_ram_gib to run solo
                            fits_ram = (
                                (used_ram + u.est_ram_gib <= self.max_ram_gib + 1e-6)
                                or (active_count == 0)
                            )
                            if not fits_ram:
                                idx += 1
                                continue
                            cores = self.core_pool.try_allocate(u.req_cores)
                            if cores is None:
                                idx += 1
                                continue
                            pending.pop(idx)
                            used_ram += u.est_ram_gib
                            active_count += 1
                            if u.exclusive_rss:
                                exclusive_active = True
                            futs.append(pool.submit(_worker, u, cores))
                            dispatched = True
                            if exclusive_active:
                                break
                            continue
                    if not dispatched:
                        if active_count == 0 and pending:
                            # Deadlock guard (e.g. req_cores > pool capacity): force-run head unit via locked allocator API
                            u = pending.pop(0)
                            cores = self.core_pool.force_allocate_up_to(u.req_cores)
                            used_ram += u.est_ram_gib
                            active_count += 1
                            if u.exclusive_rss:
                                exclusive_active = True
                            futs.append(pool.submit(_worker, u, cores))
                        elif active_count > 0:
                            cond.wait(timeout=0.5)
            for f in futs:
                f.result()

        return results


# -----------------------------------------------------------------------------
# Lossless Sweep Shard Assembly
# -----------------------------------------------------------------------------


def merge_sweep_cases_to_report(
    base_meta: dict[str, Any],
    ordered_case_keys: list[str],
    cases_by_key: dict[str, dict[str, Any]],
    total_wall_ms: float,
) -> dict[str, Any]:
    """Assemble a canonical `cosmic_sweep_v1` JSON report from per-case results."""
    ordered_cases = [cases_by_key[k] for k in ordered_case_keys if k in cases_by_key]
    supported = sum(1 for c in ordered_cases if c.get("supported"))
    unsupported = len(ordered_cases) - supported
    global_peak_rss = max((float(c.get("peak_rss_mib") or 0.0) for c in ordered_cases), default=0.0)
    total_cpu_ms = sum(float(c.get("cpu_core_ms") or 0.0) for c in ordered_cases)

    meta = dict(base_meta)
    meta["schema_version"] = "cosmic_sweep_v1"
    meta["total_cases"] = len(ordered_cases)
    meta["supported_cases"] = supported
    meta["unsupported_cases"] = unsupported
    meta["total_wall_ms"] = round(total_wall_ms, 3)
    meta["global_peak_rss_mib"] = round(global_peak_rss, 3)
    meta["total_cpu_core_ms"] = round(total_cpu_ms, 3)
    meta["total_cpu_core_hours"] = round(total_cpu_ms / 3_600_000.0, 6)

    return {"meta": meta, "cases": ordered_cases}


# -----------------------------------------------------------------------------
# Persistent Worker Pool (`bench-runner --mode worker-loop` + clear_refs=5)
# -----------------------------------------------------------------------------


def should_use_persistent_worker(
    *,
    isolate_per_unit: bool = False,
    est_ram_gib: float = 0.25,
    unit_count: int = 2,
    max_ram_gib: float = 1.0,
) -> bool:
    """Generic attribute-driven persistent worker-loop policy (zero solver-ID whitelisting).

    Enables warm worker-loop reuse whenever a solver does not require per-recipe/per-case
    process isolation, fits within the low/medium RAM threshold (`est_ram_gib <= 1.0 GiB`),
    and has more than 1 scheduled `WorkUnit` so warm reuse actually pays off.
    """
    return (not isolate_per_unit) and (est_ram_gib <= max_ram_gib) and (unit_count > 1)


class PersistentWorkerPool:
    """Thread-safe pool of long-lived `bench-runner --mode worker-loop` processes.

    Workers are keyed by `(solver_id, tuple(sorted(pinned_cores)), threads)` so warm
    adapter processes stay pinned to identical physical cores across tasks while
    `/proc/<pid>/clear_refs = 5` resets `VmHWM` between tasks.

    Safety & memory governance:
      - Worker stderr is redirected to a per-worker temporary file (never `subprocess.PIPE`),
        eliminating any risk of 64 KiB Linux pipe-buffer deadlock during long runs while
        retaining tail diagnostics on unexpected EOF.
      - `close_solver(solver_id)` immediately tears down all idle workers once a solver's
        remaining task count reaches zero.
      - Global idle worker count is bounded by `max_idle_workers` with LRU eviction.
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
        # OrderedDict preserves LRU order across all idle workers: proc -> pool_key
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

        # File-backed stderr avoids 64 KiB PIPE deadlock even if adapters/runner log >100 KiB.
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

    def _read_stderr_tail(self, proc: subprocess.Popen[str], max_lines: int = 4) -> list[str]:
        with self._lock:
            path = self._stderr_paths.get(proc)
        if path is None or not path.is_file():
            return []
        try:
            # Read at most last 16 KiB so huge stderr logs stay cheap to inspect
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
            if proc.stdout:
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
                err_tail = self._read_stderr_tail(proc, max_lines=4)
                self._kill_worker(proc)
                return (False, f"worker-loop EOF: {' | '.join(err_tail)}")
            reply = json.loads(reply_line)
            if not reply.get("ok"):
                err_msg = str(reply.get("error") or "unknown worker-loop error")
                # Keep worker process alive only if runner itself is still alive; runner already
                # killed & cleared its child adapter on error.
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
