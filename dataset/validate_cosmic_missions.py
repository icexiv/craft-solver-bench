#!/usr/bin/env python3
"""Offline validator for dataset/cosmic_missions_7x.json (Python standard library only).

Verifies:
  1. Structural completeness of dataset, missions, embedded recipes, timing models, and seed protocol.
  2. Exact offline parity with dataset/cosmic_sources_snapshot.json (and optional local raphael_catalog.json / raphael-data).
  3. Closed-loop ingredient/output/deliverable topology for sequential chains and repeatable missions.
  4. Non-negative/valid supply quantities, duty action charges, and time limits.
  5. Three gear profile tiers (era_bis, current_lv100_175tool, era_bis_bare) stat arithmetic,
     splendorous_good_bonus flags, and RequiredCraftsmanship/RequiredControl compliance for all recipes.
  6. conditions_flag and condition_probs normalization and bitmask coverage.
  7. Strict prohibition of any fitted quality-to-score or star-conversion curves/formulas.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

BENCH_ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DATASET_DIR = BENCH_ROOT / "dataset"
DATASET_PATH = DATASET_DIR / "cosmic_missions_7x.json"
SNAPSHOT_PATH = DATASET_DIR / "cosmic_sources_snapshot.json"
GEAR_COMPONENTS_PATH = DATASET_DIR / "gear_components_7x.json"
RECIPES_SINGLE_PATH = DATASET_DIR / "recipes_2x_to_7x.json"
CRAFTZERO_CATALOG = BENCH_ROOT / "solvers/craftzero/repo/data/raphael_catalog.json"
RAPHAEL_DATA_DIR = BENCH_ROOT / "solvers/raphael-rs/repo/raphael-data/data"

CONDITION_NAME_TO_BIT = {
    "Normal": 0,
    "Good": 1,
    "Excellent": 2,
    "Poor": 3,
    "Centered": 4,
    "Sturdy": 5,
    "Pliant": 6,
    "Malleable": 7,
    "Primed": 8,
    "GoodOmen": 9,
    "Robust": 10,
}

VALID_CATEGORIES = {"sequential_chain", "limited_multi", "timed_3stage"}
VALID_MISSION_TYPES = {"fixed_chain", "fixed_multi", "limited_multi_score", "score_timed_3stage"}
VALID_BASE_COMPLETION_MODES = {"fixed_deliverables", "bronze_score_threshold", "timed_3stage"}
VALID_ITEM_EVAL_KINDS = {
    "expert_reqq_intermediate",
    "expert_reqq_final",
    "normal_hq_intermediate",
    "normal_hq_final",
    "collectable_final",
}
ORTHOGONAL_16_TIERS = (
    "unm_no_ns_150",
    "unm_no_ns_175",
    "unm_no_sp_150",
    "unm_no_sp_175",
    "unm_fp_ns_150",
    "unm_fp_ns_175",
    "unm_fp_sp_150",
    "unm_fp_sp_175",
    "pen_no_ns_150",
    "pen_no_ns_175",
    "pen_no_sp_150",
    "pen_no_sp_175",
    "pen_fp_ns_150",
    "pen_fp_ns_175",
    "pen_fp_sp_150",
    "pen_fp_sp_175",
)
LEGACY_PROFILE_ALIASES = {
    "era_bis_bare": "pen_no_ns_150",
    "era_bis": "pen_fp_ns_150",
    "current_lv100_175tool": "pen_fp_ns_175",
}
REQUIRED_PROFILE_TIERS = ORTHOGONAL_16_TIERS + tuple(LEGACY_PROFILE_ALIASES.keys())

FORBIDDEN_SCORE_FIT_KEYS = {
    "score_curve",
    "quality_to_score",
    "points_per_hq",
    "star_formula",
    "score_slope",
    "score_intercept",
    "fitted_score",
    "score_fit",
    "bronze_quality_estimate",
    "silver_quality_estimate",
    "gold_quality_estimate",
}

REQUIRED_MISSION_FIELDS = [
    "id",
    "mission_id",
    "name_zh",
    "name_en",
    "planet",
    "planet_en",
    "patch",
    "expansion",
    "job",
    "job_id",
    "category",
    "mission_type",
    "level_group",
    "time_limit_sec",
    "bronze_score",
    "silver_score",
    "gold_score",
    "base_completion_mode",
    "mastery_proficiency_coeff",
    "stages",
    "duty_action",
    "supply_items",
    "recipes",
    "deliverables",
    "exd_score_metadata",
    "stat_profiles",
    "sources",
]

REQUIRED_RECIPE_FIELDS = [
    "role",
    "id",
    "recipe_id",
    "item_id",
    "amount_result",
    "ingredients",
    "name_zh",
    "name_en",
    "patch",
    "job",
    "job_id",
    "recipe_level",
    "rlvl",
    "class_job_level",
    "stars",
    "difficulty",
    "max_progress",
    "max_quality",
    "required_quality",
    "min_quality",
    "target_quality",
    "objective_type",
    "durability",
    "progress_divider",
    "quality_divider",
    "progress_modifier",
    "quality_modifier",
    "required_craftsmanship",
    "required_control",
    "is_expert",
    "is_cosmic",
    "always_collectable",
    "can_hq",
    "eval_in_mission",
    "item_eval_kind",
    "refin_thresholds",
    "conditions_flag",
    "effective_conditions_flag",
    "condition_transition_model",
    "condition_probs",
]


def splitmix64(x: int) -> int:
    z = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF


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


def scan_forbidden_keys(obj: Any, path: str, errors: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = k.lower()
            if kl in FORBIDDEN_SCORE_FIT_KEYS:
                errors.append(f"Forbidden score-fitting key '{k}' found at {path}")
            scan_forbidden_keys(v, f"{path}.{k}", errors)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            scan_forbidden_keys(item, f"{path}[{i}]", errors)


def main() -> int:
    errors: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    if not DATASET_PATH.exists():
        print(f"ERROR: Missing dataset file: {DATASET_PATH}", file=sys.stderr)
        return 1
    if not SNAPSHOT_PATH.exists():
        print(f"ERROR: Missing snapshot file: {SNAPSHOT_PATH}", file=sys.stderr)
        return 1
    if not GEAR_COMPONENTS_PATH.exists():
        print(f"ERROR: Missing gear components file: {GEAR_COMPONENTS_PATH}", file=sys.stderr)
        return 1

    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    gear_cfg = json.loads(GEAR_COMPONENTS_PATH.read_text(encoding="utf-8"))
    snap_missions = snapshot.get("missions", {})
    snap_recipes = snapshot.get("recipes", {})
    snap_gear = snapshot.get("gear_components_snapshot", {})

    single_profiles: dict[str, Any] = {}
    if RECIPES_SINGLE_PATH.is_file():
        single_profiles = json.loads(RECIPES_SINGLE_PATH.read_text(encoding="utf-8")).get("player_stat_profiles", {})

    has_local_catalog = CRAFTZERO_CATALOG.is_file()
    if has_local_catalog:
        catalog = json.loads(CRAFTZERO_CATALOG.read_text(encoding="utf-8"))
        local_rlvls = catalog["rlvls"]
        local_recipes = {r["recipe_id"]: r for r in catalog["recipes"]}
    else:
        local_rlvls = {}
        local_recipes = {}

    item_names_en = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_en.rs") if (RAPHAEL_DATA_DIR / "item_names_en.rs").is_file() else {}
    item_names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "item_names_cn.rs") if (RAPHAEL_DATA_DIR / "item_names_cn.rs").is_file() else {}
    sm_names_cn = parse_rust_names(RAPHAEL_DATA_DIR / "stellar_mission_names_cn.rs") if (RAPHAEL_DATA_DIR / "stellar_mission_names_cn.rs").is_file() else {}

    # 0. Forbidden fitted score keys check
    scan_forbidden_keys(dataset, "$", errors)

    missions = dataset.get("missions", [])
    profiles = dataset.get("player_stat_profiles", {})
    timing_models = dataset.get("timing_models", {})
    seed_proto = dataset.get("seed_protocol", {})

    # 1. Top-level checks
    check(dataset.get("schema_version") == "2.0.0", f"unexpected schema_version: {dataset.get('schema_version')}")
    check(dataset.get("mission_count") == len(missions), "mission_count mismatch")
    check(len(missions) == 10, f"Expected 10 curated cosmic missions, got {len(missions)}")
    total_embedded_recipes = sum(len(m.get("recipes", [])) for m in missions)
    check(dataset.get("recipe_count") == total_embedded_recipes, "recipe_count mismatch")
    check(total_embedded_recipes == 14, f"Expected 14 embedded recipes across 10 missions, got {total_embedded_recipes}")

    # 2. Timing models check
    expected_timing = {
        "standard_live": (2.2, 3.2, 5.0),
        "ideal_gcd": (2.0, 3.0, 3.0),
    }
    for tname, (eb, ea, eo) in expected_timing.items():
        tm = timing_models.get(tname)
        check(isinstance(tm, dict), f"Missing timing model '{tname}'")
        if isinstance(tm, dict):
            check(math.isclose(float(tm.get("buff_sec", -1)), eb, abs_tol=1e-9), f"{tname}: buff_sec mismatch")
            check(math.isclose(float(tm.get("action_sec", -1)), ea, abs_tol=1e-9), f"{tname}: action_sec mismatch")
            check(math.isclose(float(tm.get("craft_overhead_sec", -1)), eo, abs_tol=1e-9), f"{tname}: craft_overhead_sec mismatch")

    # 3. Seed protocol check
    check(seed_proto.get("version") == 2, "seed_protocol.version must be 2")
    check(seed_proto.get("scheme") == "sha256_domain_separated_v2", "unexpected seed scheme")
    check(seed_proto.get("domain_env") == "mission-runner-env-v2:", "unexpected domain_env")
    check(seed_proto.get("domain_solver") == "mission-solver-rng-v2:", "unexpected domain_solver")
    check(seed_proto.get("domain_hq_roll") == "mission-hq-roll-v2:", "unexpected domain_hq_roll")
    master_seed = seed_proto.get("master_seed")
    ep_seeds = seed_proto.get("episode_seeds", [])
    check(isinstance(master_seed, int), "master_seed must be int")
    check(len(ep_seeds) == seed_proto.get("episodes_per_mission"), "episode_seeds length mismatch")
    check(len(ep_seeds) >= 100, f"Expected >= 100 episode seeds, got {len(ep_seeds)}")
    check(len(set(ep_seeds)) == len(ep_seeds), "duplicate episode_seeds")
    if isinstance(master_seed, int):
        for ep, s in enumerate(ep_seeds):
            if s != splitmix64((master_seed << 32) ^ ep):
                errors.append(f"Seed mismatch at ep={ep}")
                break

    # 4. Player stat profiles check (16 orthogonal logical tiers x 2 eras = 32 concrete profiles + 3 legacy aliases)
    profile_meta = dataset.get("profile_meta", {})
    profile_aliases = dataset.get("profile_aliases", {})
    check(set(profile_meta.keys()) == set(ORTHOGONAL_16_TIERS), f"Unexpected profile_meta keys: {sorted(profile_meta.keys())}")
    check(profile_aliases == LEGACY_PROFILE_ALIASES, f"Unexpected profile_aliases: {profile_aliases}")
    check(isinstance(snap_gear, dict) and snap_gear.get("legacy_aliases") == LEGACY_PROFILE_ALIASES, "cosmic_sources_snapshot.json missing/mismatched gear_components_snapshot")

    # Verify gear_components_7x.json EXD base sums
    base_char = gear_cfg["base_character"]
    for bkey, binfo in gear_cfg["gear_bases"].items():
        sc = int(base_char["craftsmanship"]) + sum(int(p["hq"][0]) for p in binfo["pieces"])
        sk = int(base_char["control"]) + sum(int(p["hq"][1]) for p in binfo["pieces"])
        scp = int(base_char["cp"]) + sum(int(p["hq"][2]) for p in binfo["pieces"])
        exd = binfo["exd_hq_stats"]
        check(
            (sc, sk, scp) == (int(exd["craftsmanship"]), int(exd["control"]), int(exd["cp"])),
            f"gear_base {bkey}: piece sum {(sc, sk, scp)} != exd_hq_stats {exd}",
        )
        if bkey in snap_gear.get("gear_bases", {}):
            check(
                snap_gear["gear_bases"][bkey]["exd_hq_stats"] == exd,
                f"gear_base {bkey}: snapshot exd_hq_stats mismatch",
            )

    expected_profile_keys = {
        f"{pfx}_{tier}" for pfx in ("e71", "e73") for tier in ORTHOGONAL_16_TIERS
    }
    check(set(profiles.keys()) == expected_profile_keys, f"Unexpected profile keys count={len(profiles)}: missing={sorted(expected_profile_keys - set(profiles.keys()))}, extra={sorted(set(profiles.keys()) - expected_profile_keys)}")

    for era_key, edef in gear_cfg["era_defaults"].items():
        pfx = edef["prefix"]
        binfo = gear_cfg["gear_bases"][edef["base"]]
        for tier in ORTHOGONAL_16_TIERS:
            pname = f"{pfx}_{tier}"
            prof = profiles.get(pname)
            if not isinstance(prof, dict):
                continue
            pm = profile_meta.get(tier, {})
            melded = bool(pm.get("melded"))
            food_potion = bool(pm.get("food_potion"))
            specialist = bool(pm.get("specialist"))
            tool_175 = bool(pm.get("tool_175"))

            check(prof.get("level") == 100, f"Profile {pname}: expected level 100")
            check(prof.get("manipulation") is True, f"Profile {pname}: expected manipulation=True")
            check(prof.get("specialist") is specialist, f"Profile {pname}: specialist mismatch")
            check(prof.get("splendorous_good_bonus") is tool_175, f"Profile {pname}: splendorous_good_bonus mismatch")
            check(prof.get("profile_meta") == {
                "melded": melded,
                "food_potion": food_potion,
                "specialist": specialist,
                "tool_175": tool_175,
            }, f"Profile {pname}: profile_meta mismatch")

            meld_key = edef["pentameld"] if melded else "none"
            meld_d = gear_cfg["meld_overlays"][meld_key]["delta"]
            spec_d = gear_cfg["specialist_overlays"]["true" if specialist else "false"]["delta"]
            exp_pre = {
                "craftsmanship": int(binfo["exd_hq_stats"]["craftsmanship"]) + int(meld_d[0]) + int(spec_d[0]),
                "control": int(binfo["exd_hq_stats"]["control"]) + int(meld_d[1]) + int(spec_d[1]),
                "cp": int(binfo["exd_hq_stats"]["cp"]) + int(meld_d[2]) + int(spec_d[2]),
            }
            check(prof.get("bare_stats") == exp_pre, f"Profile {pname}: bare_stats {prof.get('bare_stats')} != {exp_pre}")

            # Recompute exact ItemFood formula min(floor(pre * pct / 100), cap)
            meal_item = gear_cfg["consumables"]["meals"][edef["meal"]] if food_potion else gear_cfg["consumables"]["meals"]["none"]
            pot_item = gear_cfg["consumables"]["potions"][edef["potion"]] if food_potion else gear_cfg["consumables"]["potions"]["none"]
            add = {"craftsmanship": 0, "control": 0, "cp": 0}
            for item in (meal_item, pot_item):
                for rule in item.get("rules", []):
                    st = rule["stat"]
                    add[st] += min((exp_pre[st] * int(rule["pct"])) // 100, int(rule["cap"]))
            for st in ("craftsmanship", "control", "cp"):
                exp_final = exp_pre[st] + add[st]
                check(int(prof.get(st, -1)) == exp_final, f"Profile {pname} {st}={prof.get(st)} != EXD formula {exp_final}")

            consumables = prof.get("consumables") or {}
            if not food_potion:
                check(consumables.get("meal") is None and consumables.get("potion") is None, f"Profile {pname}: no-consumable tier must have null meal & potion")
            else:
                check(consumables.get("meal") is not None and consumables.get("potion") is not None, f"Profile {pname}: fp tier must have non-null meal & potion")

    # Cross-check exact historical continuity with recipes_2x_to_7x.json
    if "era_bis_7_1" in single_profiles:
        ref71 = single_profiles["era_bis_7_1"]
        for st in ("craftsmanship", "control", "cp"):
            check(profiles["e71_pen_no_ns_150"][st] == int(ref71["bare_stats"][st]), f"e71_pen_no_ns_150 {st} diverges from era_bis_7_1 bare_stats")
            check(profiles["e71_pen_fp_ns_150"][st] == int(ref71[st]), f"e71_pen_fp_ns_150 {st} diverges from era_bis_7_1")
    if "era_bis_7_3" in single_profiles:
        ref73 = single_profiles["era_bis_7_3"]
        for st in ("craftsmanship", "control", "cp"):
            check(profiles["e73_pen_no_ns_150"][st] == int(ref73["bare_stats"][st]), f"e73_pen_no_ns_150 {st} diverges from era_bis_7_3 bare_stats")
            check(profiles["e73_pen_fp_ns_150"][st] == int(ref73[st]), f"e73_pen_fp_ns_150 {st} diverges from era_bis_7_3")

    # 5. Per-mission & per-recipe checks
    seen_mission_ids: set[str] = set()
    seen_mid_nums: set[int] = set()
    seen_rids: set[int] = set()
    cat_counts: Counter[str] = Counter()

    for idx, m in enumerate(missions):
        mlabel = m.get("id", f"<idx:{idx}>")
        for f in REQUIRED_MISSION_FIELDS:
            check(f in m, f"{mlabel}: missing required field '{f}'")

        check(m["id"] not in seen_mission_ids, f"Duplicate mission id: {m['id']}")
        seen_mission_ids.add(m["id"])
        mid = m["mission_id"]
        check(isinstance(mid, int) and mid not in seen_mid_nums, f"Duplicate/invalid mission_id: {mid}")
        seen_mid_nums.add(mid)

        check(m["category"] in VALID_CATEGORIES, f"{mlabel}: invalid category {m['category']}")
        check(m["mission_type"] in VALID_MISSION_TYPES, f"{mlabel}: invalid mission_type {m['mission_type']}")
        cat_counts[m["category"]] += 1

        # Time limit, supply items, duty action, EXD scoring & stage recovery
        tlim = m["time_limit_sec"]
        check(isinstance(tlim, int) and tlim >= 0, f"{mlabel}: invalid time_limit_sec {tlim}")
        bcm = m.get("base_completion_mode")
        check(bcm in VALID_BASE_COMPLETION_MODES, f"{mlabel}: invalid base_completion_mode {bcm}")
        if m["mission_type"] == "score_timed_3stage":
            check(tlim > 0, f"{mlabel}: score_timed_3stage must have time_limit_sec > 0")
            check(bcm == "timed_3stage", f"{mlabel}: score_timed_3stage must have base_completion_mode='timed_3stage'")
            coeff = m.get("mastery_proficiency_coeff")
            check(isinstance(coeff, int) and coeff > 0, f"{mlabel}: mastery_proficiency_coeff must be positive int")
            stages = m.get("stages", [])
            check(isinstance(stages, list) and len(stages) == 3, f"{mlabel}: timed_3stage must have 3 stages")
            if isinstance(stages, list) and len(stages) == 3:
                check([s.get("stage") for s in stages] == [0, 1, 2], f"{mlabel}: stage indices must be [0, 1, 2]")
                check([s.get("multiplier_pct") for s in stages] == [100, 150, 200], f"{mlabel}: multipliers must be [100, 150, 200]")
                check(
                    isinstance(stages[0].get("threshold"), int) and stages[0]["threshold"] > 0,
                    f"{mlabel}: stage 0 threshold must be positive int",
                )
                check(
                    isinstance(stages[1].get("threshold"), int) and stages[1]["threshold"] > stages[0]["threshold"],
                    f"{mlabel}: stage 1 threshold must exceed stage 0",
                )
                check(stages[2].get("threshold") is None, f"{mlabel}: stage 2 threshold must be null")
                for si in (0, 1):
                    check(
                        isinstance(stages[si].get("recover_time_sec"), int) and stages[si]["recover_time_sec"] > 0,
                        f"{mlabel}: stage {si} recover_time_sec must be > 0",
                    )
                    check(
                        isinstance(stages[si].get("recover_charges"), int) and stages[si]["recover_charges"] > 0,
                        f"{mlabel}: stage {si} recover_charges must be > 0",
                    )
                check(stages[2].get("recover_time_sec") == 0, f"{mlabel}: stage 2 recover_time_sec must be 0")
                check(stages[2].get("recover_charges") == 0, f"{mlabel}: stage 2 recover_charges must be 0")
        else:
            expected_bcm = "bronze_score_threshold" if m["mission_type"] == "limited_multi_score" else "fixed_deliverables"
            check(bcm == expected_bcm, f"{mlabel}: base_completion_mode={bcm} != {expected_bcm}")
            bs, ss, gs = m.get("bronze_score"), m.get("silver_score"), m.get("gold_score")
            check(
                isinstance(bs, int) and isinstance(ss, int) and isinstance(gs, int),
                f"{mlabel}: bronze/silver/gold scores must be ints",
            )
            if isinstance(bs, int) and isinstance(ss, int) and isinstance(gs, int):
                check(0 <= bs <= ss <= gs and gs > 0, f"{mlabel}: invalid rank score ordering ({bs}, {ss}, {gs})")
            check(m.get("mastery_proficiency_coeff") is None, f"{mlabel}: standard mission mastery_proficiency_coeff must be null")
            check(m.get("stages") == [], f"{mlabel}: standard mission stages must be empty list")

        da = m["duty_action"]
        check(da.get("action") in ("stellar_steady_hand", "material_miracle"), f"{mlabel}: invalid duty_action.action")
        check(isinstance(da.get("total_charges"), int) and da["total_charges"] > 0, f"{mlabel}: duty_action.total_charges must be > 0")

        sup_map: dict[int, int] = {}
        for s in m["supply_items"]:
            siid = s.get("item_id")
            sqty = s.get("initial_qty")
            check(isinstance(siid, int) and siid > 0, f"{mlabel}: invalid supply item_id {siid}")
            check(isinstance(sqty, int) and sqty > 0, f"{mlabel}: supply initial_qty must be > 0")
            if isinstance(siid, int) and isinstance(sqty, int):
                sup_map[siid] = sup_map.get(siid, 0) + sqty
        check(len(sup_map) >= 1, f"{mlabel}: empty supply_items")

        # Snapshot check for mission
        msnap = snap_missions.get(str(mid))
        check(msnap is not None, f"{mlabel}: mission {mid} missing from cosmic_sources_snapshot.json")
        if msnap is not None:
            check(m["name_en"] == msnap["name_en"], f"{mlabel}: name_en mismatch vs snapshot")
            check(m["time_limit_sec"] == msnap["time_limit_sec"], f"{mlabel}: time_limit_sec mismatch vs snapshot")
            check(m["level_group"] == msnap["level_group"], f"{mlabel}: level_group mismatch vs snapshot")
            check(da["action_id"] == msnap["duty_action_id"], f"{mlabel}: duty_action_id mismatch vs snapshot")
            check(da["total_charges"] == msnap["duty_action_charges"], f"{mlabel}: duty_action_charges mismatch vs snapshot")
            exd_meta = m["exd_score_metadata"]
            check(exd_meta["todo_mode"] == msnap["todo_mode"], f"{mlabel}: todo_mode mismatch vs snapshot")
            check(exd_meta["silver_star_requirement"] == msnap["silver_star_requirement"], f"{mlabel}: silver req mismatch")
            check(exd_meta["gold_star_requirement"] == msnap["gold_star_requirement"], f"{mlabel}: gold req mismatch")
            check(exd_meta["stage_score_thresholds"] == msnap["stage_score_thresholds"], f"{mlabel}: stage scores mismatch")
            check(m["bronze_score"] == msnap["bronze_score"], f"{mlabel}: bronze_score mismatch vs snapshot")
            check(m["silver_score"] == msnap["silver_score"], f"{mlabel}: silver_score mismatch vs snapshot")
            check(m["gold_score"] == msnap["gold_score"], f"{mlabel}: gold_score mismatch vs snapshot")
            check(m["base_completion_mode"] == msnap["base_completion_mode"], f"{mlabel}: base_completion_mode mismatch vs snapshot")
            check(m["mastery_proficiency_coeff"] == msnap["mastery_proficiency_coeff"], f"{mlabel}: mastery_proficiency_coeff mismatch vs snapshot")
            check(m["stages"] == msnap["stages"], f"{mlabel}: stages mismatch vs snapshot")
            check([r["recipe_id"] for r in m["recipes"]] == msnap["recipe_ids"], f"{mlabel}: recipe_ids mismatch vs snapshot")
            snap_sup = {(s["item_id"], s["initial_qty"]) for s in msnap["supply_items"]}
            cur_sup = {(s["item_id"], s["initial_qty"]) for s in m["supply_items"]}
            check(cur_sup == snap_sup, f"{mlabel}: supply_items mismatch vs snapshot")
        if mid in sm_names_cn:
            check(m["name_zh"] == sm_names_cn[mid], f"{mlabel}: name_zh mismatch vs raphael-data")

        # Profile mapping check (16 orthogonal tiers + 3 exact legacy aliases)
        sp = m["stat_profiles"]
        for tier in REQUIRED_PROFILE_TIERS:
            pkey = sp.get(tier)
            check(pkey in profiles, f"{mlabel}: missing stat_profile tier '{tier}' -> '{pkey}'")
        for alias, canonical in LEGACY_PROFILE_ALIASES.items():
            check(
                sp.get(alias) == sp.get(canonical),
                f"{mlabel}: alias '{alias}' ({sp.get(alias)}) != canonical '{canonical}' ({sp.get(canonical)})",
            )

        # Embedded recipes check
        recs = m["recipes"]
        for r in recs:
            rlabel = f"{mlabel}/r{r.get('recipe_id')}"
            for rf in REQUIRED_RECIPE_FIELDS:
                check(rf in r, f"{rlabel}: missing field '{rf}'")

            rid = r["recipe_id"]
            check(isinstance(rid, int) and rid not in seen_rids, f"{rlabel}: duplicate/invalid recipe_id")
            seen_rids.add(rid)
            check(r["recipe_level"] == r["rlvl"], f"{rlabel}: recipe_level != rlvl")
            check(r["difficulty"] == r["max_progress"], f"{rlabel}: difficulty != max_progress")
            check(r["difficulty"] > 0 and r["max_quality"] > 0 and r["durability"] > 0, f"{rlabel}: non-positive dimensions")
            check(r["amount_result"] >= 1, f"{rlabel}: amount_result must be >= 1")
            check(len(r["ingredients"]) >= 1, f"{rlabel}: missing ingredients")
            check(0 <= r["min_quality"] <= r["target_quality"] <= r["max_quality"], f"{rlabel}: invalid quality bounds")
            if r["required_quality"] > 0:
                check(r["min_quality"] == r["required_quality"], f"{rlabel}: min_quality != required_quality")

            # Official CN 7.55 per-recipe evaluation metadata check
            check(r.get("eval_in_mission") is True, f"{rlabel}: eval_in_mission must be True for curated missions")
            ekind = r.get("item_eval_kind")
            check(ekind in VALID_ITEM_EVAL_KINDS, f"{rlabel}: invalid item_eval_kind {ekind}")
            refin = r.get("refin_thresholds")
            if ekind == "collectable_final":
                check(r["always_collectable"] is True, f"{rlabel}: collectable_final requires always_collectable=True")
                check(
                    isinstance(refin, list)
                    and len(refin) == 3
                    and all(isinstance(x, int) for x in refin)
                    and 0 < refin[0] < refin[1] < refin[2] < 100,
                    f"{rlabel}: invalid refin_thresholds {refin}",
                )
                if isinstance(refin, list) and len(refin) == 3 and isinstance(refin[2], int) and refin[2] < 100:
                    check(
                        300 % (100 - refin[2]) == 0,
                        f"{rlabel}: (100 - refin[2])={100 - refin[2]} must divide 300 evenly",
                    )
                    # Verify H1 fix: collectable grade_thresholds aligned to [low*10, high*10, max_quality] while keeping min_quality=0
                    check(r["min_quality"] == 0, f"{rlabel}: collectable min_quality must stay 0")
                    check(r["target_quality"] == r["max_quality"], f"{rlabel}: collectable target_quality must equal max_quality")
                    exp_tiers = [
                        (r["max_quality"] * refin[0] // 1000) * 10,
                        (r["max_quality"] * refin[2] // 1000) * 10,
                        r["max_quality"],
                    ]
                    gt = r.get("grade_thresholds")
                    check(
                        isinstance(gt, dict) and gt.get("quality_tiers") == exp_tiers,
                        f"{rlabel}: grade_thresholds.quality_tiers {gt.get('quality_tiers') if isinstance(gt, dict) else gt} != expected {exp_tiers}",
                    )
            else:
                check(refin is None, f"{rlabel}: non-collectable recipe must have refin_thresholds=null")
                if ekind in ("expert_reqq_intermediate", "expert_reqq_final"):
                    check(r["required_quality"] > 0, f"{rlabel}: {ekind} requires required_quality > 0")
                elif ekind in ("normal_hq_intermediate", "normal_hq_final"):
                    check(r["can_hq"] is True and not r["always_collectable"], f"{rlabel}: {ekind} requires can_hq && !always_collectable")

            # Condition probs & flag check
            probs = r["condition_probs"]
            eff_flag = r["effective_conditions_flag"]
            check(isinstance(probs, dict) and len(probs) >= 2, f"{rlabel}: invalid condition_probs")
            check(math.isclose(sum(probs.values()), 1.0, abs_tol=1e-4), f"{rlabel}: condition_probs sum != 1.0")
            for cname, pval in probs.items():
                check(cname in CONDITION_NAME_TO_BIT, f"{rlabel}: unknown condition '{cname}'")
                check(cname != "Poor", f"{rlabel}: Poor must not appear in condition_probs")
                check(0.0 < pval <= 1.0, f"{rlabel}: invalid prob {cname}={pval}")
                bit = CONDITION_NAME_TO_BIT[cname]
                check((eff_flag & (1 << bit)) != 0, f"{rlabel}: condition '{cname}' not in flag {eff_flag}")

            # Verify all 3 profile tiers satisfy RequiredCraftsmanship and RequiredControl
            for tier in REQUIRED_PROFILE_TIERS:
                pkey = sp.get(tier)
                if pkey in profiles:
                    prof = profiles[pkey]
                    check(
                        prof["craftsmanship"] >= r["required_craftsmanship"],
                        f"{rlabel}: {tier} ({pkey}) cms {prof['craftsmanship']} < req {r['required_craftsmanship']}",
                    )
                    check(
                        prof["control"] >= r["required_control"],
                        f"{rlabel}: {tier} ({pkey}) ctrl {prof['control']} < req {r['required_control']}",
                    )

            # Snapshot parity check for recipe
            rsnap = snap_recipes.get(str(rid))
            check(rsnap is not None, f"{rlabel}: recipe {rid} missing from cosmic_sources_snapshot.json")
            if rsnap is not None:
                exp_diff = rsnap["rlvl_difficulty"] * rsnap["progress_factor"] // 100
                exp_qual = rsnap["rlvl_quality"] * rsnap["quality_factor"] // 100
                exp_dur = rsnap["rlvl_durability"] * rsnap["durability_factor"] // 100
                check(r["item_id"] == rsnap["item_id"], f"{rlabel}: item_id mismatch vs snapshot")
                check(r["amount_result"] == rsnap["amount_result"], f"{rlabel}: amount_result mismatch vs snapshot")
                check(r["rlvl"] == rsnap["recipe_level"], f"{rlabel}: rlvl mismatch vs snapshot")
                check(r["difficulty"] == exp_diff, f"{rlabel}: difficulty mismatch vs snapshot")
                check(r["max_quality"] == exp_qual, f"{rlabel}: max_quality mismatch vs snapshot")
                check(r["durability"] == exp_dur, f"{rlabel}: durability mismatch vs snapshot")
                check(r["required_quality"] == rsnap["required_quality"], f"{rlabel}: required_quality mismatch vs snapshot")
                check(r["conditions_flag"] == rsnap["conditions_flag"], f"{rlabel}: conditions_flag mismatch vs snapshot")
                check(r["is_expert"] == rsnap["is_expert"], f"{rlabel}: is_expert mismatch vs snapshot")
                check(r["always_collectable"] == rsnap["always_collectable"], f"{rlabel}: always_collectable mismatch vs snapshot")
                check(r["can_hq"] == rsnap["can_hq"], f"{rlabel}: can_hq mismatch vs snapshot")
                check(r["eval_in_mission"] == rsnap["eval_in_mission"], f"{rlabel}: eval_in_mission mismatch vs snapshot")
                check(r["item_eval_kind"] == rsnap["item_eval_kind"], f"{rlabel}: item_eval_kind mismatch vs snapshot")
                check(r["refin_thresholds"] == rsnap["refin_thresholds"], f"{rlabel}: refin_thresholds mismatch vs snapshot")
                cur_ings = [(g["item_id"], g["amount"]) for g in r["ingredients"]]
                snap_ings = [(g["item_id"], g["amount"]) for g in rsnap["ingredients"]]
                check(cur_ings == snap_ings, f"{rlabel}: ingredients mismatch vs snapshot")

            # Optional local catalog cross-check
            if has_local_catalog and rid in local_recipes:
                lr = local_recipes[rid]
                lrv = local_rlvls[lr["recipe_level"]]
                check(r["rlvl"] == lr["recipe_level"], f"{rlabel}: rlvl mismatch vs local catalog")
                check(r["item_id"] == lr["item_id"], f"{rlabel}: item_id mismatch vs local catalog")
                check(r["difficulty"] == lrv["max_progress"] * lr["progress_factor"] // 100, f"{rlabel}: difficulty mismatch vs local")
                check(r["max_quality"] == lrv["max_quality"] * lr["quality_factor"] // 100, f"{rlabel}: max_quality mismatch vs local")
                check(r["durability"] == lrv["max_durability"] * lr["durability_factor"] // 100, f"{rlabel}: durability mismatch vs local")
                check(r["conditions_flag"] == lrv["conditions_flag"], f"{rlabel}: conditions_flag mismatch vs local")
                check(r["is_expert"] == lr["is_expert"], f"{rlabel}: is_expert mismatch vs local")
                if r["item_id"] in item_names_en:
                    check(r["name_en"] == item_names_en[r["item_id"]], f"{rlabel}: name_en mismatch vs raphael-data")
                if r["item_id"] in item_names_cn:
                    check(r["name_zh"] == item_names_cn[r["item_id"]], f"{rlabel}: name_zh mismatch vs raphael-data")

        # 6. Closed-loop dependency / supply / deliverable verification
        deliverables = m["deliverables"]
        check(len(deliverables) == 1, f"{mlabel}: expected 1 deliverable entry")
        if m["mission_type"] == "fixed_chain":
            check(len(recs) == 2, f"{mlabel}: fixed_chain must have exactly 2 recipes")
            if len(recs) == 2:
                inter, final = recs[0], recs[1]
                check(inter["role"] == "intermediate", f"{mlabel}: recipe[0] must be intermediate")
                check(final["role"] == "final", f"{mlabel}: recipe[1] must be final")
                # Intermediate ingredients must be available in supply_items
                for g in inter["ingredients"]:
                    check(
                        sup_map.get(g["item_id"], 0) >= g["amount"],
                        f"{mlabel}: intermediate ingredient {g['item_id']} (need {g['amount']}) not covered by supply_items {sup_map}",
                    )
                # Final must consume intermediate's output item
                final_ing_map = {g["item_id"]: g["amount"] for g in final["ingredients"]}
                check(
                    inter["item_id"] in final_ing_map,
                    f"{mlabel}: final recipe {final['recipe_id']} does not consume intermediate output {inter['item_id']}",
                )
                for iid, amt in final_ing_map.items():
                    if iid != inter["item_id"]:
                        check(
                            sup_map.get(iid, 0) >= amt,
                            f"{mlabel}: final extra ingredient {iid} not covered by supply_items",
                        )
                # Deliverable must match final output
                if deliverables:
                    d0 = deliverables[0]
                    check(d0["item_id"] == final["item_id"], f"{mlabel}: deliverable item_id != final recipe output")
                    check(d0["required_qty"] >= 1, f"{mlabel}: fixed_chain deliverable required_qty must be >= 1")
                    # Check initial supply can produce at least required_qty chains
                    need_final_crafts = math.ceil(d0["required_qty"] / final["amount_result"])
                    need_inter_qty = final_ing_map.get(inter["item_id"], 0) * need_final_crafts
                    need_inter_crafts = math.ceil(need_inter_qty / inter["amount_result"])
                    for g in inter["ingredients"]:
                        check(
                            sup_map.get(g["item_id"], 0) >= g["amount"] * need_inter_crafts,
                            f"{mlabel}: supply insufficient to complete chain",
                        )
        else:
            check(len(recs) == 1, f"{mlabel}: non-chain mission must have 1 recipe")
            if len(recs) == 1:
                rep = recs[0]
                check(rep["role"] == "repeatable", f"{mlabel}: single-recipe mission must have role='repeatable'")
                for g in rep["ingredients"]:
                    check(
                        sup_map.get(g["item_id"], 0) >= g["amount"],
                        f"{mlabel}: ingredient {g['item_id']} not covered by supply_items",
                    )
                if deliverables:
                    d0 = deliverables[0]
                    check(d0["item_id"] == rep["item_id"], f"{mlabel}: deliverable item_id != recipe output")
                    if m["mission_type"] == "fixed_multi":
                        check(d0["required_qty"] >= 2, f"{mlabel}: fixed_multi required_qty must be >= 2")
                        need_crafts = math.ceil(d0["required_qty"] / rep["amount_result"])
                        for g in rep["ingredients"]:
                            check(
                                sup_map.get(g["item_id"], 0) >= g["amount"] * need_crafts,
                                f"{mlabel}: supply insufficient for fixed_multi required_qty={d0['required_qty']}",
                            )

    check(cat_counts["sequential_chain"] == 4, f"Expected 4 sequential_chain missions, got {cat_counts['sequential_chain']}")
    check(cat_counts["limited_multi"] == 3, f"Expected 3 limited_multi missions, got {cat_counts['limited_multi']}")
    check(cat_counts["timed_3stage"] == 3, f"Expected 3 timed_3stage missions, got {cat_counts['timed_3stage']}")

    if errors:
        print(f"COSMIC MISSION VALIDATION FAILED with {len(errors)} error(s):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(
        f"COSMIC MISSION VALIDATION PASSED: {len(missions)} missions ({total_embedded_recipes} recipes), "
        f"16 orthogonal tiers ({len(profiles)} concrete profiles + 3 legacy aliases), "
        f"2 timing models, 0 score-fitting formulas, 0 errors."
    )
    print("  By category:", dict(sorted(cat_counts.items())))
    if not has_local_catalog:
        print("  Note: optional local raphael_catalog.json cross-check skipped (run scripts/setup_solvers.sh to enable).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
