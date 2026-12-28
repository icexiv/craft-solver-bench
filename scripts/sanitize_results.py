#!/usr/bin/env python3
"""Sanitize local machine paths and hostnames inside benchmark result JSONs before publishing.

Only touches `meta.solver_cmd`, `meta.dataset_path`, and `meta.hardware.hostname`.
All benchmark measurements (`summary`, `per_recipe`) remain untouched.
By default scans `results/final`, `results/sensitivity_community`, and `results/waterway_200ep`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

BENCH_ROOT = Path(os.environ.get("BENCH_ROOT", Path(__file__).resolve().parents[1]))
DEFAULT_DIRS = (
    BENCH_ROOT / "results/final",
    BENCH_ROOT / "results/sensitivity_community",
    BENCH_ROOT / "results/waterway_200ep",
)
REPO_SUBDIRS = ("adapters", "dataset", "runner", "solvers", "results", "scripts")
SUBDIR_PREFIX_RE = re.compile(
    r"/(?:[^\s'\"]+/)*(?=(" + "|".join(REPO_SUBDIRS) + r")/)"
)


def sanitize_path_text(text: str, root_str: str, repo_name: str) -> str:
    cleaned = text.replace(root_str.rstrip("/") + "/", "")
    if repo_name:
        cleaned = re.sub(rf"/[^\s'\"]+/{re.escape(repo_name)}/", "", cleaned)
    cleaned = SUBDIR_PREFIX_RE.sub("", cleaned)
    return cleaned


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dir",
        type=Path,
        action="append",
        dest="dirs",
        help="Result JSON directory to sanitize (may be repeated; defaults to final, sensitivity_community, waterway_200ep)",
    )
    parser.add_argument("--hostname", default="benchmark-host", help="Replacement value for meta.hardware.hostname")
    parser.add_argument("--in-place", action="store_true", help="Write sanitized JSON back to disk (default: dry-run)")
    args = parser.parse_args()

    resolved_root = BENCH_ROOT.resolve()
    root_str = str(resolved_root)
    repo_name = resolved_root.name

    target_dirs = args.dirs if args.dirs else [d for d in DEFAULT_DIRS if d.is_dir()]
    files: list[Path] = []
    for d in target_dirs:
        if not d.is_dir():
            print(f"[SKIP] Directory does not exist: {d}")
            continue
        files.extend(sorted(d.glob("*.json")))

    if not files:
        print("No JSON files found in target result directories.")
        return 1

    changed_count = 0
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        meta = data.get("meta")
        if not isinstance(meta, dict):
            continue
        changed = False

        old_cmd = meta.get("solver_cmd")
        if isinstance(old_cmd, str):
            new_cmd = sanitize_path_text(old_cmd, root_str, repo_name)
            if new_cmd != old_cmd:
                meta["solver_cmd"] = new_cmd
                changed = True

        old_ds = meta.get("dataset_path")
        if isinstance(old_ds, str):
            new_ds = sanitize_path_text(old_ds, root_str, repo_name)
            if new_ds != old_ds:
                meta["dataset_path"] = new_ds
                changed = True

        hw = meta.get("hardware")
        if isinstance(hw, dict) and hw.get("hostname") not in (None, args.hostname):
            hw["hostname"] = args.hostname
            changed = True

        if changed:
            changed_count += 1
            mode = "WRITE" if args.in_place else "DRY-RUN"
            try:
                label = str(path.relative_to(resolved_root))
            except ValueError:
                label = str(path)
            print(f"[{mode}] {label}")
            if args.in_place:
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"Processed {len(files)} files across {len(target_dirs)} dir(s) ({changed_count} would change / changed).")
    if not args.in_place and changed_count > 0:
        print("Pass --in-place to apply changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
