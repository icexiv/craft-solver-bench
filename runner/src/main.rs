use anyhow::{Context, Result, anyhow};
use clap::{Parser, ValueEnum};
use serde_json::Value;
use std::fs;
use std::path::PathBuf;

use bench_runner::evaluator::{RunConfig, run_benchmark_with_reused_macros};
use bench_runner::mission::sweep::run_cosmic_sweep_with_meta;
use bench_runner::mission::{
    CosmicSweepConfig, CosmicSweepReport, MissionDatasetFile, MissionPolicy, MissionRunConfig,
    TimingModelKind, evaluate_cosmic_sweep_dp, run_mission_benchmark,
};
use bench_runner::sim::OrbModelOverride;
use bench_runner::worker_loop::{WorkerLoopConfig, run_worker_loop};

fn parse_u64_hex_or_dec(s: &str) -> Result<u64, String> {
    let trimmed = s.trim();
    if let Some(hex) = trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
    {
        u64::from_str_radix(hex, 16).map_err(|e| format!("invalid hex u64 '{s}': {e}"))
    } else {
        trimmed
            .parse::<u64>()
            .map_err(|e| format!("invalid u64 '{s}': {e}"))
    }
}

fn parse_episode_range(s: &str) -> Result<(usize, usize), String> {
    let trimmed = s.trim();
    let (a, b) = trimmed
        .split_once("..")
        .ok_or_else(|| format!("invalid --episode-range '{s}': expected <start>..<end> (e.g. 0..50)"))?;
    let start: usize = a
        .trim()
        .parse()
        .map_err(|e| format!("invalid --episode-range start in '{s}': {e}"))?;
    let end: usize = b
        .trim()
        .parse()
        .map_err(|e| format!("invalid --episode-range end in '{s}': {e}"))?;
    if start >= end {
        return Err(format!("invalid --episode-range '{s}': start ({start}) must be < end ({end})"));
    }
    Ok((start, end))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
enum BenchMode {
    Single,
    Mission,
    #[value(name = "cosmic-sweep", alias = "cosmic_sweep")]
    CosmicSweep,
    #[value(name = "cosmic-dp", alias = "cosmic_dp")]
    CosmicDp,
    #[value(name = "worker-loop", alias = "worker_loop")]
    WorkerLoop,
}

#[derive(Debug, Parser)]
#[command(
    name = "bench-runner",
    about = "Unified authoritative FF14 2.x-7.x crafting solver benchmark evaluator (NDJSON v1/v2)"
)]
struct Cli {
    /// Benchmark evaluation mode (defaults to 'mission' when --mission-dataset is given, otherwise 'single')
    #[arg(long, value_enum)]
    mode: Option<BenchMode>,

    /// Path to single-craft dataset JSON (e.g. dataset/recipes_2x_to_7x.json)
    #[arg(long)]
    dataset: Option<PathBuf>,

    /// Path to Cosmic Exploration mission dataset JSON (e.g. dataset/cosmic_missions_7x.json)
    #[arg(long)]
    mission_dataset: Option<PathBuf>,

    /// Path to Pass 1 cosmic sweep JSON input (for --mode cosmic-dp)
    #[arg(long)]
    sweep_input: Option<PathBuf>,

    /// Crafter stat profile group, alias, or 16-tier key (e.g. era_bis, era_bis_bare, current_lv100_175tool, pen_fp_sp_175, unm_no_ns_150)
    #[arg(long, alias = "gear-profile", default_value = "era_bis")]
    profile: String,

    /// Shell command to launch the NDJSON solver adapter
    #[arg(long)]
    solver_cmd: Option<String>,

    /// Stable solver identifier for output metadata
    #[arg(long)]
    solver_id: Option<String>,

    /// Human-readable solver label for reports and charts
    #[arg(long)]
    solver_label: Option<String>,

    /// Episodes per non-expert recipe (single-craft mode)
    #[arg(long, default_value_t = 20)]
    episodes_normal: usize,

    /// Episodes per expert recipe (single-craft mode)
    #[arg(long, default_value_t = 50)]
    episodes_expert: usize,

    /// Episodes per Cosmic mission (mission mode)
    #[arg(long, default_value_t = 50)]
    episodes_mission: usize,

    /// Episodes per `(recipe, init_quality, c)` case in cosmic-sweep mode
    #[arg(long, alias = "episodes-sweep", default_value_t = 50)]
    episodes: usize,

    /// Optional half-open episode range `<start>..<end>` (e.g. `0..50`, `50..100`) for fine-grained
    /// episode-level chunking in `single` and `mission` modes (derives identical global-index seeds, 0-bit bias)
    #[arg(long, value_parser = parse_episode_range)]
    episode_range: Option<(usize, usize)>,

    /// Optional per-craft duty action charge cap in single-craft mode (truncates stellar_steady_hand_charges & material_miracle_charges to min(original, cap))
    #[arg(long)]
    duty_charge_cap: Option<u8>,

    /// Mission timing model (standard_live = 2.2s/3.2s + 5s UI, ideal_gcd = 2.0s/3.0s + 3s UI)
    #[arg(long, value_enum, default_value_t = TimingModelKind::StandardLive)]
    timing_model: TimingModelKind,

    /// Mission charge/context policy (auto|native|passthrough|even_cap|cap_first|cap_second|zero_duty)
    #[arg(long, value_enum, default_value_t = MissionPolicy::Auto)]
    mission_policy: MissionPolicy,

    /// Per-step decision time budget in milliseconds (step mode)
    #[arg(long, default_value_t = 50)]
    budget_ms: u64,

    /// Macro solving time budget in milliseconds (macro mode)
    #[arg(long, default_value_t = 15000)]
    macro_budget_ms: u64,

    /// Thread budget passed to solver in hello handshake
    #[arg(long, default_value_t = 4)]
    threads: usize,

    /// Spawn and terminate an isolated adapter process for every recipe / mission
    #[arg(long, default_value_t = false)]
    isolate_per_recipe: bool,

    /// Comma-separated list of recipe IDs to evaluate (single-craft mode)
    #[arg(long, value_delimiter = ',')]
    only_recipes: Option<Vec<String>>,

    /// Comma-separated list of mission IDs or unit tags (e.g. U1067,U1396) to evaluate (mission/cosmic-sweep mode)
    #[arg(long, value_delimiter = ',')]
    only_missions: Option<Vec<String>>,

    /// Comma-separated list of canonical sweep case keys (e.g. r38199__era_bis_7_3__iq0__stellar_steady_hand_c6) for cosmic-sweep sharding
    #[arg(long, value_delimiter = ',')]
    only_cases: Option<Vec<String>>,

    /// Optional Linux CPU core list (e.g. "2" or "2,3" or "8-11") pinned exclusively to the spawned solver child process
    #[arg(long)]
    pin_cores: Option<String>,

    /// Optional Linux CPU core list pinned to `bench-runner` itself (control-plane cores).
    /// Solver child processes still obey `--pin-cores` (or restore the original pre-pin affinity mask if `--pin-cores` is unset).
    #[arg(long)]
    runner_pin_cores: Option<String>,

    /// Output JSON path (optional when `--probe-hello` is set, printing JSON to stdout)
    #[arg(long)]
    out: Option<PathBuf>,

    /// Print the compile-time SHA-256 fingerprint of the simulation core source tree and exit
    #[arg(long, default_value_t = false)]
    sim_fingerprint: bool,

    /// Perform a single `hello` handshake with `--solver-cmd`, output normalized hello JSON (including capabilities), and exit
    #[arg(long, default_value_t = false)]
    probe_hello: bool,

    /// Optional JSON map (`case_key -> ReusedMacroEntry`, or `{"hello":..., "entries":{...}}`) for Macro mode: skips `solve_macro` RPC on hits and replays all episodes under the current profile
    #[arg(long)]
    reuse_macro_from: Option<PathBuf>,

    /// Optional `HelloResp` metadata JSON paired with `--reuse-macro-from` so 100%-hit macro replay preserves solver metadata with zero adapter cold-start
    #[arg(long)]
    reused_macro_meta: Option<PathBuf>,

    /// Optional simulation count cap passed in hello
    #[arg(long)]
    max_sims: Option<u64>,

    /// Seed passed to solver in hello
    #[arg(long, default_value_t = 42)]
    seed: u64,

    /// Extra solver_args JSON object passed in hello
    #[arg(long, default_value = "{}")]
    solver_args: String,

    /// Maximum step limit per craft (safety guard against infinite loops; default 250)
    #[arg(long, default_value_t = 250)]
    max_steps: u16,

    /// Timeout for episode_start / mission_start preparation in milliseconds
    #[arg(long, default_value_t = 60000)]
    prepare_timeout_ms: u64,

    /// Extra grace margin above budget_ms before hard-timing-out a step RPC
    #[arg(long, default_value_t = 1000)]
    step_timeout_grace_ms: u64,

    /// Extra grace margin above macro_budget_ms before hard-timing-out solve_macro
    #[arg(long, default_value_t = 5000)]
    macro_timeout_grace_ms: u64,

    /// Timeout for initial hello handshake in milliseconds
    #[arg(long, default_value_t = 30000)]
    hello_timeout_ms: u64,

    /// /proc resource polling interval in milliseconds
    #[arg(long, default_value_t = 50)]
    sample_interval_ms: u64,

    /// Force specialist status on all recipes (overrides profile specialist flag)
    #[arg(long, default_value_t = false)]
    specialist: bool,

    /// Optional override for condition transition model (deterministic_normal|iid|standard_markov)
    #[arg(long)]
    condition_model_override: Option<String>,

    /// Private environment salt for SHA-256 domain-separated RNG seeding (decimal or 0x hex; default 0x4943455849565632 = "ICEXIVV2"). Never sent to solvers.
    #[arg(long, value_parser = parse_u64_hex_or_dec)]
    env_salt: Option<u64>,

    /// Generate a fresh random environment salt from OS entropy for blind evaluation (conflicts with --env-salt)
    #[arg(long, default_value_t = false, conflicts_with = "env_salt")]
    random_env_salt: bool,

    /// Orb condition distribution override (dataset = calibrated default, community = classic community standard + r/ffxiv row 16 flag=1523 weights with observable Robust)
    #[arg(long, value_enum, default_value_t = OrbModelOverride::Dataset)]
    orb_model_override: OrbModelOverride,
}

fn write_json_output<T: serde::Serialize>(out: &PathBuf, report: &T) -> Result<()> {
    if let Some(parent) = out.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create output directory: {}", parent.display()))?;
    }
    let json = serde_json::to_string_pretty(report)?;
    fs::write(out, json)
        .with_context(|| format!("failed to write output JSON: {}", out.display()))?;
    Ok(())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    if cli.sim_fingerprint {
        println!("{}", bench_runner::SIM_FINGERPRINT);
        return Ok(());
    }
    if let Some(ref spec) = cli.runner_pin_cores
        && !spec.trim().is_empty()
    {
        bench_runner::client::pin_runner_to_cores(spec)?;
    }
    let solver_args: Value = serde_json::from_str(&cli.solver_args)
        .with_context(|| format!("invalid JSON for --solver-args: {}", cli.solver_args))?;

    if cli.probe_hello {
        let solver_cmd = cli
            .solver_cmd
            .ok_or_else(|| anyhow!("--probe-hello requires --solver-cmd"))?;
        let solver_cfg = bench_runner::client::SolverConfig {
            cmd: solver_cmd,
            threads: cli.threads,
            budget_ms: cli.budget_ms,
            max_sims: cli.max_sims,
            seed: cli.seed,
            solver_args,
            hello_timeout_ms: cli.hello_timeout_ms,
            pin_cores: cli.pin_cores.clone(),
        };
        let client = bench_runner::client::SolverClient::spawn_and_hello(&solver_cfg)?;
        let hello = client.hello.clone();
        client.shutdown();
        if let Some(ref out_path) = cli.out {
            write_json_output(out_path, &hello)?;
        } else {
            println!("{}", serde_json::to_string(&hello)?);
        }
        return Ok(());
    }

    let effective_mode = match cli.mode {
        Some(m) => m,
        None => {
            if cli.sweep_input.is_some() {
                BenchMode::CosmicDp
            } else if cli.mission_dataset.is_some() {
                BenchMode::Mission
            } else {
                BenchMode::Single
            }
        }
    };

    if effective_mode == BenchMode::WorkerLoop {
        let solver_cmd = cli
            .solver_cmd
            .ok_or_else(|| anyhow!("worker-loop mode requires --solver-cmd"))?;
        let wcfg = WorkerLoopConfig {
            solver_cmd,
            threads: cli.threads,
            budget_ms: cli.budget_ms,
            macro_budget_ms: cli.macro_budget_ms,
            max_sims: cli.max_sims,
            seed: cli.seed,
            solver_args,
            hello_timeout_ms: cli.hello_timeout_ms,
            prepare_timeout_ms: cli.prepare_timeout_ms,
            step_timeout_grace_ms: cli.step_timeout_grace_ms,
            macro_timeout_grace_ms: cli.macro_timeout_grace_ms,
            sample_interval_ms: cli.sample_interval_ms,
            pin_cores: cli.pin_cores.clone(),
        };
        return run_worker_loop(&wcfg);
    }

    let out_path = cli
        .out
        .ok_or_else(|| anyhow!("--out <path> is required unless --probe-hello or --mode worker-loop is set"))?;

    match effective_mode {
        BenchMode::Single => {
            let dataset_path = cli.dataset.ok_or_else(|| {
                anyhow!("single-craft mode requires --dataset <path> (or pass --mission-dataset for mission mode)")
            })?;
            let solver_cmd = cli
                .solver_cmd
                .ok_or_else(|| anyhow!("single-craft mode requires --solver-cmd"))?;
            let solver_id = cli
                .solver_id
                .ok_or_else(|| anyhow!("single-craft mode requires --solver-id"))?;
            let solver_label = cli
                .solver_label
                .ok_or_else(|| anyhow!("single-craft mode requires --solver-label"))?;
            let cfg = RunConfig {
                dataset_path,
                profile: cli.profile,
                solver_cmd,
                solver_id,
                solver_label,
                episodes_normal: cli.episodes_normal,
                episodes_expert: cli.episodes_expert,
                budget_ms: cli.budget_ms,
                macro_budget_ms: cli.macro_budget_ms,
                prepare_timeout_ms: cli.prepare_timeout_ms,
                step_timeout_grace_ms: cli.step_timeout_grace_ms,
                macro_timeout_grace_ms: cli.macro_timeout_grace_ms,
                hello_timeout_ms: cli.hello_timeout_ms,
                threads: cli.threads,
                max_sims: cli.max_sims,
                seed: cli.seed,
                solver_args,
                isolate_per_recipe: cli.isolate_per_recipe,
                only_recipes: cli.only_recipes,
                max_steps: cli.max_steps,
                sample_interval_ms: cli.sample_interval_ms,
                force_specialist: cli.specialist,
                condition_model_override: cli.condition_model_override,
                env_salt: cli.env_salt,
                random_env_salt: cli.random_env_salt,
                orb_model_override: cli.orb_model_override,
                duty_charge_cap: cli.duty_charge_cap,
                pin_cores: cli.pin_cores.clone(),
                episode_range: cli.episode_range,
            };

            let report = run_benchmark_with_reused_macros(
                &cfg,
                cli.reuse_macro_from.as_deref(),
                cli.reused_macro_meta.as_deref(),
            )?;
            write_json_output(&out_path, &report)?;

            let ov = &report.summary.overall;
            eprintln!(
                "[bench-runner] {} ({:?}) done in {:.1}ms | supported={}/{} (effective={}, broken={}) | comp={:.1}% | target={:.1}% | any_tier={:.1}% | max_steps={} (hits={}) | orb={} | duty_cap={:?} | peak_rss={:.1}MiB | cpu={:.1}ms -> {}",
                report.meta.solver_id,
                report.meta.solver_mode,
                report.meta.total_wall_ms,
                ov.supported_count,
                ov.recipe_count,
                ov.recipes_effective_supported,
                ov.recipes_broken,
                ov.mean_completion_rate * 100.0,
                ov.mean_target_success_rate * 100.0,
                ov.mean_any_tier_rate * 100.0,
                report.meta.max_steps,
                ov.total_max_steps_hits,
                report.meta.orb_model_override.as_str(),
                report.meta.duty_charge_cap,
                report.meta.global_peak_rss_mib,
                report.meta.total_cpu_core_ms,
                out_path.display(),
            );
        }
        BenchMode::Mission => {
            if cli.duty_charge_cap.is_some() {
                return Err(anyhow!(
                    "--duty-charge-cap is only valid in single-craft mode; use --mission-policy in mission mode"
                ));
            }
            let mission_dataset_path = cli.mission_dataset.ok_or_else(|| {
                anyhow!("mission mode requires --mission-dataset <path>")
            })?;
            let solver_cmd = cli
                .solver_cmd
                .ok_or_else(|| anyhow!("mission mode requires --solver-cmd"))?;
            let solver_id = cli
                .solver_id
                .ok_or_else(|| anyhow!("mission mode requires --solver-id"))?;
            let solver_label = cli
                .solver_label
                .ok_or_else(|| anyhow!("mission mode requires --solver-label"))?;
            let cfg = MissionRunConfig {
                mission_dataset_path,
                profile: cli.profile,
                timing_model: cli.timing_model,
                mission_policy: cli.mission_policy,
                solver_cmd,
                solver_id,
                solver_label,
                episodes_mission: cli.episodes_mission,
                budget_ms: cli.budget_ms,
                macro_budget_ms: cli.macro_budget_ms,
                prepare_timeout_ms: cli.prepare_timeout_ms,
                step_timeout_grace_ms: cli.step_timeout_grace_ms,
                macro_timeout_grace_ms: cli.macro_timeout_grace_ms,
                hello_timeout_ms: cli.hello_timeout_ms,
                threads: cli.threads,
                max_sims: cli.max_sims,
                seed: cli.seed,
                solver_args,
                isolate_per_mission: cli.isolate_per_recipe,
                only_missions: cli.only_missions,
                max_steps: cli.max_steps,
                sample_interval_ms: cli.sample_interval_ms,
                force_specialist: cli.specialist,
                condition_model_override: cli.condition_model_override,
                env_salt: cli.env_salt,
                random_env_salt: cli.random_env_salt,
                orb_model_override: cli.orb_model_override,
                pin_cores: cli.pin_cores.clone(),
                episode_range: cli.episode_range,
            };

            let report = run_mission_benchmark(&cfg)?;
            write_json_output(&out_path, &report)?;

            let ov = &report.summary.overall;
            eprintln!(
                "[bench-runner:mission] {} ({:?}, policy={}, timing={}, profile={}) done in {:.1}ms | supported={}/{} | comp={:.1}% | maxq_crafts={:.2} | rt_maxq={:.2} | overrun={:.2}s | peak_rss={:.1}MiB | cpu={:.1}ms -> {}",
                report.meta.solver_id,
                report.meta.solver_mode,
                report.meta.mission_policy_effective.as_str(),
                report.meta.timing_model.as_str(),
                report.meta.profile,
                report.meta.total_wall_ms,
                ov.supported_count,
                ov.mission_count,
                ov.mean_mission_completion_rate * 100.0,
                ov.mean_max_quality_crafts,
                ov.mean_realtime_adjusted_max_quality_crafts,
                ov.mean_gcd_overrun_seconds,
                report.meta.global_peak_rss_mib,
                report.meta.total_cpu_core_ms,
                out_path.display(),
            );
        }
        BenchMode::CosmicSweep => {
            if cli.duty_charge_cap.is_some() {
                return Err(anyhow!(
                    "--duty-charge-cap is not valid in cosmic-sweep mode; charge caps are derived automatically from the mission dataset"
                ));
            }
            let mission_dataset_path = cli.mission_dataset.ok_or_else(|| {
                anyhow!("cosmic-sweep mode requires --mission-dataset <path>")
            })?;
            let solver_cmd = cli
                .solver_cmd
                .ok_or_else(|| anyhow!("cosmic-sweep mode requires --solver-cmd"))?;
            let solver_id = cli
                .solver_id
                .ok_or_else(|| anyhow!("cosmic-sweep mode requires --solver-id"))?;
            let solver_label = cli
                .solver_label
                .ok_or_else(|| anyhow!("cosmic-sweep mode requires --solver-label"))?;
            let cfg = CosmicSweepConfig {
                mission_dataset_path,
                profile: cli.profile,
                solver_cmd,
                solver_id,
                solver_label,
                episodes: cli.episodes,
                budget_ms: cli.budget_ms,
                macro_budget_ms: cli.macro_budget_ms,
                prepare_timeout_ms: cli.prepare_timeout_ms,
                step_timeout_grace_ms: cli.step_timeout_grace_ms,
                macro_timeout_grace_ms: cli.macro_timeout_grace_ms,
                hello_timeout_ms: cli.hello_timeout_ms,
                threads: cli.threads,
                max_sims: cli.max_sims,
                seed: cli.seed,
                solver_args,
                isolate_per_case: cli.isolate_per_recipe,
                only_missions: cli.only_missions,
                only_recipes: cli.only_recipes,
                only_cases: cli.only_cases,
                max_steps: cli.max_steps,
                sample_interval_ms: cli.sample_interval_ms,
                force_specialist: cli.specialist,
                condition_model_override: cli.condition_model_override,
                env_salt: cli.env_salt,
                random_env_salt: cli.random_env_salt,
                orb_model_override: cli.orb_model_override,
                pin_cores: cli.pin_cores.clone(),
                reuse_macro_from: cli.reuse_macro_from.clone(),
            };

            let report = run_cosmic_sweep_with_meta(&cfg, cli.reused_macro_meta.as_deref())?;
            write_json_output(&out_path, &report)?;

            eprintln!(
                "[bench-runner:cosmic-sweep] {} ({:?}, profile={}) done in {:.1}ms | cases={}/{} supported | ep={} | peak_rss={:.1}MiB | cpu={:.1}ms -> {}",
                report.meta.solver_id,
                report.meta.solver_mode,
                report.meta.profile,
                report.meta.total_wall_ms,
                report.meta.supported_cases,
                report.meta.total_cases,
                report.meta.episodes_per_case,
                report.meta.global_peak_rss_mib,
                report.meta.total_cpu_core_ms,
                out_path.display(),
            );
        }
        BenchMode::CosmicDp => {
            let mission_dataset_path = cli.mission_dataset.ok_or_else(|| {
                anyhow!("cosmic-dp mode requires --mission-dataset <path>")
            })?;
            let sweep_path = cli.sweep_input.ok_or_else(|| {
                anyhow!("cosmic-dp mode requires --sweep-input <path>")
            })?;
            let ds = MissionDatasetFile::load(&mission_dataset_path)?;
            let sweep = CosmicSweepReport::load(&sweep_path)?;
            let report = evaluate_cosmic_sweep_dp(
                &ds,
                &sweep,
                &sweep_path,
                &mission_dataset_path,
                cli.only_missions.as_deref(),
            )?;
            write_json_output(&out_path, &report)?;

            if let Some(std_blk) = report.timings.get("standard_live")
                && let Some(opt_blk) = std_blk.policies.get("dp_optimal")
            {
                let ov = &opt_blk.summary.overall;
                eprintln!(
                    "[bench-runner:cosmic-dp] {} (profile={}) done in {:.2}ms | supported={}/{} | dp_opt(std_live): gold={:.1}% s1={:.1}% s2={:.1}% score={:.1} -> {}",
                    report.meta.solver_id,
                    report.meta.profile,
                    report.meta.dp_compute_wall_ms,
                    ov.supported_count,
                    ov.mission_count,
                    ov.mean_gold_rate * 100.0,
                    ov.mean_stage1_rate * 100.0,
                    ov.mean_stage2_rate * 100.0,
                    ov.mean_expected_score,
                    out_path.display(),
                );
            }
        }
        BenchMode::WorkerLoop => unreachable!("handled above"),
    }

    Ok(())
}
