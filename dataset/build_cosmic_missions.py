#!/usr/bin/env python3
"""Build the Cosmic Exploration full-mission (WKSMissionUnit) benchmark dataset.

Strictly read-only with respect to all external/solver repositories.
Extracts and cross-verifies 10 curated CRP Cosmic Exploration missions (14 recipes) against:
  1. Live XIVAPI v2 EXD sheets:
     - WKSMissionUnit (Name, ClassJobCategory, LevelGroup, MissionTime,
       SilverStarRequirement, GoldStarRequirement, MissionToDo[0..2],
       WKSMissionRecipe, WKSMissionSupplyItem)
     - WKSMissionToDo (TemporaryAction, TemporaryActionCount, Unknown15 [objective mode],
       BronzeScore, RequiredItem, RequiredItemQuantity, Unknown10 [EvalutionItem], WKSMissionText)
     - WKSMissionSupplyItem & WKSItemInfo & WKSMissionToDoEvalutionItem
     - Recipe (AmountResult, Ingredient[0..7], AmountIngredient[0..7], RecipeLevelTable, ...)
     - Action
  2. Local CraftZero catalog (solvers/craftzero/repo/data/raphael_catalog.json)
  3. Local raphael-data (solvers/raphael-rs/repo/raphael-data/data)
  4. Community-measured expert condition distributions (r/ffxiv gid=1704064263)

Outputs:
  - dataset/cosmic_missions_7x.json
  - dataset/cosmic_sources_snapshot.json
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BENCH_ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DATASET_DIR = BENCH_ROOT / "dataset"
RECIPES_SINGLE_PATH = DATASET_DIR / "recipes_2x_to_7x.json"
RAPHAEL_DATA_DIR = BENCH_ROOT / "solvers/raphael-rs/repo/raphael-data/data"
CRAFTZERO_CATALOG = BENCH_ROOT / "solvers/craftzero/repo/data/raphael_catalog.json"

JOB_INDEX_TO_CODE = {
    0: "CRP",
    1: "BSM",
    2: "ARM",
    3: "GSM",
    4: "LTW",
    5: "WVR",
    6: "ALC",
    7: "CUL",
}

JOB_CODE_TO_ZH = {
    "CRP": "刻木匠",
    "BSM": "锻铁匠",
    "ARM": "铸甲匠",
    "GSM": "雕金匠",
    "LTW": "制革匠",
    "WVR": "裁衣匠",
    "ALC": "炼金术士",
    "CUL": "烹调师",
}

CONDITION_BITS: list[tuple[int, str]] = [
    (0, "Normal"),
    (1, "Good"),
    (2, "Excellent"),
    (3, "Poor"),
    (4, "Centered"),
    (5, "Sturdy"),
    (6, "Pliant"),
    (7, "Malleable"),
    (8, "Primed"),
    (9, "GoodOmen"),
    (10, "Robust"),
]

# Official CN localization for Cosmic supply container item 48233 ("Cosmic Container").
SUPPLY_ITEM_ZH_NAMES: dict[int, str] = {
    48233: "宇宙探索用素材箱",
}

# Official CN 7.55 WKSMissionToDoRecover rows (referenced by WKSMissionToDo.Unknown19).
# XIVAPI v2's current exdschema leaves WKSMissionToDoRecover columns unnamed, so these exact
# CN 7.55 EXD values (recover_time_sec, recover_charges) are cross-verified against the live client.
WKS_MISSION_TODO_RECOVER_CN755: dict[int, tuple[int, int]] = {
    6: (180, 2),   # U1395 Stage 0 -> 1
    7: (300, 2),   # U1395 Stage 1 -> 2
    8: (180, 2),   # U1396 Stage 0 -> 1
    9: (360, 6),   # U1396 Stage 1 -> 2
    10: (150, 1),  # U1397 Stage 0 -> 1
    11: (330, 3),  # U1397 Stage 1 -> 2
}

# Verified CN 7.55 per-recipe evaluation kind & collectable refin thresholds (CollectablesShopRefine).
# Every embedded recipe across the 10 curated missions appears in WKSMissionToDoEvalutionItem.
RECIPE_EVAL_SPECS: dict[int, tuple[str, list[int] | None]] = {
    36205: ("expert_reqq_intermediate", None),
    36206: ("normal_hq_final", None),
    37005: ("expert_reqq_intermediate", None),
    37006: ("expert_reqq_final", None),
    37526: ("expert_reqq_intermediate", None),
    37527: ("collectable_final", [50, 60, 85]),
    37530: ("expert_reqq_intermediate", None),
    37531: ("expert_reqq_final", None),
    36999: ("collectable_final", [50, 60, 85]),
    37520: ("collectable_final", [50, 60, 85]),
    37984: ("collectable_final", [50, 60, 85]),
    38198: ("collectable_final", [50, 60, 85]),
    38199: ("collectable_final", [50, 60, 85]),
    38200: ("collectable_final", [50, 60, 85]),
}

DUTY_ACTION_META: dict[int, dict[str, str]] = {
    46843: {
        "action": "stellar_steady_hand",
        "protocol_action": "StellarSteadyHand",
        "name_zh": "宇宙稳手",
    },
    41269: {
        "action": "material_miracle",
        "protocol_action": "MaterialMiracle",
        "name_zh": "奇迹之材",
    },
}

TIMING_MODELS: dict[str, dict[str, Any]] = {
    "standard_live": {
        "buff_sec": 2.2,
        "action_sec": 3.2,
        "craft_overhead_sec": 5.0,
        "description": "Default live-client pacing (2.2s buff/utility, 3.2s synth/touch, 5.0s per-craft UI open/settle overhead).",
    },
    "ideal_gcd": {
        "buff_sec": 2.0,
        "action_sec": 3.0,
        "craft_overhead_sec": 3.0,
        "description": "Theoretical zero-latency lower bound (2.0s buff/utility, 3.0s synth/touch, 3.0s per-craft UI overhead).",
    },
}

# Curated 10 representative CRP missions spanning 3 structural tracks and 4 Cosmic planets.
# All numeric parameters (time limits, supplies, duty actions, recipe stats, ingredients,
# amount_result, star score metadata) are fetched directly from XIVAPI v2 EXD and cross-checked locally.
CURATED_MISSIONS: list[dict[str, Any]] = [
    # ===== A. Sequential Dependency Chains (4 missions) =====
    {
        "id": "dt_7_21_sinus_u31_chain_mm1",
        "mission_id": 31,
        "category": "sequential_chain",
        "mission_type": "fixed_chain",
        "planet_en": "Sinus Ardorum",
        "planet_zh": "憧憬湾",
        "patch": "7.21",
        "era_profile": "era_bis_7_1",
        "bare_profile": "era_bis_7_1_bare",
        "notes": "7.21 2-recipe sequential chain (D20 hard-threshold intermediate -> D60 HQ final) sharing 1 Material Miracle with supply=2.",
    },
    {
        "id": "dt_7_31_phaenna_u586_chain_mm1_zero_retry",
        "mission_id": 586,
        "category": "sequential_chain",
        "mission_type": "fixed_chain",
        "planet_en": "Phaenna",
        "planet_zh": "法恩娜",
        "patch": "7.31",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.31 zero-retry (supply=1) 2-recipe sequential chain with hard quality threshold on both intermediate and final, sharing 1 Material Miracle.",
    },
    {
        "id": "dt_7_41_oizys_u1065_chain_ssh1",
        "mission_id": 1065,
        "category": "sequential_chain",
        "mission_type": "fixed_chain",
        "planet_en": "Oizys",
        "planet_zh": "俄匊斯",
        "patch": "7.41",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.41 2-recipe sequential chain (D35 reqQ=21000 intermediate -> D50 collectable final) with supply=2 (1 retry) sharing 1 Stellar Steady Hand.",
    },
    {
        "id": "dt_7_41_oizys_u1067_chain_ssh1_zero_retry",
        "mission_id": 1067,
        "category": "sequential_chain",
        "mission_type": "fixed_chain",
        "planet_en": "Oizys",
        "planet_zh": "俄匊斯",
        "patch": "7.41",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.41 zero-retry (supply=1) 2-recipe sequential chain (D50 reqQ=23000 -> D70 reqQ=33500, flag=1523) sharing 1 Stellar Steady Hand.",
    },
    # ===== B. Same-Recipe Limited Multi-Craft (3 missions) =====
    {
        "id": "dt_7_31_phaenna_u582_multi_mm1",
        "mission_id": 582,
        "category": "limited_multi",
        "mission_type": "limited_multi_score",
        "planet_en": "Phaenna",
        "planet_zh": "法恩娜",
        "patch": "7.31",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.31 limited-supply (supply=2) continuous-score single-recipe expert mission sharing 1 Material Miracle across up to 2 crafts.",
    },
    {
        "id": "dt_7_41_oizys_u1060_multi_ssh1",
        "mission_id": 1060,
        "category": "limited_multi",
        "mission_type": "limited_multi_score",
        "planet_en": "Oizys",
        "planet_zh": "俄匊斯",
        "patch": "7.41",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.41 limited-supply (supply=2) continuous-score single-recipe expert mission sharing 1 Stellar Steady Hand across up to 2 crafts.",
    },
    {
        "id": "dt_7_51_auxesia_u1392_multi_ssh2_normal",
        "mission_id": 1392,
        "category": "limited_multi",
        "mission_type": "fixed_multi",
        "planet_en": "Auxesia",
        "planet_zh": "奥克塞西亚",
        "patch": "7.51",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.51 non-expert fixed 2-craft mission (supply=2, cf=15) sharing 2 Stellar Steady Hand charges; directly compatible with macro solvers.",
    },
    # ===== C. Timed 3-Stage Master Missions (3 missions) =====
    {
        "id": "dt_7_51_auxesia_u1395_timed_mm2",
        "mission_id": 1395,
        "category": "timed_3stage",
        "mission_type": "score_timed_3stage",
        "planet_en": "Auxesia",
        "planet_zh": "奥克塞西亚",
        "patch": "7.51",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.51 3-stage Master timed mission (300s, supply=999, D60 flag=1523) sharing 2 Material Miracle charges.",
    },
    {
        "id": "dt_7_51_auxesia_u1396_timed_ssh4",
        "mission_id": 1396,
        "category": "timed_3stage",
        "mission_type": "score_timed_3stage",
        "planet_en": "Auxesia",
        "planet_zh": "奥克塞西亚",
        "patch": "7.51",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.51 3-stage Master timed mission (240s, supply=999, D45 flag=995) sharing 4 Stellar Steady Hand charges.",
    },
    {
        "id": "dt_7_51_auxesia_u1397_timed_mm4",
        "mission_id": 1397,
        "category": "timed_3stage",
        "mission_type": "score_timed_3stage",
        "planet_en": "Auxesia",
        "planet_zh": "奥克塞西亚",
        "patch": "7.51",
        "era_profile": "era_bis_7_3",
        "bare_profile": "era_bis_7_3_bare",
        "notes": "7.51 3-stage Master timed mission (EXD MissionTime=420s, supply=999, D80 flag=515) sharing 4 Material Miracle charges.",
    },
]


def _vec(**kwargs: float) -> dict[str, float]:
    other_sum = sum(kwargs.values())
    normal = round(max(0.0, 1.0 - other_sum), 6)
    out: dict[str, float] = {"Normal": normal}
    for _, cname in CONDITION_BITS[1:]:
        if cname in kwargs and kwargs[cname] > 0:
            out[cname] = round(kwargs[cname], 6)
    return out


# Community-measured expert condition distributions (r/ffxiv gid=1704064263 via CraftZero conditions.py)
# keyed by (durability, difficulty, max_quality, conditions_flag).
COMMUNITY_EXPERT_PROBS: dict[tuple[int, int, int, int], tuple[str, dict[str, float]]] = {
    # 7.21 Sinus Ardorum
    (20, 4700, 14900, 995): (
        "r/ffxiv:gid=1704064263:row46 (Moon EX+ Weather Pre)",
        _vec(Good=0.04, Sturdy=0.15, Pliant=0.10, Malleable=0.12, Primed=0.15, GoodOmen=0.12),
    ),
    (60, 9500, 24000, 995): (
        "r/ffxiv:gid=1704064263:row47 (Moon EX+ Weather Main)",
        _vec(Good=0.04, Sturdy=0.15, Pliant=0.10, Malleable=0.12, Primed=0.15, GoodOmen=0.12),
    ),
    # 7.31 Phaenna
    (65, 4200, 14600, 627): (
        "r/ffxiv:gid=1704064263:row30 (Phaenna EX Timed II)",
        _vec(Good=0.04, Centered=0.15, Sturdy=0.15, Pliant=0.12, GoodOmen=0.12),
    ),
    (40, 8900, 23000, 1011): (
        "r/ffxiv:gid=1704064263:row26 (Phaenna EX+ III Pre)",
        _vec(Good=0.12, Centered=0.12, Sturdy=0.12, Pliant=0.10, Malleable=0.10, Primed=0.12, GoodOmen=0.10),
    ),
    (65, 12000, 32300, 1011): (
        "r/ffxiv:gid=1704064263:row27 (Phaenna EX+ III Main)",
        _vec(Good=0.12, Centered=0.12, Sturdy=0.12, Pliant=0.10, Malleable=0.10, Primed=0.12, GoodOmen=0.10),
    ),
    # 7.41 Oizys
    (70, 9700, 17300, 499): (
        "r/ffxiv:gid=1704064263:row19 (Oizys EX A Steady Hand)",
        _vec(Good=0.12, Centered=0.13, Sturdy=0.10, Pliant=0.10, Malleable=0.10, Primed=0.15),
    ),
    (35, 7500, 21000, 1459): (
        "r/ffxiv:gid=1704064263:row11 (Oizys EX+ I Pre)",
        _vec(Good=0.12, Centered=0.15, Sturdy=0.10, Malleable=0.12, Primed=0.14, Robust=0.05),
    ),
    (50, 9800, 27900, 1459): (
        "r/ffxiv:gid=1704064263:row12 (Oizys EX+ I Main)",
        _vec(Good=0.12, Centered=0.15, Sturdy=0.10, Malleable=0.12, Primed=0.14, Robust=0.05),
    ),
    (50, 9000, 23000, 1523): (
        "r/ffxiv:gid=1704064263:row15 (Oizys EX+ III Pre)",
        _vec(Good=0.12, Centered=0.15, Sturdy=0.08, Pliant=0.15, Malleable=0.10, Primed=0.10, Robust=0.10),
    ),
    (70, 12500, 33500, 1523): (
        "r/ffxiv:gid=1704064263:row16 (Oizys EX+ III Main)",
        _vec(Good=0.12, Centered=0.15, Sturdy=0.08, Pliant=0.15, Malleable=0.10, Primed=0.10, Robust=0.10),
    ),
    # 7.51 Auxesia
    (60, 7800, 25100, 1523): (
        "r/ffxiv:gid=1704064263:row7 (Auxesia Mastery I Miracle)",
        _vec(Good=0.12, Centered=0.08, Sturdy=0.03, Pliant=0.07, Malleable=0.05, Primed=0.05, Robust=0.09),
    ),
    (45, 6900, 22100, 995): (
        "r/ffxiv:gid=1704064263:row8 (Auxesia Mastery II Steady Hand)",
        _vec(Good=0.12, Sturdy=0.15, Pliant=0.10, Malleable=0.15, Primed=0.10, GoodOmen=0.10),
    ),
    (80, 7400, 26300, 515): (
        "r/ffxiv:gid=1704064263:row9 (Auxesia Mastery III Miracle)",
        _vec(Good=0.25, GoodOmen=0.25),
    ),
}


def unescape_rust(s: str) -> str:
    s = re.sub(r"\\u\{([0-9a-fA-F]+)\}", lambda m: chr(int(m.group(1), 16)), s)
    return s.replace('\\"', '"').replace("\\\\", "\\")


def parse_rust_names(path: Path) -> dict[int, str]:
    names: dict[int, str] = {}
    pat = re.compile(r'^(\d+)\s*=>\s*"((?:[^"\\]|\\.)*)"')
    with path.open(encoding="utf-8") as f:
        for line in f:
            m = pat.match(line.strip())
            if m:
                names[int(m.group(1))] = unescape_rust(m.group(2))
    return names


def fetch_json(url: str, retries: int = 4) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "craft-solver-bench/1.0"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            last_err = err
            if attempt + 1 < retries:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"failed to fetch {url}: {last_err}") from last_err


def splitmix64(x: int) -> int:
    z = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF


def build_player_stat_profiles(single_dataset: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Derive all 5 cosmic player stat profiles deterministically from recipes_2x_to_7x.json."""
    src_profiles = single_dataset["player_stat_profiles"]
    p71 = src_profiles["era_bis_7_1"]
    p73 = src_profiles["era_bis_7_3"]

    def make_profile(
        base: dict[str, Any],
        *,
        profile_group: str,
        include_meal: bool,
        include_potion: bool,
        splendorous_good_bonus: bool,
        gear_notes: str,
    ) -> dict[str, Any]:
        bare = dict(base["bare_stats"])
        meal = dict(base["consumables"]["meal"]) if (include_meal and base["consumables"].get("meal")) else None
        potion = dict(base["consumables"]["potion"]) if (include_potion and base["consumables"].get("potion")) else None

        cms = int(bare["craftsmanship"]) + (int(meal.get("craftsmanship_bonus", 0)) if meal else 0) + (int(potion.get("craftsmanship_bonus", 0)) if potion else 0)
        ctrl = int(bare["control"]) + (int(meal.get("control_bonus", 0)) if meal else 0) + (int(potion.get("control_bonus", 0)) if potion else 0)
        cp = int(bare["cp"]) + (int(meal.get("cp_bonus", 0)) if meal else 0) + (int(potion.get("cp_bonus", 0)) if potion else 0)

        return {
            "profile_group": profile_group,
            "era": base["era"],
            "expansion": base["expansion"],
            "level": int(base["level"]),
            "craftsmanship": cms,
            "control": ctrl,
            "cp": cp,
            "manipulation": bool(base["manipulation"]),
            "specialist": bool(base["specialist"]),
            "splendorous_good_bonus": splendorous_good_bonus,
            "bare_stats": bare,
            "consumables": {
                "meal": meal,
                "potion": potion,
            },
            "gear_notes": gear_notes,
        }

    return {
        "era_bis_7_1": make_profile(
            p71,
            profile_group="era_bis",
            include_meal=True,
            include_potion=True,
            splendorous_good_bonus=False,
            gear_notes="7.1-7.21 era BiS + Rroneek Steak HQ + Cunning Craftsman's Tisane HQ (5425/5195/747, standard 1.5x Good).",
        ),
        "era_bis_7_3": make_profile(
            p73,
            profile_group="era_bis",
            include_meal=True,
            include_potion=True,
            splendorous_good_bonus=False,
            gear_notes="7.3-7.55 era BiS + All i Pebre HQ + Cunning Craftsman's Tisane HQ (5811/5576/776, standard 1.5x Good).",
        ),
        "current_lv100_175tool": make_profile(
            p73,
            profile_group="current_lv100_175tool",
            include_meal=True,
            include_potion=True,
            splendorous_good_bonus=True,
            gear_notes="7.55 Lv100 BiS + All i Pebre HQ + Cunning Craftsman's Tisane HQ + 1.75x Cosmic mainhand tool (5811/5576/776, splendorous_good_bonus=true).",
        ),
        "era_bis_7_1_bare": make_profile(
            p71,
            profile_group="era_bis_bare",
            include_meal=False,
            include_potion=False,
            splendorous_good_bonus=False,
            gear_notes="Derived strictly from era_bis_7_1 bare_stats with no meal and no potion (5425/5098/628).",
        ),
        "era_bis_7_3_bare": make_profile(
            p73,
            profile_group="era_bis_bare",
            include_meal=False,
            include_potion=False,
            splendorous_good_bonus=False,
            gear_notes="Derived strictly from era_bis_7_3 bare_stats with no meal and no potion (5811/5461/649).",
        ),
    }


def resolve_condition_probs(
    *,
    dur: int,
    diff: int,
    qual: int,
    cond_flag: int,
    is_expert: bool,
) -> tuple[int, dict[str, float], str, str]:
    if is_expert:
        key = (dur, diff, qual, cond_flag)
        if key not in COMMUNITY_EXPERT_PROBS:
            raise ValueError(f"Missing verified community condition_probs for expert key={key}")
        src, probs = COMMUNITY_EXPERT_PROBS[key]
        return cond_flag, probs, "expert_markov", src

    assert cond_flag == 15, f"Unexpected non-expert conditions_flag={cond_flag}"
    return (
        15,
        {"Normal": 0.86, "Good": 0.12, "Excellent": 0.02},
        "standard_markov",
        "icexiv-craft:cn_live_755 (Lv90-100 standard 86/12/2% from-Normal; Good/Poor->Normal, Excellent->Poor; community sensitivity via --orb-model-override community)",
    )


def main() -> None:
    DATASET_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Load single-craft dataset (read-only) and local game catalogs
    single_dataset = json.loads(RECIPES_SINGLE_PATH.read_text(encoding="utf-8"))
    profiles = build_player_stat_profiles(single_dataset)

    catalog = json.loads(CRAFTZERO_CATALOG.read_text(encoding="utf-8"))
    local_rlvls = catalog["rlvls"]
    local_recipes = {r["recipe_id"]: r for r in catalog["recipes"]}

    item_names_en = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_en.rs")
    item_names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_cn.rs")
    sm_names_en = parse_rust_names(RAPHAEL_DATA_DIR / "stellar_mission_names_en.rs")
    sm_names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "stellar_mission_names_cn.rs")

    # 2. Fetch WKSMissionUnit rows from XIVAPI v2
    mids = [m["mission_id"] for m in CURATED_MISSIONS]
    unit_fields = (
        "Name,ClassJobCategory[].Name,LevelGroup,MissionTime,Unknown1,"
        "SilverStarRequirement,GoldStarRequirement,"
        "WKSMissionRecipe.Recipe,"
        "WKSMissionSupplyItem.Item,WKSMissionSupplyItem.ItemCount,"
        "MissionToDo[].TemporaryAction,MissionToDo[].TemporaryActionCount,"
        "MissionToDo[].Unknown15,MissionToDo[].BronzeScore,"
        "MissionToDo[].Unknown18,MissionToDo[].Unknown19,"
        "MissionToDo[].RequiredItem[].Item,MissionToDo[].RequiredItemQuantity,"
        "MissionToDo[].Unknown10,MissionToDo[].WKSMissionText.Text"
    )
    wks_resp = fetch_json(
        f"https://v2.xivapi.com/api/sheet/WKSMissionUnit?rows={','.join(map(str, mids))}&fields={unit_fields}"
    )
    xivapi_version = wks_resp.get("version", "")
    xivapi_schema = wks_resp.get("schema", "")
    wks_by_mid = {row["row_id"]: row["fields"] for row in wks_resp["rows"]}

    # Collect linked recipe IDs, WKSItemInfo IDs, EvaluationItem IDs, and Action IDs
    all_rids: set[int] = set()
    wks_supply_item_info_ids: set[int] = set()
    eval_item_ids: set[int] = set()
    duty_action_ids: set[int] = set()

    for mid in mids:
        mf = wks_by_mid[mid]
        for r in mf["WKSMissionRecipe"]["fields"]["Recipe"]:
            if r.get("row_id", 0) > 0:
                all_rids.add(int(r["row_id"]))
        sup = mf["WKSMissionSupplyItem"]
        if sup.get("row_id", 0) > 0:
            for it, cnt in zip(sup["fields"].get("Item", []), sup["fields"].get("ItemCount", [])):
                if it.get("row_id", 0) > 0 and int(cnt) > 0:
                    wks_supply_item_info_ids.add(int(it["row_id"]))
        for t in mf.get("MissionToDo", []):
            if t.get("row_id", 0) == 0:
                continue
            tf = t["fields"]
            aid = int(tf["TemporaryAction"]["row_id"])
            if aid > 0:
                duty_action_ids.add(aid)
            eid = int(tf.get("Unknown10", 0))
            if eid > 0:
                eval_item_ids.add(eid)

    # 3. Fetch WKSItemInfo for supply items, Action names, EvaluationItems, and Recipes
    wks_item_to_item: dict[int, tuple[int, str]] = {}
    if wks_supply_item_info_ids:
        wi_resp = fetch_json(
            f"https://v2.xivapi.com/api/sheet/WKSItemInfo?rows={','.join(map(str, sorted(wks_supply_item_info_ids)))}&fields=Item.Name"
        )
        for row in wi_resp["rows"]:
            it = row["fields"]["Item"]
            wks_item_to_item[int(row["row_id"])] = (int(it["row_id"]), str(it["fields"]["Name"]))

    duty_action_names_en: dict[int, str] = {}
    if duty_action_ids:
        act_resp = fetch_json(
            f"https://v2.xivapi.com/api/sheet/Action?rows={','.join(map(str, sorted(duty_action_ids)))}&fields=Name"
        )
        for row in act_resp["rows"]:
            duty_action_names_en[int(row["row_id"])] = str(row["fields"]["Name"])

    eval_by_id: dict[int, dict[str, Any]] = {}
    if eval_item_ids:
        ev_resp = fetch_json(
            f"https://v2.xivapi.com/api/sheet/WKSMissionToDoEvalutionItem?rows={','.join(map(str, sorted(eval_item_ids)))}&fields=Item.Item.Name"
        )
        for row in ev_resp["rows"]:
            wks_it = row["fields"]["Item"]
            it = wks_it["fields"]["Item"]
            eval_by_id[int(row["row_id"])] = {
                "wks_item_info_id": int(wks_it["row_id"]),
                "item_id": int(it["row_id"]),
                "name_en": str(it["fields"]["Name"]),
            }

    recipe_fields = (
        "CraftType.Name,ItemResult.Name,ItemResult.AlwaysCollectable,"
        "AmountResult,Ingredient[].Name,AmountIngredient,"
        "RecipeLevelTable.ClassJobLevel,RecipeLevelTable.Stars,"
        "RecipeLevelTable.Difficulty,RecipeLevelTable.Quality,RecipeLevelTable.Durability,"
        "RecipeLevelTable.ProgressDivider,RecipeLevelTable.QualityDivider,"
        "RecipeLevelTable.ProgressModifier,RecipeLevelTable.QualityModifier,"
        "RecipeLevelTable.ConditionsFlag,RecipeLevelTable.SuggestedCraftsmanship,"
        "DifficultyFactor,QualityFactor,DurabilityFactor,MaterialQualityFactor,"
        "RequiredCraftsmanship,RequiredControl,RequiredQuality,CanHq,IsExpert,IsSpecializationRequired"
    )
    recipes_resp = fetch_json(
        f"https://v2.xivapi.com/api/sheet/Recipe?rows={','.join(map(str, sorted(all_rids)))}&fields={recipe_fields}"
    )
    xivapi_by_rid = {int(row["row_id"]): row["fields"] for row in recipes_resp["rows"]}

    # 4. Assemble missions & offline verification snapshot
    built_missions: list[dict[str, Any]] = []
    snapshot_missions: dict[str, Any] = {}
    snapshot_recipes: dict[str, Any] = {}

    for spec in CURATED_MISSIONS:
        mid = int(spec["mission_id"])
        mf = wks_by_mid[mid]
        m_name_en = str(mf["Name"])
        m_name_zh = sm_names_cn.get(mid, m_name_en)
        if mid in sm_names_en:
            assert sm_names_en[mid] == m_name_en, f"Mission {mid} EN name mismatch: {sm_names_en[mid]} vs {m_name_en}"

        time_limit_sec = int(mf.get("MissionTime", 0))
        level_group = int(mf.get("LevelGroup", 0))
        silver_req = int(mf.get("SilverStarRequirement", 0))
        gold_req = int(mf.get("GoldStarRequirement", 0))

        # Parse MissionToDo[0..2] and assert action/charge parity across stages
        active_todos = [t for t in mf.get("MissionToDo", []) if t.get("row_id", 0) > 0]
        assert len(active_todos) >= 1, f"U{mid}: no active MissionToDo"
        todo0 = active_todos[0]["fields"]
        action_id = int(todo0["TemporaryAction"]["row_id"])
        total_charges = int(todo0["TemporaryActionCount"])
        todo_mode = int(todo0["Unknown15"])
        eval_id = int(todo0.get("Unknown10", 0))
        mission_text_en = str((todo0.get("WKSMissionText") or {}).get("fields", {}).get("Text", ""))
        stage_scores = [int(t["fields"].get("BronzeScore", 0)) for t in active_todos]

        for t in active_todos[1:]:
            tf = t["fields"]
            assert int(tf["TemporaryAction"]["row_id"]) == action_id, f"U{mid}: stage action mismatch"
            assert int(tf["TemporaryActionCount"]) == total_charges, f"U{mid}: stage charges mismatch"

        assert action_id in DUTY_ACTION_META, f"U{mid}: unexpected duty action {action_id}"
        da_meta = DUTY_ACTION_META[action_id]
        duty_action = {
            "action": da_meta["action"],
            "protocol_action": da_meta["protocol_action"],
            "action_id": action_id,
            "name_en": duty_action_names_en.get(action_id, da_meta["protocol_action"]),
            "name_zh": da_meta["name_zh"],
            "total_charges": total_charges,
        }

        # Parse supply items
        supply_items: list[dict[str, Any]] = []
        sup_row = mf["WKSMissionSupplyItem"]
        if sup_row.get("row_id", 0) > 0:
            sf = sup_row["fields"]
            for it, cnt in zip(sf.get("Item", []), sf.get("ItemCount", [])):
                wks_iid = int(it.get("row_id", 0))
                qty = int(cnt)
                if wks_iid > 0 and qty > 0:
                    item_id, item_en = wks_item_to_item[wks_iid]
                    item_zh = item_names_cn.get(item_id, SUPPLY_ITEM_ZH_NAMES.get(item_id, item_en))
                    supply_items.append(
                        {
                            "wks_item_info_id": wks_iid,
                            "item_id": item_id,
                            "name_en": item_en,
                            "name_zh": item_zh,
                            "initial_qty": qty,
                        }
                    )
        assert len(supply_items) >= 1, f"U{mid}: missing supply_items"

        # Parse linked recipes & cross-check against local raphael_catalog.json
        linked_rids = [int(r["row_id"]) for r in mf["WKSMissionRecipe"]["fields"]["Recipe"] if r.get("row_id", 0) > 0]
        assert len(linked_rids) in (1, 2), f"U{mid}: expected 1 or 2 recipes, got {linked_rids}"

        # Parse deliverables from RequiredItem (mode=3) or EvalutionItem (mode=4)
        deliverables: list[dict[str, Any]] = []
        if todo_mode == 3:
            for ri, rq in zip(todo0.get("RequiredItem", []), todo0.get("RequiredItemQuantity", [])):
                wks_iid = int(ri.get("row_id", 0))
                qty = int(rq)
                if wks_iid > 0 and qty > 0:
                    deliv_item_id = int(ri["fields"]["Item"]["value"])
                    deliverables.append(
                        {
                            "wks_item_info_id": wks_iid,
                            "item_id": deliv_item_id,
                            "name_en": item_names_en.get(deliv_item_id, f"Item#{deliv_item_id}"),
                            "name_zh": item_names_cn.get(deliv_item_id, f"Item#{deliv_item_id}"),
                            "required_qty": qty,
                        }
                    )
            assert len(deliverables) >= 1, f"U{mid}: todo_mode=3 missing RequiredItem"
        elif todo_mode == 4:
            ev = eval_by_id[eval_id]
            deliv_item_id = ev["item_id"]
            deliverables.append(
                {
                    "wks_item_info_id": ev["wks_item_info_id"],
                    "item_id": deliv_item_id,
                    "name_en": ev["name_en"],
                    "name_zh": item_names_cn.get(deliv_item_id, ev["name_en"]),
                    "required_qty": 0,  # continuous / repeated delivery (bounded by supply or time limit)
                }
            )
        else:
            raise ValueError(f"U{mid}: unexpected todo_mode={todo_mode}")

        deliverable_item_ids = {d["item_id"] for d in deliverables}

        # Build embedded recipe objects and determine role (intermediate / final / repeatable)
        embedded_recipes: list[dict[str, Any]] = []
        for rid in linked_rids:
            xf = xivapi_by_rid[rid]
            lr = local_recipes[rid]
            rlvl_id = int(xf["RecipeLevelTable"]["row_id"])
            rf = xf["RecipeLevelTable"]["fields"]
            lrv = local_rlvls[rlvl_id]

            # Strict cross-check vs local raphael_catalog.json
            assert lr["recipe_level"] == rlvl_id, f"rid={rid} rlvl mismatch"
            assert lr["job_id"] == int(xf["CraftType"]["row_id"]), f"rid={rid} job_id mismatch"
            assert lr["item_id"] == int(xf["ItemResult"]["row_id"]), f"rid={rid} item_id mismatch"
            assert lr["progress_factor"] == int(xf["DifficultyFactor"]), f"rid={rid} progress_factor mismatch"
            assert lr["quality_factor"] == int(xf["QualityFactor"]), f"rid={rid} quality_factor mismatch"
            assert lr["durability_factor"] == int(xf["DurabilityFactor"]), f"rid={rid} durability_factor mismatch"
            assert lr["is_expert"] == bool(xf["IsExpert"]), f"rid={rid} is_expert mismatch"
            assert lr["req_craftsmanship"] == int(xf["RequiredCraftsmanship"]), f"rid={rid} reqC mismatch"
            assert lr["req_control"] == int(xf["RequiredControl"]), f"rid={rid} reqCtrl mismatch"
            assert lrv["job_level"] == int(rf["ClassJobLevel"]), f"rlvl={rlvl_id} job_level mismatch"
            assert lrv["max_progress"] == int(rf["Difficulty"]), f"rlvl={rlvl_id} diff mismatch"
            assert lrv["max_quality"] == int(rf["Quality"]), f"rlvl={rlvl_id} qual mismatch"
            assert lrv["max_durability"] == int(rf["Durability"]), f"rlvl={rlvl_id} dur mismatch"
            assert lrv["progress_div"] == int(rf["ProgressDivider"]), f"rlvl={rlvl_id} pDiv mismatch"
            assert lrv["quality_div"] == int(rf["QualityDivider"]), f"rlvl={rlvl_id} qDiv mismatch"
            assert lrv["progress_mod"] == int(rf["ProgressModifier"]), f"rlvl={rlvl_id} pMod mismatch"
            assert lrv["quality_mod"] == int(rf["QualityModifier"]), f"rlvl={rlvl_id} qMod mismatch"
            assert lrv["conditions_flag"] == int(rf["ConditionsFlag"]), f"rlvl={rlvl_id} cf mismatch"

            expected_ssh = total_charges if action_id == 46843 else 0
            assert lr["stellar_steady_hand_charges"] == expected_ssh, (
                f"rid={rid} ssh mismatch: local={lr['stellar_steady_hand_charges']} vs exd={expected_ssh}"
            )

            iid = int(xf["ItemResult"]["row_id"])
            job_id = int(xf["CraftType"]["row_id"])
            job_code = JOB_INDEX_TO_CODE[job_id]
            name_en = str(xf["ItemResult"]["fields"]["Name"])
            name_zh = item_names_cn.get(iid, name_en)
            if iid in item_names_en:
                assert item_names_en[iid] == name_en, f"Item {iid} EN name mismatch"

            diff = int(rf["Difficulty"]) * int(xf["DifficultyFactor"]) // 100
            max_qual = int(rf["Quality"]) * int(xf["QualityFactor"]) // 100
            dur = int(rf["Durability"]) * int(xf["DurabilityFactor"]) // 100
            req_qual = int(xf["RequiredQuality"])
            always_collectable = bool(xf["ItemResult"]["fields"]["AlwaysCollectable"])
            can_hq = bool(xf["CanHq"])
            is_expert = bool(xf["IsExpert"])
            cond_flag = int(rf["ConditionsFlag"])
            class_job_level = int(rf["ClassJobLevel"])
            amount_result = int(xf["AmountResult"])

            ingredients: list[dict[str, Any]] = []
            for ing_obj, ing_amt in zip(xf.get("Ingredient", []), xf.get("AmountIngredient", [])):
                ing_iid = int(ing_obj.get("row_id", 0))
                amt = int(ing_amt)
                if ing_iid > 0 and amt > 0:
                    ing_en = str(ing_obj["fields"]["Name"])
                    ing_zh = item_names_cn.get(ing_iid, SUPPLY_ITEM_ZH_NAMES.get(ing_iid, ing_en))
                    ingredients.append(
                        {
                            "item_id": ing_iid,
                            "name_en": ing_en,
                            "name_zh": ing_zh,
                            "amount": amt,
                        }
                    )

            eff_flag, cond_probs, trans_model, cond_src = resolve_condition_probs(
                dur=dur,
                diff=diff,
                qual=max_qual,
                cond_flag=cond_flag,
                is_expert=is_expert,
            )

            if req_qual > 0:
                objective_type = "hard_threshold"
                min_quality = req_qual
                target_quality = req_qual
                grade_thresholds: dict[str, Any] | None = {
                    "type": "hard_threshold",
                    "min_quality": req_qual,
                    "target_quality": req_qual,
                    "max_quality": max_qual,
                    "fail_if_below_min": True,
                    "source": f"XIVAPI v2 Recipe/{rid}.RequiredQuality",
                }
            elif always_collectable:
                objective_type = "cosmic_collectable"
                min_quality = 0
                target_quality = max_qual
                t0_q = (max_qual * 50 // 1000) * 10
                t2_q = (max_qual * 85 // 1000) * 10
                grade_thresholds = {
                    "type": "cosmic_collectable",
                    "quality_tiers": [t0_q, t2_q, max_qual],
                    "min_quality": 0,
                    "target_quality": max_qual,
                    "max_quality": max_qual,
                    "fail_if_below_min": False,
                    "source": f"CN 7.55 EXD CollectablesShopRefine [50, 60, 85] -> [low*10, high*10, max_quality] for Recipe/{rid}",
                }
            else:
                objective_type = "hq_max_quality"
                min_quality = 0
                target_quality = max_qual
                grade_thresholds = None

            if len(linked_rids) == 1:
                role = "repeatable"
            else:
                role = "final" if iid in deliverable_item_ids else "intermediate"

            # Derive & cross-verify CN 7.55 EXD item evaluation kind + refin thresholds
            if always_collectable:
                derived_eval_kind = "collectable_final"
                derived_refin: list[int] | None = [50, 60, 85]
            elif req_qual > 0 and role == "intermediate":
                derived_eval_kind = "expert_reqq_intermediate"
                derived_refin = None
            elif req_qual > 0:
                derived_eval_kind = "expert_reqq_final"
                derived_refin = None
            elif can_hq and role == "intermediate":
                derived_eval_kind = "normal_hq_intermediate"
                derived_refin = None
            elif can_hq:
                derived_eval_kind = "normal_hq_final"
                derived_refin = None
            else:
                raise ValueError(f"U{mid} rid={rid}: unable to classify item_eval_kind")

            assert rid in RECIPE_EVAL_SPECS, f"U{mid} rid={rid}: missing RECIPE_EVAL_SPECS entry"
            exp_eval_kind, exp_refin = RECIPE_EVAL_SPECS[rid]
            assert derived_eval_kind == exp_eval_kind and derived_refin == exp_refin, (
                f"U{mid} rid={rid}: derived eval ({derived_eval_kind}, {derived_refin}) != expected ({exp_eval_kind}, {exp_refin})"
            )
            if derived_refin is not None:
                assert 300 % (100 - derived_refin[2]) == 0, f"U{mid} rid={rid}: invalid refin {derived_refin}"
                # Sync grade_thresholds to exact derived_refin [low*10, high*10, max_quality]
                t0_q = (max_qual * derived_refin[0] // 1000) * 10
                t2_q = (max_qual * derived_refin[2] // 1000) * 10
                grade_thresholds = {
                    "type": "cosmic_collectable",
                    "quality_tiers": [t0_q, t2_q, max_qual],
                    "min_quality": 0,
                    "target_quality": max_qual,
                    "max_quality": max_qual,
                    "fail_if_below_min": False,
                    "source": f"CN 7.55 EXD CollectablesShopRefine {derived_refin} -> [low*10, high*10, max_quality] for Recipe/{rid}",
                }

            # Verify all 3 profile tiers satisfy RequiredCraftsmanship and RequiredControl
            for pkey in (spec["era_profile"], "current_lv100_175tool", spec["bare_profile"]):
                prof = profiles[pkey]
                assert prof["craftsmanship"] >= int(xf["RequiredCraftsmanship"]), (
                    f"U{mid} rid={rid}: profile {pkey} cms {prof['craftsmanship']} < req {xf['RequiredCraftsmanship']}"
                )
                assert prof["control"] >= int(xf["RequiredControl"]), (
                    f"U{mid} rid={rid}: profile {pkey} ctrl {prof['control']} < req {xf['RequiredControl']}"
                )

            rec_entry = {
                "role": role,
                "id": f"{spec['id']}_r{rid}",
                "recipe_id": rid,
                "item_id": iid,
                "amount_result": amount_result,
                "ingredients": ingredients,
                "name_zh": name_zh,
                "name_en": name_en,
                "patch": spec["patch"],
                "expansion": "7.x",
                "category": "cosmic_expert" if is_expert else "cosmic_normal",
                "job": job_code,
                "job_id": job_id,
                "job_zh": JOB_CODE_TO_ZH[job_code],
                "recipe_level": rlvl_id,
                "rlvl": rlvl_id,
                "class_job_level": class_job_level,
                "stars": int(rf["Stars"]),
                "difficulty": diff,
                "max_progress": diff,
                "max_quality": max_qual,
                "required_quality": req_qual,
                "min_quality": min_quality,
                "target_quality": target_quality,
                "initial_quality": 0,
                "objective_type": objective_type,
                "grade_thresholds": grade_thresholds,
                "durability": dur,
                "progress_factor": int(xf["DifficultyFactor"]),
                "quality_factor": int(xf["QualityFactor"]),
                "durability_factor": int(xf["DurabilityFactor"]),
                "material_quality_factor": int(xf["MaterialQualityFactor"]),
                "progress_divider": int(rf["ProgressDivider"]),
                "quality_divider": int(rf["QualityDivider"]),
                "progress_modifier": int(rf["ProgressModifier"]),
                "quality_modifier": int(rf["QualityModifier"]),
                "suggested_craftsmanship": int(rf["SuggestedCraftsmanship"]),
                "required_craftsmanship": int(xf["RequiredCraftsmanship"]),
                "required_control": int(xf["RequiredControl"]),
                "is_expert": is_expert,
                "is_cosmic": True,
                "always_collectable": always_collectable,
                "can_hq": can_hq,
                "is_specialist_required": bool(xf["IsSpecializationRequired"]),
                "eval_in_mission": True,
                "item_eval_kind": derived_eval_kind,
                "refin_thresholds": derived_refin,
                "conditions_flag": cond_flag,
                "effective_conditions_flag": eff_flag,
                "condition_transition_model": trans_model,
                "condition_probs": cond_probs,
                "condition_probs_source": cond_src,
            }
            embedded_recipes.append(rec_entry)

            snapshot_recipes[str(rid)] = {
                "recipe_id": rid,
                "item_id": iid,
                "name_en": name_en,
                "job_id": job_id,
                "amount_result": amount_result,
                "ingredients": [
                    {"item_id": g["item_id"], "amount": g["amount"]} for g in ingredients
                ],
                "recipe_level": rlvl_id,
                "class_job_level": class_job_level,
                "stars": int(rf["Stars"]),
                "rlvl_difficulty": int(rf["Difficulty"]),
                "rlvl_quality": int(rf["Quality"]),
                "rlvl_durability": int(rf["Durability"]),
                "progress_factor": int(xf["DifficultyFactor"]),
                "quality_factor": int(xf["QualityFactor"]),
                "durability_factor": int(xf["DurabilityFactor"]),
                "progress_divider": int(rf["ProgressDivider"]),
                "quality_divider": int(rf["QualityDivider"]),
                "progress_modifier": int(rf["ProgressModifier"]),
                "quality_modifier": int(rf["QualityModifier"]),
                "conditions_flag": cond_flag,
                "required_craftsmanship": int(xf["RequiredCraftsmanship"]),
                "required_control": int(xf["RequiredControl"]),
                "required_quality": req_qual,
                "can_hq": can_hq,
                "is_expert": is_expert,
                "is_specialist_required": bool(xf["IsSpecializationRequired"]),
                "always_collectable": always_collectable,
                "eval_in_mission": True,
                "item_eval_kind": derived_eval_kind,
                "refin_thresholds": derived_refin,
            }

        # Ensure topological order for 2-recipe sequential chains: intermediate first, final second
        if len(embedded_recipes) == 2:
            embedded_recipes.sort(key=lambda r: 0 if r["role"] == "intermediate" else 1)
            assert embedded_recipes[0]["role"] == "intermediate" and embedded_recipes[1]["role"] == "final", (
                f"U{mid}: expected intermediate -> final chain"
            )

        ev_info = eval_by_id.get(eval_id)

        # Build EXD official CN 7.55 mission scoring & 3-stage recovery config
        if spec["mission_type"] == "score_timed_3stage":
            base_completion_mode = "timed_3stage"
            bronze_score = 0
            silver_score = 0
            gold_score = 0
            mastery_proficiency_coeff: int | None = int(mf.get("Unknown1", 0))
            assert mastery_proficiency_coeff > 0, f"U{mid}: missing mastery_proficiency_coeff (Unknown1)"
            stages: list[dict[str, Any]] = []
            for s_idx, t in enumerate(active_todos):
                tf = t["fields"]
                raw_th = int(tf.get("BronzeScore", 0))
                mult_pct = int(tf.get("Unknown18", 0))
                rec_row_id = int(tf.get("Unknown19", 0))
                if rec_row_id > 0:
                    assert rec_row_id in WKS_MISSION_TODO_RECOVER_CN755, (
                        f"U{mid} stage {s_idx}: unknown WKSMissionToDoRecover row_id={rec_row_id}"
                    )
                    rec_time_sec, rec_charges = WKS_MISSION_TODO_RECOVER_CN755[rec_row_id]
                else:
                    rec_time_sec, rec_charges = 0, 0
                stages.append(
                    {
                        "stage": s_idx,
                        "threshold": raw_th if raw_th > 0 else None,
                        "multiplier_pct": mult_pct,
                        "recover_time_sec": rec_time_sec,
                        "recover_charges": rec_charges,
                        "recover_row_id": rec_row_id,
                    }
                )
            assert len(stages) == 3, f"U{mid}: expected 3 stages, got {len(stages)}"
        else:
            base_completion_mode = "fixed_deliverables" if todo_mode == 3 else "bronze_score_threshold"
            bronze_score = stage_scores[0] if stage_scores else 0
            silver_score = silver_req
            gold_score = gold_req
            mastery_proficiency_coeff = None
            stages = []

        exd_score_metadata = {
            "note": "Exact official CN 7.55 EXD mission scoring, rank thresholds, and 3-stage recovery parameters (no speculative score-fit curves).",
            "todo_mode": todo_mode,
            "silver_star_requirement": silver_req,
            "gold_star_requirement": gold_req,
            "stage_score_thresholds": stage_scores,
            "evalution_item_id": ev_info["item_id"] if ev_info else None,
            "mission_text_en": mission_text_en,
        }

        mission_entry = {
            "id": spec["id"],
            "mission_id": mid,
            "name_zh": m_name_zh,
            "name_en": m_name_en,
            "planet": spec["planet_zh"],
            "planet_en": spec["planet_en"],
            "patch": spec["patch"],
            "expansion": "7.x",
            "job": "CRP",
            "job_id": 0,
            "job_zh": "刻木匠",
            "category": spec["category"],
            "mission_type": spec["mission_type"],
            "level_group": level_group,
            "time_limit_sec": time_limit_sec,
            "bronze_score": bronze_score,
            "silver_score": silver_score,
            "gold_score": gold_score,
            "base_completion_mode": base_completion_mode,
            "mastery_proficiency_coeff": mastery_proficiency_coeff,
            "stages": stages,
            "duty_action": duty_action,
            "supply_items": supply_items,
            "recipes": embedded_recipes,
            "deliverables": deliverables,
            "exd_score_metadata": exd_score_metadata,
            "stat_profiles": {
                "era_bis": spec["era_profile"],
                "current_lv100_175tool": "current_lv100_175tool",
                "era_bis_bare": spec["bare_profile"],
            },
            "sources": {
                "xivapi_mission": f"https://v2.xivapi.com/api/sheet/WKSMissionUnit/{mid}",
                "xivapi_recipes": [f"https://v2.xivapi.com/api/sheet/Recipe/{r['recipe_id']}" for r in embedded_recipes],
                "local_catalog": "solvers/craftzero/repo/data/raphael_catalog.json",
                "local_raphael_data": "solvers/raphael-rs/repo/raphael-data/data/",
            },
            "notes": spec["notes"],
        }
        built_missions.append(mission_entry)

        snapshot_missions[str(mid)] = {
            "mission_id": mid,
            "name_en": m_name_en,
            "level_group": level_group,
            "time_limit_sec": time_limit_sec,
            "silver_star_requirement": silver_req,
            "gold_star_requirement": gold_req,
            "bronze_score": bronze_score,
            "silver_score": silver_score,
            "gold_score": gold_score,
            "base_completion_mode": base_completion_mode,
            "mastery_proficiency_coeff": mastery_proficiency_coeff,
            "stages": stages,
            "todo_mode": todo_mode,
            "stage_score_thresholds": stage_scores,
            "duty_action_id": action_id,
            "duty_action_charges": total_charges,
            "supply_items": [
                {"wks_item_info_id": s["wks_item_info_id"], "item_id": s["item_id"], "initial_qty": s["initial_qty"]}
                for s in supply_items
            ],
            "recipe_ids": [r["recipe_id"] for r in embedded_recipes],
            "deliverables": [
                {"item_id": d["item_id"], "required_qty": d["required_qty"]} for d in deliverables
            ],
            "evalution_item_id": ev_info["item_id"] if ev_info else None,
        }

    # 5. Deterministic seed protocol (aligned with sha256_domain_separated_v2)
    master_seed = 20260755
    episodes_per_mission = 100
    episode_seeds = [splitmix64((master_seed << 32) ^ ep) for ep in range(episodes_per_mission)]

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    dataset_obj = {
        "schema_version": "2.0.0",
        "generated_at_utc": now_utc,
        "game_version": "7.55",
        "mission_count": len(built_missions),
        "recipe_count": sum(len(m["recipes"]) for m in built_missions),
        "data_sources": {
            "primary_exd_api": "https://v2.xivapi.com/api/sheet/",
            "xivapi_version": xivapi_version,
            "xivapi_schema": xivapi_schema,
            "local_raphael_data": "solvers/raphael-rs/repo/raphael-data/data/",
            "local_craftzero_catalog": "solvers/craftzero/repo/data/raphael_catalog.json",
            "condition_probabilities": "r/ffxiv community expert table (gid=1704064263); cn_live_755 86/12/2% for non-expert 7.x with --orb-model-override community sensitivity toggle",
        },
        "condition_bit_definitions": {
            str(bit): {"mask": 1 << bit, "name": name} for bit, name in CONDITION_BITS
        },
        "seed_protocol": {
            "version": 2,
            "scheme": "sha256_domain_separated_v2",
            "prng": "splitmix64",
            "master_seed": master_seed,
            "domain_env": "mission-runner-env-v2:",
            "domain_solver": "mission-solver-rng-v2:",
            "domain_hq_roll": "mission-hq-roll-v2:",
            "default_env_salt": 0x4943455849565632,
            "default_env_salt_hex": "0x4943455849565632",
            "episodes_per_mission": episodes_per_mission,
            "per_attempt_seed_formula": "sha256(domain || env_salt_le || dataset_seed_le || mission_id_utf8 || ep_idx_le || craft_attempt_idx_le)[0..8]",
            "episode_seeds": episode_seeds,
        },
        "timing_models": TIMING_MODELS,
        "player_stat_profiles": profiles,
        "missions": built_missions,
    }

    snapshot_obj = {
        "captured_at_utc": now_utc,
        "xivapi_version": xivapi_version,
        "xivapi_schema": xivapi_schema,
        "missions": snapshot_missions,
        "recipes": snapshot_recipes,
    }

    out_dataset = DATASET_DIR / "cosmic_missions_7x.json"
    out_snapshot = DATASET_DIR / "cosmic_sources_snapshot.json"
    out_dataset.write_text(json.dumps(dataset_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out_snapshot.write_text(json.dumps(snapshot_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out_dataset} ({len(built_missions)} missions, {dataset_obj['recipe_count']} embedded recipes)")
    print(f"Wrote {out_snapshot} ({len(snapshot_missions)} missions, {len(snapshot_recipes)} recipes)")


if __name__ == "__main__":
    main()
