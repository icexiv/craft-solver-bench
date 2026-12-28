use anyhow::{Context, Result, anyhow};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use crate::protocol::{ProtocolCase, ProtocolCrafter, ProtocolRecipe};
use crate::sim::{ConditionModel, CrafterSpec, ObjectiveType, OrbModelOverride, RecipeSpec};

#[derive(Debug, Clone, Deserialize)]
pub struct DatasetFile {
    pub schema_version: String,
    #[serde(default)]
    pub game_version_span: String,
    #[serde(default)]
    pub recipe_count: usize,
    pub seed_protocol: SeedProtocol,
    pub player_stat_profiles: BTreeMap<String, PlayerStatProfile>,
    pub recipes: Vec<DatasetRecipe>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SeedProtocol {
    #[serde(default = "default_prng")]
    pub prng: String,
    #[serde(default = "default_master_seed")]
    pub master_seed: u64,
    #[serde(default)]
    pub episodes_per_recipe: usize,
    #[serde(default)]
    pub episode_seeds: Vec<u64>,
}

fn default_prng() -> String {
    "splitmix64".to_string()
}

fn default_master_seed() -> u64 {
    20260755
}

#[derive(Debug, Clone, Deserialize)]
pub struct PlayerStatProfile {
    #[serde(default)]
    pub profile_group: String,
    #[serde(default)]
    pub era: String,
    #[serde(default)]
    pub expansion: String,
    pub level: u8,
    pub craftsmanship: u16,
    pub control: u16,
    pub cp: u16,
    #[serde(default)]
    pub manipulation: bool,
    #[serde(default)]
    pub specialist: bool,
    #[serde(default)]
    pub splendorous_good_bonus: bool,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DutyAction {
    #[serde(default)]
    pub action_id: u32,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub name_zh: String,
    #[serde(default)]
    pub charges: u8,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DatasetGradeThresholds {
    #[serde(rename = "type", default)]
    pub kind: String,
    #[serde(default)]
    pub quality_tiers: Option<Vec<u32>>,
    #[serde(default)]
    pub min_quality: Option<u32>,
    #[serde(default)]
    pub target_quality: Option<u32>,
    #[serde(default)]
    pub fail_if_below_min: Option<bool>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DatasetRecipe {
    pub id: String,
    pub recipe_id: u32,
    #[serde(default)]
    pub item_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub patch: String,
    pub expansion: String,
    pub category: String,
    #[serde(default)]
    pub highlight_zone: Option<String>,
    pub job: String,
    pub recipe_level: u16,
    #[serde(default)]
    pub rlvl: u16,
    pub class_job_level: u8,
    #[serde(default)]
    pub stars: u8,
    pub max_progress: u32,
    pub max_quality: u32,
    #[serde(default)]
    pub required_quality: u32,
    #[serde(default)]
    pub min_quality: u32,
    #[serde(default)]
    pub target_quality: u32,
    #[serde(default)]
    pub initial_quality: u32,
    #[serde(default)]
    pub objective_type: String,
    #[serde(default)]
    pub grade_thresholds: Option<DatasetGradeThresholds>,
    pub durability: u16,
    pub progress_divider: u32,
    pub quality_divider: u32,
    pub progress_modifier: u32,
    pub quality_modifier: u32,
    #[serde(default)]
    pub is_expert: bool,
    #[serde(default)]
    pub is_cosmic: bool,
    #[serde(default)]
    pub always_collectable: bool,
    pub conditions_flag: u16,
    #[serde(default)]
    pub effective_conditions_flag: Option<u16>,
    #[serde(default)]
    pub condition_transition_model: String,
    #[serde(default)]
    pub condition_probs: BTreeMap<String, f64>,
    #[serde(default)]
    pub can_hq: bool,
    #[serde(default)]
    pub is_specialist_required: bool,
    #[serde(default)]
    pub duty_actions: Vec<DutyAction>,
    #[serde(default)]
    pub stat_profiles: BTreeMap<String, String>,
}

/// Resolved runnable benchmark case (simulator specs + protocol JSON payload).
#[derive(Debug, Clone)]
pub struct ResolvedCase {
    pub dataset_index: usize,
    pub recipe_spec: RecipeSpec,
    pub crafter_spec: CrafterSpec,
    pub protocol_case: ProtocolCase,
    pub resolved_profile_key: String,
    pub orb_override_applied: Option<&'static str>,
    pub dataset_condition_model: String,
    pub dataset_condition_probs: BTreeMap<String, f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaseResolutionOptions {
    pub profile: String,
    pub max_steps: u16,
    pub force_specialist: bool,
    pub condition_model_override: Option<String>,
    #[serde(default)]
    pub orb_model_override: OrbModelOverride,
}

impl DatasetFile {
    pub fn load(path: &Path) -> Result<Self> {
        let raw = fs::read_to_string(path)
            .with_context(|| format!("failed to read dataset file: {}", path.display()))?;
        let parsed: Self = serde_json::from_str(&raw)
            .with_context(|| format!("failed to parse dataset JSON: {}", path.display()))?;
        Ok(parsed)
    }

    pub fn resolve_recipe(
        &self,
        dataset_index: usize,
        r: &DatasetRecipe,
        opts: &CaseResolutionOptions,
    ) -> Result<ResolvedCase> {
        let profile_key = r
            .stat_profiles
            .get(&opts.profile)
            .cloned()
            .unwrap_or_else(|| opts.profile.clone());

        let prof = self.player_stat_profiles.get(&profile_key).ok_or_else(|| {
            anyhow!(
                "profile '{}' (resolved key '{}') not found in player_stat_profiles for recipe '{}'",
                opts.profile,
                profile_key,
                r.id
            )
        })?;

        let rlvl = if r.rlvl > 0 { r.rlvl } else { r.recipe_level };
        let eff_flag = r.effective_conditions_flag.unwrap_or(r.conditions_flag);
        let objective = ObjectiveType::from_dataset_str(&r.objective_type, r.can_hq, r.min_quality);

        let grade_thresholds = resolve_grade_thresholds(r, objective);
        let min_quality = r
            .min_quality
            .max(r.required_quality)
            .max(
                r.grade_thresholds
                    .as_ref()
                    .and_then(|g| g.min_quality)
                    .unwrap_or(0),
            );
        let target_quality = if r.target_quality > 0 {
            r.target_quality
        } else if grade_thresholds[2] > 0 {
            grade_thresholds[2]
        } else {
            r.max_quality
        };

        let mut ssh_charges: u8 = 0;
        let mut mm_charges: u8 = 0;
        for da in &r.duty_actions {
            if da.action_id == 46843 || da.name_en.eq_ignore_ascii_case("Stellar Steady Hand") {
                ssh_charges = ssh_charges.saturating_add(da.charges);
            } else if da.action_id == 41269 || da.name_en.eq_ignore_ascii_case("Material Miracle") {
                mm_charges = mm_charges.saturating_add(da.charges);
            }
        }

        let model_name = opts
            .condition_model_override
            .as_deref()
            .unwrap_or(&r.condition_transition_model);
        let (condition_model, orb_override_applied) =
            ConditionModel::from_dataset_spec_with_override(
                model_name,
                &r.condition_probs,
                prof.level,
                rlvl,
                eff_flag,
                opts.orb_model_override,
            );

        // When community override removes the 2-turn Robust HMM chain, also clear bit 10 (Robust)
        // in the protocol conditions_flag (e.g. 1523 -> 499) so flag-based adapters see the same prior.
        let resolved_conditions_flag = if matches!(
            orb_override_applied,
            Some("community_flag1523_iid" | "community_robust_folded_iid")
        ) {
            eff_flag & !(1 << 10)
        } else {
            eff_flag
        };

        let is_collectable = r.always_collectable
            || matches!(
                objective,
                ObjectiveType::CollectableTiers | ObjectiveType::CosmicCollectable
            );

        let recipe_spec = RecipeSpec {
            id: r.id.clone(),
            recipe_id: r.recipe_id,
            job: r.job.clone(),
            recipe_level: rlvl,
            class_job_level: r.class_job_level,
            stars: r.stars,
            max_progress: r.max_progress,
            max_quality: r.max_quality,
            target_quality,
            min_quality,
            required_quality: r.required_quality,
            grade_thresholds,
            initial_quality: r.initial_quality,
            max_durability: r.durability,
            progress_divider: r.progress_divider,
            quality_divider: r.quality_divider,
            progress_modifier: r.progress_modifier,
            quality_modifier: r.quality_modifier,
            is_expert: r.is_expert,
            is_collectable,
            is_cosmic: r.is_cosmic,
            can_hq: r.can_hq,
            conditions_flag: resolved_conditions_flag,
            condition_model,
            objective_type: objective,
            stellar_steady_hand_charges: ssh_charges,
            material_miracle_charges: mm_charges,
        };

        let (base_progress, base_quality) = CrafterSpec::compute_base_efficiency(
            prof.craftsmanship,
            prof.control,
            prof.level,
            r.class_job_level,
            r.progress_divider,
            r.quality_divider,
            r.progress_modifier,
            r.quality_modifier,
        );

        let crafter_spec = CrafterSpec {
            profile_name: opts.profile.clone(),
            level: prof.level,
            craftsmanship: prof.craftsmanship,
            control: prof.control,
            max_cp: prof.cp,
            manipulation: prof.manipulation,
            specialist: prof.specialist || r.is_specialist_required || opts.force_specialist,
            splendorous_good_bonus: prof.splendorous_good_bonus,
            base_progress,
            base_quality,
        };

        let protocol_case = ProtocolCase {
            id: r.id.clone(),
            recipe_id: r.recipe_id,
            name_zh: r.name_zh.clone(),
            name_en: r.name_en.clone(),
            patch: r.patch.clone(),
            expansion: r.expansion.clone(),
            category: r.category.clone(),
            highlight_zone: r.highlight_zone.clone(),
            recipe: ProtocolRecipe::from_sim(&recipe_spec),
            crafter: ProtocolCrafter::from_sim(&crafter_spec),
            max_steps: opts.max_steps,
        };

        Ok(ResolvedCase {
            dataset_index,
            recipe_spec,
            crafter_spec,
            protocol_case,
            resolved_profile_key: profile_key,
            orb_override_applied,
            dataset_condition_model: r.condition_transition_model.clone(),
            dataset_condition_probs: r.condition_probs.clone(),
        })
    }
}

fn resolve_grade_thresholds(r: &DatasetRecipe, objective: ObjectiveType) -> [u32; 3] {
    if let Some(gt) = &r.grade_thresholds {
        if let Some(tiers) = &gt.quality_tiers {
            match tiers.as_slice() {
                [t1, t2, t3, ..] => return [*t1, *t2, *t3],
                [t1, t2] => return [*t1, *t2, *t2],
                [t1] => return [*t1, *t1, *t1],
                [] => {}
            }
        }
        let q = gt
            .target_quality
            .or(gt.min_quality)
            .unwrap_or(r.target_quality.max(r.min_quality));
        return [q, q, q];
    }
    match objective {
        ObjectiveType::HardThreshold => {
            let q = r.min_quality.max(r.required_quality).max(r.target_quality);
            [q, q, q]
        }
        ObjectiveType::HqMaxQuality => {
            let q = if r.target_quality > 0 {
                r.target_quality
            } else {
                r.max_quality
            };
            [q, q, q]
        }
        ObjectiveType::CollectableTiers | ObjectiveType::CosmicCollectable => {
            let low = r.min_quality;
            let high = r.target_quality.max(r.max_quality);
            let mid = low + (high.saturating_sub(low)) / 2;
            [low, mid, high]
        }
    }
}
