#!/usr/bin/env bash
set -euo pipefail

# Clone pinned upstream solver repositories and download model weights listed in solvers/manifest.json.
# Existing directories and files are never overwritten.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${BENCH_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
MANIFEST="$BENCH_ROOT/solvers/manifest.json"

DRY_RUN=0
SKIP_WEIGHTS=0
WITH_REFERENCE=0
LIST_ONLY=0
ONLY_IDS=""

usage() {
  cat <<'EOF'
Usage: scripts/setup_solvers.sh [OPTIONS]

Fetch pinned upstream solver repositories and model weights from solvers/manifest.json.
Never overwrites existing directories or files.

Options:
  --only <id1,id2,...>  Fetch only the specified repo/weight IDs (comma-separated)
  --with-reference      Also fetch reference-only repositories (skipped by default)
  --skip-weights        Do not download model weight files
  --list                List all repo and weight entries in solvers/manifest.json
  --dry-run             Print planned actions without cloning or downloading
  -h, --help            Show this help message

Environment:
  ICEXIV_CRAFT_DIR      If set, symlink solvers/icexiv-craft/repo to this local checkout
                        instead of cloning icexiv-craft.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --only)
      if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == -* ]]; then
        echo "ERROR: --only requires a non-empty comma-separated list of IDs." >&2
        usage >&2
        exit 2
      fi
      ONLY_IDS="$2"
      shift 2
      ;;
    --only=*)
      ONLY_IDS="${1#--only=}"
      if [[ -z "$ONLY_IDS" ]]; then
        echo "ERROR: --only= requires a non-empty comma-separated list of IDs." >&2
        usage >&2
        exit 2
      fi
      shift
      ;;
    --with-reference)
      WITH_REFERENCE=1
      shift
      ;;
    --with-icexiv)
      # Retained for compatibility; icexiv-craft is now fetched by default into solvers/icexiv-craft/repo.
      shift
      ;;
    --skip-weights)
      SKIP_WEIGHTS=1
      shift
      ;;
    --list)
      LIST_ONLY=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "$MANIFEST" ]]; then
  echo "ERROR: manifest not found at $MANIFEST" >&2
  exit 1
fi

if [[ "$LIST_ONLY" -eq 0 ]] && ! command -v git >/dev/null 2>&1; then
  echo "ERROR: git not found in PATH. Please install git first." >&2
  exit 1
fi

python3 - "$BENCH_ROOT" "$MANIFEST" "$DRY_RUN" "$SKIP_WEIGHTS" "$WITH_REFERENCE" "$LIST_ONLY" "$ONLY_IDS" <<'PY'
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

bench_root = Path(sys.argv[1])
manifest_path = Path(sys.argv[2])
dry_run = sys.argv[3] == "1"
skip_weights = sys.argv[4] == "1"
with_reference = sys.argv[5] == "1"
list_only = sys.argv[6] == "1"
only_raw = sys.argv[7].strip()

manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
repos = manifest.get("repos", [])
weights = manifest.get("weights", [])

if list_only:
    print("Benchmark solver repositories (fetched by default):")
    for r in repos:
        if r.get("reference_only"):
            continue
        extra = " [submodules]" if r.get("submodules") else ""
        print(f"  {r['id']:<22} {r['commit'][:10]}  {r['license']:<36} -> {r['path']}{extra}")
    ref_repos = [r for r in repos if r.get("reference_only")]
    if ref_repos:
        print("\nReference-only repositories (skipped unless --with-reference or --only):")
        for r in ref_repos:
            print(f"  {r['id']:<22} {r['commit'][:10]}  {r['license']:<36} -> {r['path']}")
    print("\nModel weights:")
    for w in weights:
        mb = w["size_bytes"] / (1024 * 1024)
        print(f"  {w['id']:<24} {mb:5.2f} MiB  {w['license']:<16} -> {w['path']}")
    sys.exit(0)

valid_repo_ids = {r["id"] for r in repos}
valid_weight_ids = {w["id"] for w in weights}
valid_weight_solvers = {w["solver"] for w in weights}
all_valid_ids = sorted(valid_repo_ids | valid_weight_ids | valid_weight_solvers)

only_set: set[str] | None = None
if only_raw:
    tokens = [x.strip() for x in only_raw.split(",") if x.strip()]
    if not tokens:
        print("ERROR: --only requires at least one non-empty ID.", file=sys.stderr)
        sys.exit(2)
    only_set = set(tokens)
    unknown = sorted(only_set - set(all_valid_ids))
    if unknown:
        print(f"ERROR: unknown --only ID(s): {', '.join(unknown)}", file=sys.stderr)
        print(f"Valid IDs: {', '.join(all_valid_ids)}", file=sys.stderr)
        sys.exit(2)


def run_cmd(cmd: list[str], cwd: Path | None = None) -> None:
    print("  $", " ".join(cmd))
    if not dry_run:
        subprocess.run(cmd, cwd=cwd, check=True)


def clone_and_checkout(entry: dict) -> None:
    entry_id = entry["id"]
    url = entry["url"]
    dest = bench_root / entry["path"]
    commit = entry["commit"]
    submodules = bool(entry.get("submodules", False))
    env_var = entry.get("env_var")

    if dest.exists() or dest.is_symlink():
        print(f"[SKIP] {entry_id}: already exists at {dest}")
        if submodules and not dry_run and (dest / ".gitmodules").is_file():
            run_cmd(["git", "submodule", "update", "--init", "--recursive"], cwd=dest)
        return

    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            target = Path(env_val).expanduser().resolve()
            if not target.exists():
                print(
                    f"ERROR: {env_var}={env_val} does not exist. "
                    f"Create/clone it first or unset {env_var} to clone into {dest}.",
                    file=sys.stderr,
                )
                sys.exit(1)
            rel_target = os.path.relpath(target, start=dest.parent)
            print(f"[LINK] {entry_id}: {dest} -> {rel_target} (via {env_var})")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(rel_target, dest)
            return

    print(f"[CLONE] {entry_id} -> {dest} ({commit[:10]})")
    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
    run_cmd(["git", "clone", "--no-checkout", url, str(dest)])
    run_cmd(["git", "checkout", commit], cwd=dest)
    if submodules:
        run_cmd(["git", "submodule", "update", "--init", "--recursive"], cwd=dest)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_weight(w: dict) -> None:
    dest = bench_root / w["path"]
    expected = w["sha256"].lower()
    if dest.exists():
        if not dry_run:
            actual = sha256_file(dest)
            if actual != expected:
                print(
                    f"[WARN] {w['id']}: existing file {dest} SHA-256 mismatch "
                    f"(got {actual}, expected {expected}); leaving untouched",
                    file=sys.stderr,
                )
                return
        print(f"[SKIP] {w['id']}: already exists at {dest} (SHA-256 ok)")
        return
    print(f"[DOWNLOAD] {w['id']} ({w['license']}) -> {dest}")
    print(f"  URL: {w['url']}")
    if dry_run:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    req = urllib.request.Request(
        w["url"],
        headers={"User-Agent": "craft-solver-bench/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out_f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out_f.write(chunk)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    actual = sha256_file(tmp)
    if actual != expected:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"SHA-256 mismatch for {w['id']}: got {actual}, expected {expected}")
    tmp.replace(dest)
    print(f"  verified SHA-256: {actual}")


for r in repos:
    if only_set is not None:
        if r["id"] not in only_set:
            continue
    else:
        if r.get("reference_only") and not with_reference:
            print(f"[SKIP-REF] {r['id']}: reference-only repo (pass --with-reference to fetch)")
            continue
    clone_and_checkout(r)

if not skip_weights:
    for w in weights:
        if only_set is not None and w["id"] not in only_set and w["solver"] not in only_set:
            continue
        download_weight(w)

print("Done.")
PY
