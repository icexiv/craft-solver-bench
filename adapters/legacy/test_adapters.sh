#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$HERE/../.." && pwd)"
DATASET="$BENCH_ROOT/dataset/recipes_2x_to_7x.json"

python3 - "$HERE" "$DATASET" <<'PYEOF'
import json
import os
import subprocess
import sys

HERE = sys.argv[1]
DATASET = sys.argv[2]

CANONICAL_ACTIONS = {
    # 35 core
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis", "Groundwork",
    "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis", "BasicTouch",
    "StandardTouch", "AdvancedTouch", "PrudentTouch", "PreparatoryTouch",
    "HastyTouch", "DaringTouch", "PreciseTouch", "RefinedTouch", "ByregotsBlessing",
    "TrainedFinesse", "DelicateSynthesis", "Veneration", "Innovation",
    "GreatStrides", "Manipulation", "WasteNot", "WasteNot2", "MasterMend",
    "ImmaculateMend", "Observe", "TricksOfTheTrade", "HeartAndSoul",
    "CarefulObservation", "TrainedPerfection", "QuickInnovation", "StellarSteadyHand",
    # 3 extended
    "FinalAppraisal", "TrainedEye", "MaterialMiracle",
}

LEGACY_REMOVED_ACTIONS = {
    "FocusedSynthesis", "FocusedTouch", "InnerQuiet", "PatientTouch",
    "BrandOfTheElements", "NameOfTheElements", "FlawlessSynthesis",
}

with open(DATASET, "r", encoding="utf-8") as f:
    db = json.load(f)

RECIPES = {r["id"]: r for r in db["recipes"]}
PROFILES = db["player_stat_profiles"]


def make_case(recipe_id, profile_key=None):
    r = RECIPES[recipe_id]
    pkey = profile_key or r["stat_profiles"]["era_bis"]
    p = PROFILES[pkey]
    return {
        "id": r["id"],
        "recipe_id": r["recipe_id"],
        "name_zh": r["name_zh"],
        "name_en": r["name_en"],
        "patch": r["patch"],
        "expansion": r["expansion"],
        "category": r["category"],
        "highlight_zone": r.get("highlight_zone"),
        "recipe": {
            "job": r["job"],
            "recipe_level": r["recipe_level"],
            "class_job_level": r["class_job_level"],
            "stars": r["stars"],
            "max_progress": r["max_progress"],
            "max_quality": r["max_quality"],
            "target_quality": r["target_quality"],
            "min_quality": r["min_quality"],
            "grade_thresholds": r.get("grade_thresholds"),
            "initial_quality": 0,
            "max_durability": r["durability"],
            "progress_divider": r["progress_divider"],
            "quality_divider": r["quality_divider"],
            "progress_modifier": r["progress_modifier"],
            "quality_modifier": r["quality_modifier"],
            "suggested_craftsmanship": r.get("suggested_craftsmanship"),
            "is_expert": r["is_expert"],
            "is_collectable": r["always_collectable"],
            "is_cosmic": r["is_cosmic"],
            "can_hq": r["can_hq"],
            "conditions_flag": r["effective_conditions_flag"],
            "condition_model": r["condition_transition_model"],
            "condition_probs": r["condition_probs"],
            "stellar_steady_hand_charges": 0,
            "material_miracle_charges": 0,
        },
        "crafter": {
            "profile_name": pkey,
            "level": p["level"],
            "craftsmanship": p["craftsmanship"],
            "control": p["control"],
            "max_cp": p["cp"],
            "manipulation": p["manipulation"],
            "specialist": p["specialist"],
            "splendorous_good_bonus": False,
        },
        "max_steps": 250,
    }


def run_ndjson(cmd, messages, timeout=60):
    payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
    proc = subprocess.run(
        cmd,
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Command {cmd} failed rc={proc.returncode}\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
        )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != len(messages):
        raise AssertionError(
            f"Expected {len(messages)} NDJSON lines, got {len(lines)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    parsed = []
    for idx, ln in enumerate(lines):
        try:
            parsed.append(json.loads(ln))
        except json.JSONDecodeError as exc:
            raise AssertionError(f"Non-JSON line #{idx} on stdout: {ln!r} ({exc})")
    return parsed, proc.stderr


def assert_actions_valid(actions, allow_legacy=False, label=""):
    assert isinstance(actions, list) and len(actions) > 0, f"{label}: expected non-empty action list, got {actions}"
    allowed = CANONICAL_ACTIONS | (LEGACY_REMOVED_ACTIONS if allow_legacy else set())
    unknown = [a for a in actions if a not in allowed]
    assert not unknown, f"{label}: unknown action names: {unknown}"


def test_crafty():
    print("=== [1/5] Crafty (Rust macro adapter) ===")
    bin_path = os.path.join(HERE, "crafty/target/release/adapter-crafty")
    msgs = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": make_case("arr_2_0_normal_lv50"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 2, "case": make_case("dt_7_0_normal_lv100"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 3, "case": make_case("dt_7_4_master_4star"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 4, "case": make_case("dt_7_55_aqueduct_5star"), "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    res, _ = run_ndjson([bin_path, "--iterations", "100000", "--threads", "4"], msgs)
    assert res[0]["ok"] and res[0]["mode"] == "macro", res[0]
    for idx, cid in [(1, "arr_2_0_normal_lv50"), (2, "dt_7_0_normal_lv100"), (3, "dt_7_4_master_4star")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is True, f"crafty {cid}: {r}"
        assert_actions_valid(r["actions"], allow_legacy=False, label=f"crafty/{cid}")
        print(f"  [OK] {cid}: {len(r['actions'])} steps, {r['solve_wall_ms']} ms, sample={r['actions'][:5]}")
    r_exp = res[4]
    assert r_exp["ok"] and r_exp["supported"] is False and r_exp["reason"] == "no_condition_or_expert_support" and r_exp["actions"] == [], r_exp
    print(f"  [OK] cutoff expert: supported=False reason={r_exp['reason']}")
    assert res[5]["ok"] is True

    # Also verify --allow-expert-static option
    msgs2 = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 10, "case": make_case("dt_7_55_aqueduct_5star"), "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    res2, _ = run_ndjson([bin_path, "--iterations", "20000", "--threads", "4", "--allow-expert-static"], msgs2)
    assert res2[1]["ok"] and res2[1]["supported"] is True
    assert_actions_valid(res2[1]["actions"], allow_legacy=False, label="crafty/allow-expert-static")
    print(f"  [OK] --allow-expert-static: {len(res2[1]['actions'])} steps, {res2[1]['solve_wall_ms']} ms")


def test_advancedtouch():
    print("=== [2/5] AdvancedTouch (C++ GA wrapper, <= 6.4 / Lv90) ===")
    script = os.path.join(HERE, "advancedtouch/run.sh")
    msgs = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": make_case("arr_2_0_normal_lv50"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 2, "case": make_case("shb_5_31_ishgard_p3_expert"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 3, "case": make_case("ew_6_4_master_4star"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 4, "case": make_case("ew_6_45_splendorous_step4"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 5, "case": make_case("dt_7_0_normal_lv100"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 6, "case": make_case("dt_7_21_cosmic_moon_normal"), "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    res, _ = run_ndjson([script, "--generations", "200", "--threads", "4", "--timeout", "5"], msgs)
    assert res[0]["ok"] and res[0]["mode"] == "macro", res[0]
    for idx, cid in [(1, "arr_2_0_normal_lv50"), (2, "shb_5_31_ishgard_p3_expert"), (3, "ew_6_4_master_4star")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is True, f"advancedtouch {cid}: {r}"
        assert_actions_valid(r["actions"], allow_legacy=True, label=f"advancedtouch/{cid}")
        note_str = f" notes={r.get('notes')}" if r.get("notes") else ""
        print(f"  [OK] {cid}: {len(r['actions'])} steps, {r['solve_wall_ms']} ms{note_str}")
    for idx, cid in [(4, "ew_6_45_splendorous_step4"), (5, "dt_7_0_normal_lv100"), (6, "dt_7_21_cosmic_moon_normal")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is False and r["reason"] == "cutoff_patch_6.4_lv90" and r["actions"] == [], f"{cid}: {r}"
        print(f"  [OK] cutoff {cid}: supported=False reason={r['reason']}")
    assert res[7]["ok"] is True


def test_teamcraft():
    print("=== [3/5] Teamcraft (Bun TS GA adapter, <= 6.0 / Lv90 / non-expert) ===")
    script = os.path.join(HERE, "teamcraft/run.sh")
    msgs = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": make_case("arr_2_0_normal_lv50"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 2, "case": make_case("ew_6_0_normal_lv90"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 3, "case": make_case("ew_6_05_master_2star"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 4, "case": make_case("shb_5_31_ishgard_p3_expert"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 5, "case": make_case("dt_7_0_normal_lv100"), "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    res, _ = run_ndjson([script], msgs)
    assert res[0]["ok"] and res[0]["mode"] == "macro", res[0]
    for idx, cid in [(1, "arr_2_0_normal_lv50"), (2, "ew_6_0_normal_lv90")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is True, f"teamcraft {cid}: {r}"
        assert_actions_valid(r["actions"], allow_legacy=True, label=f"teamcraft/{cid}")
        note_str = f" notes={r.get('notes')}" if r.get("notes") else ""
        print(f"  [OK] {cid}: {len(r['actions'])} steps, {r['solve_wall_ms']} ms{note_str}")
    for idx, cid in [(3, "ew_6_05_master_2star"), (4, "shb_5_31_ishgard_p3_expert"), (5, "dt_7_0_normal_lv100")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is False and r["reason"] == "cutoff_patch_6.0_abandoned" and r["actions"] == [], f"{cid}: {r}"
        print(f"  [OK] cutoff {cid}: supported=False reason={r['reason']}")
    assert res[6]["ok"] is True


def test_fco():
    print("=== [4/5] FCO (Bun JS VM GA adapter, <= 5.21 / Lv80 / rlvl<=520 / non-expert) ===")
    script = os.path.join(HERE, "fco/run.sh")
    msgs = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": make_case("arr_2_0_normal_lv50"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 2, "case": make_case("shb_5_2_master_3star"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 3, "case": make_case("shb_5_21_ishgard_p2_expert"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 4, "case": make_case("shb_5_4_master_4star"), "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 5, "case": make_case("ew_6_0_normal_lv90"), "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    res, _ = run_ndjson([script, "--generations", "40", "--population", "100"], msgs)
    assert res[0]["ok"] and res[0]["mode"] == "macro", res[0]
    for idx, cid in [(1, "arr_2_0_normal_lv50"), (2, "shb_5_2_master_3star")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is True, f"fco {cid}: {r}"
        assert_actions_valid(r["actions"], allow_legacy=True, label=f"fco/{cid}")
        note_str = f" notes={r.get('notes')}" if r.get("notes") else ""
        print(f"  [OK] {cid}: {len(r['actions'])} steps, {r['solve_wall_ms']} ms{note_str}")
    for idx, cid in [(3, "shb_5_21_ishgard_p2_expert"), (4, "shb_5_4_master_4star"), (5, "ew_6_0_normal_lv90")]:
        r = res[idx]
        assert r["ok"] and r["supported"] is False and r["reason"] == "cutoff_patch_5.21_lv80" and r["actions"] == [], f"{cid}: {r}"
        print(f"  [OK] cutoff {cid}: supported=False reason={r['reason']}")
    assert res[6]["ok"] is True


def test_pycraft():
    print("=== [5/5] FFxivPythonCraft (Python step adapter, 5.31-5.41 Ishgard expert only) ===")
    script = os.path.join(HERE, "ffxiv-python-craft/run.sh")

    def mk_state(step, dur, prog, qual, cp, cond, prev, iq=0, ven=0, manip=0, inno=0, gs=0, wn=0, fa=0, combo="None"):
        return {
            "step": step,
            "durability": dur,
            "progress": prog,
            "quality": qual,
            "cp": cp,
            "condition": cond,
            "sturdy_streak": 0,
            "steady_hand_left": 0,
            "steady_hand_charges": 0,
            "material_miracle_left": 0,
            "material_miracle_charges": 0,
            "previous_action": prev,
            "buffs": {
                "inner_quiet": iq,
                "waste_not": wn,
                "innovation": inno,
                "veneration": ven,
                "great_strides": gs,
                "muscle_memory": 0,
                "manipulation": manip,
                "final_appraisal": fa,
                "combo": combo,
                "expedience": False,
                "trained_perfection_available": False,
                "trained_perfection_active": False,
                "heart_and_soul_available": False,
                "heart_and_soul_active": False,
                "quick_innovation_available": False,
                "careful_observation_charges": 3,
            },
        }

    msgs = [
        {"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 5000, "max_sims": None, "seed": 42, "solver_args": {}},
        # Supported: 5.31 Ishgard P3 expert (rlvl 511)
        {"op": "episode_start", "req_id": 10, "episode_id": "ish3#0", "case": make_case("shb_5_31_ishgard_p3_expert"), "episode_seed": 101},
        # Step 1: White -> should pick Reflect
        {"op": "step", "req_id": 11, "episode_id": "ish3#0", "budget_ms": 500, "state": mk_state(1, 50, 0, 0, 620, "Normal", None), "legal_actions": []},
        # Step 2: Pliant (Green) after Reflect (iq=2) -> should pick Manipulation
        {"op": "step", "req_id": 12, "episode_id": "ish3#0", "budget_ms": 500, "state": mk_state(2, 40, 0, 1200, 614, "Pliant", "Reflect", iq=2), "legal_actions": []},
        # Step 3: Good (Red) -> should pick PreciseTouch
        {"op": "step", "req_id": 13, "episode_id": "ish3#0", "budget_ms": 500, "state": mk_state(3, 40, 0, 1200, 566, "Good", "Manipulation", iq=2, manip=8), "legal_actions": []},
        # Step 4: Normal -> should pick Veneration
        {"op": "step", "req_id": 14, "episode_id": "ish3#0", "budget_ms": 500, "state": mk_state(4, 35, 0, 3000, 548, "Normal", "PreciseTouch", iq=4, manip=7), "legal_actions": []},
        # Step 5: Low CP (<300) in Stage 1 -> should return action=null (terminate)
        {"op": "step", "req_id": 15, "episode_id": "ish3#0", "budget_ms": 500, "state": mk_state(5, 35, 0, 3000, 250, "Normal", "Veneration", iq=4, ven=4, manip=6), "legal_actions": []},
        {"op": "episode_end", "req_id": 16, "episode_id": "ish3#0", "outcome": "terminated", "final_progress": 0, "final_quality": 3000},
        # Supported: 5.41 Ishgard P4 expert (rlvl 513) including Stage 3 BFS -> Stage 4 transition
        {"op": "episode_start", "req_id": 20, "episode_id": "ish4#0", "case": make_case("shb_5_41_ishgard_p4_expert"), "episode_seed": 102},
        {"op": "step", "req_id": 21, "episode_id": "ish4#0", "budget_ms": 500, "state": mk_state(1, 55, 0, 0, 620, "Normal", None), "legal_actions": []},
        # Jump to near-complete progress with IQ=9 to exercise Stage 3 BFS and Stage 4 combo
        {"op": "step", "req_id": 22, "episode_id": "ish4#0", "budget_ms": 5000, "state": mk_state(18, 40, 4900, 9000, 260, "Normal", "PrudentTouch", iq=9), "legal_actions": []},
        {"op": "step", "req_id": 23, "episode_id": "ish4#0", "budget_ms": 500, "state": mk_state(22, 25, 4900, 14000, 131, "Normal", "PreparatoryTouch", iq=10), "legal_actions": []},
        {"op": "episode_end", "req_id": 24, "episode_id": "ish4#0", "outcome": "aborted", "final_progress": 4900, "final_quality": 14000},
        # Cutoffs
        {"op": "episode_start", "req_id": 30, "episode_id": "cut1", "case": make_case("shb_5_2_master_3star"), "episode_seed": 1},
        {"op": "episode_start", "req_id": 31, "episode_id": "cut2", "case": make_case("shb_5_21_ishgard_p2_expert"), "episode_seed": 2},
        {"op": "episode_start", "req_id": 32, "episode_id": "cut3", "case": make_case("shb_5_51_resplendent_a"), "episode_seed": 3},
        {"op": "episode_start", "req_id": 33, "episode_id": "cut4", "case": make_case("ew_6_0_normal_lv90"), "episode_seed": 4},
        {"op": "episode_start", "req_id": 34, "episode_id": "cut5", "case": make_case("dt_7_55_aqueduct_5star"), "episode_seed": 5},
        {"op": "shutdown"},
    ]
    res, _ = run_ndjson([script], msgs)
    assert res[0]["ok"] and res[0]["mode"] == "step", res[0]
    assert res[1]["ok"] and res[1]["supported"] is True, res[1]
    assert res[2]["action"] == "Reflect", res[2]
    assert res[3]["action"] == "Manipulation", res[3]
    assert res[4]["action"] == "PreciseTouch", res[4]
    assert res[5]["action"] == "Veneration", res[5]
    assert res[6]["ok"] and res[6]["action"] is None and "terminated" in res[6].get("notes", ""), res[6]
    assert res[7]["ok"] is True
    print(f"  [OK] 5.31 Ishgard P3 steps: {[res[i]['action'] for i in range(2, 7)]} (terminate -> None + notes={res[6]['notes']})")

    assert res[8]["ok"] and res[8]["supported"] is True, res[8]
    assert res[9]["action"] == "Reflect", res[9]
    assert res[10]["ok"] and res[10]["action"] in (CANONICAL_ACTIONS | LEGACY_REMOVED_ACTIONS), res[10]
    assert res[11]["ok"] and res[11]["action"] in (CANONICAL_ACTIONS | LEGACY_REMOVED_ACTIONS), res[11]
    assert res[12]["ok"] is True
    print(f"  [OK] 5.41 Ishgard P4 steps (S1/S3/S4): {[res[9]['action'], res[10]['action'], res[11]['action']]}")

    for idx, cid in [
        (13, "shb_5_2_master_3star"),
        (14, "shb_5_21_ishgard_p2_expert"),
        (15, "shb_5_51_resplendent_a"),
        (16, "ew_6_0_normal_lv90"),
        (17, "dt_7_55_aqueduct_5star"),
    ]:
        r = res[idx]
        assert r["ok"] and r["supported"] is False and r["reason"] == "hardcoded_5.3_5.4_ishgard_only", f"{cid}: {r}"
        print(f"  [OK] cutoff {cid}: supported=False reason={r['reason']}")
    assert res[18]["ok"] is True


test_crafty()
test_advancedtouch()
test_teamcraft()
test_fco()
test_pycraft()
print("\nALL 5 LEGACY ADAPTERS PASSED NDJSON v1 & CLIFF VERIFICATION!")
PYEOF
