#!/usr/bin/env python3
"""
NDJSON v1 macro adapter for AdvancedTouch (Patch 6.4 / Lv90 cutoff).
Wraps the compiled C++ binary in solvers/classic-and-legacy/advancedtouch/build/advancedtouch
without modifying upstream source.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH_ROOT = HERE.parents[2]
AT_DIR = BENCH_ROOT / "solvers" / "classic-and-legacy" / "advancedtouch"
AT_BIN = AT_DIR / "build" / "advancedtouch"
AT_CWD = AT_DIR / "repo" / "ffxivcraftsolver"

ACTION_MAP = {
    "basicSynth": "BasicSynthesis",
    "carefulSynthesis": "CarefulSynthesis",
    "rapidSynthesis": "RapidSynthesis",
    "focusedSynthesis": "FocusedSynthesis",
    "delicateSynthesis": "DelicateSynthesis",
    "groundwork": "Groundwork",
    "prudentSynthesis": "PrudentSynthesis",
    "intensiveSynthesis": "IntensiveSynthesis",
    "muscleMemory": "MuscleMemory",
    "basicTouch": "BasicTouch",
    "standardTouch": "StandardTouch",
    "advancedTouch": "AdvancedTouch",
    "hastyTouch": "HastyTouch",
    "byregotsBlessing": "ByregotsBlessing",
    "preciseTouch": "PreciseTouch",
    "focusedTouch": "FocusedTouch",
    "prudentTouch": "PrudentTouch",
    "preparatoryTouch": "PreparatoryTouch",
    "trainedEye": "TrainedEye",
    "trainedFinesse": "TrainedFinesse",
    "tricksOfTheTrade": "TricksOfTheTrade",
    "mastersMend": "MasterMend",
    "wasteNot": "WasteNot",
    "wasteNot2": "WasteNot2",
    "manipulation": "Manipulation",
    "innerQuiet": "InnerQuiet",
    "reflect": "Reflect",
    "greatStrides": "GreatStrides",
    "veneration": "Veneration",
    "innovation": "Innovation",
    "finalAppraisal": "FinalAppraisal",
    "observe": "Observe",
}

REMOVED_7X_ACTIONS = {"FocusedSynthesis", "FocusedTouch", "InnerQuiet"}

SUPPORTED_ACTIONS = [
    v for v in ACTION_MAP.values() if v not in REMOVED_7X_ACTIONS
]

VALID_JOBS = {"crp", "bsm", "arm", "gsm", "ltw", "wvr", "alc", "cul"}


def parse_patch(patch_str):
    if not patch_str:
        return None
    m = re.match(r"^\s*(\d+)\.(\d+)", str(patch_str))
    if not m:
        return None
    major = int(m.group(1))
    minor_raw = m.group(2)
    # FF14 patch semantics: 6.4 -> (6, 40), 6.45 -> (6, 45), 6.05 -> (6, 5)
    minor_100 = int(minor_raw.ljust(2, "0")[:2])
    return (major, minor_100)


def check_supported(case_obj):
    recipe = case_obj.get("recipe", {})
    crafter = case_obj.get("crafter", {})

    patch = parse_patch(case_obj.get("patch"))
    level = int(crafter.get("level", 0))
    rlvl = int(recipe.get("recipe_level", 0))
    is_cosmic = bool(recipe.get("is_cosmic", False))

    if is_cosmic or level > 90 or rlvl > 650:
        return False, "cutoff_patch_6.4_lv90"
    if patch is not None and patch > (6, 40):
        return False, "cutoff_patch_6.4_lv90"
    if level <= 0 or rlvl <= 0:
        return False, "invalid_recipe_or_crafter_level"
    return True, None


def extract_sequence(stdout_text):
    idx = stdout_text.rfind("Sequence:")
    if idx != -1:
        tail = stdout_text[idx:]
        m = re.search(r"(\[[^\]]*\])", tail, re.DOTALL)
        if m:
            return json.loads(m.group(1))
    # Fallback: last JSON array line
    for line in reversed(stdout_text.splitlines()):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                pass
    return []


def solve_case(case_obj, generations, population, sims, threads, timeout_s, use_conditionals):
    recipe = case_obj["recipe"]
    crafter = case_obj["crafter"]

    job = str(recipe.get("job", "CRP")).lower()
    if job not in VALID_JOBS:
        job = "crp"

    is_expert = bool(recipe.get("is_expert", False))
    is_collectable = bool(recipe.get("is_collectable", False))
    can_hq = bool(recipe.get("can_hq", True))
    max_quality = int(recipe.get("max_quality", 0))
    target_quality = int(recipe.get("target_quality", max_quality))
    initial_quality = int(recipe.get("initial_quality", 0))

    stats_data = {
        job: {
            "level": int(crafter["level"]),
            "craftsmanship": int(crafter["craftsmanship"]),
            "control": int(crafter["control"]),
            "cp": int(crafter["max_cp"]),
            "good75": bool(crafter.get("splendorous_good_bonus", False)),
        }
    }

    recipe_data = {
        "rlevel": int(recipe["recipe_level"]),
        "difficulty": int(recipe["max_progress"]),
        "durability": int(recipe["max_durability"]),
        "quality": max(1, max_quality),
        "expert": is_expert,
    }

    # Note: AdvancedTouch's options.json has no field to disable 7.0-removed
    # actions (focusedSynthesis/focusedTouch are hardcoded in solver.cpp:allActions).
    options_data = {
        "sims": sims,
        "generations": generations,
        "stepwise generations": 15,
        "population": population,
        "max cache size": 50000,
        "normal lock": not is_expert,
        "threads": threads,
        "use conditionals": use_conditionals,
        "selection pressure": 1.7,
    }

    cmd = [
        str(AT_BIN),
        "solve",
        "-j",
        job,
        "-n",
    ]
    if initial_quality > 0:
        cmd += ["-i", str(initial_quality)]

    if max_quality <= 0:
        cmd += ["-t", "nqonly"]
    elif is_collectable and target_quality > 0 and not can_hq:
        cmd += ["-c", str(max(1, target_quality // 10))]
    elif not can_hq:
        cmd += ["-m"]
    else:
        cmd += ["-q"]

    with tempfile.TemporaryDirectory(prefix="at_adapter_") as tmpdir:
        stats_path = os.path.join(tmpdir, "stats.json")
        recipe_path = os.path.join(tmpdir, "recipe.json")
        opts_path = os.path.join(tmpdir, "options.json")

        with open(stats_path, "w", encoding="utf-8") as f:
            json.dump(stats_data, f)
        with open(recipe_path, "w", encoding="utf-8") as f:
            json.dump(recipe_data, f)
        with open(opts_path, "w", encoding="utf-8") as f:
            json.dump(options_data, f)

        full_cmd = cmd + ["-f", stats_path, "-r", recipe_path, "-o", opts_path]
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            full_cmd,
            cwd=str(AT_CWD),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            # AdvancedTouch installs a SIGINT handler (termFlag = 1) that prints best Sequence
            proc.send_signal(signal.SIGINT)
            try:
                stdout, stderr = proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()

        wall_ms = (time.perf_counter() - t0) * 1000.0
        raw_actions = extract_sequence(stdout)
        if proc.returncode != 0 and not raw_actions:
            raise RuntimeError(
                f"advancedtouch exited with rc={proc.returncode}: {stderr.strip()}"
            )

        mapped = []
        removed_found = []
        for a in raw_actions:
            canon = ACTION_MAP.get(a, a)
            mapped.append(canon)
            if canon in REMOVED_7X_ACTIONS and canon not in removed_found:
                removed_found.append(canon)

        notes_parts = []
        if timed_out:
            notes_parts.append(f"timeout_{timeout_s:.2f}s_sigint_best")
        if not bool(crafter.get("manipulation", True)) and int(crafter["level"]) >= 65:
            notes_parts.append("upstream_stats_cannot_disable_manipulation")
        if removed_found:
            notes_parts.append(
                "contains_7.0_removed_actions:"
                + ",".join(removed_found)
                + " (advancedtouch options.json cannot disable focusedSynthesis/focusedTouch)"
            )
        notes = "; ".join(notes_parts) if notes_parts else None
        return mapped, wall_ms, generations * population, notes


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description="AdvancedTouch NDJSON v1 macro adapter")
    parser.add_argument("--generations", type=int, default=200)
    parser.add_argument("--population", type=int, default=100)
    parser.add_argument("--sims", type=int, default=50)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--use-conditionals", action="store_true", default=False)
    args = parser.parse_args()

    if not AT_BIN.is_file():
        sys.stderr.write(f"ERROR: advancedtouch binary not found at {AT_BIN}\n")
        sys.exit(1)

    threads = args.threads
    generations = args.generations
    population = args.population
    sims = args.sims
    timeout_s = args.timeout
    use_conditionals = args.use_conditionals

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
            if isinstance(msg.get("threads"), int) and msg["threads"] > 0:
                threads = msg["threads"]
            solver_args = msg.get("solver_args") or {}
            if isinstance(solver_args.get("generations"), int):
                generations = solver_args["generations"]
            if isinstance(solver_args.get("population"), int):
                population = solver_args["population"]
            if isinstance(solver_args.get("sims"), int):
                sims = solver_args["sims"]
            if isinstance(solver_args.get("timeout"), (int, float)):
                timeout_s = float(solver_args["timeout"])
            if isinstance(solver_args.get("use_conditionals"), bool):
                use_conditionals = solver_args["use_conditionals"]

            hello_resp = {
                "ok": True,
                "solver_id": "advancedtouch-macro",
                "solver_name": "AdvancedTouch (6.4 GA Macro)",
                "mode": "macro",
                "device": "cpu",
                "supported_actions": SUPPORTED_ACTIONS,
                "version": "6.4-550712a",
                "capabilities": {
                    "timing_sensitive": True,
                    "compute_profile": "standard",
                    "memory_profile": "low",
                    "prefers_isolated_process": False,
                },
            }
            if req_id is not None:
                hello_resp["req_id"] = req_id
            emit(hello_resp)
        elif op == "solve_macro":
            case_obj = msg.get("case") or {}
            supported, reason = check_supported(case_obj)
            if not supported:
                emit(
                    {
                        "req_id": req_id,
                        "ok": True,
                        "supported": False,
                        "reason": reason,
                        "actions": [],
                    }
                )
                continue

            budget_ms = msg.get("budget_ms")
            if isinstance(budget_ms, (int, float)) and budget_ms > 0:
                eff_timeout = max(0.2, float(budget_ms) / 1000.0)
            else:
                eff_timeout = max(0.2, timeout_s)

            try:
                actions, wall_ms, iters, notes = solve_case(
                    case_obj,
                    generations=generations,
                    population=population,
                    sims=sims,
                    threads=threads,
                    timeout_s=eff_timeout,
                    use_conditionals=use_conditionals,
                )
                resp = {
                    "req_id": req_id,
                    "ok": True,
                    "supported": True,
                    "actions": actions,
                    "solve_wall_ms": round(wall_ms, 3),
                    "iterations": iters,
                }
                if notes:
                    resp["notes"] = notes
                emit(resp)
            except Exception as exc:
                sys.stderr.write(f"[advancedtouch] error on req_id={req_id}: {exc}\n")
                emit(
                    {
                        "req_id": req_id,
                        "ok": False,
                        "supported": True,
                        "error": str(exc),
                        "actions": [],
                    }
                )
        elif op == "shutdown":
            resp = {"ok": True}
            if req_id is not None:
                resp["req_id"] = req_id
            emit(resp)
            break
        else:
            emit({"req_id": req_id, "ok": False, "error": f"unsupported_op: {op}"})


if __name__ == "__main__":
    main()
