#!/usr/bin/env bash
set -euo pipefail

BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Locate GNU time binary (for wall time and Max RSS)
if [ -x /usr/bin/time ]; then
  GNU_TIME="/usr/bin/time"
elif [ -x /run/current-system/sw/bin/time ]; then
  GNU_TIME="/run/current-system/sw/bin/time"
else
  GNU_TIME="$(type -P time || true)"
fi
if [ -z "${GNU_TIME:-}" ] || [ ! -x "$GNU_TIME" ]; then
  echo "ERROR: GNU time binary not found in PATH (install GNU time)." >&2
  exit 1
fi

# Locate bun binary (strictly bun, never node)
if [ -n "${BUN:-}" ] && [ -x "${BUN}" ]; then
  :
elif command -v bun >/dev/null 2>&1; then
  BUN="$(command -v bun)"
else
  echo "ERROR: bun executable not found in PATH (install bun from https://bun.sh or set BUN=/path/to/bun)." >&2
  exit 1
fi

SUMMARY_FILE="$(mktemp)"
trap 'rm -f "$SUMMARY_FILE"' EXIT

run_case() {
  local name="$1"
  local allow_timeout="${2:-0}"
  shift 2
  local metric_file
  metric_file="$(mktemp)"
  echo "================================================================"
  echo "[SMOKE] $name"
  echo "----------------------------------------------------------------"
  local rc=0
  "$GNU_TIME" -f "wall=%es max_rss=%MKB exit=%x" -o "$metric_file" "$@" || rc=$?
  local metrics
  metrics="$(tail -n 1 "$metric_file")"
  rm -f "$metric_file"
  if [ "$rc" -ne 0 ] && ! { [ "$allow_timeout" = "1" ] && [ "$rc" -eq 124 ]; }; then
    echo "[FAIL] $name (exit=$rc) | $metrics"
    printf "%-24s | FAIL (rc=%d) | %s\n" "$name" "$rc" "$metrics" >> "$SUMMARY_FILE"
    return "$rc"
  fi
  echo "[OK] $name | $metrics"
  printf "%-24s | OK           | %s\n" "$name" "$metrics" >> "$SUMMARY_FILE"
}

# 1. Crafty (Rust deterministic MCTS, release CLI via PTY, Lv100 rlvl 690, 100k iters)
run_case "crafty (cli)" 0 \
  python3 "$BASE/crafty/smoke_crafty.py"

# 2. Teamcraft crafting-solver (TS GA via bun + pinned @ffxiv-teamcraft/simulator@3.0.6, Lv90 rlvl 560)
TEAMCRAFT_NODE_PATH="$BASE/teamcraft/smoke/node_modules${NODE_PATH:+:$NODE_PATH}"
run_case "teamcraft (bun)" 0 \
  env NODE_PATH="$TEAMCRAFT_NODE_PATH" "$BUN" run "$BASE/teamcraft/smoke/smoke_teamcraft.ts"

# 3. FCO ffxiv-craft-opt-web (JS GA offline via bun VM wrapper, Lv80 rlvl 480, 40 gen x 100 pop)
run_case "fco (bun)" 0 \
  "$BUN" run "$BASE/fco/smoke_fco.js"

# 4. FFxivPythonCraft (Python standalone rule-tree + Stage3 BFS without ACT/Windows, Lv80 rlvl 511)
run_case "ffxiv-python-craft" 0 \
  python3 "$BASE/ffxiv-python-craft/smoke_pycraft.py"

# 5a. AdvancedTouch solve mode (C++ GA, Lv9 CRP Ash Lumber, 150 gen x 100 pop x 50 sims, 4 threads)
run_case "advancedtouch (solve)" 0 \
  bash -c "cd '$BASE/advancedtouch/repo/ffxivcraftsolver' && '$BASE/advancedtouch/build/advancedtouch' solve -j crp -f examples/9crp50cul.json -r examples/ashlumberrecipe.json -o '$BASE/advancedtouch/smoke_options.json'"

# 5b. AdvancedTouch points mode (-p on Ishgard Grade 2 Expert rlvl 481)
run_case "advancedtouch (points)" 0 \
  bash -c "cd '$BASE/advancedtouch/repo/ffxivcraftsolver' && '$BASE/advancedtouch/build/advancedtouch' solve -j crp -p -f '$BASE/advancedtouch/smoke_lv80.json' -r examples/grade2-expert.json -o '$BASE/advancedtouch/smoke_options.json'"

# 6. ffxiv-crafting-mcts (C++ AlphaGo Zero self-play loop; unbounded main(), bounded to 2s)
if [ -x "$BASE/ffxiv-crafting-mcts/build/ffxiv-crafting-mcts" ]; then
  run_case "ffxiv-crafting-mcts (2s)" 1 \
    timeout 2s "$BASE/ffxiv-crafting-mcts/build/ffxiv-crafting-mcts"
else
  echo "[SKIP] ffxiv-crafting-mcts: optional reference-only binary not built."
fi

echo ""
echo "================================================================"
echo "SUMMARY (wall time & Max RSS)"
echo "----------------------------------------------------------------"
cat "$SUMMARY_FILE"
echo "----------------------------------------------------------------"
echo "Note: thiria (https://thiria.com/expert/) is closed-source Emscripten WASM (not executed)."
