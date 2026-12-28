#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$SCRIPT_DIR/repo"
TARGET_DIR="$SCRIPT_DIR/target"
CLI_BIN="$TARGET_DIR/release/raphael-cli"

REBUILD=0
STRESS=0
for arg in "$@"; do
  case "$arg" in
    --rebuild) REBUILD=1 ;;
    --stress) STRESS=1 ;;
    -h|--help)
      echo "Usage: $0 [--rebuild] [--stress]"
      echo "  --rebuild  Force cargo build --release --package raphael-cli"
      echo "  --stress   Also run the ~6.8 GiB peak-RSS full-search Cosmic EX case (37520)"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [ -x /usr/bin/time ]; then
  TIME_BIN=/usr/bin/time
elif command -v time >/dev/null 2>&1 && [ "$(type -t time)" != "keyword" ]; then
  TIME_BIN="$(command -v time)"
elif [ -x /run/current-system/sw/bin/time ]; then
  TIME_BIN=/run/current-system/sw/bin/time
else
  echo "GNU time not found (/usr/bin/time or /run/current-system/sw/bin/time)" >&2
  exit 1
fi

if [ "$REBUILD" -eq 1 ] || [ ! -x "$CLI_BIN" ]; then
  echo "[build] Building raphael-cli (release) into $TARGET_DIR ..."
  (
    cd "$REPO_DIR"
    env -u NIX_LDFLAGS -u NIX_CFLAGS_LINK -u NIX_CFLAGS_COMPILE \
      CARGO_TARGET_DIR="$TARGET_DIR" \
      cargo build --release --package raphael-cli
  )
fi

echo "Binary: $CLI_BIN ($("$CLI_BIN" --version))"
echo "Git HEAD: $(git -C "$REPO_DIR" rev-parse --short HEAD) ($(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD))"
echo "GNU time: $TIME_BIN"
echo "Host CPUs: $(nproc)"
echo ""

run_case() {
  local name="$1"
  shift
  local tmp_out
  tmp_out="$(mktemp)"
  trap 'rm -f "$tmp_out"' RETURN

  echo "=== Case: $name ==="
  echo "Args: $*"
  "$TIME_BIN" -v env RUST_LOG=info,raphael_solver=debug "$CLI_BIN" "$@" >"$tmp_out" 2>&1 || true

  grep -E '^(Recipe ID:|Progress:|Quality:|Durability:|Steps:|Duration:)' "$tmp_out" || true
  grep -E 'Timer "|MacroSolverStats' "$tmp_out" || true
  grep -E 'User time|System time|Percent of CPU|Elapsed \(wall clock\)|Maximum resident set size|Exit status' "$tmp_out" || true

  local rss_kb
  rss_kb="$(awk -F': ' '/Maximum resident set size/ {print $2}' "$tmp_out" | tail -n 1)"
  if [ -n "${rss_kb:-}" ]; then
    awk -v kb="$rss_kb" 'BEGIN { printf "\tPeak RSS (MiB): %.1f MiB (%.2f GiB)\n", kb/1024.0, kb/1048576.0 }'
  fi
  echo ""
  rm -f "$tmp_out"
  trap - RETURN
}

# 1. 7.0 Normal recipe (Rarefied Tacos de Carne Asada, rLvl 690, 6600/12000/80)
run_case "7.0_normal_35829_default" \
  solve --recipe-id 35829 --stats 4900 4800 620 --level 100 --manipulation

run_case "7.0_normal_35829_backload" \
  solve --recipe-id 35829 --stats 4900 4800 620 --level 100 --manipulation --backload-progress

run_case "7.0_normal_35829_adversarial" \
  solve --recipe-id 35829 --stats 4900 4800 620 --level 100 --manipulation --adversarial

# 2. 7.4 Endgame Master recipe (Courtly Lover, rLvl 770, 10040/21200/70)
run_case "7.4_master_37839_lowcp_default" \
  solve --recipe-id 37839 --stats 5811 5461 649 --level 100 --manipulation

run_case "7.4_master_37839_lowcp_specialist" \
  solve --recipe-id 37839 --stats 5811 5461 649 --level 100 --manipulation --heart-and-soul --quick-innovation

run_case "7.4_master_37839_highcp_maxq" \
  solve --recipe-id 37839 --stats 5811 5576 776 --level 100 --manipulation --initial-quality 5221

# 3. 7.x Cosmic Exploration EX recipe (Excavator's Dust-filtering Mask, rLvl 728, 9700/17300/70, expert)
run_case "7.x_cosmic_ex_37520_backload" \
  solve --recipe-id 37520 --stats 5855 5424 776 --level 100 --manipulation --backload-progress

run_case "7.x_cosmic_ex_37520_backload_ssh1" \
  solve --recipe-id 37520 --stats 5855 5424 776 --level 100 --manipulation --backload-progress --stellar-steady-hand 1

if [ "$STRESS" -eq 1 ]; then
  run_case "7.x_cosmic_ex_37520_full_stress" \
    solve --recipe-id 37520 --stats 5855 5424 776 --level 100 --manipulation
fi

# 4. 7.55 5-Star Expert recipe (损毁的水道部件, rLvl 776, 11250/31520/60, expert) + custom-recipe override check
run_case "7.55_waterway_expert_38246" \
  solve --recipe-id 38246 --stats 5855 5424 776 --level 100 --manipulation

run_case "custom_recipe_override_waterway" \
  solve --custom-recipe 776 11250 31520 60 1 --override-base-increases 100 327 336 --stats 0 0 776 --level 100 --manipulation

# 5. 5.41 Ishgard Restoration Grade 4 Expert (rLvl 513, 5059/15474/55, Lv80)
run_case "5.41_ishgard_expert_34473_lv80" \
  solve --recipe-id 34473 --stats 2780 2780 620 --level 80 --manipulation
