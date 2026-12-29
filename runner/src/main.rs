use anyhow::{Context, Result};
use clap::Parser;
use serde_json::Value;
use std::fs;
use std::path::PathBuf;

use bench_runner::evaluator::{RunConfig, run_benchmark};
use bench_runner::sim::OrbModelOverride;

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

#[derive(Debug, Parser)]
#[command(
    name = "bench-runner",
    about = "Unified authoritative FF14 2.x-7.x crafting solver benchmark evaluator (NDJSON v1)"
)]
struct Cli {
    /// Path to dataset JSON (e.g. dataset/recipes_2x_to_7x.json)
    #[arg(long)]
    dataset: PathBuf,

    /// Crafter stat profile group or key (e.g. era_bis or current_lv100)
    #[arg(long, default_value = "era_bis")]
    profile: String,

    /// Shell command to launch the NDJSON v1 solver adapter
    #[arg(long)]
    solver_cmd: String,

    /// Stable solver identifier for output metadata
    #[arg(long)]
    solver_id: String,

    /// Human-readable solver label for reports and charts
    #[arg(long)]
    solver_label: String,

    /// Episodes per non-expert recipe
    #[arg(long, default_value_t = 20)]
    episodes_normal: usize,

    /// Episodes per expert recipe
    #[arg(long, default_value_t = 50)]
    episodes_expert: usize,

    /// Per-step decision time budget in milliseconds (step mode)
    #[arg(long, default_value_t = 50)]
    budget_ms: u64,

    /// Macro solving time budget in milliseconds (macro mode)
    #[arg(long, default_value_t = 15000)]
    macro_budget_ms: u64,

    /// Thread budget passed to solver in hello handshake
    #[arg(long, default_value_t = 4)]
    threads: usize,

    /// Spawn and terminate an isolated adapter process for every recipe
    #[arg(long, default_value_t = false)]
    isolate_per_recipe: bool,

    /// Comma-separated list of recipe IDs to evaluate (defaults to all)
    #[arg(long, value_delimiter = ',')]
    only_recipes: Option<Vec<String>>,

    /// Output JSON path
    #[arg(long)]
    out: PathBuf,

    /// Optional simulation count cap passed in hello
    #[arg(long)]
    max_sims: Option<u64>,

    /// Seed passed to solver in hello
    #[arg(long, default_value_t = 42)]
    seed: u64,

    /// Extra solver_args JSON object passed in hello
    #[arg(long, default_value = "{}")]
    solver_args: String,

    /// Maximum step limit per episode (safety guard against infinite loops; default 250)
    #[arg(long, default_value_t = 250)]
    max_steps: u16,

    /// Timeout for episode_start preparation in milliseconds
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
    #[arg(long, default_value_t = 15)]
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

fn main() -> Result<()> {
    let cli = Cli::parse();
    let solver_args: Value = serde_json::from_str(&cli.solver_args)
        .with_context(|| format!("invalid JSON for --solver-args: {}", cli.solver_args))?;

    let cfg = RunConfig {
        dataset_path: cli.dataset,
        profile: cli.profile,
        solver_cmd: cli.solver_cmd,
        solver_id: cli.solver_id,
        solver_label: cli.solver_label,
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
    };

    let report = run_benchmark(&cfg)?;

    if let Some(parent) = cli.out.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create output directory: {}", parent.display()))?;
    }
    let json = serde_json::to_string_pretty(&report)?;
    fs::write(&cli.out, json)
        .with_context(|| format!("failed to write output JSON: {}", cli.out.display()))?;

    let ov = &report.summary.overall;
    eprintln!(
        "[bench-runner] {} ({:?}) done in {:.1}ms | supported={}/{} (effective={}, broken={}) | comp={:.1}% | target={:.1}% | any_tier={:.1}% | max_steps={} (hits={}) | orb={} | peak_rss={:.1}MiB | cpu={:.1}ms -> {}",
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
        report.meta.global_peak_rss_mib,
        report.meta.total_cpu_core_ms,
        cli.out.display(),
    );

    Ok(())
}
