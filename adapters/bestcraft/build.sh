#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CARGO_TARGET_DIR="$DIR/target"
export RUSTC_BOOTSTRAP=1
# Avoid Nix FHS wrapper linker flags breaking proc-macros / build scripts.
unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE LD_LIBRARY_PATH

cargo build --manifest-path "$DIR/Cargo.toml" --release
echo "Built: $CARGO_TARGET_DIR/release/adapter-bestcraft" >&2
