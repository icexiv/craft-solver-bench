#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="$(cd "$ROOT_DIR/../.." && pwd)"
REPO_DIR="$BENCH_DIR/solvers/artisan/repo"

echo "[test_adapter] 1. Building ArtisanAdapter..."
"$ROOT_DIR/build.sh"

echo "[test_adapter] 2. Verifying solvers/artisan/repo is untouched..."
if [ -n "$(git -C "$REPO_DIR" status --porcelain)" ]; then
  echo "FAIL: solvers/artisan/repo has local modifications!" >&2
  git -C "$REPO_DIR" status --short >&2
  exit 1
fi
echo "  OK: upstream repo is clean."

echo "[test_adapter] 3. Running NDJSON v1 protocol tests..."
python3 - "$ROOT_DIR/run.sh" "$BENCH_DIR/dataset/recipes_2x_to_7x.json" <<'PY'
import json
import math
import random
import subprocess
import sys

RUN_SH = sys.argv[1]
DATASET_PATH = sys.argv[2]

CANONICAL_ACTIONS = {
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis", "Groundwork",
    "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis",
    "BasicTouch", "StandardTouch", "AdvancedTouch", "PrudentTouch", "PreparatoryTouch",
    "HastyTouch", "DaringTouch", "PreciseTouch", "RefinedTouch",
    "ByregotsBlessing", "TrainedFinesse", "DelicateSynthesis",
    "Veneration", "Innovation", "GreatStrides", "Manipulation",
    "WasteNot", "WasteNot2", "MasterMend", "ImmaculateMend",
    "Observe", "TricksOfTheTrade", "HeartAndSoul", "CarefulObservation",
    "TrainedPerfection", "QuickInnovation", "StellarSteadyHand",
    "FinalAppraisal", "TrainedEye", "MaterialMiracle",
}

MIN_LEVEL = {
    "BasicSynthesis": 1, "BasicTouch": 5, "MasterMend": 7, "HastyTouch": 9,
    "RapidSynthesis": 9, "Observe": 13, "TricksOfTheTrade": 13, "WasteNot": 15,
    "Veneration": 15, "StandardTouch": 18, "GreatStrides": 21, "Innovation": 26,
    "FinalAppraisal": 42, "WasteNot2": 47, "ByregotsBlessing": 50, "PreciseTouch": 53,
    "MuscleMemory": 54, "CarefulObservation": 55, "CarefulSynthesis": 62, "Manipulation": 65,
    "PrudentTouch": 66, "AdvancedTouch": 68, "Reflect": 69, "PreparatoryTouch": 71,
    "Groundwork": 72, "DelicateSynthesis": 76, "IntensiveSynthesis": 78, "TrainedEye": 80,
    "HeartAndSoul": 86, "PrudentSynthesis": 88, "TrainedFinesse": 90, "RefinedTouch": 92,
    "DaringTouch": 96, "QuickInnovation": 96, "ImmaculateMend": 98, "TrainedPerfection": 100,
    "MaterialMiracle": 1, "StellarSteadyHand": 1,
}

BASE_CP = {
    "CarefulSynthesis": 7, "Groundwork": 18, "IntensiveSynthesis": 6, "PrudentSynthesis": 18,
    "MuscleMemory": 6, "BasicTouch": 18, "StandardTouch": 32, "AdvancedTouch": 46,
    "PreparatoryTouch": 40, "PreciseTouch": 18, "PrudentTouch": 25, "TrainedFinesse": 32,
    "Reflect": 6, "ByregotsBlessing": 24, "TrainedEye": 250, "DelicateSynthesis": 32,
    "Veneration": 18, "Innovation": 18, "GreatStrides": 32, "MasterMend": 88,
    "Manipulation": 96, "WasteNot": 56, "WasteNot2": 98, "Observe": 7,
    "FinalAppraisal": 1, "RefinedTouch": 24, "ImmaculateMend": 112,
}

SKIP_UPDATES = {"CarefulObservation", "FinalAppraisal", "HeartAndSoul", "MaterialMiracle", "QuickInnovation"}


def load_dataset():
    with open(DATASET_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    by_id = {r["id"]: r for r in data["recipes"]}
    return by_id, data["player_stat_profiles"]


def make_case(raw_recipe, raw_profile, *, specialist_override=None, manipulation_override=None,
              flags_override=None, probs_override=None):
    lv = raw_profile["level"]
    craft = raw_profile["craftsmanship"]
    ctrl = raw_profile["control"]
    max_cp = raw_profile.get("max_cp", raw_profile.get("cp"))
    manip = raw_profile["manipulation"] if manipulation_override is None else manipulation_override
    spec = raw_profile.get("specialist", False) if specialist_override is None else specialist_override

    base_p = int(craft * 10 / raw_recipe["progress_divider"] + 2)
    if lv <= raw_recipe["class_job_level"]:
        base_p = int(base_p * raw_recipe["progress_modifier"] / 100)
    base_q = int(ctrl * 10 / raw_recipe["quality_divider"] + 35)
    if lv <= raw_recipe["class_job_level"]:
        base_q = int(base_q * raw_recipe["quality_modifier"] / 100)

    sh_charges = 0
    mm_charges = 0
    for d in raw_recipe.get("duty_actions") or []:
        if d.get("name_en") == "Stellar Steady Hand":
            sh_charges = d.get("charges", 0)
        elif d.get("name_en") == "Material Miracle":
            mm_charges = d.get("charges", 0)

    gt = raw_recipe.get("grade_thresholds")
    grade_list = None
    if isinstance(gt, dict):
        if "quality_tiers" in gt:
            grade_list = gt["quality_tiers"]
        elif gt.get("type") == "hard_threshold":
            t = gt["target_quality"]
            grade_list = [t, t, t]
    elif isinstance(gt, list):
        grade_list = gt

    return {
        "id": raw_recipe["id"],
        "recipe_id": raw_recipe["recipe_id"],
        "name_zh": raw_recipe["name_zh"],
        "name_en": raw_recipe["name_en"],
        "patch": raw_recipe["patch"],
        "expansion": raw_recipe["expansion"],
        "category": raw_recipe["category"],
        "highlight_zone": raw_recipe.get("highlight_zone"),
        "recipe": {
            "job": raw_recipe["job"],
            "recipe_level": raw_recipe["recipe_level"],
            "class_job_level": raw_recipe["class_job_level"],
            "stars": raw_recipe["stars"],
            "max_progress": raw_recipe["max_progress"],
            "max_quality": raw_recipe["max_quality"],
            "target_quality": raw_recipe["target_quality"],
            "min_quality": raw_recipe["min_quality"],
            "grade_thresholds": grade_list,
            "initial_quality": 0,
            "max_durability": raw_recipe["durability"],
            "progress_divider": raw_recipe["progress_divider"],
            "quality_divider": raw_recipe["quality_divider"],
            "progress_modifier": raw_recipe["progress_modifier"],
            "quality_modifier": raw_recipe["quality_modifier"],
            "is_expert": raw_recipe["is_expert"],
            "is_collectable": raw_recipe["always_collectable"],
            "is_cosmic": raw_recipe["is_cosmic"],
            "can_hq": raw_recipe["can_hq"],
            "conditions_flag": raw_recipe["conditions_flag"] if flags_override is None else flags_override,
            "condition_model": raw_recipe["condition_transition_model"],
            "condition_probs": raw_recipe["condition_probs"] if probs_override is None else probs_override,
            "stellar_steady_hand_charges": sh_charges,
            "material_miracle_charges": mm_charges,
        },
        "crafter": {
            "profile_name": raw_profile.get("name", "test"),
            "level": lv,
            "craftsmanship": craft,
            "control": ctrl,
            "max_cp": max_cp,
            "manipulation": manip,
            "specialist": spec,
            "splendorous_good_bonus": False,
            "base_progress": base_p,
            "base_quality": base_q,
        },
        "max_steps": 250,
    }


class MiniSim:
    """Minimal faithful FFXIV crafting simulator for validating adapter actions."""

    def __init__(self, case, seed=12345):
        self.case = case
        self.r = case["recipe"]
        self.c = case["crafter"]
        self.rng = random.Random(seed)
        self.step = 1
        self.durability = self.r["max_durability"]
        self.progress = 0
        self.quality = self.r["initial_quality"]
        self.cp = self.c["max_cp"]
        self.hidden_cond = "Normal"
        self.sturdy_streak = 0
        self.steady_hand_left = 0
        self.steady_hand_charges = self.r["stellar_steady_hand_charges"]
        self.mm_left = 0
        self.mm_charges = self.r["material_miracle_charges"]
        self.prev_action = None
        self.iq = 0
        self.waste_not = 0
        self.innovation = 0
        self.veneration = 0
        self.great_strides = 0
        self.muscle_memory = 0
        self.manipulation = 0
        self.final_appraisal = 0
        self.combo = "None"
        self.expedience = False
        self.tp_avail = self.c["level"] >= 100
        self.tp_active = False
        self.hs_avail = self.c["specialist"] and self.c["level"] >= 86
        self.hs_active = False
        self.qi_avail = self.c["specialist"] and self.c["level"] >= 96
        self.co_charges = 3 if (self.c["specialist"] and self.c["level"] >= 55) else 0

    @property
    def observable_cond(self):
        return "Sturdy" if self.hidden_cond == "Robust" else self.hidden_cond

    def cp_cost(self, act):
        cost = BASE_CP.get(act, 0)
        if act == "StandardTouch" and self.combo == "BasicTouch":
            cost = 18
        elif act == "AdvancedTouch" and self.combo in ("StandardTouch", "Observe"):
            cost = 18
        if self.observable_cond == "Pliant":
            cost -= cost // 2
        return cost

    def dura_cost(self, act):
        if self.tp_active:
            return 0
        if act in ("Groundwork", "PreparatoryTouch"):
            cost = 20
        elif act in ("PrudentSynthesis", "PrudentTouch"):
            cost = 5
        elif act in (
            "BasicSynthesis", "CarefulSynthesis", "RapidSynthesis", "IntensiveSynthesis",
            "MuscleMemory", "BasicTouch", "StandardTouch", "AdvancedTouch", "HastyTouch",
            "DaringTouch", "PreciseTouch", "Reflect", "RefinedTouch", "ByregotsBlessing",
            "DelicateSynthesis",
        ):
            cost = 10
        else:
            cost = 0
        if self.waste_not > 0:
            cost -= cost // 2
        if self.observable_cond == "Sturdy":
            cost -= cost // 2
        return cost

    def can_use(self, act):
        if self.c["level"] < MIN_LEVEL[act]:
            return False
        if self.cp < self.cp_cost(act):
            return False
        if act in ("IntensiveSynthesis", "PreciseTouch", "TricksOfTheTrade"):
            return self.observable_cond in ("Good", "Excellent") or self.hs_active
        if act in ("PrudentSynthesis", "PrudentTouch"):
            return self.waste_not == 0
        if act in ("MuscleMemory", "Reflect"):
            return self.step == 1
        if act == "TrainedFinesse":
            return self.iq == 10
        if act == "ByregotsBlessing":
            return self.iq > 0
        if act == "TrainedEye":
            return (not self.r["is_expert"]) and self.c["level"] >= self.r["class_job_level"] + 10 and self.step == 1
        if act == "Manipulation":
            return self.c["manipulation"]
        if act == "CarefulObservation":
            return self.co_charges > 0
        if act == "HeartAndSoul":
            return self.hs_avail
        if act == "TrainedPerfection":
            return self.tp_avail
        if act == "DaringTouch":
            return self.expedience
        if act == "QuickInnovation":
            return self.qi_avail and self.innovation == 0
        if act == "MaterialMiracle":
            return self.mm_charges > 0 and self.mm_left == 0
        if act == "StellarSteadyHand":
            return self.steady_hand_charges > 0
        return True

    def legal_actions(self):
        return sorted([a for a in CANONICAL_ACTIONS if self.can_use(a)])

    def to_protocol_state(self):
        return {
            "step": self.step,
            "durability": self.durability,
            "progress": self.progress,
            "quality": self.quality,
            "cp": self.cp,
            "condition": self.observable_cond,
            "sturdy_streak": self.sturdy_streak,
            "steady_hand_left": self.steady_hand_left,
            "steady_hand_charges": self.steady_hand_charges,
            "material_miracle_left": self.mm_left,
            "material_miracle_charges": self.mm_charges,
            "previous_action": self.prev_action,
            "buffs": {
                "inner_quiet": self.iq,
                "waste_not": self.waste_not,
                "innovation": self.innovation,
                "veneration": self.veneration,
                "great_strides": self.great_strides,
                "muscle_memory": self.muscle_memory,
                "manipulation": self.manipulation,
                "final_appraisal": self.final_appraisal,
                "combo": self.combo,
                "expedience": self.expedience,
                "trained_perfection_available": self.tp_avail,
                "trained_perfection_active": self.tp_active,
                "heart_and_soul_available": self.hs_avail,
                "heart_and_soul_active": self.hs_active,
                "quick_innovation_available": self.qi_avail,
                "careful_observation_charges": self.co_charges,
            },
        }

    def is_done(self):
        return self.progress >= self.r["max_progress"] or self.durability <= 0

    def _roll_condition(self):
        if self.mm_left > 0:
            return self.rng.choice(["Good", "Centered", "Sturdy", "Pliant", "Malleable", "Primed"])
        if self.hidden_cond == "Excellent":
            return "Poor"
        if self.hidden_cond == "Poor":
            return "Normal"
        if self.hidden_cond == "GoodOmen":
            return "Good"
        if self.hidden_cond == "Robust":
            return "Sturdy"
        if not self.r["is_expert"] and self.hidden_cond == "Good":
            return "Normal"
        roll = self.rng.random()
        acc = 0.0
        for cond, p in self.r["condition_probs"].items():
            if cond == "Normal":
                continue
            acc += p
            if roll < acc:
                return cond
        return "Normal"

    def apply(self, act):
        assert self.can_use(act), f"Illegal action {act} at step {self.step}, state={self.to_protocol_state()}"
        cp_cost = self.cp_cost(act)
        dura_cost = self.dura_cost(act)
        base_dura_nonzero = act in (
            "BasicSynthesis", "CarefulSynthesis", "RapidSynthesis", "IntensiveSynthesis",
            "MuscleMemory", "BasicTouch", "StandardTouch", "AdvancedTouch", "HastyTouch",
            "DaringTouch", "PreciseTouch", "Reflect", "RefinedTouch", "ByregotsBlessing",
            "DelicateSynthesis", "Groundwork", "PreparatoryTouch", "PrudentSynthesis", "PrudentTouch",
        )

        # Success rate
        if self.steady_hand_left > 0:
            rate = 1.0
        elif act == "RapidSynthesis":
            rate = 0.5 + (0.25 if self.observable_cond == "Centered" else 0.0)
        elif act in ("HastyTouch", "DaringTouch"):
            rate = 0.6 + (0.25 if self.observable_cond == "Centered" else 0.0)
        else:
            rate = 1.0
        succeeded = self.rng.random() < rate

        prog_gain = 0
        qual_gain = 0
        if succeeded:
            lv = self.c["level"]
            pot_p = {
                "BasicSynthesis": 120 if lv >= 31 else 100,
                "CarefulSynthesis": 180 if lv >= 82 else 150,
                "RapidSynthesis": 500 if lv >= 63 else 250,
                "Groundwork": (360 if lv >= 86 else 300) if self.durability >= dura_cost else (180 if lv >= 86 else 150),
                "IntensiveSynthesis": 400,
                "PrudentSynthesis": 180,
                "MuscleMemory": 300,
                "DelicateSynthesis": 150 if lv >= 94 else 100,
            }.get(act, 0)
            if pot_p > 0:
                halves = 2 + (2 if self.muscle_memory > 0 else 0) + (1 if self.veneration > 0 else 0)
                prog_gain = (self.c["base_progress"] * pot_p * halves * (3 if self.observable_cond == "Malleable" else 2)) // 400

            if act == "TrainedEye":
                qual_gain = self.r["max_quality"]
            else:
                pot_q = {
                    "BasicTouch": 100, "StandardTouch": 125, "AdvancedTouch": 150,
                    "HastyTouch": 100, "DaringTouch": 150, "PreparatoryTouch": 200,
                    "PreciseTouch": 150, "PrudentTouch": 100, "TrainedFinesse": 100,
                    "Reflect": 300, "ByregotsBlessing": 100 + 20 * self.iq,
                    "DelicateSynthesis": 100, "RefinedTouch": 100,
                }.get(act, 0)
                if pot_q > 0:
                    halves = 2 + (2 if self.great_strides > 0 else 0) + (1 if self.innovation > 0 else 0)
                    cq = {"Good": 6, "Excellent": 16, "Poor": 2}.get(self.observable_cond, 4)
                    qual_gain = (self.c["base_quality"] * pot_q * halves * (10 + self.iq) * cq) // 8000

        self.progress += prog_gain
        if self.final_appraisal > 0 and self.progress >= self.r["max_progress"]:
            self.progress = self.r["max_progress"] - 1
            fa_consumed = True
        else:
            fa_consumed = False

        self.quality = min(self.r["max_quality"], self.quality + qual_gain)

        if succeeded:
            if qual_gain > 0:
                self.iq += 1
            if act in ("PreciseTouch", "PreparatoryTouch", "Reflect") or (act == "RefinedTouch" and self.combo == "BasicTouch"):
                self.iq += 1
            self.iq = min(10, self.iq)
            if act == "ByregotsBlessing":
                self.iq = 0
            self.expedience = (act == "HastyTouch")
        else:
            self.expedience = False

        skip = act in SKIP_UPDATES
        primed = 2 if self.observable_cond == "Primed" else 0
        def tick(v, consumed=False):
            if consumed or v <= 0:
                return 0
            return v if skip else v - 1

        old_manip = self.manipulation
        self.waste_not = (4 + primed) if act == "WasteNot" else (8 + primed) if act == "WasteNot2" else tick(self.waste_not)
        self.manipulation = (8 + primed) if act == "Manipulation" else tick(self.manipulation)
        self.great_strides = (3 + primed) if act == "GreatStrides" else tick(self.great_strides, qual_gain > 0)
        self.innovation = (4 + primed) if act == "Innovation" else (1 + primed) if act == "QuickInnovation" else tick(self.innovation)
        self.veneration = (4 + primed) if act == "Veneration" else tick(self.veneration)
        self.muscle_memory = (5 + primed) if act == "MuscleMemory" else tick(self.muscle_memory, prog_gain > 0)
        self.final_appraisal = (5 + primed) if act == "FinalAppraisal" else tick(self.final_appraisal, fa_consumed)

        if act == "CarefulObservation":
            self.co_charges -= 1
        if act == "HeartAndSoul":
            self.hs_active = True
            self.hs_avail = False
        elif self.hs_active and act in ("IntensiveSynthesis", "PreciseTouch", "TricksOfTheTrade") and self.observable_cond not in ("Good", "Excellent"):
            self.hs_active = False
        if act == "QuickInnovation":
            self.qi_avail = False
        if act == "TrainedPerfection":
            self.tp_active = True
            self.tp_avail = False
        elif self.tp_active and base_dura_nonzero:
            self.tp_active = False

        if act == "MaterialMiracle":
            self.mm_charges -= 1
            self.mm_left = 10
        elif self.mm_left > 0 and not skip:
            self.mm_left -= 1

        if act == "StellarSteadyHand":
            self.steady_hand_charges -= 1
            self.steady_hand_left = 3
        elif self.steady_hand_left > 0:
            self.steady_hand_left -= 1

        self.cp -= cp_cost
        if act == "TricksOfTheTrade":
            self.cp = min(self.c["max_cp"], self.cp + 20)

        self.durability -= dura_cost
        if self.durability > 0:
            repair = 0
            if act == "MasterMend":
                repair += 30
            if act == "ImmaculateMend":
                repair = self.r["max_durability"]
            if old_manip > 0 and act != "Manipulation" and not skip and self.progress < self.r["max_progress"]:
                repair += 5
            self.durability = min(self.r["max_durability"], self.durability + repair)

        if act in ("BasicTouch", "StandardTouch", "Observe"):
            self.combo = act
        else:
            self.combo = "None"

        self.prev_action = act
        if not skip:
            self.step += 1

        if act not in ("FinalAppraisal", "HeartAndSoul", "QuickInnovation"):
            self.hidden_cond = self._roll_condition()
            self.sturdy_streak = (self.sturdy_streak + 1) if self.observable_cond == "Sturdy" else 0


class AdapterClient:
    def __init__(self, *args):
        self.proc = subprocess.Popen(
            [RUN_SH, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.req_id = 0

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, f"Adapter exited unexpectedly. stderr:\n{self.proc.stderr.read()}"
        try:
            return json.loads(line)
        except json.JSONDecodeError as e:
            raise AssertionError(f"Non-JSON line on stdout: {line!r}\nstderr:\n{self.proc.stderr.read()}") from e

    def next_req(self):
        self.req_id += 1
        return self.req_id

    def shutdown(self):
        resp = self.send({"op": "shutdown"})
        assert resp.get("ok") is True, f"shutdown failed: {resp}"
        rc = self.proc.wait(timeout=10)
        stderr = self.proc.stderr.read()
        assert rc == 0, f"Non-zero exit code {rc}, stderr:\n{stderr}"
        return stderr


def run_episode(client, episode_id, case, seed=1001, max_turns=90):
    rid = client.next_req()
    start_resp = client.send({
        "op": "episode_start",
        "req_id": rid,
        "episode_id": episode_id,
        "case": case,
        "episode_seed": seed,
    })
    assert start_resp["req_id"] == rid and start_resp["ok"] is True, f"Bad episode_start: {start_resp}"
    if not start_resp["supported"]:
        return start_resp, None

    sim = MiniSim(case, seed=seed)
    actions = []
    wall_us_list = []
    turns = 0
    while not sim.is_done() and turns < max_turns:
        legal = sim.legal_actions()
        rid = client.next_req()
        resp = client.send({
            "op": "step",
            "req_id": rid,
            "episode_id": episode_id,
            "budget_ms": 50,
            "state": sim.to_protocol_state(),
            "legal_actions": legal,
        })
        assert resp["req_id"] == rid and resp["ok"] is True, f"Bad step resp: {resp}"
        act = resp["action"]
        assert act in CANONICAL_ACTIONS, f"Non-canonical action returned: {act}"
        assert act in legal, f"Illegal action {act} not in legal_actions={legal} at step {sim.step} ({episode_id})"
        actions.append(act)
        wall_us_list.append(resp["solve_wall_us"])
        sim.apply(act)
        turns += 1

    rid = client.next_req()
    outcome = "completed" if sim.progress >= case["recipe"]["max_progress"] else "failed"
    end_resp = client.send({
        "op": "episode_end",
        "req_id": rid,
        "episode_id": episode_id,
        "outcome": outcome,
        "final_progress": sim.progress,
        "final_quality": sim.quality,
    })
    assert end_resp["req_id"] == rid and end_resp["ok"] is True, f"Bad episode_end: {end_resp}"
    return start_resp, {
        "outcome": outcome,
        "progress": sim.progress,
        "max_progress": case["recipe"]["max_progress"],
        "quality": sim.quality,
        "target_quality": case["recipe"]["target_quality"],
        "durability": sim.durability,
        "turns": turns,
        "actions": actions,
        "wall_us": wall_us_list,
    }


def main():
    recipes, profiles = load_dataset()

    # =========================================================================
    # Suite A: --solver standard
    # =========================================================================
    print("  [Suite A] Testing --solver standard ...")
    std = AdapterClient("--solver", "standard")
    hello = std.send({
        "op": "hello", "protocol_version": 1, "threads": 4,
        "budget_ms": 50, "max_sims": None, "seed": 42, "solver_args": {},
    })
    assert hello["ok"] is True
    assert hello["solver_id"] == "artisan-standard"
    assert hello["mode"] == "step"
    assert set(hello["supported_actions"]) == CANONICAL_ACTIONS
    print(f"    hello OK: {hello['solver_name']} v{hello['version']} ({len(hello['supported_actions'])} actions)")

    # A1: 2.x Lv50 normal recipe (no Manipulation, Lv50)
    c_2x = make_case(recipes["arr_2_0_normal_lv50"], profiles["era_bis_2_0"])
    sr, res = run_episode(std, "std_2x_lv50#0", c_2x, seed=101)
    assert sr["supported"] is True, f"Expected supported for 2.x Lv50: {sr}"
    assert res["outcome"] == "completed", f"2.x Lv50 did not complete: {res}"
    print(f"    2.x Lv50 OK: turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} actions={res['actions'][:8]}...")

    # A2: 7.x Lv100 normal recipe (Beam 1024 + Lookahead)
    c_7x = make_case(recipes["dt_7_4_master_4star"], profiles["era_bis_7_3"])
    sr, res = run_episode(std, "std_7x_normal#0", c_7x, seed=202)
    assert sr["supported"] is True
    assert res["outcome"] == "completed", f"7.x normal did not complete: {res}"
    print(f"    7.x normal OK: turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} max_step_us={max(res['wall_us'])} min_step_us={min(res['wall_us'])}")

    # A3: 7.55 hard-threshold normal recipe (can_hq=false, min_quality=14200)
    c_755_twine = make_case(recipes["dt_7_55_master_4star_ascendant_twine"], profiles["era_bis_7_3"])
    sr, res = run_episode(std, "std_755_twine#0", c_755_twine, seed=303)
    assert sr["supported"] is True
    assert res["outcome"] == "completed", f"7.55 hard-threshold normal did not complete: {res}"
    print(f"    7.55 hard-threshold normal OK: turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']}")

    # A4: 7.55 Waterway expert recipe -> MUST return supported: false
    c_waterway = make_case(recipes["dt_7_55_aqueduct_5star"], profiles["era_bis_7_3"], specialist_override=True)
    sr, res = run_episode(std, "std_755_waterway#0", c_waterway, seed=404)
    assert sr["supported"] is False, f"StandardSolver MUST reject expert waterway: {sr}"
    assert sr["reason"] == "expert_recipe_not_supported_by_standard_solver", f"Unexpected reason: {sr}"
    print(f"    7.55 Waterway rejected OK: supported=false reason={sr['reason']}")

    std.shutdown()

    # =========================================================================
    # Suite B: --solver standard --clear-cache-on-recipe
    # =========================================================================
    print("  [Suite B] Testing --solver standard --clear-cache-on-recipe ...")
    std_cc = AdapterClient("--solver", "standard", "--clear-cache-on-recipe")
    hello = std_cc.send({"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 50, "solver_args": {}})
    assert hello["ok"] is True
    sr1, res1 = run_episode(std_cc, "cc_7x#0", c_7x, seed=202)
    sr2, res2 = run_episode(std_cc, "cc_2x#0", c_2x, seed=101)
    sr3, res3 = run_episode(std_cc, "cc_7x#1", c_7x, seed=202)
    assert sr1["supported"] and res1["outcome"] == "completed"
    assert sr2["supported"] and res2["outcome"] == "completed"
    assert sr3["supported"] and res3["outcome"] == "completed"
    print(f"    clear-cache-on-recipe OK: 7x#0(max={max(res1['wall_us'])}us) -> 2x#0 -> 7x#1(max={max(res3['wall_us'])}us)")
    std_cc.shutdown()

    # =========================================================================
    # Suite C: --solver expert
    # =========================================================================
    print("  [Suite C] Testing --solver expert ...")
    exp = AdapterClient("--solver", "expert")
    hello = exp.send({
        "op": "hello", "protocol_version": 1, "threads": 4,
        "budget_ms": 50, "max_sims": None, "seed": 42, "solver_args": {},
    })
    assert hello["ok"] is True
    assert hello["solver_id"] == "artisan-expert"
    assert hello["mode"] == "step"
    assert set(hello["supported_actions"]) == CANONICAL_ACTIONS
    print(f"    hello OK: {hello['solver_name']} v{hello['version']}")

    # C1: 5.41 Lv80 Ishgard expert -> MUST return supported: false (requires_level_90)
    c_541_ishgard = make_case(recipes["shb_5_41_ishgard_p4_expert"], profiles["era_bis_5_3"], specialist_override=True)
    sr, _ = run_episode(exp, "exp_541_lv80#0", c_541_ishgard, seed=501)
    assert sr["supported"] is False, f"ExpertSolver MUST reject Lv80 Ishgard: {sr}"
    assert sr["reason"] == "requires_level_90", f"Unexpected reason: {sr}"
    print(f"    5.41 Lv80 Ishgard rejected OK: supported=false reason={sr['reason']}")

    # C2: Lv90 expert WITHOUT Manipulation -> MUST return supported: false (requires_manipulation)
    c_63_nomanip = make_case(recipes["ew_6_3_water_otter_expert"], profiles["era_bis_6_4"], manipulation_override=False)
    sr, _ = run_episode(exp, "exp_lv90_nomanip#0", c_63_nomanip, seed=502)
    assert sr["supported"] is False, f"ExpertSolver MUST reject !manipulation: {sr}"
    assert sr["reason"] == "requires_manipulation", f"Unexpected reason: {sr}"
    print(f"    Lv90 !manipulation rejected OK: supported=false reason={sr['reason']}")

    # C3: Non-expert recipe -> MUST return supported: false
    sr, _ = run_episode(exp, "exp_nonexpert#0", c_7x, seed=503)
    assert sr["supported"] is False, f"ExpertSolver MUST reject non-expert: {sr}"
    assert sr["reason"] == "non_expert_recipe_not_supported_by_expert_solver", f"Unexpected reason: {sr}"
    print(f"    Non-expert rejected OK: supported=false reason={sr['reason']}")

    # C4: 6.x Lv90 Expert (Water Otter 6.3 + Splendorous V 6.51)
    c_63_otter = make_case(recipes["ew_6_3_water_otter_expert"], profiles["era_bis_6_4"], specialist_override=True)
    sr, res = run_episode(exp, "exp_63_lv90#0", c_63_otter, seed=601)
    assert sr["supported"] is True
    assert res["turns"] >= 10, f"Too few turns on 6.3 expert: {res}"
    print(f"    6.3 Lv90 Water Otter OK: outcome={res['outcome']} turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} first5={res['actions'][:5]}")

    c_651_splend = make_case(recipes["ew_6_51_splendorous_v_expert"], profiles["era_bis_6_4"], specialist_override=True)
    sr, res = run_episode(exp, "exp_651_lv90#0", c_651_splend, seed=602)
    assert sr["supported"] is True
    assert res["turns"] >= 10, f"Too few turns on 6.51 expert: {res}"
    print(f"    6.51 Lv90 Splendorous V OK: outcome={res['outcome']} turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']}")

    # C5: 7.55 Waterway Expert (Lv100, flags=1523 with Robust hidden as Sturdy)
    sr, res = run_episode(exp, "exp_755_waterway#0", c_waterway, seed=755)
    assert sr["supported"] is True
    assert res["turns"] >= 15, f"Too few turns on 7.55 waterway: {res}"
    assert res["actions"][0] == "QuickInnovation" and res["actions"][1] == "Reflect", \
        f"Expected QuickInnovation -> Reflect opener for specialist ExpertSolver, got {res['actions'][:4]}"
    print(f"    7.55 Waterway OK: outcome={res['outcome']} turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} first6={res['actions'][:6]}")

    # C6: 7.51 Cosmic Expert with StellarSteadyHand and MaterialMiracle
    c_cosmic_sh = make_case(recipes["dt_7_51_cosmic_auxesia_master_ii_ssh4"], profiles["era_bis_7_3"], specialist_override=True)
    sr, res = run_episode(exp, "exp_751_cosmic_sh#0", c_cosmic_sh, seed=751)
    assert sr["supported"] is True
    assert res["turns"] >= 10
    print(f"    7.51 Cosmic SSH OK: outcome={res['outcome']} turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} used_SH={'StellarSteadyHand' in res['actions']}")

    c_cosmic_mm = make_case(recipes["dt_7_51_cosmic_auxesia_master_iii_mm4"], profiles["era_bis_7_3"], specialist_override=True)
    sr, res = run_episode(exp, "exp_751_cosmic_mm#0", c_cosmic_mm, seed=752)
    assert sr["supported"] is True
    assert res["turns"] >= 10
    print(f"    7.51 Cosmic MM OK: outcome={res['outcome']} turns={res['turns']} P={res['progress']}/{res['max_progress']} Q={res['quality']}/{res['target_quality']} used_MM={'MaterialMiracle' in res['actions']}")

    # C7: Uncatalogued condition mask (flags=999) with explicit condition_probs
    c_uncat = make_case(
        recipes["dt_7_55_aqueduct_5star"], profiles["era_bis_7_3"],
        specialist_override=True,
        flags_override=999,
        probs_override={"Normal": 0.4, "Good": 0.2, "Sturdy": 0.2, "Pliant": 0.2},
    )
    sr, res = run_episode(exp, "exp_uncat_mask#0", c_uncat, seed=999, max_turns=25)
    assert sr["supported"] is True
    assert res["turns"] >= 10
    print(f"    Uncatalogued mask (flags=999) OK: turns={res['turns']} first5={res['actions'][:5]}")

    exp.shutdown()
    print("\nALL ARTISAN ADAPTER TESTS PASSED!")


if __name__ == "__main__":
    main()
PY
