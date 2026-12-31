#!/usr/bin/env python3
"""
NDJSON v1 step-mode adapter for FFxivPythonCraft (nyaoouo/FFxivPythonCraft, Patch 5.31-5.41 Ishgard expert only).
Wraps solver_v2 Stage 1-4 rule tree + Stage 3 BFS without modifying upstream source.
"""

import json
import os
import sys
import time
import types
from pathlib import Path

# CRITICAL: preserve real stdout for NDJSON and redirect sys.stdout -> sys.stderr
# before importing FFxivPythonCraft, which calls print() throughout.
REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

HERE = Path(__file__).resolve().parent
BENCH_ROOT = HERE.parents[2]
REPO_DIR = BENCH_ROOT / "solvers" / "classic-and-legacy" / "ffxiv-python-craft" / "repo"

sys.path.insert(0, str(REPO_DIR))
# Config.py resolves config.ini relative to os.path.dirname(sys.argv[0])
ORIG_ARGV0 = sys.argv[0]
sys.argv[0] = str(REPO_DIR / "FFxivCraftHelper.py")

# Stub Windows-only TTS and ACT/Memory GetBall BEFORE importing solver_v2
_tts_mod = types.ModuleType("core.Utils.TTS")
_tts_mod.TTS = lambda s: None
sys.modules["core.Utils.TTS"] = _tts_mod

from core.Simulator import Manager, Role  # noqa: E402
from core.Simulator.Status import Status as SimStatus, StatusBuff  # noqa: E402
from core.Simulator.Definitions import names as SIM_NAMES  # noqa: E402

Manager.managers_load()

_getball_mod = types.ModuleType("core.Utils.GetBall")
_getball_mod.get_ball = lambda: Manager.BallManager.WhiteBall
sys.modules["core.Utils.GetBall"] = _getball_mod

from core.Utils import Config, Logger  # noqa: E402

Config.config.configparser.set("MemoryFixStatus", "open", "False")
Config.config.configparser.set("Log", "open", "False")
Config.config.configparser.set("TTS", "open", "False")
Config.config.configparser.set("AutoTerminator", "open", "False")
Logger.Logger.hideTag("Math")

from solver_v2.Solver import Solver as PyCraftSolver  # noqa: E402
import solver_v2.Solver as _solver_mod  # noqa: E402

_solver_mod.time.sleep = lambda _s: None
sys.argv[0] = ORIG_ARGV0

# Chinese skill name -> SPEC.md canonical English PascalCase
# NOTE: In FFxivPythonCraft Definitions.py:
#   '设计变动' was named 'DesignChanges' -> canonical 'CarefulObservation'
#   '最终确认' was named 'CarefulObservation' -> canonical 'FinalAppraisal'
ZH_TO_EN = {
    "制作": "BasicSynthesis",
    "模范制作": "CarefulSynthesis",
    "高速制作": "RapidSynthesis",
    "集中制作": "IntensiveSynthesis",
    "坯料制作": "Groundwork",
    "精密制作": "DelicateSynthesis",
    "坚信": "MuscleMemory",
    "加工": "BasicTouch",
    "中级加工": "StandardTouch",
    "仓促": "HastyTouch",
    "集中加工": "PreciseTouch",
    "俭约加工": "PrudentTouch",
    "坯料加工": "PreparatoryTouch",
    "比尔格的祝福": "ByregotsBlessing",
    "闲静": "Reflect",
    "精修": "MasterMend",
    "掌握": "Manipulation",
    "俭约": "WasteNot",
    "长期俭约": "WasteNot2",
    "崇敬": "Veneration",
    "改革": "Innovation",
    "阔步": "GreatStrides",
    "观察": "Observe",
    "秘诀": "TricksOfTheTrade",
    "设计变动": "CarefulObservation",
    "最终确认": "FinalAppraisal",
    "工匠的神速技巧": "TrainedEye",
    # 5.x/6.x removed skills (kept faithfully and flagged in notes)
    "专心加工": "PatientTouch",
    "注视加工": "FocusedTouch",
    "注视制作": "FocusedSynthesis",
    "内静": "InnerQuiet",
    "元素之美名": "NameOfTheElements",
    "元素之印记": "BrandOfTheElements",
}

EN_TO_ZH = {v: k for k, v in ZH_TO_EN.items()}

REMOVED_LEGACY_ACTIONS = {
    "PatientTouch",
    "FocusedTouch",
    "FocusedSynthesis",
    "InnerQuiet",
    "NameOfTheElements",
    "BrandOfTheElements",
}

SUPPORTED_ACTIONS = [v for v in ZH_TO_EN.values() if v not in REMOVED_LEGACY_ACTIONS]

CONDITION_TO_BALL = {
    "Normal": Manager.BallManager.WhiteBall,
    "Good": Manager.BallManager.RedBall,
    "Excellent": Manager.BallManager.RainbowBall,
    "Poor": Manager.BallManager.BlackBall,
    "Centered": Manager.BallManager.YellowBall,
    "Sturdy": Manager.BallManager.BlueBall,
    "Pliant": Manager.BallManager.GreenBall,
    "Malleable": Manager.BallManager.DeepBlueBall,
    "Primed": Manager.BallManager.PurpleBall,
    "GoodOmen": Manager.BallManager.WhiteBall,
}

# Only rlvls present in core/Simulator/Definitions.py:suggestProp
ISHGARD_SUPPORTED_RLVLS = {480, 511, 513}


class _NullPrevSkill:
    name = ""


def emit(obj):
    REAL_STDOUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    REAL_STDOUT.flush()


def check_supported(case_obj):
    recipe = case_obj.get("recipe") or {}
    crafter = case_obj.get("crafter") or {}

    level = int(crafter.get("level", 0))
    rlvl = int(recipe.get("recipe_level", 0))
    is_expert = bool(recipe.get("is_expert", False))
    is_cosmic = bool(recipe.get("is_cosmic", False))
    patch = str(case_obj.get("patch") or "").strip()
    category = str(case_obj.get("category") or "").strip()

    if is_cosmic or level != 80 or not is_expert:
        return False, "hardcoded_5.3_5.4_ishgard_only"
    if rlvl not in ISHGARD_SUPPORTED_RLVLS:
        return False, "hardcoded_5.3_5.4_ishgard_only"
    if patch and patch not in {"5.31", "5.41"}:
        return False, "hardcoded_5.3_5.4_ishgard_only"
    if category and category != "expert_ishgard" and patch not in {"5.31", "5.41"}:
        return False, "hardcoded_5.3_5.4_ishgard_only"
    return True, None


def build_sim_status(player, target, state):
    cond = state.get("condition", "Normal")
    ball = CONDITION_TO_BALL.get(cond, Manager.BallManager.WhiteBall)
    buffs_in = state.get("buffs") or {}
    sim_buffs = {}

    # 6.x/7.x inner_quiet stacks (0..10) -> 5.x InnerQuiet lv (1..11, where lv-1 = stacks)
    iq = int(buffs_in.get("inner_quiet", 0))
    if iq > 0:
        sim_buffs[SIM_NAMES["InnerQuiet"]] = StatusBuff(
            Manager.BuffManager.InnerQuiet,
            rounds=99,
            data={"lv": min(11, iq + 1)},
        )

    waste_not = int(buffs_in.get("waste_not", 0))
    if waste_not > 0:
        sim_buffs[SIM_NAMES["WasteNot"]] = StatusBuff(
            Manager.BuffManager.WasteNot, rounds=waste_not
        )

    innovation = int(buffs_in.get("innovation", 0))
    if innovation > 0:
        sim_buffs[SIM_NAMES["Innovation"]] = StatusBuff(
            Manager.BuffManager.Innovation, rounds=innovation
        )

    veneration = int(buffs_in.get("veneration", 0))
    if veneration > 0:
        sim_buffs[SIM_NAMES["Veneration"]] = StatusBuff(
            Manager.BuffManager.Veneration, rounds=veneration
        )

    great_strides = int(buffs_in.get("great_strides", 0))
    if great_strides > 0:
        sim_buffs[SIM_NAMES["GreatStrides"]] = StatusBuff(
            Manager.BuffManager.GreatStrides, rounds=great_strides
        )

    muscle_memory = int(buffs_in.get("muscle_memory", 0))
    if muscle_memory > 0:
        sim_buffs[SIM_NAMES["MuscleMemory"]] = StatusBuff(
            Manager.BuffManager.MuscleMemory, rounds=muscle_memory
        )

    manipulation = int(buffs_in.get("manipulation", 0))
    if manipulation > 0:
        sim_buffs[SIM_NAMES["Manipulation"]] = StatusBuff(
            Manager.BuffManager.Manipulation, rounds=manipulation
        )

    final_appraisal = int(buffs_in.get("final_appraisal", 0))
    if final_appraisal > 0:
        sim_buffs[SIM_NAMES["CarefulObservation"]] = StatusBuff(
            Manager.BuffManager.CarefulObservation, rounds=final_appraisal
        )

    combo = str(buffs_in.get("combo") or "None")
    if combo == "Observe" or state.get("previous_action") == "Observe":
        sim_buffs[SIM_NAMES["Observe"]] = StatusBuff(
            Manager.BuffManager.Observe, rounds=1
        )

    return SimStatus(
        player=player,
        target=target,
        ball=ball,
        rounds=int(state.get("step", 1)),
        currentDurability=int(state.get("durability", target.maxDurability)),
        currentProgress=int(state.get("progress", 0)),
        currentQuality=int(state.get("quality", 0)),
        currentCp=int(state.get("cp", player.maxCp)),
        buffs=sim_buffs,
    )


class EpisodeContext:
    def __init__(self, case_obj):
        recipe = case_obj["recipe"]
        crafter = case_obj["crafter"]

        # Update config before instantiating Solver
        Config.config.configparser.set("player", "lv", str(int(crafter["level"])))
        Config.config.configparser.set("player", "craft", str(int(crafter["craftsmanship"])))
        Config.config.configparser.set("player", "control", str(int(crafter["control"])))
        Config.config.configparser.set("player", "cp", str(int(crafter["max_cp"])))
        Config.config.configparser.set("target", "rlv", str(int(recipe["recipe_level"])))
        Config.config.configparser.set("target", "Durability", str(int(recipe["max_durability"])))
        Config.config.configparser.set("target", "Progress", str(int(recipe["max_progress"])))
        Config.config.configparser.set("target", "Quality", str(int(recipe["max_quality"])))
        Config.config.configparser.set(
            "DesignChange", "open", "True" if crafter.get("specialist") else "False"
        )

        self.solver = PyCraftSolver()
        self.player = self.solver.player
        self.target = self.solver.target
        self.prev_progress = 0
        self.prev_quality = 0

    def decide(self, state):
        status = build_sim_status(self.player, self.target, state)
        prev_act_en = state.get("previous_action")
        prev_skill = _NullPrevSkill()
        if prev_act_en:
            zh = EN_TO_ZH.get(prev_act_en)
            if zh:
                # Detect RNG failures so Stage1/Stage2 failure counters work accurately
                failed = False
                if prev_act_en == "RapidSynthesis" and status.currentProgress == self.prev_progress:
                    failed = True
                elif prev_act_en in ("PatientTouch", "HastyTouch") and status.currentQuality == self.prev_quality:
                    failed = True
                key = f"{zh}:fail" if failed and f"{zh}:fail" in Manager.SkillManager else zh
                if key in Manager.SkillManager:
                    prev_skill = Manager.SkillManager[key]

        self.prev_progress = status.currentProgress
        self.prev_quality = status.currentQuality
        self.solver.status = status
        rec = self.solver.deal(status, prev_skill)
        return rec, self.solver.on_stage


def main():
    episodes = {}

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            emit({"ok": False, "error": f"invalid_json: {exc}"})
            continue

        op = msg.get("op")
        req_id = msg.get("req_id")

        if op == "hello":
            hello_resp = {
                "ok": True,
                "solver_id": "ffxiv-python-craft-step",
                "solver_name": "FFxivPythonCraft (5.31-5.41 Ishgard RuleTree)",
                "mode": "step",
                "device": "cpu",
                "supported_actions": SUPPORTED_ACTIONS,
                "version": "5.41-78c958d",
                "capabilities": {
                    "timing_sensitive": False,
                    "compute_profile": "standard",
                    "memory_profile": "low",
                    "prefers_isolated_process": False,
                },
            }
            if req_id is not None:
                hello_resp["req_id"] = req_id
            emit(hello_resp)
        elif op == "episode_start":
            ep_id = msg.get("episode_id")
            case_obj = msg.get("case") or {}
            supported, reason = check_supported(case_obj)
            if not supported:
                emit(
                    {
                        "req_id": req_id,
                        "ok": True,
                        "supported": False,
                        "reason": reason,
                    }
                )
                continue

            t0 = time.perf_counter()
            try:
                episodes[ep_id] = EpisodeContext(case_obj)
                prep_ms = (time.perf_counter() - t0) * 1000.0
                emit(
                    {
                        "req_id": req_id,
                        "ok": True,
                        "supported": True,
                        "prepare_wall_ms": round(prep_ms, 3),
                    }
                )
            except Exception as exc:
                sys.stderr.write(f"[ffxiv-python-craft] episode_start error: {exc}\n")
                emit(
                    {
                        "req_id": req_id,
                        "ok": False,
                        "supported": False,
                        "reason": f"init_error: {exc}",
                    }
                )
        elif op == "step":
            ep_id = msg.get("episode_id")
            ep = episodes.get(ep_id)
            if ep is None:
                emit(
                    {
                        "req_id": req_id,
                        "ok": False,
                        "error": f"unknown_episode_id: {ep_id}",
                        "action": None,
                    }
                )
                continue

            state = msg.get("state") or {}
            t0 = time.perf_counter()
            try:
                rec, stage_idx = ep.decide(state)
                wall_us = int((time.perf_counter() - t0) * 1_000_000)

                if rec is None or rec == "terminate":
                    emit(
                        {
                            "req_id": req_id,
                            "ok": True,
                            "action": None,
                            "solve_wall_us": wall_us,
                            "iterations": 0,
                            "notes": f"solver_terminated_at_stage_{stage_idx + 1}",
                        }
                    )
                    continue

                action_en = ZH_TO_EN.get(rec, rec)
                resp = {
                    "req_id": req_id,
                    "ok": True,
                    "action": action_en,
                    "solve_wall_us": wall_us,
                    "iterations": 1,
                }
                if action_en in REMOVED_LEGACY_ACTIONS:
                    resp["notes"] = f"legacy_5.x_removed_action:{action_en} (zh={rec})"
                emit(resp)
            except Exception as exc:
                wall_us = int((time.perf_counter() - t0) * 1_000_000)
                sys.stderr.write(f"[ffxiv-python-craft] step error on req_id={req_id}: {exc}\n")
                emit(
                    {
                        "req_id": req_id,
                        "ok": False,
                        "action": None,
                        "solve_wall_us": wall_us,
                        "error": str(exc),
                    }
                )
        elif op == "episode_end":
            ep_id = msg.get("episode_id")
            episodes.pop(ep_id, None)
            emit({"req_id": req_id, "ok": True})
        elif op == "shutdown":
            episodes.clear()
            resp = {"ok": True}
            if req_id is not None:
                resp["req_id"] = req_id
            emit(resp)
            break
        else:
            emit({"req_id": req_id, "ok": False, "error": f"unsupported_op: {op}"})


if __name__ == "__main__":
    main()
