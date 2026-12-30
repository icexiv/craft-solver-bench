pub mod dataset;
pub mod dp;
pub mod engine;
pub mod policy;
pub mod rng;
pub mod scoring;
pub mod sweep;

pub use dataset::{
    MissionDatasetFile, MissionDutyActionKind, MissionEntry, MissionRecipeEntry,
    MissionResolutionOptions, MissionStageSpec, MissionType, RecipeRole, ResolvedMission,
    ResolvedMissionRecipe, TimingModelKind, TimingModelSpec,
};
pub use dp::{
    CosmicDpGroupSummary, CosmicDpMeta, CosmicDpMissionResult, CosmicDpPolicyBlock, CosmicDpReport,
    CosmicDpReportSummary, CosmicDpTimingBlock, DpPolicyKind, DpTimingView,
    evaluate_cosmic_sweep_dp,
};
pub use engine::{
    CraftEpisodeTrace, IllegalActionEvent, MissionBenchmarkReport, MissionEpisodeRecord,
    MissionGroupSummary, MissionOutcome, MissionRecipeStats, MissionReportMeta,
    MissionReportSummary, MissionResult, MissionRunConfig, run_mission_benchmark,
};
pub use policy::{EffectiveMissionPolicy, MissionPolicy, allocate_craft_charges};
pub use rng::{
    MISSION_ENV_SEED_DOMAIN, MISSION_HQ_ROLL_SEED_DOMAIN, MISSION_SOLVER_SEED_DOMAIN,
    derive_mission_attempt_seeds, derive_mission_episode_seed, derive_mission_hq_roll_seed,
};
pub use scoring::{
    BaseCompletionMode, ItemEvalKind, MissionRank, ScoringRule, compute_collectability_tiers,
    evaluate_hq_roll, evaluate_standard_rank, score_item,
};
pub use sweep::{
    CosmicSweepCaseResult, CosmicSweepConfig, CosmicSweepEpisode, CosmicSweepMeta,
    CosmicSweepReport, PlannedSweepCase, ReusedMacroEntry, SWEEP_ENV_SEED_DOMAIN,
    SWEEP_SOLVER_SEED_DOMAIN, derive_sweep_cases, derive_sweep_episode_seeds,
    format_sweep_case_key, run_cosmic_sweep, sweep_max_charges_for_mission,
};
