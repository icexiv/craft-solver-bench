//! Native Protocol v2 mission-level planner for `adapters/icexiv-craft`.
//!
//! Staging draft ready to be dropped into `adapters/icexiv-craft/src/mission_planner.rs`.
//! Zero upstream modifications to `icexiv-craft` (`craft-sim` / `craft-rl`) are required.
//!
//! Key responsibilities:
//! 1. Exact CN 7.55 collectable score inverse (`min_quality_for_collectable_score`) to lower
//!    single-craft quality targets dynamically on follow-up crafts (`U1060`/`U582`/`U1065`/`U1392`).
//! 2. Mission-aware charge allocation across all 10 Cosmic missions:
//!    - Standard 7: `U1060`/`U582`, `U1065`/`U31`, `U586`/`U1067`, `U1392`
//!    - Timed 3-stage: `U1395`/`U1396`/`U1397` (Stage 0/1 unlock protection + Stage 2 `2.0x` pacing)
//! 3. Time-budget awareness via `ExpertSolverConfig::max_steps_limit` (total-step semantics with
//!    hysteresis) and per-craft locked `SpeedPreferenceMode`.
//! 4. Fix for per-step `set_seed` search-tree invalidation: each slot in `SlotSolverPool` is seeded
//!    once per episode and never mutated mid-craft, preserving `PersistentRlTree` TT hits and
//!    zero-debt Adaptive Time Management (`time_bank_ms`).

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;
use std::time::Instant;

use craft_rl::{
    CollectibleGoalMode, ExpertOnlineSolver, ExpertSolveOutput, ExpertSolverConfig,
    ExpertSolverEngine, MlpPolicyValueEvaluator, SpeedPreferenceMode, action_canonical_name,
};
use craft_sim::{EXPERT_ACTION_COUNT, ExpertAction, ExpertRecipeSpec, ExpertState, UtilityWeights};
use serde::{Deserialize, Serialize};

// -----------------------------------------------------------------------------
// Protocol v2 payload mirrors (to be re-exported or moved into `protocol.rs`)
// -----------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct SolverCapabilitiesOutput {
    pub mission_context: bool,
    pub time_budget_aware: bool,
    pub supports_stellar_steady_hand: bool,
    pub supports_material_miracle: &'static str,
    pub macro_reads_good_bonus: bool,
    pub timing_sensitive: bool,
    pub compute_profile: &'static str,
    pub memory_profile: &'static str,
    pub prefers_isolated_process: bool,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct MissionTimingInput {
    #[serde(default)]
    pub model_name: String,
    pub buff_sec: f64,
    pub action_sec: f64,
    pub craft_overhead_sec: f64,
}

impl Default for MissionTimingInput {
    fn default() -> Self {
        Self {
            model_name: "standard_live".to_string(),
            buff_sec: 2.2,
            action_sec: 3.2,
            craft_overhead_sec: 5.0,
        }
    }
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct MissionStageSpecInput {
    pub stage: u8,
    #[serde(default)]
    pub threshold: Option<u32>,
    pub multiplier_pct: u32,
    pub recover_time_sec: u32,
    pub recover_charges: u8,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionIngredientInput {
    pub item_id: u32,
    pub amount: u32,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct MissionSupplyInput {
    pub item_id: u32,
    pub initial_qty: u32,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct MissionDeliverableInput {
    pub item_id: u32,
    pub required_qty: u32,
}

fn deserialize_u32_map<'de, D>(deserializer: D) -> Result<BTreeMap<u32, u32>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let raw = BTreeMap::<String, u32>::deserialize(deserializer)?;
    let mut out = BTreeMap::new();
    for (k, v) in raw {
        let parsed = k
            .parse::<u32>()
            .map_err(|e| serde::de::Error::custom(format!("invalid u32 map key '{k}': {e}")))?;
        out.insert(parsed, v);
    }
    Ok(out)
}

/// Lightweight timing model for `StepMissionContextInput` (omits unused `model_name: String`).
#[allow(dead_code)]
#[derive(Debug, Clone, Copy, Deserialize)]
pub struct StepMissionTimingInput {
    pub buff_sec: f64,
    pub action_sec: f64,
    #[serde(default = "default_craft_overhead_sec")]
    pub craft_overhead_sec: f64,
}

const fn default_craft_overhead_sec() -> f64 {
    5.0
}

impl Default for StepMissionTimingInput {
    fn default() -> Self {
        Self {
            buff_sec: 2.2,
            action_sec: 3.2,
            craft_overhead_sec: 5.0,
        }
    }
}

fn deserialize_duty_action<'de, D>(deserializer: D) -> Result<DutyActionKind, D::Error>
where
    D: serde::Deserializer<'de>,
{
    struct DutyVisitor;

    impl<'de> serde::de::Visitor<'de> for DutyVisitor {
        type Value = DutyActionKind;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a duty_action string")
        }

        fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<DutyActionKind, E> {
            Ok(DutyActionKind::parse(v))
        }
    }

    deserializer.deserialize_str(DutyVisitor)
}

/// Lightweight subset of `MissionContextInput` used on `step` requests.
/// Ignores per-step unused `remaining_supply` and `inventory` BTreeMaps to eliminate heap allocs.
#[derive(Debug, Clone, Deserialize)]
pub struct StepMissionContextInput {
    #[serde(default)]
    pub remaining_duty_charges: u8,
    #[serde(default, deserialize_with = "deserialize_duty_action")]
    pub duty_action: DutyActionKind,
    #[serde(default)]
    pub mission_elapsed_sec: f64,
    #[serde(default)]
    pub time_remaining_sec: Option<f64>,
    #[serde(default)]
    pub timing_model: StepMissionTimingInput,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct MissionContextInput {
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub mission_episode_idx: usize,
    pub craft_attempt_idx: usize,
    pub recipe_role: String,
    pub recipe_id: u32,
    #[serde(default, deserialize_with = "deserialize_u32_map")]
    pub remaining_supply: BTreeMap<u32, u32>,
    #[serde(default, deserialize_with = "deserialize_u32_map")]
    pub inventory: BTreeMap<u32, u32>,
    pub remaining_duty_charges: u8,
    pub duty_action: String,
    pub total_duty_charges: u8,
    pub time_limit_sec: u32,
    pub mission_elapsed_sec: f64,
    #[serde(default)]
    pub time_remaining_sec: Option<f64>,
    pub completed_crafts: u32,
    pub max_quality_crafts: u32,
    pub deliverables_completed: u32,
    pub deliverables_required: u32,
    #[serde(default)]
    pub timing_model: MissionTimingInput,
    #[serde(default)]
    pub mission_score: Option<u32>,
    #[serde(default)]
    pub current_stage: Option<u8>,
    #[serde(default)]
    pub current_multiplier_pct: Option<u32>,
    #[serde(default)]
    pub bronze_score: Option<u32>,
    #[serde(default)]
    pub silver_score: Option<u32>,
    #[serde(default)]
    pub gold_score: Option<u32>,
    #[serde(default)]
    pub next_stage_threshold: Option<u32>,
    #[serde(default)]
    pub stages: Option<Vec<MissionStageSpecInput>>,
    #[serde(default)]
    pub mission_type: Option<String>,
    #[serde(default)]
    pub craft_elapsed_sec: Option<f64>,
}

// -----------------------------------------------------------------------------
// Planner configuration & mission taxonomy
// -----------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MissionStrategy {
    /// Two-slot counterfactual comparison between `(b_low, b_high)` with fixed total step budget.
    DualBox,
    /// Value-calibrated Bellman marginal comparison (uses cached NN/root estimates for future crafts).
    Bellman,
    /// Simple dynamic even-cap baseline inside native mode (for ablation).
    EvenCap,
}

impl MissionStrategy {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "dualbox" | "dual_box" | "dual-box" => Ok(Self::DualBox),
            "bellman" | "bellman_mul" | "bellman_add" => Ok(Self::Bellman),
            "even_cap" | "even-cap" | "evencap" => Ok(Self::EvenCap),
            _ => Err(format!(
                "invalid --mission-strategy '{raw}', expected: dualbox | bellman | even_cap"
            )),
        }
    }
}

#[derive(Debug, Clone)]
pub struct MissionPlannerConfig {
    pub enabled: bool,
    pub time_budget_aware: bool,
    pub strategy: MissionStrategy,
    /// Base `DualBox` spending threshold `tau` on value gain `V(b_high) - V(b_low)`.
    pub dualbox_tau: f32,
    /// Fraction of step `budget_ms` allocated to the `b_low` (save) tree; remainder goes to `b_high`.
    pub dualbox_save_ratio: f32,
    /// Manual `SpeedPreferenceMode` value when speeding up unlocks an extra timed craft.
    pub timed_speed_u: f32,
    /// Safety buffer in seconds subtracted before computing `max_steps_limit`.
    pub time_safety_margin_sec: f64,
    /// Minimum downward drift (in steps) before tightening an active `max_steps_limit` mid-craft.
    pub horizon_hysteresis_steps: u16,
}

impl Default for MissionPlannerConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            time_budget_aware: false,
            strategy: MissionStrategy::DualBox,
            dualbox_tau: 0.12,
            dualbox_save_ratio: 0.35,
            timed_speed_u: 0.72,
            time_safety_margin_sec: 3.5,
            horizon_hysteresis_steps: 3,
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash)]
pub enum DutyActionKind {
    StellarSteadyHand,
    MaterialMiracle,
    #[default]
    None,
}

impl DutyActionKind {
    pub fn parse(raw: &str) -> Self {
        match raw {
            "stellar_steady_hand" | "StellarSteadyHand" => return Self::StellarSteadyHand,
            "material_miracle" | "MaterialMiracle" => return Self::MaterialMiracle,
            "" | "none" | "None" => return Self::None,
            _ => {}
        }
        let norm: String = raw
            .chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .map(|c| c.to_ascii_lowercase())
            .collect();
        match norm.as_str() {
            "stellarsteadyhand" => Self::StellarSteadyHand,
            "materialmiracle" => Self::MaterialMiracle,
            _ => Self::None,
        }
    }

    pub const fn to_action(self) -> Option<ExpertAction> {
        match self {
            Self::StellarSteadyHand => Some(ExpertAction::StellarSteadyHand),
            Self::MaterialMiracle => Some(ExpertAction::MaterialMiracle),
            Self::None => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MissionKind {
    FixedChain,
    FixedMulti,
    LimitedMultiScore,
    ScoreTimed3Stage,
}

impl MissionKind {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "fixed_chain" => Self::FixedChain,
            "fixed_multi" => Self::FixedMulti,
            "limited_multi_score" => Self::LimitedMultiScore,
            "score_timed_3stage" => Self::ScoreTimed3Stage,
            _ => Self::LimitedMultiScore,
        }
    }
}

/// Recipe scoring semantics inferred from `ProtocolMissionRecipeEntry` / `ProtocolCase`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RecipeScoringClass {
    /// Hard `reqQ == maxQ` intermediate (`+80` on pass, `0` otherwise).
    ExpertReqQIntermediate,
    /// Hard `reqQ == maxQ` final (`+1000` on pass, `0` otherwise).
    ExpertReqQFinal,
    /// Standard HQ-roll final (`+800` HQ / `+200` NQ, e.g. `U31` final `36206`).
    NormalHqFinal,
    /// Collectable with 3-tier `CollectablesShopRefine` percentage triple (default `[50, 60, 85]`).
    CollectableFinal { refin: [u16; 3] },
}

// -----------------------------------------------------------------------------
// Exact CN 7.55 collectable forward & inverse scoring (mirrors `runner/src/mission/scoring.rs`)
// -----------------------------------------------------------------------------

/// Exact collectability cutoffs `(max_quality * refin[k]) / 1000`.
#[inline]
pub fn collectability_tiers(max_quality: u32, refin: [u16; 3]) -> [u32; 3] {
    let mq = u64::from(max_quality);
    [
        ((mq * u64::from(refin[0])) / 1000) as u32,
        ((mq * u64::from(refin[1])) / 1000) as u32,
        ((mq * u64::from(refin[2])) / 1000) as u32,
    ]
}

/// Exact CN 7.55 collectable base score for a completed craft.
#[allow(dead_code)]
#[inline]
pub fn score_collectable_cn755(final_quality: u32, max_quality: u32, refin: [u16; 3]) -> u32 {
    if max_quality == 0 || refin[2] >= 100 {
        return 0;
    }
    let c = final_quality / 10;
    let tiers = collectability_tiers(max_quality, refin);
    if c < tiers[0] {
        0
    } else if c < tiers[1] {
        100
    } else if c < tiers[2] {
        300
    } else {
        let pct_int = ((u64::from(final_quality) * 100) / u64::from(max_quality)).min(100) as u32;
        let high = u32::from(refin[2]);
        let span = 100 - high;
        let step = 300 / span;
        700 + pct_int.saturating_sub(high) * step
    }
}

/// Exact minimum raw quality `Q` needed to achieve at least `need_score` on a CN 7.55 collectable.
/// Returns `None` if `need_score > 1000` (unreachable in a single craft).
pub fn min_quality_for_collectable_score(
    need_score: u32,
    max_quality: u32,
    refin: [u16; 3],
) -> Option<u32> {
    if need_score == 0 {
        return Some(0);
    }
    if need_score > 1000 || max_quality == 0 || refin[2] >= 100 {
        return None;
    }
    let tiers = collectability_tiers(max_quality, refin);
    if need_score <= 100 {
        return Some((tiers[0].saturating_mul(10)).min(max_quality));
    }
    if need_score <= 300 {
        return Some((tiers[1].saturating_mul(10)).min(max_quality));
    }
    if need_score <= 700 {
        return Some((tiers[2].saturating_mul(10)).min(max_quality));
    }
    let high = u32::from(refin[2]);
    let span = 100 - high;
    let step = 300 / span;
    if step == 0 {
        return Some(max_quality);
    }
    let extra_steps = (need_score - 700).div_ceil(step);
    let pct_need = (high + extra_steps).min(100);
    let q_from_pct = ((u64::from(pct_need) * u64::from(max_quality)).div_ceil(100)) as u32;
    let q_floor = tiers[2].saturating_mul(10);
    Some(q_from_pct.max(q_floor).min(max_quality))
}

/// Infer `refin` percentage triple from `grade_thresholds` `[low*10, high*10, max_quality]`.
/// Falls back to CN 7.55 standard `[50, 60, 85]` when tiers match cosmic defaults.
pub fn infer_collectable_refin(max_quality: u32, tiers: [u32; 3]) -> [u16; 3] {
    if max_quality == 0 {
        return [50, 60, 85];
    }
    let low_pct = ((u64::from(tiers[0]) * 100 + u64::from(max_quality) / 2) / u64::from(max_quality))
        .clamp(1, 95) as u16;
    let high_pct =
        ((u64::from(tiers[1]) * 100 + u64::from(max_quality) / 2) / u64::from(max_quality))
            .clamp(low_pct as u64 + 1, 99) as u16;
    // All 6 Cosmic collectables in 7.x use [50, 60, 85] (protocol transmits [low*10, high*10, maxQ]).
    if low_pct == 50 && high_pct == 85 {
        [50, 60, 85]
    } else if low_pct < high_pct && (100 - high_pct) > 0 && 300 % (100 - high_pct) == 0 {
        let mid_pct = (low_pct + 10).min(high_pct.saturating_sub(1)).max(low_pct);
        [low_pct, mid_pct, high_pct]
    } else {
        [50, 60, 85]
    }
}

// -----------------------------------------------------------------------------
// Mission-level cached recipe metadata & per-craft plan
// -----------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct MappedMissionRecipe {
    pub recipe_id: u32,
    pub role: String,
    pub ingredients: Vec<MissionIngredientInput>,
    pub scoring_class: RecipeScoringClass,
    pub base_spec: ExpertRecipeSpec,
}

/// Output of mission-level planning at `episode_start` for a single craft.
#[allow(dead_code)]
#[derive(Debug, Clone)]
pub struct CraftExecutionPlan {
    /// Adjusted `ExpertRecipeSpec` with updated `target_quality`, `quality_tiers`, `utility_weights`.
    pub adjusted_spec: ExpertRecipeSpec,
    /// Pre-cached `ExpertRecipeSpec` for the lower charge slot (`b_low`) to avoid per-step deep clones.
    pub spec_low: ExpertRecipeSpec,
    /// Pre-cached `ExpertRecipeSpec` for the upper charge slot (`b_high`) to avoid per-step deep clones.
    pub spec_high: ExpertRecipeSpec,
    /// `CollectibleGoalMode` to use (`MultiTier` whenever custom tiers/weights are set).
    pub goal_mode: CollectibleGoalMode,
    /// Lower candidate duty charge budget for this craft (typically `save` slot).
    pub b_low: u8,
    /// Upper candidate duty charge budget for this craft (typically `spend` slot).
    pub b_high: u8,
    /// Effective DualBox spending threshold `tau` (or Bellman ratio parameter).
    pub dualbox_tau: f32,
    /// Optional chain Bellman future success probs `(F_final(0), F_final(1))` on intermediate crafts.
    pub chain_future_final_probs: Option<(f32, f32)>,
    /// Optional Bellman marginal opportunity cost `(F_future(1) - F_future(0))` for `MissionStrategy::Bellman`.
    pub bellman_opportunity_cost: Option<f32>,
    /// Per-craft locked `SpeedPreferenceMode`.
    pub speed_pref: SpeedPreferenceMode,
    /// Initial total-step horizon cap (`None` if ample time or untimed).
    pub max_steps_limit: Option<u16>,
    /// Estimated future crafts after this craft finishes (0 = terminal craft).
    pub future_crafts_est: u32,
}

/// Complete calibration cache key preventing cross-profile (e.g. 1.75x / specialist) and
/// cross-target (e.g. lowered collectable deficit tiers) cache collisions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct CalibCacheKey {
    pub recipe_id: u32,
    pub duty_action: DutyActionKind,
    pub base_progress: u32,
    pub base_quality: u32,
    pub max_cp: u16,
    pub specialist: bool,
    pub splendorous_good_bonus: bool,
    pub quality_tiers: [u32; 3],
    pub utility_w_hq_bits: u32,
    pub utility_w_tiers_bits: [u32; 3],
    pub charges: u8,
}

impl CalibCacheKey {
    pub fn from_spec(spec: &ExpertRecipeSpec, duty_action: DutyActionKind, charges: u8) -> Self {
        let uw = spec.effective_utility_weights();
        Self {
            recipe_id: spec.recipe_id.unwrap_or(0),
            duty_action,
            base_progress: spec.base_progress,
            base_quality: spec.base_quality,
            max_cp: spec.max_cp,
            specialist: spec.specialist,
            splendorous_good_bonus: spec.splendorous_good_bonus,
            quality_tiers: spec.effective_quality_tiers(),
            utility_w_hq_bits: uw.w_hq.to_bits(),
            utility_w_tiers_bits: [
                uw.w_tiers[0].to_bits(),
                uw.w_tiers[1].to_bits(),
                uw.w_tiers[2].to_bits(),
            ],
            charges,
        }
    }
}

/// Per-mission runtime state retained across crafts from `mission_start` to `mission_end`.
#[allow(dead_code)]
pub struct ActiveMissionState {
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub mission_kind: MissionKind,
    pub duty_action: DutyActionKind,
    pub total_duty_charges: u8,
    pub time_limit_sec: u32,
    pub bronze_score: u32,
    pub silver_score: u32,
    pub gold_score: u32,
    pub stages: Vec<MissionStageSpecInput>,
    pub timing: MissionTimingInput,
    pub recipes: Vec<MappedMissionRecipe>,
    /// Process-level calibration cache keyed by full recipe/profile/target fingerprint.
    pub calib_cache: HashMap<CalibCacheKey, (f32, f32)>,
    /// EMA of actual craft total duration (including `craft_overhead_sec`) for timed pacing.
    pub craft_total_sec_ema: f64,
    /// EMA of actual craft action-only duration (excluding `craft_overhead_sec`).
    pub craft_action_sec_ema: f64,
    /// Start timestamp (`mission_elapsed_sec`) of the currently running craft.
    pub current_craft_start_elapsed_sec: f64,
}

impl ActiveMissionState {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        mission_id: String,
        mission_unit_id: u32,
        mission_type_raw: &str,
        duty_action_raw: &str,
        total_duty_charges: u8,
        time_limit_sec: u32,
        bronze_score: Option<u32>,
        silver_score: Option<u32>,
        gold_score: Option<u32>,
        stages: Vec<MissionStageSpecInput>,
        timing: MissionTimingInput,
        recipes: Vec<MappedMissionRecipe>,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    ) -> Self {
        let mission_kind = MissionKind::parse(mission_type_raw);
        let duty_action = DutyActionKind::parse(duty_action_raw);

        let mut state = Self {
            mission_id,
            mission_unit_id,
            mission_kind,
            duty_action,
            total_duty_charges,
            time_limit_sec,
            bronze_score: bronze_score.unwrap_or(0),
            silver_score: silver_score.unwrap_or(0),
            gold_score: gold_score.unwrap_or(0),
            stages,
            timing,
            recipes,
            calib_cache: HashMap::new(),
            craft_total_sec_ema: 92.0,
            craft_action_sec_ema: 87.0,
            current_craft_start_elapsed_sec: 0.0,
        };

        // Initialize craft duration estimate from primary repeatable/final recipe via zero-shot NN.
        if let Some(primary) = state
            .recipes
            .iter()
            .find(|r| r.role == "repeatable" || r.role == "final")
            .cloned()
        {
            let (_p0, est_steps) = state.estimate_recipe_nn(&primary.base_spec, 0, neural);
            let avg_step = state.avg_step_sec();
            let act_sec = (f64::from(est_steps).clamp(12.0, 55.0)) * avg_step;
            state.craft_action_sec_ema = act_sec;
            state.craft_total_sec_ema = act_sec + state.timing.craft_overhead_sec;
        }
        state
    }

    #[inline]
    pub fn avg_step_sec(&self) -> f64 {
        0.35 * self.timing.buff_sec + 0.65 * self.timing.action_sec
    }

    pub fn find_recipe(&self, recipe_id: u32, role: &str) -> Option<&MappedMissionRecipe> {
        self.recipes
            .iter()
            .find(|r| r.recipe_id == recipe_id && r.role == role)
            .or_else(|| self.recipes.iter().find(|r| r.recipe_id == recipe_id))
    }

    /// Zero-shot NN calibration (`< 25 us`), cached across episodes in the mission.
    pub fn estimate_recipe_nn(
        &mut self,
        base_spec: &ExpertRecipeSpec,
        charges: u8,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    ) -> (f32, f32) {
        let key = CalibCacheKey::from_spec(base_spec, self.duty_action, charges);
        if let Some(&cached) = self.calib_cache.get(&key) {
            return cached;
        }
        let spec_c = clone_spec_with_charges(base_spec, self.duty_action, charges);
        let init_state = ExpertState::initial(&spec_c);
        let res = if let Some(net) = neural {
            let legal = craft_sim::ExpertSim::legal_actions(&init_state, &spec_c);
            let eval = net.evaluate_detailed_with_speed(&init_state, &spec_c, &legal, 0.0);
            (
                eval.max_quality_prob.clamp(0.0, 1.0),
                eval.expected_steps.unwrap_or(30.0).clamp(8.0, 70.0),
            )
        } else {
            (0.5, 30.0)
        };
        self.calib_cache.insert(key, res);
        res
    }

    /// Update EMA craft duration on `episode_end` using elapsed mission seconds.
    pub fn record_craft_finished(&mut self, mission_elapsed_sec_end: f64) {
        let act_sec = (mission_elapsed_sec_end - self.current_craft_start_elapsed_sec).max(0.0);
        if act_sec >= 5.0 && act_sec <= 300.0 {
            let alpha = 0.35;
            self.craft_action_sec_ema =
                (1.0 - alpha) * self.craft_action_sec_ema + alpha * act_sec;
            self.craft_total_sec_ema = self.craft_action_sec_ema + self.timing.craft_overhead_sec;
        }
    }

    /// Compute how many additional crafts of `recipe` the current post-deduction inventory supports.
    pub fn supply_crafts_remaining(
        &self,
        recipe: &MappedMissionRecipe,
        ctx: &MissionContextInput,
    ) -> u32 {
        if recipe.ingredients.is_empty() {
            return ctx.remaining_supply.values().copied().min().unwrap_or(0);
        }
        recipe
            .ingredients
            .iter()
            .map(|ing| {
                let have = ctx.inventory.get(&ing.item_id).copied().unwrap_or(0);
                have / ing.amount.max(1)
            })
            .min()
            .unwrap_or(0)
    }

    /// Build the full per-craft execution plan at `episode_start`.
    pub fn plan_episode_start(
        &mut self,
        base_spec: &ExpertRecipeSpec,
        ctx: &MissionContextInput,
        cfg: &MissionPlannerConfig,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    ) -> CraftExecutionPlan {
        self.current_craft_start_elapsed_sec = ctx.mission_elapsed_sec;

        let recipe_entry = self.find_recipe(ctx.recipe_id, &ctx.recipe_role).cloned();
        let scoring_class = recipe_entry
            .as_ref()
            .map(|r| r.scoring_class)
            .unwrap_or_else(|| infer_scoring_class_from_spec(base_spec, &ctx.recipe_role));

        let k_sup = recipe_entry
            .as_ref()
            .map(|r| self.supply_crafts_remaining(r, ctx))
            .unwrap_or_else(|| ctx.remaining_supply.values().copied().min().unwrap_or(0));
        // Raw mission supply left (critical for `FixedChain` final crafts whose ingredient is the
        // intermediate output, not the base supply box: `remaining_supply` accurately distinguishes
        // Round 1 `final` with 1 spare box from terminal Round 2 `final` with 0 spare boxes).
        let raw_supply_left = ctx.remaining_supply.values().copied().min().unwrap_or(0);

        let current_score = ctx.mission_score.unwrap_or(0);
        let gold_score = ctx.gold_score.unwrap_or(self.gold_score);
        let silver_score = ctx.silver_score.unwrap_or(self.silver_score);
        let bronze_score = ctx.bronze_score.unwrap_or(self.bronze_score);

        // 1. Derive `future_crafts_est` (excluding the current craft).
        let future_crafts_est = match self.mission_kind {
            MissionKind::FixedChain => {
                if ctx.recipe_role == "final" {
                    // `U31`/`U1065` Round 1 final has `raw_supply_left == 1`; Round 2 / `U586`/`U1067` has `0`.
                    raw_supply_left
                } else {
                    // Intermediate always precedes at least 1 final craft (+ any backup round).
                    1 + raw_supply_left
                }
            }
            MissionKind::FixedMulti => {
                let goal_rem = ctx
                    .deliverables_required
                    .saturating_sub(ctx.deliverables_completed)
                    .saturating_sub(1);
                k_sup.min(goal_rem)
            }
            MissionKind::LimitedMultiScore => k_sup,
            MissionKind::ScoreTimed3Stage => {
                if let Some(t_rem) = ctx.time_remaining_sec {
                    let t_after = (t_rem - self.craft_action_sec_ema).max(0.0);
                    let by_time = (t_after / self.craft_total_sec_ema.max(15.0)).floor() as u32;
                    k_sup.min(by_time)
                } else {
                    k_sup
                }
            }
        };

        // 2. Adjust per-craft quality goal to exact CN 7.55 scoring deficit.
        let mut adjusted_spec = base_spec.clone();
        let mut goal_mode = CollectibleGoalMode::MultiTier;

        match self.mission_kind {
            MissionKind::LimitedMultiScore => {
                // `U1060` / `U582` (sup=2, G=1000)
                if let RecipeScoringClass::CollectableFinal { refin } = scoring_class {
                    if future_crafts_est == 0 {
                        // Craft 2: lower quality goal to exact deficit for Gold (and Silver/Bronze fallback).
                        apply_collectable_deficit_goal(
                            &mut adjusted_spec,
                            refin,
                            current_score,
                            bronze_score,
                            silver_score,
                            gold_score,
                        );
                    } else {
                        // Craft 1: chase 1000 (1-shot Gold) with strong 85% (700pt) safety anchor
                        // so Craft 2 only needs 60% (300pt) to clinch Gold.
                        let tiers = collectability_tiers(adjusted_spec.max_quality, refin);
                        adjusted_spec.target_quality = Some(adjusted_spec.max_quality);
                        adjusted_spec.quality_tiers = [
                            (tiers[0] * 10).min(adjusted_spec.max_quality),
                            (tiers[2] * 10).min(adjusted_spec.max_quality),
                            adjusted_spec.max_quality,
                        ];
                        adjusted_spec.utility_weights = UtilityWeights::multi_tier(0.10, 0.30, 0.60);
                    }
                }
            }
            MissionKind::FixedChain => {
                if ctx.recipe_role == "final" {
                    match scoring_class {
                        RecipeScoringClass::CollectableFinal { refin } => {
                            // `U1065` final: Round 2 (`raw_supply_left == 0`) uses exact Gold/Silver deficit!
                            if raw_supply_left == 0 {
                                apply_collectable_deficit_goal(
                                    &mut adjusted_spec,
                                    refin,
                                    current_score,
                                    bronze_score,
                                    silver_score,
                                    gold_score,
                                );
                            } else {
                                // Round 1 final: push for 1000 (1-round Gold 1080), value 85% (700pt) highly.
                                let tiers = collectability_tiers(adjusted_spec.max_quality, refin);
                                adjusted_spec.target_quality = Some(adjusted_spec.max_quality);
                                adjusted_spec.quality_tiers = [
                                    (tiers[0] * 10).min(adjusted_spec.max_quality),
                                    (tiers[2] * 10).min(adjusted_spec.max_quality),
                                    adjusted_spec.max_quality,
                                ];
                                adjusted_spec.utility_weights =
                                    UtilityWeights::multi_tier(0.10, 0.30, 0.60);
                            }
                        }
                        RecipeScoringClass::NormalHqFinal => {
                            // `U31` final (`36206`): align with real NormalHqFinal (+800 HQ / +200 NQ, reqQ=0).
                            adjusted_spec.target_quality = None;
                            adjusted_spec.quality_tiers = [adjusted_spec.max_quality; 3];
                            adjusted_spec.utility_weights = UtilityWeights::hq_with_full_bonus(0.25);
                        }
                        RecipeScoringClass::ExpertReqQFinal
                        | RecipeScoringClass::ExpertReqQIntermediate => {
                            // `U586` / `U1067` hard threshold (`reqQ == maxQ`).
                            let qt = adjusted_spec.max_quality;
                            adjusted_spec.target_quality = Some(qt);
                            adjusted_spec.quality_tiers = [qt; 3];
                            adjusted_spec.utility_weights = UtilityWeights::hard_threshold();
                        }
                    }
                } else {
                    // Intermediate (`U31`/`U586`/`U1065`/`U1067`): hard `reqQ == maxQ`.
                    let qt = adjusted_spec.target_quality.unwrap_or(adjusted_spec.max_quality);
                    adjusted_spec.target_quality = Some(qt);
                    adjusted_spec.quality_tiers = [qt; 3];
                    adjusted_spec.utility_weights = UtilityWeights::hard_threshold();
                }
            }
            MissionKind::FixedMulti => {
                // `U1392` (2 deliverables, B/S/G = 0/1800/2000)
                if let RecipeScoringClass::CollectableFinal { refin } = scoring_class {
                    if future_crafts_est == 0 {
                        // Craft 2: if Craft 1 < 1000, Gold 2000 is unreachable -> downgrade to Silver/Bronze!
                        apply_collectable_deficit_goal(
                            &mut adjusted_spec,
                            refin,
                            current_score,
                            0,
                            silver_score,
                            gold_score,
                        );
                    } else {
                        // M9: Craft 1 pushes hard for 1000 (100% quality, keeping Gold 2000 alive)
                        // while protecting 900 (95% quality, preserving Silver 1800 + base delivery)
                        // instead of treating 95% and a broken 0-pt craft as equivalent.
                        let max_q = adjusted_spec.max_quality;
                        let tiers = collectability_tiers(max_q, refin);
                        let min_q_900 = min_quality_for_collectable_score(900, max_q, refin)
                            .unwrap_or_else(|| (tiers[2] * 10).min(max_q));
                        adjusted_spec.target_quality = Some(max_q);
                        adjusted_spec.quality_tiers = [min_q_900, min_q_900, max_q];
                        adjusted_spec.utility_weights = UtilityWeights::multi_tier(0.15, 0.0, 0.85);
                    }
                }
            }
            MissionKind::ScoreTimed3Stage => {
                // `U1395` / `U1396` / `U1397`
                if let RecipeScoringClass::CollectableFinal { refin } = scoring_class {
                    let stage = ctx.current_stage.unwrap_or(0);
                    let mult_pct = ctx.current_multiplier_pct.unwrap_or(100).max(100);
                    let next_thr = ctx.next_stage_threshold;
                    if stage < 2
                        && let Some(thr) = next_thr
                        && future_crafts_est == 0
                    {
                        // Last craft before stage timeout: focus directly on the exact base score
                        // required to unlock the next stage (+150..360s & +1..6 charges!).
                        let score_gap = thr.saturating_sub(current_score);
                        let base_need = (u64::from(score_gap) * 100).div_ceil(u64::from(mult_pct)) as u32;
                        if let Some(q_unlock) =
                            min_quality_for_collectable_score(base_need, adjusted_spec.max_quality, refin)
                            && q_unlock > 0
                        {
                            let max_q = adjusted_spec.max_quality;
                            adjusted_spec.target_quality = Some(max_q);
                            if q_unlock >= max_q {
                                // M10: Full 100% quality is required to unlock next stage (+180..360s):
                                // devote 95% weight to the unlock tier rather than settling at 85%.
                                let tiers = collectability_tiers(max_q, refin);
                                let t2 = (tiers[2] * 10).min(max_q);
                                adjusted_spec.quality_tiers = [t2, max_q, max_q];
                                adjusted_spec.utility_weights =
                                    UtilityWeights::multi_tier(0.05, 0.0, 0.95);
                            } else {
                                adjusted_spec.quality_tiers = [q_unlock, q_unlock, max_q];
                                adjusted_spec.utility_weights =
                                    UtilityWeights::multi_tier(0.75, 0.0, 0.25);
                            }
                        }
                    } else {
                        // Standard 3-tier collectable objective aligned with 100/300/700..1000 curve.
                        let tiers = collectability_tiers(adjusted_spec.max_quality, refin);
                        adjusted_spec.target_quality = Some(adjusted_spec.max_quality);
                        adjusted_spec.quality_tiers = [
                            (tiers[0] * 10).min(adjusted_spec.max_quality),
                            (tiers[2] * 10).min(adjusted_spec.max_quality),
                            adjusted_spec.max_quality,
                        ];
                        adjusted_spec.utility_weights = UtilityWeights::multi_tier(0.10, 0.40, 0.50);
                    }
                }
            }
        }

        // Prevent upstream `CollectibleGoalMode::TopTier` from overwriting our custom tiers.
        if adjusted_spec.utility_weights.w_hq > 1e-5 {
            goal_mode = CollectibleGoalMode::MultiTier;
        }

        // 3. Allocate candidate duty charge budgets `(b_low, b_high)` & spending threshold `tau`.
        let (b_low, b_high, dualbox_tau, chain_future_final_probs, bellman_opportunity_cost) =
            self.plan_charge_bracket(
                &adjusted_spec,
                ctx,
                cfg,
                future_crafts_est,
                raw_supply_left,
                current_score,
                neural,
            );

        // 4. Compute time horizon cap (`max_steps_limit`) and locked `SpeedPreferenceMode`.
        let max_steps_limit = if cfg.time_budget_aware {
            compute_initial_max_steps_limit(
                ctx.time_remaining_sec,
                &ctx.timing_model,
                cfg.time_safety_margin_sec,
            )
        } else {
            None
        };

        let speed_pref = if cfg.time_budget_aware && self.mission_kind == MissionKind::ScoreTimed3Stage {
            let (p_full_est, _) = self.estimate_recipe_nn(&adjusted_spec, b_high, neural);
            self.choose_timed_speed_pref(ctx.time_remaining_sec, future_crafts_est, p_full_est, cfg)
        } else {
            SpeedPreferenceMode::Auto
        };

        let spec_low = clone_spec_with_charges(&adjusted_spec, self.duty_action, b_low);
        let spec_high = clone_spec_with_charges(&adjusted_spec, self.duty_action, b_high);

        CraftExecutionPlan {
            adjusted_spec,
            spec_low,
            spec_high,
            goal_mode,
            b_low,
            b_high,
            dualbox_tau,
            chain_future_final_probs,
            bellman_opportunity_cost,
            speed_pref,
            max_steps_limit,
            future_crafts_est,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn plan_charge_bracket(
        &mut self,
        adjusted_spec: &ExpertRecipeSpec,
        ctx: &MissionContextInput,
        cfg: &MissionPlannerConfig,
        future_crafts_est: u32,
        k_sup: u32,
        current_score: u32,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    ) -> (u8, u8, f32, Option<(f32, f32)>, Option<f32>) {
        let rem = ctx.remaining_duty_charges;
        if rem == 0 {
            return (0, 0, cfg.dualbox_tau, None, None);
        }

        // EvenCap ablation inside native mode.
        if cfg.strategy == MissionStrategy::EvenCap {
            let denom = 1 + future_crafts_est;
            let cap = if denom <= 1 {
                rem
            } else {
                (u32::from(rem) / denom) as u8
            };
            return (cap, cap, cfg.dualbox_tau, None, None);
        }

        // M8: When `MissionStrategy::Bellman` is active and future crafts remain, compute the
        // calibrated NN marginal opportunity cost of saving 1 charge for a future craft.
        let bellman_opp = if cfg.strategy == MissionStrategy::Bellman && future_crafts_est > 0 {
            let (p_fut_0, _) = self.estimate_recipe_nn(adjusted_spec, 0, neural);
            let (p_fut_1, _) = self.estimate_recipe_nn(adjusted_spec, 1, neural);
            Some((p_fut_1 - p_fut_0).clamp(0.02, 0.50))
        } else {
            None
        };

        match self.mission_kind {
            MissionKind::LimitedMultiScore => {
                if future_crafts_est == 0 {
                    (rem, rem, cfg.dualbox_tau, None, None)
                } else {
                    (0, rem.min(1), cfg.dualbox_tau.max(0.14), None, bellman_opp)
                }
            }
            MissionKind::FixedMulti => {
                // `U1392`: 2 deliverables, SSH x 2
                if future_crafts_est == 0 {
                    (rem, rem, cfg.dualbox_tau, None, None)
                } else {
                    // Never spend 2 charges on Craft 1 when Craft 2 still remains.
                    (0, rem.min(1), cfg.dualbox_tau, None, bellman_opp)
                }
            }
            MissionKind::FixedChain => {
                if ctx.recipe_role == "final" {
                    if k_sup == 0 {
                        // Terminal final craft (`U586`, `U1067`, or Round 2 of `U31`/`U1065`): release all!
                        (rem, rem, cfg.dualbox_tau, None, None)
                    } else {
                        // Round 1 final of `U31`/`U1065`: willing to spend charge to clinch 1-round Gold.
                        (0, rem.min(1), cfg.dualbox_tau, None, bellman_opp)
                    }
                } else {
                    // Intermediate craft of a sequential chain.
                    // L5: Align `U31` NormalHqFinal valuation with `hq_with_full_bonus(0.25)`.
                    let final_probs = self
                        .recipes
                        .iter()
                        .find(|r| r.role == "final")
                        .cloned()
                        .map(|fin| {
                            let mut eval_spec = fin.base_spec.clone();
                            if fin.scoring_class == RecipeScoringClass::NormalHqFinal {
                                eval_spec.utility_weights = UtilityWeights::hq_with_full_bonus(0.25);
                            }
                            let (f0, _) = self.estimate_recipe_nn(&eval_spec, 0, neural);
                            let (f1, _) = self.estimate_recipe_nn(&eval_spec, 1, neural);
                            (f0.max(0.01), f1.max(f0.max(0.01)))
                        });

                    if k_sup == 0 && current_score >= 700 {
                        // Round 2 intermediate of `U1065` when Round 1 already scored 700+:
                        // Round 2 final will be trivial (60% quality), so intermediate is the bottleneck!
                        (0, rem.min(1), 0.05, None, bellman_opp)
                    } else if k_sup == 0 {
                        // Zero-retry chain (`U586`/`U1067`) or Round 2 after failed Round 1:
                        // Reserve charge for harder final unless intermediate is in real danger.
                        (0, rem.min(1), 0.20, final_probs, bellman_opp)
                    } else {
                        // Round 1 intermediate with backup supply (`U31`/`U1065`): strongly prefer saving charge.
                        (0, rem.min(1), 0.24, final_probs, bellman_opp)
                    }
                }
            }
            MissionKind::ScoreTimed3Stage => {
                let stage = ctx.current_stage.unwrap_or(0);
                let total_crafts_from_now = 1 + future_crafts_est;

                if stage >= 2 {
                    // Stage 2 (`2.0x`): pure harvest over remaining time and charges.
                    if total_crafts_from_now <= 1 {
                        (rem, rem, cfg.dualbox_tau, None, None)
                    } else {
                        let base = (u32::from(rem) / total_crafts_from_now) as u8;
                        let hi = rem.min(base.saturating_add(1));
                        (base, hi, cfg.dualbox_tau.min(0.10), None, bellman_opp)
                    }
                } else {
                    // Stage 0 or Stage 1: ensure timely unlock without wasting the entire pool.
                    let mult_pct = ctx.current_multiplier_pct.unwrap_or(100).max(100);
                    let score_gap = ctx
                        .next_stage_threshold
                        .unwrap_or(1000)
                        .saturating_sub(current_score);
                    let base_need =
                        (u64::from(score_gap) * 100).div_ceil(u64::from(mult_pct)) as u32;
                    let crafts_needed = base_need.div_ceil(1000).max(1);

                    if total_crafts_from_now <= crafts_needed {
                        // Tight deadline to unlock next stage: permit up to 2 charges to avoid mission end.
                        let lo = rem.min(1);
                        let hi = rem.min(2);
                        (lo, hi, 0.08, None, bellman_opp)
                    } else {
                        // Ample time in Stage 0/1: distribute smoothly while saving surplus for Stage 2.
                        let denom = total_crafts_from_now.saturating_add(1);
                        let base = (u32::from(rem) / denom) as u8;
                        let hi = rem.min(base.saturating_add(1));
                        (base, hi, cfg.dualbox_tau.min(0.10), None, bellman_opp)
                    }
                }
            }
        }
    }

    fn choose_timed_speed_pref(
        &self,
        time_remaining_sec: Option<f64>,
        future_crafts_est: u32,
        p_full_est: f32,
        cfg: &MissionPlannerConfig,
    ) -> SpeedPreferenceMode {
        let Some(t_rem) = time_remaining_sec else {
            return SpeedPreferenceMode::Auto;
        };
        if future_crafts_est == 0 && t_rem > 1.25 * self.craft_action_sec_ema {
            // Final craft with comfortable time cushion: prioritize maximum quality stability.
            return SpeedPreferenceMode::Manual(0.0);
        }
        let t_auto = self.craft_total_sec_ema.max(20.0);
        let t_fast = (0.84 * t_auto).max(15.0);
        let n_auto = (t_rem / t_auto).floor() as u32;
        let n_fast = (t_rem / t_fast).floor() as u32;
        if n_fast > n_auto && p_full_est >= 0.82 {
            SpeedPreferenceMode::Manual(cfg.timed_speed_u.clamp(0.0, 1.0))
        } else {
            SpeedPreferenceMode::Auto
        }
    }
}

/// Apply exact CN 7.55 collectable deficit thresholds (`bronze` / `silver` / `gold`) onto `spec`.
pub fn apply_collectable_deficit_goal(
    spec: &mut ExpertRecipeSpec,
    refin: [u16; 3],
    current_score: u32,
    bronze_score: u32,
    silver_score: u32,
    gold_score: u32,
) {
    let max_q = spec.max_quality;
    let need_gold = gold_score.saturating_sub(current_score);
    let need_silver = silver_score.saturating_sub(current_score);
    let need_bronze = bronze_score.saturating_sub(current_score);

    let q_gold_opt = if gold_score > 0 {
        min_quality_for_collectable_score(need_gold, max_q, refin)
    } else {
        None
    };
    let q_silver_opt = if silver_score > 0 {
        min_quality_for_collectable_score(need_silver, max_q, refin)
    } else {
        None
    };
    let q_bronze_opt = if bronze_score > 0 {
        min_quality_for_collectable_score(need_bronze, max_q, refin)
    } else {
        Some(0)
    };

    match (q_gold_opt, q_silver_opt) {
        (Some(0), _) => {
            // Already reached Gold (or pure completion suffices).
            spec.target_quality = None;
            spec.quality_tiers = [0, 0, 0];
            spec.utility_weights = UtilityWeights::pure_completion();
        }
        (Some(qg), Some(qs)) if qs > 0 && qs < qg => {
            let qb = q_bronze_opt.unwrap_or(0).min(qs);
            spec.target_quality = Some(qg);
            if qb > 0 && qb < qs {
                spec.quality_tiers = [qb, qs, qg];
                spec.utility_weights = UtilityWeights::multi_tier(0.10, 0.25, 0.65);
            } else {
                spec.quality_tiers = [qs, qs, qg];
                spec.utility_weights = UtilityWeights::multi_tier(0.25, 0.0, 0.75);
            }
        }
        (Some(qg), _) => {
            // Gold is reachable and either Silver is already met or equals Gold threshold.
            let qb = q_bronze_opt.unwrap_or(0).min(qg);
            spec.target_quality = Some(qg);
            if qb > 0 && qb < qg {
                spec.quality_tiers = [qb, qg, qg];
                spec.utility_weights = UtilityWeights::multi_tier(0.15, 0.0, 0.85);
            } else {
                spec.quality_tiers = [qg, qg, qg];
                spec.utility_weights = UtilityWeights::hard_threshold();
            }
        }
        (None, Some(0)) => {
            // Gold unreachable in 1 craft, Silver already met -> pure completion.
            spec.target_quality = None;
            spec.quality_tiers = [0, 0, 0];
            spec.utility_weights = UtilityWeights::pure_completion();
        }
        (None, Some(qs)) => {
            // Gold unreachable (e.g. `U1392` Craft 1 < 1000), aim precisely for Silver!
            let qb = q_bronze_opt.unwrap_or(0).min(qs);
            spec.target_quality = Some(qs);
            if qb > 0 && qb < qs {
                spec.quality_tiers = [qb, qs, qs];
                spec.utility_weights = UtilityWeights::multi_tier(0.20, 0.0, 0.80);
            } else {
                spec.quality_tiers = [qs, qs, qs];
                spec.utility_weights = UtilityWeights::hard_threshold();
            }
        }
        (None, None) => {
            // Neither Gold nor Silver reachable -> aim for Bronze or pure completion.
            if let Some(qb) = q_bronze_opt
                && qb > 0
            {
                spec.target_quality = Some(qb);
                spec.quality_tiers = [qb, qb, qb];
                spec.utility_weights = UtilityWeights::hard_threshold();
            } else {
                spec.target_quality = None;
                spec.quality_tiers = [0, 0, 0];
                spec.utility_weights = UtilityWeights::pure_completion();
            }
        }
    }
}

/// Smoothly blend average step duration (mid/early craft: 35% buff + 65% action) down to
/// conservative `action_sec` when `< 25s` remain, avoiding both premature mid-craft truncation
/// and endgame timeout busts.
#[inline]
pub fn effective_horizon_step_sec_raw(usable_sec: f64, buff_sec: f64, action_sec: f64) -> f64 {
    let act = action_sec.max(1.0);
    let buff = buff_sec.max(1.0).min(act);
    let avg = 0.35 * buff + 0.65 * act;
    // >= 55s: pure avg (~2.85s); <= 25s: pure conservative act (3.2s); linear ramp in between.
    let alpha = ((55.0 - usable_sec) / 30.0).clamp(0.0, 1.0);
    avg * (1.0 - alpha) + act * alpha
}

#[inline]
pub fn effective_horizon_step_sec(usable_sec: f64, timing: &MissionTimingInput) -> f64 {
    effective_horizon_step_sec_raw(usable_sec, timing.buff_sec, timing.action_sec)
}

/// Compute initial total-step `max_steps_limit` at `episode_start` (`step == 1`).
pub fn compute_initial_max_steps_limit(
    time_remaining_sec: Option<f64>,
    timing: &MissionTimingInput,
    safety_margin_sec: f64,
) -> Option<u16> {
    let t_rem = time_remaining_sec?;
    let usable = (t_rem - safety_margin_sec).max(0.0);
    let step_sec = effective_horizon_step_sec(usable, timing);
    let safe_steps = (usable / step_sec).floor() as u16;
    if safe_steps <= 45 {
        Some(safe_steps.max(1))
    } else {
        None
    }
}

/// H4: Mid-craft bidirectional hysteresis update for total-step `max_steps_limit`:
/// - Uses smooth blended `effective_horizon_step_sec` (avg mid-craft -> conservative `action_sec` < 25s);
/// - Allows BOTH tightening AND relaxation when early buffs save time (`candidate_total >= prev + hysteresis`);
/// - Drops tightening hysteresis to `1` in the endgame danger zone (`safe_rem <= 8`) so 0-step skills
///   consuming `buff_sec` without incrementing `state.step` trigger immediate tightening before timeout.
pub fn update_mid_craft_max_steps_limit_raw(
    current_limit: Option<u16>,
    current_step: u16,
    time_remaining_sec: Option<f64>,
    buff_sec: f64,
    action_sec: f64,
    safety_margin_sec: f64,
    hysteresis_steps: u16,
) -> Option<u16> {
    let Some(t_rem) = time_remaining_sec else {
        return current_limit;
    };
    let usable = (t_rem - safety_margin_sec).max(0.0);
    let step_sec = effective_horizon_step_sec_raw(usable, buff_sec, action_sec);
    let safe_rem = (usable / step_sec).floor() as u16;
    let elapsed_steps = current_step.saturating_sub(1);
    let candidate_total = elapsed_steps.saturating_add(safe_rem.max(1));
    let tighten_hyst = if safe_rem <= 8 {
        1
    } else {
        hysteresis_steps.max(1)
    };
    let relax_hyst = hysteresis_steps.max(1);

    match current_limit {
        Some(prev) => {
            if candidate_total.saturating_add(tighten_hyst) <= prev {
                Some(candidate_total)
            } else if safe_rem > 48 {
                None
            } else if candidate_total >= prev.saturating_add(relax_hyst) {
                Some(candidate_total)
            } else {
                Some(prev)
            }
        }
        None => {
            if safe_rem <= 36 {
                Some(candidate_total)
            } else {
                None
            }
        }
    }
}

#[allow(dead_code)]
pub fn update_mid_craft_max_steps_limit(
    current_limit: Option<u16>,
    current_step: u16,
    time_remaining_sec: Option<f64>,
    timing: &MissionTimingInput,
    safety_margin_sec: f64,
    hysteresis_steps: u16,
) -> Option<u16> {
    update_mid_craft_max_steps_limit_raw(
        current_limit,
        current_step,
        time_remaining_sec,
        timing.buff_sec,
        timing.action_sec,
        safety_margin_sec,
        hysteresis_steps,
    )
}

// -----------------------------------------------------------------------------
// Slot-isolated persistent solver pool (FIXES per-step `set_seed` tree reset!)
// -----------------------------------------------------------------------------

#[inline]
pub fn derive_slot_seed(episode_seed: u64, slot_id: u8) -> u64 {
    let mut x = episode_seed ^ u64::from(slot_id).wrapping_mul(0x9E37_79B9_7F4A_7C15);
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = x;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

#[inline]
pub fn set_spec_charges(spec: &mut ExpertRecipeSpec, duty_action: DutyActionKind, charges: u8) {
    match duty_action {
        DutyActionKind::StellarSteadyHand => spec.stellar_steady_hand_charges = charges,
        DutyActionKind::MaterialMiracle => spec.material_miracle_charges = charges,
        DutyActionKind::None => {}
    }
}

#[inline]
pub fn clone_spec_with_charges(
    spec: &ExpertRecipeSpec,
    duty_action: DutyActionKind,
    charges: u8,
) -> ExpertRecipeSpec {
    let mut s = spec.clone();
    set_spec_charges(&mut s, duty_action, charges);
    s
}

#[inline]
pub fn clone_state_with_charges(
    state: &ExpertState,
    duty_action: DutyActionKind,
    charges: u8,
) -> ExpertState {
    let mut st = *state;
    match duty_action {
        DutyActionKind::StellarSteadyHand => st.steady_hand_charges = charges,
        DutyActionKind::MaterialMiracle => st.material_miracle_charges = charges,
        DutyActionKind::None => {}
    }
    st
}

struct PooledSlotSolver {
    solver: ExpertOnlineSolver,
    max_sims: Option<u32>,
    sh_det_c_scale: Option<f32>,
}

#[inline]
fn slot_config_matches(
    entry: &PooledSlotSolver,
    engine: ExpertSolverEngine,
    cfg: &ExpertSolverConfig,
    max_sims: Option<u32>,
    sh_det_c_scale: Option<f32>,
) -> bool {
    let cur = entry.solver.config();
    entry.solver.effective_engine() == engine
        && cur.budget_ms == cfg.budget_ms
        && cur.num_threads == cfg.num_threads
        && cur.speed_preference == cfg.speed_preference
        && cur.max_steps_limit == cfg.max_steps_limit
        && cur.collectible_goal_mode == cfg.collectible_goal_mode
        && cur.enable_tree_reuse == cfg.enable_tree_reuse
        && cur.enable_adaptive_time == cfg.enable_adaptive_time
        && entry.max_sims == max_sims
        && entry.sh_det_c_scale.map(f32::to_bits) == sh_det_c_scale.map(f32::to_bits)
}

/// Manages persistent `ExpertOnlineSolver` instances keyed by slot (`0 = low/primary`, `1 = high`).
///
/// Crucially, `set_seed` is called ONLY on `begin_episode` (never inside `solve_slot`), so
/// `PersistentRlTree` transposition hits and ATM `time_bank_ms` are preserved across all steps.
pub struct SlotSolverPool {
    episode_seed: u64,
    slots: HashMap<u8, PooledSlotSolver>,
}

impl SlotSolverPool {
    pub fn new(episode_seed: u64) -> Self {
        Self {
            episode_seed,
            slots: HashMap::new(),
        }
    }

    /// Reset all cached trees at episode boundaries and assign fresh deterministic seeds.
    pub fn begin_episode(&mut self, episode_seed: u64) {
        self.episode_seed = episode_seed;
        for (&slot_id, entry) in &mut self.slots {
            entry.solver.reset_search_cache();
            entry.solver.set_seed(derive_slot_seed(episode_seed, slot_id));
        }
    }

    pub fn clear_trees(&mut self) {
        for entry in self.slots.values() {
            entry.solver.reset_search_cache();
        }
    }

    /// Solve on `slot_id` without mutating seed mid-episode, forwarding `max_sims` & `sh_det_c_scale`.
    #[allow(clippy::too_many_arguments)]
    pub fn solve_slot(
        &mut self,
        slot_id: u8,
        engine: ExpertSolverEngine,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
        budget_ms: u64,
        max_sims: Option<u32>,
        sh_det_c_scale: Option<f32>,
        threads: usize,
        speed_pref: SpeedPreferenceMode,
        max_steps_limit: Option<u16>,
        goal_mode: CollectibleGoalMode,
        enable_tree_reuse: bool,
        enable_adaptive_time: bool,
        state: &ExpertState,
        spec: &ExpertRecipeSpec,
    ) -> ExpertSolveOutput {
        let seed = derive_slot_seed(self.episode_seed, slot_id);
        let cfg = ExpertSolverConfig {
            budget_ms,
            num_threads: threads.max(1),
            top_k: EXPERT_ACTION_COUNT,
            seed,
            speed_preference: speed_pref.normalized(),
            max_steps_limit,
            collectible_goal_mode: goal_mode,
            enable_tree_reuse,
            enable_adaptive_time,
            ..ExpertSolverConfig::default()
        };

        let need_build = !matches!(
            self.slots.get(&slot_id),
            Some(existing) if slot_config_matches(existing, engine, &cfg, max_sims, sh_det_c_scale)
        );
        if need_build {
            let mut solver = ExpertOnlineSolver::with_engine(engine, neural.cloned(), cfg);
            if engine == ExpertSolverEngine::RlShDet
                && (max_sims.is_some() || sh_det_c_scale.is_some())
            {
                let mut eff = solver.effective_sh_det_config();
                if let Some(ms) = max_sims {
                    eff.max_sims = Some(ms);
                }
                if let Some(cs) = sh_det_c_scale {
                    eff.c_scale = cs;
                }
                solver = solver.with_sh_det_config(eff);
            }
            self.slots.insert(
                slot_id,
                PooledSlotSolver {
                    solver,
                    max_sims,
                    sh_det_c_scale,
                },
            );
        }
        // NOTE: Do NOT call `set_seed(...)` here! `seed` is fixed for the entire episode.
        self.slots
            .get(&slot_id)
            .expect("slot initialized")
            .solver
            .solve(state, spec)
    }

    #[cfg(test)]
    pub fn slot_seed(&self, slot_id: u8) -> Option<u64> {
        self.slots.get(&slot_id).map(|e| e.solver.config().seed)
    }

    #[cfg(test)]
    pub fn slot_sh_det_config(&self, slot_id: u8) -> Option<(Option<u32>, f32)> {
        self.slots.get(&slot_id).map(|e| {
            let c = e.solver.effective_sh_det_config();
            (c.max_sims, c.c_scale)
        })
    }
}

// -----------------------------------------------------------------------------
// Per-step DualBox / Bellman decision execution
// -----------------------------------------------------------------------------

#[allow(dead_code)]
#[derive(Debug, Clone)]
pub struct NativeStepDecision {
    pub action: String,
    pub solve_wall_us: u64,
    pub iterations: u64,
    pub chosen_budget_slot: u8,
}

/// Evaluate whether `b_high` should be preferred over `b_low` given both search outputs.
pub fn decide_dual_slot_choice(
    out_low: &ExpertSolveOutput,
    out_high: &ExpertSolveOutput,
    duty_action: DutyActionKind,
    plan: &CraftExecutionPlan,
) -> bool {
    let v_low = out_low.predicted_max_quality_prob.max(out_low.win_prob);
    let v_high = out_high.predicted_max_quality_prob.max(out_high.win_prob);

    // Zero-retry / chain Bellman rule: spend on intermediate only if
    // `P_inter(b_high) * F_final(0) > P_inter(b_low) * F_final(1) + eps`.
    if let Some((f_final_0, f_final_1)) = plan.chain_future_final_probs {
        let p_low = out_low.predicted_max_quality_prob.clamp(0.0, 1.0);
        let p_high = out_high.predicted_max_quality_prob.clamp(0.0, 1.0);
        let lhs = p_high * f_final_0;
        let rhs = p_low * f_final_1;
        return lhs > rhs + 0.01;
    }

    let delta = v_high - v_low;
    // M8: When Bellman opportunity cost is calibrated for future crafts, compare immediate
    // marginal gain directly against the future craft's NN marginal value of 1 charge.
    let threshold = plan.bellman_opportunity_cost.unwrap_or(plan.dualbox_tau);
    let top_high = out_high.recommendations.first().map(|r| r.action);
    let duty_act = duty_action.to_action();

    if top_high.is_some() && top_high == duty_act {
        delta >= threshold
    } else {
        delta >= threshold
    }
}

/// Execute one step under native Protocol v2 planning.
#[allow(clippy::too_many_arguments)]
pub fn solve_native_step(
    state: &ExpertState,
    ctx: &StepMissionContextInput,
    plan: &mut CraftExecutionPlan,
    cfg: &MissionPlannerConfig,
    duty_action: DutyActionKind,
    engine: ExpertSolverEngine,
    budget_ms: u64,
    max_sims: Option<u32>,
    sh_det_c_scale: Option<f32>,
    threads: usize,
    enable_tree_reuse: bool,
    enable_adaptive_time: bool,
    legal_actions_raw: &[String],
    parse_action: fn(&str) -> Option<ExpertAction>,
    neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    pool: &mut SlotSolverPool,
) -> Result<NativeStepDecision, String> {
    let t0 = Instant::now();

    // Update mid-craft time-horizon limit with hysteresis so tree stays warm.
    if cfg.time_budget_aware {
        plan.max_steps_limit = update_mid_craft_max_steps_limit_raw(
            plan.max_steps_limit,
            state.step,
            ctx.time_remaining_sec,
            ctx.timing_model.buff_sec,
            ctx.timing_model.action_sec,
            cfg.time_safety_margin_sec,
            cfg.horizon_hysteresis_steps,
        );
    }

    // Build stack-allocated runner-authoritative legal action lookup (0 heap allocs).
    let mut allowed_names: [Option<&str>; EXPERT_ACTION_COUNT] = [None; EXPERT_ACTION_COUNT];
    let mut allowed_len: usize = 0;
    let mut single_name: Option<&str> = None;
    for raw in legal_actions_raw {
        if let Some(act) = parse_action(raw) {
            let idx = act.bit_index() as usize;
            if allowed_names[idx].is_none() {
                allowed_names[idx] = Some(raw.as_str());
                single_name = Some(raw.as_str());
                allowed_len += 1;
            }
        }
    }
    let enforce_legal = !legal_actions_raw.is_empty();
    if enforce_legal && allowed_len == 1 {
        return Ok(NativeStepDecision {
            action: single_name.unwrap().to_owned(),
            solve_wall_us: t0.elapsed().as_micros() as u64,
            iterations: 0,
            chosen_budget_slot: 0,
        });
    }

    // Clamp planned charge brackets to actual remaining charges in live `state`.
    let live_charges = match duty_action {
        DutyActionKind::StellarSteadyHand => state.steady_hand_charges.min(ctx.remaining_duty_charges),
        DutyActionKind::MaterialMiracle => {
            state.material_miracle_charges.min(ctx.remaining_duty_charges)
        }
        DutyActionKind::None => 0,
    };
    let b_low = plan.b_low.min(live_charges);
    let b_high = plan.b_high.min(live_charges);

    // Quality goal already met? Fast single-tree path (no need to spend extra duty charges).
    let goal_q = plan
        .adjusted_spec
        .effective_utility_weights()
        .effective_max_quality_goal(&plan.adjusted_spec, plan.adjusted_spec.effective_quality_tiers());
    let goal_already_met = goal_q == 0 || state.quality >= goal_q;

    let (chosen_out, total_iters, chosen_slot) = if b_low == b_high || goal_already_met || budget_ms == 1 {
        let b = if goal_already_met { b_low } else { b_high };
        let st_b = clone_state_with_charges(state, duty_action, b);
        set_spec_charges(&mut plan.spec_low, duty_action, b);
        let out = pool.solve_slot(
            0,
            engine,
            neural,
            budget_ms,
            max_sims,
            sh_det_c_scale,
            threads,
            plan.speed_pref,
            plan.max_steps_limit,
            plan.goal_mode,
            enable_tree_reuse,
            enable_adaptive_time,
            &st_b,
            &plan.spec_low,
        );
        let iters = out.simulations;
        (out, iters, b)
    } else {
        // DualBox split: strictly preserves total step budget `save_ms + spend_ms == budget_ms`.
        let save_ms = if budget_ms == 0 {
            0
        } else {
            (((budget_ms as f32) * cfg.dualbox_save_ratio.clamp(0.15, 0.70)).round() as u64)
                .clamp(1, budget_ms.saturating_sub(1).max(1))
        };
        let spend_ms = if budget_ms == 0 {
            0
        } else {
            budget_ms.saturating_sub(save_ms)
        };
        let (save_sims, spend_sims) = match max_sims {
            Some(ms) if ms >= 2 => {
                let s0 = (((ms as f32) * cfg.dualbox_save_ratio.clamp(0.15, 0.70)).round() as u32)
                    .clamp(1, ms - 1);
                (Some(s0), Some(ms - s0))
            }
            other => (other, other),
        };

        let st_low = clone_state_with_charges(state, duty_action, b_low);
        set_spec_charges(&mut plan.spec_low, duty_action, b_low);
        let out_low = pool.solve_slot(
            0,
            engine,
            neural,
            save_ms,
            save_sims,
            sh_det_c_scale,
            threads,
            plan.speed_pref,
            plan.max_steps_limit,
            plan.goal_mode,
            enable_tree_reuse,
            enable_adaptive_time,
            &st_low,
            &plan.spec_low,
        );

        let st_high = clone_state_with_charges(state, duty_action, b_high);
        set_spec_charges(&mut plan.spec_high, duty_action, b_high);
        let out_high = pool.solve_slot(
            1,
            engine,
            neural,
            spend_ms,
            spend_sims,
            sh_det_c_scale,
            threads,
            plan.speed_pref,
            plan.max_steps_limit,
            plan.goal_mode,
            enable_tree_reuse,
            enable_adaptive_time,
            &st_high,
            &plan.spec_high,
        );

        let iters = out_low.simulations.saturating_add(out_high.simulations);
        if decide_dual_slot_choice(&out_low, &out_high, duty_action, plan) {
            (out_high, iters, b_high)
        } else {
            (out_low, iters, b_low)
        }
    };

    for rec in &chosen_out.recommendations {
        let idx = rec.action.bit_index() as usize;
        if !enforce_legal || allowed_names[idx].is_some() {
            let name = allowed_names[idx]
                .map(str::to_owned)
                .unwrap_or_else(|| action_canonical_name(rec.action).to_string());
            return Ok(NativeStepDecision {
                action: name,
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: total_iters,
                chosen_budget_slot: chosen_slot,
            });
        }
    }

    let fallback = legal_actions_raw
        .first()
        .cloned()
        .ok_or_else(|| "no_legal_actions_available".to_string())?;
    Ok(NativeStepDecision {
        action: fallback,
        solve_wall_us: t0.elapsed().as_micros() as u64,
        iterations: total_iters,
        chosen_budget_slot: chosen_slot,
    })
}

/// Infer exact CN 7.55 scoring class from raw protocol recipe metadata + mapped spec.
pub fn infer_scoring_class_from_case(
    is_collectable: bool,
    can_hq: Option<bool>,
    required_quality: Option<u32>,
    spec: &ExpertRecipeSpec,
    role: &str,
) -> RecipeScoringClass {
    if is_collectable || spec.is_collectable {
        let refin = infer_collectable_refin(spec.max_quality, spec.effective_quality_tiers());
        RecipeScoringClass::CollectableFinal { refin }
    } else if role == "intermediate" {
        RecipeScoringClass::ExpertReqQIntermediate
    } else if required_quality.unwrap_or(0) == 0 && can_hq == Some(true) {
        RecipeScoringClass::NormalHqFinal
    } else {
        infer_scoring_class_from_spec(spec, role)
    }
}

fn infer_scoring_class_from_spec(spec: &ExpertRecipeSpec, role: &str) -> RecipeScoringClass {
    if spec.is_collectable {
        let refin = infer_collectable_refin(spec.max_quality, spec.effective_quality_tiers());
        RecipeScoringClass::CollectableFinal { refin }
    } else if role == "intermediate" {
        RecipeScoringClass::ExpertReqQIntermediate
    } else if spec.effective_utility_weights().w_hq > 1e-5 {
        RecipeScoringClass::NormalHqFinal
    } else {
        RecipeScoringClass::ExpertReqQFinal
    }
}

// -----------------------------------------------------------------------------
// Unit tests
// -----------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use craft_sim::{CrafterProfile, damaged_waterway_component_preset};

    fn sample_spec(max_quality: u32, is_collectable: bool, is_expert: bool) -> ExpertRecipeSpec {
        let prof = CrafterProfile {
            level: 100,
            craftsmanship: 5811,
            control: 5576,
            cp: 776,
            manipulation: true,
            heart_and_soul: false,
            quick_innovation: false,
            food: None,
            potion: None,
            splendorous_good_bonus: false,
        };
        let mut spec = damaged_waterway_component_preset(&prof);
        spec.max_quality = max_quality;
        spec.is_collectable = is_collectable;
        spec.is_expert = is_expert;
        spec.target_quality = Some(max_quality);
        spec
    }

    #[test]
    fn collectable_inverse_is_exact_across_all_cosmic_recipes() {
        let refin = [50u16, 60, 85];
        for max_q in [14600u32, 17300, 21100, 22100, 25100, 26300, 27900] {
            for need in 0..=1000u32 {
                let q_min = min_quality_for_collectable_score(need, max_q, refin)
                    .expect("reachable score <= 1000");
                let got = score_collectable_cn755(q_min, max_q, refin);
                assert!(
                    got >= need,
                    "max_q={max_q} need={need} q_min={q_min} got={got}"
                );
                if q_min > 0 {
                    let below = score_collectable_cn755(q_min - 1, max_q, refin);
                    assert!(
                        below < need,
                        "non-minimal q_min={q_min} for max_q={max_q} need={need}: below={below}"
                    );
                }
            }
            assert_eq!(min_quality_for_collectable_score(1001, max_q, refin), None);
        }
    }

    #[test]
    fn u1060_craft2_lowers_target_quality_by_score_deficit() {
        let refin = [50u16, 60, 85];
        let mut spec = sample_spec(17300, true, true);
        // Craft 1 scored 700 (85%) -> Craft 2 needs 300 -> 60% = 10380
        apply_collectable_deficit_goal(&mut spec, refin, 700, 400, 800, 1000);
        assert_eq!(spec.target_quality, Some(10380));
        assert_eq!(spec.quality_tiers[2], 10380);

        // Craft 1 scored 900 (95%) -> Craft 2 needs 100 -> 50% = 8650 (hard threshold since silver already met)
        let mut spec2 = sample_spec(17300, true, true);
        apply_collectable_deficit_goal(&mut spec2, refin, 900, 400, 800, 1000);
        assert_eq!(spec2.target_quality, Some(8650));
        assert_eq!(spec2.utility_weights, UtilityWeights::hard_threshold());

        // Craft 1 scored 300 -> Craft 2 needs 700 -> 85% = 14700
        let mut spec3 = sample_spec(17300, true, true);
        apply_collectable_deficit_goal(&mut spec3, refin, 300, 400, 800, 1000);
        assert_eq!(spec3.target_quality, Some(14700));
    }

    #[test]
    fn u1392_craft2_downgrades_to_silver_or_bronze_when_gold_unreachable() {
        let refin = [50u16, 60, 85];
        // Craft 1 got 900 -> max possible is 1900 < 2000 (Gold unreachable), Silver needs 900 (95% = 20045)
        let mut spec = sample_spec(21100, true, false);
        apply_collectable_deficit_goal(&mut spec, refin, 900, 0, 1800, 2000);
        assert_eq!(spec.target_quality, Some(20045));
        assert_eq!(spec.utility_weights, UtilityWeights::hard_threshold());

        // Craft 1 got 700 -> even Silver (1800) unreachable -> pure completion!
        let mut spec2 = sample_spec(21100, true, false);
        apply_collectable_deficit_goal(&mut spec2, refin, 700, 0, 1800, 2000);
        assert_eq!(spec2.target_quality, None);
        assert_eq!(spec2.utility_weights, UtilityWeights::pure_completion());
    }

    #[test]
    fn u1065_and_u31_dualbox_chains_distinguish_round1_vs_round2_via_remaining_supply() {
        let inter_spec = sample_spec(21000, false, true);
        let final_spec = sample_spec(27900, true, true);
        let mut mission = ActiveMissionState::new(
            "dt_7_41_oizys_u1065_chain_ssh1".to_string(),
            1065,
            "fixed_chain",
            "stellar_steady_hand",
            1,
            0,
            Some(0),
            Some(980),
            Some(1080),
            Vec::new(),
            MissionTimingInput::default(),
            vec![
                MappedMissionRecipe {
                    recipe_id: 37526,
                    role: "intermediate".to_string(),
                    ingredients: vec![MissionIngredientInput { item_id: 48233, amount: 1 }],
                    scoring_class: RecipeScoringClass::ExpertReqQIntermediate,
                    base_spec: inter_spec.clone(),
                },
                MappedMissionRecipe {
                    recipe_id: 37527,
                    role: "final".to_string(),
                    ingredients: vec![MissionIngredientInput { item_id: 49928, amount: 1 }],
                    scoring_class: RecipeScoringClass::CollectableFinal { refin: [50, 60, 85] },
                    base_spec: final_spec.clone(),
                },
            ],
            None,
        );
        let cfg = MissionPlannerConfig {
            enabled: true,
            time_budget_aware: true,
            ..MissionPlannerConfig::default()
        };

        // Round 1 final: intermediate inventory is 0 (deducted), raw supply 48233 is STILL 1.
        let ctx_r1_final = MissionContextInput {
            mission_id: mission.mission_id.clone(),
            mission_unit_id: 1065,
            mission_episode_idx: 0,
            craft_attempt_idx: 1,
            recipe_role: "final".to_string(),
            recipe_id: 37527,
            remaining_supply: BTreeMap::from([(48233, 1)]),
            inventory: BTreeMap::from([(48233, 1), (49928, 0)]),
            remaining_duty_charges: 1,
            duty_action: "stellar_steady_hand".to_string(),
            total_duty_charges: 1,
            time_limit_sec: 0,
            mission_elapsed_sec: 50.0,
            time_remaining_sec: None,
            completed_crafts: 0,
            max_quality_crafts: 0,
            deliverables_completed: 0,
            deliverables_required: 1,
            timing_model: MissionTimingInput::default(),
            mission_score: Some(80),
            current_stage: Some(0),
            current_multiplier_pct: Some(100),
            bronze_score: Some(0),
            silver_score: Some(980),
            gold_score: Some(1080),
            next_stage_threshold: None,
            stages: None,
            mission_type: Some("fixed_chain".to_string()),
            craft_elapsed_sec: Some(0.0),
        };
        let p_r1 = mission.plan_episode_start(&final_spec, &ctx_r1_final, &cfg, None);
        assert_eq!(p_r1.future_crafts_est, 1);
        assert_eq!(p_r1.adjusted_spec.target_quality, Some(27900));
        assert_eq!((p_r1.b_low, p_r1.b_high), (0, 1));

        // Round 2 final after R1 scored 80+700=780 and R2 inter added +80 => current_score=860, raw_supply=0.
        // Deficit for Gold (1080) is 220 <= 300 => 60% quality = 16740!
        let mut ctx_r2_final = ctx_r1_final;
        ctx_r2_final.craft_attempt_idx = 3;
        ctx_r2_final.remaining_supply = BTreeMap::from([(48233, 0)]);
        ctx_r2_final.inventory = BTreeMap::from([(48233, 0), (49928, 0)]);
        ctx_r2_final.mission_score = Some(860);
        let p_r2 = mission.plan_episode_start(&final_spec, &ctx_r2_final, &cfg, None);
        assert_eq!(p_r2.future_crafts_est, 0);
        assert_eq!(p_r2.adjusted_spec.target_quality, Some(16740));
        assert_eq!((p_r2.b_low, p_r2.b_high), (1, 1));
    }

    #[test]
    fn u586_zero_retry_chain_bellman_reserves_charge_for_harder_final() {
        let base_spec = sample_spec(23000, false, true);
        let plan = CraftExecutionPlan {
            spec_low: clone_spec_with_charges(&base_spec, DutyActionKind::MaterialMiracle, 0),
            spec_high: clone_spec_with_charges(&base_spec, DutyActionKind::MaterialMiracle, 1),
            adjusted_spec: base_spec,
            goal_mode: CollectibleGoalMode::MultiTier,
            b_low: 0,
            b_high: 1,
            dualbox_tau: 0.20,
            chain_future_final_probs: Some((0.40, 0.85)),
            bellman_opportunity_cost: None,
            speed_pref: SpeedPreferenceMode::Auto,
            max_steps_limit: None,
            future_crafts_est: 1,
        };
        let make_out = |p_max: f32| ExpertSolveOutput {
            recommendations: Vec::new(),
            simulations: 100,
            elapsed_ms: 10,
            in_deterministic_kill_zone: false,
            engine_used: ExpertSolverEngine::RlPuct,
            elapsed_us: 10_000,
            win_prob: p_max,
            predicted_completion_prob: p_max,
            predicted_max_quality_prob: p_max,
            expected_remaining_steps: Some(25.0),
            effective_speed_pref: 0.0,
            effective_lambda: 0.0005,
            auto_stance_label: String::new(),
        };
        // Intermediate already safe (0.90 vs 0.98): 0.98*0.40 = 0.392 < 0.90*0.85 = 0.765 -> SAVE!
        assert!(!decide_dual_slot_choice(
            &make_out(0.90),
            &make_out(0.98),
            DutyActionKind::MaterialMiracle,
            &plan
        ));
        // Intermediate in crisis (0.30 vs 0.88): 0.88*0.40 = 0.352 > 0.30*0.85 = 0.255 -> SPEND!
        assert!(decide_dual_slot_choice(
            &make_out(0.30),
            &make_out(0.88),
            DutyActionKind::MaterialMiracle,
            &plan
        ));

        // M8: Bellman strategy uses calibrated opportunity cost instead of fixed dualbox_tau
        let mut bellman_plan = plan.clone();
        bellman_plan.chain_future_final_probs = None;
        bellman_plan.dualbox_tau = 0.10;
        bellman_plan.bellman_opportunity_cost = Some(0.25);
        assert!(!decide_dual_slot_choice(
            &make_out(0.70),
            &make_out(0.85), // delta 0.15 >= dualbox_tau 0.10, but < bellman_opp 0.25 -> SAVE!
            DutyActionKind::MaterialMiracle,
            &bellman_plan
        ));
        assert!(decide_dual_slot_choice(
            &make_out(0.55),
            &make_out(0.85), // delta 0.30 >= bellman_opp 0.25 -> SPEND!
            DutyActionKind::MaterialMiracle,
            &bellman_plan
        ));
    }

    #[test]
    fn mid_craft_horizon_uses_total_steps_and_hysteresis() {
        let timing = MissionTimingInput::default(); // buff=2.2s, action=3.2s, avg=2.85s
        // H4: With 110s remaining (usable 106.5s >= 55s), blended step_sec = 2.85s -> floor(106.5/2.85) = 37 steps
        // (no premature 33-step truncation from conservative 3.2s division!).
        let init_110 = compute_initial_max_steps_limit(Some(110.0), &timing, 3.5);
        assert_eq!(init_110, Some(37));

        // Bidirectional relaxation: if buffs saved time early, limit relaxes upward when >= prev + hysteresis
        let relaxed = update_mid_craft_max_steps_limit(Some(27), 10, Some(80.0), &timing, 3.5, 3);
        assert!(
            relaxed.unwrap_or(99) > 27,
            "H4 must allow mid-craft horizon relaxation when early buffs save time, got {relaxed:?}"
        );

        // Tightening in mid-craft: with hysteresis=3, drift < 3 keeps prev; drift >= 3 tightens
        let init_lim = Some(28);
        let kept = update_mid_craft_max_steps_limit(init_lim, 6, Some(67.0), &timing, 3.5, 3);
        assert_eq!(kept, Some(28));
        let tightened = update_mid_craft_max_steps_limit(init_lim, 6, Some(52.0), &timing, 3.5, 3);
        assert!(tightened.unwrap() < 28);

        // H4 Endgame danger zone (safe_rem <= 8): hysteresis drops to 1 so 0-step skills burning 2.2s
        // trigger immediate tightening before timeout!
        // At step 20 (elapsed=19), 23.0s remaining -> usable 19.5s <= 25s -> step_sec=3.2s -> safe_rem=6 -> total=25.
        let end_tight = update_mid_craft_max_steps_limit(Some(26), 20, Some(23.0), &timing, 3.5, 3);
        assert_eq!(
            end_tight,
            Some(25),
            "endgame safe_rem <= 8 must tighten immediately with hysteresis=1"
        );
    }

    #[test]
    fn blind_m6_m7_m9_m10_calib_key_cscale_u1392_and_stage_unlock() {
        // M6: CalibCacheKey must distinguish splendorous_good_bonus, specialist, and utility_weights
        let mut s_base = sample_spec(21100, true, false);
        let mut s_175 = s_base.clone();
        s_175.splendorous_good_bonus = true;
        let mut s_spec = s_base.clone();
        s_spec.specialist = true;
        let mut s_uw = s_base.clone();
        s_uw.utility_weights = UtilityWeights::multi_tier(0.15, 0.0, 0.85);
        s_base.utility_weights = UtilityWeights::hard_threshold();

        let k_base = CalibCacheKey::from_spec(&s_base, DutyActionKind::StellarSteadyHand, 0);
        let k_175 = CalibCacheKey::from_spec(&s_175, DutyActionKind::StellarSteadyHand, 0);
        let k_spec = CalibCacheKey::from_spec(&s_spec, DutyActionKind::StellarSteadyHand, 0);
        let k_uw = CalibCacheKey::from_spec(&s_uw, DutyActionKind::StellarSteadyHand, 0);
        assert_ne!(k_base, k_175);
        assert_ne!(k_base, k_spec);
        assert_ne!(k_base, k_uw);

        // M9: U1392 Craft 1 must use Silver-protecting multi_tier(0.15, 0.0, 0.85) instead of pure hard_threshold
        let u1392_spec = sample_spec(21100, true, false);
        let mut m1392 = ActiveMissionState::new(
            "dt_7_51_auxesia_u1392_multi_ssh2_normal".to_string(),
            1392,
            "fixed_multi",
            "stellar_steady_hand",
            2,
            0,
            Some(0),
            Some(1800),
            Some(2000),
            Vec::new(),
            MissionTimingInput::default(),
            vec![MappedMissionRecipe {
                recipe_id: 37984,
                role: "repeatable".to_string(),
                ingredients: vec![MissionIngredientInput { item_id: 48233, amount: 1 }],
                scoring_class: RecipeScoringClass::CollectableFinal { refin: [50, 60, 85] },
                base_spec: u1392_spec.clone(),
            }],
            None,
        );
        let ctx_c1 = MissionContextInput {
            mission_id: m1392.mission_id.clone(),
            mission_unit_id: 1392,
            mission_episode_idx: 0,
            craft_attempt_idx: 0,
            recipe_role: "repeatable".to_string(),
            recipe_id: 37984,
            remaining_supply: BTreeMap::from([(48233, 1)]),
            inventory: BTreeMap::from([(48233, 1)]),
            remaining_duty_charges: 2,
            duty_action: "stellar_steady_hand".to_string(),
            total_duty_charges: 2,
            time_limit_sec: 0,
            mission_elapsed_sec: 5.0,
            time_remaining_sec: None,
            completed_crafts: 0,
            max_quality_crafts: 0,
            deliverables_completed: 0,
            deliverables_required: 2,
            timing_model: MissionTimingInput::default(),
            mission_score: Some(0),
            current_stage: Some(0),
            current_multiplier_pct: Some(100),
            bronze_score: Some(0),
            silver_score: Some(1800),
            gold_score: Some(2000),
            next_stage_threshold: None,
            stages: None,
            mission_type: Some("fixed_multi".to_string()),
            craft_elapsed_sec: Some(0.0),
        };
        let cfg = MissionPlannerConfig {
            enabled: true,
            ..MissionPlannerConfig::default()
        };
        let p_u1392 = m1392.plan_episode_start(&u1392_spec, &ctx_c1, &cfg, None);
        assert_eq!(p_u1392.adjusted_spec.utility_weights, UtilityWeights::multi_tier(0.15, 0.0, 0.85));
        assert_eq!(p_u1392.adjusted_spec.quality_tiers[2], 21100);
        assert!(p_u1392.adjusted_spec.quality_tiers[0] < 21100 && p_u1392.adjusted_spec.quality_tiers[0] > 17000);

        // M10: Timed 3-stage last craft in Stage 0 needing 1000 base pts (q_unlock == max_quality)
        // must activate high top-tier unlock protection (0.95 weight on max_q), not 0.50!
        let u1396_spec = sample_spec(22100, true, true);
        let mut m1396 = ActiveMissionState::new(
            "dt_7_51_auxesia_u1396_timed_ssh4".to_string(),
            1396,
            "score_timed_3stage",
            "stellar_steady_hand",
            4,
            240,
            Some(0),
            Some(0),
            Some(0),
            vec![MissionStageSpecInput {
                stage: 0,
                threshold: Some(1000),
                multiplier_pct: 100,
                recover_time_sec: 180,
                recover_charges: 2,
            }],
            MissionTimingInput::default(),
            vec![MappedMissionRecipe {
                recipe_id: 38199,
                role: "repeatable".to_string(),
                ingredients: vec![MissionIngredientInput { item_id: 48233, amount: 1 }],
                scoring_class: RecipeScoringClass::CollectableFinal { refin: [50, 60, 85] },
                base_spec: u1396_spec.clone(),
            }],
            None,
        );
        let ctx_s0_last = MissionContextInput {
            mission_id: m1396.mission_id.clone(),
            mission_unit_id: 1396,
            mission_episode_idx: 0,
            craft_attempt_idx: 1,
            recipe_role: "repeatable".to_string(),
            recipe_id: 38199,
            remaining_supply: BTreeMap::from([(48233, 998)]),
            inventory: BTreeMap::from([(48233, 998)]),
            remaining_duty_charges: 4,
            duty_action: "stellar_steady_hand".to_string(),
            total_duty_charges: 4,
            time_limit_sec: 240,
            mission_elapsed_sec: 140.0,
            time_remaining_sec: Some(100.0), // only 1 craft fits -> future_crafts_est == 0
            completed_crafts: 0,
            max_quality_crafts: 0,
            deliverables_completed: 0,
            deliverables_required: 0,
            timing_model: MissionTimingInput::default(),
            mission_score: Some(0), // need 1000 -> q_unlock == max_quality (22100)!
            current_stage: Some(0),
            current_multiplier_pct: Some(100),
            bronze_score: Some(0),
            silver_score: Some(0),
            gold_score: Some(0),
            next_stage_threshold: Some(1000),
            stages: None,
            mission_type: Some("score_timed_3stage".to_string()),
            craft_elapsed_sec: Some(0.0),
        };
        let p_s0 = m1396.plan_episode_start(&u1396_spec, &ctx_s0_last, &cfg, None);
        assert_eq!(p_s0.adjusted_spec.utility_weights, UtilityWeights::multi_tier(0.05, 0.0, 0.95));

        // M7: SlotSolverPool forwards max_sims and sh_det_c_scale
        let state = ExpertState::initial(&u1396_spec);
        let mut pool = SlotSolverPool::new(777);
        let _ = pool.solve_slot(
            0,
            ExpertSolverEngine::RlShDet,
            None,
            5,
            Some(64),
            Some(0.45),
            1,
            SpeedPreferenceMode::Auto,
            None,
            CollectibleGoalMode::MultiTier,
            true,
            true,
            &state,
            &u1396_spec,
        );
        assert_eq!(pool.slot_sh_det_config(0), Some((Some(64), 0.45)));
    }

    #[test]
    fn slot_solver_pool_keeps_seed_stable_across_steps_and_resets_across_episodes() {
        let spec = sample_spec(23000, false, true);
        let state = ExpertState::initial(&spec);
        let mut pool = SlotSolverPool::new(12345);

        let _ = pool.solve_slot(
            0,
            ExpertSolverEngine::HeuristicMcts,
            None,
            5,
            None,
            None,
            1,
            SpeedPreferenceMode::Auto,
            None,
            CollectibleGoalMode::MultiTier,
            true,
            true,
            &state,
            &spec,
        );
        let seed_step1 = pool.slot_seed(0).expect("slot 0 created");

        // Second step in same episode MUST NOT mutate seed (no tree cache wipe).
        let _ = pool.solve_slot(
            0,
            ExpertSolverEngine::HeuristicMcts,
            None,
            5,
            None,
            None,
            1,
            SpeedPreferenceMode::Auto,
            None,
            CollectibleGoalMode::MultiTier,
            true,
            true,
            &state,
            &spec,
        );
        assert_eq!(pool.slot_seed(0), Some(seed_step1));

        // New episode MUST rotate seed deterministically.
        pool.begin_episode(99999);
        assert_ne!(pool.slot_seed(0), Some(seed_step1));
        assert_eq!(pool.slot_seed(0), Some(derive_slot_seed(99999, 0)));
    }
}
