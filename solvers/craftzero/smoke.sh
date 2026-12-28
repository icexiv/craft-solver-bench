#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${BIN:-$ROOT/target/release/craftzero-serve}"
MODEL="${MODEL:-$ROOT/weights/exit44_soup.safetensors}"
PORT="${PORT:-18765}"
HOST="${HOST:-127.0.0.1}"
SIMS="${SIMS:-512}"
THREADS="${THREADS:-0}"

CACHE_DIR="$ROOT/tmp/smoke-cache"
TIME_LOG="$ROOT/tmp/smoke-time.log"
SERVER_LOG="$ROOT/tmp/smoke-server.log"

mkdir -p "$ROOT/tmp"
rm -rf "$CACHE_DIR" "$TIME_LOG" "$SERVER_LOG"

if [[ ! -x "$BIN" ]]; then
  echo "ERROR: binary not found or not executable: $BIN" >&2
  exit 1
fi
if [[ ! -f "$MODEL" ]]; then
  echo "ERROR: weights not found: $MODEL" >&2
  exit 1
fi

TIME_BIN=""
for cand in /usr/bin/time /run/current-system/sw/bin/time "$(command -v time 2>/dev/null || true)"; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    TIME_BIN="$cand"
    break
  fi
done

WRAPPER_PID=""
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill -INT "$SERVER_PID" 2>/dev/null || true
    for _ in $(seq 1 50); do
      if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        break
      fi
      sleep 0.1
    done
    if kill -0 "$SERVER_PID" 2>/dev/null; then
      kill -TERM "$SERVER_PID" 2>/dev/null || true
    fi
  fi
  if [[ -n "$WRAPPER_PID" ]]; then
    wait "$WRAPPER_PID" 2>/dev/null || true
  fi
  rm -rf "$CACHE_DIR"
}
trap cleanup EXIT

echo "=== Starting craftzero-serve on http://${HOST}:${PORT} (sims=${SIMS}, threads=${THREADS}) ==="
if [[ -n "$TIME_BIN" ]]; then
  "$TIME_BIN" -v -o "$TIME_LOG" \
    "$BIN" \
    --host "$HOST" \
    --port "$PORT" \
    --model "$MODEL" \
    --sims "$SIMS" \
    --threads "$THREADS" \
    --cache-dir "$CACHE_DIR" \
    --no-log \
    >"$SERVER_LOG" 2>&1 &
  WRAPPER_PID=$!
else
  "$BIN" \
    --host "$HOST" \
    --port "$PORT" \
    --model "$MODEL" \
    --sims "$SIMS" \
    --threads "$THREADS" \
    --cache-dir "$CACHE_DIR" \
    --no-log \
    >"$SERVER_LOG" 2>&1 &
  WRAPPER_PID=$!
fi

# Wait for HTTP server readiness
READY=0
for _ in $(seq 1 100); do
  if curl -fsS "http://${HOST}:${PORT}/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.1
done
if [[ "$READY" -ne 1 ]]; then
  echo "ERROR: craftzero-serve failed to become ready" >&2
  cat "$SERVER_LOG" >&2 || true
  exit 1
fi

# Resolve actual craftzero-serve PID (child of time wrapper if wrapped)
if [[ -n "$TIME_BIN" ]]; then
  SERVER_PID="$(pgrep -P "$WRAPPER_PID" -x craftzero-serve | head -n 1 || true)"
fi
if [[ -z "$SERVER_PID" ]]; then
  SERVER_PID="$WRAPPER_PID"
fi

echo "--- Server startup log ---"
cat "$SERVER_LOG"

echo ""
echo "=== 1. GET /health ==="
HEALTH="$(curl -fsS "http://${HOST}:${PORT}/health")"
echo "$HEALTH" | jq '{status, model: {name: .model.name, input_dim: .model.input_dim, num_actions: .model.num_actions, schema_version: .model.schema_version, backend: .model.backend}, server: {rules_version: .server.rules_version, default_sims: .server.default_sims, oracle_threads: .server.oracle_threads, catalog_recipes: .server.catalog_recipes}}'

echo ""
echo "=== 2. GET /recipes/lookup?recipe_id=38246 (7.x Ruined Waterway Expert) ==="
LOOKUP="$(curl -fsS "http://${HOST}:${PORT}/recipes/lookup?recipe_id=38246")"
echo "$LOOKUP" | jq '.matches[0]'

echo ""
echo "=== 3. POST /advise (Req 1: 7.x Waterway Expert 38246, step=0, cold start) ==="
REQ1='{
  "schema_version": 4,
  "craft_id": "smoke-waterway",
  "state_source": "live",
  "starting_quality": 0,
  "target_quality": 31520,
  "sims": '"$SIMS"',
  "recipe": {
    "recipe_id": 38246,
    "is_expert": true,
    "job_level": 100,
    "rlvl": 776,
    "conditions_flag": 1523,
    "durability": 60,
    "quality": 31520,
    "progress": 11250,
    "quality_modifier": 100,
    "quality_divider": 180,
    "progress_modifier": 100,
    "progress_divider": 180,
    "stellar_steady_hand_charges": 0
  },
  "stats": {
    "craftsmanship": 5811,
    "control": 5461,
    "cp": 649,
    "level": 100,
    "manipulation": true,
    "splendorous_buff": false,
    "specialist": true
  },
  "state": {
    "step": 0,
    "progress": 0,
    "quality": 0,
    "durability": 60,
    "cp": 649,
    "condition": 0
  }
}'
RESP1="$(curl -fsS -X POST "http://${HOST}:${PORT}/advise" -H "Content-Type: application/json" -d "$REQ1")"
echo "$RESP1" | jq '{action, terminal, can_finish, sims, sims_executed, elapsed_ms, heads, top3: (.candidates[:3]), meta}'

echo ""
echo "=== 4. POST /advise (Req 2: 7.x Waterway Expert 38246, step=1 after MuscleMemory, warm cache) ==="
REQ2='{
  "schema_version": 4,
  "craft_id": "smoke-waterway",
  "state_source": "live",
  "observed_action": 18,
  "starting_quality": 0,
  "target_quality": 31520,
  "sims": '"$SIMS"',
  "recipe": {
    "recipe_id": 38246,
    "is_expert": true,
    "job_level": 100,
    "rlvl": 776,
    "conditions_flag": 1523,
    "durability": 60,
    "quality": 31520,
    "progress": 11250,
    "quality_modifier": 100,
    "quality_divider": 180,
    "progress_modifier": 100,
    "progress_divider": 180,
    "stellar_steady_hand_charges": 0
  },
  "stats": {
    "craftsmanship": 5811,
    "control": 5461,
    "cp": 649,
    "level": 100,
    "manipulation": true,
    "splendorous_buff": false,
    "specialist": true
  },
  "state": {
    "step": 1,
    "progress": 972,
    "quality": 0,
    "durability": 50,
    "cp": 643,
    "condition": 6,
    "muscle_memory": 5
  }
}'
RESP2="$(curl -fsS -X POST "http://${HOST}:${PORT}/advise" -H "Content-Type: application/json" -d "$REQ2")"
echo "$RESP2" | jq '{action, terminal, can_finish, sims, sims_executed, elapsed_ms, heads, top3: (.candidates[:3]), meta}'

echo ""
echo "=== 5. POST /advise (Req 3: 7.x Cosmic Expert 37520 w/ StellarSteadyHand=1 + MaterialMiracle) ==="
REQ3='{
  "schema_version": 4,
  "craft_id": "smoke-cosmic",
  "state_source": "live",
  "starting_quality": 0,
  "target_quality": 17300,
  "sims": '"$SIMS"',
  "recipe": {
    "recipe_id": 37520,
    "is_expert": true,
    "job_level": 100,
    "rlvl": 728,
    "conditions_flag": 499,
    "durability": 70,
    "quality": 17300,
    "progress": 9700,
    "quality_modifier": 100,
    "quality_divider": 180,
    "progress_modifier": 100,
    "progress_divider": 180,
    "stellar_steady_hand_charges": 1
  },
  "stats": {
    "craftsmanship": 5709,
    "control": 5461,
    "cp": 649,
    "level": 100,
    "manipulation": true,
    "splendorous_buff": false,
    "specialist": true
  },
  "state": {
    "step": 0,
    "progress": 0,
    "quality": 0,
    "durability": 70,
    "cp": 649,
    "condition": 0,
    "stellar_steady_hand_charges": 1,
    "material_miracle_available": true
  }
}'
RESP3="$(curl -fsS -X POST "http://${HOST}:${PORT}/advise" -H "Content-Type: application/json" -d "$REQ3")"
echo "$RESP3" | jq '{action, terminal, can_finish, sims, sims_executed, elapsed_ms, heads, top3: (.candidates[:3]), meta}'

echo ""
echo "=== Live Process Metrics (ps & /proc/$SERVER_PID/status) ==="
ps -p "$SERVER_PID" -o pid,nlwp,rss,vsz,pcpu,comm
grep -E '^(Name|Threads|VmPeak|VmSize|VmHWM|VmRSS):' "/proc/$SERVER_PID/status" || true

# Clean graceful shutdown via SIGINT
kill -INT "$SERVER_PID"
wait "$WRAPPER_PID" || true
SERVER_PID=""
WRAPPER_PID=""

if [[ -f "$TIME_LOG" ]]; then
  echo ""
  echo "=== Resource Summary ($TIME_BIN -v) ==="
  grep -E '(User time|System time|Percent of CPU|Elapsed|Maximum resident set size|Exit status)' "$TIME_LOG" || cat "$TIME_LOG"
fi

echo ""
echo "=== Smoke test passed ==="
