#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export DOTNET_CLI_HOME="$ROOT_DIR/.dotnet"
export NUGET_PACKAGES="$ROOT_DIR/.nuget/packages"
export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1

run_dotnet() {
  if command -v dotnet >/dev/null 2>&1; then
    dotnet "$@"
  elif command -v nix >/dev/null 2>&1; then
    nix shell nixpkgs#dotnet-sdk_10 --command dotnet "$@"
  else
    echo "ERROR: .NET 10 SDK ('dotnet') not found in PATH. Install .NET 10 SDK first." >&2
    exit 1
  fi
}

echo "[artisan/smoke.sh] Building harness (Release, net10.0)..."
run_dotnet build "$ROOT_DIR/harness/ArtisanHeadless.csproj" -c Release -v minimal

echo "[artisan/smoke.sh] Running headless smoke & benchmark..."
if [ "$#" -eq 0 ]; then
  set -- --seeds 10 --trace
fi

run_dotnet "$ROOT_DIR/harness/bin/Release/net10.0/ArtisanHeadless.dll" "$@"
