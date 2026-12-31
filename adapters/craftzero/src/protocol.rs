use std::collections::HashMap;

use craftzero_core::{
    ALL_ACTIONS, Action, ComboState, Condition, CrafterStats, NUM_CONDITIONS, RULES_VERSION,
    RecipeSpec, SimContext, SimState, recipe::default_condition_probs,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;

// ---------------------------------------------------------------------------
// Incoming NDJSON v1 requests (protocol/SPEC.md)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Request {
    Hello(HelloRequest),
    EpisodeStart(Box<EpisodeStartRequest>),
    Step(StepRequest),
    EpisodeEnd(EpisodeEndRequest),
    Shutdown(ShutdownRequest),
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct HelloRequest {
    #[serde(default)]
    pub req_id: Option<u64>,
    #[serde(default = "default_protocol_version")]
    pub protocol_version: u32,
    #[serde(default)]
    pub threads: Option<usize>,
    #[serde(default)]
    pub budget_ms: Option<u64>,
    #[serde(default)]
    pub max_sims: Option<usize>,
    #[serde(default)]
    pub seed: Option<u64>,
    #[serde(default)]
    pub solver_args: Value,
}

#[derive(Debug, Clone, Deserialize)]
pub struct EpisodeStartRequest {
    pub req_id: u64,
    pub episode_id: String,
    pub case: CasePayload,
    #[serde(default)]
    pub episode_seed: Option<u64>,
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct StepRequest {
    pub req_id: u64,
    pub episode_id: String,
    #[serde(default)]
    pub budget_ms: Option<u64>,
    pub state: StepStatePayload,
    #[serde(default)]
    pub legal_actions: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct EpisodeEndRequest {
    pub req_id: u64,
    pub episode_id: String,
    #[serde(default)]
    pub outcome: Option<String>,
    #[serde(default)]
    pub final_progress: Option<i32>,
    #[serde(default)]
    pub final_quality: Option<i32>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ShutdownRequest {
    #[serde(default)]
    pub req_id: Option<u64>,
}

// ---------------------------------------------------------------------------
// Case / Recipe / Crafter / State payloads
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct CasePayload {
    #[serde(default)]
    pub id: Option<String>,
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
    #[serde(default)]
    pub highlight_zone: Option<String>,
    pub recipe: RecipePayload,
    pub crafter: CrafterPayload,
    #[serde(default)]
    pub max_steps: Option<i32>,
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct RecipePayload {
    #[serde(default)]
    pub job: Option<String>,
    #[serde(alias = "rlvl")]
    pub recipe_level: i32,
    #[serde(alias = "job_level", default = "default_class_job_level")]
    pub class_job_level: i32,
    #[serde(default)]
    pub stars: i32,
    #[serde(alias = "progress", alias = "difficulty")]
    pub max_progress: i32,
    #[serde(alias = "quality")]
    pub max_quality: i32,
    #[serde(default)]
    pub target_quality: Option<i32>,
    #[serde(default)]
    pub min_quality: Option<i32>,
    #[serde(default)]
    pub grade_thresholds: Option<Value>,
    #[serde(alias = "starting_quality", default)]
    pub initial_quality: i32,
    #[serde(alias = "durability")]
    pub max_durability: i32,
    pub progress_divider: i32,
    pub quality_divider: i32,
    #[serde(default = "default_modifier")]
    pub progress_modifier: i32,
    #[serde(default = "default_modifier")]
    pub quality_modifier: i32,
    #[serde(default)]
    pub is_expert: bool,
    #[serde(default)]
    pub is_collectable: bool,
    #[serde(default)]
    pub is_cosmic: bool,
    #[serde(default)]
    pub can_hq: bool,
    #[serde(default = "default_conditions_flag")]
    pub conditions_flag: u32,
    #[serde(alias = "condition_transition_model", default)]
    pub condition_model: Option<String>,
    #[serde(default)]
    pub condition_probs: Option<HashMap<String, f64>>,
    #[serde(default)]
    pub stellar_steady_hand_charges: u8,
    #[serde(default)]
    pub material_miracle_charges: u8,
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct CrafterPayload {
    #[serde(default)]
    pub profile_name: Option<String>,
    pub level: i32,
    pub craftsmanship: i32,
    pub control: i32,
    #[serde(alias = "cp")]
    pub max_cp: i32,
    #[serde(default = "default_true")]
    pub manipulation: bool,
    #[serde(default)]
    pub specialist: bool,
    #[serde(alias = "splendorous_buff", default)]
    pub splendorous_good_bonus: bool,
    #[serde(default)]
    pub base_progress: Option<i32>,
    #[serde(default)]
    pub base_quality: Option<i32>,
}

#[derive(Debug, Clone, Deserialize)]
#[allow(dead_code)]
pub struct StepStatePayload {
    pub step: i32,
    pub durability: i32,
    pub progress: i32,
    pub quality: i32,
    pub cp: i32,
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
    pub buffs: BuffsPayload,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct BuffsPayload {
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

const fn default_protocol_version() -> u32 {
    1
}
const fn default_class_job_level() -> i32 {
    100
}
const fn default_modifier() -> i32 {
    100
}
const fn default_conditions_flag() -> u32 {
    15
}
const fn default_true() -> bool {
    true
}

// ---------------------------------------------------------------------------
// Outgoing NDJSON v1 responses
// ---------------------------------------------------------------------------

#[derive(Debug, Serialize)]
pub struct HelloCapabilities {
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

#[derive(Debug, Serialize)]
pub struct HelloResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<u64>,
    pub solver_id: String,
    pub solver_name: String,
    pub mode: &'static str,
    pub device: &'static str,
    pub supported_actions: Vec<&'static str>,
    pub version: String,
    pub capabilities: HelloCapabilities,
}

#[derive(Debug, Serialize)]
pub struct EpisodeStartResponse {
    pub req_id: u64,
    pub ok: bool,
    pub supported: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prepare_wall_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct StepResponse {
    pub req_id: u64,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub action: Option<&'static str>,
    pub solve_wall_us: u64,
    pub iterations: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct EpisodeEndResponse {
    pub req_id: u64,
    pub ok: bool,
}

#[derive(Debug, Serialize)]
pub struct ShutdownResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<u64>,
}

#[derive(Debug, Serialize)]
pub struct ErrorResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub req_id: Option<u64>,
    pub ok: bool,
    pub error: String,
}

// ---------------------------------------------------------------------------
// Action & Condition mapping helpers
// ---------------------------------------------------------------------------

/// Canonical SPEC.md action name for a CraftZero `Action`.
/// Maps the two upstream naming differences:
/// - `MastersMend` -> `"MasterMend"`
/// - `WasteNot2` (`"WasteNotII"`) -> `"WasteNot2"`
#[must_use]
pub const fn canonical_action_name(action: Action) -> &'static str {
    match action {
        Action::MastersMend => "MasterMend",
        Action::WasteNot2 => "WasteNot2",
        _ => action.name(),
    }
}

/// All 38 SPEC.md action names supported by CraftZero.
#[must_use]
pub fn all_canonical_action_names() -> Vec<&'static str> {
    ALL_ACTIONS
        .iter()
        .map(|&a| canonical_action_name(a))
        .collect()
}

/// Resolve output action name against `legal_actions` without hiding upstream illegality:
/// - If `legal_actions` contains the canonical SPEC.md name (including alias mapping
///   `MastersMend` -> `MasterMend`, `WasteNotII` -> `WasteNot2`), return that exact match.
/// - Else if `legal_actions` contains the raw CraftZero upstream name, return that exact match.
/// - Else (CraftZero genuinely picked an action absent from `legal_actions`), log to stderr
///   and return the upstream canonical name honestly without substituting another skill.
#[must_use]
pub fn format_output_action(action: Action, legal_actions: &[String]) -> (&'static str, bool) {
    let canonical = canonical_action_name(action);
    let raw = action.name();
    if legal_actions.is_empty() {
        return (canonical, true);
    }
    if legal_actions.iter().any(|s| s == canonical) {
        return (canonical, true);
    }
    if raw != canonical && legal_actions.iter().any(|s| s == raw) {
        return (raw, true);
    }
    // Upstream picked an action not present in `legal_actions`: return honestly as-is.
    (canonical, false)
}

/// Parse an observable SPEC.md condition string (`step.state.condition`).
/// Maps all 11 observable FFXIV conditions, including `"Robust"` (bit 10).
#[must_use]
pub fn parse_observable_condition(name: &str) -> Option<Condition> {
    match name {
        "Normal" => return Some(Condition::Normal),
        "Good" => return Some(Condition::Good),
        "Excellent" => return Some(Condition::Excellent),
        "Poor" => return Some(Condition::Poor),
        "Centered" => return Some(Condition::Centered),
        "Sturdy" => return Some(Condition::Sturdy),
        "Pliant" => return Some(Condition::Pliant),
        "Malleable" => return Some(Condition::Malleable),
        "Primed" => return Some(Condition::Primed),
        "GoodOmen" => return Some(Condition::GoodOmen),
        "Robust" => return Some(Condition::Robust),
        _ => {}
    }
    let norm: String = name
        .trim()
        .chars()
        .filter(|c| *c != '_' && *c != ' ')
        .flat_map(char::to_lowercase)
        .collect();
    match norm.as_str() {
        "normal" => Some(Condition::Normal),
        "good" => Some(Condition::Good),
        "excellent" => Some(Condition::Excellent),
        "poor" => Some(Condition::Poor),
        "centered" => Some(Condition::Centered),
        "sturdy" => Some(Condition::Sturdy),
        "pliant" => Some(Condition::Pliant),
        "malleable" => Some(Condition::Malleable),
        "primed" => Some(Condition::Primed),
        "goodomen" => Some(Condition::GoodOmen),
        "robust" => Some(Condition::Robust),
        _ => None,
    }
}

/// Parse a recipe `condition_probs` key (all 11 observable conditions).
#[must_use]
pub fn parse_recipe_condition_key(name: &str) -> Option<Condition> {
    parse_observable_condition(name)
}

#[must_use]
pub fn parse_combo_state(name: Option<&str>) -> u8 {
    let Some(raw) = name else {
        return ComboState::None as u8;
    };
    match raw {
        "" | "None" => return ComboState::None as u8,
        "BasicTouch" => return ComboState::BasicTouch as u8,
        "StandardTouch" => return ComboState::StandardTouch as u8,
        "Observe" => return ComboState::Observe as u8,
        _ => {}
    }
    let norm: String = raw
        .trim()
        .chars()
        .filter(|c| *c != '_' && *c != ' ')
        .flat_map(char::to_lowercase)
        .collect();
    match norm.as_str() {
        "basictouch" => ComboState::BasicTouch as u8,
        "standardtouch" => ComboState::StandardTouch as u8,
        "observe" => ComboState::Observe as u8,
        _ => ComboState::None as u8,
    }
}

/// Build `SimContext` from a benchmark `case`, injecting `case.recipe.condition_probs` directly
/// into `RecipeSpec` (bypassing CraftZero's HTTP-layer catalog/table restriction).
pub fn build_sim_context(case: &CasePayload) -> Result<SimContext, String> {
    let r = &case.recipe;
    let c = &case.crafter;

    if c.level < 1 {
        return Err(format!("invalid_crafter_level: level={} < 1", c.level));
    }
    if c.level > 255 {
        return Err(format!("invalid_crafter_level: level={} > 255", c.level));
    }
    if r.class_job_level < 1 || r.class_job_level > 255 {
        return Err(format!(
            "invalid_recipe_job_level: class_job_level={}",
            r.class_job_level
        ));
    }
    if r.max_durability <= 0 {
        return Err(format!(
            "invalid_recipe_durability: max_durability={}",
            r.max_durability
        ));
    }
    if r.max_progress <= 0 {
        return Err(format!(
            "invalid_recipe_progress: max_progress={}",
            r.max_progress
        ));
    }
    if r.max_quality < 0 {
        return Err(format!(
            "invalid_recipe_quality: max_quality={}",
            r.max_quality
        ));
    }
    if r.progress_divider <= 0 || r.quality_divider <= 0 {
        return Err(format!(
            "invalid_recipe_dividers: progress_divider={}, quality_divider={}",
            r.progress_divider, r.quality_divider
        ));
    }
    if c.max_cp < 0 || c.craftsmanship <= 0 || c.control < 0 {
        return Err(format!(
            "invalid_crafter_stats: craftsmanship={}, control={}, max_cp={}",
            c.craftsmanship, c.control, c.max_cp
        ));
    }
    let max_steps = case.max_steps.unwrap_or(80);
    if max_steps <= 0 {
        return Err(format!("invalid_max_steps: max_steps={max_steps}"));
    }

    let crafter_level = c.level as u8;
    let job_level = r.class_job_level as u8;

    // Inject custom `condition_probs` when provided; otherwise fall back to CraftZero default.
    let (condition_probs, condition_source) = match &r.condition_probs {
        Some(map) if !map.is_empty() => {
            let mut probs = [0.0_f64; NUM_CONDITIONS];
            for (k, &v) in map {
                if v.is_finite() && v > 0.0
                    && let Some(cond) = parse_recipe_condition_key(k)
                {
                    probs[cond as usize] += v;
                }
            }
            let total: f64 = probs.iter().sum();
            if total > 0.0 {
                for p in &mut probs {
                    *p /= total;
                }
                (probs, "case:condition_probs".to_string())
            } else {
                (
                    default_condition_probs(r.conditions_flag, r.is_expert, crafter_level),
                    "default_fallback".to_string(),
                )
            }
        }
        _ => (
            default_condition_probs(r.conditions_flag, r.is_expert, crafter_level),
            "default_fallback".to_string(),
        ),
    };

    // Standard 4-color Markov model forces Good/Poor -> Normal on the next step.
    let force_normal = match r.condition_model.as_deref() {
        Some(m) => {
            let ml = m.to_ascii_lowercase();
            ml.contains("standard")
        }
        None => !r.is_expert && r.conditions_flag == 15,
    };

    let spec = RecipeSpec {
        name: case
            .id
            .clone()
            .or_else(|| case.name_en.clone())
            .unwrap_or_else(|| format!("recipe_{:?}", case.recipe_id)),
        rlvl: r.recipe_level,
        progress: r.max_progress,
        quality: r.max_quality,
        durability: r.max_durability,
        progress_divider: r.progress_divider,
        quality_divider: r.quality_divider,
        progress_modifier: if r.progress_modifier == 0 {
            100
        } else {
            r.progress_modifier
        },
        quality_modifier: if r.quality_modifier == 0 {
            100
        } else {
            r.quality_modifier
        },
        conditions_flag: r.conditions_flag,
        is_expert: r.is_expert,
        condition_probs,
        stellar_steady_hand_charges: r.stellar_steady_hand_charges,
        job_level,
        recipe_id: case.recipe_id,
        force_normal,
        condition_version: format!("{RULES_VERSION}/case"),
        condition_source,
        condition_samples: None,
        condition_note: r.condition_model.clone().unwrap_or_default(),
    };

    let stats = CrafterStats {
        craftsmanship: c.craftsmanship,
        control: c.control,
        cp: c.max_cp,
        level: crafter_level,
        specialist: c.specialist,
        // Match CraftZero's training/serve convention of 3 delineations for feature 67.
        delineations: 3,
        manipulation: c.manipulation,
        splendorous_buff: c.splendorous_good_bonus,
    };

    let target_quality = r.target_quality.unwrap_or(r.max_quality).max(0);
    let mut ctx = SimContext::create(
        spec,
        stats,
        r.initial_quality.max(0),
        Some(target_quality),
        max_steps,
    );

    // Align base progress/quality with the authoritative runner values when provided.
    if let Some(bp) = c.base_progress
        && bp > 0
    {
        ctx.base_progress = bp;
    }
    if let Some(bq) = c.base_quality
        && bq > 0
    {
        ctx.base_quality = bq;
    }

    Ok(ctx)
}

/// Convert a SPEC.md `StepStatePayload` into CraftZero's internal `SimState`.
///
/// Key invariants:
/// - `step` is converted from 1-based SPEC.md (`step=1` -> `cz_step=0`, unless `step_base==0`).
/// - `condition` is mapped across all 11 observable FFXIV conditions, including `"Robust"`.
/// - Level/specialist-gated one-shot flags (`trained_perfection_used`, `heart_and_soul_used`,
///   `quick_innovation_used`, `careful_obs_used`) stay `false`/`0` when the crafter does not
///   have the skill unlocked, matching CraftZero's exact encoder training distribution.
pub fn map_step_state(
    payload: &StepStatePayload,
    ctx: &SimContext,
    step_base: i32,
) -> Result<SimState, String> {
    let cond = parse_observable_condition(&payload.condition)
        .ok_or_else(|| format!("unknown observable condition: {:?}", payload.condition))?;
    let b = &payload.buffs;

    let tp_used = if ctx.stats.level >= 100 {
        !b.trained_perfection_available || b.trained_perfection_active
    } else {
        false
    };
    let hs_used = if ctx.stats.specialist && ctx.stats.level >= 86 {
        !b.heart_and_soul_available || b.heart_and_soul_active
    } else {
        false
    };
    let qi_used = if ctx.stats.specialist && ctx.stats.level >= 96 {
        !b.quick_innovation_available
    } else {
        false
    };
    let co_used = if ctx.stats.specialist && ctx.stats.level >= 55 {
        3u8.saturating_sub(b.careful_observation_charges.min(3))
    } else {
        0
    };

    // Material Miracle: `material_miracle_left` is remaining seconds (0..=45);
    // active when > 0, otherwise available to activate when `material_miracle_charges > 0`.
    let (miracle_avail, miracle_rem_us) = if payload.material_miracle_left > 0 {
        let secs = f64::from(payload.material_miracle_left).min(45.0);
        (false, SimState::seconds_to_us(secs))
    } else {
        (payload.material_miracle_charges > 0, 0)
    };

    Ok(SimState {
        step: payload.step.saturating_sub(step_base),
        progress: payload.progress,
        quality: payload.quality,
        durability: payload.durability,
        cp: payload.cp,
        condition: cond as u8,
        inner_quiet: b.inner_quiet,
        muscle_memory: b.muscle_memory,
        waste_not: b.waste_not,
        veneration: b.veneration,
        innovation: b.innovation,
        great_strides: b.great_strides,
        manipulation: b.manipulation,
        final_appraisal: b.final_appraisal,
        stellar_steady_hand: payload.steady_hand_left,
        trained_perfection_active: b.trained_perfection_active,
        trained_perfection_used: tp_used,
        heart_and_soul_active: b.heart_and_soul_active,
        heart_and_soul_used: hs_used,
        quick_innovation_used: qi_used,
        careful_obs_used: co_used,
        stellar_steady_hand_charges: payload.steady_hand_charges,
        expedience_active: b.expedience,
        combo: parse_combo_state(b.combo.as_deref()),
        material_miracle_available: miracle_avail,
        material_miracle_remaining_us: miracle_rem_us,
    })
}
