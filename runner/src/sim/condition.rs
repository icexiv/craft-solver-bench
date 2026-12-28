use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;
use std::str::FromStr;

/// The 10 observable crafting conditions in FF14 (NDJSON Protocol v1).
/// Note: hidden `Robust` (bit 10) is NEVER exposed to solvers; it is observed as `Sturdy` + `sturdy_streak`.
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
}

impl Condition {
    pub const ALL: [Self; 10] = [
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
    /// (includes `cn_live_755` 86/12/2% endgame standard & 2-turn `RobustHmm` on flag=1523).
    #[default]
    Dataset,
    /// Sensitivity-control community distribution:
    /// 1. Overrides `cn_live_755` endgame regular recipes (`86/12/2%`) back to classic community/Teamcraft
    ///    standard Markov distribution (`Normal 71% / Good 25% / Excellent 4%` for crafter Lv63+ with
    ///    Quality Assurance; `Normal 76% / Good 20% / Excellent 4%` for crafter Lv1–62 pre-QA).
    /// 2. Disables the unverified 2-turn `Robust` HMM chain on `ConditionsFlag = 1523` expert recipes
    ///    (and any other `robust_hmm` recipes), replacing it with memoryless i.i.d. sampling using the
    ///    community r/ffxiv (gid=1704064263 row 16 / Artisan) `flag=1523` weights with `Robust` folded
    ///    into observable `Sturdy`:
    ///    `Normal 0.20 / Good 0.12 / Centered 0.15 / Sturdy 0.18 (0.08 + 0.10) / Pliant 0.15 / Malleable 0.10 / Primed 0.10`.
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

/// Classic community r/ffxiv (gid=1704064263 row 16 / Artisan / Ruri `ExpertProfiles[1523]`) distribution
/// for `ConditionsFlag = 1523`, converted to memoryless i.i.d. by folding `Robust (0.10)` into observable
/// `Sturdy (0.08 + 0.10 = 0.18)` and completely removing the 2-turn Robust HMM chain.
///
/// Exact comparison against dataset defaults:
/// - 7.55 Aqueduct (`cn_live_755` 2-turn `robust_hmm` fresh-draw):
///   `Normal=0.1835, Good=0.1331, Centered=0.1341, Sturdy=0.1074, Pliant=0.1458, Malleable=0.0945, Primed=0.1092, Robust=0.0924`
///   (stationary marginal Sturdy ≈ 0.2675, `P(Sturdy | streak=1) ≈ 0.5698`)
/// - 7.41 Oizys EX+ III (community row 16 with 2-turn `robust_hmm`):
///   `Normal=0.20, Good=0.12, Centered=0.15, Sturdy=0.08, Pliant=0.15, Malleable=0.10, Primed=0.10, Robust=0.10`
///   (stationary marginal Sturdy ≈ 0.2545, `P(Sturdy | streak=1) ≈ 0.6356`)
/// - Community memoryless i.i.d. override (`COMMUNITY_FLAG1523_IID`):
///   `Normal=0.20, Good=0.12, Centered=0.15, Sturdy=0.18, Pliant=0.15, Malleable=0.10, Primed=0.10`
///   (sum = 1.00, `tracks_sturdy_streak() == false`, zero 2-turn persistence)
pub const COMMUNITY_FLAG1523_IID: [(Condition, f32); 7] = [
    (Condition::Normal, 0.20),
    (Condition::Good, 0.12),
    (Condition::Centered, 0.15),
    (Condition::Sturdy, 0.18),
    (Condition::Pliant, 0.15),
    (Condition::Malleable, 0.10),
    (Condition::Primed, 0.10),
];

/// The 4 authoritative condition transition models.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ConditionModel {
    /// Always remains `Normal` (deterministic macro/ablation mode).
    DeterministicNormal,
    /// Fresh i.i.d. draw on every step (with `Excellent -> Poor` and `GoodOmen -> Good` rules).
    /// Covers `expert_markov` recipes in the dataset.
    Iid { probs: Vec<(Condition, f32)> },
    /// Standard 4-condition FF14 Markov chain:
    /// `Normal -> from_normal`, `Good -> Normal`, `Excellent -> Poor`, `Poor -> Normal`.
    StandardMarkov { from_normal: Vec<(Condition, f32)> },
    /// Exact 2-turn `Robust` (bit 10) Hidden Markov Model sampled via exact Bayesian belief filter
    /// `b(k) = P(h_t = 1 | y_{1:t})` over observable `(Sturdy, sturdy_streak)`, guaranteeing strict
    /// distributional equivalence with the hidden 2-turn Robust process without ever leaking hidden state.
    RobustHmm {
        p_sturdy_fresh: f32,
        p_robust_fresh: f32,
        fresh_non_sturdy: Vec<(Condition, f32)>,
    },
}

impl ConditionModel {
    pub fn protocol_name(&self) -> &'static str {
        match self {
            Self::DeterministicNormal => "deterministic_normal",
            Self::Iid { .. } => "iid",
            Self::StandardMarkov { .. } => "standard_markov",
            Self::RobustHmm { .. } => "robust_hmm",
        }
    }

    pub fn tracks_sturdy_streak(&self) -> bool {
        matches!(self, Self::RobustHmm { .. })
    }

    /// Construct a `ConditionModel` from a model string + raw `condition_probs` map (which may include `"Robust"`).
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

            // 2. Disable 2-turn Robust HMM on flag=1523 (and any other robust_hmm recipe),
            //    converting to memoryless i.i.d. sampling with zero 2-turn Robust persistence.
            let is_robust_hmm = matches!(model_name, "robust_hmm" | "robust_2turn_hmm")
                || (effective_conditions_flag & (1 << 10)) != 0;
            if is_robust_hmm {
                if effective_conditions_flag == 1523 {
                    return (
                        Self::Iid {
                            probs: COMMUNITY_FLAG1523_IID.to_vec(),
                        },
                        Some("community_flag1523_iid"),
                    );
                }
                // Generic fallback for any non-1523 Robust recipe: fold Robust weight into observable Sturdy, memoryless i.i.d.
                let mut map: BTreeMap<Condition, f32> = BTreeMap::new();
                for cond in Condition::ALL {
                    if let Some(&v) = raw_probs.get(cond.as_str()) {
                        let w = v.max(0.0) as f32;
                        if w > 0.0 {
                            *map.entry(cond).or_insert(0.0) += w;
                        }
                    }
                }
                if let Some(&v) = raw_probs.get("Robust") {
                    let w = v.max(0.0) as f32;
                    if w > 0.0 {
                        *map.entry(Condition::Sturdy).or_insert(0.0) += w;
                    }
                }
                let entries: Vec<(Condition, f32)> = Condition::ALL
                    .into_iter()
                    .filter_map(|c| map.get(&c).copied().filter(|&w| w > 0.0).map(|w| (c, w)))
                    .collect();
                return (
                    Self::Iid {
                        probs: normalize_entries(entries),
                    },
                    Some("community_robust_folded_iid"),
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
            "robust_hmm" | "robust_2turn_hmm" => {
                let mut p_sturdy = 0.0f32;
                let mut p_robust = 0.0f32;
                let mut non_sturdy: Vec<(Condition, f32)> = Vec::new();
                // Deterministic canonical order matching Condition::ALL
                for cond in Condition::ALL {
                    if let Some(&v) = raw_probs.get(cond.as_str()) {
                        let w = v.max(0.0) as f32;
                        if cond == Condition::Sturdy {
                            p_sturdy = w;
                        } else if w > 0.0 {
                            non_sturdy.push((cond, w));
                        }
                    }
                }
                if let Some(&v) = raw_probs.get("Robust") {
                    p_robust = v.max(0.0) as f32;
                }
                let sum = (p_sturdy
                    + p_robust
                    + non_sturdy.iter().map(|(_, w)| *w).sum::<f32>())
                .max(1e-6);
                let p_sturdy_fresh = p_sturdy / sum;
                let p_robust_fresh = p_robust / sum;
                let fresh_non_sturdy = non_sturdy
                    .into_iter()
                    .map(|(c, w)| (c, w / sum))
                    .collect();
                Self::RobustHmm {
                    p_sturdy_fresh,
                    p_robust_fresh,
                    fresh_non_sturdy,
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
            Self::RobustHmm {
                p_sturdy_fresh,
                p_robust_fresh,
                fresh_non_sturdy,
            } => {
                for &(c, w) in fresh_non_sturdy {
                    out.insert(c.as_str().to_string(), f64::from(w));
                }
                if *p_sturdy_fresh > 0.0 {
                    out.insert("Sturdy".to_string(), f64::from(*p_sturdy_fresh));
                }
                if *p_robust_fresh > 0.0 {
                    out.insert("Robust".to_string(), f64::from(*p_robust_fresh));
                }
            }
        }
        out
    }

    /// Exact Bayesian hidden-state posterior `b(k) = P(h_t = 1 | y_{1:t})` for `RobustHmm`
    /// matching `craft_sim::ConditionWeights::robust_belief_given_streak` bit-for-bit.
    pub fn robust_belief_given_streak(&self, current: Condition, sturdy_streak: u8) -> f32 {
        let Self::RobustHmm {
            p_sturdy_fresh,
            p_robust_fresh,
            ..
        } = self
        else {
            return 0.0;
        };
        if current != Condition::Sturdy {
            return 0.0;
        }
        let ps = p_sturdy_fresh.max(0.0);
        let pr = p_robust_fresh.max(0.0);
        if pr <= 1e-7 {
            return 0.0;
        }
        if sturdy_streak == 0 {
            let denom = ps + 2.0 * pr;
            return if denom > 1e-7 {
                (pr / denom).clamp(0.0, 1.0)
            } else {
                0.0
            };
        }
        let mut b = 0.0f32;
        let k = sturdy_streak.min(16);
        for _ in 0..k {
            let one_minus_b = 1.0 - b;
            let num = one_minus_b * pr;
            let den = one_minus_b * (ps + pr) + b;
            b = if den > 1e-9 {
                (num / den).clamp(0.0, 1.0)
            } else {
                0.0
            };
        }
        b
    }

    /// Exact next-condition distribution given current observable condition and `sturdy_streak`.
    pub fn next_distribution(&self, current: Condition, sturdy_streak: u8) -> Vec<(Condition, f32)> {
        if matches!(self, Self::DeterministicNormal) {
            return vec![(Condition::Normal, 1.0)];
        }
        match current {
            Condition::Excellent => return vec![(Condition::Poor, 1.0)],
            Condition::GoodOmen => return vec![(Condition::Good, 1.0)],
            _ => {}
        }
        match self {
            Self::DeterministicNormal => vec![(Condition::Normal, 1.0)],
            Self::Iid { probs } => probs.clone(),
            Self::StandardMarkov { from_normal } => match current {
                Condition::Good | Condition::Poor => vec![(Condition::Normal, 1.0)],
                _ => from_normal.clone(),
            },
            Self::RobustHmm {
                p_sturdy_fresh,
                p_robust_fresh,
                fresh_non_sturdy,
            } => {
                let b = self.robust_belief_given_streak(current, sturdy_streak);
                let one_minus_b = (1.0 - b).max(0.0);
                let p_s_next =
                    (b + one_minus_b * (p_sturdy_fresh + p_robust_fresh)).clamp(0.0, 1.0);
                let mut out = Vec::with_capacity(fresh_non_sturdy.len() + 1);
                if one_minus_b > 1e-7 {
                    for &(cond, w) in fresh_non_sturdy {
                        let p = one_minus_b * w;
                        if p > 1e-7 {
                            out.push((cond, p));
                        }
                    }
                }
                if p_s_next > 1e-7 {
                    out.push((Condition::Sturdy, p_s_next));
                }
                out
            }
        }
    }

    /// Sample a fresh draw (used by `CarefulObservation`, equivalent to `h = 0`).
    #[inline]
    pub fn sample_fresh(&self, u: f32) -> Condition {
        match self {
            Self::DeterministicNormal => Condition::Normal,
            Self::Iid { probs } => sample_from_slice(probs, u),
            Self::StandardMarkov { from_normal } => sample_from_slice(from_normal, u),
            Self::RobustHmm {
                p_sturdy_fresh,
                p_robust_fresh,
                fresh_non_sturdy,
            } => {
                let p_s_tot = p_sturdy_fresh + p_robust_fresh;
                if u < p_s_tot {
                    return Condition::Sturdy;
                }
                let mut acc = p_s_tot;
                for &(cond, prob) in fresh_non_sturdy {
                    acc += prob;
                    if u < acc {
                        return cond;
                    }
                }
                fresh_non_sturdy
                    .last()
                    .map(|(c, _)| *c)
                    .unwrap_or(Condition::Normal)
            }
        }
    }

    /// Sample next observable condition given `(current, sturdy_streak)` and uniform `u in [0, 1)`.
    #[inline]
    pub fn sample_next(&self, current: Condition, sturdy_streak: u8, u: f32) -> Condition {
        if matches!(self, Self::DeterministicNormal) {
            return Condition::Normal;
        }
        match current {
            Condition::Excellent => return Condition::Poor,
            Condition::GoodOmen => return Condition::Good,
            _ => {}
        }
        match self {
            Self::DeterministicNormal => Condition::Normal,
            Self::Iid { probs } => sample_from_slice(probs, u),
            Self::StandardMarkov { from_normal } => match current {
                Condition::Good | Condition::Poor => Condition::Normal,
                _ => sample_from_slice(from_normal, u),
            },
            Self::RobustHmm {
                p_sturdy_fresh,
                p_robust_fresh,
                fresh_non_sturdy,
            } => {
                let b = self.robust_belief_given_streak(current, sturdy_streak);
                let one_minus_b = (1.0 - b).max(0.0);
                let p_s_next = b + one_minus_b * (p_sturdy_fresh + p_robust_fresh);
                if u < p_s_next {
                    return Condition::Sturdy;
                }
                let mut acc = p_s_next;
                for &(cond, w) in fresh_non_sturdy {
                    acc += one_minus_b * w;
                    if u < acc {
                        return cond;
                    }
                }
                fresh_non_sturdy
                    .last()
                    .map(|(c, _)| *c)
                    .unwrap_or(Condition::Normal)
            }
        }
    }

    /// Sample from Material Miracle condition distribution.
    #[inline]
    pub fn sample_material_miracle(u: f32) -> Condition {
        sample_from_slice(&MATERIAL_MIRACLE_DIST, u)
    }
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
