#!/usr/bin/env python3
"""NDJSON v1 step-mode adapter bridging persistent C# ModelBenchmark.dll for RURI-Craft."""
from __future__ import annotations

import argparse
import atexit
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ruri_common import (
    DEFAULT_MODEL_BENCHMARK_DLL,
    RURI_CS_ACTION_ID_TO_PROTO,
    RURI_CS_SUPPORTED_PROTOCOL_ACTIONS,
    RURI_SUPPORTED_EXPERT_CONDITION_FLAGS,
    build_craft_state_and_goal,
    build_step_state,
    resolve_dotnet_bin,
    validate_craft_basic,
    write_ndjson,
)


class ModelBenchmarkBridge:
    """Persistent subprocess wrapper around ModelBenchmark.dll."""

    def __init__(self, dotnet_bin: str, dll_path: Path) -> None:
        self.dotnet_bin = dotnet_bin
        self.dll_path = dll_path
        self.proc: subprocess.Popen[str] | None = None

    def ensure_started(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        if not self.dll_path.is_file():
            raise FileNotFoundError(f"ModelBenchmark.dll not found: {self.dll_path}")
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or "/tmp") / "craft-solver-bench" / "ruri-cs-search"
        env = os.environ.copy()
        env.setdefault("DOTNET_CLI_HOME", str(cache_dir / "dotnet"))
        env.setdefault("NUGET_PACKAGES", str(cache_dir / "nuget" / "packages"))
        env.setdefault("DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "1")
        env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
        env.setdefault("DOTNET_NOLOGO", "1")
        self.proc = subprocess.Popen(
            [self.dotnet_bin, str(self.dll_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.ensure_started()
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            rc = self.proc.poll()
            self.proc = None
            raise RuntimeError(f"ModelBenchmark.dll exited unexpectedly (rc={rc})")
        return json.loads(line)

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        finally:
            self.proc = None


def clamp_time_ms(value: int) -> int:
    return max(1, min(10000, int(value)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dll", default=str(DEFAULT_MODEL_BENCHMARK_DLL))
    parser.add_argument("--dotnet", default=None)
    parser.add_argument("--budget-ms", type=int, default=250, help="Default per-step search budget in ms (1..10000)")
    parser.add_argument(
        "--force-budget-ms",
        action="store_true",
        help="Pin CLI --budget-ms even when step/hello specify budget_ms",
    )
    parser.add_argument("--solver-id", default="ruri-cs-search")
    args = parser.parse_args()

    dotnet_bin = args.dotnet or resolve_dotnet_bin()
    bridge = ModelBenchmarkBridge(dotnet_bin, Path(args.dll))
    atexit.register(bridge.close)

    default_budget_ms = clamp_time_ms(args.budget_ms)
    force_budget_ms = bool(args.force_budget_ms)
    episodes: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    try:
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
                    if "time_ms" in solver_args and solver_args["time_ms"] is not None:
                        default_budget_ms = clamp_time_ms(int(solver_args["time_ms"]))
                        force_budget_ms = True
                    elif not force_budget_ms and msg.get("budget_ms") is not None:
                        default_budget_ms = clamp_time_ms(int(msg["budget_ms"]))

                    # Warm start persistent .NET subprocess during handshake so episode steps stay low-overhead
                    bridge.ensure_started()
                    hello_resp: dict[str, Any] = {
                        "ok": True,
                        "solver_id": args.solver_id,
                        "solver_name": "RURI-Craft C# Search (ModelBenchmark)",
                        "mode": "step",
                        "device": "cpu",
                        "supported_actions": list(RURI_CS_SUPPORTED_PROTOCOL_ACTIONS),
                        "version": "0.1.0",
                        "capabilities": {
                            "mission_context": False,
                            "time_budget_aware": False,
                            "supports_stellar_steady_hand": False,
                            "supports_material_miracle": "none",
                            "macro_reads_good_bonus": True,
                            "timing_sensitive": True,
                            "compute_profile": "heap_managed",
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

                    # Faithfully gate expert recipes against Ruri's 19 hardcoded ExpertProfiles
                    if craft_state["isExpert"] and craft_state["conditionFlags"] not in RURI_SUPPORTED_EXPERT_CONDITION_FLAGS:
                        write_ndjson(
                            {
                                "req_id": req_id,
                                "ok": True,
                                "supported": False,
                                "reason": "unmodeled_expert_conditions_flag",
                            }
                        )
                        continue

                    bridge.ensure_started()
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
                    step_state = build_step_state(msg["state"], for_csharp=True)

                    if force_budget_ms or msg.get("budget_ms") is None:
                        time_ms = default_budget_ms
                    else:
                        time_ms = clamp_time_ms(int(msg["budget_ms"]))

                    resp = bridge.call(
                        {
                            "op": "solve",
                            "craftState": craft_state,
                            "stepState": step_state,
                            "goal": goal,
                            "timeMs": time_ms,
                        }
                    )
                    wall_us = int((time.perf_counter_ns() - t0) / 1000)

                    if not resp.get("ok"):
                        write_ndjson(
                            {
                                "req_id": req_id,
                                "ok": False,
                                "action": None,
                                "error": str(resp.get("error", "csharp_solver_error")),
                                "solve_wall_us": wall_us,
                                "iterations": 0,
                            }
                        )
                        continue

                    res = resp["result"]
                    action_id = int(res.get("action", 0))
                    expanded_nodes = int(res.get("expandedNodes", 0))
                    solver_status = str(res.get("status", ""))
                    solver_reason = res.get("reason")

                    if action_id == 0:
                        out: dict[str, Any] = {
                            "req_id": req_id,
                            "ok": True,
                            "action": None,
                            "solve_wall_us": wall_us,
                            "iterations": expanded_nodes,
                            "solver_status": solver_status,
                        }
                        if solver_reason:
                            out["reason"] = str(solver_reason)
                        write_ndjson(out)
                        continue

                    proto_action = RURI_CS_ACTION_ID_TO_PROTO.get(action_id)
                    if proto_action is None:
                        write_ndjson(
                            {
                                "req_id": req_id,
                                "ok": False,
                                "action": None,
                                "error": f"unmapped_ruri_action_id:{action_id}",
                                "solve_wall_us": wall_us,
                                "iterations": expanded_nodes,
                            }
                        )
                        continue

                    legal_actions = msg.get("legal_actions")
                    if legal_actions and proto_action not in legal_actions:
                        write_ndjson(
                            {
                                "req_id": req_id,
                                "ok": False,
                                "action": None,
                                "error": f"solver_returned_illegal_action:{proto_action}",
                                "solve_wall_us": wall_us,
                                "iterations": expanded_nodes,
                                "solver_status": solver_status,
                            }
                        )
                        continue

                    write_ndjson(
                        {
                            "req_id": req_id,
                            "ok": True,
                            "action": proto_action,
                            "solve_wall_us": wall_us,
                            "iterations": expanded_nodes,
                            "solver_status": solver_status,
                        }
                    )

                elif op == "episode_end":
                    episode_id = str(msg.get("episode_id", ""))
                    episodes.pop(episode_id, None)
                    write_ndjson({"req_id": req_id, "ok": True})

                elif op == "shutdown":
                    bridge.close()
                    resp = {"ok": True}
                    if req_id is not None:
                        resp["req_id"] = req_id
                    write_ndjson(resp)
                    break

                else:
                    resp = {"ok": False, "error": f"unknown_op:{op}"}
                    if req_id is not None:
                        resp["req_id"] = req_id
                    write_ndjson(resp)

            except Exception as exc:
                sys.stderr.write(f"[ruri-cs-search] error handling request: {exc}\n")
                sys.stderr.flush()
                resp = {"ok": False, "error": str(exc)}
                if req_id is not None:
                    resp["req_id"] = req_id
                write_ndjson(resp)
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
