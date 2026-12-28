use serde::{Deserialize, Serialize};
use std::fmt;
use std::str::FromStr;

use crate::sim::condition::Condition;

pub const ACTION_COUNT: usize = 38;

/// All 38 authoritative FF14 2.x–7.x crafting actions defined by NDJSON Protocol v1:
/// 35 core actions + 3 extended actions (`FinalAppraisal`, `TrainedEye`, `MaterialMiracle`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Action {
    // 35 core actions
    MuscleMemory,
    Reflect,
    BasicSynthesis,
    CarefulSynthesis,
    Groundwork,
    RapidSynthesis,
    IntensiveSynthesis,
    PrudentSynthesis,
    BasicTouch,
    StandardTouch,
    AdvancedTouch,
    PrudentTouch,
    PreparatoryTouch,
    HastyTouch,
    DaringTouch,
    PreciseTouch,
    RefinedTouch,
    ByregotsBlessing,
    TrainedFinesse,
    DelicateSynthesis,
    Veneration,
    Innovation,
    GreatStrides,
    Manipulation,
    WasteNot,
    WasteNot2,
    MasterMend,
    ImmaculateMend,
    Observe,
    TricksOfTheTrade,
    HeartAndSoul,
    CarefulObservation,
    TrainedPerfection,
    QuickInnovation,
    StellarSteadyHand,
    // 3 extended actions
    FinalAppraisal,
    TrainedEye,
    MaterialMiracle,
}

impl Action {
    pub const ALL: [Self; ACTION_COUNT] = [
        Self::MuscleMemory,
        Self::Reflect,
        Self::BasicSynthesis,
        Self::CarefulSynthesis,
        Self::Groundwork,
        Self::RapidSynthesis,
        Self::IntensiveSynthesis,
        Self::PrudentSynthesis,
        Self::BasicTouch,
        Self::StandardTouch,
        Self::AdvancedTouch,
        Self::PrudentTouch,
        Self::PreparatoryTouch,
        Self::HastyTouch,
        Self::DaringTouch,
        Self::PreciseTouch,
        Self::RefinedTouch,
        Self::ByregotsBlessing,
        Self::TrainedFinesse,
        Self::DelicateSynthesis,
        Self::Veneration,
        Self::Innovation,
        Self::GreatStrides,
        Self::Manipulation,
        Self::WasteNot,
        Self::WasteNot2,
        Self::MasterMend,
        Self::ImmaculateMend,
        Self::Observe,
        Self::TricksOfTheTrade,
        Self::HeartAndSoul,
        Self::CarefulObservation,
        Self::TrainedPerfection,
        Self::QuickInnovation,
        Self::StellarSteadyHand,
        Self::FinalAppraisal,
        Self::TrainedEye,
        Self::MaterialMiracle,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::MuscleMemory => "MuscleMemory",
            Self::Reflect => "Reflect",
            Self::BasicSynthesis => "BasicSynthesis",
            Self::CarefulSynthesis => "CarefulSynthesis",
            Self::Groundwork => "Groundwork",
            Self::RapidSynthesis => "RapidSynthesis",
            Self::IntensiveSynthesis => "IntensiveSynthesis",
            Self::PrudentSynthesis => "PrudentSynthesis",
            Self::BasicTouch => "BasicTouch",
            Self::StandardTouch => "StandardTouch",
            Self::AdvancedTouch => "AdvancedTouch",
            Self::PrudentTouch => "PrudentTouch",
            Self::PreparatoryTouch => "PreparatoryTouch",
            Self::HastyTouch => "HastyTouch",
            Self::DaringTouch => "DaringTouch",
            Self::PreciseTouch => "PreciseTouch",
            Self::RefinedTouch => "RefinedTouch",
            Self::ByregotsBlessing => "ByregotsBlessing",
            Self::TrainedFinesse => "TrainedFinesse",
            Self::DelicateSynthesis => "DelicateSynthesis",
            Self::Veneration => "Veneration",
            Self::Innovation => "Innovation",
            Self::GreatStrides => "GreatStrides",
            Self::Manipulation => "Manipulation",
            Self::WasteNot => "WasteNot",
            Self::WasteNot2 => "WasteNot2",
            Self::MasterMend => "MasterMend",
            Self::ImmaculateMend => "ImmaculateMend",
            Self::Observe => "Observe",
            Self::TricksOfTheTrade => "TricksOfTheTrade",
            Self::HeartAndSoul => "HeartAndSoul",
            Self::CarefulObservation => "CarefulObservation",
            Self::TrainedPerfection => "TrainedPerfection",
            Self::QuickInnovation => "QuickInnovation",
            Self::StellarSteadyHand => "StellarSteadyHand",
            Self::FinalAppraisal => "FinalAppraisal",
            Self::TrainedEye => "TrainedEye",
            Self::MaterialMiracle => "MaterialMiracle",
        }
    }

    /// Exact FF14 7.x level requirement for every action.
    pub const fn level_requirement(self) -> u8 {
        match self {
            Self::BasicSynthesis | Self::MaterialMiracle => 1,
            Self::BasicTouch => 5,
            Self::MasterMend => 7,
            Self::RapidSynthesis | Self::HastyTouch => 9,
            Self::Observe | Self::TricksOfTheTrade => 13,
            Self::WasteNot | Self::Veneration => 15,
            Self::StandardTouch => 18,
            Self::GreatStrides => 21,
            Self::Innovation => 26,
            Self::FinalAppraisal => 42,
            Self::WasteNot2 => 47,
            Self::ByregotsBlessing => 50,
            Self::PreciseTouch => 53,
            Self::MuscleMemory => 54,
            Self::CarefulObservation => 55,
            Self::CarefulSynthesis => 62,
            Self::Manipulation => 65,
            Self::PrudentTouch => 66,
            Self::AdvancedTouch => 68,
            Self::Reflect => 69,
            Self::PreparatoryTouch => 71,
            Self::Groundwork => 72,
            Self::DelicateSynthesis => 76,
            Self::IntensiveSynthesis => 78,
            Self::TrainedEye => 80,
            Self::HeartAndSoul => 86,
            Self::PrudentSynthesis => 88,
            Self::TrainedFinesse | Self::StellarSteadyHand => 90,
            Self::RefinedTouch => 92,
            Self::QuickInnovation | Self::DaringTouch => 96,
            Self::ImmaculateMend => 98,
            Self::TrainedPerfection => 100,
        }
    }

    /// Whether this action advances the crafting step counter and ticks buffs.
    pub const fn advances_step(self) -> bool {
        !matches!(
            self,
            Self::HeartAndSoul
                | Self::CarefulObservation
                | Self::QuickInnovation
                | Self::FinalAppraisal
                | Self::MaterialMiracle
        )
    }

    /// Whether this action triggers a new condition roll.
    /// Non-step actions EXCEPT `CarefulObservation` and `MaterialMiracle` leave condition unchanged.
    pub const fn rolls_condition(self) -> bool {
        self.advances_step() || matches!(self, Self::CarefulObservation | Self::MaterialMiracle)
    }

    pub const fn is_progress_action(self) -> bool {
        matches!(
            self,
            Self::MuscleMemory
                | Self::BasicSynthesis
                | Self::CarefulSynthesis
                | Self::Groundwork
                | Self::RapidSynthesis
                | Self::IntensiveSynthesis
                | Self::PrudentSynthesis
                | Self::DelicateSynthesis
        )
    }

    pub const fn is_quality_action(self) -> bool {
        matches!(
            self,
            Self::Reflect
                | Self::BasicTouch
                | Self::StandardTouch
                | Self::AdvancedTouch
                | Self::PrudentTouch
                | Self::PreparatoryTouch
                | Self::HastyTouch
                | Self::DaringTouch
                | Self::PreciseTouch
                | Self::RefinedTouch
                | Self::ByregotsBlessing
                | Self::TrainedFinesse
                | Self::DelicateSynthesis
                | Self::TrainedEye
        )
    }

    /// Base durability cost before Waste Not / Sturdy / Trained Perfection.
    pub const fn base_durability_cost(self) -> u16 {
        match self {
            Self::MuscleMemory
            | Self::Reflect
            | Self::BasicSynthesis
            | Self::CarefulSynthesis
            | Self::RapidSynthesis
            | Self::IntensiveSynthesis
            | Self::BasicTouch
            | Self::StandardTouch
            | Self::AdvancedTouch
            | Self::HastyTouch
            | Self::DaringTouch
            | Self::PreciseTouch
            | Self::RefinedTouch
            | Self::ByregotsBlessing
            | Self::DelicateSynthesis => 10,
            Self::Groundwork | Self::PreparatoryTouch => 20,
            Self::PrudentSynthesis | Self::PrudentTouch => 5,
            // TrainedEye, TrainedFinesse, buffs, mends, duty actions cost 0 durability
            _ => 0,
        }
    }

    /// Base success rate (0..=100).
    pub const fn base_success_rate(self) -> u8 {
        match self {
            Self::RapidSynthesis => 50,
            Self::HastyTouch | Self::DaringTouch => 60,
            _ => 100,
        }
    }

    /// Effective success rate given condition (`Centered` +25%) and `StellarSteadyHand` (+50%, capped 100%).
    pub const fn success_rate(self, condition: Condition, steady_hand_left: u8) -> u8 {
        let base = self.base_success_rate();
        if base >= 100 {
            return 100;
        }
        let cond_bonus = if matches!(condition, Condition::Centered) {
            25
        } else {
            0
        };
        let steady_bonus = if steady_hand_left > 0 { 50 } else { 0 };
        let total = base + cond_bonus + steady_bonus;
        if total > 100 { 100 } else { total }
    }

    /// In-game macro animation duration in seconds (used to tick `MaterialMiracle` 45s timer).
    pub const fn animation_seconds(self) -> u8 {
        match self {
            Self::WasteNot
            | Self::WasteNot2
            | Self::Veneration
            | Self::Innovation
            | Self::GreatStrides
            | Self::Manipulation
            | Self::MasterMend
            | Self::ImmaculateMend
            | Self::Observe
            | Self::TricksOfTheTrade
            | Self::FinalAppraisal
            | Self::HeartAndSoul
            | Self::CarefulObservation
            | Self::TrainedPerfection
            | Self::QuickInnovation
            | Self::StellarSteadyHand
            | Self::MaterialMiracle => 2,
            _ => 3,
        }
    }
}

impl fmt::Display for Action {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Action {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "MuscleMemory" => Ok(Self::MuscleMemory),
            "Reflect" => Ok(Self::Reflect),
            "BasicSynthesis" => Ok(Self::BasicSynthesis),
            "CarefulSynthesis" => Ok(Self::CarefulSynthesis),
            "Groundwork" => Ok(Self::Groundwork),
            "RapidSynthesis" => Ok(Self::RapidSynthesis),
            "IntensiveSynthesis" => Ok(Self::IntensiveSynthesis),
            "PrudentSynthesis" => Ok(Self::PrudentSynthesis),
            "BasicTouch" => Ok(Self::BasicTouch),
            "StandardTouch" => Ok(Self::StandardTouch),
            "AdvancedTouch" => Ok(Self::AdvancedTouch),
            "PrudentTouch" => Ok(Self::PrudentTouch),
            "PreparatoryTouch" => Ok(Self::PreparatoryTouch),
            "HastyTouch" => Ok(Self::HastyTouch),
            "DaringTouch" => Ok(Self::DaringTouch),
            "PreciseTouch" => Ok(Self::PreciseTouch),
            "RefinedTouch" => Ok(Self::RefinedTouch),
            "ByregotsBlessing" => Ok(Self::ByregotsBlessing),
            "TrainedFinesse" => Ok(Self::TrainedFinesse),
            "DelicateSynthesis" => Ok(Self::DelicateSynthesis),
            "Veneration" => Ok(Self::Veneration),
            "Innovation" => Ok(Self::Innovation),
            "GreatStrides" => Ok(Self::GreatStrides),
            "Manipulation" => Ok(Self::Manipulation),
            "WasteNot" => Ok(Self::WasteNot),
            "WasteNot2" => Ok(Self::WasteNot2),
            "MasterMend" => Ok(Self::MasterMend),
            "ImmaculateMend" => Ok(Self::ImmaculateMend),
            "Observe" => Ok(Self::Observe),
            "TricksOfTheTrade" => Ok(Self::TricksOfTheTrade),
            "HeartAndSoul" => Ok(Self::HeartAndSoul),
            "CarefulObservation" => Ok(Self::CarefulObservation),
            "TrainedPerfection" => Ok(Self::TrainedPerfection),
            "QuickInnovation" => Ok(Self::QuickInnovation),
            "StellarSteadyHand" => Ok(Self::StellarSteadyHand),
            "FinalAppraisal" => Ok(Self::FinalAppraisal),
            "TrainedEye" => Ok(Self::TrainedEye),
            "MaterialMiracle" => Ok(Self::MaterialMiracle),
            _ => Err(format!("unknown protocol action: {s}")),
        }
    }
}
