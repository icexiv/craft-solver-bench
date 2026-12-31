use anyhow::{Result, anyhow};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::time::Instant;

use crate::client::{RpcError, SolverClient, SolverConfig};
use crate::dataset::{CaseResolutionOptions, DatasetFile, ResolvedCase};
use crate::mission::sweep::{
    ReusedMacroEntry, load_reused_macro_file, synthetic_reused_macro_hello,
};
use crate::proc_monitor::{HardwareInfo, ProcWindowMonitor, WindowResourceStats};
use crate::protocol::{SolverMode, StepReq};
use crate::rng::{
    DEFAULT_ENV_SALT, EpisodeRng, SEED_ISOLATION_SCHEME, generate_random_env_salt,
};
use crate::sim::{
    Action, EpisodeScore, OrbModelOverride, SimEngine, SimState, evaluate_episode_score,
};

#[derive(Debug, Clone)]
pub struct RunConfig {
    pub dataset_path: PathBuf,
    pub profile: String,
    pub solver_cmd: String,
    pub solver_id: String,
    pub solver_label: String,
    pub episodes_normal: usize,
    pub episodes_expert: usize,
    pub budget_ms: u64,
    pub macro_budget_ms: u64,
    pub prepare_timeout_ms: u64,
    pub step_timeout_grace_ms: u64,
    pub macro_timeout_grace_ms: u64,
    pub hello_timeout_ms: u64,
    pub threads: usize,
    pub max_sims: Option<u64>,
    pub seed: u64,
    pub solver_args: Value,
    pub isolate_per_recipe: bool,
    pub only_recipes: Option<Vec<String>>,
    pub max_steps: u16,
    pub sample_interval_ms: u64,
    pub force_specialist: bool,
    pub condition_model_override: Option<String>,
    pub env_salt: Option<u64>,
    pub random_env_salt: bool,
    pub orb_model_override: OrbModelOverride,
    pub duty_charge_cap: Option<u8>,
    pub pin_cores: Option<String>,
    pub episode_range: Option<(usize, usize)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EffectiveStatus {
    Supported,
    Unsupported,
    Broken,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BenchmarkReport {
    pub meta: ReportMeta,
    pub summary: ReportSummary,
    pub per_recipe: Vec<RecipeResult>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReportMeta {
    pub schema_version: String,
    pub generated_at_utc: String,
    pub solver_id: String,
    pub solver_label: String,
    pub solver_name: String,
    pub solver_mode: SolverMode,
    pub solver_device: String,
    pub solver_version: String,
    pub solver_cmd: String,
    pub dataset_path: String,
    pub profile: String,
    pub episodes_normal: usize,
    pub episodes_expert: usize,
    pub max_steps: usize,
    pub seed_isolation: String,
    pub env_salt_mode: String,
    pub orb_model_override: OrbModelOverride,
    #[serde(default)]
    pub duty_charge_cap: Option<u8>,
    pub budget_ms: u64,
    pub macro_budget_ms: u64,
    pub threads: usize,
    pub isolate_per_recipe: bool,
    pub only_recipes: Option<Vec<String>>,
    pub hardware: HardwareInfo,
    pub total_wall_ms: f64,
    pub global_peak_rss_mib: f64,
    pub total_cpu_core_ms: f64,
    pub total_cpu_core_hours: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReportSummary {
    pub recipes_effective_supported: usize,
    pub recipes_broken: usize,
    pub overall: GroupSummary,
    pub by_expansion: BTreeMap<String, GroupSummary>,
    pub by_category: BTreeMap<String, GroupSummary>,
    pub by_highlight_zone: BTreeMap<String, GroupSummary>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GroupSummary {
    pub recipe_count: usize,
    pub supported_count: usize,
    pub unsupported_count: usize,
    pub recipes_effective_supported: usize,
    pub recipes_broken: usize,
    pub support_rate: f64,
    pub mean_completion_rate: f64,
    pub mean_target_success_rate: f64,
    pub mean_any_tier_rate: f64,
    pub mean_quality_ratio: f64,
    pub mean_hq_prob: f64,
    pub mean_hq_prob_can_hq: f64,
    pub mean_utility: f64,
    pub mean_steps: f64,
    pub mean_prepare_ms: f64,
    pub mean_episode_wall_ms: f64,
    pub mean_step_ms: f64,
    #[serde(default)]
    pub runner_mean_step_ms: f64,
    pub max_peak_rss_mib: f64,
    pub mean_peak_rss_mib: f64,
    pub total_cpu_core_ms: f64,
    pub mean_cpu_pct: f64,
    pub max_threads: u32,
    pub total_illegal_count: usize,
    pub total_timeout_count: usize,
    pub total_max_steps_hits: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecipeResult {
    pub id: String,
    pub recipe_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub patch: String,
    pub expansion: String,
    pub category: String,
    pub highlight_zone: Option<String>,
    pub objective_type: String,
    pub is_expert: bool,
    pub can_hq: bool,
    pub condition_model: String,
    pub crafter_profile: String,
    pub episodes_run: usize,
    #[serde(default)]
    pub episode_target_success: Vec<u8>,
    pub supported: bool,
    pub unsupported_reason: Option<String>,
    pub effective_status: EffectiveStatus,
    pub broken_reason: Option<String>,
    pub completion_rate: f64,
    pub in_game_success_rate: f64,
    pub target_success_rate: f64,
    pub top_tier_rate: f64,
    pub any_tier_rate: f64,
    pub mean_tier_reached: f64,
    pub mean_quality_ratio: f64,
    pub mean_hq_prob: f64,
    pub mean_utility: f64,
    pub mean_steps: f64,
    pub max_steps_hits: u64,
    pub prepare_ms: f64,
    pub solve_wall_ms: Option<f64>,
    #[serde(default)]
    pub runner_solve_wall_ms: Option<f64>,
    pub iterations: Option<u64>,
    pub episode_wall_ms_mean: f64,
    pub step_ms_mean: f64,
    pub step_ms_p50: f64,
    pub step_ms_p95: f64,
    #[serde(default)]
    pub runner_mean_step_ms: f64,
    #[serde(default)]
    pub runner_step_ms_p50: f64,
    #[serde(default)]
    pub runner_step_ms_p95: f64,
    pub peak_rss_mib: f64,
    pub cpu_core_ms_per_recipe: f64,
    pub cpu_pct: f64,
    pub max_threads: u32,
    pub illegal_count: usize,
    pub timeout_count: usize,
    pub macro_skipped_actions_mean: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub macro_actions: Option<Vec<String>>,
    /// Chunk-only auxiliary fields emitted exclusively when `--episode-range` is active
    /// so chunk mergers can reconstruct exact cross-chunk percentiles and weighted means.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chunk_episode_range: Option<[usize; 2]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_step_ms: Option<Vec<f64>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_runner_step_ms: Option<Vec<f64>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_iterations_sum: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_iterations_steps: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_prepare_ms_sum: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_prepare_samples: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_progress_sum: Option<f64>,
}

struct EpisodeRunRecord {
    score: EpisodeScore,
    final_progress: u32,
    steps_executed: u16,
    max_steps_hit: bool,
    wall_ms: f64,
    illegal: bool,
    timeout: bool,
    macro_skipped: usize,
}

pub fn run_benchmark(cfg: &RunConfig) -> Result<BenchmarkReport> {
    run_benchmark_with_reused_macros(cfg, None, None)
}

/// Run single-craft benchmark with optional `--reuse-macro-from` and `--reused-macro-meta`
/// for zero-cold-start static macro replay across orb models, episodes, and env salts.
pub fn run_benchmark_with_reused_macros(
    cfg: &RunConfig,
    reuse_macro_from: Option<&Path>,
    reused_macro_meta: Option<&Path>,
) -> Result<BenchmarkReport> {
    let dataset = DatasetFile::load(&cfg.dataset_path)?;
    let mut persistent_client: Option<SolverClient> = None;
    let res = run_benchmark_with_persistent_client_and_reuse(
        cfg,
        &dataset,
        &mut persistent_client,
        false,
        reuse_macro_from,
        reused_macro_meta,
    );
    if let Some(c) = persistent_client.take() {
        c.shutdown();
    }
    res
}

/// Core single-craft evaluator that can reuse a caller-owned `SolverClient` across tasks
/// (used by `--mode worker-loop` with `/proc/<pid>/clear_refs = 5` HWM reset).
pub fn run_benchmark_with_persistent_client(
    cfg: &RunConfig,
    dataset: &DatasetFile,
    persistent_client: &mut Option<SolverClient>,
    use_hwm_reset: bool,
) -> Result<BenchmarkReport> {
    run_benchmark_with_persistent_client_and_reuse(
        cfg,
        dataset,
        persistent_client,
        use_hwm_reset,
        None,
        None,
    )
}

/// Core single-craft evaluator supporting both persistent client reuse and `--reuse-macro-from`.
pub fn run_benchmark_with_persistent_client_and_reuse(
    cfg: &RunConfig,
    dataset: &DatasetFile,
    persistent_client: &mut Option<SolverClient>,
    use_hwm_reset: bool,
    reuse_macro_from: Option<&Path>,
    reused_macro_meta: Option<&Path>,
) -> Result<BenchmarkReport> {
    let run_start = Instant::now();

    let only_set: Option<HashSet<&str>> = cfg
        .only_recipes
        .as_ref()
        .map(|list| list.iter().map(String::as_str).collect());

    let (env_salt, env_salt_mode) = if cfg.random_env_salt {
        (generate_random_env_salt(), "random".to_string())
    } else if let Some(custom) = cfg.env_salt {
        (custom, "custom".to_string())
    } else {
        (DEFAULT_ENV_SALT, "fixed".to_string())
    };

    let res_opts = CaseResolutionOptions {
        profile: cfg.profile.clone(),
        max_steps: cfg.max_steps,
        force_specialist: cfg.force_specialist,
        condition_model_override: cfg.condition_model_override.clone(),
        orb_model_override: cfg.orb_model_override,
        duty_charge_cap: cfg.duty_charge_cap,
    };

    let mut cases: Vec<ResolvedCase> = Vec::new();
    for (idx, r) in dataset.recipes.iter().enumerate() {
        if let Some(ref filter) = only_set
            && !filter.contains(r.id.as_str())
        {
            continue;
        }
        cases.push(dataset.resolve_recipe(idx, r, &res_opts)?);
    }

    if cases.is_empty() {
        return Err(anyhow!("no recipes selected after applying filters"));
    }

    if cfg.orb_model_override == OrbModelOverride::Community {
        log_orb_model_overrides(&cases);
    }

    let solver_cfg = SolverConfig {
        cmd: cfg.solver_cmd.clone(),
        threads: cfg.threads,
        budget_ms: cfg.budget_ms,
        max_sims: cfg.max_sims,
        seed: cfg.seed,
        solver_args: cfg.solver_args.clone(),
        hello_timeout_ms: cfg.hello_timeout_ms,
        pin_cores: cfg.pin_cores.clone(),
    };

    let (reused_macros, reused_meta_hello) = match reuse_macro_from {
        Some(path) => load_reused_macro_file(path, reused_macro_meta)?,
        None => (HashMap::new(), None),
    };
    let all_cases_reused = !reused_macros.is_empty()
        && cases
            .iter()
            .all(|c| reused_macros.contains_key(&c.recipe_spec.id));

    if !all_cases_reused && !cfg.isolate_per_recipe && persistent_client.is_none() {
        *persistent_client = Some(SolverClient::spawn_and_hello(&solver_cfg)?);
    }

    // Capture adapter metadata from first hello (or reused meta / synthetic macro hello on 100% hit)
    let (mut solver_name, mut solver_mode, mut solver_device, mut solver_version) =
        if all_cases_reused {
            let h = reused_meta_hello.unwrap_or_else(|| {
                synthetic_reused_macro_hello(&cfg.solver_id, &cfg.solver_label)
            });
            (h.solver_name, SolverMode::Macro, h.device, h.version)
        } else {
            (
                persistent_client
                    .as_ref()
                    .map(|c| c.hello.solver_name.clone())
                    .unwrap_or_default(),
                persistent_client
                    .as_ref()
                    .map(|c| c.hello.mode)
                    .unwrap_or(SolverMode::Step),
                persistent_client
                    .as_ref()
                    .map(|c| c.hello.device.clone())
                    .unwrap_or_else(|| "cpu".to_string()),
                persistent_client
                    .as_ref()
                    .map(|c| c.hello.version.clone())
                    .unwrap_or_default(),
            )
        };

    let mut next_req_id: u64 = 1;
    let mut per_recipe: Vec<RecipeResult> = Vec::with_capacity(cases.len());
    let mut global_peak_rss_mib = 0.0f64;
    let mut total_cpu_core_ms = 0.0f64;

    for case in &cases {
        let episodes = if case.recipe_spec.is_expert {
            cfg.episodes_expert
        } else {
            cfg.episodes_normal
        };

        if let Some(reused_entry) = reused_macros.get(&case.recipe_spec.id) {
            if all_cases_reused || solver_mode == SolverMode::Macro {
                let mut res =
                    replay_reused_macro_recipe(dataset, case, episodes, cfg, env_salt, reused_entry);
                if let Some(rss) = reused_entry.peak_rss_mib {
                    res.peak_rss_mib = rss;
                    global_peak_rss_mib = global_peak_rss_mib.max(rss);
                }
                per_recipe.push(res);
                continue;
            }
        }

        let mut isolated_client: Option<SolverClient> = None;
        let cold_start_instant = Instant::now();
        if cfg.isolate_per_recipe {
            let client = SolverClient::spawn_and_hello(&solver_cfg)?;
            if solver_name.is_empty() {
                solver_name = client.hello.solver_name.clone();
                solver_mode = client.hello.mode;
                solver_device = client.hello.device.clone();
                solver_version = client.hello.version.clone();
            }
            isolated_client = Some(client);
        }
        let cold_start_ms = if cfg.isolate_per_recipe {
            cold_start_instant.elapsed().as_secs_f64() * 1000.0
        } else {
            0.0
        };

        let active_client_ref = if cfg.isolate_per_recipe {
            isolated_client.as_mut().unwrap()
        } else {
            if persistent_client.is_none() {
                *persistent_client = Some(SolverClient::spawn_and_hello(&solver_cfg)?);
            }
            persistent_client.as_mut().unwrap()
        };

        let mode = active_client_ref.hello.mode;
        let monitor = if cfg.isolate_per_recipe {
            ProcWindowMonitor::start_at(
                active_client_ref.pid(),
                cfg.sample_interval_ms,
                true,
                cold_start_instant,
            )
        } else if use_hwm_reset {
            ProcWindowMonitor::start_reused_with_hwm_reset(
                active_client_ref.pid(),
                cfg.sample_interval_ms,
            )
        } else {
            ProcWindowMonitor::start(active_client_ref.pid(), cfg.sample_interval_ms, false)
        };

        let (mut recipe_result, needs_respawn) = match mode {
            SolverMode::Macro => eval_recipe_macro(
                active_client_ref,
                dataset,
                case,
                episodes,
                cfg,
                env_salt,
                &mut next_req_id,
            ),
            SolverMode::Step => {
                if cfg.isolate_per_recipe {
                    eval_recipe_step_with_respawn(
                        &mut isolated_client,
                        &monitor,
                        &solver_cfg,
                        dataset,
                        case,
                        episodes,
                        cfg,
                        env_salt,
                        &mut next_req_id,
                    )
                } else {
                    eval_recipe_step_with_respawn(
                        persistent_client,
                        &monitor,
                        &solver_cfg,
                        dataset,
                        case,
                        episodes,
                        cfg,
                        env_salt,
                        &mut next_req_id,
                    )
                }
            }
        };

        let res_stats: WindowResourceStats = monitor.finish();
        if cfg.isolate_per_recipe {
            recipe_result.prepare_ms += cold_start_ms;
            if let Some(c) = isolated_client.take() {
                c.shutdown();
            }
        } else if needs_respawn
            && let Some(mut c) = persistent_client.take()
        {
            c.kill_tree();
        }

        recipe_result.peak_rss_mib = res_stats.peak_rss_mib;
        recipe_result.cpu_core_ms_per_recipe = res_stats.cpu_core_ms;
        recipe_result.cpu_pct = res_stats.cpu_pct;
        recipe_result.max_threads = res_stats.max_threads;

        global_peak_rss_mib = global_peak_rss_mib
            .max(res_stats.global_hwm_mib)
            .max(res_stats.peak_rss_mib);
        total_cpu_core_ms += res_stats.cpu_core_ms;

        per_recipe.push(recipe_result);
    }

    let total_wall_ms = run_start.elapsed().as_secs_f64() * 1000.0;
    let summary = build_summary(&per_recipe);

    let meta = ReportMeta {
        schema_version: "1.0.0".to_string(),
        generated_at_utc: Utc::now().to_rfc3339(),
        solver_id: cfg.solver_id.clone(),
        solver_label: cfg.solver_label.clone(),
        solver_name,
        solver_mode,
        solver_device,
        solver_version,
        solver_cmd: cfg.solver_cmd.clone(),
        dataset_path: cfg.dataset_path.display().to_string(),
        profile: cfg.profile.clone(),
        episodes_normal: cfg.episodes_normal,
        episodes_expert: cfg.episodes_expert,
        max_steps: usize::from(cfg.max_steps),
        seed_isolation: SEED_ISOLATION_SCHEME.to_string(),
        env_salt_mode,
        orb_model_override: cfg.orb_model_override,
        duty_charge_cap: cfg.duty_charge_cap,
        budget_ms: cfg.budget_ms,
        macro_budget_ms: cfg.macro_budget_ms,
        threads: cfg.threads,
        isolate_per_recipe: cfg.isolate_per_recipe,
        only_recipes: cfg.only_recipes.clone(),
        hardware: HardwareInfo::collect(),
        total_wall_ms,
        global_peak_rss_mib,
        total_cpu_core_ms,
        total_cpu_core_hours: total_cpu_core_ms / 3_600_000.0,
    };

    Ok(BenchmarkReport {
        meta,
        summary,
        per_recipe,
    })
}

#[derive(PartialEq, Eq, PartialOrd, Ord)]
struct OrbOverrideGroupKey {
    kind: &'static str,
    before_model: String,
    before_probs: Vec<(String, i64)>,
    after_model: String,
    after_probs: Vec<(String, i64)>,
}

fn log_orb_model_overrides(cases: &[ResolvedCase]) {
    let mut grouped: BTreeMap<OrbOverrideGroupKey, Vec<&str>> = BTreeMap::new();

    for c in cases {
        let Some(kind) = c.orb_override_applied else {
            continue;
        };
        let before_key: Vec<(String, i64)> = c
            .dataset_condition_probs
            .iter()
            .map(|(k, v)| (k.clone(), (v * 1_000_000.0).round() as i64))
            .collect();
        let after_probs = c.recipe_spec.condition_model.to_protocol_probs();
        let after_key: Vec<(String, i64)> = after_probs
            .iter()
            .map(|(k, v)| (k.clone(), (v * 1_000_000.0).round() as i64))
            .collect();
        grouped
            .entry(OrbOverrideGroupKey {
                kind,
                before_model: c.dataset_condition_model.clone(),
                before_probs: before_key,
                after_model: c.recipe_spec.condition_model.protocol_name().to_string(),
                after_probs: after_key,
            })
            .or_default()
            .push(c.recipe_spec.id.as_str());
    }

    if grouped.is_empty() {
        eprintln!(
            "[bench-runner] --orb-model-override=community: no selected recipes required override"
        );
        return;
    }

    let fmt_probs = |entries: &[(String, i64)]| -> String {
        entries
            .iter()
            .map(|(k, v)| format!("{k}={:.4}", (*v as f64) / 1_000_000.0))
            .collect::<Vec<_>>()
            .join(", ")
    };

    eprintln!(
        "[bench-runner] --orb-model-override=community applied ({} distinct rule groups):",
        grouped.len()
    );
    for (key, ids) in grouped {
        eprintln!(
            "  [{}] {} recipe(s) (e.g. {}): {} {{{}}} -> {} {{{}}}",
            key.kind,
            ids.len(),
            ids[0],
            key.before_model,
            fmt_probs(&key.before_probs),
            key.after_model,
            fmt_probs(&key.after_probs),
        );
    }
}

/// Classify a recipe evaluation into `supported`, `unsupported`, or `broken` (silent failure).
#[allow(clippy::too_many_arguments)]
pub fn classify_effective_status(
    supported: bool,
    mode: SolverMode,
    macro_actions: Option<&[String]>,
    adapter_notes: Option<&str>,
    episodes_run: usize,
    completion_rate: f64,
    illegal_count: usize,
    mean_progress: f64,
) -> (EffectiveStatus, Option<String>) {
    if !supported {
        return (EffectiveStatus::Unsupported, None);
    }

    // Rule 1: macro mode returned empty macro or macro with zero progress-advancing actions, and 0% completion.
    // Unknown/invalid action names cause every episode to fail as illegal and are caught by Rule 3.
    if mode == SolverMode::Macro
        && completion_rate == 0.0
        && let Some(actions) = macro_actions
    {
        let mut all_known = true;
        let mut has_progress_action = false;
        for name in actions {
            match Action::from_str(name) {
                Ok(act) => {
                    if act.is_progress_action() {
                        has_progress_action = true;
                    }
                }
                Err(_) => {
                    all_known = false;
                    break;
                }
            }
        }
        if all_known && (actions.is_empty() || !has_progress_action) {
            return (
                EffectiveStatus::Broken,
                Some("zero_progress_macro".to_string()),
            );
        }
    }

    // Rule 2: adapter notes explicitly report sim_completed=false and sim_progress=0/, and runner observed 0% completion.
    if completion_rate == 0.0
        && let Some(notes) = adapter_notes
        && notes.contains("sim_completed=false")
        && notes.contains("sim_progress=0/")
    {
        return (
            EffectiveStatus::Broken,
            Some("adapter_sim_zero_progress".to_string()),
        );
    }

    // Rule 3: all episodes failed with illegal actions and zero progress.
    if episodes_run > 0
        && completion_rate == 0.0
        && illegal_count >= episodes_run
        && mean_progress == 0.0
    {
        return (
            EffectiveStatus::Broken,
            Some("illegal_actions_zero_progress".to_string()),
        );
    }

    (EffectiveStatus::Supported, None)
}

fn eval_recipe_macro(
    client: &mut SolverClient,
    dataset: &DatasetFile,
    case: &ResolvedCase,
    episodes: usize,
    cfg: &RunConfig,
    env_salt: u64,
    next_req_id: &mut u64,
) -> (RecipeResult, bool) {
    let req_id = *next_req_id;
    *next_req_id += 1;

    let solve_start = Instant::now();
    let timeout_ms = cfg
        .macro_budget_ms
        .saturating_add(cfg.macro_timeout_grace_ms);
    let rpc_res = client.solve_macro(req_id, &case.protocol_case, cfg.macro_budget_ms, timeout_ms);
    let wall_solve_ms = solve_start.elapsed().as_secs_f64() * 1000.0;

    match rpc_res {
        Ok(resp) => {
            if !resp.ok {
                let mut res = empty_recipe_result(case, episodes, true, None);
                res.prepare_ms = resp.solve_wall_ms.unwrap_or(wall_solve_ms);
                res.solve_wall_ms = Some(res.prepare_ms);
                res.runner_solve_wall_ms = Some(wall_solve_ms);
                res.illegal_count = episodes;
                let (eff, brk) = classify_effective_status(
                    true,
                    SolverMode::Macro,
                    None,
                    resp.notes.as_deref(),
                    res.episodes_run,
                    res.completion_rate,
                    res.illegal_count,
                    0.0,
                );
                res.effective_status = eff;
                res.broken_reason = brk;
                return (res, false);
            }
            if !resp.supported {
                let res = empty_recipe_result(
                    case,
                    0,
                    false,
                    resp.reason
                        .or_else(|| Some("unsupported_by_solver".to_string())),
                );
                return (res, false);
            }

            let reported_solve_ms = resp.solve_wall_ms.unwrap_or(wall_solve_ms);
            let res = replay_macro_response_for_recipe(
                dataset,
                case,
                episodes,
                cfg,
                env_salt,
                resp.actions,
                reported_solve_ms,
                wall_solve_ms,
                resp.iterations,
                resp.timed_out,
                resp.truncated,
                resp.reason.as_deref(),
                resp.notes.as_deref(),
            );
            (res, false)
        }
        Err(RpcError::Timeout(_)) => {
            let mut res = empty_recipe_result(case, episodes, true, None);
            res.prepare_ms = wall_solve_ms;
            res.solve_wall_ms = Some(wall_solve_ms);
            res.runner_solve_wall_ms = Some(wall_solve_ms);
            res.timeout_count = 1;
            (res, true)
        }
        Err(_) => {
            let mut res = empty_recipe_result(case, episodes, true, None);
            res.prepare_ms = wall_solve_ms;
            res.solve_wall_ms = Some(wall_solve_ms);
            res.runner_solve_wall_ms = Some(wall_solve_ms);
            res.illegal_count = episodes;
            let (eff, brk) = classify_effective_status(
                res.supported,
                SolverMode::Macro,
                None,
                None,
                res.episodes_run,
                res.completion_rate,
                res.illegal_count,
                0.0,
            );
            res.effective_status = eff;
            res.broken_reason = brk;
            (res, true)
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn eval_recipe_step_with_respawn(
    client_slot: &mut Option<SolverClient>,
    monitor: &ProcWindowMonitor,
    solver_cfg: &SolverConfig,
    dataset: &DatasetFile,
    case: &ResolvedCase,
    episodes: usize,
    cfg: &RunConfig,
    env_salt: u64,
    next_req_id: &mut u64,
) -> (RecipeResult, bool) {
    let (ep_start, ep_end) = match cfg.episode_range {
        Some((s, e)) => (s.min(episodes), e.min(episodes)),
        None => (0, episodes),
    };
    let chunk_episodes = ep_end.saturating_sub(ep_start);
    let mut records: Vec<EpisodeRunRecord> = Vec::with_capacity(chunk_episodes);
    let mut step_latencies_ms: Vec<f64> = Vec::new();
    let mut runner_step_latencies_ms: Vec<f64> = Vec::new();
    let mut total_prepare_ms = 0.0f64;
    let mut prepare_samples = 0usize;
    let mut total_iterations: u64 = 0;
    let mut has_iterations = false;
    let mut consecutive_spawn_failures: usize = 0;
    let mut adapter_notes: Option<String> = None;

    for ep in ep_start..ep_end {
        if client_slot.is_none() {
            match SolverClient::spawn_and_hello(solver_cfg) {
                Ok(c) => {
                    consecutive_spawn_failures = 0;
                    monitor.set_root_pid(c.pid());
                    *client_slot = Some(c);
                }
                Err(_) => {
                    consecutive_spawn_failures += 1;
                    records.push(failed_record(case, true, false, 0.0));
                    if consecutive_spawn_failures >= 2 {
                        break;
                    }
                    continue;
                }
            }
        }
        let client = client_slot.as_mut().unwrap();

        let ep_id = format!("{}#{}", case.recipe_spec.id, ep);
        let dataset_ep_seed = EpisodeRng::derive_seed(
            dataset.seed_protocol.master_seed,
            &dataset.seed_protocol.episode_seeds,
            case.recipe_spec.recipe_id,
            &case.recipe_spec.id,
            ep,
        );
        let (env_ep_seed, solver_ep_seed) = EpisodeRng::derive_isolated_seeds(
            env_salt,
            dataset_ep_seed,
            &case.recipe_spec.id,
            ep,
        );

        let start_req_id = *next_req_id;
        *next_req_id += 1;

        let prep_instant = Instant::now();
        let start_res = client.episode_start(
            start_req_id,
            &ep_id,
            &case.protocol_case,
            solver_ep_seed,
            cfg.prepare_timeout_ms,
        );
        let prep_wall_ms = prep_instant.elapsed().as_secs_f64() * 1000.0;

        match start_res {
            Ok(resp) => {
                if adapter_notes.is_none() && resp.notes.is_some() {
                    adapter_notes = resp.notes.clone();
                }
                if !resp.ok {
                    records.push(failed_record(case, true, false, prep_wall_ms));
                    continue;
                }
                if !resp.supported {
                    let res = empty_recipe_result(
                        case,
                        0,
                        false,
                        resp.reason
                            .or_else(|| Some("unsupported_by_solver".to_string())),
                    );
                    return (res, false);
                }
                total_prepare_ms += resp.prepare_wall_ms.unwrap_or(prep_wall_ms);
                prepare_samples += 1;
            }
            Err(RpcError::Timeout(_)) => {
                monitor.retire_current_process();
                if let Some(mut c) = client_slot.take() {
                    c.kill_tree();
                }
                records.push(failed_record(case, false, true, prep_wall_ms));
                continue;
            }
            Err(_) => {
                monitor.retire_current_process();
                if let Some(mut c) = client_slot.take() {
                    c.kill_tree();
                }
                records.push(failed_record(case, true, false, prep_wall_ms));
                continue;
            }
        }

        let ep_instant = Instant::now();
        let mut rng = EpisodeRng::from_seed(env_ep_seed);
        let mut state = SimState::initial(&case.recipe_spec, &case.crafter_spec);
        let mut executed_actions: u16 = 0;
        let mut illegal = false;
        let mut timeout = false;
        let mut no_action = false;
        let mut rpc_desynced = false;
        let mut outcome_str = "incomplete";
        let max_total_actions = cfg.max_steps.saturating_mul(2);

        while !state.is_terminal(&case.recipe_spec)
            && state.step <= cfg.max_steps
            && executed_actions < max_total_actions
        {
            let legal = SimEngine::legal_actions(&state, &case.recipe_spec, &case.crafter_spec);
            if legal.is_empty() {
                outcome_str = "no_legal_actions";
                break;
            }

            let step_req_id = *next_req_id;
            *next_req_id += 1;
            let req = StepReq::new(step_req_id, &ep_id, cfg.budget_ms, &state, &legal);
            let step_timeout_ms = cfg.budget_ms.saturating_add(cfg.step_timeout_grace_ms);

            let step_start = Instant::now();
            let step_res = client.step(&req, step_timeout_ms);
            let step_wall_ms = step_start.elapsed().as_secs_f64() * 1000.0;

            match step_res {
                Ok(resp) => {
                    if adapter_notes.is_none() && resp.notes.is_some() {
                        adapter_notes = resp.notes.clone();
                    }
                    if !resp.ok {
                        illegal = true;
                        outcome_str = "illegal_action";
                        break;
                    }
                    let lat_ms = resp
                        .solve_wall_us
                        .map(|us| us as f64 / 1000.0)
                        .unwrap_or(step_wall_ms);
                    step_latencies_ms.push(lat_ms);
                    runner_step_latencies_ms.push(step_wall_ms);
                    if let Some(iters) = resp.iterations {
                        total_iterations = total_iterations.saturating_add(iters);
                        has_iterations = true;
                    }

                    let Some(act_name) = resp.action.as_deref() else {
                        let is_graceful_timeout = resp.timed_out == Some(true)
                            || resp.truncated == Some(true)
                            || resp.solver_status.as_deref().is_some_and(|s| {
                                let low = s.to_ascii_lowercase();
                                low.contains("timedout") || low.contains("timeout")
                            })
                            || resp.reason.as_deref().is_some_and(|r| {
                                let low = r.to_ascii_lowercase();
                                low.contains("timed_out")
                                    || low.contains("timedout")
                                    || low.contains("timeout")
                            });
                        let is_graceful_no_action = resp.reason.as_deref().is_some_and(|r| {
                            matches!(
                                r.to_ascii_lowercase().as_str(),
                                "no_action" | "no_solution" | "infeasible" | "aborted"
                            )
                        }) || resp.solver_status.as_deref().is_some_and(|s| {
                            matches!(
                                s.to_ascii_lowercase().as_str(),
                                "nosolution"
                                    | "no_solution"
                                    | "infeasible"
                                    | "failed"
                                    | "noaction"
                                    | "no_action"
                            )
                        });
                        if is_graceful_timeout {
                            timeout = true;
                            outcome_str = "timeout";
                        } else if is_graceful_no_action {
                            no_action = true;
                            outcome_str = "no_action";
                        } else {
                            illegal = true;
                            outcome_str = "illegal_action";
                        }
                        break;
                    };
                    let Ok(action) = Action::from_str(act_name) else {
                        illegal = true;
                        outcome_str = "illegal_action";
                        break;
                    };
                    if !SimEngine::is_legal(&state, &case.recipe_spec, &case.crafter_spec, action) {
                        illegal = true;
                        outcome_str = "illegal_action";
                        break;
                    }

                    if let Some(outcome) = SimEngine::step_stochastic(
                        &state,
                        &case.recipe_spec,
                        &case.crafter_spec,
                        action,
                        &mut rng,
                    ) {
                        state = outcome.next_state;
                        executed_actions = executed_actions.saturating_add(1);
                    } else {
                        illegal = true;
                        outcome_str = "illegal_action";
                        break;
                    }
                }
                Err(RpcError::Timeout(_)) => {
                    timeout = true;
                    rpc_desynced = true;
                    outcome_str = "timeout";
                    break;
                }
                Err(_) => {
                    illegal = true;
                    rpc_desynced = true;
                    outcome_str = "protocol_error";
                    break;
                }
            }
        }

        let ep_wall_ms = ep_instant.elapsed().as_secs_f64() * 1000.0;
        let progress_completed =
            !illegal && !timeout && !no_action && state.is_completed(&case.recipe_spec);
        let score = evaluate_episode_score(
            progress_completed,
            state.quality,
            case.recipe_spec.max_quality,
            case.recipe_spec.min_quality,
            case.recipe_spec.target_quality,
            case.recipe_spec.grade_thresholds,
            case.recipe_spec.can_hq,
            case.recipe_spec.objective_type,
        );

        let mut max_steps_hit = false;
        if !illegal && !timeout && !no_action {
            if progress_completed {
                outcome_str = if score.in_game_completed {
                    "completed"
                } else {
                    "failed_min_quality"
                };
            } else if state.is_broken(&case.recipe_spec) {
                outcome_str = "failed";
            } else if outcome_str != "no_legal_actions" {
                outcome_str = "max_steps";
                max_steps_hit = true;
            }
        }

        if rpc_desynced {
            // Process stdout may be out of sync after a hard RPC timeout or protocol error; tear down and respawn cleanly.
            monitor.retire_current_process();
            if let Some(mut c) = client_slot.take() {
                c.kill_tree();
            }
        } else {
            let end_req_id = *next_req_id;
            *next_req_id += 1;
            if client
                .episode_end(
                    end_req_id,
                    &ep_id,
                    outcome_str,
                    state.progress,
                    state.quality,
                    5000,
                )
                .is_err()
            {
                monitor.retire_current_process();
                if let Some(mut c) = client_slot.take() {
                    c.kill_tree();
                }
            }
        }

        records.push(EpisodeRunRecord {
            score,
            final_progress: state.progress,
            steps_executed: executed_actions,
            max_steps_hit,
            wall_ms: ep_wall_ms,
            illegal,
            timeout,
            macro_skipped: 0,
        });
    }

    let mean_prepare_ms = if prepare_samples > 0 {
        total_prepare_ms / prepare_samples as f64
    } else {
        0.0
    };
    let iters = if has_iterations && !step_latencies_ms.is_empty() {
        Some(total_iterations / step_latencies_ms.len() as u64)
    } else {
        None
    };

    let (mut res, mean_progress) = aggregate_recipe_records(
        case,
        &records,
        mean_prepare_ms,
        None,
        None,
        iters,
        &step_latencies_ms,
        &runner_step_latencies_ms,
    );
    let (eff, brk) = classify_effective_status(
        res.supported,
        SolverMode::Step,
        None,
        adapter_notes.as_deref(),
        res.episodes_run,
        res.completion_rate,
        res.illegal_count,
        mean_progress,
    );
    res.effective_status = eff;
    res.broken_reason = brk;
    if cfg.episode_range.is_some() {
        res.chunk_episode_range = Some([ep_start, ep_end]);
        res.raw_step_ms = Some(step_latencies_ms);
        res.raw_runner_step_ms = Some(runner_step_latencies_ms);
        if has_iterations {
            res.raw_iterations_sum = Some(total_iterations);
            res.raw_iterations_steps = res.raw_step_ms.as_ref().map(|v| v.len() as u64);
        }
        res.raw_prepare_ms_sum = Some(total_prepare_ms);
        res.raw_prepare_samples = Some(prepare_samples);
        res.raw_progress_sum = Some(mean_progress * records.len() as f64);
    }
    // Only request an outer respawn if no live client remains (avoid redundant restart when
    // mid-recipe respawn already revived a healthy persistent client).
    (res, client_slot.is_none())
}

fn failed_record(
    case: &ResolvedCase,
    illegal: bool,
    timeout: bool,
    wall_ms: f64,
) -> EpisodeRunRecord {
    EpisodeRunRecord {
        score: evaluate_episode_score(
            false,
            0,
            case.recipe_spec.max_quality,
            case.recipe_spec.min_quality,
            case.recipe_spec.target_quality,
            case.recipe_spec.grade_thresholds,
            case.recipe_spec.can_hq,
            case.recipe_spec.objective_type,
        ),
        final_progress: 0,
        steps_executed: 0,
        max_steps_hit: false,
        wall_ms,
        illegal,
        timeout,
        macro_skipped: 0,
    }
}

fn empty_recipe_result(
    case: &ResolvedCase,
    episodes_run: usize,
    supported: bool,
    unsupported_reason: Option<String>,
) -> RecipeResult {
    RecipeResult {
        id: case.recipe_spec.id.clone(),
        recipe_id: case.recipe_spec.recipe_id,
        name_zh: case.protocol_case.name_zh.clone(),
        name_en: case.protocol_case.name_en.clone(),
        patch: case.protocol_case.patch.clone(),
        expansion: case.protocol_case.expansion.clone(),
        category: case.protocol_case.category.clone(),
        highlight_zone: case.protocol_case.highlight_zone.clone(),
        objective_type: case.recipe_spec.objective_type.as_str().to_string(),
        is_expert: case.recipe_spec.is_expert,
        can_hq: case.recipe_spec.can_hq,
        condition_model: case.recipe_spec.condition_model.protocol_name().to_string(),
        crafter_profile: case.resolved_profile_key.clone(),
        episodes_run,
        episode_target_success: vec![0; episodes_run],
        supported,
        unsupported_reason,
        effective_status: if supported {
            EffectiveStatus::Supported
        } else {
            EffectiveStatus::Unsupported
        },
        broken_reason: None,
        completion_rate: 0.0,
        in_game_success_rate: 0.0,
        target_success_rate: 0.0,
        top_tier_rate: 0.0,
        any_tier_rate: 0.0,
        mean_tier_reached: 0.0,
        mean_quality_ratio: 0.0,
        mean_hq_prob: 0.0,
        mean_utility: 0.0,
        mean_steps: 0.0,
        max_steps_hits: 0,
        prepare_ms: 0.0,
        solve_wall_ms: None,
        runner_solve_wall_ms: None,
        iterations: None,
        episode_wall_ms_mean: 0.0,
        step_ms_mean: 0.0,
        step_ms_p50: 0.0,
        step_ms_p95: 0.0,
        runner_mean_step_ms: 0.0,
        runner_step_ms_p50: 0.0,
        runner_step_ms_p95: 0.0,
        peak_rss_mib: 0.0,
        cpu_core_ms_per_recipe: 0.0,
        cpu_pct: 0.0,
        max_threads: 0,
        illegal_count: 0,
        timeout_count: 0,
        macro_skipped_actions_mean: 0.0,
        macro_actions: None,
        chunk_episode_range: None,
        raw_step_ms: None,
        raw_runner_step_ms: None,
        raw_iterations_sum: None,
        raw_iterations_steps: None,
        raw_prepare_ms_sum: None,
        raw_prepare_samples: None,
        raw_progress_sum: None,
    }
}

#[allow(clippy::too_many_arguments)]
fn aggregate_recipe_records(
    case: &ResolvedCase,
    records: &[EpisodeRunRecord],
    prepare_ms: f64,
    solve_wall_ms: Option<f64>,
    runner_solve_wall_ms: Option<f64>,
    iterations: Option<u64>,
    step_latencies_ms: &[f64],
    runner_step_latencies_ms: &[f64],
) -> (RecipeResult, f64) {
    let mut res = empty_recipe_result(case, records.len(), true, None);
    res.prepare_ms = prepare_ms;
    res.solve_wall_ms = solve_wall_ms;
    res.runner_solve_wall_ms = runner_solve_wall_ms;
    res.iterations = iterations;

    if records.is_empty() {
        return (res, 0.0);
    }

    let n = records.len() as f64;
    let mut comp = 0usize;
    let mut in_game = 0usize;
    let mut target = 0usize;
    let mut any_tier = 0usize;
    let mut sum_tier = 0.0;
    let mut sum_q_ratio = 0.0;
    let mut sum_hq = 0.0;
    let mut sum_util = 0.0;
    let mut sum_steps = 0.0;
    let mut sum_progress = 0.0;
    let mut sum_ep_wall = 0.0;
    let mut sum_skipped = 0.0;

    res.episode_target_success.clear();
    res.episode_target_success.reserve(records.len());

    for rec in records {
        res.episode_target_success
            .push(u8::from(rec.score.target_success));
        if rec.score.progress_completed {
            comp += 1;
        }
        if rec.score.in_game_completed {
            in_game += 1;
        }
        if rec.score.target_success {
            target += 1;
        }
        if rec.score.any_tier_success {
            any_tier += 1;
        }
        sum_tier += f64::from(rec.score.tier_reached);
        sum_q_ratio += rec.score.quality_ratio;
        sum_hq += rec.score.hq_prob;
        sum_util += rec.score.utility;
        sum_steps += f64::from(rec.steps_executed);
        sum_progress += f64::from(rec.final_progress);
        sum_ep_wall += rec.wall_ms;
        sum_skipped += rec.macro_skipped as f64;
        if rec.illegal {
            res.illegal_count += 1;
        }
        if rec.timeout {
            res.timeout_count += 1;
        }
        if rec.max_steps_hit {
            res.max_steps_hits += 1;
        }
    }

    res.completion_rate = comp as f64 / n;
    res.in_game_success_rate = in_game as f64 / n;
    res.target_success_rate = target as f64 / n;
    res.top_tier_rate = res.target_success_rate;
    res.any_tier_rate = any_tier as f64 / n;
    res.mean_tier_reached = sum_tier / n;
    res.mean_quality_ratio = sum_q_ratio / n;
    res.mean_hq_prob = sum_hq / n;
    res.mean_utility = sum_util / n;
    res.mean_steps = sum_steps / n;
    res.episode_wall_ms_mean = sum_ep_wall / n;
    res.macro_skipped_actions_mean = sum_skipped / n;

    if !step_latencies_ms.is_empty() {
        let mut sorted = step_latencies_ms.to_vec();
        sorted.sort_by(|a, b| a.total_cmp(b));
        let sum: f64 = sorted.iter().sum();
        res.step_ms_mean = sum / sorted.len() as f64;
        res.step_ms_p50 = percentile(&sorted, 0.50);
        res.step_ms_p95 = percentile(&sorted, 0.95);
    }

    if !runner_step_latencies_ms.is_empty() {
        let mut sorted = runner_step_latencies_ms.to_vec();
        sorted.sort_by(|a, b| a.total_cmp(b));
        let sum: f64 = sorted.iter().sum();
        res.runner_mean_step_ms = sum / sorted.len() as f64;
        res.runner_step_ms_p50 = percentile(&sorted, 0.50);
        res.runner_step_ms_p95 = percentile(&sorted, 0.95);
    }

    (res, sum_progress / n)
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((sorted.len() - 1) as f64 * p.clamp(0.0, 1.0)).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

pub fn build_summary(results: &[RecipeResult]) -> ReportSummary {
    let overall = summarize_group(results);

    let mut by_exp_map: BTreeMap<String, Vec<&RecipeResult>> = BTreeMap::new();
    let mut by_cat_map: BTreeMap<String, Vec<&RecipeResult>> = BTreeMap::new();
    let mut by_hz_map: BTreeMap<String, Vec<&RecipeResult>> = BTreeMap::new();

    for r in results {
        by_exp_map.entry(r.expansion.clone()).or_default().push(r);
        by_cat_map.entry(r.category.clone()).or_default().push(r);
        if let Some(hz) = &r.highlight_zone {
            by_hz_map.entry(hz.clone()).or_default().push(r);
        }
    }

    let by_expansion = by_exp_map
        .into_iter()
        .map(|(k, v)| (k, summarize_refs(&v)))
        .collect();
    let by_category = by_cat_map
        .into_iter()
        .map(|(k, v)| (k, summarize_refs(&v)))
        .collect();
    let by_highlight_zone = by_hz_map
        .into_iter()
        .map(|(k, v)| (k, summarize_refs(&v)))
        .collect();

    ReportSummary {
        recipes_effective_supported: overall.recipes_effective_supported,
        recipes_broken: overall.recipes_broken,
        overall,
        by_expansion,
        by_category,
        by_highlight_zone,
    }
}

fn summarize_group(results: &[RecipeResult]) -> GroupSummary {
    let refs: Vec<&RecipeResult> = results.iter().collect();
    summarize_refs(&refs)
}

fn summarize_refs(results: &[&RecipeResult]) -> GroupSummary {
    let recipe_count = results.len();
    if recipe_count == 0 {
        return GroupSummary::default();
    }

    let supported: Vec<&RecipeResult> = results.iter().copied().filter(|r| r.supported).collect();
    let supported_count = supported.len();
    let unsupported_count = recipe_count - supported_count;
    let recipes_effective_supported = results
        .iter()
        .filter(|r| r.effective_status == EffectiveStatus::Supported)
        .count();
    let recipes_broken = results
        .iter()
        .filter(|r| r.effective_status == EffectiveStatus::Broken)
        .count();
    let support_rate = supported_count as f64 / recipe_count as f64;

    let mut s = GroupSummary {
        recipe_count,
        supported_count,
        unsupported_count,
        recipes_effective_supported,
        recipes_broken,
        support_rate,
        ..GroupSummary::default()
    };

    for r in results {
        s.max_peak_rss_mib = s.max_peak_rss_mib.max(r.peak_rss_mib);
        s.total_cpu_core_ms += r.cpu_core_ms_per_recipe;
        s.max_threads = s.max_threads.max(r.max_threads);
        s.total_illegal_count += r.illegal_count;
        s.total_timeout_count += r.timeout_count;
        s.total_max_steps_hits += r.max_steps_hits;
    }

    if supported_count == 0 {
        return s;
    }

    let n = supported_count as f64;
    let mut can_hq_count = 0usize;
    let mut can_hq_sum = 0.0f64;

    for r in &supported {
        s.mean_completion_rate += r.completion_rate;
        s.mean_target_success_rate += r.target_success_rate;
        s.mean_any_tier_rate += r.any_tier_rate;
        s.mean_quality_ratio += r.mean_quality_ratio;
        s.mean_hq_prob += r.mean_hq_prob;
        if r.can_hq {
            can_hq_count += 1;
            can_hq_sum += r.mean_hq_prob;
        }
        s.mean_utility += r.mean_utility;
        s.mean_steps += r.mean_steps;
        s.mean_prepare_ms += r.prepare_ms;
        s.mean_episode_wall_ms += r.episode_wall_ms_mean;
        s.mean_step_ms += r.step_ms_mean;
        s.runner_mean_step_ms += r.runner_mean_step_ms;
        s.mean_peak_rss_mib += r.peak_rss_mib;
        s.mean_cpu_pct += r.cpu_pct;
    }

    s.mean_completion_rate /= n;
    s.mean_target_success_rate /= n;
    s.mean_any_tier_rate /= n;
    s.mean_quality_ratio /= n;
    s.mean_hq_prob /= n;
    s.mean_hq_prob_can_hq = if can_hq_count > 0 {
        can_hq_sum / can_hq_count as f64
    } else {
        0.0
    };
    s.mean_utility /= n;
    s.mean_steps /= n;
    s.mean_prepare_ms /= n;
    s.mean_episode_wall_ms /= n;
    s.mean_step_ms /= n;
    s.runner_mean_step_ms /= n;
    s.mean_peak_rss_mib /= n;
    s.mean_cpu_pct /= n;

    s
}

#[allow(clippy::too_many_arguments)]
fn replay_macro_response_for_recipe(
    dataset: &DatasetFile,
    case: &ResolvedCase,
    episodes: usize,
    cfg: &RunConfig,
    env_salt: u64,
    actions: Vec<String>,
    reported_solve_ms: f64,
    wall_solve_ms: f64,
    iterations: Option<u64>,
    timed_out: Option<bool>,
    truncated: Option<bool>,
    reason: Option<&str>,
    notes: Option<&str>,
) -> RecipeResult {
    // Distinguish graceful macro budget/memory timeout (empty macro with truncated/timed_out/reason=timeout)
    // from broken zero_progress_macro so summary accurately records timeout_count without mislabeling as broken.
    let is_macro_timeout = actions.is_empty()
        && (truncated == Some(true) || timed_out == Some(true) || reason == Some("timeout"));
    if is_macro_timeout {
        let mut res = empty_recipe_result(case, episodes, true, None);
        res.prepare_ms = reported_solve_ms;
        res.solve_wall_ms = Some(reported_solve_ms);
        res.runner_solve_wall_ms = Some(wall_solve_ms);
        res.iterations = iterations;
        res.timeout_count = 1;
        res.macro_actions = Some(actions);
        return res;
    }

    // Parse action names strictly against the 38 protocol actions.
    let mut parsed_actions: Vec<Action> = Vec::with_capacity(actions.len());
    let mut has_unknown_action = false;
    for name in &actions {
        match Action::from_str(name) {
            Ok(a) => parsed_actions.push(a),
            Err(_) => {
                has_unknown_action = true;
                break;
            }
        }
    }

    let (ep_start, ep_end) = match cfg.episode_range {
        Some((s, e)) => (s.min(episodes), e.min(episodes)),
        None => (0, episodes),
    };
    let chunk_episodes = ep_end.saturating_sub(ep_start);
    let mut records: Vec<EpisodeRunRecord> = Vec::with_capacity(chunk_episodes);
    for ep in ep_start..ep_end {
        let ep_t0 = Instant::now();
        if has_unknown_action {
            records.push(EpisodeRunRecord {
                score: evaluate_episode_score(
                    false,
                    0,
                    case.recipe_spec.max_quality,
                    case.recipe_spec.min_quality,
                    case.recipe_spec.target_quality,
                    case.recipe_spec.grade_thresholds,
                    case.recipe_spec.can_hq,
                    case.recipe_spec.objective_type,
                ),
                final_progress: 0,
                steps_executed: 0,
                max_steps_hit: false,
                wall_ms: ep_t0.elapsed().as_secs_f64() * 1000.0,
                illegal: true,
                timeout: false,
                macro_skipped: 0,
            });
            continue;
        }

        let dataset_ep_seed = EpisodeRng::derive_seed(
            dataset.seed_protocol.master_seed,
            &dataset.seed_protocol.episode_seeds,
            case.recipe_spec.recipe_id,
            &case.recipe_spec.id,
            ep,
        );
        let (env_ep_seed, _solver_ep_seed) = EpisodeRng::derive_isolated_seeds(
            env_salt,
            dataset_ep_seed,
            &case.recipe_spec.id,
            ep,
        );
        let mut rng = EpisodeRng::from_seed(env_ep_seed);
        let mut state = SimState::initial(&case.recipe_spec, &case.crafter_spec);
        let mut skipped = 0usize;
        let mut executed_actions: u16 = 0;
        let mut max_steps_hit = false;

        for &act in &parsed_actions {
            if state.is_terminal(&case.recipe_spec) {
                break;
            }
            if state.step > cfg.max_steps || executed_actions >= cfg.max_steps.saturating_mul(2) {
                max_steps_hit = true;
                break;
            }
            if !SimEngine::is_legal(&state, &case.recipe_spec, &case.crafter_spec, act) {
                // In FF14 macro execution, an unusable /ac line is skipped without consuming resources.
                skipped += 1;
                continue;
            }
            if let Some(outcome) = SimEngine::step_stochastic(
                &state,
                &case.recipe_spec,
                &case.crafter_spec,
                act,
                &mut rng,
            ) {
                state = outcome.next_state;
                executed_actions = executed_actions.saturating_add(1);
            } else {
                skipped += 1;
            }
        }

        let progress_completed = state.is_completed(&case.recipe_spec);
        let score = evaluate_episode_score(
            progress_completed,
            state.quality,
            case.recipe_spec.max_quality,
            case.recipe_spec.min_quality,
            case.recipe_spec.target_quality,
            case.recipe_spec.grade_thresholds,
            case.recipe_spec.can_hq,
            case.recipe_spec.objective_type,
        );
        records.push(EpisodeRunRecord {
            score,
            final_progress: state.progress,
            steps_executed: executed_actions,
            max_steps_hit,
            wall_ms: ep_t0.elapsed().as_secs_f64() * 1000.0,
            illegal: false,
            timeout: false,
            macro_skipped: skipped,
        });
    }

    let (mut res, mean_progress) = aggregate_recipe_records(
        case,
        &records,
        reported_solve_ms,
        Some(reported_solve_ms),
        Some(wall_solve_ms),
        iterations,
        &[],
        &[],
    );
    let (eff, brk) = classify_effective_status(
        res.supported,
        SolverMode::Macro,
        Some(&actions),
        notes,
        res.episodes_run,
        res.completion_rate,
        res.illegal_count,
        mean_progress,
    );
    res.effective_status = eff;
    res.broken_reason = brk;
    res.macro_actions = Some(actions);
    if cfg.episode_range.is_some() {
        res.chunk_episode_range = Some([ep_start, ep_end]);
        res.raw_progress_sum = Some(mean_progress * records.len() as f64);
    }
    res
}

fn replay_reused_macro_recipe(
    dataset: &DatasetFile,
    case: &ResolvedCase,
    episodes: usize,
    cfg: &RunConfig,
    env_salt: u64,
    entry: &ReusedMacroEntry,
) -> RecipeResult {
    if !entry.supported {
        return empty_recipe_result(
            case,
            0,
            false,
            entry
                .unsupported_reason
                .clone()
                .or_else(|| Some("unsupported_by_solver".to_string())),
        );
    }
    let solve_ms = entry.solve_wall_ms.unwrap_or(0.0);
    let runner_solve_ms = entry.runner_solve_wall_ms.unwrap_or(solve_ms);
    replay_macro_response_for_recipe(
        dataset,
        case,
        episodes,
        cfg,
        env_salt,
        entry.actions.clone(),
        solve_ms,
        runner_solve_ms,
        entry.iterations,
        entry.timed_out,
        entry.truncated,
        entry.reason.as_deref(),
        entry.notes.as_deref(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn single_mode_reuse_macro_from_full_hit_skips_solver_spawn() {
        let ds_path =
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dataset/recipes_2x_to_7x.json");
        if !ds_path.is_file() {
            return;
        }
        let ds = DatasetFile::load(&ds_path).unwrap();
        let recipe_id = ds.recipes[0].id.clone();

        let uniq = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let tmp_dir = std::env::temp_dir().join(format!("csb_single_reuse_test_{uniq}"));
        fs::create_dir_all(&tmp_dir).unwrap();
        let map_path = tmp_dir.join("reuse.json");

        let mut reuse_map = HashMap::new();
        reuse_map.insert(
            recipe_id.clone(),
            ReusedMacroEntry {
                supported: true,
                unsupported_reason: None,
                actions: vec!["BasicSynthesis".to_string(); 5],
                solve_wall_ms: Some(15.0),
                runner_solve_wall_ms: Some(16.0),
                iterations: Some(100),
                timed_out: None,
                truncated: None,
                reason: None,
                notes: None,
                peak_rss_mib: Some(55.5),
            },
        );
        fs::write(&map_path, serde_json::to_string(&reuse_map).unwrap()).unwrap();

        let cfg = RunConfig {
            dataset_path: ds_path,
            profile: "era_bis".to_string(),
            solver_cmd: "/nonexistent/binary/must_not_be_spawned".to_string(),
            solver_id: "mock-macro".to_string(),
            solver_label: "Mock Macro".to_string(),
            episodes_normal: 5,
            episodes_expert: 5,
            budget_ms: 50,
            macro_budget_ms: 15000,
            prepare_timeout_ms: 10000,
            step_timeout_grace_ms: 1000,
            macro_timeout_grace_ms: 5000,
            hello_timeout_ms: 5000,
            threads: 1,
            max_sims: None,
            seed: 42,
            solver_args: Value::Object(Default::default()),
            isolate_per_recipe: true,
            only_recipes: Some(vec![recipe_id.clone()]),
            max_steps: 250,
            sample_interval_ms: 50,
            force_specialist: false,
            condition_model_override: None,
            env_salt: None,
            random_env_salt: false,
            orb_model_override: OrbModelOverride::Community,
            duty_charge_cap: None,
            pin_cores: None,
            episode_range: None,
        };

        let report = run_benchmark_with_reused_macros(&cfg, Some(&map_path), None).unwrap();
        assert_eq!(report.meta.solver_mode, SolverMode::Macro);
        assert_eq!(report.per_recipe.len(), 1);
        assert_eq!(report.per_recipe[0].id, recipe_id);
        assert_eq!(report.per_recipe[0].episodes_run, 5);
        assert_eq!(report.per_recipe[0].peak_rss_mib, 55.5);
        assert_eq!(report.per_recipe[0].cpu_core_ms_per_recipe, 0.0);

        let _ = fs::remove_dir_all(&tmp_dir);
    }
}
