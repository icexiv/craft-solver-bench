#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export DOTNET_CLI_HOME="$ROOT/.dotnet-home"
export NUGET_PACKAGES="$ROOT/.nuget/packages"
export NUGET_HTTP_CACHE_PATH="$ROOT/.nuget/v3-cache"
export NUGET_PLUGINS_CACHE_PATH="$ROOT/.nuget/plugins-cache"
export XDG_DATA_HOME="$ROOT/.xdg/data"
export XDG_CACHE_HOME="$ROOT/.xdg/cache"
export XDG_CONFIG_HOME="$ROOT/.xdg/config"
export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1

mkdir -p "$DOTNET_CLI_HOME" "$NUGET_PACKAGES" "$NUGET_HTTP_CACHE_PATH" \
         "$NUGET_PLUGINS_CACHE_PATH" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME"

if [ -x /usr/bin/time ]; then
  TIME_BIN="/usr/bin/time"
elif [ -x /run/current-system/sw/bin/time ]; then
  TIME_BIN="/run/current-system/sw/bin/time"
else
  TIME_BIN="$(type -P time || true)"
fi

if [ -z "$TIME_BIN" ]; then
  echo "ERROR: GNU time binary not found in PATH." >&2
  exit 1
fi

run_dotnet() {
  if command -v dotnet >/dev/null 2>&1; then
    dotnet "$@"
  elif command -v nix >/dev/null 2>&1; then
    nix shell nixpkgs#dotnet-sdk_10 -c dotnet "$@"
  else
    echo "ERROR: .NET 10 SDK ('dotnet') not found in PATH. Install .NET 10 SDK first." >&2
    exit 1
  fi
}

echo "[1/5] Building CraftimizerHarness (Release, net10.0)..."
run_dotnet build "$ROOT/harness/CraftimizerHarness.csproj" -c Release

DLL="$ROOT/harness/bin/Release/net10.0/CraftimizerHarness.dll"
SEED="${SEED:-42}"
THREADS="${THREADS:-8}"

run_timed() {
  local label="$1"
  shift
  echo ""
  echo "================================================================"
  echo "[$label]"
  echo "================================================================"
  if command -v dotnet >/dev/null 2>&1; then
    "$TIME_BIN" -v dotnet "$DLL" "$@"
  elif command -v nix >/dev/null 2>&1; then
    nix shell nixpkgs#dotnet-sdk_10 -c "$TIME_BIN" -v dotnet "$DLL" "$@"
  else
    echo "ERROR: .NET 10 SDK ('dotnet') not found in PATH. Install .NET 10 SDK first." >&2
    exit 1
  fi
}

run_timed "2/5 StepwiseGenetic (full deterministic macro)" stepwise-genetic "$SEED" "$THREADS"
run_timed "3/5 NextActionForked (stepwise real-time, normal lv100)" next-action-forked "$SEED" "$THREADS"
run_timed "4/5 NextActionForked (stepwise real-time, 7.55 expert rLvl=776)" next-action-expert "$SEED" "$THREADS"
run_timed "5/5 Raphael + Quirks Verification" raphael "$SEED" "$THREADS"
run_timed "Bonus: Simulator/Solver Quirks Check" verify-quirks "$SEED" "$THREADS"
