#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
DATASET_JSON="$BENCH_ROOT/dataset/recipes_2x_to_7x.json"
TARGET_DIR="$SCRIPT_DIR/target"
BIN="$TARGET_DIR/release/adapter-raphael"

REBUILD=0
for arg in "$@"; do
  case "$arg" in
    --rebuild) REBUILD=1 ;;
    -h|--help)
      echo "Usage: $0 [--rebuild]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 1
      ;;
  esac
done

if [ "$REBUILD" -eq 1 ] || [ ! -x "$BIN" ]; then
  echo "[build] Building adapter-raphael (release) into $TARGET_DIR ..."
  (
    cd "$SCRIPT_DIR"
    env -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE \
      CARGO_TARGET_DIR="$TARGET_DIR" \
      cargo build --release
  )
fi

python3 - "$BIN" "$DATASET_JSON" <<'PYEOF'
import json
import math
import subprocess
import sys

BIN = sys.argv[1]
DATASET_JSON = sys.argv[2]

SPEC_ACTIONS = {
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis", "Groundwork",
    "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis", "BasicTouch",
    "StandardTouch", "AdvancedTouch", "PrudentTouch", "PreparatoryTouch",
    "HastyTouch", "DaringTouch", "PreciseTouch", "RefinedTouch", "ByregotsBlessing",
    "TrainedFinesse", "DelicateSynthesis", "Veneration", "Innovation", "GreatStrides",
    "Manipulation", "WasteNot", "WasteNot2", "MasterMend", "ImmaculateMend",
    "Observe", "TricksOfTheTrade", "HeartAndSoul", "CarefulObservation",
    "TrainedPerfection", "QuickInnovation", "StellarSteadyHand",
    "FinalAppraisal", "TrainedEye", "MaterialMiracle",
}

with open(DATASET_JSON, "r", encoding="utf-8") as f:
    dataset = json.load(f)

recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles = dataset["player_stat_profiles"]


def build_case(recipe_id: str, profile_key: str, *, initial_quality: int = 0):
    r = recipes_by_id[recipe_id]
    pname = r["stat_profiles"][profile_key]
    p = profiles[pname]

    craftsmanship = p["craftsmanship"]
    control = p["control"]
    level = p["level"]

    base_prog = craftsmanship * 10.0 / r["progress_divider"] + 2.0
    base_qual = control * 10.0 / r["quality_divider"] + 35.0
    if level <= r["class_job_level"]:
        base_prog = base_prog * r["progress_modifier"] / 100.0
        base_qual = base_qual * r["quality_modifier"] / 100.0

    ssh_charges = sum(
        a.get("charges", 0)
        for a in (r.get("duty_actions") or [])
        if a.get("action_id") == 46843 or a.get("name_en") == "Stellar Steady Hand"
    )
    mm_charges = sum(
        a.get("charges", 0)
        for a in (r.get("duty_actions") or [])
        if a.get("action_id") == 41269 or a.get("name_en") == "Material Miracle"
    )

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
            "initial_quality": initial_quality,
            "max_durability": r["durability"],
            "progress_divider": r["progress_divider"],
            "quality_divider": r["quality_divider"],
            "progress_modifier": r["progress_modifier"],
            "quality_modifier": r["quality_modifier"],
            "is_expert": r["is_expert"],
            "is_collectable": r.get("always_collectable", False),
            "is_cosmic": r.get("is_cosmic", False),
            "can_hq": r.get("can_hq", True),
            "conditions_flag": r["conditions_flag"],
            "condition_model": r.get("condition_transition_model"),
            "condition_probs": r.get("condition_probs"),
            "stellar_steady_hand_charges": ssh_charges,
            "material_miracle_charges": mm_charges,
        },
        "crafter": {
            "profile_name": profile_key,
            "level": level,
            "craftsmanship": craftsmanship,
            "control": control,
            "max_cp": p["cp"],
            "manipulation": p["manipulation"],
            "specialist": p["specialist"],
            "splendorous_good_bonus": False,
            "base_progress": int(math.floor(base_prog)),
            "base_quality": int(math.floor(base_qual)),
        },
        "max_steps": 250,
    }


def run_session(cli_args, requests):
    proc = subprocess.Popen(
        [BIN, *cli_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    responses = []
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    for req in requests:
        proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, f"EOF from adapter on request {req.get('op')} {req.get('req_id')}"
        resp = json.loads(line)
        responses.append(resp)
    proc.stdin.close()
    rc = proc.wait(timeout=10)
    stderr = proc.stderr.read()
    assert rc == 0, f"Non-zero exit code {rc}; stderr:\n{stderr}"
    return responses


def assert_legal_actions(actions, case):
    assert isinstance(actions, list) and len(actions) > 0, f"Expected non-empty actions for {case['id']}"
    for a in actions:
        assert a in SPEC_ACTIONS, f"Action {a!r} is not in SPEC canonical actions"
    cr = case["crafter"]
    rec = case["recipe"]
    if not cr["manipulation"]:
        assert "Manipulation" not in actions, "Manipulation used when disabled"
    if not cr["specialist"]:
        assert "HeartAndSoul" not in actions and "QuickInnovation" not in actions, "Specialist action used when disabled"
    if rec["is_expert"] or cr["level"] < rec["class_job_level"] + 10:
        assert "TrainedEye" not in actions, "TrainedEye used when disallowed"
    if rec["stellar_steady_hand_charges"] == 0:
        assert "StellarSteadyHand" not in actions, "StellarSteadyHand used with 0 charges"


case_2x_lv50 = build_case("arr_2_0_normal_lv50", "era_bis")
case_6x_lv90_by_lv100 = build_case("ew_6_0_normal_lv90", "current_lv100")
case_7x_normal = build_case("dt_7_0_normal_lv100", "era_bis")
case_755_waterway = build_case("dt_7_55_aqueduct_5star", "era_bis")
case_7x_cosmic_ssh1 = build_case("dt_7_41_cosmic_oizys_ex_ssh1", "era_bis")
case_7x_cosmic_ssh2 = build_case("dt_7_51_cosmic_auxesia_normal_ssh2", "era_bis")
case_7x_cosmic_ssh4 = build_case("dt_7_51_cosmic_auxesia_master_ii_ssh4", "era_bis")

case_u16_overflow = json.loads(json.dumps(case_7x_normal))
case_u16_overflow["id"] = "synthetic_u16_overflow"
case_u16_overflow["recipe"]["max_quality"] = 70000
case_u16_overflow["recipe"]["target_quality"] = 70000

case_no_solution = json.loads(json.dumps(case_7x_normal))
case_no_solution["id"] = "synthetic_no_solution"
case_no_solution["recipe"]["max_progress"] = 50000
case_no_solution["recipe"]["max_durability"] = 10
case_no_solution["crafter"]["max_cp"] = 0
case_no_solution["crafter"]["base_progress"] = 10

for mode_name, cli_args, expected_solver_id in [
    ("optimal", ["--threads", "4"], "raphael-rs-optimal"),
    ("backload", ["--backload", "--threads", "4"], "raphael-rs-backload"),
]:
    print(f"=== Mode: {mode_name} ({' '.join(cli_args)}) ===")
    reqs = [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 120000, "max_sims": None, "seed": 42, "solver_args": {}},
        {"op": "solve_macro", "req_id": 1, "case": case_2x_lv50, "budget_ms": 15000},
        {"op": "solve_macro", "req_id": 2, "case": case_7x_normal, "budget_ms": 30000},
        {"op": "solve_macro", "req_id": 3, "case": case_755_waterway, "budget_ms": 30000},
        {"op": "solve_macro", "req_id": 4, "case": case_7x_cosmic_ssh2, "budget_ms": 120000},
        {"op": "solve_macro", "req_id": 5, "case": case_6x_lv90_by_lv100, "budget_ms": 10000},
        {"op": "solve_macro", "req_id": 6, "case": case_u16_overflow, "budget_ms": 5000},
        {"op": "solve_macro", "req_id": 7, "case": case_no_solution, "budget_ms": 5000},
        {"op": "shutdown"},
    ]
    resps = run_session(cli_args, reqs)

    hello_resp = resps[0]
    assert hello_resp["ok"] is True
    assert hello_resp["mode"] == "macro"
    assert hello_resp["solver_id"] == expected_solver_id, hello_resp
    assert len(hello_resp["supported_actions"]) == 35
    assert set(hello_resp["supported_actions"]).issubset(SPEC_ACTIONS)
    print(f"  hello: solver_id={hello_resp['solver_id']} actions={len(hello_resp['supported_actions'])} version={hello_resp['version']}")

    for idx, (label, case_obj) in enumerate(
        [
            ("2.x Lv50", case_2x_lv50),
            ("7.x Normal", case_7x_normal),
            ("7.55 Waterway Expert", case_755_waterway),
            ("7.x Cosmic SSH=2", case_7x_cosmic_ssh2),
            ("6.x Lv90 w/ Lv100 (TrainedEye)", case_6x_lv90_by_lv100),
        ],
        start=1,
    ):
        r = resps[idx]
        assert r["ok"] is True and r["supported"] is True, f"{label} failed: {r}"
        assert r["req_id"] == idx
        assert r.get("truncated") is not True, f"{label} unexpectedly truncated: {r}"
        assert_legal_actions(r["actions"], case_obj)
        assert isinstance(r["solve_wall_ms"], (int, float))
        assert isinstance(r["iterations"], int)
        if label.endswith("(TrainedEye)"):
            assert "TrainedEye" in r["actions"], f"Expected TrainedEye in {r['actions']}"
        print(
            f"  [{idx}] {label:32s}: steps={len(r['actions']):2d} wall={r['solve_wall_ms']:8.2f}ms "
            f"iters={r['iterations']:7d} ssh_uses={r['actions'].count('StellarSteadyHand')} first3={r['actions'][:3]}"
        )

    r_u16 = resps[6]
    assert r_u16["ok"] is True and r_u16["supported"] is False and r_u16["reason"] == "exceeds_u16_limit" and r_u16["actions"] == [], r_u16
    print(f"  [6] u16 overflow                    : supported={r_u16['supported']} reason={r_u16['reason']}")

    r_nosol = resps[7]
    assert r_nosol["ok"] is True and r_nosol["supported"] is True and r_nosol["actions"] == [], r_nosol
    print(f"  [7] NoSolution                      : supported={r_nosol['supported']} actions={r_nosol['actions']} reason={r_nosol.get('reason')}")

    r_shutdown = resps[8]
    assert r_shutdown["ok"] is True, r_shutdown
    print("  shutdown: ok=True (clean exit 0)")

print("=== Extra checks: SSH=1 & SSH=4 (unclamped u8), adversarial, timeout & memory-limit interrupts ===")
# 1) Real 7.41 Cosmic EX (SSH=1) + unclamped SSH=4 synthetic proof (requires 4 uses, impossible if clamped to 3)
case_ssh4_unclamped = {
    "id": "synthetic_ssh4_unclamped",
    "recipe": {
        "class_job_level": 100,
        "max_progress": 5000,
        "max_quality": 0,
        "target_quality": 0,
        "initial_quality": 0,
        "max_durability": 130,
        "is_expert": True,
        "stellar_steady_hand_charges": 4,
    },
    "crafter": {
        "level": 100,
        "max_cp": 0,
        "manipulation": False,
        "specialist": False,
        "base_progress": 100,
        "base_quality": 100,
    },
}
resps_ssh = run_session(
    ["--backload", "--threads", "4", "--memory-limit-mib", "4096"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 30000, "solver_args": {}},
        {"op": "solve_macro", "req_id": 100, "case": case_7x_cosmic_ssh1, "budget_ms": 30000},
        {"op": "solve_macro", "req_id": 101, "case": case_ssh4_unclamped, "budget_ms": 10000},
        {"op": "shutdown"},
    ],
)
r_ssh1 = resps_ssh[1]
assert r_ssh1["ok"] is True and r_ssh1["supported"] is True, r_ssh1
assert_legal_actions(r_ssh1["actions"], case_7x_cosmic_ssh1)
print(f"  [ssh=1 backload] steps={len(r_ssh1['actions'])} ssh_uses={r_ssh1['actions'].count('StellarSteadyHand')} wall={r_ssh1['solve_wall_ms']:.2f}ms iters={r_ssh1['iterations']}")

r_ssh4 = resps_ssh[2]
assert r_ssh4["ok"] is True and r_ssh4["supported"] is True, r_ssh4
assert_legal_actions(r_ssh4["actions"], case_ssh4_unclamped)
assert r_ssh4["actions"].count("StellarSteadyHand") == 4, f"Expected 4 SSH uses, got {r_ssh4['actions']}"
print(f"  [ssh=4 unclamped] steps={len(r_ssh4['actions'])} ssh_uses={r_ssh4['actions'].count('StellarSteadyHand')} wall={r_ssh4['solve_wall_ms']:.2f}ms iters={r_ssh4['iterations']}")

# 2) Adversarial mode + hello.threads fallback (no --threads CLI arg)
resps_adv = run_session(
    ["--backload", "--adversarial"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 2, "budget_ms": 15000, "solver_args": {}},
        {"op": "solve_macro", "req_id": 201, "case": case_7x_normal, "budget_ms": 15000},
        {"op": "shutdown"},
    ],
)
assert resps_adv[0]["solver_id"] == "raphael-rs-backload-adversarial", resps_adv[0]
assert resps_adv[1]["ok"] is True and resps_adv[1]["supported"] is True
assert_legal_actions(resps_adv[1]["actions"], case_7x_normal)
print(f"  [adversarial]    steps={len(resps_adv[1]['actions'])} wall={resps_adv[1]['solve_wall_ms']:.2f}ms iters={resps_adv[1]['iterations']}")

# 3) Hard timeout interrupt check (5ms budget on SSH=4 optimal mode)
resps_to = run_session(
    ["--threads", "4"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 5, "solver_args": {}},
        {"op": "solve_macro", "req_id": 301, "case": case_7x_cosmic_ssh4, "budget_ms": 5},
        {"op": "shutdown"},
    ],
)
r_to = resps_to[1]
assert r_to["ok"] is True and r_to["supported"] is True, r_to
assert r_to.get("truncated") is True and r_to.get("reason") == "timeout", f"Expected timeout truncation, got: {r_to}"
print(f"  [timeout 5ms]    truncated={r_to['truncated']} reason={r_to['reason']} wall={r_to['solve_wall_ms']:.2f}ms actions={len(r_to['actions'])}")

# 4) Hard memory-limit interrupt check (16 MiB limit on SSH=4 optimal mode)
resps_mem = run_session(
    ["--threads", "4", "--memory-limit-mib", "16"],
    [
        {"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 15000, "solver_args": {}},
        {"op": "solve_macro", "req_id": 401, "case": case_7x_cosmic_ssh4, "budget_ms": 15000},
        {"op": "shutdown"},
    ],
)
r_mem = resps_mem[1]
assert r_mem["ok"] is True and r_mem["supported"] is True, r_mem
assert r_mem.get("truncated") is True and r_mem.get("reason") == "memory_limit", f"Expected memory_limit truncation, got: {r_mem}"
print(f"  [memlimit 16MiB] truncated={r_mem['truncated']} reason={r_mem['reason']} wall={r_mem['solve_wall_ms']:.2f}ms actions={len(r_mem['actions'])}")

print("ALL TESTS PASSED!")
PYEOF
