use serde::{Deserialize, Serialize};

use crate::rng::SplitMix64;
use crate::sim::ff14_hq_prob;

/// Decoupled mission scoring rule selector (allows offline recomputation or future rulesets).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScoringRule {
    #[default]
    OfficialCn755V1,
}

impl ScoringRule {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::OfficialCn755V1 => "official_cn_755_v1",
        }
    }
}

/// EXD per-recipe item evaluation class in Cosmic Exploration missions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ItemEvalKind {
    #[serde(rename = "expert_reqq_intermediate")]
    ExpertReqQIntermediate,
    #[serde(rename = "expert_reqq_final")]
    ExpertReqQFinal,
    NormalHqIntermediate,
    NormalHqFinal,
    CollectableFinal,
}

impl ItemEvalKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ExpertReqQIntermediate => "expert_reqq_intermediate",
            Self::ExpertReqQFinal => "expert_reqq_final",
            Self::NormalHqIntermediate => "normal_hq_intermediate",
            Self::NormalHqFinal => "normal_hq_final",
            Self::CollectableFinal => "collectable_final",
        }
    }

    pub const fn uses_hq_roll(self) -> bool {
        matches!(self, Self::NormalHqIntermediate | Self::NormalHqFinal)
    }

    pub const fn is_collectable(self) -> bool {
        matches!(self, Self::CollectableFinal)
    }
}

/// Base objective completion mode for a Cosmic Exploration mission.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BaseCompletionMode {
    FixedDeliverables,
    BronzeScoreThreshold,
    #[serde(rename = "timed_3stage")]
    Timed3Stage,
}

impl BaseCompletionMode {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FixedDeliverables => "fixed_deliverables",
            Self::BronzeScoreThreshold => "bronze_score_threshold",
            Self::Timed3Stage => "timed_3stage",
        }
    }
}

/// Star rank achieved on a standard (silver/gold) Cosmic Exploration mission.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MissionRank {
    Failed,
    Bronze,
    Silver,
    Gold,
}

impl MissionRank {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Failed => "failed",
            Self::Bronze => "bronze",
            Self::Silver => "silver",
            Self::Gold => "gold",
        }
    }

    pub const fn is_bronze_or_better(self) -> bool {
        !matches!(self, Self::Failed)
    }

    pub const fn is_silver_or_better(self) -> bool {
        matches!(self, Self::Silver | Self::Gold)
    }

    pub const fn is_gold(self) -> bool {
        matches!(self, Self::Gold)
    }
}

/// Compute exact collectability tier cutoffs from `max_quality` and `CollectablesShopRefine`
/// percentage triples `[low, mid, high]` using unsigned integer truncation `(max_quality * pct) / 1000`.
#[inline]
pub fn compute_collectability_tiers(max_quality: u32, refin: [u16; 3]) -> [u32; 3] {
    let mq = u64::from(max_quality);
    [
        ((mq * u64::from(refin[0])) / 1000) as u32,
        ((mq * u64::from(refin[1])) / 1000) as u32,
        ((mq * u64::from(refin[2])) / 1000) as u32,
    ]
}

/// Evaluate base item score (before any 3-stage multiplier) under CN 7.55 verified game rules.
#[allow(clippy::too_many_arguments)]
pub fn score_item(
    rule: ScoringRule,
    kind: ItemEvalKind,
    completed: bool,
    final_quality: u32,
    max_quality: u32,
    req_quality: u32,
    refin: Option<[u16; 3]>,
    hq_rolled: bool,
) -> u32 {
    if !completed || final_quality < req_quality {
        return 0;
    }
    match rule {
        ScoringRule::OfficialCn755V1 => match kind {
            ItemEvalKind::ExpertReqQIntermediate => 80,
            ItemEvalKind::ExpertReqQFinal => 1000,
            ItemEvalKind::NormalHqIntermediate => {
                if hq_rolled {
                    250
                } else {
                    80
                }
            }
            ItemEvalKind::NormalHqFinal => {
                if hq_rolled {
                    800
                } else {
                    200
                }
            }
            ItemEvalKind::CollectableFinal => {
                let Some(r) = refin else {
                    return 0;
                };
                if max_quality == 0 || r[2] >= 100 {
                    return 0;
                }
                let c = final_quality / 10;
                let tiers = compute_collectability_tiers(max_quality, r);
                if c < tiers[0] {
                    0
                } else if c < tiers[1] {
                    100
                } else if c < tiers[2] {
                    300
                } else {
                    let pct_int =
                        ((u64::from(final_quality) * 100) / u64::from(max_quality)).min(100) as u32;
                    let high = u32::from(r[2]);
                    let span = 100 - high;
                    let step = 300 / span;
                    700 + pct_int.saturating_sub(high) * step
                }
            }
        },
    }
}

/// Compute HQ probability and perform an isolated HQ roll (strictly for `NormalHq*` items).
/// Never touches the craft condition or action-success RNG streams.
pub fn evaluate_hq_roll(
    kind: ItemEvalKind,
    completed: bool,
    final_quality: u32,
    max_quality: u32,
    hq_rng: &mut SplitMix64,
) -> (f64, bool) {
    if !completed || !kind.uses_hq_roll() {
        return (0.0, false);
    }
    let prob = ff14_hq_prob(final_quality, max_quality);
    let rolled = if prob >= 1.0 {
        true
    } else if prob <= 0.0 {
        false
    } else {
        hq_rng.next_f64() < prob
    };
    (prob, rolled)
}

/// Evaluate final Bronze/Silver/Gold/Failed rank for standard (non-3-stage) missions.
pub fn evaluate_standard_rank(
    base_met: bool,
    mission_score: u32,
    silver_score: u32,
    gold_score: u32,
) -> MissionRank {
    if !base_met {
        return MissionRank::Failed;
    }
    if gold_score > 0 && mission_score >= gold_score {
        MissionRank::Gold
    } else if silver_score > 0 && mission_score >= silver_score {
        MissionRank::Silver
    } else {
        MissionRank::Bronze
    }
}
