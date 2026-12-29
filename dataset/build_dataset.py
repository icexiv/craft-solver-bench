#!/usr/bin/env python3
"""Build the authoritative FFXIV 2.x -> 7.x crafting benchmark dataset.

Strictly read-only with respect to all external/solver repositories.
Extracts and cross-verifies every recipe against:
  1. Local raphael-data (solvers/raphael-rs/repo/raphael-data/data)
  2. Local CraftZero catalog (solvers/craftzero/repo/data/raphael_catalog.json)
  3. Live XIVAPI v2 EXD sheets (Recipe, RecipeLevelTable, WKSMissionUnit,
     HWDCrafterSupply, CollectablesShopItem)
  4. GarlandTools item patch metadata (garlandtools.org)
  5. Community & live-calibrated condition probability tables
     (r/ffxiv gid=1704064263 via CraftZero conditions.py; CN 7.55 live calibration via icexiv-craft)
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BENCH_ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DATASET_DIR = BENCH_ROOT / "dataset"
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

# Authoritative player stat profiles (era_bis + current_lv100).
# Every profile satisfies RequiredCraftsmanship and RequiredControl for all recipes mapped to it,
# and includes contemporary era gear + melds + food/potion breakdown.
PLAYER_STAT_PROFILES: dict[str, dict[str, Any]] = {
    "era_bis_2_0": {
        "profile_group": "era_bis",
        "era": "2.0-2.1",
        "expansion": "2.x",
        "level": 50,
        "craftsmanship": 355,
        "control": 345,
        "cp": 390,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 355, "control": 345, "cp": 347},
        "consumables": {
            "meal": {"item_id": 4721, "name_en": "Bouillabaisse (HQ)", "name_zh": "五海杂烩汤 (HQ)", "cp_bonus": 43},
            "potion": None,
        },
        "gear_notes": "ARR 2.0-2.1 AF1 i55 melded + i55 HQ accessories + Bouillabaisse HQ (lv50, no Manipulation/Muscle Memory/Reflect).",
    },
    "era_bis_2_2": {
        "profile_group": "era_bis",
        "era": "2.2-2.3",
        "expansion": "2.x",
        "level": 50,
        "craftsmanship": 405,
        "control": 385,
        "cp": 395,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 405, "control": 385, "cp": 352},
        "consumables": {
            "meal": {"item_id": 4721, "name_en": "Bouillabaisse (HQ)", "name_zh": "五海杂烩汤 (HQ)", "cp_bonus": 43},
            "potion": None,
        },
        "gear_notes": "ARR 2.2-2.3 Artisan's i70 mainhand/spectacles + AF1 melded + Bouillabaisse HQ (meets 3* req 391/374).",
    },
    "era_bis_2_4": {
        "profile_group": "era_bis",
        "era": "2.4-2.5",
        "expansion": "2.x",
        "level": 50,
        "craftsmanship": 465,
        "control": 425,
        "cp": 405,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 465, "control": 425, "cp": 362},
        "consumables": {
            "meal": {"item_id": 4721, "name_en": "Bouillabaisse (HQ)", "name_zh": "五海杂烩汤 (HQ)", "cp_bonus": 43},
            "potion": None,
        },
        "gear_notes": "ARR 2.4-2.5 Supra/Lucis + Artisan's i60/i70 BiS melded + Bouillabaisse HQ (meets 4* req 451/407).",
    },
    "era_bis_3_0": {
        "profile_group": "era_bis",
        "era": "3.0-3.1",
        "expansion": "3.x",
        "level": 60,
        "craftsmanship": 740,
        "control": 715,
        "cp": 455,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 740, "control": 684, "cp": 405},
        "consumables": {
            "meal": {"item_id": 12865, "name_en": "Seafood Stew (HQ)", "name_zh": "炖番茄 (HQ)", "control_bonus": 31, "cp_bonus": 50},
            "potion": None,
        },
        "gear_notes": "HW 3.0-3.1 Chimerical Felt / i150-i170 melded + Seafood Stew HQ (meets 2* req 718/695; lv60 has Muscle Memory/Precise Touch, no Manipulation).",
    },
    "era_bis_3_2": {
        "profile_group": "era_bis",
        "era": "3.2-3.3",
        "expansion": "3.x",
        "level": 60,
        "craftsmanship": 885,
        "control": 850,
        "cp": 468,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 885, "control": 819, "cp": 418},
        "consumables": {
            "meal": {"item_id": 12865, "name_en": "Seafood Stew (HQ)", "name_zh": "炖番茄 (HQ)", "control_bonus": 31, "cp_bonus": 50},
            "potion": None,
        },
        "gear_notes": "HW 3.2-3.3 AF2 i170/i180 + Carbonweave melded + Seafood Stew HQ (meets 3* req 850/820 and 870/835).",
    },
    "era_bis_3_4": {
        "profile_group": "era_bis",
        "era": "3.4-3.5",
        "expansion": "3.x",
        "level": 60,
        "craftsmanship": 1020,
        "control": 980,
        "cp": 480,
        "manipulation": False,
        "specialist": False,
        "bare_stats": {"craftsmanship": 1020, "control": 949, "cp": 430},
        "consumables": {
            "meal": {"item_id": 12865, "name_en": "Seafood Stew (HQ)", "name_zh": "炖番茄 (HQ)", "control_bonus": 31, "cp_bonus": 50},
            "potion": None,
        },
        "gear_notes": "HW 3.4-3.5 Ironworks i190 melded BiS + Seafood Stew HQ (meets 4* req 995/955).",
    },
    "era_bis_4_0": {
        "profile_group": "era_bis",
        "era": "4.0-4.1",
        "expansion": "4.x",
        "level": 70,
        "craftsmanship": 1360,
        "control": 1260,
        "cp": 522,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 1360, "control": 1200, "cp": 453},
        "consumables": {
            "meal": {"item_id": 23187, "name_en": "Matcha (HQ)", "name_zh": "抹茶 (HQ)", "control_bonus": 60, "cp_bonus": 56},
            "potion": {"item_id": 19884, "name_en": "Cunning Craftsman's Tea (HQ)", "name_zh": "魔匠药茶 (HQ)", "cp_bonus": 13},
        },
        "gear_notes": "SB 4.0-4.1 Twinsilk / Ala Mhigan i290-i320 melded + Matcha HQ (Patch 4.3 food used uniformly across 4.x; control +5% cap 61 -> +60, CP +15% cap 56 -> min(floor(453*0.15), 56)=56) + Cunning Tea HQ (CP +4% cap 13 -> +13; meets 2* req 1320/1220; lv70 unlocks Manipulation & Reflect).",
    },
    "era_bis_4_2": {
        "profile_group": "era_bis",
        "era": "4.2-4.3",
        "expansion": "4.x",
        "level": 70,
        "craftsmanship": 1540,
        "control": 1410,
        "cp": 538,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 1540, "control": 1349, "cp": 469},
        "consumables": {
            "meal": {"item_id": 23187, "name_en": "Matcha (HQ)", "name_zh": "抹茶 (HQ)", "control_bonus": 61, "cp_bonus": 56},
            "potion": {"item_id": 19884, "name_en": "Cunning Craftsman's Tea (HQ)", "name_zh": "魔匠药茶 (HQ)", "cp_bonus": 13},
        },
        "gear_notes": "SB 4.2-4.3 Ala Mhigan i320 melded BiS + Matcha HQ + Cunning Tea HQ (meets 3* req 1500/1350).",
    },
    "era_bis_4_4": {
        "profile_group": "era_bis",
        "era": "4.4-4.5",
        "expansion": "4.x",
        "level": 70,
        "craftsmanship": 1710,
        "control": 1670,
        "cp": 555,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 1710, "control": 1609, "cp": 486},
        "consumables": {
            "meal": {"item_id": 23187, "name_en": "Matcha (HQ)", "name_zh": "抹茶 (HQ)", "control_bonus": 61, "cp_bonus": 56},
            "potion": {"item_id": 19884, "name_en": "Cunning Craftsman's Tea (HQ)", "name_zh": "魔匠药茶 (HQ)", "cp_bonus": 13},
        },
        "gear_notes": "SB 4.4-4.5 Onishi i340 melded BiS + Matcha HQ + Cunning Tea HQ (meets 4* req 1650/1600).",
    },
    "era_bis_5_0": {
        "profile_group": "era_bis",
        "era": "5.0-5.1",
        "expansion": "5.x",
        "level": 80,
        "craftsmanship": 2240,
        "control": 2120,
        "cp": 600,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 2240, "control": 2056, "cp": 518},
        "consumables": {
            "meal": {"item_id": 27876, "name_en": "Blood Bouillabaisse (HQ)", "name_zh": "血色五海杂烩汤 (HQ)", "control_bonus": 64, "cp_bonus": 66},
            "potion": {"item_id": 27959, "name_en": "Cunning Craftsman's Syrup (HQ)", "name_zh": "魔匠药水 (HQ)", "cp_bonus": 16},
        },
        "gear_notes": "ShB 5.0-5.1 Dwarven/Facet i430-i460 melded + Blood Bouillabaisse HQ + Cunning Syrup HQ (meets 2* req 2140/1990).",
    },
    "era_bis_5_2": {
        "profile_group": "era_bis",
        "era": "5.2-5.21",
        "expansion": "5.x",
        "level": 80,
        "craftsmanship": 2540,
        "control": 2490,
        "cp": 625,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 2540, "control": 2426, "cp": 543},
        "consumables": {
            "meal": {"item_id": 27876, "name_en": "Blood Bouillabaisse (HQ)", "name_zh": "血色五海杂烩汤 (HQ)", "control_bonus": 64, "cp_bonus": 66},
            "potion": {"item_id": 27959, "name_en": "Cunning Craftsman's Syrup (HQ)", "name_zh": "魔匠药水 (HQ)", "cp_bonus": 16},
        },
        "gear_notes": "ShB 5.2-5.21 Facet i460 melded BiS + Blood Bouillabaisse HQ + Cunning Syrup HQ (meets 3* & Ishgard Phase 2 req 2480/2195).",
    },
    "era_bis_5_3": {
        "profile_group": "era_bis",
        "era": "5.31-5.51",
        "expansion": "5.x",
        "level": 80,
        "craftsmanship": 2780,
        "control": 2820,
        "cp": 650,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 2780, "control": 2750, "cp": 562},
        "consumables": {
            "meal": {"item_id": 30482, "name_en": "Chili Crab (HQ)", "name_zh": "辣酱炒全蟹 (HQ)", "control_bonus": 70, "cp_bonus": 72},
            "potion": {"item_id": 27959, "name_en": "Cunning Craftsman's Syrup (HQ)", "name_zh": "魔匠药水 (HQ)", "cp_bonus": 16},
        },
        "gear_notes": "ShB 5.31-5.51 Aesthete's i490 melded BiS + Chili Crab HQ + Cunning Syrup HQ (meets 4*, Ishgard Phase 3/4, and Resplendent Tools req 2620/2540).",
    },
    "era_bis_6_0": {
        "profile_group": "era_bis",
        "era": "6.0-6.1",
        "expansion": "6.x",
        "level": 90,
        "craftsmanship": 3300,
        "control": 3320,
        "cp": 665,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 3300, "control": 3244, "cp": 566},
        "consumables": {
            "meal": {"item_id": 36060, "name_en": "Tsai tou Vounou (HQ)", "name_zh": "高山茶 (HQ)", "control_bonus": 76, "cp_bonus": 78},
            "potion": {"item_id": 36116, "name_en": "Cunning Craftsman's Draught (HQ)", "name_zh": "魔匠药酒 (HQ)", "cp_bonus": 21},
        },
        "gear_notes": "EW 6.0-6.1 AR-Caean i560 melded BiS + Tsai tou Vounou HQ + Cunning Draught HQ (meets 2* req 3180/3080).",
    },
    "era_bis_6_2": {
        "profile_group": "era_bis",
        "era": "6.2-6.35",
        "expansion": "6.x",
        "level": 90,
        "craftsmanship": 3820,
        "control": 3760,
        "cp": 685,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 3820, "control": 3670, "cp": 578},
        "consumables": {
            "meal": {"item_id": 38929, "name_en": "Jhinga Biryani (HQ)", "name_zh": "近东虾香饭 (HQ)", "control_bonus": 90, "cp_bonus": 86},
            "potion": {"item_id": 36116, "name_en": "Cunning Craftsman's Draught (HQ)", "name_zh": "魔匠药酒 (HQ)", "cp_bonus": 21},
        },
        "gear_notes": "EW 6.2-6.35 Pactmaker's i590 melded BiS + Jhinga Biryani HQ + Cunning Draught HQ (meets 3* req 3700/3280 & Smaller Water Otter 3800).",
    },
    "era_bis_6_4": {
        "profile_group": "era_bis",
        "era": "6.4-6.51",
        "expansion": "6.x",
        "level": 90,
        "craftsmanship": 4050,
        "control": 4050,
        "cp": 705,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 4050, "control": 3960, "cp": 598},
        "consumables": {
            "meal": {"item_id": 38929, "name_en": "Jhinga Biryani (HQ)", "name_zh": "近东虾香饭 (HQ)", "control_bonus": 90, "cp_bonus": 86},
            "potion": {"item_id": 36116, "name_en": "Cunning Craftsman's Draught (HQ)", "name_zh": "魔匠药酒 (HQ)", "cp_bonus": 21},
        },
        "gear_notes": "EW 6.4-6.51 Indagator's i620 melded BiS + Jhinga Biryani HQ + Cunning Draught HQ (meets 4*/5* req 3950/3660 & Splendorous/Aetherial Arbor).",
    },
    "era_bis_7_0": {
        "profile_group": "era_bis",
        "era": "7.0-7.05",
        "expansion": "7.x",
        "level": 100,
        "craftsmanship": 4782,
        "control": 4906,
        "cp": 748,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 4782, "control": 4809, "cp": 629},
        "consumables": {
            "meal": {"item_id": 44091, "name_en": "Rroneek Steak (HQ)", "name_zh": "犎牛牛排 (HQ)", "control_bonus": 97, "cp_bonus": 92},
            "potion": {"item_id": 44169, "name_en": "Cunning Craftsman's Tisane (HQ)", "name_zh": "魔匠药液 (HQ)", "cp_bonus": 27},
        },
        "gear_notes": "DT 7.0-7.05 Ra'Kaznar/Black Star i690 BiS (CraftZero p70_bis 4782/4809/629) + Rroneek Steak HQ + Cunning Tisane HQ (meets 7.05 req 4740/4400).",
    },
    "era_bis_7_1": {
        "profile_group": "era_bis",
        "era": "7.1-7.21",
        "expansion": "7.x",
        "level": 100,
        "craftsmanship": 5425,
        "control": 5195,
        "cp": 747,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 5425, "control": 5098, "cp": 628},
        "consumables": {
            "meal": {"item_id": 44091, "name_en": "Rroneek Steak (HQ)", "name_zh": "犎牛牛排 (HQ)", "control_bonus": 97, "cp_bonus": 92},
            "potion": {"item_id": 44169, "name_en": "Cunning Craftsman's Tisane (HQ)", "name_zh": "魔匠药液 (HQ)", "cp_bonus": 27},
        },
        "gear_notes": "DT 7.1-7.21 Everseeker's i720 melded BiS (CraftZero p72_mid 5425/5098/628) + Rroneek Steak HQ + Cunning Tisane HQ (meets 7.2 req 5380/4650 & Sinus Ardorum).",
    },
    "era_bis_7_3": {
        "profile_group": "era_bis",
        "era": "7.3-7.55",
        "expansion": "7.x",
        "level": 100,
        "craftsmanship": 5811,
        "control": 5576,
        "cp": 776,
        "manipulation": True,
        "specialist": False,
        "bare_stats": {"craftsmanship": 5811, "control": 5461, "cp": 649},
        "consumables": {
            "meal": {"item_id": 46253, "name_en": "All i Pebre (HQ)", "name_zh": "椒麻鳗鱼 (HQ)", "control_bonus": 115, "cp_bonus": 100},
            "potion": {"item_id": 44169, "name_en": "Cunning Craftsman's Tisane (HQ)", "name_zh": "魔匠药液 (HQ)", "cp_bonus": 27},
        },
        "gear_notes": "DT 7.3-7.55 Gold Thumb's/Crested i750 melded BiS (CraftZero p73_bis_tc 5811/5461/649) + All i Pebre HQ + Cunning Tisane HQ (meets 7.4/7.55 req 5620/5080).",
    },
    "current_lv100": {
        "profile_group": "current_lv100",
        "era": "7.4-7.55",
        "expansion": "7.x",
        "level": 100,
        "craftsmanship": 5811,
        "control": 5576,
        "cp": 776,
        "manipulation": True,
        "specialist": False,
        "specialist_bonus_if_enabled": {"craftsmanship": 20, "control": 20, "cp": 15},
        "bare_stats": {"craftsmanship": 5811, "control": 5461, "cp": 649},
        "consumables": {
            "meal": {"item_id": 46253, "name_en": "All i Pebre (HQ)", "name_zh": "椒麻鳗鱼 (HQ)", "control_bonus": 115, "cp_bonus": 100},
            "potion": {"item_id": 44169, "name_en": "Cunning Craftsman's Tisane (HQ)", "name_zh": "魔匠药液 (HQ)", "cp_bonus": 27},
        },
        "gear_notes": "Current 7.4/7.55 Lv100 BiS control baseline (Gold Thumb's/Crested i750 full-meld + All i Pebre HQ + Cunning Tisane HQ) applied uniformly across all 2.x-7.x recipes to benchmark Lv100-only solvers on historical content.",
    },
}


# Curated 56-recipe continuous timeline (2.0 -> 7.55), 37 normal/master + 19 expert, 0 numerical duplicates.
# Fields here are ONLY recipe selection, curated patch/category/highlight metadata, and era profile assignment;
# ALL game numbers (difficulty, quality, durability, rlvl params, conditions_flag, required_quality, stars, etc.)
# are extracted directly from real XIVAPI v2 + local raphael-data/raphael_catalog.json.
CURATED_SPECS: list[dict[str, Any]] = [
    # ===== 2.x (ARR, Lv50) — 5 recipes =====
    {"id": "arr_2_0_normal_lv50", "recipe_id": 1395, "patch": "2.0", "expansion": "2.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_2_0", "patch_note": "ARR 2.0 launch (GarlandTools labels 2.0 launch items as 1.0)"},
    {"id": "arr_2_0_master_1star", "recipe_id": 1506, "patch": "2.0", "expansion": "2.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_2_0", "patch_note": "ARR 2.0 1-star iconic crafting food (GarlandTools labels 2.0 launch items as 1.0)"},
    {"id": "arr_2_0_master_2star", "recipe_id": 1436, "patch": "2.0", "expansion": "2.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_2_0", "patch_note": "ARR 2.0 2-star i70 endgame gear (GarlandTools labels 2.0 launch items as 1.0)"},
    {"id": "arr_2_2_master_3star", "recipe_id": 30266, "patch": "2.2", "expansion": "2.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_2_2"},
    {"id": "arr_2_4_master_4star", "recipe_id": 30887, "patch": "2.4", "expansion": "2.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_2_4"},

    # ===== 3.x (HW, Lv60) — 6 recipes =====
    {"id": "hw_3_0_normal_lv60", "recipe_id": 31165, "patch": "3.0", "expansion": "3.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_3_0"},
    {"id": "hw_3_0_master_1star", "recipe_id": 31095, "patch": "3.0", "expansion": "3.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_3_0"},
    {"id": "hw_3_05_master_2star", "recipe_id": 30977, "patch": "3.05", "expansion": "3.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_3_0"},
    {"id": "hw_3_2_master_3star", "recipe_id": 31347, "patch": "3.2", "expansion": "3.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_3_2"},
    {"id": "hw_3_3_master_3star_ironworks", "recipe_id": 31866, "patch": "3.3", "expansion": "3.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_3_2"},
    {"id": "hw_3_4_master_4star", "recipe_id": 31987, "patch": "3.4", "expansion": "3.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_3_4"},

    # ===== 4.x (SB, Lv70) — 5 recipes =====
    {"id": "sb_4_0_normal_lv70", "recipe_id": 3498, "patch": "4.0", "expansion": "4.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_4_0"},
    {"id": "sb_4_0_master_1star", "recipe_id": 3558, "patch": "4.0", "expansion": "4.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_4_0"},
    {"id": "sb_4_05_master_2star", "recipe_id": 32339, "patch": "4.05", "expansion": "4.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_4_0"},
    {"id": "sb_4_2_master_3star", "recipe_id": 32555, "patch": "4.2", "expansion": "4.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_4_2"},
    {"id": "sb_4_4_master_4star", "recipe_id": 33073, "patch": "4.4", "expansion": "4.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_4_4"},

    # ===== 5.x (ShB, Lv80) — 10 recipes (4 normal/master + 3 Ishgard + 3 Resplendent) =====
    {"id": "shb_5_0_normal_lv80", "recipe_id": 4376, "patch": "5.0", "expansion": "5.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_5_0"},
    {"id": "shb_5_05_master_2star", "recipe_id": 33379, "patch": "5.05", "expansion": "5.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_5_0"},
    {"id": "shb_5_2_master_3star", "recipe_id": 33801, "patch": "5.2", "expansion": "5.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_5_2"},
    {"id": "shb_5_21_ishgard_p2_expert", "recipe_id": 33753, "patch": "5.21", "expansion": "5.x", "category": "expert_ishgard", "highlight_zone": "5.x 天穹街高难", "era_profile": "era_bis_5_2"},
    {"id": "shb_5_31_ishgard_p3_expert", "recipe_id": 34415, "patch": "5.31", "expansion": "5.x", "category": "expert_ishgard", "highlight_zone": "5.x 天穹街高难", "era_profile": "era_bis_5_3"},
    {"id": "shb_5_4_master_4star", "recipe_id": 34481, "patch": "5.4", "expansion": "5.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_5_3"},
    {"id": "shb_5_41_ishgard_p4_expert", "recipe_id": 34473, "patch": "5.41", "expansion": "5.x", "category": "expert_ishgard", "highlight_zone": "5.x 天穹街高难", "era_profile": "era_bis_5_3"},
    {"id": "shb_5_51_resplendent_a", "recipe_id": 34603, "patch": "5.51", "expansion": "5.x", "category": "expert_resplendent", "highlight_zone": "5.51 辉煌工具高难", "era_profile": "era_bis_5_3", "patch_note": "Introduced in Patch 5.51 (GarlandTools shows 6.0 due to EW 6.0 collectable item ID rework)"},
    {"id": "shb_5_51_resplendent_b", "recipe_id": 34611, "patch": "5.51", "expansion": "5.x", "category": "expert_resplendent", "highlight_zone": "5.51 辉煌工具高难", "era_profile": "era_bis_5_3", "patch_note": "Introduced in Patch 5.51 (GarlandTools shows 6.0 due to EW 6.0 collectable item ID rework)"},
    {"id": "shb_5_51_resplendent_c", "recipe_id": 34619, "patch": "5.51", "expansion": "5.x", "category": "expert_resplendent", "highlight_zone": "5.51 辉煌工具高难", "era_profile": "era_bis_5_3", "patch_note": "Introduced in Patch 5.51 (GarlandTools shows 6.0 due to EW 6.0 collectable item ID rework)"},

    # ===== 6.x (EW, Lv90) — 10 recipes (4 normal/master + 6 Splendorous/Housing Expert) =====
    {"id": "ew_6_0_normal_lv90", "recipe_id": 5166, "patch": "6.0", "expansion": "6.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_6_0"},
    {"id": "ew_6_05_master_2star", "recipe_id": 34800, "patch": "6.05", "expansion": "6.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_6_0"},
    {"id": "ew_6_2_master_3star", "recipe_id": 35026, "patch": "6.2", "expansion": "6.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_6_2"},
    {"id": "ew_6_3_water_otter_expert", "recipe_id": 35491, "patch": "6.3", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_2"},
    {"id": "ew_6_35_splendorous_step2", "recipe_id": 35409, "patch": "6.35", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_2"},
    {"id": "ew_6_4_master_4star", "recipe_id": 35499, "patch": "6.4", "expansion": "6.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_6_4"},
    {"id": "ew_6_45_splendorous_step4", "recipe_id": 35608, "patch": "6.45", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_4", "patch_note": "Splendorous Tools Step 4 introduced in Patch 6.45 (GarlandTools groups 6.45 under 6.4)"},
    {"id": "ew_6_5_aetherial_arbor_expert", "recipe_id": 35699, "patch": "6.5", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_4"},
    {"id": "ew_6_51_splendorous_v_expert", "recipe_id": 35683, "patch": "6.51", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_4"},
    {"id": "ew_6_51_splendorous_vi_expert", "recipe_id": 35691, "patch": "6.51", "expansion": "6.x", "category": "expert_splendorous", "highlight_zone": "6.x 莫雯/辉煌工具与水城高难", "era_profile": "era_bis_6_4"},

    # ===== 7.x (DT, Lv100) — 20 recipes (8 normal/master/collectable + 11 Cosmic + 1 canonical Waterway) =====
    {"id": "dt_7_0_normal_lv100", "recipe_id": 6118, "patch": "7.0", "expansion": "7.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_7_0"},
    {"id": "dt_7_0_collectable_lv100", "recipe_id": 35829, "patch": "7.0", "expansion": "7.x", "category": "normal", "highlight_zone": None, "era_profile": "era_bis_7_0"},
    {"id": "dt_7_05_master_2star", "recipe_id": 35830, "patch": "7.05", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_0"},
    {"id": "dt_7_1_master_2star_everseeker", "recipe_id": 35959, "patch": "7.1", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_1"},
    {"id": "dt_7_2_master_3star", "recipe_id": 36088, "patch": "7.2", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_1"},
    # 7.21 Cosmic Exploration: Sinus Ardorum (憧憬湾 / 月面)
    {"id": "dt_7_21_cosmic_moon_normal", "recipe_id": 36193, "patch": "7.21", "expansion": "7.x", "category": "cosmic_normal", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_1", "cosmic_zone": "Sinus Ardorum"},
    {"id": "dt_7_21_cosmic_moon_explus_20d", "recipe_id": 36205, "patch": "7.21", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_1", "cosmic_zone": "Sinus Ardorum"},
    {"id": "dt_7_21_cosmic_moon_explus_iii", "recipe_id": 36227, "patch": "7.21", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_1", "cosmic_zone": "Sinus Ardorum"},
    # 7.3 Master XII 3★ Crafting Gear
    {"id": "dt_7_3_master_3star_goldthumb", "recipe_id": 37430, "patch": "7.3", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_3"},
    # 7.31 Cosmic Exploration: Phaenna (法恩娜)
    {"id": "dt_7_31_cosmic_phaenna_normal_995", "recipe_id": 36992, "patch": "7.31", "expansion": "7.x", "category": "cosmic_normal", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Phaenna"},
    {"id": "dt_7_31_cosmic_phaenna_explus_i", "recipe_id": 37002, "patch": "7.31", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Phaenna"},
    {"id": "dt_7_31_cosmic_phaenna_explus_iii", "recipe_id": 37006, "patch": "7.31", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Phaenna"},
    # 7.4 Master XII 4★ Combat Gear
    {"id": "dt_7_4_master_4star", "recipe_id": 37834, "patch": "7.4", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_3"},
    # 7.41 Cosmic Exploration: Oizys (俄匊斯)
    {"id": "dt_7_41_cosmic_oizys_ex_ssh1", "recipe_id": 37520, "patch": "7.41", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Oizys"},
    {"id": "dt_7_41_cosmic_oizys_explus_iii", "recipe_id": 37531, "patch": "7.41", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Oizys"},
    # 7.51 Cosmic Exploration: Auxesia (奥克塞西亚)
    {"id": "dt_7_51_cosmic_auxesia_normal_ssh2", "recipe_id": 37984, "patch": "7.51", "expansion": "7.x", "category": "cosmic_normal", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Auxesia"},
    {"id": "dt_7_51_cosmic_auxesia_explus_robust", "recipe_id": 37986, "patch": "7.51", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Auxesia"},
    {"id": "dt_7_51_cosmic_auxesia_master_ii_ssh4", "recipe_id": 38199, "patch": "7.51", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Auxesia"},
    {"id": "dt_7_51_cosmic_auxesia_master_iii_mm4", "recipe_id": 38200, "patch": "7.51", "expansion": "7.x", "category": "cosmic_expert", "highlight_zone": "7.x 宇宙探索（Cosmic Exploration）", "era_profile": "era_bis_7_3", "cosmic_zone": "Auxesia"},
    # 7.55 Non-Expert Hard-Threshold + 5★ Waterway Expert (3 identical WVR/BSM/ALC recipes merged into 1 canonical entry)
    {"id": "dt_7_55_master_4star_ascendant_twine", "recipe_id": 38243, "patch": "7.55", "expansion": "7.x", "category": "master", "highlight_zone": None, "era_profile": "era_bis_7_3"},
    {
        "id": "dt_7_55_aqueduct_5star",
        "recipe_id": 38247,
        "patch": "7.55",
        "expansion": "7.x",
        "category": "expert_aqueduct",
        "highlight_zone": "7.x 损毁的水道高难",
        "era_profile": "era_bis_7_3",
        "display_name_zh": "7.55 损毁的水道 5★ 高难组件（裁衣/锻铁/炼金同参数合并）",
        "display_name_en": "7.55 Crumbling Aqueduct 5★ Expert Component (WVR/BSM/ALC merged)",
        "equivalent_recipe_specs": [
            {"legacy_id": "dt_7_55_aqueduct_fragment_wvr", "recipe_id": 38251},
            {"legacy_id": "dt_7_55_aqueduct_metal_bsm", "recipe_id": 38247},
            {"legacy_id": "dt_7_55_aqueduct_resin_alc", "recipe_id": 38252},
        ],
        "notes": (
            "合并原 3 道数值完全相同的 7.55 损毁的水道 5★ 高难配方（裁衣匠 recipe_id=38251 损毁的水道部件、"
            "锻铁匠 recipe_id=38247 损毁的水道金属材料、炼金术士 recipe_id=38252 损毁的水道炼金树脂；"
            "三者 rLvl=776、耐久=60、进展=11250、品质上限=31520、硬门槛=31500、ConditionsFlag=1523、"
            "era_bis_7_3 完全一致），以消除同题重复计权；完整溯源保留在 equivalent_recipes 字段中。"
        ),
    },
]


def _vec(**kwargs: float) -> dict[str, float]:
    """Build normalized condition probability map for active conditions."""
    other_sum = sum(kwargs.values())
    normal = round(max(0.0, 1.0 - other_sum), 6)
    out: dict[str, float] = {"Normal": normal}
    for _, cname in CONDITION_BITS[1:]:
        if cname in kwargs and kwargs[cname] > 0:
            out[cname] = round(kwargs[cname], 6)
    return out


# Exact community-measured expert condition distributions (r/ffxiv gid=1704064263 via CraftZero conditions.py)
# keyed by (durability, difficulty, max_quality, conditions_flag).
COMMUNITY_EXPERT_PROBS: dict[tuple[int, int, int, int], tuple[str, dict[str, float]]] = {
    # 5.x Ishgardian Restoration
    (60, 3856, 12323, 115): ("r/ffxiv:gid=1704064263:row75 (Grade 2 Artisanal)", _vec(Good=0.12, Centered=0.15, Sturdy=0.15, Pliant=0.12)),
    (50, 4672, 15656, 115): ("r/ffxiv:gid=1704064263:row74 (Grade 3 Artisanal)", _vec(Good=0.12, Centered=0.15, Sturdy=0.15, Pliant=0.12)),
    (55, 5059, 15474, 483): ("r/ffxiv:gid=1704064263:row73 (Grade 4 Artisanal)", _vec(Good=0.12, Sturdy=0.15, Pliant=0.12, Malleable=0.12, Primed=0.12)),
    # 5.51 Resplendent Tools
    (55, 5077, 14321, 115): ("r/ffxiv:gid=1704064263:row70 (Resplendent A)", _vec(Good=0.12, Centered=0.15, Sturdy=0.15, Pliant=0.12)),
    (55, 5095, 14854, 483): ("r/ffxiv:gid=1704064263:row69 (Resplendent B)", _vec(Good=0.12, Sturdy=0.15, Pliant=0.12, Malleable=0.12, Primed=0.12)),
    (60, 5470, 16156, 499): ("r/ffxiv:gid=1704064263:row68 (Resplendent C)", _vec(Good=0.12, Centered=0.15, Sturdy=0.15, Pliant=0.12, Malleable=0.12, Primed=0.12)),
    # 6.x Housing & Splendorous Tools
    (60, 7920, 17240, 499): ("r/ffxiv:gid=1704064263:row63 (Smaller Otter Fountain)", _vec(Good=0.12, Centered=0.15, Sturdy=0.12, Pliant=0.12, Malleable=0.12, Primed=0.12)),
    (70, 9240, 20066, 1011): ("r/ffxiv:gid=1704064263:row61 (Aetherial Arbor)", _vec(Good=0.04, Centered=0.12, Sturdy=0.12, Pliant=0.10, Malleable=0.10, Primed=0.12, GoodOmen=0.12)),
    (60, 6600, 15368, 627): ("r/ffxiv:gid=1704064263:row67 (Connoisseur's V)", _vec(Good=0.04, Centered=0.15, Sturdy=0.15, Pliant=0.12, GoodOmen=0.12)),
    (60, 7040, 16308, 995): ("r/ffxiv:gid=1704064263:row66 (Connoisseur's VI)", _vec(Good=0.04, Sturdy=0.15, Pliant=0.10, Malleable=0.12, Primed=0.15, GoodOmen=0.12)),
    # 7.21 Sinus Ardorum
    (20, 4700, 14900, 995): ("r/ffxiv:gid=1704064263:row46 (Moon EX+ Weather Pre)", _vec(Good=0.04, Sturdy=0.15, Pliant=0.10, Malleable=0.12, Primed=0.15, GoodOmen=0.12)),
    (70, 11400, 29800, 1011): ("r/ffxiv:gid=1704064263:row45 (Moon EX+ III Main)", _vec(Good=0.12, Centered=0.12, Sturdy=0.12, Pliant=0.10, Malleable=0.10, Primed=0.12, GoodOmen=0.10)),
    # 7.31 Phaenna
    (55, 10200, 27900, 243): ("r/ffxiv:gid=1704064263:row23 (Phaenna EX+ I Main)", _vec(Good=0.12, Centered=0.19, Sturdy=0.12, Pliant=0.15, Malleable=0.12)),
    (65, 12000, 32300, 1011): ("r/ffxiv:gid=1704064263:row27 (Phaenna EX+ III Main)", _vec(Good=0.12, Centered=0.12, Sturdy=0.12, Pliant=0.10, Malleable=0.10, Primed=0.12, GoodOmen=0.10)),
    # 7.41 Oizys
    (70, 9700, 17300, 499): ("r/ffxiv:gid=1704064263:row19 (Oizys EX A Steady Hand)", _vec(Good=0.12, Centered=0.13, Sturdy=0.10, Pliant=0.10, Malleable=0.10, Primed=0.15)),
    (70, 12500, 33500, 1523): ("r/ffxiv:gid=1704064263:row16 (Oizys EX+ III Main)", _vec(Good=0.12, Centered=0.15, Sturdy=0.08, Pliant=0.15, Malleable=0.10, Primed=0.10, Robust=0.10)),
    # 7.51 Auxesia
    (50, 7700, 26000, 1491): ("r/ffxiv:gid=1704064263:row4 (Auxesia EX+ Weather, Robust-only bit 10 / p_S=0)", _vec(Good=0.12, Centered=0.15, Pliant=0.10, Malleable=0.12, Primed=0.14, Robust=0.05)),
    (45, 6900, 22100, 995): ("r/ffxiv:gid=1704064263:row8 (Auxesia Mastery II Steady Hand)", _vec(Good=0.12, Sturdy=0.15, Pliant=0.10, Malleable=0.15, Primed=0.10, GoodOmen=0.10)),
    (80, 7400, 26300, 515): ("r/ffxiv:gid=1704064263:row9 (Auxesia Mastery III Miracle)", _vec(Good=0.25, GoodOmen=0.25)),
    # 7.55 Crumbling Aqueduct (CN 7.55 live-calibrated fresh-draw weights for 11-state observable Robust)
    (60, 11250, 31520, 1523): (
        "icexiv-craft:cn_live_755 (Bayesian Dirichlet shrinkage fresh-draw weights for 11-state observable Robust, EXD prior M=150 + CN 7.55 N_fresh=720.5)",
        {
            "Normal": 0.1835,
            "Good": 0.1331,
            "Centered": 0.1341,
            "Sturdy": 0.1074,
            "Pliant": 0.1458,
            "Malleable": 0.0945,
            "Primed": 0.1092,
            "Robust": 0.0924,
        },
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


def parse_recipe_to_mission(path: Path) -> dict[int, int]:
    out: dict[int, int] = {}
    with path.open(encoding="utf-8") as f:
        for line in f:
            m = re.match(r"^(\d+)\s*=>\s*(\d+),", line.strip())
            if m:
                out[int(m.group(1))] = int(m.group(2))
    return out


def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "craft-solver-bench/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def splitmix64(x: int) -> int:
    z = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF


def patch_sort_key(patch: str) -> tuple[int, int, int]:
    major_s, minor_s = patch.split(".")
    major = int(major_s)
    # Handle 3.05 vs 3.1 vs 3.21 cleanly: treat patch as decimal hundredths:
    # "3.0" -> (3, 0, 0), "3.05" -> (3, 0, 5), "3.1" -> (3, 1, 0), "3.21" -> (3, 2, 1)
    if len(minor_s) == 1:
        return (major, int(minor_s), 0)
    elif len(minor_s) == 2:
        return (major, int(minor_s[0]), int(minor_s[1]))
    raise ValueError(f"Unexpected patch format: {patch}")


def resolve_condition_probs(
    dur: int,
    diff: int,
    qual: int,
    cond_flag: int,
    is_expert: bool,
    class_job_level: int,
    rlvl: int,
    is_cosmic: bool,
) -> tuple[int, dict[str, float], str, str]:
    """Return (effective_conditions_flag, condition_probs, transition_model, source)."""
    if is_expert:
        key = (dur, diff, qual, cond_flag)
        if key not in COMMUNITY_EXPERT_PROBS:
            raise ValueError(f"Missing verified community/calibrated condition_probs for expert key={key}")
        src, probs = COMMUNITY_EXPERT_PROBS[key]
        tmodel = "expert_markov"
        return cond_flag, probs, tmodel, src

    # Special verified case: non-expert Cosmic rlvl=751 has EXD flag=995 but runs 4-color pool in-game
    if is_cosmic and rlvl == 751 and cond_flag == 995:
        return (
            15,
            {"Normal": 0.86, "Good": 0.12, "Excellent": 0.02},
            "standard_markov",
            "craftzero:serve:inferred-off (N=241 live logs: non-expert rlvl=751 uses standard 4-color pool despite EXD flag=995)",
        )

    assert cond_flag == 15, f"Unexpected non-expert conditions_flag={cond_flag} for rlvl={rlvl}"
    if class_job_level >= 90 or rlvl >= 560:
        return (
            15,
            {"Normal": 0.86, "Good": 0.12, "Excellent": 0.02},
            "standard_markov",
            "icexiv-craft:cn_live_755 (Lv90-100 standard 86/12/2% from-Normal; Good/Poor->Normal, Excellent->Poor; validated via --orb-model-override community sensitivity check)",
        )
    if class_job_level >= 63:
        return (
            15,
            {"Normal": 0.71, "Good": 0.25, "Excellent": 0.04},
            "standard_markov",
            "ffxiv-community:standard_qa_lv63_89 (Quality Assurance trait: 71/25/4% from-Normal; Good/Poor->Normal, Excellent->Poor)",
        )
    return (
        15,
        {"Normal": 0.76, "Good": 0.20, "Excellent": 0.04},
        "standard_markov",
        "ffxiv-community:standard_lv1_62 (pre-Quality Assurance: 76/20/4% from-Normal; Good/Poor->Normal, Excellent->Poor)",
    )


def main() -> None:
    DATASET_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Load local authoritative data
    catalog = json.loads(CRAFTZERO_CATALOG.read_text(encoding="utf-8"))
    local_rlvls = catalog["rlvls"]
    local_recipes = {r["recipe_id"]: r for r in catalog["recipes"]}

    names_en = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_en.rs")
    names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_cn.rs")
    sm_names_en = parse_rust_names(RAPHAEL_DATA_DIR / "stellar_mission_names_en.rs")
    sm_names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "stellar_mission_names_cn.rs")
    r2m = parse_recipe_to_mission(RAPHAEL_DATA_DIR / "recipe_to_stellar_mission_link.rs")

    # 2. Fetch live XIVAPI v2 Recipe + RecipeLevelTable data for all canonical + equivalent recipes
    rids = sorted(
        {
            s["recipe_id"]
            for s in CURATED_SPECS
        }
        | {
            eq["recipe_id"]
            for s in CURATED_SPECS
            for eq in s.get("equivalent_recipe_specs", [])
        }
    )
    fields = (
        "CraftType.Name,ItemResult.Name,ItemResult.AlwaysCollectable,ItemResult.IsCollectable,ItemResult.LevelItem.Value,"
        "RecipeLevelTable.ClassJobLevel,RecipeLevelTable.Stars,RecipeLevelTable.Difficulty,RecipeLevelTable.Quality,"
        "RecipeLevelTable.Durability,RecipeLevelTable.ProgressDivider,RecipeLevelTable.QualityDivider,"
        "RecipeLevelTable.ProgressModifier,RecipeLevelTable.QualityModifier,RecipeLevelTable.ConditionsFlag,"
        "RecipeLevelTable.SuggestedCraftsmanship,"
        "DifficultyFactor,QualityFactor,DurabilityFactor,MaterialQualityFactor,"
        "RequiredCraftsmanship,RequiredControl,RequiredQuality,CanHq,IsExpert,IsSpecializationRequired,"
        "SecretRecipeBook.Name,MaxAdjustableJobLevel"
    )
    xivapi_recipes_resp = fetch_json(
        f"https://v2.xivapi.com/api/sheet/Recipe?rows={','.join(map(str, rids))}&fields={fields}"
    )
    xivapi_version = xivapi_recipes_resp.get("version", "")
    xivapi_schema = xivapi_recipes_resp.get("schema", "")
    xivapi_by_rid = {row["row_id"]: row["fields"] for row in xivapi_recipes_resp["rows"]}

    # 3. Fetch WKSMissionUnit for all Cosmic recipes
    mission_ids = sorted({r2m[rid] for rid in rids if rid in r2m})
    wks_resp = fetch_json(
        f"https://v2.xivapi.com/api/sheet/WKSMissionUnit?rows={','.join(map(str, mission_ids))}"
        "&fields=Name,SilverStarRequirement,GoldStarRequirement,MissionToDo[].BronzeScore,"
        "MissionToDo[].TemporaryAction.Name,MissionToDo[].TemporaryActionCount"
    )
    wks_by_mid = {row["row_id"]: row["fields"] for row in wks_resp["rows"]}

    # Fetch Action names for any duty action IDs encountered
    duty_action_ids: set[int] = set()
    for mf in wks_by_mid.values():
        for todo in mf.get("MissionToDo", []):
            ta = todo.get("fields", {}).get("TemporaryAction", {})
            if ta.get("row_id", 0) > 0:
                duty_action_ids.add(ta["row_id"])
    duty_action_names: dict[int, str] = {}
    if duty_action_ids:
        act_resp = fetch_json(
            f"https://v2.xivapi.com/api/sheet/Action?rows={','.join(map(str, sorted(duty_action_ids)))}&fields=Name"
        )
        for row in act_resp["rows"]:
            duty_action_names[row["row_id"]] = row["fields"]["Name"]

    # 4. Fetch HWDCrafterSupply (CRP row 1) for Ishgardian Restoration grade thresholds
    hwd_resp = fetch_json("https://v2.xivapi.com/api/sheet/HWDCrafterSupply/1?fields=HWDCrafterSupplyParams")
    hwd_thresholds: dict[int, dict[str, int]] = {}
    for p in hwd_resp["fields"]["HWDCrafterSupplyParams"]:
        iid = p["ItemTradeIn"]["row_id"]
        if iid > 0:
            hwd_thresholds[iid] = {
                "low_collectability": int(p["BaseCollectableRating"]),
                "mid_collectability": int(p["MidCollectableRating"]),
                "high_collectability": int(p["HighCollectableRating"]),
            }

    # 5. Fetch CollectablesShopItem for non-HWD, non-Cosmic collectables
    collectable_thresholds: dict[int, dict[str, int]] = {}
    for rid in rids:
        xf = xivapi_by_rid[rid]
        iid = xf["ItemResult"]["row_id"]
        if xf["ItemResult"]["fields"]["AlwaysCollectable"] and iid not in hwd_thresholds and rid not in r2m:
            q = fetch_json(
                f"https://v2.xivapi.com/api/search?sheets=CollectablesShopItem&query=Item={iid}"
                "&fields=CollectablesShopRefine"
            )
            if q.get("results"):
                ref = q["results"][0]["fields"]["CollectablesShopRefine"]["fields"]
                collectable_thresholds[iid] = {
                    "low_collectability": int(ref["LowCollectability"]),
                    "mid_collectability": int(ref["MidCollectability"]),
                    "high_collectability": int(ref["HighCollectability"]),
                }

    # 6. Fetch GarlandTools patch verification for unique item_ids
    garland_patches: dict[int, Any] = {}
    unique_iids = sorted({xivapi_by_rid[rid]["ItemResult"]["row_id"] for rid in rids})
    for iid in unique_iids:
        g = fetch_json(f"https://www.garlandtools.org/db/doc/item/en/3/{iid}.json")
        garland_patches[iid] = g["item"].get("patch")

    # 7. Assemble verified dataset entries + cross-check local vs XIVAPI v2
    built_recipes: list[dict[str, Any]] = []
    snapshot_records: dict[str, Any] = {}

    for spec in CURATED_SPECS:
        rid = spec["recipe_id"]
        xf = xivapi_by_rid[rid]
        lr = local_recipes[rid]

        rlvl_id = int(xf["RecipeLevelTable"]["row_id"])
        rf = xf["RecipeLevelTable"]["fields"]
        lrv = local_rlvls[rlvl_id]

        # Strict cross-verification between XIVAPI v2 and local raphael_catalog.json
        assert lr["recipe_level"] == rlvl_id, f"rlvl mismatch for {rid}"
        assert lr["job_id"] == int(xf["CraftType"]["row_id"]), f"job_id mismatch for {rid}"
        assert lr["item_id"] == int(xf["ItemResult"]["row_id"]), f"item_id mismatch for {rid}"
        assert lr["progress_factor"] == int(xf["DifficultyFactor"]), f"progress_factor mismatch for {rid}"
        assert lr["quality_factor"] == int(xf["QualityFactor"]), f"quality_factor mismatch for {rid}"
        assert lr["durability_factor"] == int(xf["DurabilityFactor"]), f"durability_factor mismatch for {rid}"
        assert lr["is_expert"] == bool(xf["IsExpert"]), f"is_expert mismatch for {rid}"
        assert lr["req_craftsmanship"] == int(xf["RequiredCraftsmanship"]), f"reqC mismatch for {rid}"
        assert lr["req_control"] == int(xf["RequiredControl"]), f"reqCtrl mismatch for {rid}"
        assert lrv["job_level"] == int(rf["ClassJobLevel"]), f"job_level mismatch for rlvl {rlvl_id}"
        assert lrv["max_progress"] == int(rf["Difficulty"]), f"rlvl Difficulty mismatch for {rlvl_id}"
        assert lrv["max_quality"] == int(rf["Quality"]), f"rlvl Quality mismatch for {rlvl_id}"
        assert lrv["max_durability"] == int(rf["Durability"]), f"rlvl Durability mismatch for {rlvl_id}"
        assert lrv["progress_div"] == int(rf["ProgressDivider"]), f"pDiv mismatch for {rlvl_id}"
        assert lrv["quality_div"] == int(rf["QualityDivider"]), f"qDiv mismatch for {rlvl_id}"
        assert lrv["progress_mod"] == int(rf["ProgressModifier"]), f"pMod mismatch for {rlvl_id}"
        assert lrv["quality_mod"] == int(rf["QualityModifier"]), f"qMod mismatch for {rlvl_id}"
        assert lrv["conditions_flag"] == int(rf["ConditionsFlag"]), f"conditions_flag mismatch for {rlvl_id}"

        iid = int(xf["ItemResult"]["row_id"])
        job_id = int(xf["CraftType"]["row_id"])
        job_code = JOB_INDEX_TO_CODE[job_id]
        raw_name_en = xf["ItemResult"]["fields"]["Name"]
        raw_name_zh = names_cn.get(iid, raw_name_en)
        # Verify EN name matches raphael-data too
        if iid in names_en:
            assert names_en[iid] == raw_name_en, f"EN name mismatch for item {iid}: {names_en[iid]} vs {raw_name_en}"
        name_en = spec.get("display_name_en", raw_name_en)
        name_zh = spec.get("display_name_zh", raw_name_zh)

        diff = int(rf["Difficulty"]) * int(xf["DifficultyFactor"]) // 100
        max_qual = int(rf["Quality"]) * int(xf["QualityFactor"]) // 100
        dur = int(rf["Durability"]) * int(xf["DurabilityFactor"]) // 100
        req_qual = int(xf["RequiredQuality"])
        always_collectable = bool(xf["ItemResult"]["fields"]["AlwaysCollectable"])
        is_expert = bool(xf["IsExpert"])
        is_cosmic = bool(lr["is_cosmic"])
        cond_flag = int(rf["ConditionsFlag"])
        class_job_level = int(rf["ClassJobLevel"])

        eff_flag, cond_probs, trans_model, cond_src = resolve_condition_probs(
            dur=dur,
            diff=diff,
            qual=max_qual,
            cond_flag=cond_flag,
            is_expert=is_expert,
            class_job_level=class_job_level,
            rlvl=rlvl_id,
            is_cosmic=is_cosmic,
        )

        # Duty actions (Cosmic Exploration WKSMissionUnit)
        duty_actions: list[dict[str, Any]] = []
        cosmic_mission: dict[str, Any] | None = None
        if rid in r2m:
            mid = r2m[rid]
            mf = wks_by_mid[mid]
            todos = mf.get("MissionToDo", [])
            if todos:
                t0 = todos[0].get("fields", {})
                ta = t0.get("TemporaryAction", {})
                ta_id = int(ta.get("row_id", 0))
                ta_cnt = int(t0.get("TemporaryActionCount", 0))
                if ta_id > 0 and ta_cnt > 0:
                    duty_actions.append(
                        {
                            "action_id": ta_id,
                            "name_en": duty_action_names.get(ta_id, f"Action#{ta_id}"),
                            "name_zh": "宇宙稳手" if ta_id == 46843 else ("材料奇迹" if ta_id == 41269 else f"Action#{ta_id}"),
                            "charges": ta_cnt,
                        }
                    )
                # Cross-check stellar_steady_hand_charges with local catalog
                expected_ssh = ta_cnt if ta_id == 46843 else 0
                assert lr["stellar_steady_hand_charges"] == expected_ssh, (
                    f"SSH charges mismatch for rid={rid}: local={lr['stellar_steady_hand_charges']} vs xivapi={expected_ssh}"
                )
            cosmic_mission = {
                "mission_id": mid,
                "zone": spec.get("cosmic_zone"),
                "name_en": mf["Name"],
                "name_zh": sm_names_cn.get(mid, mf["Name"]),
                "silver_star_requirement": int(mf.get("SilverStarRequirement", 0)),
                "gold_star_requirement": int(mf.get("GoldStarRequirement", 0)),
            }

        # Quality objective: required_quality / min_quality / target_quality / grade_thresholds
        grade_thresholds: dict[str, Any] | None = None
        if req_qual > 0:
            # Hard-threshold recipe (e.g., Waterway, Aetherial Arbor, Water Otter, Cosmic EX+ hard-cap, Ascendant Twine)
            min_quality = req_qual
            target_quality = req_qual
            objective_type = "hard_threshold"
            grade_thresholds = {
                "type": "hard_threshold",
                "min_quality": req_qual,
                "target_quality": req_qual,
                "max_quality": max_qual,
                "fail_if_below_min": True,
                "source": f"XIVAPI v2 Recipe/{rid}.RequiredQuality",
            }
        elif iid in hwd_thresholds:
            ht = hwd_thresholds[iid]
            low_q = ht["low_collectability"] * 10
            mid_q = ht["mid_collectability"] * 10
            high_q = ht["high_collectability"] * 10
            min_quality = low_q
            target_quality = high_q
            objective_type = "collectable_tiers"
            grade_thresholds = {
                "type": "hwd_collectable",
                "collectability_tiers": [ht["low_collectability"], ht["mid_collectability"], ht["high_collectability"]],
                "quality_tiers": [low_q, mid_q, high_q],
                "min_quality": low_q,
                "target_quality": high_q,
                "source": "XIVAPI v2 HWDCrafterSupply/1",
            }
        elif iid in collectable_thresholds:
            ct = collectable_thresholds[iid]
            # When HighCollectability == 0 in EXD (2-tier collectables like Resplendent & Connoisseur's Bookshelf/Marimba),
            # LowCollectability is tier 1 and MidCollectability is top tier.
            if ct["high_collectability"] > 0:
                c_tiers = [ct["low_collectability"], ct["mid_collectability"], ct["high_collectability"]]
            else:
                c_tiers = [ct["low_collectability"], ct["mid_collectability"]]
            q_tiers = [c * 10 for c in c_tiers]
            min_quality = q_tiers[0]
            target_quality = q_tiers[-1]
            objective_type = "collectable_tiers"
            grade_thresholds = {
                "type": "collectables_shop",
                "collectability_tiers": c_tiers,
                "quality_tiers": q_tiers,
                "min_quality": min_quality,
                "target_quality": target_quality,
                "source": f"XIVAPI v2 CollectablesShopItem (Item={iid})",
            }
        elif is_cosmic and always_collectable:
            # Cosmic collectable missions scale reward tiers up to max_quality (100% quality for gold/top tier)
            q1 = int(round(max_qual * 0.50))
            q2 = int(round(max_qual * 0.75))
            min_quality = q1
            target_quality = max_qual
            objective_type = "cosmic_collectable"
            grade_thresholds = {
                "type": "cosmic_collectable",
                "quality_tiers": [q1, q2, max_qual],
                "min_quality": q1,
                "target_quality": max_qual,
                "source": "Cosmic Exploration collectable scoring (full quality = max_quality)",
            }
        else:
            min_quality = 0
            target_quality = max_qual
            objective_type = "hq_max_quality"

        # Verify era_bis profile satisfies RequiredCraftsmanship & RequiredControl
        era_prof = PLAYER_STAT_PROFILES[spec["era_profile"]]
        assert era_prof["craftsmanship"] >= int(xf["RequiredCraftsmanship"]), (
            f"{spec['id']} era_bis cms {era_prof['craftsmanship']} < req {xf['RequiredCraftsmanship']}"
        )
        assert era_prof["control"] >= int(xf["RequiredControl"]), (
            f"{spec['id']} era_bis ctrl {era_prof['control']} < req {xf['RequiredControl']}"
        )

        secret_book = xf.get("SecretRecipeBook", {})
        secret_book_name = secret_book.get("fields", {}).get("Name") if secret_book.get("row_id", 0) > 0 else None

        equivalent_recipes: list[dict[str, Any]] | None = None
        if spec.get("equivalent_recipe_specs"):
            equivalent_recipes = []
            for eq_spec in spec["equivalent_recipe_specs"]:
                eq_rid = int(eq_spec["recipe_id"])
                eq_xf = xivapi_by_rid[eq_rid]
                eq_lr = local_recipes[eq_rid]
                eq_rlvl_id = int(eq_xf["RecipeLevelTable"]["row_id"])
                eq_rf = eq_xf["RecipeLevelTable"]["fields"]
                eq_iid = int(eq_xf["ItemResult"]["row_id"])
                eq_job_id = int(eq_xf["CraftType"]["row_id"])
                eq_job_code = JOB_INDEX_TO_CODE[eq_job_id]
                eq_name_en = eq_xf["ItemResult"]["fields"]["Name"]
                eq_name_zh = names_cn.get(eq_iid, eq_name_en)
                if eq_iid in names_en:
                    assert names_en[eq_iid] == eq_name_en, f"EN name mismatch for equivalent item {eq_iid}"
                eq_diff = int(eq_rf["Difficulty"]) * int(eq_xf["DifficultyFactor"]) // 100
                eq_qual = int(eq_rf["Quality"]) * int(eq_xf["QualityFactor"]) // 100
                eq_dur = int(eq_rf["Durability"]) * int(eq_xf["DurabilityFactor"]) // 100
                # Assert strict numerical identity with the canonical entry
                assert eq_rlvl_id == rlvl_id, f"Equivalent recipe {eq_rid} rlvl mismatch"
                assert eq_diff == diff and eq_qual == max_qual and eq_dur == dur, (
                    f"Equivalent recipe {eq_rid} dimensions mismatch"
                )
                assert int(eq_xf["RequiredQuality"]) == req_qual, f"Equivalent recipe {eq_rid} req_qual mismatch"
                assert int(eq_rf["ConditionsFlag"]) == cond_flag, f"Equivalent recipe {eq_rid} cond_flag mismatch"
                assert bool(eq_xf["IsExpert"]) == is_expert, f"Equivalent recipe {eq_rid} is_expert mismatch"
                assert int(eq_xf["RequiredCraftsmanship"]) == int(xf["RequiredCraftsmanship"])
                assert int(eq_xf["RequiredControl"]) == int(xf["RequiredControl"])
                eq_book = eq_xf.get("SecretRecipeBook", {})
                eq_book_name = eq_book.get("fields", {}).get("Name") if eq_book.get("row_id", 0) > 0 else None
                equivalent_recipes.append(
                    {
                        "legacy_id": eq_spec["legacy_id"],
                        "recipe_id": eq_rid,
                        "item_id": eq_iid,
                        "job": eq_job_code,
                        "job_id": eq_job_id,
                        "job_zh": JOB_CODE_TO_ZH[eq_job_code],
                        "name_zh": eq_name_zh,
                        "name_en": eq_name_en,
                        "secret_recipe_book": eq_book_name,
                        "xivapi_v2": f"https://v2.xivapi.com/api/sheet/Recipe/{eq_rid}",
                        "garlandtools": f"https://www.garlandtools.org/db/doc/item/en/3/{eq_iid}.json",
                    }
                )
                snapshot_records[str(eq_rid)] = {
                    "recipe_id": eq_rid,
                    "item_id": eq_iid,
                    "name_en": eq_name_en,
                    "job_id": eq_job_id,
                    "recipe_level": eq_rlvl_id,
                    "class_job_level": int(eq_rf["ClassJobLevel"]),
                    "stars": int(eq_rf["Stars"]),
                    "rlvl_difficulty": int(eq_rf["Difficulty"]),
                    "rlvl_quality": int(eq_rf["Quality"]),
                    "rlvl_durability": int(eq_rf["Durability"]),
                    "progress_factor": int(eq_xf["DifficultyFactor"]),
                    "quality_factor": int(eq_xf["QualityFactor"]),
                    "durability_factor": int(eq_xf["DurabilityFactor"]),
                    "progress_divider": int(eq_rf["ProgressDivider"]),
                    "quality_divider": int(eq_rf["QualityDivider"]),
                    "progress_modifier": int(eq_rf["ProgressModifier"]),
                    "quality_modifier": int(eq_rf["QualityModifier"]),
                    "conditions_flag": int(eq_rf["ConditionsFlag"]),
                    "required_craftsmanship": int(eq_xf["RequiredCraftsmanship"]),
                    "required_control": int(eq_xf["RequiredControl"]),
                    "required_quality": int(eq_xf["RequiredQuality"]),
                    "can_hq": bool(eq_xf["CanHq"]),
                    "is_expert": bool(eq_xf["IsExpert"]),
                    "is_specialist_required": bool(eq_xf["IsSpecializationRequired"]),
                    "always_collectable": bool(eq_xf["ItemResult"]["fields"]["AlwaysCollectable"]),
                    "garland_patch": str(garland_patches.get(eq_iid)),
                    "duty_actions": duty_actions,
                    "grade_thresholds": grade_thresholds,
                }

        entry = {
            "id": spec["id"],
            "recipe_id": rid,
            "item_id": iid,
            "name_zh": name_zh,
            "name_en": name_en,
            "patch": spec["patch"],
            "expansion": spec["expansion"],
            "category": spec["category"],
            "highlight_zone": spec["highlight_zone"],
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
            "is_cosmic": is_cosmic,
            "always_collectable": always_collectable,
            "conditions_flag": cond_flag,
            "effective_conditions_flag": eff_flag,
            "condition_transition_model": trans_model,
            "condition_probs": cond_probs,
            "condition_probs_source": cond_src,
            "can_hq": bool(xf["CanHq"]),
            "is_specialist_required": bool(xf["IsSpecializationRequired"]),
            "secret_recipe_book": secret_book_name,
            "duty_actions": duty_actions,
            "cosmic_mission": cosmic_mission,
            "stat_profiles": {
                "era_bis": spec["era_profile"],
                "current_lv100": "current_lv100",
            },
            "sources": {
                "xivapi_v2": f"https://v2.xivapi.com/api/sheet/Recipe/{rid}",
                "xivapi_rlvl": f"https://v2.xivapi.com/api/sheet/RecipeLevelTable/{rlvl_id}",
                "garlandtools": f"https://www.garlandtools.org/db/doc/item/en/3/{iid}.json",
                "garlandtools_patch": str(garland_patches.get(iid)),
                "patch_note": spec.get("patch_note"),
                "local_catalog": "solvers/craftzero/repo/data/raphael_catalog.json",
                "local_raphael_data": "solvers/raphael-rs/repo/raphael-data/data/recipes.rs",
            },
        }
        if equivalent_recipes is not None:
            entry["equivalent_recipes"] = equivalent_recipes
        if spec.get("notes"):
            entry["notes"] = spec["notes"]
        built_recipes.append(entry)

        snapshot_records[str(rid)] = {
            "recipe_id": rid,
            "item_id": iid,
            "name_en": raw_name_en,
            "job_id": job_id,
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
            "can_hq": bool(xf["CanHq"]),
            "is_expert": is_expert,
            "is_specialist_required": bool(xf["IsSpecializationRequired"]),
            "always_collectable": always_collectable,
            "garland_patch": str(garland_patches.get(iid)),
            "duty_actions": duty_actions,
            "grade_thresholds": grade_thresholds,
        }

    # Verify strict patch monotonicity
    for i in range(1, len(built_recipes)):
        p_prev = patch_sort_key(built_recipes[i - 1]["patch"])
        p_curr = patch_sort_key(built_recipes[i]["patch"])
        assert p_prev <= p_curr, (
            f"Non-monotonic patch order at index {i}: {built_recipes[i-1]['id']} ({built_recipes[i-1]['patch']}) "
            f"> {built_recipes[i]['id']} ({built_recipes[i]['patch']})"
        )

    # Generate 200 deterministic PRNG seeds (splitmix64 from master_seed=20260755)
    master_seed = 20260755
    episode_seeds = [splitmix64((master_seed << 32) ^ ep) for ep in range(200)]

    # Highlight zones metadata (for benchmark plotting)
    highlight_zones = [
        {
            "name": "5.x 天穹街高难",
            "expansion": "5.x",
            "patches": ["5.21", "5.31", "5.41"],
            "description": "伊修加德重建（Firmament）Phase 2/3/4 专家高难配方，首次引入高难球色与分档收藏品机制。",
            "recipe_ids": [r["id"] for r in built_recipes if r["highlight_zone"] == "5.x 天穹街高难"],
        },
        {
            "name": "5.51 辉煌工具高难",
            "expansion": "5.x",
            "patches": ["5.51"],
            "description": "5.51 辉煌工具（Resplendent Tools）A/B/C 三阶段专家高难，引入大进展/长持续与高分段门槛。",
            "recipe_ids": [r["id"] for r in built_recipes if r["highlight_zone"] == "5.51 辉煌工具高难"],
        },
        {
            "name": "6.x 莫雯/辉煌工具与水城高难",
            "expansion": "6.x",
            "patches": ["6.3", "6.35", "6.45", "6.5", "6.51"],
            "description": "6.x 莫雯/卓越工具（Splendorous Tools）与无人岛/獭獭喷泉/魔法树（含 5★ 硬品质门槛）高难体系，引入好兆头（GoodOmen）。",
            "recipe_ids": [r["id"] for r in built_recipes if r["highlight_zone"] == "6.x 莫雯/辉煌工具与水城高难"],
        },
        {
            "name": "7.x 宇宙探索（Cosmic Exploration）",
            "expansion": "7.x",
            "patches": ["7.21", "7.31", "7.41", "7.51"],
            "description": "7.21 憧憬湾 / 7.31 法恩娜 / 7.41 俄匊斯 / 7.51 奥克塞西亚四星球宇宙探索配方，覆盖 20–80 耐久、多种高难球色池（含 Robust 强结实）与宇宙任务技能（材料奇迹 / 宇宙稳手 1–4 次）。",
            "recipe_ids": [r["id"] for r in built_recipes if r["highlight_zone"] == "7.x 宇宙探索（Cosmic Exploration）"],
        },
        {
            "name": "7.x 损毁的水道高难",
            "expansion": "7.x",
            "patches": ["7.55"],
            "description": "7.55 100级5星高难（rLvl=776, ConditionsFlag=1523 含可观测 Robust 强韧球、Robust->Sturdy 100% 确定转移、无好兆头），RequiredQuality=31500/31520 满品必成、不满品炸锅。",
            "recipe_ids": [r["id"] for r in built_recipes if r["highlight_zone"] == "7.x 损毁的水道高难"],
        },
    ]

    dataset = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "game_version_span": "2.0 (ARR) -> 7.55 (DT)",
        "recipe_count": len(built_recipes),
        "data_sources": {
            "primary_exd_api": "https://v2.xivapi.com/api/sheet/Recipe",
            "xivapi_version": xivapi_version,
            "xivapi_schema": xivapi_schema,
            "patch_metadata_api": "https://www.garlandtools.org/db/doc/item/en/3/<item_id>.json",
            "local_raphael_data": "solvers/raphael-rs/repo/raphael-data/data (recipes.rs, rlvls.rs, items.rs, item_names_{cn,en}.rs, stellar_missions.rs)",
            "local_craftzero_catalog": "solvers/craftzero/repo/data/raphael_catalog.json",
            "condition_probabilities": {
                "expert_community_table": "r/ffxiv 'The precise odds of expert recipe conditions' (gid=1704064263 via CraftZero datagen/src/craftzero/sim/conditions.py)",
                "standard_6x_7x_and_waterway_755_live": (
                    "icexiv-craft crates/craft-sim/src/sim.rs CalibratedOrbModel::cn_live_755 "
                    "(Lv90-100 6.x/7.x standard 86/12/2% and 7.55 Waterway flag=1523 fresh-draw Bayesian shrinkage for 11-state observable Robust; "
                    "raw CN 7.55 capture logs are external to this repo, so main results are paired with "
                    "--suite community / --orb-model-override community sensitivity controls to verify ranking stability)"
                ),
            },
        },
        "condition_bit_definitions": {
            str(bit): {"mask": 1 << bit, "name": name} for bit, name in CONDITION_BITS
        },
        "condition_transition_rules": {
            "standard_markov": "Normal draws from {Normal, Good, Excellent}; Good -> Normal (100%); Excellent -> Poor (100%); Poor -> Normal (100%). Note: when player_level >= 63 on Lv50-60 recipes (e.g. current_lv100 profile), Quality Assurance trait raises Good odds to 25% (or 12% for rlvl>=560).",
            "expert_markov": "Fresh step draws from condition_probs; GoodOmen -> Good (100%) and Robust -> Sturdy (100%) on next step; Robust halves current-step durability cost identically to Sturdy; no Poor state.",
        },
        "seed_protocol": {
            "version": 2,
            "scheme": "sha256_domain_separated_v2",
            "prng": "splitmix64",
            "master_seed": master_seed,
            "default_env_salt": 5279139433698186802,
            "default_env_salt_hex": "0x4943455849565632",
            "episodes_per_recipe": 200,
            "standard_episodes_normal": 30,
            "standard_episodes_expert": 50,
            "waterway_high_precision_episodes": 200,
            "fast_smoke_episodes": 100,
            "per_recipe_seed_formula": "splitmix64_mix(episode_seeds[ep] ^ (recipe_id * 0x9E3779B97F4A7C15 & 0xFFFFFFFFFFFFFFFF)) (SplitMix64::mix has no leading +0x9E3779B97F4A7C15 addition; if recipe_id == 0, uses fnv1a_64(case_id_utf8))",
            "domain_separation_v2": {
                "env_rng": "u64::from_le_bytes(sha256(b'bench-runner-env-v2:' || env_salt_le || dataset_seed_le || case_id_utf8 || ep_idx_le)[0..8]); never sent to adapters.",
                "solver_seed": "u64::from_le_bytes(sha256(b'bench-solver-rng-v2:' || env_salt_le || dataset_seed_le || case_id_utf8 || ep_idx_le)[0..8]); uses the same env_salt_le and case_id_utf8 under a distinct domain tag, sent as episode_start.episode_seed.",
                "paired_fairness": "Default fixed salt 0x4943455849565632 (ASCII 'ICEXIVV2') is public so all solvers face identical reproducible paired streams; it provides protocol-level stream separation against accidental coupling, not adversarial secrecy. Use --random-env-salt (or a private --env-salt) for blind evaluation.",
            },
            "episode_seeds": episode_seeds,
        },
        "highlight_zones": highlight_zones,
        "player_stat_profiles": PLAYER_STAT_PROFILES,
        "recipes": built_recipes,
    }

    out_dataset = DATASET_DIR / "recipes_2x_to_7x.json"
    out_dataset.write_text(json.dumps(dataset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out_snapshot = DATASET_DIR / "sources_snapshot.json"
    snapshot_payload = {
        "captured_at_utc": dataset["generated_at_utc"],
        "xivapi_version": xivapi_version,
        "xivapi_schema": xivapi_schema,
        "records": snapshot_records,
    }
    out_snapshot.write_text(json.dumps(snapshot_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"Wrote {len(built_recipes)} verified recipes to {out_dataset}")
    print(f"Wrote verification snapshot to {out_snapshot}")


if __name__ == "__main__":
    main()
