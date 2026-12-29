#!/usr/bin/env python3
"""Validate FFXIV 2.x -> 7.x crafting benchmark dataset (standard library only).

Checks:
  1. Schema completeness & non-missing required fields on every recipe.
  2. Unique IDs (`id` and `recipe_id`) and strictly monotonic patch timeline (2.0 -> 7.55).
  3. Expansion, category, and highlight_zone coverage & consistency.
  4. Condition probability normalization & strict compliance with effective_conditions_flag.
  5. Player stat profile integrity (`era_bis` & `current_lv100`, level/Manipulation & req stats).
  6. Deterministic splitmix64 seed list integrity.
  7. Numerical deduplication check: no two recipes may share identical numerical parameters
     (recipe_level, durability, progress, quality, condition_flags, profile, collectable_tiers, material_miracle)
     unless explicitly annotated (this dataset enforces 0 numerical duplicates).
  8. Exact numerical cross-verification against local game data
     (`solvers/craftzero/repo/data/raphael_catalog.json`,
      `solvers/raphael-rs/repo/raphael-data/data/`) AND `dataset/sources_snapshot.json`.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path

BENCH_ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DATASET_DIR = BENCH_ROOT / "dataset"
DATASET_PATH = DATASET_DIR / "recipes_2x_to_7x.json"
SNAPSHOT_PATH = DATASET_DIR / "sources_snapshot.json"
CRAFTZERO_CATALOG = BENCH_ROOT / "solvers/craftzero/repo/data/raphael_catalog.json"
RAPHAEL_DATA_DIR = BENCH_ROOT / "solvers/raphael-rs/repo/raphael-data/data"

VALID_CATEGORIES = {
    "normal",
    "master",
    "expert_ishgard",
    "expert_resplendent",
    "expert_splendorous",
    "expert_aqueduct",
}

VALID_EXPANSIONS = {"2.x", "3.x", "4.x", "5.x", "6.x", "7.x"}

REQUIRED_HIGHLIGHT_ZONES = {
    "5.x 天穹街高难",
    "5.51 辉煌工具高难",
    "6.x 莫雯/辉煌工具与水城高难",
    "7.x 损毁的水道高难",
}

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

REQUIRED_RECIPE_FIELDS = [
    "id",
    "recipe_id",
    "item_id",
    "name_zh",
    "name_en",
    "patch",
    "expansion",
    "category",
    "highlight_zone",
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
    "durability",
    "progress_divider",
    "quality_divider",
    "progress_modifier",
    "quality_modifier",
    "is_expert",
    "conditions_flag",
    "effective_conditions_flag",
    "condition_probs",
    "can_hq",
    "is_specialist_required",
    "duty_actions",
    "stat_profiles",
    "sources",
]


def splitmix64(x: int) -> int:
    z = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF


def patch_sort_key(patch: str) -> tuple[int, int, int]:
    parts = patch.split(".")
    if len(parts) != 2:
        raise ValueError(f"Invalid patch format: {patch}")
    major = int(parts[0])
    minor_s = parts[1]
    if len(minor_s) == 1:
        return (major, int(minor_s), 0)
    if len(minor_s) == 2:
        return (major, int(minor_s[0]), int(minor_s[1]))
    raise ValueError(f"Invalid patch minor format: {patch}")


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


def main() -> int:
    errors: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    # Load files
    if not DATASET_PATH.exists():
        print(f"ERROR: Missing dataset file: {DATASET_PATH}", file=sys.stderr)
        return 1
    if not SNAPSHOT_PATH.exists():
        print(f"ERROR: Missing snapshot file: {SNAPSHOT_PATH}", file=sys.stderr)
        return 1

    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))["records"]
    has_local_catalog = CRAFTZERO_CATALOG.is_file()
    if has_local_catalog:
        catalog = json.loads(CRAFTZERO_CATALOG.read_text(encoding="utf-8"))
        local_rlvls = catalog["rlvls"]
        local_recipes = {r["recipe_id"]: r for r in catalog["recipes"]}
    else:
        local_rlvls = {}
        local_recipes = {}
    en_names_path = RAPHAEL_DATA_DIR / "item_names_en.rs"
    cn_names_path = RAPHAEL_DATA_DIR / "item_names_cn.rs"
    names_en = parse_rust_names(en_names_path) if en_names_path.is_file() else {}
    names_cn = parse_rust_names(cn_names_path) if cn_names_path.is_file() else {}

    recipes = dataset.get("recipes", [])
    profiles = dataset.get("player_stat_profiles", {})
    seed_proto = dataset.get("seed_protocol", {})
    hz_list = dataset.get("highlight_zones", [])

    # 1. Top-level checks
    check(dataset.get("recipe_count") == len(recipes), f"recipe_count mismatch: {dataset.get('recipe_count')} != {len(recipes)}")
    check(len(recipes) == 45, f"Expected exactly 45 distinct non-cosmic recipes (34 normal/master + 11 expert), got {len(recipes)}")
    normal_cnt = sum(1 for r in recipes if not r.get("is_expert"))
    expert_cnt = sum(1 for r in recipes if r.get("is_expert"))
    check(normal_cnt == 34 and expert_cnt == 11, f"Expected 34 normal + 11 expert recipes, got {normal_cnt} normal + {expert_cnt} expert")
    check(all(not r.get("is_cosmic") for r in recipes), "Regular single-craft dataset must contain 0 cosmic recipes (cosmic recipes belong in cosmic_missions_7x.json)")
    check("current_lv100" in profiles, "Missing current_lv100 player stat profile")

    # 2. Seed protocol checks
    master_seed = seed_proto.get("master_seed")
    ep_seeds = seed_proto.get("episode_seeds", [])
    check(seed_proto.get("version") == 2, f"Expected seed_protocol.version == 2, got {seed_proto.get('version')}")
    check(isinstance(seed_proto.get("domain_separation_v2"), dict), "Missing seed_protocol.domain_separation_v2 documentation")
    check(isinstance(master_seed, int), "seed_protocol.master_seed must be int")
    check(len(ep_seeds) == seed_proto.get("episodes_per_recipe"), "episode_seeds length mismatch")
    check(len(ep_seeds) >= 100, f"Expected >= 100 episode seeds, got {len(ep_seeds)}")
    check(len(set(ep_seeds)) == len(ep_seeds), "Duplicate seeds in episode_seeds")
    if isinstance(master_seed, int):
        for ep, s in enumerate(ep_seeds):
            expected = splitmix64((master_seed << 32) ^ ep)
            if s != expected:
                errors.append(f"Seed mismatch at ep={ep}: got {s}, expected {expected}")
                break

    # 3. Profile checks (including bare + meal + potion == effective stat consistency)
    for pname, prof in profiles.items():
        lv = prof.get("level")
        check(isinstance(lv, int) and lv in (50, 60, 70, 80, 90, 100), f"Profile {pname} invalid level: {lv}")
        if isinstance(lv, int):
            expected_manip = lv >= 65
            check(prof.get("manipulation") is expected_manip, f"Profile {pname} manipulation={prof.get('manipulation')} expected {expected_manip} for lv{lv}")
        check(prof.get("craftsmanship", 0) > 0 and prof.get("control", 0) > 0 and prof.get("cp", 0) > 0, f"Profile {pname} has non-positive stats")

        bare = prof.get("bare_stats")
        consumables = prof.get("consumables")
        check(isinstance(bare, dict), f"Profile {pname} missing bare_stats")
        check(isinstance(consumables, dict), f"Profile {pname} missing consumables")
        if isinstance(bare, dict) and isinstance(consumables, dict):
            meal = consumables.get("meal") or {}
            potion = consumables.get("potion") or {}
            for stat in ("craftsmanship", "control", "cp"):
                b_val = int(bare.get(stat, 0))
                m_bonus = int(meal.get(f"{stat}_bonus", 0))
                p_bonus = int(potion.get(f"{stat}_bonus", 0))
                eff_val = int(prof.get(stat, 0))
                check(
                    b_val + m_bonus + p_bonus == eff_val,
                    f"Profile {pname} {stat} mismatch: bare({b_val}) + meal({m_bonus}) + potion({p_bonus}) != effective({eff_val})",
                )

    # 4. Per-recipe checks
    seen_ids: set[str] = set()
    seen_rids: set[int] = set()
    seen_numerical_sigs: dict[tuple, str] = {}
    prev_patch_key: tuple[int, int, int] | None = None
    prev_id: str | None = None

    exp_counts: Counter[str] = Counter()
    cat_counts: Counter[str] = Counter()
    hz_counts: Counter[str] = Counter()

    for idx, r in enumerate(recipes):
        rid_label = r.get("id", f"<idx:{idx}>")
        for field in REQUIRED_RECIPE_FIELDS:
            check(field in r, f"{rid_label}: missing required field '{field}'")

        # Uniqueness
        check(r["id"] not in seen_ids, f"Duplicate recipe id: {r['id']}")
        seen_ids.add(r["id"])
        check(r["recipe_id"] not in seen_rids, f"Duplicate recipe_id: {r['recipe_id']}")
        seen_rids.add(r["recipe_id"])

        # Strings non-empty
        check(bool(r["name_zh"].strip()), f"{rid_label}: empty name_zh")
        check(bool(r["name_en"].strip()), f"{rid_label}: empty name_en")

        # Patch monotonic & expansion match
        pkey = patch_sort_key(r["patch"])
        if prev_patch_key is not None:
            check(prev_patch_key <= pkey, f"Non-monotonic patch order: {prev_id} ({recipes[idx-1]['patch']}) > {rid_label} ({r['patch']})")
        prev_patch_key = pkey
        prev_id = rid_label

        expected_exp = f"{pkey[0]}.x"
        check(r["expansion"] in VALID_EXPANSIONS, f"{rid_label}: invalid expansion {r['expansion']}")
        check(r["expansion"] == expected_exp, f"{rid_label}: expansion {r['expansion']} != {expected_exp} for patch {r['patch']}")
        check(r["category"] in VALID_CATEGORIES, f"{rid_label}: invalid category {r['category']}")

        exp_counts[r["expansion"]] += 1
        cat_counts[r["category"]] += 1
        if r["highlight_zone"] is not None:
            hz_counts[r["highlight_zone"]] += 1

        # Aliases consistency
        check(r["recipe_level"] == r["rlvl"], f"{rid_label}: recipe_level != rlvl")
        check(r["difficulty"] == r["max_progress"], f"{rid_label}: difficulty != max_progress")
        check(r["difficulty"] > 0 and r["max_quality"] > 0 and r["durability"] > 0, f"{rid_label}: non-positive craft dimensions")
        check(0 <= r["min_quality"] <= r["target_quality"] <= r["max_quality"], f"{rid_label}: invalid quality bounds min={r['min_quality']} target={r['target_quality']} max={r['max_quality']}")
        if r["required_quality"] > 0:
            check(r["min_quality"] == r["required_quality"], f"{rid_label}: min_quality != required_quality")

        # Condition probs validation
        probs = r["condition_probs"]
        eff_flag = r["effective_conditions_flag"]
        check(isinstance(probs, dict) and len(probs) >= 2, f"{rid_label}: invalid condition_probs")
        prob_sum = sum(probs.values())
        check(math.isclose(prob_sum, 1.0, abs_tol=1e-4), f"{rid_label}: condition_probs sum={prob_sum} != 1.0")
        for cname, pval in probs.items():
            check(cname in CONDITION_NAME_TO_BIT, f"{rid_label}: unknown condition name '{cname}'")
            check(cname != "Poor", f"{rid_label}: Poor must not be randomly drawn in condition_probs")
            check(0.0 < pval <= 1.0, f"{rid_label}: invalid prob {cname}={pval}")
            bit = CONDITION_NAME_TO_BIT[cname]
            check((eff_flag & (1 << bit)) != 0, f"{rid_label}: condition '{cname}' (bit {bit}) not allowed by effective_conditions_flag={eff_flag}")

        # Player stat profile checks
        sp = r["stat_profiles"]
        era_key = sp.get("era_bis")
        cur_key = sp.get("current_lv100")
        check(era_key in profiles, f"{rid_label}: missing era_bis profile '{era_key}'")
        check(cur_key == "current_lv100" and cur_key in profiles, f"{rid_label}: invalid current_lv100 profile '{cur_key}'")
        if era_key in profiles:
            ep = profiles[era_key]
            check(ep["level"] == r["class_job_level"], f"{rid_label}: era_bis level {ep['level']} != recipe class_job_level {r['class_job_level']}")
            check(ep["craftsmanship"] >= r["required_craftsmanship"], f"{rid_label}: era_bis cms {ep['craftsmanship']} < req {r['required_craftsmanship']}")
            check(ep["control"] >= r["required_control"], f"{rid_label}: era_bis ctrl {ep['control']} < req {r['required_control']}")
        if cur_key in profiles:
            cp = profiles[cur_key]
            check(cp["craftsmanship"] >= r["required_craftsmanship"], f"{rid_label}: current_lv100 cms < req")
            check(cp["control"] >= r["required_control"], f"{rid_label}: current_lv100 ctrl < req")

        # Ground-truth cross-check vs local raphael_catalog.json & raphael-data (when cloned)
        rid = r["recipe_id"]
        if has_local_catalog:
            check(rid in local_recipes, f"{rid_label}: recipe_id {rid} not found in local raphael_catalog.json")
        if rid in local_recipes:
            lr = local_recipes[rid]
            lrv = local_rlvls[lr["recipe_level"]]
            exp_diff = lrv["max_progress"] * lr["progress_factor"] // 100
            exp_qual = lrv["max_quality"] * lr["quality_factor"] // 100
            exp_dur = lrv["max_durability"] * lr["durability_factor"] // 100
            check(r["item_id"] == lr["item_id"], f"{rid_label}: item_id mismatch vs local catalog")
            check(r["job_id"] == lr["job_id"], f"{rid_label}: job_id mismatch vs local catalog")
            check(r["rlvl"] == lr["recipe_level"], f"{rid_label}: rlvl mismatch vs local catalog")
            check(r["class_job_level"] == lrv["job_level"], f"{rid_label}: class_job_level mismatch vs local catalog")
            check(r["difficulty"] == exp_diff, f"{rid_label}: difficulty {r['difficulty']} != local {exp_diff}")
            check(r["max_quality"] == exp_qual, f"{rid_label}: max_quality {r['max_quality']} != local {exp_qual}")
            check(r["durability"] == exp_dur, f"{rid_label}: durability {r['durability']} != local {exp_dur}")
            check(r["progress_divider"] == lrv["progress_div"], f"{rid_label}: progress_divider mismatch vs local")
            check(r["quality_divider"] == lrv["quality_div"], f"{rid_label}: quality_divider mismatch vs local")
            check(r["progress_modifier"] == lrv["progress_mod"], f"{rid_label}: progress_modifier mismatch vs local")
            check(r["quality_modifier"] == lrv["quality_mod"], f"{rid_label}: quality_modifier mismatch vs local")
            check(r["conditions_flag"] == lrv["conditions_flag"], f"{rid_label}: conditions_flag mismatch vs local")
            check(r["is_expert"] == lr["is_expert"], f"{rid_label}: is_expert mismatch vs local")
            check(r["required_craftsmanship"] == lr["req_craftsmanship"], f"{rid_label}: req_craftsmanship mismatch vs local")
            check(r["required_control"] == lr["req_control"], f"{rid_label}: req_control mismatch vs local")
            ssh_charges = sum(a["charges"] for a in r["duty_actions"] if a["action_id"] == 46843)
            check(ssh_charges == lr["stellar_steady_hand_charges"], f"{rid_label}: SSH charges {ssh_charges} != local {lr['stellar_steady_hand_charges']}")
            if not r.get("equivalent_recipes"):
                if r["item_id"] in names_en:
                    check(r["name_en"] == names_en[r["item_id"]], f"{rid_label}: name_en mismatch vs raphael-data")
                if r["item_id"] in names_cn:
                    check(r["name_zh"] == names_cn[r["item_id"]], f"{rid_label}: name_zh mismatch vs raphael-data")

        # If this recipe merges equivalent in-game recipes, verify full provenance & numerical identity
        eq_list = r.get("equivalent_recipes")
        if eq_list is not None:
            check(isinstance(eq_list, list) and len(eq_list) >= 2, f"{rid_label}: equivalent_recipes must contain >= 2 entries")
            check(bool(r.get("notes", "").strip()), f"{rid_label}: merged recipe must include non-empty notes")
            eq_rids_seen: set[int] = set()
            for eq in eq_list:
                eq_rid = eq.get("recipe_id")
                eq_iid = eq.get("item_id")
                check(isinstance(eq_rid, int) and eq_rid not in eq_rids_seen, f"{rid_label}: invalid/duplicate equivalent recipe_id {eq_rid}")
                if isinstance(eq_rid, int):
                    eq_rids_seen.add(eq_rid)
                check(bool(eq.get("job")) and bool(eq.get("job_zh")), f"{rid_label}: equivalent recipe {eq_rid} missing job/job_zh")
                check(bool(eq.get("name_zh")) and bool(eq.get("name_en")), f"{rid_label}: equivalent recipe {eq_rid} missing name_zh/name_en")
                if has_local_catalog and eq_rid in local_recipes:
                    eq_lr = local_recipes[eq_rid]
                    eq_lrv = local_rlvls[eq_lr["recipe_level"]]
                    check(eq_lr["recipe_level"] == r["rlvl"], f"{rid_label}: equivalent {eq_rid} rlvl mismatch")
                    check(eq_lrv["max_progress"] * eq_lr["progress_factor"] // 100 == r["difficulty"], f"{rid_label}: equivalent {eq_rid} difficulty mismatch")
                    check(eq_lrv["max_quality"] * eq_lr["quality_factor"] // 100 == r["max_quality"], f"{rid_label}: equivalent {eq_rid} max_quality mismatch")
                    check(eq_lrv["max_durability"] * eq_lr["durability_factor"] // 100 == r["durability"], f"{rid_label}: equivalent {eq_rid} durability mismatch")
                    check(eq_lrv["conditions_flag"] == r["conditions_flag"], f"{rid_label}: equivalent {eq_rid} conditions_flag mismatch")
                    check(eq_lr["is_expert"] == r["is_expert"], f"{rid_label}: equivalent {eq_rid} is_expert mismatch")
                    if eq_iid in names_en:
                        check(eq["name_en"] == names_en[eq_iid], f"{rid_label}: equivalent {eq_rid} name_en mismatch vs raphael-data")
                    if eq_iid in names_cn:
                        check(eq["name_zh"] == names_cn[eq_iid], f"{rid_label}: equivalent {eq_rid} name_zh mismatch vs raphael-data")
                eq_snap = snapshot.get(str(eq_rid))
                check(eq_snap is not None, f"{rid_label}: equivalent recipe_id {eq_rid} missing from sources_snapshot.json")
                if eq_snap is not None:
                    check(eq_snap["required_quality"] == r["required_quality"], f"{rid_label}: equivalent {eq_rid} required_quality mismatch vs snapshot")

        # Numerical deduplication check:
        # (recipe_level, durability, progress, quality, condition_flags, profile, collectable_tiers, material_miracle)
        gt = r.get("grade_thresholds") or {}
        collectable_tiers = tuple(gt.get("quality_tiers") or ())
        mm_charges = sum(int(a["charges"]) for a in r["duty_actions"] if int(a["action_id"]) == 41269)
        ssh_charges_sig = sum(int(a["charges"]) for a in r["duty_actions"] if int(a["action_id"]) == 46843)
        num_sig = (
            int(r["recipe_level"]),
            int(r["durability"]),
            int(r["max_progress"]),
            int(r["max_quality"]),
            int(r["required_quality"]),
            int(r["conditions_flag"]),
            int(r["effective_conditions_flag"]),
            sp.get("era_bis"),
            collectable_tiers,
            mm_charges,
            ssh_charges_sig,
        )
        if not r.get("allow_numerical_duplicate", False):
            check(
                num_sig not in seen_numerical_sigs,
                f"Duplicate numerical recipe: {rid_label} matches {seen_numerical_sigs.get(num_sig)} on {num_sig}",
            )
            seen_numerical_sigs[num_sig] = rid_label

        # Ground-truth cross-check vs XIVAPI v2 snapshot
        snap = snapshot.get(str(rid))
        check(snap is not None, f"{rid_label}: recipe_id {rid} missing from sources_snapshot.json")
        if snap is not None:
            check(r["stars"] == snap["stars"], f"{rid_label}: stars mismatch vs XIVAPI snapshot")
            check(r["required_quality"] == snap["required_quality"], f"{rid_label}: required_quality mismatch vs XIVAPI snapshot")
            check(r["can_hq"] == snap["can_hq"], f"{rid_label}: can_hq mismatch vs XIVAPI snapshot")
            check(r["is_specialist_required"] == snap["is_specialist_required"], f"{rid_label}: is_specialist_required mismatch vs XIVAPI snapshot")
            check(r["always_collectable"] == snap["always_collectable"], f"{rid_label}: always_collectable mismatch vs XIVAPI snapshot")

        # Provenance links present
        srcs = r["sources"]
        check(bool(srcs.get("xivapi_v2")) and bool(srcs.get("local_catalog")), f"{rid_label}: incomplete sources provenance")

    # 5. Coverage checks
    for exp in sorted(VALID_EXPANSIONS):
        check(exp_counts[exp] >= 4, f"Expansion {exp} has too few recipes: {exp_counts[exp]}")
    for hz in REQUIRED_HIGHLIGHT_ZONES:
        if hz == "7.x 损毁的水道高难":
            check(hz_counts[hz] == 1, f"Highlight zone '{hz}' expected 1 canonical merged recipe, got {hz_counts[hz]}")
        else:
            check(hz_counts[hz] >= 3, f"Highlight zone '{hz}' has fewer than 3 recipes: {hz_counts[hz]}")
    hz_meta_names = {h["name"] for h in hz_list}
    check(hz_meta_names == REQUIRED_HIGHLIGHT_ZONES, f"highlight_zones metadata mismatch: {hz_meta_names}")

    # Waterway must have 1 canonical merged recipe with required_quality=31500, flag=1523, and 3 equivalent_recipes
    aq_recipes = [r for r in recipes if r["category"] == "expert_aqueduct"]
    check(len(aq_recipes) == 1, f"Expected 1 canonical expert_aqueduct recipe, got {len(aq_recipes)}")
    for r in aq_recipes:
        check(r["id"] == "dt_7_55_aqueduct_5star", f"{r['id']}: expected canonical id 'dt_7_55_aqueduct_5star'")
        check(r["required_quality"] == 31500 and r["conditions_flag"] == 1523, f"{r['id']}: Waterway recipe fields invalid")
        eq_rids = sorted(eq["recipe_id"] for eq in r.get("equivalent_recipes", []))
        check(eq_rids == [38247, 38251, 38252], f"{r['id']}: expected equivalent_recipes [38247, 38251, 38252], got {eq_rids}")

    if errors:
        print(f"VALIDATION FAILED with {len(errors)} error(s):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(f"VALIDATION PASSED: {len(recipes)} recipes ({normal_cnt} normal/master + {expert_cnt} expert), 0 numerical duplicates, 0 errors.")
    if not has_local_catalog or not names_en:
        print("  Note: optional upstream catalog cross-check skipped (run scripts/setup_solvers.sh to enable).")
    print("  By expansion:", dict(sorted(exp_counts.items())))
    print("  By category:", dict(sorted(cat_counts.items())))
    print("  Highlight zones:", dict(sorted(hz_counts.items())))
    print(f"  Player stat profiles: {len(profiles)} ({sum(1 for p in profiles.values() if p['profile_group']=='era_bis')} era_bis + 1 current_lv100)")
    print(f"  Deterministic seeds: {len(ep_seeds)} ({seed_proto['prng']}, master_seed={master_seed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
