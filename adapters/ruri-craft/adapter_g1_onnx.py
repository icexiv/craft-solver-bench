#!/usr/bin/env python3
"""NDJSON v1 step-mode adapter for RURI-Craft G1 (pure ONNX Runtime + NumPy, no torch)."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort

from ruri_common import (
    DEFAULT_METADATA_PATH,
    DEFAULT_ONNX_PATH,
    build_craft_state_and_goal,
    build_step_state,
    encode_features_v2,
    proto_to_ruri_action,
    ruri_to_proto_action,
    validate_craft_basic,
    write_ndjson,
)

EXPECTED_CONTRACT_ID = "ruri-craft-features-v2-actions-36"


def load_metadata(metadata_path: Path) -> dict[str, Any]:
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    contract_id = metadata.get("contractId")
    if contract_id != EXPECTED_CONTRACT_ID:
        raise ValueError(f"Unexpected metadata contractId={contract_id!r}, expected {EXPECTED_CONTRACT_ID!r}")
    return metadata


def load_session(onnx_path: Path, metadata: dict[str, Any], threads: int) -> ort.InferenceSession:
    actual_sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
    expected_sha = metadata.get("onnxSha256")
    if expected_sha and actual_sha != expected_sha:
        raise ValueError(f"ONNX SHA-256 mismatch: {actual_sha} != {expected_sha}")

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = max(1, int(threads))
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--onnx", default=str(DEFAULT_ONNX_PATH))
    parser.add_argument("--metadata", default=str(DEFAULT_METADATA_PATH))
    parser.add_argument("--threads", type=int, default=None)
    parser.add_argument("--solver-id", default="ruri-g1-onnx")
    args = parser.parse_args()

    onnx_path = Path(args.onnx)
    metadata_path = Path(args.metadata)
    metadata = load_metadata(metadata_path)
    session: ort.InferenceSession | None = None
    session_threads: int | None = None
    cli_threads: int | None = max(1, int(args.threads)) if args.threads is not None else None
    active_threads: int = cli_threads if cli_threads is not None else 1

    def ensure_session() -> ort.InferenceSession:
        nonlocal session, session_threads
        if session is None or session_threads != active_threads:
            session = load_session(onnx_path, metadata, active_threads)
            session_threads = active_threads
        return session

    vocab_entries = metadata["actionVocab"]["actions"]
    action_names: list[str] = [entry["name"] for entry in vocab_entries]
    name_to_index: dict[str, int] = {entry["name"]: int(entry["modelIndex"]) for entry in vocab_entries}
    num_actions = len(action_names)
    if num_actions != 36:
        raise ValueError(f"Expected 36 actions in G1 vocab, got {num_actions}")

    groundwork2_idx = name_to_index.get("Groundwork2")

    # Canonical protocol actions this model can actually emit (35 actions; excludes Groundwork2 alias)
    supported_actions: list[str] = []
    seen_proto: set[str] = set()
    for name in action_names:
        if name == "Groundwork2":
            continue
        proto = ruri_to_proto_action(name)
        if proto not in seen_proto:
            seen_proto.add(proto)
            supported_actions.append(proto)

    release_version = str(metadata.get("releaseVersion", "1.0.0-beta.1"))

    # Active episodes keyed by episode_id -> (craft_state, goal)
    episodes: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        req_id: Any = None
        try:
            msg = json.loads(line)
            op = msg.get("op")
            req_id = msg.get("req_id")

            if op == "hello":
                solver_args = msg.get("solver_args") or {}
                if "ort_threads" in solver_args and solver_args["ort_threads"] is not None:
                    active_threads = max(1, int(solver_args["ort_threads"]))
                elif cli_threads is not None:
                    active_threads = cli_threads
                elif isinstance(msg.get("threads"), int) and msg["threads"] > 0:
                    active_threads = max(1, int(msg["threads"]))
                ensure_session()
                hello_resp: dict[str, Any] = {
                    "ok": True,
                    "solver_id": args.solver_id,
                    "solver_name": "RURI-Craft G1 (ONNX)",
                    "mode": "step",
                    "device": "cpu",
                    "supported_actions": supported_actions,
                    "version": release_version,
                    "capabilities": {
                        "mission_context": False,
                        "time_budget_aware": False,
                        "supports_stellar_steady_hand": False,
                        "supports_material_miracle": "none",
                        "macro_reads_good_bonus": True,
                        "timing_sensitive": False,
                        "compute_profile": "standard",
                        "memory_profile": "low",
                        "prefers_isolated_process": False,
                    },
                }
                if req_id is not None:
                    hello_resp["req_id"] = req_id
                write_ndjson(hello_resp)

            elif op == "episode_start":
                t0 = time.perf_counter_ns()
                episode_id = str(msg["episode_id"])
                case = msg["case"]
                craft_state, goal = build_craft_state_and_goal(case)
                err = validate_craft_basic(craft_state)
                if err is not None:
                    write_ndjson(
                        {
                            "req_id": req_id,
                            "ok": True,
                            "supported": False,
                            "reason": err,
                        }
                    )
                    continue
                episodes[episode_id] = (craft_state, goal)
                prep_ms = (time.perf_counter_ns() - t0) / 1e6
                write_ndjson(
                    {
                        "req_id": req_id,
                        "ok": True,
                        "supported": True,
                        "prepare_wall_ms": round(prep_ms, 4),
                    }
                )

            elif op == "step":
                t0 = time.perf_counter_ns()
                episode_id = str(msg["episode_id"])
                ep = episodes.get(episode_id)
                if ep is None:
                    write_ndjson(
                        {
                            "req_id": req_id,
                            "ok": False,
                            "action": None,
                            "error": f"unknown_episode_id:{episode_id}",
                        }
                    )
                    continue

                craft_state, goal = ep
                step_state = build_step_state(msg["state"], for_csharp=False)
                legal_actions = msg.get("legal_actions") or []

                # Build 36-dim legal mask from intersection of legal_actions and G1 vocab.
                # Open both Groundwork and Groundwork2 when Groundwork is legal; output maps Groundwork2 -> Groundwork.
                mask = np.zeros((1, num_actions), dtype=np.bool_)
                for proto_name in legal_actions:
                    ruri_name = proto_to_ruri_action(str(proto_name))
                    idx = name_to_index.get(ruri_name)
                    if idx is not None:
                        mask[0, idx] = True
                    if ruri_name == "Groundwork" and groundwork2_idx is not None:
                        mask[0, groundwork2_idx] = True

                if not bool(mask.any()):
                    wall_us = int((time.perf_counter_ns() - t0) / 1000)
                    write_ndjson(
                        {
                            "req_id": req_id,
                            "ok": False,
                            "action": None,
                            "error": "empty_legal_action_intersection",
                            "solve_wall_us": wall_us,
                            "iterations": 0,
                        }
                    )
                    continue

                feats = encode_features_v2(craft_state, step_state, goal, action_names, name_to_index)
                x = np.asarray(feats, dtype=np.float32).reshape(1, 106)

                (logits,) = ensure_session().run(["policy_logits"], {"features": x, "legal_mask": mask})
                masked_logits = np.where(mask[0], logits[0], -np.inf)
                best_idx = int(np.argmax(masked_logits))
                proto_action = ruri_to_proto_action(action_names[best_idx])
                wall_us = int((time.perf_counter_ns() - t0) / 1000)

                write_ndjson(
                    {
                        "req_id": req_id,
                        "ok": True,
                        "action": proto_action,
                        "solve_wall_us": wall_us,
                        "iterations": 1,
                    }
                )

            elif op == "episode_end":
                episode_id = str(msg.get("episode_id", ""))
                episodes.pop(episode_id, None)
                write_ndjson({"req_id": req_id, "ok": True})

            elif op == "shutdown":
                resp = {"ok": True}
                if req_id is not None:
                    resp["req_id"] = req_id
                write_ndjson(resp)
                break

            else:
                resp: dict[str, Any] = {"ok": False, "error": f"unknown_op:{op}"}
                if req_id is not None:
                    resp["req_id"] = req_id
                write_ndjson(resp)

        except Exception as exc:
            sys.stderr.write(f"[ruri-g1-onnx] error handling request: {exc}\n")
            sys.stderr.flush()
            resp = {"ok": False, "error": str(exc)}
            if req_id is not None:
                resp["req_id"] = req_id
            write_ndjson(resp)


if __name__ == "__main__":
    main()
