#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CARGO_TARGET_DIR="${ROOT}/target"
export RUSTC_BOOTSTRAP=1
# Avoid FHS wrapper linker flags overriding Nix glibc when building proc-macros/build scripts.
unset NIX_LDFLAGS NIX_CFLAGS_LINK NIX_CFLAGS_COMPILE LD_LIBRARY_PATH

if [ -x /usr/bin/time ]; then
    TIME_BIN=/usr/bin/time
elif [ -x /run/current-system/sw/bin/time ]; then
    TIME_BIN=/run/current-system/sw/bin/time
else
    TIME_BIN="$(command -v time)"
fi

echo "==> Building bestcraft-cli (release) into ${CARGO_TARGET_DIR}"
cargo build --manifest-path "${ROOT}/harness/Cargo.toml" --release

BIN="${CARGO_TARGET_DIR}/release/bestcraft-cli"
LOG="${ROOT}/smoke_results.log"
: > "${LOG}"

run_case() {
    local title="$1"
    shift
    echo "" | tee -a "${LOG}"
    echo "=== ${title} ===" | tee -a "${LOG}"
    "${TIME_BIN}" -v "${BIN}" "$@" 2>&1 | tee -a "${LOG}" | grep -E '^\[|  dp_alloc:|  actions:|User time|System time|Percent of CPU|Elapsed \(wall clock\)|Maximum resident'
}

echo "" | tee -a "${LOG}"
echo "=== 0. Struct sizes & DP table size table ===" | tee -a "${LOG}"
"${BIN}" --solver info | tee -a "${LOG}"

# 1. DFS solver
run_case "1a. DFS: Lv80 recipe (rlv=517) Lv100 crafter depth=3 (TrainedEye)" \
    --solver dfs --case dfs-lv80-d3 --rlv 517 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --depth 3

run_case "1b. DFS: Lv80 recipe (rlv=517) Lv100 crafter depth=4 (child-thread pruning race + QuickInnovation leak)" \
    --solver dfs --case dfs-lv80-d4 --rlv 517 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --depth 4

run_case "1c. DFS: 7.x Lv100 3-star (rlv=740) depth=5 (unfinished, thread spawn overhead)" \
    --solver dfs --case dfs-lv100-d5 --rlv 740 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --depth 5

# 2. Normal progress (NQ) solver
run_case "2a. NQ: 7.0 Lv100 0-star (rlv=690, diff=6600) depth=6 (solved)" \
    --solver nq --case nq-rlv690-d6 --rlv 690 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --depth 6

run_case "2b. NQ: 7.x Lv100 3-star (rlv=740, diff=9000) depth=6 (unsolved within depth=6)" \
    --solver nq --case nq-rlv740-d6 --rlv 740 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --depth 6

# 3. Reflect DP solver — controlled RSS scaling sweep (Lv90/Lv99 solved + Lv100 TP bug + Waterway 776)
run_case "3a. Reflect DP: Lv90 du=40 cp=300 mn=F wn=0 obz=F (~110 MiB virtual)" \
    --solver reflect --case lv90-du40-cp300-m0-w0 --rlv 560 --difficulty 1750 --quality 3600 --durability 40 --level 90 --craftsmanship 3500 --control 3400 --cp 300

run_case "3b. Reflect DP: Lv90 du=70 cp=500 mn=F wn=0 obz=T (~305 MiB virtual)" \
    --solver reflect --case lv90-du70-cp500-m0-w0 --rlv 580 --level 90 --craftsmanship 3500 --control 3400 --cp 500 --observe

run_case "3c. Reflect DP: Lv90 du=70 cp=600 mn=F wn=0 obz=T (~366 MiB virtual)" \
    --solver reflect --case lv90-du70-cp600-m0-w0 --rlv 580 --level 90 --craftsmanship 3500 --control 3400 --cp 600 --observe

run_case "3d. Reflect DP: Lv90 du=70 cp=600 mn=F wn=8 obz=T (~1.79 GiB virtual)" \
    --solver reflect --case lv90-du70-cp600-m0-w8 --rlv 580 --level 90 --craftsmanship 3500 --control 3400 --cp 600 --waste-not 8 --observe

run_case "3e. Reflect DP: Lv90 du=70 cp=600 mn=T wn=0 obz=T (~3.22 GiB virtual)" \
    --solver reflect --case lv90-du70-cp600-m1-w0 --rlv 580 --level 90 --craftsmanship 3500 --control 3400 --cp 600 --manipulation --observe

run_case "3f. Reflect DP: Lv90 du=70 cp=400 mn=T wn=4 obz=F (~6.42 GiB virtual)" \
    --solver reflect --case lv90-du70-cp400-m1-w4 --rlv 580 --level 90 --craftsmanship 3500 --control 3400 --cp 400 --manipulation --waste-not 4

run_case "3g. Reflect DP: Lv99 7.0 rlv=690 du=80 cp=600 mn=F wn=0 obz=T (~415 MiB virtual, solved)" \
    --solver reflect --case lv99-rlv690-cp600-m0-w0 --rlv 690 --level 99 --craftsmanship 5380 --control 5100 --cp 600 --observe

run_case "3h. Reflect DP: Lv100 rlv=740 du=70 cp=650 mn=F wn=0 obz=T (reproduces TrainedPerfection DP key bug)" \
    --solver reflect --case lv100-rlv740-cp650-tp-bug --rlv 740 --level 100 --craftsmanship 5380 --control 5100 --cp 650 --observe

run_case "3i. Reflect DP: 7.55 Waterway Expert rlv=776 via --spec-json (Lv99 workaround, white-orb ceiling)" \
    --solver reflect --spec-json "${ROOT}/harness/sample_waterway.json" --observe

echo ""
echo "==> Smoke suite finished. Full GNU time -v log saved to ${LOG}"
