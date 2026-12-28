#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE_DIR="${XDG_CACHE_HOME:-/tmp}/craft-solver-bench/artisan"
export DOTNET_CLI_HOME="$CACHE_DIR/dotnet"
export NUGET_PACKAGES="$CACHE_DIR/nuget/packages"
export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1

mkdir -p "$DOTNET_CLI_HOME" "$NUGET_PACKAGES"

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

echo "[adapters/artisan/build.sh] Building ArtisanAdapter (Release, net10.0)..." >&2
run_dotnet build "$ROOT_DIR/ArtisanAdapter.csproj" -c Release -v minimal >&2
echo "[adapters/artisan/build.sh] Done: $ROOT_DIR/bin/Release/net10.0/ArtisanAdapter.dll" >&2
