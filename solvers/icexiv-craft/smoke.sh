#!/usr/bin/env bash
set -euo pipefail

# Read-only smoke test & resource measurement for icexiv-craft (Pure RL + SH-Det / PUCT)
# Strictly read-only on ICEXIV_CRAFT_DIR: all build artifacts and outputs stay in SCRIPT_DIR.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${BENCH_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
if [[ -z "${ICEXIV_CRAFT_DIR:-}" ]]; then
  if [[ -d "$SCRIPT_DIR/repo" ]]; then
    ICEXIV_CRAFT_DIR="$SCRIPT_DIR/repo"
  else
    ICEXIV_CRAFT_DIR="$BENCH_ROOT/../icexiv-craft"
  fi
fi
WEIGHTS_PATH="${WEIGHTS_PATH:-$BENCH_ROOT/solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv}"
TARGET_DIR="${CARGO_TARGET_DIR:-$SCRIPT_DIR/target}"
OUT_DIR="$SCRIPT_DIR/out"
THREADS="${THREADS:-8}"

if [[ ! -d "$ICEXIV_CRAFT_DIR" ]]; then
  echo "error: icexiv-craft repo not found at $ICEXIV_CRAFT_DIR (set ICEXIV_CRAFT_DIR=/path/to/icexiv-craft)" >&2
  exit 1
fi

BIN="$TARGET_DIR/release/icexiv-craft-rl"
TIME_BIN="$(command -v time || true)"
if [[ -x /run/current-system/sw/bin/time ]]; then
  TIME_BIN="/run/current-system/sw/bin/time"
fi

mkdir -p "$OUT_DIR"

if [[ ! -f "$WEIGHTS_PATH" ]]; then
  echo "error: weights file not found: $WEIGHTS_PATH" >&2
  exit 1
fi

if [[ ! -x "$BIN" ]]; then
  echo "[build] compiling release icexiv-craft-rl into $TARGET_DIR (read-only on $ICEXIV_CRAFT_DIR)..."
  env -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE \
    CARGO_TARGET_DIR="$TARGET_DIR" \
    cargo build \
      --manifest-path "$ICEXIV_CRAFT_DIR/Cargo.toml" \
      --locked \
      --release \
      -p icexiv-craft-rl \
      --bin icexiv-craft-rl
fi

run_timed() {
  local label="$1"
  shift
  local log_file="$OUT_DIR/${label}.log"
  local time_file="$OUT_DIR/${label}.time.txt"
  echo "=== [$label] $* ==="
  if [[ -n "$TIME_BIN" && "$TIME_BIN" != "time" ]]; then
    "$TIME_BIN" -v -o "$time_file" "$@" >"$log_file" 2>&1
    tail -n 25 "$log_file"
    echo "--- resource summary ($label) ---"
    grep -E "User time|System time|Percent of CPU|Elapsed \(wall clock\)|Maximum resident set size" "$time_file" || true
  else
    python3 - "$time_file" "$log_file" "$@" <<'PY'
import os, resource, subprocess, sys, time
time_file, log_file, *cmd = sys.argv[1:]
t0 = time.perf_counter()
with open(log_file, "wb") as lf:
    proc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT)
wall = time.perf_counter() - t0
ru = resource.getrusage(resource.RUSAGE_CHILDREN)
summary = (
    f"Elapsed (wall clock): {wall:.3f} s\n"
    f"User time (seconds): {ru.ru_utime:.3f}\n"
    f"System time (seconds): {ru.ru_stime:.3f}\n"
    f"Maximum resident set size (kbytes): {ru.ru_maxrss}\n"
)
with open(time_file, "w") as tf:
    tf.write(summary)
sys.exit(proc.returncode)
PY
    tail -n 25 "$log_file"
    echo "--- resource summary ($label) ---"
    cat "$time_file"
  fi
}

echo "[info] binary=$BIN"
echo "[info] weights=$WEIGHTS_PATH ($(wc -c < "$WEIGHTS_PATH" | tr -d '[:space:]') bytes)"
echo "[info] threads=$THREADS | device=CPU-only (SIMD f32x16, GPU VRAM = 0 MiB)"

# 1. Pure RL dual-env 840-episode evaluation (budget-ms 0 = zero-search neural policy across 5 modes x 2 envs)
run_timed "eval_pure_rl" \
  "$BIN" eval \
    --weights "$WEIGHTS_PATH" \
    --budget-ms 0 \
    --threads "$THREADS" \
    --out-json "$OUT_DIR/smoke_eval_pure.json" \
    --out-md "$OUT_DIR/smoke_eval_pure.md"

# 2. Single-core forward latency (50k calls) + PUCT search throughput (32 eps x 256 sims)
run_timed "perf_bench" \
  "$BIN" perf-bench \
    --weights "$WEIGHTS_PATH" \
    --threads "$THREADS"

# 3. Stratified 120-episode quick multi-solver check (Pure RL, SH-Det 10ms, SH-Det 20ms, PUCT 20ms, baselines)
run_timed "bench_quick_120" \
  "$BIN" bench-solvers \
    --weights "$WEIGHTS_PATH" \
    --calibrated \
    --quick \
    --mode auto \
    --fast-ms 10 \
    --budget-ms 20 \
    --threads "$THREADS" \
    --out-json "$OUT_DIR/smoke_bench_quick.json" \
    --out-md "$OUT_DIR/smoke_bench_quick.md"

echo "[done] outputs written under $OUT_DIR"
