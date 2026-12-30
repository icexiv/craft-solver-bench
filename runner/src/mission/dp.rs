use anyhow::{Result, anyhow};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap};
use std::hash::{BuildHasherDefault, Hasher};
use std::path::Path;
use std::time::Instant;

/// Zero-dependency deterministic FxHasher (same multiplier as `rustc-hash`) for fast DP memo tables.
#[derive(Default)]
struct FxHasher {
    hash: u64,
}

impl FxHasher {
    const K: u64 = 0x517cc1b727220a95;

    #[inline]
    fn add_to_hash(&mut self, i: u64) {
        self.hash = (self.hash.rotate_left(5) ^ i).wrapping_mul(Self::K);
    }
}

impl Hasher for FxHasher {
    #[inline]
    fn write(&mut self, mut bytes: &[u8]) {
        while bytes.len() >= 8 {
            let chunk = u64::from_ne_bytes(bytes[..8].try_into().unwrap());
            self.add_to_hash(chunk);
            bytes = &bytes[8..];
        }
        if bytes.len() >= 4 {
            let chunk = u32::from_ne_bytes(bytes[..4].try_into().unwrap());
            self.add_to_hash(u64::from(chunk));
            bytes = &bytes[4..];
        }
        if bytes.len() >= 2 {
            let chunk = u16::from_ne_bytes(bytes[..2].try_into().unwrap());
            self.add_to_hash(u64::from(chunk));
            bytes = &bytes[2..];
        }
        if let Some(&b) = bytes.first() {
            self.add_to_hash(u64::from(b));
        }
    }

    #[inline]
    fn write_u8(&mut self, i: u8) {
        self.add_to_hash(u64::from(i));
    }

    #[inline]
    fn write_u16(&mut self, i: u16) {
        self.add_to_hash(u64::from(i));
    }

    #[inline]
    fn write_u32(&mut self, i: u32) {
        self.add_to_hash(u64::from(i));
    }

    #[inline]
    fn write_u64(&mut self, i: u64) {
        self.add_to_hash(i);
    }

    #[inline]
    fn write_usize(&mut self, i: usize) {
        self.add_to_hash(i as u64);
    }

    #[inline]
    fn finish(&self) -> u64 {
        // Avalanche high bits into low bits so packed u64 DP keys (whose low bits are sparse
        // rem_charges / 100-multiple scores) get uniform SwissTable bucket & H2 dispersion.
        let mut h = self.hash;
        h ^= h >> 33;
        h = h.wrapping_mul(0xff51_afd7_ed55_8ccd);
        h ^= h >> 33;
        h
    }
}

type FxHashMap<K, V> = HashMap<K, V, BuildHasherDefault<FxHasher>>;

use crate::mission::dataset::{
    MissionDatasetFile, MissionDutyActionKind, MissionResolutionOptions, MissionType, RecipeRole,
    ResolvedMission, ResolvedMissionRecipe, TimingModelKind, TimingModelSpec,
};
use crate::mission::policy::{EffectiveMissionPolicy, allocate_craft_charges};
use crate::mission::scoring::{
    BaseCompletionMode, ScoringRule, evaluate_standard_rank, score_item,
};
use crate::mission::sweep::{
    CosmicSweepCaseResult, CosmicSweepReport, sweep_max_charges_for_mission,
};
use crate::protocol::{MissionTimingParams, SolverMode};

/// Exact discrete time tick for Bellman DP (`200ms` = 0.2s).
/// Both `standard_live` (2.2s / 3.2s / 5.0s) and `ideal_gcd` (2.0s / 3.0s / 3.0s)
/// are exact integer multiples of 200ms, eliminating per-craft rounding bias.
pub const DP_TIME_TICK_MS: u64 = 200;

/// Timing views simultaneously produced by a single offline DP pass.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DpTimingView {
    StandardLive,
    StandardLiveShadow,
    IdealGcd,
}

impl DpTimingView {
    pub const ALL: [Self; 3] = [Self::StandardLive, Self::StandardLiveShadow, Self::IdealGcd];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::StandardLive => "standard_live",
            Self::StandardLiveShadow => "standard_live_shadow",
            Self::IdealGcd => "ideal_gcd",
        }
    }

    pub const fn base_timing_kind(self) -> TimingModelKind {
        match self {
            Self::StandardLive | Self::StandardLiveShadow => TimingModelKind::StandardLive,
            Self::IdealGcd => TimingModelKind::IdealGcd,
        }
    }

    pub const fn include_overrun(self) -> bool {
        matches!(self, Self::StandardLiveShadow)
    }
}

/// Offline mission charge allocation policies evaluated from Pass 1 sweep distributions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DpPolicyKind {
    DpOptimal,
    Passthrough,
    EvenCap,
    ZeroDuty,
    CapFirst,
    CapSecond,
}

impl DpPolicyKind {
    pub const ALL: [Self; 6] = [
        Self::DpOptimal,
        Self::Passthrough,
        Self::EvenCap,
        Self::ZeroDuty,
        Self::CapFirst,
        Self::CapSecond,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DpOptimal => "dp_optimal",
            Self::Passthrough => "passthrough",
            Self::EvenCap => "even_cap",
            Self::ZeroDuty => "zero_duty",
            Self::CapFirst => "cap_first",
            Self::CapSecond => "cap_second",
        }
    }

    pub const fn to_effective_policy(self) -> Option<EffectiveMissionPolicy> {
        match self {
            Self::DpOptimal => None,
            Self::Passthrough => Some(EffectiveMissionPolicy::Passthrough),
            Self::EvenCap => Some(EffectiveMissionPolicy::EvenCap),
            Self::ZeroDuty => Some(EffectiveMissionPolicy::ZeroDuty),
            Self::CapFirst => Some(EffectiveMissionPolicy::CapFirst),
            Self::CapSecond => Some(EffectiveMissionPolicy::CapSecond),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpReport {
    pub meta: CosmicDpMeta,
    pub timings: BTreeMap<String, CosmicDpTimingBlock>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpMeta {
    pub schema_version: String,
    pub scoring_rule: ScoringRule,
    pub generated_at_utc: String,
    pub sweep_path: String,
    pub mission_dataset_path: String,
    pub solver_id: String,
    pub solver_label: String,
    pub solver_name: String,
    pub solver_mode: SolverMode,
    pub solver_version: String,
    pub profile: String,
    pub episodes_per_case: usize,
    #[serde(default)]
    pub force_specialist: bool,
    #[serde(default)]
    pub macro_shadow_policy: String,
    pub dp_time_tick_ms: u32,
    pub dp_time_resolution_sec: f64,
    pub sweep_total_wall_ms: f64,
    pub sweep_global_peak_rss_mib: f64,
    pub sweep_total_cpu_core_ms: f64,
    pub dp_compute_wall_ms: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpTimingBlock {
    pub timing_view: DpTimingView,
    pub timing_params: MissionTimingParams,
    pub includes_gcd_overrun: bool,
    pub policies: BTreeMap<String, CosmicDpPolicyBlock>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpPolicyBlock {
    pub policy: DpPolicyKind,
    pub summary: CosmicDpReportSummary,
    pub per_mission: Vec<CosmicDpMissionResult>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpReportSummary {
    pub overall: CosmicDpGroupSummary,
    pub by_category: BTreeMap<String, CosmicDpGroupSummary>,
    pub by_mission_type: BTreeMap<String, CosmicDpGroupSummary>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CosmicDpGroupSummary {
    pub mission_count: usize,
    pub supported_count: usize,
    pub unsupported_count: usize,
    pub mean_completion_rate: f64,
    pub mean_fail_rate: f64,
    pub mean_gold_rate: f64,
    pub mean_silver_or_better_rate: f64,
    pub mean_bronze_or_better_rate: f64,
    pub mean_expected_score: f64,
    pub mean_stage1_rate: f64,
    pub mean_stage2_rate: f64,
    pub mean_avg_crafts: f64,
    pub mean_avg_charges_used: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CosmicDpMissionResult {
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unsupported_reason: Option<String>,
    pub gold_rate: f64,
    pub silver_rate: f64,
    pub bronze_rate: f64,
    pub silver_or_better_rate: f64,
    pub bronze_or_better_rate: f64,
    pub mission_fail_rate: f64,
    pub expected_score: f64,
    pub completion_rate: f64,
    pub stage1_rate: f64,
    pub stage2_rate: f64,
    pub avg_crafts: f64,
    pub avg_completed_crafts: f64,
    pub avg_max_quality_crafts: f64,
    pub avg_charges_used: f64,
    pub avg_charges_unlocked: f64,
    pub avg_charges_wasted: f64,
    pub avg_time_unlocked_sec: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub optimal_first_craft_c: Option<u8>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub optimal_policy_hint: BTreeMap<String, u8>,
}

/// Compressed empirical single-craft outcome bucket (exact probability mass, zero MC variance).
#[derive(Debug, Clone)]
struct CraftOutcomeBucket {
    completed: bool,
    max_quality_reached: bool,
    base_score: u32,
    charges_used: u8,
    /// Duration in `200ms` ticks for the first craft of a mission (`craft_idx == 0`).
    dur_ticks: u32,
    /// Duration in `200ms` ticks for subsequent crafts (`craft_idx > 0`); under
    /// `StandardLiveShadow`, includes `gcd_overrun_subsequent_sec` (prepare/macro overrun + shrunk Step 1 window).
    subseq_dur_ticks: u32,
    /// True for Macro 0-step timeout buckets (used by the H2 spin-abort guard).
    zero_step_macro_timeout: bool,
    prob: f64,
}

/// Expected mission metrics accumulated backwards by Bellman DP.
#[derive(Debug, Clone, Copy, Default)]
struct DpValue {
    gold: f64,
    silver_or_better: f64,
    bronze_or_better: f64,
    expected_score: f64,
    stage1: f64,
    stage2: f64,
    crafts: f64,
    completed_crafts: f64,
    max_quality_crafts: f64,
    charges_used: f64,
    charges_unlocked_extra: f64,
    time_unlocked_extra: f64,
    best_c: u8,
}

impl DpValue {
    #[inline]
    fn add_scaled(&mut self, p: f64, other: &Self) {
        self.gold += p * other.gold;
        self.silver_or_better += p * other.silver_or_better;
        self.bronze_or_better += p * other.bronze_or_better;
        self.expected_score += p * other.expected_score;
        self.stage1 += p * other.stage1;
        self.stage2 += p * other.stage2;
        self.crafts += p * other.crafts;
        self.completed_crafts += p * other.completed_crafts;
        self.max_quality_crafts += p * other.max_quality_crafts;
        self.charges_used += p * other.charges_used;
        self.charges_unlocked_extra += p * other.charges_unlocked_extra;
        self.time_unlocked_extra += p * other.time_unlocked_extra;
    }

    /// Lexicographic comparison for standard (Silver/Gold) missions:
    /// primary = gold_rate, tie-breakers = silver_or_better_rate, bronze_or_better_rate, expected_score, smaller c.
    #[inline]
    fn better_standard(&self, other: &Self) -> bool {
        const EPS_RATE: f64 = 1e-12;
        const EPS_SCORE: f64 = 1e-9;
        if (self.gold - other.gold).abs() > EPS_RATE {
            return self.gold > other.gold;
        }
        if (self.silver_or_better - other.silver_or_better).abs() > EPS_RATE {
            return self.silver_or_better > other.silver_or_better;
        }
        if (self.bronze_or_better - other.bronze_or_better).abs() > EPS_RATE {
            return self.bronze_or_better > other.bronze_or_better;
        }
        if (self.expected_score - other.expected_score).abs() > EPS_SCORE {
            return self.expected_score > other.expected_score;
        }
        self.best_c < other.best_c
    }

    /// Comparison for timed 3-stage missions:
    /// primary = expected_score, tie-breakers = stage2_rate, stage1_rate, smaller c.
    #[inline]
    fn better_timed3(&self, other: &Self) -> bool {
        const EPS_SCORE: f64 = 1e-9;
        const EPS_RATE: f64 = 1e-12;
        if (self.expected_score - other.expected_score).abs() > EPS_SCORE {
            return self.expected_score > other.expected_score;
        }
        if (self.stage2 - other.stage2).abs() > EPS_RATE {
            return self.stage2 > other.stage2;
        }
        if (self.stage1 - other.stage1).abs() > EPS_RATE {
            return self.stage1 > other.stage1;
        }
        self.best_c < other.best_c
    }
}

/// Per-recipe table mapping `charge_cap -> compressed outcome buckets`.
struct RecipeSweepTable {
    by_cap: BTreeMap<u8, Vec<CraftOutcomeBucket>>,
    explicitly_unsupported: BTreeMap<u8, String>,
    mission_c_max: u8,
    unsupported_reason: Option<String>,
}

impl RecipeSweepTable {
    #[allow(clippy::too_many_arguments)]
    fn from_sweep_cases(
        recipe: &ResolvedMissionRecipe,
        profile_key: &str,
        duty_action: MissionDutyActionKind,
        mission_c_max: u8,
        solver_mode: SolverMode,
        sweep_cases: &[CosmicSweepCaseResult],
        scoring_rule: ScoringRule,
        timing_view: DpTimingView,
        timing_spec: &TimingModelSpec,
    ) -> Self {
        let mut by_cap: BTreeMap<u8, Vec<CraftOutcomeBucket>> = BTreeMap::new();
        let mut explicitly_unsupported: BTreeMap<u8, String> = BTreeMap::new();
        let mut unsupported_reason: Option<String> = None;

        let overhead_ms = timing_spec.craft_overhead_ms();
        let overhead_ticks = overhead_ms.div_ceil(DP_TIME_TICK_MS).max(1) as u32;

        for c in sweep_cases {
            if c.recipe_id != recipe.recipe_spec.recipe_id
                || c.crafter_profile != profile_key
                || c.init_quality != recipe.recipe_spec.initial_quality
                || c.duty_action != duty_action
            {
                continue;
            }
            if !c.supported || c.episodes.is_empty() {
                let reason = c
                    .unsupported_reason
                    .clone()
                    .unwrap_or_else(|| "unsupported_in_sweep".to_string());
                if unsupported_reason.is_none() {
                    unsupported_reason = Some(reason.clone());
                }
                explicitly_unsupported.insert(c.charge_cap, reason);
                continue;
            }
            let buckets = compress_episodes(
                recipe,
                c,
                solver_mode,
                scoring_rule,
                timing_view,
                overhead_ms,
                overhead_ticks,
            );
            by_cap.insert(c.charge_cap, buckets);
        }

        Self {
            by_cap,
            explicitly_unsupported,
            mission_c_max,
            unsupported_reason,
        }
    }

    /// Look up the empirical outcome distribution for a fixed-policy allocation `alloc_c`.
    /// Clamping is permitted ONLY when `alloc_c > mission_c_max` (e.g., 3-stage recovered charges
    /// exceeding the sweep cap); if `clamped <= mission_c_max` is unsupported/missing, returns `Err`.
    fn get_strict(&self, alloc_c: u8) -> Result<(u8, &[CraftOutcomeBucket]), String> {
        let target = alloc_c.min(self.mission_c_max);
        if let Some(v) = self.by_cap.get(&target) {
            return Ok((target, v.as_slice()));
        }
        if let Some(reason) = self.explicitly_unsupported.get(&target) {
            return Err(format!("unsupported_charge_cap_c{target}: {reason}"));
        }
        Err(format!(
            "missing_sweep_charge_cap_c{target}{}",
            self.unsupported_reason
                .as_deref()
                .map(|r| format!(": {r}"))
                .unwrap_or_default()
        ))
    }

    fn available_caps_up_to(&self, limit: u8) -> ([u8; 8], usize) {
        let clamped = limit.min(self.mission_c_max);
        let mut buf = [0u8; 8];
        let mut len = 0usize;
        for (&k, _) in self.by_cap.range(..=clamped) {
            if len < buf.len() {
                buf[len] = k;
                len += 1;
            }
        }
        (buf, len)
    }
}

#[allow(clippy::too_many_arguments)]
fn compress_episodes(
    recipe: &ResolvedMissionRecipe,
    case: &CosmicSweepCaseResult,
    solver_mode: SolverMode,
    scoring_rule: ScoringRule,
    timing_view: DpTimingView,
    overhead_ms: u64,
    overhead_ticks: u32,
) -> Vec<CraftOutcomeBucket> {
    let n = case.episodes.len() as f64;
    // Key: (completed, max_quality_reached, base_score, charges_used, dur_ticks, subseq_dur_ticks, zero_step_macro_timeout)
    #[allow(clippy::type_complexity)]
    let mut agg: BTreeMap<(bool, bool, u32, u8, u32, u32, bool), f64> = BTreeMap::new();

    for ep in &case.episodes {
        let base_sim_ms = match timing_view {
            DpTimingView::StandardLive | DpTimingView::StandardLiveShadow => {
                (ep.standard_live_sim_sec * 1000.0).round().max(0.0) as u64
            }
            DpTimingView::IdealGcd => (ep.ideal_gcd_sim_sec * 1000.0).round().max(0.0) as u64,
        };
        let (overrun_first_ms, overrun_subseq_ms) = if timing_view.include_overrun() {
            let first = (ep.gcd_overrun_sec * 1000.0).ceil().max(0.0) as u64;
            let subseq_sec = ep.gcd_overrun_subsequent_sec.max(ep.gcd_overrun_sec);
            let subseq = (subseq_sec * 1000.0).ceil().max(0.0) as u64;
            (first, subseq)
        } else {
            (0, 0)
        };
        let total_first_ms = overhead_ms
            .saturating_add(base_sim_ms)
            .saturating_add(overrun_first_ms);
        let total_subseq_ms = overhead_ms
            .saturating_add(base_sim_ms)
            .saturating_add(overrun_subseq_ms);
        let dur_ticks = (total_first_ms.div_ceil(DP_TIME_TICK_MS) as u32).max(overhead_ticks);
        let subseq_dur_ticks =
            (total_subseq_ms.div_ceil(DP_TIME_TICK_MS) as u32).max(overhead_ticks);
        let max_q = ep.completed && ep.quality >= recipe.recipe_spec.target_quality;
        let zero_step_macro_timeout = solver_mode == SolverMode::Macro
            && ep.outcome == "timeout"
            && ep.steps == 0
            && ep.charges_used == 0;

        if !ep.completed {
            *agg.entry((
                false,
                false,
                0,
                ep.charges_used,
                dur_ticks,
                subseq_dur_ticks,
                zero_step_macro_timeout,
            ))
            .or_insert(0.0) += 1.0 / n;
            continue;
        }

        if recipe.eval_in_mission && recipe.item_eval_kind.uses_hq_roll() {
            let p_hq = ep.hq_prob.clamp(0.0, 1.0);
            if p_hq > 0.0 {
                let sc_hq = score_item(
                    scoring_rule,
                    recipe.item_eval_kind,
                    true,
                    ep.quality,
                    ep.max_quality,
                    recipe.recipe_spec.required_quality,
                    recipe.refin_thresholds,
                    true,
                );
                *agg.entry((
                    true,
                    max_q,
                    sc_hq,
                    ep.charges_used,
                    dur_ticks,
                    subseq_dur_ticks,
                    false,
                ))
                .or_insert(0.0) += p_hq / n;
            }
            if p_hq < 1.0 {
                let sc_nq = score_item(
                    scoring_rule,
                    recipe.item_eval_kind,
                    true,
                    ep.quality,
                    ep.max_quality,
                    recipe.recipe_spec.required_quality,
                    recipe.refin_thresholds,
                    false,
                );
                *agg.entry((
                    true,
                    max_q,
                    sc_nq,
                    ep.charges_used,
                    dur_ticks,
                    subseq_dur_ticks,
                    false,
                ))
                .or_insert(0.0) += (1.0 - p_hq) / n;
            }
        } else {
            let sc = if recipe.eval_in_mission {
                score_item(
                    scoring_rule,
                    recipe.item_eval_kind,
                    true,
                    ep.quality,
                    ep.max_quality,
                    recipe.recipe_spec.required_quality,
                    recipe.refin_thresholds,
                    false,
                )
            } else {
                0
            };
            *agg.entry((
                true,
                max_q,
                sc,
                ep.charges_used,
                dur_ticks,
                subseq_dur_ticks,
                false,
            ))
            .or_insert(0.0) += 1.0 / n;
        }
    }

    agg.into_iter()
        .map(
            |(
                (
                    completed,
                    max_quality_reached,
                    base_score,
                    charges_used,
                    dur_ticks,
                    subseq_dur_ticks,
                    zero_step_macro_timeout,
                ),
                prob,
            )| CraftOutcomeBucket {
                completed,
                max_quality_reached,
                base_score,
                charges_used,
                dur_ticks,
                subseq_dur_ticks,
                zero_step_macro_timeout,
                prob,
            },
        )
        .collect()
}

/// Evaluate all 10 Cosmic missions from a Pass 1 sweep report across all 3 timing views
/// (`standard_live`, `standard_live_shadow`, `ideal_gcd`) and all 6 offline policies
/// (`dp_optimal`, `passthrough`, `even_cap`, `zero_duty`, `cap_first`, `cap_second`).
pub fn evaluate_cosmic_sweep_dp(
    ds: &MissionDatasetFile,
    sweep: &CosmicSweepReport,
    sweep_path: &Path,
    mission_dataset_path: &Path,
    only_missions: Option<&[String]>,
) -> Result<CosmicDpReport> {
    let t0 = Instant::now();
    let scoring_rule = ScoringRule::OfficialCn755V1;

    let mut timings_map: BTreeMap<String, CosmicDpTimingBlock> = BTreeMap::new();

    for timing_view in DpTimingView::ALL {
        let base_kind = timing_view.base_timing_kind();
        let timing_spec = ds.resolve_timing(base_kind);
        let res_opts = MissionResolutionOptions {
            profile: sweep.meta.profile.clone(),
            max_steps: sweep.meta.max_steps.min(usize::from(u16::MAX)) as u16,
            force_specialist: sweep.meta.force_specialist,
            condition_model_override: sweep.meta.condition_model_override.clone(),
            orb_model_override: sweep.meta.orb_model_override,
            timing_model: base_kind,
        };

        // Pre-resolve missions and their recipe sweep tables once per timing view
        let mut resolved_missions: Vec<(ResolvedMission, Vec<RecipeSweepTable>)> = Vec::new();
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
            let rm = ds.resolve_mission(m, &res_opts)?;
            let c_max = sweep_max_charges_for_mission(m);
            let tables: Vec<RecipeSweepTable> = rm
                .recipes
                .iter()
                .map(|r| {
                    RecipeSweepTable::from_sweep_cases(
                        r,
                        &rm.resolved_profile_key,
                        rm.entry.duty_action.action,
                        c_max,
                        sweep.meta.solver_mode,
                        &sweep.cases,
                        scoring_rule,
                        timing_view,
                        &timing_spec,
                    )
                })
                .collect();
            resolved_missions.push((rm, tables));
        }

        let mut policies_map: BTreeMap<String, CosmicDpPolicyBlock> = BTreeMap::new();
        for policy in DpPolicyKind::ALL {
            let mut per_mission = Vec::with_capacity(resolved_missions.len());
            for (rm, tables) in &resolved_missions {
                let mres =
                    eval_mission_dp(rm, tables, scoring_rule, timing_view, &timing_spec, policy)?;
                per_mission.push(mres);
            }
            let summary = summarize_dp_missions(&per_mission);
            policies_map.insert(
                policy.as_str().to_string(),
                CosmicDpPolicyBlock {
                    policy,
                    summary,
                    per_mission,
                },
            );
        }

        timings_map.insert(
            timing_view.as_str().to_string(),
            CosmicDpTimingBlock {
                timing_view,
                timing_params: timing_spec.to_protocol(base_kind),
                includes_gcd_overrun: timing_view.include_overrun(),
                policies: policies_map,
            },
        );
    }

    let dp_compute_wall_ms = t0.elapsed().as_secs_f64() * 1000.0;

    let meta = CosmicDpMeta {
        schema_version: "cosmic_dp_v1".to_string(),
        scoring_rule,
        generated_at_utc: Utc::now().to_rfc3339(),
        sweep_path: sweep_path.display().to_string(),
        mission_dataset_path: mission_dataset_path.display().to_string(),
        solver_id: sweep.meta.solver_id.clone(),
        solver_label: sweep.meta.solver_label.clone(),
        solver_name: sweep.meta.solver_name.clone(),
        solver_mode: sweep.meta.solver_mode,
        solver_version: sweep.meta.solver_version.clone(),
        profile: sweep.meta.profile.clone(),
        episodes_per_case: sweep.meta.episodes_per_case,
        force_specialist: sweep.meta.force_specialist,
        macro_shadow_policy: if sweep.meta.macro_shadow_policy.is_empty() {
            "subsequent_uncached_solve_overrun".to_string()
        } else {
            sweep.meta.macro_shadow_policy.clone()
        },
        dp_time_tick_ms: DP_TIME_TICK_MS as u32,
        dp_time_resolution_sec: DP_TIME_TICK_MS as f64 / 1000.0,
        sweep_total_wall_ms: sweep.meta.total_wall_ms,
        sweep_global_peak_rss_mib: sweep.meta.global_peak_rss_mib,
        sweep_total_cpu_core_ms: sweep.meta.total_cpu_core_ms,
        dp_compute_wall_ms,
    };

    Ok(CosmicDpReport {
        meta,
        timings: timings_map,
    })
}

fn eval_mission_dp(
    mission: &ResolvedMission,
    tables: &[RecipeSweepTable],
    scoring_rule: ScoringRule,
    timing_view: DpTimingView,
    timing_spec: &TimingModelSpec,
    policy: DpPolicyKind,
) -> Result<CosmicDpMissionResult> {
    // Strictly require c=0 to be supported for every recipe in this mission
    for (r, tbl) in mission.recipes.iter().zip(tables.iter()) {
        if !tbl.by_cap.contains_key(&0) {
            let reason = tbl
                .explicitly_unsupported
                .get(&0)
                .cloned()
                .or_else(|| tbl.unsupported_reason.clone())
                .unwrap_or_else(|| {
                    format!(
                        "missing_sweep_c0_for_recipe_{}",
                        r.recipe_spec.recipe_id
                    )
                });
            return Ok(unsupported_dp_mission(mission, scoring_rule, reason));
        }
    }

    let overhead_ticks = timing_spec
        .craft_overhead_ms()
        .div_ceil(DP_TIME_TICK_MS)
        .max(1) as u32;
    let init_charges = mission.entry.duty_action.total_charges;
    let init_time_sec = mission.entry.time_limit_sec;
    let init_time_ticks = (u64::from(init_time_sec) * 1000 / DP_TIME_TICK_MS) as u32;
    let mut missing_cap_err: Option<String> = None;

    let (val, policy_hint) = match mission.entry.mission_type {
        MissionType::ScoreTimed3Stage => {
            if init_time_sec == 0 {
                return Err(anyhow!(
                    "timed_3stage mission '{}' has time_limit_sec == 0",
                    mission.entry.id
                ));
            }
            let tbl = &tables[0];
            let mut memo: FxHashMap<u64, DpValue> = FxHashMap::default();
            let v = solve_timed3(
                mission,
                tbl,
                policy,
                timing_view,
                overhead_ticks,
                0,
                init_time_ticks,
                0,
                init_charges,
                true,
                &mut memo,
                &mut missing_cap_err,
            );
            if let Some(reason) = missing_cap_err {
                return Ok(unsupported_dp_mission(mission, scoring_rule, reason));
            }
            let mut hints = BTreeMap::new();
            if policy == DpPolicyKind::DpOptimal {
                hints.insert("stage0_start".to_string(), v.best_c);
            }
            (v, hints)
        }
        MissionType::FixedChain | MissionType::FixedMulti | MissionType::LimitedMultiScore => {
            let init_supply = mission
                .entry
                .supply_items
                .first()
                .map(|s| s.initial_qty)
                .unwrap_or(0)
                .min(u32::from(u8::MAX)) as u8;
            let deliv_req = mission
                .entry
                .deliverables
                .first()
                .map(|d| d.required_qty)
                .unwrap_or(1)
                .min(u32::from(u8::MAX)) as u8;

            let (inter_idx, final_idx) = if mission.entry.mission_type == MissionType::FixedChain {
                let i_idx = mission
                    .recipes
                    .iter()
                    .position(|r| r.role == RecipeRole::Intermediate)
                    .ok_or_else(|| {
                        anyhow!(
                            "fixed_chain mission '{}' missing intermediate recipe",
                            mission.entry.id
                        )
                    })?;
                let f_idx = mission
                    .recipes
                    .iter()
                    .position(|r| r.role == RecipeRole::Final)
                    .ok_or_else(|| {
                        anyhow!(
                            "fixed_chain mission '{}' missing final recipe",
                            mission.entry.id
                        )
                    })?;
                (i_idx, f_idx)
            } else {
                (0usize, 0usize)
            };

            let mut memo: FxHashMap<StdStateKey, DpValue> = FxHashMap::default();
            let init_key = StdStateKey {
                supply_left: init_supply,
                inter_have: 0,
                deliv_have: 0,
                score: 0,
                rem_charges: init_charges,
                rem_time_ticks: init_time_ticks,
                is_first_craft: true,
            };
            let v = solve_standard(
                mission,
                tables,
                inter_idx,
                final_idx,
                deliv_req,
                policy,
                overhead_ticks,
                init_key,
                &mut memo,
                &mut missing_cap_err,
            );
            if let Some(reason) = missing_cap_err {
                return Ok(unsupported_dp_mission(mission, scoring_rule, reason));
            }

            let mut hints = BTreeMap::new();
            if policy == DpPolicyKind::DpOptimal {
                if mission.entry.mission_type == MissionType::FixedChain {
                    hints.insert("intermediate_r1".to_string(), v.best_c);
                } else {
                    hints.insert("craft_1".to_string(), v.best_c);
                }
            }
            (v, hints)
        }
    };

    let is_timed3 = mission.entry.mission_type == MissionType::ScoreTimed3Stage;
    let total_charges_unlocked = f64::from(init_charges) + val.charges_unlocked_extra;
    let total_time_unlocked = f64::from(init_time_sec) + val.time_unlocked_extra;
    let charges_wasted = (total_charges_unlocked - val.charges_used).max(0.0);

    let (gold_rate, silver_or_better_rate, bronze_or_better_rate, silver_only, bronze_only, completion_rate, fail_rate) =
        if is_timed3 {
            let comp = if !mission.entry.stages.is_empty() {
                val.stage1
            } else {
                0.0
            };
            (0.0, 0.0, 0.0, 0.0, 0.0, comp, (1.0 - comp).max(0.0))
        } else {
            let s_only = (val.silver_or_better - val.gold).max(0.0);
            let b_only = (val.bronze_or_better - val.silver_or_better).max(0.0);
            (
                val.gold,
                val.silver_or_better,
                val.bronze_or_better,
                s_only,
                b_only,
                val.bronze_or_better,
                (1.0 - val.bronze_or_better).max(0.0),
            )
        };

    Ok(CosmicDpMissionResult {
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
        total_duty_charges: init_charges,
        crafter_profile: mission.resolved_profile_key.clone(),
        splendorous_good_bonus: mission.splendorous_good_bonus,
        supported: true,
        unsupported_reason: None,
        gold_rate,
        silver_rate: silver_only,
        bronze_rate: bronze_only,
        silver_or_better_rate,
        bronze_or_better_rate,
        mission_fail_rate: fail_rate,
        expected_score: val.expected_score,
        completion_rate,
        stage1_rate: if is_timed3 { val.stage1 } else { 0.0 },
        stage2_rate: if is_timed3 { val.stage2 } else { 0.0 },
        avg_crafts: val.crafts,
        avg_completed_crafts: val.completed_crafts,
        avg_max_quality_crafts: val.max_quality_crafts,
        avg_charges_used: val.charges_used,
        avg_charges_unlocked: total_charges_unlocked,
        avg_charges_wasted: charges_wasted,
        avg_time_unlocked_sec: total_time_unlocked,
        optimal_first_craft_c: if policy == DpPolicyKind::DpOptimal {
            Some(val.best_c)
        } else {
            None
        },
        optimal_policy_hint: policy_hint,
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct StdStateKey {
    supply_left: u8,
    inter_have: u8,
    deliv_have: u8,
    score: u32,
    rem_charges: u8,
    rem_time_ticks: u32,
    is_first_craft: bool,
}

#[allow(clippy::too_many_arguments)]
fn solve_standard(
    mission: &ResolvedMission,
    tables: &[RecipeSweepTable],
    inter_idx: usize,
    final_idx: usize,
    deliv_req: u8,
    policy: DpPolicyKind,
    overhead_ticks: u32,
    state: StdStateKey,
    memo: &mut FxHashMap<StdStateKey, DpValue>,
    missing_cap_err: &mut Option<String>,
) -> DpValue {
    if missing_cap_err.is_some() {
        return DpValue::default();
    }
    if let Some(&cached) = memo.get(&state) {
        return cached;
    }

    let is_base_met = match mission.base_completion_mode {
        BaseCompletionMode::FixedDeliverables => state.deliv_have >= deliv_req,
        BaseCompletionMode::BronzeScoreThreshold => {
            if mission.entry.bronze_score > 0 {
                state.score >= mission.entry.bronze_score
            } else {
                state.deliv_have >= deliv_req
            }
        }
        BaseCompletionMode::Timed3Stage => false,
    };

    let terminal_value = || -> DpValue {
        let rank = evaluate_standard_rank(
            is_base_met,
            state.score,
            mission.entry.silver_score,
            mission.entry.gold_score,
        );
        DpValue {
            gold: if rank.is_gold() { 1.0 } else { 0.0 },
            silver_or_better: if rank.is_silver_or_better() { 1.0 } else { 0.0 },
            bronze_or_better: if rank.is_bronze_or_better() { 1.0 } else { 0.0 },
            expected_score: f64::from(state.score),
            ..DpValue::default()
        }
    };

    // Early Gold stop (matches MissionSimEngine exactly)
    if is_base_met && mission.entry.gold_score > 0 && state.score >= mission.entry.gold_score {
        let v = terminal_value();
        memo.insert(state, v);
        return v;
    }

    // Time limit pre-start check (matches `elapsed_ms + overhead_ms >= time_limit_ms`)
    let timed = mission.entry.time_limit_sec > 0;
    if timed && state.rem_time_ticks <= overhead_ticks {
        let v = terminal_value();
        memo.insert(state, v);
        return v;
    }

    // Select next craftable recipe matching MissionSimEngine::select_next_recipe
    let (next_is_final, recipe_idx, role, supply_after, inter_after, rem_crafts_est) =
        match mission.entry.mission_type {
            MissionType::FixedChain => {
                let rem_final = u32::from(deliv_req.saturating_sub(state.deliv_have)).max(1);
                if state.inter_have >= 1 {
                    (
                        true,
                        final_idx,
                        RecipeRole::Final,
                        state.supply_left,
                        state.inter_have - 1,
                        rem_final,
                    )
                } else if state.supply_left >= 1 {
                    (
                        false,
                        inter_idx,
                        RecipeRole::Intermediate,
                        state.supply_left - 1,
                        state.inter_have,
                        rem_final.saturating_add(1),
                    )
                } else {
                    let v = terminal_value();
                    memo.insert(state, v);
                    return v;
                }
            }
            MissionType::FixedMulti => {
                if state.supply_left == 0 {
                    let v = terminal_value();
                    memo.insert(state, v);
                    return v;
                }
                let rem_est = u32::from(deliv_req.saturating_sub(state.deliv_have))
                    .min(u32::from(state.supply_left))
                    .max(1);
                (
                    true,
                    0usize,
                    RecipeRole::Repeatable,
                    state.supply_left - 1,
                    0u8,
                    rem_est,
                )
            }
            MissionType::LimitedMultiScore => {
                if state.supply_left == 0 {
                    let v = terminal_value();
                    memo.insert(state, v);
                    return v;
                }
                let rem_est = u32::from(state.supply_left).max(1);
                (
                    true,
                    0usize,
                    RecipeRole::Repeatable,
                    state.supply_left - 1,
                    0u8,
                    rem_est,
                )
            }
            MissionType::ScoreTimed3Stage => unreachable!(),
        };

    let tbl = &tables[recipe_idx];
    let craft_idx_for_policy = if state.is_first_craft { 0 } else { 1 };
    let (candidate_caps, n_caps): ([u8; 8], usize) = match policy.to_effective_policy() {
        None => tbl.available_caps_up_to(state.rem_charges),
        Some(eff_pol) => {
            let alloc = allocate_craft_charges(
                eff_pol,
                mission.entry.mission_type,
                role,
                craft_idx_for_policy,
                state.rem_charges,
                rem_crafts_est,
            );
            match tbl.get_strict(alloc) {
                Ok((c, _)) => {
                    let mut buf = [0u8; 8];
                    buf[0] = c;
                    (buf, 1)
                }
                Err(reason) => {
                    *missing_cap_err = Some(reason);
                    return DpValue::default();
                }
            }
        }
    };

    let mut best: Option<DpValue> = None;

    for &cap in &candidate_caps[..n_caps] {
        let Ok((eff_cap, buckets)) = tbl.get_strict(cap) else {
            continue;
        };
        let mut acc = DpValue {
            best_c: eff_cap,
            ..DpValue::default()
        };

        for b in buckets {
            let used = b.charges_used.min(state.rem_charges);
            let next_charges = state.rem_charges.saturating_sub(used);
            let dur_ticks = if state.is_first_craft {
                b.dur_ticks
            } else {
                b.subseq_dur_ticks
            };

            // Timed mission deadline check: if dur_ticks > rem_time_ticks, craft aborts with 0 score and mission ends
            if timed && dur_ticks > state.rem_time_ticks {
                let mut tval = terminal_value();
                tval.crafts += 1.0;
                tval.charges_used += f64::from(used);
                acc.add_scaled(b.prob, &tval);
                continue;
            }

            let next_time_ticks = if timed {
                state.rem_time_ticks - dur_ticks
            } else {
                0
            };

            let (next_inter, next_deliv, next_score, add_comp, add_maxq) = if b.completed {
                let added_score = b.base_score;
                if mission.entry.mission_type == MissionType::FixedChain && !next_is_final {
                    (
                        inter_after.saturating_add(1),
                        state.deliv_have,
                        state.score.saturating_add(added_score),
                        0.0,
                        0.0,
                    )
                } else {
                    (
                        inter_after,
                        state.deliv_have.saturating_add(1),
                        state.score.saturating_add(added_score),
                        1.0,
                        if b.max_quality_reached { 1.0 } else { 0.0 },
                    )
                }
            } else {
                (inter_after, state.deliv_have, state.score, 0.0, 0.0)
            };

            let next_state = StdStateKey {
                supply_left: supply_after,
                inter_have: next_inter,
                deliv_have: next_deliv,
                score: next_score,
                rem_charges: next_charges,
                rem_time_ticks: next_time_ticks,
                is_first_craft: false,
            };
            let mut fut = solve_standard(
                mission,
                tables,
                inter_idx,
                final_idx,
                deliv_req,
                policy,
                overhead_ticks,
                next_state,
                memo,
                missing_cap_err,
            );
            if missing_cap_err.is_some() {
                return DpValue::default();
            }
            fut.crafts += 1.0;
            fut.completed_crafts += add_comp;
            fut.max_quality_crafts += add_maxq;
            fut.charges_used += f64::from(used);
            acc.add_scaled(b.prob, &fut);
        }

        if best.is_none_or(|b_val| acc.better_standard(&b_val)) {
            best = Some(acc);
        }
    }

    let result = best.unwrap_or_else(terminal_value);
    memo.insert(state, result);
    result
}

#[inline]
fn terminal_timed3_value(stage: usize) -> DpValue {
    DpValue {
        stage1: if stage >= 1 { 1.0 } else { 0.0 },
        stage2: if stage >= 2 { 1.0 } else { 0.0 },
        ..DpValue::default()
    }
}

#[inline]
fn pack_timed3_key(
    stage: u8,
    rem_time_ticks: u32,
    score_state: u32,
    rem_charges: u8,
    is_first_craft: bool,
) -> u64 {
    let fc = u64::from(is_first_craft);
    (fc << 63)
        | ((u64::from(stage) & 0x7) << 60)
        | ((u64::from(rem_time_ticks) & 0xFFFF) << 44)
        | ((u64::from(score_state) & 0xFFFF_FFFF) << 12)
        | u64::from(rem_charges)
}

#[allow(clippy::too_many_arguments)]
fn solve_timed3(
    mission: &ResolvedMission,
    tbl: &RecipeSweepTable,
    policy: DpPolicyKind,
    timing_view: DpTimingView,
    overhead_ticks: u32,
    stage: usize,
    rem_time_ticks: u32,
    score_state: u32,
    rem_charges: u8,
    is_first_craft: bool,
    memo: &mut FxHashMap<u64, DpValue>,
    missing_cap_err: &mut Option<String>,
) -> DpValue {
    if missing_cap_err.is_some() {
        return DpValue::default();
    }
    // Pre-start time check (matches `elapsed_ms + overhead_ms >= effective_time_limit_ms`)
    if rem_time_ticks <= overhead_ticks {
        return terminal_timed3_value(stage);
    }

    // In the final stage (no further threshold), future score is purely additive, so collapse score_state to 0
    let has_next_threshold = mission
        .entry
        .stages
        .get(stage)
        .and_then(|s| s.threshold)
        .is_some();
    let canonical_score = if has_next_threshold { score_state } else { 0 };
    let needs_first_bit = timing_view.include_overrun()
        || matches!(policy, DpPolicyKind::CapFirst | DpPolicyKind::CapSecond);
    let key = pack_timed3_key(
        stage as u8,
        rem_time_ticks,
        canonical_score,
        rem_charges,
        needs_first_bit && is_first_craft,
    );
    if let Some(&cached) = memo.get(&key) {
        return cached;
    }

    let cur_mult = mission
        .entry
        .stages
        .get(stage)
        .map(|s| s.multiplier_pct)
        .unwrap_or(100);

    let craft_idx_for_policy = if is_first_craft { 0 } else { 1 };
    let (candidate_caps, n_caps): ([u8; 8], usize) = match policy.to_effective_policy() {
        None => tbl.available_caps_up_to(rem_charges),
        Some(eff_pol) => {
            let alloc = allocate_craft_charges(
                eff_pol,
                MissionType::ScoreTimed3Stage,
                RecipeRole::Repeatable,
                craft_idx_for_policy,
                rem_charges,
                u32::MAX,
            );
            match tbl.get_strict(alloc) {
                Ok((c, _)) => {
                    let mut buf = [0u8; 8];
                    buf[0] = c;
                    (buf, 1)
                }
                Err(reason) => {
                    *missing_cap_err = Some(reason);
                    return DpValue::default();
                }
            }
        }
    };

    let mut best: Option<DpValue> = None;

    for &cap in &candidate_caps[..n_caps] {
        let Ok((eff_cap, buckets)) = tbl.get_strict(cap) else {
            continue;
        };
        let mut acc = DpValue {
            best_c: eff_cap,
            ..DpValue::default()
        };

        for b in buckets {
            let used = b.charges_used.min(rem_charges);
            let dur_ticks = if is_first_craft {
                b.dur_ticks
            } else {
                b.subseq_dur_ticks
            };

            // Craft exceeds remaining mission time -> aborted mid-craft with 0 score, mission ends
            if dur_ticks > rem_time_ticks {
                let mut tval = terminal_timed3_value(stage);
                tval.crafts = 1.0;
                tval.charges_used = f64::from(used);
                acc.add_scaled(b.prob, &tval);
                continue;
            }

            let mut next_time_ticks = rem_time_ticks - dur_ticks;
            let mut next_charges = rem_charges.saturating_sub(used);

            // H2 Macro 0-step timeout spin-abort guard (mirrors MissionSimEngine::eval_mission):
            // if a 0-step macro timeout leaves state unchanged and the next craft would hit the
            // exact same timeout key (or all caps are 0-step timeouts under DpOptimal), abort now.
            if b.zero_step_macro_timeout && next_charges == rem_charges {
                let would_spin = match policy.to_effective_policy() {
                    Some(eff_pol) => {
                        let next_alloc = allocate_craft_charges(
                            eff_pol,
                            MissionType::ScoreTimed3Stage,
                            RecipeRole::Repeatable,
                            1,
                            next_charges,
                            u32::MAX,
                        );
                        next_alloc.min(tbl.mission_c_max) == eff_cap
                    }
                    None => {
                        let (next_caps, next_len) = tbl.available_caps_up_to(next_charges);
                        next_caps[..next_len].iter().all(|c| {
                            tbl.by_cap
                                .get(c)
                                .is_some_and(|bs| bs.iter().all(|x| x.zero_step_macro_timeout))
                        })
                    }
                };
                if would_spin {
                    let mut tval = terminal_timed3_value(stage);
                    tval.crafts = 1.0;
                    tval.charges_used = f64::from(used);
                    acc.add_scaled(b.prob, &tval);
                    continue;
                }
            }

            let awarded = if b.completed {
                b.base_score.saturating_mul(cur_mult) / 100
            } else {
                0
            };

            let mut next_stage = stage;
            let mut next_score_state = canonical_score.saturating_add(awarded);
            let mut added_time_sec: u32 = 0;
            let mut added_charges: u8 = 0;

            if b.completed && has_next_threshold {
                while let Some(st) = mission.entry.stages.get(next_stage) {
                    if let Some(th) = st.threshold
                        && next_score_state >= th
                    {
                        added_time_sec = added_time_sec.saturating_add(st.recover_time_sec);
                        added_charges = added_charges.saturating_add(st.recover_charges);
                        let rec_ticks =
                            (u64::from(st.recover_time_sec) * 1000 / DP_TIME_TICK_MS) as u32;
                        next_time_ticks = next_time_ticks.saturating_add(rec_ticks);
                        next_charges = next_charges.saturating_add(st.recover_charges);
                        next_stage += 1;
                        continue;
                    }
                    break;
                }
            }
            let next_has_th = mission
                .entry
                .stages
                .get(next_stage)
                .and_then(|s| s.threshold)
                .is_some();
            if !next_has_th {
                next_score_state = 0;
            }

            let fut = solve_timed3(
                mission,
                tbl,
                policy,
                timing_view,
                overhead_ticks,
                next_stage,
                next_time_ticks,
                next_score_state,
                next_charges,
                false,
                memo,
                missing_cap_err,
            );
            if missing_cap_err.is_some() {
                return DpValue::default();
            }

            let branch = DpValue {
                gold: 0.0,
                silver_or_better: 0.0,
                bronze_or_better: 0.0,
                expected_score: f64::from(awarded) + fut.expected_score,
                stage1: if next_stage >= 1 { 1.0 } else { fut.stage1 },
                stage2: if next_stage >= 2 { 1.0 } else { fut.stage2 },
                crafts: 1.0 + fut.crafts,
                completed_crafts: if b.completed { 1.0 } else { 0.0 } + fut.completed_crafts,
                max_quality_crafts: if b.completed && b.max_quality_reached {
                    1.0
                } else {
                    0.0
                } + fut.max_quality_crafts,
                charges_used: f64::from(used) + fut.charges_used,
                charges_unlocked_extra: f64::from(added_charges) + fut.charges_unlocked_extra,
                time_unlocked_extra: f64::from(added_time_sec) + fut.time_unlocked_extra,
                best_c: eff_cap,
            };
            acc.add_scaled(b.prob, &branch);
        }

        if best.is_none_or(|b_val| acc.better_timed3(&b_val)) {
            best = Some(acc);
        }
    }

    let result = best.unwrap_or_else(|| terminal_timed3_value(stage));
    memo.insert(key, result);
    result
}

fn unsupported_dp_mission(
    mission: &ResolvedMission,
    scoring_rule: ScoringRule,
    reason: String,
) -> CosmicDpMissionResult {
    CosmicDpMissionResult {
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
        supported: false,
        unsupported_reason: Some(reason),
        gold_rate: 0.0,
        silver_rate: 0.0,
        bronze_rate: 0.0,
        silver_or_better_rate: 0.0,
        bronze_or_better_rate: 0.0,
        mission_fail_rate: 0.0,
        expected_score: 0.0,
        completion_rate: 0.0,
        stage1_rate: 0.0,
        stage2_rate: 0.0,
        avg_crafts: 0.0,
        avg_completed_crafts: 0.0,
        avg_max_quality_crafts: 0.0,
        avg_charges_used: 0.0,
        avg_charges_unlocked: 0.0,
        avg_charges_wasted: 0.0,
        avg_time_unlocked_sec: 0.0,
        optimal_first_craft_c: None,
        optimal_policy_hint: BTreeMap::new(),
    }
}

fn summarize_dp_group(items: &[&CosmicDpMissionResult]) -> CosmicDpGroupSummary {
    let supported: Vec<&&CosmicDpMissionResult> = items.iter().filter(|m| m.supported).collect();
    let sup_n = supported.len();
    let mut s = CosmicDpGroupSummary {
        mission_count: items.len(),
        supported_count: sup_n,
        unsupported_count: items.len().saturating_sub(sup_n),
        ..CosmicDpGroupSummary::default()
    };
    if sup_n == 0 {
        return s;
    }
    let nf = sup_n as f64;
    let std_sup: Vec<&&&CosmicDpMissionResult> = supported
        .iter()
        .filter(|m| m.mission_type != MissionType::ScoreTimed3Stage)
        .collect();
    let t3_sup: Vec<&&&CosmicDpMissionResult> = supported
        .iter()
        .filter(|m| m.mission_type == MissionType::ScoreTimed3Stage)
        .collect();

    s.mean_completion_rate = supported.iter().map(|m| m.completion_rate).sum::<f64>() / nf;
    s.mean_fail_rate = supported.iter().map(|m| m.mission_fail_rate).sum::<f64>() / nf;
    s.mean_expected_score = supported.iter().map(|m| m.expected_score).sum::<f64>() / nf;
    s.mean_avg_crafts = supported.iter().map(|m| m.avg_crafts).sum::<f64>() / nf;
    s.mean_avg_charges_used = supported.iter().map(|m| m.avg_charges_used).sum::<f64>() / nf;

    if !std_sup.is_empty() {
        let snf = std_sup.len() as f64;
        s.mean_gold_rate = std_sup.iter().map(|m| m.gold_rate).sum::<f64>() / snf;
        s.mean_silver_or_better_rate = std_sup
            .iter()
            .map(|m| m.silver_or_better_rate)
            .sum::<f64>()
            / snf;
        s.mean_bronze_or_better_rate = std_sup
            .iter()
            .map(|m| m.bronze_or_better_rate)
            .sum::<f64>()
            / snf;
    }
    if !t3_sup.is_empty() {
        let tnf = t3_sup.len() as f64;
        s.mean_stage1_rate = t3_sup.iter().map(|m| m.stage1_rate).sum::<f64>() / tnf;
        s.mean_stage2_rate = t3_sup.iter().map(|m| m.stage2_rate).sum::<f64>() / tnf;
    }
    s
}

fn summarize_dp_missions(missions: &[CosmicDpMissionResult]) -> CosmicDpReportSummary {
    let all_refs: Vec<&CosmicDpMissionResult> = missions.iter().collect();
    let overall = summarize_dp_group(&all_refs);

    let mut by_cat: BTreeMap<String, Vec<&CosmicDpMissionResult>> = BTreeMap::new();
    let mut by_type: BTreeMap<String, Vec<&CosmicDpMissionResult>> = BTreeMap::new();
    for m in missions {
        by_cat.entry(m.category.clone()).or_default().push(m);
        by_type
            .entry(m.mission_type.as_str().to_string())
            .or_default()
            .push(m);
    }

    let by_category = by_cat
        .into_iter()
        .map(|(k, v)| (k, summarize_dp_group(&v)))
        .collect();
    let by_mission_type = by_type
        .into_iter()
        .map(|(k, v)| (k, summarize_dp_group(&v)))
        .collect();

    CosmicDpReportSummary {
        overall,
        by_category,
        by_mission_type,
    }
}
