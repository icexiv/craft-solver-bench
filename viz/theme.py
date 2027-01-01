"""
Shared visual theme and fixed solver family color palette for craft-solver-bench.

Imported by both:
  - viz/generate_all.py           (45-recipe single-craft SVG/PNG report & dashboard)
  - viz/generate_cosmic_report.py (10-mission 16-tier cosmic exploration matplotlib PNGs)

Ensures consistent typography, white canvas, subtle gray grids, borderless top/right
axes, external legends, and identical solver colors across every chart in the repo.
"""

from __future__ import annotations

import os
import re
from typing import Any

# =============================================================================
# Core Editorial Palette & Typography
# =============================================================================

C_BG = "#FFFFFF"
C_PLOT_BG = "#FFFFFF"
C_BAND_ALT = "#F9FAFB"
C_CARD_BG = "#F9FAFB"
C_BORDER = "#D1D5DB"
C_GRID = "#E5E7EB"
C_TEXT = "#111827"
C_SUBTEXT = "#4B5563"
C_MUTED = "#6B7280"

C_UNSUP_BG = "#F3F4F6"
C_UNSUP_TEXT = "#9CA3AF"
C_BROKEN_BG = "#7F1D1D"
C_BROKEN_LIGHT = "#FEE2E2"
C_BROKEN_TEXT = "#991B1B"

# Accent helper colors (for non-solver annotations like reference lines / shadow delta)
C_ACCENT_TEAL = "#0D9488"
C_ACCENT_BLUE = "#1D4ED8"
C_ACCENT_AMBER = "#D97706"
C_ACCENT_ROSE = "#E11D48"
C_ACCENT_PURPLE = "#7C3AED"

DPI = 300

FONT_SANS_CSS = "'HarmonyOS Sans SC', 'Noto Sans CJK SC', 'Source Han Sans SC', 'PingFang SC', 'Microsoft YaHei', sans-serif"
FONT_MONO_CSS = "'JetBrains Mono', 'DejaVu Sans Mono', 'HarmonyOS Sans SC', monospace"

CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "HarmonyOS Sans SC",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "LXGW WenKai",
    "WenQuanYi Micro Hei",
    "PingFang SC",
    "Microsoft YaHei",
    "SimHei",
)

# =============================================================================
# Fixed Repo-Wide Solver Family Palette
# =============================================================================
# Same solver ALWAYS keeps the exact same color in both single-craft & cosmic charts:
#   - icexiv family   : deep-to-sky blue gradient (#1D4ED8 -> #93C5FD)
#   - SirenCraft 2-ply: emerald green (#16A34A)
#   - CraftZero v2 512     : deep teal (#0D9488) solid
#   - CraftZero v2 Pure Net: dark pine teal (#115E59) dashed (high contrast on white)
#   - Artisan family  : warm amber (#D97706 / #F59E0B)
#   - Raphael-RS      : soft violet (#7C3AED / #A78BFA)
#   - Craftimizer     : coral rose (#E11D48 / #FB7185)
#   - BestCraft / RURI / Crafty / legacy : restrained slate grays (#475569..#94A3B8)

FAMILY_COLORS: dict[int, str] = {
    1: "#1D4ED8",  # icexiv-craft
    2: "#0D9488",  # Modern stochastic & neural
    3: "#7C3AED",  # Deterministic static macro
    4: "#64748B",  # Historical / legacy
}

SOLVER_PALETTE: dict[str, dict[str, Any]] = {
    "icexiv-sh-det-50ms": {
        "label": "icexiv SH-Det 50ms",
        "full_label": "icexiv craft-rl-v1-1231 (SH-Det 50ms)",
        "compact": "icexiv SH-Det 50ms",
        "family": 1,
        "order": 10,
        "color": "#1D4ED8",
        "dash": "",
        "width": 2.6,
    },
    "icexiv-sh-det-20ms": {
        "label": "icexiv SH-Det 20ms",
        "full_label": "icexiv craft-rl-v1-1231 (SH-Det 20ms)",
        "compact": "icexiv SH-Det 20ms",
        "family": 1,
        "order": 11,
        "color": "#2563EB",
        "dash": "",
        "width": 2.4,
    },
    "icexiv-puct-20ms": {
        "label": "icexiv PUCT 20ms",
        "full_label": "icexiv craft-rl-v1-1231 (PUCT 20ms)",
        "compact": "icexiv PUCT 20ms",
        "family": 1,
        "order": 12,
        "color": "#0284C7",
        "dash": "",
        "width": 2.9,
    },
    "icexiv-pure-rl": {
        "label": "icexiv Pure RL",
        "full_label": "icexiv craft-rl-v1-1231 (Pure RL)",
        "compact": "icexiv Pure RL",
        "family": 1,
        "order": 13,
        "color": "#38BDF8",
        "dash": "",
        "width": 2.6,
    },
    "icexiv-heuristic-20ms": {
        "label": "icexiv Heuristic 20ms",
        "full_label": "icexiv-craft (Heuristic MCTS 20ms)",
        "compact": "icexiv Heuristic 20ms",
        "family": 1,
        "order": 14,
        "color": "#93C5FD",
        "dash": "6,3",
        "width": 2.2,
    },
    "sirencraft-2ply": {
        "label": "SirenCraft 2-ply",
        "full_label": "SirenCraft (2-ply Expectimax)",
        "compact": "SirenCraft 2-ply",
        "family": 2,
        "order": 18,
        "color": "#16A34A",
        "dash": "",
        "width": 2.9,
    },
    "craftzero-v2-512": {
        "label": "CraftZero v2 512",
        "full_label": "CraftZero v2 512",
        "compact": "CraftZero v2 512",
        "family": 2,
        "order": 19,
        "color": "#0D9488",
        "dash": "",
        "width": 2.9,
    },
    "craftzero-v2-0": {
        "label": "CraftZero v2 Pure Net",
        "full_label": "CraftZero v2 (Pure Net)",
        "compact": "CraftZero v2 Pure",
        "family": 2,
        "order": 20,
        "color": "#115E59",
        "dash": "6,3",
        "width": 2.4,
    },
    "artisan-expert": {
        "label": "Artisan Expert",
        "full_label": "Artisan Expert",
        "compact": "Artisan Expert",
        "family": 2,
        "order": 21,
        "color": "#D97706",
        "dash": "",
        "width": 2.5,
    },
    "artisan-standard": {
        "label": "Artisan Standard",
        "full_label": "Artisan Standard",
        "compact": "Artisan Standard",
        "family": 2,
        "order": 22,
        "color": "#F59E0B",
        "dash": "",
        "width": 2.4,
    },
    "craftimizer-step-50ms": {
        "label": "Craftimizer Step 50ms",
        "full_label": "Craftimizer Step 50ms",
        "compact": "Craftimizer Step",
        "family": 2,
        "order": 23,
        "color": "#E11D48",
        "dash": "",
        "width": 2.4,
    },
    "ruri-cs-search": {
        "label": "RURI C# Search",
        "full_label": "RURI C# Search",
        "compact": "RURI C# Search",
        "family": 2,
        "order": 24,
        "color": "#475569",
        "dash": "",
        "width": 2.2,
    },
    "ruri-g1-onnx": {
        "label": "RURI G1 ONNX",
        "full_label": "RURI G1 ONNX",
        "compact": "RURI G1 ONNX",
        "family": 2,
        "order": 25,
        "color": "#94A3B8",
        "dash": "4,3",
        "width": 2.1,
    },
    "raphael-optimal": {
        "label": "Raphael-RS Optimal",
        "full_label": "Raphael-RS Optimal",
        "compact": "Raphael Optimal",
        "family": 3,
        "order": 30,
        "color": "#7C3AED",
        "dash": "7,3",
        "width": 2.5,
    },
    "raphael-backload": {
        "label": "Raphael-RS Backload",
        "full_label": "Raphael-RS Backload",
        "compact": "Raphael Backload",
        "family": 3,
        "order": 31,
        "color": "#A78BFA",
        "dash": "4,3",
        "width": 2.2,
    },
    "craftimizer-macro": {
        "label": "Craftimizer Macro",
        "full_label": "Craftimizer Macro",
        "compact": "Craftimizer Macro",
        "family": 3,
        "order": 32,
        "color": "#FB7185",
        "dash": "3,3",
        "width": 2.3,
    },
    "bestcraft-dp": {
        "label": "BestCraft DP",
        "full_label": "BestCraft DP",
        "compact": "BestCraft DP",
        "family": 3,
        "order": 33,
        "color": "#475569",
        "dash": "7,3",
        "width": 2.3,
    },
    "crafty": {
        "label": "Crafty MCTS",
        "full_label": "Crafty MCTS",
        "compact": "Crafty MCTS",
        "family": 3,
        "order": 34,
        "color": "#64748B",
        "dash": "5,3",
        "width": 2.1,
    },
    "advancedtouch": {
        "label": "AdvancedTouch (<=6.4)",
        "full_label": "AdvancedTouch (<=6.4)",
        "compact": "AdvTouch",
        "family": 4,
        "order": 40,
        "color": "#64748B",
        "dash": "",
        "width": 2.1,
    },
    "teamcraft": {
        "label": "Teamcraft (<=6.0)",
        "full_label": "Teamcraft (<=6.0)",
        "compact": "Teamcraft",
        "family": 4,
        "order": 41,
        "color": "#94A3B8",
        "dash": "5,3",
        "width": 2.0,
    },
    "fco": {
        "label": "FCO (<=5.21)",
        "full_label": "FCO (<=5.21)",
        "compact": "FCO",
        "family": 4,
        "order": 42,
        "color": "#94A3B8",
        "dash": "3,3",
        "width": 2.0,
    },
    "ffxiv-python-craft": {
        "label": "FFxivPythonCraft (5.3-5.4)",
        "full_label": "FFxivPythonCraft (5.3-5.4)",
        "compact": "PyCraft",
        "family": 4,
        "order": 43,
        "color": "#64748B",
        "dash": "",
        "width": 2.1,
    },
}

FALLBACK_COLORS: tuple[str, ...] = (
    "#1D4ED8",
    "#0D9488",
    "#D97706",
    "#7C3AED",
    "#E11D48",
    "#475569",
)


def canonical_base_solver_id(solver_id: str) -> str:
    """Strip Pass 2 suffix (`-native-v2`, `-cap1-litas1`) to get the base solver ID."""
    return re.sub(
        r"-(?:native(?:-[a-z0-9_]+)?|cap1-litas1)$",
        "",
        solver_id,
        flags=re.IGNORECASE,
    )


def pass2_variant_kind(solver_id: str) -> str:
    """Classify a Pass 2 solver ID as `'cap1_litas1'` or `'dualbox'`."""
    if re.search(r"-cap1-litas1$", solver_id, flags=re.IGNORECASE):
        return "cap1_litas1"
    return "dualbox"


def pass2_variant_label(solver_id: str) -> str:
    """Human-readable neutral Pass 2 mode tag."""
    return "cap1-litas1" if pass2_variant_kind(solver_id) == "cap1_litas1" else "DualBox"


def solver_color(solver_id: str) -> str:
    if solver_id in SOLVER_PALETTE:
        return str(SOLVER_PALETTE[solver_id]["color"])
    base = canonical_base_solver_id(solver_id)
    if base in SOLVER_PALETTE:
        return str(SOLVER_PALETTE[base]["color"])
    return FALLBACK_COLORS[sum(ord(c) for c in solver_id) % len(FALLBACK_COLORS)]


def solver_display_label(solver_id: str, fallback: str | None = None) -> str:
    if solver_id in SOLVER_PALETTE:
        return str(SOLVER_PALETTE[solver_id]["label"])
    base = canonical_base_solver_id(solver_id)
    if base != solver_id and base in SOLVER_PALETTE:
        tag = pass2_variant_label(solver_id)
        return f"{SOLVER_PALETTE[base]['label']} ({tag})"
    return fallback or solver_id


def solver_sort_order(solver_id: str) -> tuple[int, str]:
    if solver_id in SOLVER_PALETTE:
        return (int(SOLVER_PALETTE[solver_id]["order"]), solver_id)
    base = canonical_base_solver_id(solver_id)
    if base in SOLVER_PALETTE:
        return (int(SOLVER_PALETTE[base]["order"]), solver_id)
    return (90, solver_id)


# =============================================================================
# Matplotlib Headless Configuration & Reusable Helpers
# =============================================================================


def configure_matplotlib() -> str:
    """Configure strictly headless Agg matplotlib with unified editorial theme."""
    os.environ.setdefault("MPLBACKEND", "Agg")
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.font_manager as fm
    import matplotlib.pyplot as plt

    available = {f.name for f in fm.fontManager.ttflist}
    chosen_cjk = next((name for name in CJK_FONT_CANDIDATES if name in available), "DejaVu Sans")

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": [chosen_cjk, "DejaVu Sans"],
            "axes.unicode_minus": False,
            "figure.facecolor": C_BG,
            "axes.facecolor": C_PLOT_BG,
            "axes.edgecolor": C_BORDER,
            "axes.linewidth": 0.9,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "grid.color": C_GRID,
            "grid.linewidth": 0.75,
            "grid.linestyle": "-",
            "axes.axisbelow": True,
            "axes.titlesize": 11.0,
            "axes.titleweight": "bold",
            "axes.titlecolor": C_TEXT,
            "axes.labelsize": 9.5,
            "axes.labelcolor": C_SUBTEXT,
            "xtick.labelsize": 9.0,
            "ytick.labelsize": 9.0,
            "xtick.color": C_SUBTEXT,
            "ytick.color": C_TEXT,
            "text.color": C_TEXT,
            "legend.frameon": True,
            "legend.facecolor": C_BG,
            "legend.edgecolor": C_BORDER,
            "legend.fontsize": 8.8,
            "savefig.dpi": DPI,
            "savefig.bbox": "tight",
            "savefig.pad_inches": 0.16,
            "savefig.facecolor": C_BG,
        }
    )
    return chosen_cjk


def style_axes(ax: Any, *, grid_axis: str = "x", show_all_spines: bool = False) -> None:
    """Apply clean editorial spine and grid defaults to a matplotlib Axes."""
    ax.set_facecolor(C_PLOT_BG)
    if show_all_spines:
        for sp in ("top", "right", "left", "bottom"):
            ax.spines[sp].set_visible(True)
            ax.spines[sp].set_color(C_BORDER)
            ax.spines[sp].set_linewidth(0.85)
    else:
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(C_BORDER)
        ax.spines["bottom"].set_color(C_BORDER)
        ax.spines["left"].set_linewidth(0.9)
        ax.spines["bottom"].set_linewidth(0.9)
    ax.grid(False)
    if grid_axis in ("x", "y", "both"):
        ax.grid(True, axis=grid_axis, color=C_GRID, linewidth=0.75, linestyle="-")
    ax.set_axisbelow(True)


def add_header_and_footer(
    fig: Any,
    *,
    title: str,
    subtitle: str,
    footer: str | None = None,
    left_x: float = 0.02,
    title_y: float = 0.985,
    subtitle_y: float = 0.945,
    footer_y: float = 0.008,
) -> None:
    """Add unified left-aligned bold title, subtitle, and muted footnote."""
    fig.text(
        left_x,
        title_y,
        title,
        ha="left",
        va="top",
        fontsize=13.5,
        fontweight="bold",
        color=C_TEXT,
    )
    fig.text(
        left_x,
        subtitle_y,
        subtitle,
        ha="left",
        va="top",
        fontsize=9.5,
        color=C_SUBTEXT,
    )
    if footer:
        fig.text(
            left_x,
            footer_y,
            footer,
            ha="left",
            va="bottom",
            fontsize=8.0,
            color=C_MUTED,
        )
