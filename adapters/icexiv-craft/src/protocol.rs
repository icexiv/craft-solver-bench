use std::collections::HashMap;
use std::fmt;

use craft_sim::{CraftCondition, ExpertAction, ExpertCombo};
use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use serde_json::Value;

use crate::mission_planner::{
    MissionContextInput, MissionDeliverableInput, MissionIngredientInput, MissionStageSpecInput,
    MissionSupplyInput, MissionTimingInput, SolverCapabilitiesOutput, StepMissionContextInput,
};

#[derive(Debug, Clone, PartialEq)]
pub enum ReqId {
    U64(u64),
    I64(i64),
    Str(String),
    Null,
    Other(Value),
}

impl ReqId {
    pub fn from_value(v: Value) -> Self {
        match v {
            Value::Null => Self::Null,
            Value::String(s) => Self::Str(s),
            Value::Number(ref n) => {
                if let Some(u) = n.as_u64() {
                    Self::U64(u)
                } else if let Some(i) = n.as_i64() {
                    Self::I64(i)
                } else {
                    Self::Other(v)
                }
            }
            other => Self::Other(other),
        }
    }
}

impl Serialize for ReqId {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::U64(n) => serializer.serialize_u64(*n),
            Self::I64(n) => serializer.serialize_i64(*n),
            Self::Str(s) => serializer.serialize_str(s),
            Self::Null => serializer.serialize_unit(),
            Self::Other(v) => v.serialize(serializer),
        }
    }
}

impl<'de> Deserialize<'de> for ReqId {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ReqIdVisitor;

        impl<'de> de::Visitor<'de> for ReqIdVisitor {
            type Value = ReqId;

            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a JSON req_id value")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<ReqId, E> {
                Ok(ReqId::U64(v))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<ReqId, E> {
                if v >= 0 {
                    Ok(ReqId::U64(v as u64))
                } else {
                    Ok(ReqId::I64(v))
                }
            }

            fn visit_f64<E: de::Error>(self, v: f64) -> Result<ReqId, E> {
                Ok(serde_json::Number::from_f64(v)
                    .map(|n| ReqId::Other(Value::Number(n)))
                    .unwrap_or(ReqId::Null))
            }

            fn visit_bool<E: de::Error>(self, v: bool) -> Result<ReqId, E> {
                Ok(ReqId::Other(Value::Bool(v)))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<ReqId, E> {
                Ok(ReqId::Str(v.to_owned()))
            }

            fn visit_string<E: de::Error>(self, v: String) -> Result<ReqId, E> {
                Ok(ReqId::Str(v))
            }

            fn visit_unit<E: de::Error>(self) -> Result<ReqId, E> {
                Ok(ReqId::Null)
            }

            fn visit_none<E: de::Error>(self) -> Result<ReqId, E> {
                Ok(ReqId::Null)
            }

            fn visit_seq<A: de::SeqAccess<'de>>(self, seq: A) -> Result<ReqId, A::Error> {
                let v = Value::deserialize(de::value::SeqAccessDeserializer::new(seq))?;
                Ok(ReqId::Other(v))
            }

            fn visit_map<A: de::MapAccess<'de>>(self, map: A) -> Result<ReqId, A::Error> {
                let v = Value::deserialize(de::value::MapAccessDeserializer::new(map))?;
                Ok(ReqId::Other(v))
            }
        }

        deserializer.deserialize_any(ReqIdVisitor)
    }
}

#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum IncomingMessage {
    Hello(HelloRequest),
    MissionStart(Box<MissionStartRequest>),
    MissionEnd(MissionEndRequest),
    EpisodeStart(Box<EpisodeStartRequest>),
    Step(StepRequest),
    EpisodeEnd(EpisodeEndRequest),
    Shutdown(ShutdownRequest),
}

#[derive(Debug, Deserialize)]
pub struct HelloRequest {
    #[serde(default)]
    pub req_id: Option<ReqId>,
    #[serde(default = "default_protocol_version")]
    pub protocol_version: u32,
    #[serde(default)]
    pub threads: Option<usize>,
    #[serde(default)]
    pub budget_ms: Option<u64>,
    #[serde(default)]
    pub max_sims: Option<u32>,
    #[serde(default)]
    pub seed: Option<u64>,
    #[serde(default)]
    pub solver_args: HashMap<String, Value>,
}

const fn default_protocol_version() -> u32 {
    1
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct MissionRecipeEntryInput {
    pub role: String,
    #[serde(default)]
    pub item_id: u32,
    #[serde(default)]
    pub amount_result: u32,
    #[serde(default)]
    pub ingredients: Vec<MissionIngredientInput>,
    pub case: CaseSpec,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct MissionSpecInput {
    pub id: String,
    pub mission_id: u32,
    #[serde(default)]
    pub name_zh: String,
    #[serde(default)]
    pub name_en: String,
    #[serde(default)]
    pub planet: String,
    #[serde(default)]
    pub patch: String,
    #[serde(default)]
    pub category: String,
    pub mission_type: String,
    #[serde(default)]
    pub time_limit_sec: u32,
    pub duty_action: String,
    #[serde(default)]
    pub total_duty_charges: u8,
    #[serde(default)]
    pub supply_items: Vec<MissionSupplyInput>,
    #[serde(default)]
    pub deliverables: Vec<MissionDeliverableInput>,
    #[serde(default)]
    pub recipes: Vec<MissionRecipeEntryInput>,
    #[serde(default)]
    pub timing_model: MissionTimingInput,
    #[serde(default)]
    pub bronze_score: Option<u32>,
    #[serde(default)]
    pub silver_score: Option<u32>,
    #[serde(default)]
    pub gold_score: Option<u32>,
    #[serde(default)]
    pub stages: Option<Vec<MissionStageSpecInput>>,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct MissionStartRequest {
    pub req_id: ReqId,
    pub mission_episode_id: String,
    pub mission_id: String,
    pub mission_unit_id: u32,
    pub mission_spec: MissionSpecInput,
    #[serde(default)]
    pub mission_seed: Option<u64>,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct MissionEndRequest {
    pub req_id: ReqId,
    pub mission_episode_id: String,
    pub mission_id: String,
    #[serde(default)]
    pub outcome: Option<String>,
    #[serde(default)]
    pub summary: Option<Value>,
}

#[derive(Debug, Deserialize)]
pub struct EpisodeStartRequest {
    pub req_id: ReqId,
    pub episode_id: String,
    pub case: CaseSpec,
    #[serde(default)]
    pub episode_seed: Option<u64>,
    #[serde(default)]
    pub mission_context: Option<MissionContextInput>,
}

#[derive(Debug, Deserialize)]
pub struct StepRequest {
    pub req_id: ReqId,
    pub episode_id: String,
    #[serde(default)]
    pub budget_ms: Option<u64>,
    #[serde(default)]
    pub max_sims: Option<u32>,
    pub state: StepStateInput,
    #[serde(default)]
    pub legal_actions: Vec<String>,
    #[serde(default)]
    pub mission_context: Option<StepMissionContextInput>,
}

#[derive(Debug, Deserialize)]
pub struct EpisodeEndRequest {
    pub req_id: ReqId,
    pub episode_id: String,
    #[serde(default)]
    pub outcome: Option<String>,
    #[serde(default)]
    pub final_progress: Option<u32>,
    #[serde(default)]
    pub final_quality: Option<u32>,
}

#[derive(Debug, Deserialize)]
pub struct ShutdownRequest {
    #[serde(default)]
    pub req_id: Option<ReqId>,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct CaseSpec {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub recipe_id: Option<u32>,
    #[serde(default)]
    pub name_zh: Option<String>,
    #[serde(default)]
    pub name_en: Option<String>,
    #[serde(default)]
    pub patch: Option<String>,
    #[serde(default)]
    pub expansion: Option<String>,
    #[serde(default)]
    pub category: Option<String>,
    pub recipe: RecipeInput,
    pub crafter: CrafterInput,
    #[serde(default)]
    pub max_steps: Option<u16>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DutyActionInput {
    #[serde(default)]
    pub action_id: u32,
    #[serde(default)]
    pub name_en: Option<String>,
    #[serde(default)]
    pub charges: u8,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
pub enum GradeThresholdsInput {
    Array(Vec<u32>),
    Object {
        #[serde(default)]
        quality_tiers: Option<Vec<u32>>,
        #[serde(default)]
        min_quality: Option<u32>,
        #[serde(default)]
        target_quality: Option<u32>,
    },
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct RecipeInput {
    #[serde(default)]
    pub job: Option<String>,
    #[serde(default, alias = "rlvl")]
    pub recipe_level: u16,
    #[serde(default)]
    pub class_job_level: u8,
    #[serde(default)]
    pub stars: u8,
    #[serde(alias = "difficulty")]
    pub max_progress: u32,
    #[serde(default)]
    pub max_quality: u32,
    #[serde(default)]
    pub target_quality: Option<u32>,
    #[serde(default)]
    pub min_quality: Option<u32>,
    #[serde(default)]
    pub required_quality: Option<u32>,
    #[serde(default)]
    pub grade_thresholds: Option<GradeThresholdsInput>,
    #[serde(default)]
    pub initial_quality: u32,
    #[serde(alias = "durability")]
    pub max_durability: u16,
    #[serde(default = "default_divider")]
    pub progress_divider: u32,
    #[serde(default = "default_divider")]
    pub quality_divider: u32,
    #[serde(default = "default_modifier")]
    pub progress_modifier: u32,
    #[serde(default = "default_modifier")]
    pub quality_modifier: u32,
    #[serde(default)]
    pub required_craftsmanship: u16,
    #[serde(default)]
    pub is_expert: bool,
    #[serde(default, alias = "always_collectable")]
    pub is_collectable: bool,
    #[serde(default)]
    pub is_cosmic: bool,
    #[serde(default)]
    pub can_hq: Option<bool>,
    #[serde(default)]
    pub conditions_flag: Option<u16>,
    #[serde(default, alias = "condition_transition_model")]
    pub condition_model: Option<String>,
    #[serde(default)]
    pub condition_probs: HashMap<String, f32>,
    #[serde(default)]
    pub stellar_steady_hand_charges: u8,
    #[serde(default)]
    pub material_miracle_charges: u8,
    #[serde(default)]
    pub duty_actions: Vec<DutyActionInput>,
}

const fn default_divider() -> u32 {
    100
}

const fn default_modifier() -> u32 {
    100
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct CrafterInput {
    #[serde(default)]
    pub profile_name: Option<String>,
    pub level: u8,
    pub craftsmanship: u16,
    pub control: u16,
    #[serde(alias = "cp")]
    pub max_cp: u16,
    #[serde(default)]
    pub manipulation: Option<bool>,
    #[serde(default)]
    pub specialist: bool,
    #[serde(default)]
    pub splendorous_good_bonus: bool,
    #[serde(default)]
    pub base_progress: Option<u32>,
    #[serde(default)]
    pub base_quality: Option<u32>,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct StepStateInput {
    pub step: u16,
    pub durability: u16,
    pub progress: u32,
    pub quality: u32,
    pub cp: u16,
    pub condition: String,
    #[serde(default)]
    pub steady_hand_left: u8,
    #[serde(default)]
    pub steady_hand_charges: u8,
    #[serde(default)]
    pub material_miracle_left: u8,
    #[serde(default)]
    pub material_miracle_charges: u8,
    #[serde(default)]
    pub previous_action: Option<String>,
    #[serde(default)]
    pub buffs: StepBuffsInput,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Default, Deserialize)]
pub struct StepBuffsInput {
    #[serde(default)]
    pub inner_quiet: u8,
    #[serde(default)]
    pub waste_not: u8,
    #[serde(default)]
    pub innovation: u8,
    #[serde(default)]
    pub veneration: u8,
    #[serde(default)]
    pub great_strides: u8,
    #[serde(default)]
    pub muscle_memory: u8,
    #[serde(default)]
    pub manipulation: u8,
    #[serde(default)]
    pub final_appraisal: u8,
    #[serde(default)]
    pub combo: Option<String>,
    #[serde(default)]
    pub expedience: bool,
    #[serde(default)]
    pub trained_perfection_available: bool,
    #[serde(default)]
    pub trained_perfection_active: bool,
    #[serde(default)]
    pub heart_and_soul_available: bool,
    #[serde(default)]
    pub heart_and_soul_active: bool,
    #[serde(default)]
    pub quick_innovation_available: bool,
    #[serde(default)]
    pub careful_observation_charges: u8,
}

#[derive(Debug, Serialize)]
pub struct HelloResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<ReqId>,
    pub ok: bool,
    pub solver_id: String,
    pub solver_name: String,
    pub mode: &'static str,
    pub device: &'static str,
    pub supported_actions: Vec<&'static str>,
    pub version: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub capabilities: Option<SolverCapabilitiesOutput>,
}

#[derive(Debug, Serialize)]
pub struct MissionStartResponse {
    pub req_id: ReqId,
    pub ok: bool,
    pub supported: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prepare_wall_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct EpisodeStartResponse {
    pub req_id: ReqId,
    pub ok: bool,
    pub supported: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prepare_wall_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct StepResponse {
    pub req_id: ReqId,
    pub ok: bool,
    pub action: String,
    pub solve_wall_us: u64,
    pub iterations: u64,
}

#[derive(Debug, Serialize)]
pub struct SimpleOkResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<ReqId>,
    pub ok: bool,
}

#[derive(Debug, Serialize)]
pub struct ErrorResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<ReqId>,
    pub ok: bool,
    pub error: String,
}

fn normalize_token(raw: &str) -> String {
    raw.chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .map(|c| c.to_ascii_lowercase())
        .collect()
}

pub fn parse_condition(raw: &str) -> Option<CraftCondition> {
    match raw {
        "Normal" => return Some(CraftCondition::Normal),
        "Good" => return Some(CraftCondition::Good),
        "Excellent" => return Some(CraftCondition::Excellent),
        "Poor" => return Some(CraftCondition::Poor),
        "Centered" => return Some(CraftCondition::Centered),
        "Sturdy" => return Some(CraftCondition::Sturdy),
        "Pliant" => return Some(CraftCondition::Pliant),
        "Malleable" => return Some(CraftCondition::Malleable),
        "Primed" => return Some(CraftCondition::Primed),
        "GoodOmen" => return Some(CraftCondition::GoodOmen),
        "Robust" => return Some(CraftCondition::Robust),
        _ => {}
    }
    match normalize_token(raw).as_str() {
        "normal" => Some(CraftCondition::Normal),
        "good" => Some(CraftCondition::Good),
        "excellent" => Some(CraftCondition::Excellent),
        "poor" => Some(CraftCondition::Poor),
        "centered" => Some(CraftCondition::Centered),
        "sturdy" => Some(CraftCondition::Sturdy),
        "pliant" => Some(CraftCondition::Pliant),
        "malleable" => Some(CraftCondition::Malleable),
        "primed" => Some(CraftCondition::Primed),
        "goodomen" => Some(CraftCondition::GoodOmen),
        "robust" => Some(CraftCondition::Robust),
        _ => None,
    }
}

pub fn parse_combo(raw: Option<&str>, previous_action: Option<&str>) -> ExpertCombo {
    if let Some(c) = raw {
        match c {
            "" | "None" => return ExpertCombo::None,
            "BasicTouch" => return ExpertCombo::BasicTouch,
            "StandardTouch" | "Observe" => return ExpertCombo::StandardTouch,
            _ => {}
        }
        return match normalize_token(c).as_str() {
            "basictouch" => ExpertCombo::BasicTouch,
            "standardtouch" | "observe" | "observed" => ExpertCombo::StandardTouch,
            _ => ExpertCombo::None,
        };
    }
    if let Some(prev) = previous_action {
        return match parse_action_name(prev) {
            Some(ExpertAction::BasicTouch) => ExpertCombo::BasicTouch,
            Some(ExpertAction::Observe) => ExpertCombo::StandardTouch,
            _ => ExpertCombo::None,
        };
    }
    ExpertCombo::None
}

pub fn parse_action_name(raw: &str) -> Option<ExpertAction> {
    match raw {
        "MuscleMemory" => return Some(ExpertAction::MuscleMemory),
        "Reflect" => return Some(ExpertAction::Reflect),
        "BasicSynthesis" => return Some(ExpertAction::BasicSynthesis),
        "CarefulSynthesis" => return Some(ExpertAction::CarefulSynthesis),
        "Groundwork" => return Some(ExpertAction::Groundwork),
        "RapidSynthesis" => return Some(ExpertAction::RapidSynthesis),
        "IntensiveSynthesis" => return Some(ExpertAction::IntensiveSynthesis),
        "PrudentSynthesis" => return Some(ExpertAction::PrudentSynthesis),
        "BasicTouch" => return Some(ExpertAction::BasicTouch),
        "StandardTouch" => return Some(ExpertAction::StandardTouch),
        "AdvancedTouch" => return Some(ExpertAction::AdvancedTouch),
        "PrudentTouch" => return Some(ExpertAction::PrudentTouch),
        "PreparatoryTouch" => return Some(ExpertAction::PreparatoryTouch),
        "HastyTouch" => return Some(ExpertAction::HastyTouch),
        "DaringTouch" => return Some(ExpertAction::DaringTouch),
        "PreciseTouch" => return Some(ExpertAction::PreciseTouch),
        "RefinedTouch" => return Some(ExpertAction::RefinedTouch),
        "ByregotsBlessing" => return Some(ExpertAction::ByregotsBlessing),
        "TrainedFinesse" => return Some(ExpertAction::TrainedFinesse),
        "DelicateSynthesis" => return Some(ExpertAction::DelicateSynthesis),
        "Veneration" => return Some(ExpertAction::Veneration),
        "Innovation" => return Some(ExpertAction::Innovation),
        "GreatStrides" => return Some(ExpertAction::GreatStrides),
        "Manipulation" => return Some(ExpertAction::Manipulation),
        "WasteNot" => return Some(ExpertAction::WasteNot),
        "WasteNot2" => return Some(ExpertAction::WasteNot2),
        "MasterMend" => return Some(ExpertAction::MasterMend),
        "ImmaculateMend" => return Some(ExpertAction::ImmaculateMend),
        "Observe" => return Some(ExpertAction::Observe),
        "TricksOfTheTrade" => return Some(ExpertAction::TricksOfTheTrade),
        "HeartAndSoul" => return Some(ExpertAction::HeartAndSoul),
        "CarefulObservation" => return Some(ExpertAction::CarefulObservation),
        "TrainedPerfection" => return Some(ExpertAction::TrainedPerfection),
        "QuickInnovation" => return Some(ExpertAction::QuickInnovation),
        "StellarSteadyHand" => return Some(ExpertAction::StellarSteadyHand),
        "FinalAppraisal" => return Some(ExpertAction::FinalAppraisal),
        "TrainedEye" => return Some(ExpertAction::TrainedEye),
        "MaterialMiracle" => return Some(ExpertAction::MaterialMiracle),
        _ => {}
    }
    match normalize_token(raw).as_str() {
        "musclememory" => Some(ExpertAction::MuscleMemory),
        "reflect" => Some(ExpertAction::Reflect),
        "basicsynthesis" | "basicsynthesis2" => Some(ExpertAction::BasicSynthesis),
        "carefulsynthesis" | "carefulsynthesis2" => Some(ExpertAction::CarefulSynthesis),
        "groundwork" | "groundwork2" => Some(ExpertAction::Groundwork),
        "rapidsynthesis" | "rapidsynthesis2" => Some(ExpertAction::RapidSynthesis),
        "intensivesynthesis" => Some(ExpertAction::IntensiveSynthesis),
        "prudentsynthesis" => Some(ExpertAction::PrudentSynthesis),
        "basictouch" => Some(ExpertAction::BasicTouch),
        "standardtouch" => Some(ExpertAction::StandardTouch),
        "advancedtouch" => Some(ExpertAction::AdvancedTouch),
        "prudenttouch" => Some(ExpertAction::PrudentTouch),
        "preparatorytouch" => Some(ExpertAction::PreparatoryTouch),
        "hastytouch" => Some(ExpertAction::HastyTouch),
        "daringtouch" => Some(ExpertAction::DaringTouch),
        "precisetouch" => Some(ExpertAction::PreciseTouch),
        "refinedtouch" => Some(ExpertAction::RefinedTouch),
        "byregotsblessing" => Some(ExpertAction::ByregotsBlessing),
        "trainedfinesse" => Some(ExpertAction::TrainedFinesse),
        "delicatesynthesis" => Some(ExpertAction::DelicateSynthesis),
        "veneration" => Some(ExpertAction::Veneration),
        "innovation" => Some(ExpertAction::Innovation),
        "greatstrides" => Some(ExpertAction::GreatStrides),
        "manipulation" => Some(ExpertAction::Manipulation),
        "wastenot" => Some(ExpertAction::WasteNot),
        "wastenot2" | "wastenotii" => Some(ExpertAction::WasteNot2),
        "mastermend" | "mastersmend" => Some(ExpertAction::MasterMend),
        "immaculatemend" => Some(ExpertAction::ImmaculateMend),
        "observe" => Some(ExpertAction::Observe),
        "tricksofthetrade" => Some(ExpertAction::TricksOfTheTrade),
        "heartandsoul" => Some(ExpertAction::HeartAndSoul),
        "carefulobservation" => Some(ExpertAction::CarefulObservation),
        "trainedperfection" => Some(ExpertAction::TrainedPerfection),
        "quickinnovation" => Some(ExpertAction::QuickInnovation),
        "stellarsteadyhand" => Some(ExpertAction::StellarSteadyHand),
        "finalappraisal" => Some(ExpertAction::FinalAppraisal),
        "trainedeye" => Some(ExpertAction::TrainedEye),
        "materialmiracle" => Some(ExpertAction::MaterialMiracle),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use craft_rl::action_canonical_name;
    use craft_sim::EXPERT_ACTION_COUNT;

    #[test]
    fn roundtrips_all_38_canonical_actions() {
        assert_eq!(ExpertAction::ALL.len(), 38);
        assert_eq!(EXPERT_ACTION_COUNT, 38);
        for &act in ExpertAction::ALL {
            let name = action_canonical_name(act);
            assert_eq!(
                parse_action_name(name),
                Some(act),
                "failed roundtrip for {name}"
            );
        }
        assert_eq!(
            parse_action_name("FinalAppraisal"),
            Some(ExpertAction::FinalAppraisal)
        );
        assert_eq!(
            parse_action_name("TrainedEye"),
            Some(ExpertAction::TrainedEye)
        );
        assert_eq!(
            parse_action_name("MaterialMiracle"),
            Some(ExpertAction::MaterialMiracle)
        );
    }

    #[test]
    fn deserializes_internally_tagged_episode_start_with_string_u32_maps() {
        let raw = r#"{
            "op": "episode_start",
            "req_id": 2,
            "episode_id": "ep_0",
            "case": {
                "id": "r36205",
                "recipe": {
                    "recipe_level": 740,
                    "class_job_level": 100,
                    "max_progress": 4700,
                    "max_quality": 14900,
                    "max_durability": 60,
                    "progress_divider": 170,
                    "quality_divider": 150,
                    "progress_modifier": 100,
                    "quality_modifier": 100
                },
                "crafter": {
                    "level": 100,
                    "craftsmanship": 5425,
                    "control": 5195,
                    "max_cp": 747
                }
            },
            "mission_context": {
                "mission_id": "dt_7_21_sinus_u31_chain_mm1",
                "mission_unit_id": 31,
                "mission_episode_idx": 0,
                "craft_attempt_idx": 0,
                "recipe_role": "intermediate",
                "recipe_id": 36205,
                "remaining_supply": {"48233": 2},
                "inventory": {"48234": 1},
                "remaining_duty_charges": 1,
                "duty_action": "material_miracle",
                "total_duty_charges": 1,
                "time_limit_sec": 420,
                "mission_elapsed_sec": 5.0,
                "completed_crafts": 0,
                "max_quality_crafts": 0,
                "deliverables_completed": 0,
                "deliverables_required": 1
            }
        }"#;
        let msg: IncomingMessage =
            serde_json::from_str(raw).expect("internally tagged episode_start should parse");
        match msg {
            IncomingMessage::EpisodeStart(req) => {
                assert_eq!(req.req_id, ReqId::U64(2));
                let mc = req.mission_context.expect("mission_context present");
                assert_eq!(mc.remaining_supply.get(&48233), Some(&2));
                assert_eq!(mc.inventory.get(&48234), Some(&1));
            }
            other => panic!("unexpected message: {other:?}"),
        }
    }

    #[test]
    fn deserializes_step_request_ignoring_supply_and_inventory_maps() {
        let raw = r#"{
            "op": "step",
            "req_id": 42,
            "episode_id": "ep_0",
            "state": {
                "step": 2,
                "durability": 50,
                "progress": 900,
                "quality": 0,
                "cp": 700,
                "condition": "Normal"
            },
            "legal_actions": ["BasicSynthesis", "BasicTouch"],
            "mission_context": {
                "mission_id": "dt_7_21_sinus_u31_chain_mm1",
                "remaining_supply": {"48233": 2},
                "inventory": {"48234": 1},
                "remaining_duty_charges": 1,
                "duty_action": "material_miracle",
                "mission_elapsed_sec": 8.2,
                "time_remaining_sec": 411.8,
                "timing_model": {"model_name": "standard_live", "buff_sec": 2.2, "action_sec": 3.2, "craft_overhead_sec": 5.0}
            }
        }"#;
        let msg: IncomingMessage = serde_json::from_str(raw).expect("step should parse");
        match msg {
            IncomingMessage::Step(req) => {
                assert_eq!(req.req_id, ReqId::U64(42));
                let mc = req.mission_context.expect("step mission_context present");
                assert_eq!(mc.remaining_duty_charges, 1);
                assert_eq!(
                    mc.duty_action,
                    Some(craft_session::CosmicDutyActionKind::MaterialMiracle)
                );
                assert!((mc.mission_elapsed_sec - 8.2).abs() < 1e-9);
                assert_eq!(mc.time_remaining_sec, Some(411.8));
            }
            other => panic!("unexpected message: {other:?}"),
        }
    }
}
