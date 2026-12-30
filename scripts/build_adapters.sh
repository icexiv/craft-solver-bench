#!/usr/bin/env bash
set -euo pipefail

# Build bench-runner and all (or selected) solver adapters in craft-solver-bench.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${BENCH_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"

ALL_TARGETS=(
  runner
  icexiv-craft
  craftzero
  raphael-rs
  bestcraft
  crafty
  artisan
  craftimizer
  sirencraft
  advancedtouch
  ruri-cs-search
  teamcraft
  ruri-g1-onnx
)

DRY_RUN=0
LIST_ONLY=0
ONLY_IDS=""

usage() {
  cat <<'EOF'
Usage: scripts/build_adapters.sh [OPTIONS]

Build bench-runner and solver adapters after fetching upstream repos via scripts/setup_solvers.sh.

Options:
  --all                 Build all targets (default)
  --only <id1,id2,...>  Build only the specified targets (comma-separated)
  --list                List all available build target IDs
  --dry-run             Print planned build commands without executing
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --all)
      ONLY_IDS=""
      shift
      ;;
    --only)
      if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == -* ]]; then
        echo "ERROR: --only requires a non-empty comma-separated list of target IDs." >&2
        usage >&2
        exit 2
      fi
      ONLY_IDS="$2"
      shift 2
      ;;
    --only=*)
      ONLY_IDS="${1#--only=}"
      if [[ -z "$ONLY_IDS" ]]; then
        echo "ERROR: --only= requires a non-empty comma-separated list of target IDs." >&2
        usage >&2
        exit 2
      fi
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

if [[ "$LIST_ONLY" -eq 1 ]]; then
  printf '%s\n' "${ALL_TARGETS[@]}"
  exit 0
fi

SELECTED=()
if [[ -n "$ONLY_IDS" ]]; then
  IFS=',' read -r -a RAW_IDS <<< "$ONLY_IDS"
  for id in "${RAW_IDS[@]}"; do
    id="${id//[[:space:]]/}"
    [[ -z "$id" ]] && continue
    valid=0
    for t in "${ALL_TARGETS[@]}"; do
      if [[ "$t" == "$id" ]]; then
        valid=1
        break
      fi
    done
    if [[ "$valid" -eq 0 ]]; then
      echo "ERROR: unknown build target '$id'." >&2
      echo "Valid targets: ${ALL_TARGETS[*]}" >&2
      exit 2
    fi
    SELECTED+=("$id")
  done
  if [[ "${#SELECTED[@]}" -eq 0 ]]; then
    echo "ERROR: --only produced an empty target list." >&2
    exit 2
  fi
else
  SELECTED=("${ALL_TARGETS[@]}")
fi

run_cmd() {
  echo "  $ $*"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    "$@"
  fi
}

require_cmd() {
  local bin="$1"
  local hint="$2"
  if ! command -v "$bin" >/dev/null 2>&1; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "  [WARN] required tool '$bin' not found in PATH (hint: $hint)" >&2
      return 0
    fi
    echo "ERROR: required tool '$bin' not found in PATH." >&2
    echo "  Install hint: $hint" >&2
    return 1
  fi
}

run_cargo_release() {
  local manifest="$1"
  require_cmd cargo "Install Rust >= 1.92 via rustup or 'nix develop .#full'."
  run_cmd env -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE LD_LIBRARY_PATH="" \
    cargo build --manifest-path "$manifest" --release
}

build_target() {
  local target="$1"
  echo "=== [BUILD] $target ==="
  case "$target" in
    runner)
      run_cargo_release "$BENCH_ROOT/runner/Cargo.toml"
      ;;
    icexiv-craft)
      if [[ ! -d "$BENCH_ROOT/solvers/icexiv-craft/repo" ]]; then
        echo "ERROR: solvers/icexiv-craft/repo missing. Run ./scripts/setup_solvers.sh --only icexiv-craft first." >&2
        return 1
      fi
      run_cargo_release "$BENCH_ROOT/adapters/icexiv-craft/Cargo.toml"
      ;;
    craftzero)
      if [[ ! -d "$BENCH_ROOT/solvers/craftzero/repo" ]]; then
        echo "ERROR: solvers/craftzero/repo missing. Run ./scripts/setup_solvers.sh --only craftzero first." >&2
        return 1
      fi
      run_cargo_release "$BENCH_ROOT/adapters/craftzero/Cargo.toml"
      ;;
    raphael-rs)
      if [[ ! -d "$BENCH_ROOT/solvers/raphael-rs/repo" ]]; then
        echo "ERROR: solvers/raphael-rs/repo missing. Run ./scripts/setup_solvers.sh --only raphael-rs first." >&2
        return 1
      fi
      run_cargo_release "$BENCH_ROOT/adapters/raphael-rs/Cargo.toml"
      ;;
    bestcraft)
      require_cmd cargo "Install Rust >= 1.85 via rustup or 'nix develop .#full'."
      if [[ ! -d "$BENCH_ROOT/solvers/bestcraft/repo" ]]; then
        echo "ERROR: solvers/bestcraft/repo missing. Run ./scripts/setup_solvers.sh --only bestcraft first." >&2
        return 1
      fi
      run_cmd bash "$BENCH_ROOT/adapters/bestcraft/build.sh"
      ;;
    crafty)
      if [[ ! -d "$BENCH_ROOT/solvers/classic-and-legacy/crafty/repo" ]]; then
        echo "ERROR: solvers/classic-and-legacy/crafty/repo missing. Run ./scripts/setup_solvers.sh --only crafty first." >&2
        return 1
      fi
      run_cargo_release "$BENCH_ROOT/adapters/legacy/crafty/Cargo.toml"
      ;;
    artisan)
      require_cmd dotnet "Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) or 'nix develop .#full'."
      if [[ ! -d "$BENCH_ROOT/solvers/artisan/repo" ]]; then
        echo "ERROR: solvers/artisan/repo missing. Run ./scripts/setup_solvers.sh --only artisan first." >&2
        return 1
      fi
      run_cmd bash "$BENCH_ROOT/adapters/artisan/build.sh"
      ;;
    craftimizer)
      require_cmd dotnet "Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) or 'nix develop .#full'."
      if [[ ! -d "$BENCH_ROOT/solvers/craftimizer/repo" ]]; then
        echo "ERROR: solvers/craftimizer/repo missing. Run ./scripts/setup_solvers.sh --only craftimizer first." >&2
        return 1
      fi
      local cm_root="$BENCH_ROOT/adapters/craftimizer"
      run_cmd env \
        DOTNET_CLI_HOME="$cm_root/.dotnet" \
        NUGET_PACKAGES="$cm_root/.nuget/packages" \
        DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
        DOTNET_CLI_TELEMETRY_OPTOUT=1 \
        DOTNET_NOLOGO=1 \
        dotnet build "$cm_root/CraftimizerAdapter.csproj" \
          -c Release \
          -p:UseArtifactsOutput=true \
          -p:ArtifactsPath="$cm_root/.artifacts"
      ;;
    sirencraft)
      require_cmd dotnet "Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) or 'nix develop .#full'."
      if [[ ! -d "$BENCH_ROOT/solvers/sirencraft/repo" ]]; then
        echo "ERROR: solvers/sirencraft/repo missing. Run ./scripts/setup_solvers.sh --only sirencraft first." >&2
        return 1
      fi
      local sc_root="$BENCH_ROOT/adapters/sirencraft"
      run_cmd env \
        DOTNET_CLI_HOME="$sc_root/.dotnet" \
        NUGET_PACKAGES="$sc_root/.nuget/packages" \
        DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
        DOTNET_CLI_TELEMETRY_OPTOUT=1 \
        DOTNET_NOLOGO=1 \
        dotnet build "$sc_root/SirenCraftAdapter.csproj" \
          -c Release \
          -p:UseArtifactsOutput=true \
          -p:ArtifactsPath="$sc_root/.artifacts"
      ;;
    advancedtouch)
      require_cmd g++ "Install GCC/g++ (C++17) or 'nix develop .#full'."
      local at_src="$BENCH_ROOT/solvers/classic-and-legacy/advancedtouch/repo/ffxivcraftsolver"
      local at_out_dir="$BENCH_ROOT/solvers/classic-and-legacy/advancedtouch/build"
      if [[ ! -d "$at_src/rapidjson/include" ]]; then
        echo "ERROR: advancedtouch rapidjson submodule missing at $at_src/rapidjson/include." >&2
        echo "  Run ./scripts/setup_solvers.sh --only advancedtouch (or git submodule update --init --recursive)." >&2
        return 1
      fi
      if [[ "$DRY_RUN" -eq 0 ]]; then
        mkdir -p "$at_out_dir"
      fi
      run_cmd g++ -O2 -std=c++17 -pthread \
        -include condition_variable \
        -include cstring \
        -include algorithm \
        -I "$at_src/rapidjson/include" \
        "$at_src/advancedtouch.cpp" \
        "$at_src/capi.cpp" \
        "$at_src/craft.cpp" \
        "$at_src/levels.cpp" \
        "$at_src/solver.cpp" \
        "$at_src/stepwise.cpp" \
        -o "$at_out_dir/advancedtouch"
      ;;
    ruri-cs-search)
      require_cmd dotnet "Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) or 'nix develop .#full'."
      local ruri_root="$BENCH_ROOT/solvers/ruri-craft"
      local proj="$ruri_root/framework-repo/tools/ModelBenchmark/ModelBenchmark.csproj"
      if [[ ! -f "$proj" ]]; then
        echo "ERROR: $proj missing. Run ./scripts/setup_solvers.sh --only ruri-framework first." >&2
        return 1
      fi
      run_cmd env \
        DOTNET_CLI_HOME="$ruri_root/.dotnet" \
        NUGET_PACKAGES="$ruri_root/.nuget/packages" \
        DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
        DOTNET_CLI_TELEMETRY_OPTOUT=1 \
        DOTNET_NOLOGO=1 \
        dotnet build "$proj" -c Release
      ;;
    teamcraft)
      require_cmd bun "Install Bun (https://bun.sh) or 'nix develop .#full'."
      local tc_smoke="$BENCH_ROOT/solvers/classic-and-legacy/teamcraft/smoke"
      run_cmd bun install --cwd "$tc_smoke"
      ;;
    ruri-g1-onnx)
      require_cmd python3 "Install Python 3.10+ (with venv/pip) or 'nix develop .#full'."
      local venv_dir="$BENCH_ROOT/solvers/ruri-craft/.venv"
      local req_file="$BENCH_ROOT/adapters/ruri-craft/requirements.txt"
      if [[ ! -x "$venv_dir/bin/python" ]]; then
        run_cmd python3 -m venv "$venv_dir"
      fi
      if [[ -f "$req_file" ]]; then
        run_cmd "$venv_dir/bin/pip" install --upgrade -r "$req_file"
      else
        echo "  Note: $req_file not found; installing onnxruntime and numpy directly."
        run_cmd "$venv_dir/bin/pip" install --upgrade onnxruntime numpy
      fi
      ;;
  esac
}

for t in "${SELECTED[@]}"; do
  build_target "$t"
done

echo "All selected build targets completed (${#SELECTED[@]})."
