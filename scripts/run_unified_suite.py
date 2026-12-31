#!/usr/bin/env python3
"""Unified cross-suite DAG orchestrator for craft-solver-bench.

Combines single-craft (`main`, `community`, `waterway200`), Cosmic Pass 1 (`cosmic_sweep` +
zero-cold-start macro replay + offline `cosmic-dp`), and Cosmic Pass 2 (`pass2_native`) into
a single dependency DAG executed through any pluggable `ExecutionPolicy` (`strict-12p`,
`dual-pool-16p`, `dual-pool-smt24`, `hetero-14p`).

This orchestrator consumes only declarative protocol capabilities (`hello.capabilities`) and
delegates suite planning/merging to the shared pure planners in the single-suite scripts.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from bench_scheduler import (  # noqa: E402
    BASE,
    DEFAULT_CACHE_ROOT,
    DEFAULT_INTERACTIVE_RAM_GIB,
    CaseCache,
    ContentHasher,
    HostCpuTopology,
    MacroSolveCache,
    PersistentWorkerPool,
    ScheduleProfile,
    SuiteDagPlan,
    WorkResult,
    WorkUnit,
    add_scheduler_args,
    default_safe_max_cores,
    format_core_list,
    get_policy,
    resolve_effective_no_pin,
    run_with_policy,
)
import run_benchmark_suite as single_suite  # noqa: E402
import run_cosmic_mission_suite as cosmic_common  # noqa: E402
import run_cosmic_pass2_native as pass2_suite  # noqa: E402
import run_cosmic_sweep_suite as sweep_suite  # noqa: E402

SuiteName = Literal["main", "community", "waterway200", "cosmic_sweep", "pass2_native"]
NodeKind = Literal[
    "solve_single",
    "solve_sweep",
    "solve_pass2",
    "macro_replay",
    "cosmic_dp",
    "slice_export",
    "assemble_report",
]

SUITE_ALIASES: dict[str, SuiteName] = {
    "main": "main",
    "community": "community",
    "waterway200": "waterway200",
    "cosmic": "cosmic_sweep",
    "cosmic_sweep": "cosmic_sweep",
    "pass2": "pass2_native",
    "pass2_native": "pass2_native",
}
ALL_SUITES: tuple[SuiteName, ...] = (
    "main",
    "community",
    "waterway200",
    "cosmic_sweep",
    "pass2_native",
)

DETERMINISTIC_REPLAY_PROFILE = ScheduleProfile(
    mode="step",
    timing_sensitive=False,
    compute_profile="standard",
    memory_profile="low",
    prefers_isolated_process=True,
)


@dataclass
class DagNode:
    """Explicit node in the unified cross-suite execution graph."""

    node_id: str
    suite: SuiteName
    kind: NodeKind
    deps: set[str] = field(default_factory=set)
    work_unit: WorkUnit | None = None
    is_control_plane: bool = False
    control_fn: Callable[[dict[str, dict[str, Any]]], tuple[bool, str]] | None = None
    materialize_fn: Callable[[], WorkUnit | None] | None = None
    output_path: Path | None = None
    status: Literal["pending", "running", "done", "skipped_done", "failed"] = "pending"


class UnifiedRunJournal:
    """Append-only atomic checkpoint journal under `<out_root>/.unified_runs/<run_id>/state.jsonl`."""

    def __init__(self, state_file: Path, *, enabled: bool = True) -> None:
        self.state_file = state_file
        self.enabled = enabled
        self._lock = threading.Lock()
        self.completed_nodes: dict[str, dict[str, Any]] = {}

    def load(self) -> int:
        if not self.enabled or not self.state_file.is_file():
            return 0
        loaded = 0
        try:
            for line in self.state_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                nid = rec.get("node_id")
                if isinstance(nid, str) and rec.get("status") in ("done", "skipped_done"):
                    self.completed_nodes[nid] = rec
                    loaded += 1
        except (OSError, json.JSONDecodeError):
            pass
        return loaded

    def record(self, node_id: str, status: str, *, output_path: Path | None = None, detail: str = "") -> None:
        if not self.enabled:
            return
        entry = {
            "node_id": node_id,
            "status": status,
            "ts": round(time.time(), 3),
            "output": str(output_path) if output_path else None,
            "detail": detail,
        }
        line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"
        with self._lock:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with self.state_file.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
            if status in ("done", "skipped_done"):
                self.completed_nodes[node_id] = entry


class UnifiedDagGraph:
    """Dependency graph engine with topological validation, DOT export, and streaming triggers."""

    def __init__(self) -> None:
        self.nodes: dict[str, DagNode] = {}
        self.dependents: dict[str, set[str]] = {}

    def add_node(self, node: DagNode) -> None:
        if node.node_id in self.nodes:
            raise ValueError(f"Duplicate DagNode id: {node.node_id}")
        self.nodes[node.node_id] = node
        self.dependents.setdefault(node.node_id, set())

    def add_edge(self, upstream_id: str, downstream_id: str) -> None:
        if upstream_id not in self.nodes or downstream_id not in self.nodes:
            return
        self.nodes[downstream_id].deps.add(upstream_id)
        self.dependents.setdefault(upstream_id, set()).add(downstream_id)

    def finalize_edges(self) -> None:
        """Index all declared `node.deps` into `dependents` and validate acyclicity."""
        self.dependents = {nid: set() for nid in self.nodes}
        for nid, node in self.nodes.items():
            # Prune edges referencing nodes not included in the active selection
            node.deps = {d for d in node.deps if d in self.nodes}
            for d in node.deps:
                self.dependents[d].add(nid)
        # Kahn topological cycle check
        indeg = {nid: len(n.deps) for nid, n in self.nodes.items()}
        queue = [nid for nid, deg in indeg.items() if deg == 0]
        visited = 0
        while queue:
            cur = queue.pop()
            visited += 1
            for nxt in self.dependents.get(cur, ()):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)
        if visited != len(self.nodes):
            raise RuntimeError(
                f"Unified DAG contains a dependency cycle ({visited}/{len(self.nodes)} acyclic)"
            )

    def is_ready(self, node_id: str) -> bool:
        n = self.nodes[node_id]
        if n.status != "pending":
            return False
        return all(self.nodes[d].status in ("done", "skipped_done") for d in n.deps)

    def export_dot(self, path: Path) -> None:
        suite_colors = {
            "main": "#dceefb",
            "community": "#e3f5e1",
            "waterway200": "#fff3cd",
            "cosmic_sweep": "#f3e5f5",
            "pass2_native": "#fde2e4",
        }
        lines = ["digraph craft_solver_bench_unified {", "  rankdir=LR;", '  node [shape=box, fontname="Helvetica", fontsize=10];']
        for nid, n in sorted(self.nodes.items()):
            color = suite_colors.get(n.suite, "#eeeeee")
            style = "filled,dashed" if n.is_control_plane else "filled"
            label = f"{n.suite}:{n.kind}\\n{nid}".replace('"', "'")
            safe_id = hashlib.md5(nid.encode("utf-8")).hexdigest()[:12]
            lines.append(f'  n_{safe_id} [label="{label}", style="{style}", fillcolor="{color}"];')
        for nid, n in sorted(self.nodes.items()):
            dst = hashlib.md5(nid.encode("utf-8")).hexdigest()[:12]
            for d in sorted(n.deps):
                src = hashlib.md5(d.encode("utf-8")).hexdigest()[:12]
                lines.append(f"  n_{src} -> n_{dst};")
        lines.append("}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_suites_arg(raw: str) -> list[SuiteName]:
    tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    if not tokens:
        raise SystemExit("ERROR: --suites cannot be empty")
    if "all" in tokens:
        return list(ALL_SUITES)
    out: list[SuiteName] = []
    bad: list[str] = []
    for t in tokens:
        mapped = SUITE_ALIASES.get(t)
        if mapped is None:
            bad.append(t)
        elif mapped not in out:
            out.append(mapped)
    if bad:
        raise SystemExit(
            f"ERROR: unknown --suites value(s): {bad}; valid: all,{','.join(ALL_SUITES)}"
        )
    return out


def compute_run_id(cfg_payload: dict[str, Any]) -> str:
    raw = json.dumps(cfg_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    topo = HostCpuTopology.detect()
    p = argparse.ArgumentParser(
        description="Unified cross-suite DAG orchestrator across single-craft, Cosmic Pass 1 & Pass 2.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--suites",
        default="all",
        help="Comma-separated suites to run: all or subset of main,community,waterway200,cosmic,pass2.",
    )
    p.add_argument(
        "--solvers",
        default=None,
        help="Optional comma-separated solver IDs (intersected with each selected suite's catalog).",
    )
    p.add_argument(
        "--profile-set",
        choices=tuple(cosmic_common.PROFILE_SETS.keys()),
        default="core4",
        help="Named Cosmic gear profile set (core3, core4, res4_8, dopt_12, full16).",
    )
    p.add_argument(
        "--profiles",
        default=None,
        help="Explicit comma-separated Cosmic gear profiles (overrides --profile-set).",
    )
    p.add_argument(
        "--single-profile",
        default="era_bis",
        help="Player stat profile for single-craft suites (default: era_bis).",
    )
    p.add_argument(
        "--no-capability-dedup",
        action="store_true",
        help="Disable declarative hello.capabilities deduplication on Cosmic Pass 1 sweep.",
    )
    p.add_argument("--max-cores", type=int, default=default_safe_max_cores(topo), help="Physical core budget.")
    p.add_argument("--max-ram-gib", type=float, default=DEFAULT_INTERACTIVE_RAM_GIB, help="RAM budget in GiB.")
    p.add_argument("--homogeneous-ccd", type=int, default=None, choices=(0, 1), help="Pin workers to a single CCD.")
    p.add_argument("--episodes-normal", type=int, default=30, help="Single-craft episodes per normal recipe.")
    p.add_argument("--episodes-expert", type=int, default=200, help="Single-craft episodes per expert recipe.")
    p.add_argument("--episodes-sweep", type=int, default=30, help="Cosmic Pass 1 sweep episodes per case.")
    p.add_argument("--episodes-pass2", type=int, default=30, help="Cosmic Pass 2 native mission episodes.")
    p.add_argument("--episode-chunk-size", type=int, default=50, help="Single-craft expert episode chunk size.")
    p.add_argument("--timed3-chunk-episodes", type=int, default=15, help="Pass 2 3-stage timed mission chunk size.")
    p.add_argument("--timings", default="standard_live", help="Cosmic Pass 2 timing model(s).")
    p.add_argument("--max-steps", type=int, default=250, help="Maximum steps per craft safety guard.")
    p.add_argument("--env-salt", default=hex(cosmic_common.DEFAULT_ENV_SALT), help="64-bit domain-separation salt.")
    p.add_argument("--only-missions", default=None, help="Optional comma-separated Cosmic mission filter.")
    p.add_argument("--only-recipes", default=None, help="Optional comma-separated Cosmic sweep recipe filter.")
    p.add_argument(
        "--out-root",
        type=Path,
        default=None,
        help="Isolated output root directory (defaults to repo results/).",
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="L3 content-addressable cache root (defaults to <out-root>/.case_cache or results/.case_cache).",
    )
    p.add_argument("--no-cache", action="store_true", help="Disable L3 case & macro_solve caches.")
    p.add_argument("--prune-cache-days", type=float, default=None, help="Prune cache entries older than N days.")
    p.add_argument("--no-worker-pool", action="store_true", help="Disable persistent worker-loop pool.")
    p.add_argument("--no-pin", action="store_true", help="Disable physical core pinning.")
    p.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Resume from existing outputs, L3 cache, and .unified_runs checkpoint journal.",
    )
    p.add_argument("--force", action="store_true", help="Ignore existing outputs, journal, and caches.")
    p.add_argument("--dry-run", action="store_true", help="Build and display the unified DAG without executing.")
    p.add_argument("--dag-dot", type=Path, default=None, help="Write the unified DAG graph in Graphviz DOT format.")
    add_scheduler_args(p)
    return p.parse_args(argv)


def _probe_all_selected_solvers(
    solver_cmds: dict[str, tuple[str, int, int]],
    *,
    base_env: dict[str, str],
    dry_run: bool,
) -> dict[str, dict[str, Any]]:
    runner = cosmic_common.RUNNER
    if not runner.is_file():
        return {}

    def _probe_one(sid: str, cmd_str: str, threads: int, budget_ms: int) -> tuple[str, dict[str, Any] | None]:
        spec_stub = argparse.Namespace(solver_cmd=cmd_str, threads=threads, budget_ms=budget_ms)
        return (sid, single_suite.probe_single_solver_hello(spec_stub, base_env=base_env))

    probed: dict[str, dict[str, Any]] = {}
    if not solver_cmds:
        return probed
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(solver_cmds))) as ex:
        futs = [
            ex.submit(_probe_one, sid, cmd_str, th, bm)
            for sid, (cmd_str, th, bm) in solver_cmds.items()
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                sid, res = fut.result()
                if res is not None:
                    probed[sid] = res
            except Exception:
                if not dry_run:
                    raise
    return probed


def _filter_suite_solvers(
    requested: list[str] | None,
    suite_catalog_ids: list[str],
) -> list[str]:
    if not requested:
        return list(suite_catalog_ids)
    cat_set = set(suite_catalog_ids)
    return [sid for sid in requested if sid in cat_set]


def build_unified_dag(
    args: argparse.Namespace,
    *,
    topo: HostCpuTopology,
    cache: CaseCache,
    macro_cache: MacroSolveCache,
    hasher: ContentHasher,
    base_env: dict[str, str],
    stop_event: threading.Event,
    active_procs: set[Any],
    procs_lock: threading.Lock,
) -> dict[str, Any]:
    """Build the unified cross-suite DAG reusing the 3 single-suite pure planners."""
    suites = parse_suites_arg(args.suites)
    env_salt = (
        args.env_salt if isinstance(args.env_salt, int) else cosmic_common.parse_env_salt(str(args.env_salt))
    )

    out_root = Path(args.out_root) if args.out_root is not None else (BASE / "results")
    final_dir = out_root / "final"
    community_dir = out_root / "sensitivity_community"
    waterway_dir = out_root / "waterway_200ep"
    sweep_dir = out_root / "cosmic_sweep"
    pass2_dir = out_root / "cosmic_mission"

    # Build suite catalogs & validate --solvers intersection
    single_cat = single_suite.build_solver_catalog(max_cores=args.max_cores, max_ram_gib=args.max_ram_gib)
    cosmic_cat = cosmic_common.build_cosmic_solver_catalog(max_cores=args.max_cores, max_ram_gib=args.max_ram_gib)
    pass2_cat = pass2_suite.build_native_v2_catalog()

    suite_allowed: dict[SuiteName, list[str]] = {
        "main": list(single_cat.keys()),
        "community": list(single_suite.COMMUNITY_SOLVERS),
        "waterway200": list(single_suite.WATERWAY200_SOLVERS),
        "cosmic_sweep": list(cosmic_cat.keys()),
        "pass2_native": list(pass2_cat.keys()),
    }

    requested_solvers = (
        [s.strip() for s in args.solvers.split(",") if s.strip()] if args.solvers else None
    )
    if requested_solvers:
        union_valid: set[str] = set()
        for sn in suites:
            union_valid.update(suite_allowed[sn])
        invalid = [s for s in requested_solvers if s not in union_valid]
        if invalid:
            raise SystemExit(
                f"ERROR: solver(s) {invalid} not present in any selected suite {suites}. "
                f"Valid IDs: {sorted(union_valid)}"
            )

    selected_by_suite: dict[SuiteName, list[str]] = {
        sn: _filter_suite_solvers(requested_solvers, suite_allowed[sn]) for sn in suites
    }

    # Collect unique (solver_cmd, threads, budget_ms) across all active suites and probe hello once
    probe_targets: dict[str, tuple[str, int, int]] = {}
    for sn in suites:
        for sid in selected_by_suite[sn]:
            if sid in probe_targets:
                continue
            if sn in ("main", "community", "waterway200"):
                sp = single_cat[sid]
                probe_targets[sid] = (sp.solver_cmd, sp.threads, sp.budget_ms)
            elif sn == "cosmic_sweep":
                sp_c = cosmic_cat[sid]
                probe_targets[sid] = (sp_c.solver_cmd, sp_c.threads, sp_c.budget_ms)
            elif sn == "pass2_native":
                sp_p = pass2_cat[sid]
                probe_targets[sid] = (sp_p.solver_cmd, sp_p.threads, sp_p.budget_ms)

    probed_hello = _probe_all_selected_solvers(
        probe_targets, base_env=base_env, dry_run=args.dry_run
    )

    plans: dict[SuiteName, SuiteDagPlan] = {}
    has_main = "main" in suites and bool(selected_by_suite.get("main"))
    has_comm = "community" in suites and bool(selected_by_suite.get("community"))

    for sn in ("main", "community", "waterway200"):
        if sn not in suites or not selected_by_suite.get(sn):
            continue
        out_dir_s = {"main": final_dir, "community": community_dir, "waterway200": waterway_dir}[sn]
        sub_cfg = argparse.Namespace(
            suite=sn,
            only=",".join(selected_by_suite[sn]),
            orb_model=None,
            episodes_normal=args.episodes_normal,
            episodes_expert=args.episodes_expert,
            max_steps=args.max_steps,
            env_salt=env_salt,
            profile=args.single_profile,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            raphael_memory_limit_mib=None,
            out_dir=out_dir_s,
            full_community=False,
            force_rerun_waterway200=False,
            no_cache=args.no_cache,
            episode_chunk_size=args.episode_chunk_size,
            no_worker_pool=args.no_worker_pool,
            no_pin=args.no_pin,
            force=args.force,
            dry_run=args.dry_run,
        )
        defer_reuse = (sn == "community" and has_main) or (sn == "waterway200" and (has_main or has_comm))
        plans[sn] = single_suite.plan_single_suite_dag(
            sub_cfg,
            probed_hello,
            cache,
            hasher,
            macro_cache=macro_cache,
            base_env=base_env,
            final_dir=final_dir,
            community_dir=community_dir,
            defer_cross_suite_reuse=defer_reuse,
        )

    if "cosmic_sweep" in suites and selected_by_suite.get("cosmic_sweep"):
        sweep_cfg = argparse.Namespace(
            solvers=",".join(selected_by_suite["cosmic_sweep"]),
            profile_set=args.profile_set,
            profiles=args.profiles,
            episodes=args.episodes_sweep,
            only_missions=args.only_missions,
            only_recipes=args.only_recipes,
            out_dir=sweep_dir,
            cache_dir=cache.cache_root,
            no_cache=args.no_cache,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            homogeneous_ccd=args.homogeneous_ccd,
            no_pin=args.no_pin,
            raphael_memory_limit_mib=None,
            max_steps=args.max_steps,
            env_salt=hex(env_salt),
            orb_model="dataset",
            resume=args.resume,
            force=args.force,
            dp_only=False,
            no_capability_dedup=args.no_capability_dedup,
            calibrate_rss_profile="pen_fp_sp_150",
            no_worker_pool=args.no_worker_pool,
            dry_run=args.dry_run,
        )
        plans["cosmic_sweep"] = sweep_suite.plan_cosmic_sweep_dag(
            sweep_cfg,
            probed_hello,
            cache,
            hasher,
            macro_cache=macro_cache,
            catalog=cosmic_cat,
            base_env=base_env,
            topo=topo,
        )

    if "pass2_native" in suites and selected_by_suite.get("pass2_native"):
        p2_cfg = argparse.Namespace(
            solvers=",".join(selected_by_suite["pass2_native"]),
            profile_set=args.profile_set,
            profiles=args.profiles,
            timings=args.timings,
            episodes=args.episodes_pass2,
            timed3_chunk_episodes=args.timed3_chunk_episodes,
            seed=42,
            env_salt=hex(env_salt),
            max_steps=args.max_steps,
            only_missions=args.only_missions,
            mission_strategy="dualbox",
            no_time_budget_aware=False,
            out_dir=pass2_dir,
            cache_dir=cache.cache_root,
            no_cache=args.no_cache,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            no_pin=args.no_pin,
            homogeneous_ccd=(args.homogeneous_ccd is not None),
            force=args.force,
            dry_run=args.dry_run,
        )
        plans["pass2_native"] = pass2_suite.plan_pass2_native_dag(
            p2_cfg,
            probed_hello,
            cache,
            hasher,
            catalog=pass2_cat,
            selected_ids=selected_by_suite["pass2_native"],
            base_env=base_env,
            stop_event=stop_event,
            active_procs=active_procs,
            procs_lock=procs_lock,
        )

    # Assemble explicit UnifiedDagGraph across all active suites
    dag = UnifiedDagGraph()
    unit_to_node: dict[str, str] = {}
    t0_wall = time.monotonic()

    # 1) Single-craft suites: main, community, waterway200
    for sn in ("main", "community"):
        plan = plans.get(sn)
        if plan is None:
            continue
        pm = plan.meta
        units_by_gkey: dict[str, list[str]] = {}
        for u in plan.units:
            nid = f"compute::{u.unit_id}"
            dag.add_node(
                DagNode(
                    node_id=nid,
                    suite=sn,
                    kind="solve_single",
                    work_unit=u,
                )
            )
            unit_to_node[u.unit_id] = nid
            units_by_gkey.setdefault(u.group_key, []).append(nid)

        # Already-cached macro replays for this suite
        replay_by_gkey: dict[str, list[str]] = {}
        for gkey_r, rmap, hmeta in pm["macro_replay_jobs"]:
            rid_node = f"macro_replay::{gkey_r}"
            sid_r = pm["job_states"][gkey_r]["job"].spec.solver_id

            def _make_replay_unit(
                _gkey: str = gkey_r,
                _rmap: dict[str, dict[str, Any]] = rmap,
                _hmeta: dict[str, Any] | None = hmeta,
                _sid: str = sid_r,
                _sn: SuiteName = sn,
            ) -> WorkUnit:
                return WorkUnit(
                    unit_id=f"macro_replay::{_gkey}",
                    group_key=_gkey,
                    solver_id=_sid,
                    profile=args.single_profile,
                    case_keys=list(_rmap.keys()),
                    req_cores=1,
                    est_ram_gib=0.20,
                    est_wall_s=max(0.2, len(_rmap) * 0.08),
                    schedule_profile=DETERMINISTIC_REPLAY_PROFILE,
                    suite=_sn,
                    payload={"unified_kind": "single_macro_replay", "suite": _sn, "gkey": _gkey, "rmap": _rmap, "hmeta": _hmeta},
                )

            u_r = _make_replay_unit()
            dag.add_node(
                DagNode(
                    node_id=rid_node,
                    suite=sn,
                    kind="macro_replay",
                    work_unit=u_r,
                )
            )
            unit_to_node[u_r.unit_id] = rid_node
            replay_by_gkey.setdefault(gkey_r, []).append(rid_node)

        # Deferred community macro replays depending on main populating macro_solve cache
        if sn == "community":
            for jkey_d, rids_d in pm["deferred_macro_replays"].items():
                gkey_d = f"community::{jkey_d}"
                st_d = pm["job_states"][gkey_d]
                sid_d = st_d["job"].spec.solver_id
                nid_d = f"macro_replay::{gkey_d}#from_main"
                main_asm_dep = f"assemble::main::{sid_d}"

                def _materialize_comm_replay(
                    _gkey: str = gkey_d,
                    _rids: list[str] = list(rids_d),
                    _sid: str = sid_d,
                    _pm: dict[str, Any] = pm,
                ) -> WorkUnit | None:
                    st_loc = _pm["job_states"][_gkey]
                    rmap_loc: dict[str, dict[str, Any]] = {}
                    for rid_k in _rids:
                        mhash = st_loc["macro_hashes"].get(rid_k)
                        if mhash is not None:
                            hit = macro_cache.get(_sid, mhash)
                            if hit is not None:
                                rmap_loc[rid_k] = hit[0]
                    if not rmap_loc:
                        return None
                    return WorkUnit(
                        unit_id=f"macro_replay::{_gkey}#from_main",
                        group_key=_gkey,
                        solver_id=_sid,
                        profile=args.single_profile,
                        case_keys=list(rmap_loc.keys()),
                        req_cores=1,
                        est_ram_gib=0.20,
                        est_wall_s=max(0.2, len(rmap_loc) * 0.08),
                        schedule_profile=DETERMINISTIC_REPLAY_PROFILE,
                        suite="community",
                        payload={
                            "unified_kind": "single_macro_replay",
                            "suite": "community",
                            "gkey": _gkey,
                            "rmap": rmap_loc,
                            "hmeta": probed_hello.get(_sid),
                        },
                    )

                dag.add_node(
                    DagNode(
                        node_id=nid_d,
                        suite="community",
                        kind="macro_replay",
                        deps={main_asm_dep},
                        materialize_fn=_materialize_comm_replay,
                    )
                )
                replay_by_gkey.setdefault(gkey_d, []).append(nid_d)

        # Assemble nodes for every job (including already-skipped existing outputs marked skipped_done)
        for sk in pm["skipped_jobs"]:
            asm_id = f"assemble::{sn}::{sk.job_key}"
            dag.add_node(
                DagNode(
                    node_id=asm_id,
                    suite=sn,
                    kind="assemble_report",
                    is_control_plane=True,
                    output_path=sk.out_path,
                    status="skipped_done",
                )
            )
        for gkey_j, st_j in pm["job_states"].items():
            job_j = st_j["job"]
            asm_id = f"assemble::{gkey_j}"
            deps_j = set(units_by_gkey.get(gkey_j, [])) | set(replay_by_gkey.get(gkey_j, []))
            if sn == "community" and st_j["deferred_unchanged_ids"]:
                deps_j.add(f"assemble::main::{job_j.spec.solver_id}")

            def _make_asm_fn(_pm: dict[str, Any] = pm, _gkey: str = gkey_j, _sid: str = job_j.spec.solver_id):
                def _run(meta_by_solver: dict[str, dict[str, Any]]) -> tuple[bool, str]:
                    return _pm["assemble_one_job"](_gkey, meta_by_solver.get(_sid), elapsed_ref_t0=t0_wall)
                return _run

            dag.add_node(
                DagNode(
                    node_id=asm_id,
                    suite=sn,
                    kind="assemble_report",
                    deps=deps_j,
                    is_control_plane=True,
                    control_fn=_make_asm_fn(),
                    output_path=job_j.out_path,
                )
            )

    # 2) Waterway200 zero-cost control-plane slice_export nodes
    if "waterway200" in plans:
        wplan = plans["waterway200"]
        wpm = wplan.meta
        for sk in wpm["skipped_jobs"]:
            dag.add_node(
                DagNode(
                    node_id=f"slice::waterway200::{sk.job_key}",
                    suite="waterway200",
                    kind="slice_export",
                    is_control_plane=True,
                    output_path=sk.out_path,
                    status="skipped_done",
                )
            )
        for wj in wpm["waterway_slice_jobs"]:
            src_suite = "main" if wj.orb_model_override == "dataset" else "community"
            dep_asm = f"assemble::{src_suite}::{wj.spec.solver_id}"

            def _make_slice_fn(_wj=wj, _wpm=wpm):
                def _run(_meta: dict[str, dict[str, Any]]) -> tuple[bool, str]:
                    ts = time.monotonic()
                    ok_s = single_suite.try_slice_waterway200_from_existing(
                        _wj,
                        episodes_normal=args.episodes_normal,
                        episodes_expert=args.episodes_expert,
                        max_steps=args.max_steps,
                        profile=args.single_profile,
                        final_dir=_wpm["eff_final_dir"],
                        community_dir=_wpm["eff_community_dir"],
                    )
                    if not ok_s:
                        return (False, f"missing source report for waterway200 slice {_wj.job_key}")
                    return (True, f"[SLICE] {single_suite.format_done_line(_wj.job_key, time.monotonic() - ts, _wj.out_path)}")
                return _run

            dag.add_node(
                DagNode(
                    node_id=f"slice::waterway200::{wj.job_key}",
                    suite="waterway200",
                    kind="slice_export",
                    deps={dep_asm},
                    is_control_plane=True,
                    control_fn=_make_slice_fn(),
                    output_path=wj.out_path,
                )
            )
        # Fallback compute units if waterway200 had no matching main/community source
        w_units_by_gkey: dict[str, list[str]] = {}
        for u in wplan.units:
            nid = f"compute::{u.unit_id}"
            dag.add_node(DagNode(node_id=nid, suite="waterway200", kind="solve_single", work_unit=u))
            unit_to_node[u.unit_id] = nid
            w_units_by_gkey.setdefault(u.group_key, []).append(nid)
        for gkey_j, st_j in wpm["job_states"].items():
            job_j = st_j["job"]
            def _make_w_asm(_wpm=wpm, _gk=gkey_j, _sid=job_j.spec.solver_id):
                def _run(meta_by_solver: dict[str, dict[str, Any]]) -> tuple[bool, str]:
                    return _wpm["assemble_one_job"](_gk, meta_by_solver.get(_sid), elapsed_ref_t0=t0_wall)
                return _run
            dag.add_node(
                DagNode(
                    node_id=f"assemble::{gkey_j}",
                    suite="waterway200",
                    kind="assemble_report",
                    deps=set(w_units_by_gkey.get(gkey_j, [])),
                    is_control_plane=True,
                    control_fn=_make_w_asm(),
                    output_path=job_j.out_path,
                )
            )

    # 3) Cosmic Pass 1 Sweep -> Macro Replay (_150 -> _175) -> Assemble -> Cosmic DP
    if "cosmic_sweep" in plans:
        splan = plans["cosmic_sweep"]
        spm = splan.meta
        group_info = spm["group_info"]
        sweep_units_by_gkey: dict[str, list[str]] = {}
        case_to_unit_node: dict[tuple[str, str], str] = {}

        for u in splan.units:
            nid = f"compute::{u.unit_id}"
            dag.add_node(DagNode(node_id=nid, suite="cosmic_sweep", kind="solve_sweep", work_unit=u))
            unit_to_node[u.unit_id] = nid
            sweep_units_by_gkey.setdefault(u.group_key, []).append(nid)
            for ck in u.case_keys:
                case_to_unit_node[(u.group_key, ck)] = nid

        # Identify which dst_gkeys need macro_replay batches and which upstream solve_sweep nodes they depend on
        replay_deps_by_dst: dict[str, set[str]] = {}
        replay_needed_dsts: set[str] = set(spm["cached_macro_replay_batches"].keys())
        for (src_gk, src_ck), dep_list in spm["macro_replay_dependents"].items():
            src_nid = case_to_unit_node.get((src_gk, src_ck))
            for dst_gk, _dc in dep_list:
                replay_needed_dsts.add(dst_gk)
                if src_nid:
                    replay_deps_by_dst.setdefault(dst_gk, set()).add(src_nid)

        clone_deps_by_dst: dict[str, set[str]] = {}
        for (src_gk, src_ck), dep_list in spm["clone_dependents"].items():
            src_nid = case_to_unit_node.get((src_gk, src_ck))
            if src_nid:
                for dst_gk, _dc in dep_list:
                    clone_deps_by_dst.setdefault(dst_gk, set()).add(src_nid)

        replay_node_by_gkey: dict[str, str] = {}
        for dst_gk in sorted(replay_needed_dsts):
            dg = group_info[dst_gk]
            sid_d = dg["spec"].solver_id
            r_nid = f"macro_replay::cosmic_sweep::{dst_gk}"
            deps_r = set(replay_deps_by_dst.get(dst_gk, set()))

            def _make_sweep_replay_mat(_dst_gk: str = dst_gk, _sid: str = sid_d, _spm: dict[str, Any] = spm):
                def _mat() -> WorkUnit | None:
                    # Collect both cached macro hits and freshly solved canonical macros for this dst_gk
                    rmap: dict[str, dict[str, Any]] = dict(
                        _spm["cached_macro_replay_batches"].get(_dst_gk) or {}
                    )
                    for (sgk, sck), dlist in _spm["macro_replay_dependents"].items():
                        sg = _spm["group_info"][sgk]
                        if sg["failed"]:
                            continue
                        scase = sg["cases_by_key"].get(sck)
                        if scase is None:
                            continue
                        scinfo = sg["cinfo_by_key"][sck]
                        sgood = bool((scinfo.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
                        for dgk_i, dc_i in dlist:
                            if dgk_i != _dst_gk:
                                continue
                            dgood = bool((dc_i.canonical_payload.get("crafter") or {}).get("splendorous_good_bonus", False))
                            if not scase.get("supported") or (dgood == sgood and scase.get("macro_actions") is None):
                                _spm["materialize_clones"]()
                                dg_loc = _spm["group_info"][dgk_i]
                                with dg_loc["lock"]:
                                    dg_loc["cases_by_key"][dc_i.case_key] = sweep_suite.clone_sweep_case_result(scase, dc_i)
                            else:
                                rmap[dc_i.case_key] = sweep_suite.make_reused_macro_entry(scase)
                    if not rmap:
                        return None
                    return WorkUnit(
                        unit_id=f"macro_replay::cosmic_sweep::{_dst_gk}",
                        group_key=_dst_gk,
                        solver_id=_sid,
                        profile=_spm["group_info"][_dst_gk]["profile"],
                        case_keys=list(rmap.keys()),
                        req_cores=1,
                        est_ram_gib=0.20,
                        est_wall_s=max(0.2, len(rmap) * 0.05),
                        schedule_profile=DETERMINISTIC_REPLAY_PROFILE,
                        suite="cosmic_sweep",
                        payload={"unified_kind": "sweep_macro_replay", "dst_gkey": _dst_gk, "rmap": rmap},
                    )
                return _mat

            # If replay has no upstream compute deps (pure macro_solve cache hit), materialize immediately!
            mat_fn = _make_sweep_replay_mat()
            initial_u = mat_fn() if not deps_r else None
            dag.add_node(
                DagNode(
                    node_id=r_nid,
                    suite="cosmic_sweep",
                    kind="macro_replay",
                    deps=deps_r,
                    work_unit=initial_u,
                    materialize_fn=None if initial_u is not None else mat_fn,
                )
            )
            if initial_u is not None:
                unit_to_node[initial_u.unit_id] = r_nid
            replay_node_by_gkey[dst_gk] = r_nid

        for gkey_s, g_s in group_info.items():
            sid_s = g_s["spec"].solver_id
            asm_nid = f"assemble::cosmic_sweep::{gkey_s}"
            asm_deps = set(sweep_units_by_gkey.get(gkey_s, [])) | set(clone_deps_by_dst.get(gkey_s, set()))
            if gkey_s in replay_node_by_gkey:
                asm_deps.add(replay_node_by_gkey[gkey_s])

            def _make_sweep_asm(_spm=spm, _gk=gkey_s, _sid=sid_s):
                def _run(meta_by_solver: dict[str, dict[str, Any]]) -> tuple[bool, str]:
                    _spm["materialize_clones"]()
                    _, ok_s, msg_s = _spm["assemble_one_sweep"](_gk, meta_by_solver.get(_sid))
                    return (ok_s, msg_s)
                return _run

            dag.add_node(
                DagNode(
                    node_id=asm_nid,
                    suite="cosmic_sweep",
                    kind="assemble_report",
                    deps=asm_deps,
                    is_control_plane=True,
                    control_fn=_make_sweep_asm(),
                    output_path=g_s["sweep_path"],
                )
            )

            dp_nid = f"cosmic_dp::cosmic_sweep::{gkey_s}"
            def _make_dp_mat(_gk=gkey_s, _sid=sid_s, _prof=g_s["profile"]):
                def _mat() -> WorkUnit:
                    return WorkUnit(
                        unit_id=f"cosmic_dp::cosmic_sweep::{_gk}",
                        group_key=_gk,
                        solver_id=_sid,
                        profile=_prof,
                        case_keys=[_gk],
                        req_cores=1,
                        est_ram_gib=0.15,
                        est_wall_s=0.3,
                        schedule_profile=DETERMINISTIC_REPLAY_PROFILE,
                        suite="cosmic_sweep",
                        payload={"unified_kind": "cosmic_dp", "gkey": _gk},
                    )
                return _mat

            dag.add_node(
                DagNode(
                    node_id=dp_nid,
                    suite="cosmic_sweep",
                    kind="cosmic_dp",
                    deps={asm_nid},
                    materialize_fn=_make_dp_mat(),
                    output_path=g_s["dp_path"],
                )
            )

    # 4) Cosmic Pass 2 Native -> Assemble
    if "pass2_native" in plans:
        p2plan = plans["pass2_native"]
        p2pm = p2plan.meta
        p2_units_by_gkey: dict[str, list[str]] = {}
        for u in p2plan.units:
            nid = f"compute::{u.unit_id}"
            dag.add_node(DagNode(node_id=nid, suite="pass2_native", kind="solve_pass2", work_unit=u))
            unit_to_node[u.unit_id] = nid
            p2_units_by_gkey.setdefault(u.group_key, []).append(nid)
        for gkey_p, g_p in p2pm["report_groups"].items():
            sid_p = g_p["spec"].solver_id
            asm_nid = f"assemble::pass2_native::{gkey_p}"
            def _make_p2_asm(_p2pm=p2pm, _gk=gkey_p, _sid=sid_p):
                def _run(meta_by_solver: dict[str, dict[str, Any]]) -> tuple[bool, str]:
                    return _p2pm["assemble_one_group"](_gk, meta_by_solver.get(_sid))
                return _run
            dag.add_node(
                DagNode(
                    node_id=asm_nid,
                    suite="pass2_native",
                    kind="assemble_report",
                    deps=set(p2_units_by_gkey.get(gkey_p, [])),
                    is_control_plane=True,
                    control_fn=_make_p2_asm(),
                    output_path=g_p["out_path"],
                )
            )

    dag.finalize_edges()
    return {
        "suites": suites,
        "out_root": out_root,
        "selected_by_suite": selected_by_suite,
        "probed_hello": probed_hello,
        "plans": plans,
        "dag": dag,
        "unit_to_node": unit_to_node,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    args.no_pin = resolve_effective_no_pin(args.no_pin, prefix="[unified]")
    policy = get_policy(args.scheduler, args.scheduler_opt)
    topo = HostCpuTopology.detect()

    out_root = Path(args.out_root) if args.out_root is not None else (BASE / "results")
    cache_dir = (
        Path(args.cache_dir)
        if args.cache_dir is not None
        else ((out_root / ".case_cache") if args.out_root is not None else DEFAULT_CACHE_ROOT)
    )
    cache = CaseCache(cache_root=cache_dir, enabled=(not args.no_cache))
    macro_cache = MacroSolveCache(cache_root=cache_dir, enabled=(not args.no_cache))
    if args.prune_cache_days is not None:
        removed = cache.prune_older_than_days(args.prune_cache_days)
        print(f"[unified] pruned {removed} cache file(s) older than {args.prune_cache_days} days", flush=True)

    hasher = ContentHasher(BASE)
    base_env = os.environ.copy()
    for k in ("NIX_LDFLAGS", "NIX_CFLAGS_LINK", "NIX_CFLAGS_COMPILE"):
        base_env.pop(k, None)
    base_env["BENCH_ROOT"] = str(BASE)

    stop_event = threading.Event()
    active_procs: set[Any] = set()
    procs_lock = threading.Lock()

    t_all0 = time.monotonic()
    ctx = build_unified_dag(
        args,
        topo=topo,
        cache=cache,
        macro_cache=macro_cache,
        hasher=hasher,
        base_env=base_env,
        stop_event=stop_event,
        active_procs=active_procs,
        procs_lock=procs_lock,
    )
    dag: UnifiedDagGraph = ctx["dag"]
    plans: dict[SuiteName, SuiteDagPlan] = ctx["plans"]
    unit_to_node: dict[str, str] = ctx["unit_to_node"]
    suites: list[SuiteName] = ctx["suites"]

    run_id = compute_run_id(
        {
            "suites": suites,
            "solvers": args.solvers,
            "profile_set": args.profile_set,
            "profiles": args.profiles,
            "single_profile": args.single_profile,
            "episodes": [args.episodes_normal, args.episodes_expert, args.episodes_sweep, args.episodes_pass2],
            "timings": args.timings,
            "env_salt": str(args.env_salt),
            "max_steps": args.max_steps,
            "out_root": str(out_root.resolve()),
        }
    )
    state_file = out_root / ".unified_runs" / run_id / "state.jsonl"
    journal = UnifiedRunJournal(state_file, enabled=(args.resume and not args.force and not args.dry_run))
    resumed_count = journal.load()

    # Apply journal resume ONLY for output-backed nodes (compute shards rely on content-addressed
    # L3 cache so dynamic re-sharding after partial cache hits can never skip uncached recipes/cases).
    if resumed_count > 0:
        for nid, node in dag.nodes.items():
            if node.status == "pending" and nid in journal.completed_nodes:
                if node.output_path is not None and node.output_path.is_file() and node.output_path.stat().st_size > 0:
                    node.status = "skipped_done"

    if args.dag_dot is not None:
        dag.export_dot(args.dag_dot)
        print(f"[unified] exported DAG DOT ({len(dag.nodes)} nodes) -> {args.dag_dot}", flush=True)

    # Collect initial ready compute WorkUnits (those whose deps are already satisfied)
    initial_units: list[WorkUnit] = []
    for nid, node in dag.nodes.items():
        if node.status == "pending" and (not node.is_control_plane) and node.work_unit is not None and dag.is_ready(nid):
            initial_units.append(node.work_unit)

    def unified_calibration_factory(
        solver_id: str,
        solver_units: list[WorkUnit],
        calib_episodes: int,
        calib_recipe: str,
    ) -> WorkUnit | None:
        # Priority per spec: main -> cosmic_sweep -> community -> waterway200 -> pass2_native
        for sn in ("main", "cosmic_sweep", "community", "waterway200", "pass2_native"):
            pl = plans.get(sn)
            if pl is None or pl.calibration_factory is None:
                continue
            sub = [u for u in solver_units if u.suite == sn and not (isinstance(u.payload, dict) and "unified_kind" in u.payload)]
            if sub:
                cu = pl.calibration_factory(solver_id, sub, calib_episodes, calib_recipe)
                if cu is not None:
                    return cu
        return None

    print(
        f"[unified] run_id={run_id} | scheduler={policy.name} | suites={suites} | "
        f"dag_nodes={len(dag.nodes)} | initial_compute_units={len(initial_units)} | "
        f"resumed_nodes={resumed_count} | out_root={out_root}",
        flush=True,
    )

    if args.dry_run:
        stages = policy.plan_pools(
            initial_units,
            topo,
            max_cores=args.max_cores,
            max_ram_gib=args.max_ram_gib,
            homogeneous_ccd=args.homogeneous_ccd,
            enable_calibration=not args.no_latency_calibration,
            calibration_factory=unified_calibration_factory,
        )
        for st in stages:
            print(
                f"  [STAGE] {st.stage_id:20s} units={len(st.units):4d} slots={st.pool_spec.target_slots} "
                f"smt={st.pool_spec.allow_smt} excl={st.exclusive_stage}",
                flush=True,
            )
            for i, u in enumerate(sorted(st.units, key=lambda x: policy.sort_key(x, st))[:25], 1):
                print(
                    f"    [{i:2d}] [{u.suite:12s}] {u.unit_id:54s} "
                    f"cores={u.req_cores} ram={u.est_ram_gib:4.2f}GiB est={u.est_wall_s:6.1f}s",
                    flush=True,
                )
            if len(st.units) > 25:
                print(f"    ... ({len(st.units) - 25} more work units)", flush=True)
        kind_counts: dict[str, int] = {}
        for n in dag.nodes.values():
            kind_counts[n.kind] = kind_counts.get(n.kind, 0) + 1
        print(f"[unified] DRY-RUN node breakdown: {kind_counts}", flush=True)
        return 0

    # Ensure output directories exist for active single-craft suites
    for sn in ("main", "community", "waterway200"):
        pl = plans.get(sn)
        if pl is not None:
            pl.meta["out_dir"].mkdir(parents=True, exist_ok=True)
            pl.meta["shard_dir"].mkdir(parents=True, exist_ok=True)
            pl.meta["log_dir"].mkdir(parents=True, exist_ok=True)

    dag_lock = threading.Lock()
    failures: list[tuple[str, str]] = []
    report_meta_by_solver: dict[str, dict[str, Any]] = {}
    active_worker_pools: list[PersistentWorkerPool] = []

    def _sig_handler(_signum: int, _frame: object) -> None:
        stop_event.set()
        with procs_lock:
            for p in list(active_procs):
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                except OSError:
                    pass
        for wp in list(active_worker_pools):
            try:
                wp.close_all()
            except Exception:
                pass

    prev_int = signal.signal(signal.SIGINT, _sig_handler)
    prev_term = signal.signal(signal.SIGTERM, _sig_handler)

    def _drain_control_plane_locked(
        meta_sink: dict[str, dict[str, Any]],
        *,
        allow_assemble_suites: set[SuiteName] | None = None,
    ) -> list[WorkUnit]:
        """Run ready control-plane nodes immediately and return newly unlocked compute WorkUnits."""
        unlocked_units: list[WorkUnit] = []
        progressed = True
        while progressed:
            progressed = False
            for nid, node in list(dag.nodes.items()):
                if not dag.is_ready(nid):
                    continue
                if node.is_control_plane:
                    # Wait for calibration metadata before finalizing reports when requested
                    if (
                        allow_assemble_suites is not None
                        and node.kind == "assemble_report"
                        and node.suite not in allow_assemble_suites
                    ):
                        continue
                    node.status = "running"
                    ok_c, msg_c = (
                        node.control_fn(meta_sink) if node.control_fn is not None else (True, "noop")
                    )
                    if ok_c:
                        node.status = "done"
                        journal.record(nid, "done", output_path=node.output_path, detail=msg_c[:120])
                        if msg_c:
                            print(f"  [CTRL] {nid}: {msg_c}", flush=True)
                    else:
                        node.status = "failed"
                        failures.append((nid, msg_c))
                        print(f"  [CTRL FAIL] {nid}: {msg_c}", file=sys.stderr, flush=True)
                    progressed = True
                elif node.work_unit is None and node.materialize_fn is not None:
                    node.status = "running"
                    u_new = node.materialize_fn()
                    if u_new is None:
                        node.status = "done"
                        journal.record(nid, "done", output_path=node.output_path, detail="empty-materialized")
                        progressed = True
                    else:
                        node.work_unit = u_new
                        unit_to_node[u_new.unit_id] = nid
                        unlocked_units.append(u_new)
                        progressed = True
        return unlocked_units

    def execute_unified_unit(
        unit: WorkUnit,
        pinned_cores: list[int],
        stage: Any = None,
        worker_pool: PersistentWorkerPool | None = None,
        ctrl_cores: list[int] | None = None,
    ) -> tuple[bool, str, Any]:
        if stop_event.is_set():
            return (False, "cancelled", None)

        if isinstance(unit.payload, dict) and "unified_kind" in unit.payload:
            ukind = unit.payload["unified_kind"]
            if ukind == "single_macro_replay":
                pl = plans[unit.payload["suite"]]
                _, ok_r, msg_r = pl.meta["run_single_macro_replay"](
                    unit.payload["gkey"],
                    unit.payload["rmap"],
                    unit.payload["hmeta"],
                    ctrl_cores=ctrl_cores,
                )
                return (ok_r, msg_r, None)
            if ukind == "sweep_macro_replay":
                pl = plans["cosmic_sweep"]
                _, ok_r, msg_r = pl.meta["run_macro_replay_batch"](
                    unit.payload["dst_gkey"],
                    unit.payload["rmap"],
                    ctrl_cores=ctrl_cores,
                )
                return (ok_r, msg_r, None)
            if ukind == "cosmic_dp":
                pl = plans["cosmic_sweep"]
                _, ok_d, msg_d = pl.meta["run_dp_one"](unit.payload["gkey"])
                return (ok_d, msg_d, None)
            return (False, f"unknown unified_kind: {ukind}", None)

        pl = plans[unit.suite]  # type: ignore[index]
        return pl.execute_fn(unit, pinned_cores, stage, worker_pool, ctrl_cores)

    # Note: assemble_report nodes for suites whose reports carry calibration metadata wait
    # until post_calibrate() finishes ONLY when calibration is enabled; streaming main->community
    # and sweep->dp can always assemble immediately when calibration is not active for that solver.
    defer_assemble_until_post_calib = (
        (not args.no_latency_calibration)
        and (policy.name in ("dual-pool-16p", "dual-pool-smt24", "hetero-14p"))
    )

    try:
        # Unlock any control-plane nodes that are already ready (e.g. 100% cache hit!)
        with dag_lock:
            early_unlocked = _drain_control_plane_locked(
                report_meta_by_solver,
                allow_assemble_suites=(set() if defer_assemble_until_post_calib else None),
            )
            initial_units.extend(early_unlocked)

        def on_done(res: WorkResult, done_n: int, tot_n: int) -> list[WorkUnit] | None:
            mark = "OK" if res.ok else "FAIL"
            print(
                f"  [{done_n:3d}/{tot_n}] [{mark}] [{res.unit.suite:12s}] {res.unit.unit_id:50s} "
                f"({res.elapsed_s:6.1f}s) {res.message}",
                flush=True,
            )
            if not res.ok:
                failures.append((res.unit.unit_id, res.message))
            if res.unit.is_calibration:
                return None

            followups: list[WorkUnit] = []
            # Handle dynamic bool_only MM chain followups for cosmic_sweep
            if res.ok and res.unit.suite == "cosmic_sweep" and "cosmic_sweep" in plans:
                mm_fu = plans["cosmic_sweep"].meta["handle_mm_chain_followup"](res)
                if mm_fu:
                    with dag_lock:
                        asm_id = f"assemble::cosmic_sweep::{res.unit.group_key}"
                        for fu in mm_fu:
                            fu_nid = f"compute::{fu.unit_id}"
                            dag.add_node(DagNode(node_id=fu_nid, suite="cosmic_sweep", kind="solve_sweep", work_unit=fu))
                            unit_to_node[fu.unit_id] = fu_nid
                            dag.add_edge(fu_nid, asm_id)
                    followups.extend(mm_fu)

            with dag_lock:
                nid = unit_to_node.get(res.unit.unit_id)
                if nid is not None and nid in dag.nodes:
                    dag.nodes[nid].status = "done" if res.ok else "failed"
                    if res.ok:
                        journal.record(nid, "done", output_path=dag.nodes[nid].output_path)
                # Stream main/sweep assemblies immediately so community/waterway200/DP unlock early
                stream_suites: set[SuiteName] | None = (
                    {"main", "cosmic_sweep"} if defer_assemble_until_post_calib else None
                )
                followups.extend(
                    _drain_control_plane_locked(report_meta_by_solver, allow_assemble_suites=stream_suites)
                )
            return followups or None

        def on_stage_start(st, cp) -> None:
            print(
                f"[unified][STAGE] {st.stage_id} | units={len(st.units)} | slots={cp.capacity} "
                f"(smt={cp.allow_smt}, cores={cp.managed_cores}, control={cp.control_cores})",
                flush=True,
            )

        def wp_factory(cp, ctrl) -> PersistentWorkerPool | None:
            if args.no_worker_pool:
                return None
            wp = PersistentWorkerPool(
                cosmic_common.RUNNER,
                BASE,
                base_env,
                runner_pin_cores=ctrl,
                max_idle_workers=max(4, min(12, cp.capacity)),
            )
            active_worker_pools.append(wp)
            return wp

        if initial_units and not stop_event.is_set():
            summary = run_with_policy(
                policy=policy,
                units=initial_units,
                topo=topo,
                execute_fn=execute_unified_unit,
                max_cores=args.max_cores,
                max_ram_gib=args.max_ram_gib,
                homogeneous_ccd=args.homogeneous_ccd,
                enable_calibration=not args.no_latency_calibration,
                calibration_factory=unified_calibration_factory,
                on_complete=on_done,
                on_stage_start=on_stage_start,
                worker_pool_factory=wp_factory,
                no_pin=args.no_pin,
            )
            report_meta_by_solver.update(summary.report_meta_by_solver)
            if not summary.calibration.ok:
                for mm in summary.calibration.bit_mismatches:
                    print(f"[CALIB-MISMATCH] {mm}", file=sys.stderr, flush=True)
                    failures.append(("calibration", mm))

        # Post-policy DAG drain: materialize & execute any remaining macro_replay, assemble_report,
        # slice_export, and cosmic_dp nodes (and refresh metadata with post_calibrate fields).
        if not stop_event.is_set():
            # If early-assembled reports need calibration metadata attached, re-stamp them cleanly
            if report_meta_by_solver:
                for nid, node in dag.nodes.items():
                    if node.kind == "assemble_report" and node.status == "done" and node.output_path and node.output_path.is_file():
                        try:
                            doc = json.loads(node.output_path.read_text(encoding="utf-8"))
                            sid_doc = (doc.get("meta") or {}).get("solver_id")
                            extra_m = report_meta_by_solver.get(str(sid_doc))
                            if extra_m:
                                doc["meta"].update(extra_m)
                                tmp_p = node.output_path.with_suffix(f".json.tmp.{os.getpid()}")
                                tmp_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
                                os.replace(tmp_p, node.output_path)
                        except (OSError, json.JSONDecodeError):
                            pass

            while not stop_event.is_set():
                with dag_lock:
                    rem_units = _drain_control_plane_locked(report_meta_by_solver, allow_assemble_suites=None)
                if not rem_units:
                    break
                # Run unlocked downstream replay/DP units in parallel
                max_w = min(8, max(1, args.max_cores), len(rem_units))
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
                    fmap = {
                        ex.submit(execute_unified_unit, u, [], None, None, None): u
                        for u in rem_units
                    }
                    for fut in concurrent.futures.as_completed(fmap):
                        u = fmap[fut]
                        ok_u, msg_u, _ = fut.result()
                        with dag_lock:
                            nid = unit_to_node.get(u.unit_id)
                            if nid and nid in dag.nodes:
                                dag.nodes[nid].status = "done" if ok_u else "failed"
                                if ok_u:
                                    journal.record(nid, "done", output_path=dag.nodes[nid].output_path)
                        if ok_u:
                            print(f"  [DAG-POST OK] {u.unit_id}: {msg_u}", flush=True)
                        else:
                            failures.append((u.unit_id, msg_u))
                            print(f"  [DAG-POST FAIL] {u.unit_id}: {msg_u}", file=sys.stderr, flush=True)
    finally:
        for wp in active_worker_pools:
            wp.close_all()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    elapsed = time.monotonic() - t_all0
    done_nodes = sum(1 for n in dag.nodes.values() if n.status in ("done", "skipped_done"))
    if stop_event.is_set():
        print(
            f"\n[unified] INTERRUPTED after {elapsed:.1f}s ({done_nodes}/{len(dag.nodes)} nodes settled; "
            f"re-run with --resume to continue from {state_file})",
            file=sys.stderr,
            flush=True,
        )
        return 130

    print(
        f"\n[unified] COMPLETE in {elapsed:.1f}s | nodes={done_nodes}/{len(dag.nodes)} | "
        f"failures={len(failures)} | out_root={out_root}",
        flush=True,
    )
    if failures:
        for k, msg in failures:
            print(f"  FAILED: {k}: {msg}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
