use anyhow::{Context, Result, anyhow};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use crate::dataset::{DatasetGradeThresholds, PlayerStatProfile, SeedProtocol};
use crate::mission::scoring::{BaseCompletionMode, ItemEvalKind, compute_collectability_tiers};
use crate::protocol::{
    MissionTimingParams, ProtocolCase, ProtocolCrafter, ProtocolDeliverable, ProtocolIngredient,
    ProtocolMissionRecipeEntry, ProtocolMissionSpec, ProtocolMissionStageSpec, ProtocolRecipe,
    ProtocolSupplyItem,
};
use crate::sim::{Action, ConditionModel, CrafterSpec, ObjectiveType, OrbModelOverride, RecipeSpec};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "snake_case")]
#[value(rename_all = "snake_case")]
pub enum TimingModelKind {
    #[default]
    #[value(alias = "standard-live")]
    StandardLive,
    #[value(alias = "ideal-gcd")]
    IdealGcd,
}

impl TimingModelKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::StandardLive => "standard_live",
            Self::IdealGcd => "ideal_gcd",
        }
    }

    pub fn default_spec(self) -> TimingModelSpec {
        match self {
            Self::StandardLive => TimingModelSpec {
                buff_sec: 2.2,
                action_sec: 3.2,
                craft_overhead_sec: 5.0,
                description: String::new(),
            },
            Self::IdealGcd => TimingModelSpec {
                buff_sec: 2.0,
                action_sec: 3.0,
                craft_overhead_sec: 3.0,
                description: String::new(),
            },
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TimingModelSpec {
    pub buff_sec: f64,
    pub action_sec: f64,
    pub craft_overhead_sec: f64,
    #[serde(default)]
    pub description: String,
}

impl TimingModelSpec {
    #[inline]
    pub fn buff_ms(&self) -> u64 {
        (self.buff_sec * 1000.0).round().max(0.0) as u64
    }

    #[inline]
    pub fn action_ms(&self) -> u64 {
        (self.action_sec * 1000.0).round().max(0.0) as u64
    }

    #[inline]
    pub fn craft_overhead_ms(&self) -> u64 {
        (self.craft_overhead_sec * 1000.0).round().max(0.0) as u64
    }

    #[inline]
    pub fn duration_ms_for_action(&self, action: Action) -> u64 {
        if action.animation_seconds() == 2 {
            self.buff_ms()
        } else {
            self.action_ms()
        }
    }

    #[inline]
    pub fn duration_for_action(&self, action: Action) -> f64 {
        self.duration_ms_for_action(action) as f64 / 1000.0
    }

    pub fn to_protocol(&self, kind: TimingModelKind) -> MissionTimingParams {
        MissionTimingParams {
            model_name: kind.as_str().to_string(),
            buff_sec: self.buff_sec,
            action_sec: self.action_sec,
            craft_overhead_sec: self.craft_overhead_sec,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MissionType {
    FixedChain,
    FixedMulti,
    LimitedMultiScore,
    #[serde(rename = "score_timed_3stage")]
    ScoreTimed3Stage,
}

impl MissionType {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FixedChain => "fixed_chain",
            Self::FixedMulti => "fixed_multi",
            Self::LimitedMultiScore => "limited_multi_score",
            Self::ScoreTimed3Stage => "score_timed_3stage",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecipeRole {
    Intermediate,
    Final,
    Repeatable,
}

impl RecipeRole {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Intermediate => "intermediate",
            Self::Final => "final",
            Self::Repeatable => "repeatable",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MissionDutyActionKind {
    StellarSteadyHand,
    MaterialMiracle,
}

impl MissionDutyActionKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::StellarSteadyHand => "stellar_steady_hand",
            Self::MaterialMiracle => "material_miracle",
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionDutyActionSpec {
    pub action: MissionDutyActionKind,
    #[serde(default)]
    pub protocol_action: String,
    pub action_id: u32,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub name_zh: String,
    pub total_charges: u8,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SupplyItemSpec {
    #[serde(default)]
    pub wks_item_info_id: u32,
    pub item_id: u32,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub name_zh: String,
    pub initial_qty: u32,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DeliverableSpec {
    #[serde(default)]
    pub wks_item_info_id: u32,
    pub item_id: u32,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub name_zh: String,
    pub required_qty: u32,
}

#[derive(Debug, Clone, Deserialize)]
pub struct IngredientSpec {
    pub item_id: u32,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub name_zh: String,
    pub amount: u32,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionStageSpec {
    pub stage: u8,
    #[serde(default)]
    pub threshold: Option<u32>,
    pub multiplier_pct: u32,
    #[serde(default)]
    pub recover_time_sec: u32,
    #[serde(default)]
    pub recover_charges: u8,
    #[serde(default)]
    pub recover_row_id: u32,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionRecipeEntry {
    pub role: RecipeRole,
    pub id: String,
    pub recipe_id: u32,
    pub item_id: u32,
    pub amount_result: u32,
    pub ingredients: Vec<IngredientSpec>,
    pub name_zh: String,
    pub name_en: String,
    pub patch: String,
    #[serde(default = "default_expansion")]
    pub expansion: String,
    #[serde(default)]
    pub category: String,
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
    #[serde(default = "default_true")]
    pub eval_in_mission: bool,
    #[serde(default)]
    pub item_eval_kind: Option<ItemEvalKind>,
    #[serde(default)]
    pub refin_thresholds: Option<[u16; 3]>,
}

fn default_true() -> bool {
    true
}

fn default_expansion() -> String {
    "7.x".to_string()
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionEntry {
    pub id: String,
    pub mission_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub planet: String,
    #[serde(default)]
    pub planet_en: String,
    pub patch: String,
    #[serde(default = "default_expansion")]
    pub expansion: String,
    pub job: String,
    pub category: String,
    pub mission_type: MissionType,
    #[serde(default)]
    pub level_group: u8,
    pub time_limit_sec: u32,
    #[serde(default)]
    pub bronze_score: u32,
    #[serde(default)]
    pub silver_score: u32,
    #[serde(default)]
    pub gold_score: u32,
    #[serde(default)]
    pub base_completion_mode: Option<BaseCompletionMode>,
    #[serde(default)]
    pub mastery_proficiency_coeff: Option<u32>,
    #[serde(default)]
    pub stages: Vec<MissionStageSpec>,
    pub duty_action: MissionDutyActionSpec,
    pub supply_items: Vec<SupplyItemSpec>,
    pub recipes: Vec<MissionRecipeEntry>,
    pub deliverables: Vec<DeliverableSpec>,
    #[serde(default)]
    pub stat_profiles: BTreeMap<String, String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ProfileFactorMeta {
    pub melded: bool,
    pub food_potion: bool,
    pub specialist: bool,
    pub tool_175: bool,
    #[serde(default)]
    pub label_zh: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionDatasetFile {
    pub schema_version: String,
    #[serde(default)]
    pub game_version: String,
    #[serde(default)]
    pub mission_count: usize,
    pub seed_protocol: SeedProtocol,
    #[serde(default)]
    pub timing_models: BTreeMap<String, TimingModelSpec>,
    #[serde(default)]
    pub profile_meta: BTreeMap<String, ProfileFactorMeta>,
    #[serde(default)]
    pub profile_aliases: BTreeMap<String, String>,
    pub player_stat_profiles: BTreeMap<String, PlayerStatProfile>,
    pub missions: Vec<MissionEntry>,
}

#[derive(Debug, Clone)]
pub struct MissionResolutionOptions {
    pub profile: String,
    pub max_steps: u16,
    pub force_specialist: bool,
    pub condition_model_override: Option<String>,
    pub orb_model_override: OrbModelOverride,
    pub timing_model: TimingModelKind,
}

#[derive(Debug, Clone)]
pub struct ResolvedMissionRecipe {
    pub role: RecipeRole,
    pub item_id: u32,
    pub amount_result: u32,
    pub ingredients: Vec<IngredientSpec>,
    pub eval_in_mission: bool,
    pub item_eval_kind: ItemEvalKind,
    pub refin_thresholds: Option<[u16; 3]>,
    pub recipe_spec: RecipeSpec,
    pub crafter_spec: CrafterSpec,
    pub protocol_case: ProtocolCase,
}

#[derive(Debug, Clone)]
pub struct ResolvedMission {
    pub entry: MissionEntry,
    pub base_completion_mode: BaseCompletionMode,
    pub resolved_profile_key: String,
    pub splendorous_good_bonus: bool,
    pub timing_spec: TimingModelSpec,
    pub timing_kind: TimingModelKind,
    pub recipes: Vec<ResolvedMissionRecipe>,
    pub protocol_mission_spec: ProtocolMissionSpec,
}

impl MissionDatasetFile {
    pub fn load(path: &Path) -> Result<Self> {
        let raw = fs::read_to_string(path)
            .with_context(|| format!("failed to read mission dataset file: {}", path.display()))?;
        let parsed: Self = serde_json::from_str(&raw)
            .with_context(|| format!("failed to parse mission dataset JSON: {}", path.display()))?;
        Ok(parsed)
    }

    pub fn resolve_timing(&self, kind: TimingModelKind) -> TimingModelSpec {
        self.timing_models
            .get(kind.as_str())
            .cloned()
            .unwrap_or_else(|| kind.default_spec())
    }

    pub fn resolve_mission(
        &self,
        m: &MissionEntry,
        opts: &MissionResolutionOptions,
    ) -> Result<ResolvedMission> {
        if m.deliverables.is_empty() {
            return Err(anyhow!("mission '{}' has empty deliverables", m.id));
        }
        if m.recipes.is_empty() {
            return Err(anyhow!("mission '{}' has empty recipes", m.id));
        }
        if m.mission_type == MissionType::FixedChain {
            let has_inter = m.recipes.iter().any(|r| r.role == RecipeRole::Intermediate);
            let has_final = m.recipes.iter().any(|r| r.role == RecipeRole::Final);
            if !has_inter || !has_final {
                return Err(anyhow!(
                    "fixed_chain mission '{}' must contain both Intermediate and Final recipes",
                    m.id
                ));
            }
        }
        let base_completion_mode = m.base_completion_mode.unwrap_or(match m.mission_type {
            MissionType::FixedChain | MissionType::FixedMulti => {
                BaseCompletionMode::FixedDeliverables
            }
            MissionType::LimitedMultiScore => BaseCompletionMode::BronzeScoreThreshold,
            MissionType::ScoreTimed3Stage => BaseCompletionMode::Timed3Stage,
        });
        if m.mission_type == MissionType::ScoreTimed3Stage && !m.stages.is_empty() {
            for st in &m.stages {
                if st.multiplier_pct == 0 {
                    return Err(anyhow!(
                        "timed_3stage mission '{}' stage {} has multiplier_pct == 0",
                        m.id,
                        st.stage
                    ));
                }
            }
        }

        let canonical_profile = self
            .profile_aliases
            .get(&opts.profile)
            .map(String::as_str)
            .unwrap_or(&opts.profile);
        let profile_key = m
            .stat_profiles
            .get(canonical_profile)
            .or_else(|| m.stat_profiles.get(&opts.profile))
            .cloned()
            .unwrap_or_else(|| canonical_profile.to_string());

        let prof = self.player_stat_profiles.get(&profile_key).ok_or_else(|| {
            anyhow!(
                "profile '{}' (resolved key '{}') not found in player_stat_profiles for mission '{}'",
                opts.profile,
                profile_key,
                m.id
            )
        })?;

        let timing_spec = self.resolve_timing(opts.timing_model);
        let timing_proto = timing_spec.to_protocol(opts.timing_model);

        let mut resolved_recipes = Vec::with_capacity(m.recipes.len());
        let mut proto_recipes = Vec::with_capacity(m.recipes.len());

        for r in &m.recipes {
            let rlvl = if r.rlvl > 0 { r.rlvl } else { r.recipe_level };
            let eff_flag = r.effective_conditions_flag.unwrap_or(r.conditions_flag);
            let objective =
                ObjectiveType::from_dataset_str(&r.objective_type, r.can_hq, r.min_quality);
            let min_quality = r.min_quality.max(r.required_quality);
            let target_quality = if r.target_quality > 0 {
                r.target_quality
            } else {
                r.max_quality
            };
            let grade_thresholds = resolve_mission_grade_thresholds(r, objective, min_quality, target_quality);

            let model_name = opts
                .condition_model_override
                .as_deref()
                .unwrap_or(&r.condition_transition_model);
            let (condition_model, _orb_override_applied) =
                ConditionModel::from_dataset_spec_with_override(
                    model_name,
                    &r.condition_probs,
                    prof.level,
                    rlvl,
                    eff_flag,
                    opts.orb_model_override,
                );

            let is_collectable = r.always_collectable
                || matches!(
                    objective,
                    ObjectiveType::CollectableTiers | ObjectiveType::CosmicCollectable
                );

            // Base RecipeSpec inside a mission starts with 0 charges; per-craft effective charges
            // are injected dynamically from remaining mission charges + MissionPolicy.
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
                is_cosmic: true,
                can_hq: r.can_hq,
                conditions_flag: eff_flag,
                condition_model,
                objective_type: objective,
                stellar_steady_hand_charges: 0,
                material_miracle_charges: 0,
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
                highlight_zone: Some("7.x 宇宙探索（Cosmic Exploration）".to_string()),
                recipe: ProtocolRecipe::from_sim(&recipe_spec),
                crafter: ProtocolCrafter::from_sim(&crafter_spec),
                max_steps: opts.max_steps,
            };

            proto_recipes.push(ProtocolMissionRecipeEntry {
                role: r.role.as_str().to_string(),
                item_id: r.item_id,
                amount_result: r.amount_result,
                ingredients: r
                    .ingredients
                    .iter()
                    .map(|g| ProtocolIngredient {
                        item_id: g.item_id,
                        name_en: g.name_en.clone(),
                        name_zh: g.name_zh.clone(),
                        amount: g.amount,
                    })
                    .collect(),
                case: protocol_case.clone(),
            });

            let item_eval_kind = r.item_eval_kind.unwrap_or_else(|| {
                if is_collectable {
                    ItemEvalKind::CollectableFinal
                } else if r.required_quality > 0 && r.role == RecipeRole::Intermediate {
                    ItemEvalKind::ExpertReqQIntermediate
                } else if r.required_quality > 0 {
                    ItemEvalKind::ExpertReqQFinal
                } else if r.role == RecipeRole::Intermediate {
                    ItemEvalKind::NormalHqIntermediate
                } else {
                    ItemEvalKind::NormalHqFinal
                }
            });
            let refin_thresholds = r.refin_thresholds.or_else(|| {
                if item_eval_kind == ItemEvalKind::CollectableFinal {
                    Some([50, 60, 85])
                } else {
                    None
                }
            });
            if let Some(refin) = refin_thresholds {
                if refin[0] == 0
                    || !(refin[0] < refin[1] && refin[1] < refin[2] && refin[2] < 100)
                    || (300 % (100 - u32::from(refin[2])) != 0)
                {
                    return Err(anyhow!(
                        "mission '{}' recipe {} has invalid refin_thresholds {:?}",
                        m.id,
                        r.recipe_id,
                        refin
                    ));
                }
            }

            resolved_recipes.push(ResolvedMissionRecipe {
                role: r.role,
                item_id: r.item_id,
                amount_result: r.amount_result,
                ingredients: r.ingredients.clone(),
                eval_in_mission: r.eval_in_mission,
                item_eval_kind,
                refin_thresholds,
                recipe_spec,
                crafter_spec,
                protocol_case,
            });
        }

        let proto_stages = if m.stages.is_empty() {
            None
        } else {
            Some(
                m.stages
                    .iter()
                    .map(|s| ProtocolMissionStageSpec {
                        stage: s.stage,
                        threshold: s.threshold,
                        multiplier_pct: s.multiplier_pct,
                        recover_time_sec: s.recover_time_sec,
                        recover_charges: s.recover_charges,
                    })
                    .collect(),
            )
        };
        let is_timed_3stage = m.mission_type == MissionType::ScoreTimed3Stage;
        let protocol_mission_spec = ProtocolMissionSpec {
            id: m.id.clone(),
            mission_id: m.mission_id,
            name_zh: m.name_zh.clone(),
            name_en: m.name_en.clone(),
            planet: m.planet.clone(),
            patch: m.patch.clone(),
            category: m.category.clone(),
            mission_type: m.mission_type.as_str().to_string(),
            time_limit_sec: m.time_limit_sec,
            duty_action: m.duty_action.action.as_str().to_string(),
            total_duty_charges: m.duty_action.total_charges,
            supply_items: m
                .supply_items
                .iter()
                .map(|s| ProtocolSupplyItem {
                    item_id: s.item_id,
                    name_en: s.name_en.clone(),
                    name_zh: s.name_zh.clone(),
                    initial_qty: s.initial_qty,
                })
                .collect(),
            deliverables: m
                .deliverables
                .iter()
                .map(|d| ProtocolDeliverable {
                    item_id: d.item_id,
                    name_en: d.name_en.clone(),
                    name_zh: d.name_zh.clone(),
                    required_qty: d.required_qty,
                })
                .collect(),
            recipes: proto_recipes,
            timing_model: timing_proto,
            bronze_score: if is_timed_3stage {
                None
            } else {
                Some(m.bronze_score)
            },
            silver_score: if is_timed_3stage {
                None
            } else {
                Some(m.silver_score)
            },
            gold_score: if is_timed_3stage {
                None
            } else {
                Some(m.gold_score)
            },
            stages: proto_stages,
        };

        Ok(ResolvedMission {
            entry: m.clone(),
            base_completion_mode,
            resolved_profile_key: profile_key,
            splendorous_good_bonus: prof.splendorous_good_bonus,
            timing_spec,
            timing_kind: opts.timing_model,
            recipes: resolved_recipes,
            protocol_mission_spec,
        })
    }
}

fn resolve_mission_grade_thresholds(
    r: &MissionRecipeEntry,
    objective: ObjectiveType,
    min_quality: u32,
    target_quality: u32,
) -> [u32; 3] {
    // H1 fix: whenever EXD refin_thresholds is present on a collectable recipe, always align
    // protocol grade_thresholds to [low*10, high*10, max_quality] (e.g. [50%, 85%, 100%])
    // using exact integer truncation, keeping min_quality=0 and top tier = 100% max_quality.
    if let Some(refin) = r.refin_thresholds
        && r.max_quality > 0
    {
        let tiers = compute_collectability_tiers(r.max_quality, refin);
        return [
            tiers[0].saturating_mul(10),
            tiers[2].saturating_mul(10),
            r.max_quality,
        ];
    }
    if let Some(gt) = &r.grade_thresholds {
        if let Some(tiers) = &gt.quality_tiers {
            match tiers.as_slice() {
                [t1, t2, t3, ..] => return [*t1, *t2, *t3],
                [t1, t2] => return [*t1, *t2, *t2],
                [t1] => return [*t1, *t1, *t1],
                [] => {}
            }
        }
        let q = gt.target_quality.or(gt.min_quality).unwrap_or(target_quality);
        return [q, q, q];
    }
    match objective {
        ObjectiveType::HardThreshold => [min_quality, min_quality, min_quality],
        ObjectiveType::HqMaxQuality => [target_quality, target_quality, target_quality],
        ObjectiveType::CollectableTiers | ObjectiveType::CosmicCollectable => {
            let mid = min_quality + (target_quality.saturating_sub(min_quality)) / 2;
            [min_quality, mid, target_quality]
        }
    }
}
