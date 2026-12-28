#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="$(cd "$HERE/../../.." && pwd)"
export NODE_PATH="$BENCH_ROOT/solvers/classic-and-legacy/teamcraft/smoke/node_modules${NODE_PATH:+:$NODE_PATH}"
if [ -n "${BUN:-}" ] && [ -x "${BUN}" ]; then
  exec "$BUN" run "$HERE/adapter.ts" "$@"
elif command -v bun >/dev/null 2>&1; then
  exec bun run "$HERE/adapter.ts" "$@"
elif command -v nix >/dev/null 2>&1; then
  exec nix shell nixpkgs#bun --command bun run "$HERE/adapter.ts" "$@"
else
  echo "ERROR: bun executable not found in PATH (install bun or set BUN=/path/to/bun)" >&2
  exit 1
fi
