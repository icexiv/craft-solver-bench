"""Scheduler policy registry and shared CLI argument helpers."""

from __future__ import annotations

import argparse
from typing import Type

from .base import ExecutionPolicy
from .policies import (
    DualPoolPhysicalPolicy,
    DualPoolSmtPolicy,
    HeteroStaggeredPolicy,
    StrictPhysicalPolicy,
)

POLICY_REGISTRY: dict[str, Type[ExecutionPolicy]] = {
    StrictPhysicalPolicy.name: StrictPhysicalPolicy,
    DualPoolPhysicalPolicy.name: DualPoolPhysicalPolicy,
    DualPoolSmtPolicy.name: DualPoolSmtPolicy,
    HeteroStaggeredPolicy.name: HeteroStaggeredPolicy,
}

POLICY_NAMES: tuple[str, ...] = tuple(POLICY_REGISTRY.keys())
DEFAULT_POLICY_NAME = StrictPhysicalPolicy.name


def parse_scheduler_opts(raw_opts: list[str] | None) -> dict[str, str]:
    """Parse repeatable `--scheduler-opt KEY=VALUE` CLI arguments."""
    out: dict[str, str] = {}
    if not raw_opts:
        return out
    for item in raw_opts:
        text = item.strip()
        if not text:
            continue
        if "=" not in text:
            raise ValueError(
                f"Invalid --scheduler-opt '{item}': expected KEY=VALUE format."
            )
        k, v = text.split("=", 1)
        key = k.strip()
        if not key:
            raise ValueError(f"Invalid --scheduler-opt '{item}': empty key.")
        out[key] = v.strip()
    return out


def get_policy(
    name: str = DEFAULT_POLICY_NAME,
    options: dict[str, str] | list[str] | None = None,
) -> ExecutionPolicy:
    """Instantiate a registered ExecutionPolicy by name."""
    cls = POLICY_REGISTRY.get(name)
    if cls is None:
        raise ValueError(
            f"Unknown scheduler policy '{name}'. Valid choices: {', '.join(POLICY_NAMES)}"
        )
    if isinstance(options, list):
        opts = parse_scheduler_opts(options)
    elif isinstance(options, dict):
        opts = dict(options)
    else:
        opts = {}
    return cls(opts)


def add_scheduler_args(parser: argparse.ArgumentParser) -> None:
    """Attach unified `--scheduler`, `--scheduler-opt`, and `--no-latency-calibration` flags."""
    parser.add_argument(
        "--scheduler",
        choices=POLICY_NAMES,
        default=DEFAULT_POLICY_NAME,
        help=f"Execution scheduler plugin (default: {DEFAULT_POLICY_NAME}).",
    )
    parser.add_argument(
        "--scheduler-opt",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Optional scheduler plugin parameter override (repeatable).",
    )
    parser.add_argument(
        "--no-latency-calibration",
        action="store_true",
        help="Skip isolated 1P latency calibration shards on oversubscribed/SMT pools.",
    )
