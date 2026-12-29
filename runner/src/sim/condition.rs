use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;
use std::str::FromStr;

/// All 11 observable crafting conditions in FF14 (NDJSON Protocol v1).
/// `Robust` (bit 10 = 1024) has the same current-step half-durability effect as `Sturdy`
/// and deterministically transitions to `Sturdy` (100%) on the next step (symmetric with `GoodOmen -> Good`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Condition {
    Normal,
    Good,
    Excellent,
    Poor,
    Centered,
    Sturdy,
    Pliant,
    Malleable,
    Primed,
    GoodOmen,
    Robust,
}

impl Condition {
    pub const ALL: [Self; 11] = [
        Self::Normal,
        Self::Good,
        Self::Excellent,
        Self::Poor,
        Self::Centered,
        Self::Sturdy,
        Self::Pliant,
        Self::Malleable,
        Self::Primed,
        Self::GoodOmen,
        Self::Robust,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Normal => "Normal",
            Self::Good => "Good",
            Self::Excellent => "Excellent",
            Self::Poor => "Poor",
            Self::Centered => "Centered",
            Self::Sturdy => "Sturdy",
            Self::Pliant => "Pliant",
            Self::Malleable => "Malleable",
            Self::Primed => "Primed",
            Self::GoodOmen => "GoodOmen",
            Self::Robust => "Robust",
        }
    }
}

impl fmt::Display for Condition {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Condition {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "Normal" => Ok(Self::Normal),
            "Good" => Ok(Self::Good),
            "Excellent" => Ok(Self::Excellent),
            "Poor" => Ok(Self::Poor),
            "Centered" => Ok(Self::Centered),
            "Sturdy" => Ok(Self::Sturdy),
            "Pliant" => Ok(Self::Pliant),
            "Malleable" => Ok(Self::Malleable),
            "Primed" => Ok(Self::Primed),
            "GoodOmen" => Ok(Self::GoodOmen),
            "Robust" => Ok(Self::Robust),
            _ => Err(format!("unknown observable condition: {s}")),
        }
    }
}

/// Community-verified Cosmic Exploration Material Miracle condition distribution.
pub const MATERIAL_MIRACLE_DIST: [(Condition, f32); 6] = [
    (Condition::Good, 0.15),
    (Condition::Centered, 0.20),
    (Condition::Sturdy, 0.20),
    (Condition::Pliant, 0.15),
    (Condition::Malleable, 0.15),
    (Condition::Primed, 0.15),
];

/// Orb condition distribution override mode (`--orb-model-override`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "snake_case")]
pub enum OrbModelOverride {
    /// Use dataset's default condition transition models and probabilities
    /// (includes `cn_live_755` 86/12/2% endgame standard & `cn_live_755` fresh weights on 7.55 Waterway).
    #[default]
    Dataset,
    /// Sensitivity-control community distribution:
    /// 1. Overrides `cn_live_755` endgame regular recipes (`86/12/2%`) back to classic community/Teamcraft
    ///    standard Markov distribution (`Normal 71% / Good 25% / Excellent 4%` for crafter Lv63+ with
    ///    Quality Assurance; `Normal 76% / Good 20% / Excellent 4%` for crafter Lv1–62 pre-QA).
    /// 2. Overrides `cn_live_755` fresh weights on `ConditionsFlag = 1523` expert recipes (7.55 Waterway)
    ///    back to classic community r/ffxiv (gid=1704064263 row 16 / Artisan / CraftZero / Ruri) weights,
    ///    preserving FF14's true 11-state observable `Robust` (`Robust -> Sturdy` 100%):
    ///    `Normal 0.20 / Good 0.12 / Centered 0.15 / Sturdy 0.08 / Pliant 0.15 / Malleable 0.10 / Primed 0.10 / Robust 0.10`.
    Community,
}

impl OrbModelOverride {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Dataset => "dataset",
            Self::Community => "community",
        }
    }
}

/// Classic community / Teamcraft standard recipe probabilities (from Normal), pre-Quality Assurance (Lv 1–62).
/// Matches `dataset/recipes_2x_to_7x.json` 2.x–3.x, CraftZero `default_condition_probs`, Ruri `LowLevelNormalRow`,
/// and `craft-sim` `CalibratedOrbModel::legacy()`.
pub const COMMUNITY_STANDARD_PRE_QA: [(Condition, f32); 3] = [
    (Condition::Normal, 0.76),
    (Condition::Good, 0.20),
    (Condition::Excellent, 0.04),
];

/// Classic community / Teamcraft standard recipe probabilities (from Normal), with Quality Assurance trait (Lv 63+).
/// Matches `dataset/recipes_2x_to_7x.json` 4.x–5.x, CraftZero `default_condition_probs`, Ruri `NormalRow`,
/// and `craft-sim` `CalibratedOrbModel::legacy()`.
pub const COMMUNITY_STANDARD_QA: [(Condition, f32); 3] = [
    (Condition::Normal, 0.71),
    (Condition::Good, 0.25),
    (Condition::Excellent, 0.04),
];

/// Classic community r/ffxiv (gid=1704064263 row 16 / Artisan / CraftZero / Ruri `ExpertProfiles[1523]`)
/// fresh-draw distribution for `ConditionsFlag = 1523`, with FF14's true 11-state observable `Robust`
/// (`Robust -> Sturdy` 100% deterministic next-turn transition).
///
/// Exact comparison against dataset defaults:
/// - 7.55 Aqueduct (`cn_live_755` Bayesian-shrunk fresh-draw weights):
///   `Normal=0.1835, Good=0.1331, Centered=0.1341, Sturdy=0.1074, Pliant=0.1458, Malleable=0.0945, Primed=0.1092, Robust=0.0924`
///   (stationary `Robust = 0.0924 / 1.0924 ≈ 0.0846`, `Sturdy = 0.1998 / 1.0924 ≈ 0.1829`, combined half-durability `≈ 0.2675`)
/// - 7.41 Oizys EX+ III & Community override (`COMMUNITY_FLAG1523_PROBS`, r/ffxiv row 16):
///   `Normal=0.20, Good=0.12, Centered=0.15, Sturdy=0.08, Pliant=0.15, Malleable=0.10, Primed=0.10, Robust=0.10`
///   (stationary `Robust = 0.10 / 1.10 ≈ 0.0909`, `Sturdy = 0.18 / 1.10 ≈ 0.1636`, combined half-durability `≈ 0.2545`)
pub const COMMUNITY_FLAG1523_PROBS: [(Condition, f32); 8] = [
    (Condition::Normal, 0.20),
    (Condition::Good, 0.12),
    (Condition::Centered, 0.15),
    (Condition::Sturdy, 0.08),
    (Condition::Pliant, 0.15),
    (Condition::Malleable, 0.10),
    (Condition::Primed, 0.10),
    (Condition::Robust, 0.10),
];

/// The 3 authoritative condition transition models.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ConditionModel {
    /// Always remains `Normal` (deterministic macro/ablation mode).
    DeterministicNormal,
    /// Fresh i.i.d. draw on non-forced steps, with deterministic transitions:
    /// `Excellent -> Poor (100%)`, `GoodOmen -> Good (100%)`, and `Robust -> Sturdy (100%)`.
    /// Covers all `expert_markov` recipes (including `flag=1523` observable `Robust`).
    Iid { probs: Vec<(Condition, f32)> },
    /// Standard 4-condition FF14 Markov chain:
    /// `Normal -> from_normal`, `Good -> Normal`, `Excellent -> Poor`, `Poor -> Normal`.
    StandardMarkov { from_normal: Vec<(Condition, f32)> },
}

impl ConditionModel {
    pub fn protocol_name(&self) -> &'static str {
        match self {
            Self::DeterministicNormal => "deterministic_normal",
            Self::Iid { .. } => "iid",
            Self::StandardMarkov { .. } => "standard_markov",
        }
    }

    /// Construct a `ConditionModel` from a model string + raw `condition_probs` map.
    pub fn from_dataset_spec(
        model_name: &str,
        raw_probs: &BTreeMap<String, f64>,
        crafter_level: u8,
        recipe_level: u16,
    ) -> Self {
        Self::from_dataset_spec_with_override(
            model_name,
            raw_probs,
            crafter_level,
            recipe_level,
            0,
            OrbModelOverride::Dataset,
        )
        .0
    }

    /// Construct a `ConditionModel` applying `orb_override` (`Dataset` vs `Community`).
    /// Returns `(resolved_model, override_kind)` where `override_kind` is `Some(&'static str)`
    /// if the community sensitivity override modified the model or probabilities.
    pub fn from_dataset_spec_with_override(
        model_name: &str,
        raw_probs: &BTreeMap<String, f64>,
        crafter_level: u8,
        recipe_level: u16,
        effective_conditions_flag: u16,
        orb_override: OrbModelOverride,
    ) -> (Self, Option<&'static str>) {
        if orb_override == OrbModelOverride::Community && model_name != "deterministic_normal" {
            // 1. Override cn_live_755 endgame standard recipes (86/12/2%) back to classic community standard Markov:
            //    Lv63+ (Quality Assurance): 71/25/4%; Lv1-62 (pre-QA): 76/20/4%.
            if model_name == "standard_markov" {
                let raw_good = raw_probs.get("Good").copied().unwrap_or(0.0);
                let is_cn_live_endgame = raw_good > 0.0 && raw_good <= 0.15;
                if is_cn_live_endgame {
                    let from_normal = if crafter_level >= 63 {
                        COMMUNITY_STANDARD_QA.to_vec()
                    } else {
                        COMMUNITY_STANDARD_PRE_QA.to_vec()
                    };
                    return (
                        Self::StandardMarkov { from_normal },
                        Some("community_standard_markov"),
                    );
                }
            }

            // 2. Override cn_live_755 weights on flag=1523 expert recipes (e.g. 7.55 Waterway)
            //    back to classic community r/ffxiv row 16 weights while preserving 11-state observable Robust.
            if effective_conditions_flag == 1523 && matches_cn_live_flag1523(raw_probs) {
                return (
                    Self::Iid {
                        probs: COMMUNITY_FLAG1523_PROBS.to_vec(),
                    },
                    Some("community_flag1523"),
                );
            }
        }

        let model = match model_name {
            "deterministic_normal" => Self::DeterministicNormal,
            "standard_markov" => {
                // Quality Assurance trait (Lv 63+) on pre-EW recipes (rlvl < 560) raises Good from 20% -> 25%.
                let mut map: BTreeMap<Condition, f32> = BTreeMap::new();
                for (k, &v) in raw_probs {
                    if let Ok(c) = Condition::from_str(k) {
                        let w = v.max(0.0) as f32;
                        if w > 0.0 {
                            map.insert(c, w);
                        }
                    }
                }
                if crafter_level >= 63 && recipe_level < 560 {
                    let cur_good = map.get(&Condition::Good).copied().unwrap_or(0.0);
                    if cur_good > 0.15 && cur_good < 0.24 {
                        let exc = map.get(&Condition::Excellent).copied().unwrap_or(0.04);
                        let good = 0.25f32;
                        let norm = (1.0 - good - exc).max(0.0);
                        map.insert(Condition::Normal, norm);
                        map.insert(Condition::Good, good);
                        map.insert(Condition::Excellent, exc);
                    }
                }
                Self::StandardMarkov {
                    from_normal: normalize_entries(map.into_iter().collect()),
                }
            }
            // "iid" | "expert_markov"
            _ => {
                let mut entries: Vec<(Condition, f32)> = Vec::new();
                for cond in Condition::ALL {
                    if let Some(&v) = raw_probs.get(cond.as_str()) {
                        let w = v.max(0.0) as f32;
                        if w > 0.0 {
                            entries.push((cond, w));
                        }
                    }
                }
                Self::Iid {
                    probs: normalize_entries(entries),
                }
            }
        };
        (model, None)
    }

    /// Export normalized `condition_probs` map for NDJSON `case.recipe.condition_probs`.
    pub fn to_protocol_probs(&self) -> BTreeMap<String, f64> {
        let mut out = BTreeMap::new();
        match self {
            Self::DeterministicNormal => {
                out.insert("Normal".to_string(), 1.0);
            }
            Self::Iid { probs } => {
                for &(c, w) in probs {
                    out.insert(c.as_str().to_string(), f64::from(w));
                }
            }
            Self::StandardMarkov { from_normal } => {
                for &(c, w) in from_normal {
                    out.insert(c.as_str().to_string(), f64::from(w));
                }
            }
        }
        out
    }

    /// Exact next-condition distribution given current observable condition.
    pub fn next_distribution(&self, current: Condition) -> Vec<(Condition, f32)> {
        if matches!(self, Self::DeterministicNormal) {
            return vec![(Condition::Normal, 1.0)];
        }
        match current {
            Condition::Excellent => return vec![(Condition::Poor, 1.0)],
            Condition::GoodOmen => return vec![(Condition::Good, 1.0)],
            Condition::Robust => return vec![(Condition::Sturdy, 1.0)],
            _ => {}
        }
        match self {
            Self::DeterministicNormal => vec![(Condition::Normal, 1.0)],
            Self::Iid { probs } => probs.clone(),
            Self::StandardMarkov { from_normal } => match current {
                Condition::Good | Condition::Poor => vec![(Condition::Normal, 1.0)],
                _ => from_normal.clone(),
            },
        }
    }

    /// Sample a fresh draw (used by `CarefulObservation`).
    #[inline]
    pub fn sample_fresh(&self, u: f32) -> Condition {
        match self {
            Self::DeterministicNormal => Condition::Normal,
            Self::Iid { probs } => sample_from_slice(probs, u),
            Self::StandardMarkov { from_normal } => sample_from_slice(from_normal, u),
        }
    }

    /// Sample next observable condition given `current` and uniform `u in [0, 1)`.
    #[inline]
    pub fn sample_next(&self, current: Condition, u: f32) -> Condition {
        if matches!(self, Self::DeterministicNormal) {
            return Condition::Normal;
        }
        match current {
            Condition::Excellent => return Condition::Poor,
            Condition::GoodOmen => return Condition::Good,
            Condition::Robust => return Condition::Sturdy,
            _ => {}
        }
        match self {
            Self::DeterministicNormal => Condition::Normal,
            Self::Iid { probs } => sample_from_slice(probs, u),
            Self::StandardMarkov { from_normal } => match current {
                Condition::Good | Condition::Poor => Condition::Normal,
                _ => sample_from_slice(from_normal, u),
            },
        }
    }

    /// Sample from Material Miracle condition distribution.
    #[inline]
    pub fn sample_material_miracle(u: f32) -> Condition {
        sample_from_slice(&MATERIAL_MIRACLE_DIST, u)
    }
}

const CN_LIVE_FLAG1523_PROBS: [(Condition, f32); 8] = [
    (Condition::Normal, 0.1835),
    (Condition::Good, 0.1331),
    (Condition::Centered, 0.1341),
    (Condition::Sturdy, 0.1074),
    (Condition::Pliant, 0.1458),
    (Condition::Malleable, 0.0945),
    (Condition::Primed, 0.1092),
    (Condition::Robust, 0.0924),
];

fn matches_cn_live_flag1523(raw_probs: &BTreeMap<String, f64>) -> bool {
    if raw_probs.len() != CN_LIVE_FLAG1523_PROBS.len() {
        return false;
    }
    CN_LIVE_FLAG1523_PROBS.iter().all(|&(cond, expected)| {
        raw_probs
            .get(cond.as_str())
            .is_some_and(|&v| (v - f64::from(expected)).abs() <= 1e-4)
    })
}

#[inline]
fn sample_from_slice(slice: &[(Condition, f32)], u: f32) -> Condition {
    let mut acc = 0.0f32;
    for &(cond, prob) in slice {
        acc += prob;
        if u < acc {
            return cond;
        }
    }
    slice
        .last()
        .map(|(c, _)| *c)
        .unwrap_or(Condition::Normal)
}

fn normalize_entries(mut entries: Vec<(Condition, f32)>) -> Vec<(Condition, f32)> {
    let sum: f32 = entries.iter().map(|(_, w)| w.max(0.0)).sum();
    if sum <= 1e-6 {
        return vec![(Condition::Normal, 1.0)];
    }
    for (_, w) in &mut entries {
        *w = (*w).max(0.0) / sum;
    }
    entries
}
