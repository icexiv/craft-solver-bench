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

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from schedulers import (  # noqa: E402, F401
    CalibrationFactory,
    CalibrationSummary,
    ComputeProfile,
    CorePoolAllocator,
    CorePoolSpec,
    DEFAULT_INTERACTIVE_RAM_GIB,
    DEFAULT_POLICY_NAME,
    DualPoolPhysicalPolicy,
    DualPoolSmtPolicy,
    ExecutionPolicy,
    ExecutionStage,
    HeteroStaggeredPolicy,
    HostCpuTopology,
    LptScheduler,
    MemoryProfile,
    POLICY_NAMES,
    POLICY_REGISTRY,
    PersistentWorkerPool,
    PolicyRunSummary,
    ScheduleProfile,
    SimulationReport,
    StageExecutionStats,
    StrictPhysicalPolicy,
    SuiteDagPlan,
    WorkResult,
    WorkUnit,
    add_scheduler_args,
    default_safe_max_cores,
    format_core_list,
    get_policy,
    parse_scheduler_opts,
    pin_self_to_cores,
    resolve_effective_no_pin,
    run_with_policy,
    should_use_persistent_worker,
    simulate_policy,
)

BASE = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
CACHE_FORMAT_VERSION = "bench-case-cache-2026-12-v2"
MACRO_CACHE_FORMAT_VERSION = "bench-macro-solve-cache-2026-12-v1"
DEFAULT_CACHE_ROOT = BASE / "results/.case_cache"
DEFAULT_RAPHAEL_OPTIMAL_MEMORY_LIMIT_MIB = 6144
DEFAULT_RAPHAEL_BACKLOAD_MEMORY_LIMIT_MIB = 5120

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
                    cand = self.base_dir / "solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv"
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

