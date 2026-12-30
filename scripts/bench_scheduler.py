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

import concurrent.futures
import hashlib
import json
import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

BASE = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
CACHE_FORMAT_VERSION = "bench-case-cache-2026-12-v2"
DEFAULT_CACHE_ROOT = BASE / "results/.case_cache"
DEFAULT_INTERACTIVE_RAM_GIB = 14.0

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

    @classmethod
    def detect(cls) -> "HostCpuTopology":
        sys_cpu = Path("/sys/devices/system/cpu")
        physical_by_l3: dict[str, list[int]] = {}
        siblings_by_phys: dict[int, list[int]] = {}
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
            )

        ccds = sorted((sorted(cores) for cores in physical_by_l3.values()), key=lambda xs: xs[0])
        all_phys = sorted(seen_physical)
        return cls(
            ccds=ccds,
            all_physical_cores=all_phys,
            total_logical_cpus=logical_count,
            siblings_by_phys=siblings_by_phys,
        )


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


class CorePoolAllocator:
    """CCD-aware exclusive physical-core allocator (strictly zero SMT siblings).

    On 16C dual-CCD (e.g. 9950X3D2: CCD0=[0..7], CCD1=[8..15]):
      - max_cores=12 (interactive default): CCD0=[2..7], CCD1=[8..13],
        reserving [0,1,14,15] for desktop / OS / bench-runner control plane.
      - max_cores=14 (interactive asymmetric 6+8): CCD0=[2..7], CCD1=[8..15],
        reserving [0,1] on CCD0 (zero cross-CCD control traffic; 7x2T or 3x4T+2x1T).
      - max_cores=15 (overnight asymmetric 7+8): CCD0=[1..7], CCD1=[8..15],
        reserving [0] for IRQ0 / OS / bench-runner (never allocates core 0 to solvers).
      - max_cores=16 (deterministic throughput 8+8): CCD0=[0..7], CCD1=[8..15], control=[].
      - Opposite-ends packing: 4T/2T prefer CCD1 aligned left-to-right; 1T fills CCD0 orphan/right end first.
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

        ccd_pools: list[list[int]] = []
        if len(self.topo.ccds) == 2 and len(self.topo.ccds[0]) == 8 and len(self.topo.ccds[1]) == 8:
            c0, c1 = self.topo.ccds[0], self.topo.ccds[1]
            if budget == 12:
                ccd_pools = [c0[2:8], c1[0:6]]  # [2..7] + [8..13], reserving 0,1,14,15
            elif budget == 14:
                ccd_pools = [c0[2:8], c1[0:8]]  # 6+8 asymmetric: [2..7] + [8..15], reserving 0,1
            elif budget == 15:
                ccd_pools = [c0[1:8], c1[0:8]]  # 7+8 asymmetric: [1..7] + [8..15], reserving 0
            elif budget == 16:
                ccd_pools = [c0[0:8], c1[0:8]]  # 8+8 deterministic pool, control=[]
            else:
                # For any other budget < 16, prefer CCD1 and high-end of CCD0, never assigning core 0.
                half1 = min(8, (budget + 1) // 2)
                half0 = min(7, budget - half1)
                start0 = max(1, 8 - half0)
                ccd_pools = [c0[start0:8], c1[0:half1]]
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
                # 1T opposite-ends packing: fill CCD0 first (orphan odd core, then right-to-left)
                # so CCD1's 8-core pure block stays intact for 4T/2T slots.
                ccd_order = list(range(n_ccds))
            else:
                # 2T/4T prefer CCD1 (8C pure compute domain) first, left-to-right aligned.
                ccd_order = list(reversed(range(n_ccds)))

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
        self._lock = threading.Lock()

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
    """Global LPT scheduler over (CorePoolAllocator, max_ram_gib) with zero Wave barriers."""

    def __init__(
        self,
        core_pool: CorePoolAllocator,
        max_ram_gib: float = DEFAULT_INTERACTIVE_RAM_GIB,
    ) -> None:
        self.core_pool = core_pool
        self.max_ram_gib = max(1.0, max_ram_gib)

    def run_all(
        self,
        units: list[WorkUnit],
        execute_fn: Callable[[WorkUnit, list[int]], tuple[bool, str, Any]],
        on_complete: Callable[[WorkResult, int, int], list[WorkUnit] | None] | None = None,
    ) -> list[WorkResult]:
        if not units:
            return []

        # LPT: longest estimated wall time first (tie-break: higher RAM first for better bin packing)
        pending = sorted(units, key=lambda u: (-u.est_wall_s, -u.est_ram_gib, u.unit_id))
        total = len(pending)
        results: list[WorkResult] = []
        used_ram = 0.0
        active_count = 0
        exclusive_active = False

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
            # Run on_complete before decrementing active_count so dynamically enqueued
            # follow-up units (e.g. bool_only MM ascending chains) cannot race with exit.
            followups: list[WorkUnit] | None = None
            if on_complete is not None:
                followups = on_complete(res, done_so_far, tot_now)
            with cond:
                if followups:
                    pending.extend(followups)
                    pending.sort(key=lambda u: (-u.est_wall_s, -u.est_ram_gib, u.unit_id))
                    total += len(followups)
                active_count -= 1
                if unit.exclusive_rss:
                    exclusive_active = False
                cond.notify_all()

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

# Enabled for .NET and Python+.NET adapters whose cold-start / Tiered JIT overhead is significant.
# High-RSS Rust macro solvers (raphael-*, bestcraft-dp) keep process-level isolation.
PERSISTENT_WORKER_SOLVERS: frozenset[str] = frozenset(
    {
        "craftimizer-step-50ms",
        "craftimizer-macro",
        "sirencraft-2ply",
        "artisan-expert",
        "artisan-standard",
        "ruri-cs-search",
    }
)


def should_use_persistent_worker(solver_id: str) -> bool:
    return solver_id in PERSISTENT_WORKER_SOLVERS


class PersistentWorkerPool:
    """Thread-safe pool of long-lived `bench-runner --mode worker-loop` processes.

    Workers are keyed by `(solver_id, tuple(sorted(pinned_cores)), threads)` so warm
    .NET / Python+.NET adapter processes stay pinned to identical physical cores across
    tasks while `/proc/<pid>/clear_refs = 5` resets `VmHWM` between tasks.
    """

    def __init__(
        self,
        runner_bin: Path,
        base_dir: Path,
        base_env: dict[str, str],
        runner_pin_cores: list[int] | None = None,
    ) -> None:
        self.runner_bin = runner_bin
        self.base_dir = base_dir
        self.base_env = dict(base_env)
        self.runner_pin_cores = list(runner_pin_cores) if runner_pin_cores else None
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, tuple[int, ...], int], list[subprocess.Popen[str]]] = {}
        self._all: set[subprocess.Popen[str]] = set()
        self.tasks_served: int = 0
        self.workers_spawned: int = 0

    def _spawn_worker(
        self,
        *,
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
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.base_dir),
            env=self.base_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        with self._lock:
            self._all.add(proc)
            self.workers_spawned += 1
        return proc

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

        with self._lock:
            bucket = self._idle.get(pool_key)
            while bucket:
                cand = bucket.pop()
                if cand.poll() is None:
                    proc = cand
                    break
                self._all.discard(cand)

        if proc is None:
            proc = self._spawn_worker(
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
                err_tail = (proc.stderr.read() if proc.stderr else "").strip().splitlines()[-4:]
                self._kill_worker(proc)
                return (False, f"worker-loop EOF: {' | '.join(err_tail)}")
            reply = json.loads(reply_line)
            if not reply.get("ok"):
                err_msg = str(reply.get("error") or "unknown worker-loop error")
                # Keep worker process alive only if runner itself is still alive; runner already
                # killed & cleared its child adapter on error.
                if proc.poll() is None:
                    with self._lock:
                        self._idle.setdefault(pool_key, []).append(proc)
                else:
                    self._kill_worker(proc)
                return (False, err_msg)
            with self._lock:
                self.tasks_served += 1
                self._idle.setdefault(pool_key, []).append(proc)
            return (True, "worker-loop")
        except Exception as exc:
            self._kill_worker(proc)
            return (False, f"worker-loop exception: {exc}")

    def close_all(self) -> None:
        with self._lock:
            procs = list(self._all)
            self._idle.clear()
            self._all.clear()
        for proc in procs:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write('{"kind":"shutdown"}\n')
                    proc.stdin.flush()
                    if proc.stdout is not None:
                        proc.stdout.readline()
                    proc.wait(timeout=3.0)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
