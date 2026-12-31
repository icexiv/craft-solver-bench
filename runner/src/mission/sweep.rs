use anyhow::{Result, anyhow};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::time::Instant;

use crate::client::{RpcError, SolverClient, SolverConfig};
use crate::mission::dataset::{
    MissionDatasetFile, MissionDutyActionKind, MissionEntry, MissionResolutionOptions, MissionType,
    RecipeRole, ResolvedMission, ResolvedMissionRecipe, TimingModelKind,
};
use crate::mission::engine::IllegalActionEvent;
use crate::mission::rng::derive_mission_base_seed;
use crate::proc_monitor::{HardwareInfo, ProcWindowMonitor, WindowResourceStats};
use crate::protocol::{HelloResp, SolverCapabilities, SolverMode, StepReq};
use crate::rng::{
    DEFAULT_ENV_SALT, EpisodeRng, SEED_ISOLATION_SCHEME, generate_random_env_salt, sha256,
};
use crate::sim::{Action, OrbModelOverride, SimEngine, SimState, ff14_hq_prob};

pub const SWEEP_ENV_SEED_DOMAIN: &[u8] = b"cosmic-sweep-env-v1:";
pub const SWEEP_SOLVER_SEED_DOMAIN: &[u8] = b"cosmic-sweep-solver-v1:";

const MAX_ILLEGAL_EVENTS_PER_CASE: usize = 50;

#[derive(Debug, Clone)]
pub struct CosmicSweepConfig {
    pub mission_dataset_path: PathBuf,
    pub profile: String,
    pub solver_cmd: String,
    pub solver_id: String,
    pub solver_label: String,
    pub episodes: usize,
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
    pub isolate_per_case: bool,
    pub only_missions: Option<Vec<String>>,
    pub only_recipes: Option<Vec<String>>,
    pub only_cases: Option<Vec<String>>,
    pub max_steps: u16,
    pub sample_interval_ms: u64,
    pub force_specialist: bool,
    pub condition_model_override: Option<String>,
    pub env_salt: Option<u64>,
    pub random_env_salt: bool,
    pub orb_model_override: OrbModelOverride,
    pub pin_cores: Option<String>,
    pub reuse_macro_from: Option<PathBuf>,
}

fn default_true_reuse() -> bool {
    true
}

/// Pre-solved static macro entry loaded via `--reuse-macro-from` so `Macro` mode
/// skips `solve_macro` RPC and runs full stochastic episode replay under the current profile.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReusedMacroEntry {
    #[serde(default = "default_true_reuse")]
    pub supported: bool,
    #[serde(default)]
    pub unsupported_reason: Option<String>,
    #[serde(default)]
    pub actions: Vec<String>,
    #[serde(default)]
    pub solve_wall_ms: Option<f64>,
    #[serde(default)]
    pub runner_solve_wall_ms: Option<f64>,
    #[serde(default)]
    pub iterations: Option<u64>,
    #[serde(default)]
    pub timed_out: Option<bool>,
    #[serde(default)]
    pub truncated: Option<bool>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub notes: Option<String>,
    #[serde(default)]
    pub peak_rss_mib: Option<f64>,
}

/// Optional wrapper format for `--reuse-macro-from` allowing embedded `hello` metadata alongside
/// the `entries` map while staying 100% compatible with flat `{ "<key>": ReusedMacroEntry }` JSON.
#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
enum ReuseMacroFile {
    Wrapped {
        #[serde(default)]
        hello: Option<HelloResp>,
        entries: HashMap<String, ReusedMacroEntry>,
    },
    Flat(HashMap<String, ReusedMacroEntry>),
}

/// Load a `--reuse-macro-from` JSON file plus an optional `--reused-macro-meta` `HelloResp` file.
pub fn load_reused_macro_file(
    path: &Path,
    meta_path: Option<&Path>,
) -> Result<(HashMap<String, ReusedMacroEntry>, Option<HelloResp>)> {
    let raw = fs::read_to_string(path)?;
    let (entries, mut embedded_hello) = match serde_json::from_str::<ReuseMacroFile>(&raw)? {
        ReuseMacroFile::Wrapped { hello, entries } => (entries, hello),
        ReuseMacroFile::Flat(entries) => (entries, None),
    };
    if let Some(mp) = meta_path {
        let meta_raw = fs::read_to_string(mp)?;
        let parsed: HelloResp = serde_json::from_str(&meta_raw)?;
        embedded_hello = Some(parsed);
    }
    Ok((entries, embedded_hello))
}

/// Synthesize minimal `HelloResp` metadata for 100%-hit macro replay when `--reused-macro-meta`
/// is omitted so `SolverClient::spawn_and_hello` can be skipped with zero cold-start overhead.
pub fn synthetic_reused_macro_hello(solver_id: &str, solver_label: &str) -> HelloResp {
    HelloResp {
        ok: true,
        solver_id: solver_id.to_string(),
        solver_name: solver_label.to_string(),
        mode: SolverMode::Macro,
        device: "cpu".to_string(),
        supported_actions: Vec::new(),
        version: "reused-macro".to_string(),
        capabilities: SolverCapabilities::default(),
        error: None,
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicSweepReport {
    pub meta: CosmicSweepMeta,
    pub cases: Vec<CosmicSweepCaseResult>,
}

impl CosmicSweepReport {
    pub fn load(path: &Path) -> Result<Self> {
        let raw = fs::read_to_string(path)?;
        let parsed: Self = serde_json::from_str(&raw)?;
        Ok(parsed)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicSweepMeta {
    pub schema_version: String,
    pub generated_at_utc: String,
    pub solver_id: String,
    pub solver_label: String,
    pub solver_name: String,
    pub solver_mode: SolverMode,
    pub solver_device: String,
    pub solver_version: String,
    pub solver_capabilities: SolverCapabilities,
    pub solver_cmd: String,
    pub mission_dataset_path: String,
    pub profile: String,
    pub episodes_per_case: usize,
    pub max_steps: usize,
    pub seed_isolation: String,
    pub seed_domain_env: String,
    pub seed_domain_solver: String,
    pub env_salt_mode: String,
    pub orb_model_override: OrbModelOverride,
    pub budget_ms: u64,
    pub macro_budget_ms: u64,
    pub threads: usize,
    pub isolate_per_case: bool,
    #[serde(default)]
    pub force_specialist: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub condition_model_override: Option<String>,
    #[serde(default)]
    pub macro_shadow_policy: String,
    pub only_missions: Option<Vec<String>>,
    pub only_recipes: Option<Vec<String>>,
    pub hardware: HardwareInfo,
    pub total_cases: usize,
    pub supported_cases: usize,
    pub unsupported_cases: usize,
    pub total_wall_ms: f64,
    pub global_peak_rss_mib: f64,
    pub total_cpu_core_ms: f64,
    pub total_cpu_core_hours: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicSweepEpisode {
    pub episode_idx: usize,
    pub seed: u64,
    pub outcome: String,
    pub completed: bool,
    pub final_progress: u32,
    pub max_progress: u32,
    pub quality: u32,
    pub max_quality: u32,
    pub hq_prob: f64,
    pub charges_cap: u8,
    pub charges_used: u8,
    pub steps: u16,
    pub action_steps: u16,
    pub buff_actions: u16,
    pub standard_live_sim_sec: f64,
    pub ideal_gcd_sim_sec: f64,
    pub gcd_overrun_sec: f64,
    #[serde(default)]
    pub gcd_overrun_subsequent_sec: f64,
    pub wall_ms: f64,
    pub prepare_wall_ms: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reported_prepare_wall_ms: Option<f64>,
    pub illegal_attempts: u32,
    pub timeouts: u32,
    pub max_steps_hit: bool,
    pub macro_skipped: usize,
    pub macro_skipped_duty_actions: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicSweepCaseResult {
    pub case_key: String,
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub recipe_id: u32,
    pub recipe_key: String,
    pub role: RecipeRole,
    pub crafter_profile: String,
    pub splendorous_good_bonus: bool,
    pub init_quality: u32,
    pub duty_action: MissionDutyActionKind,
    pub charge_cap: u8,
    pub max_progress: u32,
    pub max_quality: u32,
    pub required_quality: u32,
    pub grade_thresholds: [u32; 3],
    pub supported: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unsupported_reason: Option<String>,
    pub episodes_run: usize,
    pub completion_rate: f64,
    pub max_quality_rate: f64,
    pub mean_quality_ratio: f64,
    pub mean_charges_used: f64,
    pub mean_standard_live_sim_sec: f64,
    pub mean_ideal_gcd_sim_sec: f64,
    pub mean_gcd_overrun_sec: f64,
    pub mean_wall_ms: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub macro_solve_wall_ms: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub macro_actions: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mm_idle_exhausted_episodes: Option<u32>,
    pub illegal_count: u32,
    pub timeout_count: u32,
    pub max_steps_hits: u32,
    #[serde(default)]
    pub illegal_events: Vec<IllegalActionEvent>,
    pub peak_rss_mib: f64,
    pub cpu_core_ms: f64,
    pub cpu_pct: f64,
    pub max_threads: u32,
    pub episodes: Vec<CosmicSweepEpisode>,
}

/// Planned single-craft sweep job derived from `cosmic_missions_7x.json`.
#[derive(Debug, Clone)]
pub struct PlannedSweepCase {
    pub case_key: String,
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub resolved_profile_key: String,
    pub splendorous_good_bonus: bool,
    pub duty_action: MissionDutyActionKind,
    pub init_quality: u32,
    pub charge_cap: u8,
    pub recipe: ResolvedMissionRecipe,
}

/// Derive the sweep charge cap upper bound `C_max` for a mission.
///
/// - Standard missions (`FixedChain`, `FixedMulti`, `LimitedMultiScore`): `total_charges`.
/// - 3-stage timed missions (`ScoreTimed3Stage`): capped at practical single-craft upper bound
///   (`MaterialMiracle`: `min(total_pool, 4)` since each MM lasts 10 steps;
///   `StellarSteadyHand`: `min(total_pool, 6)` since each SSH lasts 3 steps).
pub fn sweep_max_charges_for_mission(m: &MissionEntry) -> u8 {
    let total_pool = m
        .stages
        .iter()
        .fold(m.duty_action.total_charges, |acc, s| {
            acc.saturating_add(s.recover_charges)
        });
    match m.mission_type {
        MissionType::ScoreTimed3Stage => match m.duty_action.action {
            MissionDutyActionKind::MaterialMiracle => total_pool.min(4),
            MissionDutyActionKind::StellarSteadyHand => total_pool.min(6),
        },
        _ => m.duty_action.total_charges,
    }
}

/// Canonical string key for a `(recipe_id, profile_key, init_quality, duty_action, charge_cap)` sweep case.
pub fn format_sweep_case_key(
    recipe_id: u32,
    profile_key: &str,
    init_quality: u32,
    duty_action: MissionDutyActionKind,
    charge_cap: u8,
) -> String {
    format!(
        "r{recipe_id}__{profile_key}__iq{init_quality}__{}_c{charge_cap}",
        duty_action.as_str()
    )
}

/// Derive all deduplicated `(recipe_id, init_quality, duty_action, charge_cap)` sweep cases
/// from a cosmic mission dataset for a given profile and optional mission/recipe filters.
pub fn derive_sweep_cases(
    ds: &MissionDatasetFile,
    opts: &MissionResolutionOptions,
    only_missions: Option<&[String]>,
    only_recipes: Option<&[String]>,
) -> Result<Vec<PlannedSweepCase>> {
    let mut planned = Vec::new();
    let mut seen_keys: HashSet<String> = HashSet::new();

    for m in &ds.missions {
        if let Some(filter) = only_missions {
            let unit_tag = format!("U{}", m.mission_id);
            let matched = filter.iter().any(|f| {
                f == &m.id || f.eq_ignore_ascii_case(&unit_tag) || f == &m.mission_id.to_string()
            });
            if !matched {
                continue;
            }
        }

        let resolved: ResolvedMission = ds.resolve_mission(m, opts)?;
        let c_max = sweep_max_charges_for_mission(m);

        for recipe in &resolved.recipes {
            if let Some(rfilter) = only_recipes {
                let rid_str = recipe.recipe_spec.recipe_id.to_string();
                let matched = rfilter
                    .iter()
                    .any(|f| f == &recipe.recipe_spec.id || f == &rid_str);
                if !matched {
                    continue;
                }
            }

            // Initial quality variants: always include recipe's default initial_quality (0 in EXD).
            // All 4 sequential chains in cosmic_missions_7x.json have MaterialQualityFactor=0 and
            // can_hq=false intermediates (verified from EXD), so init_quality=0 is exact.
            let init_qualities = vec![recipe.recipe_spec.initial_quality];

            for init_q in init_qualities {
                for c in 0..=c_max {
                    let key = format_sweep_case_key(
                        recipe.recipe_spec.recipe_id,
                        &resolved.resolved_profile_key,
                        init_q,
                        m.duty_action.action,
                        c,
                    );
                    if !seen_keys.insert(key.clone()) {
                        continue;
                    }
                    planned.push(PlannedSweepCase {
                        case_key: key,
                        mission_id: m.id.clone(),
                        mission_unit_id: m.mission_id,
                        resolved_profile_key: resolved.resolved_profile_key.clone(),
                        splendorous_good_bonus: resolved.splendorous_good_bonus,
                        duty_action: m.duty_action.action,
                        init_quality: init_q,
                        charge_cap: c,
                        recipe: recipe.clone(),
                    });
                }
            }
        }
    }

    Ok(planned)
}

/// Derive domain-separated (env_seed, solver_seed) for a sweep episode.
/// Uses paired common random numbers across charge caps `c` for the same `(recipe_id, init_quality, ep_idx)`.
pub fn derive_sweep_episode_seeds(
    env_salt: u64,
    dataset_ep_seed: u64,
    recipe_id: u32,
    init_quality: u32,
    ep_idx: usize,
) -> (u64, u64) {
    let derive = |domain: &[u8]| -> u64 {
        let mut buf = Vec::with_capacity(domain.len() + 32);
        buf.extend_from_slice(domain);
        buf.extend_from_slice(&env_salt.to_le_bytes());
        buf.extend_from_slice(&dataset_ep_seed.to_le_bytes());
        buf.extend_from_slice(&recipe_id.to_le_bytes());
        buf.extend_from_slice(&init_quality.to_le_bytes());
        buf.extend_from_slice(&(ep_idx as u64).to_le_bytes());
        let digest = sha256(&buf);
        u64::from_le_bytes([
            digest[0], digest[1], digest[2], digest[3], digest[4], digest[5], digest[6], digest[7],
        ])
    };
    (
        derive(SWEEP_ENV_SEED_DOMAIN),
        derive(SWEEP_SOLVER_SEED_DOMAIN),
    )
}

/// Run Cosmic Exploration Pass 1: single-craft `(recipe_id, init_quality, c)` sweep across all
/// missions in `dataset/cosmic_missions_7x.json`.
pub fn run_cosmic_sweep(cfg: &CosmicSweepConfig) -> Result<CosmicSweepReport> {
    run_cosmic_sweep_with_meta(cfg, None)
}

/// Run Cosmic Exploration Pass 1 with optional `--reused-macro-meta` metadata for zero-cold-start
/// 100%-hit macro replay.
pub fn run_cosmic_sweep_with_meta(
    cfg: &CosmicSweepConfig,
    reused_macro_meta: Option<&Path>,
) -> Result<CosmicSweepReport> {
    let ds = MissionDatasetFile::load(&cfg.mission_dataset_path)?;
    let mut persistent_client: Option<SolverClient> = None;
    let res = run_cosmic_sweep_with_persistent_client_and_meta(
        cfg,
        &ds,
        &mut persistent_client,
        false,
        reused_macro_meta,
    );
    if let Some(c) = persistent_client.take() {
        c.shutdown();
    }
    res
}

/// Core Cosmic Pass 1 sweep evaluator that can reuse a caller-owned `SolverClient` across tasks
/// (used by `--mode worker-loop` with `/proc/<pid>/clear_refs = 5` HWM reset).
pub fn run_cosmic_sweep_with_persistent_client(
    cfg: &CosmicSweepConfig,
    ds: &MissionDatasetFile,
    persistent_client: &mut Option<SolverClient>,
    use_hwm_reset: bool,
) -> Result<CosmicSweepReport> {
    run_cosmic_sweep_with_persistent_client_and_meta(
        cfg,
        ds,
        persistent_client,
        use_hwm_reset,
        None,
    )
}

/// Core Cosmic Pass 1 sweep evaluator with optional `--reused-macro-meta` metadata.
pub fn run_cosmic_sweep_with_persistent_client_and_meta(
    cfg: &CosmicSweepConfig,
    ds: &MissionDatasetFile,
    persistent_client: &mut Option<SolverClient>,
    use_hwm_reset: bool,
    reused_macro_meta: Option<&Path>,
) -> Result<CosmicSweepReport> {
    let total_t0 = Instant::now();

    let res_opts = MissionResolutionOptions {
        profile: cfg.profile.clone(),
        max_steps: cfg.max_steps,
        force_specialist: cfg.force_specialist,
        condition_model_override: cfg.condition_model_override.clone(),
        orb_model_override: cfg.orb_model_override,
        timing_model: TimingModelKind::StandardLive,
    };

    let planned = derive_sweep_cases(
        ds,
        &res_opts,
        cfg.only_missions.as_deref(),
        cfg.only_recipes.as_deref(),
    )?;
    let mut planned = planned;
    if let Some(ref case_filter) = cfg.only_cases {
        let wanted: HashSet<&str> = case_filter.iter().map(String::as_str).collect();
        planned.retain(|p| wanted.contains(p.case_key.as_str()));
    }
    if planned.is_empty() {
        return Err(anyhow!("no cosmic sweep cases matched the selection"));
    }

    let std_timing = ds.resolve_timing(TimingModelKind::StandardLive);
    let ideal_timing = ds.resolve_timing(TimingModelKind::IdealGcd);

    let (env_salt, env_salt_mode) = if cfg.random_env_salt {
        (generate_random_env_salt(), "random_os_entropy".to_string())
    } else if let Some(s) = cfg.env_salt {
        (s, "custom_cli_salt".to_string())
    } else {
        (DEFAULT_ENV_SALT, "default_public_salt".to_string())
    };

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

    let (reused_macros, reused_meta_hello) = match &cfg.reuse_macro_from {
        Some(path) => load_reused_macro_file(path, reused_macro_meta)?,
        None => (HashMap::new(), None),
    };

    let all_cases_reused = !reused_macros.is_empty()
        && planned
            .iter()
            .all(|c| reused_macros.contains_key(&c.case_key));

    // Initial hello probe:
    // - If 100% of planned cases hit `--reuse-macro-from`, skip `SolverClient::spawn_and_hello`
    //   completely (zero cold-start overhead!) using `--reused-macro-meta` / embedded hello or a
    //   synthesized Macro HelloResp.
    // - Otherwise reuse live persistent client if present, or spawn once.
    let hello_info = if all_cases_reused {
        let mut h = reused_meta_hello.unwrap_or_else(|| {
            synthetic_reused_macro_hello(&cfg.solver_id, &cfg.solver_label)
        });
        h.mode = SolverMode::Macro;
        h
    } else if let Some(ref c) = *persistent_client {
        c.hello.clone()
    } else {
        let initial_client = SolverClient::spawn_and_hello(&solver_cfg)?;
        let h = initial_client.hello.clone();
        if cfg.isolate_per_case {
            initial_client.shutdown();
        } else {
            *persistent_client = Some(initial_client);
        }
        h
    };
    let solver_mode = hello_info.mode;
    let solver_caps = hello_info.capabilities.clone();

    let mut case_results: Vec<CosmicSweepCaseResult> = Vec::with_capacity(planned.len());
    let mut next_req_id: u64 = 100;
    let mut global_peak_rss_mib = 0.0f64;
    let mut total_cpu_core_ms = 0.0f64;

    for case in &planned {
        let reused_entry = if solver_mode == SolverMode::Macro {
            reused_macros.get(&case.case_key)
        } else {
            None
        };
        if let Some(entry) = reused_entry {
            let mut res = replay_reused_macro_case(
                case,
                entry,
                ds,
                &std_timing,
                &ideal_timing,
                cfg,
                env_salt,
            );
            if let Some(rss) = entry.peak_rss_mib {
                res.peak_rss_mib = rss;
                global_peak_rss_mib = global_peak_rss_mib.max(rss);
            }
            case_results.push(res);
            continue;
        }

        let mut isolated_client: Option<SolverClient> = None;
        let cold_start = Instant::now();
        let client_slot: &mut Option<SolverClient> = if cfg.isolate_per_case {
            match SolverClient::spawn_and_hello(&solver_cfg) {
                Ok(c) => {
                    isolated_client = Some(c);
                }
                Err(err) => {
                    case_results.push(failed_sweep_case_all_episodes(
                        case,
                        ds,
                        cfg,
                        "spawn_failed",
                        &format!("spawn_failed: {err}"),
                    ));
                    continue;
                }
            }
            &mut isolated_client
        } else {
            if persistent_client.is_none() {
                match SolverClient::spawn_and_hello(&solver_cfg) {
                    Ok(c) => *persistent_client = Some(c),
                    Err(err) => {
                        case_results.push(failed_sweep_case_all_episodes(
                            case,
                            ds,
                            cfg,
                            "spawn_failed",
                            &format!("spawn_failed: {err}"),
                        ));
                        continue;
                    }
                }
            }
            persistent_client
        };

        let active_pid = client_slot.as_ref().map(|c| c.pid()).unwrap_or(0);
        let monitor = if cfg.isolate_per_case {
            ProcWindowMonitor::start_at(active_pid, cfg.sample_interval_ms, true, cold_start)
        } else if use_hwm_reset {
            ProcWindowMonitor::start_reused_with_hwm_reset(active_pid, cfg.sample_interval_ms)
        } else {
            ProcWindowMonitor::start(active_pid, cfg.sample_interval_ms, false)
        };

        let mut res = eval_sweep_case(
            client_slot,
            &solver_cfg,
            solver_mode,
            &monitor,
            case,
            ds,
            &std_timing,
            &ideal_timing,
            cfg,
            env_salt,
            &mut next_req_id,
        );

        let stats: WindowResourceStats = monitor.finish();
        res.peak_rss_mib = stats.peak_rss_mib;
        res.cpu_core_ms = stats.cpu_core_ms;
        res.cpu_pct = stats.cpu_pct;
        res.max_threads = stats.max_threads;
        global_peak_rss_mib = global_peak_rss_mib
            .max(stats.global_hwm_mib)
            .max(stats.peak_rss_mib);
        total_cpu_core_ms += stats.cpu_core_ms;

        if cfg.isolate_per_case
            && let Some(c) = isolated_client.take()
        {
            c.shutdown();
        }

        case_results.push(res);
    }

    let total_wall_ms = total_t0.elapsed().as_secs_f64() * 1000.0;
    let supported_cases = case_results.iter().filter(|c| c.supported).count();
    let unsupported_cases = case_results.len().saturating_sub(supported_cases);

    let meta = CosmicSweepMeta {
        schema_version: "cosmic_sweep_v1".to_string(),
        generated_at_utc: Utc::now().to_rfc3339(),
        solver_id: cfg.solver_id.clone(),
        solver_label: cfg.solver_label.clone(),
        solver_name: hello_info.solver_name,
        solver_mode,
        solver_device: hello_info.device,
        solver_version: hello_info.version,
        solver_capabilities: solver_caps,
        solver_cmd: cfg.solver_cmd.clone(),
        mission_dataset_path: cfg.mission_dataset_path.display().to_string(),
        profile: cfg.profile.clone(),
        episodes_per_case: cfg.episodes,
        max_steps: usize::from(cfg.max_steps),
        seed_isolation: SEED_ISOLATION_SCHEME.to_string(),
        seed_domain_env: String::from_utf8_lossy(SWEEP_ENV_SEED_DOMAIN).to_string(),
        seed_domain_solver: String::from_utf8_lossy(SWEEP_SOLVER_SEED_DOMAIN).to_string(),
        env_salt_mode,
        orb_model_override: cfg.orb_model_override,
        budget_ms: cfg.budget_ms,
        macro_budget_ms: cfg.macro_budget_ms,
        threads: cfg.threads,
        isolate_per_case: cfg.isolate_per_case,
        force_specialist: cfg.force_specialist,
        condition_model_override: cfg.condition_model_override.clone(),
        macro_shadow_policy: "subsequent_uncached_solve_overrun".to_string(),
        only_missions: cfg.only_missions.clone(),
        only_recipes: cfg.only_recipes.clone(),
        hardware: HardwareInfo::collect(),
        total_cases: case_results.len(),
        supported_cases,
        unsupported_cases,
        total_wall_ms,
        global_peak_rss_mib,
        total_cpu_core_ms,
        total_cpu_core_hours: total_cpu_core_ms / 3_600_000.0,
    };

    Ok(CosmicSweepReport {
        meta,
        cases: case_results,
    })
}

fn respawn_kill(client_slot: &mut Option<SolverClient>, monitor: &ProcWindowMonitor) {
    monitor.retire_current_process();
    if let Some(mut c) = client_slot.take() {
        c.kill_tree();
    }
}

fn charges_spent(duty_action: MissionDutyActionKind, cap: u8, state: &SimState) -> u8 {
    match duty_action {
        MissionDutyActionKind::StellarSteadyHand => cap.saturating_sub(state.steady_hand_charges),
        MissionDutyActionKind::MaterialMiracle => {
            cap.saturating_sub(state.material_miracle_charges)
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn eval_sweep_case(
    client_slot: &mut Option<SolverClient>,
    solver_cfg: &SolverConfig,
    solver_mode: SolverMode,
    monitor: &ProcWindowMonitor,
    case: &PlannedSweepCase,
    ds: &MissionDatasetFile,
    std_timing: &crate::mission::TimingModelSpec,
    ideal_timing: &crate::mission::TimingModelSpec,
    cfg: &CosmicSweepConfig,
    env_salt: u64,
    next_req_id: &mut u64,
) -> CosmicSweepCaseResult {
    let mut recipe_spec = case.recipe.recipe_spec.clone();
    recipe_spec.initial_quality = case.init_quality;
    match case.duty_action {
        MissionDutyActionKind::StellarSteadyHand => {
            recipe_spec.stellar_steady_hand_charges = case.charge_cap;
            recipe_spec.material_miracle_charges = 0;
        }
        MissionDutyActionKind::MaterialMiracle => {
            recipe_spec.stellar_steady_hand_charges = 0;
            recipe_spec.material_miracle_charges = case.charge_cap;
        }
    }

    let mut proto_case = case.recipe.protocol_case.clone();
    proto_case.recipe.initial_quality = case.init_quality;
    proto_case.recipe.stellar_steady_hand_charges = recipe_spec.stellar_steady_hand_charges;
    proto_case.recipe.material_miracle_charges = recipe_spec.material_miracle_charges;

    let ep_ds_seed = |ep: usize| -> u64 {
        derive_mission_base_seed(
            ds.seed_protocol.master_seed,
            &ds.seed_protocol.episode_seeds,
            case.recipe.recipe_spec.recipe_id,
            &case.recipe.recipe_spec.id,
            ep,
        )
    };

    let mut episodes: Vec<CosmicSweepEpisode> = Vec::with_capacity(cfg.episodes);
    let mut illegal_events: Vec<IllegalActionEvent> = Vec::new();
    let mut macro_solve_wall_ms: Option<f64> = None;
    let mut macro_actions_out: Option<Vec<String>> = None;
    let mut mm_idle_exhausted_episodes: Option<u32> = None;

    let std_overhead_sec = std_timing.craft_overhead_ms() as f64 / 1000.0;

    match solver_mode {
        SolverMode::Macro => {
            if client_slot.is_none() {
                match SolverClient::spawn_and_hello(solver_cfg) {
                    Ok(c) => {
                        monitor.set_root_pid(c.pid());
                        *client_slot = Some(c);
                    }
                    Err(err) => {
                        return failed_sweep_case_all_episodes(
                            case,
                            ds,
                            cfg,
                            "respawn_failed",
                            &format!("respawn_failed: {err}"),
                        );
                    }
                }
            }
            let req_id = *next_req_id;
            *next_req_id += 1;
            let timeout_ms = cfg
                .macro_budget_ms
                .saturating_add(cfg.macro_timeout_grace_ms);
            let t0 = Instant::now();
            let rpc_res = client_slot.as_mut().unwrap().solve_macro(
                req_id,
                &proto_case,
                cfg.macro_budget_ms,
                timeout_ms,
            );
            let solve_wall_ms = t0.elapsed().as_secs_f64() * 1000.0;
            let macro_subseq_overrun_sec = ((solve_wall_ms / 1000.0) - std_overhead_sec).max(0.0);
            macro_solve_wall_ms = Some(solve_wall_ms);

            let mut macro_error_outcome: &'static str = "protocol_error";
            let parsed_actions: Option<Vec<Action>> = match rpc_res {
                Ok(resp) => {
                    if !resp.ok {
                        macro_error_outcome = "adapter_error";
                        push_sweep_illegal(
                            &mut illegal_events,
                            &case.mission_id,
                            0,
                            0,
                            "<solve_macro>",
                            "adapter_error",
                        );
                        None
                    } else if !resp.supported {
                        return unsupported_sweep_case(
                            case,
                            resp.reason
                                .unwrap_or_else(|| "unsupported_by_solver".to_string()),
                        );
                    } else {
                        let is_graceful_timeout = resp.actions.is_empty()
                            && (resp.truncated == Some(true)
                                || resp.timed_out == Some(true)
                                || resp.reason.as_deref() == Some("timeout"));
                        if is_graceful_timeout {
                            for ep in 0..cfg.episodes {
                                let ds_seed = ep_ds_seed(ep);
                                episodes.push(failed_sweep_episode(
                                    ep,
                                    ds_seed,
                                    &recipe_spec,
                                    case.charge_cap,
                                    if ep == 0 { solve_wall_ms } else { 0.0 },
                                    solve_wall_ms,
                                    None,
                                    macro_subseq_overrun_sec,
                                    false,
                                    true,
                                    "timeout",
                                ));
                            }
                            return aggregate_sweep_case(
                                case,
                                &recipe_spec,
                                episodes,
                                macro_solve_wall_ms,
                                None,
                                None,
                                illegal_events,
                            );
                        }
                        let mut acts = Vec::with_capacity(resp.actions.len());
                        let mut bad = None;
                        for name in &resp.actions {
                            match Action::from_str(name) {
                                Ok(a) => acts.push(a),
                                Err(_) => {
                                    bad = Some(name.clone());
                                    break;
                                }
                            }
                        }
                        if let Some(b) = bad {
                            macro_error_outcome = "unknown_action";
                            push_sweep_illegal(
                                &mut illegal_events,
                                &case.mission_id,
                                0,
                                0,
                                &b,
                                "unknown_action",
                            );
                            None
                        } else {
                            macro_actions_out = Some(resp.actions.clone());
                            Some(acts)
                        }
                    }
                }
                Err(RpcError::Timeout(_)) => {
                    respawn_kill(client_slot, monitor);
                    for ep in 0..cfg.episodes {
                        let ds_seed = ep_ds_seed(ep);
                        episodes.push(failed_sweep_episode(
                            ep,
                            ds_seed,
                            &recipe_spec,
                            case.charge_cap,
                            if ep == 0 { solve_wall_ms } else { 0.0 },
                            solve_wall_ms,
                            None,
                            macro_subseq_overrun_sec,
                            false,
                            true,
                            "timeout",
                        ));
                    }
                    return aggregate_sweep_case(
                        case,
                        &recipe_spec,
                        episodes,
                        macro_solve_wall_ms,
                        None,
                        None,
                        illegal_events,
                    );
                }
                Err(_) => {
                    respawn_kill(client_slot, monitor);
                    macro_error_outcome = "protocol_error";
                    push_sweep_illegal(
                        &mut illegal_events,
                        &case.mission_id,
                        0,
                        0,
                        "<solve_macro>",
                        "protocol_error",
                    );
                    None
                }
            };

            let Some(actions) = parsed_actions else {
                for ep in 0..cfg.episodes {
                    let ds_seed = ep_ds_seed(ep);
                    episodes.push(failed_sweep_episode(
                        ep,
                        ds_seed,
                        &recipe_spec,
                        case.charge_cap,
                        if ep == 0 { solve_wall_ms } else { 0.0 },
                        solve_wall_ms,
                        None,
                        macro_subseq_overrun_sec,
                        true,
                        false,
                        macro_error_outcome,
                    ));
                }
                return aggregate_sweep_case(
                    case,
                    &recipe_spec,
                    episodes,
                    macro_solve_wall_ms,
                    None,
                    None,
                    illegal_events,
                );
            };

            for ep in 0..cfg.episodes {
                let ds_seed = ep_ds_seed(ep);
                let (env_seed, _solver_seed) = derive_sweep_episode_seeds(
                    env_salt,
                    ds_seed,
                    recipe_spec.recipe_id,
                    case.init_quality,
                    ep,
                );
                let mut rng = EpisodeRng::from_seed(env_seed);
                let mut state = SimState::initial(&recipe_spec, &case.recipe.crafter_spec);
                let mut executed: u16 = 0;
                let mut buff_actions: u16 = 0;
                let mut action_steps: u16 = 0;
                let mut std_ms: u64 = 0;
                let mut ideal_ms: u64 = 0;
                let mut skipped: usize = 0;
                let mut skipped_duty: usize = 0;
                let mut max_steps_hit = false;

                for &act in &actions {
                    if state.is_terminal(&recipe_spec) {
                        break;
                    }
                    if state.step > cfg.max_steps || executed >= cfg.max_steps.saturating_mul(2) {
                        max_steps_hit = true;
                        break;
                    }
                    if !SimEngine::is_legal(&state, &recipe_spec, &case.recipe.crafter_spec, act) {
                        skipped += 1;
                        if matches!(act, Action::StellarSteadyHand | Action::MaterialMiracle) {
                            skipped_duty += 1;
                        }
                        continue;
                    }
                    std_ms = std_ms.saturating_add(std_timing.duration_ms_for_action(act));
                    ideal_ms = ideal_ms.saturating_add(ideal_timing.duration_ms_for_action(act));
                    if act.animation_seconds() == 2 {
                        buff_actions += 1;
                    } else {
                        action_steps += 1;
                    }
                    let out = SimEngine::step_stochastic(
                        &state,
                        &recipe_spec,
                        &case.recipe.crafter_spec,
                        act,
                        &mut rng,
                    )
                    .expect("action was verified legal");
                    state = out.next_state;
                    executed += 1;
                }

                let completed = state.is_completed(&recipe_spec)
                    && state.quality >= recipe_spec.required_quality;
                let hq_prob = if completed && case.recipe.item_eval_kind.uses_hq_roll() {
                    ff14_hq_prob(state.quality, recipe_spec.max_quality)
                } else {
                    0.0
                };
                let outcome = if max_steps_hit {
                    "max_steps"
                } else if completed {
                    "completed"
                } else if state.is_completed(&recipe_spec) {
                    "failed_min_quality"
                } else if state.is_broken(&recipe_spec) {
                    "failed"
                } else {
                    "incomplete"
                };

                episodes.push(CosmicSweepEpisode {
                    episode_idx: ep,
                    seed: ds_seed,
                    outcome: outcome.to_string(),
                    completed,
                    final_progress: state.progress,
                    max_progress: recipe_spec.max_progress,
                    quality: state.quality,
                    max_quality: recipe_spec.max_quality,
                    hq_prob,
                    charges_cap: case.charge_cap,
                    charges_used: charges_spent(case.duty_action, case.charge_cap, &state),
                    steps: executed,
                    action_steps,
                    buff_actions,
                    standard_live_sim_sec: std_ms as f64 / 1000.0,
                    ideal_gcd_sim_sec: ideal_ms as f64 / 1000.0,
                    gcd_overrun_sec: 0.0,
                    gcd_overrun_subsequent_sec: macro_subseq_overrun_sec,
                    wall_ms: if ep == 0 { solve_wall_ms } else { 0.0 },
                    prepare_wall_ms: solve_wall_ms,
                    reported_prepare_wall_ms: None,
                    illegal_attempts: 0,
                    timeouts: 0,
                    max_steps_hit,
                    macro_skipped: skipped,
                    macro_skipped_duty_actions: skipped_duty,
                });
            }
        }
        SolverMode::Step => {
            let mut consecutive_spawn_failures: u32 = 0;
            let mut consecutive_prepare_timeouts: u32 = 0;
            let step_timeout_ms = cfg.budget_ms.saturating_add(cfg.step_timeout_grace_ms);
            let track_mm_idle = case.duty_action == MissionDutyActionKind::MaterialMiracle;
            let mut mm_idle_count: u32 = 0;

            for ep in 0..cfg.episodes {
                let ds_seed = ep_ds_seed(ep);
                let (env_seed, solver_seed) = derive_sweep_episode_seeds(
                    env_salt,
                    ds_seed,
                    recipe_spec.recipe_id,
                    case.init_quality,
                    ep,
                );

                if client_slot.is_none() {
                    match SolverClient::spawn_and_hello(solver_cfg) {
                        Ok(c) => {
                            monitor.set_root_pid(c.pid());
                            *client_slot = Some(c);
                            consecutive_spawn_failures = 0;
                        }
                        Err(err) => {
                            consecutive_spawn_failures += 1;
                            push_sweep_illegal(
                                &mut illegal_events,
                                &case.mission_id,
                                ep,
                                0,
                                "<spawn>",
                                &format!("spawn_failed: {err}"),
                            );
                            if consecutive_spawn_failures >= 2 {
                                for rem_ep in ep..cfg.episodes {
                                    if track_mm_idle {
                                        mm_idle_count += 1;
                                    }
                                    episodes.push(failed_sweep_episode(
                                        rem_ep,
                                        ep_ds_seed(rem_ep),
                                        &recipe_spec,
                                        case.charge_cap,
                                        0.0,
                                        0.0,
                                        None,
                                        0.0,
                                        true,
                                        false,
                                        "spawn_circuit_breaker",
                                    ));
                                }
                                break;
                            }
                            if track_mm_idle {
                                mm_idle_count += 1;
                            }
                            episodes.push(failed_sweep_episode(
                                ep,
                                ds_seed,
                                &recipe_spec,
                                case.charge_cap,
                                0.0,
                                0.0,
                                None,
                                0.0,
                                true,
                                false,
                                "spawn_failed",
                            ));
                            continue;
                        }
                    }
                }

                let ep_id = format!("{}#ep{ep}", case.case_key);
                let ep_t0 = Instant::now();
                let start_req_id = *next_req_id;
                *next_req_id += 1;
                let start_t0 = Instant::now();
                let start_res = client_slot.as_mut().unwrap().episode_start(
                    start_req_id,
                    &ep_id,
                    &proto_case,
                    solver_seed,
                    cfg.prepare_timeout_ms,
                );
                let start_wall_ms = start_t0.elapsed().as_secs_f64() * 1000.0;
                let start_wall_sec = start_wall_ms / 1000.0;
                let start_subseq_overrun_sec = (start_wall_sec - std_overhead_sec).max(0.0);

                let (prepare_wall_ms, reported_prepare_wall_ms) = match start_res {
                    Ok(resp) if !resp.ok => {
                        consecutive_prepare_timeouts = 0;
                        respawn_kill(client_slot, monitor);
                        push_sweep_illegal(
                            &mut illegal_events,
                            &case.mission_id,
                            ep,
                            0,
                            "<episode_start>",
                            "episode_start_error",
                        );
                        if track_mm_idle {
                            mm_idle_count += 1;
                        }
                        episodes.push(failed_sweep_episode(
                            ep,
                            ds_seed,
                            &recipe_spec,
                            case.charge_cap,
                            ep_t0.elapsed().as_secs_f64() * 1000.0,
                            start_wall_ms,
                            resp.prepare_wall_ms,
                            start_subseq_overrun_sec,
                            true,
                            false,
                            "episode_start_error",
                        ));
                        continue;
                    }
                    Ok(resp) if !resp.supported => {
                        return unsupported_sweep_case(
                            case,
                            resp.reason
                                .unwrap_or_else(|| "unsupported_by_solver".to_string()),
                        );
                    }
                    Ok(resp) => {
                        consecutive_prepare_timeouts = 0;
                        (start_wall_ms, resp.prepare_wall_ms)
                    }
                    Err(RpcError::Timeout(_)) => {
                        consecutive_prepare_timeouts += 1;
                        respawn_kill(client_slot, monitor);
                        if track_mm_idle {
                            mm_idle_count += 1;
                        }
                        episodes.push(failed_sweep_episode(
                            ep,
                            ds_seed,
                            &recipe_spec,
                            case.charge_cap,
                            ep_t0.elapsed().as_secs_f64() * 1000.0,
                            start_wall_ms,
                            None,
                            start_subseq_overrun_sec,
                            false,
                            true,
                            "prepare_timeout",
                        ));
                        if consecutive_prepare_timeouts >= 2 {
                            for rem_ep in (ep + 1)..cfg.episodes {
                                if track_mm_idle {
                                    mm_idle_count += 1;
                                }
                                episodes.push(failed_sweep_episode(
                                    rem_ep,
                                    ep_ds_seed(rem_ep),
                                    &recipe_spec,
                                    case.charge_cap,
                                    0.0,
                                    start_wall_ms,
                                    None,
                                    start_subseq_overrun_sec,
                                    false,
                                    true,
                                    "prepare_timeout",
                                ));
                            }
                            break;
                        }
                        continue;
                    }
                    Err(_) => {
                        consecutive_prepare_timeouts = 0;
                        respawn_kill(client_slot, monitor);
                        push_sweep_illegal(
                            &mut illegal_events,
                            &case.mission_id,
                            ep,
                            0,
                            "<episode_start>",
                            "protocol_error",
                        );
                        if track_mm_idle {
                            mm_idle_count += 1;
                        }
                        episodes.push(failed_sweep_episode(
                            ep,
                            ds_seed,
                            &recipe_spec,
                            case.charge_cap,
                            ep_t0.elapsed().as_secs_f64() * 1000.0,
                            start_wall_ms,
                            None,
                            start_subseq_overrun_sec,
                            true,
                            false,
                            "protocol_error",
                        ));
                        continue;
                    }
                };

                let mut rng = EpisodeRng::from_seed(env_seed);
                let mut state = SimState::initial(&recipe_spec, &case.recipe.crafter_spec);
                let mut executed: u16 = 0;
                let mut buff_actions: u16 = 0;
                let mut action_steps: u16 = 0;
                let mut std_ms: u64 = 0;
                let mut ideal_ms: u64 = 0;
                let mut gcd_overrun_sec = 0.0f64;
                let mut prev_window_sec = std_overhead_sec;
                let mut gcd_overrun_subsequent_sec = start_subseq_overrun_sec;
                let mut prev_window_subseq_sec = (std_overhead_sec - start_wall_sec).max(0.0);
                let mut illegal_attempts: u32 = 0;
                let mut timeouts: u32 = 0;
                let mut max_steps_hit = false;
                let mut skip_episode_end = false;
                let mut outcome_str = "incomplete";
                let mut saw_mm_idle_exhausted = false;

                while !state.is_terminal(&recipe_spec) {
                    if track_mm_idle
                        && state.material_miracle_left == 0
                        && state.material_miracle_charges == 0
                    {
                        saw_mm_idle_exhausted = true;
                    }
                    if state.step > cfg.max_steps || executed >= cfg.max_steps.saturating_mul(2) {
                        max_steps_hit = true;
                        outcome_str = "max_steps";
                        break;
                    }
                    let legal =
                        SimEngine::legal_actions(&state, &recipe_spec, &case.recipe.crafter_spec);
                    if legal.is_empty() {
                        outcome_str = "no_legal_actions";
                        break;
                    }

                    let s_req_id = *next_req_id;
                    *next_req_id += 1;
                    let step_req = StepReq::new(s_req_id, &ep_id, cfg.budget_ms, &state, &legal);
                    let step_t0 = Instant::now();
                    let step_res = client_slot
                        .as_mut()
                        .unwrap()
                        .step(&step_req, step_timeout_ms);
                    let step_wall_sec = step_t0.elapsed().as_secs_f64();

                    match step_res {
                        Ok(resp) => {
                            if !resp.ok {
                                illegal_attempts += 1;
                                outcome_str = "illegal_action";
                                push_sweep_illegal(
                                    &mut illegal_events,
                                    &case.mission_id,
                                    ep,
                                    state.step,
                                    resp.action.as_deref().unwrap_or("<none>"),
                                    "adapter_error",
                                );
                                break;
                            }
                            let Some(act_name) = resp.action.as_deref() else {
                                let is_graceful_timeout = resp.timed_out == Some(true)
                                    || resp.truncated == Some(true)
                                    || matches!(
                                        resp.solver_status.as_deref(),
                                        Some("TimedOut") | Some("timed_out") | Some("Timeout")
                                    )
                                    || resp.reason.as_deref() == Some("timeout");
                                let is_no_action = matches!(
                                    resp.reason.as_deref(),
                                    Some("no_action") | Some("no_solution")
                                );
                                if is_graceful_timeout {
                                    timeouts += 1;
                                    outcome_str = "timeout";
                                } else if is_no_action {
                                    outcome_str = "no_action";
                                } else {
                                    illegal_attempts += 1;
                                    outcome_str = "illegal_action";
                                    push_sweep_illegal(
                                        &mut illegal_events,
                                        &case.mission_id,
                                        ep,
                                        state.step,
                                        "<null>",
                                        "missing_action",
                                    );
                                }
                                break;
                            };

                            let Ok(act) = Action::from_str(act_name) else {
                                illegal_attempts += 1;
                                outcome_str = "illegal_action";
                                push_sweep_illegal(
                                    &mut illegal_events,
                                    &case.mission_id,
                                    ep,
                                    state.step,
                                    act_name,
                                    "unknown_action",
                                );
                                break;
                            };

                            if !SimEngine::is_legal(
                                &state,
                                &recipe_spec,
                                &case.recipe.crafter_spec,
                                act,
                            ) {
                                illegal_attempts += 1;
                                outcome_str = "illegal_action";
                                push_sweep_illegal(
                                    &mut illegal_events,
                                    &case.mission_id,
                                    ep,
                                    state.step,
                                    act_name,
                                    "action_not_legal",
                                );
                                break;
                            }

                            let act_std_ms = std_timing.duration_ms_for_action(act);
                            let act_ideal_ms = ideal_timing.duration_ms_for_action(act);
                            let act_std_sec = act_std_ms as f64 / 1000.0;
                            gcd_overrun_sec += (step_wall_sec - prev_window_sec).max(0.0);
                            prev_window_sec = act_std_sec;
                            gcd_overrun_subsequent_sec +=
                                (step_wall_sec - prev_window_subseq_sec).max(0.0);
                            prev_window_subseq_sec = act_std_sec;
                            std_ms = std_ms.saturating_add(act_std_ms);
                            ideal_ms = ideal_ms.saturating_add(act_ideal_ms);

                            if act.animation_seconds() == 2 {
                                buff_actions += 1;
                            } else {
                                action_steps += 1;
                            }

                            let out = SimEngine::step_stochastic(
                                &state,
                                &recipe_spec,
                                &case.recipe.crafter_spec,
                                act,
                                &mut rng,
                            )
                            .expect("action was verified legal");
                            state = out.next_state;
                            executed += 1;
                        }
                        Err(RpcError::Timeout(_)) => {
                            timeouts += 1;
                            outcome_str = "timeout";
                            skip_episode_end = true;
                            respawn_kill(client_slot, monitor);
                            break;
                        }
                        Err(_) => {
                            illegal_attempts += 1;
                            outcome_str = "protocol_error";
                            skip_episode_end = true;
                            push_sweep_illegal(
                                &mut illegal_events,
                                &case.mission_id,
                                ep,
                                state.step,
                                "<rpc>",
                                "protocol_error",
                            );
                            respawn_kill(client_slot, monitor);
                            break;
                        }
                    }
                }

                let completed = state.is_completed(&recipe_spec)
                    && state.quality >= recipe_spec.required_quality;
                let hq_prob = if completed && case.recipe.item_eval_kind.uses_hq_roll() {
                    ff14_hq_prob(state.quality, recipe_spec.max_quality)
                } else {
                    0.0
                };
                if outcome_str == "incomplete" {
                    if completed {
                        outcome_str = "completed";
                    } else if state.is_completed(&recipe_spec) {
                        outcome_str = "failed_min_quality";
                    } else if state.is_broken(&recipe_spec) {
                        outcome_str = "failed";
                    }
                }

                if !skip_episode_end
                    && let Some(c) = client_slot.as_mut()
                {
                    let end_req_id = *next_req_id;
                    *next_req_id += 1;
                    if c.episode_end(
                        end_req_id,
                        &ep_id,
                        outcome_str,
                        state.progress,
                        state.quality,
                        5000,
                    )
                    .is_err()
                    {
                        respawn_kill(client_slot, monitor);
                    }
                }

                if track_mm_idle && (saw_mm_idle_exhausted || illegal_attempts > 0 || timeouts > 0) {
                    mm_idle_count += 1;
                }

                episodes.push(CosmicSweepEpisode {
                    episode_idx: ep,
                    seed: ds_seed,
                    outcome: outcome_str.to_string(),
                    completed,
                    final_progress: state.progress,
                    max_progress: recipe_spec.max_progress,
                    quality: state.quality,
                    max_quality: recipe_spec.max_quality,
                    hq_prob,
                    charges_cap: case.charge_cap,
                    charges_used: charges_spent(case.duty_action, case.charge_cap, &state),
                    steps: executed,
                    action_steps,
                    buff_actions,
                    standard_live_sim_sec: std_ms as f64 / 1000.0,
                    ideal_gcd_sim_sec: ideal_ms as f64 / 1000.0,
                    gcd_overrun_sec,
                    gcd_overrun_subsequent_sec,
                    wall_ms: ep_t0.elapsed().as_secs_f64() * 1000.0,
                    prepare_wall_ms,
                    reported_prepare_wall_ms,
                    illegal_attempts,
                    timeouts,
                    max_steps_hit,
                    macro_skipped: 0,
                    macro_skipped_duty_actions: 0,
                });
            }
            if track_mm_idle {
                mm_idle_exhausted_episodes = Some(mm_idle_count);
            }
        }
    }

    aggregate_sweep_case(
        case,
        &recipe_spec,
        episodes,
        macro_solve_wall_ms,
        macro_actions_out,
        mm_idle_exhausted_episodes,
        illegal_events,
    )
}

#[allow(clippy::too_many_arguments)]
fn replay_reused_macro_case(
    case: &PlannedSweepCase,
    entry: &ReusedMacroEntry,
    ds: &MissionDatasetFile,
    std_timing: &crate::mission::TimingModelSpec,
    ideal_timing: &crate::mission::TimingModelSpec,
    cfg: &CosmicSweepConfig,
    env_salt: u64,
) -> CosmicSweepCaseResult {
    if !entry.supported {
        return unsupported_sweep_case(
            case,
            entry
                .unsupported_reason
                .clone()
                .unwrap_or_else(|| "unsupported_by_solver".to_string()),
        );
    }

    let mut recipe_spec = case.recipe.recipe_spec.clone();
    recipe_spec.initial_quality = case.init_quality;
    match case.duty_action {
        MissionDutyActionKind::StellarSteadyHand => {
            recipe_spec.stellar_steady_hand_charges = case.charge_cap;
            recipe_spec.material_miracle_charges = 0;
        }
        MissionDutyActionKind::MaterialMiracle => {
            recipe_spec.stellar_steady_hand_charges = 0;
            recipe_spec.material_miracle_charges = case.charge_cap;
        }
    }

    let ep_ds_seed = |ep: usize| -> u64 {
        derive_mission_base_seed(
            ds.seed_protocol.master_seed,
            &ds.seed_protocol.episode_seeds,
            case.recipe.recipe_spec.recipe_id,
            &case.recipe.recipe_spec.id,
            ep,
        )
    };

    let std_overhead_sec = std_timing.craft_overhead_ms() as f64 / 1000.0;
    let solve_wall_ms = entry.solve_wall_ms.unwrap_or(0.0);
    let macro_subseq_overrun_sec = ((solve_wall_ms / 1000.0) - std_overhead_sec).max(0.0);
    let macro_solve_wall_ms = entry.solve_wall_ms;
    let mut episodes: Vec<CosmicSweepEpisode> = Vec::with_capacity(cfg.episodes);
    let mut illegal_events: Vec<IllegalActionEvent> = Vec::new();

    let is_graceful_timeout = entry.actions.is_empty()
        && (entry.truncated == Some(true)
            || entry.timed_out == Some(true)
            || entry.reason.as_deref() == Some("timeout"));
    if is_graceful_timeout {
        for ep in 0..cfg.episodes {
            let ds_seed = ep_ds_seed(ep);
            episodes.push(failed_sweep_episode(
                ep,
                ds_seed,
                &recipe_spec,
                case.charge_cap,
                if ep == 0 { solve_wall_ms } else { 0.0 },
                solve_wall_ms,
                None,
                macro_subseq_overrun_sec,
                false,
                true,
                "timeout",
            ));
        }
        return aggregate_sweep_case(
            case,
            &recipe_spec,
            episodes,
            macro_solve_wall_ms,
            None,
            None,
            illegal_events,
        );
    }

    let mut actions = Vec::with_capacity(entry.actions.len());
    for name in &entry.actions {
        match Action::from_str(name) {
            Ok(a) => actions.push(a),
            Err(_) => {
                push_sweep_illegal(
                    &mut illegal_events,
                    &case.mission_id,
                    0,
                    0,
                    name,
                    "unknown_action",
                );
                for ep in 0..cfg.episodes {
                    let ds_seed = ep_ds_seed(ep);
                    episodes.push(failed_sweep_episode(
                        ep,
                        ds_seed,
                        &recipe_spec,
                        case.charge_cap,
                        if ep == 0 { solve_wall_ms } else { 0.0 },
                        solve_wall_ms,
                        None,
                        macro_subseq_overrun_sec,
                        true,
                        false,
                        "unknown_action",
                    ));
                }
                return aggregate_sweep_case(
                    case,
                    &recipe_spec,
                    episodes,
                    macro_solve_wall_ms,
                    None,
                    None,
                    illegal_events,
                );
            }
        }
    }

    for ep in 0..cfg.episodes {
        let ds_seed = ep_ds_seed(ep);
        let (env_seed, _solver_seed) = derive_sweep_episode_seeds(
            env_salt,
            ds_seed,
            recipe_spec.recipe_id,
            case.init_quality,
            ep,
        );
        let mut rng = EpisodeRng::from_seed(env_seed);
        let mut state = SimState::initial(&recipe_spec, &case.recipe.crafter_spec);
        let mut executed: u16 = 0;
        let mut buff_actions: u16 = 0;
        let mut action_steps: u16 = 0;
        let mut std_ms: u64 = 0;
        let mut ideal_ms: u64 = 0;
        let mut skipped: usize = 0;
        let mut skipped_duty: usize = 0;
        let mut max_steps_hit = false;

        for &act in &actions {
            if state.is_terminal(&recipe_spec) {
                break;
            }
            if state.step > cfg.max_steps || executed >= cfg.max_steps.saturating_mul(2) {
                max_steps_hit = true;
                break;
            }
            if !SimEngine::is_legal(&state, &recipe_spec, &case.recipe.crafter_spec, act) {
                skipped += 1;
                if matches!(act, Action::StellarSteadyHand | Action::MaterialMiracle) {
                    skipped_duty += 1;
                }
                continue;
            }
            std_ms = std_ms.saturating_add(std_timing.duration_ms_for_action(act));
            ideal_ms = ideal_ms.saturating_add(ideal_timing.duration_ms_for_action(act));
            if act.animation_seconds() == 2 {
                buff_actions += 1;
            } else {
                action_steps += 1;
            }
            let out = SimEngine::step_stochastic(
                &state,
                &recipe_spec,
                &case.recipe.crafter_spec,
                act,
                &mut rng,
            )
            .expect("action was verified legal");
            state = out.next_state;
            executed += 1;
        }

        let completed =
            state.is_completed(&recipe_spec) && state.quality >= recipe_spec.required_quality;
        let hq_prob = if completed && case.recipe.item_eval_kind.uses_hq_roll() {
            ff14_hq_prob(state.quality, recipe_spec.max_quality)
        } else {
            0.0
        };
        let outcome = if max_steps_hit {
            "max_steps"
        } else if completed {
            "completed"
        } else if state.is_completed(&recipe_spec) {
            "failed_min_quality"
        } else if state.is_broken(&recipe_spec) {
            "failed"
        } else {
            "incomplete"
        };

        episodes.push(CosmicSweepEpisode {
            episode_idx: ep,
            seed: ds_seed,
            outcome: outcome.to_string(),
            completed,
            final_progress: state.progress,
            max_progress: recipe_spec.max_progress,
            quality: state.quality,
            max_quality: recipe_spec.max_quality,
            hq_prob,
            charges_cap: case.charge_cap,
            charges_used: charges_spent(case.duty_action, case.charge_cap, &state),
            steps: executed,
            action_steps,
            buff_actions,
            standard_live_sim_sec: std_ms as f64 / 1000.0,
            ideal_gcd_sim_sec: ideal_ms as f64 / 1000.0,
            gcd_overrun_sec: 0.0,
            gcd_overrun_subsequent_sec: macro_subseq_overrun_sec,
            wall_ms: if ep == 0 { solve_wall_ms } else { 0.0 },
            prepare_wall_ms: solve_wall_ms,
            reported_prepare_wall_ms: None,
            illegal_attempts: 0,
            timeouts: 0,
            max_steps_hit,
            macro_skipped: skipped,
            macro_skipped_duty_actions: skipped_duty,
        });
    }

    aggregate_sweep_case(
        case,
        &recipe_spec,
        episodes,
        macro_solve_wall_ms,
        Some(entry.actions.clone()),
        None,
        illegal_events,
    )
}

fn push_sweep_illegal(
    events: &mut Vec<IllegalActionEvent>,
    mission_id: &str,
    ep_idx: usize,
    step: u16,
    attempted_action: &str,
    reason: &str,
) {
    if events.len() < MAX_ILLEGAL_EVENTS_PER_CASE {
        events.push(IllegalActionEvent {
            mission_id: mission_id.to_string(),
            episode_idx: ep_idx,
            craft_idx: 0,
            step,
            attempted_action: attempted_action.to_string(),
            reason: reason.to_string(),
        });
    }
}

#[allow(clippy::too_many_arguments)]
fn failed_sweep_episode(
    ep: usize,
    seed: u64,
    spec: &crate::sim::RecipeSpec,
    charge_cap: u8,
    wall_ms: f64,
    prepare_wall_ms: f64,
    reported_prepare_wall_ms: Option<f64>,
    gcd_overrun_subsequent_sec: f64,
    illegal: bool,
    timeout: bool,
    outcome: &str,
) -> CosmicSweepEpisode {
    CosmicSweepEpisode {
        episode_idx: ep,
        seed,
        outcome: outcome.to_string(),
        completed: false,
        final_progress: 0,
        max_progress: spec.max_progress,
        quality: spec.initial_quality,
        max_quality: spec.max_quality,
        hq_prob: 0.0,
        charges_cap: charge_cap,
        charges_used: 0,
        steps: 0,
        action_steps: 0,
        buff_actions: 0,
        standard_live_sim_sec: 0.0,
        ideal_gcd_sim_sec: 0.0,
        gcd_overrun_sec: 0.0,
        gcd_overrun_subsequent_sec,
        wall_ms,
        prepare_wall_ms,
        reported_prepare_wall_ms,
        illegal_attempts: u32::from(illegal),
        timeouts: u32::from(timeout),
        max_steps_hit: false,
        macro_skipped: 0,
        macro_skipped_duty_actions: 0,
    }
}

/// Produce a `supported: true` sweep case filled with failed episodes (0 score, kept in DP denominator)
/// for runtime process crashes / spawn failures.
fn failed_sweep_case_all_episodes(
    case: &PlannedSweepCase,
    ds: &MissionDatasetFile,
    cfg: &CosmicSweepConfig,
    outcome: &str,
    reason: &str,
) -> CosmicSweepCaseResult {
    let mut recipe_spec = case.recipe.recipe_spec.clone();
    recipe_spec.initial_quality = case.init_quality;
    let mut episodes = Vec::with_capacity(cfg.episodes);
    let mut illegal_events = Vec::new();
    push_sweep_illegal(&mut illegal_events, &case.mission_id, 0, 0, "<spawn>", reason);
    for ep in 0..cfg.episodes {
        let ds_seed = derive_mission_base_seed(
            ds.seed_protocol.master_seed,
            &ds.seed_protocol.episode_seeds,
            recipe_spec.recipe_id,
            &recipe_spec.id,
            ep,
        );
        episodes.push(failed_sweep_episode(
            ep,
            ds_seed,
            &recipe_spec,
            case.charge_cap,
            0.0,
            0.0,
            None,
            0.0,
            true,
            false,
            outcome,
        ));
    }
    aggregate_sweep_case(case, &recipe_spec, episodes, None, None, None, illegal_events)
}

fn unsupported_sweep_case(case: &PlannedSweepCase, reason: String) -> CosmicSweepCaseResult {
    CosmicSweepCaseResult {
        case_key: case.case_key.clone(),
        mission_id: case.mission_id.clone(),
        mission_unit_id: case.mission_unit_id,
        recipe_id: case.recipe.recipe_spec.recipe_id,
        recipe_key: case.recipe.recipe_spec.id.clone(),
        role: case.recipe.role,
        crafter_profile: case.resolved_profile_key.clone(),
        splendorous_good_bonus: case.splendorous_good_bonus,
        init_quality: case.init_quality,
        duty_action: case.duty_action,
        charge_cap: case.charge_cap,
        max_progress: case.recipe.recipe_spec.max_progress,
        max_quality: case.recipe.recipe_spec.max_quality,
        required_quality: case.recipe.recipe_spec.required_quality,
        grade_thresholds: case.recipe.recipe_spec.grade_thresholds,
        supported: false,
        unsupported_reason: Some(reason),
        episodes_run: 0,
        completion_rate: 0.0,
        max_quality_rate: 0.0,
        mean_quality_ratio: 0.0,
        mean_charges_used: 0.0,
        mean_standard_live_sim_sec: 0.0,
        mean_ideal_gcd_sim_sec: 0.0,
        mean_gcd_overrun_sec: 0.0,
        mean_wall_ms: 0.0,
        macro_solve_wall_ms: None,
        macro_actions: None,
        mm_idle_exhausted_episodes: None,
        illegal_count: 0,
        timeout_count: 0,
        max_steps_hits: 0,
        illegal_events: Vec::new(),
        peak_rss_mib: 0.0,
        cpu_core_ms: 0.0,
        cpu_pct: 0.0,
        max_threads: 0,
        episodes: Vec::new(),
    }
}

fn aggregate_sweep_case(
    case: &PlannedSweepCase,
    spec: &crate::sim::RecipeSpec,
    episodes: Vec<CosmicSweepEpisode>,
    macro_solve_wall_ms: Option<f64>,
    macro_actions: Option<Vec<String>>,
    mm_idle_exhausted_episodes: Option<u32>,
    illegal_events: Vec<IllegalActionEvent>,
) -> CosmicSweepCaseResult {
    let n = episodes.len().max(1) as f64;
    let completion_rate = episodes.iter().filter(|e| e.completed).count() as f64 / n;
    let max_quality_rate = episodes
        .iter()
        .filter(|e| e.completed && e.quality >= spec.target_quality)
        .count() as f64
        / n;
    let mean_quality_ratio = episodes
        .iter()
        .map(|e| {
            if e.completed {
                (f64::from(e.quality) / f64::from(e.max_quality.max(1))).min(1.0)
            } else {
                0.0
            }
        })
        .sum::<f64>()
        / n;
    let mean_charges_used = episodes.iter().map(|e| f64::from(e.charges_used)).sum::<f64>() / n;
    let mean_standard_live_sim_sec = episodes
        .iter()
        .map(|e| e.standard_live_sim_sec)
        .sum::<f64>()
        / n;
    let mean_ideal_gcd_sim_sec = episodes.iter().map(|e| e.ideal_gcd_sim_sec).sum::<f64>() / n;
    let mean_gcd_overrun_sec = episodes.iter().map(|e| e.gcd_overrun_sec).sum::<f64>() / n;
    let mean_wall_ms = episodes.iter().map(|e| e.wall_ms).sum::<f64>() / n;
    let illegal_count = episodes.iter().map(|e| e.illegal_attempts).sum();
    let timeout_count = episodes.iter().map(|e| e.timeouts).sum();
    let max_steps_hits = episodes.iter().filter(|e| e.max_steps_hit).count() as u32;

    CosmicSweepCaseResult {
        case_key: case.case_key.clone(),
        mission_id: case.mission_id.clone(),
        mission_unit_id: case.mission_unit_id,
        recipe_id: spec.recipe_id,
        recipe_key: spec.id.clone(),
        role: case.recipe.role,
        crafter_profile: case.resolved_profile_key.clone(),
        splendorous_good_bonus: case.splendorous_good_bonus,
        init_quality: case.init_quality,
        duty_action: case.duty_action,
        charge_cap: case.charge_cap,
        max_progress: spec.max_progress,
        max_quality: spec.max_quality,
        required_quality: spec.required_quality,
        grade_thresholds: spec.grade_thresholds,
        supported: true,
        unsupported_reason: None,
        episodes_run: episodes.len(),
        completion_rate,
        max_quality_rate,
        mean_quality_ratio,
        mean_charges_used,
        mean_standard_live_sim_sec,
        mean_ideal_gcd_sim_sec,
        mean_gcd_overrun_sec,
        mean_wall_ms,
        macro_solve_wall_ms,
        macro_actions,
        mm_idle_exhausted_episodes,
        illegal_count,
        timeout_count,
        max_steps_hits,
        illegal_events,
        peak_rss_mib: 0.0,
        cpu_core_ms: 0.0,
        cpu_pct: 0.0,
        max_threads: 0,
        episodes,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn reuse_macro_from_full_hit_skips_solver_spawn_completely() {
        let ds_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../dataset/cosmic_missions_7x.json");
        if !ds_path.is_file() {
            return;
        }
        let ds = MissionDatasetFile::load(&ds_path).unwrap();
        let opts = MissionResolutionOptions {
            profile: "pen_fp_sp_175".to_string(),
            max_steps: 250,
            force_specialist: false,
            condition_model_override: None,
            orb_model_override: OrbModelOverride::Dataset,
            timing_model: TimingModelKind::StandardLive,
        };
        let planned = derive_sweep_cases(
            &ds,
            &opts,
            Some(&["U1392".to_string()]),
            None,
        )
        .unwrap();
        let target_case = &planned[0];

        let uniq = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let tmp_dir = std::env::temp_dir().join(format!("csb_sweep_reuse_test_{uniq}"));
        fs::create_dir_all(&tmp_dir).unwrap();
        let map_path = tmp_dir.join("reuse.json");
        let meta_path = tmp_dir.join("meta.json");

        let mut reuse_map = HashMap::new();
        reuse_map.insert(
            target_case.case_key.clone(),
            ReusedMacroEntry {
                supported: true,
                unsupported_reason: None,
                actions: vec![
                    "MuscleMemory".to_string(),
                    "BasicSynthesis".to_string(),
                    "BasicSynthesis".to_string(),
                ],
                solve_wall_ms: Some(12.5),
                runner_solve_wall_ms: Some(13.0),
                iterations: None,
                timed_out: None,
                truncated: None,
                reason: None,
                notes: None,
                peak_rss_mib: Some(42.0),
            },
        );
        fs::write(&map_path, serde_json::to_string(&reuse_map).unwrap()).unwrap();

        let hello_meta = HelloResp {
            ok: true,
            solver_id: "mock-macro".to_string(),
            solver_name: "Mock Macro Meta".to_string(),
            mode: SolverMode::Macro,
            device: "cpu".to_string(),
            supported_actions: Vec::new(),
            version: "9.9.9".to_string(),
            capabilities: SolverCapabilities::default(),
            error: None,
        };
        fs::write(&meta_path, serde_json::to_string(&hello_meta).unwrap()).unwrap();

        // Point solver_cmd at a nonexistent binary: any attempt to spawn_and_hello MUST fail.
        let cfg = CosmicSweepConfig {
            mission_dataset_path: ds_path,
            profile: "pen_fp_sp_175".to_string(),
            solver_cmd: "/nonexistent/binary/must_not_be_spawned".to_string(),
            solver_id: "mock-macro".to_string(),
            solver_label: "Mock Macro".to_string(),
            episodes: 3,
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
            isolate_per_case: true,
            only_missions: Some(vec!["U1392".to_string()]),
            only_recipes: None,
            only_cases: Some(vec![target_case.case_key.clone()]),
            max_steps: 250,
            sample_interval_ms: 50,
            force_specialist: false,
            condition_model_override: None,
            env_salt: None,
            random_env_salt: false,
            orb_model_override: OrbModelOverride::Dataset,
            pin_cores: None,
            reuse_macro_from: Some(map_path.clone()),
        };

        let report = run_cosmic_sweep_with_meta(&cfg, Some(&meta_path)).unwrap();
        assert_eq!(report.meta.solver_name, "Mock Macro Meta");
        assert_eq!(report.meta.solver_version, "9.9.9");
        assert_eq!(report.meta.solver_mode, SolverMode::Macro);
        assert_eq!(report.cases.len(), 1);
        assert_eq!(report.cases[0].episodes_run, 3);
        assert_eq!(report.cases[0].peak_rss_mib, 42.0);
        assert_eq!(report.cases[0].cpu_core_ms, 0.0);

        // Also verify without --reused-macro-meta (synthetic fallback)
        let report_no_meta = run_cosmic_sweep(&cfg).unwrap();
        assert_eq!(report_no_meta.meta.solver_mode, SolverMode::Macro);
        assert_eq!(report_no_meta.cases[0].episodes_run, 3);

        let _ = fs::remove_dir_all(&tmp_dir);
    }
}
