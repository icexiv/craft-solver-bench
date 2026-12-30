#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$ROOT/../.." && pwd)"
BIN="${BIN:-$ROOT/target/release/adapter-craftzero}"
WEIGHTS="${WEIGHTS:-$BENCH_ROOT/solvers/craftzero/weights/craftzero-v2-1230.safetensors}"
DATASET="${DATASET:-$BENCH_ROOT/dataset/recipes_2x_to_7x.json}"
SIMS="${SIMS:-512}"
THREADS="${THREADS:-1}"

if [[ ! -x "$BIN" ]]; then
  echo "ERROR: binary not found or not executable: $BIN" >&2
  exit 1
fi
if [[ ! -f "$WEIGHTS" ]]; then
  echo "ERROR: weights not found: $WEIGHTS" >&2
  exit 1
fi
if [[ ! -f "$DATASET" ]]; then
  echo "ERROR: dataset not found: $DATASET" >&2
  exit 1
fi

python3 - "$BIN" "$WEIGHTS" "$DATASET" "$SIMS" "$THREADS" <<'PYEOF'
import json
import math
import os
import subprocess
import sys
import time

bin_path, weights_path, dataset_path, sims_arg, threads_arg = sys.argv[1:6]

with open(dataset_path, "r", encoding="utf-8") as f:
    dataset = json.load(f)

recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles = dataset["player_stat_profiles"]

LEVEL_TABLE = {
    51: 120, 52: 125, 53: 130, 54: 133, 55: 136, 56: 139, 57: 142, 58: 145, 59: 148, 60: 150,
    61: 260, 62: 265, 63: 270, 64: 273, 65: 276, 66: 279, 67: 282, 68: 285, 69: 288, 70: 290,
    71: 390, 72: 395, 73: 400, 74: 403, 75: 406, 76: 409, 77: 412, 78: 415, 79: 418, 80: 420,
    81: 517, 82: 520, 83: 525, 84: 530, 85: 535, 86: 540, 87: 545, 88: 550, 89: 555, 90: 560,
    91: 650, 92: 653, 93: 656, 94: 660, 95: 665, 96: 670, 97: 675, 98: 680, 99: 685, 100: 690,
}

def f32(x: float) -> float:
    import struct
    return struct.unpack("<f", struct.pack("<f", x))[0]

def compute_base_prog(craftsmanship: int, level: int, rlvl: int, div: int, mod: int) -> int:
    base = (craftsmanship * 10.0) / div + 2.0
    if LEVEL_TABLE.get(level, level) <= rlvl:
        return math.floor(f32(base * (mod or 100) * f32(0.01)))
    return math.floor(base)

def compute_base_qual(control: int, level: int, rlvl: int, div: int, mod: int) -> int:
    base = (control * 10.0) / div + 35.0
    if LEVEL_TABLE.get(level, level) <= rlvl:
        return math.floor(f32(base * (mod or 100) * f32(0.01)))
    return math.floor(base)

def build_case(rid: str, profile_key: str = "era_bis") -> dict:
    r = recipes_by_id[rid]
    prof_id = r["stat_profiles"][profile_key]
    p = profiles[prof_id]
    # Use specialist=True for expert recipes so expert actions are exercised
    specialist = bool(p.get("specialist", False) or r["is_expert"])
    level = p["level"]
    bp = compute_base_prog(p["craftsmanship"], level, r["recipe_level"], r["progress_divider"], r["progress_modifier"])
    bq = compute_base_qual(p["control"], level, r["recipe_level"], r["quality_divider"], r["quality_modifier"])
    ssh_charges = 0
    mm_charges = 0
    for da in r.get("duty_actions", []):
        if da.get("name_en") == "Stellar Steady Hand":
            ssh_charges = da.get("charges", 0)
        elif da.get("name_en") == "Material Miracle":
            mm_charges = da.get("charges", 0)
    return {
        "id": r["id"],
        "recipe_id": r["recipe_id"],
        "name_zh": r["name_zh"],
        "name_en": r["name_en"],
        "patch": r["patch"],
        "expansion": r["expansion"],
        "category": r["category"],
        "highlight_zone": r["highlight_zone"],
        "recipe": {
            "job": r["job"],
            "recipe_level": r["recipe_level"],
            "class_job_level": r["class_job_level"],
            "stars": r["stars"],
            "max_progress": r["max_progress"],
            "max_quality": r["max_quality"],
            "target_quality": r["target_quality"],
            "min_quality": r["min_quality"],
            "grade_thresholds": r["grade_thresholds"],
            "initial_quality": 0,
            "max_durability": r["durability"],
            "progress_divider": r["progress_divider"],
            "quality_divider": r["quality_divider"],
            "progress_modifier": r["progress_modifier"],
            "quality_modifier": r["quality_modifier"],
            "is_expert": r["is_expert"],
            "is_collectable": r["always_collectable"],
            "is_cosmic": r["is_cosmic"],
            "can_hq": r["can_hq"],
            "conditions_flag": r["conditions_flag"],
            "condition_model": r["condition_transition_model"],
            "condition_probs": r["condition_probs"],
            "stellar_steady_hand_charges": ssh_charges,
            "material_miracle_charges": mm_charges,
        },
        "crafter": {
            "profile_name": prof_id,
            "level": level,
            "craftsmanship": p["craftsmanship"],
            "control": p["control"],
            "max_cp": p["cp"],
            "manipulation": p["manipulation"],
            "specialist": specialist,
            "splendorous_good_bonus": False,
            "base_progress": bp,
            "base_quality": bq,
        },
        "max_steps": 250,
    }

def read_rss_kb(pid: int) -> tuple[int, int]:
    rss = 0
    hwm = 0
    with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm = int(line.split()[1])
    return rss, hwm

# Minimal faithful step advance for multi-step smoke verification
ACTION_LEVEL_REQ = {
    "BasicSynthesis": 1, "CarefulSynthesis": 62, "RapidSynthesis": 9, "Groundwork": 72,
    "PrudentSynthesis": 88, "IntensiveSynthesis": 78, "BasicTouch": 5, "StandardTouch": 18,
    "AdvancedTouch": 68, "HastyTouch": 9, "DaringTouch": 96, "ByregotsBlessing": 50,
    "PreciseTouch": 53, "PrudentTouch": 66, "PreparatoryTouch": 71, "TrainedFinesse": 90,
    "RefinedTouch": 92, "DelicateSynthesis": 76, "MuscleMemory": 54, "Reflect": 69,
    "MasterMend": 7, "ImmaculateMend": 98, "Manipulation": 65, "TricksOfTheTrade": 13,
    "WasteNot": 15, "WasteNot2": 47, "Veneration": 15, "Innovation": 26, "GreatStrides": 21,
    "FinalAppraisal": 42, "TrainedPerfection": 100, "Observe": 13, "HeartAndSoul": 86,
    "CarefulObservation": 55, "QuickInnovation": 96, "StellarSteadyHand": 90, "TrainedEye": 80,
    "MaterialMiracle": 1,
}

BASE_CP = {
    "BasicSynthesis": 0, "RapidSynthesis": 0, "HastyTouch": 0, "DaringTouch": 0,
    "TricksOfTheTrade": 0, "TrainedPerfection": 0, "HeartAndSoul": 0, "CarefulObservation": 0,
    "QuickInnovation": 0, "StellarSteadyHand": 0, "MaterialMiracle": 0, "FinalAppraisal": 1,
    "IntensiveSynthesis": 6, "MuscleMemory": 6, "Reflect": 6, "CarefulSynthesis": 7,
    "Observe": 7, "Groundwork": 18, "PrudentSynthesis": 18, "BasicTouch": 18, "PreciseTouch": 18,
    "Veneration": 18, "Innovation": 18, "ByregotsBlessing": 24, "RefinedTouch": 24,
    "PrudentTouch": 25, "StandardTouch": 32, "TrainedFinesse": 32, "DelicateSynthesis": 32,
    "GreatStrides": 32, "PreparatoryTouch": 40, "AdvancedTouch": 46, "WasteNot": 56,
    "MasterMend": 88, "Manipulation": 96, "WasteNot2": 98, "ImmaculateMend": 112,
    "TrainedEye": 250,
}

BASE_DUR = {
    "Groundwork": 20, "PreparatoryTouch": 20, "PrudentSynthesis": 5, "PrudentTouch": 5,
    "BasicSynthesis": 10, "CarefulSynthesis": 10, "RapidSynthesis": 10, "IntensiveSynthesis": 10,
    "BasicTouch": 10, "StandardTouch": 10, "AdvancedTouch": 10, "HastyTouch": 10,
    "DaringTouch": 10, "ByregotsBlessing": 10, "PreciseTouch": 10, "RefinedTouch": 10,
    "DelicateSynthesis": 10, "MuscleMemory": 10, "Reflect": 10,
}

ZERO_STEP = {"FinalAppraisal", "HeartAndSoul", "CarefulObservation", "QuickInnovation"}

def cp_cost(st: dict, act: str) -> int:
    b = st["buffs"]
    if act == "StandardTouch" and b["combo"] == "BasicTouch":
        c = 18
    elif act == "AdvancedTouch" and b["combo"] in ("StandardTouch", "Observe"):
        c = 18
    else:
        c = BASE_CP[act]
    return (c + 1) // 2 if st["condition"] == "Pliant" else c

def dur_cost(st: dict, act: str) -> int:
    base = BASE_DUR.get(act, 0)
    if base == 0 or st["buffs"]["trained_perfection_active"]:
        return 0
    div = 1
    if st["buffs"]["waste_not"] > 0:
        div *= 2
    if st["condition"] == "Sturdy":
        div *= 2
    return (base + div - 1) // div

def legal_actions_for(case: dict, st: dict) -> list[str]:
    cr = case["crafter"]
    rec = case["recipe"]
    lv = cr["level"]
    b = st["buffs"]
    out = []
    for act, req_lv in ACTION_LEVEL_REQ.items():
        if lv < req_lv:
            continue
        if act == "Manipulation" and not cr["manipulation"]:
            continue
        if act == "MaterialMiracle":
            if st["material_miracle_left"] > 0 or st["material_miracle_charges"] <= 0:
                continue
        if cp_cost(st, act) > st["cp"]:
            continue
        if act in ("MuscleMemory", "Reflect") and st["step"] != 1:
            continue
        if act == "TrainedEye" and (rec["is_expert"] or st["step"] != 1 or lv - rec["class_job_level"] < 10):
            continue
        if act in ("PrudentSynthesis", "PrudentTouch") and b["waste_not"] > 0:
            continue
        if act in ("IntensiveSynthesis", "PreciseTouch", "TricksOfTheTrade"):
            if not (b["heart_and_soul_active"] or st["condition"] in ("Good", "Excellent")):
                continue
        if act == "DaringTouch" and not b["expedience"]:
            continue
        if act == "HastyTouch" and b["expedience"]:
            continue
        if act == "ByregotsBlessing" and b["inner_quiet"] < 1:
            continue
        if act == "TrainedFinesse" and b["inner_quiet"] != 10:
            continue
        if act == "TrainedPerfection" and not b["trained_perfection_available"]:
            continue
        if act == "HeartAndSoul" and (not cr["specialist"] or not b["heart_and_soul_available"]):
            continue
        if act == "QuickInnovation" and (not cr["specialist"] or not b["quick_innovation_available"] or b["innovation"] > 0):
            continue
        if act == "CarefulObservation" and (not cr["specialist"] or b["careful_observation_charges"] <= 0):
            continue
        if act == "StellarSteadyHand" and st["steady_hand_charges"] <= 0:
            continue
        out.append(act)
    return out

def initial_state(case: dict) -> dict:
    cr = case["crafter"]
    rec = case["recipe"]
    lv = cr["level"]
    spec = cr["specialist"]
    return {
        "step": 1,
        "durability": rec["max_durability"],
        "progress": 0,
        "quality": rec["initial_quality"],
        "cp": cr["max_cp"],
        "condition": "Normal",
        "sturdy_streak": 0,
        "steady_hand_left": 0,
        "steady_hand_charges": rec["stellar_steady_hand_charges"],
        "material_miracle_left": 0,
        "material_miracle_charges": rec["material_miracle_charges"],
        "previous_action": None,
        "buffs": {
            "inner_quiet": 0,
            "waste_not": 0,
            "innovation": 0,
            "veneration": 0,
            "great_strides": 0,
            "muscle_memory": 0,
            "manipulation": 0,
            "final_appraisal": 0,
            "combo": "None",
            "expedience": False,
            "trained_perfection_available": lv >= 100,
            "trained_perfection_active": False,
            "heart_and_soul_available": spec and lv >= 86,
            "heart_and_soul_active": False,
            "quick_innovation_available": spec and lv >= 96,
            "careful_observation_charges": 3 if (spec and lv >= 55) else 0,
        },
    }

def apply_action(case: dict, st: dict, act: str, next_cond: str) -> dict:
    import copy
    ns = copy.deepcopy(st)
    b = ns["buffs"]
    cr = case["crafter"]
    rec = case["recipe"]
    lv = cr["level"]
    bp = cr["base_progress"]
    bq = cr["base_quality"]
    primed = 2 if st["condition"] == "Primed" else 0
    applied = set()

    # CP & durability
    ns["cp"] -= cp_cost(st, act)
    dc = dur_cost(st, act)
    if b["trained_perfection_active"] and BASE_DUR.get(act, 0) > 0:
        b["trained_perfection_active"] = False
    else:
        ns["durability"] -= dc

    # Progress potency
    prog_pot = 0
    if act == "BasicSynthesis": prog_pot = 120 if lv >= 31 else 100
    elif act == "CarefulSynthesis": prog_pot = 180 if lv >= 82 else 150
    elif act == "RapidSynthesis": prog_pot = 500 if lv >= 63 else 250
    elif act == "Groundwork":
        base_gw = 360 if lv >= 86 else 300
        prog_pot = base_gw if (st["buffs"]["trained_perfection_active"] or st["durability"] >= dc) else base_gw // 2
    elif act == "PrudentSynthesis": prog_pot = 180
    elif act == "IntensiveSynthesis": prog_pot = 400
    elif act == "MuscleMemory": prog_pot = 300
    elif act == "DelicateSynthesis": prog_pot = 150 if lv >= 94 else 100

    if prog_pot > 0:
        bmod = 1.0 + (1.0 if b["muscle_memory"] > 0 else 0.0) + (0.5 if b["veneration"] > 0 else 0.0)
        cmod = 1.5 if st["condition"] == "Malleable" else 1.0
        ns["progress"] += math.floor(bp * cmod * prog_pot * bmod / 100.0)
        b["muscle_memory"] = 0
        if b["final_appraisal"] > 0 and ns["progress"] >= rec["max_progress"]:
            ns["progress"] = rec["max_progress"] - 1
            b["final_appraisal"] = 0

    # Quality potency
    qual_pot = 0
    if act in ("BasicTouch", "HastyTouch", "PrudentTouch", "TrainedFinesse", "RefinedTouch", "DelicateSynthesis"): qual_pot = 100
    elif act == "StandardTouch": qual_pot = 125
    elif act in ("AdvancedTouch", "DaringTouch", "PreciseTouch"): qual_pot = 150
    elif act == "ByregotsBlessing": qual_pot = min(300, 100 + 20 * b["inner_quiet"])
    elif act == "PreparatoryTouch": qual_pot = 200
    elif act == "Reflect": qual_pot = 300

    if act == "TrainedEye":
        ns["quality"] = max(ns["quality"], rec["max_quality"])
    elif qual_pot > 0:
        cmod = {"Excellent": 4.0, "Poor": 0.5, "Good": 1.5}.get(st["condition"], 1.0)
        bmult = 1.0 + (1.0 if b["great_strides"] > 0 else 0.0) + (0.5 if b["innovation"] > 0 else 0.0)
        bmod = bmult * (100.0 + 10.0 * b["inner_quiet"]) / 100.0
        ns["quality"] += math.floor(bq * cmod * f32(qual_pot * bmod) / 100.0)
        b["great_strides"] = 0
        if act == "ByregotsBlessing": b["inner_quiet"] = 0
        elif act in ("Reflect", "PreciseTouch", "PreparatoryTouch"): b["inner_quiet"] = min(10, b["inner_quiet"] + 2)
        elif act == "RefinedTouch": b["inner_quiet"] = min(10, b["inner_quiet"] + 1 + (1 if st["buffs"]["combo"] == "BasicTouch" else 0))
        elif lv >= 11: b["inner_quiet"] = min(10, b["inner_quiet"] + 1)

    # Buffs & heals
    b["combo"] = "None"
    if act == "MuscleMemory": b["muscle_memory"] = 5 + primed; applied.add("muscle_memory")
    elif act == "MasterMend": ns["durability"] = min(rec["max_durability"], ns["durability"] + 30)
    elif act == "ImmaculateMend": ns["durability"] = rec["max_durability"]
    elif act == "Manipulation": b["manipulation"] = 8 + primed; applied.add("manipulation")
    elif act == "TricksOfTheTrade": ns["cp"] = min(cr["max_cp"], ns["cp"] + 20)
    elif act == "WasteNot": b["waste_not"] = 4 + primed; applied.add("waste_not")
    elif act == "WasteNot2": b["waste_not"] = 8 + primed; applied.add("waste_not")
    elif act == "Veneration": b["veneration"] = 4 + primed; applied.add("veneration")
    elif act == "Innovation": b["innovation"] = 4 + primed; applied.add("innovation")
    elif act == "GreatStrides": b["great_strides"] = 3 + primed; applied.add("great_strides")
    elif act == "FinalAppraisal": b["final_appraisal"] = 5 + primed; applied.add("final_appraisal")
    elif act == "TrainedPerfection": b["trained_perfection_active"] = True; b["trained_perfection_available"] = False
    elif act == "HeartAndSoul": b["heart_and_soul_active"] = True; b["heart_and_soul_available"] = False
    elif act == "CarefulObservation": b["careful_observation_charges"] = max(0, b["careful_observation_charges"] - 1)
    elif act == "QuickInnovation": b["innovation"] = 1 + primed; b["quick_innovation_available"] = False; applied.add("innovation")
    elif act == "BasicTouch": b["combo"] = "BasicTouch"
    elif act == "StandardTouch" and st["buffs"]["combo"] == "BasicTouch": b["combo"] = "StandardTouch"
    elif act == "Observe": b["combo"] = "Observe"

    # Tick buffs
    terminal = ns["progress"] >= rec["max_progress"] or ns["durability"] <= 0
    if not terminal and act not in ZERO_STEP:
        if b["heart_and_soul_active"] and st["condition"] not in ("Good", "Excellent") and act in ("IntensiveSynthesis", "PreciseTouch", "TricksOfTheTrade"):
            b["heart_and_soul_active"] = False
        if b["manipulation"] > 0 and "manipulation" not in applied:
            ns["durability"] = min(rec["max_durability"], ns["durability"] + 5)
        for k in ("muscle_memory", "waste_not", "veneration", "innovation", "great_strides", "manipulation", "final_appraisal"):
            if b[k] > 0 and k not in applied:
                b[k] -= 1
        ns["step"] += 1

    # Condition update (no roll for FA/HS/QI)
    if act in ("FinalAppraisal", "HeartAndSoul", "QuickInnovation"):
        ns["condition"] = st["condition"]
    else:
        ns["condition"] = next_cond
    ns["sturdy_streak"] = (st["sturdy_streak"] + 1) if ns["condition"] == "Sturdy" else 0
    ns["previous_action"] = act
    return ns

cmd = [bin_path, "--sims", sims_arg, "--threads", threads_arg, "--weights", weights_path]
print(f"=== Launching: {' '.join(cmd)} ===")
proc = subprocess.Popen(
    cmd,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    bufsize=1,
)

def rpc(payload: dict) -> dict:
    proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"EOF waiting for response to {payload.get('op')}"
    return json.loads(line)

req_id = 1
def next_id() -> int:
    global req_id
    r = req_id
    req_id += 1
    return r

# 1. Handshake
hello = rpc({
    "op": "hello",
    "protocol_version": 1,
    "threads": int(threads_arg),
    "budget_ms": 50,
    "max_sims": None,
    "seed": 42,
    "solver_args": {},
})
print("[1] hello:", json.dumps({k: v for k, v in hello.items() if k != "supported_actions"}), f"actions={len(hello['supported_actions'])}")
assert hello["ok"] is True
assert hello["mode"] == "step"
assert len(hello["supported_actions"]) == 38
assert "MasterMend" in hello["supported_actions"]
assert "WasteNot2" in hello["supported_actions"]
rss_idle, _ = read_rss_kb(proc.pid)
print(f"    idle RSS = {rss_idle/1024:.1f} MiB")

def run_episode(case: dict, ep_id: str, seed: int, cond_seq: list[str], max_test_steps: int = 8):
    r_start = rpc({
        "op": "episode_start",
        "req_id": next_id(),
        "episode_id": ep_id,
        "case": case,
        "episode_seed": seed,
    })
    assert r_start["ok"] is True and r_start["supported"] is True, f"episode_start failed: {r_start}"
    st = initial_state(case)
    actions_taken = []
    for idx in range(max_test_steps):
        if st["progress"] >= case["recipe"]["max_progress"] or st["durability"] <= 0:
            break
        legal = legal_actions_for(case, st)
        resp = rpc({
            "op": "step",
            "req_id": next_id(),
            "episode_id": ep_id,
            "budget_ms": 50,
            "state": st,
            "legal_actions": legal,
        })
        assert resp["ok"] is True, f"step failed: {resp}"
        act = resp["action"]
        assert act is not None, f"unexpected null action at step {st['step']}"
        assert act in legal, f"action {act} not in legal_actions for {ep_id} step {st['step']}: {legal}"
        actions_taken.append((act, resp["solve_wall_us"], resp["iterations"]))
        next_c = cond_seq[idx % len(cond_seq)]
        st = apply_action(case, st, act, next_c)

    r_end = rpc({
        "op": "episode_end",
        "req_id": next_id(),
        "episode_id": ep_id,
        "outcome": "completed" if st["progress"] >= case["recipe"]["max_progress"] else "stopped",
        "final_progress": st["progress"],
        "final_quality": st["quality"],
    })
    assert r_end["ok"] is True
    return r_start, actions_taken, st

# 2. 7.x Normal (dt_7_0_normal_lv100) - 2 episodes to test ScenarioOracle reuse
is_table_free = "table-free" in hello.get("solver_name", "")
case_7x_normal = build_case("dt_7_0_normal_lv100")
s1, acts1, st1 = run_episode(case_7x_normal, "ep_7x_normal#0", 1001, ["Normal", "Good", "Normal", "Normal"], max_test_steps=6)
s2, acts2, st2 = run_episode(case_7x_normal, "ep_7x_normal#1", 1002, ["Normal", "Normal", "Good", "Normal"], max_test_steps=4)
print(f"[2] 7.x Normal ({case_7x_normal['id']}): ep0 prepare={s1['prepare_wall_ms']:.1f}ms, ep1 prepare={s2['prepare_wall_ms']:.1f}ms")
print(f"    ep0 steps: {[(a, f'{us/1000:.1f}ms', it) for a, us, it in acts1]}")
assert s1["prepare_wall_ms"] >= 0.0
assert s2["prepare_wall_ms"] == 0.0, "expected ScenarioOracle reuse on same recipe!"

# 3. 7.55 Waterway Expert (dt_7_55_aqueduct_5star) - 2 episodes + Sturdy streak fairness check
case_755_ww = build_case("dt_7_55_aqueduct_5star")
s_ww0, acts_ww0, _ = run_episode(case_755_ww, "ep_755_ww#0", 2001, ["Sturdy", "Sturdy", "Pliant", "Malleable", "Normal", "Good"], max_test_steps=6)
s_ww1, acts_ww1, _ = run_episode(case_755_ww, "ep_755_ww#1", 2002, ["Pliant", "Sturdy", "Primed", "Normal"], max_test_steps=4)
rss_ww, hwm_ww = read_rss_kb(proc.pid)
print(f"[3] 7.55 Waterway Expert ({case_755_ww['id']}): ep0 prepare={s_ww0['prepare_wall_ms']:.1f}ms, ep1 prepare={s_ww1['prepare_wall_ms']:.1f}ms, RSS={rss_ww/1024:.1f} MiB (HWM={hwm_ww/1024:.1f} MiB)")
print(f"    ep0 steps: {[(a, f'{us/1000:.1f}ms', it) for a, us, it in acts_ww0]}")
assert s_ww0["prepare_wall_ms"] >= 0.0
assert s_ww1["prepare_wall_ms"] == 0.0, "expected ScenarioOracle reuse on waterway!"

# 4. 5.41 Ishgardian Restoration Expert (shb_5_41_ishgard_p4_expert)
case_541_ish = build_case("shb_5_41_ishgard_p4_expert")
s_ish, acts_ish, _ = run_episode(case_541_ish, "ep_541_ishgard#0", 3001, ["Sturdy", "Pliant", "Malleable", "Primed", "Normal"], max_test_steps=6)
rss_ish, hwm_ish = read_rss_kb(proc.pid)
print(f"[4] 5.41 Ishgard Expert ({case_541_ish['id']}): prepare={s_ish['prepare_wall_ms']:.1f}ms, RSS={rss_ish/1024:.1f} MiB (HWM={hwm_ish/1024:.1f} MiB)")
print(f"    steps: {[(a, f'{us/1000:.1f}ms', it) for a, us, it in acts_ish]}")
assert s_ish["prepare_wall_ms"] >= 0.0

# 5. 2.x Lv50 Normal (arr_2_0_normal_lv50) - verify low RSS in table-free mode or RSS drop in table mode
case_2x_50 = build_case("arr_2_0_normal_lv50")
s_50, acts_50, st_50 = run_episode(case_2x_50, "ep_2x_lv50#0", 4001, ["Normal", "Good", "Normal", "Normal"], max_test_steps=8)
rss_50, hwm_50 = read_rss_kb(proc.pid)
print(f"[5] 2.x Lv50 ({case_2x_50['id']}): prepare={s_50['prepare_wall_ms']:.1f}ms, RSS={rss_50/1024:.1f} MiB (HWM={hwm_50/1024:.1f} MiB)")
print(f"    steps: {[(a, f'{us/1000:.1f}ms', it) for a, us, it in acts_50]}")
if is_table_free:
    assert hwm_50 < 512 * 1024, f"expected low HWM (<512 MiB) in table-free mode (got {hwm_50/1024:.1f} MiB)"
else:
    assert rss_50 < rss_ww, f"expected RSS to drop after dropping Waterway ScenarioOracle (ww={rss_ww} KB, lv50={rss_50} KB)"

# 6. u16 overflow recipe (quality=70000) -> supported=True, runs via MCTS without oracle crash
case_u16 = build_case("dt_7_0_normal_lv100")
case_u16["id"] = "synthetic_u16_overflow"
case_u16["recipe"]["max_quality"] = 70000
case_u16["recipe"]["target_quality"] = 70000
s_u16, acts_u16, _ = run_episode(case_u16, "ep_u16#0", 5001, ["Normal", "Normal"], max_test_steps=3)
print(f"[6] u16 overflow (qual=70000): prepare={s_u16['prepare_wall_ms']:.1f}ms, steps={[a for a, _, _ in acts_u16]}")

# 7. Invalid recipe (level=0) -> supported=False with precise reason
bad_case = build_case("arr_2_0_normal_lv50")
bad_case["crafter"]["level"] = 0
r_bad = rpc({
    "op": "episode_start",
    "req_id": next_id(),
    "episode_id": "ep_bad#0",
    "case": bad_case,
    "episode_seed": 6001,
})
print(f"[7] invalid level=0: {r_bad}")
assert r_bad["ok"] is True and r_bad["supported"] is False and r_bad.get("reason")

# 8. Shutdown -> ok:true & exit code 0
r_shut = rpc({"op": "shutdown"})
print(f"[8] shutdown: {r_shut}")
assert r_shut["ok"] is True
proc.stdin.close()
rc = proc.wait(timeout=10)
stderr_out = proc.stderr.read().strip()
if stderr_out:
    print("--- adapter stderr ---")
    print(stderr_out)
assert rc == 0, f"expected exit code 0, got {rc}"
print(f"=== ALL TESTS PASSED (exit code {rc}, Waterway RSS={rss_ww/1024:.1f} MiB -> Lv50 RSS={rss_50/1024:.1f} MiB) ===")
PYEOF

# Optional extra smoke checks (enabled by default):
# (a) SIMS=0 pure-net mode (Mode::Pure: iterations == 0, legal actions, low HWM, prepare_wall_ms >= 0)
# (b) Legacy cz-v4.1 (exit44_soup.safetensors) table-mode compatibility check when weights exist
EXTRA_SMOKE="${EXTRA_SMOKE:-1}"
if [[ "$EXTRA_SMOKE" == "1" ]]; then
  echo ""
  echo "=== [EXTRA 1] Pure-net smoke test (SIMS=0) ==="
  python3 - "$BIN" "$WEIGHTS" "$DATASET" <<'PYPURE'
import json, subprocess, sys

bin_path, weights_path, dataset_path = sys.argv[1:4]
with open(dataset_path, "r", encoding="utf-8") as f:
    dataset = json.load(f)
r = next(x for x in dataset["recipes"] if x["id"] == "dt_7_55_aqueduct_5star")
p = dataset["player_stat_profiles"][r["stat_profiles"]["era_bis"]]
case = {
    "id": r["id"],
    "recipe_id": r["recipe_id"],
    "name_en": r["name_en"],
    "recipe": {
        "job": r["job"],
        "recipe_level": r["recipe_level"],
        "class_job_level": r["class_job_level"],
        "stars": r["stars"],
        "max_progress": r["max_progress"],
        "max_quality": r["max_quality"],
        "target_quality": r["target_quality"],
        "min_quality": r["min_quality"],
        "initial_quality": 0,
        "max_durability": r["durability"],
        "progress_divider": r["progress_divider"],
        "quality_divider": r["quality_divider"],
        "progress_modifier": r["progress_modifier"],
        "quality_modifier": r["quality_modifier"],
        "is_expert": r["is_expert"],
        "is_collectable": r["always_collectable"],
        "is_cosmic": r["is_cosmic"],
        "can_hq": r["can_hq"],
        "conditions_flag": r["conditions_flag"],
        "condition_model": r["condition_transition_model"],
        "condition_probs": r["condition_probs"],
        "stellar_steady_hand_charges": 0,
        "material_miracle_charges": 0,
    },
    "crafter": {
        "profile_name": r["stat_profiles"]["era_bis"],
        "level": p["level"],
        "craftsmanship": p["craftsmanship"],
        "control": p["control"],
        "max_cp": p["cp"],
        "manipulation": p["manipulation"],
        "specialist": True,
        "splendorous_good_bonus": False,
    },
    "max_steps": 250,
}

proc = subprocess.Popen(
    [bin_path, "--sims", "0", "--threads", "1", "--weights", weights_path],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    bufsize=1,
)
def rpc(obj):
    proc.stdin.write(json.dumps(obj, separators=(",", ":")) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"EOF waiting for {obj.get('op')}"
    return json.loads(line)

hello = rpc({"op": "hello", "protocol_version": 1, "threads": 1, "seed": 42})
assert hello["ok"] is True and "sims=0" in hello["solver_name"], hello
s0 = rpc({"op": "episode_start", "req_id": 1, "episode_id": "pure#0", "case": case, "episode_seed": 101})
assert s0["ok"] is True and s0["supported"] is True and s0["prepare_wall_ms"] >= 0.0, s0
legal = [
    "BasicSynthesis", "CarefulSynthesis", "RapidSynthesis", "Groundwork", "PrudentSynthesis",
    "BasicTouch", "StandardTouch", "AdvancedTouch", "HastyTouch", "PrudentTouch",
    "PreparatoryTouch", "RefinedTouch", "DelicateSynthesis", "MuscleMemory", "Reflect",
    "MasterMend", "ImmaculateMend", "Manipulation", "WasteNot", "WasteNot2",
    "Veneration", "Innovation", "GreatStrides", "FinalAppraisal", "TrainedPerfection",
    "Observe", "HeartAndSoul", "CarefulObservation", "QuickInnovation",
]
st = {
    "step": 1,
    "durability": case["recipe"]["max_durability"],
    "progress": 0,
    "quality": 0,
    "cp": case["crafter"]["max_cp"],
    "condition": "Normal",
    "steady_hand_left": 0,
    "steady_hand_charges": 0,
    "material_miracle_left": 0,
    "material_miracle_charges": 0,
    "previous_action": None,
    "buffs": {
        "inner_quiet": 0, "waste_not": 0, "innovation": 0, "veneration": 0,
        "great_strides": 0, "muscle_memory": 0, "manipulation": 0, "final_appraisal": 0,
        "combo": "None", "expedience": False,
        "trained_perfection_available": True, "trained_perfection_active": False,
        "heart_and_soul_available": True, "heart_and_soul_active": False,
        "quick_innovation_available": True, "careful_observation_charges": 3,
    },
}
step_resp = rpc({"op": "step", "req_id": 2, "episode_id": "pure#0", "state": st, "legal_actions": legal})
assert step_resp["ok"] is True and step_resp["iterations"] == 0, step_resp
assert step_resp["action"] in legal, f"illegal pure-net action: {step_resp}"
e0 = rpc({"op": "episode_end", "req_id": 3, "episode_id": "pure#0", "outcome": "stopped"})
assert e0["ok"] is True
s1 = rpc({"op": "episode_start", "req_id": 4, "episode_id": "pure#1", "case": case, "episode_seed": 102})
assert s1["ok"] is True and s1["prepare_wall_ms"] == 0.0, s1
sh = rpc({"op": "shutdown"})
assert sh["ok"] is True
proc.stdin.close()
assert proc.wait(timeout=10) == 0
print(f"    PASS: pure-net sims=0 action={step_resp['action']} wall={step_resp['solve_wall_us']}us prep0={s0['prepare_wall_ms']}ms")
PYPURE

  LEGACY_WEIGHTS="$BENCH_ROOT/solvers/craftzero/weights/exit44_soup.safetensors"
  if [[ -f "$LEGACY_WEIGHTS" && "$WEIGHTS" != "$LEGACY_WEIGHTS" ]]; then
    echo ""
    echo "=== [EXTRA 2] Legacy cz-v4.1 compatibility smoke test ==="
    python3 - "$BIN" "$LEGACY_WEIGHTS" "$DATASET" <<'PYLEGACY'
import json, subprocess, sys

bin_path, weights_path, dataset_path = sys.argv[1:4]
with open(dataset_path, "r", encoding="utf-8") as f:
    dataset = json.load(f)
r = next(x for x in dataset["recipes"] if x["id"] == "arr_2_0_normal_lv50")
p = dataset["player_stat_profiles"][r["stat_profiles"]["era_bis"]]
case = {
    "id": r["id"],
    "recipe_id": r["recipe_id"],
    "name_en": r["name_en"],
    "recipe": {
        "job": r["job"],
        "recipe_level": r["recipe_level"],
        "class_job_level": r["class_job_level"],
        "stars": r["stars"],
        "max_progress": r["max_progress"],
        "max_quality": r["max_quality"],
        "target_quality": r["target_quality"],
        "min_quality": r["min_quality"],
        "initial_quality": 0,
        "max_durability": r["durability"],
        "progress_divider": r["progress_divider"],
        "quality_divider": r["quality_divider"],
        "progress_modifier": r["progress_modifier"],
        "quality_modifier": r["quality_modifier"],
        "is_expert": r["is_expert"],
        "is_collectable": r["always_collectable"],
        "is_cosmic": r["is_cosmic"],
        "can_hq": r["can_hq"],
        "conditions_flag": r["conditions_flag"],
        "condition_model": r["condition_transition_model"],
        "condition_probs": r["condition_probs"],
        "stellar_steady_hand_charges": 0,
        "material_miracle_charges": 0,
    },
    "crafter": {
        "profile_name": r["stat_profiles"]["era_bis"],
        "level": p["level"],
        "craftsmanship": p["craftsmanship"],
        "control": p["control"],
        "max_cp": p["cp"],
        "manipulation": p["manipulation"],
        "specialist": False,
        "splendorous_good_bonus": False,
    },
    "max_steps": 250,
}

# Verify legacy cz-v4.1 rejects explicit --table-free
bad_rc = subprocess.run(
    [bin_path, "--table-free", "--weights", weights_path],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    timeout=10,
).returncode
assert bad_rc != 0, "expected legacy cz-v4.1 with --table-free to fail fast"

proc = subprocess.Popen(
    [bin_path, "--sims", "192", "--threads", "2", "--weights", weights_path],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    bufsize=1,
)
def rpc(obj):
    proc.stdin.write(json.dumps(obj, separators=(",", ":")) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"EOF waiting for {obj.get('op')}"
    return json.loads(line)

hello = rpc({"op": "hello", "protocol_version": 1, "threads": 2, "seed": 42})
assert hello["ok"] is True and hello["version"].endswith("+cz-v4.1"), hello
assert "table-free" not in hello["solver_name"], hello
s0 = rpc({"op": "episode_start", "req_id": 1, "episode_id": "v4#0", "case": case, "episode_seed": 201})
assert s0["ok"] is True and s0["supported"] is True and s0["prepare_wall_ms"] > 0.0, s0
legal = [
    "BasicSynthesis", "RapidSynthesis", "BasicTouch", "StandardTouch", "HastyTouch",
    "ByregotsBlessing", "MasterMend", "WasteNot", "WasteNot2", "Veneration",
    "Innovation", "GreatStrides", "FinalAppraisal", "Observe",
]
st = {
    "step": 1,
    "durability": case["recipe"]["max_durability"],
    "progress": 0,
    "quality": 0,
    "cp": case["crafter"]["max_cp"],
    "condition": "Normal",
    "steady_hand_left": 0,
    "steady_hand_charges": 0,
    "material_miracle_left": 0,
    "material_miracle_charges": 0,
    "previous_action": None,
    "buffs": {
        "inner_quiet": 0, "waste_not": 0, "innovation": 0, "veneration": 0,
        "great_strides": 0, "muscle_memory": 0, "manipulation": 0, "final_appraisal": 0,
        "combo": "None", "expedience": False,
        "trained_perfection_available": False, "trained_perfection_active": False,
        "heart_and_soul_available": False, "heart_and_soul_active": False,
        "quick_innovation_available": False, "careful_observation_charges": 0,
    },
}
step_resp = rpc({"op": "step", "req_id": 2, "episode_id": "v4#0", "state": st, "legal_actions": legal})
assert step_resp["ok"] is True and step_resp["action"] in legal, step_resp
e0 = rpc({"op": "episode_end", "req_id": 3, "episode_id": "v4#0", "outcome": "stopped"})
assert e0["ok"] is True
s1 = rpc({"op": "episode_start", "req_id": 4, "episode_id": "v4#1", "case": case, "episode_seed": 202})
assert s1["ok"] is True and s1["prepare_wall_ms"] == 0.0, s1
sh = rpc({"op": "shutdown"})
assert sh["ok"] is True
proc.stdin.close()
assert proc.wait(timeout=10) == 0
print(f"    PASS: legacy cz-v4.1 action={step_resp['action']} iters={step_resp['iterations']} prep0={s0['prepare_wall_ms']}ms")
PYLEGACY
  fi
fi
