#!/usr/bin/env python3
"""Lightweight CPU-only ONNX inference benchmark & boundary probe for RURI-Craft G1.

Does NOT import torch so peak RSS reflects true ONNX Runtime + NumPy footprint.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import onnxruntime as ort

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "framework-repo"))
from training.contract import (  # noqa: E402
    CONDITIONS,
    CRAFT_BOOLEAN,
    CRAFT_NUMERIC,
    GOAL_KINDS,
    STEP_BOOLEAN,
    STEP_NUMERIC,
    _bool,
    _enhanced_good_condition,
    _number,
    _required,
)


def encode_record(record: dict, action_names: list[str], name_to_index: dict[str, int]) -> np.ndarray:
    feats: list[float] = []
    for name, scale in CRAFT_NUMERIC:
        feats.append(_number(record, f"craftState.{name}") / scale)
    for name in CRAFT_BOOLEAN:
        feats.append(_bool(record, f"craftState.{name}"))
    feats.append(float(_enhanced_good_condition(record)))

    dur_max = _number(record, "craftState.craftDurability")
    prog_max = _number(record, "craftState.craftProgress")
    qual_max = _number(record, "craftState.craftQualityMax")
    cp_max = _number(record, "craftState.statCP")
    feats.extend(
        (
            _number(record, "stepState.durability") / dur_max,
            _number(record, "stepState.progress") / prog_max,
            _number(record, "stepState.quality") / qual_max,
            _number(record, "stepState.remainingCP") / cp_max,
        )
    )
    for name, scale in STEP_NUMERIC:
        feats.append(_number(record, f"stepState.{name}") / scale)
    for name in STEP_BOOLEAN:
        feats.append(_bool(record, f"stepState.{name}"))

    cond = _required(record, "stepState.condition", str)
    feats.extend(1.0 if cond == c else 0.0 for c in CONDITIONS)

    prev = _required(record, "stepState.previousAction", str)
    feats.extend(1.0 if prev == a else 0.0 for a in action_names)
    feats.append(0.0 if prev in name_to_index else 1.0)

    gkind = _required(record, "goal.kind", str)
    feats.extend(1.0 if gkind == g else 0.0 for g in GOAL_KINDS)

    thr = record["goal"]["qualityThreshold"]
    if thr is None:
        feats.extend((0.0, 1.0))
    else:
        feats.extend((float(thr) / qual_max, 0.0))
    feats.append(_number(record, "goal.requiredQuality") / qual_max)
    return np.asarray(feats, dtype=np.float32)


class CSharpOracle:
    def __init__(self, dotnet_bin: str, dll_path: Path):
        self.proc = subprocess.Popen(
            [dotnet_bin, str(dll_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def call(self, op: str, record: dict, **kwargs) -> dict:
        assert self.proc.stdin and self.proc.stdout
        req = {
            "op": op,
            "craftState": record["craftState"],
            "stepState": record["stepState"],
            "goal": record["goal"],
            **kwargs,
        }
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("ModelBenchmark oracle exited unexpectedly")
        return json.loads(line)

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--onnx", default=str(ROOT / "weights/ruri-craft-g1.onnx"))
    parser.add_argument("--metadata", default=str(ROOT / "weights/metadata.json"))
    parser.add_argument("--cases", default=str(ROOT / "framework-repo/benchmarks/g1-cases.jsonl"))
    parser.add_argument("--dll", default=str(ROOT / "framework-repo/tools/ModelBenchmark/bin/Release/net10.0/ModelBenchmark.dll"))
    parser.add_argument("--dotnet", default="dotnet")
    parser.add_argument("--repeats", type=int, default=100)
    parser.add_argument("--output", default=str(ROOT / "reports/pure-onnx-smoke.json"))
    args = parser.parse_args()

    onnx_path = Path(args.onnx)
    metadata = json.loads(Path(args.metadata).read_text(encoding="utf-8"))
    sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
    assert sha == metadata["onnxSha256"], f"SHA256 mismatch: {sha}"

    actions = metadata["actionVocab"]["actions"]
    action_names = [a["name"] for a in actions]
    action_ids = np.array([a["actionId"] for a in actions], dtype=np.int64)
    name_to_index = {a["name"]: a["modelIndex"] for a in actions}

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    t_load0 = time.perf_counter_ns()
    session = ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])
    load_ms = (time.perf_counter_ns() - t_load0) / 1e6

    cases = [
        json.loads(line)
        for line in Path(args.cases).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    oracle = CSharpOracle(args.dotnet, Path(args.dll))
    try:
        # 1. Fetch simulator legal masks for all 24 benchmark states
        legal_by_case = []
        for case in cases:
            resp = oracle.call("state", case)
            assert resp["ok"], resp["error"]
            legal_by_case.append(resp["result"]["legalActionIds"])

        # Warmup
        for case, legal in zip(cases[:4], legal_by_case[:4]):
            mask = np.isin(action_ids, legal).reshape(1, -1)
            x = encode_record(case, action_names, name_to_index).reshape(1, -1)
            for _ in range(50):
                session.run(["policy_logits", "value", "remaining_steps"], {"features": x, "legal_mask": mask})

        # 2. Measure full decision latency (encode + mask + ONNX + argmax) & ONNX-only latency
        full_case_medians = []
        onnx_only_latencies = []
        all_full_latencies = []
        predictions = []
        for case, legal in zip(cases, legal_by_case):
            times_full = []
            x_pre = encode_record(case, action_names, name_to_index).reshape(1, -1)
            mask_pre = np.isin(action_ids, legal).reshape(1, -1)
            for _ in range(args.repeats):
                t0 = time.perf_counter_ns()
                mask = np.isin(action_ids, legal).reshape(1, -1)
                x = encode_record(case, action_names, name_to_index).reshape(1, -1)
                logits, val, rem = session.run(
                    ["policy_logits", "value", "remaining_steps"],
                    {"features": x, "legal_mask": mask},
                )
                idx = int(np.argmax(np.where(mask[0], logits[0], -np.inf)))
                dt_ms = (time.perf_counter_ns() - t0) / 1e6
                times_full.append(dt_ms)
                all_full_latencies.append(dt_ms)

                t1 = time.perf_counter_ns()
                session.run(["policy_logits", "value", "remaining_steps"], {"features": x_pre, "legal_mask": mask_pre})
                onnx_only_latencies.append((time.perf_counter_ns() - t1) / 1e6)

            full_case_medians.append(statistics.median(times_full))
            predictions.append(
                {
                    "caseId": case["caseId"][:20],
                    "segment": case["segment"],
                    "isExpert": case["craftState"]["isExpert"],
                    "action": action_names[idx],
                    "actionId": int(action_ids[idx]),
                    "value": float(val[0]),
                    "remainingSteps": float(rem[0]),
                    "medianDecisionMs": round(statistics.median(times_full), 5),
                }
            )

        # 3. Boundary probes
        probes = {}

        # Probe A: 7.55 Damaged Waterway Component (rLvl=776, conditionFlags=1523, Durability=60, Progress=11250, Quality=31520)
        waterway = {
            "craftState": {
                "statCraftsmanship": 5865,
                "statControl": 5462,
                "statCP": 664,
                "statLevel": 100,
                "unlockedManipulation": True,
                "specialist": True,
                "hasEnhancedGoodCondition": False,
                "itemId": 49100,
                "recipeId": 37900,
                "classJobId": 8,
                "craftLevel": 100,
                "craftDurability": 60,
                "craftProgress": 11250,
                "craftQualityMax": 31520,
                "craftProgressDivider": 180,
                "craftProgressModifier": 100,
                "craftQualityDivider": 180,
                "craftQualityModifier": 100,
                "canHq": False,
                "requireHq": False,
                "isExpert": True,
                "conditionFlags": 1523,
                "isCollectable": True,
                "requiredQuality": 31520,
                "initialQuality": 0,
            },
            "stepState": {
                "index": 1,
                "durability": 60,
                "progress": 0,
                "quality": 0,
                "remainingCP": 664,
                "condition": "Normal",
                "carefulObservationLeft": 3,
                "heartAndSoulAvailable": True,
                "hasHeartAndSoul": False,
                "trainedPerfectionAvailable": True,
                "hasTrainedPerfection": False,
                "quickInnovationAvailable": True,
                "expedienceSteps": 0,
                "previousAction": "None",
                "wasteNotSteps": 0,
                "manipulationSteps": 0,
                "innerQuietStacks": 0,
                "venerationSteps": 0,
                "innovationSteps": 0,
                "greatStridesSteps": 0,
                "finalAppraisalSteps": 0,
                "muscleMemorySteps": 0,
                "hasWasteNot": False,
                "hasManipulation": False,
                "hasVeneration": False,
                "hasInnovation": False,
                "hasGreatStrides": False,
                "hasFinalAppraisal": False,
                "hasMuscleMemory": False,
                "hasExpedience": False,
            },
            "goal": {"kind": "MeetCollectableThreshold", "qualityThreshold": 31520, "requiredQuality": 31520},
        }
        ww_state = oracle.call("state", waterway)
        ww_solve = oracle.call("solve", waterway, timeMs=1000)
        ww_legal = ww_state["result"]["legalActionIds"]
        ww_x = encode_record(waterway, action_names, name_to_index).reshape(1, -1)
        ww_mask = np.isin(action_ids, ww_legal).reshape(1, -1)
        ww_logits, ww_val, ww_rem = session.run(
            ["policy_logits", "value", "remaining_steps"], {"features": ww_x, "legal_mask": ww_mask}
        )
        ww_idx = int(np.argmax(np.where(ww_mask[0], ww_logits[0], -np.inf)))
        probes["waterway_755_flag1523"] = {
            "oracleStateOk": ww_state["ok"],
            "nativeSolve": ww_solve["result"] if ww_solve["ok"] else ww_solve["error"],
            "g1Action": action_names[ww_idx],
            "g1Value": float(ww_val[0]),
            "g1RemainingSteps": float(ww_rem[0]),
        }

        # Probe B: InnerQuiet=10 at Lv100 -> TrainedFinesse (id=109) legal in C# but dropped by G1 vocab
        iq10 = json.loads(json.dumps(waterway))
        iq10["stepState"]["index"] = 8
        iq10["stepState"]["innerQuietStacks"] = 10
        iq10["stepState"]["durability"] = 40
        iq10["stepState"]["remainingCP"] = 400
        iq10_state = oracle.call("state", iq10)
        iq10_legal = iq10_state["result"]["legalActionIds"]
        probes["trained_finesse_gap"] = {
            "csharpLegalContainsTrainedFinesse109": 109 in iq10_legal,
            "g1VocabContainsTrainedFinesse109": int(109) in set(action_ids.tolist()),
            "csharpLegalCount": len(iq10_legal),
            "g1MaskedLegalCount": int(np.isin(action_ids, iq10_legal).sum()),
        }

        # Probe C: Unknown expert conditionFlags (e.g., 2035) -> C# fail-closed
        unk = json.loads(json.dumps(waterway))
        unk["craftState"]["conditionFlags"] = 2035
        unk_state = oracle.call("state", unk)
        probes["unknown_condition_flags_2035"] = {
            "oracleOk": unk_state["ok"],
            "oracleError": unk_state.get("error"),
        }
    finally:
        oracle.close()

    summary = {
        "onnxSha256": sha,
        "onnxRuntimeVersion": ort.__version__,
        "numpyVersion": np.__version__,
        "sessionLoadMs": round(load_ms, 3),
        "casesEvaluated": len(cases),
        "repeatsPerCase": args.repeats,
        "medianOfCaseMediansMs": round(statistics.median(full_case_medians), 5),
        "allDecisionMedianMs": round(statistics.median(all_full_latencies), 5),
        "allDecisionP95Ms": round(float(np.percentile(all_full_latencies, 95)), 5),
        "allDecisionMeanMs": round(statistics.mean(all_full_latencies), 5),
        "onnxOnlyMedianMs": round(statistics.median(onnx_only_latencies), 5),
        "onnxOnlyP95Ms": round(float(np.percentile(onnx_only_latencies, 95)), 5),
        "probes": probes,
        "samplePredictions": predictions[:6],
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
