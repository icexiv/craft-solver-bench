#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_BIN="$DIR/../../solvers/ruri-craft/.venv/bin/python"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

chmod +x "$DIR/ruri-g1-onnx" "$DIR/ruri-cs-search" "$DIR/adapter_g1_onnx.py" "$DIR/adapter_cs_search.py"

"$PY_BIN" - "$DIR" <<'PYEOF'
import json
import subprocess
import sys
from pathlib import Path

adapter_dir = Path(sys.argv[1])
repo_root = adapter_dir.parents[1]
dataset = json.loads((repo_root / "dataset" / "recipes_2x_to_7x.json").read_text(encoding="utf-8"))
recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles = dataset["player_stat_profiles"]


def make_case(recipe_id: str, profile_name: str, *, specialist_override=None, conditions_flag_override=None) -> dict:
    r = recipes_by_id[recipe_id]
    p = profiles[profile_name]
    level = int(p["level"])
    craft = int(p["craftsmanship"])
    ctrl = int(p["control"])
    cp = int(p["cp"])
    spec = bool(p.get("specialist", False)) if specialist_override is None else bool(specialist_override)
    pdiv = int(r["progress_divider"])
    qdiv = int(r["quality_divider"])
    pmod = int(r["progress_modifier"])
    qmod = int(r["quality_modifier"])
    base_prog = int((craft * 10) // pdiv + 2)
    base_qual = int((ctrl * 10) // qdiv + 35)
    if level <= int(r["class_job_level"]):
        base_prog = int((base_prog * pmod) // 100)
        base_qual = int((base_qual * qmod) // 100)
    cflag = int(r["conditions_flag"]) if conditions_flag_override is None else int(conditions_flag_override)
    return {
        "id": r["id"],
        "recipe_id": r["recipe_id"],
        "item_id": r.get("item_id", 0),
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
            "progress_divider": pdiv,
            "quality_divider": qdiv,
            "progress_modifier": pmod,
            "quality_modifier": qmod,
            "is_expert": r["is_expert"],
            "is_collectable": r.get("always_collectable", False),
            "is_cosmic": r.get("is_cosmic", False),
            "can_hq": r["can_hq"],
            "conditions_flag": cflag,
            "condition_model": r.get("condition_transition_model", "standard_markov"),
            "condition_probs": r.get("condition_probs", {}),
            "stellar_steady_hand_charges": 0,
            "material_miracle_charges": 0,
        },
        "crafter": {
            "profile_name": profile_name,
            "level": level,
            "craftsmanship": craft,
            "control": ctrl,
            "max_cp": cp,
            "manipulation": bool(p.get("manipulation", False)),
            "specialist": spec,
            "splendorous_good_bonus": False,
            "base_progress": base_prog,
            "base_quality": base_qual,
        },
        "max_steps": 250,
    }


def make_init_state(case: dict, *, step: int = 1, iq: int = 0, prev=None, condition: str = "Normal") -> dict:
    r = case["recipe"]
    c = case["crafter"]
    return {
        "step": step,
        "durability": r["max_durability"],
        "progress": 0,
        "quality": r["initial_quality"],
        "cp": c["max_cp"],
        "condition": condition,
        "sturdy_streak": 0,
        "steady_hand_left": 0,
        "steady_hand_charges": r["stellar_steady_hand_charges"],
        "material_miracle_left": 0,
        "material_miracle_charges": r["material_miracle_charges"],
        "previous_action": prev,
        "buffs": {
            "inner_quiet": iq,
            "waste_not": 0,
            "innovation": 0,
            "veneration": 0,
            "great_strides": 0,
            "muscle_memory": 0,
            "manipulation": 0,
            "final_appraisal": 0,
            "combo": "None",
            "expedience": False,
            "trained_perfection_available": c["level"] >= 100,
            "trained_perfection_active": False,
            "heart_and_soul_available": bool(c["specialist"]) and c["level"] >= 86,
            "heart_and_soul_active": False,
            "quick_innovation_available": bool(c["specialist"]) and c["level"] >= 96,
            "careful_observation_charges": 3 if (c["specialist"] and c["level"] >= 55) else 0,
        },
    }


def legal_actions_for_level(level: int, manip: bool, specialist: bool, is_expert: bool) -> list[str]:
    acts = ["BasicSynthesis", "BasicTouch", "MasterMend", "HastyTouch", "RapidSynthesis", "Observe", "WasteNot", "Veneration", "StandardTouch", "GreatStrides", "Innovation", "FinalAppraisal", "WasteNot2"]
    if level >= 54:
        acts.append("MuscleMemory")
    if level >= 62:
        acts.append("CarefulSynthesis")
    if level >= 65 and manip:
        acts.append("Manipulation")
    if level >= 66:
        acts.append("PrudentTouch")
    if level >= 68:
        acts.append("AdvancedTouch")
    if level >= 69:
        acts.append("Reflect")
    if level >= 71:
        acts.append("PreparatoryTouch")
    if level >= 72:
        acts.append("Groundwork")
    if level >= 76:
        acts.append("DelicateSynthesis")
    if level >= 88:
        acts.append("PrudentSynthesis")
    if level >= 98:
        acts.append("ImmaculateMend")
    if level >= 100:
        acts.append("TrainedPerfection")
    if specialist and level >= 55:
        acts.append("CarefulObservation")
    if specialist and level >= 86:
        acts.append("HeartAndSoul")
    if specialist and level >= 96:
        acts.append("QuickInnovation")
    return acts


def run_ndjson_session(cmd: list[str], messages: list[dict]) -> list[dict]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin and proc.stdout and proc.stderr
    responses = []
    try:
        for msg in messages:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line, f"EOF from {cmd}; stderr={proc.stderr.read()}"
            responses.append(json.loads(line))
        proc.stdin.close()
        rc = proc.wait(timeout=15)
        stderr_txt = proc.stderr.read()
        assert rc == 0, f"Non-zero exit {rc} from {cmd}; stderr={stderr_txt}"
    finally:
        if proc.poll() is None:
            proc.kill()
    return responses


# Verify adapter_g1_onnx never imports torch
sys.path.insert(0, str(adapter_dir))
import adapter_g1_onnx  # noqa: E402
assert "torch" not in sys.modules, "FORBIDDEN: torch was imported!"
print("[OK] Verified adapter_g1_onnx does NOT import torch")

cases = [
    ("2.x Lv50", make_case("arr_2_0_normal_lv50", "era_bis_2_0")),
    ("6.x Lv90", make_case("ew_6_05_master_2star", "era_bis_6_0")),
    ("7.x Normal", make_case("dt_7_2_master_3star", "current_lv100")),
    ("7.55 Waterway Expert", make_case("dt_7_55_aqueduct_5star", "current_lv100", specialist_override=True)),
]

# --- 1. Test ruri-g1-onnx ---
print("\n=== Testing ruri-g1-onnx (step mode) ===")
msgs_g1 = [{"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 50, "max_sims": None, "seed": 42, "solver_args": {}}]
req_id = 1
for label, case in cases:
    ep_id = f"g1_{case['id']}#0"
    msgs_g1.append({"op": "episode_start", "req_id": req_id, "episode_id": ep_id, "case": case, "episode_seed": 1001})
    req_id += 1
    c = case["crafter"]
    legal = legal_actions_for_level(c["level"], c["manipulation"], c["specialist"], case["recipe"]["is_expert"])
    msgs_g1.append({"op": "step", "req_id": req_id, "episode_id": ep_id, "budget_ms": 50, "state": make_init_state(case), "legal_actions": legal})
    req_id += 1
    # Check Groundwork2 never selected even when Groundwork is the ONLY legal action
    if "Groundwork" in legal:
        msgs_g1.append({"op": "step", "req_id": req_id, "episode_id": ep_id, "budget_ms": 50, "state": make_init_state(case, step=2), "legal_actions": ["Groundwork"]})
        req_id += 1
    msgs_g1.append({"op": "episode_end", "req_id": req_id, "episode_id": ep_id, "outcome": "completed", "final_progress": case["recipe"]["max_progress"], "final_quality": case["recipe"]["max_quality"]})
    req_id += 1

# Edge probe: empty intersection (only TrainedFinesse & StellarSteadyHand legal -> neither in G1 36 vocab)
ww_case = cases[3][1]
msgs_g1.append({"op": "episode_start", "req_id": req_id, "episode_id": "g1_empty_probe#0", "case": ww_case, "episode_seed": 1002})
req_id += 1
msgs_g1.append({"op": "step", "req_id": req_id, "episode_id": "g1_empty_probe#0", "budget_ms": 50, "state": make_init_state(ww_case, step=8, iq=10), "legal_actions": ["TrainedFinesse", "StellarSteadyHand"]})
req_id += 1
msgs_g1.append({"op": "episode_end", "req_id": req_id, "episode_id": "g1_empty_probe#0", "outcome": "aborted", "final_progress": 0, "final_quality": 0})
msgs_g1.append({"op": "shutdown"})

resps_g1 = run_ndjson_session([str(adapter_dir / "ruri-g1-onnx")], msgs_g1)
hello = resps_g1[0]
assert hello["ok"] is True and hello["solver_id"] == "ruri-g1-onnx" and hello["mode"] == "step"
assert "MasterMend" in hello["supported_actions"] and "MastersMend" not in hello["supported_actions"]
assert "Groundwork2" not in hello["supported_actions"]
assert "TrainedFinesse" not in hello["supported_actions"]
assert "StellarSteadyHand" not in hello["supported_actions"]
print(f"  hello: solver_id={hello['solver_id']} actions={len(hello['supported_actions'])} version={hello['version']}")

idx = 1
for label, case in cases:
    r_start = resps_g1[idx]; idx += 1
    assert r_start["ok"] is True and r_start["supported"] is True
    r_step = resps_g1[idx]; idx += 1
    c = case["crafter"]
    legal = legal_actions_for_level(c["level"], c["manipulation"], c["specialist"], case["recipe"]["is_expert"])
    assert r_step["ok"] is True and r_step["action"] in legal and r_step["action"] != "Groundwork2"
    print(f"  [{label:20s}] action={r_step['action']:20s} wall_us={r_step['solve_wall_us']}")
    if "Groundwork" in legal:
        r_gw = resps_g1[idx]; idx += 1
        assert r_gw["ok"] is True and r_gw["action"] == "Groundwork"
    r_end = resps_g1[idx]; idx += 1
    assert r_end["ok"] is True

r_ep_s = resps_g1[idx]; idx += 1
assert r_ep_s["supported"] is True
r_empty = resps_g1[idx]; idx += 1
assert r_empty["ok"] is False and r_empty["action"] is None and r_empty["error"] == "empty_legal_action_intersection"
print(f"  [Empty intersection  ] ok={r_empty['ok']} action={r_empty['action']} error={r_empty['error']}")
assert resps_g1[idx]["ok"] is True  # episode_end
assert resps_g1[idx + 1]["ok"] is True  # shutdown

# --- 2. Test ruri-cs-search (100ms & 250ms tiers + unmodeled expert flag) ---
print("\n=== Testing ruri-cs-search (step mode, persistent ModelBenchmark.dll) ===")
msgs_cs = [{"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 250, "max_sims": None, "seed": 42, "solver_args": {}}]
req_id = 100
for idx_c, (label, case) in enumerate(cases):
    ep_id = f"cs_{case['id']}#0"
    budget = 100 if idx_c % 2 == 0 else 250
    msgs_cs.append({"op": "episode_start", "req_id": req_id, "episode_id": ep_id, "case": case, "episode_seed": 2001})
    req_id += 1
    c = case["crafter"]
    legal = legal_actions_for_level(c["level"], c["manipulation"], c["specialist"], case["recipe"]["is_expert"])
    msgs_cs.append({"op": "step", "req_id": req_id, "episode_id": ep_id, "budget_ms": budget, "state": make_init_state(case), "legal_actions": legal})
    req_id += 1
    msgs_cs.append({"op": "episode_end", "req_id": req_id, "episode_id": ep_id, "outcome": "completed", "final_progress": 0, "final_quality": 0})
    req_id += 1

# Unmodeled expert conditions_flag=2035 -> MUST return supported: false, reason: "unmodeled_expert_conditions_flag"
unmodeled_case = make_case("dt_7_55_aqueduct_5star", "current_lv100", specialist_override=True, conditions_flag_override=2035)
msgs_cs.append({"op": "episode_start", "req_id": req_id, "episode_id": "cs_unmodeled#0", "case": unmodeled_case, "episode_seed": 2099})
msgs_cs.append({"op": "shutdown"})

resps_cs = run_ndjson_session([str(adapter_dir / "ruri-cs-search"), "--budget-ms", "250"], msgs_cs)
hello_cs = resps_cs[0]
assert hello_cs["ok"] is True and hello_cs["solver_id"] == "ruri-cs-search" and hello_cs["mode"] == "step"
assert "TrainedFinesse" in hello_cs["supported_actions"]
print(f"  hello: solver_id={hello_cs['solver_id']} actions={len(hello_cs['supported_actions'])} version={hello_cs['version']}")

idx = 1
for idx_c, (label, case) in enumerate(cases):
    budget = 100 if idx_c % 2 == 0 else 250
    r_start = resps_cs[idx]; idx += 1
    assert r_start["ok"] is True and r_start["supported"] is True
    r_step = resps_cs[idx]; idx += 1
    assert r_step["ok"] is True, f"Step failed for {label}: {r_step}"
    print(f"  [{label:20s}] budget={budget:3d}ms action={str(r_step['action']):20s} status={r_step.get('solver_status'):10s} nodes={r_step.get('iterations')} wall_us={r_step['solve_wall_us']}")
    r_end = resps_cs[idx]; idx += 1
    assert r_end["ok"] is True

r_unm = resps_cs[idx]; idx += 1
assert r_unm["ok"] is True and r_unm["supported"] is False and r_unm["reason"] == "unmodeled_expert_conditions_flag", f"Unexpected: {r_unm}"
print(f"  [Expert flag=2035    ] supported={r_unm['supported']} reason={r_unm['reason']}")
assert resps_cs[idx]["ok"] is True  # shutdown

print("\nALL RURI-CRAFT ADAPTER SMOKE TESTS PASSED!")
PYEOF
