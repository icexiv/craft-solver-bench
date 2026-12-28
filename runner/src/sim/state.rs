use serde::{Deserialize, Serialize};

use crate::sim::action::Action;
use crate::sim::condition::{Condition, ConditionModel};
use crate::sim::utility::ObjectiveType;

/// Complete recipe specification used by the authoritative simulator.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RecipeSpec {
    pub id: String,
    pub recipe_id: u32,
    pub job: String,
    pub recipe_level: u16,
    pub class_job_level: u8,
    pub stars: u8,
    pub max_progress: u32,
    pub max_quality: u32,
    pub target_quality: u32,
    pub min_quality: u32,
    pub required_quality: u32,
    pub grade_thresholds: [u32; 3],
    pub initial_quality: u32,
    pub max_durability: u16,
    pub progress_divider: u32,
    pub quality_divider: u32,
    pub progress_modifier: u32,
    pub quality_modifier: u32,
    pub is_expert: bool,
    pub is_collectable: bool,
    pub is_cosmic: bool,
    pub can_hq: bool,
    pub conditions_flag: u16,
    pub condition_model: ConditionModel,
    pub objective_type: ObjectiveType,
    pub stellar_steady_hand_charges: u8,
    pub material_miracle_charges: u8,
}

/// Complete crafter stat & unlock specification.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CrafterSpec {
    pub profile_name: String,
    pub level: u8,
    pub craftsmanship: u16,
    pub control: u16,
    pub max_cp: u16,
    pub manipulation: bool,
    pub specialist: bool,
    pub splendorous_good_bonus: bool,
    pub base_progress: u32,
    pub base_quality: u32,
}

impl CrafterSpec {
    /// Exact FF14 integer truncation formula for 100%-potency base progress and base quality
    /// (aligned with `craft-sim`, `raphael-data`, and `Artisan`).
    #[allow(clippy::too_many_arguments)]
    pub fn compute_base_efficiency(
        craftsmanship: u16,
        control: u16,
        crafter_level: u8,
        recipe_job_level: u8,
        progress_div: u32,
        quality_div: u32,
        progress_mod: u32,
        quality_mod: u32,
    ) -> (u32, u32) {
        let mut base_p = f32::from(craftsmanship) * 10.0 / progress_div.max(1) as f32 + 2.0;
        let mut base_q = f32::from(control) * 10.0 / quality_div.max(1) as f32 + 35.0;
        if crafter_level <= recipe_job_level {
            base_p = base_p * progress_mod as f32 / 100.0;
            base_q = base_q * quality_mod as f32 / 100.0;
        }
        (
            base_p.floor().max(1.0) as u32,
            base_q.floor().max(1.0) as u32,
        )
    }
}

/// Touch combo state.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Combo {
    #[default]
    None,
    /// Immediately after `BasicTouch` (discounts `StandardTouch` to 18 CP; unlocks `RefinedTouch`).
    BasicTouch,
    /// Immediately after `BasicTouch -> StandardTouch` or `Observe` (discounts `AdvancedTouch` to 18 CP).
    StandardTouch,
}

impl Combo {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::None => "None",
            Self::BasicTouch => "BasicTouch",
            Self::StandardTouch => "StandardTouch",
        }
    }
}

/// All crafting buffs and per-craft limited-use trackers (100% aligned with Protocol v1 `state.buffs`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Buffs {
    pub inner_quiet: u8,
    pub waste_not: u8,
    pub innovation: u8,
    pub veneration: u8,
    pub great_strides: u8,
    pub muscle_memory: u8,
    pub manipulation: u8,
    pub final_appraisal: u8,
    pub combo: Combo,
    pub expedience: bool,
    pub trained_perfection_available: bool,
    pub trained_perfection_active: bool,
    pub heart_and_soul_available: bool,
    pub heart_and_soul_active: bool,
    pub quick_innovation_available: bool,
    pub careful_observation_charges: u8,
}

impl Default for Buffs {
    fn default() -> Self {
        Self {
            inner_quiet: 0,
            waste_not: 0,
            innovation: 0,
            veneration: 0,
            great_strides: 0,
            muscle_memory: 0,
            manipulation: 0,
            final_appraisal: 0,
            combo: Combo::None,
            expedience: false,
            trained_perfection_available: false,
            trained_perfection_active: false,
            heart_and_soul_available: false,
            heart_and_soul_active: false,
            quick_innovation_available: false,
            careful_observation_charges: 0,
        }
    }
}

/// Complete observable crafting state snapshot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SimState {
    pub step: u16,
    pub durability: u16,
    pub progress: u32,
    pub quality: u32,
    pub cp: u16,
    pub condition: Condition,
    pub sturdy_streak: u8,
    pub steady_hand_left: u8,
    pub steady_hand_charges: u8,
    pub material_miracle_left: u8,
    pub material_miracle_charges: u8,
    pub previous_action: Option<Action>,
    pub buffs: Buffs,
}

impl SimState {
    pub fn initial(recipe: &RecipeSpec, crafter: &CrafterSpec) -> Self {
        Self {
            step: 1,
            durability: recipe.max_durability,
            progress: 0,
            quality: recipe.initial_quality.min(recipe.max_quality),
            cp: crafter.max_cp,
            condition: Condition::Normal,
            sturdy_streak: 0,
            steady_hand_left: 0,
            steady_hand_charges: recipe.stellar_steady_hand_charges,
            material_miracle_left: 0,
            material_miracle_charges: recipe.material_miracle_charges,
            previous_action: None,
            buffs: Buffs {
                trained_perfection_available: crafter.level >= 100,
                heart_and_soul_available: crafter.specialist && crafter.level >= 86,
                quick_innovation_available: crafter.specialist && crafter.level >= 96,
                careful_observation_charges: if crafter.specialist && crafter.level >= 55 {
                    3
                } else {
                    0
                },
                ..Buffs::default()
            },
        }
    }

    #[inline]
    pub fn is_completed(&self, recipe: &RecipeSpec) -> bool {
        self.progress >= recipe.max_progress
    }

    #[inline]
    pub fn is_broken(&self, recipe: &RecipeSpec) -> bool {
        self.durability == 0 && self.progress < recipe.max_progress
    }

    #[inline]
    pub fn is_terminal(&self, recipe: &RecipeSpec) -> bool {
        self.is_completed(recipe) || self.durability == 0
    }
}

/// Detailed result of applying a single action.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ActionOutcome {
    pub next_state: SimState,
    pub succeeded: bool,
    pub cp_cost: u16,
    pub durability_cost: u16,
    pub progress_gain: u32,
    pub quality_gain: u32,
}
