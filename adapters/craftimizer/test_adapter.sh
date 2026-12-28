#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$ROOT/../.." && pwd)"
RUN_SH="$ROOT/run.sh"
DATASET="$BENCH_ROOT/dataset/recipes_2x_to_7x.json"

python3 - "$RUN_SH" "$DATASET" "$BENCH_ROOT" <<'PY'
import json
import math
import subprocess
import sys

run_sh = sys.argv[1]
dataset_path = sys.argv[2]
bench_root = sys.argv[3]

VALID_PROTOCOL_ACTIONS = {
    # 35 core
    "MuscleMemory", "Reflect", "BasicSynthesis", "CarefulSynthesis",
    "Groundwork", "RapidSynthesis", "IntensiveSynthesis", "PrudentSynthesis",
    "BasicTouch", "StandardTouch", "AdvancedTouch", "PrudentTouch",
    "PreparatoryTouch", "HastyTouch", "DaringTouch", "PreciseTouch",
    "RefinedTouch", "ByregotsBlessing", "TrainedFinesse", "DelicateSynthesis",
    "Veneration", "Innovation", "GreatStrides", "Manipulation",
    "WasteNot", "WasteNot2", "MasterMend", "ImmaculateMend",
    "Observe", "TricksOfTheTrade", "HeartAndSoul", "CarefulObservation",
    "TrainedPerfection", "QuickInnovation", "StellarSteadyHand",
    # 3 extended
    "FinalAppraisal", "TrainedEye", "MaterialMiracle",
}

FORBIDDEN_NAMES = {
    "MastersMend", "WasteNotII", "Groundwork2",
    "StandardTouchCombo", "AdvancedTouchCombo",
    "ObservedAdvancedTouchCombo", "RefinedTouchCombo",
}

with open(dataset_path, "r", encoding="utf-8") as f:
    dataset = json.load(f)

recipes_by_id = {r["id"]: r for r in dataset["recipes"]}
profiles_by_id = dataset["player_stat_profiles"]


def make_case(recipe_key: str, profile_key: str | None = None, specialist: bool | None = None, max_steps: int = 250) -> dict:
    r = recipes_by_id[recipe_key]
    if profile_key is None:
        profile_key = r["stat_profiles"]["era_bis"]
    p = profiles_by_id[profile_key]
    is_spec = p.get("specialist", False) if specialist is None else specialist

    ssh_charges = 0
    mm_charges = 0
    for da in r.get("duty_actions") or []:
        if isinstance(da, dict):
            name = da.get("name", "")
            charges = int(da.get("charges", 0))
            if "StellarSteadyHand" in name or "steady_hand" in name.lower():
                ssh_charges = max(ssh_charges, charges)
            if "MaterialMiracle" in name or "material_miracle" in name.lower():
                mm_charges = max(mm_charges, charges)
        elif isinstance(da, str):
            if "StellarSteadyHand" in da:
                ssh_charges = max(ssh_charges, 1)
            if "MaterialMiracle" in da:
                mm_charges = max(mm_charges, 1)

    if "_ssh" in recipe_key and ssh_charges == 0:
        ssh_charges = 1

    craftsmanship = int(p["craftsmanship"])
    control = int(p["control"])
    level = int(p["level"])
    p_div = int(r["progress_divider"])
    q_div = int(r["quality_divider"])
    p_mod = int(r["progress_modifier"])
    q_mod = int(r["quality_modifier"])
    cj_lvl = int(r["class_job_level"])

    base_prog = (craftsmanship * 10.0 / p_div) + 2.0
    if level <= cj_lvl:
        base_prog *= p_mod * 0.01
    base_qual = (control * 10.0 / q_div) + 35.0
    if level <= cj_lvl:
        base_qual *= q_mod * 0.01

    return {
        "id": r["id"],
        "recipe_id": int(r["recipe_id"]),
        "name_zh": r["name_zh"],
        "name_en": r["name_en"],
        "patch": r["patch"],
        "expansion": r["expansion"],
        "category": r["category"],
        "highlight_zone": r.get("highlight_zone"),
        "recipe": {
            "job": r["job"],
            "recipe_level": int(r["recipe_level"]),
            "class_job_level": cj_lvl,
            "stars": int(r["stars"]),
            "max_progress": int(r["max_progress"]),
            "max_quality": int(r["max_quality"]),
            "target_quality": int(r["target_quality"]),
            "min_quality": int(r["min_quality"]),
            "grade_thresholds": r.get("grade_thresholds"),
            "initial_quality": 0,
            "max_durability": int(r["durability"]),
            "progress_divider": p_div,
            "quality_divider": q_div,
            "progress_modifier": p_mod,
            "quality_modifier": q_mod,
            "is_expert": bool(r["is_expert"]),
            "is_collectable": bool(r.get("always_collectable", False)),
            "is_cosmic": bool(r.get("is_cosmic", False)),
            "can_hq": bool(r.get("can_hq", False)),
            "conditions_flag": int(r["conditions_flag"]),
            "condition_model": r.get("condition_transition_model", "standard_markov"),
            "condition_probs": r.get("condition_probs", {"Normal": 1.0}),
            "stellar_steady_hand_charges": ssh_charges,
            "material_miracle_charges": mm_charges,
        },
        "crafter": {
            "profile_name": profile_key,
            "level": level,
            "craftsmanship": craftsmanship,
            "control": control,
            "max_cp": int(p["cp"]),
            "manipulation": bool(p["manipulation"]),
            "specialist": bool(is_spec),
            "splendorous_good_bonus": False,
            "base_progress": int(base_prog),
            "base_quality": int(base_qual),
        },
        "max_steps": max_steps,
    }


class AdapterClient:
    def __init__(self, extra_args: list[str]):
        self.proc = subprocess.Popen(
            [run_sh, *extra_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def send(self, payload: dict) -> dict:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"Adapter closed stdout prematurely (rc={self.proc.poll()}). stderr:\n{stderr}")
        try:
            return json.loads(line)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Non-JSON line on stdout: {line!r}") from e

    def shutdown(self) -> None:
        resp = self.send({"op": "shutdown"})
        assert resp.get("ok") is True, f"shutdown failed: {resp}"
        rc = self.proc.wait(timeout=10)
        stderr = self.proc.stderr.read() if self.proc.stderr else ""
        assert rc == 0, f"shutdown exit code {rc} != 0. stderr:\n{stderr}"


def check_action_name(act: str) -> None:
    assert act not in FORBIDDEN_NAMES, f"Forbidden/unmapped action name leaked: {act}"
    assert act in VALID_PROTOCOL_ACTIONS, f"Unknown protocol action name: {act}"


class SimpleSim:
    """Minimal FFXIV craft simulator to verify closed-loop step episodes end-to-end."""

    def __init__(self, case: dict, conditions_seq: list[str] | None = None):
        self.case = case
        self.r = case["recipe"]
        self.c = case["crafter"]
        self.conditions_seq = conditions_seq or ["Normal"]
        self.step = 1
        self.durability = self.r["max_durability"]
        self.progress = 0
        self.quality = self.r["initial_quality"]
        self.cp = self.c["max_cp"]
        self.condition = self.conditions_seq[0]
        self.iq = 0
        self.wn = 0
        self.inno = 0
        self.ven = 0
        self.gs = 0
        self.mume = 0
        self.manip = 0
        self.fa = 0
        self.combo = "None"
        self.expedience = False
        self.tp_avail = True
        self.tp_active = False
        self.hs_avail = True
        self.hs_active = False
        self.qi_avail = True
        self.co_charges = 3
        self.prev_action = None

    def to_state_dict(self) -> dict:
        return {
            "step": self.step,
            "durability": self.durability,
            "progress": self.progress,
            "quality": self.quality,
            "cp": self.cp,
            "condition": self.condition,
            "sturdy_streak": 1 if self.condition == "Sturdy" else 0,
            "steady_hand_left": 0,
            "steady_hand_charges": self.r.get("stellar_steady_hand_charges", 0),
            "material_miracle_left": 0,
            "material_miracle_charges": self.r.get("material_miracle_charges", 0),
            "previous_action": self.prev_action,
            "buffs": {
                "inner_quiet": self.iq,
                "waste_not": self.wn,
                "innovation": self.inno,
                "veneration": self.ven,
                "great_strides": self.gs,
                "muscle_memory": self.mume,
                "manipulation": self.manip,
                "final_appraisal": self.fa,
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

    def cp_cost(self, base: int) -> int:
        if self.condition == "Pliant":
            return math.ceil(base / 2.0)
        return base

    def dur_cost(self, base: int) -> int:
        if base == 0:
            return 0
        if self.tp_active:
            self.tp_active = False
            return 0
        amt = float(base)
        if self.wn > 0:
            amt /= 2.0
        if self.condition == "Sturdy":
            amt /= 2.0
        return math.ceil(amt)

    def add_progress(self, eff: int) -> None:
        buff = 100
        if self.mume > 0:
            buff += 100
            self.mume = 0
        if self.ven > 0:
            buff += 50
        cond = 150 if self.condition == "Malleable" else 100
        gain = int(self.c["base_progress"] * eff * cond * buff // 1_000_000)
        self.progress += gain

    def add_quality(self, eff: int, iq_inc: int = 1) -> None:
        buff = 100
        if self.gs > 0:
            buff += 100
            self.gs = 0
        if self.inno > 0:
            buff += 50
        iq_mod = 100 + self.iq * 10
        cond = {"Poor": 50, "Good": 150, "Excellent": 400}.get(self.condition, 100)
        gain = int(self.c["base_quality"] * eff * cond * iq_mod * buff // 100_000_000)
        self.quality = min(self.r["max_quality"], self.quality + gain)
        if self.c["level"] >= 11:
            self.iq = min(10, self.iq + iq_inc)

    def apply(self, act: str) -> None:
        lvl = self.c["level"]
        primed_bonus = 2 if self.condition == "Primed" else 0
        advances = True
        cp = 0
        dur = 0
        new_combo = "None"
        post_buffs: dict[str, int | bool] = {}

        if act == "MuscleMemory":
            cp, dur = 6, 10
            self.add_progress(300)
            post_buffs["mume"] = 5 + primed_bonus
        elif act == "Reflect":
            cp, dur = 6, 10
            self.add_quality(300, iq_inc=2)
        elif act == "TrainedEye":
            cp, dur = 250, 0
            self.quality = self.r["max_quality"]
        elif act == "BasicSynthesis":
            cp, dur = 0, 10
            self.add_progress(120 if lvl >= 31 else 100)
        elif act == "CarefulSynthesis":
            cp, dur = 7, 10
            self.add_progress(180 if lvl >= 82 else 150)
        elif act == "Groundwork":
            cp, dur = 18, 20
            dc = self.dur_cost(dur)
            eff = 360 if lvl >= 86 else 300
            if self.durability < dc:
                eff //= 2
            self.add_progress(eff)
            dur = -dc  # mark already deducted
        elif act == "PrudentSynthesis":
            cp, dur = 18, 5
            self.add_progress(180)
        elif act == "IntensiveSynthesis":
            cp, dur = 6, 10
            if self.condition not in ("Good", "Excellent") and self.hs_active:
                self.hs_active = False
            self.add_progress(400)
        elif act == "DelicateSynthesis":
            cp, dur = 32, 10
            self.add_progress(150 if lvl >= 94 else 100)
            self.add_quality(100)
        elif act == "BasicTouch":
            cp, dur = 18, 10
            self.add_quality(100)
            new_combo = "BasicTouch"
        elif act == "StandardTouch":
            cp, dur = (18 if self.combo == "BasicTouch" else 32), 10
            if self.combo == "BasicTouch":
                new_combo = "StandardTouch"
            self.add_quality(125)
        elif act == "AdvancedTouch":
            cp, dur = (18 if self.combo == "StandardTouch" else 46), 10
            self.add_quality(150)
        elif act == "RefinedTouch":
            cp, dur = 24, 10
            self.add_quality(100, iq_inc=(2 if self.combo == "BasicTouch" else 1))
        elif act == "PrudentTouch":
            cp, dur = 25, 5
            self.add_quality(100)
        elif act == "PreparatoryTouch":
            cp, dur = 40, 20
            self.add_quality(200, iq_inc=2)
        elif act == "PreciseTouch":
            cp, dur = 18, 10
            if self.condition not in ("Good", "Excellent") and self.hs_active:
                self.hs_active = False
            self.add_quality(150, iq_inc=2)
        elif act == "ByregotsBlessing":
            cp, dur = 24, 10
            eff = 100 + self.iq * 20
            self.add_quality(eff, iq_inc=0)
            self.iq = 0
        elif act == "TrainedFinesse":
            cp, dur = 32, 0
            self.add_quality(100, iq_inc=0)
        elif act == "Veneration":
            cp, dur = 18, 0
            post_buffs["ven"] = 4 + primed_bonus
        elif act == "Innovation":
            cp, dur = 18, 0
            post_buffs["inno"] = 4 + primed_bonus
        elif act == "GreatStrides":
            cp, dur = 32, 0
            post_buffs["gs"] = 3 + primed_bonus
        elif act == "WasteNot":
            cp, dur = 56, 0
            post_buffs["wn"] = 4 + primed_bonus
        elif act == "WasteNot2":
            cp, dur = 98, 0
            post_buffs["wn"] = 8 + primed_bonus
        elif act == "Manipulation":
            cp, dur = 96, 0
            post_buffs["manip"] = 8 + primed_bonus
        elif act == "MasterMend":
            cp, dur = 88, 0
            self.durability = min(self.r["max_durability"], self.durability + 30)
        elif act == "ImmaculateMend":
            cp, dur = 112, 0
            self.durability = self.r["max_durability"]
        elif act == "Observe":
            cp, dur = 7, 0
            new_combo = "StandardTouch"
        elif act == "TricksOfTheTrade":
            cp, dur = 0, 0
            if self.condition not in ("Good", "Excellent") and self.hs_active:
                self.hs_active = False
            self.cp = min(self.c["max_cp"], self.cp + 20)
        elif act == "TrainedPerfection":
            cp, dur = 0, 0
            self.tp_avail = False
            post_buffs["tp_active"] = True
        elif act == "HeartAndSoul":
            cp, dur = 0, 0
            advances = False
            self.hs_avail = False
            self.hs_active = True
        elif act == "QuickInnovation":
            cp, dur = 0, 0
            advances = False
            self.qi_avail = False
            self.inno = 1 + primed_bonus
        else:
            raise AssertionError(f"Unexpected action in test simulator: {act}")

        actual_cp = self.cp_cost(cp)
        assert self.cp >= actual_cp, f"Insufficient CP for {act}: have {self.cp}, need {actual_cp}"
        self.cp -= actual_cp

        if dur < 0:
            self.durability -= (-dur)
        elif dur > 0:
            self.durability -= self.dur_cost(dur)

        if advances:
            if self.durability > 0 and self.manip > 0:
                self.durability = min(self.r["max_durability"], self.durability + 5)
            self.wn = max(0, self.wn - 1)
            self.inno = max(0, self.inno - 1)
            self.ven = max(0, self.ven - 1)
            self.gs = max(0, self.gs - 1)
            self.mume = max(0, self.mume - 1)
            self.manip = max(0, self.manip - 1)
            self.fa = max(0, self.fa - 1)
            self.step += 1
            self.condition = self.conditions_seq[(self.step - 1) % len(self.conditions_seq)]

        for k, v in post_buffs.items():
            setattr(self, k, v)
        self.combo = new_combo
        self.prev_action = act


# ==============================================================================
# Test 1: --mode macro (StepwiseGenetic) on normal recipe + timeout check
# ==============================================================================
print("[Test 1] --mode macro (StepwiseGenetic) on normal recipe...")
client = AdapterClient(["--mode", "macro", "--threads", "4", "--max-steps", "60"])
hello = client.send({"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 10000, "max_sims": None, "seed": 42, "solver_args": {}})
assert hello["ok"] is True
assert hello["solver_id"] == "craftimizer-macro"
assert hello["mode"] == "macro"
assert hello["device"] == "cpu"
assert hello["version"] == "2.11.0.2"
assert len(hello["supported_actions"]) >= 20
for a in hello["supported_actions"]:
    check_action_name(a)

# 7.0 normal recipe
normal_lv100_case = make_case("dt_7_0_normal_lv100", "current_lv100", specialist=False, max_steps=60)
res_macro = client.send({"op": "solve_macro", "req_id": 1, "case": normal_lv100_case, "budget_ms": 15000})
assert res_macro["ok"] is True and res_macro["req_id"] == 1
assert res_macro["supported"] is True
assert len(res_macro["actions"]) > 0, f"Expected non-empty macro: {res_macro}"
for a in res_macro["actions"]:
    check_action_name(a)
# Verify macro executes cleanly and finishes the craft!
sim_m = SimpleSim(normal_lv100_case)
for a in res_macro["actions"]:
    sim_m.apply(a)
assert sim_m.progress >= normal_lv100_case["recipe"]["max_progress"], f"Macro did not complete progress: {sim_m.progress}"
print(f"  PASS macro normal_lv100: {len(res_macro['actions'])} steps, P={sim_m.progress}/{normal_lv100_case['recipe']['max_progress']}, Q={sim_m.quality}/{normal_lv100_case['recipe']['max_quality']}, wall={res_macro['solve_wall_ms']}ms, iter={res_macro['iterations']}")

# Also test 2.x Lv50 normal recipe in macro mode
lv50_case = make_case("arr_2_0_normal_lv50", "era_bis_2_0", specialist=False, max_steps=60)
res_macro_50 = client.send({"op": "solve_macro", "req_id": 2, "case": lv50_case, "budget_ms": 15000})
assert res_macro_50["ok"] is True and res_macro_50["supported"] is True
assert len(res_macro_50["actions"]) > 0
for a in res_macro_50["actions"]:
    check_action_name(a)
sim_m50 = SimpleSim(lv50_case)
for a in res_macro_50["actions"]:
    sim_m50.apply(a)
assert sim_m50.progress >= lv50_case["recipe"]["max_progress"]
print(f"  PASS macro arr_2_0_normal_lv50: {len(res_macro_50['actions'])} steps, P={sim_m50.progress}/{lv50_case['recipe']['max_progress']}, Q={sim_m50.quality}/{lv50_case['recipe']['max_quality']}, wall={res_macro_50['solve_wall_ms']}ms")

# Timeout resilience test (1ms budget on expert recipe)
waterway_case = make_case("dt_7_55_aqueduct_5star", "current_lv100", specialist=True, max_steps=250)
res_timeout = client.send({"op": "solve_macro", "req_id": 3, "case": waterway_case, "budget_ms": 1})
assert res_timeout["ok"] is True and res_timeout["supported"] is True and isinstance(res_timeout["actions"], list)
print(f"  PASS macro timeout resilience: actions={len(res_timeout['actions'])}, timed_out={res_timeout.get('timed_out', False)}, reason={res_timeout.get('reason')}")
client.shutdown()
print("  PASS macro shutdown exit 0")

# ==============================================================================
# Test 2: --mode step (NextActionForked) on Normal + 7.55 Waterway + 2.x Lv50 + Cosmic
# ==============================================================================
print("[Test 2] --mode step (NextActionForked) multi-recipe closed-loop...")
client = AdapterClient(["--mode", "step", "--budget-ms", "50", "--threads", "4", "--max-steps", "60"])
hello = client.send({"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 50, "max_sims": None, "seed": 14386473683647577033, "solver_args": {}})
assert hello["ok"] is True
assert hello["solver_id"] == "craftimizer-step"
assert hello["mode"] == "step"
assert hello["version"] == "2.11.0.2"
for a in hello["supported_actions"]:
    check_action_name(a)

def run_step_episode(ep_id: str, case: dict, budget_ms: int, cond_seq: list[str], seed_val: int, max_loop: int = 65):
    req_start = client.send({"op": "episode_start", "req_id": 100, "episode_id": ep_id, "case": case, "episode_seed": seed_val})
    assert req_start["ok"] is True and req_start["supported"] is True, f"episode_start failed: {req_start}"
    sim = SimpleSim(case, cond_seq)
    actions = []
    req_id = 101
    while sim.progress < case["recipe"]["max_progress"] and sim.durability > 0 and len(actions) < max_loop:
        resp = client.send({
            "op": "step",
            "req_id": req_id,
            "episode_id": ep_id,
            "budget_ms": budget_ms,
            "state": sim.to_state_dict(),
            "legal_actions": sorted(VALID_PROTOCOL_ACTIONS),
        })
        req_id += 1
        assert resp["ok"] is True, f"step failed: {resp}"
        act = resp.get("action")
        if act is None:
            break
        check_action_name(act)
        sim.apply(act)
        actions.append(act)
    end_resp = client.send({
        "op": "episode_end",
        "req_id": req_id,
        "episode_id": ep_id,
        "outcome": "completed" if sim.progress >= case["recipe"]["max_progress"] else "failed",
        "final_progress": sim.progress,
        "final_quality": sim.quality,
    })
    assert end_resp["ok"] is True
    return sim, actions

# 2a) Normal Lv100 (50ms budget)
sim_n, acts_n = run_step_episode("normal_lv100#0", normal_lv100_case, 50, ["Normal", "Normal", "Good", "Normal"], 14386473683647577033)
assert sim_n.progress >= normal_lv100_case["recipe"]["max_progress"], f"Normal Lv100 incomplete: {sim_n.progress}"
print(f"  PASS step normal_lv100 (50ms): {len(acts_n)} steps, P={sim_n.progress}/{normal_lv100_case['recipe']['max_progress']}, Q={sim_n.quality}/{normal_lv100_case['recipe']['max_quality']}")

# 2b) 7.55 Waterway Expert (50ms + 200ms budget, cycling through expert conditions including Sturdy/Pliant/Centered/Malleable/Primed/GoodOmen/Good)
expert_conds = ["Normal", "Good", "Centered", "Sturdy", "Pliant", "Malleable", "Primed", "GoodOmen", "Good", "Normal", "Sturdy", "Pliant"]
sim_w, acts_w = run_step_episode("waterway_755#0", waterway_case, 200, expert_conds, 2652708975055239362)
assert len(acts_w) >= 10, f"Waterway too few actions: {acts_w}"
print(f"  PASS step 7.55 waterway (200ms): {len(acts_w)} steps, P={sim_w.progress}/{waterway_case['recipe']['max_progress']}, Q={sim_w.quality}/{waterway_case['recipe']['max_quality']}, completed={sim_w.progress >= waterway_case['recipe']['max_progress']}")

# 2c) 2.x Lv50 normal recipe (50ms budget)
sim_50, acts_50 = run_step_episode("arr_lv50#0", lv50_case, 50, ["Normal", "Good", "Normal", "Normal"], 10001)
assert sim_50.progress >= lv50_case["recipe"]["max_progress"], f"2.x Lv50 incomplete: {sim_50.progress}"
print(f"  PASS step 2.x Lv50 (50ms): {len(acts_50)} steps, P={sim_50.progress}/{lv50_case['recipe']['max_progress']}, Q={sim_50.quality}/{lv50_case['recipe']['max_quality']}, actions={acts_50}")

# 2d) Cosmic Exploration with StellarSteadyHand -> must be supported: true and run cleanly without emitting StellarSteadyHand
cosmic_case = make_case("dt_7_41_cosmic_oizys_ex_ssh1", "current_lv100", specialist=True, max_steps=250)
sim_c, acts_c = run_step_episode("cosmic_ssh#0", cosmic_case, 50, expert_conds, 77777, max_loop=40)
assert "StellarSteadyHand" not in acts_c
assert len(acts_c) > 0
print(f"  PASS step cosmic_ssh (50ms, supported=true): {len(acts_c)} steps, P={sim_c.progress}/{cosmic_case['recipe']['max_progress']}, Q={sim_c.quality}/{cosmic_case['recipe']['max_quality']}")

# 2e) Graceful empty-action handling (D=20 low-durability upstream StrictActions quirk + no TP/CP -> no_action, no crash)
low_d_case = make_case("dt_7_21_cosmic_moon_explus_20d", "current_lv100", specialist=False, max_steps=60)
req_s = client.send({"op": "episode_start", "req_id": 900, "episode_id": "low_d_edge", "case": low_d_case, "episode_seed": 123})
assert req_s["ok"] is True and req_s["supported"] is True
edge_state = SimpleSim(low_d_case).to_state_dict()
edge_state["step"] = 5
edge_state["durability"] = 5
edge_state["cp"] = 0
edge_state["quality"] = 0
edge_state["progress"] = low_d_case["recipe"]["max_progress"] - 1
edge_state["buffs"]["trained_perfection_available"] = False
edge_resp = client.send({"op": "step", "req_id": 901, "episode_id": "low_d_edge", "budget_ms": 50, "state": edge_state, "legal_actions": ["BasicSynthesis"]})
assert edge_resp["ok"] is True and edge_resp["req_id"] == 901
assert edge_resp.get("action") is None and edge_resp.get("reason") == "no_action", f"Expected no_action: {edge_resp}"
print(f"  PASS step no_action edge state (no crash): action={edge_resp.get('action')}, reason={edge_resp.get('reason')}")
assert client.send({"op": "episode_end", "req_id": 902, "episode_id": "low_d_edge", "outcome": "failed", "final_progress": 0, "final_quality": 0})["ok"] is True

client.shutdown()
print("  PASS step shutdown exit 0")

# 2f) Verify --budget-ms 200 and --iterations CLI flags
print("[Test 2f] Verify --budget-ms 200 and --iterations CLI flags...")
c_iter = AdapterClient(["--mode", "step", "--budget-ms", "0", "--iterations", "4000", "--threads", "4", "--max-steps", "60"])
assert c_iter.send({"op": "hello", "protocol_version": 1, "threads": 4, "budget_ms": 50, "max_sims": None, "seed": 42, "solver_args": {}})["ok"] is True
assert c_iter.send({"op": "episode_start", "req_id": 1, "episode_id": "iter_ep", "case": lv50_case, "episode_seed": 99})["ok"] is True
r_iter = c_iter.send({"op": "step", "req_id": 2, "episode_id": "iter_ep", "state": SimpleSim(lv50_case).to_state_dict(), "legal_actions": sorted(VALID_PROTOCOL_ACTIONS)})
assert r_iter["ok"] is True and r_iter["action"] is not None and r_iter["iterations"] > 0, f"Unexpected iter response: {r_iter}"
check_action_name(r_iter["action"])
assert c_iter.send({"op": "episode_end", "req_id": 3, "episode_id": "iter_ep", "outcome": "completed", "final_progress": 0, "final_quality": 0})["ok"] is True
c_iter.shutdown()
print(f"  PASS --iterations mode: action={r_iter['action']}, iter={r_iter['iterations']}, wall_us={r_iter['solve_wall_us']}")

# ==============================================================================
# Test 3: Verify upstream solvers/craftimizer/repo is completely clean
# ==============================================================================
git_status = subprocess.check_output(
    ["git", "-C", f"{bench_root}/solvers/craftimizer/repo", "status", "--short"],
    text=True,
).strip()
assert git_status == "", f"Upstream repo modified!\n{git_status}"
print("[Test 3] PASS upstream solvers/craftimizer/repo untouched")
print("ALL TESTS PASSED!")
PY
