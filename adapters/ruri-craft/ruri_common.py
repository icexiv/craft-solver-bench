"""Shared protocol/encoding helpers for RURI-Craft NDJSON v1 adapters.

Pure Python standard library only — intentionally never imports torch.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
from pathlib import Path
from typing import Any

ADAPTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = ADAPTER_DIR.parents[1]
SOLVER_DIR = REPO_ROOT / "solvers" / "ruri-craft"

DEFAULT_ONNX_PATH = SOLVER_DIR / "weights" / "ruri-craft-g1.onnx"
DEFAULT_METADATA_PATH = SOLVER_DIR / "weights" / "metadata.json"
DEFAULT_MODEL_BENCHMARK_DLL = (
    SOLVER_DIR
    / "framework-repo"
    / "tools"
    / "ModelBenchmark"
    / "bin"
    / "Release"
    / "net10.0"
    / "ModelBenchmark.dll"
)

# FFXIV ClassJob IDs for Disciples of the Hand (8..=15)
JOB_TO_CLASS_JOB_ID: dict[str, int] = {
    "CRP": 8,
    "BSM": 9,
    "ARM": 10,
    "GSM": 11,
    "LTW": 12,
    "WVR": 13,
    "ALC": 14,
    "CUL": 15,
}

# Exact 19 ExpertProfiles supported by Ruri.Crafting.Rules.ConditionTransitionModel
RURI_SUPPORTED_EXPERT_CONDITION_FLAGS: frozenset[int] = frozenset(
    {
        0,
        19,
        35,
        67,
        115,
        131,
        243,
        259,
        435,
        483,
        499,
        515,
        627,
        995,
        1011,
        1363,
        1459,
        1491,
        1523,
    }
)

# FeatureEncoder v2 constants (exact order from metadata.json)
CRAFT_NUMERIC: tuple[tuple[str, float], ...] = (
    ("statCraftsmanship", 10000.0),
    ("statControl", 10000.0),
    ("statCP", 2000.0),
    ("statLevel", 100.0),
    ("classJobId", 20.0),
    ("craftLevel", 1000.0),
    ("craftDurability", 200.0),
    ("craftProgress", 100000.0),
    ("craftQualityMax", 200000.0),
    ("craftProgressDivider", 1000.0),
    ("craftProgressModifier", 1000.0),
    ("craftQualityDivider", 1000.0),
    ("craftQualityModifier", 1000.0),
    ("conditionFlags", 65535.0),
    ("requiredQuality", 200000.0),
    ("initialQuality", 200000.0),
)

CRAFT_BOOLEAN: tuple[str, ...] = (
    "unlockedManipulation",
    "specialist",
    "canHq",
    "requireHq",
    "isExpert",
    "isCollectable",
    "hasEnhancedGoodCondition",
)

STEP_NUMERIC: tuple[tuple[str, float], ...] = (
    ("index", 100.0),
    ("carefulObservationLeft", 3.0),
    ("expedienceSteps", 4.0),
    ("wasteNotSteps", 8.0),
    ("manipulationSteps", 8.0),
    ("innerQuietStacks", 10.0),
    ("venerationSteps", 4.0),
    ("innovationSteps", 4.0),
    ("greatStridesSteps", 3.0),
    ("finalAppraisalSteps", 5.0),
    ("muscleMemorySteps", 5.0),
)

STEP_BOOLEAN: tuple[str, ...] = (
    "heartAndSoulAvailable",
    "hasHeartAndSoul",
    "trainedPerfectionAvailable",
    "hasTrainedPerfection",
    "quickInnovationAvailable",
    "hasWasteNot",
    "hasManipulation",
    "hasVeneration",
    "hasInnovation",
    "hasGreatStrides",
    "hasFinalAppraisal",
    "hasMuscleMemory",
    "hasExpedience",
)

CONDITIONS: tuple[str, ...] = (
    "Normal",
    "Good",
    "Excellent",
    "Poor",
    "Centered",
    "Sturdy",
    "Pliant",
    "Malleable",
    "Primed",
    "GoodOmen",
    "Robust",
)

GOAL_KINDS: tuple[str, ...] = (
    "CompleteOnly",
    "MeetCollectableThreshold",
    "MaximizeHqQuality",
    "MaximizeExpectedQuality",
)

# Canonical protocol name <-> Ruri CraftAction name
PROTO_TO_RURI_ACTION: dict[str, str] = {
    "MasterMend": "MastersMend",
    "WasteNotII": "WasteNot2",
}

RURI_TO_PROTO_ACTION: dict[str, str] = {
    "MastersMend": "MasterMend",
    "Groundwork2": "Groundwork",
    "CarefulSynthesis2": "CarefulSynthesis",
    "CarefulSynthesis3": "CarefulSynthesis",
}

# Ruri.Core.Crafting.CraftAction int enum IDs -> canonical protocol action name
RURI_CS_ACTION_ID_TO_PROTO: dict[int, str] = {
    1: "BasicSynthesis",
    2: "CarefulSynthesis",
    3: "RapidSynthesis",
    4: "MuscleMemory",
    5: "CarefulSynthesis",
    6: "Groundwork",
    7: "IntensiveSynthesis",
    8: "CarefulSynthesis",
    9: "Groundwork",
    10: "PrudentSynthesis",
    12: "DelicateSynthesis",
    100: "BasicTouch",
    101: "StandardTouch",
    102: "AdvancedTouch",
    103: "HastyTouch",
    104: "ByregotsBlessing",
    105: "PreciseTouch",
    107: "PrudentTouch",
    109: "TrainedFinesse",
    110: "Reflect",
    111: "PreparatoryTouch",
    112: "TrainedEye",
    113: "RefinedTouch",
    114: "DaringTouch",
    200: "TricksOfTheTrade",
    300: "MasterMend",
    301: "WasteNot",
    302: "WasteNot2",
    303: "Manipulation",
    304: "ImmaculateMend",
    401: "Veneration",
    402: "Innovation",
    403: "GreatStrides",
    404: "QuickInnovation",
    500: "Observe",
    600: "HeartAndSoul",
    601: "CarefulObservation",
    602: "TrainedPerfection",
    700: "FinalAppraisal",
}

# All valid C# Ruri.Core.Crafting.CraftAction enum names accepted by System.Text.Json
RURI_CS_VALID_ACTION_NAMES: frozenset[str] = frozenset(
    {
        "None",
        "BasicSynthesis",
        "CarefulSynthesis",
        "RapidSynthesis",
        "MuscleMemory",
        "CarefulSynthesis2",
        "Groundwork",
        "IntensiveSynthesis",
        "CarefulSynthesis3",
        "Groundwork2",
        "PrudentSynthesis",
        "FocusedSynthesis",
        "DelicateSynthesis",
        "BasicTouch",
        "StandardTouch",
        "AdvancedTouch",
        "HastyTouch",
        "ByregotsBlessing",
        "PreciseTouch",
        "PatientTouch",
        "PrudentTouch",
        "FocusedTouch",
        "TrainedFinesse",
        "Reflect",
        "PreparatoryTouch",
        "TrainedEye",
        "RefinedTouch",
        "DaringTouch",
        "TricksOfTheTrade",
        "MastersMend",
        "WasteNot",
        "WasteNot2",
        "Manipulation",
        "ImmaculateMend",
        "InnerQuiet",
        "Veneration",
        "Innovation",
        "GreatStrides",
        "QuickInnovation",
        "Observe",
        "FocusedObserve",
        "HeartAndSoul",
        "CarefulObservation",
        "TrainedPerfection",
        "FinalAppraisal",
        "RemoveFinalAppraisal",
    }
)

# Canonical protocol actions supported by C# ModelBenchmark (36 actions: missing StellarSteadyHand, MaterialMiracle)
RURI_CS_SUPPORTED_PROTOCOL_ACTIONS: tuple[str, ...] = (
    "MuscleMemory",
    "Reflect",
    "BasicSynthesis",
    "CarefulSynthesis",
    "Groundwork",
    "RapidSynthesis",
    "IntensiveSynthesis",
    "PrudentSynthesis",
    "BasicTouch",
    "StandardTouch",
    "AdvancedTouch",
    "PrudentTouch",
    "PreparatoryTouch",
    "HastyTouch",
    "DaringTouch",
    "PreciseTouch",
    "RefinedTouch",
    "ByregotsBlessing",
    "TrainedFinesse",
    "DelicateSynthesis",
    "Veneration",
    "Innovation",
    "GreatStrides",
    "Manipulation",
    "WasteNot",
    "WasteNot2",
    "MasterMend",
    "ImmaculateMend",
    "Observe",
    "TricksOfTheTrade",
    "HeartAndSoul",
    "CarefulObservation",
    "TrainedPerfection",
    "QuickInnovation",
    "FinalAppraisal",
    "TrainedEye",
)


def proto_to_ruri_action(name: str | None) -> str:
    if not name:
        return "None"
    return PROTO_TO_RURI_ACTION.get(name, name)


def ruri_to_proto_action(name: str) -> str:
    return RURI_TO_PROTO_ACTION.get(name, name)


def build_craft_state_and_goal(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    recipe = case["recipe"]
    crafter = case["crafter"]

    job_str = str(recipe.get("job", "CRP")).upper()
    class_job_id = JOB_TO_CLASS_JOB_ID.get(job_str, 8)

    max_durability = int(recipe.get("max_durability", recipe.get("durability", 0)))
    max_progress = int(recipe["max_progress"])
    max_quality = int(recipe["max_quality"])
    initial_quality = int(recipe.get("initial_quality", 0))
    is_expert = bool(recipe.get("is_expert", False))
    is_collectable = bool(recipe.get("is_collectable", recipe.get("always_collectable", False)))
    can_hq = bool(recipe.get("can_hq", False))
    conditions_flag = int(recipe.get("conditions_flag", 15))
    min_quality = int(recipe.get("min_quality") or recipe.get("required_quality") or 0)
    target_quality_raw = recipe.get("target_quality")
    target_quality = int(target_quality_raw) if target_quality_raw is not None else min_quality

    # Per SOLVER_REPORT.md: craftLevel MUST be class_job_level (e.g. 50/90/100), not rlvl.
    craft_level = int(recipe["class_job_level"])

    stat_cp = int(crafter.get("max_cp", crafter.get("cp", 0)))

    # Goal mapping aligned with Ruri's SolverGoal and g1-cases.jsonl
    if max_quality <= 0 or (target_quality <= 0 and not can_hq and not is_collectable and not is_expert):
        goal: dict[str, Any] = {
            "kind": "CompleteOnly",
            "qualityThreshold": None,
            "requiredQuality": 0,
        }
    elif is_expert or is_collectable or not can_hq:
        thr = target_quality if target_quality > 0 else max_quality
        thr = min(thr, max_quality)
        goal = {
            "kind": "MeetCollectableThreshold",
            "qualityThreshold": thr,
            "requiredQuality": thr,
        }
    else:
        thr = target_quality if target_quality > 0 else max_quality
        thr = min(thr, max_quality)
        if thr >= max_quality:
            goal = {
                "kind": "MaximizeHqQuality",
                "qualityThreshold": max_quality,
                "requiredQuality": max_quality,
            }
        else:
            goal = {
                "kind": "MeetCollectableThreshold",
                "qualityThreshold": thr,
                "requiredQuality": thr,
            }

    craft_state: dict[str, Any] = {
        "statCraftsmanship": int(crafter["craftsmanship"]),
        "statControl": int(crafter["control"]),
        "statCP": stat_cp,
        "statLevel": int(crafter["level"]),
        "unlockedManipulation": bool(crafter.get("manipulation", False)),
        "specialist": bool(crafter.get("specialist", False)),
        "hasEnhancedGoodCondition": bool(crafter.get("splendorous_good_bonus", False)),
        "itemId": int(case.get("item_id", recipe.get("item_id", 0))),
        "recipeId": int(case.get("recipe_id", recipe.get("recipe_id", 0))),
        "classJobId": class_job_id,
        "craftLevel": craft_level,
        "craftDurability": max_durability,
        "craftProgress": max_progress,
        "craftQualityMax": max_quality,
        "craftProgressDivider": int(recipe["progress_divider"]),
        "craftProgressModifier": int(recipe["progress_modifier"]),
        "craftQualityDivider": int(recipe["quality_divider"]),
        "craftQualityModifier": int(recipe["quality_modifier"]),
        "canHq": can_hq,
        "requireHq": False,
        "isExpert": is_expert,
        "conditionFlags": conditions_flag,
        "isCollectable": is_collectable,
        "requiredQuality": min_quality,
        "initialQuality": initial_quality,
    }
    return craft_state, goal


def validate_craft_basic(craft_state: dict[str, Any]) -> str | None:
    if craft_state["craftDurability"] <= 0:
        return "invalid_durability"
    if craft_state["craftProgress"] <= 0:
        return "invalid_progress"
    if craft_state["craftQualityMax"] < 0:
        return "invalid_quality"
    if craft_state["statCP"] < 0 or craft_state["statLevel"] <= 0:
        return "invalid_crafter_stats"
    if craft_state["craftProgressDivider"] <= 0 or craft_state["craftQualityDivider"] <= 0:
        return "invalid_dividers"
    return None


def build_step_state(state: dict[str, Any], *, for_csharp: bool = False) -> dict[str, Any]:
    buffs = state.get("buffs") or {}

    waste_not = int(buffs.get("waste_not", 0))
    manipulation = int(buffs.get("manipulation", 0))
    inner_quiet = int(buffs.get("inner_quiet", 0))
    veneration = int(buffs.get("veneration", 0))
    innovation = int(buffs.get("innovation", 0))
    great_strides = int(buffs.get("great_strides", 0))
    final_appraisal = int(buffs.get("final_appraisal", 0))
    muscle_memory = int(buffs.get("muscle_memory", 0))
    expedience = 1 if buffs.get("expedience", False) else 0
    careful_obs = int(buffs.get("careful_observation_charges", 0))

    raw_prev = state.get("previous_action")
    combo = buffs.get("combo")
    if raw_prev == "StandardTouch" and combo == "None":
        raw_prev = "None"
    elif not raw_prev:
        if combo in ("BasicTouch", "StandardTouch", "Observe"):
            raw_prev = combo
    prev_ruri = proto_to_ruri_action(raw_prev)
    if for_csharp and prev_ruri not in RURI_CS_VALID_ACTION_NAMES:
        prev_ruri = "None"

    step_index = int(state.get("step", 1))
    if step_index < 1:
        step_index = 1

    condition = str(state.get("condition", "Normal"))

    return {
        "index": step_index,
        "durability": int(state["durability"]),
        "progress": int(state["progress"]),
        "quality": int(state["quality"]),
        "remainingCP": int(state["cp"]),
        "condition": condition,
        "carefulObservationLeft": careful_obs,
        "heartAndSoulAvailable": bool(buffs.get("heart_and_soul_available", False)),
        "hasHeartAndSoul": bool(buffs.get("heart_and_soul_active", False)),
        "trainedPerfectionAvailable": bool(buffs.get("trained_perfection_available", False)),
        "hasTrainedPerfection": bool(buffs.get("trained_perfection_active", False)),
        "quickInnovationAvailable": bool(buffs.get("quick_innovation_available", False)),
        "expedienceSteps": expedience,
        "previousAction": prev_ruri,
        "wasteNotSteps": waste_not,
        "manipulationSteps": manipulation,
        "innerQuietStacks": inner_quiet,
        "venerationSteps": veneration,
        "innovationSteps": innovation,
        "greatStridesSteps": great_strides,
        "finalAppraisalSteps": final_appraisal,
        "muscleMemorySteps": muscle_memory,
        "hasWasteNot": waste_not > 0,
        "hasManipulation": manipulation > 0,
        "hasVeneration": veneration > 0,
        "hasInnovation": innovation > 0,
        "hasGreatStrides": great_strides > 0,
        "hasFinalAppraisal": final_appraisal > 0,
        "hasMuscleMemory": muscle_memory > 0,
        "hasExpedience": expedience > 0,
    }


def encode_features_v2(
    craft_state: dict[str, Any],
    step_state: dict[str, Any],
    goal: dict[str, Any],
    action_names: list[str],
    name_to_index: dict[str, int],
) -> list[float]:
    """Encode 106-dim FeatureEncoder v2 vector matching metadata.json."""
    feats: list[float] = []

    # [0..15] craft numeric
    for name, scale in CRAFT_NUMERIC:
        feats.append(float(craft_state[name]) / scale)

    # [16..22] craft boolean (including hasEnhancedGoodCondition at idx 22)
    for name in CRAFT_BOOLEAN:
        feats.append(1.0 if craft_state[name] else 0.0)

    # [23..26] normalized step ratios
    dur_max = max(1.0, float(craft_state["craftDurability"]))
    prog_max = max(1.0, float(craft_state["craftProgress"]))
    qual_max_raw = float(craft_state["craftQualityMax"])
    qual_max = qual_max_raw if qual_max_raw > 0.0 else 1.0
    cp_max = max(1.0, float(craft_state["statCP"]))

    feats.append(float(step_state["durability"]) / dur_max)
    feats.append(float(step_state["progress"]) / prog_max)
    feats.append(float(step_state["quality"]) / qual_max if qual_max_raw > 0.0 else 0.0)
    feats.append(float(step_state["remainingCP"]) / cp_max)

    # [27..37] step numeric
    for name, scale in STEP_NUMERIC:
        feats.append(float(step_state[name]) / scale)

    # [38..50] step boolean
    for name in STEP_BOOLEAN:
        feats.append(1.0 if step_state[name] else 0.0)

    # [51..61] condition one-hot (11 dims; Robust at 61 is 0.0 under external observation)
    cond = step_state["condition"]
    for c in CONDITIONS:
        feats.append(1.0 if cond == c else 0.0)

    # [62..98] previousAction one-hot (36 vocab actions + UnknownOrNone)
    prev = step_state["previousAction"]
    for a in action_names:
        feats.append(1.0 if prev == a else 0.0)
    feats.append(0.0 if prev in name_to_index else 1.0)

    # [99..105] goal one-hot (4) + qualityThreshold/max + qualityThresholdIsNull + requiredQuality/max
    gkind = goal["kind"]
    for g in GOAL_KINDS:
        feats.append(1.0 if gkind == g else 0.0)

    thr = goal.get("qualityThreshold")
    if thr is None:
        feats.append(0.0)
        feats.append(1.0)
    else:
        feats.append(float(thr) / qual_max if qual_max_raw > 0.0 else 0.0)
        feats.append(0.0)
    feats.append(float(goal.get("requiredQuality", 0)) / qual_max if qual_max_raw > 0.0 else 0.0)

    if len(feats) != 106 or not all(math.isfinite(v) for v in feats):
        raise ValueError(f"Invalid feature vector (len={len(feats)})")
    return feats


def resolve_dotnet_bin() -> str:
    env_bin = os.environ.get("DOTNET_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("dotnet")
    if found:
        return found
    raise FileNotFoundError(
        ".NET 10 SDK (dotnet) not found in PATH (install .NET 10 SDK or set DOTNET_BIN=/path/to/dotnet)"
    )


def write_ndjson(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
