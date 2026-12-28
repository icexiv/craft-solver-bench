#!/usr/bin/env bash
set -euo pipefail

# End-to-end NDJSON v1 smoke test for adapter-icexiv
# Verifies pure-rl, sh-det, puct, and heuristic across:
#   1) 7.x normal Lv100 recipe (dt_7_0_normal_lv100) + extended action filtering
#   2) 7.55 Waterway expert recipe (dt_7_55_aqueduct_5star, robust_hmm + sturdy_streak)
#   3) 2.x Lv50 recipe (arr_2_0_normal_lv50, standard_markov, Lv50 crafter)
#   4) 7.41 Cosmic Steady Hand recipe (dt_7_41_cosmic_oizys_explus_iii, steady_hand_charges/left + robust_hmm)
# Also verifies single-step budget_ms=0 override on sh-det/puct and clean exit 0 on shutdown.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${BENCH_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
if [[ -z "${ICEXIV_CRAFT_DIR:-}" ]]; then
  if [[ -d "$BENCH_ROOT/solvers/icexiv-craft/repo" ]]; then
    ICEXIV_CRAFT_DIR="$BENCH_ROOT/solvers/icexiv-craft/repo"
  else
    ICEXIV_CRAFT_DIR="$BENCH_ROOT/../icexiv-craft"
  fi
fi
WEIGHTS_PATH="${WEIGHTS_PATH:-$BENCH_ROOT/solvers/icexiv-craft/weights/craft-rl-v1.icxv}"
DATASET_PATH="${DATASET_PATH:-$BENCH_ROOT/dataset/recipes_2x_to_7x.json}"
TARGET_DIR="${CARGO_TARGET_DIR:-$SCRIPT_DIR/target}"
BIN="$TARGET_DIR/release/adapter-icexiv"

if [[ ! -d "$ICEXIV_CRAFT_DIR" ]]; then
  echo "error: icexiv-craft repo not found at $ICEXIV_CRAFT_DIR (set ICEXIV_CRAFT_DIR=/path/to/icexiv-craft)" >&2
  exit 1
fi

if [[ ! -x "$BIN" ]]; then
  echo "[build] building generic release adapter-icexiv into $TARGET_DIR ..." >&2
  env -u RUSTFLAGS -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE \
    CARGO_TARGET_DIR="$TARGET_DIR" \
    cargo build --manifest-path "$SCRIPT_DIR/Cargo.toml" --release --bin adapter-icexiv
fi

if [[ ! -f "$WEIGHTS_PATH" ]]; then
  echo "error: weights file not found: $WEIGHTS_PATH" >&2
  exit 1
fi

if [[ ! -f "$DATASET_PATH" ]]; then
  echo "error: dataset file not found: $DATASET_PATH" >&2
  exit 1
fi

python3 - "$BIN" "$WEIGHTS_PATH" "$DATASET_PATH" <<'PY'
import json
import subprocess
import sys

bin_path, weights_path, dataset_path = sys.argv[1:4]

with open(dataset_path, "r", encoding="utf-8") as f:
    dataset = json.load(f)

recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles = dataset["player_stat_profiles"]

CORE_35 = {
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis", "Groundwork",
    "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis", "BasicTouch",
    "StandardTouch", "AdvancedTouch", "PrudentTouch", "PreparatoryTouch",
    "HastyTouch", "DaringTouch", "PreciseTouch", "RefinedTouch", "ByregotsBlessing",
    "TrainedFinesse", "DelicateSynthesis", "Veneration", "Innovation", "GreatStrides",
    "Manipulation", "WasteNot", "WasteNot2", "MasterMend", "ImmaculateMend",
    "Observe", "TricksOfTheTrade", "HeartAndSoul", "CarefulObservation",
    "TrainedPerfection", "QuickInnovation", "StellarSteadyHand",
}
EXTENDED_3 = {"FinalAppraisal", "TrainedEye", "MaterialMiracle"}
ALL_38 = CORE_35 | EXTENDED_3

def compute_base_eff(craftsmanship, control, c_lv, r_lv, p_div, q_div, p_mod, q_mod):
    bp = craftsmanship * 10.0 / max(1, p_div) + 2.0
    bq = control * 10.0 / max(1, q_div) + 35.0
    if c_lv <= r_lv:
        bp = bp * p_mod / 100.0
        bq = bq * q_mod / 100.0
    return max(1, int(bp)), max(1, int(bq))

def build_case(recipe_id, profile_key, override_model=None):
    r = recipes_by_id[recipe_id]
    p = profiles[profile_key]
    ssh = 0
    mm = 0
    for da in r.get("duty_actions") or []:
        if da.get("action_id") == 46843:
            ssh = da.get("charges", 0)
        elif da.get("action_id") == 41269:
            mm = da.get("charges", 0)
    bp, bq = compute_base_eff(
        p["craftsmanship"], p["control"], p["level"], r["class_job_level"],
        r["progress_divider"], r["quality_divider"], r["progress_modifier"], r["quality_modifier"],
    )
    gt = r.get("grade_thresholds")
    if isinstance(gt, dict):
        if "quality_tiers" in gt:
            gt_out = gt["quality_tiers"]
        elif gt.get("target_quality"):
            t = gt["target_quality"]
            gt_out = [t, t, t]
        else:
            gt_out = None
    else:
        gt_out = gt
    cond_model = override_model or r.get("condition_transition_model", "standard_markov")
    if cond_model == "robust_2turn_hmm":
        cond_model = "robust_hmm"
    return {
        "id": r["id"],
        "recipe_id": r["recipe_id"],
        "name_zh": r["name_zh"],
        "name_en": r["name_en"],
        "patch": r["patch"],
        "expansion": r["expansion"],
        "category": r["category"],
        "recipe": {
            "job": r["job"],
            "recipe_level": r["recipe_level"],
            "class_job_level": r["class_job_level"],
            "stars": r["stars"],
            "max_progress": r["max_progress"],
            "max_quality": r["max_quality"],
            "target_quality": r["target_quality"],
            "min_quality": r["min_quality"],
            "grade_thresholds": gt_out,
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
            "condition_model": cond_model,
            "condition_probs": r["condition_probs"],
            "stellar_steady_hand_charges": ssh,
            "material_miracle_charges": mm,
        },
        "crafter": {
            "profile_name": profile_key,
            "level": p["level"],
            "craftsmanship": p["craftsmanship"],
            "control": p["control"],
            "max_cp": p["cp"],
            "manipulation": p["manipulation"],
            "specialist": p["specialist"],
            "splendorous_good_bonus": False,
            "base_progress": bp,
            "base_quality": bq,
        },
        "max_steps": 250,
    }

def make_step_state(case, step=1, condition="Normal", sturdy_streak=0, steady_hand_left=0, steady_hand_charges=None, inner_quiet=0, progress=0, quality=0, durability=None, cp=None):
    c = case["crafter"]
    r = case["recipe"]
    if durability is None:
        durability = r["max_durability"]
    if cp is None:
        cp = c["max_cp"]
    if steady_hand_charges is None:
        steady_hand_charges = r["stellar_steady_hand_charges"]
    return {
        "step": step,
        "durability": durability,
        "progress": progress,
        "quality": quality,
        "cp": cp,
        "condition": condition,
        "sturdy_streak": sturdy_streak,
        "steady_hand_left": steady_hand_left,
        "steady_hand_charges": steady_hand_charges,
        "material_miracle_left": 0,
        "material_miracle_charges": r["material_miracle_charges"],
        "previous_action": None,
        "buffs": {
            "inner_quiet": inner_quiet,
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
            "heart_and_soul_available": c["specialist"] and c["level"] >= 86,
            "heart_and_soul_active": False,
            "quick_innovation_available": c["specialist"] and c["level"] >= 96,
            "careful_observation_charges": 3 if (c["specialist"] and c["level"] >= 55) else 0,
        },
    }

def legal_actions_for(case, state, include_extended=True):
    lv = case["crafter"]["level"]
    step = state["step"]
    spec = case["crafter"]["specialist"]
    manip = case["crafter"]["manipulation"]
    acts = ["BasicSynthesis", "BasicTouch", "MasterMend", "RapidSynthesis", "HastyTouch",
            "Observe", "WasteNot", "Veneration", "StandardTouch", "GreatStrides", "Innovation",
            "WasteNot2"]
    if state["buffs"]["inner_quiet"] >= 1 and lv >= 50:
        acts.append("ByregotsBlessing")
    if state["condition"] in ("Good", "Excellent"):
        acts.append("TricksOfTheTrade")
        if lv >= 53:
            acts.append("PreciseTouch")
        if lv >= 78:
            acts.append("IntensiveSynthesis")
    if step == 1 and lv >= 54:
        acts.append("MuscleMemory")
    if step == 1 and lv >= 69:
        acts.append("Reflect")
    if lv >= 62:
        acts.append("CarefulSynthesis")
    if manip and lv >= 65:
        acts.append("Manipulation")
    if lv >= 66:
        acts.append("PrudentTouch")
    if lv >= 68:
        acts.append("AdvancedTouch")
    if lv >= 71:
        acts.append("PreparatoryTouch")
    if lv >= 72:
        acts.append("Groundwork")
    if lv >= 76:
        acts.append("DelicateSynthesis")
    if lv >= 88:
        acts.append("PrudentSynthesis")
    if lv >= 98:
        acts.append("ImmaculateMend")
    if lv >= 100 and state["buffs"]["trained_perfection_available"]:
        acts.append("TrainedPerfection")
    if spec and lv >= 55 and state["buffs"]["careful_observation_charges"] > 0:
        acts.append("CarefulObservation")
    if spec and lv >= 86 and state["buffs"]["heart_and_soul_available"]:
        acts.append("HeartAndSoul")
    if spec and lv >= 96 and state["buffs"]["quick_innovation_available"]:
        acts.append("QuickInnovation")
    if state["steady_hand_charges"] > 0 and lv >= 90:
        acts.append("StellarSteadyHand")
    if include_extended:
        acts.append("FinalAppraisal")
        if step == 1 and not case["recipe"]["is_expert"] and lv >= 80 and (lv - case["recipe"]["class_job_level"]) >= 10:
            acts.append("TrainedEye")
        if state["material_miracle_charges"] > 0:
            acts.append("MaterialMiracle")
    return acts

def send_recv(proc, obj):
    line = json.dumps(obj, separators=(",", ":")) + "\n"
    proc.stdin.write(line)
    proc.stdin.flush()
    resp_line = proc.stdout.readline()
    assert resp_line, f"unexpected EOF waiting for response to {obj.get('op')}"
    return json.loads(resp_line)

test_cases = [
    ("normal_7x", build_case("dt_7_0_normal_lv100", "era_bis_7_0")),
    ("waterway_755", build_case("dt_7_55_aqueduct_5star", "era_bis_7_3")),
    ("lv50_2x", build_case("arr_2_0_normal_lv50", "era_bis_2_0")),
    ("cosmic_ssh_741", build_case("dt_7_41_cosmic_oizys_explus_iii", "era_bis_7_3")),
]

engines = [
    ("pure-rl", ["--engine", "pure-rl", "--weights", weights_path, "--threads", "1", "--speed-pref", "auto"], None, None, 1),
    ("sh-det", ["--engine", "sh-det", "--weights", weights_path, "--budget-ms", "20", "--max-sims", "64", "--threads", "1", "--speed-pref", "auto", "--collectible-goal", "multi-tier"], 20, 64, 1),
    ("puct", ["--engine", "puct", "--weights", weights_path, "--budget-ms", "20", "--threads", "1", "--speed-pref", "0.5", "--collectible-goal", "top-tier"], 20, None, 1),
    ("puct-4t", ["--engine", "puct", "--weights", weights_path, "--budget-ms", "20", "--threads", "4"], 20, None, 4),
    ("heuristic", ["--engine", "heuristic", "--budget-ms", "25", "--threads", "1"], 25, None, 1),
]

for eng_name, cli_args, hello_budget, hello_max_sims, hello_threads in engines:
    proc = subprocess.Popen(
        [bin_path, *cli_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        hello_resp = send_recv(proc, {
            "op": "hello",
            "protocol_version": 1,
            "threads": hello_threads,
            "budget_ms": hello_budget,
            "max_sims": hello_max_sims,
            "seed": 42,
            "solver_args": {},
        })
        assert hello_resp["ok"] is True, f"{eng_name} hello failed: {hello_resp}"
        assert hello_resp["mode"] == "step"
        assert hello_resp["device"] == "cpu"
        assert hello_resp["version"] == "0.3.0", f"unexpected version: {hello_resp['version']}"
        assert len(hello_resp["supported_actions"]) == 38, f"expected 38 actions, got {len(hello_resp['supported_actions'])}"
        assert set(hello_resp["supported_actions"]) == ALL_38

        req_id = 1
        for label, case in test_cases:
            ep_id = f"{eng_name}:{label}#0"
            start_resp = send_recv(proc, {
                "op": "episode_start",
                "req_id": req_id,
                "episode_id": ep_id,
                "case": case,
                "episode_seed": 10001 + req_id,
            })
            req_id += 1
            assert start_resp["ok"] is True and start_resp["supported"] is True, (
                f"{eng_name}/{label} episode_start failed: {start_resp}"
            )

            # Step 1: initial Normal state (with extended actions in legal_actions)
            st1 = make_step_state(case, step=1, condition="Normal")
            leg1 = legal_actions_for(case, st1, include_extended=True)
            r1 = send_recv(proc, {
                "op": "step",
                "req_id": req_id,
                "episode_id": ep_id,
                "budget_ms": hello_budget,
                "state": st1,
                "legal_actions": leg1,
            })
            req_id += 1
            assert r1["ok"] is True, f"{eng_name}/{label} step1 error: {r1}"
            assert r1["action"] in leg1, f"{eng_name}/{label} step1 illegal action: {r1['action']}"
            assert r1["action"] in ALL_38, f"{eng_name}/{label} step1 returned unknown action: {r1['action']}"

            # Step 2: mid-craft state testing sturdy_streak / steady_hand_left / 0ms budget override
            cond2 = "Sturdy" if case["recipe"]["condition_model"] == "robust_hmm" else "Good"
            streak2 = 2 if cond2 == "Sturdy" else 0
            sh_left2 = 2 if case["recipe"]["stellar_steady_hand_charges"] > 0 else 0
            sh_chg2 = max(0, case["recipe"]["stellar_steady_hand_charges"] - (1 if sh_left2 > 0 else 0))
            st2 = make_step_state(
                case,
                step=4,
                condition=cond2,
                sturdy_streak=streak2,
                steady_hand_left=sh_left2,
                steady_hand_charges=sh_chg2,
                inner_quiet=3,
                progress=case["recipe"]["max_progress"] // 4,
                quality=case["recipe"]["max_quality"] // 5,
                durability=max(10, case["recipe"]["max_durability"] - 20),
                cp=max(50, case["crafter"]["max_cp"] - 120),
            )
            leg2 = legal_actions_for(case, st2, include_extended=True)
            step2_budget = 0 if eng_name in ("sh-det", "puct") and label == "normal_7x" else hello_budget
            r2 = send_recv(proc, {
                "op": "step",
                "req_id": req_id,
                "episode_id": ep_id,
                "budget_ms": step2_budget,
                "state": st2,
                "legal_actions": leg2,
            })
            req_id += 1
            assert r2["ok"] is True, f"{eng_name}/{label} step2 error: {r2}"
            assert r2["action"] in leg2 and r2["action"] in ALL_38, (
                f"{eng_name}/{label} step2 illegal action: {r2['action']}"
            )
            if step2_budget == 0:
                assert r2["iterations"] == 0, f"expected 0 iterations for 0ms step, got {r2}"

            # Step 2b: consecutive search step on the same episode (exercises cross-step tree reuse)
            st2b = make_step_state(
                case,
                step=5,
                condition="Normal",
                sturdy_streak=0,
                steady_hand_left=max(0, sh_left2 - 1),
                steady_hand_charges=sh_chg2,
                inner_quiet=min(10, 4),
                progress=case["recipe"]["max_progress"] // 3,
                quality=case["recipe"]["max_quality"] // 4,
                durability=max(10, case["recipe"]["max_durability"] - 30),
                cp=max(40, case["crafter"]["max_cp"] - 140),
            )
            leg2b = legal_actions_for(case, st2b, include_extended=True)
            r2b = send_recv(proc, {
                "op": "step",
                "req_id": req_id,
                "episode_id": ep_id,
                "budget_ms": hello_budget,
                "state": st2b,
                "legal_actions": leg2b,
            })
            req_id += 1
            assert r2b["ok"] is True and r2b["action"] in leg2b and r2b["action"] in ALL_38, (
                f"{eng_name}/{label} step2b reuse failed: {r2b}"
            )

            # Step 3: narrow legal_actions subset (verifies strict legal_actions filtering!)
            narrow_leg = ["FinalAppraisal", "Observe", "BasicSynthesis"]
            r3 = send_recv(proc, {
                "op": "step",
                "req_id": req_id,
                "episode_id": ep_id,
                "budget_ms": 0,
                "max_sims": 0,
                "state": st2,
                "legal_actions": narrow_leg,
            })
            req_id += 1
            assert r3["ok"] is True and r3["action"] in ("FinalAppraisal", "Observe", "BasicSynthesis"), (
                f"{eng_name}/{label} narrow legal filter failed: {r3}"
            )

            end_resp = send_recv(proc, {
                "op": "episode_end",
                "req_id": req_id,
                "episode_id": ep_id,
                "outcome": "completed",
                "final_progress": case["recipe"]["max_progress"],
                "final_quality": case["recipe"]["max_quality"],
            })
            req_id += 1
            assert end_resp["ok"] is True

            print(
                f"[PASS] engine={eng_name:<9} case={label:<14} "
                f"s1={r1['action']:<18}({r1['solve_wall_us']:>6}us, it={r1['iterations']:<5}) "
                f"s2={r2['action']:<18}({r2['solve_wall_us']:>6}us, it={r2['iterations']:<5}) "
                f"narrow={r3['action']}"
            )

        # Also test unsupported level boundary -> supported: false
        bad_case = build_case("arr_2_0_normal_lv50", "era_bis_2_0")
        bad_case["crafter"]["level"] = 105
        bad_resp = send_recv(proc, {
            "op": "episode_start",
            "req_id": req_id,
            "episode_id": f"{eng_name}:bad_lv",
            "case": bad_case,
        })
        assert bad_resp["ok"] is True and bad_resp["supported"] is False and bad_resp.get("reason"), (
            f"expected supported:false for level 105, got {bad_resp}"
        )

        # Shutdown -> clean exit 0
        shut_resp = send_recv(proc, {"op": "shutdown"})
        assert shut_resp["ok"] is True
        proc.stdin.close()
        rc = proc.wait(timeout=5)
        stderr_txt = proc.stderr.read().strip()
        assert rc == 0, f"{eng_name} exited with {rc}, stderr:\n{stderr_txt}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

print("[ALL PASS] adapter-icexiv NDJSON v1 smoke test succeeded across all engines and recipes!")
PY
