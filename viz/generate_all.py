#!/usr/bin/env python3
"""
FF14 2.x-7.x 全版本多算法评测可视化、统计检验、表格与报告生成脚本。

- 纯 Python 标准库 + rsvg-convert（零第三方依赖）
- 动态读取评测 JSON（支持三态 effective_status: supported / broken / unsupported、
  max_steps=250、max_steps_hits、统一局数与 SHA-256 域分离随机种子元数据）
- 支持 --results-dir / --community-dir / --waterway-dir / --out-dir 命令行参数以便隔离测试
- 输出 9 张高清 SVG + PNG、5 份 CSV 数据表、docs/reports/single-craft.md、离线看板 dashboard.html 与单文件 report.html
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import datetime
import json
import math
import multiprocessing as mp
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DEFAULT_DATASET_PATH = ROOT / "dataset/recipes_2x_to_7x.json"
DEFAULT_RESULTS_DIR = ROOT / "results/final"
DEFAULT_COMMUNITY_DIR = ROOT / "results/sensitivity_community"
DEFAULT_WATERWAY_DIR = ROOT / "results/waterway_200ep"
DEFAULT_PERF_DIR = ROOT / "results/perf_microbench/default"
RSVG_CONVERT = shutil.which("rsvg-convert") or ("/usr/bin/rsvg-convert" if Path("/usr/bin/rsvg-convert").exists() else None)
OXIPNG_BIN = shutil.which("oxipng")
OPTIPNG_BIN = shutil.which("optipng")


def check_rsvg_convert() -> str:
    if RSVG_CONVERT and os.access(RSVG_CONVERT, os.X_OK):
        return RSVG_CONVERT
    print(
        "[ERROR] rsvg-convert not found (checked PATH and /usr/bin/rsvg-convert). "
        "Please install librsvg (providing rsvg-convert) before running viz/generate_all.py.",
        file=sys.stderr,
    )
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import theme as VIZ_THEME

FONT_SANS = VIZ_THEME.FONT_SANS_CSS
FONT_MONO = VIZ_THEME.FONT_MONO_CSS

BOOTSTRAP_B = 4000
BOOTSTRAP_SEED = 20261227
WILSON_Z = 1.959963984540054  # 95% two-sided normal quantile
WATERWAY_RECIPE_ID = "dt_7_55_aqueduct_5star"

# Unified editorial palette imported from shared viz/theme.py
C_BG = VIZ_THEME.C_BG
C_PLOT_BG = VIZ_THEME.C_PLOT_BG
C_BORDER = VIZ_THEME.C_BORDER
C_GRID = VIZ_THEME.C_GRID
C_TEXT = VIZ_THEME.C_TEXT
C_SUBTEXT = VIZ_THEME.C_SUBTEXT
C_MUTED = VIZ_THEME.C_MUTED
C_UNSUP_BG = VIZ_THEME.C_UNSUP_BG
C_UNSUP_TEXT = VIZ_THEME.C_UNSUP_TEXT
C_BROKEN_BG = VIZ_THEME.C_BROKEN_BG
C_BROKEN_LIGHT = VIZ_THEME.C_BROKEN_LIGHT
C_BROKEN_TEXT = VIZ_THEME.C_BROKEN_TEXT

FAMILIES: list[tuple[int, str, str, str]] = [
    (1, "icexiv-craft 全系", "在线 RL / 混合搜索（原生 Rust）", VIZ_THEME.FAMILY_COLORS[1]),
    (2, "现代随机与神经求解器", "SirenCraft / CraftZero / Artisan / Craftimizer Step / RURI", VIZ_THEME.FAMILY_COLORS[2]),
    (3, "确定性静态宏求解器", "Raphael-RS / Craftimizer Macro / BestCraft DP / Crafty", VIZ_THEME.FAMILY_COLORS[3]),
    (4, "历史版本求解器", "版本断崖对照（AdvancedTouch / Teamcraft / FCO / FFxivPythonCraft）", VIZ_THEME.FAMILY_COLORS[4]),
]

SOLVER_META: dict[str, dict[str, Any]] = {
    sid: {
        "label": info["full_label"],
        "short": info["full_label"] if info["family"] == 1 and sid != "icexiv-heuristic-20ms" else info["label"],
        "compact": info["compact"],
        "family": info["family"],
        "order": info["order"],
        "color": info["color"],
        "dash": info["dash"],
        "width": info["width"],
    }
    for sid, info in VIZ_THEME.SOLVER_PALETTE.items()
}

FALLBACK_COLORS = list(VIZ_THEME.FALLBACK_COLORS)

PAIRED_COMPARE_LIST: list[tuple[str, str]] = [
    ("sirencraft-2ply", "icexiv-sh-det-50ms"),
    ("sirencraft-2ply", "icexiv-puct-20ms"),
    ("sirencraft-2ply", "craftzero-v2-512"),
    ("icexiv-sh-det-50ms", "craftzero-v2-512"),
    ("icexiv-sh-det-20ms", "craftzero-v2-512"),
    ("icexiv-puct-20ms", "craftzero-v2-512"),
    ("icexiv-pure-rl", "craftzero-v2-512"),
    ("icexiv-pure-rl", "craftzero-v2-0"),
    ("craftzero-v2-512", "craftzero-v2-0"),
    ("icexiv-sh-det-50ms", "icexiv-sh-det-20ms"),
    ("icexiv-sh-det-50ms", "icexiv-puct-20ms"),
    ("icexiv-sh-det-20ms", "icexiv-puct-20ms"),
    ("icexiv-sh-det-50ms", "icexiv-pure-rl"),
]

HIGHLIGHT_ZONES_STYLE: list[dict[str, Any]] = [
    {
        "dataset_key": "5.x 天穹街高难",
        "label": "5.x 天穹街高难", "short": "5.x 天穹街",
        "fill": "#DBEAFE", "fill_opacity": 0.58,
        "tag_bg": "#EFF6FF", "tag_border": "#60A5FA", "tag_text": "#1D4ED8",
        "tier": 0, "align": "center",
    },
    {
        "dataset_key": "5.51 辉煌工具高难",
        "label": "5.51 辉煌高难", "short": "5.51 辉煌",
        "fill": "#EDE9FE", "fill_opacity": 0.62,
        "tag_bg": "#F5F3FF", "tag_border": "#A78BFA", "tag_text": "#6D28D9",
        "tier": 1, "align": "center",
    },
    {
        "dataset_key": "6.x 莫雯/辉煌工具与水城高难",
        "label": "6.x 莫雯/水城高难", "short": "6.x 莫雯水城",
        "fill": "#FEF3C7", "fill_opacity": 0.60,
        "tag_bg": "#FFFBEB", "tag_border": "#F59E0B", "tag_text": "#B45309",
        "tier": 0, "align": "center",
    },
    {
        "dataset_key": "7.x 损毁的水道高难",
        "label": "7.55 损毁的水道高难", "short": "7.55 水道",
        "fill": "#FFE4E6", "fill_opacity": 0.68,
        "tag_bg": "#FFF1F2", "tag_border": "#FB7185", "tag_text": "#BE123C",
        "tier": 1, "align": "right",
    },
]

# 10 chronological version / expert zones (disjoint cover: normal + expert = full 45-recipe non-cosmic dataset)
ZONE_DEFS: list[dict[str, Any]] = [
    {"key": "2.x 常规", "line1": "2.x", "line2": "常规", "csv": "2.x常规", "highlight": False, "tint": None},
    {"key": "3.x 常规", "line1": "3.x", "line2": "常规", "csv": "3.x常规", "highlight": False, "tint": None},
    {"key": "4.x 常规", "line1": "4.x", "line2": "常规", "csv": "4.x常规", "highlight": False, "tint": None},
    {"key": "5.x 常规", "line1": "5.x", "line2": "常规", "csv": "5.x常规", "highlight": False, "tint": None},
    {"key": "5.x 天穹街高难", "line1": "5.x", "line2": "天穹高难", "csv": "5.x天穹高难", "highlight": True, "tint": "#DBEAFE"},
    {"key": "5.51 辉煌工具高难", "line1": "5.51", "line2": "辉煌高难", "csv": "5.51辉煌高难", "highlight": True, "tint": "#EDE9FE"},
    {"key": "6.x 常规", "line1": "6.x", "line2": "常规", "csv": "6.x常规", "highlight": False, "tint": None},
    {"key": "6.x 莫雯/辉煌工具与水城高难", "line1": "6.x", "line2": "莫雯高难", "csv": "6.x莫雯水城高难", "highlight": True, "tint": "#FEF3C7"},
    {"key": "7.x 常规", "line1": "7.x", "line2": "常规", "csv": "7.x常规", "highlight": False, "tint": None},
    {"key": "7.x 损毁的水道高难", "line1": "7.55", "line2": "水道高难", "csv": "7.55水道高难", "highlight": True, "tint": "#FFE4E6"},
]

REASON_ZH: dict[str, str] = {
    "cutoff_patch_5.21_lv80": "止于 5.21（最高 80 级，不支持专家球色与后续版本）",
    "cutoff_patch_6.0_abandoned": "止于 6.0 停更（不支持高难专家与 6.05+ 配方）",
    "cutoff_patch_6.4_lv90": "止于 6.4（最高 90 级，不支持 6.45+ 与 7.x 配方）",
    "hardcoded_5.3_5.4_ishgard_only": "仅硬编码支持 5.31/5.41 天穹街高难（2 道配方）",
    "non_expert_recipe_not_supported_by_expert_solver": "仅面向专家高难配方（非高难由 StandardSolver 处理）",
    "requires_level_90": "需玩家 90 级以上（跳过 5.x 80 级专家配方）",
    "expert_recipe_not_supported_by_standard_solver": "仅面向常规非高难配方（高难由 ExpertSolver 处理）",
    "no_condition_or_expert_support": "不支持高难球色机制（仅覆盖常规配方）",
}

BROKEN_REASON_ZH: dict[str, str] = {
    "zero_progress_macro": "返回空宏或不含任何进展技能的无效宏（完工率 0%）",
    "adapter_sim_zero_progress": "适配器内部模拟器自报未完工且 0 进展",
    "illegal_actions_zero_progress": "全部对局因非法动作 0 进展终止",
}


# =============================================================================
# Output Paths Configuration
# =============================================================================

class OutputPaths:
    def __init__(self, out_dir: Path | None) -> None:
        self.custom_out = out_dir is not None
        self.png_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._png_futures: list[concurrent.futures.Future[Path]] = []
        if out_dir is not None:
            self.charts_dir = out_dir / "charts"
            self.tables_dir = out_dir / "tables"
            self.report_path = out_dir / "single-craft.md"
            self.dashboard_path = out_dir / "dashboard.html"
            self.mobile_report_path = out_dir / "report.html"
            self.rel_charts = "charts"
            self.rel_tables = "tables"
            self.rel_dashboard = "dashboard.html"
            self.rel_report_html = "report.html"
        else:
            self.charts_dir = ROOT / "viz/charts"
            self.tables_dir = ROOT / "results/tables"
            self.report_path = ROOT / "docs/reports/single-craft.md"
            self.dashboard_path = ROOT / "viz/dashboard.html"
            self.mobile_report_path = ROOT / "viz/report.html"
            self.rel_charts = "../../viz/charts"
            self.rel_tables = "../../results/tables"
            self.rel_dashboard = "../../viz/dashboard.html"
            self.rel_report_html = "../../viz/report.html"

    def wait_png_renders(self) -> None:
        if not self._png_futures:
            return
        futs = self._png_futures
        self._png_futures = []
        for fut in futs:
            fut.result()


def _get_mp_context() -> mp.context.BaseContext:
    if "fork" in mp.get_all_start_methods():
        return mp.get_context("fork")
    return mp.get_context()


# =============================================================================
# Statistics Utilities (Pure Stdlib, Deterministic)
# =============================================================================

def quantile_sorted(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = max(0.0, min(float(n - 1), q * (n - 1)))
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def wilson_ci(p: float, n: int, z: float = WILSON_Z) -> tuple[float, float]:
    """Wilson score 95% confidence interval for a binomial proportion p over n trials."""
    if n <= 0:
        return (0.0, 0.0)
    p = max(0.0, min(1.0, float(p)))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt(max(0.0, (p * (1.0 - p) + z2 / (4.0 * n)) / n))
    return (max(0.0, center - half), min(1.0, center + half))


def bootstrap_mean_ci(
    vals: list[float],
    *,
    b: int = BOOTSTRAP_B,
    seed: int = BOOTSTRAP_SEED,
    single_n: int | None = None,
) -> tuple[float, float] | None:
    """Recipe-level bootstrap 95% CI for mean of values in [0, 1]."""
    n = len(vals)
    if n == 0:
        return None
    if n == 1:
        if single_n and single_n > 0:
            return wilson_ci(vals[0], single_n)
        return (vals[0], vals[0])
    if max(vals) - min(vals) < 1e-12:
        return (vals[0], vals[0])
    randrange = random.Random(seed).randrange
    means: list[float] = []
    means_append = means.append
    inv_n = 1.0 / n
    r_n = range(n)
    for _ in range(b):
        s = 0.0
        for _ in r_n:
            s += vals[randrange(n)]
        means_append(s * inv_n)
    means.sort()
    return (quantile_sorted(means, 0.025), quantile_sorted(means, 0.975))


def paired_bootstrap_diff(
    vals_a: list[float],
    vals_b: list[float],
    *,
    b: int = BOOTSTRAP_B,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Paired bootstrap 95% CI & two-sided p-value for mean(A - B) in percentage points (pp). Values in [0, 1]."""
    assert len(vals_a) == len(vals_b)
    n = len(vals_a)
    if n == 0:
        return {
            "n_paired": 0, "mean_a_pct": None, "mean_b_pct": None,
            "diff_pp": None, "ci_lo_pp": None, "ci_hi_pp": None,
            "p_boot": None,
            "wins_a": 0, "ties": 0, "wins_b": 0,
            "significant": False, "verdict": "无配对样本",
        }
    diffs = [(a - b_val) * 100.0 for a, b_val in zip(vals_a, vals_b)]
    mean_a = sum(vals_a) / n * 100.0
    mean_b = sum(vals_b) / n * 100.0
    obs_diff = sum(diffs) / n
    wins_a = sum(1 for d in diffs if d > 1e-9)
    wins_b = sum(1 for d in diffs if d < -1e-9)
    ties = n - wins_a - wins_b

    if n == 1 or (max(diffs) - min(diffs) < 1e-12):
        lo = hi = obs_diff
        p_boot = 1.0 if abs(obs_diff) < 1e-9 else min(1.0, 2.0 / (b + 1))
    else:
        randrange = random.Random(seed).randrange
        boots: list[float] = []
        boots_append = boots.append
        inv_n = 1.0 / n
        r_n = range(n)
        for _ in range(b):
            s = 0.0
            for _ in r_n:
                s += diffs[randrange(n)]
            boots_append(s * inv_n)
        boots.sort()
        lo = quantile_sorted(boots, 0.025)
        hi = quantile_sorted(boots, 0.975)
        n_le = sum(1 for x in boots if x <= 0.0)
        n_ge = sum(1 for x in boots if x >= 0.0)
        p_boot = min(1.0, 2.0 * (min(n_le, n_ge) + 1) / (b + 1))

    if lo > 1e-9:
        sig = True
        verdict = "显著（前者更高）"
    elif hi < -1e-9:
        sig = True
        verdict = "显著（后者更高）"
    else:
        sig = False
        verdict = "统计不可分辨"

    return {
        "n_paired": n,
        "mean_a_pct": mean_a,
        "mean_b_pct": mean_b,
        "diff_pp": obs_diff,
        "ci_lo_pp": lo,
        "ci_hi_pp": hi,
        "p_boot": p_boot,
        "wins_a": wins_a,
        "ties": ties,
        "wins_b": wins_b,
        "significant": sig,
        "verdict": verdict,
    }


def _boot_task_worker(task: tuple[Any, ...]) -> Any:
    kind = task[0]
    if kind == "mean":
        _, vals, b, seed, single_n = task
        return bootstrap_mean_ci(vals, b=b, seed=seed, single_n=single_n)
    _, vals_a, vals_b, b, seed = task
    return paired_bootstrap_diff(vals_a, vals_b, b=b, seed=seed)


class _BootstrapBatch:
    """Deferred, deduplicated, LPT-scheduled multiprocessing bootstrap batch (100% bit-exact)."""

    def __init__(self) -> None:
        self._tasks: dict[tuple[Any, ...], tuple[int, tuple[Any, ...]]] = {}
        self._callbacks: dict[tuple[Any, ...], list[Callable[[Any], None]]] = {}
        self._post_hooks: list[Callable[[], None]] = []

    def add_mean_ci(
        self,
        vals: list[float],
        callback: Callable[[tuple[float, float] | None], None],
        *,
        b: int = BOOTSTRAP_B,
        seed: int = BOOTSTRAP_SEED,
        single_n: int | None = None,
    ) -> None:
        n = len(vals)
        if n <= 1 or (max(vals) - min(vals) < 1e-12):
            callback(bootstrap_mean_ci(vals, b=b, seed=seed, single_n=single_n))
            return
        key = ("mean", tuple(vals), b, seed, single_n)
        if key not in self._tasks:
            self._tasks[key] = (n * b, ("mean", vals, b, seed, single_n))
            self._callbacks[key] = []
        self._callbacks[key].append(callback)

    def add_paired_diff(
        self,
        vals_a: list[float],
        vals_b: list[float],
        callback: Callable[[dict[str, Any]], None],
        *,
        b: int = BOOTSTRAP_B,
        seed: int = BOOTSTRAP_SEED,
    ) -> None:
        n = len(vals_a)
        if n <= 1:
            callback(paired_bootstrap_diff(vals_a, vals_b, b=b, seed=seed))
            return
        key = ("paired", tuple(vals_a), tuple(vals_b), b, seed)
        if key not in self._tasks:
            self._tasks[key] = (n * b, ("paired", vals_a, vals_b, b, seed))
            self._callbacks[key] = []
        self._callbacks[key].append(callback)

    def add_post_hook(self, fn: Callable[[], None]) -> None:
        self._post_hooks.append(fn)

    def flush(self) -> None:
        if self._tasks:
            # Longest-Processing-Time-First order so heavy n=200 waterway jobs launch first.
            ordered_keys = sorted(self._tasks.keys(), key=lambda k: -self._tasks[k][0])
            payloads = [self._tasks[k][1] for k in ordered_keys]
            max_w = min(len(payloads), min(20, os.cpu_count() or 4))
            results: list[Any]
            if max_w > 1:
                try:
                    mp_ctx = _get_mp_context()
                    with concurrent.futures.ProcessPoolExecutor(max_workers=max_w, mp_context=mp_ctx) as ex:
                        results = list(ex.map(_boot_task_worker, payloads))
                except Exception:
                    results = [_boot_task_worker(p) for p in payloads]
            else:
                results = [_boot_task_worker(p) for p in payloads]
            for key, res in zip(ordered_keys, results):
                for cb in self._callbacks[key]:
                    cb(res)
            self._tasks.clear()
            self._callbacks.clear()
        hooks = self._post_hooks
        self._post_hooks = []
        for fn in hooks:
            fn()


def apply_holm_bonferroni(rows: list[dict[str, Any]], alpha: float = 0.05) -> None:
    """Apply Holm-Bonferroni step-down correction in-place to a family of paired bootstrap results."""
    valid_idxs = [i for i, r in enumerate(rows) if r.get("p_boot") is not None]
    for r in rows:
        r["p_holm"] = None
        r["significant_holm"] = False
        r["verdict_holm"] = r.get("verdict", "无配对样本")
    if not valid_idxs:
        return
    m = len(valid_idxs)
    sorted_idxs = sorted(valid_idxs, key=lambda i: float(rows[i]["p_boot"]))
    prev_adj = 0.0
    for rank, idx in enumerate(sorted_idxs):
        p_raw = float(rows[idx]["p_boot"])
        p_adj = min(1.0, max(prev_adj, p_raw * (m - rank)))
        prev_adj = p_adj
        r = rows[idx]
        r["p_holm"] = p_adj
        sig_h = p_adj < alpha
        r["significant_holm"] = sig_h
        if sig_h:
            r["verdict_holm"] = "显著（前者更高）" if (r["diff_pp"] or 0.0) > 0 else "显著（后者更高）"
        elif r.get("significant"):
            r["verdict_holm"] = "名义显著（校正后不显著）"
        else:
            r["verdict_holm"] = "统计不可分辨"


def mcnemar_exact_p(b_cnt: int, c_cnt: int) -> float:
    """Exact two-sided McNemar test p-value via binomial sum on discordant pairs (pure stdlib math.comb)."""
    n_disc = b_cnt + c_cnt
    if n_disc <= 0:
        return 1.0
    k = min(b_cnt, c_cnt)
    if 2 * k == n_disc:
        return 1.0
    tail_sum = sum(math.comb(n_disc, i) for i in range(k + 1))
    # Divide by 2**n_disc safely even for large n_disc
    if n_disc <= 900:
        p = 2.0 * (tail_sum / float(1 << n_disc))
    else:
        p = 2.0 * math.exp(math.log(tail_sum) - n_disc * math.log(2.0))
    return min(1.0, max(0.0, p))


def fisher_exact_two_sided_p(k1: int, n1: int, k2: int, n2: int) -> float:
    """Exact two-sided Fisher test p-value for 2x2 table [[k1, n1-k1], [k2, n2-k2]] (pure stdlib math.comb)."""
    if n1 <= 0 or n2 <= 0:
        return 1.0
    k1 = max(0, min(n1, k1))
    k2 = max(0, min(n2, k2))
    N = n1 + n2
    K = k1 + k2
    denom = math.comb(N, K)
    if denom <= 0:
        return 1.0
    p_obs = (math.comb(n1, k1) * math.comb(n2, k2)) / denom
    lo = max(0, K - n2)
    hi = min(n1, K)
    total = 0.0
    thresh = p_obs * (1.0 + 1e-12)
    for x in range(lo, hi + 1):
        px = (math.comb(n1, x) * math.comb(n2, K - x)) / denom
        if px <= thresh:
            total += px
    return min(1.0, max(0.0, total))


def compare_waterway_pair(rec_a: dict[str, Any], rec_b: dict[str, Any]) -> dict[str, Any]:
    """Compare two waterway 200-ep results: paired McNemar + paired bootstrap CI if per-episode vectors exist, else Fisher exact fallback."""
    vec_a = rec_a.get("episode_target_success")
    vec_b = rec_b.get("episode_target_success")
    pa = float(rec_a["target_success_rate"]) * 100.0
    pb = float(rec_b["target_success_rate"]) * 100.0
    diff_pp = pa - pb

    if isinstance(vec_a, list) and isinstance(vec_b, list) and len(vec_a) > 0 and len(vec_a) == len(vec_b):
        fa = [1.0 if x else 0.0 for x in vec_a]
        fb = [1.0 if x else 0.0 for x in vec_b]
        b_cnt = sum(1 for a, b in zip(fa, fb) if a > 0.5 and b < 0.5)  # A wins, B loses
        c_cnt = sum(1 for a, b in zip(fa, fb) if a < 0.5 and b > 0.5)  # A loses, B wins
        p_val = mcnemar_exact_p(b_cnt, c_cnt)
        boot = paired_bootstrap_diff(fa, fb, b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED)
        sig = p_val < 0.05
        return {
            "method": "paired_mcnemar",
            "method_zh": "配对 McNemar + 自助法",
            "n_episodes": len(fa),
            "pct_a": pa,
            "pct_b": pb,
            "diff_pp": boot["diff_pp"],
            "ci_lo_pp": boot["ci_lo_pp"],
            "ci_hi_pp": boot["ci_hi_pp"],
            "b_only_a": b_cnt,
            "c_only_b": c_cnt,
            "p_value": p_val,
            "significant": sig,
            "verdict": ("显著（前者更高）" if diff_pp > 0 else "显著（后者更高）") if sig else "未达 0.05 显著",
        }

    n1 = int(rec_a["episodes_run"])
    n2 = int(rec_b["episodes_run"])
    k1 = int(rec_a.get("success_count", round(rec_a["target_success_rate"] * n1)))
    k2 = int(rec_b.get("success_count", round(rec_b["target_success_rate"] * n2)))
    p_val = fisher_exact_two_sided_p(k1, n1, k2, n2)
    sig = p_val < 0.05
    return {
        "method": "fisher_fallback",
        "method_zh": "Fisher 精确（缺逐局向量回退）",
        "n_episodes": min(n1, n2),
        "pct_a": pa,
        "pct_b": pb,
        "diff_pp": diff_pp,
        "ci_lo_pp": None,
        "ci_hi_pp": None,
        "b_only_a": None,
        "c_only_b": None,
        "p_value": p_val,
        "significant": sig,
        "verdict": ("显著（前者更高）" if diff_pp > 0 else "显著（后者更高）") if sig else "未达 0.05 显著",
    }


WATERWAY_COMPARE_VARIANTS: list[str] = [
    "icexiv-sh-det-50ms",
    "icexiv-sh-det-20ms",
    "icexiv-puct-20ms",
    "icexiv-pure-rl",
    "sirencraft-2ply",
    "craftzero-v2-0",
]


def compute_waterway_tests(
    waterway: dict[str, dict[str, dict[str, Any]]],
    by_id: dict[str, dict[str, Any]],
    alpha: float = 0.05,
    *,
    boot_batch: _BootstrapBatch | None = None,
) -> list[dict[str, Any]]:
    """Test head solvers against CraftZero v2 512 on 200-ep Waterway with Holm-Bonferroni per orb mode."""
    all_rows: list[dict[str, Any]] = []
    ref_id = "craftzero-v2-512"
    if ref_id not in waterway:
        return all_rows
    ref_name = by_id[ref_id]["short"] if ref_id in by_id else ref_id

    def _apply_ww_holm(fam_rows: list[dict[str, Any]]) -> None:
        m = len(fam_rows)
        if m <= 0:
            return
        order = sorted(range(m), key=lambda i: float(fam_rows[i]["p_value"]))
        prev_adj = 0.0
        for rank, idx in enumerate(order):
            p_raw = float(fam_rows[idx]["p_value"])
            p_adj = min(1.0, max(prev_adj, p_raw * (m - rank)))
            prev_adj = p_adj
            row = fam_rows[idx]
            row["p_holm"] = p_adj
            sig_h = p_adj < alpha
            row["significant_holm"] = sig_h
            if sig_h:
                row["verdict_holm"] = "显著（前者更高）" if row["diff_pp"] > 0 else "显著（后者更高）"
            elif row["significant"]:
                row["verdict_holm"] = "名义显著（校正后不显著）"
            else:
                row["verdict_holm"] = "未达 0.05 显著"

    for orb_key in ("dataset", "community"):
        r_ref = waterway[ref_id].get(orb_key)
        if not r_ref:
            continue
        fam_rows: list[dict[str, Any]] = []
        for sid in WATERWAY_COMPARE_VARIANTS:
            r_a = waterway.get(sid, {}).get(orb_key)
            if not r_a:
                continue
            base_meta = {
                "orb": orb_key,
                "solver_a_id": sid,
                "solver_a": by_id[sid]["short"] if sid in by_id else sid,
                "solver_a_compact": by_id[sid]["compact"] if sid in by_id else sid,
                "solver_b_id": ref_id,
                "solver_b": ref_name,
                "solver_b_compact": by_id[ref_id]["compact"] if ref_id in by_id else ref_id,
            }
            vec_a = r_a.get("episode_target_success")
            vec_b = r_ref.get("episode_target_success")
            if (
                boot_batch is not None
                and isinstance(vec_a, list)
                and isinstance(vec_b, list)
                and len(vec_a) > 0
                and len(vec_a) == len(vec_b)
            ):
                fa = [1.0 if x else 0.0 for x in vec_a]
                fb = [1.0 if x else 0.0 for x in vec_b]
                pa = float(r_a["target_success_rate"]) * 100.0
                pb = float(r_ref["target_success_rate"]) * 100.0
                diff_pp = pa - pb
                b_cnt = sum(1 for a, b in zip(fa, fb) if a > 0.5 and b < 0.5)
                c_cnt = sum(1 for a, b in zip(fa, fb) if a < 0.5 and b > 0.5)
                p_val = mcnemar_exact_p(b_cnt, c_cnt)
                sig = p_val < 0.05
                row = {
                    **base_meta,
                    "method": "paired_mcnemar",
                    "method_zh": "配对 McNemar + 自助法",
                    "n_episodes": len(fa),
                    "pct_a": pa,
                    "pct_b": pb,
                    "diff_pp": diff_pp,
                    "ci_lo_pp": None,
                    "ci_hi_pp": None,
                    "b_only_a": b_cnt,
                    "c_only_b": c_cnt,
                    "p_value": p_val,
                    "significant": sig,
                    "verdict": ("显著（前者更高）" if diff_pp > 0 else "显著（后者更高）") if sig else "未达 0.05 显著",
                }
                def _fill_ww(boot: dict[str, Any], target_row: dict[str, Any] = row) -> None:
                    target_row["diff_pp"] = boot["diff_pp"]
                    target_row["ci_lo_pp"] = boot["ci_lo_pp"]
                    target_row["ci_hi_pp"] = boot["ci_hi_pp"]
                boot_batch.add_paired_diff(fa, fb, _fill_ww, b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED)
                fam_rows.append(row)
            else:
                res = compare_waterway_pair(r_a, r_ref)
                fam_rows.append({**base_meta, **res})
        if boot_batch is not None:
            boot_batch.add_post_hook(lambda fr=fam_rows: _apply_ww_holm(fr))
        else:
            _apply_ww_holm(fam_rows)
        all_rows.extend(fam_rows)
    return all_rows


# =============================================================================
# Data Loading & Aggregation
# =============================================================================

def recipe_zone_key(r: dict[str, Any]) -> str:
    if not r.get("is_expert"):
        return f"{r['expansion']} 常规"
    hz = r.get("highlight_zone")
    return hz if hz else f"{r['expansion']} 高难"


def row_effective_status(row: dict[str, Any]) -> str:
    es = row.get("effective_status")
    if isinstance(es, str) and es.lower() in ("supported", "broken", "unsupported"):
        return es.lower()
    if not row.get("supported"):
        return "unsupported"
    if row.get("broken_reason"):
        return "broken"
    return "supported"


def get_solver_style(solver_id: str, label: str, idx: int) -> dict[str, Any]:
    if solver_id in SOLVER_META:
        return dict(SOLVER_META[solver_id])
    return {
        "short": label[:26],
        "compact": label[:18],
        "family": 2,
        "order": 90 + idx,
        "color": FALLBACK_COLORS[idx % len(FALLBACK_COLORS)],
        "dash": "",
        "width": 2.2,
    }


def load_dataset(dataset_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ds = json.loads(dataset_path.read_text(encoding="utf-8"))
    return ds, ds["recipes"]


def load_solvers_from_dir(
    results_dir: Path,
    recipes: list[dict[str, Any]],
    *,
    boot_batch: _BootstrapBatch | None = None,
) -> list[dict[str, Any]]:
    solvers: list[dict[str, Any]] = []
    if not results_dir.exists():
        return solvers
    json_files = sorted(results_dir.glob("*.json"))

    for idx, path in enumerate(json_files):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[WARN] Skipping unreadable file {path.name}: {e}", file=sys.stderr)
            continue
        if "meta" not in raw or "per_recipe" not in raw:
            continue

        meta = raw["meta"]
        sid = meta["solver_id"]
        raw_label = meta.get("solver_label") or meta.get("solver_name") or sid
        mode = meta.get("solver_mode", "step")
        style = get_solver_style(sid, raw_label, idx)
        label = style.get("label") or raw_label

        row_map = {r["id"]: r for r in raw["per_recipe"]}
        aligned: list[dict[str, Any]] = []
        for r_ds in recipes:
            rid = r_ds["id"]
            row = row_map.get(rid)
            if row is None:
                row = {
                    "id": rid, "recipe_id": r_ds["recipe_id"], "name_zh": r_ds["name_zh"],
                    "patch": r_ds["patch"], "expansion": r_ds["expansion"],
                    "category": r_ds["category"], "highlight_zone": r_ds.get("highlight_zone"),
                    "is_expert": r_ds["is_expert"], "supported": False,
                    "unsupported_reason": "missing_in_result",
                    "effective_status": "unsupported", "broken_reason": None,
                    "max_steps_hits": 0,
                }
            row = dict(row)
            eff = row_effective_status(row)
            row["_effective_status"] = eff
            row["_zone"] = recipe_zone_key(r_ds)
            row["_is_expert"] = bool(r_ds["is_expert"])
            row["max_steps_hits"] = int(row.get("max_steps_hits") or 0)
            eps_run = max(1, int(row.get("episodes_run") or 1))
            row["_all_timeout"] = bool(row.get("supported")) and int(row.get("timeout_count") or 0) >= eps_run
            if row.get("supported"):
                raw_cpu = float(row.get("cpu_core_ms_per_recipe") or 0.0)
                if mode == "macro":
                    lat = row.get("prepare_ms")
                    if lat is None:
                        lat = row.get("solve_wall_ms") or 0.0
                    cpu_unit_ms = raw_cpu  # per-macro CPU (ms/宏)
                else:
                    lat = row.get("step_ms_mean") or 0.0
                    cpu_unit_ms = raw_cpu / eps_run  # per-episode CPU (ms/局)
                row["_effective_latency_ms"] = float(lat)
                row["_cpu_per_episode_ms"] = cpu_unit_ms
                row["_cpu_amortized_ms"] = raw_cpu / eps_run
            else:
                row["_effective_latency_ms"] = None
                row["_cpu_per_episode_ms"] = None
                row["_cpu_amortized_ms"] = None
            aligned.append(row)

        sup_rows = [r for r in aligned if r.get("supported")]
        eff_rows = [r for r in aligned if r["_effective_status"] == "supported"]
        valid_rows = [r for r in eff_rows if not r["_all_timeout"]]
        brk_rows = [r for r in aligned if r["_effective_status"] == "broken"]
        uns_rows = [r for r in aligned if r["_effective_status"] == "unsupported"]
        sup_n = len(sup_rows)

        def mean_of(rows: list[dict[str, Any]], key: str) -> float | None:
            vals = [float(r[key]) for r in rows if r.get(key) is not None]
            return sum(vals) / len(vals) if vals else None

        def max_of(rows: list[dict[str, Any]], key: str) -> float | None:
            vals = [float(r[key]) for r in rows if r.get(key) is not None and float(r[key]) > 0]
            return max(vals) if vals else None

        exp_rows = [r for r in sup_rows if r["_is_expert"]]
        exp_eff_rows = [r for r in eff_rows if r["_is_expert"]]
        exp_valid_rows = [r for r in valid_rows if r["_is_expert"]]
        exp_brk_rows = [r for r in brk_rows if r["_is_expert"]]
        cosmic_rows = [r for r in sup_rows if r["_zone"] == "7.x 宇宙探索（Cosmic Exploration）"]
        aque_rows = [r for r in sup_rows if r["_zone"] == "7.x 损毁的水道高难"]

        zone_stats: dict[str, dict[str, Any]] = {}
        for zd in ZONE_DEFS:
            zk = zd["key"]
            z_all = [r for r in aligned if r["_zone"] == zk]
            z_sup = [r for r in z_all if r.get("supported")]
            z_eff = [r for r in z_all if r["_effective_status"] == "supported"]
            z_val = [r for r in z_eff if not r["_all_timeout"]]
            z_brk = [r for r in z_all if r["_effective_status"] == "broken"]
            zone_stats[zk] = {
                "total": len(z_all),
                "supported": len(z_sup),
                "effective_supported": len(z_eff),
                "broken": len(z_brk),
                "target_success": mean_of(z_sup, "target_success_rate"),
                "utility": mean_of(z_sup, "mean_utility"),
                "completion": mean_of(z_sup, "completion_rate"),
                "quality_ratio": mean_of(z_sup, "mean_quality_ratio"),
                "rss_max": max_of(z_sup, "peak_rss_mib"),
                "lat_mean": mean_of(z_sup, "_effective_latency_ms"),
                "cpu_ep_mean": mean_of(z_val, "_cpu_per_episode_ms"),
            }

        rss_vals = [float(r["peak_rss_mib"]) for r in sup_rows if r.get("peak_rss_mib") is not None]
        cpu_vals = [float(r["cpu_core_ms_per_recipe"]) for r in sup_rows if r.get("cpu_core_ms_per_recipe") is not None]
        # Exclude broken and all-timeout recipes from per-unit CPU averages so early timeouts/empty macros do not appear artificially fast
        cpu_ep_vals = [float(r["_cpu_per_episode_ms"]) for r in valid_rows if r.get("_cpu_per_episode_ms") is not None]
        cpu_amort_vals = [float(r["_cpu_amortized_ms"]) for r in valid_rows if r.get("_cpu_amortized_ms") is not None]
        exp_cpu_ep_vals = [float(r["_cpu_per_episode_ms"]) for r in exp_valid_rows if r.get("_cpu_per_episode_ms") is not None]
        lat_vals = [float(r["_effective_latency_ms"]) for r in sup_rows if r.get("_effective_latency_ms") is not None]

        sup_indices = [i for i, r in enumerate(aligned) if r.get("supported")]
        eff_indices = [i for i, r in enumerate(aligned) if r["_effective_status"] == "supported"]
        brk_indices = [i for i, r in enumerate(aligned) if r["_effective_status"] == "broken"]
        first_sup_idx = sup_indices[0] if sup_indices else None
        last_sup_idx = sup_indices[-1] if sup_indices else None
        last_sup_patch = recipes[last_sup_idx]["patch"] if last_sup_idx is not None else None
        reasons = sorted({r.get("unsupported_reason") for r in uns_rows if r.get("unsupported_reason")})
        broken_reasons = sorted({r.get("broken_reason") for r in brk_rows if r.get("broken_reason")})
        broken_patches = sorted({recipes[i]["patch"] for i in brk_indices})
        broken_exps = sorted({recipes[i]["expansion"] for i in brk_indices})

        overall_tgt_vals = [float(r["target_success_rate"]) for r in sup_rows if r.get("target_success_rate") is not None]
        exp_tgt_vals = [float(r["target_success_rate"]) for r in exp_rows if r.get("target_success_rate") is not None]
        exp_eff_tgt_vals = [float(r["target_success_rate"]) for r in exp_eff_rows if r.get("target_success_rate") is not None]
        overall_single_n = int(sup_rows[0].get("episodes_run") or 0) if len(sup_rows) == 1 else None
        exp_single_n = int(exp_rows[0].get("episodes_run") or 0) if len(exp_rows) == 1 else None
        exp_eff_single_n = int(exp_eff_rows[0].get("episodes_run") or 0) if len(exp_eff_rows) == 1 else None
        if boot_batch is None:
            overall_ci = bootstrap_mean_ci(overall_tgt_vals, single_n=overall_single_n)
            exp_ci = bootstrap_mean_ci(exp_tgt_vals, single_n=exp_single_n)
            exp_eff_ci = (
                exp_ci
                if exp_eff_tgt_vals == exp_tgt_vals and exp_eff_single_n == exp_single_n
                else bootstrap_mean_ci(exp_eff_tgt_vals, single_n=exp_eff_single_n)
            )
        else:
            overall_ci = None
            exp_ci = None
            exp_eff_ci = None

        # Expert step distribution across non-broken, non-all-timeout expert recipes
        exp_steps_list = sorted(
            float(r["mean_steps"]) for r in exp_valid_rows
            if r.get("mean_steps") is not None and float(r["mean_steps"]) > 0
        )
        exp_steps_dist: dict[str, float] | None = None
        if exp_steps_list:
            exp_steps_dist = {
                "n": len(exp_steps_list),
                "min": exp_steps_list[0],
                "p25": quantile_sorted(exp_steps_list, 0.25),
                "median": quantile_sorted(exp_steps_list, 0.50),
                "p75": quantile_sorted(exp_steps_list, 0.75),
                "max": exp_steps_list[-1],
                "mean": sum(exp_steps_list) / len(exp_steps_list),
            }

        # 4-category objective scoring breakdown (HQ / collectable tiers / cosmic tiers / hard threshold)
        def _obj_type(row: dict[str, Any], r_ds: dict[str, Any]) -> str:
            ot = row.get("objective_type")
            if isinstance(ot, str) and ot in ("hq_max_quality", "collectable_tiers", "cosmic_collectable", "hard_threshold"):
                return ot
            gt = r_ds.get("grade_thresholds")
            tiers = gt.get("quality_tiers") if isinstance(gt, dict) else (gt if isinstance(gt, list) else None)
            if r_ds.get("can_hq") and not r_ds.get("always_collectable") and not r_ds.get("is_cosmic") and not tiers:
                return "hq_max_quality"
            if r_ds.get("is_cosmic") and tiers:
                return "cosmic_collectable"
            if tiers:
                return "collectable_tiers"
            return "hard_threshold"

        hq_rows = [r for r, r_ds in zip(aligned, recipes) if r.get("supported") and _obj_type(r, r_ds) == "hq_max_quality"]
        coll_tiers_rows = [r for r, r_ds in zip(aligned, recipes) if r.get("supported") and _obj_type(r, r_ds) == "collectable_tiers"]
        cosmic_coll_rows = [r for r, r_ds in zip(aligned, recipes) if r.get("supported") and _obj_type(r, r_ds) == "cosmic_collectable"]
        hard_rows = [r for r, r_ds in zip(aligned, recipes) if r.get("supported") and _obj_type(r, r_ds) == "hard_threshold"]
        multi_tier_rows = coll_tiers_rows + cosmic_coll_rows

        stats = {
            "recipes_total": len(recipes),
            "recipes_supported": sup_n,
            "recipes_effective_supported": len(eff_rows),
            "recipes_broken": len(brk_rows),
            "recipes_unsupported": len(uns_rows),
            "support_rate": sup_n / len(recipes) if recipes else 0.0,
            "effective_support_rate": len(eff_rows) / len(recipes) if recipes else 0.0,
            "completion_rate": mean_of(sup_rows, "completion_rate"),
            "in_game_success_rate": mean_of(sup_rows, "in_game_success_rate"),
            "target_success_rate": mean_of(sup_rows, "target_success_rate"),
            "target_success_ci": overall_ci,
            "mean_utility": mean_of(sup_rows, "mean_utility"),
            "any_tier_rate": mean_of(sup_rows, "any_tier_rate"),
            "mean_quality_ratio": mean_of(sup_rows, "mean_quality_ratio"),
            "mean_steps": mean_of(valid_rows if valid_rows else eff_rows, "mean_steps"),
            "expert_supported": len(exp_rows),
            "expert_effective_supported": len(exp_eff_rows),
            "expert_broken": len(exp_brk_rows),
            "expert_total": sum(1 for r in recipes if r["is_expert"]),
            "expert_target_success": mean_of(exp_rows, "target_success_rate"),
            "expert_target_ci": exp_ci,
            "expert_utility": mean_of(exp_rows, "mean_utility"),
            "collectable_supported": len(multi_tier_rows),
            "collectable_total": sum(1 for r_ds in recipes if _obj_type({}, r_ds) in ("collectable_tiers", "cosmic_collectable")),
            "collectable_any_tier": mean_of(multi_tier_rows, "any_tier_rate"),
            "collectable_top_tier": mean_of(multi_tier_rows, "top_tier_rate") if any(r.get("top_tier_rate") is not None for r in multi_tier_rows) else mean_of(multi_tier_rows, "target_success_rate"),
            "collectable_utility": mean_of(multi_tier_rows, "mean_utility"),
            "collectable_mean_tier": mean_of(multi_tier_rows, "mean_tier_reached"),
            "hq_supported": len(hq_rows),
            "hq_total": sum(1 for r_ds in recipes if _obj_type({}, r_ds) == "hq_max_quality"),
            "hq_mean_prob": mean_of(hq_rows, "mean_hq_prob"),
            "coll_tiers_supported": len(coll_tiers_rows),
            "coll_tiers_total": sum(1 for r_ds in recipes if _obj_type({}, r_ds) == "collectable_tiers"),
            "coll_tiers_utility": mean_of(coll_tiers_rows, "mean_utility"),
            "cosmic_coll_supported": len(cosmic_coll_rows),
            "cosmic_coll_total": sum(1 for r_ds in recipes if _obj_type({}, r_ds) == "cosmic_collectable"),
            "cosmic_coll_utility": mean_of(cosmic_coll_rows, "mean_utility"),
            "hard_supported": len(hard_rows),
            "hard_total": sum(1 for r_ds in recipes if _obj_type({}, r_ds) == "hard_threshold"),
            "hard_target_success": mean_of(hard_rows, "target_success_rate"),
            "expert_effective_target_success": mean_of(exp_eff_rows, "target_success_rate"),
            "expert_effective_target_ci": exp_eff_ci,
            "expert_effective_completion": mean_of(exp_eff_rows, "completion_rate"),
            "expert_completion": mean_of(exp_rows, "completion_rate"),
            "expert_quality_ratio": mean_of(exp_rows, "mean_quality_ratio"),
            "expert_mean_steps": mean_of(exp_valid_rows, "mean_steps"),
            "expert_steps_dist": exp_steps_dist,
            "expert_cpu_per_episode_ms": sum(exp_cpu_ep_vals) / len(exp_cpu_ep_vals) if exp_cpu_ep_vals else None,
            "cosmic_supported": len(cosmic_rows),
            "cosmic_total": sum(1 for r in recipes if recipe_zone_key(r) == "7.x 宇宙探索（Cosmic Exploration）"),
            "cosmic_target_success": mean_of(cosmic_rows, "target_success_rate"),
            "aqueduct_supported": len(aque_rows),
            "aqueduct_total": sum(1 for r in recipes if recipe_zone_key(r) == "7.x 损毁的水道高难"),
            "aqueduct_target_success": mean_of(aque_rows, "target_success_rate"),
            "latency_kind": "整宏(ms)" if mode == "macro" else "单步(ms)",
            "cpu_unit": "/宏" if mode == "macro" else "/局",
            "cpu_unit_csv": "ms/宏" if mode == "macro" else "ms/局",
            "mean_latency_ms": sum(lat_vals) / len(lat_vals) if lat_vals else None,
            "max_latency_ms": max(lat_vals) if lat_vals else None,
            "mean_step_ms": mean_of(sup_rows, "step_ms_mean"),
            "mean_prepare_ms": mean_of(sup_rows, "prepare_ms"),
            "mean_episode_wall_ms": mean_of(sup_rows, "episode_wall_ms_mean"),
            "peak_rss_mib_max": max(rss_vals) if rss_vals else None,
            "peak_rss_mib_mean": sum(rss_vals) / len(rss_vals) if rss_vals else None,
            "total_cpu_core_ms": sum(cpu_vals),
            "mean_cpu_core_ms": sum(cpu_vals) / len(cpu_vals) if cpu_vals else None,
            "mean_cpu_per_episode_ms": sum(cpu_ep_vals) / len(cpu_ep_vals) if cpu_ep_vals else None,
            "mean_cpu_amortized_per_episode_ms": sum(cpu_amort_vals) / len(cpu_amort_vals) if cpu_amort_vals else None,
            "max_threads": max((int(r.get("max_threads") or 1) for r in sup_rows), default=0),
            "illegal_count": sum(int(r.get("illegal_count") or 0) for r in sup_rows),
            "timeout_count": sum(int(r.get("timeout_count") or 0) for r in sup_rows),
            "max_steps_hits": sum(int(r.get("max_steps_hits") or 0) for r in sup_rows),
            "expert_max_steps_hits": sum(int(r.get("max_steps_hits") or 0) for r in exp_rows),
            "first_sup_idx": first_sup_idx,
            "last_sup_idx": last_sup_idx,
            "last_sup_patch": last_sup_patch,
            "first_eff_idx": eff_indices[0] if eff_indices else None,
            "last_eff_idx": eff_indices[-1] if eff_indices else None,
            "unsupported_reasons": reasons,
            "broken_reasons": broken_reasons,
            "broken_patches": broken_patches,
            "broken_expansions": broken_exps,
            "max_steps_cap": int(meta.get("max_steps") or 250),
            "episodes_normal": int(meta.get("episodes_normal") or 30),
            "episodes_expert": int(meta.get("episodes_expert") or 200),
            "seed_isolation": str(meta.get("seed_isolation") or "sha256_domain_separated_v2"),
            "orb_model_override": str(meta.get("orb_model_override") or "dataset"),
            "solver_version": str(meta.get("solver_version") or "—"),
        }

        if boot_batch is not None:
            boot_batch.add_mean_ci(
                overall_tgt_vals,
                lambda ci, st=stats: st.__setitem__("target_success_ci", ci),
                single_n=overall_single_n,
            )
            boot_batch.add_mean_ci(
                exp_tgt_vals,
                lambda ci, st=stats: st.__setitem__("expert_target_ci", ci),
                single_n=exp_single_n,
            )
            boot_batch.add_mean_ci(
                exp_eff_tgt_vals,
                lambda ci, st=stats: st.__setitem__("expert_effective_target_ci", ci),
                single_n=exp_eff_single_n,
            )

        solvers.append({
            "id": sid,
            "label": label,
            "short": style["short"],
            "compact": style["compact"],
            "mode": mode,
            "family": style["family"],
            "order": style["order"],
            "color": style["color"],
            "dash": style["dash"],
            "width": style["width"],
            "meta": meta,
            "per_recipe": aligned,
            "stats": stats,
            "zones": zone_stats,
        })

    solvers.sort(key=lambda s: (s["family"], s["order"], s["id"]))
    return solvers


def load_perf_microbench(perf_dir: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load optional 1P exclusive performance & memory microbench JSONs from `perf_dir`."""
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


def apply_perf_microbench_overrides(
    solvers: list[dict[str, Any]],
    perf_records: dict[str, dict[str, Any]],
    perf_meta: dict[str, Any],
) -> dict[str, Any]:
    """Overlay 1P isolated latency & Peak RSS onto matched solvers (scores stay from full JSON)."""
    matched_ids: list[str] = []
    host_slug = str(perf_meta.get("host_slug") or "")
    cpu_model = str(perf_meta.get("cpu_model") or "")
    host_tag = cpu_model or host_slug

    for s in solvers:
        st = s["stats"]
        st["perf_source"] = "full_run"
        st["perf_host_tag"] = ""
        rec = perf_records.get(s["id"])
        if not isinstance(rec, dict):
            continue
        block = rec.get("single")
        if not isinstance(block, dict):
            continue

        overridden = False
        st["raw_mean_latency_ms"] = st.get("mean_latency_ms")
        st["raw_mean_step_ms"] = st.get("mean_step_ms")
        st["raw_peak_rss_mib_max"] = st.get("peak_rss_mib_max")
        st["raw_peak_rss_mib_mean"] = st.get("peak_rss_mib_mean")

        if s["mode"] == "macro":
            lat = block.get("solve_wall_ms_mean")
            if lat is None or float(lat) <= 0:
                lat = block.get("prepare_wall_ms_mean")
            if lat is not None and float(lat) > 0:
                st["mean_latency_ms"] = float(lat)
                st["mean_prepare_ms"] = float(lat)
                overridden = True
        else:
            step_v = block.get("step_ms_mean")
            if step_v is None or float(step_v) <= 0:
                step_v = block.get("runner_mean_step_ms")
            if step_v is None or float(step_v) <= 0:
                step_v = block.get("step_ms_p50")
            if step_v is not None and float(step_v) > 0:
                st["mean_step_ms"] = float(step_v)
                st["mean_latency_ms"] = float(step_v)
                st["perf_step_ms_p50"] = block.get("step_ms_p50")
                st["perf_step_ms_p95"] = block.get("step_ms_p95")
                st["perf_runner_mean_step_ms"] = block.get("runner_mean_step_ms")
                overridden = True

        rss_v = block.get("peak_rss_mib")
        if rss_v is not None and float(rss_v) > 0:
            st["peak_rss_mib_max"] = float(rss_v)
            rss_mean = block.get("peak_rss_mib_mean")
            st["peak_rss_mib_mean"] = float(rss_mean) if (rss_mean is not None and float(rss_mean) > 0) else float(rss_v)
            overridden = True

        if overridden:
            st["perf_source"] = "1p_microbench"
            st["perf_host_tag"] = host_tag
            matched_ids.append(s["id"])

    return {
        "enabled": len(matched_ids) > 0,
        "matched_count": len(matched_ids),
        "total_solvers": len(solvers),
        "matched_ids": matched_ids,
        "host_slug": host_slug,
        "cpu_model": cpu_model,
        "host_tag": host_tag,
    }


def _perf_source_summary(solvers: list[dict[str, Any]]) -> tuple[int, str]:
    hits = [s for s in solvers if s["stats"].get("perf_source") == "1p_microbench"]
    host_tag = next((s["stats"].get("perf_host_tag", "") for s in hits if s["stats"].get("perf_host_tag")), "")
    return (len(hits), host_tag)


def load_waterway_200ep(waterway_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Load 200-episode waterway results grouped by solver_id -> {'dataset': row, 'community': row}."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    if not waterway_dir.exists():
        return out
    for path in sorted(waterway_dir.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[WARN] Skipping unreadable waterway file {path.name}: {e}", file=sys.stderr)
            continue
        meta = raw.get("meta")
        per = raw.get("per_recipe")
        if not meta or not per:
            continue
        sid = meta["solver_id"]
        orb = str(meta.get("orb_model_override") or "").lower()
        if orb not in ("dataset", "community"):
            if path.stem.endswith("__community"):
                orb = "community"
            else:
                orb = "dataset"
        row = next((r for r in per if r.get("id") == WATERWAY_RECIPE_ID), per[0])
        eps = int(row.get("episodes_run") or meta.get("episodes_expert") or 200)
        tgt = float(row.get("target_success_rate") or 0.0)
        raw_ep_vec = row.get("episode_target_success")
        ep_vec: list[int] | None = None
        if isinstance(raw_ep_vec, list) and len(raw_ep_vec) > 0:
            ep_vec = [1 if int(bool(x)) else 0 for x in raw_ep_vec]
            eps = len(ep_vec)
            k_succ = sum(ep_vec)
            tgt = k_succ / eps
        else:
            k_succ = int(round(tgt * eps))
        lo, hi = wilson_ci(tgt, eps)
        out.setdefault(sid, {})[orb] = {
            "solver_id": sid,
            "orb_model": orb,
            "episodes_run": eps,
            "success_count": k_succ,
            "episode_target_success": ep_vec,
            "supported": bool(row.get("supported")),
            "effective_status": row_effective_status(row),
            "target_success_rate": tgt,
            "wilson_lo": lo,
            "wilson_hi": hi,
            "completion_rate": float(row.get("completion_rate") or 0.0),
            "mean_quality_ratio": float(row.get("mean_quality_ratio") or 0.0),
            "mean_steps": float(row.get("mean_steps") or 0.0),
            "max_steps_hits": int(row.get("max_steps_hits") or 0),
            "max_steps_cap": int(meta.get("max_steps") or 250),
        }
    return out


def compute_paired_stats(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    *,
    boot_batch: _BootstrapBatch | None = None,
) -> list[dict[str, Any]]:
    """Compute paired bootstrap 95% CI tests for required core pairs on expert & overall scopes."""
    by_id = {s["id"]: s for s in solvers}
    results: list[dict[str, Any]] = []
    n_exp = sum(1 for r in recipes if r["is_expert"])
    n_all = len(recipes)
    scopes = [
        ("expert", f"高难 ({n_exp} 题)", lambda r_ds: bool(r_ds["is_expert"])),
        ("overall", f"全集 ({n_all} 题)", lambda r_ds: True),
    ]
    for scope_key, scope_label, pred in scopes:
        scope_rows: list[dict[str, Any]] = []
        for id_a, id_b in PAIRED_COMPARE_LIST:
            if id_a not in by_id or id_b not in by_id:
                continue
            sa, sb = by_id[id_a], by_id[id_b]
            va: list[float] = []
            vb: list[float] = []
            for r_ds, ra, rb in zip(recipes, sa["per_recipe"], sb["per_recipe"]):
                if not pred(r_ds):
                    continue
                if ra.get("supported") and rb.get("supported"):
                    va.append(float(ra.get("target_success_rate") or 0.0))
                    vb.append(float(rb.get("target_success_rate") or 0.0))
            base_row = {
                "scope": scope_key,
                "scope_label": scope_label,
                "solver_a_id": id_a,
                "solver_a": sa["short"],
                "solver_b_id": id_b,
                "solver_b": sb["short"],
            }
            if boot_batch is not None:
                boot_batch.add_paired_diff(
                    va, vb, lambda res, r=base_row: r.update(res), b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED
                )
                scope_rows.append(base_row)
            else:
                res = paired_bootstrap_diff(va, vb, b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED)
                scope_rows.append({**base_row, **res})
        if boot_batch is not None:
            boot_batch.add_post_hook(lambda sr=scope_rows: apply_holm_bonferroni(sr))
        else:
            apply_holm_bonferroni(scope_rows)
        results.extend(scope_rows)
    return results


def compute_sensitivity_stats(
    recipes: list[dict[str, Any]],
    main_solvers: list[dict[str, Any]],
    comm_solvers: list[dict[str, Any]],
    *,
    boot_batch: _BootstrapBatch | None = None,
) -> list[dict[str, Any]]:
    """Compare dataset vs community orb model for all overlapping solvers (overall & expert)."""
    comm_by = {s["id"]: s for s in comm_solvers}
    out: list[dict[str, Any]] = []

    def _pack_ov(ov_res: dict[str, Any]) -> dict[str, Any]:
        return {
            "n": ov_res["n_paired"],
            "dataset_pct": ov_res["mean_b_pct"],
            "community_pct": ov_res["mean_a_pct"],
            "delta_pp": ov_res["diff_pp"],
            "ci_lo_pp": ov_res["ci_lo_pp"],
            "ci_hi_pp": ov_res["ci_hi_pp"],
            "significant": ov_res["significant"],
            "verdict": "社区更高（显著）" if (ov_res["ci_lo_pp"] or 0.0) > 1e-9 else ("校准更高（显著）" if (ov_res["ci_hi_pp"] or 0.0) < -1e-9 else "无显著差异"),
        }

    def _pack_ex(ex_res: dict[str, Any]) -> dict[str, Any]:
        return {
            "n": ex_res["n_paired"],
            "dataset_pct": ex_res["mean_b_pct"],
            "community_pct": ex_res["mean_a_pct"],
            "delta_pp": ex_res["diff_pp"],
            "ci_lo_pp": ex_res["ci_lo_pp"],
            "ci_hi_pp": ex_res["ci_hi_pp"],
            "significant": ex_res["significant"],
            "verdict": "无高难覆盖" if ex_res["n_paired"] == 0 else ("社区更高（显著）" if (ex_res["ci_lo_pp"] or 0.0) > 1e-9 else ("校准更高（显著）" if (ex_res["ci_hi_pp"] or 0.0) < -1e-9 else "无显著差异")),
        }

    for s in main_solvers:
        sid = s["id"]
        if sid not in comm_by:
            continue
        sc = comm_by[sid]
        ov_ds, ov_cm = [], []
        ex_ds, ex_cm = [], []
        for r_ds, rm, rc in zip(recipes, s["per_recipe"], sc["per_recipe"]):
            if rm.get("supported") and rc.get("supported"):
                vm = float(rm.get("target_success_rate") or 0.0)
                vc = float(rc.get("target_success_rate") or 0.0)
                ov_ds.append(vm)
                ov_cm.append(vc)
                if r_ds["is_expert"]:
                    ex_ds.append(vm)
                    ex_cm.append(vc)
        entry: dict[str, Any] = {
            "solver_id": sid,
            "short": s["short"],
            "compact": s["compact"],
            "color": s["color"],
            "has_expert": len(ex_ds) > 0,
        }
        if boot_batch is not None:
            boot_batch.add_paired_diff(
                ov_cm, ov_ds, lambda res, e=entry: e.__setitem__("overall", _pack_ov(res)), b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED
            )
            boot_batch.add_paired_diff(
                ex_cm, ex_ds, lambda res, e=entry: e.__setitem__("expert", _pack_ex(res)), b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED
            )
        else:
            entry["overall"] = _pack_ov(paired_bootstrap_diff(ov_cm, ov_ds, b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED))
            entry["expert"] = _pack_ex(paired_bootstrap_diff(ex_cm, ex_ds, b=BOOTSTRAP_B, seed=BOOTSTRAP_SEED))
        out.append(entry)
    return out


def pick_by_ids(solvers: list[dict[str, Any]], ids: list[str]) -> list[dict[str, Any]]:
    by_id = {s["id"]: s for s in solvers}
    return [by_id[i] for i in ids if i in by_id]


def dynamic_patch_ticks(recipes: list[dict[str, Any]], min_gap: int = 3) -> list[int]:
    """Choose clean non-overlapping recipe indices for x-axis patch tick labels."""
    ticks: list[int] = []
    last_patch = None
    last_i = -999
    for i, r in enumerate(recipes):
        p = r["patch"]
        if p != last_patch and (i - last_i >= min_gap or i == 0):
            ticks.append(i)
            last_i = i
        last_patch = p
    if recipes and (not ticks or len(recipes) - 1 - ticks[-1] >= min_gap):
        ticks.append(len(recipes) - 1)
    return ticks


# =============================================================================
# SVG Drawing Engine
# =============================================================================

class SvgCanvas:
    def __init__(self, width: float, height: float, bg: str = C_BG) -> None:
        self.width = width
        self.height = height
        self.defs: list[str] = []
        self.parts: list[str] = []
        self.bg = bg

    def add_def(self, s: str) -> None:
        self.defs.append(s)

    def rect(
        self, x: float, y: float, w: float, h: float, *,
        fill: str = "none", stroke: str = "none", stroke_width: float = 1.0,
        opacity: float | None = None, rx: float = 0.0, dash: str = "",
    ) -> None:
        attrs = [f'x="{x:.2f}"', f'y="{y:.2f}"', f'width="{w:.2f}"', f'height="{h:.2f}"', f'fill="{fill}"']
        if stroke != "none":
            attrs.append(f'stroke="{stroke}"')
            attrs.append(f'stroke-width="{stroke_width:.2f}"')
        if opacity is not None:
            attrs.append(f'fill-opacity="{opacity:.3f}"')
        if rx > 0:
            attrs.append(f'rx="{rx:.2f}"')
        if dash:
            attrs.append(f'stroke-dasharray="{dash}"')
        self.parts.append(f"<rect {' '.join(attrs)}/>")

    def line(
        self, x1: float, y1: float, x2: float, y2: float, *,
        stroke: str = C_GRID, stroke_width: float = 1.0, dash: str = "", opacity: float | None = None,
    ) -> None:
        attrs = [
            f'x1="{x1:.2f}"', f'y1="{y1:.2f}"', f'x2="{x2:.2f}"', f'y2="{y2:.2f}"',
            f'stroke="{stroke}"', f'stroke-width="{stroke_width:.2f}"',
        ]
        if dash:
            attrs.append(f'stroke-dasharray="{dash}"')
        if opacity is not None:
            attrs.append(f'stroke-opacity="{opacity:.3f}"')
        self.parts.append(f"<line {' '.join(attrs)}/>")

    def polyline(
        self, pts: list[tuple[float, float]], *,
        stroke: str, stroke_width: float = 2.4, dash: str = "", opacity: float | None = None,
    ) -> None:
        if len(pts) < 2:
            return
        pstr = " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)
        attrs = [
            f'points="{pstr}"', 'fill="none"', f'stroke="{stroke}"',
            f'stroke-width="{stroke_width:.2f}"', 'stroke-linejoin="round"', 'stroke-linecap="round"',
        ]
        if dash:
            attrs.append(f'stroke-dasharray="{dash}"')
        if opacity is not None:
            attrs.append(f'stroke-opacity="{opacity:.3f}"')
        self.parts.append(f"<polyline {' '.join(attrs)}/>")

    def circle(
        self, cx: float, cy: float, r: float, *,
        fill: str = "none", stroke: str = "none", stroke_width: float = 1.0,
        fill_opacity: float | None = None, dash: str = "",
    ) -> None:
        attrs = [f'cx="{cx:.2f}"', f'cy="{cy:.2f}"', f'r="{r:.2f}"', f'fill="{fill}"']
        if stroke != "none":
            attrs.append(f'stroke="{stroke}"')
            attrs.append(f'stroke-width="{stroke_width:.2f}"')
        if fill_opacity is not None:
            attrs.append(f'fill-opacity="{fill_opacity:.3f}"')
        if dash:
            attrs.append(f'stroke-dasharray="{dash}"')
        self.parts.append(f"<circle {' '.join(attrs)}/>")

    def diamond(
        self, cx: float, cy: float, r: float, *,
        fill: str = "none", stroke: str = "none", stroke_width: float = 1.4,
    ) -> None:
        pts = [(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)]
        self.polygon(pts, fill=fill, stroke=stroke, stroke_width=stroke_width)

    def path(
        self, d: str, *,
        fill: str = "none", stroke: str = "none", stroke_width: float = 1.2,
        dash: str = "", opacity: float | None = None,
    ) -> None:
        attrs = [f'd="{d}"', f'fill="{fill}"']
        if stroke != "none":
            attrs.append(f'stroke="{stroke}"')
            attrs.append(f'stroke-width="{stroke_width:.2f}"')
            attrs.append('stroke-linecap="round"')
            attrs.append('stroke-linejoin="round"')
        if dash:
            attrs.append(f'stroke-dasharray="{dash}"')
        if opacity is not None:
            attrs.append(f'stroke-opacity="{opacity:.3f}"')
        self.parts.append(f"<path {' '.join(attrs)}/>")

    def polygon(
        self, pts: list[tuple[float, float]], *,
        fill: str, stroke: str = "none", stroke_width: float = 1.0,
    ) -> None:
        pstr = " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)
        attrs = [f'points="{pstr}"', f'fill="{fill}"']
        if stroke != "none":
            attrs.append(f'stroke="{stroke}"')
            attrs.append(f'stroke-width="{stroke_width:.2f}"')
        self.parts.append(f"<polygon {' '.join(attrs)}/>")

    def text(
        self, x: float, y: float, content: str, *,
        size: float = 12.0, fill: str = C_TEXT, weight: str = "normal",
        anchor: str = "start", font: str = FONT_SANS, rotate: float | None = None,
    ) -> None:
        attrs = [
            f'x="{x:.2f}"', f'y="{y:.2f}"', f'font-size="{size:.1f}"',
            f'fill="{fill}"', f'font-family="{font}"', f'text-anchor="{anchor}"',
        ]
        if weight != "normal":
            attrs.append(f'font-weight="{weight}"')
        if rotate is not None:
            attrs.append(f'transform="rotate({rotate:.1f} {x:.2f} {y:.2f})"')
        self.parts.append(f"<text {' '.join(attrs)}>{xml_escape(content)}</text>")

    def to_svg(self) -> str:
        header = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.width:.0f}" height="{self.height:.0f}" viewBox="0 0 {self.width:.0f} {self.height:.0f}">',
        ]
        if self.defs:
            header.append("<defs>\n" + "\n".join(self.defs) + "\n</defs>")
        header.append(f'<rect x="0" y="0" width="{self.width:.0f}" height="{self.height:.0f}" fill="{self.bg}"/>')
        return "\n".join(header + self.parts) + "\n</svg>\n"


def _render_svg_to_png(rsvg_bin: str, svg_path: Path, png_path: Path, png_width: int) -> Path:
    subprocess.run([rsvg_bin, "-w", str(png_width), "-o", str(png_path), str(svg_path)], check=True)
    if OXIPNG_BIN:
        try:
            subprocess.run([OXIPNG_BIN, "-o", "2", "--quiet", str(png_path)], check=True)
        except subprocess.CalledProcessError as e:
            print(f"[WARN] oxipng failed on {png_path.name}: {e}", file=sys.stderr)
    elif OPTIPNG_BIN:
        try:
            subprocess.run([OPTIPNG_BIN, "-o2", "-quiet", str(png_path)], check=True)
        except subprocess.CalledProcessError as e:
            print(f"[WARN] optipng failed on {png_path.name}: {e}", file=sys.stderr)
    return png_path


def save_svg_and_png(svg: SvgCanvas, stem: str, out: OutputPaths, png_width: int = 2600) -> tuple[Path, Path]:
    rsvg_bin = check_rsvg_convert()
    out.charts_dir.mkdir(parents=True, exist_ok=True)
    svg_path = out.charts_dir / f"{stem}.svg"
    png_path = out.charts_dir / f"{stem}.png"
    svg_path.write_text(svg.to_svg(), encoding="utf-8")
    if out.png_executor is not None:
        out._png_futures.append(out.png_executor.submit(_render_svg_to_png, rsvg_bin, svg_path, png_path, png_width))
    else:
        _render_svg_to_png(rsvg_bin, svg_path, png_path, png_width)
    return svg_path, png_path


def estimate_text_width(text: str, font_size: float) -> float:
    w = 0.0
    for ch in text:
        if ord(ch) > 127:
            w += 1.05 * font_size
        elif ch in "ilI1.,|:; '":
            w += 0.36 * font_size
        elif ch in "MW@#%":
            w += 0.92 * font_size
        elif "A" <= ch <= "Z":
            w += 0.72 * font_size
        else:
            w += 0.60 * font_size
    return w


def layout_vertical_labels(
    items: list[dict[str, Any]], y_min: float, y_max: float, min_gap: float = 18.0
) -> list[dict[str, Any]]:
    if not items:
        return []
    has_explicit_rank = any("sort_rank" in d for d in items)
    if has_explicit_rank:
        ordered = sorted(
            items,
            key=lambda d: (float(d.get("sort_rank", d["y"])), float(d.get("tie_sort", 0.0)), d["label"]),
        )
    else:
        ordered = sorted(items, key=lambda d: (round(float(d["y"]), 2), float(d.get("tie_sort", 0.0)), d["label"]))

    n = len(ordered)
    eff_gap = min(min_gap, (y_max - y_min) / max(1, n - 1)) if n > 1 else min_gap

    if has_explicit_rank:
        # Isotonic projection (PAVA) with minimum gap: preserves strict sort_rank order while minimizing
        # squared displacement from each curve's right-hand endpoint Y.
        targets = [max(y_min, min(y_max, float(d["y"]))) for d in ordered]
        blocks: list[list[float]] = []  # [sum_z, count]
        for i, t in enumerate(targets):
            z = t - i * eff_gap
            blocks.append([z, 1.0])
            while len(blocks) >= 2 and (blocks[-2][0] / blocks[-2][1]) > (blocks[-1][0] / blocks[-1][1]):
                b2 = blocks.pop()
                blocks[-1][0] += b2[0]
                blocks[-1][1] += b2[1]
        ys = []
        idx = 0
        for s_z, cnt in blocks:
            m_z = s_z / cnt
            for _ in range(int(cnt)):
                ys.append(m_z + idx * eff_gap)
                idx += 1
        # Enforce bounds [y_min, y_max] while preserving strict eff_gap separation
        if ys[-1] > y_max:
            ys[-1] = y_max
        for i in range(n - 2, -1, -1):
            if ys[i + 1] - ys[i] < eff_gap:
                ys[i] = ys[i + 1] - eff_gap
        if ys[0] < y_min:
            ys[0] = y_min
        for i in range(1, n):
            if ys[i] - ys[i - 1] < eff_gap:
                ys[i] = ys[i - 1] + eff_gap
    else:
        ys = [max(y_min, min(y_max, float(d["y"]))) for d in ordered]
        for _ in range(45):
            for i in range(1, n):
                if ys[i] - ys[i - 1] < eff_gap:
                    ys[i] = ys[i - 1] + eff_gap
            if ys[-1] > y_max:
                ys[-1] = y_max
            for i in range(n - 2, -1, -1):
                if ys[i + 1] - ys[i] < eff_gap:
                    ys[i] = ys[i + 1] - eff_gap
            if ys[0] < y_min:
                ys[0] = y_min
                for i in range(1, n):
                    if ys[i] - ys[i - 1] < eff_gap:
                        ys[i] = ys[i - 1] + eff_gap

    out = []
    for d, yp in zip(ordered, ys):
        nd = dict(d)
        nd["y_placed"] = yp
        out.append(nd)
    return out


def draw_right_direct_labels(
    svg: SvgCanvas,
    items: list[dict[str, Any]],
    x_right: float,
    y_min: float,
    y_max: float,
    min_gap: float = 18.5,
    font_size: float = 10.6,
    smooth_bezier: bool = False,
) -> None:
    laid = layout_vertical_labels(items, y_min, y_max, min_gap=min_gap)
    if smooth_bezier:
        x_start = x_right + 4.0
        x_end = x_right + 46.0
        span = x_end - x_start
        # Draw shorter-displacement connectors first, then crossing/longer connectors on top with white halo
        draw_order = sorted(enumerate(laid), key=lambda pair: abs(pair[1]["y_placed"] - pair[1]["y"]))
        for rank_idx, d in draw_order:
            ya = float(d["y"])
            yp = float(d["y_placed"])
            col = d["color"]
            dy = abs(yp - ya)
            # Slightly stagger control points per rank so crossing cubic Beziers stay visually separated
            shift = ((rank_idx % 5) - 2) * 0.055
            cx1 = x_start + span * max(0.28, min(0.70, 0.48 + shift))
            cx2 = x_start + span * max(0.32, min(0.76, 0.56 - shift))
            path_d = f"M {x_start:.2f},{ya:.2f} C {cx1:.2f},{ya:.2f} {cx2:.2f},{yp:.2f} {x_end:.2f},{yp:.2f}"
            if dy > 6.0:
                svg.path(path_d, stroke="#FFFFFF", stroke_width=3.2, opacity=0.92)
            svg.path(path_d, stroke=col, stroke_width=1.4 if dy > 6.0 else 1.2, opacity=0.88 if dy > 6.0 else 0.78)
        for d in laid:
            ya = float(d["y"])
            yp = float(d["y_placed"])
            col = d["color"]
            svg.circle(x_start, ya, 2.5, fill=col, stroke="#FFFFFF", stroke_width=0.7)
            svg.circle(x_end, yp, 2.2, fill=col)
            svg.text(x_end + 6.0, yp + 3.8, d["label"], size=font_size, fill=col, weight="bold")
        return

    for d in laid:
        ya = d["y"]
        yp = d["y_placed"]
        col = d["color"]
        svg.polyline(
            [(x_right + 4.0, ya), (x_right + 12.0, ya), (x_right + 20.0, yp), (x_right + 26.0, yp)],
            stroke=col, stroke_width=1.2, opacity=0.75,
        )
        svg.circle(x_right + 4.0, ya, 2.5, fill=col)
        svg.text(x_right + 30.0, yp + 4.0, d["label"], size=font_size, fill=col, weight="bold")


def chart_legend_name(s: dict[str, Any]) -> str:
    if s["family"] == 4:
        return s["short"].split(" (")[0]
    if s["family"] == 1:
        return s["compact"]
    return s["short"]


def draw_legend_row(
    svg: SvgCanvas,
    solvers: list[dict[str, Any]],
    x0: float,
    y0: float,
    max_x: float,
    font_size: float = 10.4,
    row_h: float = 20.0,
) -> float:
    lx = x0
    ly = y0
    for s in solvers:
        txt = chart_legend_name(s)
        tw = 21.0 + estimate_text_width(txt, font_size) + 12.0
        if lx + tw > max_x and lx > x0:
            lx = x0
            ly += row_h
        svg.line(lx, ly, lx + 18.0, ly, stroke=s["color"], stroke_width=max(2.4, s["width"]), dash=s["dash"])
        if not s["dash"]:
            svg.circle(lx + 9.0, ly, 2.9, fill=s["color"], stroke="#FFFFFF", stroke_width=0.9)
        svg.text(lx + 22.0, ly + 3.8, txt, size=font_size, fill=C_TEXT)
        lx += tw
    return ly + row_h


def draw_node_series(
    svg: SvgCanvas,
    xs: list[float],
    ys: list[float | None],
    *,
    color: str,
    width: float = 2.6,
    dash: str = "",
    dot_r: float = 4.2,
    opacity: float = 0.94,
    mark_cutoff: bool = False,
    broken_flags: list[bool] | None = None,
    marker_x_offsets: dict[int, float] | None = None,
) -> tuple[int | None, float | None, float | None]:
    """Draw milestone-aggregated line with markers, gaps on None, and collision-free broken/cutoff markers."""
    segs: list[list[tuple[int, float, float]]] = []
    cur: list[tuple[int, float, float]] = []
    last_valid: tuple[int, float, float] | None = None
    for i, (x, y) in enumerate(zip(xs, ys)):
        if y is None:
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append((i, x, y))
            last_valid = (i, x, y)
    if cur:
        segs.append(cur)

    offsets = marker_x_offsets or {}
    last_is_broken = bool(last_valid is not None and broken_flags and broken_flags[last_valid[0]])

    for seg in segs:
        if len(seg) >= 2:
            svg.polyline([(x, y) for _, x, y in seg], stroke=color, stroke_width=width, dash=dash, opacity=opacity)
        for i, x, y in seg:
            mx = x + offsets.get(i, 0.0)
            if broken_flags and broken_flags[i]:
                svg.circle(mx, y, 5.4, fill="#FEE2E2", stroke="#991B1B", stroke_width=1.8)
                svg.text(mx, y + 3.2, "B", size=8.4, weight="bold", fill="#991B1B", anchor="middle", font=FONT_MONO)
                continue
            if mark_cutoff and last_valid is not None and i == last_valid[0] and i < len(xs) - 1:
                continue
            svg.circle(mx, y, dot_r, fill=color, stroke="#FFFFFF", stroke_width=1.4)

    # Never double-stamp cutoff X on top of a broken B marker at the same node
    if mark_cutoff and last_valid is not None and last_valid[0] < len(xs) - 1 and not last_is_broken:
        li, lx, ly = last_valid
        mx = lx + offsets.get(li, 0.0)
        svg.circle(mx, ly, 5.8, fill="#FFFFFF", stroke=color, stroke_width=2.1)
        svg.line(mx - 3.0, ly - 3.0, mx + 3.0, ly + 3.0, stroke=color, stroke_width=1.8)
        svg.line(mx - 3.0, ly + 3.0, mx + 3.0, ly - 3.0, stroke=color, stroke_width=1.8)

    if last_valid is None:
        return None, None, None
    li, lx, ly = last_valid
    return li, lx + offsets.get(li, 0.0), ly


def draw_linear_y_axis(
    svg: SvgCanvas, x0: float, y0: float, w: float, h: float,
    ticks: list[float], y_min: float, y_max: float, suffix: str = "%", title: str = "",
) -> None:
    for tv in ticks:
        yy = y0 + h - ((tv - y_min) / (y_max - y_min)) * h
        svg.line(x0, yy, x0 + w, yy, stroke=C_GRID, stroke_width=1.0)
        svg.text(x0 - 10.0, yy + 4.0, f"{tv:.0f}{suffix}", size=10.6, fill=C_SUBTEXT, anchor="end", font=FONT_MONO)
    if title:
        svg.text(x0 - 52.0, y0 + h / 2.0, title, size=11.4, fill=C_TEXT, weight="bold", anchor="middle", rotate=-90)


def draw_log_y_axis(
    svg: SvgCanvas, x0: float, y0: float, w: float, h: float,
    ticks: list[tuple[float, str]], log_min: float, log_max: float, title: str = "",
) -> None:
    for tv, lbl in ticks:
        lv = math.log10(tv)
        if lv < log_min - 1e-6 or lv > log_max + 1e-6:
            continue
        yy = y0 + h - ((lv - log_min) / (log_max - log_min)) * h
        svg.line(x0, yy, x0 + w, yy, stroke=C_GRID, stroke_width=1.0)
        svg.text(x0 - 10.0, yy + 4.0, lbl, size=10.6, fill=C_SUBTEXT, anchor="end", font=FONT_MONO)
    if title:
        svg.text(x0 - 62.0, y0 + h / 2.0, title, size=11.8, fill=C_TEXT, weight="bold", anchor="middle", rotate=-90)


def _seg_intersect(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]) -> bool:
    def ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p3[1] - p1[1]) * (p2[0] - p1[0]) - (p2[1] - p1[1]) * (p3[0] - p1[0])
    d1, d2 = ccw(a, c, d), ccw(b, c, d)
    d3, d4 = ccw(a, b, c), ccw(a, b, d)
    return ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0))


def _seg_intersects_rect(p1: tuple[float, float], p2: tuple[float, float], rect: tuple[float, float, float, float]) -> bool:
    x1, y1, x2, y2 = rect
    if (p1[0] < x1 and p2[0] < x1) or (p1[0] > x2 and p2[0] > x2):
        return False
    if (p1[1] < y1 and p2[1] < y1) or (p1[1] > y2 and p2[1] > y2):
        return False
    # Inside test
    if (x1 <= p1[0] <= x2 and y1 <= p1[1] <= y2) or (x1 <= p2[0] <= x2 and y1 <= p2[1] <= y2):
        return True
    edges = [
        ((x1, y1), (x2, y1)), ((x2, y1), (x2, y2)),
        ((x2, y2), (x1, y2)), ((x1, y2), (x1, y1)),
    ]
    return any(_seg_intersect(p1, p2, e1, e2) for e1, e2 in edges)


def _seg_dist_point(
    p1: tuple[float, float], p2: tuple[float, float], pt: tuple[float, float]
) -> float:
    vx, vy = p2[0] - p1[0], p2[1] - p1[1]
    l2 = vx * vx + vy * vy
    if l2 < 1e-12:
        return math.hypot(pt[0] - p1[0], pt[1] - p1[1])
    t = max(0.0, min(1.0, ((pt[0] - p1[0]) * vx + (pt[1] - p1[1]) * vy) / l2))
    proj_x = p1[0] + t * vx
    proj_y = p1[1] + t * vy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def place_scatter_labels(
    svg: SvgCanvas,
    bubbles: list[dict[str, Any]],
    *,
    px0: float,
    py0: float,
    pw: float,
    ph: float,
    obstacles: list[tuple[float, float, float, float]] | None = None,
    polyline_obstacles: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    font_size: float = 9.0,
) -> None:
    """Collision-free 2D scatter label placement with Pareto-polyline & CI-bar avoidance, dot/leader clearance, and 3-pass refinement."""
    base_obstacles: list[tuple[float, float, float, float]] = list(obstacles or [])
    poly_segs: list[tuple[tuple[float, float], tuple[float, float]]] = list(polyline_obstacles or [])
    pad_box = 6.5
    th = font_size + 7.0

    # Place labels for highest-Y / most crowded top-tier points first
    order = sorted(bubbles, key=lambda b: (-b["ey"], b["cx"]))
    n = len(order)
    boxes: list[tuple[float, float, float, float] | None] = [None] * n
    leaders: list[tuple[tuple[float, float], tuple[float, float]] | None] = [None] * n
    leader_aabbs: list[tuple[float, float, float, float] | None] = [None] * n

    # Precompute compact obstacle tuples & AABBs for fast coarse filtering (100% identical costs)
    poly_segs_aabb: list[tuple[tuple[float, float], tuple[float, float], float, float, float, float]] = [
        (p1, p2, min(p1[0], p2[0]), min(p1[1], p2[1]), max(p1[0], p2[0]), max(p1[1], p2[1]))
        for p1, p2 in poly_segs
    ]
    bubble_geom: list[tuple[dict[str, Any], float, float, float, float, float, float | None, float | None]] = [
        (ob, ob["cx"], ob["cy"], ob["r"], ob["r"] + 7.5, ob["r"] + 4.5, ob.get("y_ci_hi"), ob.get("y_ci_lo"))
        for ob in bubbles
    ]
    _hypot = math.hypot
    _seg_rect = _seg_intersects_rect
    _seg_x = _seg_intersect
    _seg_pt = _seg_dist_point
    min_bx = px0 + 4.0
    max_bx_base = px0 + pw - 4.0
    min_by = py0 + 4.0
    max_by = py0 + ph - th - 4.0

    def build_candidates(b: dict[str, Any], tw: float) -> list[tuple[float, float]]:
        cx, cy, r = b["cx"], b["cy"], b["r"]
        cands: list[tuple[float, float]] = []
        # Above / below own CI bar caps (if present)
        y_hi_bar = b.get("y_ci_hi")
        y_lo_bar = b.get("y_ci_lo")
        if y_hi_bar is not None:
            for ddx in (-tw / 2.0, -tw - 8.0, 8.0, -tw * 0.75, -tw * 0.25):
                cands.append((cx + ddx, y_hi_bar - th - 7.0))
                cands.append((cx + ddx, y_hi_bar - th - 16.0))
        if y_lo_bar is not None:
            for ddx in (-tw / 2.0, -tw - 8.0, 8.0, -tw * 0.75, -tw * 0.25):
                cands.append((cx + ddx, y_lo_bar + 7.0))
                cands.append((cx + ddx, y_lo_bar + 16.0))
        # Cardinal, diagonal, and clean rightward/leftward fan candidates
        for dist in (r + 10.0, r + 22.0, r + 36.0, r + 54.0, r + 76.0, r + 102.0, r + 132.0):
            cands.extend([
                (cx + dist, cy - th / 2.0),
                (cx - dist - tw, cy - th / 2.0),
                (cx + dist, cy - th - 5.0),
                (cx + dist, cy + 5.0),
                (cx - dist - tw, cy - th - 5.0),
                (cx - dist - tw, cy + 5.0),
                (cx + dist * 0.85, cy - dist * 0.65 - th / 2.0),
                (cx - dist * 0.85 - tw, cy - dist * 0.65 - th / 2.0),
                (cx + dist * 0.85, cy + dist * 0.65 - th / 2.0),
                (cx - dist * 0.85 - tw, cy + dist * 0.65 - th / 2.0),
                (cx - tw / 2.0, cy - dist - th),
                (cx - tw / 2.0, cy + dist),
            ])
        # Horizontal fan slots near the point's own Y level (richer reach for crowded clusters)
        for dx in (14.0, 30.0, 50.0, 74.0, 102.0, 136.0, 174.0, 214.0):
            for dy in (-96.0, -72.0, -50.0, -32.0, -16.0, 0.0, 16.0, 32.0, 50.0, 72.0, 96.0):
                cands.append((cx + dx, cy + dy - th / 2.0))
                cands.append((cx - tw - dx, cy + dy - th / 2.0))
        # Vertical stack candidates above/below (helps tight corner clusters stack cleanly)
        for dy in (-118.0, -140.0, -162.0, 118.0, 140.0):
            for ddx in (-tw / 2.0, -tw + 12.0, -12.0, 12.0):
                cands.append((cx + ddx, cy + dy - th / 2.0))
        # Pre-clamp & deduplicate preserving first-seen order (identical clamped box -> identical cost)
        max_bx_i = max_bx_base - tw
        seen: set[tuple[float, float]] = set()
        deduped: list[tuple[float, float]] = []
        for lx, ly in cands:
            bx = min_bx if lx < min_bx else (max_bx_i if lx > max_bx_i else lx)
            by = min_by if ly < min_by else (max_by if ly > max_by else ly)
            pt = (bx, by)
            if pt not in seen:
                seen.add(pt)
                deduped.append(pt)
        return deduped

    def _set_leader(i: int, seg: tuple[tuple[float, float], tuple[float, float]] | None) -> None:
        leaders[i] = seg
        if seg is None:
            leader_aabbs[i] = None
        else:
            p1, p2 = seg
            leader_aabbs[i] = (
                p1[0] if p1[0] < p2[0] else p2[0],
                p1[1] if p1[1] < p2[1] else p2[1],
                p1[0] if p1[0] > p2[0] else p2[0],
                p1[1] if p1[1] > p2[1] else p2[1],
            )

    def eval_candidate(
        idx: int, b: dict[str, Any], tw: float, lx: float, ly: float,
        cost_limit: float = 1e18,
    ) -> tuple[float, tuple[float, float, float, float], tuple[tuple[float, float], tuple[float, float]] | None]:
        cx, cy, r = b["cx"], b["cy"], b["r"]
        max_bx_i = max_bx_base - tw
        bx = min_bx if lx < min_bx else (max_bx_i if lx > max_bx_i else lx)
        by = min_by if ly < min_by else (max_by if ly > max_by else ly)
        bx2 = bx + tw
        by2 = by + th
        box = (bx, by, bx2, by2)

        # Lower bound from pure distance/leader length (all obstacle penalties are >= 0)
        ax = bx if cx < bx else (bx2 if cx > bx2 else cx)
        ay = by if cy < by else (by2 if cy > by2 else cy)
        leader_len = _hypot(ax - cx, ay - cy)
        dist_center = _hypot(0.5 * (bx + bx2) - cx, 0.5 * (by + by2) - cy)
        base_dist_cost = dist_center * 1.15 + leader_len * 1.05 + 0.008 * leader_len * leader_len + abs(0.5 * (by + by2) - cy) * 0.65
        if base_dist_cost >= cost_limit:
            return base_dist_cost, box, None

        cost = 0.0
        bx_pad_lo = bx - pad_box
        bx_pad_hi = bx2 + pad_box
        by_pad_lo = by - pad_box
        by_pad_hi = by2 + pad_box

        # Overlap with fixed obstacles and other placed boxes
        for ob in base_obstacles:
            if bx_pad_hi > ob[0] and ob[2] > bx_pad_lo and by_pad_hi > ob[1] and ob[3] > by_pad_lo:
                ox = (bx2 if bx2 < ob[2] else ob[2]) - (bx if bx > ob[0] else ob[0]) + pad_box
                oy = (by2 if by2 < ob[3] else ob[3]) - (by if by > ob[1] else ob[1]) + pad_box
                if ox > 0.0 and oy > 0.0:
                    cost += 250000.0 + ox * oy * 40.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None
        for j, ob in enumerate(boxes):
            if j == idx or ob is None:
                continue
            if bx_pad_hi > ob[0] and ob[2] > bx_pad_lo and by_pad_hi > ob[1] and ob[3] > by_pad_lo:
                ox = (bx2 if bx2 < ob[2] else ob[2]) - (bx if bx > ob[0] else ob[0]) + pad_box
                oy = (by2 if by2 < ob[3] else ob[3]) - (by if by > ob[1] else ob[1]) + pad_box
                if ox > 0.0 and oy > 0.0:
                    cost += 250000.0 + ox * oy * 40.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None
        bx_m45, by_m45, bx2_p45, by2_p45 = bx - 4.5, by - 4.5, bx2 + 4.5, by2 + 4.5
        box_exp45 = (bx_m45, by_m45, bx2_p45, by2_p45)
        for j, seg in enumerate(leaders):
            if j == idx or seg is None:
                continue
            la = leader_aabbs[j]
            if la is not None and not (la[2] < bx_m45 or la[0] > bx2_p45 or la[3] < by_m45 or la[1] > by2_p45):
                if _seg_rect(seg[0], seg[1], box_exp45):
                    cost += 120000.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None

        # Overlap with bubbles and vertical CI error bars (including own CI bar)
        bx_m55, bx2_p55 = bx - 5.5, bx2 + 5.5
        for _ob, ocx, ocy, _or, r_pad, _r_lpad, y_hi_bar, y_lo_bar in bubble_geom:
            if bx - r_pad < ocx < bx2 + r_pad and by - r_pad < ocy < by2 + r_pad:
                nx = bx if ocx < bx else (bx2 if ocx > bx2 else ocx)
                ny = by if ocy < by else (by2 if ocy > by2 else ocy)
                d = _hypot(nx - ocx, ny - ocy)
                if d < r_pad:
                    cost += 70000.0 + (r_pad - d) * 250.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None
            if y_hi_bar is not None and y_lo_bar is not None:
                if bx_m55 <= ocx <= bx2_p55 and not (by2 < y_hi_bar - 3.5 or by > y_lo_bar + 3.5):
                    cost += 38000.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None

        # Overlap with Pareto frontier polyline segments (padded slightly so capsules stay cleanly off the curve)
        bx_m35, by_m35, bx2_p35, by2_p35 = bx - 3.5, by - 3.5, bx2 + 3.5, by2 + 3.5
        exp_box = (bx_m35, by_m35, bx2_p35, by2_p35)
        for p1, p2, sminx, sminy, smaxx, smaxy in poly_segs_aabb:
            if not (smaxx < bx_m35 or sminx > bx2_p35 or smaxy < by_m35 or sminy > by2_p35):
                if _seg_rect(p1, p2, exp_box):
                    cost += 85000.0
                    if cost + base_dist_cost >= cost_limit:
                        return cost + base_dist_cost, box, None

        # Leader line collision checks
        leader_seg: tuple[tuple[float, float], tuple[float, float]] | None = None
        if leader_len > r + 3.5:
            p_start = (cx, cy)
            p_end = (ax, ay)
            leader_seg = (p_start, p_end)
            l_minx = cx if cx < ax else ax
            l_maxx = ax if cx < ax else cx
            l_miny = cy if cy < ay else ay
            l_maxy = ay if cy < ay else cy
            for ob in base_obstacles:
                if not (l_maxx < ob[0] or l_minx > ob[2] or l_maxy < ob[1] or l_miny > ob[3]):
                    if _seg_rect(p_start, p_end, ob):
                        cost += 60000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None
            for j, ob in enumerate(boxes):
                if j == idx or ob is None:
                    continue
                if not (l_maxx < ob[0] - 4.5 or l_minx > ob[2] + 4.5 or l_maxy < ob[1] - 4.5 or l_miny > ob[3] + 4.5):
                    if _seg_rect(p_start, p_end, (ob[0] - 4.5, ob[1] - 4.5, ob[2] + 4.5, ob[3] + 4.5)):
                        cost += 120000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None
            for j, seg in enumerate(leaders):
                if j == idx or seg is None:
                    continue
                la = leader_aabbs[j]
                if la is not None and not (l_maxx < la[0] or l_minx > la[2] or l_maxy < la[1] or l_miny > la[3]):
                    if _seg_x(p_start, p_end, seg[0], seg[1]):
                        cost += 35000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None
            for p1, p2, sminx, sminy, smaxx, smaxy in poly_segs_aabb:
                if not (l_maxx < sminx or l_minx > smaxx or l_maxy < sminy or l_miny > smaxy):
                    is_endpoint = (_hypot(p1[0] - cx, p1[1] - cy) < 2.0) or (_hypot(p2[0] - cx, p2[1] - cy) < 2.0)
                    if not is_endpoint and _seg_x(p_start, p_end, p1, p2):
                        cost += 24000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None
            lax = ax - cx
            lay = ay - cy
            for ob, ocx, ocy, _or, _r_pad, r_lpad, y_hi_bar, y_lo_bar in bubble_geom:
                if ob is b:
                    continue
                in_circle_aabb = (l_minx - r_lpad < ocx < l_maxx + r_lpad) and (l_miny - r_lpad < ocy < l_maxy + r_lpad)
                in_ci_aabb = (
                    y_hi_bar is not None
                    and y_lo_bar is not None
                    and l_minx <= ocx <= l_maxx
                    and not (l_maxy < y_hi_bar or l_miny > y_lo_bar)
                )
                if not in_circle_aabb and not in_ci_aabb:
                    continue
                moving_toward = (lax * (ocx - cx) + lay * (ocy - cy)) > 0.0
                if in_circle_aabb:
                    if (moving_toward or _hypot(ocx - cx, ocy - cy) >= _or + 5.0) and _seg_pt(p_start, p_end, (ocx, ocy)) < r_lpad:
                        cost += 90000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None
                if in_ci_aabb:
                    if (abs(ocx - cx) >= 4.0 or moving_toward) and _seg_x(p_start, p_end, (ocx, y_hi_bar), (ocx, y_lo_bar)):
                        cost += 28000.0
                        if cost + base_dist_cost >= cost_limit:
                            return cost + base_dist_cost, box, None

        cost += base_dist_cost
        return cost, box, leader_seg

    tws = [estimate_text_width(b["label"], font_size) * 1.05 + 14.0 for b in order]
    all_cands = [build_candidates(order[i], tws[i]) for i in range(n)]

    # Pass 1: greedy placement; Pass 2-3: coordinate-descent refinement
    for _pass in range(3):
        for i, b in enumerate(order):
            best_cost = 1e18
            best_box: tuple[float, float, float, float] | None = None
            best_seg: tuple[tuple[float, float], tuple[float, float]] | None = None
            for lx, ly in all_cands[i]:
                c, bx_cand, seg_cand = eval_candidate(i, b, tws[i], lx, ly, best_cost)
                if c < best_cost:
                    best_cost = c
                    best_box = bx_cand
                    best_seg = seg_cand
            assert best_box is not None
            boxes[i] = best_box
            _set_leader(i, best_seg)

    # Pairwise swap pass: if two nearby labels can swap anchor slots to reduce total cost (e.g. uncross leaders)
    for _swap_round in range(2):
        improved = False
        for i in range(n):
            for j in range(i + 1, n):
                bi_cur = boxes[i]
                bj_cur = boxes[j]
                if bi_cur is None or bj_cur is None:
                    continue
                cur_ci, _, _ = eval_candidate(i, order[i], tws[i], bi_cur[0], bi_cur[1])
                cur_cj, _, _ = eval_candidate(j, order[j], tws[j], bj_cur[0], bj_cur[1])
                cur_tot = cur_ci + cur_cj
                # Try placing i near bj_cur's center and j near bi_cur's center
                saved_bi, saved_bj = boxes[i], boxes[j]
                saved_li, saved_lj = leaders[i], leaders[j]
                boxes[i] = None
                boxes[j] = None
                _set_leader(i, None)
                _set_leader(j, None)
                icx_try = 0.5 * (bj_cur[0] + bj_cur[2]) - tws[i] / 2.0
                icy_try = bj_cur[1]
                jcx_try = 0.5 * (bi_cur[0] + bi_cur[2]) - tws[j] / 2.0
                jcy_try = bi_cur[1]
                new_ci, new_bi, new_li = eval_candidate(i, order[i], tws[i], icx_try, icy_try)
                boxes[i] = new_bi
                _set_leader(i, new_li)
                new_cj, new_bj, new_lj = eval_candidate(j, order[j], tws[j], jcx_try, jcy_try)
                boxes[j] = new_bj
                _set_leader(j, new_lj)
                # Re-evaluate i with j in place for symmetric total
                new_ci2, _, _ = eval_candidate(i, order[i], tws[i], new_bi[0], new_bi[1])
                if new_ci2 + new_cj + 50.0 < cur_tot:
                    improved = True
                else:
                    boxes[i], boxes[j] = saved_bi, saved_bj
                    _set_leader(i, saved_li)
                    _set_leader(j, saved_lj)
        if not improved:
            break
        # One quick polish pass after any swap
        for i, b in enumerate(order):
            best_cost = 1e18
            best_box = None
            best_seg = None
            for lx, ly in all_cands[i]:
                c, bx_cand, seg_cand = eval_candidate(i, b, tws[i], lx, ly, best_cost)
                if c < best_cost:
                    best_cost = c
                    best_box = bx_cand
                    best_seg = seg_cand
            assert best_box is not None
            boxes[i] = best_box
            _set_leader(i, best_seg)

    # Render leaders first, then label pills on top
    for i, b in enumerate(order):
        seg = leaders[i]
        if seg is not None:
            svg.line(seg[0][0], seg[0][1], seg[1][0], seg[1][1], stroke=b["color"], stroke_width=0.95, dash="2,2", opacity=0.78)
    for i, b in enumerate(order):
        box = boxes[i]
        assert box is not None
        bx, by, bx2, by2 = box
        svg.rect(bx, by, bx2 - bx, by2 - by, fill="#FFFFFF", opacity=0.95, stroke=b["color"], stroke_width=0.85, rx=3.0)
        svg.text(bx + 7.0, by + th - 4.5, b["label"], size=font_size, fill=b["color"], weight="bold")


def compute_expansion_spans(recipes: list[dict[str, Any]]) -> list[tuple[str, int, int]]:
    spans: list[tuple[str, int, int]] = []
    start = 0
    cur = recipes[0]["expansion"]
    for i, r in enumerate(recipes):
        if r["expansion"] != cur:
            spans.append((cur, start, i - 1))
            cur = r["expansion"]
            start = i
    spans.append((cur, start, len(recipes) - 1))
    return spans


def fmt_rss_short(mib: float | None) -> str:
    if mib is None:
        return "—"
    if mib >= 1024.0:
        return f"{mib / 1024.0:.2f} GiB"
    return f"{mib:.1f} MiB"


def fmt_ms_short(ms: float | None, suffix: str = "") -> str:
    if ms is None:
        return "—"
    if ms >= 1000.0:
        return f"{ms / 1000.0:.2f}s{suffix}"
    if ms < 1.0:
        return f"{ms:.2f}ms{suffix}"
    if ms < 10.0:
        return f"{ms:.1f}ms{suffix}"
    return f"{ms:.0f}ms{suffix}"


def fmt_ci_pct(ci: tuple[float, float] | None, digits: int = 1) -> str:
    if ci is None:
        return "—"
    return f"[{ci[0] * 100.0:.{digits}f}, {ci[1] * 100.0:.{digits}f}]%"


def fmt_diff_pp(val: float | None) -> str:
    if val is None:
        return "—"
    sign = "+" if val > 0.005 else ""
    return f"{sign}{val:.1f}pp"


def summarize_run_meta(solvers: list[dict[str, Any]]) -> dict[str, Any]:
    caps = sorted({s["stats"]["max_steps_cap"] for s in solvers})
    ep_n = sorted({s["stats"]["episodes_normal"] for s in solvers})
    ep_e = sorted({s["stats"]["episodes_expert"] for s in solvers})
    seeds = sorted({s["stats"]["seed_isolation"] for s in solvers})
    total_hits = sum(s["stats"]["max_steps_hits"] for s in solvers)
    return {
        "max_steps_str": str(caps[0]) if len(caps) == 1 else "/".join(str(x) for x in caps),
        "max_steps": caps[0] if caps else 250,
        "ep_normal_str": str(ep_n[0]) if len(ep_n) == 1 else "/".join(str(x) for x in ep_n),
        "ep_expert_str": str(ep_e[0]) if len(ep_e) == 1 else "/".join(str(x) for x in ep_e),
        "seed_isolation": seeds[0] if seeds else "sha256_domain_separated_v2",
        "total_max_steps_hits": total_hits,
    }


# =============================================================================
# Chart 1: Dual-Track Hero Timeline (34 Normal + 11 Expert, max_steps=250)
# =============================================================================

NORMAL_BUCKETS: list[tuple[str, str, Any]] = [
    ("2.x 常规", "2.0–2.4", lambda r: (not r["is_expert"]) and r["expansion"] == "2.x"),
    ("3.x 常规", "3.0–3.4", lambda r: (not r["is_expert"]) and r["expansion"] == "3.x"),
    ("4.x 常规", "4.0–4.4", lambda r: (not r["is_expert"]) and r["expansion"] == "4.x"),
    ("5.x 常规", "5.0–5.4", lambda r: (not r["is_expert"]) and r["expansion"] == "5.x"),
    ("6.x 常规", "6.0–6.45", lambda r: (not r["is_expert"]) and r["expansion"] == "6.x"),
    ("7.0–7.2 常规", "DT 前半", lambda r: (not r["is_expert"]) and r["expansion"] == "7.x" and r["patch"] in ("7.0", "7.05", "7.1", "7.2")),
    ("7.3–7.55 常规", "DT 后半", lambda r: (not r["is_expert"]) and r["expansion"] == "7.x" and r["patch"] in ("7.3", "7.4", "7.55")),
]

EXPERT_STAGES: list[dict[str, Any]] = [
    {"l1": "5.21–5.41", "l2": "天穹街高难", "tint": "#DBEAFE", "group": "5.x 天穹街", "pred": lambda r: r["is_expert"] and r.get("highlight_zone") == "5.x 天穹街高难"},
    {"l1": "5.51", "l2": "辉煌高难", "tint": "#EDE9FE", "group": "5.51 辉煌", "pred": lambda r: r["is_expert"] and r.get("highlight_zone") == "5.51 辉煌工具高难"},
    {"l1": "6.3–6.51", "l2": "莫雯/水城", "tint": "#FEF3C7", "group": "6.x 莫雯水城", "pred": lambda r: r["is_expert"] and r.get("highlight_zone") == "6.x 莫雯/辉煌工具与水城高难"},
    {"l1": "7.55", "l2": "损毁的水道", "tint": "#FFE4E6", "group": "7.55 水道", "pred": lambda r: r["is_expert"] and r.get("highlight_zone") == "7.x 损毁的水道高难"},
]


def bucket_mean_target(solver: dict[str, Any], recipes: list[dict[str, Any]], pred) -> tuple[float | None, bool]:
    rows = [
        row for row, dr in zip(solver["per_recipe"], recipes)
        if pred(dr) and row.get("supported") and row.get("target_success_rate") is not None
    ]
    if not rows:
        return None, False
    brk_cnt = sum(1 for r in rows if r["_effective_status"] == "broken")
    mostly_broken = brk_cnt > 0 and brk_cnt >= (len(rows) / 2.0)
    return sum(float(r["target_success_rate"]) * 100.0 for r in rows) / len(rows), mostly_broken


def make_piecewise_y_mapper(py: float, ph: float, top_pad: float = 10.0):
    """Piecewise dual-scale Y mapper: [0, 80]% occupies 43% of active height, [80, 100]% occupies 57%."""
    active_h = ph - top_pad
    y_bot = py + ph
    h_low = active_h * 0.43
    h_high = active_h * 0.57

    def y_of(pct: float) -> float:
        p = max(0.0, min(100.0, pct))
        if p <= 80.0:
            return y_bot - (p / 80.0) * h_low
        return y_bot - h_low - ((p - 80.0) / 20.0) * h_high

    return y_of


def draw_piecewise_y_axis(
    svg: SvgCanvas,
    x0: float,
    py: float,
    plot_w: float,
    ph: float,
    y_of,
    title: str,
) -> None:
    ticks = [0, 25, 50, 75, 80, 85, 90, 95, 100]
    accent = {80, 85, 90, 95, 100}
    for tv in ticks:
        yy = y_of(float(tv))
        if tv == 80:
            svg.line(x0, yy, x0 + plot_w, yy, stroke="#64748B", stroke_width=1.25, dash="6,4", opacity=0.88)
        else:
            svg.line(x0, yy, x0 + plot_w, yy, stroke=C_GRID, stroke_width=1.0)
        lbl_col = "#1D4ED8" if tv in accent else C_SUBTEXT
        lbl_w = "bold" if tv in accent else "normal"
        if tv == 80:
            lbl_y = yy - 1.5
            svg.line(x0 - 5.0, yy, x0, yy, stroke="#1D4ED8", stroke_width=1.1)
        elif tv == 75:
            lbl_y = yy + 7.5
            svg.line(x0 - 5.0, yy, x0, yy, stroke="#64748B", stroke_width=1.0)
        else:
            lbl_y = yy + 3.6
        svg.text(x0 - 10.0, lbl_y, f"{tv}%", size=10.0, fill=lbl_col, weight=lbl_w, anchor="end", font=FONT_MONO)

    svg.line(x0, py, x0, py + ph, stroke=C_BORDER, stroke_width=1.15)
    svg.line(x0, py + ph, x0 + plot_w, py + ph, stroke=C_BORDER, stroke_width=1.15)

    # Crisp Y-axis '//' scale-break mark between 80% and 75%
    yb = y_of(80.0)
    y75 = y_of(75.0)
    ym = 0.5 * (yb + y75)
    svg.rect(x0 - 6.0, ym - 4.5, 12.0, 9.0, fill=C_BG)
    svg.line(x0 - 5.5, ym + 0.8, x0 + 5.5, ym - 4.2, stroke="#475569", stroke_width=1.45)
    svg.line(x0 - 5.5, ym + 4.8, x0 + 5.5, ym - 0.2, stroke="#475569", stroke_width=1.45)

    if title:
        svg.text(x0 - 54.0, py + ph / 2.0, title, size=11.0, fill=C_TEXT, weight="bold", anchor="middle", rotate=-90)


def build_fig1_hero(recipes: list[dict[str, Any]], solvers: list[dict[str, Any]], out: OutputPaths) -> None:
    rmeta = summarize_run_meta(solvers)
    n_tot = len(recipes)
    n_exp = sum(1 for r in recipes if r["is_expert"])
    n_nor = n_tot - n_exp

    W, H = 1480.0, 960.0
    svg = SvgCanvas(W, H)

    svg.text(36, 38, "FF14 2.0–7.55 求解器目标达标率：常规配方 vs 高难配方", size=21.0, weight="bold", fill=C_TEXT)
    svg.text(
        36, 61,
        f"共 {n_tot} 道互异配方（{n_nor} 常规 + {n_exp} 高难），统一 {rmeta['ep_normal_str']} 普通 / {rmeta['ep_expert_str']} 高难局、max_steps={rmeta['max_steps_str']}；Y 轴分段双比例（80%–100% 放大），右侧数值为该轨支持配方全集均值",
        size=11.5, fill=C_SUBTEXT,
    )

    x0 = 84.0
    right_margin = 354.0
    plot_w = W - x0 - right_margin

    # --- Track 1: Normal ---
    t1_solvers = pick_by_ids(solvers, [
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-pure-rl",
        "artisan-standard", "raphael-optimal", "craftimizer-step-50ms",
        "bestcraft-dp", "crafty", "advancedtouch", "teamcraft", "fco",
    ])
    svg.text(36, 94, f"上轨：常规与秘籍配方（{n_nor} 道，按 7 个版本段汇总）", size=14.0, weight="bold", fill=C_TEXT)
    leg1_y = draw_legend_row(svg, t1_solvers, x0=36.0, y0=114.0, max_x=W - 32.0, font_size=10.4, row_h=19.0)

    py1 = leg1_y + 10.0
    ph1 = 260.0
    n1 = len(NORMAL_BUCKETS)
    step1 = plot_w / n1
    xs1 = [x0 + (i + 0.5) * step1 for i in range(n1)]
    y1_of = make_piecewise_y_mapper(py1, ph1)

    svg.rect(x0, py1, plot_w, ph1, fill=C_PLOT_BG)
    for i in range(n1):
        if i % 2 == 1:
            svg.rect(x0 + i * step1, py1, step1, ph1, fill="#F1F5F9", opacity=0.50)

    y80_1 = y1_of(80.0)
    svg.rect(x0, py1, plot_w, y80_1 - py1, fill="#EFF6FF", opacity=0.36)
    draw_piecewise_y_axis(svg, x0, py1, plot_w, ph1, y1_of, title="目标达标率（分段双比例）")

    badge_txt = "80%–100% 放大区"
    bw1 = estimate_text_width(badge_txt, 9.2) + 14.0
    bx1 = x0 + plot_w - bw1 - 8.0
    by1 = y80_1 - 22.0
    svg.rect(bx1, by1, bw1, 17.5, fill="#EFF6FF", opacity=0.95, stroke="#93C5FD", stroke_width=0.9, rx=3.5)
    svg.text(bx1 + bw1 / 2.0, by1 + 12.2, badge_txt, size=9.2, fill="#1D4ED8", weight="bold", anchor="middle")

    for i, (l1, l2, pred) in enumerate(NORMAL_BUCKETS):
        cnt = sum(1 for r in recipes if pred(r))
        svg.text(xs1[i], py1 + ph1 + 17.0, f"{l1} ({cnt})", size=10.8, weight="bold", fill=C_TEXT, anchor="middle")
        svg.text(xs1[i], py1 + ph1 + 31.0, l2, size=9.6, fill=C_MUTED, anchor="middle", font=FONT_MONO)

    # Precompute Track 1 series and horizontally stagger colliding B/X markers
    t1_ordered = sorted(t1_solvers, key=lambda x: (-x["family"], -x["order"]))
    t1_series: list[tuple[dict[str, Any], list[float | None], list[bool], list[float | None], bool]] = []
    t1_special_slots: dict[tuple[int, int], list[str]] = {}
    for s in t1_ordered:
        pairs = [bucket_mean_target(s, recipes, pred) for _, _, pred in NORMAL_BUCKETS]
        vals = [p[0] for p in pairs]
        brks = [p[1] for p in pairs]
        ys = [y1_of(v) if v is not None else None for v in vals]
        is_cut = s["family"] == 4
        t1_series.append((s, vals, brks, ys, is_cut))
        valid_idxs = [i for i, y in enumerate(ys) if y is not None]
        last_i = valid_idxs[-1] if valid_idxs else None
        for i in valid_idxs:
            y_val = ys[i]
            assert y_val is not None
            has_special = brks[i] or (is_cut and i == last_i and i < n1 - 1)
            if has_special:
                t1_special_slots.setdefault((i, int(round(y_val / 4.0))), []).append(s["id"])

    t1_x_offsets: dict[str, dict[int, float]] = {}
    for (slot_i, _), sids in t1_special_slots.items():
        if len(sids) > 1:
            k = len(sids)
            for idx_k, sid in enumerate(sids):
                t1_x_offsets.setdefault(sid, {})[slot_i] = (idx_k - 0.5 * (k - 1)) * 16.0

    hero_ids_fig1 = {"sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-sh-det-50ms", "icexiv-puct-20ms", "icexiv-pure-rl"}
    rl1: list[dict[str, Any]] = []
    cut_pts: dict[str, tuple[float, float, str, str]] = {}
    for s, vals, brks, ys, is_cut in t1_series:
        is_hero = s["id"] in hero_ids_fig1
        li, lx, ly = draw_node_series(
            svg, xs1, ys, color=s["color"],
            width=max(2.7, s["width"]) if is_hero else max(1.8, s["width"] - 0.35),
            dash=s["dash"],
            dot_r=4.4 if is_hero else 3.6,
            opacity=0.98 if is_hero else 0.72,
            mark_cutoff=is_cut, broken_flags=brks,
            marker_x_offsets=t1_x_offsets.get(s["id"]),
        )
        if li == n1 - 1 and ly is not None:
            nor_rows = [
                r for r, dr in zip(s["per_recipe"], recipes)
                if (not dr["is_expert"]) and r.get("supported") and r.get("target_success_rate") is not None
            ]
            nor_avg = (
                sum(float(r["target_success_rate"]) * 100.0 for r in nor_rows) / len(nor_rows)
                if nor_rows else 0.0
            )
            nor_brk = sum(
                1 for r, dr in zip(s["per_recipe"], recipes)
                if (not dr["is_expert"]) and r["_effective_status"] == "broken"
            )
            suffix_b = f" [含{nor_brk}失效]" if nor_brk > 0 else ""
            rl1.append({
                "y": ly,
                "sort_rank": -nor_avg,
                "tie_sort": float(s["order"]),
                "label": f"{chart_legend_name(s)} · {nor_avg:.1f}%{suffix_b}",
                "color": "#991B1B" if brks[li] else s["color"],
            })
        elif is_cut and li is not None and lx is not None and ly is not None:
            patch = s["stats"]["last_sup_patch"] or ""
            nm = {"advancedtouch": "AdvTouch", "teamcraft": "Teamcraft", "fco": "FCO"}.get(s["id"], s["short"])
            cut_pts[s["id"]] = (lx, ly, s["color"], f"{nm} 止于 {patch}")
        if s["id"] == "bestcraft-dp" and vals[5] is not None and (brks[5] or vals[5] < 1.0):
            dx5 = t1_x_offsets.get(s["id"], {}).get(5, 0.0)
            cut_pts["bestcraft-lv100"] = (xs1[5] + dx5, y1_of(vals[5]), "#991B1B", "BestCraft 7.x 静默失效 (broken)")

    callout_layout = [
        ("fco", -54.0, 0.14),
        ("teamcraft", -92.0, 0.27),
        ("advancedtouch", 14.0, 0.36),
        ("bestcraft-lv100", -40.0, 0.12),
    ]
    for key, dx, frac_from_bot in callout_layout:
        if key not in cut_pts:
            continue
        cx, cy, col, txt = cut_pts[key]
        tw = estimate_text_width(txt, 9.5) + 12.0
        th = 18.0
        bx = max(x0 + 6.0, min(x0 + plot_w - tw - 6.0, cx + dx))
        by = (py1 + ph1) - frac_from_bot * ph1 - th / 2.0
        anchor_x = max(bx + 4.0, min(bx + tw - 4.0, cx))
        svg.line(cx, cy - 5.5 if cy > by + th else cy + 5.5, anchor_x, by + th if cy > by + th else by, stroke=col, stroke_width=1.1, dash="2,2")
        svg.rect(bx, by, tw, th, fill="#FFFFFF", opacity=0.96, stroke=col, stroke_width=1.0, rx=3.5)
        svg.text(bx + tw / 2.0, by + 12.5, txt, size=9.5, fill=col, weight="bold", anchor="middle")

    draw_right_direct_labels(svg, rl1, x0 + plot_w, py1 + 8.0, py1 + ph1 - 8.0, min_gap=18.5, font_size=10.2, smooth_bezier=True)

    # --- Track 2: Expert (11 recipes, 4 stages) ---
    t2_solvers = pick_by_ids(solvers, [
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-pure-rl",
        "artisan-expert", "raphael-optimal", "craftimizer-step-50ms",
        "ruri-cs-search", "bestcraft-dp", "ffxiv-python-craft",
    ])
    t2_title_y = py1 + ph1 + 64.0
    svg.text(36, t2_title_y, f"下轨：4 大常规高难专家配方（{n_exp} 道，按 4 个版本阶段排布）", size=14.0, weight="bold", fill=C_TEXT)
    leg2_y = draw_legend_row(svg, t2_solvers, x0=36.0, y0=t2_title_y + 20.0, max_x=W - 32.0, font_size=10.4, row_h=19.0)

    py2 = leg2_y + 32.0
    ph2 = 286.0
    n2 = len(EXPERT_STAGES)
    step2 = plot_w / n2
    xs2 = [x0 + (i + 0.5) * step2 for i in range(n2)]
    y2_of = make_piecewise_y_mapper(py2, ph2)

    svg.rect(x0, py2, plot_w, ph2, fill=C_PLOT_BG)
    for i, st in enumerate(EXPERT_STAGES):
        svg.rect(x0 + i * step2, py2, step2, ph2, fill=st["tint"], opacity=0.48)
        if i > 0 and st["group"] != EXPERT_STAGES[i - 1]["group"]:
            svg.line(x0 + i * step2, py2, x0 + i * step2, py2 + ph2, stroke="#94A3B8", stroke_width=1.0, dash="4,3", opacity=0.75)

    top_groups = [
        (0, 0, "5.x 天穹街", "#EFF6FF", "#60A5FA", "#1D4ED8"),
        (1, 1, "5.51 辉煌", "#F5F3FF", "#A78BFA", "#6D28D9"),
        (2, 2, "6.x 莫雯/水城", "#FFFBEB", "#F59E0B", "#B45309"),
        (3, 3, "7.55 水道", "#FFF1F2", "#FB7185", "#BE123C"),
    ]
    for s_i, e_i, glbl, bg, bd, fg in top_groups:
        gx1 = x0 + s_i * step2 + 3.0
        gx2 = x0 + (e_i + 1) * step2 - 3.0
        svg.rect(gx1, py2 - 24.0, gx2 - gx1, 19.0, fill=bg, stroke=bd, stroke_width=1.0, rx=3.5)
        svg.text(0.5 * (gx1 + gx2), py2 - 11.2, glbl, size=10.2, weight="bold", fill=fg, anchor="middle")

    y80_2 = y2_of(80.0)
    svg.rect(x0, py2, plot_w, y80_2 - py2, fill="#FFFFFF", opacity=0.28)
    draw_piecewise_y_axis(svg, x0, py2, plot_w, ph2, y2_of, title="高难达标率（分段双比例）")

    bw2 = estimate_text_width(badge_txt, 9.2) + 14.0
    bx2 = x0 + 10.0
    by2 = y80_2 - 22.0
    svg.rect(bx2, by2, bw2, 17.5, fill="#EFF6FF", opacity=0.95, stroke="#93C5FD", stroke_width=0.9, rx=3.5)
    svg.text(bx2 + bw2 / 2.0, by2 + 12.2, badge_txt, size=9.2, fill="#1D4ED8", weight="bold", anchor="middle")

    for i, st in enumerate(EXPERT_STAGES):
        cnt = sum(1 for r in recipes if st["pred"](r))
        svg.text(xs2[i], py2 + ph2 + 17.0, st["l1"], size=10.4, weight="bold", fill=C_TEXT, anchor="middle", font=FONT_MONO)
        svg.text(xs2[i], py2 + ph2 + 32.0, f"{st['l2']} ({cnt})", size=10.2, fill=C_SUBTEXT, anchor="middle")

    # Precompute Track 2 series and horizontally stagger colliding B/X markers
    t2_ordered = sorted(t2_solvers, key=lambda x: (-x["family"], -x["order"]))
    t2_series: list[tuple[dict[str, Any], list[float | None], list[bool], list[float | None], bool]] = []
    t2_special_slots: dict[tuple[int, int], list[str]] = {}
    for s in t2_ordered:
        pairs = [bucket_mean_target(s, recipes, st["pred"]) for st in EXPERT_STAGES]
        vals = [p[0] for p in pairs]
        brks = [p[1] for p in pairs]
        ys = [y2_of(v) if v is not None else None for v in vals]
        is_cut = (s["id"] == "ffxiv-python-craft")
        t2_series.append((s, vals, brks, ys, is_cut))
        valid_idxs = [i for i, y in enumerate(ys) if y is not None]
        last_i = valid_idxs[-1] if valid_idxs else None
        for i in valid_idxs:
            y_val = ys[i]
            assert y_val is not None
            has_special = brks[i] or (is_cut and i == last_i and i < n2 - 1)
            if has_special:
                t2_special_slots.setdefault((i, int(round(y_val / 4.0))), []).append(s["id"])

    t2_x_offsets: dict[str, dict[int, float]] = {}
    for (slot_i, _), sids in t2_special_slots.items():
        if len(sids) > 1:
            k = len(sids)
            for idx_k, sid in enumerate(sids):
                t2_x_offsets.setdefault(sid, {})[slot_i] = (idx_k - 0.5 * (k - 1)) * 16.0

    rl2: list[dict[str, Any]] = []
    artisan_start: tuple[float, float] | None = None
    pycraft_pt: tuple[float, float] | None = None

    for s, vals, brks, ys, is_cut in t2_series:
        is_hero = s["id"] in hero_ids_fig1
        li, _, ly = draw_node_series(
            svg, xs2, ys, color=s["color"],
            width=max(2.7, s["width"]) if is_hero else max(1.8, s["width"] - 0.3),
            dash=s["dash"],
            dot_r=4.6 if is_hero or s["id"] == "ffxiv-python-craft" else 3.6,
            opacity=0.98 if is_hero else 0.72,
            mark_cutoff=is_cut,
            broken_flags=brks,
            marker_x_offsets=t2_x_offsets.get(s["id"]),
        )
        if s["id"] == "artisan-expert" and ys[2] is not None:
            artisan_start = (xs2[2], ys[2])
        if s["id"] == "ffxiv-python-craft" and ys[0] is not None:
            dx0 = t2_x_offsets.get(s["id"], {}).get(0, 0.0)
            pycraft_pt = (xs2[0] + dx0, ys[0])
        if li == n2 - 1 and ly is not None:
            exp_avg = (s["stats"]["expert_target_success"] or 0.0) * 100.0
            exp_sup = s["stats"]["expert_supported"]
            exp_tot = s["stats"]["expert_total"]
            exp_brk = s["stats"]["expert_broken"]
            cov_tag = f" ({exp_sup}/{exp_tot})" if exp_sup < exp_tot else ""
            suffix_b = " [含失效]" if exp_brk > 0 else ""
            rl2.append({
                "y": ly,
                "sort_rank": -exp_avg,
                "tie_sort": float(s["order"]),
                "label": f"{s['compact']} · {exp_avg:.1f}%{cov_tag}{suffix_b}",
                "color": "#991B1B" if brks[li] else s["color"],
            })

    if artisan_start is not None:
        ax, ay = artisan_start
        txt = "Artisan Expert 仅支持 Lv90+ (6.3 起)"
        tw = estimate_text_width(txt, 9.6) + 12.0
        bx = max(x0 + 6.0, ax - tw - 16.0)
        by = ay - 26.0
        svg.line(ax - 4.0, ay - 2.0, bx + tw, by + 9.0, stroke="#D97706", stroke_width=1.1, dash="2,2")
        svg.rect(bx, by, tw, 18.0, fill="#FFF7ED", opacity=0.96, stroke="#D97706", stroke_width=1.0, rx=3.5)
        svg.text(bx + tw / 2.0, by + 12.6, txt, size=9.6, fill="#B45309", weight="bold", anchor="middle")

    if pycraft_pt is not None:
        px, py = pycraft_pt
        txt = "FFxivPythonCraft 仅硬编码 5.3–5.4"
        tw = estimate_text_width(txt, 9.6) + 12.0
        bx = px + 16.0
        by = (py2 + ph2) - 0.16 * ph2 - 9.0
        svg.polyline([(px, py - 5.5), (px, by + 9.0), (bx, by + 9.0)], stroke="#64748B", stroke_width=1.1, dash="2,2")
        svg.rect(bx, by, tw, 18.0, fill="#F8FAFC", opacity=0.96, stroke="#64748B", stroke_width=1.0, rx=3.5)
        svg.text(bx + tw / 2.0, by + 12.6, txt, size=9.6, fill="#475569", weight="bold", anchor="middle")

    draw_right_direct_labels(svg, rl2, x0 + plot_w, py2 + 8.0, py2 + ph2 - 8.0, min_gap=18.5, font_size=10.0, smooth_bezier=True)

    svg.text(
        36, H - 12.0,
        f"注：上轨 {n_nor} 道常规 + 下轨 {n_exp} 道高难 = 全部 {n_tot} 道互异配方；纵轴 80% 处折断（0%–80% 占 43%，80%–100% 占 57%）；右侧直标严格按该轨全集均值从高到低排序，曲线连至最右版本段节点。",
        size=9.8, fill=C_MUTED,
    )
    save_svg_and_png(svg, "fig1_hero_timeline_target_success", out, png_width=2840)


# =============================================================================
# Chart 2: All 20 Solvers × 56 Recipes Panoramic Strip Matrix (3-State)
# =============================================================================

def strip_cell_color(pct: float) -> str:
    stops = [
        (0.0, (239, 68, 68)),     # #EF4444
        (25.0, (249, 115, 22)),   # #F97316
        (50.0, (245, 158, 11)),   # #F59E0B
        (80.0, (52, 211, 153)),   # #34D399
        (100.0, (5, 150, 105)),   # #059669
    ]
    v = max(0.0, min(100.0, pct))
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= v <= p1:
            t = (v - p0) / (p1 - p0) if p1 > p0 else 0.0
            r = int(round(c0[0] + t * (c1[0] - c0[0])))
            g = int(round(c0[1] + t * (c1[1] - c0[1])))
            b = int(round(c0[2] + t * (c1[2] - c0[2])))
            return f"#{r:02x}{g:02x}{b:02x}"
    return "#059669"


def build_fig2_strip_matrix(recipes: list[dict[str, Any]], solvers: list[dict[str, Any]], out: OutputPaths) -> None:
    n_sol = len(solvers)
    n_rec = len(recipes)
    fam_gaps = len({s["family"] for s in solvers}) - 1

    cell_w = 14.5
    row_h = 27.0
    fam_gap_px = 12.0

    label_x = 34.0
    mat_x0 = 286.0
    mat_w = n_rec * cell_w
    right_x0 = mat_x0 + mat_w + 16.0
    # Right columns: Effective Coverage (84) + Objective Utility (82) + Expert Avg (106) + Peak RSS bar (158)
    W = right_x0 + 444.0
    mat_y0 = 152.0
    body_h = n_sol * row_h + fam_gaps * fam_gap_px
    H = mat_y0 + body_h + 78.0

    svg = SvgCanvas(W, H)
    svg.add_def(
        '<pattern id="unsup-hatch" width="6" height="6" patternTransform="rotate(45 0 0)" patternUnits="userSpaceOnUse">'
        '<rect width="6" height="6" fill="#F1F5F9"/>'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="#CBD5E1" stroke-width="1.2"/>'
        '</pattern>'
    )
    svg.add_def(
        '<pattern id="broken-hatch" width="6" height="6" patternTransform="rotate(-45 0 0)" patternUnits="userSpaceOnUse">'
        '<rect width="6" height="6" fill="#7F1D1D"/>'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="#FCA5A5" stroke-width="1.35" stroke-opacity="0.72"/>'
        '</pattern>'
    )

    svg.text(30, 36, f"全量 {n_sol} 个求解器 × {n_rec} 道配方支持与达标矩阵（2.0 → 7.55）", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        30, 58,
        f"三态区分：彩色格 = 有效支持（按达标率着色）｜ 暗红斜纹 B = 静默失效（broken，如 BestCraft DP 7.x 0 进展宏）｜ 浅灰斜纹 = 明确不支持",
        size=11.8, fill=C_SUBTEXT,
    )

    exp_spans = compute_expansion_spans(recipes)
    exp_y = mat_y0 - 68.0
    for ei, (ename, si, ei_end) in enumerate(exp_spans):
        bx = mat_x0 + si * cell_w
        bw = (ei_end - si + 1) * cell_w
        bg = "#F1F5F9" if ei % 2 == 0 else "#E2E8F0"
        svg.rect(bx + 1.0, exp_y, bw - 2.0, 20.0, fill=bg, rx=3.0)
        svg.text(bx + bw / 2.0, exp_y + 14.0, f"{ename} ({ei_end - si + 1})", size=10.6, weight="bold", fill=C_TEXT, anchor="middle")

    for hz in HIGHLIGHT_ZONES_STYLE:
        idxs = [i for i, r in enumerate(recipes) if r.get("is_expert") and r.get("highlight_zone") == hz["dataset_key"]]
        if not idxs:
            continue
        for i in idxs:
            svg.rect(mat_x0 + i * cell_w + 0.8, mat_y0 - 6.0, cell_w - 1.6, 4.0, fill=hz["tag_border"], rx=1.0)
        sx1 = mat_x0 + idxs[0] * cell_w
        sx2 = mat_x0 + (idxs[-1] + 1) * cell_w
        cx = 0.5 * (sx1 + sx2)
        pw = estimate_text_width(hz["short"], 9.8) + 12.0
        py = mat_y0 - (43.0 if hz["tier"] == 0 else 25.0)
        px = (sx2 - pw) if hz["align"] == "right" else max(mat_x0, min(mat_x0 + mat_w - pw, cx - pw / 2.0))
        svg.rect(px, py, pw, 16.0, fill=hz["tag_bg"], stroke=hz["tag_border"], stroke_width=0.9, rx=3.0)
        svg.text(px + pw / 2.0, py + 11.4, hz["short"], size=9.8, weight="bold", fill=hz["tag_text"], anchor="middle")

    col_cov_x = right_x0 + 42.0
    col_util_x = right_x0 + 124.0
    col_exp_x = right_x0 + 218.0
    col_rss_x = right_x0 + 280.0
    svg.text(label_x, mat_y0 - 12.0, "求解器（按家族分组）", size=11.0, weight="bold", fill=C_SUBTEXT)
    svg.text(col_cov_x, mat_y0 - 12.0, "有效覆盖", size=11.0, weight="bold", fill=C_SUBTEXT, anchor="middle")
    svg.text(col_util_x, mat_y0 - 12.0, "规则得分", size=11.0, weight="bold", fill=C_SUBTEXT, anchor="middle")
    svg.text(col_exp_x, mat_y0 - 12.0, "高难均值", size=11.0, weight="bold", fill=C_SUBTEXT, anchor="middle")
    svg.text(col_rss_x, mat_y0 - 12.0, "峰值内存 RSS（对数条）", size=11.0, weight="bold", fill=C_SUBTEXT)

    fam_color_map = {fid: col for fid, _, _, col in FAMILIES}
    max_rss_all = max((s["stats"]["peak_rss_mib_max"] or 1.0) for s in solvers)
    rss_log_max = math.log10(max(4096.0, max_rss_all * 1.15))
    rss_log_min = math.log10(2.0)

    cur_y = mat_y0
    prev_fam = None
    for s in solvers:
        if prev_fam is not None and s["family"] != prev_fam:
            sep_y = cur_y + fam_gap_px / 2.0
            svg.line(24.0, sep_y, W - 24.0, sep_y, stroke="#CBD5E1", stroke_width=1.2)
            cur_y += fam_gap_px
        prev_fam = s["family"]

        cy = cur_y + row_h / 2.0
        svg.rect(24.0, cur_y + 3.0, 4.0, row_h - 6.0, fill=fam_color_map[s["family"]], rx=1.5)
        svg.circle(label_x + 4.0, cy, 4.0, fill=s["color"])
        svg.text(label_x + 14.0, cy + 4.0, s["short"], size=10.8, fill=C_TEXT, weight="bold" if s["family"] == 1 or s["id"] in ("craftzero-v2-512", "craftzero-v2-0", "sirencraft-2ply") else "normal")

        for ci, row in enumerate(s["per_recipe"]):
            cx = mat_x0 + ci * cell_w
            eff = row["_effective_status"]
            if eff == "unsupported":
                svg.rect(cx + 0.7, cur_y + 2.0, cell_w - 1.4, row_h - 4.0, fill="url(#unsup-hatch)", stroke="#E2E8F0", stroke_width=0.5, rx=2.0)
            elif eff == "broken":
                svg.rect(cx + 0.7, cur_y + 2.0, cell_w - 1.4, row_h - 4.0, fill="url(#broken-hatch)", stroke="#7F1D1D", stroke_width=0.9, rx=2.0)
                svg.text(cx + cell_w / 2.0, cy + 3.4, "B", size=8.8, weight="bold", fill="#FFFFFF", anchor="middle", font=FONT_MONO)
            else:
                pct = (row.get("target_success_rate") or 0.0) * 100.0
                svg.rect(cx + 0.7, cur_y + 2.0, cell_w - 1.4, row_h - 4.0, fill=strip_cell_color(pct), rx=2.0)

        # Effective coverage + broken count
        eff_n = s["stats"]["recipes_effective_supported"]
        brk_n = s["stats"]["recipes_broken"]
        cov_w = 74.0
        cov_x = col_cov_x - cov_w / 2.0
        svg.rect(cov_x, cy - 8.5, cov_w, 17.0, fill="#F1F5F9", rx=3.0)
        if eff_n > 0:
            svg.rect(cov_x, cy - 8.5, cov_w * (eff_n / n_rec), 17.0, fill="#DBEAFE" if eff_n == n_rec else "#E2E8F0", rx=3.0)
        if brk_n > 0:
            brk_w = cov_w * (brk_n / n_rec)
            svg.rect(cov_x + cov_w * (eff_n / n_rec), cy - 8.5, brk_w, 17.0, fill="#FECACA", rx=2.0)
            cov_txt = f"{eff_n}/{n_rec} ({brk_n}B)"
            cov_fg = "#991B1B"
        else:
            cov_txt = f"{eff_n}/{n_rec}"
            cov_fg = C_TEXT if eff_n == n_rec else C_SUBTEXT
        svg.text(col_cov_x, cy + 3.8, cov_txt, size=9.6 if brk_n > 0 else 10.2, weight="bold" if (eff_n == n_rec or brk_n > 0) else "normal", fill=cov_fg, anchor="middle", font=FONT_MONO)

        # Objective Utility (mean_utility over supported recipes)
        mu = s["stats"]["mean_utility"]
        if mu is None:
            svg.text(col_util_x, cy + 4.0, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle", font=FONT_MONO)
        else:
            upct = mu * 100.0
            ubg = strip_cell_color(upct)
            ufg = "#FFFFFF" if (upct >= 85.0 or upct <= 20.0) else "#0F172A"
            is_u_partial = (s["stats"]["recipes_effective_supported"] < n_rec)
            if is_u_partial:
                svg.rect(col_util_x - 31.0, cy - 9.0, 62.0, 18.0, fill=ubg, stroke="#334155", stroke_width=1.0, dash="3,2", rx=3.5)
            else:
                svg.rect(col_util_x - 31.0, cy - 9.0, 62.0, 18.0, fill=ubg, rx=3.5)
            svg.text(col_util_x, cy + 4.0, f"{upct:.1f}%", size=10.0, weight="bold", fill=ufg, anchor="middle", font=FONT_MONO)

        # Expert average (explicitly annotate denominator on partial coverage or broken expert recipes)
        exp_ts = s["stats"]["expert_target_success"]
        exp_sup = s["stats"]["expert_supported"]
        exp_eff = s["stats"]["expert_effective_supported"]
        exp_brk = s["stats"]["expert_broken"]
        exp_tot = s["stats"]["expert_total"]
        if exp_sup == 0 or exp_ts is None:
            svg.text(col_exp_x, cy + 4.0, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle", font=FONT_MONO)
        else:
            epct = exp_ts * 100.0
            bg = strip_cell_color(epct)
            fg = "#FFFFFF" if (epct >= 85.0 or epct <= 20.0) else "#0F172A"
            is_partial = (exp_sup < exp_tot) or (exp_brk > 0)
            if is_partial:
                if exp_sup < exp_tot:
                    exp_txt = f"{epct:.1f}% ({exp_sup}/{exp_tot})"
                else:
                    exp_txt = f"{epct:.1f}% ({exp_eff}/{exp_tot})"
                svg.rect(col_exp_x - 46.0, cy - 9.0, 92.0, 18.0, fill=bg, stroke="#334155", stroke_width=1.0, dash="3,2", rx=3.5)
                svg.text(col_exp_x, cy + 3.8, exp_txt, size=9.0, weight="bold", fill=fg, anchor="middle", font=FONT_MONO)
            else:
                svg.rect(col_exp_x - 30.0, cy - 9.0, 60.0, 18.0, fill=bg, rx=3.5)
                svg.text(col_exp_x, cy + 4.0, f"{epct:.1f}%", size=10.2, weight="bold", fill=fg, anchor="middle", font=FONT_MONO)

        # Peak RSS mini log bar
        rss = s["stats"]["peak_rss_mib_max"]
        if rss is not None and rss > 0:
            bar_max_w = 82.0
            frac = max(0.05, min(1.0, (math.log10(max(2.0, rss)) - rss_log_min) / (rss_log_max - rss_log_min)))
            bar_col = "#DC2626" if rss >= 1024 else ("#F59E0B" if rss >= 128 else "#059669")
            svg.rect(col_rss_x, cy - 5.5, bar_max_w, 11.0, fill="#F1F5F9", rx=2.5)
            svg.rect(col_rss_x, cy - 5.5, bar_max_w * frac, 11.0, fill=bar_col, opacity=0.82, rx=2.5)
            svg.text(col_rss_x + bar_max_w + 7.0, cy + 4.0, fmt_rss_short(rss), size=10.0, fill=C_TEXT, font=FONT_MONO)

        cur_y += row_h

    for ei, (_, si, _) in enumerate(exp_spans):
        if ei > 0:
            vx = mat_x0 + si * cell_w
            svg.line(vx, mat_y0, vx, mat_y0 + body_h, stroke="#0F172A", stroke_width=1.0, opacity=0.30)

    tick_y = mat_y0 + body_h + 15.0
    for ti in dynamic_patch_ticks(recipes, min_gap=3):
        tx = mat_x0 + (ti + 0.5) * cell_w
        svg.text(tx, tick_y, recipes[ti]["patch"], size=9.2, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

    leg_y = mat_y0 + body_h + 36.0
    svg.text(mat_x0, leg_y + 11.0, "色阶与三态：", size=10.4, weight="bold", fill=C_SUBTEXT)
    lx = mat_x0 + 78.0
    for pct, lbl in [(0, "0% (支持未达标)"), (25, "25%"), (50, "50%"), (80, "80%"), (100, "100%")]:
        svg.rect(lx, leg_y, 18.0, 14.0, fill=strip_cell_color(float(pct)), rx=2.5)
        svg.text(lx + 23.0, leg_y + 11.0, lbl, size=10.0, fill=C_TEXT)
        lx += 26.0 + estimate_text_width(lbl, 10.0) + 10.0

    # Broken legend swatch
    svg.rect(lx, leg_y, 20.0, 14.0, fill="url(#broken-hatch)", stroke="#7F1D1D", stroke_width=0.9, rx=2.5)
    svg.text(lx + 10.0, leg_y + 10.6, "B", size=8.6, weight="bold", fill="#FFFFFF", anchor="middle", font=FONT_MONO)
    brk_lbl = "静默失效 (broken)"
    svg.text(lx + 25.0, leg_y + 11.0, brk_lbl, size=10.0, weight="bold", fill="#991B1B")
    lx += 28.0 + estimate_text_width(brk_lbl, 10.0) + 12.0

    svg.rect(lx, leg_y, 20.0, 14.0, fill="url(#unsup-hatch)", stroke="#94A3B8", stroke_width=0.8, rx=2.5)
    svg.text(lx + 25.0, leg_y + 11.0, "不支持 (unsupported)", size=10.0, fill=C_SUBTEXT)

    save_svg_and_png(svg, "fig2_all_solvers_faceted_timeline", out, png_width=2840)


# =============================================================================
# Chart 3: 5 Expert Zones — Completion vs Quality Ratio vs Target Success
# =============================================================================

def build_fig3_expert_triple(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    paired_stats: list[dict[str, Any]],
    out: OutputPaths,
) -> None:
    rmeta = summarize_run_meta(solvers)
    n_exp = sum(1 for r in recipes if r["is_expert"])
    rep = pick_by_ids(solvers, [
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-pure-rl",
        "artisan-expert", "raphael-optimal", "craftimizer-step-50ms", "bestcraft-dp",
    ])
    zones4_meta = [
        ("5.x 天穹街高难", "5.x 天穹街高难", "#EFF6FF", "#60A5FA", "#1D4ED8"),
        ("5.51 辉煌工具高难", "5.51 辉煌高难", "#F5F3FF", "#A78BFA", "#6D28D9"),
        ("6.x 莫雯/辉煌工具与水城高难", "6.x 莫雯/水城高难", "#FFFBEB", "#F59E0B", "#B45309"),
        ("7.x 损毁的水道高难", "7.55 损毁的水道高难", "#FFF1F2", "#FB7185", "#BE123C"),
    ]

    W, H = 1520.0, 900.0
    svg = SvgCanvas(W, H)

    svg.text(32, 36, "四大常规高难区拆解：完工率 vs 平均品质比 vs 最终达标率", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        32, 58,
        f"聚焦全部 {n_exp} 道高难专家配方（max_steps={rmeta['max_steps_str']}，全求解器累计触顶 {rmeta['total_max_steps_hits']} 次）；静态宏与 Craftimizer 在高难常出现「高完工、低品质、零达标」",
        size=11.8, fill=C_SUBTEXT,
    )

    ly = 82.0
    lx = 32.0
    for bf, bs, blbl in [
        ("#93C5FD", "#3B82F6", "上条（浅蓝）：完工率 (%)"),
        ("#FBBF24", "#D97706", "中条（琥珀）：平均品质比 (%)"),
        ("#059669", "#047857", "下条（深绿）：最终目标达标率 (%)"),
    ]:
        svg.rect(lx, ly - 10.0, 22.0, 11.0, fill=bf, stroke=bs, stroke_width=0.9, rx=2.0)
        svg.text(lx + 28.0, ly, blbl, size=10.8, weight="bold", fill=C_TEXT)
        lx += 34.0 + estimate_text_width(blbl, 10.8) + 20.0

    card_w = 474.0
    card_h = 366.0
    gap_x = 17.0
    gap_y = 20.0
    gx0 = 32.0
    gy0 = 104.0

    for zi, (zkey, zname, hbg, hbd, hfg) in enumerate(zones4_meta):
        col = zi % 3
        row = zi // 3
        cx = gx0 + col * (card_w + gap_x)
        cy = gy0 + row * (card_h + gap_y)
        z_cnt = sum(1 for r in recipes if r.get("highlight_zone") == zkey and r["is_expert"])

        svg.rect(cx, cy, card_w, card_h, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
        svg.rect(cx + 1.0, cy + 1.0, card_w - 2.0, 32.0, fill=hbg, rx=7.0)
        svg.line(cx, cy + 33.0, cx + card_w, cy + 33.0, stroke=hbd, stroke_width=1.2)
        svg.text(cx + 14.0, cy + 22.0, f"{zname} ({z_cnt} 道)", size=12.4, weight="bold", fill=hfg)
        svg.text(cx + card_w - 12.0, cy + 21.5, "完 / 品 / 达", size=9.6, fill=hfg, anchor="end", font=FONT_MONO)

        lbl_w = 178.0
        bar_x = cx + lbl_w
        bar_w = 180.0
        val_x = cx + card_w - 10.0
        body_y = cy + 41.0
        row_step = 29.8 if len(rep) >= 9 else 33.5

        for gv in [0, 50, 100]:
            gx = bar_x + (gv / 100.0) * bar_w
            svg.line(gx, body_y - 2.0, gx, body_y + len(rep) * row_step - 4.0, stroke=C_GRID, stroke_width=0.9)
            svg.text(gx, cy + card_h - 9.0, f"{gv}%", size=9.2, fill=C_MUTED, anchor="middle", font=FONT_MONO)

        for si, s in enumerate(rep):
            ry = body_y + si * row_step
            rows = [
                r for r, dr in zip(s["per_recipe"], recipes)
                if dr.get("highlight_zone") == zkey and dr["is_expert"] and r.get("supported")
            ]
            all_broken = bool(rows) and all(r["_effective_status"] == "broken" for r in rows)
            svg.circle(cx + 12.0, ry + 12.5, 3.5, fill=s["color"])
            svg.text(cx + 21.0, ry + 16.0, s["compact"], size=9.4, weight="bold" if s["id"] in ("sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms") else "normal", fill=C_TEXT)

            if not rows:
                svg.rect(bar_x, ry + 3.5, bar_w, 18.0, fill=C_UNSUP_BG, stroke=C_BORDER, stroke_width=0.7, rx=3.0)
                svg.text(bar_x + bar_w / 2.0, ry + 15.6, "不支持（需 Lv90+）", size=9.4, fill=C_UNSUP_TEXT, anchor="middle")
                svg.text(val_x, ry + 16.0, "—", size=10.0, fill=C_UNSUP_TEXT, anchor="end", font=FONT_MONO)
            elif all_broken:
                svg.rect(bar_x, ry + 3.5, bar_w, 18.0, fill="#FEE2E2", stroke="#991B1B", stroke_width=0.9, rx=3.0)
                svg.text(bar_x + bar_w / 2.0, ry + 15.6, "静默失效 broken (0 进展)", size=9.4, weight="bold", fill="#991B1B", anchor="middle")
                svg.text(val_x, ry + 16.0, "broken", size=9.6, weight="bold", fill="#991B1B", anchor="end", font=FONT_MONO)
            else:
                comp = sum(float(r["completion_rate"]) for r in rows) / len(rows) * 100.0
                qual = min(100.0, sum(float(r["mean_quality_ratio"]) for r in rows) / len(rows) * 100.0)
                tgt = sum(float(r["target_success_rate"]) for r in rows) / len(rows) * 100.0

                svg.rect(bar_x, ry + 1.0, bar_w, 23.0, fill="#F8FAFC", rx=2.5)
                svg.rect(bar_x, ry + 2.0, max(1.5 if comp > 0 else 0.0, bar_w * comp / 100.0), 6.0, fill="#93C5FD", rx=1.5)
                svg.rect(bar_x, ry + 9.0, max(1.5 if qual > 0 else 0.0, bar_w * qual / 100.0), 6.0, fill="#FBBF24", rx=1.5)
                tgt_col = "#059669" if tgt >= 50.0 else ("#F97316" if tgt > 0.0 else "#DC2626")
                if tgt > 0.0:
                    svg.rect(bar_x, ry + 16.0, max(2.5, bar_w * tgt / 100.0), 7.0, fill=tgt_col, rx=1.5)

                def _fmt_t3(v: float) -> str:
                    if v >= 99.95:
                        return "100"
                    if v >= 99.0:
                        return f"{v:.1f}"
                    if v <= 0.05:
                        return "0"
                    return f"{v:.0f}"

                svg.text(val_x, ry + 16.0, f"{_fmt_t3(comp)}/{_fmt_t3(qual)}/{_fmt_t3(tgt)}%", size=9.2, weight="bold", fill=tgt_col if tgt == 0 else C_TEXT, anchor="end", font=FONT_MONO)

    # Slots 5-6 (2-column wide): Dynamic Takeaways Card
    kx = gx0 + 1 * (card_w + gap_x)
    ky = gy0 + (card_h + gap_y)
    kw = 2 * card_w + gap_x
    svg.rect(kx, ky, kw, card_h, fill="#F8FAFC", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    svg.text(kx + 18.0, ky + 28.0, f"核心观察（{n_exp} 道常规高难 · max_steps={rmeta['max_steps_str']}）", size=13.2, weight="bold", fill=C_TEXT)
    svg.line(kx + 16.0, ky + 39.0, kx + kw - 16.0, ky + 39.0, stroke=C_BORDER, stroke_width=1.0)

    by_id = {s["id"]: s for s in solvers}
    def aq_triple(sid: str) -> tuple[float, float, float] | None:
        if sid not in by_id:
            return None
        rows = [r for r, dr in zip(by_id[sid]["per_recipe"], recipes) if dr.get("highlight_zone") == "7.x 损毁的水道高难" and r.get("supported")]
        if not rows:
            return None
        return (
            sum(float(r["completion_rate"]) for r in rows) / len(rows) * 100.0,
            sum(float(r["mean_quality_ratio"]) for r in rows) / len(rows) * 100.0,
            sum(float(r["target_success_rate"]) for r in rows) / len(rows) * 100.0,
        )

    def find_pair(scope_key: str, id_a: str, id_b: str) -> dict[str, Any] | None:
        return next(
            (p for p in paired_stats if p["scope"] == scope_key and p["solver_a_id"] == id_a and p["solver_b_id"] == id_b),
            None,
        )

    sh50_cz_exp = find_pair("expert", "icexiv-sh-det-50ms", "craftzero-v2-512")
    sh20_cz_exp = find_pair("expert", "icexiv-sh-det-20ms", "craftzero-v2-512")
    sh50_cz_all = find_pair("overall", "icexiv-sh-det-50ms", "craftzero-v2-512")
    bullets: list[tuple[str, str, list[str]]] = []

    if "craftzero-v2-512" in by_id and "icexiv-sh-det-50ms" in by_id and "icexiv-sh-det-20ms" in by_id and "icexiv-puct-20ms" in by_id:
        cz_s = by_id["craftzero-v2-512"]["stats"]
        sh_s = by_id["icexiv-sh-det-50ms"]["stats"]
        sh2_s = by_id["icexiv-sh-det-20ms"]["stats"]
        ip_s = by_id["icexiv-puct-20ms"]["stats"]
        head_title = "1. 头部高难达标率与内存开销"
        if sh50_cz_all and sh50_cz_all.get("significant_holm"):
            head_title = "1. 头部高难达标率与显著性检验"
        elif sh50_cz_exp and not sh50_cz_exp.get("significant_holm"):
            head_title = "1. 头部高难第一梯队（Holm 校正后统计接近）"
        stat_line = f"全集累计触顶 {rmeta['total_max_steps_hits']} 次。"
        if sh50_cz_exp and sh20_cz_exp and sh50_cz_exp["diff_pp"] is not None:
            stat_line = (
                f"SH-Det 50ms 相对 CraftZero v2 512 高难 {fmt_diff_pp(sh50_cz_exp['diff_pp'])} (p_holm={sh50_cz_exp['p_holm']:.3f})，"
                f"20ms {fmt_diff_pp(sh20_cz_exp['diff_pp'])} (p_holm={sh20_cz_exp['p_holm']:.3f})。"
            )
        sc_b = ""
        if "sirencraft-2ply" in by_id:
            sc_s = by_id["sirencraft-2ply"]["stats"]
            sc_b = f"SirenCraft 2-ply {sc_s['expert_target_success']*100:.1f}%（{fmt_rss_short(sc_s['peak_rss_mib_max'])}）；"
        bullets.append((
            "#059669",
            head_title,
            [
                f"{sc_b}craft-rl-v1-1231 SH-Det 50ms {sh_s['expert_target_success']*100:.1f}% / 20ms {sh2_s['expert_target_success']*100:.1f}%（{fmt_rss_short(sh_s['peak_rss_mib_max'])} / {fmt_rss_short(sh2_s['peak_rss_mib_max'])}）；",
                f"craft-rl-v1-1231 PUCT 20ms {ip_s['expert_target_success']*100:.1f}%（{fmt_rss_short(ip_s['peak_rss_mib_max'])}）；CraftZero v2 512 {cz_s['expert_target_success']*100:.1f}%（{fmt_rss_short(cz_s['peak_rss_mib_max'])}）；",
                stat_line,
            ],
        ))
    ra = aq_triple("raphael-optimal")
    cm = aq_triple("craftimizer-step-50ms")
    if ra and cm:
        bullets.append((
            "#DC2626",
            "2. 静态宏与 Craftimizer 在水道高完工低达标",
            [
                f"Raphael-RS 完工 {ra[0]:.1f}% 但品质仅 {ra[1]:.1f}%，达标 {ra[2]:.1f}%；",
                f"Craftimizer Step 完工 {cm[0]:.1f}%、品质 {cm[1]:.1f}%，达标 {cm[2]:.1f}%。",
            ],
        ))
    if "bestcraft-dp" in by_id:
        bc_s = by_id["bestcraft-dp"]["stats"]
        bullets.append((
            "#991B1B",
            "3. BestCraft DP 7.x Lv100 静默失效",
            [
                f"在 {bc_s['recipes_broken']} 道 7.x 配方上输出 0 进展宏（标记为 broken）；",
                f"全集触顶统计：全 {len(solvers)} 求解器共触顶 {rmeta['total_max_steps_hits']} 次（max_steps={rmeta['max_steps_str']}）。",
            ],
        ))

    if "icexiv-pure-rl" in by_id and "craftzero-v2-512" in by_id:
        pr_s = by_id["icexiv-pure-rl"]["stats"]
        cz_s = by_id["craftzero-v2-512"]["stats"]
        if pr_s["mean_utility"] is not None and cz_s["mean_utility"] is not None:
            bullets.append((
                "#1D4ED8",
                "4. 按品质规则综合得分（mean_utility，详见图 9）",
                [
                    f"craft-rl-v1-1231 Pure RL 全集 {pr_s['mean_utility']*100:.1f}% / 高难 {pr_s['expert_utility']*100:.1f}%，",
                    f"对比 CraftZero v2 512（全集 {cz_s['mean_utility']*100:.1f}% / 高难 {cz_s['expert_utility']*100:.1f}%）。",
                ],
            ))

    ty = ky + 52.0
    for col, head, sublines in bullets:
        svg.rect(kx + 18.0, ty - 9.5, 4.0, 13.0 + 14.2 * len(sublines), fill=col, rx=2.0)
        svg.text(kx + 28.0, ty + 1.5, head, size=10.6, weight="bold", fill=C_TEXT)
        ty += 15.8
        for sl in sublines:
            svg.text(kx + 28.0, ty, sl, size=9.4, fill=C_SUBTEXT)
            ty += 14.2
        ty += 8.0

    svg.text(32, H - 10.0, "注：每张卡片仅统计该区间内 is_expert == true 的高难配方；右侧数字依次为「完工率 / 品质比 / 最终达标率」，7.55 水道另有 200 局高精测试见图 8。", size=10.0, fill=C_MUTED)
    save_svg_and_png(svg, "fig3_completion_and_quality_timeline", out, png_width=2720)


# =============================================================================
# Shared 11-Milestone Backdrop for Fig 4 & Fig 5
# =============================================================================

def draw_11_milestone_backdrop(
    svg: SvgCanvas,
    x0: float,
    y0: float,
    w: float,
    h: float,
    *,
    show_x_labels: bool = True,
) -> list[float]:
    n = len(ZONE_DEFS)
    step = w / n
    xs = [x0 + (i + 0.5) * step for i in range(n)]

    svg.rect(x0, y0, w, h, fill=C_PLOT_BG)
    for i, zd in enumerate(ZONE_DEFS):
        if zd["highlight"] and zd["tint"]:
            svg.rect(x0 + i * step, y0, step, h, fill=zd["tint"], opacity=0.62)
        elif i % 2 == 1:
            svg.rect(x0 + i * step, y0, step, h, fill="#F1F5F9", opacity=0.45)

    svg.line(x0, y0, x0, y0 + h, stroke=C_BORDER, stroke_width=1.1)
    svg.line(x0, y0 + h, x0 + w, y0 + h, stroke=C_BORDER, stroke_width=1.1)

    if show_x_labels:
        for i, zd in enumerate(ZONE_DEFS):
            cx = xs[i]
            svg.line(cx, y0 + h, cx, y0 + h + 5.0, stroke=C_MUTED, stroke_width=1.0)
            is_h = zd["highlight"]
            l1 = f"{zd['line1']}★" if is_h else zd["line1"]
            svg.text(cx, y0 + h + 18.0, l1, size=10.4, weight="bold", fill="#9A3412" if is_h else C_TEXT, anchor="middle", font=FONT_MONO)
            svg.text(cx, y0 + h + 33.0, zd["line2"], size=10.0, weight="bold" if is_h else "normal", fill="#B45309" if is_h else C_SUBTEXT, anchor="middle")
    return xs


# =============================================================================
# Chart 4: 11-Milestone Peak Memory RSS
# =============================================================================

def build_fig4_memory_rss(recipes: list[dict[str, Any]], solvers: list[dict[str, Any]], out: OutputPaths) -> None:
    rep = pick_by_ids(solvers, [
        "craftzero-v2-512", "craftzero-v2-0", "raphael-optimal", "bestcraft-dp", "craftimizer-macro",
        "craftimizer-step-50ms", "sirencraft-2ply", "artisan-expert", "ruri-g1-onnx",
        "icexiv-puct-20ms", "icexiv-pure-rl",
    ])
    rep.sort(key=lambda s: -(s["stats"]["peak_rss_mib_max"] or 0.0))

    W, H = 1440.0, 680.0
    svg = SvgCanvas(W, H)

    by_rep = {s["id"]: s for s in rep}
    cz_rss_s = fmt_rss_short(by_rep["craftzero-v2-512"]["stats"]["peak_rss_mib_max"]) if "craftzero-v2-512" in by_rep else ""
    bc_rss_s = fmt_rss_short(by_rep["bestcraft-dp"]["stats"]["peak_rss_mib_max"]) if "bestcraft-dp" in by_rep else ""
    rss_note = (
        (f"BestCraft DP 峰值 {bc_rss_s}、" if bc_rss_s else "")
        + (f"CraftZero v2 512 零表峰值 {cz_rss_s}，" if cz_rss_s else "")
        + "icexiv craft-rl-v1-1231 系列全程低于 16 MiB"
    )
    perf_hits, perf_host = _perf_source_summary(solvers)
    perf_sub = f"；峰值 RSS 优先取自 1P 独占性能微基准（命中 {perf_hits}/{len(solvers)} 家）" if perf_hits > 0 else ""
    svg.text(36, 38, f"系统资源对比（一）：{len(ZONE_DEFS)} 版本里程碑峰值内存占用 RSS（对数纵轴）", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        36, 60,
        f"按 {len(ZONE_DEFS)} 个版本与高难里程碑取最大峰值 RSS（精选 {len(rep)} 条代表曲线）；{rss_note}{perf_sub}",
        size=12.0, fill=C_SUBTEXT,
    )

    leg_y = draw_legend_row(svg, rep, x0=36.0, y0=86.0, max_x=W - 28.0, font_size=10.2, row_h=20.0)

    x0 = 86.0
    right_margin = 356.0
    plot_w = W - x0 - right_margin
    y0 = leg_y + 18.0
    plot_h = H - y0 - 66.0

    all_rss = [
        s["zones"][zd["key"]]["rss_max"]
        for s in rep for zd in ZONE_DEFS
        if s["zones"][zd["key"]]["rss_max"] is not None
    ]
    max_rss = max(all_rss) if all_rss else 4096.0
    y_max_val = 4096.0
    while y_max_val < max_rss * 1.18:
        y_max_val *= 2.0
    y_min_val = 2.0
    lmin, lmax = math.log10(y_min_val), math.log10(y_max_val)

    def y_of(v: float) -> float:
        return y0 + plot_h - ((math.log10(max(y_min_val, v)) - lmin) / (lmax - lmin)) * plot_h

    xs = draw_11_milestone_backdrop(svg, x0, y0, plot_w, plot_h, show_x_labels=True)
    rss_ticks = [
        (4, "4 MiB"), (16, "16 MiB"), (64, "64 MiB"), (256, "256 MiB"),
        (1024, "1 GiB"), (4096, "4 GiB"), (8192, "8 GiB"), (16384, "16 GiB"),
    ]
    draw_log_y_axis(svg, x0, y0, plot_w, plot_h, rss_ticks, lmin, lmax, title="峰值内存 RSS（对数刻度）")

    y_1g = y_of(1024.0)
    svg.line(x0, y_1g, x0 + plot_w, y_1g, stroke="#DC2626", stroke_width=1.4, dash="6,4", opacity=0.78)
    y_16m = y_of(16.0)
    svg.line(x0, y_16m, x0 + plot_w, y_16m, stroke="#059669", stroke_width=1.3, dash="5,4", opacity=0.75)

    hero_ids_res = {"sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-pure-rl"}
    n = len(ZONE_DEFS)
    rlabels: list[dict[str, Any]] = []
    # Draw background curves first, then hero curves on top for clear visual hierarchy
    ordered_fig4 = sorted(rep, key=lambda s: (1 if s["id"] in hero_ids_res else 0, -(s["stats"]["peak_rss_mib_max"] or 0.0)))
    for s in ordered_fig4:
        is_hero = s["id"] in hero_ids_res
        vals = [s["zones"][zd["key"]]["rss_max"] for zd in ZONE_DEFS]
        ys = [y_of(v) if v is not None else None for v in vals]
        li, _, ly = draw_node_series(
            svg, xs, ys, color=s["color"],
            width=max(2.8, s["width"]) if is_hero else 2.0,
            dash=s["dash"],
            dot_r=4.6 if is_hero else 3.6,
            opacity=0.98 if is_hero else 0.68,
        )
        if li == n - 1 and ly is not None:
            rlabels.append({
                "y": ly,
                "label": f"{chart_legend_name(s)} · 全集峰 {fmt_rss_short(s['stats']['peak_rss_mib_max'])}",
                "color": s["color"],
            })

    svg.rect(x0 + 10.0, y_1g - 20.0, 146.0, 17.5, fill="#FFF1F2", opacity=0.96, stroke="#FCA5A5", stroke_width=1.0, rx=3.5)
    svg.text(x0 + 17.0, y_1g - 7.8, "1 GiB 内存线 (1024 MiB)", size=9.8, fill="#B91C1C", weight="bold")
    svg.rect(x0 + 10.0, y_16m - 20.0, 126.0, 17.5, fill="#ECFDF5", opacity=0.96, stroke="#6EE7B7", stroke_width=1.0, rx=3.5)
    svg.text(x0 + 17.0, y_16m - 7.8, "16 MiB 轻量级线", size=9.8, fill="#047857", weight="bold")

    draw_right_direct_labels(svg, rlabels, x0 + plot_w, y0 + 10.0, y0 + plot_h - 10.0, min_gap=22.0, font_size=10.6)
    perf_foot4 = (
        f" 右侧峰值 RSS 优先来源：1P 独占性能微基准（{perf_host}，命中 {perf_hits}/{len(solvers)} 家）。"
        if perf_hits > 0
        else ""
    )
    svg.text(36, H - 10.0, f"注：带 ★ 彩色底列为 4 大常规高难区间；右侧数值为全集 {len(recipes)} 道配方最高峰值 RSS，静态宏均按单配方独立进程隔离采集。{perf_foot4}", size=10.0, fill=C_MUTED)
    save_svg_and_png(svg, "fig4_memory_rss_timeline", out, png_width=2600)


# =============================================================================
# Chart 5: 11-Milestone Latency & Per-Episode CPU Core-Time
# =============================================================================

def build_fig5_latency_cpu(recipes: list[dict[str, Any]], solvers: list[dict[str, Any]], out: OutputPaths) -> None:
    rep = pick_by_ids(solvers, [
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-pure-rl",
        "artisan-expert", "craftimizer-step-50ms", "ruri-cs-search",
        "raphael-optimal", "bestcraft-dp", "craftimizer-macro",
    ])

    W, H = 1440.0, 880.0
    svg = SvgCanvas(W, H)

    perf_hits5, perf_host5 = _perf_source_summary(solvers)
    perf_sub5 = f"；延迟均值优先取自 1P 独占性能微基准（命中 {perf_hits5}/{len(solvers)} 家）" if perf_hits5 > 0 else ""
    svg.text(36, 38, f"系统资源对比（二）：{len(ZONE_DEFS)} 版本里程碑求解延迟与 CPU 核时（单局 / 单宏）", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        36, 60,
        f"按 {len(ZONE_DEFS)} 个版本与高难里程碑取支持配方均值（精选 {len(rep)} 条代表曲线）；实线=在线单步求解器，虚线=静态宏求解器{perf_sub5}",
        size=12.0, fill=C_SUBTEXT,
    )

    leg_y = draw_legend_row(svg, rep, x0=36.0, y0=86.0, max_x=W - 28.0, font_size=10.2, row_h=20.0)

    x0 = 86.0
    right_margin = 358.0
    plot_w = W - x0 - right_margin
    n = len(ZONE_DEFS)

    py1 = leg_y + 26.0
    ph = 280.0
    gap = 52.0

    lat_vals = [
        s["zones"][zd["key"]]["lat_mean"]
        for s in rep for zd in ZONE_DEFS
        if s["zones"][zd["key"]]["lat_mean"] is not None and s["zones"][zd["key"]]["lat_mean"] > 0
    ]
    lat_max = max(25000.0, (max(lat_vals) * 1.45) if lat_vals else 25000.0)
    lat_min = 0.008
    lmin1, lmax1 = math.log10(lat_min), math.log10(lat_max)

    def y_lat(v: float) -> float:
        return py1 + ph - ((math.log10(max(lat_min, v)) - lmin1) / (lmax1 - lmin1)) * ph

    svg.text(x0, py1 - 10.0, "上：求解延迟 — 在线单步 ms/步（实线） vs 静态整宏 ms/宏（虚线）", size=12.4, weight="bold", fill=C_TEXT)
    xs = draw_11_milestone_backdrop(svg, x0, py1, plot_w, ph, show_x_labels=False)
    lat_ticks = [
        (0.01, "0.01 ms"), (0.1, "0.1 ms"), (1, "1 ms"), (10, "10 ms"),
        (100, "100 ms"), (1000, "1 s"), (10000, "10 s"), (100000, "100 s"),
    ]
    draw_log_y_axis(svg, x0, py1, plot_w, ph, lat_ticks, lmin1, lmax1, title="求解延迟（对数）")

    y_100 = y_lat(100.0)
    svg.line(x0, y_100, x0 + plot_w, y_100, stroke="#0F766E", stroke_width=1.4, dash="6,4", opacity=0.82)
    y_gcd = y_lat(1250.0)
    svg.line(x0, y_gcd, x0 + plot_w, y_gcd, stroke="#BE123C", stroke_width=1.4, dash="6,4", opacity=0.82)

    hero_ids_res = {"sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-pure-rl"}
    ordered_fig5 = sorted(rep, key=lambda x: (1 if x["id"] in hero_ids_res else 0, -x["family"], -x["order"]))
    rl1: list[dict[str, Any]] = []
    for s in ordered_fig5:
        is_hero = s["id"] in hero_ids_res
        vals = [s["zones"][zd["key"]]["lat_mean"] for zd in ZONE_DEFS]
        ys = [y_lat(max(lat_min, v)) if v is not None else None for v in vals]
        dash = "7,3" if s["mode"] == "macro" else ""
        li, _, ly = draw_node_series(
            svg, xs, ys, color=s["color"],
            width=max(2.8, s["width"]) if is_hero else 2.0,
            dash=dash,
            dot_r=4.5 if is_hero else 3.5,
            opacity=0.98 if is_hero else 0.68,
        )
        if li == n - 1 and ly is not None:
            rl1.append({"y": ly, "label": f"{chart_legend_name(s)} · 全集均 {fmt_ms_short(s['stats']['mean_latency_ms'])}", "color": s["color"]})

    svg.rect(x0 + 10.0, y_100 - 19.5, 146.0, 17.0, fill="#F0FDFA", opacity=0.96, stroke="#5EEAD4", stroke_width=0.9, rx=3.5)
    svg.text(x0 + 17.0, y_100 - 7.5, "实时交互参考线 100 ms", size=9.6, fill="#0F766E", weight="bold")
    svg.rect(x0 + 10.0, y_gcd - 19.5, 152.0, 17.0, fill="#FFF1F2", opacity=0.96, stroke="#FDA4AF", stroke_width=0.9, rx=3.5)
    svg.text(x0 + 17.0, y_gcd - 7.5, "单 GCD 参考线 1250 ms", size=9.6, fill="#BE123C", weight="bold")
    draw_right_direct_labels(svg, rl1, x0 + plot_w, py1 + 10.0, py1 + ph - 10.0, min_gap=22.0, font_size=10.5)

    py2 = py1 + ph + gap
    cpu_vals = [
        s["zones"][zd["key"]]["cpu_ep_mean"]
        for s in rep for zd in ZONE_DEFS
        if s["zones"][zd["key"]]["cpu_ep_mean"] is not None and s["zones"][zd["key"]]["cpu_ep_mean"] > 0
    ]
    cpu_max = max(50000.0, (max(cpu_vals) * 1.5) if cpu_vals else 50000.0)
    cpu_min = 0.25
    lmin2, lmax2 = math.log10(cpu_min), math.log10(cpu_max)

    def y_cpu(v: float) -> float:
        return py2 + ph - ((math.log10(max(cpu_min, v)) - lmin2) / (lmax2 - lmin2)) * ph

    svg.text(x0, py2 - 10.0, "下：CPU 核时成本 — 在线单步 ms/局（实线） vs 静态宏单次求宏 ms/宏（虚线）", size=12.0, weight="bold", fill=C_TEXT)
    draw_11_milestone_backdrop(svg, x0, py2, plot_w, ph, show_x_labels=True)
    cpu_ticks = [
        (0.3, "0.3 ms"), (1, "1 ms"), (10, "10 ms"), (100, "100 ms"),
        (1000, "1 s"), (10000, "10 s"), (100000, "100 s"),
    ]
    draw_log_y_axis(svg, x0, py2, plot_w, ph, cpu_ticks, lmin2, lmax2, title="CPU 核时（对数）")

    rl2: list[dict[str, Any]] = []
    ruri_brk_anchor: tuple[float, float] | None = None
    broken_badges_fig5: list[tuple[float, float]] = []
    for s in ordered_fig5:
        is_hero = s["id"] in hero_ids_res
        vals = [s["zones"][zd["key"]]["cpu_ep_mean"] for zd in ZONE_DEFS]
        ys = [y_cpu(max(cpu_min, v)) if v is not None else None for v in vals]
        brks = [
            (s["zones"][zd["key"]]["supported"] > 0 and s["zones"][zd["key"]]["broken"] >= max(1, s["zones"][zd["key"]]["supported"] // 2 + (s["zones"][zd["key"]]["supported"] % 2)))
            for zd in ZONE_DEFS
        ]
        if s["id"] == "ruri-cs-search" and ys[4] is not None and brks[4]:
            ruri_brk_anchor = (xs[4], ys[4])
        for xi_b, yi_b, is_b in zip(xs, ys, brks):
            if is_b and yi_b is not None:
                broken_badges_fig5.append((xi_b, yi_b))
        dash = "7,3" if s["mode"] == "macro" else ("4,3" if any(brks) else "")
        li, _, ly = draw_node_series(
            svg, xs, ys, color=s["color"],
            width=max(2.8, s["width"]) if is_hero else 2.0,
            dash=dash,
            dot_r=4.5 if is_hero else 3.5,
            opacity=0.98 if is_hero else 0.68,
            broken_flags=None,
        )
        if li == n - 1 and ly is not None:
            rl2.append({"y": ly, "label": f"{chart_legend_name(s)} · 全集均 {fmt_ms_short(s['stats']['mean_cpu_per_episode_ms'], s['stats']['cpu_unit'])}", "color": s["color"]})

    # Render broken B badges on top of all series so overlapping dots never occlude them
    for bx_b, by_b in broken_badges_fig5:
        svg.circle(bx_b, by_b, 6.2, fill="#991B1B", stroke="#FFFFFF", stroke_width=1.4)
        svg.text(bx_b, by_b + 3.0, "B", size=8.4, fill="#FFFFFF", weight="bold", anchor="middle", font=FONT_MONO)

    if ruri_brk_anchor is not None:
        rx, ry = ruri_brk_anchor
        note_txt = "标注 B 处为 0 进展失效（broken），非正常求解耗时"
        tw = estimate_text_width(note_txt, 9.4) + 14.0
        bx = max(x0 + 10.0, min(x0 + plot_w - tw - 10.0, rx - 30.0))
        by = y_cpu(15.0) - 9.0
        svg.line(rx, ry + 7.0, max(bx + 12.0, min(bx + tw - 12.0, rx)), by, stroke="#991B1B", stroke_width=1.1, dash="2,2")
        svg.rect(bx, by, tw, 19.0, fill="#FFF1F2", opacity=0.96, stroke="#FCA5A5", stroke_width=1.0, rx=3.5)
        svg.text(bx + tw / 2.0, by + 13.0, note_txt, size=9.4, fill="#991B1B", weight="bold", anchor="middle")

    draw_right_direct_labels(svg, rl2, x0 + plot_w, py2 + 10.0, py2 + ph - 10.0, min_gap=22.0, font_size=10.5)
    perf_foot5 = (
        f" 延迟均值优先来源：1P 独占性能微基准（{perf_host5}，命中 {perf_hits5}/{len(solvers)} 家）。"
        if perf_hits5 > 0
        else ""
    )
    svg.text(36, H - 10.0, f"注：上图右侧为全集均值延迟，下图按求解模式区分单局（/局）与单宏（/宏）CPU 核时并排除 broken 及全超时配方；Artisan Expert 仅覆盖 Lv90+ 高难。{perf_foot5}", size=10.0, fill=C_MUTED)
    save_svg_and_png(svg, "fig5_latency_and_cpu_timeline", out, png_width=2600)


# =============================================================================
# Chart 6: 11-Zone Numeric Heatmap + Expert Target Success (with 95% CI) vs RSS
# =============================================================================

def heatmap_color(pct: float) -> tuple[str, str]:
    stops = [
        (0.0, (254, 226, 226)),
        (25.0, (255, 237, 213)),
        (50.0, (254, 249, 195)),
        (75.0, (209, 250, 229)),
        (90.0, (110, 231, 183)),
        (100.0, (5, 150, 105)),
    ]
    v = max(0.0, min(100.0, pct))
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= v <= p1:
            t = (v - p0) / (p1 - p0) if p1 > p0 else 0.0
            r = int(round(c0[0] + t * (c1[0] - c0[0])))
            g = int(round(c0[1] + t * (c1[1] - c0[1])))
            b = int(round(c0[2] + t * (c1[2] - c0[2])))
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            return f"#{r:02x}{g:02x}{b:02x}", ("#FFFFFF" if lum < 145 else "#0F172A")
    return "#059669", "#FFFFFF"


def load_cosmic_era_bis_summary(
    dp_dir: Path,
    online_dir: Path,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load era_bis (pen_fp_ns_150, standard_live) Cosmic Pass 1 DP & Pass 2 Native v2 summaries."""
    out: dict[str, dict[str, dict[str, Any]]] = {}

    def _agg(per_mission: list[dict[str, Any]], score_key: str) -> dict[str, Any]:
        std_all = [m for m in per_mission if m.get("mission_type") != "score_timed_3stage"]
        timed_all = [m for m in per_mission if m.get("mission_type") == "score_timed_3stage"]
        std_sup = [m for m in std_all if m.get("supported")]
        timed_sup = [m for m in timed_all if m.get("supported")]
        std_gold = (
            sum(float(m.get("gold_rate") or 0.0) * 100.0 for m in std_sup) / len(std_sup)
            if std_sup else None
        )
        timed_score = (
            sum(float(m.get(score_key) or 0.0) for m in timed_sup) / len(timed_sup)
            if timed_sup else None
        )
        return {
            "std_gold_pct": std_gold,
            "std_sup": len(std_sup),
            "std_tot": len(std_all),
            "timed_score": timed_score,
            "timed_sup": len(timed_sup),
            "timed_tot": len(timed_all),
        }

    if dp_dir.exists():
        for p in sorted(dp_dir.glob("*.dp.json")):
            sid = p.name[:-len(".dp.json")]
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                pm = raw["timings"]["standard_live"]["policies"]["dp_optimal"]["per_mission"]
                out.setdefault(sid, {})["dp"] = _agg(pm, "expected_score")
            except Exception as e:
                print(f"[WARN] Skipping cosmic DP file {p.name}: {e}", file=sys.stderr)

    if online_dir.exists():
        for p in sorted(online_dir.glob("*-native-v2.json")):
            sid = p.name[:-len("-native-v2.json")]
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                pm = raw["per_mission"]
                out.setdefault(sid, {})["native"] = _agg(pm, "mean_mission_score")
            except Exception as e:
                print(f"[WARN] Skipping cosmic native file {p.name}: {e}", file=sys.stderr)

    return out


def score_heatmap_color(score: float, max_score: float = 16000.0) -> tuple[str, str]:
    """Cool slate-to-cerulean-to-royal-blue ramp for 3-stage timed cosmic scores (0..16000)."""
    stops = [
        (0.0, (241, 245, 249)),      # #F1F5F9
        (4000.0, (224, 242, 254)),   # #E0F2FE
        (8000.0, (186, 230, 253)),   # #BAE6FD
        (12000.0, (56, 189, 248)),   # #38BDF8
        (14000.0, (2, 132, 199)),    # #0284C7
        (16000.0, (30, 58, 138)),    # #1E3A8A
    ]
    v = max(0.0, min(max_score, score))
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= v <= p1:
            t = (v - p0) / (p1 - p0) if p1 > p0 else 0.0
            r = int(round(c0[0] + t * (c1[0] - c0[0])))
            g = int(round(c0[1] + t * (c1[1] - c0[1])))
            b = int(round(c0[2] + t * (c1[2] - c0[2])))
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            return f"#{r:02x}{g:02x}{b:02x}", ("#FFFFFF" if lum < 145 else "#0F172A")
    return "#1E3A8A", "#FFFFFF"


def build_fig6_zone_heatmap(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    out: OutputPaths,
    cosmic_era_bis: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> None:
    cosmic_map = cosmic_era_bis or {}
    n_rows = len(solvers)
    n_exp = sum(1 for r in recipes if r["is_expert"])
    n_nor = len(recipes) - n_exp
    # 14 single-metric columns: 6 Normal + 4 Expert + 2 Cosmic Gold% + 2 Cosmic 3-Stage Score
    nor_zones = [zd for zd in ZONE_DEFS if not zd["highlight"]]
    exp_zones = [zd for zd in ZONE_DEFS if zd["highlight"]]
    ordered_zones = nor_zones + exp_zones
    n_nor_z = len(nor_zones)
    n_exp_z = len(exp_zones)
    has_cosmic = len(cosmic_map) > 0

    fam_gaps_6 = len({s["family"] for s in solvers}) - 1
    fam_gap_6_px = 9.0
    row_h = 28.0
    hm_body_h = n_rows * row_h + fam_gaps_6 * fam_gap_6_px

    hm_label_w = 250.0
    hm_x0 = 32.0 + hm_label_w
    col_w = 74.0
    cosmic_col_w = 88.0
    group_gap_ne = 10.0
    group_gap_ec = 16.0
    group_gap_ab = 10.0

    sc_w = col_w * len(ordered_zones) + (group_gap_ne if (n_nor_z > 0 and n_exp_z > 0) else 0.0)
    cosmic_w = (group_gap_ec + 2 * cosmic_col_w + group_gap_ab + 2 * cosmic_col_w) if has_cosmic else 0.0
    hm_w = sc_w + cosmic_w
    hm_y0 = 154.0
    W = hm_x0 + hm_w + 32.0
    H = hm_y0 + hm_body_h + 78.0

    def col_x(ci: int) -> float:
        return hm_x0 + ci * col_w + (group_gap_ne if (n_nor_z > 0 and ci >= n_nor_z) else 0.0)

    cosmic_a_x0 = hm_x0 + sc_w + group_gap_ec
    cosmic_b_x0 = cosmic_a_x0 + 2 * cosmic_col_w + group_gap_ab

    svg = SvgCanvas(W, H)
    svg.add_def(
        '<pattern id="hm-broken" width="6" height="6" patternTransform="rotate(-45 0 0)" patternUnits="userSpaceOnUse">'
        '<rect width="6" height="6" fill="#FEE2E2"/>'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="#DC2626" stroke-width="1.0" stroke-opacity="0.35"/>'
        '</pattern>'
    )

    if has_cosmic:
        title = "全量求解器分版本、高难与宇宙探索（era_bis）能力总览热力图"
        subtitle = (
            f"共 14 列严格单指标：左两区（10 列）为 {n_nor + n_exp} 道常规单炉目标达标率；"
            "右两区（4 列）为独立宇宙探索体系 era_bis 档的 7 标准金星率与 3 阶段超难均总分"
        )
    else:
        title = f"分版本与高难区间目标达标率热力图（全量 {n_rows} 个求解器 × {len(ordered_zones)} 分区）"
        subtitle = (
            f"左侧 {n_nor_z} 个常规/秘籍版本段（{n_nor} 道），右侧 {n_exp_z} 个专家高难区（{n_exp} 道）；灰底 — 为不支持，红斜纹 B 为 0 进展静默失效"
        )
    svg.text(32, 36, title, size=20.0, weight="bold", fill=C_TEXT)
    svg.text(32, 58, subtitle, size=11.3, fill=C_SUBTEXT)

    # Top grouping banners: 4 strictly disjoint banners
    if n_nor_z > 0:
        gx1 = col_x(0) + 1.5
        gx2 = col_x(n_nor_z - 1) + col_w - 1.5
        svg.rect(gx1, hm_y0 - 62.0, gx2 - gx1, 21.0, fill="#F1F5F9", stroke="#CBD5E1", stroke_width=0.9, rx=3.5)
        svg.text(0.5 * (gx1 + gx2), hm_y0 - 47.8, f"常规与秘籍配方（{n_nor} 道 · {n_nor_z} 个版本段）", size=10.4, weight="bold", fill=C_TEXT, anchor="middle")
    if n_exp_z > 0:
        gx1 = col_x(n_nor_z) + 1.5
        gx2 = col_x(len(ordered_zones) - 1) + col_w - 1.5
        svg.rect(gx1, hm_y0 - 62.0, gx2 - gx1, 21.0, fill="#FFF7ED", stroke="#FDBA74", stroke_width=0.9, rx=3.5)
        svg.text(0.5 * (gx1 + gx2), hm_y0 - 47.8, f"专家高难配方（{n_exp} 道 · {n_exp_z} 个高难区）", size=10.4, weight="bold", fill="#9A3412", anchor="middle")
    if has_cosmic:
        ga1 = cosmic_a_x0 + 1.5
        ga2 = cosmic_a_x0 + 2 * cosmic_col_w - 1.5
        svg.rect(ga1, hm_y0 - 62.0, ga2 - ga1, 21.0, fill="#ECFDF5", stroke="#6EE7B7", stroke_width=0.95, rx=3.5)
        svg.text(0.5 * (ga1 + ga2), hm_y0 - 47.8, "宇宙 · 7标准金星率 (era_bis)", size=9.8, weight="bold", fill="#065F46", anchor="middle")

        gb1 = cosmic_b_x0 + 1.5
        gb2 = cosmic_b_x0 + 2 * cosmic_col_w - 1.5
        svg.rect(gb1, hm_y0 - 62.0, gb2 - gb1, 21.0, fill="#EFF6FF", stroke="#93C5FD", stroke_width=0.95, rx=3.5)
        svg.text(0.5 * (gb1 + gb2), hm_y0 - 47.8, "宇宙 · 3超难均总分 (era_bis)", size=9.8, weight="bold", fill="#1E40AF", anchor="middle")

    svg.text(32.0, hm_y0 - 12.0, "求解器（按家族分组）", size=11.0, weight="bold", fill=C_SUBTEXT)

    for ci, zd in enumerate(ordered_zones):
        x_col = col_x(ci)
        cx = x_col + col_w / 2.0
        cnt = sum(1 for r in recipes if recipe_zone_key(r) == zd["key"])
        if zd["highlight"]:
            svg.rect(x_col + 1.5, hm_y0 - 35.0, col_w - 3.0, 29.0, fill="#FFF7ED", stroke="#FDBA74", stroke_width=0.8, rx=3.0)
        svg.text(cx, hm_y0 - 21.5, zd["line1"], size=9.8, weight="bold", fill="#9A3412" if zd["highlight"] else C_TEXT, anchor="middle", font=FONT_MONO)
        svg.text(cx, hm_y0 - 9.5, f"{zd['line2']} ({cnt})", size=8.8, fill="#B45309" if zd["highlight"] else C_SUBTEXT, anchor="middle")

    if has_cosmic:
        for k_i, (cl1, cl2) in enumerate([("理论最优", "(DP)"), ("原生调度", "(v2)")]):
            xa = cosmic_a_x0 + k_i * cosmic_col_w
            cxa = xa + cosmic_col_w / 2.0
            svg.rect(xa + 1.5, hm_y0 - 35.0, cosmic_col_w - 3.0, 29.0, fill="#ECFDF5", stroke="#6EE7B7", stroke_width=0.8, rx=3.0)
            svg.text(cxa, hm_y0 - 21.5, cl1, size=9.6, weight="bold", fill="#065F46", anchor="middle")
            svg.text(cxa, hm_y0 - 9.5, cl2, size=8.8, fill="#047857", anchor="middle", font=FONT_MONO)

            xb = cosmic_b_x0 + k_i * cosmic_col_w
            cxb = xb + cosmic_col_w / 2.0
            svg.rect(xb + 1.5, hm_y0 - 35.0, cosmic_col_w - 3.0, 29.0, fill="#EFF6FF", stroke="#93C5FD", stroke_width=0.8, rx=3.0)
            svg.text(cxb, hm_y0 - 21.5, cl1, size=9.6, weight="bold", fill="#1E40AF", anchor="middle")
            svg.text(cxb, hm_y0 - 9.5, cl2, size=8.8, fill="#2563EB", anchor="middle", font=FONT_MONO)

    fam_color_map = {fid: col for fid, _, _, col in FAMILIES}
    prev_fam = None
    cur_ry = hm_y0
    for s in solvers:
        if prev_fam is not None and s["family"] != prev_fam:
            sep_y = cur_ry + fam_gap_6_px / 2.0
            svg.line(26.0, sep_y, hm_x0 + hm_w, sep_y, stroke="#94A3B8", stroke_width=1.15)
            cur_ry += fam_gap_6_px
        prev_fam = s["family"]
        ry = cur_ry

        svg.rect(26.0, ry + 3.0, 3.8, row_h - 6.0, fill=fam_color_map[s["family"]], rx=1.5)
        svg.circle(40.0, ry + row_h / 2.0, 4.0, fill=s["color"])
        svg.text(51.0, ry + row_h / 2.0 + 3.8, s["short"], size=10.4, fill=C_TEXT, weight="bold" if (s["family"] == 1 or s["id"] in ("craftzero-v2-512", "craftzero-v2-0", "sirencraft-2ply")) else "normal")

        for ci, zd in enumerate(ordered_zones):
            cx = col_x(ci)
            zs = s["zones"][zd["key"]]
            if zs["supported"] == 0 or zs["target_success"] is None:
                svg.rect(cx + 1.5, ry + 1.5, col_w - 3.0, row_h - 3.0, fill=C_UNSUP_BG, rx=3.0)
                svg.text(cx + col_w / 2.0, ry + row_h / 2.0 + 3.8, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle")
            elif zs["broken"] == zs["supported"]:
                svg.rect(cx + 1.5, ry + 1.5, col_w - 3.0, row_h - 3.0, fill="url(#hm-broken)", stroke="#991B1B", stroke_width=0.85, rx=3.0)
                if zs["supported"] < zs["total"]:
                    svg.text(cx + col_w / 2.0, ry + row_h / 2.0 - 0.5, "失效 B", size=8.8, fill="#991B1B", weight="bold", anchor="middle")
                    svg.text(cx + col_w / 2.0, ry + row_h - 3.2, f"({zs['supported']}/{zs['total']})", size=7.6, fill="#991B1B", anchor="middle", font=FONT_MONO)
                else:
                    svg.text(cx + col_w / 2.0, ry + row_h / 2.0 + 3.8, "失效 B", size=9.4, fill="#991B1B", weight="bold", anchor="middle")
            else:
                pct = zs["target_success"] * 100.0
                bg, fg = heatmap_color(pct)
                svg.rect(cx + 1.5, ry + 1.5, col_w - 3.0, row_h - 3.0, fill=bg, rx=3.0)
                partial = zs["supported"] < zs["total"] or zs["broken"] > 0
                val_txt = f"{pct:.1f}%"
                if partial:
                    if zs["broken"] > 0 and zs["supported"] < zs["total"]:
                        sub_txt = f"{zs['supported']}/{zs['total']}·{zs['broken']}B"
                    elif zs["broken"] > 0:
                        sub_txt = f"{zs['broken']}B"
                    else:
                        sub_txt = f"{zs['supported']}/{zs['total']}"
                    svg.text(cx + col_w / 2.0, ry + row_h / 2.0 - 0.5, val_txt, size=9.4, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)
                    svg.text(cx + col_w / 2.0, ry + row_h - 3.2, sub_txt, size=7.4, fill=fg, anchor="middle", font=FONT_MONO)
                else:
                    svg.text(cx + col_w / 2.0, ry + row_h / 2.0 + 3.8, val_txt, size=9.8, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)

        if has_cosmic:
            s_cos = cosmic_map.get(s["id"], {})
            # Group A (Cols 11-12): 7 Standard Mission Gold Rate (%)
            for k_i, c_key in enumerate(("dp", "native")):
                cx = cosmic_a_x0 + k_i * cosmic_col_w
                entry = s_cos.get(c_key)
                if not entry or entry.get("std_gold_pct") is None or entry.get("std_sup", 0) == 0:
                    svg.rect(cx + 1.5, ry + 1.5, cosmic_col_w - 3.0, row_h - 3.0, fill=C_UNSUP_BG, rx=3.0)
                    svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 + 3.8, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle")
                else:
                    pct = float(entry["std_gold_pct"])
                    bg, fg = heatmap_color(pct)
                    svg.rect(cx + 1.5, ry + 1.5, cosmic_col_w - 3.0, row_h - 3.0, fill=bg, rx=3.0)
                    std_sup = int(entry.get("std_sup") or 0)
                    std_tot = int(entry.get("std_tot") or 7)
                    if std_sup < std_tot:
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 - 0.5, f"{pct:.1f}%", size=9.6, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h - 3.2, f"{std_sup}/{std_tot}", size=7.6, fill=fg, anchor="middle", font=FONT_MONO)
                    else:
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 + 3.8, f"{pct:.1f}%", size=9.8, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)

            # Group B (Cols 13-14): 3 Timed 3-Stage Mean Score (0..16000)
            for k_i, c_key in enumerate(("dp", "native")):
                cx = cosmic_b_x0 + k_i * cosmic_col_w
                entry = s_cos.get(c_key)
                if not entry or entry.get("timed_score") is None or entry.get("timed_sup", 0) == 0:
                    svg.rect(cx + 1.5, ry + 1.5, cosmic_col_w - 3.0, row_h - 3.0, fill=C_UNSUP_BG, rx=3.0)
                    svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 + 3.8, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle")
                else:
                    sc = float(entry["timed_score"])
                    bg, fg = score_heatmap_color(sc)
                    svg.rect(cx + 1.5, ry + 1.5, cosmic_col_w - 3.0, row_h - 3.0, fill=bg, rx=3.0)
                    t_sup = int(entry.get("timed_sup") or 0)
                    t_tot = int(entry.get("timed_tot") or 3)
                    if t_sup < t_tot:
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 - 0.5, f"{round(sc)}", size=9.6, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h - 3.2, f"{t_sup}/{t_tot}", size=7.6, fill=fg, anchor="middle", font=FONT_MONO)
                    else:
                        svg.text(cx + cosmic_col_w / 2.0, ry + row_h / 2.0 + 3.8, f"{round(sc)}", size=9.8, fill=fg, weight="bold", anchor="middle", font=FONT_MONO)
        cur_ry += row_h

    # Vertical dashed separators between Normal | Expert | Cosmic Gold% | Cosmic 3-Stage Score
    if n_nor_z > 0 and n_exp_z > 0:
        vx1 = hm_x0 + n_nor_z * col_w + group_gap_ne / 2.0
        svg.line(vx1, hm_y0 - 62.0, vx1, hm_y0 + hm_body_h, stroke="#64748B", stroke_width=1.2, dash="4,3", opacity=0.72)
    if has_cosmic:
        vx2 = hm_x0 + sc_w + group_gap_ec / 2.0
        svg.line(vx2, hm_y0 - 62.0, vx2, hm_y0 + hm_body_h, stroke="#1D4ED8", stroke_width=1.55, dash="5,3", opacity=0.85)
        vx3 = cosmic_a_x0 + 2 * cosmic_col_w + group_gap_ab / 2.0
        svg.line(vx3, hm_y0 - 62.0, vx3, hm_y0 + hm_body_h, stroke="#64748B", stroke_width=1.15, dash="3,3", opacity=0.65)

    # Bottom dual-legend row: Percentage scale + Status + Cosmic 3-Stage Score scale (0..16k)
    cb_y = hm_y0 + hm_body_h + 22.0
    svg.text(hm_x0, cb_y + 11.5, "达标/金星率：", size=10.0, weight="bold", fill=C_SUBTEXT)
    cb_x = hm_x0 + 76.0
    for i, pct in enumerate([0, 20, 40, 60, 80, 95, 100]):
        bg, fg = heatmap_color(float(pct))
        svg.rect(cb_x + i * 38.0, cb_y, 35.5, 16.0, fill=bg, rx=2.5)
        svg.text(cb_x + i * 38.0 + 17.75, cb_y + 11.5, f"{pct}%", size=8.6, fill=fg, anchor="middle", font=FONT_MONO)
    brk_x = cb_x + 7 * 38.0 + 10.0
    svg.rect(brk_x, cb_y, 58.0, 16.0, fill="url(#hm-broken)", stroke="#991B1B", stroke_width=0.85, rx=2.5)
    svg.text(brk_x + 29.0, cb_y + 11.5, "失效 B", size=8.6, fill="#991B1B", weight="bold", anchor="middle")
    uns_x = brk_x + 64.0
    svg.rect(uns_x, cb_y, 88.0, 16.0, fill=C_UNSUP_BG, stroke=C_BORDER, stroke_width=0.85, rx=2.5)
    svg.text(uns_x + 44.0, cb_y + 11.5, "— 不支持/未参测", size=8.4, fill=C_UNSUP_TEXT, anchor="middle")

    if has_cosmic:
        sc_lbl_x = uns_x + 106.0
        svg.text(sc_lbl_x, cb_y + 11.5, "超难均分 (0–16k)：", size=10.0, weight="bold", fill="#1E40AF")
        sc_x0 = sc_lbl_x + 104.0
        for i, (sc_v, sc_lbl) in enumerate([(0, "0"), (4000, "4k"), (8000, "8k"), (12000, "12k"), (14000, "14k"), (16000, "16k")]):
            bg, fg = score_heatmap_color(float(sc_v))
            svg.rect(sc_x0 + i * 38.0, cb_y, 35.5, 16.0, fill=bg, rx=2.5)
            svg.text(sc_x0 + i * 38.0 + 17.75, cb_y + 11.5, sc_lbl, size=8.6, fill=fg, anchor="middle", font=FONT_MONO)

    if has_cosmic:
        foot = (
            "注：两回均为离线模拟器评测（非游戏服实机）；左 10 列为 45 题单炉目标达标率；"
            "右 4 列为宇宙 era_bis 档，DP 为单炉扫测后离线理想充能分配上限，v2 为求解器接入 Protocol v2 任务上下文自主跨炉调度的端到端模拟结果。"
        )
    else:
        foot = (
            f"注：格子下方小字标示非满覆盖比例（如 5/6）或静默失效题数（kB）；全部 {n_rows} 个求解器在 {len(ordered_zones)} 个互不重叠分区上的明细同步导出至 results/tables/by_zone_target_success.csv。"
        )
    svg.text(32, H - 12.0, foot, size=9.2, fill=C_MUTED)

    save_svg_and_png(svg, "fig6_zone_heatmap", out, png_width=2884)


# =============================================================================
# Chart 7: Multi-Metric Pareto (2x2: RSS / CPU / Mean Steps / Steps Boxplot)
# =============================================================================

def _draw_pareto_panel(
    svg: SvgCanvas,
    *,
    title: str,
    x_title: str,
    y_title: str,
    badge_txt: str,
    px0: float,
    py0: float,
    pw: float,
    ph: float,
    points: list[dict[str, Any]],
    is_log_x: bool,
    x_min: float,
    x_max: float,
    x_ticks: list[tuple[float, str]],
    ref_vline_x: tuple[float, str] | None = None,
    frontier_min_y: float = -1.0,
    frontier_min_comp: float = -1.0,
) -> None:
    svg.text(px0, py0 - 12.0, title, size=13.2, weight="bold", fill=C_TEXT)
    svg.rect(px0, py0, pw, ph, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.1)

    lx_min = math.log10(x_min) if is_log_x else x_min
    lx_max = math.log10(x_max) if is_log_x else x_max

    def x_of(v: float) -> float:
        val = math.log10(max(x_min, v)) if is_log_x else max(x_min, min(x_max, v))
        return px0 + ((val - lx_min) / max(1e-9, lx_max - lx_min)) * pw

    def y_of(pct: float) -> float:
        return py0 + ph - ((pct + 11.0) / 117.0) * ph

    for yv in [0, 20, 40, 60, 80, 100]:
        yy = y_of(yv)
        svg.line(px0, yy, px0 + pw, yy, stroke=C_GRID, stroke_width=1.0)
        svg.text(px0 - 8.0, yy + 3.8, f"{yv}%", size=9.8, fill=C_SUBTEXT, anchor="end", font=FONT_MONO)

    for xv, xlbl in x_ticks:
        if xv < x_min * 0.99 or xv > x_max * 1.01:
            continue
        xx = x_of(xv)
        svg.line(xx, py0, xx, py0 + ph, stroke=C_GRID, stroke_width=1.0)
        svg.text(xx, py0 + ph + 16.0, xlbl, size=9.8, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

    svg.text(px0 + pw / 2.0, py0 + ph + 35.0, x_title, size=10.8, weight="bold", fill=C_TEXT, anchor="middle")
    svg.text(px0 - 44.0, py0 + ph / 2.0, y_title, size=10.8, weight="bold", fill=C_TEXT, anchor="middle", rotate=-90)

    obstacles: list[tuple[float, float, float, float]] = []
    # Top-left frontier badge
    bw = estimate_text_width(badge_txt, 9.4) + 16.0
    svg.rect(px0 + 8.0, py0 + 8.0, bw, 19.0, fill="#ECFDF5", stroke="#6EE7B7", stroke_width=0.9, rx=3.5)
    svg.text(px0 + 8.0 + bw / 2.0, py0 + 21.0, badge_txt, size=9.4, fill="#047857", weight="bold", anchor="middle")
    obstacles.append((px0 + 6.0, py0 + 6.0, px0 + 12.0 + bw, py0 + 31.0))

    if ref_vline_x is not None:
        rv, rlbl = ref_vline_x
        if x_min <= rv <= x_max:
            rx = x_of(rv)
            svg.line(rx, py0, rx, py0 + ph, stroke="#DC2626", stroke_width=1.4, dash="5,3", opacity=0.78)
            rw = estimate_text_width(rlbl, 9.0) + 10.0
            rbx = min(px0 + pw - rw - 6.0, max(px0 + 6.0, rx - rw / 2.0))
            svg.rect(rbx, py0 + ph - 24.0, rw, 17.0, fill="#FFF1F2", stroke="#FCA5A5", stroke_width=0.9, rx=3.0)
            svg.text(rbx + rw / 2.0, py0 + ph - 12.4, rlbl, size=9.0, fill="#B91C1C", weight="bold", anchor="middle")
            obstacles.append((rbx - 2.0, py0 + ph - 26.0, rbx + rw + 2.0, py0 + ph - 4.0))

    # Pareto frontier over fully effectively supported usable solvers (lower x, higher y)
    full_pts = sorted(
        [
            p for p in points
            if p["full"]
            and p["y"] >= frontier_min_y
            and (frontier_min_comp < 0.0 or p.get("comp", 100.0) >= frontier_min_comp)
        ],
        key=lambda p: (p["x"], -p["y"]),
    )
    frontier: list[dict[str, Any]] = []
    best_y = -1.0
    for p in full_pts:
        if p["y"] > best_y + 1e-6:
            frontier.append(p)
            best_y = p["y"]
    frontier_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    if len(frontier) >= 2:
        fpts = [(x_of(p["x"]), y_of(p["y"])) for p in frontier]
        svg.polyline(fpts, stroke="#059669", stroke_width=2.3, dash="6,3", opacity=0.90)
        frontier_segs = [(fpts[i], fpts[i + 1]) for i in range(len(fpts) - 1)]

    bubbles: list[dict[str, Any]] = []
    for p in points:
        cx = x_of(p["x"])
        cy = y_of(p["y"])
        col = p["color"]
        ci = p.get("ci")
        y_ci_hi = y_ci_lo = None
        if ci is not None and ci[1] - ci[0] > 1e-4:
            ylo = y_of(ci[0] * 100.0)
            yhi = y_of(ci[1] * 100.0)
            y_ci_hi, y_ci_lo = yhi, ylo
            svg.line(cx, yhi, cx, ylo, stroke=col, stroke_width=1.5, opacity=0.55)
            svg.line(cx - 3.5, yhi, cx + 3.5, yhi, stroke=col, stroke_width=1.3, opacity=0.55)
            svg.line(cx - 3.5, ylo, cx + 3.5, ylo, stroke=col, stroke_width=1.3, opacity=0.55)
        r = 6.2 if p["full"] else 5.8
        if p["full"]:
            svg.circle(cx, cy, r, fill=col, stroke="#FFFFFF", stroke_width=1.6, fill_opacity=0.90)
        else:
            svg.circle(cx, cy, r, fill="#FFFFFF", stroke=col, stroke_width=2.0, fill_opacity=0.95, dash="3,2")
            svg.circle(cx, cy, 2.5, fill=col)
        bubbles.append({
            "cx": cx, "cy": cy, "r": r, "ey": p["y"], "color": col, "label": p["label"],
            "y_ci_hi": y_ci_hi, "y_ci_lo": y_ci_lo,
        })

    place_scatter_labels(
        svg, bubbles, px0=px0, py0=py0, pw=pw, ph=ph,
        obstacles=obstacles, polyline_obstacles=frontier_segs, font_size=8.3,
    )


def build_fig7_multi_metric_pareto(recipes: list[dict[str, Any]], solvers: list[dict[str, Any]], out: OutputPaths) -> None:
    rmeta = summarize_run_meta(solvers)
    n_exp = sum(1 for r in recipes if r["is_expert"])
    W, H = 1580.0, 1040.0
    svg = SvgCanvas(W, H)

    perf_hits7, perf_host7 = _perf_source_summary(solvers)
    perf_sub7 = f"；Panel A 峰值内存优先取自 1P 独占性能微基准（命中 {perf_hits7}/{len(solvers)} 家，达标率严格来自全量分数 JSON）" if perf_hits7 > 0 else ""
    svg.text(32, 36, f"高难求解器多维成本 Pareto 前沿与 {n_exp} 题步数分布（max_steps={rmeta['max_steps_str']}）", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        32, 59,
        f"A–C：统一语义（实心={n_exp}/{n_exp} 全高难有效支持且无 broken，虚线空心=部分有效支持或含 broken，竖线=95% CI）；D：头部求解器 {n_exp} 题步数盒须分布{perf_sub7}",
        size=11.4, fill=C_SUBTEXT,
    )

    exp_solvers = [
        s for s in solvers
        if s["stats"]["expert_supported"] > 0 and s["stats"]["expert_target_success"] is not None
    ]

    # Panel A: Expert Success vs Peak RSS
    pts_a = []
    for s in exp_solvers:
        rss = s["stats"]["peak_rss_mib_max"]
        if rss is None or rss <= 0:
            continue
        full = s["stats"]["expert_effective_supported"] == s["stats"]["expert_total"]
        cov = "" if full else f" ({s['stats']['expert_effective_supported']}/{s['stats']['expert_total']})"
        pts_a.append({
            "x": float(rss), "y": float(s["stats"]["expert_target_success"]) * 100.0,
            "ci": s["stats"]["expert_target_ci"], "full": full,
            "color": s["color"], "label": f"{s['compact']}{cov}",
        })
    max_rss = max((p["x"] for p in pts_a), default=4096.0)
    rss_hi = 4096.0
    while rss_hi < max_rss * 1.4:
        rss_hi *= 2.0
    _draw_pareto_panel(
        svg,
        title="A. 高难达标率 vs 峰值内存 RSS（对数横轴）",
        x_title="峰值内存 RSS（MiB / GiB，对数）",
        y_title=f"{n_exp} 道高难达标率 (%)",
        badge_txt="↖ 低内存 · 高达标前沿",
        px0=82.0, py0=106.0, pw=664.0, ph=380.0,
        points=pts_a, is_log_x=True, x_min=2.0, x_max=rss_hi,
        x_ticks=[(4, "4M"), (16, "16M"), (64, "64M"), (256, "256M"), (1024, "1G"), (4096, "4G"), (8192, "8G"), (16384, "16G")],
    )

    # Panel B: Expert Success vs Expert CPU Core-Time per Episode
    pts_b = []
    for s in exp_solvers:
        cpu = s["stats"]["expert_cpu_per_episode_ms"]
        if cpu is None:
            continue
        full = s["stats"]["expert_effective_supported"] == s["stats"]["expert_total"]
        cov = "" if full else f" ({s['stats']['expert_effective_supported']}/{s['stats']['expert_total']})"
        pts_b.append({
            "x": max(0.2, float(cpu)), "y": float(s["stats"]["expert_target_success"]) * 100.0,
            "ci": s["stats"]["expert_target_ci"], "full": full,
            "color": s["color"], "label": f"{s['compact']}{cov}",
        })
    max_cpu = max((p["x"] for p in pts_b), default=30000.0)
    cpu_hi = 10000.0
    while cpu_hi < max_cpu * 1.6:
        cpu_hi *= 2.5
    _draw_pareto_panel(
        svg,
        title="B. 高难达标率 vs 高难 CPU 核时（在线 ms/局 · 静态宏 ms/宏，对数横轴）",
        x_title="高难 CPU 核时（在线 ms/局 · 静态宏 ms/宏，对数；排除 broken 及全超时题）",
        y_title=f"{n_exp} 道高难达标率 (%)",
        badge_txt="↖ 低算力 · 高达标前沿",
        px0=870.0, py0=106.0, pw=674.0, ph=380.0,
        points=pts_b, is_log_x=True, x_min=0.2, x_max=cpu_hi,
        x_ticks=[(0.3, "0.3ms"), (1, "1ms"), (10, "10ms"), (100, "100ms"), (1000, "1s"), (10000, "10s"), (100000, "100s"), (500000, "500s")],
    )

    # Panel C: Expert Effective-Subset Target Success vs Mean Steps (strictly same denominator; usable frontier only)
    pts_c = []
    for s in exp_solvers:
        st_m = s["stats"]["expert_mean_steps"]
        eff_y = s["stats"]["expert_effective_target_success"]
        if st_m is None or st_m <= 0 or eff_y is None:
            continue
        full = s["stats"]["expert_effective_supported"] == s["stats"]["expert_total"]
        cov_n = s["stats"]["expert_effective_supported"]
        cov = "" if full else f" ({cov_n}/{s['stats']['expert_total']})"
        pts_c.append({
            "x": float(st_m), "y": float(eff_y) * 100.0,
            "ci": s["stats"]["expert_effective_target_ci"],
            "comp": float(s["stats"]["expert_effective_completion"] or 0.0) * 100.0,
            "full": full,
            "color": s["color"], "label": f"{s['compact']}{cov}",
        })
    max_step_c = max((p["x"] for p in pts_c), default=55.0)
    xc_max = max(60.0, math.ceil((max_step_c + 10.0) / 10.0) * 10.0)
    xc_ticks = [(float(v), f"{v}步") for v in range(10, int(xc_max) + 1, 10)]
    _draw_pareto_panel(
        svg,
        title="C. 高难有效子集达标率 vs 平均步数（同分母）",
        x_title="有效支持高难配方的平均步数（步/局）",
        y_title="有效高难子集达标率 (%)",
        badge_txt="↖ 少步数·高达标前沿 (达标≥50%且完工≥80%)",
        px0=82.0, py0=586.0, pw=664.0, ph=380.0,
        points=pts_c, is_log_x=False, x_min=6.0, x_max=xc_max,
        x_ticks=xc_ticks,
        frontier_min_y=50.0,
        frontier_min_comp=80.0,
    )

    # Panel D: Horizontal Box-and-Whisker Step Distribution across 19 Expert Recipes
    dx_card = 814.0
    dy_top = 586.0
    d_ph = 380.0
    d_right = 1544.0

    svg.text(dx_card, dy_top - 12.0, f"D. 头部高难求解器 {n_exp} 题步数分布（Min / P25–P75 / 中位 / Max）", size=13.2, weight="bold", fill=C_TEXT)

    d_order_pref = [
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms",
        "icexiv-pure-rl", "icexiv-heuristic-20ms", "artisan-expert",
        "raphael-optimal", "craftimizer-step-50ms", "ruri-cs-search",
    ]
    d_solvers = [s for s in pick_by_ids(solvers, d_order_pref) if s["stats"]["expert_steps_dist"] is not None]
    if not d_solvers:
        d_solvers = [s for s in exp_solvers if s["stats"]["expert_steps_dist"] is not None][:10]

    d_lbl_w = 200.0
    d_val_w = 118.0
    d_x0 = dx_card + d_lbl_w
    d_x1 = d_right - d_val_w
    d_pw = d_x1 - d_x0

    max_step_d = max((s["stats"]["expert_steps_dist"]["max"] for s in d_solvers), default=85.0)
    xd_max = max(75.0, math.ceil((max_step_d + 6.0) / 15.0) * 15.0)

    def xd_of(v: float) -> float:
        return d_x0 + (max(0.0, min(xd_max, v)) / xd_max) * d_pw

    svg.rect(d_x0, dy_top, d_pw, d_ph, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.1)

    tick_step = 15 if xd_max <= 105 else 20
    for xv in range(0, int(xd_max) + 1, tick_step):
        xx = xd_of(float(xv))
        svg.line(xx, dy_top, xx, dy_top + d_ph, stroke=C_GRID, stroke_width=1.0)
        svg.text(xx, dy_top + d_ph + 16.0, str(xv), size=9.8, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)
    svg.text(d_x0 + d_pw / 2.0, dy_top + d_ph + 35.0, f"单题平均步数分布（mean_steps，跨 {n_exp} 道高难配方统计）", size=10.4, weight="bold", fill=C_TEXT, anchor="middle")

    n_d = len(d_solvers)
    top_pad = 10.0
    row_slot = (d_ph - top_pad - 10.0) / max(1, n_d)
    for i, s in enumerate(d_solvers):
        dist = s["stats"]["expert_steps_dist"]
        assert dist is not None
        cy = dy_top + top_pad + (i + 0.5) * row_slot
        if i % 2 == 1:
            svg.rect(d_x0 + 1.0, cy - row_slot / 2.0, d_pw - 2.0, row_slot, fill="#F1F5F9", opacity=0.45)

        svg.circle(dx_card + 6.0, cy, 3.8, fill=s["color"])
        cov_s = "" if dist["n"] == n_exp else f" ({dist['n']}/{n_exp})"
        svg.text(dx_card + 15.0, cy + 3.6, f"{s['compact']}{cov_s}", size=9.2, weight="bold" if s["family"] == 1 or s["id"] in ("craftzero-v2-512", "craftzero-v2-0", "sirencraft-2ply") else "normal", fill=C_TEXT)

        x_min_p = xd_of(dist["min"])
        x_p25 = xd_of(dist["p25"])
        x_med = xd_of(dist["median"])
        x_p75 = xd_of(dist["p75"])
        x_max_p = xd_of(dist["max"])

        svg.line(x_min_p, cy, x_max_p, cy, stroke=s["color"], stroke_width=1.6, opacity=0.85)
        svg.line(x_min_p, cy - 5.0, x_min_p, cy + 5.0, stroke=s["color"], stroke_width=1.6)
        svg.line(x_max_p, cy - 5.0, x_max_p, cy + 5.0, stroke=s["color"], stroke_width=1.6)
        bh = min(14.0, row_slot * 0.44)
        bw_box = max(3.0, x_p75 - x_p25)
        svg.rect(x_p25, cy - bh / 2.0, bw_box, bh, fill=s["color"], opacity=0.25, stroke=s["color"], stroke_width=1.5, rx=2.5)
        svg.line(x_med, cy - bh / 2.0 - 1.5, x_med, cy + bh / 2.0 + 1.5, stroke=s["color"], stroke_width=2.6)
        svg.circle(x_med, cy, 3.0, fill=s["color"], stroke="#FFFFFF", stroke_width=1.0)

        svg.text(
            d_right, cy + 3.6,
            f"中位 {dist['median']:.0f} · 最长 {dist['max']:.0f}",
            size=9.5, fill=C_SUBTEXT, anchor="end", font=FONT_MONO,
        )

    non_exp = [chart_legend_name(s) for s in solvers if s["stats"]["expert_supported"] == 0]
    perf_foot7 = (
        f" Panel A 峰值内存优先来源：1P 独占性能微基准（{perf_host7}，命中 {perf_hits7}/{len(solvers)} 家）；达标率严格来自全量分数 JSON。"
        if perf_hits7 > 0
        else ""
    )
    foot = f"注：Panel C/D 均在同一有效高难子集（排除 broken）上计算 X/Y 与步数分布，且 Panel C 前沿仅计达标≥50%且完工≥80%的可用求解器。不支持高难者（{', '.join(non_exp)}）未绘入。{perf_foot7}"
    svg.text(32, H - 10.0, foot, size=9.8, fill=C_MUTED)
    save_svg_and_png(svg, "fig7_multi_metric_pareto", out, png_width=2800)


# =============================================================================
# Chart 8: Orb Sensitivity Dumbbell + 7.55 Waterway 200-Episode Wilson 95% CI
# =============================================================================

def build_fig8_sensitivity_and_waterway(
    recipes: list[dict[str, Any]],
    main_solvers: list[dict[str, Any]],
    sens_rows: list[dict[str, Any]],
    waterway: dict[str, dict[str, dict[str, Any]]],
    out: OutputPaths,
    ww_tests: list[dict[str, Any]] | None = None,
) -> bool:
    if not sens_rows and not waterway:
        return False

    W, H = 1560.0, 728.0
    svg = SvgCanvas(W, H)

    svg.text(32, 36, "球色模型敏感性对照与 7.55 损毁的水道 200 局高精测试", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        32, 59,
        "左：dataset（cn_live_755 校准权重）vs community（社区标准权重）高难达标率对照（均含 11 态可观测 Robust）；右：7.55 水道 200 局对照与 Wilson 95% CI",
        size=11.8, fill=C_SUBTEXT,
    )

    col_ds = "#0F4C81"
    col_cm = "#EA580C"

    # ==================== LEFT CARD: ORB SENSITIVITY DUMBBELL ====================
    lx_card, ly_card, lw_card, lh_card = 28.0, 82.0, 742.0, 610.0
    svg.rect(lx_card, ly_card, lw_card, lh_card, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    svg.text(lx_card + 16.0, ly_card + 26.0, f"左：{len(sens_rows)} 个核心求解器球色敏感性（dataset vs community）", size=13.4, weight="bold", fill=C_TEXT)

    # Legend
    svg.circle(lx_card + 24.0, ly_card + 47.0, 5.0, fill=col_ds, stroke="#FFFFFF", stroke_width=1.2)
    svg.text(lx_card + 34.0, ly_card + 51.0, "dataset (cn_live_755 校准权重)", size=10.2, weight="bold", fill=col_ds)
    svg.diamond(lx_card + 246.0, ly_card + 47.0, 5.8, fill="#FFFFFF", stroke=col_cm, stroke_width=2.0)
    svg.text(lx_card + 258.0, ly_card + 51.0, "community (社区标准权重 · 11 态 Robust)", size=10.2, weight="bold", fill=col_cm)

    if not sens_rows:
        svg.rect(lx_card + 20.0, ly_card + 72.0, lw_card - 40.0, 420.0, fill=C_PLOT_BG, stroke=C_BORDER, rx=6.0)
        svg.text(lx_card + lw_card / 2.0, ly_card + 280.0, "社区球色敏感性目录为空，已跳过左侧对照", size=12.0, fill=C_MUTED, anchor="middle")
    else:
        exp_sens = [r for r in sens_rows if r["has_expert"]]
        nor_sens = [r for r in sens_rows if not r["has_expert"]]
        exp_sens.sort(key=lambda r: -(r["expert"]["dataset_pct"] or 0.0))
        ordered_sens = exp_sens + nor_sens

        ax_x0 = lx_card + 216.0
        ax_x1 = lx_card + 516.0
        ax_w = ax_x1 - ax_x0
        ax_y0 = ly_card + 68.0
        ax_h = 426.0

        def lx_of(pct: float) -> float:
            return (ax_x0 + 8.0) + (max(0.0, min(100.0, pct)) / 100.0) * (ax_w - 16.0)

        svg.rect(ax_x0, ax_y0, ax_w, ax_h, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.0)
        for gv in [0, 25, 50, 75, 100]:
            gx = lx_of(float(gv))
            svg.line(gx, ax_y0, gx, ax_y0 + ax_h, stroke=C_GRID, stroke_width=1.0)
            svg.text(gx, ax_y0 + ax_h + 15.0, f"{gv}%", size=9.6, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

        n_s = len(ordered_sens)
        row_h = ax_h / max(1, n_s)
        for i, r in enumerate(ordered_sens):
            cy = ax_y0 + (i + 0.5) * row_h
            if i == len(exp_sens) and nor_sens:
                sep_y = ax_y0 + i * row_h
                svg.line(lx_card + 14.0, sep_y, lx_card + lw_card - 14.0, sep_y, stroke="#94A3B8", stroke_width=1.1, dash="4,3")
            elif i % 2 == 1:
                svg.rect(ax_x0 + 1.0, cy - row_h / 2.0, ax_w - 2.0, row_h, fill="#F1F5F9", opacity=0.45)

            sub = r["expert"] if r["has_expert"] else r["overall"]
            v_ds = float(sub["dataset_pct"] or 0.0)
            v_cm = float(sub["community_pct"] or 0.0)
            delta = float(sub["delta_pp"] or 0.0)

            svg.circle(lx_card + 16.0, cy, 3.6, fill=r["color"])
            lbl_s = r["compact"] + ("" if r["has_expert"] else " (常规)")
            svg.text(lx_card + 25.0, cy + 3.6, lbl_s, size=9.8, weight="bold" if i < 4 else "normal", fill=C_TEXT)

            x_ds = lx_of(v_ds)
            x_cm = lx_of(v_cm)
            bar_col = "#059669" if delta >= 0 else "#DC2626"
            if abs(x_cm - x_ds) > 1.5:
                svg.line(x_ds, cy, x_cm, cy, stroke=bar_col, stroke_width=2.8, opacity=0.72)
            # Micro-offset vertically and use hollow-outlined diamond so both markers stay visible even at Δ≈0
            svg.circle(x_ds, cy - 2.4, 4.8, fill=col_ds, stroke="#FFFFFF", stroke_width=1.3)
            svg.diamond(x_cm, cy + 2.4, 5.4, fill="#FFFFFF", stroke=col_cm, stroke_width=2.0)

            # Right numeric summary
            sig_tag = "★" if sub["significant"] else ""
            svg.text(
                lx_card + lw_card - 14.0, cy + 3.6,
                f"{v_ds:.1f}→{v_cm:.1f}% ({fmt_diff_pp(delta)}){sig_tag}",
                size=9.4, weight="bold" if sub["significant"] else "normal",
                fill=bar_col if sub["significant"] else C_TEXT, anchor="end", font=FONT_MONO,
            )

        # Tie-sensitive rank comparison (tolerance 1e-9)
        def _tie_groups(rows_list: list[dict[str, Any]], key_name: str) -> list[tuple[float, list[str]]]:
            vals_sorted = sorted(
                [(float(r["expert"][key_name] or 0.0), r["compact"]) for r in rows_list],
                key=lambda x: -x[0],
            )
            groups: list[tuple[float, list[str]]] = []
            for v, nm in vals_sorted:
                if groups and abs(v - groups[-1][0]) <= 1e-9:
                    groups[-1][1].append(nm)
                else:
                    groups.append((v, [nm]))
            return [(v, nms) for v, nms in groups if len(nms) > 1]

        has_inversion = False
        for a_i in range(len(exp_sens)):
            for b_i in range(a_i + 1, len(exp_sens)):
                ra_ds = float(exp_sens[a_i]["expert"]["dataset_pct"] or 0.0)
                rb_ds = float(exp_sens[b_i]["expert"]["dataset_pct"] or 0.0)
                ra_cm = float(exp_sens[a_i]["expert"]["community_pct"] or 0.0)
                rb_cm = float(exp_sens[b_i]["expert"]["community_pct"] or 0.0)
                if (ra_ds > rb_ds + 1e-9 and rb_cm > ra_cm + 1e-9) or (rb_ds > ra_ds + 1e-9 and ra_cm > rb_cm + 1e-9):
                    has_inversion = True
                    break
            if has_inversion:
                break

        ds_rank = [r["solver_id"] for r in sorted(exp_sens, key=lambda r: -(r["expert"]["dataset_pct"] or 0.0))]
        cm_rank = [r["solver_id"] for r in sorted(exp_sens, key=lambda r: -(r["expert"]["community_pct"] or 0.0))]
        top4_same = set(ds_rank[:4]) == set(cm_rank[:4])
        cm_ties = _tie_groups(exp_sens, "community_pct")
        ds_ties = _tie_groups(exp_sens, "dataset_pct")
        mean_abs_d = sum(abs(float(r["expert"]["delta_pp"] or 0.0)) for r in exp_sens) / max(1, len(exp_sens))

        if has_inversion:
            summary_line1 = (
                "第一梯队（前 4 名集合）在两套球色模型下保持稳定，仅局部名次互换。" if top4_same
                else "切换球色模型后头部名次发生变化，需结合第 6 节表格细看。"
            )
        elif cm_ties or ds_ties:
            tie_parts = []
            for v_t, nms in cm_ties:
                tie_parts.append(f"community 下 {' 与 '.join(nms)} 并列 {v_t:.1f}%")
            for v_t, nms in ds_ties:
                tie_parts.append(f"dataset 下 {' 与 '.join(nms)} 并列 {v_t:.1f}%")
            summary_line1 = f"高难无名次倒挂（{'；'.join(tie_parts)}）。"
        else:
            summary_line1 = "高难完整排序在两套球色模型下完全一致（无并列、无倒挂）。"
        summary_line2 = f"高难 {len(exp_sens)} 求解器平均绝对变化 {mean_abs_d:.1f}pp；右列带 ★ 表示名义配对自助法 95% CI 偏离 0。"
        svg.rect(lx_card + 14.0, ly_card + lh_card - 72.0, lw_card - 28.0, 58.0, fill="#F8FAFC", stroke=C_BORDER, stroke_width=0.9, rx=5.0)
        svg.text(lx_card + 24.0, ly_card + lh_card - 48.0, summary_line1, size=10.4, weight="bold", fill=C_TEXT)
        svg.text(lx_card + 24.0, ly_card + lh_card - 25.0, summary_line2, size=10.0, fill=C_SUBTEXT)

    # ==================== RIGHT CARD: 200-EP WATERWAY WILSON CI ====================
    rx_card, ry_card, rw_card, rh_card = 790.0, 82.0, 742.0, 610.0
    svg.rect(rx_card, ry_card, rw_card, rh_card, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    svg.text(rx_card + 16.0, ry_card + 26.0, "右：7.55 损毁的水道 200 局高精对照（Wilson 95% CI）", size=13.4, weight="bold", fill=C_TEXT)

    svg.rect(rx_card + 18.0, ry_card + 41.0, 14.0, 9.0, fill=col_ds, rx=2.0)
    svg.text(rx_card + 38.0, ry_card + 50.0, "dataset (校准权重)", size=10.0, weight="bold", fill=col_ds)
    svg.rect(rx_card + 186.0, ry_card + 41.0, 14.0, 9.0, fill=col_cm, rx=2.0)
    svg.text(rx_card + 206.0, ry_card + 50.0, "community (社区权重)", size=10.0, weight="bold", fill=col_cm)
    svg.line(rx_card + 362.0, ry_card + 46.0, rx_card + 390.0, ry_card + 46.0, stroke=C_TEXT, stroke_width=1.6)
    svg.line(rx_card + 362.0, ry_card + 42.0, rx_card + 362.0, ry_card + 50.0, stroke=C_TEXT, stroke_width=1.4)
    svg.line(rx_card + 390.0, ry_card + 42.0, rx_card + 390.0, ry_card + 50.0, stroke=C_TEXT, stroke_width=1.4)
    svg.text(rx_card + 398.0, ry_card + 50.0, "Wilson 95% 置信区间", size=10.0, fill=C_SUBTEXT)

    if not waterway:
        svg.rect(rx_card + 20.0, ry_card + 72.0, rw_card - 40.0, 420.0, fill=C_PLOT_BG, stroke=C_BORDER, rx=6.0)
        svg.text(rx_card + rw_card / 2.0, ry_card + 280.0, "200 局水道结果目录为空，已跳过右侧对照", size=12.0, fill=C_MUTED, anchor="middle")
    else:
        by_id = {s["id"]: s for s in main_solvers}
        ww_ids = sorted(
            waterway.keys(),
            key=lambda sid: -(waterway[sid].get("dataset", waterway[sid].get("community", {})).get("target_success_rate", 0.0)),
        )

        wx0 = rx_card + 214.0
        wx1 = rx_card + 500.0
        ww_pw = wx1 - wx0
        wy0 = ry_card + 68.0
        wh = 426.0

        def wx_of(pct: float) -> float:
            return (wx0 + 8.0) + (max(0.0, min(100.0, pct)) / 100.0) * (ww_pw - 16.0)

        svg.rect(wx0, wy0, ww_pw, wh, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.0)
        for gv in [0, 25, 50, 75, 100]:
            gx = wx_of(float(gv))
            svg.line(gx, wy0, gx, wy0 + wh, stroke=C_GRID, stroke_width=1.0)
            svg.text(gx, wy0 + wh + 15.0, f"{gv}%", size=9.6, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

        n_w = len(ww_ids)
        slot_h = wh / max(1, n_w)
        total_ww_hits = 0
        for i, sid in enumerate(ww_ids):
            y_top_row = wy0 + i * slot_h
            cy_mid = y_top_row + slot_h / 2.0
            if i > 0:
                svg.line(rx_card + 14.0, y_top_row, rx_card + rw_card - 14.0, y_top_row, stroke=C_GRID, stroke_width=1.0)
            if i % 2 == 1:
                svg.rect(wx0 + 1.0, y_top_row + 1.0, ww_pw - 2.0, slot_h - 2.0, fill="#F1F5F9", opacity=0.42)

            meta_s = by_id.get(sid) or get_solver_style(sid, sid, i)
            svg.circle(rx_card + 16.0, cy_mid, 3.8, fill=meta_s["color"])
            svg.text(rx_card + 25.0, cy_mid + 3.6, meta_s["compact"], size=9.5, weight="bold" if i < 4 else "normal", fill=C_TEXT)

            sub_tracks = [
                ("dataset", y_top_row + slot_h * 0.34, col_ds),
                ("community", y_top_row + slot_h * 0.68, col_cm),
            ]
            for orb, ty, tcol in sub_tracks:
                rec = waterway[sid].get(orb)
                if not rec:
                    continue
                total_ww_hits += int(rec.get("max_steps_hits") or 0)
                pct = rec["target_success_rate"] * 100.0
                lo = rec["wilson_lo"] * 100.0
                hi = rec["wilson_hi"] * 100.0
                steps = rec["mean_steps"]

                x_p = wx_of(pct)
                x_lo = wx_of(lo)
                x_hi = wx_of(hi)
                # Subtle bar from 0% gridline to point
                x_zero = wx_of(0.0)
                svg.rect(x_zero, ty - 4.5, max(2.0, x_p - x_zero), 9.0, fill=tcol, opacity=0.22, rx=2.0)
                # Wilson 95% CI whisker
                svg.line(x_lo, ty, x_hi, ty, stroke=tcol, stroke_width=2.1)
                svg.line(x_lo, ty - 4.5, x_lo, ty + 4.5, stroke=tcol, stroke_width=1.6)
                svg.line(x_hi, ty - 4.5, x_hi, ty + 4.5, stroke=tcol, stroke_width=1.6)
                if orb == "dataset":
                    svg.circle(x_p, ty, 4.4, fill=tcol, stroke="#FFFFFF", stroke_width=1.2)
                else:
                    svg.diamond(x_p, ty, 5.0, fill=tcol, stroke="#FFFFFF", stroke_width=1.1)

                svg.text(
                    rx_card + rw_card - 12.0, ty + 3.4,
                    f"{pct:4.1f}% [{lo:4.1f}–{hi:4.1f}] · {steps:.0f}步",
                    size=9.1, fill=tcol, weight="bold" if orb == "dataset" else "normal",
                    anchor="end", font=FONT_MONO,
                )

        # Bottom summary box for waterway 200ep: head solvers vs CraftZero v2 512 with Holm-Bonferroni
        if ww_tests is None:
            ww_tests = compute_waterway_tests(waterway, by_id)

        def _fmt_ww_family_line(orb_key: str) -> str | None:
            fam = [r for r in ww_tests if r["orb"] == orb_key]
            if not fam:
                return None
            parts = []
            for r in fam:
                tag = (
                    r["solver_a_id"]
                    .replace("icexiv-sh-det-50ms", "sh50")
                    .replace("icexiv-sh-det-20ms", "sh20")
                    .replace("icexiv-puct-20ms", "puct20")
                    .replace("icexiv-pure-rl", "pure")
                    .replace("sirencraft-2ply", "siren")
                    .replace("craftzero-v2-0", "cz0")
                    .replace("icexiv-", "")
                )
                star = "*" if r["significant_holm"] else ""
                parts.append(f"{tag} {r['diff_pp']:+.1f}pp(p={r['p_holm']:.3f}{star})")
            return f"{orb_key} vs CZv2-512 (m={len(fam)}): " + " · ".join(parts)

        ww_line1 = _fmt_ww_family_line("dataset") or "200 局高精样本大幅收窄了单配方抽样误差。"
        cm_line = _fmt_ww_family_line("community")
        ww_line2 = f"{cm_line}；触顶 {total_ww_hits} 次。" if cm_line else f"全部 200 局对局累计触顶 max_steps 次数：{total_ww_hits}。"
        svg.rect(rx_card + 14.0, ry_card + rh_card - 72.0, rw_card - 28.0, 58.0, fill="#F8FAFC", stroke=C_BORDER, stroke_width=0.9, rx=5.0)
        svg.text(rx_card + 20.0, ry_card + rh_card - 48.0, ww_line1, size=7.1, weight="bold", fill=C_TEXT)
        svg.text(rx_card + 20.0, ry_card + rh_card - 25.0, ww_line2, size=7.0, fill=C_SUBTEXT)

    n_nor_sens = sum(1 for r in recipes if not r["is_expert"])
    svg.text(32, H - 12.0, f"注：左侧 Artisan Standard 仅支持 {n_nor_sens} 道常规配方，故展示其常规达标率变化；右侧单题 200 局采用同一组 200 个配对域分离种子。", size=10.3, fill=C_MUTED)
    save_svg_and_png(svg, "fig8_sensitivity_and_waterway", out, png_width=2840)
    return True


# =============================================================================
# Chart 9: Objective Scoring (mean_utility) & Multi-Tier Collectables Breakdown
# =============================================================================

def build_fig9_objective_scoring(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    out: OutputPaths,
) -> None:
    by_id = {s["id"]: s for s in solvers}
    n_tot = len(recipes)
    n_exp = sum(1 for r in recipes if r["is_expert"])
    ref_st = solvers[0]["stats"]
    n_hq = int(ref_st["hq_total"])
    n_coll_t = int(ref_st["coll_tiers_total"])
    n_cos_c = int(ref_st["cosmic_coll_total"])
    n_hard = int(ref_st["hard_total"])
    n_multi = int(ref_st["collectable_total"])

    W, H = 1600.0, 956.0
    svg = SvgCanvas(W, H)

    n_cat_obj = 4 if n_cos_c > 0 else 3
    svg.text(30, 36, f"按配方真实品质规则综合得分与多档收藏品分层（{n_tot} 题 / {n_cat_obj} 类目标）", size=20.5, weight="bold", fill=C_TEXT)
    svg.text(
        30, 59,
        f"左：严格二元最高达标率 vs 按品质规则综合得分（mean_utility）；右上：{n_multi} 道多档收藏品金档与保底分层；右下：{n_cat_obj} 类品质目标分项对比",
        size=11.6, fill=C_SUBTEXT,
    )

    # ==================== PANEL A (LEFT): DUMBBELL (ALL + EXPERT) ====================
    ax_c, ay_c, aw_c, ah_c = 28.0, 82.0, 764.0, 824.0
    svg.rect(ax_c, ay_c, aw_c, ah_c, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    svg.text(ax_c + 16.0, ay_c + 26.0, "A. 严格最高达标率 vs 按品质规则综合得分（mean_utility）", size=13.4, weight="bold", fill=C_TEXT)

    # Legend for Panel A
    svg.circle(ax_c + 24.0, ay_c + 48.0, 4.8, fill="#FFFFFF", stroke="#475569", stroke_width=2.0)
    svg.text(ax_c + 35.0, ay_c + 52.0, "最高目标达标率 (严格二元)", size=10.1, fill=C_SUBTEXT)
    svg.circle(ax_c + 216.0, ay_c + 48.0, 5.0, fill="#0F4C81", stroke="#FFFFFF", stroke_width=1.2)
    svg.text(ax_c + 227.0, ay_c + 52.0, "按品质规则综合得分 (mean_utility)", size=10.1, weight="bold", fill="#0F4C81")

    a_x0 = ax_c + 220.0
    a_x1 = ax_c + 566.0
    a_pw = a_x1 - a_x0

    def ax_of(pct: float) -> float:
        return (a_x0 + 8.0) + (max(0.0, min(100.0, pct)) / 100.0) * (a_pw - 16.0)

    def _draw_dumbbell_block(
        sub_title: str,
        block_y: float,
        block_h: float,
        items: list[tuple[dict[str, Any], float, float, str]],
        fill_col: str,
    ) -> None:
        svg.text(ax_c + 16.0, block_y - 7.0, sub_title, size=11.2, weight="bold", fill=C_TEXT)
        svg.text(ax_c + aw_c - 14.0, block_y - 7.0, "达标 → 规则分 (+Δ)", size=9.6, fill=C_MUTED, anchor="end", font=FONT_MONO)
        svg.rect(a_x0, block_y, a_pw, block_h, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.0)
        for gv in [0, 25, 50, 75, 100]:
            gx = ax_of(float(gv))
            svg.line(gx, block_y, gx, block_y + block_h, stroke=C_GRID, stroke_width=1.0)
            svg.text(gx, block_y + block_h + 15.0, f"{gv}%", size=9.4, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

        n_it = len(items)
        rh = block_h / max(1, n_it)
        for i, (s, tgt_pct, util_pct, suffix_lbl) in enumerate(items):
            cy = block_y + (i + 0.5) * rh
            is_pr_hi = s["id"] == "icexiv-pure-rl"
            if is_pr_hi:
                svg.rect(ax_c + 8.0, cy - rh / 2.0 + 1.0, aw_c - 16.0, rh - 2.0, fill="#ECFDF5", opacity=0.72, rx=3.0)
            elif i % 2 == 1:
                svg.rect(a_x0 + 1.0, cy - rh / 2.0, a_pw - 2.0, rh, fill="#F1F5F9", opacity=0.42)

            svg.circle(ax_c + 16.0, cy, 3.6, fill=s["color"])
            svg.text(
                ax_c + 25.0, cy + 3.6, f"{s['compact']}{suffix_lbl}",
                size=9.3, weight="bold" if (s["family"] == 1 and s["id"] != "icexiv-heuristic-20ms") or s["id"] in ("craftzero-v2-512", "craftzero-v2-0") else "normal",
                fill=C_TEXT,
            )

            x_t = ax_of(tgt_pct)
            x_u = ax_of(util_pct)
            delta = util_pct - tgt_pct
            if abs(x_u - x_t) > 2.0:
                svg.line(x_t, cy, x_u, cy, stroke=fill_col, stroke_width=2.6, opacity=0.65)
            svg.circle(x_t, cy, 4.4, fill="#FFFFFF", stroke="#475569", stroke_width=1.8)
            svg.circle(x_u, cy, 5.0, fill=fill_col if not is_pr_hi else "#059669", stroke="#FFFFFF", stroke_width=1.2)

            d_col = "#047857" if is_pr_hi else (fill_col if delta >= 5.0 else C_TEXT)
            svg.text(
                ax_c + aw_c - 14.0, cy + 3.6,
                f"{tgt_pct:4.1f}→{util_pct:4.1f}% (+{delta:.1f}pp)" if delta >= 0.05 else f"{tgt_pct:4.1f}→{util_pct:4.1f}% (0.0pp)",
                size=9.2, weight="bold" if is_pr_hi or i < 5 else "normal",
                fill=d_col, anchor="end", font=FONT_MONO,
            )

    a1_ids = [
        "sirencraft-2ply", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-puct-20ms", "icexiv-pure-rl",
        "craftzero-v2-512", "craftzero-v2-0", "artisan-standard", "icexiv-heuristic-20ms",
        "raphael-optimal", "craftimizer-macro", "craftimizer-step-50ms",
    ]
    a1_items = []
    for s in pick_by_ids(solvers, a1_ids):
        st = s["stats"]
        if st["target_success_rate"] is None or st["mean_utility"] is None:
            continue
        suf = f" ({st['recipes_supported']}常规)" if st["recipes_supported"] < n_tot else ""
        a1_items.append((s, st["target_success_rate"] * 100.0, st["mean_utility"] * 100.0, suf))
    a1_items.sort(key=lambda x: -x[2])

    a2_ids = [
        "sirencraft-2ply", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-puct-20ms", "icexiv-pure-rl",
        "craftzero-v2-512", "craftzero-v2-0", "icexiv-heuristic-20ms", "artisan-expert",
        "craftimizer-step-50ms", "raphael-optimal",
    ]
    a2_items = []
    for s in pick_by_ids(solvers, a2_ids):
        st = s["stats"]
        if st["expert_target_success"] is None or st["expert_utility"] is None:
            continue
        suf = f" ({st['expert_supported']}/{n_exp})" if st["expert_supported"] < n_exp else ""
        a2_items.append((s, st["expert_target_success"] * 100.0, st["expert_utility"] * 100.0, suf))
    a2_items.sort(key=lambda x: -x[2])

    _draw_dumbbell_block(f"全集 {n_tot} 题（按规则综合得分降序）", ay_c + 84.0, 326.0, a1_items, "#0F4C81")
    ae_exp_n = by_id["artisan-expert"]["stats"]["expert_supported"] if "artisan-expert" in by_id else 0
    _draw_dumbbell_block(f"高难 {n_exp} 题（按高难规则得分降序；Artisan Expert 覆盖 Lv90+ {ae_exp_n} 题）", ay_c + 454.0, 294.0, a2_items, "#0369A1")

    # Summary callout inside bottom of Panel A
    pr_s = by_id.get("icexiv-pure-rl", {}).get("stats")
    cz_s = by_id.get("craftzero-v2-512", {}).get("stats")
    if pr_s and cz_s and pr_s["mean_utility"] is not None and cz_s["mean_utility"] is not None:
        a_note = (
            f"规则综合得分对照：icexiv craft-rl-v1-1231 Pure RL（全集 {pr_s['mean_utility']*100:.1f}% / 高难 {pr_s['expert_utility']*100:.1f}%）"
            f"；CraftZero v2 512（全集 {cz_s['mean_utility']*100:.1f}% / 高难 {cz_s['expert_utility']*100:.1f}%，单阈值目标）。"
        )
        svg.rect(ax_c + 14.0, ay_c + ah_c - 42.0, aw_c - 28.0, 30.0, fill="#ECFDF5", stroke="#6EE7B7", stroke_width=0.9, rx=5.0)
        svg.text(ax_c + 24.0, ay_c + ah_c - 23.0, a_note, size=9.4, weight="bold", fill="#047857")

    # ==================== PANEL B (TOP RIGHT): 18 MULTI-TIER STACKED BARS ====================
    bx_c, by_c, bw_c, bh_c = 812.0, 82.0, 760.0, 412.0
    svg.rect(bx_c, by_c, bw_c, bh_c, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    svg.text(bx_c + 16.0, by_c + 26.0, f"B. {n_multi} 道多档收藏品分层（金档 / 保底 / 未达标）", size=13.2, weight="bold", fill=C_TEXT)

    # Legend for Panel B
    blx = bx_c + 18.0
    bly = by_c + 47.0
    for fcol, flbl in [
        ("#059669", "最高金档 (top_tier)"),
        ("#F59E0B", "仅达保底档 (铜·银)"),
        ("#E2E8F0", "未达保底档"),
    ]:
        svg.rect(blx, bly - 9.0, 14.0, 10.0, fill=fcol, stroke="#94A3B8" if fcol == "#E2E8F0" else "none", stroke_width=0.7, rx=2.0)
        svg.text(blx + 19.0, bly, flbl, size=9.8, fill=C_TEXT)
        blx += 24.0 + estimate_text_width(flbl, 9.8) + 14.0

    b_bar_x = bx_c + 220.0
    b_bar_w = 344.0
    b_val_x = bx_c + bw_c - 14.0
    b_y0 = by_c + 72.0
    b_ph = 310.0

    svg.text(b_val_x, b_y0 - 7.0, "金档 / 保底 / 规则分", size=9.4, fill=C_MUTED, anchor="end", font=FONT_MONO)
    svg.rect(b_bar_x, b_y0, b_bar_w, b_ph, fill=C_PLOT_BG, stroke=C_BORDER, stroke_width=1.0)
    for gv in [0, 25, 50, 75, 100]:
        gx = b_bar_x + (gv / 100.0) * b_bar_w
        svg.line(gx, b_y0, gx, b_y0 + b_ph, stroke=C_GRID, stroke_width=1.0)
        svg.text(gx, b_y0 + b_ph + 15.0, f"{gv}%", size=9.3, fill=C_SUBTEXT, anchor="middle", font=FONT_MONO)

    b_ids = [
        "sirencraft-2ply", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-pure-rl",
        "craftzero-v2-512", "craftzero-v2-0", "artisan-expert", "icexiv-heuristic-20ms",
        "artisan-standard", "craftimizer-step-50ms", "raphael-optimal",
    ]
    b_solvers = [s for s in pick_by_ids(solvers, b_ids) if s["stats"]["collectable_supported"] > 0]
    b_solvers.sort(key=lambda s: -(s["stats"]["collectable_utility"] or 0.0))

    def _fmt_b(v: float) -> str:
        return f"{v:.1f}"

    b_rh = b_ph / max(1, len(b_solvers))
    for i, s in enumerate(b_solvers):
        st = s["stats"]
        cy = b_y0 + (i + 0.5) * b_rh
        if i % 2 == 1:
            svg.rect(b_bar_x + 1.0, cy - b_rh / 2.0, b_bar_w - 2.0, b_rh, fill="#F1F5F9", opacity=0.40)

        cov_suf = f" ({st['collectable_supported']}/{n_multi})" if st["collectable_supported"] < n_multi else ""
        svg.circle(bx_c + 16.0, cy, 3.6, fill=s["color"])
        svg.text(
            bx_c + 25.0, cy + 3.6, f"{s['compact']}{cov_suf}",
            size=9.2, weight="bold" if (s["family"] == 1 and s["id"] != "icexiv-heuristic-20ms") or s["id"] in ("craftzero-v2-512", "craftzero-v2-0") else "normal",
            fill=C_TEXT,
        )

        top_p = (st["collectable_top_tier"] or 0.0) * 100.0
        any_p = max(top_p, (st["collectable_any_tier"] or 0.0) * 100.0)
        util_p = (st["collectable_utility"] or 0.0) * 100.0
        mid_p = max(0.0, any_p - top_p)
        miss_p = max(0.0, 100.0 - any_p)

        bh = 15.0
        by_bar = cy - bh / 2.0
        w_top = b_bar_w * top_p / 100.0
        w_mid = b_bar_w * mid_p / 100.0
        w_miss = max(0.0, b_bar_w - w_top - w_mid)
        if w_top > 0.3:
            svg.rect(b_bar_x, by_bar, w_top, bh, fill="#059669", rx=1.5)
        if w_mid > 0.3:
            svg.rect(b_bar_x + w_top, by_bar, w_mid, bh, fill="#F59E0B", rx=1.0)
        if w_miss > 0.3:
            svg.rect(b_bar_x + w_top + w_mid, by_bar, w_miss, bh, fill="#E2E8F0", rx=1.0)

        svg.text(
            b_val_x, cy + 3.6,
            f"{_fmt_b(top_p)} / {_fmt_b(any_p)} / {_fmt_b(util_p)}%",
            size=9.1, weight="bold" if i < 5 else "normal", fill=C_TEXT, anchor="end", font=FONT_MONO,
        )

    # ==================== PANEL C (BOTTOM RIGHT): 4-CATEGORY OBJECTIVE MATRIX ====================
    cx_c, cy_c, cw_c, ch_c = 812.0, 512.0, 760.0, 394.0
    svg.rect(cx_c, cy_c, cw_c, ch_c, fill="#FFFFFF", stroke=C_BORDER, stroke_width=1.1, rx=8.0)
    c_cols = [
        (f"HQ 配方 ({n_hq})", "期望概率 mean_hq_prob", "hq_mean_prob", "hq_supported", n_hq),
        (f"多档收藏品 ({n_coll_t})", "阶梯得分 utility", "coll_tiers_utility", "coll_tiers_supported", n_coll_t),
    ]
    if n_cos_c > 0:
        c_cols.append((f"宇宙探索 ({n_cos_c})", "阶梯得分 utility", "cosmic_coll_utility", "cosmic_coll_supported", n_cos_c))
    c_cols.append((f"硬门槛高难 ({n_hard})", "达标率 target", "hard_target_success", "hard_supported", n_hard))
    c_lbl_w = 224.0
    c_x0 = cx_c + c_lbl_w
    c_col_w = (cw_c - c_lbl_w - 16.0) / len(c_cols)
    c_y0 = cy_c + 72.0
    c_solvers = pick_by_ids(solvers, [
        "sirencraft-2ply", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-puct-20ms", "icexiv-pure-rl",
        "craftzero-v2-512", "craftzero-v2-0", "icexiv-heuristic-20ms", "artisan-standard", "artisan-expert",
        "raphael-optimal", "craftimizer-step-50ms",
    ])
    svg.text(cx_c + 16.0, cy_c + 26.0, f"C. {n_cat_obj} 类品质目标分项表现（{len(c_solvers)} 核心求解器）", size=13.2, weight="bold", fill=C_TEXT)
    c_rh = (ch_c - 86.0) / max(1, len(c_solvers))

    for ci, (t1, t2, _, _, _) in enumerate(c_cols):
        ccx = c_x0 + (ci + 0.5) * c_col_w
        svg.text(ccx, c_y0 - 20.0, t1, size=10.2, weight="bold", fill=C_TEXT, anchor="middle")
        svg.text(ccx, c_y0 - 7.0, t2, size=8.6, fill=C_MUTED, anchor="middle")

    for ri, s in enumerate(c_solvers):
        ry = c_y0 + ri * c_rh
        cy = ry + c_rh / 2.0
        svg.circle(cx_c + 16.0, cy, 3.6, fill=s["color"])
        svg.text(
            cx_c + 25.0, cy + 3.6, s["compact"],
            size=9.3, weight="bold" if (s["family"] == 1 and s["id"] != "icexiv-heuristic-20ms") or s["id"] in ("craftzero-v2-512", "craftzero-v2-0") else "normal",
            fill=C_TEXT,
        )
        st = s["stats"]
        for ci, (_, _, val_k, sup_k, tot_n) in enumerate(c_cols):
            cell_x = c_x0 + ci * c_col_w
            sup_c = int(st[sup_k])
            val = st[val_k]
            if sup_c == 0 or val is None:
                svg.rect(cell_x + 2.0, ry + 1.5, c_col_w - 4.0, c_rh - 3.0, fill=C_UNSUP_BG, rx=3.0)
                svg.text(cell_x + c_col_w / 2.0, cy + 3.8, "—", size=11.0, fill=C_UNSUP_TEXT, anchor="middle")
            else:
                pct = val * 100.0
                bg, fg = heatmap_color(pct)
                svg.rect(cell_x + 2.0, ry + 1.5, c_col_w - 4.0, c_rh - 3.0, fill=bg, rx=3.0)
                if sup_c < tot_n:
                    svg.text(cell_x + c_col_w / 2.0, cy + 0.0, f"{pct:.1f}%", size=9.8, weight="bold", fill=fg, anchor="middle", font=FONT_MONO)
                    svg.text(cell_x + c_col_w / 2.0, ry + c_rh - 2.8, f"({sup_c}/{tot_n})", size=8.2, fill=fg, anchor="middle", font=FONT_MONO)
                else:
                    svg.text(cell_x + c_col_w / 2.0, cy + 3.8, f"{pct:.1f}%", size=10.2, weight="bold", fill=fg, anchor="middle", font=FONT_MONO)

    svg.text(
        30, H - 14.0,
        f"计分规则：HQ {n_hq} 题 = FF14 官方非线性 HQ 概率查表；2/3 档收藏品 {n_multi} 题 = 阶梯得分（2 档 {{0, 0.5, 1}}，3 档 {{0, 1/3, 2/3, 1}}）；硬门槛高难 {n_hard} 题 = 低于 min_quality 归 0。",
        size=10.4, fill=C_SUBTEXT,
    )
    save_svg_and_png(svg, "fig9_objective_scoring_and_tiers", out, png_width=2880)


# =============================================================================
# CSV Tables Generation (5 CSVs)
# =============================================================================

def fmt_opt(val: float | None, digits: int = 2, scale: float = 1.0) -> str:
    if val is None:
        return ""
    return f"{val * scale:.{digits}f}"


def write_csv_tables(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    paired_stats: list[dict[str, Any]],
    sens_rows: list[dict[str, Any]],
    waterway: dict[str, dict[str, dict[str, Any]]],
    out: OutputPaths,
    ww_tests: list[dict[str, Any]] | None = None,
) -> list[str]:
    out.tables_dir.mkdir(parents=True, exist_ok=True)
    fam_name = {fid: fn for fid, fn, _, _ in FAMILIES}
    written: list[str] = []

    # 1. overall_summary.csv
    with (out.tables_dir / "overall_summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        has_cosmic = any(bool(r.get("is_cosmic")) for r in recipes)
        header = [
            "solver_id", "solver_label", "family", "mode",
            "recipes_supported", "effective_supported", "broken_count", "unsupported_count",
            "recipes_total", "support_rate_pct", "effective_support_rate_pct",
            "completion_rate_pct", "target_success_rate_pct",
            "target_success_ci_lo_pct", "target_success_ci_hi_pct",
            "mean_quality_ratio_pct", "mean_steps",
            "expert_supported", "expert_effective_supported", "expert_broken", "expert_total",
            "expert_target_success_pct", "expert_ci_lo_pct", "expert_ci_hi_pct", "expert_mean_steps",
        ]
        if has_cosmic:
            header += ["cosmic_supported", "cosmic_total", "cosmic_target_success_pct"]
        header += [
            "aqueduct_supported", "aqueduct_total", "aqueduct_target_success_pct",
            "latency_kind", "mean_latency_ms", "mean_episode_wall_ms",
            "cpu_unit", "mean_cpu_per_episode_ms", "expert_cpu_per_episode_ms",
            "mean_cpu_amortized_per_episode_ms", "total_cpu_core_ms",
            "peak_rss_mib_max", "peak_rss_mib_mean",
            "max_threads", "illegal_count", "timeout_count", "max_steps_hits",
            "max_steps_cap", "episodes_normal", "episodes_expert", "seed_isolation",
            "last_supported_patch",
            "mean_utility_pct", "expert_utility_pct",
            "collectable_supported", "collectable_any_tier_pct", "collectable_top_tier_pct", "collectable_utility_pct",
            "hq_supported", "hq_mean_prob_pct",
            "collectable_tiers_utility_pct",
        ]
        if has_cosmic:
            header.append("cosmic_collectable_utility_pct")
        header.append("hard_threshold_target_pct")
        w.writerow(header)
        for s in solvers:
            st = s["stats"]
            ov_ci = st["target_success_ci"]
            ex_ci = st["expert_target_ci"]
            row = [
                s["id"], s["label"], fam_name[s["family"]], s["mode"],
                st["recipes_supported"], st["recipes_effective_supported"], st["recipes_broken"], st["recipes_unsupported"],
                st["recipes_total"], fmt_opt(st["support_rate"], 1, 100.0), fmt_opt(st["effective_support_rate"], 1, 100.0),
                fmt_opt(st["completion_rate"], 2, 100.0), fmt_opt(st["target_success_rate"], 2, 100.0),
                fmt_opt(ov_ci[0], 2, 100.0) if ov_ci else "", fmt_opt(ov_ci[1], 2, 100.0) if ov_ci else "",
                fmt_opt(st["mean_quality_ratio"], 2, 100.0), fmt_opt(st["mean_steps"], 2),
                st["expert_supported"], st["expert_effective_supported"], st["expert_broken"], st["expert_total"],
                fmt_opt(st["expert_target_success"], 2, 100.0),
                fmt_opt(ex_ci[0], 2, 100.0) if ex_ci else "", fmt_opt(ex_ci[1], 2, 100.0) if ex_ci else "",
                fmt_opt(st["expert_mean_steps"], 2),
            ]
            if has_cosmic:
                row += [st["cosmic_supported"], st["cosmic_total"], fmt_opt(st["cosmic_target_success"], 2, 100.0)]
            row += [
                st["aqueduct_supported"], st["aqueduct_total"], fmt_opt(st["aqueduct_target_success"], 2, 100.0),
                st["latency_kind"], fmt_opt(st["mean_latency_ms"], 3), fmt_opt(st["mean_episode_wall_ms"], 3),
                st["cpu_unit_csv"], fmt_opt(st["mean_cpu_per_episode_ms"], 2), fmt_opt(st["expert_cpu_per_episode_ms"], 2),
                fmt_opt(st["mean_cpu_amortized_per_episode_ms"], 2), fmt_opt(st["total_cpu_core_ms"], 1),
                fmt_opt(st["peak_rss_mib_max"], 2), fmt_opt(st["peak_rss_mib_mean"], 2),
                st["max_threads"], st["illegal_count"], st["timeout_count"], st["max_steps_hits"],
                st["max_steps_cap"], st["episodes_normal"], st["episodes_expert"], st["seed_isolation"],
                st["last_sup_patch"] or "",
                fmt_opt(st["mean_utility"], 2, 100.0), fmt_opt(st["expert_utility"], 2, 100.0),
                st["collectable_supported"],
                fmt_opt(st["collectable_any_tier"], 2, 100.0),
                fmt_opt(st["collectable_top_tier"], 2, 100.0),
                fmt_opt(st["collectable_utility"], 2, 100.0),
                st["hq_supported"], fmt_opt(st["hq_mean_prob"], 2, 100.0),
                fmt_opt(st["coll_tiers_utility"], 2, 100.0),
            ]
            if has_cosmic:
                row.append(fmt_opt(st["cosmic_coll_utility"], 2, 100.0))
            row.append(fmt_opt(st["hard_target_success"], 2, 100.0))
            w.writerow(row)
    written.append("overall_summary.csv")

    # 2. by_zone_target_success.csv
    with (out.tables_dir / "by_zone_target_success.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        header = ["solver_id", "solver_label", "family", "mode", "effective_supported", "broken_count"]
        for zd in ZONE_DEFS:
            header.append(f"{zd['csv']}_达标率pct")
            header.append(f"{zd['csv']}_覆盖")
            header.append(f"{zd['csv']}_失效数")
        w.writerow(header)
        for s in solvers:
            row = [
                s["id"], s["label"], fam_name[s["family"]], s["mode"],
                s["stats"]["recipes_effective_supported"], s["stats"]["recipes_broken"],
            ]
            for zd in ZONE_DEFS:
                zs = s["zones"][zd["key"]]
                row.append(fmt_opt(zs["target_success"], 2, 100.0) if zs["supported"] > 0 else "")
                row.append(f"{zs['effective_supported']}/{zs['total']}")
                row.append(zs["broken"])
            w.writerow(row)
    written.append("by_zone_target_success.csv")

    # 3. per_recipe_matrix.csv
    with (out.tables_dir / "per_recipe_matrix.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow([
            "recipe_index", "recipe_id_key", "game_recipe_id", "patch", "expansion", "zone",
            "name_zh", "is_expert", "solver_id", "solver_label", "mode",
            "supported", "effective_status", "unsupported_reason", "broken_reason",
            "episodes_run", "target_success_rate_pct", "completion_rate_pct", "mean_quality_ratio_pct",
            "mean_steps", "max_steps_hits", "latency_ms", "cpu_per_episode_ms",
            "cpu_core_ms_per_recipe", "peak_rss_mib",
        ])
        for ri, r_ds in enumerate(recipes):
            zk = recipe_zone_key(r_ds)
            for s in solvers:
                row = s["per_recipe"][ri]
                sup = bool(row.get("supported"))
                eff = row["_effective_status"]
                w.writerow([
                    ri, r_ds["id"], r_ds["recipe_id"], r_ds["patch"], r_ds["expansion"], zk,
                    r_ds["name_zh"], int(bool(r_ds["is_expert"])),
                    s["id"], s["label"], s["mode"],
                    int(sup), eff,
                    "" if sup else (row.get("unsupported_reason") or ""),
                    row.get("broken_reason") or "",
                    int(row.get("episodes_run") or 0),
                    fmt_opt(row.get("target_success_rate"), 2, 100.0) if sup else "",
                    fmt_opt(row.get("completion_rate"), 2, 100.0) if sup else "",
                    fmt_opt(row.get("mean_quality_ratio"), 2, 100.0) if sup else "",
                    fmt_opt(row.get("mean_steps"), 2) if sup else "",
                    int(row.get("max_steps_hits") or 0),
                    fmt_opt(row.get("_effective_latency_ms"), 3) if sup else "",
                    fmt_opt(row.get("_cpu_per_episode_ms"), 2) if sup else "",
                    fmt_opt(row.get("cpu_core_ms_per_recipe"), 1) if sup else "",
                    fmt_opt(row.get("peak_rss_mib"), 2) if sup else "",
                ])
    written.append("per_recipe_matrix.csv")

    # 4. statistical_tests.csv
    with (out.tables_dir / "statistical_tests.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow([
            "test_type", "scope", "solver_a_id", "solver_a", "solver_b_id", "solver_b",
            "n_paired", "mean_a_pct", "mean_b_pct", "diff_pp", "ci_lo_pp", "ci_hi_pp",
            "wins_a", "ties", "wins_b", "significant_95", "verdict",
            "p_boot_two_sided", "p_holm", "significant_holm_95", "verdict_holm",
            "bootstrap_B", "seed",
        ])
        for p in paired_stats:
            w.writerow([
                "paired_bootstrap", p["scope"], p["solver_a_id"], p["solver_a"], p["solver_b_id"], p["solver_b"],
                p["n_paired"], fmt_opt(p["mean_a_pct"], 2), fmt_opt(p["mean_b_pct"], 2),
                fmt_opt(p["diff_pp"], 2), fmt_opt(p["ci_lo_pp"], 2), fmt_opt(p["ci_hi_pp"], 2),
                p["wins_a"], p["ties"], p["wins_b"], int(bool(p["significant"])), p["verdict"],
                fmt_opt(p.get("p_boot"), 4), fmt_opt(p.get("p_holm"), 4),
                int(bool(p.get("significant_holm"))), p.get("verdict_holm", ""),
                BOOTSTRAP_B, BOOTSTRAP_SEED,
            ])
        for s in solvers:
            st = s["stats"]
            if st["expert_target_ci"] is not None:
                w.writerow([
                    "solver_bootstrap_ci", "expert", s["id"], s["short"], "", "",
                    st["expert_supported"], fmt_opt(st["expert_target_success"], 2, 100.0), "",
                    "", fmt_opt(st["expert_target_ci"][0], 2, 100.0), fmt_opt(st["expert_target_ci"][1], 2, 100.0),
                    "", "", "", "", "95% CI", "", "", "", "", BOOTSTRAP_B, BOOTSTRAP_SEED,
                ])
            if st["target_success_ci"] is not None:
                w.writerow([
                    "solver_bootstrap_ci", "overall", s["id"], s["short"], "", "",
                    st["recipes_supported"], fmt_opt(st["target_success_rate"], 2, 100.0), "",
                    "", fmt_opt(st["target_success_ci"][0], 2, 100.0), fmt_opt(st["target_success_ci"][1], 2, 100.0),
                    "", "", "", "", "95% CI", "", "", "", "", BOOTSTRAP_B, BOOTSTRAP_SEED,
                ])
        by_id_csv = {s["id"]: s for s in solvers}
        ww_tests_csv = ww_tests if ww_tests is not None else compute_waterway_tests(waterway, by_id_csv)
        for wt in ww_tests_csv:
            w.writerow([
                "waterway_200ep_mcnemar", f"{WATERWAY_RECIPE_ID}:{wt['orb']}",
                wt["solver_a_id"], wt["solver_a"], wt["solver_b_id"], wt["solver_b"],
                wt["n_episodes"], fmt_opt(wt["pct_a"], 2), fmt_opt(wt["pct_b"], 2),
                fmt_opt(wt["diff_pp"], 2), fmt_opt(wt["ci_lo_pp"], 2), fmt_opt(wt["ci_hi_pp"], 2),
                wt["b_only_a"] if wt["b_only_a"] is not None else "",
                (wt["n_episodes"] - wt["b_only_a"] - wt["c_only_b"]) if wt["b_only_a"] is not None else "",
                wt["c_only_b"] if wt["c_only_b"] is not None else "",
                int(bool(wt["significant"])), wt["verdict"],
                fmt_opt(wt["p_value"], 4), fmt_opt(wt.get("p_holm"), 4),
                int(bool(wt.get("significant_holm"))), wt.get("verdict_holm", ""),
                BOOTSTRAP_B, BOOTSTRAP_SEED,
            ])
    written.append("statistical_tests.csv")

    # 5. orb_sensitivity.csv (when community or waterway data exists)
    if sens_rows or waterway:
        with (out.tables_dir / "orb_sensitivity.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow([
                "section", "solver_id", "solver_label", "scope", "n_items",
                "dataset_pct", "community_pct", "delta_comm_minus_ds_pp",
                "ci_lo", "ci_hi", "verdict_or_note",
                "dataset_steps", "community_steps", "max_steps_hits",
            ])
            for r in sens_rows:
                for sk, slbl in [("expert", "expert"), ("overall", "overall")]:
                    sub = r[sk]
                    if sub["n"] == 0:
                        continue
                    w.writerow([
                        "orb_sensitivity", r["solver_id"], r["short"], slbl, sub["n"],
                        fmt_opt(sub["dataset_pct"], 2), fmt_opt(sub["community_pct"], 2),
                        fmt_opt(sub["delta_pp"], 2), fmt_opt(sub["ci_lo_pp"], 2), fmt_opt(sub["ci_hi_pp"], 2),
                        sub["verdict"], "", "", "",
                    ])
            by_id = {s["id"]: s for s in solvers}
            for sid in sorted(waterway.keys()):
                short = by_id[sid]["short"] if sid in by_id else sid
                for orb in ("dataset", "community"):
                    rec = waterway[sid].get(orb)
                    if not rec:
                        continue
                    w.writerow([
                        "waterway_200ep", sid, short, f"{WATERWAY_RECIPE_ID}:{orb}", rec["episodes_run"],
                        fmt_opt(rec["target_success_rate"], 2, 100.0) if orb == "dataset" else "",
                        fmt_opt(rec["target_success_rate"], 2, 100.0) if orb == "community" else "",
                        "", fmt_opt(rec["wilson_lo"], 2, 100.0), fmt_opt(rec["wilson_hi"], 2, 100.0),
                        f"Wilson 95% CI (comp={rec['completion_rate']*100:.1f}%)",
                        fmt_opt(rec["mean_steps"], 2) if orb == "dataset" else "",
                        fmt_opt(rec["mean_steps"], 2) if orb == "community" else "",
                        rec["max_steps_hits"],
                    ])
        written.append("orb_sensitivity.csv")

    return written


# =============================================================================
# docs/reports/single-craft.md Generation (Plain, Objective Developer Chinese)
# =============================================================================

def md_pct(val: float | None, digits: int = 1) -> str:
    return "—" if val is None else f"{val * 100.0:.{digits}f}%"


def write_report(
    ds: dict[str, Any],
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    paired_stats: list[dict[str, Any]],
    sens_rows: list[dict[str, Any]],
    waterway: dict[str, dict[str, dict[str, Any]]],
    has_fig8: bool,
    csv_files: list[str],
    out: OutputPaths,
    ww_tests: list[dict[str, Any]] | None = None,
) -> None:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    rmeta = summarize_run_meta(solvers)
    fam_name = {fid: fn for fid, fn, _, _ in FAMILIES}
    n_solvers = len(solvers)
    n_total = len(recipes)
    n_expert = sum(1 for r in recipes if r["is_expert"])
    n_normal = n_total - n_expert
    by_id = {s["id"]: s for s in solvers}

    lines: list[str] = []
    lines.append("# FF14 2.0–7.55 常规单炉求解器评测报告\n")
    lines.append(
        f"> 生成时间：{now_str} ｜ 数据集：`dataset/recipes_2x_to_7x.json`（{n_total} 道互异非宇宙配方：2.0 ARR → 7.55 DT）｜ "
        f"求解器：**{n_solvers}** 个 ｜ 步数上限：`max_steps={rmeta['max_steps_str']}` ｜ 局数：`{rmeta['ep_normal_str']} 普通 / {rmeta['ep_expert_str']} 高难`\n"
    )

    # --- Executive Summary: 核心发现与结论梳理 ---
    lines.append("## 核心发现与结论梳理\n")
    def _top_pair(scope_key: str, id_a: str, id_b: str) -> dict[str, Any] | None:
        return next((p for p in paired_stats if p["scope"] == scope_key and p["solver_a_id"] == id_a and p["solver_b_id"] == id_b), None)

    sh50 = by_id.get("icexiv-sh-det-50ms", {}).get("stats")
    sh20 = by_id.get("icexiv-sh-det-20ms", {}).get("stats")
    puct20 = by_id.get("icexiv-puct-20ms", {}).get("stats")
    pure_rl = by_id.get("icexiv-pure-rl", {}).get("stats")
    sc2 = by_id.get("sirencraft-2ply", {}).get("stats")
    cz = by_id.get("craftzero-v2-512", {}).get("stats")
    cz0 = by_id.get("craftzero-v2-0", {}).get("stats")
    ro = by_id.get("raphael-optimal", {}).get("stats")
    bc = by_id.get("bestcraft-dp", {}).get("stats")
    p_sh50_cz_all = _top_pair("overall", "icexiv-sh-det-50ms", "craftzero-v2-512")
    p_sh50_cz_exp = _top_pair("expert", "icexiv-sh-det-50ms", "craftzero-v2-512")
    p_sc_sh50_all = _top_pair("overall", "sirencraft-2ply", "icexiv-sh-det-50ms")
    p_sc_sh50_exp = _top_pair("expert", "sirencraft-2ply", "icexiv-sh-det-50ms")

    if sh50 and sh20 and puct20 and cz:
        cz_cmp_clause = ""
        if p_sh50_cz_all and p_sh50_cz_exp:
            cz_cmp_clause = (
                f"（`SH-Det 50ms` 相对 `CraftZero v2 512` 全集 {fmt_diff_pp(p_sh50_cz_all['diff_pp'])} `p_holm={p_sh50_cz_all['p_holm']:.4f}`、"
                f"高难 {fmt_diff_pp(p_sh50_cz_exp['diff_pp'])} `p_holm={p_sh50_cz_exp['p_holm']:.4f}`）"
            )
        sc_clause = ""
        if sc2:
            sc_exp_sig = f"（相对 `SH-Det 50ms` 高难 {fmt_diff_pp(p_sc_sh50_exp['diff_pp'])}，`p_holm={p_sc_sh50_exp['p_holm']:.4f}`，{p_sc_sh50_exp['verdict_holm']}）" if p_sc_sh50_exp else ""
            sc_clause = f"`SirenCraft 2-ply` 全集 **{md_pct(sc2['target_success_rate'])}** / 高难 **{md_pct(sc2['expert_target_success'])}**{sc_exp_sig}；"
        cz0_clause = (
            f"，纯网 `CraftZero v2 Pure Net` 为全集 **{md_pct(cz0['target_success_rate'])}** / 高难 **{md_pct(cz0['expert_target_success'])}**"
            if cz0 else ""
        )
        lines.append(
            f"- **全集与高难达标率分层**：在全部 {n_total} 道互异配方（{n_normal} 常规 + {n_expert} 高难）上，{sc_clause}`icexiv` 三档搜索（`SH-Det 50ms / 20ms`、`PUCT 20ms`）全集达标率为 **{md_pct(sh50['target_success_rate'])} / {md_pct(sh20['target_success_rate'])} / {md_pct(puct20['target_success_rate'])}**（高难 **{md_pct(sh50['expert_target_success'])} / {md_pct(sh20['expert_target_success'])} / {md_pct(puct20['expert_target_success'])}**），`CraftZero v2 512` 为全集 **{md_pct(cz['target_success_rate'])}** / 高难 **{md_pct(cz['expert_target_success'])}**{cz_cmp_clause}{cz0_clause}。"
        )
    if pure_rl and sh50 and cz and ro:
        sc_res = (
            f"；`SirenCraft 2-ply`（单线程 C#/.NET 10）单步延迟 **{fmt_ms_short(sc2['mean_latency_ms'])}**、峰值内存 **{fmt_rss_short(sc2['peak_rss_mib_max'])}**、高难单局 CPU **{fmt_ms_short(sc2['expert_cpu_per_episode_ms'], '/局')}**"
            if sc2 else ""
        )
        cz0_res = (
            f"；纯网 `CraftZero v2 Pure Net` 单步延迟 **{fmt_ms_short(cz0['mean_latency_ms'])}**、峰值内存 **{fmt_rss_short(cz0['peak_rss_mib_max'])}**、高难单局 CPU **{fmt_ms_short(cz0['expert_cpu_per_episode_ms'], '/局')}**"
            if cz0 else ""
        )
        lines.append(
            f"- **延迟、CPU 与内存开销权衡**：纯策略网络 `icexiv Pure RL` 单步延迟 **{fmt_ms_short(pure_rl['mean_latency_ms'])}**、峰值内存 **{fmt_rss_short(pure_rl['peak_rss_mib_max'])}**、高难单局 CPU **{fmt_ms_short(pure_rl['expert_cpu_per_episode_ms'], '/局')}**，高难达标率 **{md_pct(pure_rl['expert_target_success'])}**；叠加 20–50ms 在线搜索后内存保持在 **{fmt_rss_short(sh20['peak_rss_mib_max'])}–{fmt_rss_short(sh50['peak_rss_mib_max'])}**{sc_res}；`CraftZero v2 512`（无表模式）峰值内存 **{fmt_rss_short(cz['peak_rss_mib_max'])}**、高难单局 CPU **{fmt_ms_short(cz['expert_cpu_per_episode_ms'], '/局')}**{cz0_res}；确定性求宏工具 `Raphael-RS Optimal` 峰值内存 **{fmt_rss_short(ro['peak_rss_mib_max'])}**。"
        )
    if pure_rl and cz:
        sc_util = f"、`SirenCraft 2-ply` 为 **{md_pct(sc2['mean_utility'])}**" if sc2 else ""
        lines.append(
            f"- **真实品质规则得分（`mean_utility`）与球色敏感性**：按游戏内真实 HQ 概率与收藏品阶梯得分计算，`icexiv` 四档位于 **{md_pct(pure_rl['mean_utility'])}–{md_pct(sh50['mean_utility'])}**{sc_util}，`CraftZero v2 512` 为 **{md_pct(cz['mean_utility'])}**；将 6.x/7.x 球色权重由 `cn_live_755` 校准口径切换至社区权重（`community`）后，{len(sens_rows)} 个对照求解器的整体排序保持稳定，7.55 水道 200 局对照见第 6 节。"
        )
    if bc:
        lines.append(
            f"- **覆盖范围、静默失效与赛道边界**：`BestCraft DP` 在 {bc['recipes_broken']} 道 7.x 配方上输出 0 进展宏（已显式标为 `broken` 并与正常支持分离）；`Artisan Standard / Expert` 分别面向常规与 Lv90+ 高难；FCO / Teamcraft / AdvTouch 等历史宏求解器存在明确版本上限。涉及共享限定技能充能池与跨炉策略的 7.21–7.51 宇宙探索任务另见独立报告 [宇宙探索任务评测报告](cosmic-mission.md)。\n"
        )

    # --- Section 1 ---
    lines.append("## 1. 评测方法与统计口径\n")
    lines.append(f"- **配方集（{n_total} 道）**：包含 **{n_normal} 道常规与秘籍配方**和 **{n_expert} 道专家高难配方**，每道配方参数互异（7.55 水道取 1 道代表配方 `dt_7_55_aqueduct_5star`，裁衣/锻铁/炼金三职业数值完全相同）；另对水道单独执行 200 局高精对照（见第 6 节）。")
    lines.append(f"- **统一局数与步数上限**：全部 {n_solvers} 个求解器统一执行 **{rmeta['ep_normal_str']} 局常规 / {rmeta['ep_expert_str']} 局高难**，单局步数上限为 **`max_steps = {rmeta['max_steps_str']}`**（仅作防死循环护栏）。本次全集累计触顶 `max_steps_hits = {rmeta['total_max_steps_hits']}` 次，各求解器触顶明细见第 2 节总表。")
    lines.append(f"- **随机种子隔离**：采用 `{rmeta['seed_isolation']}` 域分离派生环境与求解器种子，默认公开跑分使用固定公开 salt（`\"ICEXIVV2\"`）以保证跨求解器同随机流可复现（仅作协议层防无意耦合，对抗盲测需在 CLI 传入 `--random-env-salt` 或私有 `--env-salt`）。")
    lines.append("- **状态球物理模型（11 态可观测）**：统一模拟器按 FF14 客户端可观测的 11 种状态球运行（常规 4 球 + 高难 7 球含 `Robust` 强韧，`Robust -> Sturdy` 100% 确定性转移、`GoodOmen -> Good` 100% 确定性转移，无隐状态假设）；所有适配器均直接接收真实可观测球色。默认 `dataset` 口径在 6.x/7.x 常规及 `flag=1523` 配方采用 `cn_live_755` 校准权重，第 6 节另提供 `community` 社区标准权重敏感性对照（同样保留 11 态可观测 `Robust`）。")
    lines.append(f"- **三态支持分类与聚合分母**：区分 **`supported`**（有效支持）、**`broken`**（0 进展失效，如返回不含进展动作的宏）与 **`unsupported`**（明确上报不支持）。`broken` 配方单独列出计数与清单；达标率/完工率在 `supported == true` 子集上计算，`mean_steps`、`expert_mean_steps` 及单位 CPU 核时在排除 `broken` 与全超时配方的有效子集上计算；`peak_rss_mib_max` 与 `total_cpu_core_ms` 在 `supported == true` 子集上聚合（排除拒绝不支持配方时的进程开销，因此部分覆盖求解器可能与原始 `runner` 全 {n_total} 题汇总略有差异）。")
    lines.append("- **CPU 核时单位说明**：在线求解器（`step`）按每局消耗统计（`ms/局` 或 `s/局` = `cpu_core_ms_per_recipe / episodes_run`）；静态宏求解器（`macro`）每配方仅求解一次宏并复用至全部对局，按单次求宏消耗统计（`ms/宏` 或 `s/宏` = `cpu_core_ms_per_recipe`），表格与图表均显式区分 `/局` 与 `/宏`（摊销至单局的均值另记录在 `overall_summary.csv` 的 `mean_cpu_amortized_per_episode_ms` 列）。")
    lines.append(f"- **统计置信区间与多重比较**：单求解器均达标率与头部两两对比采用按配方配对自助法（Paired Bootstrap，`B={BOOTSTRAP_B}`，`seed={BOOTSTRAP_SEED}`）计算名义 95% CI，并按范围执行 Holm-Bonferroni 校正；200 局水道单项采用 Wilson 95% CI，两两检验对头部在线求解器统一对比 `CraftZero v2 512` 执行精确配对 McNemar 检验与 Holm-Bonferroni 校正（每球色口径 `m={len(WATERWAY_COMPARE_VARIANTS)}`），不以 Wilson 区间是否重叠推论显著性。")
    lines.append("- **各求解器评测配置与约束透明披露**：")
    lines.append(f"  - **属性档位与动作触发范围（`era_bis`）**：38 动作协议完整启用，但在 `era_bis` 同期档位下全部 {n_total} 道非宇宙常规与高难配方均设 `specialist=false`、`splendorous_good_bonus=false` 且玩家等级与配方等级同级，因此 4 个技能（`HeartAndSoul`、`CarefulObservation`、`QuickInnovation`、`TrainedEye`）以及宇宙任务限定技能（`MaterialMiracle`、`StellarSteadyHand`）不在此 45 题单炉基准中触发；宇宙探索全部任务与限定技能独立归属宇宙探索任务赛道（`dataset/cosmic_missions_7x.json`）。")
    lines.append("  - **预算与线程配置**：`icexiv-craft`（锁定 `dba1c2c`，权重 `craft-rl-v1-1231.icxv`）单线程，分 `Pure RL`、`PUCT 20ms`、`SH-Det 20ms`、`SH-Det 50ms` 与无权重 `Heuristic 20ms`；`SirenCraft 2-ply`（`extrant/SirenCraft` 锁定 `07ef816`，纯 C# / .NET 10，权重 `expert.net` 394,248 B）采用官方默认单线程 2 层 Expectimax（`depth=2`、`width=6`、`Inner=2`、80% 剪枝，多档收藏品/HQ 启用分层阶梯估值）；`CraftZero v2`（`Loskh/CraftZero` 锁定 `5c765e0`，权重 `craftzero-v2-1230.safetensors`，`cz-policy-v2` 128 维纯 MDP 编码）采用单线程无表配置，分 `CraftZero v2 512`（官方默认 `v8-tablefree-default`，`--sims 512`，200k 节点确定性无表接管，`esc_soft` + `horizon_gate`）与 `CraftZero v2 Pure Net`（`--sims 0`，严格对齐上游 `Mode::Pure` 纯网络合法动作 argmax），均开放 `max_steps=250`，目标函数为单阈值 `target_quality`；`Artisan Standard` / `Artisan Expert` 采用默认 Lookahead 配置（4 线程）；`Craftimizer Step` 采用 `2 线程 / 50ms/步 / max_steps=60` 搜索深度上限；`Craftimizer Macro` 采用 `StepwiseGenetic / 4 线程 / 15s / max_steps=60`；`RURI C# Search` 采用单线程 `150ms/步` 上限；`BestCraft DP` 采用单线程 `use_waste_not=0` 与 `15s` 单宏超时；`Raphael-RS` 采用 `4 线程 / 20s` 超时（`Optimal` 6 GiB、`Backload` 5 GiB 内存上限）。")
    lines.append("  - **训练分布范围差异**：`icexiv craft-rl-v1-1231`、`SirenCraft`（`expert.net`）与 `CraftZero v2`（`craftzero-v2-1230.safetensors`，V2 多版本 + 合成配方训练集覆盖 Lv50–100）均面向跨版本多属性场景训练；`RURI G1 ONNX` 词表为 36 动作（不含 `TrainedFinesse`、`StellarSteadyHand`、`MaterialMiracle`）。\n")

    # --- Section 2 ---
    perf_hits_md, perf_host_md = _perf_source_summary(solvers)
    lines.append("## 2. 总体表现总榜\n")
    if perf_hits_md > 0:
        host_part = f"（基准机：`{perf_host_md}`）" if perf_host_md else ""
        lines.append(
            f"> 延迟与内存来源说明：下表「均值延迟」与「峰值 RSS」列优先采用 **1P 独占性能微基准**{host_part}（命中 {perf_hits_md}/{len(solvers)} 家，未命中者回退全量 JSON）；完工率、达标率、规则得分与步数仍严格来自全量分数 JSON。\n"
        )
    lines.append(
        f"| 求解器 | 分组 | 模式 | 有效 / 失效 / 不支持 | 全集完工率 | 全集达标率 (95% CI) | 规则得分 | 平均品质比 | 高难达标率 ({n_expert}题, 95% CI) | 高难均步数 | 触顶次数 | 均值延迟 | 单局/单宏 CPU | 峰值 RSS |"
    )
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

    ranked = sorted(
        solvers,
        key=lambda s: (
            -(s["stats"]["expert_target_success"] if s["stats"]["expert_supported"] == n_expert else -1.0),
            -(s["stats"]["target_success_rate"] or -1.0),
            s["id"],
        ),
    )
    for s in ranked:
        st = s["stats"]
        cov_s = f"{st['recipes_effective_supported']} / {st['recipes_broken']} / {st['recipes_unsupported']}"
        ov_s = f"**{md_pct(st['target_success_rate'])}** {fmt_ci_pct(st['target_success_ci'])}" if st["target_success_rate"] is not None else "—"
        if st["expert_supported"] > 0 and st["expert_target_success"] is not None:
            cov_tag = f" ({st['expert_supported']}/{n_expert})" if st["expert_supported"] < n_expert else ""
            ex_s = f"**{md_pct(st['expert_target_success'])}**{cov_tag} {fmt_ci_pct(st['expert_target_ci'])}"
        else:
            ex_s = "—"
        ex_steps = f"{st['expert_mean_steps']:.1f}" if st["expert_mean_steps"] is not None else "—"
        lines.append(
            f"| **{s['short']}** | {fam_name[s['family']]} | `{s['mode']}` | {cov_s} | "
            f"{md_pct(st['completion_rate'])} | {ov_s} | {md_pct(st['mean_utility'])} | {md_pct(st['mean_quality_ratio'])} | "
            f"{ex_s} | {ex_steps} | {st['max_steps_hits']} | {fmt_ms_short(st['mean_latency_ms'])} | "
            f"{fmt_ms_short(st['mean_cpu_per_episode_ms'], st['cpu_unit'])} | {fmt_rss_short(st['peak_rss_mib_max'])} |"
        )
    lines.append("")

    # --- Section 3: Statistical Significance ---
    n_exp_pairs = sum(1 for p in paired_stats if p["scope"] == "expert")
    n_all_pairs = sum(1 for p in paired_stats if p["scope"] == "overall")
    lines.append(f"## 3. 头部求解器统计显著性检验（Paired Bootstrap, B={BOOTSTRAP_B}）\n")
    lines.append(f"按配方配对重采样计算差值（A − B，单位 pp）及未校正名义 95% 置信区间（保留 2 位小数），并按范围（高难 {n_exp_pairs} 组 / 全集 {n_all_pairs} 组）执行 Holm-Bonferroni 多重比较校正；校正后未达 0.05 或名义区间跨 0 均不应按小数点差做硬排序。\n")
    lines.append("| 范围 | 对比组 (A vs B) | 配对题数 | A 均值 | B 均值 | 差值 (A−B) | 名义 95% CI (pp) | 胜 / 平 / 负 | Holm 校正 p | 校正后判定 |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
    for p in paired_stats:
        ci_s = f"[{p['ci_lo_pp']:+.2f}, {p['ci_hi_pp']:+.2f}]" if p["ci_lo_pp"] is not None else "—"
        ph_s = f"{p['p_holm']:.4f}" if p.get("p_holm") is not None else "—"
        vh = p.get("verdict_holm", p["verdict"])
        v_str = f"**{vh}**" if p.get("significant_holm") else vh
        lines.append(
            f"| {p['scope_label']} | {p['solver_a']} vs {p['solver_b']} | {p['n_paired']} | "
            f"{p['mean_a_pct']:.1f}% | {p['mean_b_pct']:.1f}% | {fmt_diff_pp(p['diff_pp'])} | {ci_s} | "
            f"{p['wins_a']} / {p['ties']} / {p['wins_b']} | {ph_s} | {v_str} |"
        )
    lines.append("")

    # Dynamic plain-spoken summary of key findings
    lines.append("### 核心实测结论\n")
    def _pair(scope_key: str, id_a: str, id_b: str) -> dict[str, Any] | None:
        return next((p for p in paired_stats if p["scope"] == scope_key and p["solver_a_id"] == id_a and p["solver_b_id"] == id_b), None)

    sh50_cz_e = _pair("expert", "icexiv-sh-det-50ms", "craftzero-v2-512")
    sh20_cz_e = _pair("expert", "icexiv-sh-det-20ms", "craftzero-v2-512")
    ip_cz_e = _pair("expert", "icexiv-puct-20ms", "craftzero-v2-512")
    pr_cz_e = _pair("expert", "icexiv-pure-rl", "craftzero-v2-512")
    sh50_cz_o = _pair("overall", "icexiv-sh-det-50ms", "craftzero-v2-512")
    sh20_cz_o = _pair("overall", "icexiv-sh-det-20ms", "craftzero-v2-512")
    ip_cz_o = _pair("overall", "icexiv-puct-20ms", "craftzero-v2-512")
    pr_cz_o = _pair("overall", "icexiv-pure-rl", "craftzero-v2-512")
    pr_cz0_e = _pair("expert", "icexiv-pure-rl", "craftzero-v2-0")
    pr_cz0_o = _pair("overall", "icexiv-pure-rl", "craftzero-v2-0")
    sh50_pr_e = _pair("expert", "icexiv-sh-det-50ms", "icexiv-pure-rl")
    sh50_pr_o = _pair("overall", "icexiv-sh-det-50ms", "icexiv-pure-rl")

    if (
        sh50_cz_e and sh20_cz_e and ip_cz_e and sh50_cz_o and sh20_cz_o and ip_cz_o
        and all(k in by_id for k in ("craftzero-v2-512", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-puct-20ms"))
    ):
        cz_s = by_id["craftzero-v2-512"]["stats"]
        sh_s = by_id["icexiv-sh-det-50ms"]["stats"]
        sh2_s = by_id["icexiv-sh-det-20ms"]["stats"]
        ip_s = by_id["icexiv-puct-20ms"]["stats"]
        sc_lead = ""
        sc_res_tail = ""
        if "sirencraft-2ply" in by_id:
            sc_s = by_id["sirencraft-2ply"]["stats"]
            sc_sh_e = _pair("expert", "sirencraft-2ply", "icexiv-sh-det-50ms")
            sc_sh_o = _pair("overall", "sirencraft-2ply", "icexiv-sh-det-50ms")
            sc_cz_e = _pair("expert", "sirencraft-2ply", "craftzero-v2-512")
            sc_lead = f"`SirenCraft 2-ply` **{sc_s['target_success_rate']*100:.1f}% / {sc_s['expert_target_success']*100:.1f}%**、"
            sc_stat = ""
            if sc_sh_o and sc_sh_e and sc_cz_e:
                sc_stat = (
                    f"`SirenCraft 2-ply` 相对 `SH-Det 50ms` 全集差值 **{fmt_diff_pp(sc_sh_o['diff_pp'])}**（`p_holm={sc_sh_o['p_holm']:.4f}`，{sc_sh_o['verdict_holm']}）、"
                    f"高难差值 **{fmt_diff_pp(sc_sh_e['diff_pp'])}**（95% CI `[{sc_sh_e['ci_lo_pp']:+.2f}, {sc_sh_e['ci_hi_pp']:+.2f}]pp`，`p_holm={sc_sh_e['p_holm']:.4f}`，{sc_sh_e['verdict_holm']}），"
                    f"相对 `CraftZero v2 512` 高难差值 **{fmt_diff_pp(sc_cz_e['diff_pp'])}**（`p_holm={sc_cz_e['p_holm']:.4f}`，{sc_cz_e['verdict_holm']}）；"
                )
            sc_res_tail = f"`SirenCraft 2-ply` **{fmt_rss_short(sc_s['peak_rss_mib_max'])} / {fmt_ms_short(sc_s['expert_cpu_per_episode_ms'], '/局')}**、"
        else:
            sc_stat = ""
        sh50_sh20_e = _pair("expert", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms")
        sh50_ip_e = _pair("expert", "icexiv-sh-det-50ms", "icexiv-puct-20ms")
        sh20_ip_e = _pair("expert", "icexiv-sh-det-20ms", "icexiv-puct-20ms")
        if sh50_sh20_e and sh50_ip_e and sh20_ip_e and (sh50_ip_e.get("significant_holm") or sh20_ip_e.get("significant_holm")):
            icexiv_inner = (
                f"`SH-Det 50ms` 与 `20ms` 统计不可分辨（`p_holm={sh50_sh20_e['p_holm']:.4f}`），"
                f"二者在高难上相对 `PUCT 20ms` 差值分别为 **{fmt_diff_pp(sh50_ip_e['diff_pp'])}**（`p_holm={sh50_ip_e['p_holm']:.4f}`）"
                f"与 **{fmt_diff_pp(sh20_ip_e['diff_pp'])}**（`p_holm={sh20_ip_e['p_holm']:.4f}`）。"
            )
        else:
            icexiv_inner = "三档 `icexiv` 搜索之间两两统计不可分辨。"
        lines.append(
            f"1. **头部实测结果与统计检验**：在 `max_steps={rmeta['max_steps_str']}` 下，各主要在线搜索配置的全集 {n_total} 题 / 高难 {n_expert} 题达标率分别为：{sc_lead}`icexiv craft-rl-v1-1231 (SH-Det 50ms)` **{sh_s['target_success_rate']*100:.1f}% / {sh_s['expert_target_success']*100:.1f}%**、`icexiv craft-rl-v1-1231 (SH-Det 20ms)` **{sh2_s['target_success_rate']*100:.1f}% / {sh2_s['expert_target_success']*100:.1f}%**、`icexiv craft-rl-v1-1231 (PUCT 20ms)` **{ip_s['target_success_rate']*100:.1f}% / {ip_s['expert_target_success']*100:.1f}%**、`CraftZero v2 512` **{cz_s['target_success_rate']*100:.1f}% / {cz_s['expert_target_success']*100:.1f}%**。"
            f"{sc_stat}全集 {n_total} 题配对自助法（Holm-Bonferroni 校正）下，三档 `icexiv` 搜索相对 `CraftZero v2 512` 差值分别为 **{fmt_diff_pp(sh50_cz_o['diff_pp'])}**（`p_holm={sh50_cz_o['p_holm']:.4f}`，{sh50_cz_o['verdict_holm']}）、**{fmt_diff_pp(sh20_cz_o['diff_pp'])}**（`p_holm={sh20_cz_o['p_holm']:.4f}`，{sh20_cz_o['verdict_holm']}）与 **{fmt_diff_pp(ip_cz_o['diff_pp'])}**（`p_holm={ip_cz_o['p_holm']:.4f}`，{ip_cz_o['verdict_holm']}）；"
            f"高难 {n_expert} 题上分别为 `SH-Det 50ms` **{fmt_diff_pp(sh50_cz_e['diff_pp'])}**（95% CI `[{sh50_cz_e['ci_lo_pp']:+.2f}, {sh50_cz_e['ci_hi_pp']:+.2f}]pp`，`p_holm={sh50_cz_e['p_holm']:.4f}`，{sh50_cz_e['verdict_holm']}）、`SH-Det 20ms` **{fmt_diff_pp(sh20_cz_e['diff_pp'])}**（95% CI `[{sh20_cz_e['ci_lo_pp']:+.2f}, {sh20_cz_e['ci_hi_pp']:+.2f}]pp`，`p_holm={sh20_cz_e['p_holm']:.4f}`，{sh20_cz_e['verdict_holm']}）与 `PUCT 20ms` **{fmt_diff_pp(ip_cz_e['diff_pp'])}**（95% CI `[{ip_cz_e['ci_lo_pp']:+.2f}, {ip_cz_e['ci_hi_pp']:+.2f}]pp`，`p_holm={ip_cz_e['p_holm']:.4f}`，{ip_cz_e['verdict_holm']}）；{icexiv_inner}"
            f"各自实测资源开销（峰值 RSS / 高难单局 CPU 核时）分别为：{sc_res_tail}`SH-Det 50ms` **{fmt_rss_short(sh_s['peak_rss_mib_max'])} / {fmt_ms_short(sh_s['expert_cpu_per_episode_ms'], '/局')}**、`SH-Det 20ms` **{fmt_rss_short(sh2_s['peak_rss_mib_max'])} / {fmt_ms_short(sh2_s['expert_cpu_per_episode_ms'], '/局')}**、`PUCT 20ms` **{fmt_rss_short(ip_s['peak_rss_mib_max'])} / {fmt_ms_short(ip_s['expert_cpu_per_episode_ms'], '/局')}**、`CraftZero v2 512` **{fmt_rss_short(cz_s['peak_rss_mib_max'])} / {fmt_ms_short(cz_s['expert_cpu_per_episode_ms'], '/局')}**。"
        )
    if "icexiv-pure-rl" in by_id:
        pr = by_id["icexiv-pure-rl"]["stats"]
        extra_pr = ""
        if "craftzero-v2-0" in by_id and pr_cz0_o and pr_cz0_e:
            cz0_st = by_id["craftzero-v2-0"]["stats"]
            extra_pr += (
                f"；同期纯网 `CraftZero v2 Pure Net` 单步延迟 **{fmt_ms_short(cz0_st['mean_latency_ms'])}**、峰值内存 **{fmt_rss_short(cz0_st['peak_rss_mib_max'])}**、"
                f"全集达标率 **{md_pct(cz0_st['target_success_rate'])}**、高难 **{md_pct(cz0_st['expert_target_success'])}**"
                f"（`icexiv Pure RL` 相对其全集差值 {fmt_diff_pp(pr_cz0_o['diff_pp'])} `p_holm={pr_cz0_o['p_holm']:.4f}`，高难差值 {fmt_diff_pp(pr_cz0_e['diff_pp'])} `p_holm={pr_cz0_e['p_holm']:.4f}`）"
            )
        if pr_cz_o and pr_cz_e:
            extra_pr += f"；与 `CraftZero v2 512` 对比，全集差值 {fmt_diff_pp(pr_cz_o['diff_pp'])}（`p_holm={pr_cz_o['p_holm']:.4f}`，{pr_cz_o['verdict_holm']}），高难差值 {fmt_diff_pp(pr_cz_e['diff_pp'])}（`p_holm={pr_cz_e['p_holm']:.4f}`，{pr_cz_e['verdict_holm']}）"
        if sh50_pr_e and sh50_pr_o:
            extra_pr += f"；叠加树搜索后 `SH-Det 50ms` 相对 `Pure RL` 全集差值 **{fmt_diff_pp(sh50_pr_o['diff_pp'])}**（`p_holm={sh50_pr_o['p_holm']:.4f}`）、高难差值 **{fmt_diff_pp(sh50_pr_e['diff_pp'])}**（`p_holm={sh50_pr_e['p_holm']:.4f}`）"
        lines.append(
            f"2. **零搜索纯策略网络**：`icexiv craft-rl-v1-1231 (Pure RL)` 单步延迟 **{fmt_ms_short(pr['mean_latency_ms'])}**、峰值内存 **{fmt_rss_short(pr['peak_rss_mib_max'])}**、高难单局 CPU **{fmt_ms_short(pr['expert_cpu_per_episode_ms'], '/局')}**，全集达标率 **{md_pct(pr['target_success_rate'])}**、{n_expert} 道高难达标率 **{md_pct(pr['expert_target_success'])}**（95% CI {fmt_ci_pct(pr['expert_target_ci'])}）{extra_pr}。"
        )
    if "raphael-optimal" in by_id and "craftimizer-step-50ms" in by_id:
        ro = by_id["raphael-optimal"]["stats"]
        cs = by_id["craftimizer-step-50ms"]["stats"]
        lines.append(
            f"3. **静态宏与确定性重规划在高难的实测表现**：`Raphael-RS Optimal`（峰值 {fmt_rss_short(ro['peak_rss_mib_max'])}，常规 {n_normal} 题确定性求解）高难达标率为 **{md_pct(ro['expert_target_success'])}**；`Craftimizer Step 50ms`（2 线程 / 50ms / 60 步上限，树内不含随机分支与非 100% 技能）高难达标率为 **{md_pct(cs['expert_target_success'])}**；两者在 7.55 水道上均表现为高完工率与 0.0% 硬门槛达标率。"
        )
    if "artisan-standard" in by_id and "artisan-expert" in by_id:
        ast = by_id["artisan-standard"]["stats"]
        aex = by_id["artisan-expert"]["stats"]
        lines.append(
            f"4. **Artisan 双引擎覆盖范围**：`Artisan Standard` 覆盖 {ast['recipes_effective_supported']} 道常规配方（达标率 **{md_pct(ast['target_success_rate'])}**，规则得分 **{md_pct(ast['mean_utility'])}**）；`Artisan Expert` 覆盖 Lv90+ 的 {aex['expert_supported']} 道高难（达标率 **{md_pct(aex['expert_target_success'])}**，规则得分 **{md_pct(aex['expert_utility'])}**，7.55 水道 **{md_pct(aex['aqueduct_target_success'])}**）。"
        )
    lines.append("")

    # --- Subsection 3.3: Objective Scoring & Multi-Tier Collectables ---
    ref_st = solvers[0]["stats"]
    n_hq = int(ref_st["hq_total"])
    n_coll_t = int(ref_st["coll_tiers_total"])
    n_cos_c = int(ref_st["cosmic_coll_total"])
    n_hard = int(ref_st["hard_total"])
    n_multi = int(ref_st["collectable_total"])
    lines.append("### 按配方真实品质规则综合得分（`mean_utility`）与多档收藏品分层\n")
    lines.append(
        f"严格二元最高目标达标率要求常规 HQ 配方达到 100% 满品、多档收藏品达到最高金档。按游戏内真实品质规则计分（`mean_utility`）时：HQ {n_hq} 题按 FF14 官方非线性 HQ 概率查表得分；2/3 档收藏品（{n_coll_t} 题）按阶梯得分（2 档 `0 / 0.5 / 1`，3 档 `0 / ⅓ / ⅔ / 1`）；硬门槛高难（{n_hard} 题）低于 `min_quality` 归 0。需要说明的是，不同求解器的内部优化目标存在差异（例如 `CraftZero` 以单阈值 `target_quality` 达标为优化目标，而 `icexiv-craft` 在多档收藏品配方上默认启用多档阶梯效用）。详见图 9。\n"
    )
    if n_cos_c > 0:
        lines.append(f"| 求解器 | 全集达标率 | 全集规则得分 | 高难规则得分 | {n_multi} 题多档金档 / 保底 / 规则分 | HQ ({n_hq}) 期望概率 | 多档收藏 ({n_coll_t}) | 宇宙探索 ({n_cos_c}) | 硬门槛 ({n_hard}) |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    else:
        lines.append(f"| 求解器 | 全集达标率 | 全集规则得分 | 高难规则得分 | {n_multi} 题多档金档 / 保底 / 规则分 | HQ ({n_hq}) 期望概率 | 多档收藏 ({n_coll_t}) | 硬门槛 ({n_hard}) |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    obj_ids = [
        "sirencraft-2ply", "icexiv-sh-det-50ms", "icexiv-sh-det-20ms", "icexiv-puct-20ms", "icexiv-pure-rl",
        "craftzero-v2-512", "craftzero-v2-0", "artisan-standard", "icexiv-heuristic-20ms", "artisan-expert",
        "raphael-optimal", "craftimizer-step-50ms",
    ]
    for s in pick_by_ids(solvers, obj_ids):
        st = s["stats"]
        c_s = (
            f"{md_pct(st['collectable_top_tier'])} / {md_pct(st['collectable_any_tier'])} / {md_pct(st['collectable_utility'])}"
            + (f" ({st['collectable_supported']}/{n_multi})" if st["collectable_supported"] < n_multi else "")
            if st["collectable_supported"] > 0 else "—"
        )
        def _cell(v: float | None, sup: int, tot: int) -> str:
            if sup == 0 or v is None:
                return "—"
            return f"{v*100:.1f}%" + (f" ({sup}/{tot})" if sup < tot else "")
        if n_cos_c > 0:
            lines.append(
                f"| **{s['short']}** | {md_pct(st['target_success_rate'])} | **{md_pct(st['mean_utility'])}** | {md_pct(st['expert_utility'])} | "
                f"{c_s} | {_cell(st['hq_mean_prob'], st['hq_supported'], n_hq)} | "
                f"{_cell(st['coll_tiers_utility'], st['coll_tiers_supported'], n_coll_t)} | "
                f"{_cell(st['cosmic_coll_utility'], st['cosmic_coll_supported'], n_cos_c)} | "
                f"{_cell(st['hard_target_success'], st['hard_supported'], n_hard)} |"
            )
        else:
            lines.append(
                f"| **{s['short']}** | {md_pct(st['target_success_rate'])} | **{md_pct(st['mean_utility'])}** | {md_pct(st['expert_utility'])} | "
                f"{c_s} | {_cell(st['hq_mean_prob'], st['hq_supported'], n_hq)} | "
                f"{_cell(st['coll_tiers_utility'], st['coll_tiers_supported'], n_coll_t)} | "
                f"{_cell(st['hard_target_success'], st['hard_supported'], n_hard)} |"
            )
    lines.append("")
    if "icexiv-pure-rl" in by_id and "craftzero-v2-512" in by_id:
        pr_st = by_id["icexiv-pure-rl"]["stats"]
        cz_st = by_id["craftzero-v2-512"]["stats"]
        ast_s = by_id.get("artisan-standard", {}).get("stats")
        ro_s = by_id.get("raphael-optimal", {}).get("stats")
        extra_u = ""
        if ast_s and ro_s:
            extra_u = (
                f"；`Artisan Standard`（`{md_pct(ast_s['target_success_rate'])} → {md_pct(ast_s['mean_utility'])}`）"
                f"与 `Raphael-RS Optimal`（`{md_pct(ro_s['target_success_rate'])} → {md_pct(ro_s['mean_utility'])}`）"
                f"在该口径下体现了非满品高 HQ 概率及保底档位的得分贡献"
            )
        lines.append(
            f"- 按真实品质规则得分，`icexiv craft-rl-v1-1231 (Pure RL)` 为全集 **{md_pct(pr_st['mean_utility'])}** / 高难 **{md_pct(pr_st['expert_utility'])}**，`CraftZero v2 512` 为全集 **{md_pct(cz_st['mean_utility'])}** / 高难 **{md_pct(cz_st['expert_utility'])}**{extra_u}。\n"
        )

    # --- Section 4: 11-Zone Table ---
    z_cnts = {zd["key"]: sum(1 for r in recipes if recipe_zone_key(r) == zd["key"]) for zd in ZONE_DEFS}
    nor_desc = " / ".join(f"{zd['line1']} {z_cnts[zd['key']]}" for zd in ZONE_DEFS if not zd["highlight"])
    exp_desc = " / ".join(f"{zd['csv'].replace('高难', '')} {z_cnts[zd['key']]}" for zd in ZONE_DEFS if zd["highlight"])
    lines.append(f"## 4. 按版本与高难区间目标达标率（{len(ZONE_DEFS)} 分区）\n")
    lines.append(
        f"{len(ZONE_DEFS)} 个分区按 `is_expert` 与版本切分，互不重叠且与图 1、图 3、图 6 一致（{n_normal} 道常规：{nor_desc}；{n_expert} 道高难：{exp_desc}）。\n"
    )
    z_hdr = " | ".join(zd["csv"] for zd in ZONE_DEFS)
    z_sep = " | ".join(":---:" for _ in ZONE_DEFS)
    lines.append(f"| 求解器 | {z_hdr} |")
    lines.append(f"| :--- | {z_sep} |")
    for s in solvers:
        cells = []
        for zd in ZONE_DEFS:
            zs = s["zones"][zd["key"]]
            if zs["supported"] == 0 or zs["target_success"] is None:
                cells.append("—")
            elif zs["broken"] == zs["supported"]:
                if zs["supported"] < zs["total"]:
                    cells.append(f"失效 B ({zs['supported']}/{zs['total']})")
                else:
                    cells.append("失效 B")
            else:
                v = f"{zs['target_success']*100:.1f}%"
                if zs["broken"] > 0 and zs["supported"] < zs["total"]:
                    v += f" ({zs['supported']}/{zs['total']}, {zs['broken']}B)"
                elif zs["broken"] > 0:
                    v += f" ({zs['broken']}B)"
                elif zs["supported"] < zs["total"]:
                    v += f" ({zs['supported']}/{zs['total']})"
                cells.append(v)
        lines.append(f"| {s['short']} | " + " | ".join(cells) + " |")
    lines.append("")

    # --- Section 5: System Resources ---
    lines.append("## 5. 系统资源占用对比（延迟 / CPU / 内存 / 线程 / 异常）\n")
    if perf_hits_md > 0:
        host_part5 = f"（基准机：`{perf_host_md}`）" if perf_host_md else ""
        lines.append(
            f"> 延迟与内存来源：**1P 独占性能微基准**{host_part5}（命中 {perf_hits_md}/{len(solvers)} 家，未命中者回退全量 JSON）；其余指标来自全量分数 JSON。\n"
        )
    lines.append("> 单位说明：`step` 求解器展示单局 CPU（`/局`），`macro` 求解器展示单次求宏 CPU（`/宏`），均在排除 `broken` 及全超时配方的有效子集上取均值。\n")
    lines.append("| 求解器 | 模式 | 延迟类型 | 均值延迟 | 单局耗时 | 全集单局/单宏 CPU | 高难单局/单宏 CPU | 总 CPU 核时 | 峰值 RSS (最大) | 峰值 RSS (均值) | 最大线程 | 非法 / 超时 / 触顶 |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for s in sorted(solvers, key=lambda x: (x["stats"]["peak_rss_mib_max"] or 1e9)):
        st = s["stats"]
        ep = st["mean_episode_wall_ms"]
        ep_s = "—" if (ep is None or s["mode"] == "macro") else f"{ep:.1f} ms"
        lines.append(
            f"| {s['short']} | `{s['mode']}` | {st['latency_kind']} | {fmt_ms_short(st['mean_latency_ms'])} | {ep_s} | "
            f"{fmt_ms_short(st['mean_cpu_per_episode_ms'], st['cpu_unit'])} | {fmt_ms_short(st['expert_cpu_per_episode_ms'], st['cpu_unit'])} | "
            f"{st['total_cpu_core_ms']/1000.0:.1f} s | {fmt_rss_short(st['peak_rss_mib_max'])} | {fmt_rss_short(st['peak_rss_mib_mean'])} | "
            f"{st['max_threads']} | {st['illegal_count']} / {st['timeout_count']} / {st['max_steps_hits']} |"
        )
    lines.append("")

    # --- Section 6: Orb Sensitivity & Waterway 200ep ---
    if sens_rows or waterway:
        lines.append("## 6. 球色权重敏感性对照与 7.55 水道 200 局高精测试\n")
        if sens_rows:
            lines.append("### 6.1 球色权重敏感性：`dataset`（`cn_live_755` 校准权重）vs `community`（社区标准权重）\n")
            lines.append(f"两套口径均完整保留 11 态可观测 `Robust`（强韧，`Robust -> Sturdy` 100%）。下表检验将 6.x/7.x 常规及 `flag=1523` 配方的 `cn_live_755` 校准权重替换为社区标准权重后，{len(sens_rows)} 个核心求解器在全集与高难上的达标率变化（Δ = 社区 − 校准；所列 95% CI 为未做多重比较校正的名义区间，保留 2 位小数）。\n")
            lines.append(f"| 求解器 | 高难 dataset | 高难 community | 高难 Δ (pp) | 高难名义 95% CI | 高难判定 | 全集 dataset | 全集 community | 全集 Δ (pp) | 全集名义 95% CI |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
            for r in sorted(sens_rows, key=lambda x: (-(x["expert"]["dataset_pct"] if x["has_expert"] else -1.0), x["solver_id"])):
                ex = r["expert"]
                ov = r["overall"]
                ex_ds = f"{ex['dataset_pct']:.1f}%" if ex["n"] > 0 else "—"
                ex_cm = f"{ex['community_pct']:.1f}%" if ex["n"] > 0 else "—"
                ex_d = fmt_diff_pp(ex["delta_pp"]) if ex["n"] > 0 else "—"
                ex_ci = f"[{ex['ci_lo_pp']:+.2f}, {ex['ci_hi_pp']:+.2f}]" if ex["n"] > 0 else "—"
                ov_ci = f"[{ov['ci_lo_pp']:+.2f}, {ov['ci_hi_pp']:+.2f}]" if ov["n"] > 0 else "—"
                lines.append(
                    f"| **{r['short']}** | {ex_ds} | {ex_cm} | {ex_d} | {ex_ci} | {ex['verdict']} | "
                    f"{ov['dataset_pct']:.1f}% | {ov['community_pct']:.1f}% | {fmt_diff_pp(ov['delta_pp'])} | {ov_ci} |"
                )
            lines.append("")

        if waterway:
            lines.append("### 6.2 7.55 损毁的水道（`dt_7_55_aqueduct_5star`）200 局高精对照\n")
            lines.append(f"对 {len(waterway)} 个高难求解器配置在 `dt_7_55_aqueduct_5star` 上分别按 `dataset`（`cn_live_755` 权重）与 `community`（社区标准权重）各跑同一组 200 个配对域分离种子（均含 11 态可观测 `Robust -> Sturdy`）；单求解器区间为 Wilson 95% CI。\n")
            lines.append("| 求解器 | dataset 达标率 (Wilson 95% CI) | dataset 完工 / 均步数 | community 达标率 (Wilson 95% CI) | community 完工 / 均步数 | 触顶次数 |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
            ww_ids = sorted(
                waterway.keys(),
                key=lambda sid: -(waterway[sid].get("dataset", waterway[sid].get("community", {})).get("target_success_rate", 0.0)),
            )
            for sid in ww_ids:
                short = by_id[sid]["short"] if sid in by_id else sid
                rd = waterway[sid].get("dataset")
                rc = waterway[sid].get("community")
                ds_s = f"**{rd['target_success_rate']*100:.1f}%** [{rd['wilson_lo']*100:.1f}, {rd['wilson_hi']*100:.1f}]%" if rd else "—"
                ds_m = f"{rd['completion_rate']*100:.1f}% / {rd['mean_steps']:.1f} 步" if rd else "—"
                cm_s = f"**{rc['target_success_rate']*100:.1f}%** [{rc['wilson_lo']*100:.1f}, {rc['wilson_hi']*100:.1f}]%" if rc else "—"
                cm_m = f"{rc['completion_rate']*100:.1f}% / {rc['mean_steps']:.1f} 步" if rc else "—"
                hits = (rd["max_steps_hits"] if rd else 0) + (rc["max_steps_hits"] if rc else 0)
                lines.append(f"| **{short}** | {ds_s} | {ds_m} | {cm_s} | {cm_m} | {hits} |")
            lines.append("")

            ww_tests_rpt = ww_tests if ww_tests is not None else compute_waterway_tests(waterway, by_id)
            if ww_tests_rpt:
                m_orb = sum(1 for wt in ww_tests_rpt if wt["orb"] == "dataset") or len(ww_tests_rpt)
                lines.append(f"全量配对统计检验（对比基准 `CraftZero v2 512`，按球色口径分别执行 `m={m_orb}` 组 Holm-Bonferroni 校正；基于逐局结果执行精确配对 McNemar 检验与配对自助法 95% CI）：\n")
                lines.append("| 球色口径 | 对比组 (A vs B) | 差值 (A−B) | 配对差值 95% CI | 分歧局 (仅A/仅B) | 原始 McNemar p | Holm 校正 p | 校正后判定 (α=0.05) |")
                lines.append("| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |")
                for wt in ww_tests_rpt:
                    ci_s = (
                        f"[{wt['ci_lo_pp']:+.2f}, {wt['ci_hi_pp']:+.2f}]pp"
                        if wt["ci_lo_pp"] is not None else "—"
                    )
                    disc_s = f"{wt['b_only_a']} / {wt['c_only_b']}" if wt["b_only_a"] is not None else "—"
                    vh = wt.get("verdict_holm", wt["verdict"])
                    v_s = f"**{vh}**" if wt.get("significant_holm") else vh
                    lines.append(
                        f"| `{wt['orb']}` | {wt['solver_a']} ({wt['pct_a']:.1f}%) vs {wt['solver_b']} ({wt['pct_b']:.1f}%) | "
                        f"{wt['diff_pp']:+.1f}pp | {ci_s} | {disc_s} | {wt['p_value']:.4f} | {wt['p_holm']:.4f} | {v_s} |"
                    )
                lines.append("")

    # --- Section 7: Broken, Version Cutoffs & Action Boundaries ---
    lines.append("## 7. 版本断崖、静默失效与动作集边界清单\n")

    broken_solvers = [s for s in solvers if s["stats"]["recipes_broken"] > 0]
    lines.append("### 7.1 静默失效（`broken`）清单\n")
    if broken_solvers:
        lines.append("| 求解器 | 静默失效题数 | 失效版本范围 | 有效支持数 | 失效原因 |")
        lines.append("| :--- | :---: | :---: | :---: | :--- |")
        for s in broken_solvers:
            st = s["stats"]
            p_rng = f"{st['broken_patches'][0]} → {st['broken_patches'][-1]}" if st["broken_patches"] else "—"
            br_zh = "；".join(BROKEN_REASON_ZH.get(r, r) for r in st["broken_reasons"]) or "0 进展静默失效"
            lines.append(
                f"| **{s['short']}** | **{st['recipes_broken']}/{n_total}** | {p_rng} ({', '.join(st['broken_expansions'])}) | "
                f"{st['recipes_effective_supported']}/{n_total} | {br_zh} |"
            )
        lines.append("")
        if "bestcraft-dp" in by_id and by_id["bestcraft-dp"]["stats"]["recipes_broken"] > 0:
            bc_rows = list(zip(by_id["bestcraft-dp"]["per_recipe"], recipes))
            bc_7x_rows = [(r, dr) for r, dr in bc_rows if dr["expansion"] == "7.x"]
            n_7x = len(bc_7x_rows)
            bc_brk_7x = sum(1 for r, _ in bc_7x_rows if r["_effective_status"] == "broken")
            bc_brk_7x_nor = sum(1 for r, dr in bc_7x_rows if r["_effective_status"] == "broken" and not dr["is_expert"])
            bc_brk_7x_exp = sum(1 for r, dr in bc_7x_rows if r["_effective_status"] == "broken" and dr["is_expert"])
            bc_to_7x = sum(1 for r, _ in bc_7x_rows if r["_effective_status"] != "broken" and int(r.get("timeout_count") or 0) > 0)
            to_clause = f"，其余 **{bc_to_7x}** 道触及单宏求解时限超时（完工率同为 0%）" if bc_to_7x > 0 else ""
            lines.append(
                f"> 说明：**BestCraft DP** 在 7.x 共 {n_7x} 道配方中的 **{bc_brk_7x}** 道（{bc_brk_7x_nor} 道常规 + {bc_brk_7x_exp} 道高难）上产出不含进展动作的 0 进展宏{to_clause}。按上游原样评测后将 0 进展宏显式归为 `broken`，图 2 中以暗红斜纹 `B` 标出，避免与正常支持的 0% 混淆。\n"
            )
    else:
        lines.append("本次所有求解器均未出现 `effective_status == broken` 的静默失效配方。\n")

    lines.append("### 7.2 版本断崖与明确不支持（`unsupported`）清单\n")
    lines.append("| 求解器 | 有效支持 | 支持版本范围 | 未覆盖原因 |")
    lines.append("| :--- | :---: | :---: | :--- |")
    for s in [x for x in solvers if x["stats"]["recipes_unsupported"] > 0]:
        st = s["stats"]
        first_p = recipes[st["first_sup_idx"]]["patch"] if st["first_sup_idx"] is not None else "—"
        last_p = st["last_sup_patch"] or "—"
        r_zh = "；".join(REASON_ZH.get(r, r) for r in st["unsupported_reasons"]) or "部分配方不支持"
        lines.append(f"| {s['short']} | {st['recipes_effective_supported']}/{n_total} | {first_p} → {last_p} | {r_zh} |")
    lines.append("")

    lines.append("### 7.3 已知动作集边界\n")
    lines.append("- **38 动作覆盖情况**：`icexiv-craft`（`craft-rl-v1-1231.icxv`）、`SirenCraft`（`expert.net`）、`CraftZero`、`Artisan` 均支持 38 动作体系（在 `era_bis` 档位下 `HeartAndSoul`、`CarefulObservation`、`QuickInnovation`、`TrainedEye` 4 项因非专家证/同级配置未触发，宇宙任务限定技能归属独立宇宙探索任务赛道）；部分求解器仅建模子集动作（如 `Craftimizer` 过滤非 100% 成功率技能，`RURI G1 ONNX` 词表不含 `TrainedFinesse`，`BestCraft DP` 不含专家技能）。")
    lines.append("- **模拟器合法性过滤**：评测框架每步向在线求解器下发当前合法动作列表；实际游戏客户端或桌面辅助工具中需由各工具自身的模拟器校验技能合法性。\n")

    # --- Section 8: Limitations ---
    lines.append("## 8. 评测局限性说明\n")
    lines.append("1. **仅评测完美状态下的纯求解器算法**：本基准直接向求解器提供精确的 CP、耐久、品质、Buff 与当前 11 态可观测球色，**不覆盖**游戏内实时 OCR 识别、窗口防抖、状态追踪误差及人工/宏操作延迟。")
    lines.append("2. **球色权重来源与敏感性对照**：默认 `dataset` 口径中 6.x/7.x 常规及 `flag=1523` 配方采用 `cn_live_755` 校准权重；第 6 节已提供切换为社区标准权重（`community`）的完整对照，两套口径均完整保留 11 态可观测 `Robust -> Sturdy` 规则。")
    lines.append("3. **双体系拆分**：本报告仅评测 45 道非宇宙单炉常规与常规高难配方；全部宇宙探索配方（含共享限定技能充能池、串行依赖链与 3 阶段限时恢复机制）已独立拆分至宇宙探索任务赛道（`dataset/cosmic_missions_7x.json`、[docs/reports/cosmic-mission.md](cosmic-mission.md)）。")
    lines.append(f"4. **训练分布与泛化范围**：`dt_7_55_aqueduct_5star` 位于 `icexiv-craft` 训练分布内，`CraftZero v2` 与 `SirenCraft` 亦面向跨版本多属性训练；综合评估跨版本与泛化表现应结合全部 {n_expert} 道常规高难（含 5.x 天穹街、5.51 辉煌工具、6.x 莫雯/水城及 7.55 水道）及 {n_normal} 道常规配方一并观察。\n")

    # --- Section 9: Figures & Artifacts ---
    lines.append("## 9. 图表与数据文件\n")
    lines.append(f"- **交互式离线看板**：[`{out.rel_dashboard}`]({out.rel_dashboard})")
    csv_links = " ｜ ".join(f"[`{out.rel_tables}/{fn}`]({out.rel_tables}/{fn})" for fn in csv_files)
    lines.append(f"- **CSV 数据表**：{csv_links}")
    lines.append(f"- **单文件离线报告**：运行 `python3 viz/generate_all.py` 生成 `{out.rel_report_html}`（内嵌全部高清 PNG）\n")

    charts: list[tuple[str, str]] = [
        (f"图 1：2.0–7.55 目标达标率双轨道时间轴（{n_normal} 常规 / {n_expert} 高难，分段双比例 80%–100% 放大，右侧为该轨全集均值）", f"{out.rel_charts}/fig1_hero_timeline_target_success.png"),
        (f"图 2：全量 {n_solvers} 求解器 × {n_total} 配方三态支持与达标矩阵（有效支持 / broken 静默失效 / 不支持）", f"{out.rel_charts}/fig2_all_solvers_faceted_timeline.png"),
        ("图 3：四大常规高难区完工率、平均品质比与最终达标率对比", f"{out.rel_charts}/fig3_completion_and_quality_timeline.png"),
        (f"图 4：{len(ZONE_DEFS)} 版本里程碑峰值内存 RSS 对比（对数纵轴）", f"{out.rel_charts}/fig4_memory_rss_timeline.png"),
        (f"图 5：{len(ZONE_DEFS)} 版本里程碑求解延迟与 CPU 核时对比（单步 /局 · 静态宏 /宏，对数纵轴）", f"{out.rel_charts}/fig5_latency_and_cpu_timeline.png"),
        (f"图 6：全量 {n_solvers} 求解器分版本、高难与宇宙探索（era_bis）能力总览热力图（10 单炉分区 + 4 宇宙独立单指标列）", f"{out.rel_charts}/fig6_zone_heatmap.png"),
        (f"图 7：高难多指标 Pareto 前沿（内存 / CPU / 平均步数）与 {n_expert} 题步数分布", f"{out.rel_charts}/fig7_multi_metric_pareto.png"),
    ]
    if has_fig8:
        charts.append(
            ("图 8：球色模型敏感性对照（dataset vs community）与 7.55 水道 200 局 Wilson 95% CI", f"{out.rel_charts}/fig8_sensitivity_and_waterway.png")
        )
    charts.append(
        ("图 9：按配方真实品质规则综合得分（mean_utility）与多档收藏品分层", f"{out.rel_charts}/fig9_objective_scoring_and_tiers.png")
    )
    for title, rel in charts:
        lines.append(f"### {title}\n")
        lines.append(f"![{title}]({rel})\n")

    out.report_path.parent.mkdir(parents=True, exist_ok=True)
    out.report_path.write_text("\n".join(lines), encoding="utf-8")


# =============================================================================
# Single-File Offline Interactive Dashboard (dashboard.html)
# =============================================================================

def write_dashboard(
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    paired_stats: list[dict[str, Any]],
    sens_rows: list[dict[str, Any]],
    waterway: dict[str, dict[str, dict[str, Any]]],
    out: OutputPaths,
) -> None:
    out.dashboard_path.parent.mkdir(parents=True, exist_ok=True)
    rmeta = summarize_run_meta(solvers)
    n_total = len(recipes)
    n_expert = sum(1 for r in recipes if r["is_expert"])
    default_ids = {
        "sirencraft-2ply", "craftzero-v2-512", "craftzero-v2-0", "icexiv-puct-20ms", "icexiv-sh-det-50ms", "icexiv-pure-rl",
        "artisan-expert", "artisan-standard", "raphael-optimal",
        "craftimizer-step-50ms", "bestcraft-dp", "advancedtouch",
    }

    compact_recipes = [
        {
            "i": i, "id": r["id"], "patch": r["patch"], "exp": r["expansion"],
            "zone": recipe_zone_key(r), "hz": r.get("highlight_zone"),
            "name": r["name_zh"], "expert": bool(r["is_expert"]),
            "diff": r["difficulty"], "qual": r["target_quality"], "dur": r["durability"],
        }
        for i, r in enumerate(recipes)
    ]

    compact_solvers = []
    for s in solvers:
        st = s["stats"]
        ov_ci = st["target_success_ci"]
        ex_ci = st["expert_target_ci"]
        compact_solvers.append({
            "id": s["id"], "short": s["short"], "version": st["solver_version"],
            "family": s["family"], "mode": s["mode"], "color": s["color"], "dash": s["dash"],
            "hero": s["id"] in default_ids,
            "stats": {
                "sup": st["recipes_supported"],
                "eff": st["recipes_effective_supported"],
                "brk": st["recipes_broken"],
                "uns": st["recipes_unsupported"],
                "comp": round(st["completion_rate"] * 100, 2) if st["completion_rate"] is not None else None,
                "tgt": round(st["target_success_rate"] * 100, 2) if st["target_success_rate"] is not None else None,
                "tgt_ci": [round(ov_ci[0] * 100, 1), round(ov_ci[1] * 100, 1)] if ov_ci else None,
                "util": round(st["mean_utility"] * 100, 2) if st["mean_utility"] is not None else None,
                "qual": round(st["mean_quality_ratio"] * 100, 2) if st["mean_quality_ratio"] is not None else None,
                "exp_sup": st["expert_supported"],
                "exp_tgt": round(st["expert_target_success"] * 100, 2) if st["expert_target_success"] is not None else None,
                "exp_ci": [round(ex_ci[0] * 100, 1), round(ex_ci[1] * 100, 1)] if ex_ci else None,
                "exp_steps": round(st["expert_mean_steps"], 1) if st["expert_mean_steps"] is not None else None,
                "aq_tgt": round(st["aqueduct_target_success"] * 100, 2) if st["aqueduct_target_success"] is not None else None,
                "hits": st["max_steps_hits"],
                "lat": round(st["mean_latency_ms"], 3) if st["mean_latency_ms"] is not None else None,
                "cpu_ep": round(st["mean_cpu_per_episode_ms"], 2) if st["mean_cpu_per_episode_ms"] is not None else None,
                "cpu_s": round(st["total_cpu_core_ms"] / 1000.0, 2),
                "rss_max": round(st["peak_rss_mib_max"], 2) if st["peak_rss_mib_max"] is not None else None,
            },
            "zones": {
                zd["key"]: {
                    "sup": s["zones"][zd["key"]]["supported"],
                    "eff": s["zones"][zd["key"]]["effective_supported"],
                    "brk": s["zones"][zd["key"]]["broken"],
                    "tot": s["zones"][zd["key"]]["total"],
                    "tgt": round(s["zones"][zd["key"]]["target_success"] * 100, 1) if s["zones"][zd["key"]]["target_success"] is not None else None,
                    "util": round(s["zones"][zd["key"]]["utility"] * 100, 1) if s["zones"][zd["key"]]["utility"] is not None else None,
                    "comp": round(s["zones"][zd["key"]]["completion"] * 100, 1) if s["zones"][zd["key"]]["completion"] is not None else None,
                    "qual": round(s["zones"][zd["key"]]["quality_ratio"] * 100, 1) if s["zones"][zd["key"]]["quality_ratio"] is not None else None,
                    "rss": round(s["zones"][zd["key"]]["rss_max"], 2) if s["zones"][zd["key"]]["rss_max"] is not None else None,
                    "lat": round(s["zones"][zd["key"]]["lat_mean"], 3) if s["zones"][zd["key"]]["lat_mean"] is not None else None,
                    "cpu": round(s["zones"][zd["key"]]["cpu_ep_mean"], 2) if s["zones"][zd["key"]]["cpu_ep_mean"] is not None else None,
                }
                for zd in ZONE_DEFS
            },
            "series": {
                "status": [r["_effective_status"] for r in s["per_recipe"]],
                "tgt": [round(float(r["target_success_rate"]) * 100, 2) if r.get("supported") and r.get("target_success_rate") is not None else None for r in s["per_recipe"]],
                "util": [round(float(r["mean_utility"]) * 100, 2) if r.get("supported") and r.get("mean_utility") is not None else None for r in s["per_recipe"]],
                "comp": [round(float(r["completion_rate"]) * 100, 2) if r.get("supported") and r.get("completion_rate") is not None else None for r in s["per_recipe"]],
                "qual": [round(float(r["mean_quality_ratio"]) * 100, 2) if r.get("supported") and r.get("mean_quality_ratio") is not None else None for r in s["per_recipe"]],
                "rss": [round(float(r["peak_rss_mib"]), 2) if r.get("supported") and r.get("peak_rss_mib") else None for r in s["per_recipe"]],
                "lat": [round(float(r["_effective_latency_ms"]), 3) if r.get("supported") and r.get("_effective_latency_ms") is not None else None for r in s["per_recipe"]],
                "cpu": [round(float(r["_cpu_per_episode_ms"]), 2) if r.get("supported") and r.get("_cpu_per_episode_ms") is not None else None for r in s["per_recipe"]],
            },
        })

    compact_paired = [
        {
            "scope": p["scope_label"],
            "pair": f"{p['solver_a']} vs {p['solver_b']}",
            "n": p["n_paired"],
            "a": round(p["mean_a_pct"], 1) if p["mean_a_pct"] is not None else None,
            "b": round(p["mean_b_pct"], 1) if p["mean_b_pct"] is not None else None,
            "diff": round(p["diff_pp"], 2) if p["diff_pp"] is not None else None,
            "lo": round(p["ci_lo_pp"], 2) if p["ci_lo_pp"] is not None else None,
            "hi": round(p["ci_hi_pp"], 2) if p["ci_hi_pp"] is not None else None,
            "wlt": f"{p['wins_a']}/{p['ties']}/{p['wins_b']}",
            "sig": bool(p["significant"]),
            "p_holm": round(p["p_holm"], 4) if p.get("p_holm") is not None else None,
            "sig_holm": bool(p.get("significant_holm")),
            "verdict": p.get("verdict_holm", p["verdict"]),
        }
        for p in paired_stats
    ]

    compact_sens = [
        {
            "id": r["solver_id"], "short": r["short"], "color": r["color"], "has_expert": r["has_expert"],
            "ex_ds": round(r["expert"]["dataset_pct"], 1) if r["expert"]["n"] > 0 else None,
            "ex_cm": round(r["expert"]["community_pct"], 1) if r["expert"]["n"] > 0 else None,
            "ex_d": round(r["expert"]["delta_pp"], 1) if r["expert"]["n"] > 0 else None,
            "ex_ci": [round(r["expert"]["ci_lo_pp"], 2), round(r["expert"]["ci_hi_pp"], 2)] if r["expert"]["n"] > 0 else None,
            "ex_v": r["expert"]["verdict"],
            "ov_ds": round(r["overall"]["dataset_pct"], 1) if r["overall"]["n"] > 0 else None,
            "ov_cm": round(r["overall"]["community_pct"], 1) if r["overall"]["n"] > 0 else None,
            "ov_d": round(r["overall"]["delta_pp"], 1) if r["overall"]["n"] > 0 else None,
            "ov_ci": [round(r["overall"]["ci_lo_pp"], 2), round(r["overall"]["ci_hi_pp"], 2)] if r["overall"]["n"] > 0 else None,
        }
        for r in sens_rows
    ]

    by_id = {s["id"]: s for s in solvers}
    compact_ww = []
    for sid in sorted(waterway.keys(), key=lambda x: -(waterway[x].get("dataset", waterway[x].get("community", {})).get("target_success_rate", 0.0))):
        rd = waterway[sid].get("dataset")
        rc = waterway[sid].get("community")
        compact_ww.append({
            "id": sid,
            "short": by_id[sid]["short"] if sid in by_id else sid,
            "color": by_id[sid]["color"] if sid in by_id else "#0F4C81",
            "ds": None if not rd else {
                "tgt": round(rd["target_success_rate"] * 100, 1),
                "lo": round(rd["wilson_lo"] * 100, 1),
                "hi": round(rd["wilson_hi"] * 100, 1),
                "comp": round(rd["completion_rate"] * 100, 1),
                "steps": round(rd["mean_steps"], 1),
                "hits": rd["max_steps_hits"],
            },
            "cm": None if not rc else {
                "tgt": round(rc["target_success_rate"] * 100, 1),
                "lo": round(rc["wilson_lo"] * 100, 1),
                "hi": round(rc["wilson_hi"] * 100, 1),
                "comp": round(rc["completion_rate"] * 100, 1),
                "steps": round(rc["mean_steps"], 1),
                "hits": rc["max_steps_hits"],
            },
        })

    payload = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "meta": {
            "n_total": n_total, "n_expert": n_expert, "n_normal": n_total - n_expert,
            "max_steps": rmeta["max_steps_str"],
            "episodes": f"{rmeta['ep_normal_str']} 普通 / {rmeta['ep_expert_str']} 高难",
            "seed_isolation": rmeta["seed_isolation"],
            "bootstrap_b": BOOTSTRAP_B,
        },
        "patch_ticks": dynamic_patch_ticks(recipes, min_gap=3),
        "recipes": compact_recipes,
        "solvers": compact_solvers,
        "zones": ZONE_DEFS,
        "families": [{"id": fid, "name": fn} for fid, fn, _, _ in FAMILIES],
        "paired_stats": compact_paired,
        "sensitivity": compact_sens,
        "waterway": compact_ww,
    }
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>FF14 2.0–7.55 生产求解器评测看板</title>
<style>
  :root {{
    --bg: #FFFFFF; --panel: #F8FAFC; --border: #E2E8F0; --border-strong: #CBD5E1;
    --text: #0F172A; --sub: #475569; --muted: #64748B; --accent: #0F4C81;
    --font: 'HarmonyOS Sans SC', 'Noto Sans CJK SC', system-ui, -apple-system, sans-serif;
    --mono: 'JetBrains Mono', 'DejaVu Sans Mono', monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 20px 28px 48px; background: var(--bg); color: var(--text); font-family: var(--font); font-size: 14px; line-height: 1.5; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 12px; padding-bottom: 14px; border-bottom: 1px solid var(--border); margin-bottom: 18px; }}
  h1 {{ margin: 0; font-size: 21px; font-weight: 700; }}
  .meta {{ color: var(--sub); font-size: 13px; }}
  .card {{ background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 16px 18px; margin-bottom: 18px; }}
  .card-title {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }}
  .card-title h2 {{ margin: 0; font-size: 15.5px; font-weight: 700; }}
  .btn-group {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  button {{ font-family: var(--font); font-size: 12.5px; cursor: pointer; border: 1px solid var(--border-strong); background: #FFF; color: var(--text); padding: 5px 10px; border-radius: 5px; }}
  button:hover {{ background: #F1F5F9; }}
  button.active {{ background: var(--accent); border-color: var(--accent); color: #FFF; font-weight: 600; }}
  .solver-bar {{ display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; padding: 10px 12px; background: var(--panel); border: 1px solid var(--border); border-radius: 6px; }}
  .fam-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
  .fam-label {{ font-size: 12px; font-weight: 700; color: var(--sub); min-width: 132px; }}
  .chip {{ display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; border-radius: 99px; font-size: 12px; border: 1px solid var(--border-strong); background: #FFF; cursor: pointer; user-select: none; }}
  .chip.off {{ opacity: 0.40; background: #F8FAFC; }}
  .swatch {{ width: 12px; height: 3px; border-radius: 2px; display: inline-block; }}
  .chart-wrap {{ position: relative; width: 100%; overflow-x: auto; }}
  #timeline-svg {{ width: 100%; min-width: 860px; height: auto; display: block; }}
  .tooltip {{ position: fixed; pointer-events: none; z-index: 50; background: rgba(255,255,255,0.98); border: 1px solid var(--border-strong); border-radius: 6px; padding: 10px 12px; box-shadow: 0 8px 24px rgba(15,23,42,0.12); font-size: 12px; min-width: 240px; max-width: 340px; display: none; }}
  .tt-head {{ font-weight: 700; margin-bottom: 4px; }}
  .tt-sub {{ color: var(--sub); font-size: 11.5px; margin-bottom: 6px; border-bottom: 1px solid var(--border); padding-bottom: 5px; }}
  .tt-row {{ display: flex; justify-content: space-between; gap: 10px; padding: 1.5px 0; }}
  .tt-val {{ font-family: var(--mono); font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: right; white-space: nowrap; }}
  th {{ background: var(--panel); color: var(--sub); font-weight: 700; cursor: pointer; position: sticky; top: 0; }}
  th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align: left; }}
  tr:hover td {{ background: #F8FAFC; }}
  .mono {{ font-family: var(--mono); }}
  .hm-cell {{ text-align: center; font-family: var(--mono); font-weight: 600; border-radius: 3px; }}
  .hm-unsup {{ background: #F1F5F9; color: #94A3B8; font-weight: 400; }}
  .hm-broken {{ background: #FEE2E2; color: #991B1B; font-weight: 700; }}
  .tag-sig {{ background: #ECFDF5; color: #047857; padding: 2px 7px; border-radius: 99px; font-size: 11.5px; font-weight: 600; }}
  .tag-ns {{ background: #F1F5F9; color: #475569; padding: 2px 7px; border-radius: 99px; font-size: 11.5px; }}
  .tag-brk {{ background: #FEE2E2; color: #991B1B; padding: 1px 6px; border-radius: 4px; font-size: 11px; font-weight: 700; }}
  .table-scroll {{ overflow-x: auto; max-height: 520px; }}
  select, input[type=search] {{ font-family: var(--font); font-size: 12.5px; padding: 5px 8px; border: 1px solid var(--border-strong); border-radius: 5px; background: #FFF; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>FF14 2.0–7.55 生产求解器评测看板</h1>
    <div class="meta" id="header-meta"></div>
  </div>
  <div class="meta">单文件离线看板 · 内嵌全部汇总、统计检验与敏感性数据</div>
</header>

<section class="card">
  <div class="card-title">
    <h2>多指标趋势对比（默认 {len(ZONE_DEFS)} 里程碑汇总，可切换逐题视图）</h2>
    <div class="btn-group" id="view-btns">
      <button data-v="milestone" class="active">{len(ZONE_DEFS)} 里程碑聚合</button>
      <button data-v="recipe">逐题明细 ({n_total})</button>
    </div>
  </div>
  <div class="btn-group" style="margin-bottom:10px" id="metric-btns">
    <button data-m="tgt" class="active">目标达标率 (%)</button>
    <button data-m="util">按规则综合得分 (%)</button>
    <button data-m="comp">完工率 (%)</button>
    <button data-m="qual">平均品质比 (%)</button>
    <button data-m="rss">峰值内存 RSS (MiB)</button>
    <button data-m="lat">求解延迟 (ms)</button>
    <button data-m="cpu">CPU 核时 (单局/单宏 ms)</button>
  </div>
  <div class="btn-group" style="margin-bottom:10px" id="preset-btns">
    <button data-p="hero">核心代表</button>
    <button data-p="all">全部显示</button>
    <button data-p="f1">仅 icexiv-craft</button>
    <button data-p="f2">仅现代求解器</button>
    <button data-p="f3">仅静态宏</button>
    <button data-p="f4">仅历史版本</button>
    <button data-p="none">清空</button>
  </div>
  <div class="solver-bar" id="solver-bar"></div>
  <div class="chart-wrap"><svg id="timeline-svg" viewBox="0 0 1160 440"></svg></div>
</section>

<section class="card">
  <div class="card-title">
    <h2>{len(ZONE_DEFS)} 分区目标达标率热力表（区分静默失效 B 与不支持 —）</h2>
    <span class="meta">点击列标题可在下方配方明细中按分区筛选</span>
  </div>
  <div class="table-scroll"><table id="heatmap-table"></table></div>
</section>

<section class="card">
  <div class="card-title"><h2>求解器综合指标总表（含 95% CI 与触顶次数，点击列标题排序）</h2></div>
  <div class="table-scroll"><table id="summary-table"></table></div>
</section>

<section class="card">
  <div class="card-title">
    <h2>统计显著性检验（Paired Bootstrap 95% CI, B={BOOTSTRAP_B}）</h2>
    <span class="meta">95% CI 跨越 0 点即统计不可分辨，不作为硬排名依据</span>
  </div>
  <div class="table-scroll"><table id="paired-table"></table></div>
</section>

<section class="card" id="sens-card" style="display:none">
  <div class="card-title">
    <h2>球色权重敏感性（dataset vs community）与 7.55 水道 200 局对照</h2>
    <span class="meta">检验 cn_live_755 校准权重与社区标准权重差异（均含 11 态可观测 Robust）</span>
  </div>
  <div class="table-scroll" style="margin-bottom:14px"><table id="sens-table"></table></div>
  <div class="table-scroll"><table id="ww-table"></table></div>
</section>

<section class="card">
  <div class="card-title">
    <h2>{n_total} 配方明细查询</h2>
    <div class="btn-group">
      <select id="filter-zone"><option value="">全部分区 ({n_total})</option></select>
      <select id="filter-expert">
        <option value="">全部难度</option>
        <option value="1">仅高难专家 ({n_expert})</option>
        <option value="0">仅常规配方 ({n_total - n_expert})</option>
      </select>
      <input type="search" id="filter-search" placeholder="搜索配方名称或版本..." />
    </div>
  </div>
  <div class="table-scroll"><table id="recipe-table"></table></div>
</section>

<div class="tooltip" id="tooltip"></div>

<script>
const DATA = {payload_json};
const state = {{
  view: 'milestone',
  metric: 'tgt',
  visible: new Set(DATA.solvers.filter(s => s.hero).map(s => s.id)),
  sortKey: 'exp_tgt',
  sortDir: -1,
}};

document.getElementById('header-meta').textContent =
  `生成时间：${{DATA.generated_at}} ｜ 配方：${{DATA.meta.n_total}} 道（${{DATA.meta.n_normal}} 常规 + ${{DATA.meta.n_expert}} 高难）｜ 求解器：${{DATA.solvers.length}} 个 ｜ max_steps=${{DATA.meta.max_steps}} ｜ 局数：${{DATA.meta.episodes}}`;

function hmColor(pct) {{
  const stops = [[0,[254,226,226]],[25,[255,237,213]],[50,[254,249,195]],[75,[209,250,229]],[90,[110,231,183]],[100,[5,150,105]]];
  const v = Math.max(0, Math.min(100, pct));
  for (let i = 0; i < stops.length - 1; i++) {{
    const [p0, c0] = stops[i], [p1, c1] = stops[i + 1];
    if (v >= p0 && v <= p1) {{
      const t = (v - p0) / (p1 - p0);
      const r = Math.round(c0[0] + t * (c1[0] - c0[0]));
      const g = Math.round(c0[1] + t * (c1[1] - c0[1]));
      const b = Math.round(c0[2] + t * (c1[2] - c0[2]));
      const lum = 0.299 * r + 0.587 * g + 0.114 * b;
      return [`rgb(${{r}},${{g}},${{b}})`, lum < 145 ? '#FFFFFF' : '#0F172A'];
    }}
  }}
  return ['#059669', '#FFFFFF'];
}}

function fmtMetric(m, v) {{
  if (v === null || v === undefined) return '不支持';
  if (m === 'tgt' || m === 'util' || m === 'comp' || m === 'qual') return v.toFixed(1) + '%';
  if (m === 'rss') return v >= 1024 ? (v / 1024).toFixed(2) + ' GiB' : v.toFixed(1) + ' MiB';
  if (m === 'lat' || m === 'cpu') return v >= 1000 ? (v / 1000).toFixed(2) + ' s' : (v < 1 ? v.toFixed(2) + ' ms' : v.toFixed(1) + ' ms');
  return String(v);
}}

function renderSolverBar() {{
  const bar = document.getElementById('solver-bar');
  bar.innerHTML = '';
  for (const fam of DATA.families) {{
    const group = DATA.solvers.filter(s => s.family === fam.id);
    if (!group.length) continue;
    const row = document.createElement('div');
    row.className = 'fam-row';
    const lbl = document.createElement('span');
    lbl.className = 'fam-label';
    lbl.textContent = fam.name;
    row.appendChild(lbl);
    for (const s of group) {{
      const chip = document.createElement('span');
      chip.className = 'chip' + (state.visible.has(s.id) ? '' : ' off');
      chip.innerHTML = `<span class="swatch" style="background:${{s.color}};${{s.dash ? 'border-top:2px dashed ' + s.color + ';background:none;height:0' : ''}}"></span>${{s.short}}`;
      chip.onclick = () => {{
        if (state.visible.has(s.id)) state.visible.delete(s.id);
        else state.visible.add(s.id);
        renderSolverBar(); renderChart(); renderRecipeTable();
      }};
      row.appendChild(chip);
    }}
    bar.appendChild(row);
  }}
}}

function renderChart() {{
  const svg = document.getElementById('timeline-svg');
  const W = 1160, H = 440, x0 = 70, x1 = W - 26, y0 = 36, y1 = H - 56;
  const pw = x1 - x0, ph = y1 - y0;
  const m = state.metric;
  const isLog = (m === 'rss' || m === 'lat' || m === 'cpu');
  const active = DATA.solvers.filter(s => state.visible.has(s.id));
  const isMile = (state.view === 'milestone');
  const n = isMile ? DATA.zones.length : DATA.recipes.length;
  const step = pw / n;
  const xOf = (i) => x0 + (i + 0.5) * step;

  const getSeries = (s) => isMile
    ? DATA.zones.map(z => s.zones[z.key][m])
    : s.series[m];

  let yMin = 0, yMax = 100;
  if (isLog) {{
    const vals = [];
    for (const s of active) for (const v of getSeries(s)) if (v !== null && v > 0) vals.push(v);
    if (m === 'rss') {{ yMin = 2; let ym = 4096; const mx = vals.length ? Math.max(...vals) * 1.18 : 4096; while (ym < mx) ym *= 2; yMax = ym; }}
    else if (m === 'lat') {{ yMin = 0.008; yMax = Math.max(25000, ...(vals.length ? [Math.max(...vals) * 1.4] : [25000])); }}
    else {{ yMin = 0.25; yMax = Math.max(50000, ...(vals.length ? [Math.max(...vals) * 1.4] : [50000])); }}
  }}
  const yOf = (v) => {{
    if (!isLog) return y1 - (Math.max(0, Math.min(100, v)) / 100) * ph;
    const lv = Math.log10(Math.max(yMin, v));
    return y1 - ((lv - Math.log10(yMin)) / (Math.log10(yMax) - Math.log10(yMin))) * ph;
  }};

  const out = [];
  out.push(`<rect x="${{x0}}" y="${{y0}}" width="${{pw}}" height="${{ph}}" fill="#F8FAFC"/>`);

  if (isMile) {{
    DATA.zones.forEach((z, i) => {{
      if (z.highlight && z.tint) out.push(`<rect x="${{(x0 + i * step).toFixed(1)}}" y="${{y0}}" width="${{step.toFixed(1)}}" height="${{ph}}" fill="${{z.tint}}" fill-opacity="0.62"/>`);
      out.push(`<text x="${{xOf(i).toFixed(1)}}" y="${{y1 + 17}}" text-anchor="middle" font-size="10.5" font-weight="700" fill="${{z.highlight ? '#9A3412' : '#0F172A'}}" font-family="var(--mono)">${{z.line1}}${{z.highlight ? '★' : ''}}</text>`);
      out.push(`<text x="${{xOf(i).toFixed(1)}}" y="${{y1 + 32}}" text-anchor="middle" font-size="10" fill="${{z.highlight ? '#B45309' : '#475569'}}">${{z.line2}}</text>`);
    }});
  }} else {{
    DATA.recipes.forEach((r, i) => {{
      const z = DATA.zones.find(zz => zz.key === r.zone);
      if (z && z.highlight && z.tint) out.push(`<rect x="${{(x0 + i * step).toFixed(1)}}" y="${{y0}}" width="${{step.toFixed(1)}}" height="${{ph}}" fill="${{z.tint}}" fill-opacity="0.55"/>`);
    }});
    for (const ti of DATA.patch_ticks) {{
      if (ti >= 0 && ti < DATA.recipes.length) {{
        out.push(`<text x="${{xOf(ti).toFixed(1)}}" y="${{y1 + 16}}" text-anchor="middle" font-size="9.5" fill="#475569" font-family="var(--mono)">${{DATA.recipes[ti].patch}}</text>`);
      }}
    }}
  }}

  const ticks = !isLog
    ? [[0,'0%'],[25,'25%'],[50,'50%'],[75,'75%'],[100,'100%']]
    : (m === 'rss'
        ? [[4,'4M'],[16,'16M'],[64,'64M'],[256,'256M'],[1024,'1G'],[4096,'4G'],[8192,'8G'],[16384,'16G']]
        : (m === 'lat'
            ? [[0.01,'0.01ms'],[0.1,'0.1ms'],[1,'1ms'],[10,'10ms'],[100,'100ms'],[1000,'1s'],[10000,'10s']]
            : [[0.3,'0.3ms'],[1,'1ms'],[10,'10ms'],[100,'100ms'],[1000,'1s'],[10000,'10s'],[100000,'100s']]));
  for (const [tv, tlbl] of ticks) {{
    if (isLog && (tv < yMin || tv > yMax * 1.01)) continue;
    const yy = yOf(tv);
    out.push(`<line x1="${{x0}}" y1="${{yy.toFixed(1)}}" x2="${{x1}}" y2="${{yy.toFixed(1)}}" stroke="#E2E8F0" stroke-width="1"/>`);
    out.push(`<text x="${{x0 - 8}}" y="${{(yy + 3.5).toFixed(1)}}" text-anchor="end" font-size="10" fill="#475569" font-family="var(--mono)">${{tlbl}}</text>`);
  }}
  out.push(`<rect x="${{x0}}" y="${{y0}}" width="${{pw}}" height="${{ph}}" fill="none" stroke="#CBD5E1" stroke-width="1.1"/>`);

  for (const s of active) {{
    const arr = getSeries(s);
    let seg = [];
    const flush = () => {{
      if (seg.length >= 2) {{
        const pts = seg.map(p => `${{p[0].toFixed(1)}},${{p[1].toFixed(1)}}`).join(' ');
        const dashAttr = s.dash ? ` stroke-dasharray="${{s.dash}}"` : '';
        out.push(`<polyline points="${{pts}}" fill="none" stroke="${{s.color}}" stroke-width="2.3"${{dashAttr}} stroke-linejoin="round" stroke-linecap="round"/>`);
      }}
      for (const p of seg) {{
        out.push(`<circle cx="${{p[0].toFixed(1)}}" cy="${{p[1].toFixed(1)}}" r="${{isMile ? 3.8 : 2.6}}" fill="${{s.color}}" stroke="#FFF" stroke-width="1.1"/>`);
      }}
      seg = [];
    }};
    for (let i = 0; i < n; i++) {{
      if (arr[i] === null || arr[i] === undefined) flush();
      else seg.push([xOf(i), yOf(arr[i])]);
    }}
    flush();
  }}

  out.push(`<line id="hover-line" x1="-10" y1="${{y0}}" x2="-10" y2="${{y1}}" stroke="#0F172A" stroke-width="1" stroke-dasharray="3,2" opacity="0.55" style="display:none"/>`);
  for (let i = 0; i < n; i++) out.push(`<rect class="hit" data-i="${{i}}" x="${{(x0 + i * step).toFixed(1)}}" y="${{y0}}" width="${{step.toFixed(1)}}" height="${{ph}}" fill="transparent"/>`);
  svg.innerHTML = out.join('');

  const hline = document.getElementById('hover-line');
  const tt = document.getElementById('tooltip');
  svg.querySelectorAll('.hit').forEach(el => {{
    el.addEventListener('mouseenter', e => showTooltip(Number(el.dataset.i), e));
    el.addEventListener('mousemove', e => moveTooltip(e));
    el.addEventListener('mouseleave', () => {{ hline.style.display = 'none'; tt.style.display = 'none'; }});
  }});

  function showTooltip(idx, e) {{
    hline.setAttribute('x1', xOf(idx).toFixed(1));
    hline.setAttribute('x2', xOf(idx).toFixed(1));
    hline.style.display = 'block';
    const head = isMile ? DATA.zones[idx].csv : `#${{idx + 1}} [${{DATA.recipes[idx].patch}}] ${{DATA.recipes[idx].name}}`;
    const sub = isMile
      ? `里程碑汇总（${{DATA.recipes.filter(r => r.zone === DATA.zones[idx].key).length}} 道配方）`
      : `${{DATA.recipes[idx].zone}} · 难度 ${{DATA.recipes[idx].diff}} / 品质 ${{DATA.recipes[idx].qual}} / 耐久 ${{DATA.recipes[idx].dur}}`;
    const rows = active.map(s => {{
      const v = getSeries(s)[idx];
      let brkAll = false;
      let brkCount = 0;
      let supCount = 0;
      let totCount = 0;
      if (isMile) {{
        const zs = s.zones[DATA.zones[idx].key];
        if (zs && zs.sup > 0 && zs.brk > 0) {{
          brkCount = zs.brk;
          supCount = zs.sup;
          totCount = zs.tot;
          brkAll = (zs.brk === zs.sup);
        }}
      }} else {{
        brkAll = (s.series.status[idx] === 'broken');
      }}
      return {{ s, v, brkAll, brkCount, supCount, totCount }};
    }}).sort((a, b) => {{
      if (a.v === null && b.v === null) return 0;
      if (a.v === null) return 1;
      if (b.v === null) return -1;
      return isLog ? a.v - b.v : b.v - a.v;
    }});
    tt.innerHTML = `<div class="tt-head">${{head}}</div><div class="tt-sub">${{sub}}</div>` +
      rows.map(x => {{
        let valHtml = fmtMetric(m, x.v);
        let valColor = x.v === null ? '#94A3B8' : '#0F172A';
        if (x.brkAll) {{
          const covTag = (isMile && x.supCount < x.totCount) ? ` (${{x.supCount}}/${{x.totCount}})` : '';
          valHtml = `失效 broken${{covTag}}`;
          valColor = '#991B1B';
        }} else if (x.brkCount > 0) {{
          valHtml = `${{fmtMetric(m, x.v)}} (含 ${{x.brkCount}} broken)`;
          valColor = '#991B1B';
        }}
        return `<div class="tt-row"><span><span class="swatch" style="background:${{x.s.color}};margin-right:6px"></span>${{x.s.short}}</span><span class="tt-val" style="color:${{valColor}}">${{valHtml}}</span></div>`;
      }}).join('');
    tt.style.display = 'block';
    moveTooltip(e);
  }}
  function moveTooltip(e) {{
    let left = e.clientX + 16, top = e.clientY + 16;
    if (left + tt.offsetWidth > window.innerWidth - 10) left = e.clientX - tt.offsetWidth - 16;
    if (top + tt.offsetHeight > window.innerHeight - 10) top = e.clientY - tt.offsetHeight - 16;
    tt.style.left = Math.max(8, left) + 'px';
    tt.style.top = Math.max(8, top) + 'px';
  }}
}}

function renderHeatmap() {{
  const tbl = document.getElementById('heatmap-table');
  let html = '<thead><tr><th>求解器</th><th>有效/失效</th>' + DATA.zones.map(z => `<th data-zone="${{z.key}}" style="text-align:center">${{z.line1}}<br>${{z.line2}}</th>`).join('') + '</tr></thead><tbody>';
  for (const s of DATA.solvers) {{
    const cov = s.stats.brk > 0 ? `${{s.stats.eff}}/${{DATA.meta.n_total}} <span class="tag-brk">${{s.stats.brk}}B</span>` : `${{s.stats.eff}}/${{DATA.meta.n_total}}`;
    html += `<tr><td><span class="swatch" style="background:${{s.color}};margin-right:6px"></span>${{s.short}}</td><td class="mono">${{cov}}</td>`;
    for (const z of DATA.zones) {{
      const zs = s.zones[z.key];
      if (!zs || zs.sup === 0 || zs.tgt === null) html += `<td class="hm-cell hm-unsup">—</td>`;
      else if (zs.brk === zs.sup) {{
        const covSub = zs.sup < zs.tot ? `<div style="font-size:10px">(${{zs.sup}}/${{zs.tot}})</div>` : '';
        html += `<td class="hm-cell hm-broken">失效 B${{covSub}}</td>`;
      }} else {{
        const [bg, fg] = hmColor(zs.tgt);
        let sub = '';
        if (zs.brk > 0 && zs.sup < zs.tot) sub = `<div style="font-size:10px">${{zs.sup}}/${{zs.tot}}·${{zs.brk}}B</div>`;
        else if (zs.brk > 0) sub = `<div style="font-size:10px">${{zs.brk}}B</div>`;
        else if (zs.sup < zs.tot) sub = `<div style="font-size:10px;opacity:0.8">${{zs.sup}}/${{zs.tot}}</div>`;
        html += `<td class="hm-cell" style="background:${{bg}};color:${{fg}}">${{zs.tgt.toFixed(1)}}%${{sub}}</td>`;
      }}
    }}
    html += '</tr>';
  }}
  tbl.innerHTML = html + '</tbody>';
  tbl.querySelectorAll('th[data-zone]').forEach(th => {{
    th.onclick = () => {{ document.getElementById('filter-zone').value = th.dataset.zone; renderRecipeTable(); }};
  }});
}}

function renderSummaryTable() {{
  const cols = [
    ['short','求解器'],['version','版本'],['mode','模式'],['eff','有效/失效'],['tgt','全集达标 (95% CI)'],['util','规则得分'],['comp','完工率'],['qual','平均品质比'],
    ['exp_tgt','高难达标 (95% CI)'],['exp_steps','高难步数'],['hits','触顶'],['aq_tgt','7.55水道'],
    ['lat','均值延迟'],['cpu_ep','单局/单宏CPU'],['rss_max','峰值RSS(MiB)'],
  ];
  const sorted = [...DATA.solvers].sort((a, b) => {{
    const va = (state.sortKey === 'short' || state.sortKey === 'mode' || state.sortKey === 'version') ? a[state.sortKey] : a.stats[state.sortKey];
    const vb = (state.sortKey === 'short' || state.sortKey === 'mode' || state.sortKey === 'version') ? b[state.sortKey] : b.stats[state.sortKey];
    if (va === null || va === undefined) return 1;
    if (vb === null || vb === undefined) return -1;
    return typeof va === 'string' ? va.localeCompare(vb) * state.sortDir : (va - vb) * state.sortDir;
  }});
  const fmtCi = (v, ci) => v === null ? '—' : `<strong>${{v.toFixed(1)}}%</strong>` + (ci ? ` <span style="color:#64748B;font-size:11px">[${{ci[0]}}–${{ci[1]}}]</span>` : '');
  const tbl = document.getElementById('summary-table');
  tbl.innerHTML = '<thead><tr>' + cols.map(([k, l]) => `<th data-k="${{k}}">${{l}}${{state.sortKey === k ? (state.sortDir > 0 ? ' ↑' : ' ↓') : ''}}</th>`).join('') + '</tr></thead><tbody>' +
    sorted.map(s => {{
      const st = s.stats;
      const cov = st.brk > 0 ? `${{st.eff}}/${{DATA.meta.n_total}} <span class="tag-brk">${{st.brk}}B</span>` : `${{st.eff}}/${{DATA.meta.n_total}}`;
      return `<tr><td><span class="swatch" style="background:${{s.color}};margin-right:6px"></span><strong>${{s.short}}</strong></td><td class="mono" style="color:#475569;font-size:11.5px">${{s.version || '—'}}</td><td class="mono">${{s.mode}}</td><td class="mono">${{cov}}</td><td class="mono">${{fmtCi(st.tgt, st.tgt_ci)}}</td><td class="mono"><strong>${{st.util !== null ? st.util.toFixed(1)+'%' : '—'}}</strong></td><td class="mono">${{st.comp !== null ? st.comp.toFixed(1)+'%' : '—'}}</td><td class="mono">${{st.qual !== null ? st.qual.toFixed(1)+'%' : '—'}}</td><td class="mono">${{fmtCi(st.exp_tgt, st.exp_ci)}}</td><td class="mono">${{st.exp_steps !== null ? st.exp_steps.toFixed(1) : '—'}}</td><td class="mono">${{st.hits}}</td><td class="mono">${{st.aq_tgt !== null ? st.aq_tgt.toFixed(1)+'%' : '—'}}</td><td class="mono">${{fmtMetric('lat', st.lat)}}</td><td class="mono">${{st.cpu_ep !== null ? fmtMetric('cpu', st.cpu_ep) + (s.mode === 'macro' ? '/宏' : '/局') : '—'}}</td><td class="mono">${{st.rss_max !== null ? st.rss_max.toFixed(1) : '—'}}</td></tr>`;
    }}).join('') + '</tbody>';
  tbl.querySelectorAll('th').forEach(th => {{
    th.onclick = () => {{
      const k = th.dataset.k;
      if (state.sortKey === k) state.sortDir *= -1;
      else {{ state.sortKey = k; state.sortDir = (k === 'rss_max' || k === 'lat' || k === 'cpu_ep' || k === 'exp_steps' || k === 'hits') ? 1 : -1; }}
      renderSummaryTable();
    }};
  }});
}}

function renderPairedTable() {{
  const tbl = document.getElementById('paired-table');
  tbl.innerHTML = '<thead><tr><th>范围</th><th>对比组 (A vs B)</th><th>题数</th><th>A 均值</th><th>B 均值</th><th>差值 (A−B)</th><th>名义 95% CI (pp)</th><th>胜/平/负</th><th>Holm p</th><th>校正后判定</th></tr></thead><tbody>' +
    DATA.paired_stats.map(p => {{
      const sign = p.diff > 0 ? '+' : '';
      const badge = p.sig_holm ? `<span class="tag-sig">${{p.verdict}}</span>` : `<span class="tag-ns">${{p.verdict}}</span>`;
      const ph = p.p_holm !== null && p.p_holm !== undefined ? p.p_holm.toFixed(4) : '—';
      return `<tr><td>${{p.scope}}</td><td><strong>${{p.pair}}</strong></td><td class="mono">${{p.n}}</td><td class="mono">${{p.a.toFixed(1)}}%</td><td class="mono">${{p.b.toFixed(1)}}%</td><td class="mono"><strong>${{sign}}${{p.diff.toFixed(2)}}pp</strong></td><td class="mono">[${{p.lo >= 0 ? '+' : ''}}${{p.lo.toFixed(2)}}, ${{p.hi >= 0 ? '+' : ''}}${{p.hi.toFixed(2)}}]</td><td class="mono">${{p.wlt}}</td><td class="mono">${{ph}}</td><td>${{badge}}</td></tr>`;
    }}).join('') + '</tbody>';
}}

function renderSensitivityTables() {{
  if (!DATA.sensitivity.length && !DATA.waterway.length) return;
  document.getElementById('sens-card').style.display = 'block';
  if (DATA.sensitivity.length) {{
    const fmtCi2 = ci => ci ? `[${{ci[0] >= 0 ? '+' : ''}}${{ci[0].toFixed(2)}}, ${{ci[1] >= 0 ? '+' : ''}}${{ci[1].toFixed(2)}}]` : '—';
    document.getElementById('sens-table').innerHTML =
      '<thead><tr><th>求解器</th><th>高难 dataset</th><th>高难 community</th><th>高难 Δ</th><th>高难名义 95% CI</th><th>高难判定</th><th>全集 dataset</th><th>全集 community</th><th>全集 Δ</th><th>全集名义 95% CI</th></tr></thead><tbody>' +
      DATA.sensitivity.map(r => {{
        const fd = v => v === null ? '—' : (v > 0 ? '+' : '') + v.toFixed(1) + 'pp';
        return `<tr><td><span class="swatch" style="background:${{r.color}};margin-right:6px"></span><strong>${{r.short}}</strong></td><td class="mono">${{r.ex_ds !== null ? r.ex_ds.toFixed(1)+'%' : '—'}}</td><td class="mono">${{r.ex_cm !== null ? r.ex_cm.toFixed(1)+'%' : '—'}}</td><td class="mono">${{fd(r.ex_d)}}</td><td class="mono">${{fmtCi2(r.ex_ci)}}</td><td>${{r.ex_v}}</td><td class="mono">${{r.ov_ds !== null ? r.ov_ds.toFixed(1)+'%' : '—'}}</td><td class="mono">${{r.ov_cm !== null ? r.ov_cm.toFixed(1)+'%' : '—'}}</td><td class="mono">${{fd(r.ov_d)}}</td><td class="mono">${{fmtCi2(r.ov_ci)}}</td></tr>`;
      }}).join('') + '</tbody>';
  }}
  if (DATA.waterway.length) {{
    document.getElementById('ww-table').innerHTML =
      '<thead><tr><th>7.55 水道 200 局求解器</th><th>dataset 达标 (Wilson 95% CI)</th><th>dataset 均步数</th><th>community 达标 (Wilson 95% CI)</th><th>community 均步数</th><th>触顶</th></tr></thead><tbody>' +
      DATA.waterway.map(w => {{
        const ds = w.ds ? `<strong>${{w.ds.tgt.toFixed(1)}}%</strong> [${{w.ds.lo}}–${{w.ds.hi}}]%` : '—';
        const cm = w.cm ? `<strong>${{w.cm.tgt.toFixed(1)}}%</strong> [${{w.cm.lo}}–${{w.cm.hi}}]%` : '—';
        const hits = (w.ds ? w.ds.hits : 0) + (w.cm ? w.cm.hits : 0);
        return `<tr><td><span class="swatch" style="background:${{w.color}};margin-right:6px"></span><strong>${{w.short}}</strong></td><td class="mono">${{ds}}</td><td class="mono">${{w.ds ? w.ds.steps.toFixed(1) : '—'}}</td><td class="mono">${{cm}}</td><td class="mono">${{w.cm ? w.cm.steps.toFixed(1) : '—'}}</td><td class="mono">${{hits}}</td></tr>`;
      }}).join('') + '</tbody>';
  }}
}}

function renderRecipeTable() {{
  const fz = document.getElementById('filter-zone').value;
  const fe = document.getElementById('filter-expert').value;
  const fq = document.getElementById('filter-search').value.trim().toLowerCase();
  const active = DATA.solvers.filter(s => state.visible.has(s.id));
  const m = state.metric;
  const list = DATA.recipes.filter(r => (!fz || r.zone === fz) && (!fe || (fe === '1' ? r.expert : !r.expert)) && (!fq || r.name.toLowerCase().includes(fq) || r.patch.includes(fq)));
  document.getElementById('recipe-table').innerHTML =
    '<thead><tr><th>版本</th><th>配方名称</th><th>分区</th>' + active.map(s => `<th>${{s.short}}</th>`).join('') + '</tr></thead><tbody>' +
    list.map(r => `<tr><td class="mono">${{r.patch}}</td><td>${{r.name}}${{r.expert ? ' <span style="color:#BE123C;font-size:11px">[高难]</span>' : ''}}</td><td>${{r.zone}}</td>` +
      active.map(s => {{
        const st = s.series.status[r.i];
        if (st === 'broken') return '<td class="hm-broken" style="text-align:right">broken</td>';
        const v = s.series[m][r.i];
        return v === null ? '<td class="hm-unsup" style="text-align:right">—</td>' : `<td class="mono">${{fmtMetric(m, v)}}</td>`;
      }}).join('') + '</tr>').join('') + '</tbody>';
}}

const fzSel = document.getElementById('filter-zone');
DATA.zones.forEach(z => {{ const o = document.createElement('option'); o.value = z.key; o.textContent = z.csv; fzSel.appendChild(o); }});
fzSel.onchange = renderRecipeTable;
document.getElementById('filter-expert').onchange = renderRecipeTable;
document.getElementById('filter-search').oninput = renderRecipeTable;

document.querySelectorAll('#view-btns button').forEach(btn => {{
  btn.onclick = () => {{ state.view = btn.dataset.v; document.querySelectorAll('#view-btns button').forEach(b => b.classList.toggle('active', b === btn)); renderChart(); }};
}});
document.querySelectorAll('#metric-btns button').forEach(btn => {{
  btn.onclick = () => {{ state.metric = btn.dataset.m; document.querySelectorAll('#metric-btns button').forEach(b => b.classList.toggle('active', b === btn)); renderChart(); renderRecipeTable(); }};
}});
document.querySelectorAll('#preset-btns button').forEach(btn => {{
  btn.onclick = () => {{
    const p = btn.dataset.p; state.visible.clear();
    if (p === 'hero') DATA.solvers.filter(s => s.hero).forEach(s => state.visible.add(s.id));
    else if (p === 'all') DATA.solvers.forEach(s => state.visible.add(s.id));
    else if (p.startsWith('f')) DATA.solvers.filter(s => s.family === Number(p[1])).forEach(s => state.visible.add(s.id));
    renderSolverBar(); renderChart(); renderRecipeTable();
  }};
}});

renderSolverBar(); renderChart(); renderHeatmap(); renderSummaryTable(); renderPairedTable(); renderSensitivityTables(); renderRecipeTable();
</script>
</body>
</html>
"""
    out.dashboard_path.write_text(html, encoding="utf-8")


# =============================================================================
# Single-File Mobile-Friendly Self-Contained Report (report.html)
# =============================================================================

def write_mobile_report(
    ds: dict[str, Any],
    recipes: list[dict[str, Any]],
    solvers: list[dict[str, Any]],
    paired_stats: list[dict[str, Any]],
    sens_rows: list[dict[str, Any]],
    waterway: dict[str, dict[str, dict[str, Any]]],
    has_fig8: bool,
    out: OutputPaths,
) -> None:
    out.mobile_report_path.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    rmeta = summarize_run_meta(solvers)
    n_solvers = len(solvers)
    n_total = len(recipes)
    n_expert = sum(1 for r in recipes if r["is_expert"])
    n_normal = n_total - n_expert
    by_id = {s["id"]: s for s in solvers}

    cards_html_parts: list[str] = []
    sh_cz_all = next((p for p in paired_stats if p["scope"] == "overall" and p["solver_a_id"] == "icexiv-sh-det-50ms" and p["solver_b_id"] == "craftzero-v2-512"), None)
    sh_cz_exp = next((p for p in paired_stats if p["scope"] == "expert" and p["solver_a_id"] == "icexiv-sh-det-50ms" and p["solver_b_id"] == "craftzero-v2-512"), None)
    if "craftzero-v2-512" in by_id and "icexiv-sh-det-50ms" in by_id and "icexiv-sh-det-20ms" in by_id and "icexiv-puct-20ms" in by_id:
        cz = by_id["craftzero-v2-512"]["stats"]
        sh = by_id["icexiv-sh-det-50ms"]["stats"]
        sh2 = by_id["icexiv-sh-det-20ms"]["stats"]
        ip = by_id["icexiv-puct-20ms"]["stats"]
        verdict_s = sh_cz_all.get("verdict_holm", sh_cz_all["verdict"]) if sh_cz_all else ""
        ci_s = f"[{sh_cz_exp['ci_lo_pp']:+.2f}, {sh_cz_exp['ci_hi_pp']:+.2f}]pp" if (sh_cz_exp and sh_cz_exp["ci_lo_pp"] is not None) else ""
        cards_html_parts.append(
            f'<div class="kpi-card">'
            f'<div class="kpi-tag" style="color:#2563EB">头部对比（全集 {xml_escape(verdict_s)}）</div>'
            f'<div class="kpi-val">{sh["target_success_rate"]*100:.1f}% / {sh["expert_target_success"]*100:.1f}%</div>'
            f'<div class="kpi-title">icexiv craft-rl-v1-1231 (SH-Det 50ms) vs CraftZero v2 512</div>'
            f'<div class="kpi-desc">{n_expert} 道高难 {sh["expert_target_success"]*100:.1f}% vs {cz["expert_target_success"]*100:.1f}%（{fmt_diff_pp(sh_cz_exp["diff_pp"] if sh_cz_exp else None)}，95% CI {ci_s}）；SH-Det 20ms {sh2["expert_target_success"]*100:.1f}% / PUCT {ip["expert_target_success"]*100:.1f}%</div>'
            f'</div>'
        )
        cards_html_parts.append(
            f'<div class="kpi-card">'
            f'<div class="kpi-tag" style="color:#0F4C81">内存与单局 CPU 核时实测</div>'
            f'<div class="kpi-val">{fmt_rss_short(sh["peak_rss_mib_max"])} / {fmt_rss_short(ip["peak_rss_mib_max"])}</div>'
            f'<div class="kpi-title">SH-Det 50ms / PUCT 20ms vs CraftZero</div>'
            f'<div class="kpi-desc">高难单局 CPU：{fmt_ms_short(sh["expert_cpu_per_episode_ms"], "/局")} / {fmt_ms_short(ip["expert_cpu_per_episode_ms"], "/局")} vs {fmt_ms_short(cz["expert_cpu_per_episode_ms"], "/局")}（RSS {fmt_rss_short(cz["peak_rss_mib_max"])}）</div>'
            f'</div>'
        )
    if "icexiv-pure-rl" in by_id:
        pr = by_id["icexiv-pure-rl"]["stats"]
        cards_html_parts.append(
            f'<div class="kpi-card">'
            f'<div class="kpi-tag" style="color:#059669">零搜索纯策略网络</div>'
            f'<div class="kpi-val">{fmt_ms_short(pr["mean_latency_ms"])}</div>'
            f'<div class="kpi-title">icexiv craft-rl-v1-1231 (Pure RL)</div>'
            f'<div class="kpi-desc">峰值 {fmt_rss_short(pr["peak_rss_mib_max"])} · 高难 {pr["expert_target_success"]*100:.1f}% · 触顶 {pr["max_steps_hits"]} 次</div>'
            f'</div>'
        )
    if "bestcraft-dp" in by_id:
        bc = by_id["bestcraft-dp"]["stats"]
        n_7x = sum(1 for r in recipes if r["expansion"] == "7.x")
        bc_7x_brk = sum(
            1 for r, dr in zip(by_id["bestcraft-dp"]["per_recipe"], recipes)
            if dr["expansion"] == "7.x" and r["_effective_status"] == "broken"
        )
        cards_html_parts.append(
            f'<div class="kpi-card">'
            f'<div class="kpi-tag" style="color:#991B1B">三态支持检测 · 静默失效</div>'
            f'<div class="kpi-val">{bc["recipes_broken"]} 题 broken</div>'
            f'<div class="kpi-title">BestCraft DP (7.x Lv100)</div>'
            f'<div class="kpi-desc">7.x 共 {n_7x} 道配方中有 {bc_7x_brk} 道输出 0 进展宏，已显式标记为 broken 并与正常支持分离</div>'
            f'</div>'
        )

    perf_hits_m, _perf_host_m = _perf_source_summary(solvers)
    perf_note_m = f"（优先来源：1P 独占性能微基准，命中 {perf_hits_m}/{len(solvers)} 家）" if perf_hits_m > 0 else ""
    chart_specs = [
        ("fig1", "fig1_hero_timeline_target_success.png", f"图 1：2.0–7.55 目标达标率双轨道时间轴（{n_normal} 常规 / {n_expert} 高难）", f"采用 80%–100% 分段双比例放大轴，右侧标注该轨支持配方全集均值，清晰呈现版本断崖与 BestCraft 7.x 静默失效。"),
        ("fig2", "fig2_all_solvers_faceted_timeline.png", f"图 2：全量 {n_solvers} 求解器 × {n_total} 配方三态支持与达标矩阵", "区分彩色格（有效支持）、暗红斜纹 B（静默失效 broken）与浅灰斜纹（明确不支持），右侧展示有效覆盖、高难均值与峰值内存。"),
        ("fig3", "fig3_completion_and_quality_timeline.png", "图 3：四大常规高难区完工率、平均品质比与最终达标率对比", "并排拆解 8 个代表求解器在四大常规高难区的完工、品质与达标差异，区分高完工低品质与实际达标。"),
        ("fig4", "fig4_memory_rss_timeline.png", f"图 4：{len(ZONE_DEFS)} 版本里程碑峰值内存 RSS（对数纵轴）", f"对比不同架构求解器在各版本里程碑下的进程峰值内存开销。{perf_note_m}"),
        ("fig5", "fig5_latency_and_cpu_timeline.png", f"图 5：{len(ZONE_DEFS)} 版本里程碑求解延迟与 CPU 核时（对数纵轴）", f"上栏对比在线单步延迟（ms/步）与静态整宏耗时（ms/宏），下栏按模式区分单局（ms/局）与单宏（ms/宏）CPU 核时。{perf_note_m}"),
        ("fig6", "fig6_zone_heatmap.png", f"图 6：全量 {n_solvers} 求解器分版本、高难与宇宙探索（era_bis）能力总览热力图", f"左侧展示 {sum(1 for z in ZONE_DEFS if not z['highlight'])} 个常规版本段与 {sum(1 for z in ZONE_DEFS if z['highlight'])} 个专家高难区单炉达标率，右侧独立展示 10 任务宇宙探索 era_bis 档理论最优 (DP) 与原生调度 (v2) 端到端模拟表现。"),
        ("fig7", "fig7_multi_metric_pareto.png", f"图 7：高难多指标 Pareto 前沿与 {n_expert} 题步数分布", f"四象限展示内存、CPU、平均步数三维度 Pareto 前沿（均带 95% CI）及 {n_expert} 题步数盒须分布。{perf_note_m}"),
    ]
    if has_fig8:
        chart_specs.append(
            ("fig8", "fig8_sensitivity_and_waterway.png", "图 8：球色权重敏感性对照与 7.55 水道 200 局高精测试", "左栏对比 dataset 与 community 两套球色权重下的高难达标率变化；右栏展示 7.55 水道 200 局及 Wilson 95% 置信区间。")
        )
    n_multi_m = int(solvers[0]["stats"]["collectable_total"])
    chart_specs.append(
        ("fig9", "fig9_objective_scoring_and_tiers.png", "图 9：按配方真实品质规则综合得分（mean_utility）与多档收藏品分层", f"对比二元最高目标达标率与按品质规则综合得分，拆解 {n_multi_m} 道多档收藏品的金档与保底分层以及 3 类品质目标分项表现。")
    )

    figures_html_parts: list[str] = []
    for cid, fname, title, desc in chart_specs:
        png_path = out.charts_dir / fname
        if not png_path.exists():
            continue
        b64 = base64.b64encode(png_path.read_bytes()).decode("ascii")
        figures_html_parts.append(
            f'<article class="fig-card" id="sec-{cid}">'
            f'  <div class="fig-head"><h3>{xml_escape(title)}</h3><p>{xml_escape(desc)}</p></div>'
            f'  <div class="fig-img-wrap"><img id="img-{cid}" class="fig-img" src="data:image/png;base64,{b64}" alt="{xml_escape(title)}" loading="lazy" data-title="{xml_escape(title)}" data-file="{fname}"></div>'
            f'  <div class="fig-actions"><span class="fig-hint">长按图片可直接保存 · 点击可全屏放大</span><a class="dl-btn" data-for="img-{cid}" download="{fname}" href="#">下载高清 PNG</a></div>'
            f'</article>'
        )

    ranked = sorted(
        solvers,
        key=lambda s: (
            -(s["stats"]["expert_target_success"] if s["stats"]["expert_supported"] == n_expert else -1.0),
            -(s["stats"]["target_success_rate"] or -1.0),
            s["id"],
        ),
    )
    summary_rows_html: list[str] = []
    for s in ranked:
        st = s["stats"]
        cov = f'{st["recipes_effective_supported"]}/{n_total}' + (f' <span class="brk-tag">{st["recipes_broken"]}B</span>' if st["recipes_broken"] else "")
        exp_s = f'{st["expert_target_success"]*100:.1f}% <span class="sub-tag">{fmt_ci_pct(st["expert_target_ci"])}</span>' if st["expert_supported"] > 0 and st["expert_target_success"] is not None else '<span class="muted">—</span>'
        ex_steps = f'{st["expert_mean_steps"]:.1f}' if st["expert_mean_steps"] is not None else "—"
        summary_rows_html.append(
            f'<tr>'
            f'  <td class="sticky-col"><span class="dot" style="background:{s["color"]}"></span><strong>{xml_escape(s["short"])}</strong></td>'
            f'  <td class="mono">{s["mode"]}</td><td class="mono">{cov}</td>'
            f'  <td class="mono"><strong>{md_pct(st["target_success_rate"])}</strong></td>'
            f'  <td class="mono"><strong>{md_pct(st["mean_utility"])}</strong></td>'
            f'  <td class="mono">{md_pct(st["completion_rate"])}</td>'
            f'  <td class="mono">{exp_s}</td>'
            f'  <td class="mono">{ex_steps}</td>'
            f'  <td class="mono">{st["max_steps_hits"]}</td>'
            f'  <td class="mono">{fmt_ms_short(st["mean_latency_ms"])}</td>'
            f'  <td class="mono">{fmt_ms_short(st["mean_cpu_per_episode_ms"], st["cpu_unit"])}</td>'
            f'  <td class="mono">{fmt_rss_short(st["peak_rss_mib_max"])}</td>'
            f'</tr>'
        )

    paired_rows_html = []
    for p in paired_stats:
        ci_s = f"[{p['ci_lo_pp']:+.2f}, {p['ci_hi_pp']:+.2f}]" if p["ci_lo_pp"] is not None else "—"
        cls = "sig-badge" if p.get("significant_holm") else "ns-badge"
        vh = p.get("verdict_holm", p["verdict"])
        ph_s = f"{p['p_holm']:.4f}" if p.get("p_holm") is not None else "—"
        paired_rows_html.append(
            f'<tr>'
            f'  <td class="sticky-col"><strong>{xml_escape(p["solver_a"])} vs {xml_escape(p["solver_b"])}</strong></td>'
            f'  <td>{xml_escape(p["scope_label"])}</td>'
            f'  <td class="mono">{p["mean_a_pct"]:.1f}% / {p["mean_b_pct"]:.1f}%</td>'
            f'  <td class="mono"><strong>{fmt_diff_pp(p["diff_pp"])}</strong></td>'
            f'  <td class="mono">{ci_s}</td>'
            f'  <td class="mono">{p["wins_a"]}/{p["ties"]}/{p["wins_b"]}</td>'
            f'  <td class="mono">{ph_s}</td>'
            f'  <td><span class="{cls}">{xml_escape(vh)}</span></td>'
            f'</tr>'
        )

    sens_section_html = ""
    if sens_rows or waterway:
        parts = ['<h2 class="sec-title" id="sensitivity">球色敏感性与 7.55 水道 200 局对照</h2>']
        if sens_rows:
            srows = []
            for r in sorted(sens_rows, key=lambda x: (-(x["expert"]["dataset_pct"] if x["has_expert"] else -1.0), x["solver_id"])):
                ex, ov = r["expert"], r["overall"]
                ex_s = f"{ex['dataset_pct']:.1f}% → {ex['community_pct']:.1f}% ({fmt_diff_pp(ex['delta_pp'])})" if ex["n"] > 0 else "—"
                ex_ci = f"[{ex['ci_lo_pp']:+.2f}, {ex['ci_hi_pp']:+.2f}]" if ex["n"] > 0 else "—"
                ov_s = f"{ov['dataset_pct']:.1f}% → {ov['community_pct']:.1f}% ({fmt_diff_pp(ov['delta_pp'])})"
                srows.append(
                    f'<tr><td class="sticky-col"><span class="dot" style="background:{r["color"]}"></span><strong>{xml_escape(r["short"])}</strong></td>'
                    f'<td class="mono">{ex_s}</td><td class="mono">{ex_ci}</td><td>{xml_escape(ex["verdict"])}</td><td class="mono">{ov_s}</td></tr>'
                )
            parts.append(
                '<section class="table-card"><p class="table-note">dataset（cn_live_755 校准权重）vs community（社区标准权重），两套口径均保留 11 态可观测 Robust，Δ = 社区 − 校准。</p>'
                '<div class="table-scroll"><table><thead><tr><th class="sticky-col">求解器</th><th>高难变化</th><th>高难 95% CI</th><th>高难判定</th><th>全集变化</th></tr></thead>'
                f'<tbody>{"".join(srows)}</tbody></table></div></section>'
            )
        if waterway:
            wrows = []
            for sid in sorted(waterway.keys(), key=lambda x: -(waterway[x].get("dataset", waterway[x].get("community", {})).get("target_success_rate", 0.0))):
                short = by_id[sid]["short"] if sid in by_id else sid
                col = by_id[sid]["color"] if sid in by_id else "#0F4C81"
                rd, rc = waterway[sid].get("dataset"), waterway[sid].get("community")
                ds_s = f'<strong>{rd["target_success_rate"]*100:.1f}%</strong> [{rd["wilson_lo"]*100:.1f}–{rd["wilson_hi"]*100:.1f}]% · {rd["mean_steps"]:.0f}步' if rd else "—"
                cm_s = f'<strong>{rc["target_success_rate"]*100:.1f}%</strong> [{rc["wilson_lo"]*100:.1f}–{rc["wilson_hi"]*100:.1f}]% · {rc["mean_steps"]:.0f}步' if rc else "—"
                hits = (rd["max_steps_hits"] if rd else 0) + (rc["max_steps_hits"] if rc else 0)
                wrows.append(
                    f'<tr><td class="sticky-col"><span class="dot" style="background:{col}"></span><strong>{xml_escape(short)}</strong></td>'
                    f'<td class="mono">{ds_s}</td><td class="mono">{cm_s}</td><td class="mono">{hits}</td></tr>'
                )
            parts.append(
                '<section class="table-card"><p class="table-note">7.55 损毁的水道（dt_7_55_aqueduct_5star）200 局高精对照（均含 11 态可观测 Robust），区间为 Wilson 95% CI。</p>'
                '<div class="table-scroll"><table><thead><tr><th class="sticky-col">求解器</th><th>dataset (校准权重)</th><th>community (社区权重)</th><th>触顶</th></tr></thead>'
                f'<tbody>{"".join(wrows)}</tbody></table></div></section>'
            )
        sens_section_html = "\n".join(parts)

    n_charts = len(figures_html_parts)
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>FF14 2.0–7.55 生产求解器评测报告</title>
<style>
  :root {{
    --bg: #F8FAFC; --card: #FFFFFF; --border: #E2E8F0; --border-strong: #CBD5E1;
    --text: #0F172A; --sub: #475569; --muted: #64748B; --accent: #0F4C81;
    --font: 'HarmonyOS Sans SC', 'PingFang SC', 'Noto Sans CJK SC', -apple-system, BlinkMacSystemFont, sans-serif;
    --mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--text); font-family: var(--font); font-size: 14px; line-height: 1.55; }}
  .page {{ max-width: 1120px; margin: 0 auto; padding: 16px 14px 56px; }}
  @media (min-width: 768px) {{ .page {{ padding: 28px 28px 64px; }} }}
  header.hero {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }}
  header.hero h1 {{ margin: 0 0 6px; font-size: 21px; line-height: 1.3; font-weight: 700; }}
  .hero-meta {{ color: var(--sub); font-size: 12.5px; margin-bottom: 12px; }}
  .nav-pills {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .nav-pills a {{ text-decoration: none; color: var(--accent); background: #EFF6FF; border: 1px solid #BFDBFE; border-radius: 999px; padding: 4px 10px; font-size: 12px; font-weight: 600; }}
  .kpi-grid {{ display: grid; grid-template-columns: 1fr; gap: 10px; margin-bottom: 18px; }}
  @media (min-width: 600px) {{ .kpi-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
  @media (min-width: 1000px) {{ .kpi-grid {{ grid-template-columns: repeat(4, 1fr); }} }}
  .kpi-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 15px; }}
  .kpi-tag {{ font-size: 11.5px; font-weight: 700; margin-bottom: 4px; }}
  .kpi-val {{ font-family: var(--mono); font-size: 21px; font-weight: 700; line-height: 1.2; margin-bottom: 4px; }}
  .kpi-title {{ font-size: 13px; font-weight: 700; margin-bottom: 4px; }}
  .kpi-desc {{ font-size: 12px; color: var(--sub); line-height: 1.45; }}
  .sec-title {{ font-size: 17px; font-weight: 700; margin: 22px 2px 10px; }}
  .fig-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 16px; }}
  .fig-head h3 {{ margin: 0 0 4px; font-size: 15px; font-weight: 700; }}
  .fig-head p {{ margin: 0 0 12px; font-size: 12.5px; color: var(--sub); }}
  .fig-img-wrap {{ background: #FFF; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; cursor: zoom-in; }}
  .fig-img {{ display: block; width: 100%; height: auto; }}
  .fig-actions {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-top: 10px; }}
  .fig-hint {{ font-size: 11.5px; color: var(--muted); }}
  .dl-btn {{ text-decoration: none; background: var(--accent); color: #FFF; font-size: 12.5px; font-weight: 600; padding: 6px 12px; border-radius: 6px; }}
  .table-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 16px; }}
  .table-note {{ font-size: 12px; color: var(--muted); margin: 0 0 10px; }}
  .table-scroll {{ overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; }}
  table {{ width: 100%; border-collapse: separate; border-spacing: 0; font-size: 12px; }}
  th, td {{ padding: 7px 9px; border-bottom: 1px solid var(--border); text-align: right; white-space: nowrap; background: #FFF; }}
  th {{ background: #F8FAFC; color: var(--sub); font-weight: 700; }}
  .sticky-col {{ position: sticky; left: 0; z-index: 2; text-align: left !important; border-right: 1px solid var(--border); }}
  thead .sticky-col {{ z-index: 3; background: #F8FAFC; }}
  .dot {{ display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }}
  .mono {{ font-family: var(--mono); }}
  .muted {{ color: #94A3B8; }}
  .sub-tag {{ color: var(--muted); font-size: 10.5px; }}
  .brk-tag {{ background: #FEE2E2; color: #991B1B; padding: 1px 5px; border-radius: 4px; font-size: 10.5px; font-weight: 700; }}
  .sig-badge {{ background: #ECFDF5; color: #047857; padding: 2px 7px; border-radius: 99px; font-size: 11px; font-weight: 600; }}
  .ns-badge {{ background: #F1F5F9; color: #475569; padding: 2px 7px; border-radius: 99px; font-size: 11px; }}
  .lightbox {{ position: fixed; inset: 0; z-index: 100; background: rgba(15, 23, 42, 0.92); display: none; flex-direction: column; padding: 12px; }}
  .lightbox.open {{ display: flex; }}
  .lb-bar {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; color: #FFF; padding: 4px 4px 10px; font-size: 13px; }}
  .lb-actions {{ display: flex; gap: 8px; }}
  .lb-btn {{ background: rgba(255,255,255,0.16); color: #FFF; border: 1px solid rgba(255,255,255,0.28); border-radius: 6px; padding: 6px 12px; font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer; }}
  .lb-body {{ flex: 1; overflow: auto; display: flex; align-items: center; justify-content: center; }}
  .lb-body img {{ max-width: 100%; max-height: 100%; border-radius: 6px; background: #FFF; }}
  footer {{ text-align: center; color: var(--muted); font-size: 12px; margin-top: 24px; }}
</style>
</head>
<body>
<div class="page">
  <header class="hero">
    <h1>FF14 2.0–7.55 生产求解器评测报告</h1>
    <div class="hero-meta">生成时间：{now_str} ｜ {n_total} 道互异配方（{n_normal} 常规 + {n_expert} 高难）｜ {n_solvers} 个求解器 ｜ max_steps={rmeta['max_steps_str']} ｜ {rmeta['ep_normal_str']}/{rmeta['ep_expert_str']} 局</div>
    <nav class="nav-pills">
      <a href="#charts">{n_charts} 张高清图表</a>
      <a href="#overall">总榜与资源</a>
      <a href="#stats">统计显著性</a>
      {'<a href="#sensitivity">球色敏感性与 200 局水道</a>' if (sens_rows or waterway) else ''}
    </nav>
  </header>

  <section class="kpi-grid">{''.join(cards_html_parts)}</section>

  <h2 class="sec-title" id="charts">高清图表（点击全屏放大 · 可下载原图）</h2>
  {''.join(figures_html_parts)}

  <h2 class="sec-title" id="overall">全量 {n_solvers} 个求解器总榜与资源占用</h2>
  <section class="table-card">
    <p class="table-note">覆盖列显示「有效支持 / 总题数」，红标 kB 表示静默失效（broken）题数；高难达标率附 95% 自助法置信区间。</p>
    <div class="table-scroll">
      <table>
        <thead><tr>
          <th class="sticky-col">求解器</th><th>模式</th><th>有效覆盖</th><th>全集达标</th><th>规则得分</th><th>完工率</th>
          <th>高难 ({n_expert}) & 95% CI</th><th>高难步数</th><th>触顶</th><th>均值延迟</th><th>单局/单宏 CPU</th><th>峰值 RSS</th>
        </tr></thead>
        <tbody>{''.join(summary_rows_html)}</tbody>
      </table>
    </div>
  </section>

  <h2 class="sec-title" id="stats">统计显著性检验（Paired Bootstrap, B={BOOTSTRAP_B}）</h2>
  <section class="table-card">
    <p class="table-note">名义 95% CI 保留 2 位小数，并按范围做 Holm-Bonferroni 校正；校正后未显著或区间跨 0 不作为硬排名依据。</p>
    <div class="table-scroll">
      <table>
        <thead><tr>
          <th class="sticky-col">对比组 (A vs B)</th><th>范围</th><th>A / B 均值</th><th>差值 (A−B)</th><th>名义 95% CI (pp)</th><th>胜/平/负</th><th>Holm p</th><th>校正后判定</th>
        </tr></thead>
        <tbody>{''.join(paired_rows_html)}</tbody>
      </table>
    </div>
  </section>

  {sens_section_html}

  <footer>单文件离线报告 · 由 viz/generate_all.py 自动生成（共 {n_solvers} 组实测，seed_isolation={rmeta['seed_isolation']}）</footer>
</div>

<div class="lightbox" id="lightbox" role="dialog" aria-modal="true">
  <div class="lb-bar">
    <span id="lb-title"></span>
    <div class="lb-actions">
      <a id="lb-dl" class="lb-btn" download href="#">下载原图</a>
      <button id="lb-close" class="lb-btn" type="button">关闭</button>
    </div>
  </div>
  <div class="lb-body" id="lb-body"><img id="lb-img" src="" alt=""></div>
</div>

<script>
document.addEventListener('DOMContentLoaded', () => {{
  document.querySelectorAll('.dl-btn[data-for]').forEach(a => {{
    const img = document.getElementById(a.dataset.for);
    if (img) a.href = img.src;
  }});
  const lb = document.getElementById('lightbox');
  const lbImg = document.getElementById('lb-img');
  const lbTitle = document.getElementById('lb-title');
  const lbDl = document.getElementById('lb-dl');
  const closeLb = () => {{ lb.classList.remove('open'); document.body.style.overflow = ''; }};
  document.querySelectorAll('.fig-img').forEach(img => {{
    img.addEventListener('click', () => {{
      lbImg.src = img.src; lbImg.alt = img.alt;
      lbTitle.textContent = img.dataset.title || img.alt;
      lbDl.href = img.src; lbDl.download = img.dataset.file || 'chart.png';
      lb.classList.add('open'); document.body.style.overflow = 'hidden';
    }});
  }});
  document.getElementById('lb-close').addEventListener('click', closeLb);
  document.getElementById('lb-body').addEventListener('click', e => {{ if (e.target.id === 'lb-body') closeLb(); }});
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLb(); }});
}});
</script>
</body>
</html>
"""
    out.mobile_report_path.write_text(html, encoding="utf-8")


# =============================================================================
# CLI & Main Entrypoint
# =============================================================================

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Generate charts (fig1-fig9), statistical tables, docs/reports/single-craft.md, dashboard.html, and report.html from benchmark JSONs.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH, help="Path to recipes_2x_to_7x.json.")
    p.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR, help="Directory with main benchmark solver JSONs.")
    p.add_argument("--community-dir", type=Path, default=DEFAULT_COMMUNITY_DIR, help="Optional directory with community orb sensitivity JSONs.")
    p.add_argument("--waterway-dir", type=Path, default=DEFAULT_WATERWAY_DIR, help="Optional directory with 200-episode waterway JSONs.")
    p.add_argument("--cosmic-dp-dir", type=Path, default=ROOT / "results/cosmic_sweep/pen_fp_ns_150", help="Optional directory with era_bis (pen_fp_ns_150) Cosmic Pass 1 DP JSONs.")
    p.add_argument("--cosmic-online-dir", type=Path, default=ROOT / "results/cosmic_mission/pen_fp_ns_150/standard_live/native", help="Optional directory with era_bis (pen_fp_ns_150) Cosmic Pass 2 Native v2 JSONs.")
    p.add_argument("--perf-dir", type=Path, default=DEFAULT_PERF_DIR, help="Optional directory with standalone 1P exclusive performance & memory microbench JSONs (falls back seamlessly to full-run JSONs if absent).")
    p.add_argument("--out-dir", type=Path, default=None, help="Optional isolated output directory (writes charts/, tables/, single-craft.md, dashboard.html, report.html inside it).")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    check_rsvg_convert()
    out = OutputPaths(args.out_dir)

    ds, recipes = load_dataset(args.dataset)
    boot_batch = _BootstrapBatch()
    solvers = load_solvers_from_dir(args.results_dir, recipes, boot_batch=boot_batch)
    if not solvers:
        print(f"[ERROR] No valid result JSON files found in {args.results_dir}", file=sys.stderr)
        sys.exit(1)

    perf_records, perf_meta = load_perf_microbench(args.perf_dir)
    perf_info = apply_perf_microbench_overrides(solvers, perf_records, perf_meta)
    if perf_info["enabled"]:
        print(
            f"Applied 1P exclusive perf microbench overrides from {args.perf_dir}: "
            f"{perf_info['matched_count']}/{perf_info['total_solvers']} solver(s) matched"
        )

    comm_solvers = load_solvers_from_dir(args.community_dir, recipes, boot_batch=boot_batch) if args.community_dir.exists() else []
    waterway = load_waterway_200ep(args.waterway_dir) if args.waterway_dir.exists() else {}
    cosmic_era_bis = load_cosmic_era_bis_summary(args.cosmic_dp_dir, args.cosmic_online_dir)

    by_id_main = {s["id"]: s for s in solvers}
    paired_stats = compute_paired_stats(recipes, solvers, boot_batch=boot_batch)
    sens_rows = compute_sensitivity_stats(recipes, solvers, comm_solvers, boot_batch=boot_batch) if comm_solvers else []
    waterway_tests = compute_waterway_tests(waterway, by_id_main, boot_batch=boot_batch) if waterway else []
    boot_batch.flush()

    n_total = len(recipes)
    print(f"Loaded {n_total} recipes and {len(solvers)} main solvers from {args.results_dir}:")
    for s in solvers:
        st = s["stats"]
        ts = f"{st['target_success_rate']*100:.1f}%" if st["target_success_rate"] is not None else "—"
        et = f"{st['expert_target_success']*100:.1f}%" if st["expert_target_success"] is not None else "—"
        brk_s = f" brk={st['recipes_broken']}" if st["recipes_broken"] else ""
        print(f"  - {s['id']:24s} ({s['mode']:5s}) eff={st['recipes_effective_supported']:2d}/{n_total}{brk_s:7s} tgt={ts:>6s} exp={et:>6s} rss={fmt_rss_short(st['peak_rss_mib_max'])}")

    if comm_solvers:
        print(f"Loaded {len(comm_solvers)} community-orb sensitivity solvers from {args.community_dir}")
    if waterway:
        print(f"Loaded {len(waterway)} waterway-200ep solvers from {args.waterway_dir}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=9) as png_ex:
        out.png_executor = png_ex
        try:
            build_fig1_hero(recipes, solvers, out)
            build_fig2_strip_matrix(recipes, solvers, out)
            build_fig3_expert_triple(recipes, solvers, paired_stats, out)
            build_fig4_memory_rss(recipes, solvers, out)
            build_fig5_latency_cpu(recipes, solvers, out)
            build_fig6_zone_heatmap(recipes, solvers, out, cosmic_era_bis=cosmic_era_bis)
            build_fig7_multi_metric_pareto(recipes, solvers, out)
            has_fig8 = build_fig8_sensitivity_and_waterway(recipes, solvers, sens_rows, waterway, out, ww_tests=waterway_tests)
            build_fig9_objective_scoring(recipes, solvers, out)

            csv_files = write_csv_tables(recipes, solvers, paired_stats, sens_rows, waterway, out, ww_tests=waterway_tests)
            write_report(ds, recipes, solvers, paired_stats, sens_rows, waterway, has_fig8, csv_files, out, ww_tests=waterway_tests)
            write_dashboard(recipes, solvers, paired_stats, sens_rows, waterway, out)
            out.wait_png_renders()
        finally:
            out.png_executor = None

    write_mobile_report(ds, recipes, solvers, paired_stats, sens_rows, waterway, has_fig8, out)

    n_figs = 9 if has_fig8 else 8
    print("\nGenerated all outputs successfully:")
    print(f"  Charts:        {out.charts_dir} ({n_figs} SVG + {n_figs} PNG)")
    print(f"  Tables:        {out.tables_dir} ({', '.join(csv_files)})")
    print(f"  Report (MD):   {out.report_path}")
    print(f"  Report (HTML): {out.mobile_report_path}")
    print(f"  Dashboard:     {out.dashboard_path}")


if __name__ == "__main__":
    main()
