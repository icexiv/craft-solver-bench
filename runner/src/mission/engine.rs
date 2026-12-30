use anyhow::{Result, anyhow};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::PathBuf;
use std::str::FromStr;
use std::time::Instant;

use crate::client::{RpcError, SolverClient, SolverConfig};
use crate::mission::dataset::{
    MissionDatasetFile, MissionDutyActionKind, MissionResolutionOptions, MissionType, RecipeRole,
    ResolvedMission, ResolvedMissionRecipe, TimingModelKind,
};
use crate::mission::policy::{EffectiveMissionPolicy, MissionPolicy, allocate_craft_charges};
use crate::mission::rng::{
    MISSION_ENV_SEED_DOMAIN, MISSION_HQ_ROLL_SEED_DOMAIN, MISSION_SOLVER_SEED_DOMAIN,
    derive_mission_attempt_seeds, derive_mission_base_seed, derive_mission_episode_seed,
    derive_mission_hq_roll_seed,
};
use crate::mission::scoring::{
    BaseCompletionMode, MissionRank, ScoringRule, evaluate_hq_roll, evaluate_standard_rank,
    score_item,
};
use crate::proc_monitor::{HardwareInfo, ProcWindowMonitor, WindowResourceStats};
use crate::protocol::{
    MissionContext, MissionEndSummaryPayload, MissionTimingParams, SolverCapabilities, SolverMode,
    StepReq,
};
use crate::rng::{
    DEFAULT_ENV_SALT, EpisodeRng, SEED_ISOLATION_SCHEME, SplitMix64, generate_random_env_salt,
};
use crate::sim::{Action, OrbModelOverride, SimEngine, SimState};

const MAX_CRAFTS_PER_MISSION_EPISODE: usize = 256;
const MAX_ILLEGAL_EVENTS_PER_MISSION: usize = 50;

#[derive(Debug, Clone)]
pub struct MissionRunConfig {
    pub mission_dataset_path: PathBuf,
    pub profile: String,
    pub timing_model: TimingModelKind,
    pub mission_policy: MissionPolicy,
    pub solver_cmd: String,
    pub solver_id: String,
    pub solver_label: String,
    pub episodes_mission: usize,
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
    pub isolate_per_mission: bool,
    pub only_missions: Option<Vec<String>>,
    pub max_steps: u16,
    pub sample_interval_ms: u64,
    pub force_specialist: bool,
    pub condition_model_override: Option<String>,
    pub env_salt: Option<u64>,
    pub random_env_salt: bool,
    pub orb_model_override: OrbModelOverride,
    pub pin_cores: Option<String>,
    pub episode_range: Option<(usize, usize)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MissionOutcome {
    Completed,
    BlockedAtIntermediate,
    OutOfSupply,
    TimeExpired,
    AbortedError,
}

impl MissionOutcome {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::BlockedAtIntermediate => "blocked_at_intermediate",
            Self::OutOfSupply => "out_of_supply",
            Self::TimeExpired => "time_expired",
            Self::AbortedError => "aborted_error",
        }
    }
}

/// Diagnostic record for an illegal / rejected action during a mission episode (capped at 50 per mission).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IllegalActionEvent {
    pub mission_id: String,
    pub episode_idx: usize,
    pub craft_idx: usize,
    pub step: u16,
    pub attempted_action: String,
    pub reason: String,
}

/// Full per-craft raw trace decoupled from scoring for offline recomputation and sensitivity analysis.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CraftEpisodeTrace {
    pub craft_idx: usize,
    pub recipe_id: u32,
    pub role: RecipeRole,
    pub outcome: String,
    pub in_game_completed: bool,
    pub max_quality_reached: bool,
    pub final_progress: u32,
    pub max_progress: u32,
    pub final_quality: u32,
    pub max_quality: u32,
    pub quality_ratio: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub collectability: Option<u32>,
    pub hq_prob: f64,
    pub hq_rolled: bool,
    pub steps: u16,
    pub buff_actions: u16,
    pub action_steps: u16,
    pub craft_sim_seconds: f64,
    pub mission_elapsed_sec_at_finish: f64,
    #[serde(default)]
    pub gcd_overrun_sec_at_finish: f64,
    pub duty_charges_allocated: u8,
    pub duty_charges_spent: u8,
    pub stage_at_finish: u8,
    pub multiplier_pct: u32,
    pub base_item_score: u32,
    pub awarded_score: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stage_advanced_to: Option<u8>,
    pub time_refunded_sec: u32,
    pub charges_refunded: u8,
    pub timeout_aborted: bool,
    pub max_steps_hit: bool,
    pub illegal: bool,
    pub timeout: bool,
    pub macro_skipped: usize,
    pub macro_skipped_duty_actions: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionEpisodeRecord {
    pub episode_idx: usize,
    pub outcome: MissionOutcome,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rank: Option<MissionRank>,
    pub mission_completed: bool,
    pub blocked_at_intermediate: bool,
    pub all_max_quality: bool,
    pub first_round_gold: bool,
    pub spare_recovery_gold: bool,
    pub mission_score: u32,
    pub realtime_adjusted_mission_score: u32,
    pub stage_reached: u8,
    pub stage1_cleared: bool,
    pub stage2_cleared: bool,
    pub total_time_unlocked_sec: u32,
    pub total_charges_unlocked: u8,
    pub deliverables_completed: u32,
    pub deliverables_required: u32,
    pub attempted_crafts: u32,
    pub completed_crafts: u32,
    pub total_completed_crafts: u32,
    pub max_quality_crafts: u32,
    pub cumulative_quality_ratio_sum: f64,
    pub timeout_aborted_crafts: u32,
    pub duty_charges_spent: u8,
    pub duty_charges_wasted: u8,
    pub supply_consumed: u32,
    pub mission_elapsed_sec: f64,
    pub gcd_overrun_seconds: f64,
    pub realtime_adjusted_completed_crafts: u32,
    pub realtime_adjusted_max_quality_crafts: u32,
    pub realtime_adjusted_quality_sum: f64,
    pub crafts: Vec<CraftEpisodeTrace>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionBenchmarkReport {
    pub meta: MissionReportMeta,
    pub summary: MissionReportSummary,
    pub per_mission: Vec<MissionResult>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionReportMeta {
    pub schema_version: String,
    pub scoring_rule: ScoringRule,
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
    pub timing_model: TimingModelKind,
    pub timing_params: MissionTimingParams,
    pub mission_policy_requested: MissionPolicy,
    pub mission_policy_effective: EffectiveMissionPolicy,
    pub episodes_mission: usize,
    pub max_steps: usize,
    pub seed_isolation: String,
    pub seed_domain_env: String,
    pub seed_domain_solver: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub seed_domain_hq_roll: Option<String>,
    pub env_salt_mode: String,
    pub orb_model_override: OrbModelOverride,
    pub budget_ms: u64,
    pub macro_budget_ms: u64,
    pub threads: usize,
    pub isolate_per_mission: bool,
    pub only_missions: Option<Vec<String>>,
    pub hardware: HardwareInfo,
    pub total_wall_ms: f64,
    pub global_peak_rss_mib: f64,
    pub total_cpu_core_ms: f64,
    pub total_cpu_core_hours: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionReportSummary {
    pub overall: MissionGroupSummary,
    pub by_category: BTreeMap<String, MissionGroupSummary>,
    pub by_mission_type: BTreeMap<String, MissionGroupSummary>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MissionGroupSummary {
    pub mission_count: usize,
    pub supported_count: usize,
    pub unsupported_count: usize,
    pub mean_mission_completion_rate: f64,
    pub mean_mission_fail_rate: f64,
    pub mean_gold_rate: f64,
    pub mean_silver_or_better_rate: f64,
    pub mean_bronze_or_better_rate: f64,
    pub mean_mission_score: f64,
    pub mean_realtime_adjusted_mission_score: f64,
    pub mean_stage1_clear_rate: f64,
    pub mean_stage2_clear_rate: f64,
    pub mean_intermediate_block_rate: f64,
    pub mean_all_max_quality_rate: f64,
    pub mean_completed_crafts: f64,
    pub mean_max_quality_crafts: f64,
    pub mean_cumulative_quality_ratio_sum: f64,
    pub mean_timeout_abort_rate: f64,
    pub mean_duty_charges_wasted: f64,
    pub mean_gcd_overrun_seconds: f64,
    pub mean_realtime_adjusted_completed_crafts: f64,
    pub mean_realtime_adjusted_max_quality_crafts: f64,
    pub mean_realtime_adjusted_quality_sum: f64,
    pub max_peak_rss_mib: f64,
    pub total_cpu_core_ms: f64,
    pub max_threads: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionRecipeStats {
    pub recipe_id: u32,
    pub role: RecipeRole,
    pub attempts: usize,
    pub completions: usize,
    pub arrival_rate: f64,
    pub completion_rate: f64,
    pub max_quality_rate: f64,
    pub mean_quality_ratio: f64,
    pub mean_duty_charges_spent: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionResult {
    pub id: String,
    pub mission_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub planet: String,
    pub patch: String,
    pub category: String,
    pub mission_type: MissionType,
    pub scoring_rule: ScoringRule,
    pub time_limit_sec: u32,
    pub duty_action: MissionDutyActionKind,
    pub total_duty_charges: u8,
    pub crafter_profile: String,
    pub splendorous_good_bonus: bool,
    pub supported: bool,
    pub unsupported_reason: Option<String>,
    pub episodes_run: usize,
    pub gold_rate: f64,
    pub silver_or_better_rate: f64,
    pub bronze_or_better_rate: f64,
    pub mission_fail_rate: f64,
    pub first_round_gold_rate: f64,
    pub spare_recovery_gold_rate: f64,
    pub mean_mission_score: f64,
    pub realtime_adjusted_mission_score_mean: f64,
    pub stage1_clear_rate: f64,
    pub stage2_clear_rate: f64,
    pub mean_total_time_unlocked_sec: f64,
    pub mean_total_charges_unlocked: f64,
    pub mission_completion_rate: f64,
    pub intermediate_block_rate: f64,
    pub out_of_supply_rate: f64,
    pub all_max_quality_rate: f64,
    pub attempted_crafts_mean: f64,
    pub completed_crafts_mean: f64,
    pub total_completed_crafts_mean: f64,
    pub max_quality_crafts_mean: f64,
    pub cumulative_quality_ratio_sum_mean: f64,
    pub final_mean_quality_ratio: f64,
    pub per_craft_max_quality_rates: Vec<f64>,
    pub per_craft_duty_charges_spent_mean: Vec<f64>,
    pub per_recipe_stats: Vec<MissionRecipeStats>,
    pub duty_charges_spent_mean: f64,
    pub duty_charges_wasted_mean: f64,
    pub supply_consumed_mean: f64,
    pub timeout_aborted_crafts_mean: f64,
    pub timeout_abort_rate: f64,
    pub mean_mission_elapsed_sec: f64,
    pub mean_craft_sim_seconds: f64,
    pub mean_craft_steps: f64,
    pub gcd_overrun_seconds_mean: f64,
    pub realtime_adjusted_completed_crafts_mean: f64,
    pub realtime_adjusted_max_quality_crafts_mean: f64,
    pub realtime_adjusted_quality_sum_mean: f64,
    pub step_ms_mean: f64,
    pub runner_mean_step_ms: f64,
    pub runner_step_ms_p50: f64,
    pub runner_step_ms_p95: f64,
    pub macro_cache_hits: usize,
    pub macro_cache_misses: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub macro_solve_wall_ms: Option<f64>,
    pub macro_skipped_actions_mean: f64,
    pub macro_skipped_duty_actions_mean: f64,
    pub illegal_count: usize,
    pub illegal_events: Vec<IllegalActionEvent>,
    pub timeout_count: usize,
    pub max_steps_hits: u64,
    pub peak_rss_mib: f64,
    pub cpu_core_ms_per_mission: f64,
    pub cpu_pct: f64,
    pub max_threads: u32,
    pub episodes: Vec<MissionEpisodeRecord>,
    /// Chunk-only auxiliary fields emitted exclusively when `--episode-range` is active
    /// so chunk mergers can compute exact cross-chunk step latency means and percentiles.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chunk_episode_range: Option<[usize; 2]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_step_reported_ms: Option<Vec<f64>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_step_runner_ms: Option<Vec<f64>>,
}

#[derive(Debug, Clone)]
struct MacroCacheEntry {
    parsed_actions: Vec<Action>,
    has_unknown_action: bool,
    first_unknown_action: Option<String>,
}

type MacroCacheKey = (u32, u8, u8, String, bool);

/// Snapshot of mission progress fields forwarded to Protocol v2 native adapters.
#[derive(Debug, Clone, Copy)]
struct MissionContextRuntime {
    mission_score: u32,
    current_stage: u8,
    current_multiplier_pct: u32,
    next_stage_threshold: Option<u32>,
    total_time_unlocked_sec: u32,
    total_charges_unlocked: u8,
}

pub fn run_mission_benchmark(cfg: &MissionRunConfig) -> Result<MissionBenchmarkReport> {
    let run_start = Instant::now();
    let dataset = MissionDatasetFile::load(&cfg.mission_dataset_path)?;

    let only_set: Option<HashSet<&str>> = cfg
        .only_missions
        .as_ref()
        .map(|list| list.iter().map(String::as_str).collect());

    let (env_salt, env_salt_mode) = if cfg.random_env_salt {
        (generate_random_env_salt(), "random".to_string())
    } else if let Some(custom) = cfg.env_salt {
        (custom, "custom".to_string())
    } else {
        (DEFAULT_ENV_SALT, "fixed".to_string())
    };

    let res_opts = MissionResolutionOptions {
        profile: cfg.profile.clone(),
        max_steps: cfg.max_steps,
        force_specialist: cfg.force_specialist,
        condition_model_override: cfg.condition_model_override.clone(),
        orb_model_override: cfg.orb_model_override,
        timing_model: cfg.timing_model,
    };

    let mut missions: Vec<ResolvedMission> = Vec::new();
    for m in &dataset.missions {
        if let Some(ref filter) = only_set {
            let unit_tag = format!("U{}", m.mission_id);
            let num_tag = m.mission_id.to_string();
            if !filter.contains(m.id.as_str())
                && !filter.contains(unit_tag.as_str())
                && !filter.contains(num_tag.as_str())
            {
                continue;
            }
        }
        missions.push(dataset.resolve_mission(m, &res_opts)?);
    }

    if missions.is_empty() {
        return Err(anyhow!("no cosmic missions selected after applying filters"));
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

    let mut persistent_client: Option<SolverClient> = if cfg.isolate_per_mission {
        None
    } else {
        Some(SolverClient::spawn_and_hello(&solver_cfg)?)
    };

    // Resolve capabilities & effective policy from initial handshake
    let mut initial_probe: Option<SolverClient> = None;
    let mut initial_probe_start: Option<Instant> = None;
    let first_hello = if let Some(ref c) = persistent_client {
        c.hello.clone()
    } else {
        let probe_start = Instant::now();
        let probe = SolverClient::spawn_and_hello(&solver_cfg)?;
        let h = probe.hello.clone();
        initial_probe = Some(probe);
        initial_probe_start = Some(probe_start);
        h
    };

    let effective_policy =
        EffectiveMissionPolicy::resolve(cfg.mission_policy, first_hello.capabilities)?;

    if effective_policy.is_native() && first_hello.mode == SolverMode::Macro {
        if let Some(c) = persistent_client.take() {
            c.shutdown();
        }
        if let Some(c) = initial_probe.take() {
            c.shutdown();
        }
        return Err(anyhow!(
            "native mission policy requires a step-mode adapter, but adapter reports mode=macro"
        ));
    }

    let solver_name = first_hello.solver_name.clone();
    let solver_mode = first_hello.mode;
    let solver_device = first_hello.device.clone();
    let solver_version = first_hello.version.clone();
    let solver_capabilities = first_hello.capabilities;

    let mut next_req_id: u64 = 1;
    let mut per_mission: Vec<MissionResult> = Vec::with_capacity(missions.len());
    let mut global_peak_rss_mib = 0.0f64;
    let mut total_cpu_core_ms = 0.0f64;

    for (m_idx, mission) in missions.iter().enumerate() {
        let mut isolated_client: Option<SolverClient> = None;
        let cold_start = if cfg.isolate_per_mission && m_idx == 0 {
            if let Some(probe) = initial_probe.take() {
                isolated_client = Some(probe);
                initial_probe_start.take().unwrap_or_else(Instant::now)
            } else {
                let start = Instant::now();
                isolated_client = Some(SolverClient::spawn_and_hello(&solver_cfg)?);
                start
            }
        } else if cfg.isolate_per_mission {
            let start = Instant::now();
            isolated_client = Some(SolverClient::spawn_and_hello(&solver_cfg)?);
            start
        } else {
            Instant::now()
        };

        let client_slot = if cfg.isolate_per_mission {
            &mut isolated_client
        } else {
            if persistent_client.is_none() {
                persistent_client = Some(SolverClient::spawn_and_hello(&solver_cfg)?);
            }
            &mut persistent_client
        };

        let active_pid = client_slot
            .as_ref()
            .ok_or_else(|| anyhow!("active solver client missing before mission evaluation"))?
            .pid();
        let monitor = if cfg.isolate_per_mission {
            ProcWindowMonitor::start_at(active_pid, cfg.sample_interval_ms, true, cold_start)
        } else {
            ProcWindowMonitor::start(active_pid, cfg.sample_interval_ms, false)
        };

        let mut mission_result = eval_mission(
            client_slot,
            &monitor,
            &solver_cfg,
            &dataset,
            mission,
            solver_mode,
            effective_policy,
            cfg,
            env_salt,
            &mut next_req_id,
        );

        let res_stats: WindowResourceStats = monitor.finish();
        if cfg.isolate_per_mission
            && let Some(c) = isolated_client.take()
        {
            c.shutdown();
        }

        mission_result.peak_rss_mib = res_stats.peak_rss_mib;
        mission_result.cpu_core_ms_per_mission = res_stats.cpu_core_ms;
        mission_result.cpu_pct = res_stats.cpu_pct;
        mission_result.max_threads = res_stats.max_threads;

        global_peak_rss_mib = global_peak_rss_mib
            .max(res_stats.global_hwm_mib)
            .max(res_stats.peak_rss_mib);
        total_cpu_core_ms += res_stats.cpu_core_ms;

        per_mission.push(mission_result);
    }

    if let Some(c) = persistent_client.take() {
        c.shutdown();
    }
    if let Some(c) = initial_probe.take() {
        c.shutdown();
    }

    let total_wall_ms = run_start.elapsed().as_secs_f64() * 1000.0;
    let summary = build_mission_summary(&per_mission);
    let timing_params = dataset
        .resolve_timing(cfg.timing_model)
        .to_protocol(cfg.timing_model);

    let meta = MissionReportMeta {
        schema_version: "2.0.0".to_string(),
        scoring_rule: ScoringRule::OfficialCn755V1,
        generated_at_utc: Utc::now().to_rfc3339(),
        solver_id: cfg.solver_id.clone(),
        solver_label: cfg.solver_label.clone(),
        solver_name,
        solver_mode,
        solver_device,
        solver_version,
        solver_capabilities,
        solver_cmd: cfg.solver_cmd.clone(),
        mission_dataset_path: cfg.mission_dataset_path.display().to_string(),
        profile: cfg.profile.clone(),
        timing_model: cfg.timing_model,
        timing_params,
        mission_policy_requested: cfg.mission_policy,
        mission_policy_effective: effective_policy,
        episodes_mission: cfg.episodes_mission,
        max_steps: usize::from(cfg.max_steps),
        seed_isolation: SEED_ISOLATION_SCHEME.to_string(),
        seed_domain_env: String::from_utf8_lossy(MISSION_ENV_SEED_DOMAIN).to_string(),
        seed_domain_solver: String::from_utf8_lossy(MISSION_SOLVER_SEED_DOMAIN).to_string(),
        seed_domain_hq_roll: Some(
            String::from_utf8_lossy(MISSION_HQ_ROLL_SEED_DOMAIN).to_string(),
        ),
        env_salt_mode,
        orb_model_override: cfg.orb_model_override,
        budget_ms: cfg.budget_ms,
        macro_budget_ms: cfg.macro_budget_ms,
        threads: cfg.threads,
        isolate_per_mission: cfg.isolate_per_mission,
        only_missions: cfg.only_missions.clone(),
        hardware: HardwareInfo::collect(),
        total_wall_ms,
        global_peak_rss_mib,
        total_cpu_core_ms,
        total_cpu_core_hours: total_cpu_core_ms / 3_600_000.0,
    };

    Ok(MissionBenchmarkReport {
        meta,
        summary,
        per_mission,
    })
}

fn push_illegal_event(
    events: &mut Vec<IllegalActionEvent>,
    mission_id: &str,
    episode_idx: usize,
    craft_idx: usize,
    step: u16,
    attempted_action: impl Into<String>,
    reason: impl Into<String>,
) {
    if events.len() < MAX_ILLEGAL_EVENTS_PER_MISSION {
        events.push(IllegalActionEvent {
            mission_id: mission_id.to_string(),
            episode_idx,
            craft_idx,
            step,
            attempted_action: attempted_action.into(),
            reason: reason.into(),
        });
    }
}

#[allow(clippy::too_many_arguments)]
fn eval_mission(
    client_slot: &mut Option<SolverClient>,
    monitor: &ProcWindowMonitor,
    solver_cfg: &SolverConfig,
    dataset: &MissionDatasetFile,
    mission: &ResolvedMission,
    solver_mode: SolverMode,
    effective_policy: EffectiveMissionPolicy,
    cfg: &MissionRunConfig,
    env_salt: u64,
    next_req_id: &mut u64,
) -> MissionResult {
    let scoring_rule = ScoringRule::OfficialCn755V1;
    let (ep_start, ep_end) = match cfg.episode_range {
        Some((s, e)) => (s.min(cfg.episodes_mission), e.min(cfg.episodes_mission)),
        None => (0, cfg.episodes_mission),
    };
    let mut episodes: Vec<MissionEpisodeRecord> =
        Vec::with_capacity(ep_end.saturating_sub(ep_start));
    let mut macro_cache: HashMap<MacroCacheKey, MacroCacheEntry> = HashMap::new();
    let mut macro_timeout_keys: HashSet<MacroCacheKey> = HashSet::new();
    let mut macro_cache_hits: usize = 0;
    let mut macro_cache_misses: usize = 0;
    let mut total_macro_solve_wall_ms = 0.0f64;
    let mut all_step_reported_ms: Vec<f64> = Vec::new();
    let mut all_step_runner_ms: Vec<f64> = Vec::new();
    let mut illegal_events: Vec<IllegalActionEvent> = Vec::new();
    let mut unsupported_reason: Option<String> = None;
    let mut consecutive_spawn_failures: usize = 0;

    let supply_item_ids: HashSet<u32> = mission
        .entry
        .supply_items
        .iter()
        .map(|s| s.item_id)
        .collect();
    let Some(deliverable) = mission.entry.deliverables.first() else {
        return unsupported_mission_result(
            mission,
            "invalid_mission_missing_deliverables".to_string(),
        );
    };
    let deliverable_item_id = deliverable.item_id;
    let deliverables_required = deliverable.required_qty;
    let is_timed_3stage = mission.entry.mission_type == MissionType::ScoreTimed3Stage;
    let base_mode = mission.base_completion_mode;
    let overhead_ms: u64 = mission.timing_spec.craft_overhead_ms();

    let is_base_met = |inv: &BTreeMap<u32, u32>, score: u32| -> bool {
        match base_mode {
            BaseCompletionMode::FixedDeliverables => {
                deliverables_required > 0
                    && inv.get(&deliverable_item_id).copied().unwrap_or(0) >= deliverables_required
            }
            BaseCompletionMode::BronzeScoreThreshold => score >= mission.entry.bronze_score,
            BaseCompletionMode::Timed3Stage => false,
        }
    };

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
                    episodes.push(aborted_episode(
                        ep,
                        is_timed_3stage,
                        deliverables_required,
                        mission.entry.time_limit_sec,
                        mission.entry.duty_action.total_charges,
                    ));
                    if consecutive_spawn_failures >= 2 {
                        break;
                    }
                    continue;
                }
            }
        }

        let dataset_ep_seed = derive_mission_base_seed(
            dataset.seed_protocol.master_seed,
            &dataset.seed_protocol.episode_seeds,
            mission.entry.mission_id,
            &mission.entry.id,
            ep,
        );
        let mission_ep_id = format!("{}#{ep}", mission.entry.id);

        // Native protocol v2: send mission_start
        if effective_policy.is_native() {
            let mission_seed =
                derive_mission_episode_seed(env_salt, dataset_ep_seed, &mission.entry.id, ep);
            let req_id = *next_req_id;
            *next_req_id += 1;
            let start_res = client_slot.as_mut().unwrap().mission_start(
                req_id,
                &mission_ep_id,
                &mission.entry.id,
                mission.entry.mission_id,
                &mission.protocol_mission_spec,
                mission_seed,
                cfg.prepare_timeout_ms,
            );
            match start_res {
                Ok(resp) if !resp.ok => {
                    respawn_kill(client_slot, monitor);
                    episodes.push(aborted_episode(
                        ep,
                        is_timed_3stage,
                        deliverables_required,
                        mission.entry.time_limit_sec,
                        mission.entry.duty_action.total_charges,
                    ));
                    continue;
                }
                Ok(resp) if !resp.supported => {
                    unsupported_reason = Some(
                        resp.reason
                            .unwrap_or_else(|| "unsupported_by_solver".to_string()),
                    );
                    break;
                }
                Ok(_) => {}
                Err(_) => {
                    respawn_kill(client_slot, monitor);
                    episodes.push(aborted_episode(
                        ep,
                        is_timed_3stage,
                        deliverables_required,
                        mission.entry.time_limit_sec,
                        mission.entry.duty_action.total_charges,
                    ));
                    continue;
                }
            }
        }

        // Initialize mission runtime state (exact integer ms primary clock + decoupled CN 7.55 scoring)
        let mut inventory: BTreeMap<u32, u32> = BTreeMap::new();
        for s in &mission.entry.supply_items {
            *inventory.entry(s.item_id).or_insert(0) += s.initial_qty;
        }
        let mut remaining_duty_charges = mission.entry.duty_action.total_charges;
        let mut total_charges_unlocked = mission.entry.duty_action.total_charges;
        let mut total_duty_charges_spent: u8 = 0;
        let mut supply_consumed: u32 = 0;
        let mut effective_time_limit_ms: u64 =
            u64::from(mission.entry.time_limit_sec).saturating_mul(1000);
        let mut total_time_unlocked_sec: u32 = mission.entry.time_limit_sec;
        let mut mission_elapsed_ms: u64 = 0;
        let mut gcd_overrun_seconds = 0.0f64;

        let mut mission_score: u32 = 0;
        let mut current_stage: usize = 0;
        let mut shadow_score: u32 = 0;
        let mut shadow_stage: usize = 0;
        let mut shadow_time_limit_ms: u64 = effective_time_limit_ms;

        let mut completed_deliverable_crafts: u32 = 0;
        let mut total_completed_crafts: u32 = 0;
        let mut max_quality_deliverable_crafts: u32 = 0;
        let mut cumulative_quality_ratio_sum = 0.0f64;
        let mut rt_completed_crafts: u32 = 0;
        let mut rt_max_quality_crafts: u32 = 0;
        let mut rt_quality_sum = 0.0f64;
        let mut timeout_aborted_crafts: u32 = 0;
        let mut final_attempted: u32 = 0;
        let mut crafts: Vec<CraftEpisodeTrace> = Vec::new();
        let mut client_broken = false;
        let mut episode_outcome = MissionOutcome::Completed;

        for craft_idx in 0..MAX_CRAFTS_PER_MISSION_EPISODE {
            let deliv_have = inventory.get(&deliverable_item_id).copied().unwrap_or(0);

            // Standard silver/gold mission early Gold stop: once base delivery/score condition
            // AND gold_score are both satisfied, finish immediately with Gold.
            if !is_timed_3stage
                && is_base_met(&inventory, mission_score)
                && mission.entry.gold_score > 0
                && mission_score >= mission.entry.gold_score
            {
                episode_outcome = MissionOutcome::Completed;
                break;
            }

            if effective_time_limit_ms > 0
                && mission_elapsed_ms.saturating_add(overhead_ms) >= effective_time_limit_ms
            {
                episode_outcome = if !is_timed_3stage && is_base_met(&inventory, mission_score) {
                    MissionOutcome::Completed
                } else {
                    MissionOutcome::TimeExpired
                };
                break;
            }

            // Pick next craftable recipe according to mission topology (automatically handles
            // spare recovery rounds when base_met is true but mission_score < gold_score).
            let Some(recipe) = select_next_recipe(mission, &inventory) else {
                episode_outcome = if !is_timed_3stage && is_base_met(&inventory, mission_score) {
                    MissionOutcome::Completed
                } else {
                    match mission.entry.mission_type {
                        MissionType::FixedChain => {
                            if final_attempted == 0 {
                                MissionOutcome::BlockedAtIntermediate
                            } else {
                                MissionOutcome::OutOfSupply
                            }
                        }
                        MissionType::LimitedMultiScore
                        | MissionType::FixedMulti
                        | MissionType::ScoreTimed3Stage => MissionOutcome::OutOfSupply,
                    }
                };
                break;
            };

            if recipe.role == RecipeRole::Final {
                final_attempted += 1;
            }

            // Estimate remaining crafts BEFORE deducting ingredients
            let rem_crafts_est =
                estimate_remaining_crafts(mission, &inventory, recipe, deliv_have);

            // Deduct ingredients on craft start
            for g in &recipe.ingredients {
                let entry = inventory.entry(g.item_id).or_insert(0);
                *entry = entry.saturating_sub(g.amount);
                if supply_item_ids.contains(&g.item_id) {
                    supply_consumed = supply_consumed.saturating_add(g.amount);
                }
            }

            // Charge per-craft UI open/settle overhead (exact integer ms)
            mission_elapsed_ms = mission_elapsed_ms.saturating_add(overhead_ms);

            let allocated_charges = allocate_craft_charges(
                effective_policy,
                mission.entry.mission_type,
                recipe.role,
                craft_idx,
                remaining_duty_charges,
                rem_crafts_est,
            );
            debug_assert!(allocated_charges <= remaining_duty_charges);

            // Build per-attempt RecipeSpec & ProtocolCase with effective allocated charges
            let mut craft_recipe_spec = recipe.recipe_spec.clone();
            match mission.entry.duty_action.action {
                MissionDutyActionKind::StellarSteadyHand => {
                    craft_recipe_spec.stellar_steady_hand_charges = allocated_charges;
                    craft_recipe_spec.material_miracle_charges = 0;
                }
                MissionDutyActionKind::MaterialMiracle => {
                    craft_recipe_spec.stellar_steady_hand_charges = 0;
                    craft_recipe_spec.material_miracle_charges = allocated_charges;
                }
            }
            let mut craft_proto_case = recipe.protocol_case.clone();
            craft_proto_case.recipe.stellar_steady_hand_charges =
                craft_recipe_spec.stellar_steady_hand_charges;
            craft_proto_case.recipe.material_miracle_charges =
                craft_recipe_spec.material_miracle_charges;

            let (env_craft_seed, solver_craft_seed) = derive_mission_attempt_seeds(
                env_salt,
                dataset_ep_seed,
                &mission.entry.id,
                ep,
                craft_idx,
            );
            let hq_roll_seed = derive_mission_hq_roll_seed(
                env_salt,
                dataset_ep_seed,
                &mission.entry.id,
                ep,
                craft_idx,
            );

            let craft_ep_id = format!("{}#{ep}#c{craft_idx}", mission.entry.id);

            let cur_mult = if is_timed_3stage {
                mission
                    .entry
                    .stages
                    .get(current_stage)
                    .map(|s| s.multiplier_pct)
                    .unwrap_or(100)
            } else {
                100
            };
            let next_stage_th = if is_timed_3stage {
                mission
                    .entry
                    .stages
                    .get(current_stage)
                    .and_then(|s| s.threshold)
            } else {
                None
            };
            let ctx_rt = MissionContextRuntime {
                mission_score,
                current_stage: current_stage as u8,
                current_multiplier_pct: cur_mult,
                next_stage_threshold: next_stage_th,
                total_time_unlocked_sec,
                total_charges_unlocked,
            };

            let cur_macro_key = build_macro_cache_key(mission, recipe, allocated_charges);

            let craft_run = match solver_mode {
                SolverMode::Step => run_craft_step(
                    client_slot,
                    monitor,
                    &mut client_broken,
                    mission,
                    recipe,
                    &craft_recipe_spec,
                    &craft_proto_case,
                    &craft_ep_id,
                    ep,
                    craft_idx,
                    env_craft_seed,
                    solver_craft_seed,
                    hq_roll_seed,
                    effective_policy,
                    &inventory,
                    &supply_item_ids,
                    remaining_duty_charges,
                    allocated_charges,
                    completed_deliverable_crafts,
                    max_quality_deliverable_crafts,
                    deliv_have,
                    deliverables_required,
                    effective_time_limit_ms,
                    ctx_rt,
                    &mut mission_elapsed_ms,
                    &mut gcd_overrun_seconds,
                    cfg,
                    next_req_id,
                    &mut all_step_reported_ms,
                    &mut all_step_runner_ms,
                    &mut illegal_events,
                ),
                SolverMode::Macro => run_craft_macro(
                    client_slot,
                    monitor,
                    &mut client_broken,
                    &mut macro_cache,
                    &mut macro_timeout_keys,
                    &mut macro_cache_hits,
                    &mut macro_cache_misses,
                    &mut total_macro_solve_wall_ms,
                    mission,
                    recipe,
                    &craft_recipe_spec,
                    &craft_proto_case,
                    ep,
                    craft_idx,
                    env_craft_seed,
                    hq_roll_seed,
                    allocated_charges,
                    effective_time_limit_ms,
                    &mut mission_elapsed_ms,
                    &mut gcd_overrun_seconds,
                    cfg,
                    next_req_id,
                    &mut illegal_events,
                ),
            };

            match craft_run {
                CraftExecResult::Unsupported(reason) => {
                    // In native mode, cleanly close the opened mission_start context before exiting
                    if effective_policy.is_native()
                        && !client_broken
                        && let Some(c) = client_slot.as_mut()
                    {
                        let end_req_id = *next_req_id;
                        *next_req_id += 1;
                        let summary_payload = MissionEndSummaryPayload {
                            deliverables_completed: inventory
                                .get(&deliverable_item_id)
                                .copied()
                                .unwrap_or(0),
                            deliverables_required,
                            attempted_crafts: crafts.len() as u32,
                            completed_crafts: completed_deliverable_crafts,
                            max_quality_crafts: max_quality_deliverable_crafts,
                            cumulative_quality_ratio_sum,
                            timeout_aborted_crafts,
                            duty_charges_spent: total_duty_charges_spent,
                            duty_charges_wasted: total_charges_unlocked
                                .saturating_sub(total_duty_charges_spent),
                            mission_elapsed_sec: mission_elapsed_ms as f64 / 1000.0,
                            gcd_overrun_seconds,
                            mission_score: Some(mission_score),
                            rank: None,
                            stage_reached: Some(current_stage as u8),
                        };
                        if c.mission_end(
                            end_req_id,
                            &mission_ep_id,
                            &mission.entry.id,
                            "unsupported",
                            &summary_payload,
                            5000,
                        )
                        .is_err()
                        {
                            respawn_kill(client_slot, monitor);
                        }
                    }
                    unsupported_reason = Some(reason);
                    break;
                }
                CraftExecResult::Finished(mut trace) => {
                    // Cross-craft invariant: spent charges never exceed allocated or remaining pool
                    debug_assert!(trace.duty_charges_spent <= allocated_charges);
                    debug_assert!(trace.duty_charges_spent <= remaining_duty_charges);

                    // Permanently deduct actually consumed duty charges (even on failure/timeout)
                    remaining_duty_charges =
                        remaining_duty_charges.saturating_sub(trace.duty_charges_spent);
                    total_duty_charges_spent =
                        total_duty_charges_spent.saturating_add(trace.duty_charges_spent);

                    trace.stage_at_finish = current_stage as u8;
                    trace.multiplier_pct = cur_mult;

                    if trace.in_game_completed {
                        *inventory.entry(recipe.item_id).or_insert(0) += recipe.amount_result;
                        total_completed_crafts += 1;

                        let base_item_score = if recipe.eval_in_mission {
                            score_item(
                                scoring_rule,
                                recipe.item_eval_kind,
                                true,
                                trace.final_quality,
                                trace.max_quality,
                                recipe.recipe_spec.required_quality,
                                recipe.refin_thresholds,
                                trace.hq_rolled,
                            )
                        } else {
                            0
                        };
                        let awarded_score = if is_timed_3stage {
                            base_item_score.saturating_mul(cur_mult) / 100
                        } else {
                            base_item_score
                        };
                        trace.base_item_score = base_item_score;
                        trace.awarded_score = awarded_score;
                        mission_score = mission_score.saturating_add(awarded_score);

                        // Primary clock 3-stage progression & time/charge refunds (UNCLAMPED charges!)
                        if is_timed_3stage {
                            while let Some(st) = mission.entry.stages.get(current_stage) {
                                if let Some(th) = st.threshold
                                    && mission_score >= th
                                {
                                    effective_time_limit_ms = effective_time_limit_ms
                                        .saturating_add(
                                            u64::from(st.recover_time_sec).saturating_mul(1000),
                                        );
                                    total_time_unlocked_sec = total_time_unlocked_sec
                                        .saturating_add(st.recover_time_sec);
                                    trace.time_refunded_sec = trace
                                        .time_refunded_sec
                                        .saturating_add(st.recover_time_sec);
                                    remaining_duty_charges =
                                        remaining_duty_charges.saturating_add(st.recover_charges);
                                    total_charges_unlocked =
                                        total_charges_unlocked.saturating_add(st.recover_charges);
                                    trace.charges_refunded =
                                        trace.charges_refunded.saturating_add(st.recover_charges);
                                    current_stage += 1;
                                    trace.stage_advanced_to = Some(current_stage as u8);
                                    continue;
                                }
                                break;
                            }
                        }

                        // Shadow clock (`realtime_adjusted`) independent evaluation & stage progression
                        let shadow_elapsed_sec =
                            (mission_elapsed_ms as f64 / 1000.0) + gcd_overrun_seconds;
                        let within_shadow = shadow_time_limit_ms == 0
                            || shadow_elapsed_sec <= (shadow_time_limit_ms as f64 / 1000.0) + 1e-9;

                        if within_shadow {
                            let shadow_mult = if is_timed_3stage {
                                mission
                                    .entry
                                    .stages
                                    .get(shadow_stage)
                                    .map(|s| s.multiplier_pct)
                                    .unwrap_or(100)
                            } else {
                                100
                            };
                            let shadow_awarded = if is_timed_3stage {
                                base_item_score.saturating_mul(shadow_mult) / 100
                            } else {
                                base_item_score
                            };
                            shadow_score = shadow_score.saturating_add(shadow_awarded);

                            if is_timed_3stage {
                                while let Some(st) = mission.entry.stages.get(shadow_stage) {
                                    if let Some(th) = st.threshold
                                        && shadow_score >= th
                                    {
                                        shadow_time_limit_ms = shadow_time_limit_ms.saturating_add(
                                            u64::from(st.recover_time_sec).saturating_mul(1000),
                                        );
                                        shadow_stage += 1;
                                        continue;
                                    }
                                    break;
                                }
                            }
                        }

                        if recipe.role != RecipeRole::Intermediate {
                            completed_deliverable_crafts += 1;
                            if trace.max_quality_reached {
                                max_quality_deliverable_crafts += 1;
                            }
                            cumulative_quality_ratio_sum += trace.quality_ratio;

                            if within_shadow {
                                rt_completed_crafts += 1;
                                if trace.max_quality_reached {
                                    rt_max_quality_crafts += 1;
                                }
                                rt_quality_sum += trace.quality_ratio;
                            }
                        }
                    }

                    let was_timeout_aborted = trace.timeout_aborted;
                    let was_zero_step_macro_timeout = solver_mode == SolverMode::Macro
                        && trace.timeout
                        && trace.steps == 0
                        && trace.duty_charges_spent == 0;
                    if was_timeout_aborted {
                        timeout_aborted_crafts += 1;
                    }
                    crafts.push(trace);

                    if was_timeout_aborted {
                        episode_outcome =
                            if !is_timed_3stage && is_base_met(&inventory, mission_score) {
                                MissionOutcome::Completed
                            } else {
                                MissionOutcome::TimeExpired
                            };
                        break;
                    }
                    if client_broken {
                        episode_outcome =
                            if !is_timed_3stage && is_base_met(&inventory, mission_score) {
                                MissionOutcome::Completed
                            } else {
                                MissionOutcome::AbortedError
                            };
                        break;
                    }
                    // H2 fix: prevent deterministic infinite spin on macro_timeout_keys when the
                    // next craft would select the exact same (recipe_id, ssh, mm) timeout key.
                    if was_zero_step_macro_timeout
                        && let Some(next_r) = select_next_recipe(mission, &inventory)
                    {
                        let next_deliv =
                            inventory.get(&deliverable_item_id).copied().unwrap_or(0);
                        let next_rem_est =
                            estimate_remaining_crafts(mission, &inventory, next_r, next_deliv);
                        let next_alloc = allocate_craft_charges(
                            effective_policy,
                            mission.entry.mission_type,
                            next_r.role,
                            craft_idx + 1,
                            remaining_duty_charges,
                            next_rem_est,
                        );
                        let next_key = build_macro_cache_key(mission, next_r, next_alloc);
                        if next_key == cur_macro_key && macro_timeout_keys.contains(&next_key) {
                            episode_outcome =
                                if !is_timed_3stage && is_base_met(&inventory, mission_score) {
                                    MissionOutcome::Completed
                                } else if is_timed_3stage {
                                    MissionOutcome::TimeExpired
                                } else {
                                    MissionOutcome::OutOfSupply
                                };
                            break;
                        }
                    }
                }
            }
        }

        if unsupported_reason.is_some() {
            break;
        }

        let mission_elapsed_sec = mission_elapsed_ms as f64 / 1000.0;
        let final_deliv_have = inventory.get(&deliverable_item_id).copied().unwrap_or(0);
        let stage1_cleared = is_timed_3stage && current_stage >= 1;
        let stage2_cleared = is_timed_3stage && current_stage >= 2;

        let rank = if is_timed_3stage {
            None
        } else {
            let base_ok = is_base_met(&inventory, mission_score);
            Some(evaluate_standard_rank(
                base_ok,
                mission_score,
                mission.entry.silver_score,
                mission.entry.gold_score,
            ))
        };

        let mission_completed = match rank {
            Some(r) => r.is_bronze_or_better(),
            None => {
                if !mission.entry.stages.is_empty() {
                    stage1_cleared
                } else {
                    completed_deliverable_crafts >= 1
                }
            }
        };

        let min_crafts_first_round: usize = match mission.entry.mission_type {
            MissionType::FixedChain => 2 * deliverables_required.max(1) as usize,
            MissionType::LimitedMultiScore => 1,
            MissionType::FixedMulti => deliverables_required.max(1) as usize,
            MissionType::ScoreTimed3Stage => 0,
        };
        let is_gold = rank.is_some_and(MissionRank::is_gold);
        let first_round_gold = is_gold && crafts.len() <= min_crafts_first_round;
        let spare_recovery_gold = is_gold && crafts.len() > min_crafts_first_round;

        let all_max_quality = mission_completed
            && completed_deliverable_crafts > 0
            && max_quality_deliverable_crafts == completed_deliverable_crafts;

        let duty_charges_wasted = total_charges_unlocked.saturating_sub(total_duty_charges_spent);

        // Native protocol v2: send mission_end if client is still healthy
        if effective_policy.is_native()
            && !client_broken
            && let Some(c) = client_slot.as_mut()
        {
            let req_id = *next_req_id;
            *next_req_id += 1;
            let summary_payload = MissionEndSummaryPayload {
                deliverables_completed: final_deliv_have,
                deliverables_required,
                attempted_crafts: crafts.len() as u32,
                completed_crafts: completed_deliverable_crafts,
                max_quality_crafts: max_quality_deliverable_crafts,
                cumulative_quality_ratio_sum,
                timeout_aborted_crafts,
                duty_charges_spent: total_duty_charges_spent,
                duty_charges_wasted,
                mission_elapsed_sec,
                gcd_overrun_seconds,
                mission_score: Some(mission_score),
                rank: rank.map(|r| r.as_str().to_string()),
                stage_reached: Some(current_stage as u8),
            };
            if c.mission_end(
                req_id,
                &mission_ep_id,
                &mission.entry.id,
                episode_outcome.as_str(),
                &summary_payload,
                5000,
            )
            .is_err()
            {
                respawn_kill(client_slot, monitor);
            }
        }

        episodes.push(MissionEpisodeRecord {
            episode_idx: ep,
            outcome: episode_outcome,
            rank,
            mission_completed,
            blocked_at_intermediate: episode_outcome == MissionOutcome::BlockedAtIntermediate,
            all_max_quality,
            first_round_gold,
            spare_recovery_gold,
            mission_score,
            realtime_adjusted_mission_score: shadow_score,
            stage_reached: current_stage as u8,
            stage1_cleared,
            stage2_cleared,
            total_time_unlocked_sec,
            total_charges_unlocked,
            deliverables_completed: final_deliv_have,
            deliverables_required,
            attempted_crafts: crafts.len() as u32,
            completed_crafts: completed_deliverable_crafts,
            total_completed_crafts,
            max_quality_crafts: max_quality_deliverable_crafts,
            cumulative_quality_ratio_sum,
            timeout_aborted_crafts,
            duty_charges_spent: total_duty_charges_spent,
            duty_charges_wasted,
            supply_consumed,
            mission_elapsed_sec,
            gcd_overrun_seconds,
            realtime_adjusted_completed_crafts: rt_completed_crafts,
            realtime_adjusted_max_quality_crafts: rt_max_quality_crafts,
            realtime_adjusted_quality_sum: rt_quality_sum,
            crafts,
        });
    }

    if let Some(reason) = unsupported_reason {
        return unsupported_mission_result(mission, reason);
    }

    let macro_solve_wall_ms = if macro_cache_misses > 0 {
        Some(total_macro_solve_wall_ms)
    } else {
        None
    };

    let mut res = aggregate_mission_result(
        mission,
        scoring_rule,
        episodes,
        &all_step_reported_ms,
        &all_step_runner_ms,
        macro_cache_hits,
        macro_cache_misses,
        macro_solve_wall_ms,
        illegal_events,
    );
    if cfg.episode_range.is_some() {
        res.chunk_episode_range = Some([ep_start, ep_end]);
        res.raw_step_reported_ms = Some(all_step_reported_ms);
        res.raw_step_runner_ms = Some(all_step_runner_ms);
    }
    res
}

enum CraftExecResult {
    Unsupported(String),
    Finished(CraftEpisodeTrace),
}

fn classify_illegal_action_reason(
    mission_duty_action: MissionDutyActionKind,
    state: &SimState,
    spent_so_far: u8,
    remaining_before_craft: u8,
    act: Action,
) -> &'static str {
    match act {
        Action::StellarSteadyHand => {
            if mission_duty_action != MissionDutyActionKind::StellarSteadyHand {
                "wrong_duty_action_type"
            } else if state.steady_hand_charges == 0 || spent_so_far >= remaining_before_craft {
                "duty_charges_exhausted"
            } else {
                "action_not_legal"
            }
        }
        Action::MaterialMiracle => {
            if mission_duty_action != MissionDutyActionKind::MaterialMiracle {
                "wrong_duty_action_type"
            } else if state.material_miracle_left > 0 {
                "material_miracle_already_active"
            } else if state.material_miracle_charges == 0 || spent_so_far >= remaining_before_craft
            {
                "duty_charges_exhausted"
            } else {
                "action_not_legal"
            }
        }
        _ => "action_not_legal",
    }
}

#[allow(clippy::too_many_arguments)]
fn run_craft_step(
    client_slot: &mut Option<SolverClient>,
    monitor: &ProcWindowMonitor,
    client_broken: &mut bool,
    mission: &ResolvedMission,
    recipe: &ResolvedMissionRecipe,
    craft_recipe_spec: &crate::sim::RecipeSpec,
    craft_proto_case: &crate::protocol::ProtocolCase,
    craft_ep_id: &str,
    ep_idx: usize,
    craft_idx: usize,
    env_craft_seed: u64,
    solver_craft_seed: u64,
    hq_roll_seed: u64,
    effective_policy: EffectiveMissionPolicy,
    inventory: &BTreeMap<u32, u32>,
    supply_item_ids: &HashSet<u32>,
    remaining_duty_charges_before_craft: u8,
    allocated_charges: u8,
    completed_crafts_so_far: u32,
    max_quality_crafts_so_far: u32,
    deliverables_completed: u32,
    deliverables_required: u32,
    time_limit_ms: u64,
    ctx_rt: MissionContextRuntime,
    mission_elapsed_ms: &mut u64,
    gcd_overrun_seconds: &mut f64,
    cfg: &MissionRunConfig,
    next_req_id: &mut u64,
    all_step_reported_ms: &mut Vec<f64>,
    all_step_runner_ms: &mut Vec<f64>,
    illegal_events: &mut Vec<IllegalActionEvent>,
) -> CraftExecResult {
    let is_timed_3stage = mission.entry.mission_type == MissionType::ScoreTimed3Stage;
    let build_ctx = |elapsed_ms: u64, craft_ms: u64, spent_in_craft: u8| -> MissionContext {
        let rem_supply: BTreeMap<u32, u32> = inventory
            .iter()
            .filter(|(k, _)| supply_item_ids.contains(k))
            .map(|(&k, &v)| (k, v))
            .collect();
        let time_rem = if time_limit_ms > 0 {
            Some(time_limit_ms.saturating_sub(elapsed_ms) as f64 / 1000.0)
        } else {
            None
        };
        MissionContext {
            mission_id: mission.entry.id.clone(),
            mission_unit_id: mission.entry.mission_id,
            mission_episode_idx: ep_idx,
            craft_attempt_idx: craft_idx,
            recipe_role: recipe.role.as_str().to_string(),
            recipe_id: craft_recipe_spec.recipe_id,
            remaining_supply: rem_supply,
            inventory: inventory.clone(),
            remaining_duty_charges: remaining_duty_charges_before_craft
                .saturating_sub(spent_in_craft),
            duty_action: mission.entry.duty_action.action.as_str().to_string(),
            total_duty_charges: ctx_rt.total_charges_unlocked,
            time_limit_sec: ctx_rt.total_time_unlocked_sec,
            mission_elapsed_sec: elapsed_ms as f64 / 1000.0,
            time_remaining_sec: time_rem,
            completed_crafts: completed_crafts_so_far,
            max_quality_crafts: max_quality_crafts_so_far,
            deliverables_completed,
            deliverables_required,
            timing_model: mission.timing_spec.to_protocol(mission.timing_kind),
            mission_score: Some(ctx_rt.mission_score),
            current_stage: Some(ctx_rt.current_stage),
            current_multiplier_pct: Some(ctx_rt.current_multiplier_pct),
            bronze_score: if is_timed_3stage {
                None
            } else {
                Some(mission.entry.bronze_score)
            },
            silver_score: if is_timed_3stage {
                None
            } else {
                Some(mission.entry.silver_score)
            },
            gold_score: if is_timed_3stage {
                None
            } else {
                Some(mission.entry.gold_score)
            },
            next_stage_threshold: ctx_rt.next_stage_threshold,
            stages: mission.protocol_mission_spec.stages.clone(),
            mission_type: Some(mission.entry.mission_type.as_str().to_string()),
            craft_elapsed_sec: Some(craft_ms as f64 / 1000.0),
        }
    };

    let start_ctx = if effective_policy.is_native() {
        Some(build_ctx(*mission_elapsed_ms, 0, 0))
    } else {
        None
    };

    let overhead_sec = mission.timing_spec.craft_overhead_ms() as f64 / 1000.0;
    let start_t0 = Instant::now();
    let req_id = *next_req_id;
    *next_req_id += 1;
    let start_res = client_slot.as_mut().unwrap().episode_start_with_context(
        req_id,
        craft_ep_id,
        craft_proto_case,
        solver_craft_seed,
        start_ctx.as_ref(),
        cfg.prepare_timeout_ms,
    );
    let start_wall_sec = start_t0.elapsed().as_secs_f64();

    match start_res {
        Ok(resp) if !resp.ok => {
            respawn_kill(client_slot, monitor);
            *client_broken = true;
            push_illegal_event(
                illegal_events,
                &mission.entry.id,
                ep_idx,
                craft_idx,
                0,
                "<episode_start>",
                "episode_start_error",
            );
            return CraftExecResult::Finished(failed_craft_trace(
                craft_idx,
                recipe,
                craft_recipe_spec,
                allocated_charges,
                *mission_elapsed_ms as f64 / 1000.0,
                *gcd_overrun_seconds,
                true,
                false,
                "episode_start_error",
            ));
        }
        Ok(resp) if !resp.supported => {
            return CraftExecResult::Unsupported(
                resp.reason
                    .unwrap_or_else(|| "unsupported_by_solver".to_string()),
            );
        }
        Ok(_) => {}
        Err(RpcError::Timeout(_)) => {
            respawn_kill(client_slot, monitor);
            *client_broken = true;
            return CraftExecResult::Finished(failed_craft_trace(
                craft_idx,
                recipe,
                craft_recipe_spec,
                allocated_charges,
                *mission_elapsed_ms as f64 / 1000.0,
                *gcd_overrun_seconds,
                false,
                true,
                "prepare_timeout",
            ));
        }
        Err(_) => {
            respawn_kill(client_slot, monitor);
            *client_broken = true;
            push_illegal_event(
                illegal_events,
                &mission.entry.id,
                ep_idx,
                craft_idx,
                0,
                "<episode_start>",
                "protocol_error",
            );
            return CraftExecResult::Finished(failed_craft_trace(
                craft_idx,
                recipe,
                craft_recipe_spec,
                allocated_charges,
                *mission_elapsed_ms as f64 / 1000.0,
                *gcd_overrun_seconds,
                true,
                false,
                "protocol_error",
            ));
        }
    }

    // Track physical thinking window: step 1 sits inside the craft-opening overhead window;
    // for craft_idx > 0 (mission clock already running), any episode_start wall time exceeding
    // craft_overhead_sec counts as overrun and consumes the step 1 overhead window.
    let mut prev_window_sec = if craft_idx > 0 {
        let start_overrun = (start_wall_sec - overhead_sec).max(0.0);
        *gcd_overrun_seconds += start_overrun;
        (overhead_sec - start_wall_sec).max(0.0)
    } else {
        overhead_sec
    };

    let mut rng = EpisodeRng::from_seed(env_craft_seed);
    let mut hq_rng = SplitMix64::new(hq_roll_seed);
    let mut state = SimState::initial(craft_recipe_spec, &recipe.crafter_spec);
    let mut executed_actions: u16 = 0;
    let mut buff_actions: u16 = 0;
    let mut action_steps: u16 = 0;
    let mut craft_action_ms: u64 = 0;
    let mut timeout_aborted = false;
    let mut max_steps_hit = false;
    let mut illegal = false;
    let mut timeout = false;
    let mut skip_episode_end = false;
    let mut outcome_str = "incomplete";

    let step_timeout_ms = cfg.budget_ms.saturating_add(cfg.step_timeout_grace_ms);

    while !state.is_terminal(craft_recipe_spec) {
        if state.step > cfg.max_steps || executed_actions >= cfg.max_steps.saturating_mul(2) {
            max_steps_hit = true;
            outcome_str = "max_steps";
            break;
        }

        let legal = SimEngine::legal_actions(&state, craft_recipe_spec, &recipe.crafter_spec);
        if legal.is_empty() {
            outcome_str = "no_legal_actions";
            break;
        }

        let spent_so_far =
            charges_spent_in_craft(mission.entry.duty_action.action, allocated_charges, &state);
        let step_ctx = if effective_policy.is_native() {
            Some(build_ctx(*mission_elapsed_ms, craft_action_ms, spent_so_far))
        } else {
            None
        };

        let s_req_id = *next_req_id;
        *next_req_id += 1;
        let step_req = StepReq::new_with_mission_context(
            s_req_id,
            craft_ep_id,
            cfg.budget_ms,
            &state,
            &legal,
            step_ctx.as_ref(),
        );

        let step_t0 = Instant::now();
        let step_res = client_slot
            .as_mut()
            .unwrap()
            .step(&step_req, step_timeout_ms);
        let step_wall_sec = step_t0.elapsed().as_secs_f64();
        let step_wall_ms = step_wall_sec * 1000.0;

        match step_res {
            Ok(resp) => {
                if !resp.ok {
                    illegal = true;
                    outcome_str = "illegal_action";
                    push_illegal_event(
                        illegal_events,
                        &mission.entry.id,
                        ep_idx,
                        craft_idx,
                        state.step,
                        resp.action.as_deref().unwrap_or("<none>"),
                        "adapter_error",
                    );
                    break;
                }
                let reported_ms = resp
                    .solve_wall_us
                    .map(|us| us as f64 / 1000.0)
                    .unwrap_or(step_wall_ms);
                all_step_reported_ms.push(reported_ms);
                all_step_runner_ms.push(step_wall_ms);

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
                        timeout = true;
                        outcome_str = "timeout";
                    } else if is_no_action {
                        outcome_str = "no_action";
                    } else {
                        illegal = true;
                        outcome_str = "illegal_action";
                        push_illegal_event(
                            illegal_events,
                            &mission.entry.id,
                            ep_idx,
                            craft_idx,
                            state.step,
                            "<null>",
                            "missing_action",
                        );
                    }
                    break;
                };

                let Ok(act) = Action::from_str(act_name) else {
                    illegal = true;
                    outcome_str = "illegal_action";
                    push_illegal_event(
                        illegal_events,
                        &mission.entry.id,
                        ep_idx,
                        craft_idx,
                        state.step,
                        act_name,
                        "unknown_action",
                    );
                    break;
                };

                // Explicit cross-craft duty pool & action type guard in addition to SimEngine::is_legal
                let duty_overdraft = match act {
                    Action::StellarSteadyHand => {
                        mission.entry.duty_action.action != MissionDutyActionKind::StellarSteadyHand
                            || spent_so_far >= remaining_duty_charges_before_craft
                    }
                    Action::MaterialMiracle => {
                        mission.entry.duty_action.action != MissionDutyActionKind::MaterialMiracle
                            || spent_so_far >= remaining_duty_charges_before_craft
                    }
                    _ => false,
                };
                if duty_overdraft
                    || !SimEngine::is_legal(&state, craft_recipe_spec, &recipe.crafter_spec, act)
                {
                    let reason = classify_illegal_action_reason(
                        mission.entry.duty_action.action,
                        &state,
                        spent_so_far,
                        remaining_duty_charges_before_craft,
                        act,
                    );
                    illegal = true;
                    outcome_str = "illegal_action";
                    push_illegal_event(
                        illegal_events,
                        &mission.entry.id,
                        ep_idx,
                        craft_idx,
                        state.step,
                        act_name,
                        reason,
                    );
                    break;
                }

                // Advance primary mission clock (exact integer ms) and align shadow clock to prev_window_sec
                let act_ms = mission.timing_spec.duration_ms_for_action(act);
                let overrun = (step_wall_sec - prev_window_sec).max(0.0);
                *mission_elapsed_ms = mission_elapsed_ms.saturating_add(act_ms);
                *gcd_overrun_seconds += overrun;
                craft_action_ms = craft_action_ms.saturating_add(act_ms);
                prev_window_sec = act_ms as f64 / 1000.0;

                if act.animation_seconds() == 2 {
                    buff_actions += 1;
                } else {
                    action_steps += 1;
                }

                let out = SimEngine::step_stochastic(
                    &state,
                    craft_recipe_spec,
                    &recipe.crafter_spec,
                    act,
                    &mut rng,
                )
                .expect("action was verified legal");
                state = out.next_state;
                executed_actions += 1;

                if time_limit_ms > 0
                    && (*mission_elapsed_ms > time_limit_ms
                        || (*mission_elapsed_ms == time_limit_ms
                            && !state.is_terminal(craft_recipe_spec)))
                {
                    timeout_aborted = true;
                    outcome_str = "mission_time_expired";
                    break;
                }
            }
            Err(RpcError::Timeout(_)) => {
                timeout = true;
                outcome_str = "timeout";
                skip_episode_end = true;
                respawn_kill(client_slot, monitor);
                *client_broken = true;
                break;
            }
            Err(_) => {
                illegal = true;
                outcome_str = "protocol_error";
                skip_episode_end = true;
                push_illegal_event(
                    illegal_events,
                    &mission.entry.id,
                    ep_idx,
                    craft_idx,
                    state.step,
                    "<rpc>",
                    "protocol_error",
                );
                respawn_kill(client_slot, monitor);
                *client_broken = true;
                break;
            }
        }
    }

    let in_game_completed = !timeout_aborted
        && state.is_completed(craft_recipe_spec)
        && state.quality >= craft_recipe_spec.required_quality;
    let max_quality_reached = in_game_completed && state.quality >= craft_recipe_spec.target_quality;
    let quality_ratio = if in_game_completed {
        (f64::from(state.quality) / f64::from(craft_recipe_spec.max_quality.max(1))).min(1.0)
    } else {
        0.0
    };
    let collectability = if recipe.item_eval_kind.is_collectable() {
        Some(state.quality / 10)
    } else {
        None
    };
    let (hq_prob, hq_rolled) = evaluate_hq_roll(
        recipe.item_eval_kind,
        in_game_completed,
        state.quality,
        craft_recipe_spec.max_quality,
        &mut hq_rng,
    );

    if outcome_str == "incomplete" {
        if in_game_completed {
            outcome_str = "completed";
        } else if state.is_completed(craft_recipe_spec) {
            outcome_str = "failed_min_quality";
        } else if state.is_broken(craft_recipe_spec) {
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
            craft_ep_id,
            outcome_str,
            state.progress,
            state.quality,
            5000,
        )
        .is_err()
        {
            respawn_kill(client_slot, monitor);
            *client_broken = true;
        }
    }

    let spent = charges_spent_in_craft(mission.entry.duty_action.action, allocated_charges, &state);

    CraftExecResult::Finished(CraftEpisodeTrace {
        craft_idx,
        recipe_id: craft_recipe_spec.recipe_id,
        role: recipe.role,
        outcome: outcome_str.to_string(),
        in_game_completed,
        max_quality_reached,
        final_progress: state.progress,
        max_progress: craft_recipe_spec.max_progress,
        final_quality: state.quality,
        max_quality: craft_recipe_spec.max_quality,
        quality_ratio,
        collectability,
        hq_prob,
        hq_rolled,
        steps: executed_actions,
        buff_actions,
        action_steps,
        craft_sim_seconds: craft_action_ms as f64 / 1000.0,
        mission_elapsed_sec_at_finish: *mission_elapsed_ms as f64 / 1000.0,
        gcd_overrun_sec_at_finish: *gcd_overrun_seconds,
        duty_charges_allocated: allocated_charges,
        duty_charges_spent: spent,
        stage_at_finish: 0,
        multiplier_pct: 100,
        base_item_score: 0,
        awarded_score: 0,
        stage_advanced_to: None,
        time_refunded_sec: 0,
        charges_refunded: 0,
        timeout_aborted,
        max_steps_hit,
        illegal,
        timeout,
        macro_skipped: 0,
        macro_skipped_duty_actions: 0,
    })
}

#[allow(clippy::too_many_arguments)]
fn run_craft_macro(
    client_slot: &mut Option<SolverClient>,
    monitor: &ProcWindowMonitor,
    client_broken: &mut bool,
    macro_cache: &mut HashMap<MacroCacheKey, MacroCacheEntry>,
    macro_timeout_keys: &mut HashSet<MacroCacheKey>,
    macro_cache_hits: &mut usize,
    macro_cache_misses: &mut usize,
    total_macro_solve_wall_ms: &mut f64,
    mission: &ResolvedMission,
    recipe: &ResolvedMissionRecipe,
    craft_recipe_spec: &crate::sim::RecipeSpec,
    craft_proto_case: &crate::protocol::ProtocolCase,
    ep_idx: usize,
    craft_idx: usize,
    env_craft_seed: u64,
    hq_roll_seed: u64,
    allocated_charges: u8,
    time_limit_ms: u64,
    mission_elapsed_ms: &mut u64,
    gcd_overrun_seconds: &mut f64,
    cfg: &MissionRunConfig,
    next_req_id: &mut u64,
    illegal_events: &mut Vec<IllegalActionEvent>,
) -> CraftExecResult {
    let cache_key: MacroCacheKey = (
        craft_recipe_spec.recipe_id,
        craft_recipe_spec.stellar_steady_hand_charges,
        craft_recipe_spec.material_miracle_charges,
        mission.resolved_profile_key.clone(),
        recipe.crafter_spec.specialist,
    );

    let overhead_sec = mission.timing_spec.craft_overhead_ms() as f64 / 1000.0;

    let entry = if let Some(cached) = macro_cache.get(&cache_key) {
        *macro_cache_hits += 1;
        cached.clone()
    } else if macro_timeout_keys.contains(&cache_key) {
        // Deterministic solver-declared timeout short-circuit: do NOT count as a normal cache hit
        return CraftExecResult::Finished(failed_craft_trace(
            craft_idx,
            recipe,
            craft_recipe_spec,
            allocated_charges,
            *mission_elapsed_ms as f64 / 1000.0,
            *gcd_overrun_seconds,
            false,
            true,
            "timeout",
        ));
    } else {
        *macro_cache_misses += 1;
        let req_id = *next_req_id;
        *next_req_id += 1;
        let timeout_ms = cfg
            .macro_budget_ms
            .saturating_add(cfg.macro_timeout_grace_ms);
        let solve_t0 = Instant::now();
        let rpc_res = client_slot.as_mut().unwrap().solve_macro(
            req_id,
            craft_proto_case,
            cfg.macro_budget_ms,
            timeout_ms,
        );
        let solve_wall_sec = solve_t0.elapsed().as_secs_f64();
        *total_macro_solve_wall_ms += solve_wall_sec * 1000.0;

        if craft_idx > 0 {
            let macro_overrun = (solve_wall_sec - overhead_sec).max(0.0);
            *gcd_overrun_seconds += macro_overrun;
        }

        match rpc_res {
            Ok(resp) => {
                if !resp.ok {
                    push_illegal_event(
                        illegal_events,
                        &mission.entry.id,
                        ep_idx,
                        craft_idx,
                        0,
                        "<solve_macro>",
                        "adapter_error",
                    );
                    return CraftExecResult::Finished(failed_craft_trace(
                        craft_idx,
                        recipe,
                        craft_recipe_spec,
                        allocated_charges,
                        *mission_elapsed_ms as f64 / 1000.0,
                        *gcd_overrun_seconds,
                        true,
                        false,
                        "illegal_action",
                    ));
                }
                if !resp.supported {
                    return CraftExecResult::Unsupported(
                        resp.reason
                            .unwrap_or_else(|| "unsupported_by_solver".to_string()),
                    );
                }
                let is_graceful_timeout = resp.actions.is_empty()
                    && (resp.truncated == Some(true)
                        || resp.timed_out == Some(true)
                        || resp.reason.as_deref() == Some("timeout"));
                if is_graceful_timeout {
                    macro_timeout_keys.insert(cache_key);
                    return CraftExecResult::Finished(failed_craft_trace(
                        craft_idx,
                        recipe,
                        craft_recipe_spec,
                        allocated_charges,
                        *mission_elapsed_ms as f64 / 1000.0,
                        *gcd_overrun_seconds,
                        false,
                        true,
                        "timeout",
                    ));
                }

                let mut parsed = Vec::with_capacity(resp.actions.len());
                let mut unknown = false;
                let mut first_unknown = None;
                for name in &resp.actions {
                    match Action::from_str(name) {
                        Ok(a) => parsed.push(a),
                        Err(_) => {
                            unknown = true;
                            first_unknown = Some(name.clone());
                            break;
                        }
                    }
                }
                let built = MacroCacheEntry {
                    parsed_actions: parsed,
                    has_unknown_action: unknown,
                    first_unknown_action: first_unknown,
                };
                macro_cache.insert(cache_key, built.clone());
                built
            }
            Err(RpcError::Timeout(_)) => {
                respawn_kill(client_slot, monitor);
                *client_broken = true;
                return CraftExecResult::Finished(failed_craft_trace(
                    craft_idx,
                    recipe,
                    craft_recipe_spec,
                    allocated_charges,
                    *mission_elapsed_ms as f64 / 1000.0,
                    *gcd_overrun_seconds,
                    false,
                    true,
                    "timeout",
                ));
            }
            Err(_) => {
                push_illegal_event(
                    illegal_events,
                    &mission.entry.id,
                    ep_idx,
                    craft_idx,
                    0,
                    "<solve_macro>",
                    "protocol_error",
                );
                respawn_kill(client_slot, monitor);
                *client_broken = true;
                return CraftExecResult::Finished(failed_craft_trace(
                    craft_idx,
                    recipe,
                    craft_recipe_spec,
                    allocated_charges,
                    *mission_elapsed_ms as f64 / 1000.0,
                    *gcd_overrun_seconds,
                    true,
                    false,
                    "protocol_error",
                ));
            }
        }
    };

    if entry.has_unknown_action {
        push_illegal_event(
            illegal_events,
            &mission.entry.id,
            ep_idx,
            craft_idx,
            0,
            entry
                .first_unknown_action
                .as_deref()
                .unwrap_or("<unknown>"),
            "unknown_action",
        );
        return CraftExecResult::Finished(failed_craft_trace(
            craft_idx,
            recipe,
            craft_recipe_spec,
            allocated_charges,
            *mission_elapsed_ms as f64 / 1000.0,
            *gcd_overrun_seconds,
            true,
            false,
            "illegal_action",
        ));
    }

    let mut rng = EpisodeRng::from_seed(env_craft_seed);
    let mut hq_rng = SplitMix64::new(hq_roll_seed);
    let mut state = SimState::initial(craft_recipe_spec, &recipe.crafter_spec);
    let mut executed_actions: u16 = 0;
    let mut buff_actions: u16 = 0;
    let mut action_steps: u16 = 0;
    let mut craft_action_ms: u64 = 0;
    let mut skipped = 0usize;
    let mut skipped_duty = 0usize;
    let mut max_steps_hit = false;
    let mut timeout_aborted = false;

    for &act in &entry.parsed_actions {
        if state.is_terminal(craft_recipe_spec) {
            break;
        }
        if state.step > cfg.max_steps || executed_actions >= cfg.max_steps.saturating_mul(2) {
            max_steps_hit = true;
            break;
        }
        if !SimEngine::is_legal(&state, craft_recipe_spec, &recipe.crafter_spec, act) {
            skipped += 1;
            if matches!(act, Action::StellarSteadyHand | Action::MaterialMiracle) {
                skipped_duty += 1;
            }
            continue;
        }

        let act_ms = mission.timing_spec.duration_ms_for_action(act);
        *mission_elapsed_ms = mission_elapsed_ms.saturating_add(act_ms);
        craft_action_ms = craft_action_ms.saturating_add(act_ms);
        if act.animation_seconds() == 2 {
            buff_actions += 1;
        } else {
            action_steps += 1;
        }

        let out = SimEngine::step_stochastic(
            &state,
            craft_recipe_spec,
            &recipe.crafter_spec,
            act,
            &mut rng,
        )
        .expect("macro action verified legal");
        state = out.next_state;
        executed_actions += 1;

        if time_limit_ms > 0
            && (*mission_elapsed_ms > time_limit_ms
                || (*mission_elapsed_ms == time_limit_ms
                    && !state.is_terminal(craft_recipe_spec)))
        {
            timeout_aborted = true;
            break;
        }
    }

    let in_game_completed = !timeout_aborted
        && state.is_completed(craft_recipe_spec)
        && state.quality >= craft_recipe_spec.required_quality;
    let max_quality_reached = in_game_completed && state.quality >= craft_recipe_spec.target_quality;
    let quality_ratio = if in_game_completed {
        (f64::from(state.quality) / f64::from(craft_recipe_spec.max_quality.max(1))).min(1.0)
    } else {
        0.0
    };
    let collectability = if recipe.item_eval_kind.is_collectable() {
        Some(state.quality / 10)
    } else {
        None
    };
    let (hq_prob, hq_rolled) = evaluate_hq_roll(
        recipe.item_eval_kind,
        in_game_completed,
        state.quality,
        craft_recipe_spec.max_quality,
        &mut hq_rng,
    );

    let outcome = if timeout_aborted {
        "mission_time_expired"
    } else if in_game_completed {
        "completed"
    } else if state.is_completed(craft_recipe_spec) {
        "failed_min_quality"
    } else if state.is_broken(craft_recipe_spec) {
        "failed"
    } else if max_steps_hit {
        "max_steps"
    } else {
        "incomplete"
    };

    let spent = charges_spent_in_craft(mission.entry.duty_action.action, allocated_charges, &state);

    CraftExecResult::Finished(CraftEpisodeTrace {
        craft_idx,
        recipe_id: craft_recipe_spec.recipe_id,
        role: recipe.role,
        outcome: outcome.to_string(),
        in_game_completed,
        max_quality_reached,
        final_progress: state.progress,
        max_progress: craft_recipe_spec.max_progress,
        final_quality: state.quality,
        max_quality: craft_recipe_spec.max_quality,
        quality_ratio,
        collectability,
        hq_prob,
        hq_rolled,
        steps: executed_actions,
        buff_actions,
        action_steps,
        craft_sim_seconds: craft_action_ms as f64 / 1000.0,
        mission_elapsed_sec_at_finish: *mission_elapsed_ms as f64 / 1000.0,
        gcd_overrun_sec_at_finish: *gcd_overrun_seconds,
        duty_charges_allocated: allocated_charges,
        duty_charges_spent: spent,
        stage_at_finish: 0,
        multiplier_pct: 100,
        base_item_score: 0,
        awarded_score: 0,
        stage_advanced_to: None,
        time_refunded_sec: 0,
        charges_refunded: 0,
        timeout_aborted,
        max_steps_hit,
        illegal: false,
        timeout: false,
        macro_skipped: skipped,
        macro_skipped_duty_actions: skipped_duty,
    })
}

fn build_macro_cache_key(
    mission: &ResolvedMission,
    recipe: &ResolvedMissionRecipe,
    allocated_charges: u8,
) -> MacroCacheKey {
    let (ssh, mm) = match mission.entry.duty_action.action {
        MissionDutyActionKind::StellarSteadyHand => (allocated_charges, 0),
        MissionDutyActionKind::MaterialMiracle => (0, allocated_charges),
    };
    (
        recipe.recipe_spec.recipe_id,
        ssh,
        mm,
        mission.resolved_profile_key.clone(),
        recipe.crafter_spec.specialist,
    )
}

fn charges_spent_in_craft(action: MissionDutyActionKind, allocated: u8, state: &SimState) -> u8 {
    let rem = match action {
        MissionDutyActionKind::StellarSteadyHand => state.steady_hand_charges,
        MissionDutyActionKind::MaterialMiracle => state.material_miracle_charges,
    };
    allocated.saturating_sub(rem)
}

fn has_ingredients(inv: &BTreeMap<u32, u32>, recipe: &ResolvedMissionRecipe) -> bool {
    recipe
        .ingredients
        .iter()
        .all(|g| inv.get(&g.item_id).copied().unwrap_or(0) >= g.amount)
}

fn select_next_recipe<'a>(
    mission: &'a ResolvedMission,
    inv: &BTreeMap<u32, u32>,
) -> Option<&'a ResolvedMissionRecipe> {
    match mission.entry.mission_type {
        MissionType::FixedChain => {
            let final_r = mission.recipes.iter().find(|r| r.role == RecipeRole::Final)?;
            if has_ingredients(inv, final_r) {
                return Some(final_r);
            }
            let inter_r = mission
                .recipes
                .iter()
                .find(|r| r.role == RecipeRole::Intermediate)?;
            if has_ingredients(inv, inter_r) {
                return Some(inter_r);
            }
            None
        }
        MissionType::FixedMulti
        | MissionType::LimitedMultiScore
        | MissionType::ScoreTimed3Stage => {
            let rep = mission.recipes.first()?;
            if has_ingredients(inv, rep) {
                Some(rep)
            } else {
                None
            }
        }
    }
}

fn estimate_remaining_crafts(
    mission: &ResolvedMission,
    inv: &BTreeMap<u32, u32>,
    next_recipe: &ResolvedMissionRecipe,
    deliv_have: u32,
) -> u32 {
    let deliv_req = mission
        .entry
        .deliverables
        .first()
        .map(|d| d.required_qty)
        .unwrap_or(0);
    let supply_crafts_left = next_recipe
        .ingredients
        .iter()
        .map(|g| inv.get(&g.item_id).copied().unwrap_or(0) / g.amount.max(1))
        .min()
        .unwrap_or(1);

    match mission.entry.mission_type {
        MissionType::FixedChain => {
            let rem_final = deliv_req.saturating_sub(deliv_have).max(1);
            if next_recipe.role == RecipeRole::Intermediate {
                rem_final.saturating_add(1)
            } else {
                rem_final
            }
        }
        MissionType::FixedMulti => deliv_req
            .saturating_sub(deliv_have)
            .min(supply_crafts_left)
            .max(1),
        MissionType::LimitedMultiScore => supply_crafts_left.max(1),
        MissionType::ScoreTimed3Stage => u32::MAX,
    }
}

fn respawn_kill(client_slot: &mut Option<SolverClient>, monitor: &ProcWindowMonitor) {
    monitor.retire_current_process();
    if let Some(mut c) = client_slot.take() {
        c.kill_tree();
    }
}

fn aborted_episode(
    ep: usize,
    is_timed_3stage: bool,
    deliverables_required: u32,
    initial_time_limit_sec: u32,
    total_charges: u8,
) -> MissionEpisodeRecord {
    MissionEpisodeRecord {
        episode_idx: ep,
        outcome: MissionOutcome::AbortedError,
        rank: if is_timed_3stage {
            None
        } else {
            Some(MissionRank::Failed)
        },
        mission_completed: false,
        blocked_at_intermediate: false,
        all_max_quality: false,
        first_round_gold: false,
        spare_recovery_gold: false,
        mission_score: 0,
        realtime_adjusted_mission_score: 0,
        stage_reached: 0,
        stage1_cleared: false,
        stage2_cleared: false,
        total_time_unlocked_sec: initial_time_limit_sec,
        total_charges_unlocked: total_charges,
        deliverables_completed: 0,
        deliverables_required,
        attempted_crafts: 0,
        completed_crafts: 0,
        total_completed_crafts: 0,
        max_quality_crafts: 0,
        cumulative_quality_ratio_sum: 0.0,
        timeout_aborted_crafts: 0,
        duty_charges_spent: 0,
        duty_charges_wasted: total_charges,
        supply_consumed: 0,
        mission_elapsed_sec: 0.0,
        gcd_overrun_seconds: 0.0,
        realtime_adjusted_completed_crafts: 0,
        realtime_adjusted_max_quality_crafts: 0,
        realtime_adjusted_quality_sum: 0.0,
        crafts: Vec::new(),
    }
}

#[allow(clippy::too_many_arguments)]
fn failed_craft_trace(
    craft_idx: usize,
    recipe: &ResolvedMissionRecipe,
    spec: &crate::sim::RecipeSpec,
    allocated: u8,
    mission_elapsed_sec: f64,
    gcd_overrun_sec: f64,
    illegal: bool,
    timeout: bool,
    outcome: &str,
) -> CraftEpisodeTrace {
    CraftEpisodeTrace {
        craft_idx,
        recipe_id: spec.recipe_id,
        role: recipe.role,
        outcome: outcome.to_string(),
        in_game_completed: false,
        max_quality_reached: false,
        final_progress: 0,
        max_progress: spec.max_progress,
        final_quality: 0,
        max_quality: spec.max_quality,
        quality_ratio: 0.0,
        collectability: if recipe.item_eval_kind.is_collectable() {
            Some(0)
        } else {
            None
        },
        hq_prob: 0.0,
        hq_rolled: false,
        steps: 0,
        buff_actions: 0,
        action_steps: 0,
        craft_sim_seconds: 0.0,
        mission_elapsed_sec_at_finish: mission_elapsed_sec,
        gcd_overrun_sec_at_finish: gcd_overrun_sec,
        duty_charges_allocated: allocated,
        duty_charges_spent: 0,
        stage_at_finish: 0,
        multiplier_pct: 100,
        base_item_score: 0,
        awarded_score: 0,
        stage_advanced_to: None,
        time_refunded_sec: 0,
        charges_refunded: 0,
        timeout_aborted: false,
        max_steps_hit: false,
        illegal,
        timeout,
        macro_skipped: 0,
        macro_skipped_duty_actions: 0,
    }
}

fn unsupported_mission_result(mission: &ResolvedMission, reason: String) -> MissionResult {
    MissionResult {
        id: mission.entry.id.clone(),
        mission_id: mission.entry.mission_id,
        name_zh: mission.entry.name_zh.clone(),
        name_en: mission.entry.name_en.clone(),
        planet: mission.entry.planet.clone(),
        patch: mission.entry.patch.clone(),
        category: mission.entry.category.clone(),
        mission_type: mission.entry.mission_type,
        scoring_rule: ScoringRule::OfficialCn755V1,
        time_limit_sec: mission.entry.time_limit_sec,
        duty_action: mission.entry.duty_action.action,
        total_duty_charges: mission.entry.duty_action.total_charges,
        crafter_profile: mission.resolved_profile_key.clone(),
        splendorous_good_bonus: mission.splendorous_good_bonus,
        supported: false,
        unsupported_reason: Some(reason),
        episodes_run: 0,
        gold_rate: 0.0,
        silver_or_better_rate: 0.0,
        bronze_or_better_rate: 0.0,
        mission_fail_rate: 0.0,
        first_round_gold_rate: 0.0,
        spare_recovery_gold_rate: 0.0,
        mean_mission_score: 0.0,
        realtime_adjusted_mission_score_mean: 0.0,
        stage1_clear_rate: 0.0,
        stage2_clear_rate: 0.0,
        mean_total_time_unlocked_sec: 0.0,
        mean_total_charges_unlocked: 0.0,
        mission_completion_rate: 0.0,
        intermediate_block_rate: 0.0,
        out_of_supply_rate: 0.0,
        all_max_quality_rate: 0.0,
        attempted_crafts_mean: 0.0,
        completed_crafts_mean: 0.0,
        total_completed_crafts_mean: 0.0,
        max_quality_crafts_mean: 0.0,
        cumulative_quality_ratio_sum_mean: 0.0,
        final_mean_quality_ratio: 0.0,
        per_craft_max_quality_rates: Vec::new(),
        per_craft_duty_charges_spent_mean: Vec::new(),
        per_recipe_stats: Vec::new(),
        duty_charges_spent_mean: 0.0,
        duty_charges_wasted_mean: 0.0,
        supply_consumed_mean: 0.0,
        timeout_aborted_crafts_mean: 0.0,
        timeout_abort_rate: 0.0,
        mean_mission_elapsed_sec: 0.0,
        mean_craft_sim_seconds: 0.0,
        mean_craft_steps: 0.0,
        gcd_overrun_seconds_mean: 0.0,
        realtime_adjusted_completed_crafts_mean: 0.0,
        realtime_adjusted_max_quality_crafts_mean: 0.0,
        realtime_adjusted_quality_sum_mean: 0.0,
        step_ms_mean: 0.0,
        runner_mean_step_ms: 0.0,
        runner_step_ms_p50: 0.0,
        runner_step_ms_p95: 0.0,
        macro_cache_hits: 0,
        macro_cache_misses: 0,
        macro_solve_wall_ms: None,
        macro_skipped_actions_mean: 0.0,
        macro_skipped_duty_actions_mean: 0.0,
        illegal_count: 0,
        illegal_events: Vec::new(),
        timeout_count: 0,
        max_steps_hits: 0,
        peak_rss_mib: 0.0,
        cpu_core_ms_per_mission: 0.0,
        cpu_pct: 0.0,
        max_threads: 0,
        episodes: Vec::new(),
        chunk_episode_range: None,
        raw_step_reported_ms: None,
        raw_step_runner_ms: None,
    }
}

#[allow(clippy::too_many_arguments)]
fn aggregate_mission_result(
    mission: &ResolvedMission,
    scoring_rule: ScoringRule,
    episodes: Vec<MissionEpisodeRecord>,
    step_reported_ms: &[f64],
    step_runner_ms: &[f64],
    macro_cache_hits: usize,
    macro_cache_misses: usize,
    macro_solve_wall_ms: Option<f64>,
    illegal_events: Vec<IllegalActionEvent>,
) -> MissionResult {
    let n = episodes.len();
    let nf = n.max(1) as f64;

    let gold_rate = episodes
        .iter()
        .filter(|e| e.rank.is_some_and(MissionRank::is_gold))
        .count() as f64
        / nf;
    let silver_or_better_rate = episodes
        .iter()
        .filter(|e| e.rank.is_some_and(MissionRank::is_silver_or_better))
        .count() as f64
        / nf;
    let bronze_or_better_rate = episodes
        .iter()
        .filter(|e| e.rank.is_some_and(MissionRank::is_bronze_or_better))
        .count() as f64
        / nf;
    let mission_completion_rate = episodes.iter().filter(|e| e.mission_completed).count() as f64 / nf;
    let mission_fail_rate = episodes.iter().filter(|e| !e.mission_completed).count() as f64 / nf;
    let first_round_gold_rate = episodes.iter().filter(|e| e.first_round_gold).count() as f64 / nf;
    let spare_recovery_gold_rate =
        episodes.iter().filter(|e| e.spare_recovery_gold).count() as f64 / nf;
    let mean_mission_score = episodes
        .iter()
        .map(|e| f64::from(e.mission_score))
        .sum::<f64>()
        / nf;
    let realtime_adjusted_mission_score_mean = episodes
        .iter()
        .map(|e| f64::from(e.realtime_adjusted_mission_score))
        .sum::<f64>()
        / nf;
    let stage1_clear_rate = episodes.iter().filter(|e| e.stage1_cleared).count() as f64 / nf;
    let stage2_clear_rate = episodes.iter().filter(|e| e.stage2_cleared).count() as f64 / nf;
    let mean_total_time_unlocked_sec = episodes
        .iter()
        .map(|e| f64::from(e.total_time_unlocked_sec))
        .sum::<f64>()
        / nf;
    let mean_total_charges_unlocked = episodes
        .iter()
        .map(|e| f64::from(e.total_charges_unlocked))
        .sum::<f64>()
        / nf;

    let intermediate_block_rate =
        episodes.iter().filter(|e| e.blocked_at_intermediate).count() as f64 / nf;
    let out_of_supply_rate = episodes
        .iter()
        .filter(|e| e.outcome == MissionOutcome::OutOfSupply)
        .count() as f64
        / nf;
    let all_max_quality_rate = episodes.iter().filter(|e| e.all_max_quality).count() as f64 / nf;
    let attempted_crafts_mean =
        episodes.iter().map(|e| f64::from(e.attempted_crafts)).sum::<f64>() / nf;
    let completed_crafts_mean =
        episodes.iter().map(|e| f64::from(e.completed_crafts)).sum::<f64>() / nf;
    let total_completed_crafts_mean = episodes
        .iter()
        .map(|e| f64::from(e.total_completed_crafts))
        .sum::<f64>()
        / nf;
    let max_quality_crafts_mean =
        episodes.iter().map(|e| f64::from(e.max_quality_crafts)).sum::<f64>() / nf;
    let cumulative_quality_ratio_sum_mean = episodes
        .iter()
        .map(|e| e.cumulative_quality_ratio_sum)
        .sum::<f64>()
        / nf;
    let final_mean_quality_ratio = episodes
        .iter()
        .map(|e| {
            if e.completed_crafts > 0 {
                e.cumulative_quality_ratio_sum / f64::from(e.completed_crafts)
            } else {
                0.0
            }
        })
        .sum::<f64>()
        / nf;

    let max_idx = episodes.iter().map(|e| e.crafts.len()).max().unwrap_or(0);
    let mut per_craft_max_quality_rates = Vec::with_capacity(max_idx);
    let mut per_craft_duty_charges_spent_mean = Vec::with_capacity(max_idx);
    for idx in 0..max_idx {
        let mut cnt = 0usize;
        let mut mq = 0usize;
        let mut spent_sum = 0.0f64;
        for e in &episodes {
            if let Some(a) = e.crafts.get(idx) {
                cnt += 1;
                if a.max_quality_reached {
                    mq += 1;
                }
                spent_sum += f64::from(a.duty_charges_spent);
            }
        }
        let denom = cnt.max(1) as f64;
        per_craft_max_quality_rates.push(mq as f64 / denom);
        per_craft_duty_charges_spent_mean.push(spent_sum / denom);
    }

    let mut per_recipe_stats: Vec<MissionRecipeStats> = Vec::with_capacity(mission.recipes.len());
    for rec in &mission.recipes {
        let rid = rec.recipe_spec.recipe_id;
        let role = rec.role;
        let mut attempts = 0usize;
        let mut completions = 0usize;
        let mut max_q_hits = 0usize;
        let mut q_ratio_sum = 0.0f64;
        let mut spent_sum = 0.0f64;
        let mut episodes_reaching = 0usize;
        for e in &episodes {
            let mut reached = false;
            for a in &e.crafts {
                if a.recipe_id == rid && a.role == role {
                    reached = true;
                    attempts += 1;
                    if a.in_game_completed {
                        completions += 1;
                    }
                    if a.max_quality_reached {
                        max_q_hits += 1;
                    }
                    q_ratio_sum += a.quality_ratio;
                    spent_sum += f64::from(a.duty_charges_spent);
                }
            }
            if reached {
                episodes_reaching += 1;
            }
        }
        let att_denom = attempts.max(1) as f64;
        per_recipe_stats.push(MissionRecipeStats {
            recipe_id: rid,
            role,
            attempts,
            completions,
            arrival_rate: episodes_reaching as f64 / nf,
            completion_rate: if attempts > 0 {
                completions as f64 / att_denom
            } else {
                0.0
            },
            max_quality_rate: if attempts > 0 {
                max_q_hits as f64 / att_denom
            } else {
                0.0
            },
            mean_quality_ratio: if attempts > 0 {
                q_ratio_sum / att_denom
            } else {
                0.0
            },
            mean_duty_charges_spent: if attempts > 0 {
                spent_sum / att_denom
            } else {
                0.0
            },
        });
    }

    let duty_charges_spent_mean =
        episodes.iter().map(|e| f64::from(e.duty_charges_spent)).sum::<f64>() / nf;
    let duty_charges_wasted_mean =
        episodes.iter().map(|e| f64::from(e.duty_charges_wasted)).sum::<f64>() / nf;
    let supply_consumed_mean =
        episodes.iter().map(|e| f64::from(e.supply_consumed)).sum::<f64>() / nf;
    let timeout_aborted_crafts_mean = episodes
        .iter()
        .map(|e| f64::from(e.timeout_aborted_crafts))
        .sum::<f64>()
        / nf;
    let timeout_abort_rate = episodes
        .iter()
        .filter(|e| e.timeout_aborted_crafts > 0)
        .count() as f64
        / nf;
    let mean_mission_elapsed_sec =
        episodes.iter().map(|e| e.mission_elapsed_sec).sum::<f64>() / nf;

    let mut total_attempts = 0usize;
    let mut total_sim_sec = 0.0f64;
    let mut total_steps = 0usize;
    let mut total_macro_skipped = 0usize;
    let mut total_macro_skipped_duty = 0usize;
    let mut illegal_count = 0usize;
    let mut timeout_count = 0usize;
    let mut max_steps_hits = 0u64;
    for e in &episodes {
        for a in &e.crafts {
            total_attempts += 1;
            total_sim_sec += a.craft_sim_seconds;
            total_steps += usize::from(a.steps);
            total_macro_skipped += a.macro_skipped;
            total_macro_skipped_duty += a.macro_skipped_duty_actions;
            if a.illegal {
                illegal_count += 1;
            }
            if a.timeout {
                timeout_count += 1;
            }
            if a.max_steps_hit {
                max_steps_hits += 1;
            }
        }
    }
    let att_f = total_attempts.max(1) as f64;
    let mean_craft_sim_seconds = if total_attempts > 0 {
        total_sim_sec / att_f
    } else {
        0.0
    };
    let mean_craft_steps = if total_attempts > 0 {
        total_steps as f64 / att_f
    } else {
        0.0
    };
    let macro_skipped_actions_mean = if total_attempts > 0 {
        total_macro_skipped as f64 / att_f
    } else {
        0.0
    };
    let macro_skipped_duty_actions_mean = if total_attempts > 0 {
        total_macro_skipped_duty as f64 / att_f
    } else {
        0.0
    };

    let gcd_overrun_seconds_mean =
        episodes.iter().map(|e| e.gcd_overrun_seconds).sum::<f64>() / nf;
    let realtime_adjusted_completed_crafts_mean = episodes
        .iter()
        .map(|e| f64::from(e.realtime_adjusted_completed_crafts))
        .sum::<f64>()
        / nf;
    let realtime_adjusted_max_quality_crafts_mean = episodes
        .iter()
        .map(|e| f64::from(e.realtime_adjusted_max_quality_crafts))
        .sum::<f64>()
        / nf;
    let realtime_adjusted_quality_sum_mean = episodes
        .iter()
        .map(|e| e.realtime_adjusted_quality_sum)
        .sum::<f64>()
        / nf;

    let step_ms_mean = if step_reported_ms.is_empty() {
        0.0
    } else {
        step_reported_ms.iter().sum::<f64>() / step_reported_ms.len() as f64
    };
    let runner_mean_step_ms = if step_runner_ms.is_empty() {
        0.0
    } else {
        step_runner_ms.iter().sum::<f64>() / step_runner_ms.len() as f64
    };
    let mut sorted_runner = step_runner_ms.to_vec();
    sorted_runner.sort_by(|a, b| a.total_cmp(b));
    let runner_step_ms_p50 = percentile(&sorted_runner, 0.50);
    let runner_step_ms_p95 = percentile(&sorted_runner, 0.95);

    MissionResult {
        id: mission.entry.id.clone(),
        mission_id: mission.entry.mission_id,
        name_zh: mission.entry.name_zh.clone(),
        name_en: mission.entry.name_en.clone(),
        planet: mission.entry.planet.clone(),
        patch: mission.entry.patch.clone(),
        category: mission.entry.category.clone(),
        mission_type: mission.entry.mission_type,
        scoring_rule,
        time_limit_sec: mission.entry.time_limit_sec,
        duty_action: mission.entry.duty_action.action,
        total_duty_charges: mission.entry.duty_action.total_charges,
        crafter_profile: mission.resolved_profile_key.clone(),
        splendorous_good_bonus: mission.splendorous_good_bonus,
        supported: true,
        unsupported_reason: None,
        episodes_run: n,
        gold_rate,
        silver_or_better_rate,
        bronze_or_better_rate,
        mission_fail_rate,
        first_round_gold_rate,
        spare_recovery_gold_rate,
        mean_mission_score,
        realtime_adjusted_mission_score_mean,
        stage1_clear_rate,
        stage2_clear_rate,
        mean_total_time_unlocked_sec,
        mean_total_charges_unlocked,
        mission_completion_rate,
        intermediate_block_rate,
        out_of_supply_rate,
        all_max_quality_rate,
        attempted_crafts_mean,
        completed_crafts_mean,
        total_completed_crafts_mean,
        max_quality_crafts_mean,
        cumulative_quality_ratio_sum_mean,
        final_mean_quality_ratio,
        per_craft_max_quality_rates,
        per_craft_duty_charges_spent_mean,
        per_recipe_stats,
        duty_charges_spent_mean,
        duty_charges_wasted_mean,
        supply_consumed_mean,
        timeout_aborted_crafts_mean,
        timeout_abort_rate,
        mean_mission_elapsed_sec,
        mean_craft_sim_seconds,
        mean_craft_steps,
        gcd_overrun_seconds_mean,
        realtime_adjusted_completed_crafts_mean,
        realtime_adjusted_max_quality_crafts_mean,
        realtime_adjusted_quality_sum_mean,
        step_ms_mean,
        runner_mean_step_ms,
        runner_step_ms_p50,
        runner_step_ms_p95,
        macro_cache_hits,
        macro_cache_misses,
        macro_solve_wall_ms,
        macro_skipped_actions_mean,
        macro_skipped_duty_actions_mean,
        illegal_count,
        illegal_events,
        timeout_count,
        max_steps_hits,
        peak_rss_mib: 0.0,
        cpu_core_ms_per_mission: 0.0,
        cpu_pct: 0.0,
        max_threads: 0,
        episodes,
        chunk_episode_range: None,
        raw_step_reported_ms: None,
        raw_step_runner_ms: None,
    }
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((sorted.len() - 1) as f64 * p).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

fn summarize_group(items: &[&MissionResult]) -> MissionGroupSummary {
    let mission_count = items.len();
    let sup: Vec<&&MissionResult> = items.iter().filter(|m| m.supported).collect();
    let supported_count = sup.len();
    let unsupported_count = mission_count - supported_count;
    let sf = supported_count.max(1) as f64;

    let std_sup: Vec<&&MissionResult> = sup
        .iter()
        .copied()
        .filter(|m| m.mission_type != MissionType::ScoreTimed3Stage)
        .collect();
    let timed_sup: Vec<&&MissionResult> = sup
        .iter()
        .copied()
        .filter(|m| m.mission_type == MissionType::ScoreTimed3Stage)
        .collect();

    let mean_of = |f: fn(&MissionResult) -> f64| -> f64 {
        if supported_count == 0 {
            0.0
        } else {
            sup.iter().map(|m| f(m)).sum::<f64>() / sf
        }
    };
    let mean_of_subset = |subset: &[&&MissionResult], f: fn(&MissionResult) -> f64| -> f64 {
        if subset.is_empty() {
            0.0
        } else {
            subset.iter().map(|m| f(m)).sum::<f64>() / subset.len() as f64
        }
    };

    MissionGroupSummary {
        mission_count,
        supported_count,
        unsupported_count,
        mean_mission_completion_rate: mean_of(|m| m.mission_completion_rate),
        mean_mission_fail_rate: mean_of(|m| m.mission_fail_rate),
        mean_gold_rate: mean_of_subset(&std_sup, |m| m.gold_rate),
        mean_silver_or_better_rate: mean_of_subset(&std_sup, |m| m.silver_or_better_rate),
        mean_bronze_or_better_rate: mean_of_subset(&std_sup, |m| m.bronze_or_better_rate),
        mean_mission_score: mean_of(|m| m.mean_mission_score),
        mean_realtime_adjusted_mission_score: mean_of(|m| m.realtime_adjusted_mission_score_mean),
        mean_stage1_clear_rate: mean_of_subset(&timed_sup, |m| m.stage1_clear_rate),
        mean_stage2_clear_rate: mean_of_subset(&timed_sup, |m| m.stage2_clear_rate),
        mean_intermediate_block_rate: mean_of(|m| m.intermediate_block_rate),
        mean_all_max_quality_rate: mean_of(|m| m.all_max_quality_rate),
        mean_completed_crafts: mean_of(|m| m.completed_crafts_mean),
        mean_max_quality_crafts: mean_of(|m| m.max_quality_crafts_mean),
        mean_cumulative_quality_ratio_sum: mean_of(|m| m.cumulative_quality_ratio_sum_mean),
        mean_timeout_abort_rate: mean_of(|m| m.timeout_abort_rate),
        mean_duty_charges_wasted: mean_of(|m| m.duty_charges_wasted_mean),
        mean_gcd_overrun_seconds: mean_of(|m| m.gcd_overrun_seconds_mean),
        mean_realtime_adjusted_completed_crafts: mean_of(|m| {
            m.realtime_adjusted_completed_crafts_mean
        }),
        mean_realtime_adjusted_max_quality_crafts: mean_of(|m| {
            m.realtime_adjusted_max_quality_crafts_mean
        }),
        mean_realtime_adjusted_quality_sum: mean_of(|m| m.realtime_adjusted_quality_sum_mean),
        max_peak_rss_mib: items
            .iter()
            .map(|m| m.peak_rss_mib)
            .fold(0.0f64, f64::max),
        total_cpu_core_ms: items.iter().map(|m| m.cpu_core_ms_per_mission).sum(),
        max_threads: items.iter().map(|m| m.max_threads).max().unwrap_or(0),
    }
}

fn build_mission_summary(per_mission: &[MissionResult]) -> MissionReportSummary {
    let refs: Vec<&MissionResult> = per_mission.iter().collect();
    let overall = summarize_group(&refs);

    let mut cat_groups: BTreeMap<String, Vec<&MissionResult>> = BTreeMap::new();
    let mut type_groups: BTreeMap<String, Vec<&MissionResult>> = BTreeMap::new();
    for m in per_mission {
        cat_groups.entry(m.category.clone()).or_default().push(m);
        type_groups
            .entry(m.mission_type.as_str().to_string())
            .or_default()
            .push(m);
    }

    let by_category = cat_groups
        .into_iter()
        .map(|(k, v)| (k, summarize_group(&v)))
        .collect();
    let by_mission_type = type_groups
        .into_iter()
        .map(|(k, v)| (k, summarize_group(&v)))
        .collect();

    MissionReportSummary {
        overall,
        by_category,
        by_mission_type,
    }
}
