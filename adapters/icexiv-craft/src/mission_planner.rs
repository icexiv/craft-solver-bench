//! Thin Protocol v2 bridge delegating directly to upstream `icexiv-craft` crates:
//! - `dualbox` mode (craft-helper experimental Cosmic mission mode ON):
//!   drives `craft_session::CosmicMissionMachine` (`craft_directive` + `effective_step_bracket`,
//!   timeless) and `craft_rl::DualBoxSolverPool`.
//! - `cap1-litas1` mode (craft-helper default single-craft mode, experimental mission mode OFF):
//!   drives `craft_session::CosmicDutyCraftState` (`limit_enabled = true`, `per_craft_limit = 1`,
//!   `apply_lit_as_1_to_solver_state`) and `craft_rl::DualBoxSolverPool::solve_slot(0, ...)`.
//!
//! Zero bench-written scheduling heuristics or countdown logic.

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;
use std::time::Instant;

use craft_rl::{
    AUTO_SPEED_PREF_FLOOR, CollectibleGoalMode, DualBoxDutyAction, DualBoxSolverPool,
    ExpertSolverEngine, HeuristicEvaluator, MlpPolicyValueEvaluator, PolicyValueEvaluator,
    SpeedPreferenceMode, action_canonical_name, compute_auto_speed_pref,
};
use craft_session::{
    COSMIC_DUTY_LIMIT_DEFAULT, CosmicCraftDirective, CosmicCraftOutcome, CosmicDutyActionKind,
    CosmicDutyCraftState, CosmicMissionInput, CosmicMissionMachine, RecipeDatabase,
};
use craft_sim::{EXPERT_ACTION_COUNT, ExpertAction, ExpertRecipeSpec, ExpertState};
use serde::{Deserialize, Serialize};

// -----------------------------------------------------------------------------
// Protocol v2 capability & payload mirrors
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

#[allow(dead_code)]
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

fn deserialize_duty_action_opt<'de, D>(
    deserializer: D,
) -> Result<Option<CosmicDutyActionKind>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    struct DutyVisitor;

    impl<'de> serde::de::Visitor<'de> for DutyVisitor {
        type Value = Option<CosmicDutyActionKind>;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a duty_action string")
        }

        fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<Self::Value, E> {
            Ok(parse_duty_action_kind(v))
        }
    }

    deserializer.deserialize_str(DutyVisitor)
}

pub fn parse_duty_action_kind(raw: &str) -> Option<CosmicDutyActionKind> {
    match raw {
        "stellar_steady_hand" | "StellarSteadyHand" => {
            return Some(CosmicDutyActionKind::StellarSteadyHand);
        }
        "material_miracle" | "MaterialMiracle" => {
            return Some(CosmicDutyActionKind::MaterialMiracle);
        }
        "" | "none" | "None" => return None,
        _ => {}
    }
    let norm: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .map(|c| c.to_ascii_lowercase())
        .collect();
    match norm.as_str() {
        "stellarsteadyhand" => Some(CosmicDutyActionKind::StellarSteadyHand),
        "materialmiracle" => Some(CosmicDutyActionKind::MaterialMiracle),
        _ => None,
    }
}

#[inline]
pub const fn to_dualbox_duty_action(kind: Option<CosmicDutyActionKind>) -> DualBoxDutyAction {
    match kind {
        Some(CosmicDutyActionKind::StellarSteadyHand) => DualBoxDutyAction::StellarSteadyHand,
        Some(CosmicDutyActionKind::MaterialMiracle) => DualBoxDutyAction::MaterialMiracle,
        None => DualBoxDutyAction::None,
    }
}

/// Lightweight subset of `MissionContextInput` used on `step` requests.
#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct StepMissionContextInput {
    #[serde(default)]
    pub remaining_duty_charges: u8,
    #[serde(default, deserialize_with = "deserialize_duty_action_opt")]
    pub duty_action: Option<CosmicDutyActionKind>,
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
// Upstream-aligned Cosmic mission strategy & state
// -----------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MissionStrategy {
    /// Upstream `CosmicMissionMachine` + `DualBoxSolverPool` (experimental mission mode ON, timeless).
    DualBox,
    /// Upstream `CosmicDutyCraftState` (`cap=1`, `LitAs1` binary 0/1 projection) + single-slot solver
    /// (default craft-helper single-craft Cosmic mode, experimental mission mode OFF).
    Cap1LitAs1,
}

impl MissionStrategy {
    pub fn parse(raw: &str) -> Result<Self, String> {
        let norm: String = raw
            .chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .map(|c| c.to_ascii_lowercase())
            .collect();
        match norm.as_str() {
            "dualbox" => Ok(Self::DualBox),
            "cap1litas1" | "litas1" => Ok(Self::Cap1LitAs1),
            _ => Err(format!(
                "invalid --mission-strategy '{raw}', expected: dualbox | cap1-litas1"
            )),
        }
    }
}

#[derive(Debug, Clone)]
pub struct MissionPlannerConfig {
    pub enabled: bool,
    pub strategy: MissionStrategy,
}

impl Default for MissionPlannerConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            strategy: MissionStrategy::DualBox,
        }
    }
}

/// Active mission runtime holding upstream `CosmicMissionMachine` and mapped recipe specs
/// (so `calibrate_chain_final_probs` evaluates the exact benchmark crafter stats).
pub struct ActiveMissionState {
    pub db: Arc<RecipeDatabase>,
    pub machine: CosmicMissionMachine,
    pub recipe_specs: HashMap<u32, ExpertRecipeSpec>,
    pub duty_action: Option<CosmicDutyActionKind>,
    pub tick_ms: u64,
}

impl ActiveMissionState {
    pub fn new(
        duty_action_raw: &str,
        recipe_specs: HashMap<u32, ExpertRecipeSpec>,
        strategy: MissionStrategy,
    ) -> Self {
        let db = RecipeDatabase::embedded();
        let mut machine = CosmicMissionMachine::new();
        let tick_ms = 1_000u64;
        if strategy == MissionStrategy::DualBox {
            // Mirror clean mission start after closing the WKSMission board in-game.
            machine.handle_input(CosmicMissionInput::MissionBoardClosed { now_ms: tick_ms }, &db);
        }
        Self {
            db,
            machine,
            recipe_specs,
            duty_action: parse_duty_action_kind(duty_action_raw),
            tick_ms,
        }
    }

    #[inline]
    pub fn next_tick_ms(&mut self) -> u64 {
        self.tick_ms = self.tick_ms.saturating_add(1_000);
        self.tick_ms
    }

    /// Start one craft episode under the configured upstream strategy.
    pub fn begin_craft(
        &mut self,
        base_spec: &ExpertRecipeSpec,
        ctx: &MissionContextInput,
        strategy: MissionStrategy,
        neural: Option<&Arc<MlpPolicyValueEvaluator>>,
        pool: &mut DualBoxSolverPool,
        episode_seed: u64,
    ) -> CraftExecutionPlan {
        pool.begin_craft(episode_seed);

        let mut duty_state =
            CosmicDutyCraftState::for_spec(base_spec, true, COSMIC_DUTY_LIMIT_DEFAULT);
        let obs_max = ctx.total_duty_charges.max(ctx.remaining_duty_charges);
        if duty_state.action_kind.is_some() {
            duty_state.sync_observed_pool_fraction(ctx.remaining_duty_charges, obs_max);
        }

        let recipe_id = ctx.recipe_id;
        let mut effective_spec = base_spec.clone();

        let (directive, refined_bracket, effective_tau) = if strategy == MissionStrategy::DualBox {
            let now_ms = self.next_tick_ms();
            let obs_duty = self.duty_action.map(|_| ctx.remaining_duty_charges);
            self.machine.handle_input(
                CosmicMissionInput::CraftOpened {
                    recipe_id,
                    max_quality: base_spec.max_quality,
                    is_opening_step1: true,
                    observed_duty_charges: obs_duty,
                    now_ms,
                },
                &self.db,
            );

            let directive = self
                .machine
                .craft_directive(recipe_id, base_spec.max_quality);
            if directive.active {
                if let Some(goal) = directive.quality_goal {
                    goal.apply_to_spec(&mut effective_spec);
                }
                let duty_db = to_dualbox_duty_action(directive.duty_action);
                if let Some(stage_idx) = directive.mastery_stage_idx {
                    let (b_low, b_high, tau) = pool.refine_mastery3_bracket(
                        stage_idx,
                        directive.pool_charges_at_craft_start,
                        &effective_spec,
                        duty_db,
                        neural,
                    );
                    (directive, Some((b_low, b_high)), tau)
                } else {
                    let tau = directive.dualbox_tau;
                    (directive, None, tau)
                }
            } else {
                (directive, None, craft_rl::DEFAULT_DUALBOX_TAU)
            }
        } else {
            (
                CosmicCraftDirective::inactive(),
                None,
                craft_rl::DEFAULT_DUALBOX_TAU,
            )
        };

        CraftExecutionPlan {
            strategy,
            recipe_id,
            max_quality: base_spec.max_quality,
            effective_spec,
            directive,
            refined_bracket,
            effective_tau,
            duty_state,
            last_observed_pool_remaining: ctx.remaining_duty_charges,
            last_reported_uses: 0,
            steps_taken: 0,
        }
    }

    /// Finalize one craft episode and advance upstream `CosmicMissionMachine` when in DualBox mode.
    pub fn finish_craft(
        &mut self,
        plan: &CraftExecutionPlan,
        outcome_raw: Option<&str>,
        final_quality: u32,
    ) {
        if plan.strategy != MissionStrategy::DualBox {
            return;
        }
        let outcome = match outcome_raw {
            Some("completed") => CosmicCraftOutcome::Completed,
            Some("failed" | "failed_min_quality") => CosmicCraftOutcome::Failed,
            _ => CosmicCraftOutcome::Aborted,
        };
        let now_ms = self.next_tick_ms();
        let obs_pool = self
            .duty_action
            .map(|_| plan.last_observed_pool_remaining);
        self.machine.handle_input(
            CosmicMissionInput::CraftFinished {
                recipe_id: plan.recipe_id,
                outcome,
                final_quality,
                max_quality: plan.max_quality,
                duty_uses: plan.duty_state.used_this_craft,
                steps: plan.steps_taken,
                duration_ms: 0,
                observed_pool_remaining: obs_pool,
                session_id: None,
                now_ms,
            },
            &self.db,
        );
    }

    pub fn end_mission(&mut self) {
        self.machine
            .handle_input(CosmicMissionInput::Reset, &self.db);
    }
}

/// Per-craft runtime plan bridging `episode_start` -> `step` -> `episode_end`.
pub struct CraftExecutionPlan {
    pub strategy: MissionStrategy,
    pub recipe_id: u32,
    pub max_quality: u32,
    pub effective_spec: ExpertRecipeSpec,
    pub directive: CosmicCraftDirective,
    pub refined_bracket: Option<(u8, u8)>,
    pub effective_tau: f32,
    pub duty_state: CosmicDutyCraftState,
    pub last_observed_pool_remaining: u8,
    pub last_reported_uses: u8,
    pub steps_taken: u16,
}

#[derive(Debug, Clone)]
pub struct NativeStepDecision {
    pub action: String,
    pub solve_wall_us: u64,
    pub iterations: u64,
}

/// Execute one Protocol v2 Cosmic step using upstream `craft-rl::DualBoxSolverPool` and
/// `craft-session::{CosmicMissionMachine, CosmicDutyCraftState}` — mirroring
/// `apps/icexiv-craft-helper/src/runtime.rs`.
#[allow(clippy::too_many_arguments)]
pub fn solve_native_step(
    state: &ExpertState,
    ctx: &StepMissionContextInput,
    plan: &mut CraftExecutionPlan,
    mission: &mut ActiveMissionState,
    engine: ExpertSolverEngine,
    budget_ms: u64,
    threads: usize,
    speed_pref: SpeedPreferenceMode,
    collectible_goal: CollectibleGoalMode,
    legal_actions_raw: &[String],
    parse_action: fn(&str) -> Option<ExpertAction>,
    neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    pool: &mut DualBoxSolverPool,
) -> Result<NativeStepDecision, String> {
    let t0 = Instant::now();
    plan.steps_taken = plan.steps_taken.saturating_add(1);
    plan.last_observed_pool_remaining = ctx.remaining_duty_charges;

    // Sync live pool charges into upstream `CosmicDutyCraftState`.
    if plan.duty_state.action_kind.is_some() {
        plan.duty_state
            .sync_observed_pool_charges(ctx.remaining_duty_charges);
    }

    // Build stack-allocated legal-action intersection table (zero heap allocs).
    let mut allowed_names: [Option<&str>; EXPERT_ACTION_COUNT] = [None; EXPERT_ACTION_COUNT];
    let mut allowed_actions: [ExpertAction; EXPERT_ACTION_COUNT] =
        [ExpertAction::MuscleMemory; EXPERT_ACTION_COUNT];
    let mut allowed_len: usize = 0;
    for raw in legal_actions_raw {
        if let Some(act) = parse_action(raw) {
            let idx = act.bit_index() as usize;
            if allowed_names[idx].is_none() {
                allowed_names[idx] = Some(raw.as_str());
                allowed_actions[allowed_len] = act;
                allowed_len += 1;
            }
        }
    }
    let enforce_runner_legal = !legal_actions_raw.is_empty();
    if enforce_runner_legal && allowed_len == 1 {
        let act = allowed_actions[0];
        return Ok(NativeStepDecision {
            action: resolve_output_name(act, &allowed_names),
            solve_wall_us: t0.elapsed().as_micros() as u64,
            iterations: 0,
        });
    }
    if enforce_runner_legal && allowed_len == 0 {
        return Ok(NativeStepDecision {
            action: legal_actions_raw[0].clone(),
            solve_wall_us: t0.elapsed().as_micros() as u64,
            iterations: 0,
        });
    }

    let (output, duty_forbidden_action) = if plan.strategy == MissionStrategy::DualBox
        && plan.directive.active
    {
        if let Some(kind) = plan.directive.duty_action
            && plan.duty_state.used_this_craft > plan.last_reported_uses
        {
            plan.last_reported_uses = plan.duty_state.used_this_craft;
            let now_ms = mission.next_tick_ms();
            mission.machine.handle_input(
                CosmicMissionInput::CraftDutyUsed {
                    kind,
                    uses_this_craft: plan.duty_state.used_this_craft,
                    observed_pool_remaining: Some(ctx.remaining_duty_charges),
                    now_ms,
                },
                &mission.db,
            );
        }

        let live_pool = if plan.duty_state.action_kind.is_none()
            || plan.duty_state.action_contents_exhausted
        {
            0
        } else {
            plan.duty_state.pool_remaining()
        };
        let (rem_low, rem_high) = plan.directive.effective_step_bracket(
            plan.refined_bracket,
            plan.duty_state.used_this_craft,
            live_pool,
        );
        let duty_db = to_dualbox_duty_action(plan.directive.duty_action);
        let effective_goal_mode = if plan.directive.quality_goal.is_some() {
            CollectibleGoalMode::MultiTier
        } else {
            collectible_goal
        };

        let chain_final_probs = if plan.directive.use_chain_bellman
            && rem_low < rem_high
            && let Some(final_rid) = plan.directive.chain_final_recipe_id
            && let Some(net) = neural
            && let Some(final_spec) = mission.recipe_specs.get(&final_rid)
        {
            Some(pool.calibrate_chain_final_probs(
                final_spec,
                duty_db,
                plan.directive.chain_final_is_normal_hq,
                net,
            ))
        } else {
            None
        };

        // Ensure PureRl still runs both DualBox counterfactual slots (dualbox collapses when budget_ms <= 1).
        let pool_budget_ms = if engine == ExpertSolverEngine::PureRl {
            budget_ms.max(2)
        } else {
            budget_ms
        };

        let res = pool.solve_dualbox_step(
            state,
            &plan.effective_spec,
            duty_db,
            rem_low,
            rem_high,
            plan.effective_tau,
            chain_final_probs,
            engine,
            neural.cloned(),
            pool_budget_ms,
            threads.max(1),
            EXPERT_ACTION_COUNT,
            speed_pref,
            effective_goal_mode,
            None,
        );
        let forbidden = if res.chosen_charges == 0 {
            duty_db.to_action()
        } else {
            None
        };
        (res.output, forbidden)
    } else {
        // Upstream craft-helper default single-craft Cosmic mode: cap=1 + binary 0/1 LitAs1 boundary.
        let state_copy = plan.duty_state.apply_lit_as_1_to_solver_state(*state);
        let out = pool.solve_slot(
            0,
            engine,
            neural.cloned(),
            budget_ms,
            threads.max(1),
            EXPERT_ACTION_COUNT,
            speed_pref,
            collectible_goal,
            &state_copy,
            &plan.effective_spec,
            None,
        );
        let forbidden = if !plan.duty_state.effective_usable() {
            plan.duty_state.action_kind.map(CosmicDutyActionKind::action)
        } else {
            None
        };
        (out, forbidden)
    };

    for rec in &output.recommendations {
        if (!enforce_runner_legal || allowed_names[rec.action.bit_index() as usize].is_some())
            && Some(rec.action) != duty_forbidden_action
        {
            return Ok(NativeStepDecision {
                action: resolve_output_name(rec.action, &allowed_names),
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: output.simulations,
            });
        }
    }

    // Defensive fallback over runner-allowed actions (respecting cap/LitAs1 forbid when alternatives exist).
    let mut fallback_buf = [ExpertAction::MuscleMemory; EXPERT_ACTION_COUNT];
    let mut fallback_len = 0usize;
    for &act in &allowed_actions[..allowed_len] {
        if Some(act) != duty_forbidden_action {
            fallback_buf[fallback_len] = act;
            fallback_len += 1;
        }
    }
    let fallback_slice = if fallback_len > 0 {
        &fallback_buf[..fallback_len]
    } else {
        &allowed_actions[..allowed_len]
    };

    if let Some(net) = neural {
        let u_eff = match speed_pref.normalized() {
            SpeedPreferenceMode::Auto => {
                let probe = net.evaluate_detailed_with_speed(
                    state,
                    &plan.effective_spec,
                    fallback_slice,
                    AUTO_SPEED_PREF_FLOOR,
                );
                compute_auto_speed_pref(probe.value)
            }
            SpeedPreferenceMode::Manual(u) => u,
        };
        let eval = net.evaluate_detailed_with_speed(state, &plan.effective_spec, fallback_slice, u_eff);
        if let Some((best_act, _)) = eval
            .priors
            .into_iter()
            .max_by(|a, b| a.1.total_cmp(&b.1))
        {
            return Ok(NativeStepDecision {
                action: resolve_output_name(best_act, &allowed_names),
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: output.simulations,
            });
        }
    }

    let heur = HeuristicEvaluator.evaluate(state, &plan.effective_spec, fallback_slice);
    let best_act = heur
        .priors
        .into_iter()
        .max_by(|a, b| a.1.total_cmp(&b.1))
        .map(|(a, _)| a)
        .or_else(|| fallback_slice.first().copied())
        .ok_or_else(|| "no_legal_actions_available".to_string())?;

    Ok(NativeStepDecision {
        action: resolve_output_name(best_act, &allowed_names),
        solve_wall_us: t0.elapsed().as_micros() as u64,
        iterations: output.simulations,
    })
}

#[inline]
fn resolve_output_name(
    action: ExpertAction,
    allowed_names: &[Option<&str>; EXPERT_ACTION_COUNT],
) -> String {
    allowed_names[action.bit_index() as usize]
        .map(str::to_owned)
        .unwrap_or_else(|| action_canonical_name(action).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use craft_session::CosmicMissionState;
    use craft_sim::{CrafterProfile, damaged_waterway_component_preset};

    #[test]
    fn strategy_parser_accepts_dualbox_and_cap1_litas1() {
        assert_eq!(
            MissionStrategy::parse("dualbox").unwrap(),
            MissionStrategy::DualBox
        );
        assert_eq!(
            MissionStrategy::parse("cap1-litas1").unwrap(),
            MissionStrategy::Cap1LitAs1
        );
        assert_eq!(
            MissionStrategy::parse("cap1_litas1").unwrap(),
            MissionStrategy::Cap1LitAs1
        );
        assert!(MissionStrategy::parse("bellman").is_err());
    }

    #[test]
    fn embedded_db_covers_all_10_benchmark_cosmic_missions() {
        let db = RecipeDatabase::embedded();
        let expected: &[(u16, u8)] = &[
            (31, 1),
            (586, 1),
            (1065, 1),
            (1067, 1),
            (582, 1),
            (1060, 1),
            (1392, 2),
            (1395, 2),
            (1396, 4),
            (1397, 4),
        ];
        for &(mid, charges) in expected {
            let rec = db
                .cosmic_mission(mid)
                .unwrap_or_else(|| panic!("missing U{mid} in embedded RecipeDatabase"));
            assert_eq!(
                rec.duty_action_charges, charges,
                "duty charges mismatch on U{mid}"
            );
            assert!(
                !rec.recipes.is_empty(),
                "U{mid} should have at least one recipe"
            );

            // Verify clean start + active directive via upstream CosmicMissionMachine
            let first_recipe = rec
                .recipes
                .iter()
                .find(|r| r.role == craft_session::CosmicRecipeRole::Intermediate)
                .unwrap_or(&rec.recipes[0]);
            let mut machine = CosmicMissionMachine::new();
            machine.handle_input(CosmicMissionInput::MissionBoardClosed { now_ms: 1_000 }, &db);
            machine.handle_input(
                CosmicMissionInput::CraftOpened {
                    recipe_id: first_recipe.recipe_id,
                    max_quality: 15_000,
                    is_opening_step1: true,
                    observed_duty_charges: Some(charges),
                    now_ms: 2_000,
                },
                &db,
            );
            assert!(
                matches!(machine.state(), CosmicMissionState::Active(_)),
                "U{mid} failed clean start: {:?}",
                machine.state()
            );
            let dir = machine.craft_directive(first_recipe.recipe_id, 15_000);
            assert!(dir.active, "U{mid} directive must be active");
        }
    }

    #[test]
    fn cap1_litas1_projects_binary_0_1_and_enforces_single_use_cap() {
        let prof = CrafterProfile {
            level: 100,
            craftsmanship: 5811,
            control: 5576,
            cp: 776,
            ..CrafterProfile::default()
        };
        let mut spec = damaged_waterway_component_preset(&prof);
        spec.stellar_steady_hand_charges = 4;

        let mut duty = CosmicDutyCraftState::for_spec(&spec, true, COSMIC_DUTY_LIMIT_DEFAULT);
        duty.sync_observed_pool_fraction(4, 4);
        assert!(duty.effective_usable());

        let base_st = ExpertState::initial(&spec);
        let projected_before = duty.apply_lit_as_1_to_solver_state(base_st);
        assert_eq!(projected_before.steady_hand_charges, 1);

        // After 1 use (pool drops 4 -> 3), cap=1 exhausts per-craft budget even though pool has 3 left!
        duty.sync_observed_pool_charges(3);
        assert_eq!(duty.used_this_craft, 1);
        assert!(!duty.effective_usable());
        let projected_after = duty.apply_lit_as_1_to_solver_state(base_st);
        assert_eq!(projected_after.steady_hand_charges, 0);
    }
}
