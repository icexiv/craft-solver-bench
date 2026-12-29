#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE_BASE="${XDG_CACHE_HOME:-/tmp}/craft-solver-bench/craftimizer"

export DOTNET_CLI_HOME="$CACHE_BASE/dotnet"
export NUGET_PACKAGES="$CACHE_BASE/nuget/packages"
export NUGET_HTTP_CACHE_PATH="$CACHE_BASE/nuget/v3-cache"
export NUGET_PLUGINS_CACHE_PATH="$CACHE_BASE/nuget/plugins-cache"
export XDG_DATA_HOME="$CACHE_BASE/xdg/data"
export XDG_CACHE_HOME="$CACHE_BASE/xdg/cache"
export XDG_CONFIG_HOME="$CACHE_BASE/xdg/config"
export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1
export DOTNET_gcServer=0
export DOTNET_GCConserveMemory=5

ARTIFACTS_DIR="$CACHE_BASE/artifacts"

mkdir -p "$DOTNET_CLI_HOME" "$NUGET_PACKAGES" "$NUGET_HTTP_CACHE_PATH" \
         "$NUGET_PLUGINS_CACHE_PATH" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" \
         "$XDG_CONFIG_HOME" "$ARTIFACTS_DIR"

DLL="$ARTIFACTS_DIR/bin/CraftimizerAdapter/release/CraftimizerAdapter.dll"

run_dotnet() {
  if [ -n "${DOTNET_BIN:-}" ] && [ -x "${DOTNET_BIN}" ]; then
    "$DOTNET_BIN" "$@"
  elif command -v dotnet >/dev/null 2>&1; then
    dotnet "$@"
  elif command -v nix >/dev/null 2>&1; then
    nix shell nixpkgs#dotnet-sdk_10 --command dotnet "$@"
  else
    echo "ERROR: .NET 10 SDK (dotnet) not found in PATH. Install .NET 10 SDK or set DOTNET_BIN=/path/to/dotnet." >&2
    exit 1
  fi
}

check_need_build() {
  if [ ! -f "$DLL" ]; then
    return 0
  elif [ "$ROOT/Program.cs" -nt "$DLL" ] || [ "$ROOT/CraftimizerAdapter.csproj" -nt "$DLL" ]; then
    return 0
  fi
  return 1
}

if check_need_build; then
  if command -v flock >/dev/null 2>&1; then
    (
      flock -x 9
      if check_need_build; then
        run_dotnet build "$ROOT/CraftimizerAdapter.csproj" \
          -c Release \
          -p:UseArtifactsOutput=true \
          -p:ArtifactsPath="$ARTIFACTS_DIR" \
          --nologo \
          >&2
      fi
    ) 9>"$ARTIFACTS_DIR/.build.lock"
  else
    run_dotnet build "$ROOT/CraftimizerAdapter.csproj" \
      -c Release \
      -p:UseArtifactsOutput=true \
      -p:ArtifactsPath="$ARTIFACTS_DIR" \
      --nologo \
      >&2
  fi
fi

if [ -n "${DOTNET_BIN:-}" ] && [ -x "${DOTNET_BIN}" ]; then
  exec "$DOTNET_BIN" "$DLL" "$@"
elif command -v dotnet >/dev/null 2>&1; then
  exec dotnet "$DLL" "$@"
elif command -v nix >/dev/null 2>&1; then
  exec nix shell nixpkgs#dotnet-sdk_10 --command dotnet "$DLL" "$@"
else
  echo "ERROR: .NET 10 SDK (dotnet) not found in PATH. Install .NET 10 SDK or set DOTNET_BIN=/path/to/dotnet." >&2
  exit 1
fi
