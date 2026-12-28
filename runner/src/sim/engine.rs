use crate::rng::EpisodeRng;
use crate::sim::action::Action;
use crate::sim::condition::{Condition, ConditionModel};
use crate::sim::state::{ActionOutcome, Combo, CrafterSpec, RecipeSpec, SimState};

/// Authoritative FF14 2.x–7.x crafting physics engine.
pub struct SimEngine;

impl SimEngine {
    /// Effective success rate (0..=100) accounting for `Centered` (+25%) and `StellarSteadyHand` (+50%).
    #[inline]
    pub const fn success_rate(state: &SimState, action: Action) -> u8 {
        action.success_rate(state.condition, state.steady_hand_left)
    }

    /// Effective CP cost accounting for touch combos and `Pliant` (halved rounded up).
    pub fn cp_cost(state: &SimState, action: Action) -> u16 {
        let base: u16 = match action {
            Action::BasicSynthesis
            | Action::RapidSynthesis
            | Action::HastyTouch
            | Action::DaringTouch
            | Action::TricksOfTheTrade
            | Action::HeartAndSoul
            | Action::CarefulObservation
            | Action::TrainedPerfection
            | Action::QuickInnovation
            | Action::StellarSteadyHand
            | Action::MaterialMiracle => 0,
            Action::FinalAppraisal => 1,
            Action::MuscleMemory | Action::Reflect | Action::IntensiveSynthesis => 6,
            Action::CarefulSynthesis | Action::Observe => 7,
            Action::BasicTouch
            | Action::Groundwork
            | Action::PreciseTouch
            | Action::Veneration
            | Action::Innovation
            | Action::PrudentSynthesis => 18,
            Action::StandardTouch => {
                if state.buffs.combo == Combo::BasicTouch {
                    18
                } else {
                    32
                }
            }
            Action::AdvancedTouch => {
                if state.buffs.combo == Combo::StandardTouch {
                    18
                } else {
                    46
                }
            }
            Action::ByregotsBlessing | Action::RefinedTouch => 24,
            Action::PrudentTouch => 25,
            Action::GreatStrides | Action::TrainedFinesse | Action::DelicateSynthesis => 32,
            Action::PreparatoryTouch => 40,
            Action::WasteNot => 56,
            Action::MasterMend => 88,
            Action::Manipulation => 96,
            Action::WasteNot2 => 98,
            Action::ImmaculateMend => 112,
            Action::TrainedEye => 250,
        };

        if state.condition == Condition::Pliant {
            base.div_ceil(2)
        } else {
            base
        }
    }

    /// Effective durability cost accounting for `TrainedPerfection`, `WasteNot`, and `Sturdy`.
    pub fn durability_cost(state: &SimState, action: Action) -> u16 {
        let base = action.base_durability_cost();
        if base == 0 {
            return 0;
        }
        if state.buffs.trained_perfection_active {
            return 0;
        }
        let after_wn = if state.buffs.waste_not > 0 {
            base.div_ceil(2)
        } else {
            base
        };
        if state.condition == Condition::Sturdy {
            after_wn.div_ceil(2)
        } else {
            after_wn
        }
    }

    /// Strictly checks whether `action` is legal in `state` given `recipe` and `crafter` unlocks.
    pub fn is_legal(
        state: &SimState,
        recipe: &RecipeSpec,
        crafter: &CrafterSpec,
        action: Action,
    ) -> bool {
        if state.is_terminal(recipe) {
            return false;
        }
        if crafter.level < action.level_requirement() {
            return false;
        }
        if Self::cp_cost(state, action) > state.cp {
            return false;
        }
        let is_good_or_exc = matches!(state.condition, Condition::Good | Condition::Excellent);

        match action {
            Action::MuscleMemory | Action::Reflect => state.step == 1,
            Action::TrainedEye => {
                state.step == 1
                    && !recipe.is_expert
                    && crafter.level >= recipe.class_job_level.saturating_add(10)
            }
            Action::Manipulation => crafter.manipulation,
            Action::PrudentSynthesis | Action::PrudentTouch => state.buffs.waste_not == 0,
            Action::RefinedTouch => state.buffs.combo == Combo::BasicTouch,
            Action::ByregotsBlessing => state.buffs.inner_quiet >= 1,
            Action::TrainedFinesse => state.buffs.inner_quiet >= 10,
            Action::HastyTouch => !state.buffs.expedience,
            Action::DaringTouch => state.buffs.expedience,
            Action::TricksOfTheTrade | Action::PreciseTouch | Action::IntensiveSynthesis => {
                is_good_or_exc || state.buffs.heart_and_soul_active
            }
            Action::HeartAndSoul => {
                crafter.specialist
                    && state.buffs.heart_and_soul_available
                    && !state.buffs.heart_and_soul_active
            }
            Action::CarefulObservation => {
                crafter.specialist && state.buffs.careful_observation_charges > 0
            }
            Action::TrainedPerfection => {
                state.buffs.trained_perfection_available && !state.buffs.trained_perfection_active
            }
            Action::QuickInnovation => {
                crafter.specialist
                    && state.buffs.quick_innovation_available
                    && state.buffs.innovation == 0
            }
            Action::StellarSteadyHand => state.steady_hand_charges > 0,
            Action::MaterialMiracle => {
                state.material_miracle_charges > 0 && state.material_miracle_left == 0
            }
            _ => true,
        }
    }

    /// Enumerate all legal actions in canonical order.
    pub fn legal_actions(
        state: &SimState,
        recipe: &RecipeSpec,
        crafter: &CrafterSpec,
    ) -> Vec<Action> {
        Action::ALL
            .iter()
            .copied()
            .filter(|&a| Self::is_legal(state, recipe, crafter, a))
            .collect()
    }

    /// Exact integer-truncated progress gain (aligned 1:1 with `craft-sim` and `raphael-sim`).
    pub fn progress_gain(state: &SimState, crafter: &CrafterSpec, action: Action) -> u32 {
        let potency: u32 = match action {
            Action::BasicSynthesis => {
                if crafter.level < 31 {
                    100
                } else {
                    120
                }
            }
            Action::CarefulSynthesis => {
                if crafter.level < 82 {
                    150
                } else {
                    180
                }
            }
            Action::PrudentSynthesis => 180,
            Action::DelicateSynthesis => {
                if crafter.level < 94 {
                    100
                } else {
                    150
                }
            }
            Action::MuscleMemory => 300,
            Action::Groundwork => {
                let base = if crafter.level < 86 { 300 } else { 360 };
                if Self::durability_cost(state, action) > state.durability {
                    base / 2
                } else {
                    base
                }
            }
            Action::IntensiveSynthesis => 400,
            Action::RapidSynthesis => {
                if crafter.level < 63 {
                    250
                } else {
                    500
                }
            }
            _ => return 0,
        };

        let mm_bonus: u32 = if state.buffs.muscle_memory > 0 {
            100
        } else {
            0
        };
        let vene_bonus: u32 = if state.buffs.veneration > 0 { 50 } else { 0 };
        let eff_pct: u32 = 100 + mm_bonus + vene_bonus;
        let cond_num: u32 = match state.condition {
            Condition::Malleable => 3,
            _ => 2,
        };
        let base_p =
            u64::from(crafter.base_progress) * u64::from(potency) * u64::from(eff_pct) / 10_000;
        (base_p * u64::from(cond_num) / 2) as u32
    }

    /// Exact integer-truncated quality gain (aligned 1:1 with `craft-sim` and `raphael-sim`).
    pub fn quality_gain(
        state: &SimState,
        recipe: &RecipeSpec,
        crafter: &CrafterSpec,
        action: Action,
    ) -> u32 {
        if action == Action::TrainedEye {
            return recipe.max_quality.saturating_sub(state.quality);
        }

        let potency: u32 = match action {
            Action::BasicTouch
            | Action::PrudentTouch
            | Action::HastyTouch
            | Action::RefinedTouch
            | Action::TrainedFinesse
            | Action::DelicateSynthesis => 100,
            Action::StandardTouch => 125,
            Action::AdvancedTouch | Action::DaringTouch | Action::PreciseTouch => 150,
            Action::PreparatoryTouch => 200,
            Action::Reflect => 300,
            Action::ByregotsBlessing => 100 + 20 * u32::from(state.buffs.inner_quiet),
            _ => return 0,
        };

        let iq_pct = 100 + 10 * u32::from(state.buffs.inner_quiet);
        let gs_bonus: u32 = if state.buffs.great_strides > 0 {
            100
        } else {
            0
        };
        let inno_bonus: u32 = if state.buffs.innovation > 0 { 50 } else { 0 };
        let buff_pct: u32 = 100 + gs_bonus + inno_bonus;
        let cond_num_x4: u32 = match state.condition {
            Condition::Normal
            | Condition::Centered
            | Condition::Sturdy
            | Condition::Pliant
            | Condition::Malleable
            | Condition::Primed
            | Condition::GoodOmen => 4,
            Condition::Good => {
                if crafter.splendorous_good_bonus {
                    7
                } else {
                    6
                }
            }
            Condition::Excellent => 16,
            Condition::Poor => 2,
        };

        let num = u64::from(crafter.base_quality)
            * u64::from(potency)
            * u64::from(iq_pct)
            * u64::from(buff_pct)
            * u64::from(cond_num_x4);
        (num / 4_000_000) as u32
    }

    /// Apply a single deterministic step given `succeeded` and `next_condition`.
    pub fn apply_step(
        state: &SimState,
        recipe: &RecipeSpec,
        crafter: &CrafterSpec,
        action: Action,
        succeeded: bool,
        next_condition: Condition,
    ) -> Option<ActionOutcome> {
        if !Self::is_legal(state, recipe, crafter, action) {
            return None;
        }

        let cp_cost = Self::cp_cost(state, action);
        let dur_cost = Self::durability_cost(state, action);
        let base_dur = action.base_durability_cost();
        let was_primed = state.condition == Condition::Primed;
        let primed_bonus: u8 = if was_primed { 2 } else { 0 };
        let is_good_or_exc = matches!(state.condition, Condition::Good | Condition::Excellent);

        let mut next = *state;
        next.previous_action = Some(action);
        next.cp = next.cp.saturating_sub(cp_cost);
        if base_dur > 0 {
            next.durability = next.durability.saturating_sub(dur_cost);
        }

        let mut progress_gain = 0u32;
        let mut quality_gain = 0u32;
        let mut final_appraisal_triggered = false;

        if succeeded {
            progress_gain = Self::progress_gain(state, crafter, action);
            quality_gain = Self::quality_gain(state, recipe, crafter, action);

            if progress_gain > 0 {
                let raw_prog = next.progress.saturating_add(progress_gain);
                if raw_prog >= recipe.max_progress && next.buffs.final_appraisal > 0 {
                    next.progress = recipe.max_progress.saturating_sub(1);
                    next.buffs.final_appraisal = 0;
                    final_appraisal_triggered = true;
                } else {
                    next.progress = raw_prog.min(recipe.max_progress);
                }
            }

            if quality_gain > 0 {
                next.quality = next
                    .quality
                    .saturating_add(quality_gain)
                    .min(recipe.max_quality);
            }
        }

        // 1. Completion or durability exhaustion immediately terminates (Manipulation cannot save 0 durability)
        if next.is_terminal(recipe) {
            if action.advances_step() {
                next.step = next.step.saturating_add(1);
            }
            return Some(ActionOutcome {
                next_state: next,
                succeeded,
                cp_cost,
                durability_cost: dur_cost,
                progress_gain,
                quality_gain,
            });
        }

        // 2. Inner Quiet update (on successful quality actions at level >= 11)
        if succeeded && action.is_quality_action() && crafter.level >= 11 {
            if action == Action::ByregotsBlessing {
                next.buffs.inner_quiet = 0;
            } else if action != Action::TrainedEye {
                let extra = matches!(
                    action,
                    Action::Reflect
                        | Action::PreparatoryTouch
                        | Action::PreciseTouch
                        | Action::RefinedTouch
                );
                let gain = if extra { 2 } else { 1 };
                next.buffs.inner_quiet = (next.buffs.inner_quiet + gain).min(10);
            }
        }

        // 3. Consume single-use triggered buffs (only on success; failed probabilistic
        // actions like RapidSynthesis / HastyTouch / DaringTouch keep MuscleMemory /
        // GreatStrides and only tick their remaining duration down by 1 in step 6).
        if succeeded && action.is_progress_action() {
            next.buffs.muscle_memory = 0;
        }
        if succeeded && action.is_quality_action() {
            next.buffs.great_strides = 0;
        }
        if base_dur > 0 {
            next.buffs.trained_perfection_active = false;
        }
        if matches!(
            action,
            Action::TricksOfTheTrade | Action::PreciseTouch | Action::IntensiveSynthesis
        ) && !is_good_or_exc
        {
            next.buffs.heart_and_soul_active = false;
        }

        // 4. Combo update (non-advancing actions break touch combos too, matching FF14)
        next.buffs.combo = if action.advances_step() {
            match action {
                Action::BasicTouch => Combo::BasicTouch,
                Action::StandardTouch if state.buffs.combo == Combo::BasicTouch => {
                    Combo::StandardTouch
                }
                Action::Observe => Combo::StandardTouch,
                _ => Combo::None,
            }
        } else {
            Combo::None
        };

        // 5. Tick Material Miracle real-time timer (if already active before this action)
        if state.material_miracle_left > 0 && action != Action::MaterialMiracle {
            next.material_miracle_left = next
                .material_miracle_left
                .saturating_sub(action.animation_seconds());
        }

        // 6. Step advancement: reset overwritten Manipulation first, apply Manipulation +5, tick buffs
        if action == Action::Manipulation {
            next.buffs.manipulation = 0;
        }
        if action.advances_step() {
            next.step = next.step.saturating_add(1);
            if next.buffs.manipulation > 0 {
                next.durability = (next.durability + 5).min(recipe.max_durability);
            }
            next.buffs.waste_not = next.buffs.waste_not.saturating_sub(1);
            next.buffs.innovation = next.buffs.innovation.saturating_sub(1);
            next.buffs.veneration = next.buffs.veneration.saturating_sub(1);
            next.buffs.great_strides = next.buffs.great_strides.saturating_sub(1);
            next.buffs.muscle_memory = next.buffs.muscle_memory.saturating_sub(1);
            next.buffs.manipulation = next.buffs.manipulation.saturating_sub(1);
            if !final_appraisal_triggered {
                next.buffs.final_appraisal = next.buffs.final_appraisal.saturating_sub(1);
            }
            next.steady_hand_left = next.steady_hand_left.saturating_sub(1);
            next.buffs.expedience = false;
        }

        // 7. Apply newly granted buffs/restores (Primed extends duration by +2)
        match action {
            Action::MuscleMemory if succeeded => {
                next.buffs.muscle_memory = 5 + primed_bonus;
            }
            Action::Veneration => {
                next.buffs.veneration = 4 + primed_bonus;
            }
            Action::Innovation => {
                next.buffs.innovation = 4 + primed_bonus;
            }
            Action::GreatStrides => {
                next.buffs.great_strides = 3 + primed_bonus;
            }
            Action::Manipulation => {
                next.buffs.manipulation = 8 + primed_bonus;
            }
            Action::WasteNot => {
                next.buffs.waste_not = 4 + primed_bonus;
            }
            Action::WasteNot2 => {
                next.buffs.waste_not = 8 + primed_bonus;
            }
            Action::FinalAppraisal => {
                next.buffs.final_appraisal = 5 + primed_bonus;
            }
            Action::MasterMend => {
                next.durability = (next.durability + 30).min(recipe.max_durability);
            }
            Action::ImmaculateMend => {
                next.durability = recipe.max_durability;
            }
            Action::TricksOfTheTrade => {
                next.cp = (next.cp + 20).min(crafter.max_cp);
            }
            Action::HastyTouch if succeeded && crafter.level >= 96 => {
                next.buffs.expedience = true;
            }
            Action::HeartAndSoul => {
                next.buffs.heart_and_soul_available = false;
                next.buffs.heart_and_soul_active = true;
            }
            Action::CarefulObservation => {
                next.buffs.careful_observation_charges =
                    next.buffs.careful_observation_charges.saturating_sub(1);
            }
            Action::TrainedPerfection => {
                next.buffs.trained_perfection_available = false;
                next.buffs.trained_perfection_active = true;
            }
            Action::QuickInnovation => {
                next.buffs.quick_innovation_available = false;
                next.buffs.innovation = 1 + primed_bonus;
            }
            Action::StellarSteadyHand => {
                next.steady_hand_charges = next.steady_hand_charges.saturating_sub(1);
                next.steady_hand_left = 3 + primed_bonus;
            }
            Action::MaterialMiracle => {
                next.material_miracle_charges = next.material_miracle_charges.saturating_sub(1);
                next.material_miracle_left = 45;
            }
            _ => {}
        }

        // 8. Condition & observable sturdy_streak update
        let miracle_rolled = action == Action::MaterialMiracle || state.material_miracle_left > 0;
        if action == Action::MaterialMiracle {
            next.condition = next_condition;
            next.sturdy_streak = 0;
        } else if action == Action::CarefulObservation {
            next.condition = next_condition;
            next.sturdy_streak = if !miracle_rolled
                && recipe.condition_model.tracks_sturdy_streak()
                && next_condition == Condition::Sturdy
            {
                1
            } else {
                0
            };
        } else if action.advances_step() {
            next.condition = next_condition;
            next.sturdy_streak = if !miracle_rolled
                && recipe.condition_model.tracks_sturdy_streak()
                && next_condition == Condition::Sturdy
            {
                state.sturdy_streak.saturating_add(1).min(12)
            } else {
                0
            };
        }

        Some(ActionOutcome {
            next_state: next,
            succeeded,
            cp_cost,
            durability_cost: dur_cost,
            progress_gain,
            quality_gain,
        })
    }

    /// Execute one stochastic step using paired deterministic `EpisodeRng`.
    pub fn step_stochastic(
        state: &SimState,
        recipe: &RecipeSpec,
        crafter: &CrafterSpec,
        action: Action,
        rng: &mut EpisodeRng,
    ) -> Option<ActionOutcome> {
        if !Self::is_legal(state, recipe, crafter, action) {
            return None;
        }

        let rate = Self::success_rate(state, action);
        let succeeded = rng.roll_success(rate);

        // Only consume a condition roll when the action rolls condition AND will not terminate immediately.
        let next_condition = if !action.rolls_condition() {
            state.condition
        } else {
            let u = rng.roll_condition();
            if action == Action::MaterialMiracle || state.material_miracle_left > 0 {
                ConditionModel::sample_material_miracle(u)
            } else if action == Action::CarefulObservation {
                recipe.condition_model.sample_fresh(u)
            } else {
                recipe
                    .condition_model
                    .sample_next(state.condition, state.sturdy_streak, u)
            }
        };

        Self::apply_step(state, recipe, crafter, action, succeeded, next_condition)
    }
}
