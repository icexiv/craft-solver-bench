use anyhow::{Result, anyhow};
use serde::{Deserialize, Serialize};

use crate::mission::dataset::{MissionType, RecipeRole};
use crate::protocol::SolverCapabilities;

/// Requested mission policy CLI option (`--mission-policy`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "snake_case")]
#[value(rename_all = "snake_case")]
pub enum MissionPolicy {
    /// Use `native` if the adapter advertises `capabilities.mission_context == true`, otherwise `passthrough`.
    #[default]
    Auto,
    /// Require Protocol v2 native mission support (`mission_start`/`mission_end`/`mission_context`).
    Native,
    /// Wrapped v1 baseline: forward all remaining mission duty charges to each craft unmodified.
    Passthrough,
    /// Wrapped v1 uniform cap: split remaining charges evenly across remaining crafts (min 1 per craft on timed 3-stage).
    #[value(alias = "even-cap")]
    EvenCap,
    /// Wrapped v1 chain/multi ablation: allow charges on Craft #1 / intermediate only; 0 on Craft #2+ / final.
    #[value(alias = "cap-first")]
    CapFirst,
    /// Wrapped v1 chain/multi ablation: withhold charges on Craft #1 / intermediate; allow remaining charges on Craft #2+ / final.
    #[value(alias = "cap-second")]
    CapSecond,
    /// Wrapped v1 zero-duty lower bound: force 0 duty charges on every craft.
    #[value(alias = "zero-duty")]
    ZeroDuty,
}

impl MissionPolicy {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Native => "native",
            Self::Passthrough => "passthrough",
            Self::EvenCap => "even_cap",
            Self::CapFirst => "cap_first",
            Self::CapSecond => "cap_second",
            Self::ZeroDuty => "zero_duty",
        }
    }
}

/// Resolved concrete policy active for a mission benchmark run.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EffectiveMissionPolicy {
    Native,
    Passthrough,
    EvenCap,
    CapFirst,
    CapSecond,
    ZeroDuty,
}

impl EffectiveMissionPolicy {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Native => "native",
            Self::Passthrough => "passthrough",
            Self::EvenCap => "even_cap",
            Self::CapFirst => "cap_first",
            Self::CapSecond => "cap_second",
            Self::ZeroDuty => "zero_duty",
        }
    }

    pub const fn is_native(self) -> bool {
        matches!(self, Self::Native)
    }

    pub fn resolve(requested: MissionPolicy, caps: SolverCapabilities) -> Result<Self> {
        match requested {
            MissionPolicy::Auto => {
                if caps.mission_context {
                    Ok(Self::Native)
                } else {
                    Ok(Self::Passthrough)
                }
            }
            MissionPolicy::Native => {
                if caps.mission_context {
                    Ok(Self::Native)
                } else {
                    Err(anyhow!(
                        "--mission-policy=native requested, but adapter does not advertise capabilities.mission_context=true"
                    ))
                }
            }
            MissionPolicy::Passthrough => Ok(Self::Passthrough),
            MissionPolicy::EvenCap => Ok(Self::EvenCap),
            MissionPolicy::CapFirst => Ok(Self::CapFirst),
            MissionPolicy::CapSecond => Ok(Self::CapSecond),
            MissionPolicy::ZeroDuty => Ok(Self::ZeroDuty),
        }
    }
}

/// Determine how many duty action charges are exposed to the solver for the current craft attempt.
///
/// The returned count is always `<= remaining_duty_charges`.
pub fn allocate_craft_charges(
    policy: EffectiveMissionPolicy,
    mission_type: MissionType,
    recipe_role: RecipeRole,
    craft_attempt_idx: usize,
    remaining_duty_charges: u8,
    remaining_crafts_est: u32,
) -> u8 {
    if remaining_duty_charges == 0 {
        return 0;
    }
    match policy {
        EffectiveMissionPolicy::Native | EffectiveMissionPolicy::Passthrough => {
            remaining_duty_charges
        }
        EffectiveMissionPolicy::ZeroDuty => 0,
        EffectiveMissionPolicy::EvenCap => match mission_type {
            MissionType::ScoreTimed3Stage => remaining_duty_charges.min(1),
            MissionType::FixedChain | MissionType::FixedMulti | MissionType::LimitedMultiScore => {
                let denom = remaining_crafts_est.clamp(1, u32::from(u8::MAX)) as u8;
                let share = remaining_duty_charges.div_ceil(denom).max(1);
                remaining_duty_charges.min(share)
            }
        },
        EffectiveMissionPolicy::CapFirst => match mission_type {
            MissionType::FixedChain => {
                if recipe_role == RecipeRole::Intermediate {
                    remaining_duty_charges
                } else {
                    0
                }
            }
            MissionType::FixedMulti
            | MissionType::LimitedMultiScore
            | MissionType::ScoreTimed3Stage => {
                if craft_attempt_idx == 0 {
                    remaining_duty_charges
                } else {
                    0
                }
            }
        },
        EffectiveMissionPolicy::CapSecond => match mission_type {
            MissionType::FixedChain => {
                if recipe_role == RecipeRole::Final {
                    remaining_duty_charges
                } else {
                    0
                }
            }
            MissionType::FixedMulti
            | MissionType::LimitedMultiScore
            | MissionType::ScoreTimed3Stage => {
                if craft_attempt_idx >= 1 {
                    remaining_duty_charges
                } else {
                    0
                }
            }
        },
    }
}
