use serde::{Deserialize, Serialize};

/// Recipe objective category determining success, tier, HQ probability, and unified utility.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ObjectiveType {
    HqMaxQuality,
    HardThreshold,
    CollectableTiers,
    CosmicCollectable,
}

impl ObjectiveType {
    pub fn from_dataset_str(s: &str, can_hq: bool, min_quality: u32) -> Self {
        match s {
            "hq_max_quality" => Self::HqMaxQuality,
            "hard_threshold" => Self::HardThreshold,
            "collectable_tiers" => Self::CollectableTiers,
            "cosmic_collectable" => Self::CosmicCollectable,
            _ => {
                if !can_hq && min_quality > 0 {
                    Self::HardThreshold
                } else {
                    Self::HqMaxQuality
                }
            }
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::HqMaxQuality => "hq_max_quality",
            Self::HardThreshold => "hard_threshold",
            Self::CollectableTiers => "collectable_tiers",
            Self::CosmicCollectable => "cosmic_collectable",
        }
    }
}

/// Exact FF14 in-game HQ probability lookup table (`0%..=100%` quality ratio -> HQ %).
pub const FF14_HQ_LOOKUP: [u8; 101] = [
    1, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 6, 6, 6, 6, 7, 7, 7, 7, 8, 8,
    8, 9, 9, 9, 10, 10, 10, 11, 11, 11, 12, 12, 12, 13, 13, 13, 14, 14, 14, 15, 15, 15, 16, 16, 17,
    17, 17, 18, 18, 18, 19, 19, 20, 20, 21, 22, 23, 24, 26, 28, 31, 34, 38, 42, 47, 52, 58, 64, 68,
    71, 74, 76, 78, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 94, 96, 98, 100,
];

/// Exact FF14 HQ probability `p_HQ(Q / Q_max) in [0.01, 1.00]`.
#[inline]
pub fn ff14_hq_prob(quality: u32, max_quality: u32) -> f64 {
    if max_quality == 0 {
        return 1.0;
    }
    let ratio = ((u64::from(quality.min(max_quality)) * 100) / u64::from(max_quality)) as usize;
    f64::from(FF14_HQ_LOOKUP[ratio.min(100)]) / 100.0
}

/// Evaluated episode metrics for unified scoring across all 4 objective types.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct EpisodeScore {
    /// Craft reached `progress >= max_progress` without breaking durability or error.
    pub progress_completed: bool,
    /// Craft succeeded in-game (for `HardThreshold`, also requires `quality >= min_quality`).
    pub in_game_completed: bool,
    /// Reached full target (`target_quality` / `min_quality` / top grade tier `grade_thresholds[2]`).
    pub target_success: bool,
    /// Reached at least minimum acceptable tier (`grade_thresholds[0]` / `min_quality`, or completed for HQ).
    pub any_tier_success: bool,
    /// Tier reached: `0` (none/failed), `1` (bronze/t1), `2` (silver/t2), `3` (gold/top/target).
    pub tier_reached: u8,
    /// Quality ratio `quality / max_quality` (0.0 if craft did not complete progress).
    pub quality_ratio: f64,
    /// FF14 HQ probability (when `can_hq && progress_completed`, else 0.0).
    pub hq_prob: f64,
    /// Unified scalar utility in `[0.0, 1.0]`.
    pub utility: f64,
}

#[allow(clippy::too_many_arguments)]
pub fn evaluate_episode_score(
    progress_completed: bool,
    quality: u32,
    max_quality: u32,
    min_quality: u32,
    target_quality: u32,
    grade_thresholds: [u32; 3],
    can_hq: bool,
    objective: ObjectiveType,
) -> EpisodeScore {
    if !progress_completed {
        return EpisodeScore {
            progress_completed: false,
            in_game_completed: false,
            target_success: false,
            any_tier_success: false,
            tier_reached: 0,
            quality_ratio: 0.0,
            hq_prob: 0.0,
            utility: 0.0,
        };
    }

    let quality_ratio = if max_quality == 0 {
        1.0
    } else {
        (f64::from(quality.min(max_quality)) / f64::from(max_quality)).clamp(0.0, 1.0)
    };
    let hq_prob = if can_hq {
        ff14_hq_prob(quality, max_quality)
    } else {
        0.0
    };

    match objective {
        ObjectiveType::HqMaxQuality => {
            let eff_target = if target_quality > 0 {
                target_quality
            } else {
                max_quality
            };
            let target_success = eff_target == 0 || quality >= eff_target;
            let tier_reached = if target_success { 3 } else { 0 };
            let utility = if can_hq {
                ff14_hq_prob(quality, max_quality)
            } else if target_success {
                1.0
            } else {
                quality_ratio
            };
            EpisodeScore {
                progress_completed: true,
                in_game_completed: true,
                target_success,
                any_tier_success: true,
                tier_reached,
                quality_ratio,
                hq_prob,
                utility,
            }
        }
        ObjectiveType::HardThreshold => {
            // Hard threshold (e.g. 7.55 Waterway min_quality=31500): below min_quality fails in-game!
            let req = if min_quality > 0 {
                min_quality
            } else {
                target_quality
            };
            let met = quality >= req;
            EpisodeScore {
                progress_completed: true,
                in_game_completed: met,
                target_success: met,
                any_tier_success: met,
                tier_reached: if met { 3 } else { 0 },
                quality_ratio,
                hq_prob,
                utility: if met { 1.0 } else { 0.0 },
            }
        }
        ObjectiveType::CollectableTiers | ObjectiveType::CosmicCollectable => {
            let t1 = grade_thresholds[0];
            let t2 = grade_thresholds[1];
            let t3 = grade_thresholds[2].max(target_quality);
            let tier_reached = if quality >= t3 {
                3
            } else if quality >= t2 {
                2
            } else if quality >= t1 {
                1
            } else {
                0
            };
            let any_tier_success = quality >= t1;
            let target_success = quality >= t3;
            // Unified 3-tier simplex utility: equal steps 1/3 each if 3 distinct tiers, else 1/2 each for 2 tiers
            let utility = if t1 == t2 && t2 == t3 {
                if quality >= t3 { 1.0 } else { 0.0 }
            } else if t2 == t3 {
                // 2-tier collectable (e.g., Resplendent / Splendorous)
                (if quality >= t1 { 0.5 } else { 0.0 }) + (if quality >= t3 { 0.5 } else { 0.0 })
            } else {
                let mut u = 0.0;
                if quality >= t1 {
                    u += 1.0 / 3.0;
                }
                if quality >= t2 {
                    u += 1.0 / 3.0;
                }
                if quality >= t3 {
                    u += 1.0 / 3.0;
                }
                u
            };
            EpisodeScore {
                progress_completed: true,
                in_game_completed: true,
                target_success,
                any_tier_success,
                tier_reached,
                quality_ratio,
                hq_prob,
                utility,
            }
        }
    }
}
