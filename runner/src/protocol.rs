use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

use crate::sim::{Action, CrafterSpec, RecipeSpec, SimState};

pub const PROTOCOL_VERSION: u32 = 1;

// ---------------- Capabilities & Mission v2 Context ----------------

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MaterialMiracleSupport {
    #[default]
    Full,
    BoolOnly,
    None,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComputeProfile {
    HeavySimd,
    HeapManaged,
    MemoryHeavy,
    #[default]
    Standard,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryProfile {
    #[default]
    Low,
    High,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct SolverCapabilities {
    #[serde(default)]
    pub mission_context: bool,
    #[serde(default)]
    pub time_budget_aware: bool,
    #[serde(default = "default_true")]
    pub supports_stellar_steady_hand: bool,
    #[serde(default)]
    pub supports_material_miracle: MaterialMiracleSupport,
    #[serde(default = "default_true")]
    pub macro_reads_good_bonus: bool,
    #[serde(default = "default_true")]
    pub timing_sensitive: bool,
    #[serde(default)]
    pub compute_profile: ComputeProfile,
    #[serde(default)]
    pub memory_profile: MemoryProfile,
    #[serde(default)]
    pub prefers_isolated_process: bool,
}

impl Default for SolverCapabilities {
    fn default() -> Self {
        Self {
            mission_context: false,
            time_budget_aware: false,
            supports_stellar_steady_hand: true,
            supports_material_miracle: MaterialMiracleSupport::Full,
            macro_reads_good_bonus: true,
            timing_sensitive: true,
            compute_profile: ComputeProfile::Standard,
            memory_profile: MemoryProfile::Low,
            prefers_isolated_process: false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionTimingParams {
    pub model_name: String,
    pub buff_sec: f64,
    pub action_sec: f64,
    pub craft_overhead_sec: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolSupplyItem {
    pub item_id: u32,
    pub name_en: String,
    pub name_zh: String,
    pub initial_qty: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolDeliverable {
    pub item_id: u32,
    pub name_en: String,
    pub name_zh: String,
    pub required_qty: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolIngredient {
    pub item_id: u32,
    pub name_en: String,
    pub name_zh: String,
    pub amount: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolMissionRecipeEntry {
    pub role: String,
    pub item_id: u32,
    pub amount_result: u32,
    pub ingredients: Vec<ProtocolIngredient>,
    pub case: ProtocolCase,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolMissionStageSpec {
    pub stage: u8,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub threshold: Option<u32>,
    pub multiplier_pct: u32,
    pub recover_time_sec: u32,
    pub recover_charges: u8,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolMissionSpec {
    pub id: String,
    pub mission_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub planet: String,
    pub patch: String,
    pub category: String,
    pub mission_type: String,
    pub time_limit_sec: u32,
    pub duty_action: String,
    pub total_duty_charges: u8,
    pub supply_items: Vec<ProtocolSupplyItem>,
    pub deliverables: Vec<ProtocolDeliverable>,
    pub recipes: Vec<ProtocolMissionRecipeEntry>,
    pub timing_model: MissionTimingParams,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bronze_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub silver_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gold_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stages: Option<Vec<ProtocolMissionStageSpec>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionContext {
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub mission_episode_idx: usize,
    pub craft_attempt_idx: usize,
    pub recipe_role: String,
    pub recipe_id: u32,
    pub remaining_supply: BTreeMap<u32, u32>,
    pub inventory: BTreeMap<u32, u32>,
    pub remaining_duty_charges: u8,
    pub duty_action: String,
    pub total_duty_charges: u8,
    pub time_limit_sec: u32,
    pub mission_elapsed_sec: f64,
    pub time_remaining_sec: Option<f64>,
    pub completed_crafts: u32,
    pub max_quality_crafts: u32,
    pub deliverables_completed: u32,
    pub deliverables_required: u32,
    pub timing_model: MissionTimingParams,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mission_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current_stage: Option<u8>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current_multiplier_pct: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bronze_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub silver_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gold_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub next_stage_threshold: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stages: Option<Vec<ProtocolMissionStageSpec>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mission_type: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub craft_elapsed_sec: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MissionEndSummaryPayload {
    pub deliverables_completed: u32,
    pub deliverables_required: u32,
    pub attempted_crafts: u32,
    pub completed_crafts: u32,
    pub max_quality_crafts: u32,
    pub cumulative_quality_ratio_sum: f64,
    pub timeout_aborted_crafts: u32,
    pub duty_charges_spent: u8,
    pub duty_charges_wasted: u8,
    pub mission_elapsed_sec: f64,
    pub gcd_overrun_seconds: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mission_score: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rank: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stage_reached: Option<u8>,
}

// ---------------- Case structures (SPEC.md Section 2) ----------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolCase {
    pub id: String,
    pub recipe_id: u32,
    pub name_zh: String,
    pub name_en: String,
    pub patch: String,
    pub expansion: String,
    pub category: String,
    pub highlight_zone: Option<String>,
    pub recipe: ProtocolRecipe,
    pub crafter: ProtocolCrafter,
    pub max_steps: u16,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolRecipe {
    pub job: String,
    pub recipe_level: u16,
    pub class_job_level: u8,
    pub stars: u8,
    pub max_progress: u32,
    pub max_quality: u32,
    pub target_quality: u32,
    pub min_quality: u32,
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
    pub condition_model: String,
    pub condition_probs: BTreeMap<String, f64>,
    pub stellar_steady_hand_charges: u8,
    pub material_miracle_charges: u8,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolCrafter {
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

impl ProtocolRecipe {
    pub fn from_sim(spec: &RecipeSpec) -> Self {
        Self {
            job: spec.job.clone(),
            recipe_level: spec.recipe_level,
            class_job_level: spec.class_job_level,
            stars: spec.stars,
            max_progress: spec.max_progress,
            max_quality: spec.max_quality,
            target_quality: spec.target_quality,
            min_quality: spec.min_quality,
            grade_thresholds: spec.grade_thresholds,
            initial_quality: spec.initial_quality,
            max_durability: spec.max_durability,
            progress_divider: spec.progress_divider,
            quality_divider: spec.quality_divider,
            progress_modifier: spec.progress_modifier,
            quality_modifier: spec.quality_modifier,
            is_expert: spec.is_expert,
            is_collectable: spec.is_collectable,
            is_cosmic: spec.is_cosmic,
            can_hq: spec.can_hq,
            conditions_flag: spec.conditions_flag,
            condition_model: spec.condition_model.protocol_name().to_string(),
            condition_probs: spec.condition_model.to_protocol_probs(),
            stellar_steady_hand_charges: spec.stellar_steady_hand_charges,
            material_miracle_charges: spec.material_miracle_charges,
        }
    }
}

impl ProtocolCrafter {
    pub fn from_sim(spec: &CrafterSpec) -> Self {
        Self {
            profile_name: spec.profile_name.clone(),
            level: spec.level,
            craftsmanship: spec.craftsmanship,
            control: spec.control,
            max_cp: spec.max_cp,
            manipulation: spec.manipulation,
            specialist: spec.specialist,
            splendorous_good_bonus: spec.splendorous_good_bonus,
            base_progress: spec.base_progress,
            base_quality: spec.base_quality,
        }
    }
}

// ---------------- State structures (SPEC.md Section 3.3) ----------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolBuffs {
    pub inner_quiet: u8,
    pub waste_not: u8,
    pub innovation: u8,
    pub veneration: u8,
    pub great_strides: u8,
    pub muscle_memory: u8,
    pub manipulation: u8,
    pub final_appraisal: u8,
    pub combo: String,
    pub expedience: bool,
    pub trained_perfection_available: bool,
    pub trained_perfection_active: bool,
    pub heart_and_soul_available: bool,
    pub heart_and_soul_active: bool,
    pub quick_innovation_available: bool,
    pub careful_observation_charges: u8,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtocolState {
    pub step: u16,
    pub durability: u16,
    pub progress: u32,
    pub quality: u32,
    pub cp: u16,
    pub condition: String,
    pub steady_hand_left: u8,
    pub steady_hand_charges: u8,
    pub material_miracle_left: u8,
    pub material_miracle_charges: u8,
    pub previous_action: Option<String>,
    pub buffs: ProtocolBuffs,
}

impl ProtocolState {
    pub fn from_sim(s: &SimState) -> Self {
        Self {
            step: s.step,
            durability: s.durability,
            progress: s.progress,
            quality: s.quality,
            cp: s.cp,
            condition: s.condition.as_str().to_string(),
            steady_hand_left: s.steady_hand_left,
            steady_hand_charges: s.steady_hand_charges,
            material_miracle_left: s.material_miracle_left,
            material_miracle_charges: s.material_miracle_charges,
            previous_action: s.previous_action.map(|a| a.as_str().to_string()),
            buffs: ProtocolBuffs {
                inner_quiet: s.buffs.inner_quiet,
                waste_not: s.buffs.waste_not,
                innovation: s.buffs.innovation,
                veneration: s.buffs.veneration,
                great_strides: s.buffs.great_strides,
                muscle_memory: s.buffs.muscle_memory,
                manipulation: s.buffs.manipulation,
                final_appraisal: s.buffs.final_appraisal,
                combo: s.buffs.combo.as_str().to_string(),
                expedience: s.buffs.expedience,
                trained_perfection_available: s.buffs.trained_perfection_available,
                trained_perfection_active: s.buffs.trained_perfection_active,
                heart_and_soul_available: s.buffs.heart_and_soul_available,
                heart_and_soul_active: s.buffs.heart_and_soul_active,
                quick_innovation_available: s.buffs.quick_innovation_available,
                careful_observation_charges: s.buffs.careful_observation_charges,
            },
        }
    }
}

// ---------------- Requests (Runner -> Adapter) ----------------

#[derive(Debug, Clone, Serialize)]
pub struct HelloReq {
    pub op: &'static str,
    pub protocol_version: u32,
    pub threads: usize,
    pub budget_ms: u64,
    pub max_sims: Option<u64>,
    pub seed: u64,
    pub solver_args: Value,
}

#[derive(Debug, Clone, Serialize)]
pub struct SolveMacroReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub case: &'a ProtocolCase,
    pub budget_ms: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct MissionStartReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub mission_episode_id: &'a str,
    pub mission_id: &'a str,
    pub mission_unit_id: u32,
    pub mission_spec: &'a ProtocolMissionSpec,
    pub mission_seed: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct MissionEndReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub mission_episode_id: &'a str,
    pub mission_id: &'a str,
    pub outcome: &'a str,
    pub summary: &'a MissionEndSummaryPayload,
}

#[derive(Debug, Clone, Serialize)]
pub struct EpisodeStartReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub episode_id: &'a str,
    pub case: &'a ProtocolCase,
    pub episode_seed: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mission_context: Option<&'a MissionContext>,
}

#[derive(Debug, Clone, Serialize)]
pub struct StepReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub episode_id: &'a str,
    pub budget_ms: u64,
    pub state: ProtocolState,
    pub legal_actions: Vec<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mission_context: Option<&'a MissionContext>,
}

impl<'a> StepReq<'a> {
    pub fn new(
        req_id: u64,
        episode_id: &'a str,
        budget_ms: u64,
        state: &SimState,
        legal: &[Action],
    ) -> Self {
        Self::new_with_mission_context(req_id, episode_id, budget_ms, state, legal, None)
    }

    pub fn new_with_mission_context(
        req_id: u64,
        episode_id: &'a str,
        budget_ms: u64,
        state: &SimState,
        legal: &[Action],
        mission_context: Option<&'a MissionContext>,
    ) -> Self {
        Self {
            op: "step",
            req_id,
            episode_id,
            budget_ms,
            state: ProtocolState::from_sim(state),
            legal_actions: legal.iter().map(|a| a.as_str()).collect(),
            mission_context,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct EpisodeEndReq<'a> {
    pub op: &'static str,
    pub req_id: u64,
    pub episode_id: &'a str,
    pub outcome: &'a str,
    pub final_progress: u32,
    pub final_quality: u32,
}

#[derive(Debug, Clone, Serialize)]
pub struct ShutdownReq {
    pub op: &'static str,
}

// ---------------- Responses (Adapter -> Runner) ----------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SolverMode {
    Macro,
    Step,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HelloResp {
    pub ok: bool,
    #[serde(default)]
    pub solver_id: String,
    #[serde(default)]
    pub solver_name: String,
    pub mode: SolverMode,
    #[serde(default = "default_device")]
    pub device: String,
    #[serde(default)]
    pub supported_actions: Vec<String>,
    #[serde(default)]
    pub version: String,
    #[serde(default)]
    pub capabilities: SolverCapabilities,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionStartResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default = "default_true")]
    pub supported: bool,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MissionEndResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default)]
    pub error: Option<String>,
}

fn default_device() -> String {
    "cpu".to_string()
}

#[derive(Debug, Clone, Deserialize)]
pub struct SolveMacroResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default = "default_true")]
    pub supported: bool,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub actions: Vec<String>,
    #[serde(default)]
    pub solve_wall_ms: Option<f64>,
    #[serde(default)]
    pub iterations: Option<u64>,
    #[serde(default)]
    pub truncated: Option<bool>,
    #[serde(default)]
    pub timed_out: Option<bool>,
    #[serde(default)]
    pub notes: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct EpisodeStartResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default = "default_true")]
    pub supported: bool,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub prepare_wall_ms: Option<f64>,
    #[serde(default)]
    pub notes: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct StepResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default)]
    pub action: Option<String>,
    #[serde(default)]
    pub solve_wall_us: Option<u64>,
    #[serde(default)]
    pub iterations: Option<u64>,
    #[serde(default)]
    pub timed_out: Option<bool>,
    #[serde(default)]
    pub truncated: Option<bool>,
    #[serde(default)]
    pub solver_status: Option<String>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub notes: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct EpisodeEndResp {
    #[serde(default)]
    pub req_id: Option<u64>,
    pub ok: bool,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ShutdownResp {
    pub ok: bool,
}

fn default_true() -> bool {
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hello_resp_omitting_capabilities_uses_conservative_defaults() {
        let raw = r#"{"ok":true,"solver_id":"legacy","mode":"step"}"#;
        let resp: HelloResp = serde_json::from_str(raw).expect("deserialize legacy hello");
        assert!(resp.ok);
        assert_eq!(resp.capabilities, SolverCapabilities::default());
        assert!(resp.capabilities.timing_sensitive);
        assert_eq!(resp.capabilities.compute_profile, ComputeProfile::Standard);
        assert_eq!(resp.capabilities.memory_profile, MemoryProfile::Low);
        assert!(!resp.capabilities.prefers_isolated_process);
        assert!(resp.capabilities.supports_stellar_steady_hand);
        assert_eq!(
            resp.capabilities.supports_material_miracle,
            MaterialMiracleSupport::Full
        );
        assert!(resp.capabilities.macro_reads_good_bonus);
    }

    #[test]
    fn hello_resp_with_legacy_5_capability_fields_fills_new_defaults() {
        let raw = r#"{
            "ok": true,
            "solver_id": "v1-adapter",
            "mode": "macro",
            "capabilities": {
                "mission_context": false,
                "time_budget_aware": false,
                "supports_stellar_steady_hand": false,
                "supports_material_miracle": "none",
                "macro_reads_good_bonus": false
            }
        }"#;
        let resp: HelloResp = serde_json::from_str(raw).expect("deserialize v1 hello");
        assert!(!resp.capabilities.supports_stellar_steady_hand);
        assert_eq!(
            resp.capabilities.supports_material_miracle,
            MaterialMiracleSupport::None
        );
        assert!(!resp.capabilities.macro_reads_good_bonus);
        // Conservative defaults for omitted scheduling profile fields:
        assert!(resp.capabilities.timing_sensitive);
        assert_eq!(resp.capabilities.compute_profile, ComputeProfile::Standard);
        assert_eq!(resp.capabilities.memory_profile, MemoryProfile::Low);
        assert!(!resp.capabilities.prefers_isolated_process);
    }

    #[test]
    fn hello_resp_with_all_9_capability_fields_roundtrips() {
        let raw = r#"{
            "ok": true,
            "solver_id": "full-adapter",
            "mode": "step",
            "capabilities": {
                "mission_context": true,
                "time_budget_aware": true,
                "supports_stellar_steady_hand": true,
                "supports_material_miracle": "bool_only",
                "macro_reads_good_bonus": false,
                "timing_sensitive": false,
                "compute_profile": "heavy_simd",
                "memory_profile": "high",
                "prefers_isolated_process": true
            }
        }"#;
        let resp: HelloResp = serde_json::from_str(raw).expect("deserialize full hello");
        assert!(resp.capabilities.mission_context);
        assert!(resp.capabilities.time_budget_aware);
        assert!(resp.capabilities.supports_stellar_steady_hand);
        assert_eq!(
            resp.capabilities.supports_material_miracle,
            MaterialMiracleSupport::BoolOnly
        );
        assert!(!resp.capabilities.macro_reads_good_bonus);
        assert!(!resp.capabilities.timing_sensitive);
        assert_eq!(resp.capabilities.compute_profile, ComputeProfile::HeavySimd);
        assert_eq!(resp.capabilities.memory_profile, MemoryProfile::High);
        assert!(resp.capabilities.prefers_isolated_process);

        let serialized = serde_json::to_string(&resp).expect("serialize full hello");
        let reparsed: HelloResp = serde_json::from_str(&serialized).expect("roundtrip hello");
        assert_eq!(reparsed.capabilities, resp.capabilities);
    }

    #[test]
    fn compute_profile_enum_serde_variants() {
        for (raw, expected) in [
            (r#""heavy_simd""#, ComputeProfile::HeavySimd),
            (r#""heap_managed""#, ComputeProfile::HeapManaged),
            (r#""memory_heavy""#, ComputeProfile::MemoryHeavy),
            (r#""standard""#, ComputeProfile::Standard),
        ] {
            let parsed: ComputeProfile = serde_json::from_str(raw).expect("parse compute_profile");
            assert_eq!(parsed, expected);
            assert_eq!(serde_json::to_string(&parsed).unwrap(), raw);
        }
        assert!(serde_json::from_str::<ComputeProfile>(r#""unknown""#).is_err());
    }
}
