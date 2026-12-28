#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${BENCH_ROOT:-$(cd "$ROOT/../.." && pwd)}"
export DOTNET_CLI_HOME="$ROOT/.dotnet"
export NUGET_PACKAGES="$ROOT/.nuget/packages"
export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1
mkdir -p "$DOTNET_CLI_HOME" "$NUGET_PACKAGES" "$ROOT/reports"

# Resolve dotnet 10 SDK (DOTNET_BIN env or PATH)
if [ -n "${DOTNET_BIN:-}" ] && [ -x "${DOTNET_BIN}" ]; then
  :
elif command -v dotnet >/dev/null 2>&1; then
  DOTNET_BIN="$(command -v dotnet)"
else
  echo "ERROR: .NET 10 SDK ('dotnet') not found in PATH (install .NET 10 SDK or set DOTNET_BIN=/path/to/dotnet)." >&2
  exit 1
fi
export PATH="$(dirname "$DOTNET_BIN"):$PATH"

# Resolve Python with onnxruntime + numpy (PY_BIN env, local .venv, or PATH)
if [ -n "${PY_BIN:-}" ] && [ -x "${PY_BIN}" ]; then
  :
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PY_BIN="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1 && python3 -c "import numpy, onnxruntime" >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
else
  echo "ERROR: Python with numpy + onnxruntime not found (run ./scripts/build_adapters.sh --only ruri-g1-onnx or set PY_BIN)." >&2
  exit 1
fi

# Resolve GNU time (-v)
if [ -x /usr/bin/time ]; then
  TIME_BIN="/usr/bin/time"
elif [ -x /run/current-system/sw/bin/time ]; then
  TIME_BIN="/run/current-system/sw/bin/time"
else
  TIME_BIN="$(type -P time || true)"
fi

run_timed() {
  local label="$1"
  shift
  echo "=== $label ==="
  if [ -n "$TIME_BIN" ]; then
    "$TIME_BIN" -v "$@"
  else
    "$@"
  fi
}

echo "ROOT=$ROOT"
echo "DOTNET_BIN=$DOTNET_BIN ($("$DOTNET_BIN" --version))"
echo "PY_BIN=$PY_BIN"
echo "TIME_BIN=${TIME_BIN:-none}"

echo "=== 1. Verify ONNX & metadata SHA256 (against metadata.json and solvers/manifest.json) ==="
"$PY_BIN" - "$ROOT" "$BENCH_ROOT/solvers/manifest.json" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
manifest_path = Path(sys.argv[2])
onnx_path = root / "weights/ruri-craft-g1.onnx"
meta_path = root / "weights/metadata.json"

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

meta = json.loads(meta_path.read_text(encoding="utf-8"))
expected_meta_onnx = meta["onnxSha256"].lower()
actual_onnx = sha256_file(onnx_path)
if actual_onnx != expected_meta_onnx:
    raise SystemExit(f"ERROR: ruri-craft-g1.onnx SHA-256 mismatch vs metadata.json: {actual_onnx} != {expected_meta_onnx}")
print(f"  OK ruri-craft-g1.onnx (metadata.json onnxSha256): {actual_onnx}")

if manifest_path.is_file():
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {w["id"]: w for w in manifest.get("weights", [])}
    for wid, path in (("ruri-craft-g1-onnx", onnx_path), ("ruri-craft-g1-metadata", meta_path)):
        if wid in by_id:
            exp = by_id[wid]["sha256"].lower()
            act = sha256_file(path)
            if act != exp:
                raise SystemExit(f"ERROR: {path.name} SHA-256 mismatch vs manifest.json: {act} != {exp}")
            print(f"  OK {path.name} (manifest.json): {act}")
PY

echo "=== 2. Build C# ModelBenchmark (Release, zero NuGet deps) ==="
MODEL_BENCH_DLL="$ROOT/framework-repo/tools/ModelBenchmark/bin/Release/net10.0/ModelBenchmark.dll"
"$DOTNET_BIN" build "$ROOT/framework-repo/tools/ModelBenchmark/ModelBenchmark.csproj" -c Release

run_timed "3. Official model-repo offline ONNX inference (predict.py)" \
  "$PY_BIN" "$ROOT/model-repo/examples/predict.py" \
    --model "$ROOT/weights/ruri-craft-g1.onnx" \
    --metadata "$ROOT/weights/metadata.json" \
    --input "$ROOT/model-repo/examples/example-input.json"

run_timed "4. Pure ONNX Runtime latency + boundary probes (no torch)" \
  "$PY_BIN" "$ROOT/bench_pure_onnx.py" \
    --onnx "$ROOT/weights/ruri-craft-g1.onnx" \
    --metadata "$ROOT/weights/metadata.json" \
    --cases "$ROOT/framework-repo/benchmarks/g1-cases.jsonl" \
    --dll "$MODEL_BENCH_DLL" \
    --dotnet "$DOTNET_BIN" \
    --repeats 100 \
    --output "$ROOT/reports/pure-onnx-smoke.json"

echo "=== 5. Standalone C# native searcher (ModelBenchmark.dll on 24 g1-cases, 1000ms budget/case) ==="
CS_REQ="$ROOT/reports/csharp-24-requests.jsonl"
"$PY_BIN" -c '
import json, pathlib, sys
cases = [json.loads(l) for l in pathlib.Path(sys.argv[1]).read_text().splitlines() if l.strip()]
with pathlib.Path(sys.argv[2]).open("w", encoding="utf-8") as f:
    for c in cases:
        f.write(json.dumps({"op":"solve","craftState":c["craftState"],"stepState":c["stepState"],"goal":c["goal"],"timeMs":1000}) + "\n")
' "$ROOT/framework-repo/benchmarks/g1-cases.jsonl" "$CS_REQ"

CS_OUT="$ROOT/reports/csharp-24-results.jsonl"
run_timed "5a. Run C# ModelBenchmark.dll (24 states)" \
  bash -c '"$1" "$2" < "$3" > "$4"' _ "$DOTNET_BIN" "$MODEL_BENCH_DLL" "$CS_REQ" "$CS_OUT"

"$PY_BIN" -c '
import json, pathlib, statistics, sys
cases = [json.loads(l) for l in pathlib.Path(sys.argv[1]).read_text().splitlines() if l.strip()]
resps = [json.loads(l) for l in pathlib.Path(sys.argv[2]).read_text().splitlines() if l.strip()]
assert len(cases) == len(resps)
for seg in ("all", "ordinary", "expertStrict", "cosmicEstimated"):
    pairs = [(c, r["result"]) for c, r in zip(cases, resps) if seg == "all" or c["segment"] == seg]
    solved = sum(1 for _, r in pairs if r["status"] == "Solved")
    ms = [r["elapsedMs"] for _, r in pairs]
    nodes = [r["expandedNodes"] for _, r in pairs]
    print(f"segment={seg:16s} n={len(pairs):2d} solved={solved:2d} medianMs={statistics.median(ms):8.3f} p95Ms={sorted(ms)[max(0,int(len(ms)*0.95)-1)]:8.3f} totalMs={sum(ms):9.2f} medianNodes={int(statistics.median(nodes))}")
' "$ROOT/framework-repo/benchmarks/g1-cases.jsonl" "$CS_OUT"

if [ "${1:-}" = "--full" ]; then
  "$DOTNET_BIN" build "$ROOT/framework-repo/tools/TeacherChecks/TeacherChecks.csproj" -c Release
  run_timed "6. C# TeacherChecks regression suite" \
    bash -c 'cd "$1" && "$2" tools/TeacherChecks/bin/Release/net10.0/TeacherChecks.dll' _ "$ROOT/framework-repo" "$DOTNET_BIN"

  run_timed "7. Official 48-trajectory paired continuation benchmark (G1 vs NativeSearch)" \
    "$PY_BIN" "$ROOT/framework-repo/scripts/benchmark_model.py" \
      --onnx "$ROOT/weights/ruri-craft-g1.onnx" \
      --metadata "$ROOT/weights/metadata.json" \
      --cases "$ROOT/framework-repo/benchmarks/g1-cases.jsonl" \
      --output "$ROOT/reports/continuation-benchmark.json"
fi

echo "SMOKE_OK"
