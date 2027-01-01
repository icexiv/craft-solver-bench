#!/usr/bin/env python3
"""
FF14 7.x 宇宙探索任务（两回评测体系）报告、CSV 与无头图表生成脚本。

同时消费两套独立结果：
  - 第 1 回（离线 DP）：runner `--mode cosmic-dp` 产出的 `CosmicDpReport` JSON
    （全 13 家求解器的 `dp_optimal` + `even_cap` / `passthrough` / `zero_duty` 对照）
  - 第 2 回（原生调度）：runner `--mode mission --mission-policy native` 产出的
    `MissionBenchmarkReport` JSON（原生支持 Protocol v2 `mission_context` 的求解器）

输出（默认独立于常规 45 题单炉报告，支持 --out-dir 隔离输出）：
  - CSV 汇总表：results/cosmic_tables/*.csv
  - 高清无头图表：viz/cosmic_charts/fig_c1..c6.png（matplotlib Agg 后端，零 GUI）
  - 独立报告：docs/reports/cosmic-mission.md
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime
import json
import math
import multiprocessing as mp
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Strictly headless Agg backend before importing pyplot (zero GUI windows).
os.environ.setdefault("MPLBACKEND", "Agg")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import theme as VIZ_THEME

try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch
except ImportError:
    print(
        "[ERROR] matplotlib is required for headless chart generation.\n"
        "Run via Nix: nix shell --impure --expr "
        "'let pkgs = import (builtins.getFlake \"nixpkgs\") {}; in pkgs.python3.withPackages (p: [p.matplotlib])' "
        "-c python3 viz/generate_cosmic_report.py ...",
        file=sys.stderr,
    )
    sys.exit(1)

ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DEFAULT_DATASET = ROOT / "dataset/cosmic_missions_7x.json"
DEFAULT_DP_DIR = ROOT / "results/cosmic_dp"
FALLBACK_DP_DIR = ROOT / "results/cosmic_sweep"
DEFAULT_ONLINE_DIR = ROOT / "results/cosmic_mission"
DEFAULT_PERF_DIR = ROOT / "results/perf_microbench/default"

STANDARD_MISSION_TYPES = {"fixed_chain", "fixed_multi", "limited_multi_score"}
TIMED3_MISSION_TYPES = {"score_timed_3stage"}

PROFILE_ALIASES: dict[str, str] = {
    "era_bis_bare": "pen_no_ns_150",
    "era_bis": "pen_fp_ns_150",
    "current_lv100_175tool": "pen_fp_ns_175",
}

ORTHOGONAL_16_ORDER: tuple[str, ...] = (
    "pen_fp_sp_175",
    "pen_fp_sp_150",
    "pen_fp_ns_175",
    "pen_fp_ns_150",
    "pen_no_sp_175",
    "pen_no_sp_150",
    "pen_no_ns_175",
    "pen_no_ns_150",
    "unm_fp_sp_175",
    "unm_fp_sp_150",
    "unm_fp_ns_175",
    "unm_fp_ns_150",
    "unm_no_sp_175",
    "unm_no_sp_150",
    "unm_no_ns_175",
    "unm_no_ns_150",
)

CORE4_PROFILES: tuple[str, ...] = (
    "pen_fp_sp_175",
    "pen_fp_ns_150",
    "pen_no_ns_150",
    "unm_fp_sp_150",
)

PROFILE_ORDER = ("current_lv100_175tool", "era_bis", "era_bis_bare") + ORTHOGONAL_16_ORDER

PROFILE_FACTORS: dict[str, tuple[bool, bool, bool, bool]] = {
    f"{'pen' if m else 'unm'}_{'fp' if f else 'no'}_{'sp' if s else 'ns'}_{'175' if t else '150'}": (m, f, s, t)
    for m in (False, True)
    for f in (False, True)
    for s in (False, True)
    for t in (False, True)
}

PROFILE_LABELS: dict[str, str] = {
    "current_lv100_175tool": "现行 7.55 毕业装 + 1.75x 宇宙主手",
    "era_bis": "同期毕业装 + 食物爆发药（标准 1.5x 球）",
    "era_bis_bare": "同期裸装（无食药，高区分度）",
    **{
        pid: (
            f"{'禁断' if m else '无禁断'} · {'食药' if f else '无食药'} · "
            f"{'专家' if s else '非专家'} · {'1.75x' if t else '1.5x'}"
        )
        for pid, (m, f, s, t) in PROFILE_FACTORS.items()
    },
}

PROFILE_SHORT_LABELS: dict[str, str] = {
    "current_lv100_175tool": "7.55 毕业+1.75x",
    "era_bis": "同期毕业+食药",
    "era_bis_bare": "同期裸装",
    **{
        pid: (
            f"{'禁' if m else '白'}/{'药' if f else '素'}/"
            f"{'专' if s else '普'}/{'1.75' if t else '1.5'}"
        )
        for pid, (m, f, s, t) in PROFILE_FACTORS.items()
    },
}

FACTOR_SPECS: tuple[tuple[str, int, str], ...] = (
    ("melded", 0, "禁断 (pen − unm)"),
    ("food_potion", 1, "食药 (fp − no)"),
    ("specialist", 2, "专家证 (sp − ns)"),
    ("tool_175", 3, "1.75× 主手 (175 − 150)"),
)
PASS1_POLICIES = ("dp_optimal", "even_cap", "passthrough", "zero_duty")
POLICY_LABELS = {
    "dp_optimal": "理论最优分配 (dp_optimal)",
    "even_cap": "均分充能上限 (even_cap)",
    "passthrough": "无限制直通 (passthrough)",
    "zero_duty": "禁用限定技能 (zero_duty)",
    "native": "原生任务规划 (native)",
}

# Consistent repo-wide solver styling imported from viz/theme.py.
SOLVER_STYLE: dict[str, dict[str, Any]] = VIZ_THEME.SOLVER_PALETTE
FALLBACK_COLORS = list(VIZ_THEME.FALLBACK_COLORS)
CJK_FONT_CANDIDATES = VIZ_THEME.CJK_FONT_CANDIDATES


_MPL_CONFIGURED = False
_FORK_CHART_ARGS: dict[str, tuple[Any, ...]] = {}


def _get_mp_context() -> mp.context.BaseContext:
    if "fork" in mp.get_all_start_methods():
        return mp.get_context("fork")
    return mp.get_context()


def configure_matplotlib_style() -> str:
    """Configure headless matplotlib style via shared viz/theme.py."""
    global _MPL_CONFIGURED
    chosen = VIZ_THEME.configure_matplotlib()
    _MPL_CONFIGURED = True
    return chosen


def canonical_base_solver_id(solver_id: str) -> str:
    return VIZ_THEME.canonical_base_solver_id(solver_id)


def pass2_variant_kind(solver_id: str) -> str:
    return VIZ_THEME.pass2_variant_kind(solver_id)


def pass2_variant_label(solver_id: str) -> str:
    return VIZ_THEME.pass2_variant_label(solver_id)


def solver_display_label(solver_id: str, fallback: str | None = None) -> str:
    return VIZ_THEME.solver_display_label(solver_id, fallback)


def solver_color(solver_id: str) -> str:
    return VIZ_THEME.solver_color(solver_id)


def solver_sort_order(solver_id: str) -> tuple[int, str]:
    return VIZ_THEME.solver_sort_order(solver_id)


# -----------------------------------------------------------------------------
# Normalized internal data model (aligns Pass 1 DP & Pass 2 Online identically)
# -----------------------------------------------------------------------------


@dataclass
class MissionMeta:
    id: str
    mission_id: int
    unit_tag: str
    name_zh: str
    planet: str
    patch: str
    category: str
    mission_type: str
    time_limit_sec: int
    duty_action_zh: str
    total_duty_charges: int
    bronze_score: int
    silver_score: int
    gold_score: int
    is_timed_3stage: bool


@dataclass
class MissionMetrics:
    mission_id_str: str
    unit_num: int
    mission_type: str
    supported: bool
    unsupported_reason: str | None
    gold_rate: float | None = None
    silver_or_better_rate: float | None = None
    bronze_or_better_rate: float | None = None
    mission_fail_rate: float | None = None
    expected_score: float | None = None
    shadow_score: float | None = None
    first_round_gold_rate: float | None = None
    spare_recovery_gold_rate: float | None = None
    stage1_rate: float | None = None
    stage2_rate: float | None = None
    avg_crafts: float | None = None
    avg_completed_crafts: float | None = None
    avg_charges_used: float | None = None
    avg_time_unlocked_sec: float | None = None
    avg_charges_unlocked: float | None = None
    gcd_overrun_sec: float | None = None
    optimal_first_craft_c: int | None = None


@dataclass
class SolverPolicyRun:
    pass_name: str  # "pass1_dp" or "pass2_online"
    profile: str
    timing: str  # "standard_live" or "ideal_gcd"
    policy: str  # "dp_optimal", "even_cap", "passthrough", "zero_duty", "native", ...
    solver_id: str
    base_solver_id: str
    solver_label: str
    solver_mode: str
    episodes: int
    peak_rss_mib: float
    total_cpu_core_ms: float
    source_path: str
    per_mission: dict[str, MissionMetrics] = field(default_factory=dict)
    step_ms_mean: float | None = None
    step_ms_p50: float | None = None
    step_ms_p95: float | None = None
    perf_source: str = "full_run"
    perf_host_tag: str = ""


@dataclass
class Standard7Agg:
    supported: int
    total: int
    gold_rate: float | None
    silver_or_better_rate: float | None
    bronze_or_better_rate: float | None
    expected_score: float | None
    first_round_gold_rate: float | None
    spare_recovery_gold_rate: float | None
    avg_crafts: float | None
    avg_charges_used: float | None


@dataclass
class Timed3Agg:
    supported: int
    total: int
    expected_score: float | None
    shadow_score: float | None
    shadow_penalty: float | None
    stage1_rate: float | None
    stage2_rate: float | None
    avg_completed_crafts: float | None
    avg_charges_used: float | None
    avg_time_unlocked_sec: float | None
    avg_charges_unlocked: float | None


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _mean_opt(values: list[float | None]) -> float | None:
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return None
    return sum(valid) / len(valid)


# -----------------------------------------------------------------------------
# Dataset & JSON loaders
# -----------------------------------------------------------------------------


def load_dataset_missions(dataset_path: Path) -> list[MissionMeta]:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    out: list[MissionMeta] = []
    for m in raw.get("missions", []):
        da = m.get("duty_action") or {}
        if isinstance(da, dict):
            da_zh = da.get("name_zh") or da.get("action") or ""
            total_c = int(da.get("total_charges", 0))
        else:
            da_zh = str(da)
            total_c = int(m.get("total_duty_charges", 0))
        mtype = str(m.get("mission_type", ""))
        out.append(
            MissionMeta(
                id=str(m["id"]),
                mission_id=int(m["mission_id"]),
                unit_tag=f"U{int(m['mission_id'])}",
                name_zh=str(m.get("name_zh", m["id"])),
                planet=str(m.get("planet", "")),
                patch=str(m.get("patch", "")),
                category=str(m.get("category", "")),
                mission_type=mtype,
                time_limit_sec=int(m.get("time_limit_sec", 0)),
                duty_action_zh=da_zh,
                total_duty_charges=total_c,
                bronze_score=int(m.get("bronze_score", 0) or 0),
                silver_score=int(m.get("silver_score", 0) or 0),
                gold_score=int(m.get("gold_score", 0) or 0),
                is_timed_3stage=(mtype in TIMED3_MISSION_TYPES),
            )
        )
    return out


def _parse_pass1_dp_file(path: Path) -> list[SolverPolicyRun]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict) or "timings" not in data or "meta" not in data:
        return []
    meta = data["meta"]
    schema_ver = str(meta.get("schema_version", ""))
    if schema_ver and not schema_ver.startswith("cosmic_dp"):
        return []
    solver_id = str(meta.get("solver_id", path.stem))
    solver_label = str(meta.get("solver_label") or solver_display_label(solver_id))
    profile = str(meta.get("profile", "unknown"))
    episodes = int(meta.get("episodes_per_case", 0) or 0)
    peak_rss = float(meta.get("sweep_global_peak_rss_mib", 0.0) or 0.0)
    total_cpu = float(meta.get("sweep_total_cpu_core_ms", 0.0) or 0.0)
    solver_mode = str(meta.get("solver_mode", "step"))

    timings = data.get("timings") or {}
    shadow_block = timings.get("standard_live_shadow") or {}
    shadow_policies = shadow_block.get("policies") or {}

    runs: list[SolverPolicyRun] = []
    for timing_key in ("standard_live", "ideal_gcd"):
        tblock = timings.get(timing_key)
        if not isinstance(tblock, dict):
            continue
        policies = tblock.get("policies") or {}
        for policy_key, pblock in policies.items():
            if not isinstance(pblock, dict):
                continue
            shadow_pm_map: dict[str, dict[str, Any]] = {}
            if timing_key == "standard_live" and isinstance(shadow_policies.get(policy_key), dict):
                for sm in shadow_policies[policy_key].get("per_mission", []):
                    shadow_pm_map[str(sm["id"])] = sm

            run = SolverPolicyRun(
                pass_name="pass1_dp",
                profile=profile,
                timing=timing_key,
                policy=str(policy_key),
                solver_id=solver_id,
                base_solver_id=canonical_base_solver_id(solver_id),
                solver_label=solver_label,
                solver_mode=solver_mode,
                episodes=episodes,
                peak_rss_mib=peak_rss,
                total_cpu_core_ms=total_cpu,
                source_path=str(path),
            )
            for pm in pblock.get("per_mission", []):
                mid = str(pm["id"])
                sm = shadow_pm_map.get(mid)
                supported = bool(pm.get("supported", False))
                exp_score = _opt_float(pm.get("expected_score"))
                sh_score = _opt_float(sm.get("expected_score")) if sm is not None else None
                run.per_mission[mid] = MissionMetrics(
                    mission_id_str=mid,
                    unit_num=int(pm.get("mission_id", 0)),
                    mission_type=str(pm.get("mission_type", "")),
                    supported=supported,
                    unsupported_reason=pm.get("unsupported_reason"),
                    gold_rate=_opt_float(pm.get("gold_rate")) if supported else None,
                    silver_or_better_rate=_opt_float(pm.get("silver_or_better_rate")) if supported else None,
                    bronze_or_better_rate=_opt_float(pm.get("bronze_or_better_rate")) if supported else None,
                    mission_fail_rate=_opt_float(pm.get("mission_fail_rate")) if supported else None,
                    expected_score=exp_score if supported else None,
                    shadow_score=sh_score if supported else None,
                    first_round_gold_rate=_opt_float(pm.get("first_round_gold_rate")) if supported else None,
                    spare_recovery_gold_rate=_opt_float(pm.get("spare_recovery_gold_rate")) if supported else None,
                    stage1_rate=_opt_float(pm.get("stage1_rate")) if supported else None,
                    stage2_rate=_opt_float(pm.get("stage2_rate")) if supported else None,
                    avg_crafts=_opt_float(pm.get("avg_crafts")) if supported else None,
                    avg_completed_crafts=_opt_float(pm.get("avg_completed_crafts")) if supported else None,
                    avg_charges_used=_opt_float(pm.get("avg_charges_used")) if supported else None,
                    avg_time_unlocked_sec=_opt_float(pm.get("avg_time_unlocked_sec")) if supported else None,
                    avg_charges_unlocked=_opt_float(pm.get("avg_charges_unlocked")) if supported else None,
                    optimal_first_craft_c=(
                        int(pm["optimal_first_craft_c"])
                        if pm.get("optimal_first_craft_c") is not None
                        else None
                    ),
                )
            runs.append(run)
    return runs


def _parse_pass2_online_file(path: Path) -> SolverPolicyRun | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or "per_mission" not in data or "meta" not in data:
        return None
    meta = data["meta"]
    if "mission_policy_effective" not in meta:
        return None

    solver_id = str(meta.get("solver_id", path.stem))
    solver_label = str(meta.get("solver_label") or solver_display_label(solver_id))
    profile = str(meta.get("profile", "unknown"))
    timing = str(meta.get("timing_model", "standard_live"))
    policy = str(meta.get("mission_policy_effective", "native"))
    episodes = int(meta.get("episodes_mission", 0) or 0)
    peak_rss = float(meta.get("global_peak_rss_mib", 0.0) or 0.0)
    total_cpu = float(meta.get("total_cpu_core_ms", 0.0) or 0.0)
    solver_mode = str(meta.get("solver_mode", "step"))

    run = SolverPolicyRun(
        pass_name="pass2_online",
        profile=profile,
        timing=timing,
        policy=policy,
        solver_id=solver_id,
        base_solver_id=canonical_base_solver_id(solver_id),
        solver_label=solver_label,
        solver_mode=solver_mode,
        episodes=episodes,
        peak_rss_mib=peak_rss,
        total_cpu_core_ms=total_cpu,
        source_path=str(path),
    )
    for pm in data.get("per_mission", []):
        mid = str(pm["id"])
        supported = bool(pm.get("supported", False))
        run.per_mission[mid] = MissionMetrics(
            mission_id_str=mid,
            unit_num=int(pm.get("mission_id", 0)),
            mission_type=str(pm.get("mission_type", "")),
            supported=supported,
            unsupported_reason=pm.get("unsupported_reason"),
            gold_rate=_opt_float(pm.get("gold_rate")) if supported else None,
            silver_or_better_rate=_opt_float(pm.get("silver_or_better_rate")) if supported else None,
            bronze_or_better_rate=_opt_float(pm.get("bronze_or_better_rate")) if supported else None,
            mission_fail_rate=_opt_float(pm.get("mission_fail_rate")) if supported else None,
            expected_score=_opt_float(pm.get("mean_mission_score")) if supported else None,
            shadow_score=_opt_float(pm.get("realtime_adjusted_mission_score_mean")) if supported else None,
            first_round_gold_rate=_opt_float(pm.get("first_round_gold_rate")) if supported else None,
            spare_recovery_gold_rate=_opt_float(pm.get("spare_recovery_gold_rate")) if supported else None,
            stage1_rate=_opt_float(pm.get("stage1_clear_rate")) if supported else None,
            stage2_rate=_opt_float(pm.get("stage2_clear_rate")) if supported else None,
            avg_crafts=_opt_float(pm.get("attempted_crafts_mean")) if supported else None,
            avg_completed_crafts=_opt_float(pm.get("completed_crafts_mean")) if supported else None,
            avg_charges_used=_opt_float(pm.get("duty_charges_spent_mean")) if supported else None,
            avg_time_unlocked_sec=_opt_float(pm.get("mean_total_time_unlocked_sec")) if supported else None,
            avg_charges_unlocked=_opt_float(pm.get("mean_total_charges_unlocked")) if supported else None,
            gcd_overrun_sec=_opt_float(pm.get("gcd_overrun_seconds_mean")) if supported else None,
        )
    return run


def load_perf_microbench(perf_dir: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load optional standalone 1P exclusive performance & memory microbench JSONs from `perf_dir`."""
    if perf_dir is None or not perf_dir.is_dir():
        return ({}, {})
    records: dict[str, dict[str, Any]] = {}
    perf_meta: dict[str, Any] = {"perf_dir": str(perf_dir)}

    summary_path = perf_dir / "summary.json"
    if summary_path.is_file():
        try:
            sdata = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(sdata, dict):
                sm = sdata.get("meta") or {}
                if isinstance(sm, dict):
                    perf_meta["host_slug"] = sm.get("host_slug") or perf_dir.name
                    hi = sm.get("host_info") or {}
                    if isinstance(hi, dict) and hi.get("cpu_model"):
                        perf_meta["cpu_model"] = hi["cpu_model"]
                for sid, srec in (sdata.get("solvers") or {}).items():
                    if isinstance(srec, dict):
                        records[str(sid)] = srec
        except (OSError, json.JSONDecodeError) as e:
            print(f"[WARN] Skipping perf summary {summary_path}: {e}", file=sys.stderr)

    for path in sorted(perf_dir.glob("*.json")):
        if path.name == "summary.json":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"[WARN] Skipping perf file {path.name}: {e}", file=sys.stderr)
            continue
        if not isinstance(raw, dict):
            continue
        meta = raw.get("meta") or {}
        if not isinstance(meta, dict):
            continue
        sid = str(meta.get("solver_id") or path.stem)
        records[sid] = raw
        if "host_slug" not in perf_meta and meta.get("host_slug"):
            perf_meta["host_slug"] = meta["host_slug"]
        hi = meta.get("host_info") or {}
        if "cpu_model" not in perf_meta and isinstance(hi, dict) and hi.get("cpu_model"):
            perf_meta["cpu_model"] = hi["cpu_model"]

    return (records, perf_meta)


def apply_perf_microbench_to_runs(
    runs: list[SolverPolicyRun],
    perf_records: dict[str, dict[str, Any]],
    perf_meta: dict[str, Any],
) -> dict[str, Any]:
    """Overlay 1P isolated latency & Peak RSS onto matched Cosmic runs (scores strictly unchanged)."""
    host_slug = str(perf_meta.get("host_slug") or "")
    cpu_model = str(perf_meta.get("cpu_model") or "")
    host_tag = cpu_model or host_slug
    matched_solvers: dict[str, dict[str, Any]] = {}

    for r in runs:
        rec = perf_records.get(r.base_solver_id) or perf_records.get(r.solver_id)
        if not isinstance(rec, dict):
            continue
        block = rec.get("cosmic") if isinstance(rec.get("cosmic"), dict) else rec.get("single")
        track_used = "cosmic" if isinstance(rec.get("cosmic"), dict) else "single"
        if not isinstance(block, dict):
            continue

        overridden = False
        if r.solver_mode == "macro":
            lat = block.get("solve_wall_ms_mean")
            if lat is None or float(lat) <= 0:
                lat = block.get("prepare_wall_ms_mean")
            if lat is not None and float(lat) > 0:
                r.step_ms_mean = float(lat)
                overridden = True
        else:
            step_v = block.get("step_ms_mean")
            if step_v is None or float(step_v) <= 0:
                step_v = block.get("runner_mean_step_ms")
            if step_v is None or float(step_v) <= 0:
                step_v = block.get("step_ms_p50")
            if step_v is not None and float(step_v) > 0:
                r.step_ms_mean = float(step_v)
                r.step_ms_p50 = _opt_float(block.get("step_ms_p50"))
                r.step_ms_p95 = _opt_float(block.get("step_ms_p95"))
                overridden = True

        rss_v = block.get("peak_rss_mib")
        if rss_v is not None and float(rss_v) > 0:
            r.peak_rss_mib = float(rss_v)
            overridden = True

        if overridden:
            r.perf_source = "1p_microbench"
            r.perf_host_tag = host_tag
            if r.base_solver_id not in matched_solvers:
                matched_solvers[r.base_solver_id] = {
                    "solver_id": r.base_solver_id,
                    "solver_label": solver_display_label(r.base_solver_id, r.solver_label),
                    "mode": r.solver_mode,
                    "track": track_used,
                    "step_ms_mean": r.step_ms_mean,
                    "step_ms_p50": r.step_ms_p50,
                    "step_ms_p95": r.step_ms_p95,
                    "peak_rss_mib": r.peak_rss_mib,
                }

    return {
        "enabled": len(matched_solvers) > 0,
        "matched_count": len(matched_solvers),
        "matched_solvers": matched_solvers,
        "host_slug": host_slug,
        "cpu_model": cpu_model,
        "host_tag": host_tag,
    }


def load_pass1_dp_reports(
    dp_dir: Path,
    *,
    executor: concurrent.futures.Executor | None = None,
) -> list[SolverPolicyRun]:
    """Load all `CosmicDpReport` JSON files recursively under `dp_dir` (multiprocess parse, skipping *.sweep.json)."""
    runs: list[SolverPolicyRun] = []
    if not dp_dir.exists():
        return runs

    paths = [
        p
        for p in sorted(dp_dir.rglob("*.json"))
        if not p.name.endswith(".sweep.json")
    ]
    if not paths:
        return runs

    if executor is not None:
        chunks = list(executor.map(_parse_pass1_dp_file, paths, chunksize=max(1, len(paths) // 32)))
    else:
        max_w = min(8, os.cpu_count() or 4, len(paths))
        if max_w > 1:
            try:
                with concurrent.futures.ProcessPoolExecutor(max_workers=max_w, mp_context=_get_mp_context()) as ex:
                    chunks = list(ex.map(_parse_pass1_dp_file, paths, chunksize=max(1, len(paths) // (max_w * 4))))
            except Exception:
                chunks = [_parse_pass1_dp_file(p) for p in paths]
        else:
            chunks = [_parse_pass1_dp_file(p) for p in paths]

    for chunk in chunks:
        if chunk:
            runs.extend(chunk)
    return runs


def load_pass2_online_reports(
    online_dir: Path,
    *,
    executor: concurrent.futures.Executor | None = None,
) -> list[SolverPolicyRun]:
    """Load all `MissionBenchmarkReport` JSON files recursively under `online_dir` (multiprocess parse)."""
    runs: list[SolverPolicyRun] = []
    if not online_dir.exists():
        return runs

    paths = sorted(online_dir.rglob("*.json"))
    if not paths:
        return runs

    if executor is not None:
        parsed = list(executor.map(_parse_pass2_online_file, paths, chunksize=max(1, len(paths) // 16)))
    else:
        max_w = min(8, os.cpu_count() or 4, len(paths))
        if max_w > 1:
            try:
                with concurrent.futures.ProcessPoolExecutor(max_workers=max_w, mp_context=_get_mp_context()) as ex:
                    parsed = list(ex.map(_parse_pass2_online_file, paths, chunksize=max(1, len(paths) // (max_w * 2))))
            except Exception:
                parsed = [_parse_pass2_online_file(p) for p in paths]
        else:
            parsed = [_parse_pass2_online_file(p) for p in paths]

    for run in parsed:
        if run is not None:
            runs.append(run)
    return runs


# -----------------------------------------------------------------------------
# Aggregation helpers (strictly split: 7 Standard vs 3 Timed 3-Stage)
# -----------------------------------------------------------------------------


def aggregate_standard_7(run: SolverPolicyRun, std_missions: list[MissionMeta]) -> Standard7Agg:
    items = [run.per_mission[m.id] for m in std_missions if m.id in run.per_mission and run.per_mission[m.id].supported]
    return Standard7Agg(
        supported=len(items),
        total=len(std_missions),
        gold_rate=_mean_opt([x.gold_rate for x in items]),
        silver_or_better_rate=_mean_opt([x.silver_or_better_rate for x in items]),
        bronze_or_better_rate=_mean_opt([x.bronze_or_better_rate for x in items]),
        expected_score=_mean_opt([x.expected_score for x in items]),
        first_round_gold_rate=_mean_opt([x.first_round_gold_rate for x in items]),
        spare_recovery_gold_rate=_mean_opt([x.spare_recovery_gold_rate for x in items]),
        avg_crafts=_mean_opt([x.avg_crafts for x in items]),
        avg_charges_used=_mean_opt([x.avg_charges_used for x in items]),
    )


def aggregate_timed_3(run: SolverPolicyRun, timed_missions: list[MissionMeta]) -> Timed3Agg:
    items = [
        run.per_mission[m.id]
        for m in timed_missions
        if m.id in run.per_mission and run.per_mission[m.id].supported
    ]
    exp_s = _mean_opt([x.expected_score for x in items])
    sh_s = _mean_opt([x.shadow_score for x in items])
    pen = (sh_s - exp_s) if (exp_s is not None and sh_s is not None) else None
    return Timed3Agg(
        supported=len(items),
        total=len(timed_missions),
        expected_score=exp_s,
        shadow_score=sh_s,
        shadow_penalty=pen,
        stage1_rate=_mean_opt([x.stage1_rate for x in items]),
        stage2_rate=_mean_opt([x.stage2_rate for x in items]),
        avg_completed_crafts=_mean_opt([x.avg_completed_crafts for x in items]),
        avg_charges_used=_mean_opt([x.avg_charges_used for x in items]),
        avg_time_unlocked_sec=_mean_opt([x.avg_time_unlocked_sec for x in items]),
        avg_charges_unlocked=_mean_opt([x.avg_charges_unlocked for x in items]),
    )


# -----------------------------------------------------------------------------
# Formatting helpers
# -----------------------------------------------------------------------------


def fmt_pct(v: float | None, digits: int = 1) -> str:
    return "—" if v is None else f"{v * 100.0:.{digits}f}%"


def fmt_num(v: float | None, digits: int = 1) -> str:
    return "—" if v is None else f"{v:.{digits}f}"


def fmt_delta_pp(a: float | None, b: float | None, digits: int = 1) -> str:
    if a is None or b is None:
        return "—"
    d = (a - b) * 100.0
    sign = "+" if d > 0 else ""
    return f"{sign}{d:.{digits}f} pp"


def fmt_delta_num(a: float | None, b: float | None, digits: int = 1) -> str:
    if a is None or b is None:
        return "—"
    d = a - b
    sign = "+" if d > 0 else ""
    return f"{sign}{d:.{digits}f}"


def csv_val(v: float | None, scale: float = 1.0, digits: int = 4) -> str:
    if v is None:
        return ""
    return f"{v * scale:.{digits}f}"


def write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(headers)
        writer.writerows(rows)


# -----------------------------------------------------------------------------
# Indexing & pairing helpers
# -----------------------------------------------------------------------------


def index_pass2_by_variant(
    pass2_runs: list[SolverPolicyRun],
    profile: str,
    timing: str,
) -> dict[str, dict[str, SolverPolicyRun]]:
    """Group Pass 2 runs by `base_solver_id -> variant_kind ('dualbox' | 'cap1_litas1')`."""
    out: dict[str, dict[str, SolverPolicyRun]] = {}
    for r in pass2_runs:
        if r.profile == profile and r.timing == timing and r.policy == "native":
            vk = pass2_variant_kind(r.solver_id)
            slot = out.setdefault(r.base_solver_id, {})
            if vk in slot:
                print(
                    f"[WARN] duplicate Pass 2 {vk} run for ({profile}, {timing}, {r.base_solver_id}): "
                    f"overwriting {slot[vk].source_path} with {r.source_path}",
                    file=sys.stderr,
                )
            slot[vk] = r
    return out


def build_two_pass_rows(
    pass1_runs: list[SolverPolicyRun],
    pass2_runs: list[SolverPolicyRun],
    profile: str,
    timing: str,
) -> list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]]:
    """
    Pair Pass 1 (`dp_optimal`) runs with primary Pass 2 (`dualbox`, fallback `cap1_litas1`)
    runs on the same `(profile, timing)`.
    Returns list of `(base_solver_id, pass1_dp_optimal, pass2_primary)` sorted by performance.
    """
    p1_map: dict[str, SolverPolicyRun] = {}
    for r in pass1_runs:
        if r.profile == profile and r.timing == timing and r.policy == "dp_optimal":
            if r.base_solver_id in p1_map:
                print(
                    f"[WARN] duplicate Pass 1 dp_optimal run for ({profile}, {timing}, {r.base_solver_id}): "
                    f"overwriting {p1_map[r.base_solver_id].source_path} with {r.source_path}",
                    file=sys.stderr,
                )
            p1_map[r.base_solver_id] = r

    p2_by_var = index_pass2_by_variant(pass2_runs, profile, timing)
    p2_map: dict[str, SolverPolicyRun] = {
        sid: (vmap.get("dualbox") or vmap.get("cap1_litas1"))
        for sid, vmap in p2_by_var.items()
        if (vmap.get("dualbox") or vmap.get("cap1_litas1")) is not None
    }

    all_ids = sorted(set(p1_map.keys()) | set(p2_map.keys()), key=solver_sort_order)
    return [(sid, p1_map.get(sid), p2_map.get(sid)) for sid in all_ids]


def sort_paired_by_score(
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
) -> list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]]:
    def key_fn(item: tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]) -> tuple[float, float, int]:
        sid, r1, r2 = item
        ref = r1 or r2
        if ref is None:
            return (0.0, 0.0, 999)
        s7 = aggregate_standard_7(ref, std_missions)
        t3 = aggregate_timed_3(ref, timed_missions)
        # Full-coverage solvers ranked ahead of partial-coverage solvers (e.g. artisan-standard 1/7).
        full_cov = 1 if (s7.supported == s7.total and t3.supported == t3.total) else 0
        g = s7.gold_rate if s7.gold_rate is not None else -1.0
        ts = t3.expected_score if t3.expected_score is not None else -1.0
        return (-float(full_cov), -g, -int(round(ts)))

    return sorted(pairs, key=key_fn)


# -----------------------------------------------------------------------------
# CSV table writers
# -----------------------------------------------------------------------------


def generate_csv_tables(
    tables_dir: Path,
    missions: list[MissionMeta],
    pass1_runs: list[SolverPolicyRun],
    pass2_runs: list[SolverPolicyRun],
    profiles: list[str],
    perf_info: dict[str, Any] | None = None,
) -> list[Path]:
    std_missions = [m for m in missions if not m.is_timed_3stage]
    timed_missions = [m for m in missions if m.is_timed_3stage]
    created: list[Path] = []
    has_perf = bool(perf_info and perf_info.get("enabled"))

    # 1. cosmic_two_pass_overview.csv
    rows_overview: list[list[Any]] = []
    for prof in profiles:
        p2_vars = index_pass2_by_variant(pass2_runs, prof, "standard_live")
        pairs = sort_paired_by_score(
            build_two_pass_rows(pass1_runs, pass2_runs, prof, "standard_live"),
            std_missions,
            timed_missions,
        )
        for sid, r1, r2 in pairs:
            vmap = p2_vars.get(sid, {})
            extra_p2 = vmap.get("cap1_litas1") if (r2 is not None and vmap.get("cap1_litas1") is not r2) else None
            entries = [(sid, r1, r2)]
            if extra_p2 is not None:
                entries.append((extra_p2.solver_id, None, extra_p2))
            for row_sid, row_r1, row_r2 in entries:
                s7_1 = aggregate_standard_7(row_r1, std_missions) if row_r1 else None
                t3_1 = aggregate_timed_3(row_r1, timed_missions) if row_r1 else None
                s7_2 = aggregate_standard_7(row_r2, std_missions) if row_r2 else None
                t3_2 = aggregate_timed_3(row_r2, timed_missions) if row_r2 else None
                ref_run = row_r1 or row_r2
                row = [
                    prof,
                    row_sid,
                    solver_display_label(row_sid, ref_run.solver_label if ref_run else row_sid),
                    row_r1.solver_mode if row_r1 else (row_r2.solver_mode if row_r2 else ""),
                    f"{s7_1.supported}/{s7_1.total}" if s7_1 else "",
                    csv_val(s7_1.gold_rate, 100.0, 2) if s7_1 else "",
                    csv_val(s7_1.silver_or_better_rate, 100.0, 2) if s7_1 else "",
                    csv_val(s7_1.expected_score, 1.0, 1) if s7_1 else "",
                    f"{t3_1.supported}/{t3_1.total}" if t3_1 else "",
                    csv_val(t3_1.expected_score, 1.0, 1) if t3_1 else "",
                    csv_val(t3_1.shadow_score, 1.0, 1) if t3_1 else "",
                    csv_val(t3_1.stage2_rate, 100.0, 2) if t3_1 else "",
                    csv_val(t3_1.avg_completed_crafts, 1.0, 2) if t3_1 else "",
                    row_r2.solver_id if row_r2 else "",
                    f"{s7_2.supported}/{s7_2.total}" if s7_2 else "",
                    csv_val(s7_2.gold_rate, 100.0, 2) if s7_2 else "",
                    csv_val(s7_2.silver_or_better_rate, 100.0, 2) if s7_2 else "",
                    csv_val(s7_2.expected_score, 1.0, 1) if s7_2 else "",
                    csv_val(s7_2.first_round_gold_rate, 100.0, 2) if s7_2 else "",
                    csv_val(s7_2.spare_recovery_gold_rate, 100.0, 2) if s7_2 else "",
                    f"{t3_2.supported}/{t3_2.total}" if t3_2 else "",
                    csv_val(t3_2.expected_score, 1.0, 1) if t3_2 else "",
                    csv_val(t3_2.shadow_score, 1.0, 1) if t3_2 else "",
                    csv_val(t3_2.stage2_rate, 100.0, 2) if t3_2 else "",
                    csv_val(t3_2.avg_completed_crafts, 1.0, 2) if t3_2 else "",
                ]
                if has_perf:
                    row.extend(
                        [
                            csv_val(ref_run.step_ms_mean, 1.0, 3) if (ref_run and ref_run.step_ms_mean is not None) else "",
                            csv_val(ref_run.peak_rss_mib, 1.0, 2) if (ref_run and ref_run.peak_rss_mib > 0) else "",
                            ref_run.perf_source if ref_run else "full_run",
                        ]
                    )
                rows_overview.append(row)
    p1 = tables_dir / "cosmic_two_pass_overview.csv"
    overview_headers = [
        "profile",
        "base_solver_id",
        "solver_label",
        "mode",
        "p1_std7_supported",
        "p1_dp_std7_gold_pct",
        "p1_dp_std7_silver_pct",
        "p1_dp_std7_score",
        "p1_timed3_supported",
        "p1_dp_timed3_score",
        "p1_dp_timed3_shadow_score",
        "p1_dp_timed3_stage2_pct",
        "p1_dp_timed3_completed_crafts",
        "p2_native_solver_id",
        "p2_std7_supported",
        "p2_native_std7_gold_pct",
        "p2_native_std7_silver_pct",
        "p2_native_std7_score",
        "p2_native_std7_first_round_gold_pct",
        "p2_native_std7_spare_recovery_gold_pct",
        "p2_timed3_supported",
        "p2_native_timed3_score",
        "p2_native_timed3_shadow_score",
        "p2_native_timed3_stage2_pct",
        "p2_native_timed3_completed_crafts",
    ]
    if has_perf:
        overview_headers.extend(["perf_step_ms_mean", "perf_peak_rss_mib", "perf_source"])
    write_csv(
        p1,
        overview_headers,
        rows_overview,
    )
    created.append(p1)

    # 2 & 3. cosmic_standard_7_summary.csv & cosmic_timed_3_summary.csv
    rows_std7: list[list[Any]] = []
    rows_timed3: list[list[Any]] = []
    all_runs = pass1_runs + pass2_runs
    for r in sorted(all_runs, key=lambda x: (x.profile, x.timing, x.pass_name, x.policy, solver_sort_order(x.solver_id))):
        s7 = aggregate_standard_7(r, std_missions)
        t3 = aggregate_timed_3(r, timed_missions)
        rows_std7.append(
            [
                r.profile,
                r.timing,
                r.pass_name,
                r.policy,
                r.solver_id,
                r.solver_label,
                r.episodes,
                s7.supported,
                s7.total,
                csv_val(s7.gold_rate, 100.0, 2),
                csv_val(s7.silver_or_better_rate, 100.0, 2),
                csv_val(s7.bronze_or_better_rate, 100.0, 2),
                csv_val(s7.expected_score, 1.0, 1),
                csv_val(s7.first_round_gold_rate, 100.0, 2),
                csv_val(s7.spare_recovery_gold_rate, 100.0, 2),
                csv_val(s7.avg_crafts, 1.0, 2),
                csv_val(s7.avg_charges_used, 1.0, 2),
            ]
        )
        rows_timed3.append(
            [
                r.profile,
                r.timing,
                r.pass_name,
                r.policy,
                r.solver_id,
                r.solver_label,
                r.episodes,
                t3.supported,
                t3.total,
                csv_val(t3.expected_score, 1.0, 1),
                csv_val(t3.shadow_score, 1.0, 1),
                csv_val(t3.shadow_penalty, 1.0, 1),
                csv_val(t3.stage1_rate, 100.0, 2),
                csv_val(t3.stage2_rate, 100.0, 2),
                csv_val(t3.avg_completed_crafts, 1.0, 2),
                csv_val(t3.avg_charges_used, 1.0, 2),
                csv_val(t3.avg_time_unlocked_sec, 1.0, 1),
                csv_val(t3.avg_charges_unlocked, 1.0, 2),
            ]
        )

    p2 = tables_dir / "cosmic_standard_7_summary.csv"
    write_csv(
        p2,
        [
            "profile",
            "timing",
            "pass_name",
            "policy",
            "solver_id",
            "solver_label",
            "episodes",
            "supported",
            "total",
            "gold_pct",
            "silver_or_better_pct",
            "bronze_or_better_pct",
            "mean_score",
            "first_round_gold_pct",
            "spare_recovery_gold_pct",
            "avg_crafts",
            "avg_charges_used",
        ],
        rows_std7,
    )
    created.append(p2)

    p3 = tables_dir / "cosmic_timed_3_summary.csv"
    write_csv(
        p3,
        [
            "profile",
            "timing",
            "pass_name",
            "policy",
            "solver_id",
            "solver_label",
            "episodes",
            "supported",
            "total",
            "mean_score",
            "shadow_mean_score",
            "shadow_penalty",
            "stage1_pct",
            "stage2_pct",
            "avg_completed_crafts",
            "avg_charges_used",
            "avg_time_unlocked_sec",
            "avg_charges_unlocked",
        ],
        rows_timed3,
    )
    created.append(p3)

    # 4. cosmic_per_mission_detail.csv
    rows_detail: list[list[Any]] = []
    for r in sorted(all_runs, key=lambda x: (x.profile, x.timing, x.pass_name, x.policy, solver_sort_order(x.solver_id))):
        for m in missions:
            pm = r.per_mission.get(m.id)
            if pm is None:
                continue
            rows_detail.append(
                [
                    r.profile,
                    r.timing,
                    r.pass_name,
                    r.policy,
                    m.unit_tag,
                    m.id,
                    m.name_zh,
                    "timed_3stage" if m.is_timed_3stage else "standard_7",
                    r.solver_id,
                    r.solver_label,
                    "1" if pm.supported else "0",
                    pm.unsupported_reason or "",
                    csv_val(pm.gold_rate, 100.0, 2),
                    csv_val(pm.silver_or_better_rate, 100.0, 2),
                    csv_val(pm.bronze_or_better_rate, 100.0, 2),
                    csv_val(pm.expected_score, 1.0, 1),
                    csv_val(pm.shadow_score, 1.0, 1),
                    csv_val(pm.first_round_gold_rate, 100.0, 2),
                    csv_val(pm.spare_recovery_gold_rate, 100.0, 2),
                    csv_val(pm.stage1_rate, 100.0, 2),
                    csv_val(pm.stage2_rate, 100.0, 2),
                    csv_val(pm.avg_completed_crafts, 1.0, 2),
                    csv_val(pm.avg_charges_used, 1.0, 2),
                    "" if pm.optimal_first_craft_c is None else str(pm.optimal_first_craft_c),
                ]
            )
    p4 = tables_dir / "cosmic_per_mission_detail.csv"
    write_csv(
        p4,
        [
            "profile",
            "timing",
            "pass_name",
            "policy",
            "unit_tag",
            "mission_id",
            "name_zh",
            "mission_group",
            "solver_id",
            "solver_label",
            "supported",
            "unsupported_reason",
            "gold_pct",
            "silver_or_better_pct",
            "bronze_or_better_pct",
            "mean_score",
            "shadow_mean_score",
            "first_round_gold_pct",
            "spare_recovery_gold_pct",
            "stage1_pct",
            "stage2_pct",
            "avg_completed_crafts",
            "avg_charges_used",
            "optimal_first_craft_c",
        ],
        rows_detail,
    )
    created.append(p4)

    # 5. cosmic_pass1_policy_ablation.csv
    rows_ablation: list[list[Any]] = []
    idx_p1: dict[tuple[str, str, str, str], SolverPolicyRun] = {
        (r.profile, r.timing, r.solver_id, r.policy): r for r in pass1_runs
    }
    p1_solvers = sorted({r.solver_id for r in pass1_runs}, key=solver_sort_order)
    for prof in profiles:
        for sid in p1_solvers:
            r_dp = idx_p1.get((prof, "standard_live", sid, "dp_optimal"))
            if r_dp is None:
                continue
            r_ev = idx_p1.get((prof, "standard_live", sid, "even_cap"))
            r_pa = idx_p1.get((prof, "standard_live", sid, "passthrough"))
            r_zr = idx_p1.get((prof, "standard_live", sid, "zero_duty"))
            r_id = idx_p1.get((prof, "ideal_gcd", sid, "dp_optimal"))
            s_dp, t_dp = aggregate_standard_7(r_dp, std_missions), aggregate_timed_3(r_dp, timed_missions)
            s_ev, t_ev = (
                (aggregate_standard_7(r_ev, std_missions), aggregate_timed_3(r_ev, timed_missions))
                if r_ev
                else (None, None)
            )
            s_pa, t_pa = (
                (aggregate_standard_7(r_pa, std_missions), aggregate_timed_3(r_pa, timed_missions))
                if r_pa
                else (None, None)
            )
            s_zr, t_zr = (
                (aggregate_standard_7(r_zr, std_missions), aggregate_timed_3(r_zr, timed_missions))
                if r_zr
                else (None, None)
            )
            t_id = aggregate_timed_3(r_id, timed_missions) if r_id else None
            rows_ablation.append(
                [
                    prof,
                    sid,
                    r_dp.solver_label,
                    csv_val(s_zr.gold_rate if s_zr else None, 100.0, 2),
                    csv_val(s_pa.gold_rate if s_pa else None, 100.0, 2),
                    csv_val(s_ev.gold_rate if s_ev else None, 100.0, 2),
                    csv_val(s_dp.gold_rate, 100.0, 2),
                    csv_val(
                        (s_dp.gold_rate - s_ev.gold_rate)
                        if (s_dp.gold_rate is not None and s_ev and s_ev.gold_rate is not None)
                        else None,
                        100.0,
                        2,
                    ),
                    csv_val(t_zr.expected_score if t_zr else None, 1.0, 1),
                    csv_val(t_pa.expected_score if t_pa else None, 1.0, 1),
                    csv_val(t_ev.expected_score if t_ev else None, 1.0, 1),
                    csv_val(t_dp.expected_score, 1.0, 1),
                    csv_val(t_dp.shadow_score, 1.0, 1),
                    csv_val(t_id.expected_score if t_id else None, 1.0, 1),
                ]
            )
    p5 = tables_dir / "cosmic_pass1_policy_ablation.csv"
    write_csv(
        p5,
        [
            "profile",
            "solver_id",
            "solver_label",
            "std7_zero_duty_gold_pct",
            "std7_passthrough_gold_pct",
            "std7_even_cap_gold_pct",
            "std7_dp_optimal_gold_pct",
            "std7_dp_minus_even_pp",
            "timed3_zero_duty_score",
            "timed3_passthrough_score",
            "timed3_even_cap_score",
            "timed3_dp_optimal_score",
            "timed3_dp_shadow_score",
            "timed3_dp_ideal_gcd_score",
        ],
        rows_ablation,
    )
    created.append(p5)
    return created


# -----------------------------------------------------------------------------
# Headless Matplotlib charts (Agg backend, 300 DPI PNG)
# -----------------------------------------------------------------------------


def plot_fig_c1_two_pass_comparison(
    out_path: Path,
    profile: str,
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
    perf_info: dict[str, Any] | None = None,
    p2_variants: dict[str, dict[str, SolverPolicyRun]] | None = None,
) -> bool:
    if not pairs:
        return False

    ordered = list(reversed(pairs))
    n = len(ordered)
    p2_variants = p2_variants or {}
    has_cap1 = any("cap1_litas1" in p2_variants.get(sid, {}) for sid, _, _ in ordered)
    has_dualbox = any(
        ("dualbox" in p2_variants.get(sid, {})) or (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox")
        for sid, _, r2 in ordered
    )

    fig_h = max(6.8, (0.64 if has_cap1 else 0.54) * n + 2.4)
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(15.8, fig_h), sharey=True)
    VIZ_THEME.style_axes(ax_l, grid_axis="x")
    VIZ_THEME.style_axes(ax_r, grid_axis="x")

    y = list(range(n))
    y_labels: list[str] = []
    for idx, (sid, r1, r2) in enumerate(ordered):
        vmap = p2_variants.get(sid, {})
        r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
        r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
        ref = r1 or r2_db or r2_c1

        bars: list[tuple[str, SolverPolicyRun]] = []
        if r1 is not None:
            bars.append(("dp", r1))
        if r2_db is not None:
            bars.append(("dualbox", r2_db))
        if r2_c1 is not None:
            bars.append(("cap1_litas1", r2_c1))

        s7_1 = aggregate_standard_7(r1, std_missions) if r1 else None
        cov_note = f" [{s7_1.supported}/{s7_1.total}]" if (s7_1 and s7_1.supported < s7_1.total) else ""
        y_labels.append(f"{solver_display_label(sid, ref.solver_label if ref else sid)}{cov_note}")
        col = solver_color(sid)

        k = len(bars)
        bar_h = 0.25 if k >= 3 else (0.36 if k == 2 else 0.44)
        offsets = [((k - 1) / 2.0 - b_idx) * bar_h for b_idx in range(k)]

        for (b_kind, run), dy in zip(bars, offsets):
            yy = idx + dy
            s7 = aggregate_standard_7(run, std_missions)
            t3 = aggregate_timed_3(run, timed_missions)
            if b_kind == "dp":
                alpha, hatch, ec, lw, tag_txt, fw = 0.90, None, VIZ_THEME.C_TEXT, 0.45, "", "normal"
                txt_col = VIZ_THEME.C_TEXT
            elif b_kind == "dualbox":
                alpha, hatch, ec, lw, tag_txt, fw = 0.42, "///", col, 1.1, " (DualBox)", "bold"
                txt_col = col
            else:
                alpha, hatch, ec, lw, tag_txt, fw = 0.24, "...", col, 1.1, " (cap1-litas1)", "normal"
                txt_col = VIZ_THEME.C_SUBTEXT

            if s7.gold_rate is not None:
                v = s7.gold_rate * 100.0
                ax_l.barh(yy, v, height=bar_h, color=col, alpha=alpha, hatch=hatch, edgecolor=ec, linewidth=lw)
                ax_l.text(v + 1.2, yy, f"{v:.1f}%{tag_txt}", va="center", ha="left", fontsize=7.9 if k >= 3 else 8.2, color=txt_col, fontweight=fw)

            if t3.expected_score is not None:
                v = t3.expected_score
                ax_r.barh(yy, v, height=bar_h, color=col, alpha=alpha, hatch=hatch, edgecolor=ec, linewidth=lw)
                if b_kind == "dp" and t3.shadow_score is not None and (v - t3.shadow_score) > 25.0:
                    ax_r.plot(t3.shadow_score, yy, marker="v", markersize=6.0, color=VIZ_THEME.C_ACCENT_ROSE, zorder=5)
                    ax_r.text(v + 180, yy, f"{v:.0f} (影子 {t3.shadow_score:.0f})", va="center", ha="left", fontsize=7.9 if k >= 3 else 8.2, color=VIZ_THEME.C_BROKEN_TEXT)
                else:
                    ax_r.text(v + 180, yy, f"{v:.0f}{tag_txt}", va="center", ha="left", fontsize=7.9 if k >= 3 else 8.2, color=txt_col, fontweight=fw)

    ax_l.set_yticks(y)
    ax_l.set_yticklabels(y_labels, fontsize=9.2)
    ax_l.set_xlim(0, 128 if has_cap1 else 118)
    ax_l.set_xlabel("平均金星率 (%)", fontsize=9.5)
    ax_l.set_title("7 个标准任务：金星率对比", fontsize=11.0, fontweight="bold", loc="left", pad=8)

    all_score_vals = []
    for sid, r1, r2 in ordered:
        vmap = p2_variants.get(sid, {})
        for r in (r1, r2, vmap.get("dualbox"), vmap.get("cap1_litas1")):
            if r is not None:
                sc = aggregate_timed_3(r, timed_missions).expected_score
                if sc is not None:
                    all_score_vals.append(sc)
    max_score = max(all_score_vals or [10000.0])
    ax_r.set_xlim(0, max_score * (1.36 if has_cap1 else 1.26))
    ax_r.set_xlabel("平均总分（含 1.0× / 1.5× / 2.0× 阶段倍率）", fontsize=9.5)
    ax_r.set_title("3 个三阶段超难：均总分与影子时钟对比", fontsize=11.0, fontweight="bold", loc="left", pad=8)

    legend_handles = [
        Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.90, edgecolor=VIZ_THEME.C_TEXT, label="第 1 回 · 理论最优 (DP)"),
    ]
    if has_dualbox:
        legend_handles.append(
            Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.42, hatch="///", edgecolor=VIZ_THEME.C_ACCENT_BLUE, label="第 2 回 · DualBox (任务级)")
        )
    if has_cap1:
        legend_handles.append(
            Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.24, hatch="...", edgecolor=VIZ_THEME.C_ACCENT_BLUE, label="第 2 回 · cap1-litas1 (单炉默认)")
        )
    fig.legend(
        handles=legend_handles,
        loc="upper left",
        ncol=len(legend_handles),
        frameon=False,
        bbox_to_anchor=(0.015, 0.905),
        fontsize=9.2,
    )
    perf_footer_c1 = ""
    if perf_info and perf_info.get("enabled"):
        perf_footer_c1 = (
            f" 延迟/内存附表来源：1P 独占性能微基准（命中 {perf_info['matched_count']} 家；得分严格来自全量 JSON）。"
        )
    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C1  宇宙探索两回核心对比（{PROFILE_LABELS.get(profile, profile)}）",
        subtitle="主计时档 standard_live · 国服 7.55 实测计分（official_cn_755_v1）· 理论最优 (DP) vs 在线模拟 (DualBox / cap1-litas1)，[k/n] 为支持任务分母",
        footer=f"注：两回均为离线模拟器评测（非游戏服实机）；DP 为单炉扫测后离线理想充能分配上限，DualBox 与 cap1-litas1 分别对应上游任务级调度与单炉默认上限 1 + LitAs1 投影；红三角标出影子时钟折损 > 25 分。{perf_footer_c1}",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.943,
        footer_y=0.010,
    )
    plt.tight_layout(rect=[0.0, 0.035, 1.0, 0.865])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


def plot_fig_c2_standard7_breakdown(
    out_path: Path,
    profile: str,
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    std_missions: list[MissionMeta],
    p2_variants: dict[str, dict[str, SolverPolicyRun]] | None = None,
) -> bool:
    if not pairs or not std_missions:
        return False

    p2_variants = p2_variants or {}
    display_runs: list[tuple[str, SolverPolicyRun]] = []
    for sid, r1, r2 in pairs:
        if r1 is not None:
            display_runs.append((f"{solver_display_label(sid, r1.solver_label)} [回1·DP]", r1))
        vmap = p2_variants.get(sid, {})
        r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
        r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
        if r2_db is not None:
            display_runs.append((f"{solver_display_label(sid, r2_db.solver_label)} [回2·DualBox]", r2_db))
        if r2_c1 is not None:
            display_runs.append((f"{solver_display_label(sid, r2_c1.solver_label)} [回2·cap1-litas1]", r2_c1))

    n_rows = len(display_runs)
    n_cols = len(std_missions)
    mat = [[float("nan")] * n_cols for _ in range(n_rows)]
    for i, (_, run) in enumerate(display_runs):
        for j, m in enumerate(std_missions):
            pm = run.per_mission.get(m.id)
            if pm and pm.supported and pm.gold_rate is not None:
                mat[i][j] = pm.gold_rate * 100.0

    fig_h = max(6.0, 0.44 * n_rows + 2.4)
    fig, ax = plt.subplots(figsize=(13.2, fig_h))
    VIZ_THEME.style_axes(ax, grid_axis="none", show_all_spines=True)
    cmap = plt.cm.YlGnBu.copy()
    cmap.set_bad(color=VIZ_THEME.C_UNSUP_BG)
    im = ax.imshow(mat, aspect="auto", cmap=cmap, vmin=0.0, vmax=100.0)

    ax.set_xticks(range(n_cols))
    ax.set_xticklabels(
        [f"{m.unit_tag}\n({m.duty_action_zh}×{m.total_duty_charges})" for m in std_missions],
        fontsize=9.0,
    )
    ax.set_yticks(range(n_rows))
    ax.set_yticklabels([lbl for lbl, _ in display_runs], fontsize=8.8)

    # Crisp subtle cell dividers
    ax.set_xticks([x - 0.5 for x in range(1, n_cols)], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, n_rows)], minor=True)
    ax.grid(which="minor", color="#FFFFFF", linestyle="-", linewidth=1.2)
    ax.tick_params(which="minor", bottom=False, left=False)

    for i in range(n_rows):
        for j in range(n_cols):
            val = mat[i][j]
            if math.isnan(val):
                ax.text(j, i, "不支持", ha="center", va="center", fontsize=8.0, color=VIZ_THEME.C_UNSUP_TEXT)
            else:
                txt_col = "#FFFFFF" if val >= 58.0 else VIZ_THEME.C_TEXT
                ax.text(j, i, f"{val:.1f}%", ha="center", va="center", fontsize=8.4, color=txt_col, fontweight="bold")

    cbar = fig.colorbar(im, ax=ax, fraction=0.024, pad=0.02)
    cbar.set_label("金星率 (%)", fontsize=9.2, color=VIZ_THEME.C_SUBTEXT)
    cbar.outline.set_edgecolor(VIZ_THEME.C_BORDER)

    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C2  7 个标准任务逐题金星率热力图（{PROFILE_LABELS.get(profile, profile)}）",
        subtitle="展示 4 个串行链（U31/U586/U1065/U1067）与 3 个有限多炉（U582/U1060/U1392）在 standard_live 下的逐题金星率",
        footer="注：灰底标注「不支持」表示求解器协议显式拒绝该任务内配方，聚合均值不计入不支持项。",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.942,
        footer_y=0.012,
    )
    plt.tight_layout(rect=[0.0, 0.035, 1.0, 0.905])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


def plot_fig_c3_timed3_stages_shadow(
    out_path: Path,
    profile: str,
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    timed_missions: list[MissionMeta],
    p2_variants: dict[str, dict[str, SolverPolicyRun]] | None = None,
) -> bool:
    if not pairs or not timed_missions:
        return False

    p2_variants = p2_variants or {}
    display_runs: list[tuple[str, str, SolverPolicyRun]] = []
    for sid, r1, r2 in pairs:
        if r1 is not None and aggregate_timed_3(r1, timed_missions).supported > 0:
            display_runs.append((sid, f"{solver_display_label(sid, r1.solver_label)} (回1·DP)", r1))
        vmap = p2_variants.get(sid, {})
        r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
        r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
        if r2_db is not None and aggregate_timed_3(r2_db, timed_missions).supported > 0:
            display_runs.append((sid, f"{solver_display_label(sid, r2_db.solver_label)} (回2·DualBox)", r2_db))
        if r2_c1 is not None and aggregate_timed_3(r2_c1, timed_missions).supported > 0:
            display_runs.append((sid, f"{solver_display_label(sid, r2_c1.solver_label)} (回2·cap1-litas1)", r2_c1))

    if not display_runs:
        return False

    has_cap1 = any(
        run.pass_name == "pass2_online" and pass2_variant_kind(run.solver_id) == "cap1_litas1"
        for _, _, run in display_runs
    )
    display_runs = list(reversed(display_runs))
    n = len(display_runs)
    fig_h = max(6.2, 0.48 * n + 2.5)
    fig, axes = plt.subplots(1, len(timed_missions), figsize=(16.2, fig_h), sharey=True)
    if len(timed_missions) == 1:
        axes = [axes]

    y = list(range(n))
    for col_idx, m in enumerate(timed_missions):
        ax = axes[col_idx]
        VIZ_THEME.style_axes(ax, grid_axis="x")
        max_v = 1000.0
        for row_idx, (sid, _lbl, run) in enumerate(display_runs):
            pm = run.per_mission.get(m.id)
            if pm is None or not pm.supported or pm.expected_score is None:
                continue
            sc = pm.expected_score
            sh = pm.shadow_score if pm.shadow_score is not None else sc
            max_v = max(max_v, sc)
            is_p2 = run.pass_name == "pass2_online"
            is_cap1 = is_p2 and pass2_variant_kind(run.solver_id) == "cap1_litas1"
            col = solver_color(sid)
            ax.barh(
                row_idx,
                sc,
                height=0.62,
                color=col,
                alpha=(0.24 if is_cap1 else 0.42) if is_p2 else 0.90,
                hatch=("..." if is_cap1 else "///") if is_p2 else None,
                edgecolor=col if is_p2 else VIZ_THEME.C_TEXT,
                linewidth=1.0 if is_p2 else 0.45,
            )
            if (sc - sh) > 25.0:
                ax.plot(sh, row_idx, marker="v", markersize=6.0, color=VIZ_THEME.C_ACCENT_ROSE, zorder=5)
            s1 = f"S1:{pm.stage1_rate*100:.0f}%" if pm.stage1_rate is not None else ""
            s2 = f"S2:{pm.stage2_rate*100:.0f}%" if pm.stage2_rate is not None else ""
            cr = f"{pm.avg_completed_crafts:.1f}炉" if pm.avg_completed_crafts is not None else ""
            note = f"{sc:.0f} ({s1}/{s2} {cr})".strip() if s1 and s2 else f"{sc:.0f} ({s2} {cr})".strip()
            ax.text(sc + max_v * 0.018, row_idx, note, va="center", ha="left", fontsize=7.5, color=VIZ_THEME.C_TEXT)

        ax.set_xlim(0, max_v * 1.62)
        ax.set_xlabel("平均总分", fontsize=9.2)
        ax.set_title(
            f"{m.unit_tag} {m.name_zh}\n({m.time_limit_sec}s / {m.duty_action_zh}×{m.total_duty_charges})",
            fontsize=10.2,
            fontweight="bold",
            loc="left",
            pad=8,
        )
        if col_idx == 0:
            ax.set_yticks(y)
            ax.set_yticklabels([lbl for _, lbl, _ in display_runs], fontsize=8.6)

    legend_handles = [
        Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.90, edgecolor=VIZ_THEME.C_TEXT, label="第 1 回 · 理论最优 (DP)"),
        Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.42, hatch="///", edgecolor=VIZ_THEME.C_ACCENT_BLUE, label="第 2 回 · DualBox (任务级)"),
    ]
    if has_cap1:
        legend_handles.append(
            Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.24, hatch="...", edgecolor=VIZ_THEME.C_ACCENT_BLUE, label="第 2 回 · cap1-litas1 (单炉默认)")
        )
    legend_handles.append(
        plt.Line2D([0], [0], marker="v", color="w", markerfacecolor=VIZ_THEME.C_ACCENT_ROSE, markersize=7.5, label="影子时钟折损点（Δ > 25 分）")
    )
    fig.legend(handles=legend_handles, loc="upper left", ncol=len(legend_handles), frameon=False, bbox_to_anchor=(0.015, 0.905), fontsize=9.0)
    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C3  3 个三阶段超难任务均总分、影子时钟与过段率（{PROFILE_LABELS.get(profile, profile)}）",
        subtitle="主计时档 standard_live · 括号内依次为 Stage 1 / Stage 2 过段率与平均完成炉数",
        footer="注：三阶段超难支持过段返还时间与限定技能充能（倍率 1.0× / 1.5× / 2.0×）；无红三角表示影子时钟折损不超过 25 分。",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.943,
        footer_y=0.012,
    )
    plt.tight_layout(rect=[0.0, 0.035, 1.0, 0.865])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


def plot_fig_c4_policy_ablation(
    out_path: Path,
    profile: str,
    pass1_runs: list[SolverPolicyRun],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
) -> bool:
    idx_p1 = {
        (r.base_solver_id, r.policy): r
        for r in pass1_runs
        if r.profile == profile and r.timing == "standard_live"
    }

    def _c4_sort_key(sid: str) -> tuple[int, float, float]:
        r = idx_p1[(sid, "dp_optimal")]
        s7 = aggregate_standard_7(r, std_missions)
        t3 = aggregate_timed_3(r, timed_missions)
        full_cov = 1 if (s7.supported == s7.total and t3.supported == t3.total) else 0
        return (-full_cov, -(s7.gold_rate if s7.gold_rate is not None else -1.0), -(t3.expected_score if t3.expected_score is not None else -1.0))

    solvers = sorted(
        {sid for (sid, pol) in idx_p1 if pol == "dp_optimal"},
        key=_c4_sort_key,
    )
    if not solvers:
        return False

    solvers = list(reversed(solvers))
    n = len(solvers)
    fig_h = max(6.0, 0.46 * n + 2.4)
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(15.2, fig_h), sharey=True)
    VIZ_THEME.style_axes(ax_l, grid_axis="x")
    VIZ_THEME.style_axes(ax_r, grid_axis="x")

    pol_styles = {
        "zero_duty": ("#94A3B8", "o", 6.5, "禁用限定技能 (zero_duty)"),
        "passthrough": (VIZ_THEME.C_ACCENT_AMBER, "s", 6.5, "无限制直通 (passthrough)"),
        "even_cap": (VIZ_THEME.C_ACCENT_BLUE, "D", 6.8, "均分充能上限 (even_cap)"),
        "dp_optimal": (VIZ_THEME.C_ACCENT_TEAL, "*", 10.5, "理论最优分配 (dp_optimal)"),
    }

    y_labels: list[str] = []
    for s in solvers:
        r_dp = idx_p1[(s, "dp_optimal")]
        s7_dp = aggregate_standard_7(r_dp, std_missions)
        t3_dp = aggregate_timed_3(r_dp, timed_missions)
        cov_tag = ""
        if s7_dp.supported < s7_dp.total or t3_dp.supported < t3_dp.total:
            cov_tag = f" [{s7_dp.supported}/{s7_dp.total}, {t3_dp.supported}/{t3_dp.total}]"
        y_labels.append(f"{solver_display_label(s, r_dp.solver_label)}{cov_tag}")

    for row_idx, sid in enumerate(solvers):
        xs_l: list[float] = []
        xs_r: list[float] = []
        for pol in PASS1_POLICIES:
            r = idx_p1.get((sid, pol))
            if r is None:
                continue
            s7 = aggregate_standard_7(r, std_missions)
            t3 = aggregate_timed_3(r, timed_missions)
            col, mk, ms, _ = pol_styles[pol]
            if s7.gold_rate is not None:
                v = s7.gold_rate * 100.0
                xs_l.append(v)
                ax_l.plot(v, row_idx, marker=mk, markersize=ms, color=col, zorder=4)
            if t3.expected_score is not None:
                v = t3.expected_score
                xs_r.append(v)
                ax_r.plot(v, row_idx, marker=mk, markersize=ms, color=col, zorder=4)
        if len(xs_l) >= 2:
            ax_l.plot([min(xs_l), max(xs_l)], [row_idx, row_idx], color="#CBD5E1", linewidth=2.0, zorder=2)
        if len(xs_r) >= 2:
            ax_r.plot([min(xs_r), max(xs_r)], [row_idx, row_idx], color="#CBD5E1", linewidth=2.0, zorder=2)

    ax_l.set_yticks(range(n))
    ax_l.set_yticklabels(y_labels, fontsize=9.0)
    ax_l.set_xlim(-2, 106)
    ax_l.set_xlabel("7 标准任务平均金星率 (%)", fontsize=9.5)
    ax_l.set_title("标准 7 题：跨策略金星率提升", fontsize=11.0, fontweight="bold", loc="left", pad=8)

    ax_r.set_xlabel("3 阶段超难平均总分", fontsize=9.5)
    ax_r.set_title("三阶段超难：跨策略均总分提升", fontsize=11.0, fontweight="bold", loc="left", pad=8)

    handles = [
        plt.Line2D([0], [0], marker=mk, color="w", markerfacecolor=col, markersize=ms * 0.85, label=lbl)
        for col, mk, ms, lbl in pol_styles.values()
    ]
    fig.legend(handles=handles, loc="upper left", ncol=4, frameon=False, bbox_to_anchor=(0.015, 0.905), fontsize=8.8)
    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C4  第 1 回跨炉充能分配策略消融（{PROFILE_LABELS.get(profile, profile)}）",
        subtitle="同一单炉扫测分布下对比 4 种跨炉充能分配策略（zero_duty → passthrough → even_cap → dp_optimal）",
        footer="注：横线跨度表示跨炉充能规划带来的额外提升空间；全覆盖求解器优先排列，部分覆盖项已标出 [标准, 超难] 分母。",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.943,
        footer_y=0.012,
    )
    plt.tight_layout(rect=[0.0, 0.035, 1.0, 0.865])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


REPRESENTATIVE_EXPERT_SOLVERS: tuple[str, ...] = (
    "icexiv-sh-det-50ms",
    "icexiv-puct-20ms",
    "sirencraft-2ply",
    "craftzero-v2-512",
    "artisan-expert",
)


def plot_fig_c5_gear_lookup_4x4(
    out_path: Path,
    profiles: list[str],
    pass1_runs: list[SolverPolicyRun],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
) -> bool:
    """4x4 Gear Lookup Heatmap Small Multiples (1-second lookup by player gear)."""
    idx_p1: dict[tuple[str, str], SolverPolicyRun] = {}
    for r in pass1_runs:
        if r.timing == "standard_live" and r.policy == "dp_optimal":
            cp = canonical_factor_profile(r.profile)
            if cp is not None:
                idx_p1[(cp, r.base_solver_id)] = r

    # Check if we have orthogonal profiles across the 4x4 grid
    avail_profiles = {p for (p, _) in idx_p1}
    if len(avail_profiles) < 4:
        return False

    # Select up to 4 representative expert solvers present in data
    avail_solvers = {sid for (_, sid) in idx_p1}
    chosen = [sid for sid in REPRESENTATIVE_EXPERT_SOLVERS if sid in avail_solvers]
    if not chosen:
        chosen = sorted(avail_solvers, key=solver_sort_order)[:4]
    if not chosen:
        return False

    row_specs: list[tuple[bool, bool, str]] = [
        (False, False, "未禁断 · 无食药"),
        (False, True, "未禁断 · 满食药"),
        (True, False, "满禁断 · 无食药"),
        (True, True, "满禁断 · 满食药"),
    ]
    col_specs: list[tuple[bool, bool, str]] = [
        (False, False, "非专家\n1.5×"),
        (False, True, "非专家\n1.75×"),
        (True, False, "专家证\n1.5×"),
        (True, True, "专家证\n1.75×"),
    ]

    n_panels = len(chosen)
    if n_panels >= 5:
        nrows_fig, ncols_fig = 2, 3
        fig_w, fig_h = 18.2, 9.2
    elif n_panels > 2:
        nrows_fig, ncols_fig = 2, 2
        fig_w, fig_h = 15.4, 8.8
    else:
        nrows_fig, ncols_fig = 1, max(1, n_panels)
        fig_w, fig_h = 15.4, 5.2
    fig, axes = plt.subplots(nrows_fig, ncols_fig, figsize=(fig_w, fig_h))
    if n_panels == 1:
        axes_flat = [axes]
    else:
        axes_flat = list(axes.flat)

    cmap = plt.cm.YlGnBu.copy()
    cmap.set_bad(color=VIZ_THEME.C_UNSUP_BG)
    last_im = None

    for p_idx, ax in enumerate(axes_flat):
        if p_idx >= n_panels:
            if n_panels == 5 and p_idx == 5:
                # Populate 6th slot with a concise reading guide & solver legend card
                ax.set_axis_off()
                card_lines = [
                    "16 档速查阅读指南",
                    "",
                    "• 纵轴：禁断 × 食药（自上而下递进）",
                    "• 横轴：专家证 × 主手红球倍率",
                    "• 格内上行：标准 7 题金星率 (%)",
                    "• 格内下行：3 阶段超难平均总分",
                    "",
                    "入图 5 家代表性高难求解器：",
                ]
                for sid_c in chosen:
                    card_lines.append(f"  · {solver_display_label(sid_c)}")
                ax.text(
                    0.06,
                    0.92,
                    "\n".join(card_lines),
                    transform=ax.transAxes,
                    ha="left",
                    va="top",
                    fontsize=9.4,
                    linespacing=1.45,
                    color=VIZ_THEME.C_TEXT,
                    bbox=dict(
                        boxstyle="round,pad=0.7",
                        facecolor=VIZ_THEME.C_CARD_BG,
                        edgecolor=VIZ_THEME.C_BORDER,
                        linewidth=0.9,
                    ),
                )
            else:
                ax.set_axis_off()
            continue
        sid = chosen[p_idx]
        VIZ_THEME.style_axes(ax, grid_axis="none", show_all_spines=True)

        gold_mat = [[float("nan")] * 4 for _ in range(4)]
        score_mat: list[list[float | None]] = [[None] * 4 for _ in range(4)]
        cov_tag = ""

        for r_i, (melded, fp, _) in enumerate(row_specs):
            for c_i, (sp, tool, _) in enumerate(col_specs):
                pid = f"{'pen' if melded else 'unm'}_{'fp' if fp else 'no'}_{'sp' if sp else 'ns'}_{'175' if tool else '150'}"
                run = idx_p1.get((pid, sid))
                if run is None:
                    continue
                s7 = aggregate_standard_7(run, std_missions)
                t3 = aggregate_timed_3(run, timed_missions)
                if s7.supported < s7.total:
                    cov_tag = f" [{s7.supported}/{s7.total}]"
                if s7.gold_rate is not None:
                    gold_mat[r_i][c_i] = s7.gold_rate * 100.0
                if t3.expected_score is not None:
                    score_mat[r_i][c_i] = t3.expected_score

        im = ax.imshow(gold_mat, aspect="auto", cmap=cmap, vmin=0.0, vmax=100.0)
        last_im = im

        ax.set_xticks(range(4))
        ax.set_xticklabels([lbl for _, _, lbl in col_specs], fontsize=9.0)
        ax.set_yticks(range(4))
        if p_idx % ncols_fig == 0:
            ax.set_yticklabels([lbl for _, _, lbl in row_specs], fontsize=9.2)
        else:
            ax.set_yticklabels([])

        ax.set_xticks([x - 0.5 for x in range(1, 4)], minor=True)
        ax.set_yticks([y - 0.5 for y in range(1, 4)], minor=True)
        ax.grid(which="minor", color="#FFFFFF", linestyle="-", linewidth=1.8)
        ax.tick_params(which="minor", bottom=False, left=False)

        for r_i in range(4):
            for c_i in range(4):
                g_val = gold_mat[r_i][c_i]
                sc_val = score_mat[r_i][c_i]
                if math.isnan(g_val):
                    ax.text(c_i, r_i, "—", ha="center", va="center", fontsize=9.0, color=VIZ_THEME.C_UNSUP_TEXT)
                else:
                    txt_col = "#FFFFFF" if g_val >= 58.0 else VIZ_THEME.C_TEXT
                    sub_col = "#E0F2FE" if g_val >= 58.0 else VIZ_THEME.C_SUBTEXT
                    ax.text(
                        c_i,
                        r_i - 0.14,
                        f"{g_val:.1f}%",
                        ha="center",
                        va="center",
                        fontsize=10.2,
                        fontweight="bold",
                        color=txt_col,
                    )
                    sc_txt = f"{sc_val:.0f}分" if sc_val is not None else "—"
                    ax.text(
                        c_i,
                        r_i + 0.21,
                        sc_txt,
                        ha="center",
                        va="center",
                        fontsize=8.2,
                        color=sub_col,
                    )

        panel_col = solver_color(sid)
        ax.set_title(
            f"● {solver_display_label(sid)}{cov_tag}",
            fontsize=11.0,
            fontweight="bold",
            color=panel_col,
            loc="left",
            pad=8,
        )

    if last_im is not None:
        cbar_ax = fig.add_axes([0.925, 0.11, 0.014, 0.75])
        cbar = fig.colorbar(last_im, cax=cbar_ax)
        cbar.set_label("标准 7 题金星率 (%)", fontsize=9.2, color=VIZ_THEME.C_SUBTEXT)
        cbar.outline.set_edgecolor(VIZ_THEME.C_BORDER)

    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C5  16 档 EXD 配装速查表（4×4 热力格 · {n_panels} 家代表性高难求解器）",
        subtitle="第 1 回 dp_optimal（standard_live）· 每格上行为 7 标准任务金星率，下行为 3 阶段超难平均总分",
        footer="注：按自身配装对照行（禁断×食药）与列（专家证×主手倍率）即可直接查格；Artisan Expert 仅覆盖 6/7 标准任务（不含普通配方 U31 成品）。",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.946,
        footer_y=0.012,
    )
    plt.subplots_adjust(left=0.095 if ncols_fig == 3 else 0.115, right=0.905, top=0.875, bottom=0.095, wspace=0.10, hspace=0.28)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


# -----------------------------------------------------------------------------
# 16-tier orthogonal factor effects & food_potion x specialist 2x2 interaction
# -----------------------------------------------------------------------------


def canonical_factor_profile(profile: str) -> str | None:
    p = PROFILE_ALIASES.get(profile, profile)
    return p if p in PROFILE_FACTORS else None


def compute_16tier_factor_effects(
    pass1_runs: list[SolverPolicyRun],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
) -> dict[str, Any]:
    """Compute matched-pair marginal gains for 4 orthogonal factors + food_potion x specialist 2x2."""
    by_solver: dict[str, dict[tuple[bool, bool, bool, bool], tuple[float | None, float | None]]] = {}
    solver_labels: dict[str, str] = {}
    for r in pass1_runs:
        if r.timing != "standard_live" or r.policy != "dp_optimal":
            continue
        cp = canonical_factor_profile(r.profile)
        if cp is None:
            continue
        ft = PROFILE_FACTORS[cp]
        s7 = aggregate_standard_7(r, std_missions)
        t3 = aggregate_timed_3(r, timed_missions)
        by_solver.setdefault(r.solver_id, {})[ft] = (s7.gold_rate, t3.expected_score)
        solver_labels[r.solver_id] = solver_display_label(r.solver_id, r.solver_label)

    per_solver: dict[str, dict[str, Any]] = {}
    for sid in sorted(by_solver.keys(), key=solver_sort_order):
        grid = by_solver[sid]
        main_effects: dict[str, dict[str, Any]] = {}
        any_pairs = False
        for fname, fidx, flabel in FACTOR_SPECS:
            d_gold: list[float] = []
            d_score: list[float] = []
            for ft, (g0, sc0) in grid.items():
                if ft[fidx]:
                    continue
                ft_hi = list(ft)
                ft_hi[fidx] = True
                hi = grid.get(tuple(ft_hi))  # type: ignore[arg-type]
                if hi is None:
                    continue
                g1, sc1 = hi
                if g0 is not None and g1 is not None:
                    d_gold.append((g1 - g0) * 100.0)
                if sc0 is not None and sc1 is not None:
                    d_score.append(sc1 - sc0)
            if d_gold or d_score:
                any_pairs = True
            main_effects[fname] = {
                "label": flabel,
                "n_pairs": max(len(d_gold), len(d_score)),
                "gold_delta_pp": (sum(d_gold) / len(d_gold)) if d_gold else None,
                "timed3_score_delta": (sum(d_score) / len(d_score)) if d_score else None,
            }

        if not any_pairs:
            continue

        # 2x2 interaction: food_potion (idx 1) x specialist (idx 2), averaged over melded x tool_175
        cells: dict[tuple[bool, bool], dict[str, float | None]] = {}
        for fp in (False, True):
            for sp in (False, True):
                gs = [
                    v[0] * 100.0
                    for ft, v in grid.items()
                    if ft[1] == fp and ft[2] == sp and v[0] is not None
                ]
                scs = [
                    v[1]
                    for ft, v in grid.items()
                    if ft[1] == fp and ft[2] == sp and v[1] is not None
                ]
                cells[(fp, sp)] = {
                    "gold_pct": (sum(gs) / len(gs)) if gs else None,
                    "timed3_score": (sum(scs) / len(scs)) if scs else None,
                    "n_cells": float(max(len(gs), len(scs))),
                }

        def _contrast(key: str) -> float | None:
            c00 = cells[(False, False)][key]
            c01 = cells[(False, True)][key]
            c10 = cells[(True, False)][key]
            c11 = cells[(True, True)][key]
            if None in (c00, c01, c10, c11):
                return None
            return (c11 - c10) - (c01 - c00)  # type: ignore[operator]

        per_solver[sid] = {
            "solver_label": solver_labels[sid],
            "n_profiles": len(grid),
            "main_effects": main_effects,
            "fp_x_sp_cells": cells,
            "fp_x_sp_interaction_gold_pp": _contrast("gold_pct"),
            "fp_x_sp_interaction_timed3_score": _contrast("timed3_score"),
        }

    return {"per_solver": per_solver}


def write_factor_effects_csv(tables_dir: Path, factor_data: dict[str, Any]) -> Path | None:
    per_solver = factor_data.get("per_solver") or {}
    if not per_solver:
        return None
    rows: list[list[Any]] = []
    for sid, info in per_solver.items():
        me = info["main_effects"]
        cells = info["fp_x_sp_cells"]
        rows.append(
            [
                sid,
                info["solver_label"],
                info["n_profiles"],
                csv_val(me["melded"]["gold_delta_pp"], 1.0, 2),
                csv_val(me["food_potion"]["gold_delta_pp"], 1.0, 2),
                csv_val(me["specialist"]["gold_delta_pp"], 1.0, 2),
                csv_val(me["tool_175"]["gold_delta_pp"], 1.0, 2),
                csv_val(me["melded"]["timed3_score_delta"], 1.0, 1),
                csv_val(me["food_potion"]["timed3_score_delta"], 1.0, 1),
                csv_val(me["specialist"]["timed3_score_delta"], 1.0, 1),
                csv_val(me["tool_175"]["timed3_score_delta"], 1.0, 1),
                csv_val(cells[(False, False)]["gold_pct"], 1.0, 2),
                csv_val(cells[(False, True)]["gold_pct"], 1.0, 2),
                csv_val(cells[(True, False)]["gold_pct"], 1.0, 2),
                csv_val(cells[(True, True)]["gold_pct"], 1.0, 2),
                csv_val(info["fp_x_sp_interaction_gold_pp"], 1.0, 2),
                csv_val(cells[(False, False)]["timed3_score"], 1.0, 1),
                csv_val(cells[(False, True)]["timed3_score"], 1.0, 1),
                csv_val(cells[(True, False)]["timed3_score"], 1.0, 1),
                csv_val(cells[(True, True)]["timed3_score"], 1.0, 1),
                csv_val(info["fp_x_sp_interaction_timed3_score"], 1.0, 1),
            ]
        )
    out = tables_dir / "cosmic_16tier_factor_effects.csv"
    write_csv(
        out,
        [
            "solver_id",
            "solver_label",
            "n_profiles",
            "melded_std7_gold_delta_pp",
            "food_potion_std7_gold_delta_pp",
            "specialist_std7_gold_delta_pp",
            "tool_175_std7_gold_delta_pp",
            "melded_timed3_score_delta",
            "food_potion_timed3_score_delta",
            "specialist_timed3_score_delta",
            "tool_175_timed3_score_delta",
            "cell_no_ns_std7_gold_pct",
            "cell_no_sp_std7_gold_pct",
            "cell_fp_ns_std7_gold_pct",
            "cell_fp_sp_std7_gold_pct",
            "interaction_fp_x_sp_gold_pp",
            "cell_no_ns_timed3_score",
            "cell_no_sp_timed3_score",
            "cell_fp_ns_timed3_score",
            "cell_fp_sp_timed3_score",
            "interaction_fp_x_sp_timed3_score",
        ],
        rows,
    )
    return out


def plot_fig_c6_upgrade_ladder(
    out_path: Path,
    pass1_runs: list[SolverPolicyRun],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
    factor_data: dict[str, Any],
) -> bool:
    """Player-oriented Upgrade Ladder + Specialist-under-Food/NoFood contrast for representative solvers."""
    per_solver = factor_data.get("per_solver") or {}
    if not per_solver:
        return False

    idx_p1: dict[tuple[str, str], SolverPolicyRun] = {}
    for r in pass1_runs:
        if r.timing == "standard_live" and r.policy == "dp_optimal":
            cp = canonical_factor_profile(r.profile)
            if cp is not None:
                idx_p1[(cp, r.base_solver_id)] = r

    chosen = [sid for sid in REPRESENTATIVE_EXPERT_SOLVERS if sid in per_solver]
    if not chosen:
        chosen = list(per_solver.keys())[:4]

    ladder_steps: list[tuple[str, str]] = [
        ("unm_no_ns_150", "纯裸\n白板"),
        ("unm_fp_ns_150", "+食药"),
        ("pen_fp_ns_150", "+禁断"),
        ("pen_fp_sp_150", "+专家证"),
        ("pen_fp_sp_175", "+1.75×\n主手"),
    ]
    xs = list(range(len(ladder_steps)))
    x_lbls = [lbl for _, lbl in ladder_steps]

    fig, (ax_l, ax_m, ax_r) = plt.subplots(1, 3, figsize=(16.8, 6.2), gridspec_kw={"width_ratios": [1.05, 1.05, 1.15]})
    VIZ_THEME.style_axes(ax_l, grid_axis="y")
    VIZ_THEME.style_axes(ax_m, grid_axis="y")
    VIZ_THEME.style_axes(ax_r, grid_axis="y")

    legend_handles = []
    markers = ["o", "s", "P", "D", "^"]

    # Collect start/end y positions to avoid text overlaps
    l_end_pts: list[tuple[float, str, str]] = []
    m_end_pts: list[tuple[float, str, str]] = []

    for s_i, sid in enumerate(chosen):
        col = solver_color(sid)
        mk = markers[s_i % len(markers)]
        ys_g: list[float] = []
        ys_s: list[float] = []
        xs_g: list[int] = []
        xs_s: list[int] = []
        cov_tag = ""
        for step_i, (pid, _) in enumerate(ladder_steps):
            run = idx_p1.get((pid, sid))
            if run is None:
                continue
            s7 = aggregate_standard_7(run, std_missions)
            t3 = aggregate_timed_3(run, timed_missions)
            if s7.supported < s7.total:
                cov_tag = f" [{s7.supported}/{s7.total}]"
            if s7.gold_rate is not None:
                xs_g.append(step_i)
                ys_g.append(s7.gold_rate * 100.0)
            if t3.expected_score is not None:
                xs_s.append(step_i)
                ys_s.append(t3.expected_score)
        lbl = f"{solver_display_label(sid)}{cov_tag}"
        if xs_g:
            (line_obj,) = ax_l.plot(xs_g, ys_g, marker=mk, markersize=6.8, linewidth=2.3, color=col, label=lbl)
            legend_handles.append(line_obj)
            l_end_pts.append((ys_g[-1], f"{ys_g[-1]:.1f}%", col))
        if xs_s:
            ax_m.plot(xs_s, ys_s, marker=mk, markersize=6.8, linewidth=2.3, color=col)
            m_end_pts.append((ys_s[-1], f"{ys_s[-1]:.0f}", col))

    # De-collide right-edge value labels on Panels A & B
    def _place_end_labels(ax: Any, pts: list[tuple[float, str, str]], min_gap: float, x_pos: float) -> None:
        pts_sorted = sorted(pts, key=lambda t: t[0])
        placed: list[tuple[float, float, str, str]] = []
        for y_raw, txt, col in pts_sorted:
            y_adj = y_raw
            if placed and (y_adj - placed[-1][0]) < min_gap:
                y_adj = placed[-1][0] + min_gap
            placed.append((y_adj, y_raw, txt, col))
        for y_adj, _y_raw, txt, col in placed:
            ax.text(x_pos, y_adj, txt, va="center", ha="left", fontsize=8.4, fontweight="bold", color=col)

    _place_end_labels(ax_l, l_end_pts, min_gap=4.2, x_pos=4.14)
    _place_end_labels(ax_m, m_end_pts, min_gap=680.0, x_pos=4.14)

    ax_l.set_xticks(xs)
    ax_l.set_xticklabels(x_lbls, fontsize=8.8)
    ax_l.set_xlim(-0.25, 4.95)
    ax_l.set_ylim(0, 108)
    ax_l.set_ylabel("标准 7 题金星率 (%)", fontsize=9.5)
    ax_l.set_title("A. 配装升级阶梯：标准 7 题金星率", fontsize=10.8, fontweight="bold", loc="left", pad=8)

    ax_m.set_xticks(xs)
    ax_m.set_xticklabels(x_lbls, fontsize=8.8)
    ax_m.set_xlim(-0.25, 4.98)
    ax_m.set_ylim(0, 18800)
    ax_m.set_ylabel("3 阶段超难平均总分", fontsize=9.5)
    ax_m.set_title("B. 配装升级阶梯：3 阶段超难总分", fontsize=10.8, fontweight="bold", loc="left", pad=8)

    # Panel C: Specialist gain under No-Food vs Food+Potion for each representative solver
    bar_x = list(range(len(chosen)))
    no_food_gains: list[float] = []
    with_food_gains: list[float] = []
    short_names: list[str] = []
    for sid in chosen:
        cells = per_solver[sid]["fp_x_sp_cells"]
        g00 = cells[(False, False)]["gold_pct"]
        g01 = cells[(False, True)]["gold_pct"]
        g10 = cells[(True, False)]["gold_pct"]
        g11 = cells[(True, True)]["gold_pct"]
        no_food_gains.append((g01 - g00) if (g01 is not None and g00 is not None) else 0.0)
        with_food_gains.append((g11 - g10) if (g11 is not None and g10 is not None) else 0.0)
        short_names.append(solver_display_label(sid).replace("icexiv ", "icexiv\n").replace(" ", "\n", 1))

    w = 0.34
    b1 = ax_r.bar(
        [x - w / 2 for x in bar_x],
        no_food_gains,
        width=w,
        color=VIZ_THEME.C_ACCENT_AMBER,
        alpha=0.90,
        edgecolor=VIZ_THEME.C_TEXT,
        linewidth=0.5,
        label="无食药时开启专家证",
    )
    b2 = ax_r.bar(
        [x + w / 2 for x in bar_x],
        with_food_gains,
        width=w,
        color=VIZ_THEME.C_ACCENT_BLUE,
        alpha=0.85,
        edgecolor=VIZ_THEME.C_TEXT,
        linewidth=0.5,
        label="满食药时开启专家证",
    )
    ax_r.axhline(0.0, color=VIZ_THEME.C_MUTED, linewidth=0.9)
    for bars in (b1, b2):
        for bar in bars:
            v = bar.get_height()
            ax_r.text(
                bar.get_x() + bar.get_width() / 2.0,
                v + (0.45 if v >= 0 else -0.45),
                f"{v:+.1f}",
                ha="center",
                va="bottom" if v >= 0 else "top",
                fontsize=8.2,
                fontweight="bold",
                color=VIZ_THEME.C_TEXT,
            )

    ax_r.set_xticks(bar_x)
    ax_r.set_xticklabels(short_names, fontsize=8.4)
    y_max_r = max(no_food_gains + with_food_gains + [12.0])
    y_min_r = min(no_food_gains + with_food_gains + [0.0])
    ax_r.set_ylim(y_min_r - 2.0, y_max_r + 5.8)
    ax_r.set_ylabel("标准 7 题金星率净提升 (pp)", fontsize=9.5)
    ax_r.set_title("C. 食药 × 专家：无食药时专家证增益对比", fontsize=10.8, fontweight="bold", loc="left", pad=8)

    # Compute 4-factor mean net gains over these 4 representative expert solvers (clean summary box inside Panel C top)
    rep_me = {
        k: _mean_opt([per_solver[s]["main_effects"][k]["gold_delta_pp"] for s in chosen]) or 0.0
        for k, _, _ in FACTOR_SPECS
    }
    ax_r.text(
        0.02,
        0.96,
        f"{len(chosen)} 家均值净提升：禁断 {rep_me['melded']:+.1f}pp ｜ 食药 {rep_me['food_potion']:+.1f}pp ｜ 专家 {rep_me['specialist']:+.1f}pp ｜ 1.75× {rep_me['tool_175']:+.1f}pp",
        transform=ax_r.transAxes,
        ha="left",
        va="top",
        fontsize=7.5,
        color=VIZ_THEME.C_SUBTEXT,
        bbox=dict(boxstyle="round,pad=0.35", facecolor=VIZ_THEME.C_CARD_BG, edgecolor=VIZ_THEME.C_BORDER, linewidth=0.7),
    )

    # Shared external legend placed cleanly below subtitle (Panel A/B solvers + Panel C bars)
    all_leg_handles = legend_handles + [
        Patch(facecolor=VIZ_THEME.C_ACCENT_AMBER, alpha=0.90, edgecolor=VIZ_THEME.C_TEXT, label="无食药时 +专家证"),
        Patch(facecolor=VIZ_THEME.C_ACCENT_BLUE, alpha=0.85, edgecolor=VIZ_THEME.C_TEXT, label="满食药时 +专家证"),
    ]
    fig.legend(
        handles=all_leg_handles,
        loc="upper left",
        ncol=len(all_leg_handles),
        frameon=False,
        bbox_to_anchor=(0.015, 0.892),
        fontsize=8.3,
    )
    VIZ_THEME.add_header_and_footer(
        fig,
        title=f"图 C6  配装升级阶梯与四因子收益拆解（{len(chosen)} 家代表性高难求解器 · 第 1 回 dp_optimal）",
        subtitle="左/中：按玩家常见投入顺序逐级叠加食药、禁断、专家证与 1.75× 主手；右：无食药与满食药下开启专家证的金星率净提升对照",
        footer=f"注：4 因子边际净提升基于 16 档配对差分计算；头部高难求解器在无食药吃紧时专家证（+15 CP 与专精技）增幅更大，全部 {len(per_solver)} 家明细见表 6.1。",
        left_x=0.02,
        title_y=0.985,
        subtitle_y=0.938,
        footer_y=0.014,
    )
    plt.tight_layout(rect=[0.0, 0.04, 1.0, 0.845])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


# -----------------------------------------------------------------------------
# Markdown report generator (plain, natural Chinese technical prose)
# -----------------------------------------------------------------------------


def _scan_one_sweep_prepare_timeout(sp: Path) -> tuple[str, str, int, int, int, int] | None:
    try:
        raw = sp.read_bytes()
    except OSError:
        return None
    if b"prepare_timeout" not in raw:
        # Fast path: 0 prepare_timeout hits — parse only the small top-level "meta" header, skipping the large "cases" array.
        cases_pos = raw.find(b'"cases"')
        if cases_pos > 0:
            head = raw[:cases_pos].rstrip()
            if head.endswith(b","):
                head = head[:-1]
            try:
                meta = (json.loads(head + b"}") or {}).get("meta") or {}
                if "total_cases" in meta and "supported_cases" in meta and "episodes_per_case" in meta:
                    sid = str(meta.get("solver_id") or sp.stem.replace(".sweep", ""))
                    slabel = str(meta.get("solver_label") or sid)
                    cases_cnt = int(meta["total_cases"])
                    eps_cnt = int(meta["supported_cases"]) * int(meta["episodes_per_case"] or 0)
                    return (sid, slabel, cases_cnt, eps_cnt, 0, 0)
            except Exception:
                pass
    try:
        data = json.loads(raw)
    except Exception:
        return None
    meta = data.get("meta") or {}
    sid = str(meta.get("solver_id") or sp.stem.replace(".sweep", ""))
    slabel = str(meta.get("solver_label") or sid)
    cases_cnt = 0
    eps_cnt = 0
    pt_cases = 0
    pt_eps = 0
    for c in data.get("cases") or []:
        cases_cnt += 1
        eps = c.get("episodes") or []
        eps_cnt += len(eps)
        pt = sum(1 for ep in eps if ep.get("outcome") == "prepare_timeout")
        if pt > 0:
            pt_cases += 1
            pt_eps += pt
    return (sid, slabel, cases_cnt, eps_cnt, pt_cases, pt_eps)


def _aggregate_prepare_timeout_items(
    results: list[tuple[str, str, int, int, int, int] | None],
) -> dict[str, Any]:
    total_cases = 0
    total_episodes = 0
    solvers_seen: set[str] = set()
    by_solver: dict[str, dict[str, Any]] = {}
    for item in results:
        if item is None:
            continue
        sid, slabel, cases_cnt, eps_cnt, pt_cases, pt_eps = item
        solvers_seen.add(sid)
        st = by_solver.setdefault(
            sid,
            {
                "solver_label": solver_display_label(sid, slabel),
                "cases": 0,
                "episodes": 0,
                "prep_to_cases": 0,
                "prep_to_episodes": 0,
            },
        )
        total_cases += cases_cnt
        total_episodes += eps_cnt
        st["cases"] += cases_cnt
        st["episodes"] += eps_cnt
        st["prep_to_cases"] += pt_cases
        st["prep_to_episodes"] += pt_eps
    return {
        "total_cases": total_cases,
        "total_episodes": total_episodes,
        "solver_count": len(solvers_seen),
        "by_solver": by_solver,
    }


def collect_sweep_prepare_timeout_stats(
    dp_dir: Path,
    *,
    executor: concurrent.futures.Executor | None = None,
) -> dict[str, Any]:
    """Scan sibling *.sweep.json files with fast byte-scan prefilter for objective prepare_timeout counts."""
    if not dp_dir.exists():
        return {"total_cases": 0, "total_episodes": 0, "solver_count": 0, "by_solver": {}}
    paths = sorted(dp_dir.rglob("*.sweep.json"))
    if not paths:
        return {"total_cases": 0, "total_episodes": 0, "solver_count": 0, "by_solver": {}}
    if executor is not None:
        results = list(executor.map(_scan_one_sweep_prepare_timeout, paths, chunksize=max(1, len(paths) // 32)))
    else:
        max_w = min(8, os.cpu_count() or 4, len(paths))
        if max_w > 1:
            try:
                with concurrent.futures.ProcessPoolExecutor(max_workers=max_w, mp_context=_get_mp_context()) as ex:
                    results = list(ex.map(_scan_one_sweep_prepare_timeout, paths, chunksize=max(1, len(paths) // (max_w * 4))))
            except Exception:
                results = [_scan_one_sweep_prepare_timeout(p) for p in paths]
        else:
            results = [_scan_one_sweep_prepare_timeout(p) for p in paths]
    return _aggregate_prepare_timeout_items(results)


def generate_markdown_report(
    report_path: Path,
    missions: list[MissionMeta],
    pass1_runs: list[SolverPolicyRun],
    pass2_runs: list[SolverPolicyRun],
    profiles: list[str],
    primary_profile: str,
    charts_rel_prefix: str,
    tables_rel_prefix: str,
    generated_charts: dict[str, bool],
    factor_data: dict[str, Any] | None = None,
    prepare_timeout_stats: dict[str, Any] | None = None,
    perf_info: dict[str, Any] | None = None,
) -> None:
    std_missions = [m for m in missions if not m.is_timed_3stage]
    timed_missions = [m for m in missions if m.is_timed_3stage]
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    has_pass2 = any(r.policy == "native" for r in pass2_runs)

    lines: list[str] = []
    lines.append("# FF14 7.x 宇宙探索任务多求解器评测报告")
    lines.append("")
    lines.append(
        f"> 生成时间：{now_str} ｜ 计分规则：国服 7.55 真实计分（`official_cn_755_v1`）｜ "
        f"任务集：`dataset/cosmic_missions_7x.json`（7 标准任务 + 3 三阶段超难，共 14 道配方）｜ 装备档位：**{len(profiles)} 档**"
    )
    lines.append("")

    # Executive summary: plain, objective, reader-friendly key findings up front
    lines.append("## 核心发现与结论梳理")
    lines.append("")
    p1_index_top = {
        (r.profile, r.base_solver_id): r
        for r in pass1_runs
        if r.timing == "standard_live" and r.policy == "dp_optimal"
    }
    p2_index_top: dict[tuple[str, str, str], SolverPolicyRun] = {
        (r.profile, r.base_solver_id, pass2_variant_kind(r.solver_id)): r
        for r in pass2_runs
        if r.timing == "standard_live" and r.policy == "native"
    }
    per_solver_factors = (factor_data or {}).get("per_solver") or {}

    # 1) Core performance on primary_profile & top tier
    prim_summary_pairs = sort_paired_by_score(
        build_two_pass_rows(pass1_runs, pass2_runs, primary_profile, "standard_live"),
        std_missions,
        timed_missions,
    )
    top_p1_items: list[str] = []
    for sid in ("icexiv-sh-det-50ms", "icexiv-puct-20ms", "icexiv-pure-rl", "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "artisan-expert"):
        r1 = p1_index_top.get((primary_profile, sid))
        if r1 is None:
            continue
        s7 = aggregate_standard_7(r1, std_missions)
        t3 = aggregate_timed_3(r1, timed_missions)
        cov = f"（{s7.supported}/{s7.total}）" if s7.supported < s7.total else ""
        top_p1_items.append(
            f"`{solver_display_label(sid)}`{cov} 标准 {fmt_pct(s7.gold_rate)} / 超难 {fmt_num(t3.expected_score, 0)} 分"
        )
    if top_p1_items:
        lines.append(
            f"- **高区分度主档（`{primary_profile}` · {PROFILE_LABELS.get(primary_profile, primary_profile)}）**："
            f"在第 1 回离线最优分配（`dp_optimal`）下，各代表求解器表现为：{'；'.join(top_p1_items)}。"
        )

    # 2) Pass 1 vs Pass 2 gap (DualBox and cap1-litas1 objectively side-by-side)
    if has_pass2:
        gap_notes: list[str] = []
        for check_prof, tag_zh in (("pen_fp_sp_175", "顶配 `pen_fp_sp_175`"), (primary_profile, f"主档 `{primary_profile}`")):
            r1 = p1_index_top.get((check_prof, "icexiv-puct-20ms"))
            r2_db = p2_index_top.get((check_prof, "icexiv-puct-20ms", "dualbox"))
            r2_c1 = p2_index_top.get((check_prof, "icexiv-puct-20ms", "cap1_litas1"))
            if r1 is not None and (r2_db is not None or r2_c1 is not None):
                s7_1, t3_1 = aggregate_standard_7(r1, std_missions), aggregate_timed_3(r1, timed_missions)
                parts: list[str] = []
                if r2_db is not None:
                    s7_2, t3_2 = aggregate_standard_7(r2_db, std_missions), aggregate_timed_3(r2_db, timed_missions)
                    ratio_s = (
                        f"（占 DP 上限 {t3_2.expected_score / t3_1.expected_score * 100.0:.1f}%）"
                        if (t3_1.expected_score and t3_2.expected_score)
                        else ""
                    )
                    parts.append(f"`DualBox` 标准 {fmt_pct(s7_2.gold_rate)} / 超难 {fmt_num(t3_2.expected_score, 0)} 分{ratio_s}")
                if r2_c1 is not None:
                    s7_c, t3_c = aggregate_standard_7(r2_c1, std_missions), aggregate_timed_3(r2_c1, timed_missions)
                    ratio_c = (
                        f"（占 DP 上限 {t3_c.expected_score / t3_1.expected_score * 100.0:.1f}%）"
                        if (t3_1.expected_score and t3_c.expected_score)
                        else ""
                    )
                    parts.append(f"`cap1-litas1` 标准 {fmt_pct(s7_c.gold_rate)} / 超难 {fmt_num(t3_c.expected_score, 0)} 分{ratio_c}")
                gap_notes.append(
                    f"{tag_zh}上 `icexiv PUCT 20ms`（DP 上限：标准 {fmt_pct(s7_1.gold_rate)} / 超难 {fmt_num(t3_1.expected_score, 0)} 分）：{'，'.join(parts)}"
                )
        if gap_notes:
            n_p2_sids = len({r.solver_id for r in pass2_runs if r.policy == "native"})
            lines.append(
                f"- **第 2 回在线任务模拟（DualBox 任务级 / cap1-litas1 单炉默认，共 {n_p2_sids} 组配置）**：{'；'.join(gap_notes)}。"
            )

    # 3) Cross-craft charge policy value
    r_dp_ref = p1_index_top.get((primary_profile, "icexiv-puct-20ms"))
    r_zr_ref = next(
        (r for r in pass1_runs if r.profile == primary_profile and r.timing == "standard_live" and r.policy == "zero_duty" and r.base_solver_id == "icexiv-puct-20ms"),
        None,
    )
    r_ev_ref = next(
        (r for r in pass1_runs if r.profile == primary_profile and r.timing == "standard_live" and r.policy == "even_cap" and r.base_solver_id == "icexiv-puct-20ms"),
        None,
    )
    if r_dp_ref and r_zr_ref and r_ev_ref:
        s_dp, t_dp = aggregate_standard_7(r_dp_ref, std_missions), aggregate_timed_3(r_dp_ref, timed_missions)
        s_zr, t_zr = aggregate_standard_7(r_zr_ref, std_missions), aggregate_timed_3(r_zr_ref, timed_missions)
        s_ev, t_ev = aggregate_standard_7(r_ev_ref, std_missions), aggregate_timed_3(r_ev_ref, timed_missions)
        lines.append(
            f"- **跨炉充能分配的价值**：以主档 `icexiv PUCT 20ms` 为例，从禁用限定技能（`zero_duty`：{fmt_pct(s_zr.gold_rate)} / {fmt_num(t_zr.expected_score, 0)} 分）到均分上限（`even_cap`：{fmt_pct(s_ev.gold_rate)} / {fmt_num(t_ev.expected_score, 0)} 分）再到离线最优分配（`dp_optimal`：{fmt_pct(s_dp.gold_rate)} / {fmt_num(t_dp.expected_score, 0)} 分），跨炉充能调度在标准任务与三阶段超难上均带来稳定提升。"
        )

    # 4) 16-tier upgrade order & specialist x food_potion practical insight
    if per_solver_factors:
        rep_sids = [s for s in REPRESENTATIVE_EXPERT_SOLVERS if s in per_solver_factors]
        if rep_sids:
            m_g = _mean_opt([per_solver_factors[s]["main_effects"]["melded"]["gold_delta_pp"] for s in rep_sids])
            f_g = _mean_opt([per_solver_factors[s]["main_effects"]["food_potion"]["gold_delta_pp"] for s in rep_sids])
            s_g = _mean_opt([per_solver_factors[s]["main_effects"]["specialist"]["gold_delta_pp"] for s in rep_sids])
            t_g = _mean_opt([per_solver_factors[s]["main_effects"]["tool_175"]["gold_delta_pp"] for s in rep_sids])
            m_s = _mean_opt([per_solver_factors[s]["main_effects"]["melded"]["timed3_score_delta"] for s in rep_sids])
            f_s = _mean_opt([per_solver_factors[s]["main_effects"]["food_potion"]["timed3_score_delta"] for s in rep_sids])
            s_s = _mean_opt([per_solver_factors[s]["main_effects"]["specialist"]["timed3_score_delta"] for s in rep_sids])
            t_s = _mean_opt([per_solver_factors[s]["main_effects"]["tool_175"]["timed3_score_delta"] for s in rep_sids])
            lines.append(
                f"- **16 档配装提升优先级（{len(rep_sids)} 家代表性高难求解器均值）**：禁断（`{m_g:+.1f} pp` / `{m_s:+.0f}` 分）与食药（`{f_g:+.1f} pp` / `{f_s:+.0f}` 分）是最大的两项属性杠杆；其次为专家证（`{s_g:+.1f} pp` / `{s_s:+.0f}` 分）与 1.75× 主手（`{t_g:+.1f} pp` / `{t_s:+.0f}` 分，在三阶段超难上 1.75× 红球倍率收益高于专家证）。此外，在无食药吃紧档位开启专家证（+15 CP 与专精技能）的金星率增幅明显大于满食药高配档（详见图 C5 速查格与图 C6 阶梯图）。"
            )
    lines.append("")

    # Section 1: Overview & methodology
    lines.append("## 1. 评测结构与计分说明")
    lines.append("")
    lines.append("本报告与常规 45 题单炉评测相互独立，专门评测 FF14 7.x 宇宙探索完整任务（`WKSMissionUnit`），采用「`理论最优 (DP)` vs `原生调度 (v2)`」两回结构。**两回均为离线模拟器评测（非游戏服实机）**：DP 为单炉扫测后离线理想充能分配上限，v2 为求解器接入 Protocol v2 任务上下文自主跨炉调度的端到端模拟结果。")
    lines.append("")
    lines.append(
        "- **第 1 回 · 理论最优 (DP)（全员同尺）**：对全部参评求解器按 `(配方, 初始品质, 充能档位 c)` 扫测单炉分布，再由 Rust 离线动态规划引擎直接调用同一套 7.55 计分模块算出每个任务的理论最优跨炉分配成绩（`dp_optimal`），同时输出 `even_cap`、`passthrough`、`zero_duty` 对照。"
    )
    lines.append(
        "- **第 2 回 · 在线任务模拟（Protocol v2）**：在离线任务状态机模拟器上端到端运行 `icexiv-craft` 上游两套宇宙策略实现（均无倒计时逻辑）："
        "（a）`DualBox`（`*-native-v2`）：调用上游 `CosmicMissionMachine` 与 `DualBoxSolverPool`，执行多档补分目标与双槽反事实充能分配；"
        "（b）`cap1-litas1`（`*-cap1-litas1`）：调用上游 `CosmicDutyCraftState::apply_lit_as_1_to_solver_state`，执行单炉默认上限 1 与二值 `0/1` 充能边界投影。"
    )
    lines.append("")
    lines.append("### 任务列表")
    lines.append("")
    lines.append("| 任务编号 | 名称 | 类型 | 限时 | 限定技能 | 铜/银/金星线或阶段规则 |")
    lines.append("| :--- | :--- | :--- | :---: | :---: | :--- |")
    for m in missions:
        t_str = f"{m.time_limit_sec}s" if m.time_limit_sec > 0 else "无"
        rule_str = (
            "3 阶段过段返时/返充能，倍率 1.0x / 1.5x / 2.0x"
            if m.is_timed_3stage
            else f"B={m.bronze_score} / S={m.silver_score} / G={m.gold_score}"
        )
        lines.append(
            f"| `{m.unit_tag}` | {m.name_zh} | `{m.mission_type}` | {t_str} | {m.duty_action_zh}×{m.total_duty_charges} | {rule_str} |"
        )
    lines.append("")

    # Section 2: Core two-column comparison (Pass 1 dp_optimal vs Pass 2 native)
    lines.append("## 2. 两回核心对比总表")
    lines.append("")
    if not has_pass2:
        lines.append(
            "> 说明：当前尚未检测到第 2 回原生调度 (v2) JSON，右列暂标为「—」；完成第 2 回端到端模拟后重跑本脚本即可自动填充两列同台对比。"
        )
        lines.append("")

    # Stratified display: when >4 profiles (e.g. full 16-tier run), focus Section 2 main tables
    # on core4 representative tiers so the report stays scannable; all tiers live in CSVs & Section 6.
    if len(profiles) > 4:
        display_profiles = [p for p in CORE4_PROFILES if p in profiles]
        if len(display_profiles) < 2:
            display_profiles = profiles[:4]
        lines.append(
            f"> 分层展示说明：本次共评测 **{len(profiles)} 档**装备；主表聚焦代表性核心档位（`{'`、`'.join(display_profiles)}`），"
            f"全部 {len(profiles)} 档明细已写入 `{tables_rel_prefix}/cosmic_two_pass_overview.csv`，"
            f"四因子主效应与 `食药 × 专家` 交互效应见第 6 节。"
        )
        lines.append("")
    else:
        display_profiles = profiles

    for d_idx, prof in enumerate(display_profiles, 1):
        p2_vars = index_pass2_by_variant(pass2_runs, prof, "standard_live")
        pairs = sort_paired_by_score(
            build_two_pass_rows(pass1_runs, pass2_runs, prof, "standard_live"),
            std_missions,
            timed_missions,
        )
        if not pairs:
            continue
        lines.append(f"### 2.{d_idx} 装备档位：`{prof}`（{PROFILE_LABELS.get(prof, prof)}）")
        lines.append("")
        lines.append(
            "| 求解器 | 列 1：第 1 回·理论最优 (DP) — 7 标准金星 / 银星 / 均分 | 列 1：第 1 回·理论最优 (DP) — 3 超难均分（影子） / S2 率 | 列 2：第 2 回·在线模拟 — 7 标准金星 / 银星 / 均分 | 列 2：第 2 回·在线模拟 — 3 超难均分（影子） / S2 率 |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: |")

        def _fmt_p2_cells(run_p2: SolverPolicyRun | None) -> tuple[str, str]:
            if run_p2 is None:
                return ("—", "—")
            s7_2 = aggregate_standard_7(run_p2, std_missions)
            t3_2 = aggregate_timed_3(run_p2, timed_missions)
            c2_std = (
                f"{fmt_pct(s7_2.gold_rate)} / {fmt_pct(s7_2.silver_or_better_rate)} / {fmt_num(s7_2.expected_score, 0)}"
                + (f" ({s7_2.supported}/{s7_2.total})" if s7_2.supported < s7_2.total else "")
            )
            c2_t3 = (
                "—"
                if t3_2.supported == 0
                else (
                    f"{fmt_num(t3_2.expected_score, 0)} ({fmt_num(t3_2.shadow_score, 0)}) / {fmt_pct(t3_2.stage2_rate)}"
                    + (f" ({t3_2.supported}/{t3_2.total})" if t3_2.supported < t3_2.total else "")
                )
            )
            return (c2_std, c2_t3)

        for sid, r1, r2 in pairs:
            vmap = p2_vars.get(sid, {})
            r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
            r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
            primary_r2 = r2_db or r2_c1

            lbl = solver_display_label(sid, (r1 or primary_r2).solver_label if (r1 or primary_r2) else sid)
            if primary_r2 is not None:
                lbl_with_mode = f"{lbl}（回2：`{pass2_variant_label(primary_r2.solver_id)}`）"
            else:
                lbl_with_mode = lbl
            if r1 is not None:
                s7 = aggregate_standard_7(r1, std_missions)
                t3 = aggregate_timed_3(r1, timed_missions)
                c1_std = (
                    f"{fmt_pct(s7.gold_rate)} / {fmt_pct(s7.silver_or_better_rate)} / {fmt_num(s7.expected_score, 0)}"
                    + (f" ({s7.supported}/{s7.total})" if s7.supported < s7.total else "")
                )
                c1_t3 = (
                    "—"
                    if t3.supported == 0
                    else (
                        f"{fmt_num(t3.expected_score, 0)} ({fmt_num(t3.shadow_score, 0)}) / {fmt_pct(t3.stage2_rate)}"
                        + (f" ({t3.supported}/{t3.total})" if t3.supported < t3.total else "")
                    )
                )
            else:
                c1_std, c1_t3 = "—", "—"

            c2_std, c2_t3 = _fmt_p2_cells(primary_r2)
            lines.append(f"| {lbl_with_mode} | {c1_std} | {c1_t3} | {c2_std} | {c2_t3} |")
            if r2_db is not None and r2_c1 is not None:
                c2_std_c1, c2_t3_c1 = _fmt_p2_cells(r2_c1)
                lines.append(f"| {lbl}（回2：`cap1-litas1`） | — | — | {c2_std_c1} | {c2_t3_c1} |")
        lines.append("")

    if generated_charts.get("c1"):
        lines.append(f"![图 C1 两回核心对比]({charts_rel_prefix}/fig_c1_two_pass_comparison.png)")
        lines.append("")

    # Section 3: 7 Standard Missions
    lines.append(f"## 3. 7 个标准任务专项汇总（主档位：`{primary_profile}`）")
    lines.append("")
    prim_p2_vars = index_pass2_by_variant(pass2_runs, primary_profile, "standard_live")
    prim_pairs = sort_paired_by_score(
        build_two_pass_rows(pass1_runs, pass2_runs, primary_profile, "standard_live"),
        std_missions,
        timed_missions,
    )
    lines.append("| 求解器 | 回次 / 策略 | 支持数 | 金星率 | 银星及以上率 | 铜星及以上率 | 均分 | 1 发金星率 | 备箱翻盘率 (7题均摊贡献) | 均炉数 |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for sid, r1, r2 in prim_pairs:
        vmap = prim_p2_vars.get(sid, {})
        r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
        r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
        for tag, run in (("第 1 回 · dp_optimal", r1), ("第 2 回 · DualBox", r2_db), ("第 2 回 · cap1-litas1", r2_c1)):
            if run is None:
                continue
            s7 = aggregate_standard_7(run, std_missions)
            lines.append(
                f"| {solver_display_label(sid, run.solver_label)} | {tag} | {s7.supported}/{s7.total} | "
                f"{fmt_pct(s7.gold_rate)} | {fmt_pct(s7.silver_or_better_rate)} | {fmt_pct(s7.bronze_or_better_rate)} | "
                f"{fmt_num(s7.expected_score, 1)} | {fmt_pct(s7.first_round_gold_rate)} | "
                f"{fmt_pct(s7.spare_recovery_gold_rate)} | {fmt_num(s7.avg_crafts, 2)} |"
            )
    lines.append("")
    if generated_charts.get("c2"):
        lines.append(f"![图 C2 标准 7 题逐题金星率]({charts_rel_prefix}/fig_c2_standard7_breakdown.png)")
        lines.append("")

    # Section 4: 3 Timed 3-Stage Missions
    lines.append(f"## 4. 3 个三阶段超难任务专项汇总（主档位：`{primary_profile}`）")
    lines.append("")
    lines.append("| 求解器 | 回次 / 策略 | 支持数 | 均总分 | 影子时钟均总分 | 影子折损 | 过 Stage 1 率 | 过 Stage 2 率 | 均完成炉数 | 均耗充能 |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for sid, r1, r2 in prim_pairs:
        vmap = prim_p2_vars.get(sid, {})
        r2_db = vmap.get("dualbox") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "dualbox") else None)
        r2_c1 = vmap.get("cap1_litas1") if vmap else (r2 if (r2 is not None and pass2_variant_kind(r2.solver_id) == "cap1_litas1") else None)
        for tag, run in (("第 1 回 · dp_optimal", r1), ("第 2 回 · DualBox", r2_db), ("第 2 回 · cap1-litas1", r2_c1)):
            if run is None:
                continue
            t3 = aggregate_timed_3(run, timed_missions)
            if t3.supported == 0:
                continue
            lines.append(
                f"| {solver_display_label(sid, run.solver_label)} | {tag} | {t3.supported}/{t3.total} | "
                f"{fmt_num(t3.expected_score, 0)} | {fmt_num(t3.shadow_score, 0)} | "
                f"{fmt_delta_num(t3.shadow_score, t3.expected_score, 0)} | {fmt_pct(t3.stage1_rate)} | "
                f"{fmt_pct(t3.stage2_rate)} | {fmt_num(t3.avg_completed_crafts, 2)} | {fmt_num(t3.avg_charges_used, 2)} |"
            )
    lines.append("")
    if generated_charts.get("c3"):
        lines.append(f"![图 C3 三阶段超难均总分与影子时钟]({charts_rel_prefix}/fig_c3_timed3_stages_shadow.png)")
        lines.append("")

    # Section 5: Pass 1 Charge Policy Ablation
    lines.append(f"## 5. 第 1 回跨炉充能策略消融（主档位：`{primary_profile}`）")
    lines.append("")
    idx_p1 = {
        (r.base_solver_id, r.policy): r
        for r in pass1_runs
        if r.profile == primary_profile and r.timing == "standard_live"
    }
    p1_sids = [sid for sid, r1, _ in prim_pairs if r1 is not None]
    lines.append("| 求解器 | 标准 7 题：`zero_duty` | `passthrough` | `even_cap` | `dp_optimal` | DP − `even_cap` | 3 超难：`even_cap` | 3 超难：`dp_optimal` |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for sid in p1_sids:
        r_dp = idx_p1.get((sid, "dp_optimal"))
        if r_dp is None:
            continue
        r_ev = idx_p1.get((sid, "even_cap"))
        r_pa = idx_p1.get((sid, "passthrough"))
        r_zr = idx_p1.get((sid, "zero_duty"))
        s_dp, t_dp = aggregate_standard_7(r_dp, std_missions), aggregate_timed_3(r_dp, timed_missions)
        s_ev, t_ev = (
            (aggregate_standard_7(r_ev, std_missions), aggregate_timed_3(r_ev, timed_missions))
            if r_ev
            else (None, None)
        )
        s_pa = aggregate_standard_7(r_pa, std_missions) if r_pa else None
        s_zr = aggregate_standard_7(r_zr, std_missions) if r_zr else None

        def _fmt_std_cell(agg: Standard7Agg | None) -> str:
            if agg is None:
                return "—"
            base = fmt_pct(agg.gold_rate)
            return f"{base} ({agg.supported}/{agg.total})" if agg.supported < agg.total else base

        def _fmt_t3_cell(agg: Timed3Agg | None) -> str:
            if agg is None or agg.supported == 0:
                return "—"
            base = fmt_num(agg.expected_score, 0)
            return f"{base} ({agg.supported}/{agg.total})" if agg.supported < agg.total else base

        lines.append(
            f"| {solver_display_label(sid, r_dp.solver_label)} | "
            f"{_fmt_std_cell(s_zr)} | {_fmt_std_cell(s_pa)} | "
            f"{_fmt_std_cell(s_ev)} | {_fmt_std_cell(s_dp)} | "
            f"{fmt_delta_pp(s_dp.gold_rate, s_ev.gold_rate if s_ev else None)} | "
            f"{_fmt_t3_cell(t_ev)} | {_fmt_t3_cell(t_dp)} |"
        )
    lines.append("")
    if generated_charts.get("c4"):
        lines.append(f"![图 C4 充能策略消融]({charts_rel_prefix}/fig_c4_policy_ablation.png)")
        lines.append("")

    # Section 6: Gear profile lookup & 16-tier orthogonal factor effects
    has_sec6 = (len(profiles) >= 2 and bool(generated_charts.get("c5"))) or bool(per_solver_factors)
    if has_sec6:
        lines.append(f"## 6. {len(profiles)} 档配装速查与升级阶梯分析")
        lines.append("")
        if len(profiles) >= 2 and generated_charts.get("c5"):
            lines.append(f"![图 C5 16 档 EXD 配装速查表]({charts_rel_prefix}/fig_c5_gear_lookup_4x4.png)")
            lines.append("")
        if per_solver_factors:
            lines.append("### 6.1 四因子正交边际净增益与 食药 × 专家 2×2 交互效应（第 1 回 `dp_optimal`）")
            lines.append("")
            lines.append(
                "| 求解器 | 档位数 | 禁断 Δ金星 / Δ3段分 | 食药 Δ金星 / Δ3段分 | 专家 Δ金星 / Δ3段分 | 1.75× Δ金星 / Δ3段分 | 食药×专家 交互项 (Δ金星 / Δ3段分) |"
            )
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
            for sid, info in per_solver_factors.items():
                me = info["main_effects"]

                def _fmt_pair(k: str) -> str:
                    g = me[k]["gold_delta_pp"]
                    sc = me[k]["timed3_score_delta"]
                    gs = "—" if g is None else f"{g:+.1f} pp"
                    ss = "—" if sc is None else f"{sc:+.0f}"
                    return f"{gs} / {ss}"

                ig = info["fp_x_sp_interaction_gold_pp"]
                is_ = info["fp_x_sp_interaction_timed3_score"]
                inter_s = f"{'—' if ig is None else f'{ig:+.1f} pp'} / {'—' if is_ is None else f'{is_:+.0f}'}"
                lines.append(
                    f"| {info['solver_label']} | {info['n_profiles']} | "
                    f"{_fmt_pair('melded')} | {_fmt_pair('food_potion')} | "
                    f"{_fmt_pair('specialist')} | {_fmt_pair('tool_175')} | {inter_s} |"
                )
            lines.append("")
            if generated_charts.get("c6"):
                lines.append(f"![图 C6 配装升级阶梯与四因子收益拆解]({charts_rel_prefix}/fig_c6_upgrade_ladder.png)")
                lines.append("")

    # Section 7 (or 6 when single-profile): Data files index & dynamically generated coverage notes
    idx_sec_num = 7 if has_sec6 else 6
    if perf_info and perf_info.get("enabled"):
        matched_map = perf_info.get("matched_solvers") or {}
        host_tag = perf_info.get("host_tag") or ""
        host_str = f"（基准机：`{host_tag}`）" if host_tag else ""
        lines.append(f"## {idx_sec_num}. 1P 独占性能与内存微基准参考")
        lines.append("")
        lines.append(
            f"> 来源：**1P 独占性能微基准**{host_str}（命中 {len(matched_map)} 家求解器）；任务得分、金星率与影子时钟折损仍严格来自全量分数 JSON。"
        )
        lines.append("")
        lines.append("| 求解器 | 模式 | 轨道 | 均值延迟 (ms) | P50 / P95 (ms) | 峰值 RSS (MiB) |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for sid in sorted(matched_map.keys(), key=solver_sort_order):
            info = matched_map[sid]
            lat_s = fmt_num(info.get("step_ms_mean"), 3) if info.get("step_ms_mean") is not None else "—"
            if info.get("step_ms_p50") is not None or info.get("step_ms_p95") is not None:
                p_s = f"{fmt_num(info.get('step_ms_p50'), 3)} / {fmt_num(info.get('step_ms_p95'), 3)}"
            else:
                p_s = "—"
            rss_s = fmt_num(info.get("peak_rss_mib"), 1) if info.get("peak_rss_mib") else "—"
            lines.append(
                f"| {info['solver_label']} | `{info['mode']}` | `{info['track']}` | {lat_s} | {p_s} | {rss_s} |"
            )
        lines.append("")
        idx_sec_num += 1

    lines.append(f"## {idx_sec_num}. 口径说明与产物索引")
    lines.append("")
    partial_notes: list[str] = []
    seen_partial: set[tuple[str, str]] = set()
    for r in sorted(
        [x for x in (pass1_runs + pass2_runs) if x.timing == "standard_live" and x.policy in ("dp_optimal", "native")],
        key=lambda x: (x.pass_name, solver_sort_order(x.solver_id), x.profile),
    ):
        s7 = aggregate_standard_7(r, std_missions)
        t3 = aggregate_timed_3(r, timed_missions)
        if s7.supported < s7.total or t3.supported < t3.total:
            k = (r.pass_name, r.solver_id)
            if k in seen_partial:
                continue
            seen_partial.add(k)
            tag = "回1·DP" if r.pass_name == "pass1_dp" else "回2·原生"
            partial_notes.append(
                f"`{solver_display_label(r.solver_id, r.solver_label)}`（{tag}：标准 `{s7.supported}/{s7.total}`、超难 `{t3.supported}/{t3.total}`）"
            )
    if partial_notes:
        lines.append(
            f"- **部分覆盖声明**：以下求解器在本轮数据中未覆盖全部任务，所有聚合均值均严格按各自支持子集计算：{'；'.join(partial_notes)}。"
        )
    else:
        lines.append(
            "- **覆盖声明**：本轮数据中全部参评求解器均完整覆盖当前任务集（所有标准与三阶段超难任务 `supported == total`）。"
        )
    lines.append(
        "- **影子时钟与指标口径**：仅 `standard_live` 具备 `standard_live_shadow` 影子时钟对照（`ideal_gcd` 影子列留空不伪造零折损）；第 2 回 `备箱翻盘率` 为全部 7 个标准任务的均摊贡献，满足 `1 发金星率 + 备箱翻盘率 = 金星率`。"
    )
    if prepare_timeout_stats and prepare_timeout_stats.get("total_cases", 0) > 0:
        pt_items: list[str] = []
        by_s = prepare_timeout_stats.get("by_solver") or {}
        for sid in sorted(by_s.keys(), key=solver_sort_order):
            st = by_s[sid]
            if st["prep_to_cases"] > 0:
                pt_items.append(
                    f"`{st['solver_label']}` 共 {st['prep_to_cases']}/{st['cases']} 用例（{st['prep_to_episodes']}/{st['episodes']} 局）"
                )
        total_c = prepare_timeout_stats["total_cases"]
        n_sol = prepare_timeout_stats["solver_count"]
        if pt_items:
            other_cnt = max(0, n_sol - len(pt_items))
            lines.append(
                f"- **初始化超时统计**：第 1 回单炉扫测统一设 `prepare_timeout_ms = 120000`（连续 2 次触发 `prepare_timeout` 时按失败计入同用例剩余局数，保持在支持分母内）。全部 {total_c} 个扫测用例中，发生 `prepare_timeout` 的求解器为：{'；'.join(pt_items)}；其余 {other_cnt} 家求解器为 0 例。"
            )
        else:
            lines.append(
                f"- **初始化超时统计**：第 1 回全部 {total_c} 个单炉扫测用例在 `prepare_timeout_ms = 120000` 上限下均未发生 `prepare_timeout`（0 例）。"
            )
    lines.append("- **数据表**：")
    table_names = [
        "cosmic_two_pass_overview.csv",
        "cosmic_standard_7_summary.csv",
        "cosmic_timed_3_summary.csv",
        "cosmic_per_mission_detail.csv",
        "cosmic_pass1_policy_ablation.csv",
    ]
    if per_solver_factors:
        table_names.append("cosmic_16tier_factor_effects.csv")
    for fname in table_names:
        lines.append(f"  - [`{fname}`]({tables_rel_prefix}/{fname})")
    lines.append("- **关联报告**：常规 2.0–7.55 单炉 45 题评测见 [常规单炉评测报告](single-craft.md)。")
    lines.append("")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines), encoding="utf-8")


# -----------------------------------------------------------------------------
# Main entry point
# -----------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Generate two-pass Cosmic Exploration benchmark tables, headless charts, and report."
    )
    ap.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="Path to cosmic_missions_7x.json")
    ap.add_argument("--dp-dir", type=Path, default=DEFAULT_DP_DIR, help="Directory with Pass 1 CosmicDpReport JSONs")
    ap.add_argument(
        "--online-dir",
        type=Path,
        default=DEFAULT_ONLINE_DIR,
        help="Directory with Pass 2 MissionBenchmarkReport JSONs",
    )
    ap.add_argument(
        "--primary-profile",
        type=str,
        default="era_bis_bare",
        help="Primary gear profile highlighted in detailed sections and charts (default: era_bis_bare)",
    )
    ap.add_argument(
        "--perf-dir",
        type=Path,
        default=DEFAULT_PERF_DIR,
        help="Optional directory with standalone 1P exclusive performance & memory microbench JSONs (falls back seamlessly if absent)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Optional isolated output directory (writes cosmic_tables/, cosmic_charts/, cosmic-mission.md)",
    )
    return ap.parse_args()


def _render_chart_worker(task: tuple[str, tuple[Any, ...]]) -> tuple[str, bool]:
    """Multiprocess worker for strictly headless Agg matplotlib chart rendering."""
    chart_id, args_tuple = task
    if not _MPL_CONFIGURED:
        configure_matplotlib_style()
    dispatch = {
        "c1": plot_fig_c1_two_pass_comparison,
        "c2": plot_fig_c2_standard7_breakdown,
        "c3": plot_fig_c3_timed3_stages_shadow,
        "c4": plot_fig_c4_policy_ablation,
        "c5": plot_fig_c5_gear_lookup_4x4,
        "c6": plot_fig_c6_upgrade_ladder,
    }
    return (chart_id, bool(dispatch[chart_id](*args_tuple)))


def _render_chart_worker_fork(chart_id: str) -> tuple[str, bool]:
    """Fork worker that inherits pre-warmed matplotlib & read-only chart inputs via CoW without re-pickling."""
    return _render_chart_worker((chart_id, _FORK_CHART_ARGS[chart_id]))


def main() -> int:
    args = parse_args()
    if not args.dataset.is_file():
        print(f"[ERROR] dataset not found: {args.dataset}", file=sys.stderr)
        return 1

    chosen_font = configure_matplotlib_style()
    missions = load_dataset_missions(args.dataset)
    dp_dir = args.dp_dir
    if dp_dir == DEFAULT_DP_DIR and not dp_dir.exists() and FALLBACK_DP_DIR.exists():
        dp_dir = FALLBACK_DP_DIR

    dp_paths = (
        [p for p in sorted(dp_dir.rglob("*.json")) if not p.name.endswith(".sweep.json")]
        if dp_dir.exists()
        else []
    )
    online_paths = sorted(args.online_dir.rglob("*.json")) if args.online_dir.exists() else []
    sweep_paths = sorted(dp_dir.rglob("*.sweep.json")) if dp_dir.exists() else []

    mp_ctx = _get_mp_context()
    load_workers = min(12, os.cpu_count() or 4)
    if load_workers > 1 and (len(dp_paths) + len(online_paths) + len(sweep_paths)) > 1:
        try:
            with concurrent.futures.ProcessPoolExecutor(max_workers=load_workers, mp_context=mp_ctx) as load_ex:
                it_p2 = load_ex.map(_parse_pass2_online_file, online_paths, chunksize=max(1, len(online_paths) // (load_workers * 2))) if online_paths else []
                it_p1 = load_ex.map(_parse_pass1_dp_file, dp_paths, chunksize=max(1, len(dp_paths) // (load_workers * 3))) if dp_paths else []
                it_pt = load_ex.map(_scan_one_sweep_prepare_timeout, sweep_paths, chunksize=max(1, len(sweep_paths) // (load_workers * 3))) if sweep_paths else []
                pass2_runs = [r for r in it_p2 if r is not None]
                pass1_runs = [r for chunk in it_p1 for r in chunk]
                prepare_timeout_stats = _aggregate_prepare_timeout_items(list(it_pt))
        except Exception:
            pass1_runs = [r for p in dp_paths for r in _parse_pass1_dp_file(p)]
            pass2_runs = [r for p in online_paths if (r := _parse_pass2_online_file(p)) is not None]
            prepare_timeout_stats = _aggregate_prepare_timeout_items([_scan_one_sweep_prepare_timeout(p) for p in sweep_paths])
    else:
        pass1_runs = [r for p in dp_paths for r in _parse_pass1_dp_file(p)]
        pass2_runs = [r for p in online_paths if (r := _parse_pass2_online_file(p)) is not None]
        prepare_timeout_stats = _aggregate_prepare_timeout_items([_scan_one_sweep_prepare_timeout(p) for p in sweep_paths])

    if not pass1_runs and not pass2_runs:
        print(
            f"[ERROR] no Cosmic benchmark JSONs found under dp-dir={args.dp_dir} or online-dir={args.online_dir}",
            file=sys.stderr,
        )
        return 1

    perf_records, perf_meta = load_perf_microbench(args.perf_dir)
    perf_info = apply_perf_microbench_to_runs(pass1_runs + pass2_runs, perf_records, perf_meta)
    if perf_info["enabled"]:
        print(
            f"[INFO] Applied 1P exclusive perf microbench overrides from {args.perf_dir}: "
            f"{perf_info['matched_count']} solver(s) matched"
        )

    found_profiles = {r.profile for r in pass1_runs} | {r.profile for r in pass2_runs}
    profiles = [p for p in PROFILE_ORDER if p in found_profiles] + sorted(
        p for p in found_profiles if p not in PROFILE_ORDER
    )
    if args.primary_profile in profiles:
        primary_profile = args.primary_profile
    elif PROFILE_ALIASES.get(args.primary_profile) in profiles:
        primary_profile = PROFILE_ALIASES[args.primary_profile]
    elif "pen_no_ns_150" in profiles:
        primary_profile = "pen_no_ns_150"
    else:
        primary_profile = profiles[-1]

    if args.out_dir is not None:
        out_root = args.out_dir
        tables_dir = out_root / "cosmic_tables"
        charts_dir = out_root / "cosmic_charts"
        report_path = out_root / "cosmic-mission.md"
        charts_rel_prefix = "cosmic_charts"
        tables_rel_prefix = "cosmic_tables"
    else:
        tables_dir = ROOT / "results/cosmic_tables"
        charts_dir = ROOT / "viz/cosmic_charts"
        report_path = ROOT / "docs/reports/cosmic-mission.md"
        charts_rel_prefix = "../../viz/cosmic_charts"
        tables_rel_prefix = "../../results/cosmic_tables"

    std_missions = [m for m in missions if not m.is_timed_3stage]
    timed_missions = [m for m in missions if m.is_timed_3stage]
    factor_data = compute_16tier_factor_effects(pass1_runs, std_missions, timed_missions)

    prim_p2_vars = index_pass2_by_variant(pass2_runs, primary_profile, "standard_live")
    prim_pairs = sort_paired_by_score(
        build_two_pass_rows(pass1_runs, pass2_runs, primary_profile, "standard_live"),
        std_missions,
        timed_missions,
    )

    chart_tasks: list[tuple[str, tuple[Any, ...]]] = [
        (
            "c1",
            (
                charts_dir / "fig_c1_two_pass_comparison.png",
                primary_profile,
                prim_pairs,
                std_missions,
                timed_missions,
                perf_info,
                prim_p2_vars,
            ),
        ),
        (
            "c2",
            (
                charts_dir / "fig_c2_standard7_breakdown.png",
                primary_profile,
                prim_pairs,
                std_missions,
                prim_p2_vars,
            ),
        ),
        (
            "c3",
            (
                charts_dir / "fig_c3_timed3_stages_shadow.png",
                primary_profile,
                prim_pairs,
                timed_missions,
                prim_p2_vars,
            ),
        ),
        (
            "c4",
            (
                charts_dir / "fig_c4_policy_ablation.png",
                primary_profile,
                pass1_runs,
                std_missions,
                timed_missions,
            ),
        ),
        (
            "c5",
            (
                charts_dir / "fig_c5_gear_lookup_4x4.png",
                profiles,
                pass1_runs,
                std_missions,
                timed_missions,
            ),
        ),
        (
            "c6",
            (
                charts_dir / "fig_c6_upgrade_ladder.png",
                pass1_runs,
                std_missions,
                timed_missions,
                factor_data,
            ),
        ),
    ]

    # Overlap CSV writing in the main process with parallel chart rendering in forked workers.
    generated_charts: dict[str, bool] = {}
    csv_files: list[Path] | None = None
    chart_workers = min(6, os.cpu_count() or 2)
    try:
        if mp_ctx.get_start_method() == "fork":
            _FORK_CHART_ARGS.clear()
            _FORK_CHART_ARGS.update({cid: args_tuple for cid, args_tuple in chart_tasks})
            try:
                with concurrent.futures.ProcessPoolExecutor(max_workers=chart_workers, mp_context=mp_ctx) as pex:
                    futs = [pex.submit(_render_chart_worker_fork, cid) for cid, _ in chart_tasks]
                    csv_files = generate_csv_tables(tables_dir, missions, pass1_runs, pass2_runs, profiles, perf_info=perf_info)
                    factor_csv = write_factor_effects_csv(tables_dir, factor_data)
                    if factor_csv is not None:
                        csv_files.append(factor_csv)
                    for fut in futs:
                        cid, ok = fut.result()
                        generated_charts[cid] = ok
            finally:
                _FORK_CHART_ARGS.clear()
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=chart_workers, mp_context=mp_ctx) as pex:
                futs = [pex.submit(_render_chart_worker, task) for task in chart_tasks]
                csv_files = generate_csv_tables(tables_dir, missions, pass1_runs, pass2_runs, profiles, perf_info=perf_info)
                factor_csv = write_factor_effects_csv(tables_dir, factor_data)
                if factor_csv is not None:
                    csv_files.append(factor_csv)
                for fut in futs:
                    cid, ok = fut.result()
                    generated_charts[cid] = ok
    except Exception:
        if csv_files is None:
            csv_files = generate_csv_tables(tables_dir, missions, pass1_runs, pass2_runs, profiles, perf_info=perf_info)
            factor_csv = write_factor_effects_csv(tables_dir, factor_data)
            if factor_csv is not None:
                csv_files.append(factor_csv)
        for task in chart_tasks:
            cid, ok = _render_chart_worker(task)
            generated_charts[cid] = ok

    generate_markdown_report(
        report_path=report_path,
        missions=missions,
        pass1_runs=pass1_runs,
        pass2_runs=pass2_runs,
        profiles=profiles,
        primary_profile=primary_profile,
        charts_rel_prefix=charts_rel_prefix,
        tables_rel_prefix=tables_rel_prefix,
        generated_charts=generated_charts,
        factor_data=factor_data,
        prepare_timeout_stats=prepare_timeout_stats,
        perf_info=perf_info,
    )

    chart_cnt = sum(1 for ok in generated_charts.values() if ok)
    print(
        f"[OK] Cosmic two-pass report generated (font={chosen_font}, profiles={profiles}, "
        f"primary={primary_profile}, pass1_runs={len(pass1_runs)}, pass2_runs={len(pass2_runs)}, "
        f"csv={len(csv_files)}, charts={chart_cnt}) -> {report_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
