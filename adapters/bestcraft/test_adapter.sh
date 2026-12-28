#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Building adapter-bestcraft ==="
"$DIR/build.sh"

BIN="$DIR/target/release/adapter-bestcraft"
if [ ! -x "$BIN" ]; then
  echo "ERROR: binary not found at $BIN" >&2
  exit 1
fi

python3 - "$DIR" "$BIN" <<'PYEOF'
import json
import subprocess
import sys
from pathlib import Path

adapter_dir = Path(sys.argv[1])
bin_path = sys.argv[2]
repo_root = adapter_dir.parents[1]
dataset = json.loads((repo_root / "dataset" / "recipes_2x_to_7x.json").read_text(encoding="utf-8"))
recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles = dataset["player_stat_profiles"]


def make_case(recipe_id: str, profile_name: str, *, specialist_override=None, max_progress_override=None, max_cp_override=None) -> dict:
    r = recipes_by_id[recipe_id]
    p = profiles[profile_name]
    level = int(p["level"])
    craft = int(p["craftsmanship"])
    ctrl = int(p["control"])
    cp = int(p["cp"]) if max_cp_override is None else int(max_cp_override)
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
            "max_progress": int(r["max_progress"]) if max_progress_override is None else int(max_progress_override),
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
            "conditions_flag": r["conditions_flag"],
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


CANONICAL_ACTIONS = {
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis", "Groundwork",
    "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis", "BasicTouch",
    "StandardTouch", "AdvancedTouch", "PrudentTouch", "PreparatoryTouch",
    "HastyTouch", "DaringTouch", "PreciseTouch", "RefinedTouch", "ByregotsBlessing",
    "TrainedFinesse", "DelicateSynthesis", "Veneration", "Innovation",
    "GreatStrides", "Manipulation", "WasteNot", "WasteNot2", "MasterMend",
    "ImmaculateMend", "Observe", "TricksOfTheTrade", "HeartAndSoul",
    "CarefulObservation", "TrainedPerfection", "QuickInnovation",
    "StellarSteadyHand", "FinalAppraisal", "TrainedEye", "MaterialMiracle",
}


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
    resps = []
    try:
        for msg in messages:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line, f"EOF from {cmd}; stderr={proc.stderr.read()}"
            resps.append(json.loads(line))
        proc.stdin.close()
        rc = proc.wait(timeout=30)
        stderr_txt = proc.stderr.read()
        assert rc == 0, f"Non-zero exit {rc} from {cmd}; stderr={stderr_txt}"
    finally:
        if proc.poll() is None:
            proc.kill()
    return resps


cases = [
    ("2.x Lv50", make_case("arr_2_0_normal_lv50", "era_bis_2_0")),
    ("6.x Lv90", make_case("ew_6_05_master_2star", "era_bis_6_0")),
    ("7.x Normal (Lv100)", make_case("dt_7_2_master_3star", "current_lv100")),
    ("7.55 Waterway Expert", make_case("dt_7_55_aqueduct_5star", "current_lv100", specialist_override=True)),
]

# --- 1. Test reflect-dp-lite (fast across all 4 eras) ---
print("\n=== Testing adapter-bestcraft --mode reflect-dp-lite ===")
msgs = [{"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 10000, "max_sims": None, "seed": 42, "solver_args": {}}]
for i, (label, c) in enumerate(cases, start=1):
    msgs.append({"op": "solve_macro", "req_id": i, "case": c, "budget_ms": 10000})
msgs.append({"op": "shutdown"})

resps = run_ndjson_session([bin_path, "--mode", "reflect-dp-lite"], msgs)
assert resps[0]["ok"] is True and resps[0]["solver_id"] == "bestcraft-reflect-dp-lite" and resps[0]["mode"] == "macro"
for i, (label, c) in enumerate(cases, start=1):
    r = resps[i]
    assert r["ok"] is True and r["supported"] is True, f"Unexpected response for {label}: {r}"
    for act in r["actions"]:
        assert act in CANONICAL_ACTIONS, f"Non-canonical action: {act}"
    print(f"  [{label:22s}] steps={len(r['actions']):2d} wall_ms={r['solve_wall_ms']:8.2f} | {r['notes']}")
assert resps[-1]["ok"] is True

# --- 2. Test reflect-dp (default: mn=true, wn=0, OOM guard <= 6 GiB) ---
print("\n=== Testing adapter-bestcraft --mode reflect-dp (default) ===")
msgs2 = [{"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 10000, "max_sims": None, "seed": 42, "solver_args": {}}]
for i, (label, c) in enumerate(cases, start=1):
    msgs2.append({"op": "solve_macro", "req_id": i, "case": c, "budget_ms": 10000})
# Boundary check A: max_progress > 65535
msgs2.append({"op": "solve_macro", "req_id": 91, "case": make_case("dt_7_2_master_3star", "current_lv100", max_progress_override=70000), "budget_ms": 10000})
# Boundary check B: DP table > 6 GiB (e.g., synthetic cp=1500 with mn=true -> ~9.3 GiB)
msgs2.append({"op": "solve_macro", "req_id": 92, "case": make_case("dt_7_2_master_3star", "current_lv100", max_cp_override=1500), "budget_ms": 10000})
msgs2.append({"op": "shutdown"})

resps2 = run_ndjson_session([bin_path, "--mode", "reflect-dp"], msgs2)
assert resps2[0]["ok"] is True and resps2[0]["solver_id"] == "bestcraft-reflect-dp"
for i, (label, c) in enumerate(cases, start=1):
    r = resps2[i]
    assert r["ok"] is True and r["supported"] is True, f"Unexpected response for {label}: {r}"
    for act in r["actions"]:
        assert act in CANONICAL_ACTIONS, f"Non-canonical action: {act}"
    print(f"  [{label:22s}] steps={len(r['actions']):2d} wall_ms={r['solve_wall_ms']:8.2f} | {r['notes']}")

r_u16 = resps2[5]
assert r_u16["ok"] is True and r_u16["supported"] is False and r_u16["reason"] == "max_progress_exceeds_u16", r_u16
print(f"  [max_progress=70000    ] supported={r_u16['supported']} reason={r_u16['reason']}")

r_oom = resps2[6]
assert r_oom["ok"] is True and r_oom["supported"] is False and r_oom["reason"] == "dp_table_exceeds_memory_limit", r_oom
print(f"  [DP > 6 GiB guard      ] supported={r_oom['supported']} reason={r_oom['reason']} ({r_oom['notes']})")
assert resps2[-1]["ok"] is True

# --- 3. Test --reject-expert option ---
print("\n=== Testing adapter-bestcraft --reject-expert ===")
resps3 = run_ndjson_session(
    [bin_path, "--mode", "reflect-dp-lite", "--reject-expert"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 10000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": cases[3][1], "budget_ms": 10000},
        {"op": "shutdown"},
    ],
)
assert resps3[1]["ok"] is True and resps3[1]["supported"] is False and resps3[1]["reason"] == "deterministic_white_orb_only", resps3[1]
print(f"  [Expert w/ --reject    ] supported={resps3[1]['supported']} reason={resps3[1]['reason']}")

# --- 4. Test --mode dfs (depth capped <= 5) ---
print("\n=== Testing adapter-bestcraft --mode dfs (depth=4) ===")
resps4 = run_ndjson_session(
    [bin_path, "--mode", "dfs", "--depth", "4"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 1, "budget_ms": 10000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": cases[0][1], "budget_ms": 10000},
        {"op": "solve_macro", "req_id": 2, "case": cases[3][1], "budget_ms": 10000},
        {"op": "shutdown"},
    ],
)
assert resps4[0]["ok"] is True and resps4[0]["solver_id"] == "bestcraft-dfs"
for idx, lbl in [(1, "2.x Lv50"), (2, "7.55 Waterway Expert")]:
    r = resps4[idx]
    assert r["ok"] is True and r["supported"] is True
    for act in r["actions"]:
        assert act in CANONICAL_ACTIONS, f"Non-canonical action: {act}"
    print(f"  [{lbl:22s}] steps={len(r['actions']):2d} wall_ms={r['solve_wall_ms']:8.2f} actions={r['actions']} | {r['notes']}")
assert resps4[-1]["ok"] is True

print("\nALL BESTCRAFT ADAPTER SMOKE TESTS PASSED!")
PYEOF
