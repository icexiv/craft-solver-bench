#!/usr/bin/env python3
"""
FF14 7.x 宇宙探索任务（两回评测体系）报告、CSV 与无头图表生成脚本。

同时消费两套独立结果：
  - 第 1 回（离线 DP）：runner `--mode cosmic-dp` 产出的 `CosmicDpReport` JSON
    （全 13 家求解器的 `dp_optimal` + `even_cap` / `passthrough` / `zero_duty` 对照）
  - 第 2 回（在线实测）：runner `--mode mission --mission-policy native` 产出的
    `MissionBenchmarkReport` JSON（原生支持 Protocol v2 `mission_context` 的求解器）

输出（默认独立于常规 45 题单炉报告，支持 --out-dir 隔离输出）：
  - CSV 汇总表：results/cosmic_tables/*.csv
  - 高清无头图表：viz/cosmic_charts/fig_c1..c5.png（matplotlib Agg 后端，零 GUI）
  - 独立报告：COSMIC_MISSION_REPORT.md
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Strictly headless Agg backend before importing pyplot (zero GUI windows).
os.environ.setdefault("MPLBACKEND", "Agg")
try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.font_manager as fm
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

# Consistent solver styling aligned with single-craft benchmark report.
SOLVER_STYLE: dict[str, dict[str, Any]] = {
    "icexiv-sh-det-50ms": {"label": "icexiv SH-Det 50ms", "color": "#2563EB", "order": 10},
    "icexiv-sh-det-20ms": {"label": "icexiv SH-Det 20ms", "color": "#60A5FA", "order": 11},
    "icexiv-puct-20ms": {"label": "icexiv PUCT 20ms", "color": "#0891B2", "order": 12},
    "icexiv-pure-rl": {"label": "icexiv Pure RL", "color": "#059669", "order": 13},
    "icexiv-heuristic-20ms": {"label": "icexiv Heuristic 20ms", "color": "#14B8A6", "order": 14},
    "craftzero-192": {"label": "CraftZero 192", "color": "#DC2626", "order": 20},
    "artisan-expert": {"label": "Artisan Expert", "color": "#EA580C", "order": 21},
    "artisan-standard": {"label": "Artisan Standard", "color": "#D97706", "order": 22},
    "craftimizer-step-50ms": {"label": "Craftimizer Step 50ms", "color": "#9333EA", "order": 23},
    "ruri-cs-search": {"label": "RURI C# Search", "color": "#DB2777", "order": 24},
    "ruri-g1-onnx": {"label": "RURI G1 ONNX", "color": "#F472B6", "order": 25},
    "raphael-optimal": {"label": "Raphael-RS Optimal", "color": "#4F46E5", "order": 30},
    "raphael-backload": {"label": "Raphael-RS Backload", "color": "#818CF8", "order": 31},
    "craftimizer-macro": {"label": "Craftimizer Macro", "color": "#8B5CF6", "order": 32},
}
FALLBACK_COLORS = ["#0F766E", "#1D4ED8", "#B45309", "#7C3AED", "#BE123C", "#475569"]

CJK_FONT_CANDIDATES = (
    "HarmonyOS Sans SC",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "LXGW WenKai",
    "WenQuanYi Micro Hei",
    "PingFang SC",
    "Microsoft YaHei",
    "SimHei",
)


def configure_matplotlib_style() -> str:
    """Configure headless matplotlib style with the first available CJK font."""
    available = {f.name for f in fm.fontManager.ttflist}
    chosen_cjk = next((name for name in CJK_FONT_CANDIDATES if name in available), "DejaVu Sans")
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": [chosen_cjk, "DejaVu Sans"],
            "axes.unicode_minus": False,
            "figure.facecolor": "#FFFFFF",
            "axes.facecolor": "#F8FAFC",
            "axes.edgecolor": "#CBD5E1",
            "axes.linewidth": 0.9,
            "axes.grid": True,
            "grid.color": "#E2E8F0",
            "grid.linewidth": 0.7,
            "grid.linestyle": "-",
            "xtick.color": "#334155",
            "ytick.color": "#0F172A",
            "text.color": "#0F172A",
            "savefig.dpi": 300,
            "savefig.bbox": "tight",
            "savefig.facecolor": "#FFFFFF",
        }
    )
    return chosen_cjk


def canonical_base_solver_id(solver_id: str) -> str:
    """Strip native suffix (e.g. `icexiv-puct-20ms-native-v2` -> `icexiv-puct-20ms`) for pairing."""
    return re.sub(r"-(native(?:-[a-z0-9_]+)?)$", "", solver_id, flags=re.IGNORECASE)


def solver_display_label(solver_id: str, fallback: str | None = None) -> str:
    if solver_id in SOLVER_STYLE:
        return SOLVER_STYLE[solver_id]["label"]
    base = canonical_base_solver_id(solver_id)
    if base != solver_id and base in SOLVER_STYLE:
        return f"{SOLVER_STYLE[base]['label']} (Native)"
    return fallback or solver_id


def solver_color(solver_id: str) -> str:
    if solver_id in SOLVER_STYLE:
        return SOLVER_STYLE[solver_id]["color"]
    base = canonical_base_solver_id(solver_id)
    if base in SOLVER_STYLE:
        return SOLVER_STYLE[base]["color"]
    idx = sum(ord(c) for c in solver_id) % len(FALLBACK_COLORS)
    return FALLBACK_COLORS[idx]


def solver_sort_order(solver_id: str) -> tuple[int, str]:
    if solver_id in SOLVER_STYLE:
        return (SOLVER_STYLE[solver_id]["order"], solver_id)
    base = canonical_base_solver_id(solver_id)
    if base in SOLVER_STYLE:
        return (SOLVER_STYLE[base]["order"], solver_id)
    return (90, solver_id)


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


def load_pass1_dp_reports(dp_dir: Path) -> list[SolverPolicyRun]:
    """Load all `CosmicDpReport` JSON files recursively under `dp_dir`."""
    runs: list[SolverPolicyRun] = []
    if not dp_dir.exists():
        return runs

    for path in sorted(dp_dir.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "timings" not in data or "meta" not in data:
            continue
        meta = data["meta"]
        schema_ver = str(meta.get("schema_version", ""))
        if schema_ver and not schema_ver.startswith("cosmic_dp"):
            continue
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


def load_pass2_online_reports(online_dir: Path) -> list[SolverPolicyRun]:
    """Load all `MissionBenchmarkReport` JSON files recursively under `online_dir`."""
    runs: list[SolverPolicyRun] = []
    if not online_dir.exists():
        return runs

    for path in sorted(online_dir.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "per_mission" not in data or "meta" not in data:
            continue
        meta = data["meta"]
        if "mission_policy_effective" not in meta:
            continue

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


def build_two_pass_rows(
    pass1_runs: list[SolverPolicyRun],
    pass2_runs: list[SolverPolicyRun],
    profile: str,
    timing: str,
) -> list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]]:
    """
    Pair Pass 1 (`dp_optimal`) runs with Pass 2 (`native`) runs on the same `(profile, timing)`.
    Returns list of `(base_solver_id, pass1_dp_optimal, pass2_native)` sorted by performance.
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

    p2_map: dict[str, SolverPolicyRun] = {}
    for r in pass2_runs:
        if r.profile == profile and r.timing == timing and r.policy == "native":
            if r.base_solver_id in p2_map:
                print(
                    f"[WARN] duplicate Pass 2 native run for ({profile}, {timing}, {r.base_solver_id}): "
                    f"overwriting {p2_map[r.base_solver_id].source_path} with {r.source_path}",
                    file=sys.stderr,
                )
            p2_map[r.base_solver_id] = r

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
) -> list[Path]:
    std_missions = [m for m in missions if not m.is_timed_3stage]
    timed_missions = [m for m in missions if m.is_timed_3stage]
    created: list[Path] = []

    # 1. cosmic_two_pass_overview.csv
    rows_overview: list[list[Any]] = []
    for prof in profiles:
        pairs = sort_paired_by_score(
            build_two_pass_rows(pass1_runs, pass2_runs, prof, "standard_live"),
            std_missions,
            timed_missions,
        )
        for sid, r1, r2 in pairs:
            s7_1 = aggregate_standard_7(r1, std_missions) if r1 else None
            t3_1 = aggregate_timed_3(r1, timed_missions) if r1 else None
            s7_2 = aggregate_standard_7(r2, std_missions) if r2 else None
            t3_2 = aggregate_timed_3(r2, timed_missions) if r2 else None
            rows_overview.append(
                [
                    prof,
                    sid,
                    solver_display_label(sid, (r1 or r2).solver_label if (r1 or r2) else sid),
                    r1.solver_mode if r1 else (r2.solver_mode if r2 else ""),
                    f"{s7_1.supported}/{s7_1.total}" if s7_1 else "",
                    csv_val(s7_1.gold_rate, 100.0, 2) if s7_1 else "",
                    csv_val(s7_1.silver_or_better_rate, 100.0, 2) if s7_1 else "",
                    csv_val(s7_1.expected_score, 1.0, 1) if s7_1 else "",
                    f"{t3_1.supported}/{t3_1.total}" if t3_1 else "",
                    csv_val(t3_1.expected_score, 1.0, 1) if t3_1 else "",
                    csv_val(t3_1.shadow_score, 1.0, 1) if t3_1 else "",
                    csv_val(t3_1.stage2_rate, 100.0, 2) if t3_1 else "",
                    csv_val(t3_1.avg_completed_crafts, 1.0, 2) if t3_1 else "",
                    r2.solver_id if r2 else "",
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
            )
    p1 = tables_dir / "cosmic_two_pass_overview.csv"
    write_csv(
        p1,
        [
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
        ],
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
) -> bool:
    if not pairs:
        return False

    ordered = list(reversed(pairs))
    n = len(ordered)
    fig_h = max(5.8, 0.55 * n + 2.2)
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(15.5, fig_h), sharey=True)
    y = list(range(n))
    bar_h = 0.36
    has_p2 = any(r2 is not None for _, _, r2 in ordered)

    y_labels: list[str] = []
    for idx, (sid, r1, r2) in enumerate(ordered):
        ref = r1 or r2
        s7_1 = aggregate_standard_7(r1, std_missions) if r1 else None
        t3_1 = aggregate_timed_3(r1, timed_missions) if r1 else None
        s7_2 = aggregate_standard_7(r2, std_missions) if r2 else None
        t3_2 = aggregate_timed_3(r2, timed_missions) if r2 else None

        cov_note = ""
        if s7_1 and s7_1.supported < s7_1.total:
            cov_note = f" [{s7_1.supported}/{s7_1.total}]"
        y_labels.append(f"{solver_display_label(sid, ref.solver_label if ref else sid)}{cov_note}")
        col = solver_color(sid)

        # Left panel: 7 Standard Missions Gold Rate (%)
        if s7_1 and s7_1.gold_rate is not None:
            v1 = s7_1.gold_rate * 100.0
            yy = idx + (bar_h / 2 if has_p2 else 0.0)
            ax_l.barh(yy, v1, height=bar_h, color=col, alpha=0.88, edgecolor="#0F172A", linewidth=0.5)
            ax_l.text(v1 + 1.0, yy, f"{v1:.1f}%", va="center", ha="left", fontsize=8.5, color="#0F172A")
        if s7_2 and s7_2.gold_rate is not None:
            v2 = s7_2.gold_rate * 100.0
            yy = idx - bar_h / 2
            ax_l.barh(
                yy,
                v2,
                height=bar_h,
                color="#0F172A",
                alpha=0.85,
                hatch="///",
                edgecolor="#F59E0B",
                linewidth=0.9,
            )
            ax_l.text(v2 + 1.0, yy, f"{v2:.1f}% (在线)", va="center", ha="left", fontsize=8.2, color="#B45309", fontweight="bold")

        # Right panel: 3 Timed 3-Stage Missions Score & Shadow Score
        if t3_1 and t3_1.expected_score is not None:
            v1 = t3_1.expected_score
            yy = idx + (bar_h / 2 if has_p2 else 0.0)
            ax_r.barh(yy, v1, height=bar_h, color=col, alpha=0.88, edgecolor="#0F172A", linewidth=0.5)
            if t3_1.shadow_score is not None and (v1 - t3_1.shadow_score) > 25.0:
                ax_r.plot(
                    t3_1.shadow_score,
                    yy,
                    marker="v",
                    markersize=6.5,
                    color="#DC2626",
                    zorder=5,
                )
                ax_r.text(
                    v1 + 180,
                    yy,
                    f"{v1:.0f} (影子 {t3_1.shadow_score:.0f})",
                    va="center",
                    ha="left",
                    fontsize=8.2,
                    color="#991B1B",
                )
            else:
                ax_r.text(v1 + 180, yy, f"{v1:.0f}", va="center", ha="left", fontsize=8.5, color="#0F172A")
        if t3_2 and t3_2.expected_score is not None:
            v2 = t3_2.expected_score
            yy = idx - bar_h / 2
            ax_r.barh(
                yy,
                v2,
                height=bar_h,
                color="#0F172A",
                alpha=0.85,
                hatch="///",
                edgecolor="#F59E0B",
                linewidth=0.9,
            )
            ax_r.text(v2 + 180, yy, f"{v2:.0f} (在线)", va="center", ha="left", fontsize=8.2, color="#B45309", fontweight="bold")

    ax_l.set_yticks(y)
    ax_l.set_yticklabels(y_labels, fontsize=9.5)
    ax_l.set_xlim(0, 118)
    ax_l.set_xlabel("平均金星率 (%)", fontsize=10)
    ax_l.set_title("7 个标准任务：金星率对比", fontsize=11.5, fontweight="bold", pad=10)
    ax_l.grid(axis="y", visible=False)

    max_score = max(
        [
            x
            for _, r1, r2 in ordered
            for r in (r1, r2)
            if r is not None
            for x in [aggregate_timed_3(r, timed_missions).expected_score]
            if x is not None
        ]
        or [10000.0]
    )
    ax_r.set_xlim(0, max_score * 1.24)
    ax_r.set_xlabel("平均总分（含 1.0x / 1.5x / 2.0x 倍率）", fontsize=10)
    ax_r.set_title("3 个三阶段超难：均总分与影子时钟对比", fontsize=11.5, fontweight="bold", pad=10)
    ax_r.grid(axis="y", visible=False)

    legend_handles = [
        Patch(facecolor="#2563EB", alpha=0.88, edgecolor="#0F172A", label="第 1 回 · 理论最优分配 (dp_optimal)"),
    ]
    if has_p2:
        legend_handles.append(
            Patch(facecolor="#0F172A", alpha=0.85, hatch="///", edgecolor="#F59E0B", label="第 2 回 · 任务级在线实测 (native)")
        )
    fig.legend(handles=legend_handles, loc="upper center", ncol=2, frameon=False, bbox_to_anchor=(0.5, 0.995), fontsize=9.5)
    fig.suptitle(
        f"图 C1  宇宙探索两回核心对比（装备档位：{PROFILE_LABELS.get(profile, profile)}）",
        fontsize=13,
        fontweight="bold",
        y=1.035,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.95])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


def plot_fig_c2_standard7_breakdown(
    out_path: Path,
    profile: str,
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    std_missions: list[MissionMeta],
) -> bool:
    if not pairs or not std_missions:
        return False

    # Build display rows: Pass 1 dp_optimal for all solvers + Pass 2 native rows right below their base.
    display_runs: list[tuple[str, SolverPolicyRun]] = []
    for sid, r1, r2 in pairs:
        if r1 is not None:
            display_runs.append((f"{solver_display_label(sid, r1.solver_label)} [回1·DP]", r1))
        if r2 is not None:
            display_runs.append((f"{solver_display_label(sid, r2.solver_label)} [回2·原生]", r2))

    n_rows = len(display_runs)
    n_cols = len(std_missions)
    mat = [[float("nan")] * n_cols for _ in range(n_rows)]
    for i, (_, run) in enumerate(display_runs):
        for j, m in enumerate(std_missions):
            pm = run.per_mission.get(m.id)
            if pm and pm.supported and pm.gold_rate is not None:
                mat[i][j] = pm.gold_rate * 100.0

    fig_h = max(5.2, 0.45 * n_rows + 2.2)
    fig, ax = plt.subplots(figsize=(12.8, fig_h))
    cmap = plt.cm.YlGnBu.copy()
    cmap.set_bad(color="#F1F5F9")
    im = ax.imshow(mat, aspect="auto", cmap=cmap, vmin=0.0, vmax=100.0)

    ax.set_xticks(range(n_cols))
    ax.set_xticklabels(
        [f"{m.unit_tag}\n({m.duty_action_zh}×{m.total_duty_charges})" for m in std_missions],
        fontsize=9,
    )
    ax.set_yticks(range(n_rows))
    ax.set_yticklabels([lbl for lbl, _ in display_runs], fontsize=9)
    ax.grid(False)

    for i in range(n_rows):
        for j in range(n_cols):
            val = mat[i][j]
            if math.isnan(val):
                ax.text(j, i, "不支持", ha="center", va="center", fontsize=8, color="#94A3B8")
            else:
                txt_col = "#FFFFFF" if val >= 62.0 else "#0F172A"
                ax.text(j, i, f"{val:.1f}%", ha="center", va="center", fontsize=8.5, color=txt_col, fontweight="bold")

    cbar = fig.colorbar(im, ax=ax, fraction=0.025, pad=0.02)
    cbar.set_label("金星率 (%)", fontsize=9.5)
    ax.set_title(
        f"图 C2  7 个标准任务逐题金星率热力图（{PROFILE_LABELS.get(profile, profile)}）",
        fontsize=12.5,
        fontweight="bold",
        pad=12,
    )
    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True



def plot_fig_c3_timed3_stages_shadow(
    out_path: Path,
    profile: str,
    pairs: list[tuple[str, SolverPolicyRun | None, SolverPolicyRun | None]],
    timed_missions: list[MissionMeta],
) -> bool:
    if not pairs or not timed_missions:
        return False

    # Keep solvers that support at least 1 timed mission.
    display_runs: list[tuple[str, str, SolverPolicyRun]] = []
    for sid, r1, r2 in pairs:
        if r1 is not None and aggregate_timed_3(r1, timed_missions).supported > 0:
            display_runs.append((sid, f"{solver_display_label(sid, r1.solver_label)} (回1·DP)", r1))
        if r2 is not None and aggregate_timed_3(r2, timed_missions).supported > 0:
            display_runs.append((sid, f"{solver_display_label(sid, r2.solver_label)} (回2·原生)", r2))

    if not display_runs:
        return False

    display_runs = list(reversed(display_runs))
    n = len(display_runs)
    fig_h = max(5.4, 0.50 * n + 2.2)
    fig, axes = plt.subplots(1, len(timed_missions), figsize=(16.0, fig_h), sharey=True)
    if len(timed_missions) == 1:
        axes = [axes]

    y = list(range(n))
    for col_idx, m in enumerate(timed_missions):
        ax = axes[col_idx]
        max_v = 1000.0
        for row_idx, (sid, _lbl, run) in enumerate(display_runs):
            pm = run.per_mission.get(m.id)
            if pm is None or not pm.supported or pm.expected_score is None:
                continue
            sc = pm.expected_score
            sh = pm.shadow_score if pm.shadow_score is not None else sc
            max_v = max(max_v, sc)
            is_p2 = run.pass_name == "pass2_online"
            bar_col = "#0F172A" if is_p2 else solver_color(sid)
            hatch = "///" if is_p2 else None
            edge = "#F59E0B" if is_p2 else "#0F172A"
            ax.barh(row_idx, sc, height=0.62, color=bar_col, alpha=0.86, hatch=hatch, edgecolor=edge, linewidth=0.7)
            if (sc - sh) > 25.0:
                ax.plot(sh, row_idx, marker="v", markersize=6.0, color="#DC2626", zorder=5)
            s2 = f"S2:{pm.stage2_rate*100:.0f}%" if pm.stage2_rate is not None else ""
            cr = f"{pm.avg_completed_crafts:.1f}炉" if pm.avg_completed_crafts is not None else ""
            note = f"{sc:.0f} ({s2} {cr})".strip()
            ax.text(sc + max_v * 0.015, row_idx, note, va="center", ha="left", fontsize=7.8, color="#0F172A")

        ax.set_xlim(0, max_v * 1.50)
        ax.set_xlabel("平均总分", fontsize=9.5)
        ax.set_title(
            f"{m.unit_tag} {m.name_zh}\n({m.time_limit_sec}s / {m.duty_action_zh}×{m.total_duty_charges})",
            fontsize=10.5,
            fontweight="bold",
        )
        ax.grid(axis="y", visible=False)
        if col_idx == 0:
            ax.set_yticks(y)
            ax.set_yticklabels([lbl for _, lbl, _ in display_runs], fontsize=8.8)

    fig.suptitle(
        f"图 C3  3 个三阶段超难逐题均总分、影子时钟折损（红三角）与 Stage 2 通关率（{PROFILE_LABELS.get(profile, profile)}）",
        fontsize=12.5,
        fontweight="bold",
        y=1.01,
    )
    plt.tight_layout()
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
    fig_h = max(5.2, 0.48 * n + 2.0)
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(15.0, fig_h), sharey=True)

    pol_styles = {
        "zero_duty": ("#94A3B8", "o", 6.5, "禁用限定技能 (zero_duty)"),
        "passthrough": ("#F59E0B", "s", 6.5, "无限制直通 (passthrough)"),
        "even_cap": ("#3B82F6", "D", 6.8, "均分充能上限 (even_cap)"),
        "dp_optimal": ("#059669", "*", 10.5, "理论最优分配 (dp_optimal)"),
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
    ax_l.set_yticklabels(y_labels, fontsize=9)
    ax_l.set_xlim(-2, 106)
    ax_l.set_xlabel("7 标准任务平均金星率 (%)", fontsize=10)
    ax_l.set_title("标准 7 题：跨策略金星率提升", fontsize=11, fontweight="bold")
    ax_l.grid(axis="y", visible=False)

    ax_r.set_xlabel("3 阶段超难平均总分", fontsize=10)
    ax_r.set_title("三阶段超难：跨策略均总分提升", fontsize=11, fontweight="bold")
    ax_r.grid(axis="y", visible=False)

    handles = [
        plt.Line2D([0], [0], marker=mk, color="w", markerfacecolor=col, markersize=ms * 0.85, label=lbl)
        for col, mk, ms, lbl in pol_styles.values()
    ]
    fig.legend(handles=handles, loc="upper center", ncol=4, frameon=False, bbox_to_anchor=(0.5, 0.995), fontsize=9)
    fig.suptitle(
        f"图 C4  第 1 回充能分配策略消融（{PROFILE_LABELS.get(profile, profile)}）",
        fontsize=12.5,
        fontweight="bold",
        y=1.035,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


def plot_fig_c5_gear_profile_scaling(
    out_path: Path,
    profiles: list[str],
    pass1_runs: list[SolverPolicyRun],
    pass2_runs: list[SolverPolicyRun],
    std_missions: list[MissionMeta],
    timed_missions: list[MissionMeta],
) -> bool:
    if len(profiles) < 1:
        return False

    idx_p1 = {
        (r.profile, r.base_solver_id): r
        for r in pass1_runs
        if r.timing == "standard_live" and r.policy == "dp_optimal"
    }
    idx_p2 = {
        (r.profile, r.base_solver_id): r
        for r in pass2_runs
        if r.timing == "standard_live" and r.policy == "native"
    }

    # Select top 8 full-coverage solvers on the last (hardest) profile; fall back to partial coverage
    # (labeled with [k/n]) only if fewer than 1 full-coverage solver exists.
    ref_prof = profiles[-1]
    all_candidates = [sid for (p, sid) in idx_p1 if p == ref_prof]
    full_cov_candidates = [
        sid
        for sid in all_candidates
        if (
            aggregate_standard_7(idx_p1[(ref_prof, sid)], std_missions).supported == len(std_missions)
            and aggregate_timed_3(idx_p1[(ref_prof, sid)], timed_missions).supported == len(timed_missions)
        )
    ]
    candidates = full_cov_candidates if full_cov_candidates else all_candidates
    candidates.sort(
        key=lambda sid: (
            -(
                1
                if (
                    aggregate_standard_7(idx_p1[(ref_prof, sid)], std_missions).supported == len(std_missions)
                    and aggregate_timed_3(idx_p1[(ref_prof, sid)], timed_missions).supported == len(timed_missions)
                )
                else 0
            ),
            -(aggregate_standard_7(idx_p1[(ref_prof, sid)], std_missions).gold_rate or -1.0),
            -(aggregate_timed_3(idx_p1[(ref_prof, sid)], timed_missions).expected_score or -1.0),
        )
    )
    top_solvers = candidates[:8]
    if not top_solvers:
        return False

    fig_w = max(14.5, 1.0 * len(profiles) + 10.0)
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(fig_w, 7.1))
    xs = list(range(len(profiles)))
    x_labels = [PROFILE_SHORT_LABELS.get(p, p) for p in profiles]

    for sid in top_solvers:
        col = solver_color(sid)
        ref_r = idx_p1[(ref_prof, sid)]
        ref_s7 = aggregate_standard_7(ref_r, std_missions)
        cov_note = f" [{ref_s7.supported}/{ref_s7.total}]" if ref_s7.supported < ref_s7.total else ""
        lbl = f"{solver_display_label(sid)}{cov_note}"
        ys_l: list[float] = []
        ys_r: list[float] = []
        xs_l_valid: list[int] = []
        xs_r_valid: list[int] = []
        for i, p in enumerate(profiles):
            r = idx_p1.get((p, sid))
            if r is None:
                continue
            s7 = aggregate_standard_7(r, std_missions)
            t3 = aggregate_timed_3(r, timed_missions)
            if s7.gold_rate is not None:
                xs_l_valid.append(i)
                ys_l.append(s7.gold_rate * 100.0)
            if t3.expected_score is not None:
                xs_r_valid.append(i)
                ys_r.append(t3.expected_score)
        if xs_l_valid:
            ax_l.plot(xs_l_valid, ys_l, marker="o", linewidth=2.2, color=col, label=f"{lbl} (回1·DP)")
        if xs_r_valid:
            ax_r.plot(xs_r_valid, ys_r, marker="o", linewidth=2.2, color=col)

        # Overlay Pass 2 native points if available.
        p2_xl, p2_yl, p2_xr, p2_yr = [], [], [], []
        for i, p in enumerate(profiles):
            r2 = idx_p2.get((p, sid))
            if r2 is None:
                continue
            s7 = aggregate_standard_7(r2, std_missions)
            t3 = aggregate_timed_3(r2, timed_missions)
            if s7.gold_rate is not None:
                p2_xl.append(i)
                p2_yl.append(s7.gold_rate * 100.0)
            if t3.expected_score is not None:
                p2_xr.append(i)
                p2_yr.append(t3.expected_score)
        if p2_xl:
            ax_l.plot(p2_xl, p2_yl, marker="*", markersize=10, linestyle="--", linewidth=1.8, color=col, label=f"{lbl} (回2·原生)")
        if p2_xr:
            ax_r.plot(p2_xr, p2_yr, marker="*", markersize=10, linestyle="--", linewidth=1.8, color=col)

    for ax in (ax_l, ax_r):
        ax.set_xticks(xs)
        if len(profiles) > 4:
            ax.set_xticklabels(x_labels, fontsize=8.5, rotation=30, ha="right")
        else:
            ax.set_xticklabels(x_labels, fontsize=9.5)
    ax_l.set_ylim(-2, 105)
    ax_l.set_ylabel("平均金星率 (%)", fontsize=10)
    ax_l.set_title("7 标准任务：跨装备档位表现", fontsize=11.5, fontweight="bold")
    ax_r.set_ylabel("平均总分", fontsize=10)
    ax_r.set_title("3 阶段超难：跨装备档位表现", fontsize=11.5, fontweight="bold")

    handles, labels = ax_l.get_legend_handles_labels()
    prof_phrase = f"{len(profiles)} 档装备" if len(profiles) != 1 else "单档装备"
    fig.suptitle(
        f"图 C5  {prof_phrase}下头部求解器表现演变（实线：第 1 回 DP，虚线星标：第 2 回原生）",
        fontsize=12.5,
        fontweight="bold",
        y=0.985,
    )
    fig.legend(
        handles,
        labels,
        loc="lower center",
        ncol=min(4, max(1, len(labels))),
        fontsize=8.5,
        frameon=True,
        facecolor="#FFFFFF",
        framealpha=0.95,
        edgecolor="#CBD5E1",
        bbox_to_anchor=(0.5, 0.01),
    )
    plt.tight_layout(rect=[0.0, 0.14, 1.0, 0.94])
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


def plot_fig_c6_factor_effects(out_path: Path, factor_data: dict[str, Any]) -> bool:
    per_solver = factor_data.get("per_solver") or {}
    if not per_solver:
        return False

    sids = list(per_solver.keys())
    # Aggregate across solvers (or show top solvers cleanly if multiple)
    factor_keys = [k for k, _, _ in FACTOR_SPECS]
    factor_short = ["禁断\n(pen−unm)", "食药\n(fp−no)", "专家证\n(sp−ns)", "1.75×主手\n(175−150)"]
    factor_colors = ["#2563EB", "#059669", "#D97706", "#7C3AED"]

    avg_gold = [
        _mean_opt([per_solver[s]["main_effects"][k]["gold_delta_pp"] for s in sids]) or 0.0
        for k in factor_keys
    ]
    avg_score = [
        _mean_opt([per_solver[s]["main_effects"][k]["timed3_score_delta"] for s in sids]) or 0.0
        for k in factor_keys
    ]

    fig, (ax_l, ax_m, ax_r) = plt.subplots(1, 3, figsize=(16.5, 5.4))
    xs = list(range(len(factor_keys)))

    # Panel 1: Standard-7 Gold Rate Marginal Gain (pp)
    bars_l = ax_l.bar(xs, avg_gold, width=0.56, color=factor_colors, alpha=0.88, edgecolor="#0F172A", linewidth=0.7)
    ax_l.axhline(0.0, color="#64748B", linewidth=0.9)
    for b, v in zip(bars_l, avg_gold):
        va = "bottom" if v >= 0 else "top"
        off = 0.4 if v >= 0 else -0.4
        ax_l.text(b.get_x() + b.get_width() / 2.0, v + off, f"{v:+.1f} pp", ha="center", va=va, fontsize=9, fontweight="bold")
    ax_l.set_xticks(xs)
    ax_l.set_xticklabels(factor_short, fontsize=9)
    ax_l.set_ylabel("标准 7 题金星率边际净增益 (pp)", fontsize=9.5)
    ax_l.set_title("4 因子主效应：标准 7 题金星率", fontsize=11, fontweight="bold")
    lo_l, hi_l = min(0.0, min(avg_gold)), max(5.0, max(avg_gold))
    ax_l.set_ylim(lo_l - 3.5, hi_l + 6.0)
    ax_l.grid(axis="x", visible=False)

    # Panel 2: Timed-3 Expected Score Marginal Gain
    bars_m = ax_m.bar(xs, avg_score, width=0.56, color=factor_colors, alpha=0.88, edgecolor="#0F172A", linewidth=0.7)
    ax_m.axhline(0.0, color="#64748B", linewidth=0.9)
    span_m = max(abs(min(avg_score)), abs(max(avg_score)), 200.0)
    for b, v in zip(bars_m, avg_score):
        va = "bottom" if v >= 0 else "top"
        off = span_m * 0.03 if v >= 0 else -span_m * 0.03
        ax_m.text(b.get_x() + b.get_width() / 2.0, v + off, f"{v:+.0f}", ha="center", va=va, fontsize=9, fontweight="bold")
    ax_m.set_xticks(xs)
    ax_m.set_xticklabels(factor_short, fontsize=9)
    ax_m.set_ylabel("3 阶段超难均总分边际净增益", fontsize=9.5)
    ax_m.set_title("4 因子主效应：3 阶段超难均总分", fontsize=11, fontweight="bold")
    ax_m.set_ylim(min(0.0, min(avg_score)) - span_m * 0.16, max(100.0, max(avg_score)) + span_m * 0.22)
    ax_m.grid(axis="x", visible=False)

    # Panel 3: Food+Potion x Specialist 2x2 interaction (averaged across solvers & melded x tool_175)
    c00_g = _mean_opt([per_solver[s]["fp_x_sp_cells"][(False, False)]["gold_pct"] for s in sids])
    c01_g = _mean_opt([per_solver[s]["fp_x_sp_cells"][(False, True)]["gold_pct"] for s in sids])
    c10_g = _mean_opt([per_solver[s]["fp_x_sp_cells"][(True, False)]["gold_pct"] for s in sids])
    c11_g = _mean_opt([per_solver[s]["fp_x_sp_cells"][(True, True)]["gold_pct"] for s in sids])
    inter_g = _mean_opt([per_solver[s]["fp_x_sp_interaction_gold_pp"] for s in sids])

    if None not in (c00_g, c01_g, c10_g, c11_g):
        ax_r.plot([0, 1], [c00_g, c10_g], marker="o", markersize=8, linewidth=2.4, color="#475569", label="非专家 (ns)")
        ax_r.plot([0, 1], [c01_g, c11_g], marker="s", markersize=8, linewidth=2.4, color="#D97706", label="专家证 (sp)")
        for x_i, y_ns, y_sp in ((0, c00_g, c01_g), (1, c10_g, c11_g)):
            ax_r.text(x_i, y_ns - 3.0, f"{y_ns:.1f}%", ha="center", va="top", fontsize=8.8, color="#334155")
            ax_r.text(x_i, y_sp + 2.2, f"{y_sp:.1f}%", ha="center", va="bottom", fontsize=8.8, color="#B45309", fontweight="bold")
        ax_r.set_xticks([0, 1])
        ax_r.set_xticklabels(["无食药 (no)", "有食药 (fp)"], fontsize=9.5)
        ax_r.set_xlim(-0.35, 1.35)
        ax_r.set_ylim(max(-2.0, min(c00_g, c01_g, c10_g, c11_g) - 12.0), min(108.0, max(c00_g, c01_g, c10_g, c11_g) + 12.0))
        ax_r.set_ylabel("标准 7 题平均金星率 (%)", fontsize=9.5)
        inter_str = f"交互项 {inter_g:+.1f} pp" if inter_g is not None else ""
        ax_r.set_title(f"食药 × 专家 2×2 交互效应\n({inter_str})", fontsize=10.5, fontweight="bold")
        ax_r.legend(loc="lower right", fontsize=8.8, frameon=True, facecolor="#FFFFFF")
    else:
        ax_r.text(0.5, 0.5, "缺少完整 2×2 单元", ha="center", va="center", fontsize=10, color="#64748B")
        ax_r.set_axis_off()

    solver_note = f"{len(sids)} 家求解器均值" if len(sids) > 1 else per_solver[sids[0]]["solver_label"]
    fig.suptitle(
        f"图 C6  16 档 EXD 正交因子边际净增益与 食药×专家 交互效应（{solver_note} · 第 1 回 dp_optimal）",
        fontsize=12.5,
        fontweight="bold",
        y=1.02,
    )
    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return True


# -----------------------------------------------------------------------------
# Markdown report generator (plain, natural Chinese technical prose)
# -----------------------------------------------------------------------------


def collect_sweep_prepare_timeout_stats(dp_dir: Path) -> dict[str, Any]:
    """Scan sibling *.sweep.json files for purely objective prepare_timeout counts."""
    total_cases = 0
    total_episodes = 0
    solvers_seen: set[str] = set()
    by_solver: dict[str, dict[str, Any]] = {}
    if not dp_dir.exists():
        return {"total_cases": 0, "total_episodes": 0, "solver_count": 0, "by_solver": {}}
    for sp in sorted(dp_dir.rglob("*.sweep.json")):
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        meta = data.get("meta") or {}
        sid = str(meta.get("solver_id") or sp.stem.replace(".sweep", ""))
        slabel = str(meta.get("solver_label") or sid)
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
        for c in data.get("cases") or []:
            total_cases += 1
            st["cases"] += 1
            eps = c.get("episodes") or []
            total_episodes += len(eps)
            st["episodes"] += len(eps)
            pt = sum(1 for ep in eps if ep.get("outcome") == "prepare_timeout")
            if pt > 0:
                st["prep_to_cases"] += 1
                st["prep_to_episodes"] += pt
    return {
        "total_cases": total_cases,
        "total_episodes": total_episodes,
        "solver_count": len(solvers_seen),
        "by_solver": by_solver,
    }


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
        f"任务集：`dataset/cosmic_missions_7x.json`（7 标准任务 + 3 三阶段超难，共 14 道配方）"
    )
    lines.append("")

    # Section 1: Overview & methodology
    lines.append("## 1. 评测结构与计分说明")
    lines.append("")
    lines.append("本报告与常规 45 题单炉评测相互独立，专门评测 FF14 7.x 宇宙探索完整任务（`WKSMissionUnit`），采用两回结构：")
    lines.append("")
    lines.append(
        "- **第 1 回 · 理论最优分配（全员同尺）**：对全部参评求解器按 `(配方, 初始品质, 充能档位 c)` 扫测单炉分布，再由 Rust 离线动态规划引擎直接调用同一套 7.55 计分模块算出每个任务的理论最优跨炉分配成绩（`dp_optimal`），同时输出 `even_cap`、`passthrough`、`zero_duty` 对照。"
    )
    lines.append(
        "- **第 2 回 · 任务级在线实测（原生适配）**：对支持 Protocol v2 `mission_context` 的求解器（如 `icexiv-*-native-v2`），在真实在线任务引擎上端到端实测，检验动态补分门槛、跨炉充能决策与限时步数护栏的实际效果。"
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
            "> 说明：当前尚未检测到第 2 回原生在线实测 JSON，右列暂标为「—」；完成第 2 回实测后重跑本脚本即可自动填充两列同台对比。"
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
            "| 求解器 | 列 1：第 1 回·理论最优分配 — 7 标准金星 / 银星 / 均分 | 列 1：第 1 回·理论最优分配 — 3 超难均分（影子） / S2 率 | 列 2：第 2 回·原生在线实测 — 7 标准金星 / 银星 / 均分 | 列 2：第 2 回·原生在线实测 — 3 超难均分（影子） / S2 率 |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for sid, r1, r2 in pairs:
            lbl = solver_display_label(sid, (r1 or r2).solver_label if (r1 or r2) else sid)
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

            if r2 is not None:
                s7_2 = aggregate_standard_7(r2, std_missions)
                t3_2 = aggregate_timed_3(r2, timed_missions)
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
            else:
                c2_std, c2_t3 = "—", "—"

            lines.append(f"| {lbl} | {c1_std} | {c1_t3} | {c2_std} | {c2_t3} |")
        lines.append("")

    if generated_charts.get("c1"):
        lines.append(f"![图 C1 两回核心对比]({charts_rel_prefix}/fig_c1_two_pass_comparison.png)")
        lines.append("")

    # Section 3: 7 Standard Missions
    lines.append(f"## 3. 7 个标准任务专项汇总（主档位：`{primary_profile}`）")
    lines.append("")
    prim_pairs = sort_paired_by_score(
        build_two_pass_rows(pass1_runs, pass2_runs, primary_profile, "standard_live"),
        std_missions,
        timed_missions,
    )
    lines.append("| 求解器 | 回次 / 策略 | 支持数 | 金星率 | 银星及以上率 | 铜星及以上率 | 均分 | 1 发金星率 | 备箱翻盘率 (7题均摊贡献) | 均炉数 |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for sid, r1, r2 in prim_pairs:
        for tag, run in (("第 1 回 · dp_optimal", r1), ("第 2 回 · native", r2)):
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
        for tag, run in (("第 1 回 · dp_optimal", r1), ("第 2 回 · native", r2)):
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

    # Section 6: Gear profile scaling & 16-tier orthogonal factor effects
    per_solver_factors = (factor_data or {}).get("per_solver") or {}
    has_sec6 = (len(profiles) >= 2 and bool(generated_charts.get("c5"))) or bool(per_solver_factors)
    if has_sec6:
        lines.append(f"## 6. {len(profiles)} 档装备区分度与正交因子效应分析")
        lines.append("")
        if len(profiles) >= 2 and generated_charts.get("c5"):
            lines.append(f"![图 C5 跨装备档位表现演变]({charts_rel_prefix}/fig_c5_gear_profile_scaling.png)")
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
                lines.append(f"![图 C6 正交因子效应与交互图]({charts_rel_prefix}/fig_c6_factor_effects.png)")
                lines.append("")

    # Section 7 (or 6 when single-profile): Data files index & dynamically generated coverage notes
    idx_sec_num = 7 if has_sec6 else 6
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
        lines.append(f"  - `{tables_rel_prefix}/{fname}`")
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
        "--out-dir",
        type=Path,
        default=None,
        help="Optional isolated output directory (writes cosmic_tables/, cosmic_charts/, COSMIC_MISSION_REPORT.md)",
    )
    return ap.parse_args()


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
    pass1_runs = load_pass1_dp_reports(dp_dir)
    pass2_runs = load_pass2_online_reports(args.online_dir)

    if not pass1_runs and not pass2_runs:
        print(
            f"[ERROR] no Cosmic benchmark JSONs found under dp-dir={args.dp_dir} or online-dir={args.online_dir}",
            file=sys.stderr,
        )
        return 1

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
        report_path = out_root / "COSMIC_MISSION_REPORT.md"
        charts_rel_prefix = "cosmic_charts"
        tables_rel_prefix = "cosmic_tables"
    else:
        tables_dir = ROOT / "results/cosmic_tables"
        charts_dir = ROOT / "viz/cosmic_charts"
        report_path = ROOT / "COSMIC_MISSION_REPORT.md"
        charts_rel_prefix = "viz/cosmic_charts"
        tables_rel_prefix = "results/cosmic_tables"

    csv_files = generate_csv_tables(tables_dir, missions, pass1_runs, pass2_runs, profiles)

    std_missions = [m for m in missions if not m.is_timed_3stage]
    timed_missions = [m for m in missions if m.is_timed_3stage]
    factor_data = compute_16tier_factor_effects(pass1_runs, std_missions, timed_missions)
    factor_csv = write_factor_effects_csv(tables_dir, factor_data)
    if factor_csv is not None:
        csv_files.append(factor_csv)

    prim_pairs = sort_paired_by_score(
        build_two_pass_rows(pass1_runs, pass2_runs, primary_profile, "standard_live"),
        std_missions,
        timed_missions,
    )

    generated_charts = {
        "c1": plot_fig_c1_two_pass_comparison(
            charts_dir / "fig_c1_two_pass_comparison.png",
            primary_profile,
            prim_pairs,
            std_missions,
            timed_missions,
        ),
        "c2": plot_fig_c2_standard7_breakdown(
            charts_dir / "fig_c2_standard7_breakdown.png",
            primary_profile,
            prim_pairs,
            std_missions,
        ),
        "c3": plot_fig_c3_timed3_stages_shadow(
            charts_dir / "fig_c3_timed3_stages_shadow.png",
            primary_profile,
            prim_pairs,
            timed_missions,
        ),
        "c4": plot_fig_c4_policy_ablation(
            charts_dir / "fig_c4_policy_ablation.png",
            primary_profile,
            pass1_runs,
            std_missions,
            timed_missions,
        ),
        "c5": plot_fig_c5_gear_profile_scaling(
            charts_dir / "fig_c5_gear_profile_scaling.png",
            profiles,
            pass1_runs,
            pass2_runs,
            std_missions,
            timed_missions,
        ),
        "c6": plot_fig_c6_factor_effects(
            charts_dir / "fig_c6_factor_effects.png",
            factor_data,
        ),
    }

    prepare_timeout_stats = collect_sweep_prepare_timeout_stats(args.dp_dir)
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
