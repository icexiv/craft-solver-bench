use std::sync::Arc;
use std::time::Instant;

use craft_rl::{
    AUTO_SPEED_PREF_FLOOR, CollectibleGoalMode, ExpertOnlineSolver, ExpertSolverConfig,
    ExpertSolverEngine, HeuristicEvaluator, MlpPolicyValueEvaluator, PolicyValueEvaluator,
    SpeedPreferenceMode, action_canonical_name, compute_auto_speed_pref,
};
use craft_sim::{EXPERT_ACTION_COUNT, ExpertAction, ExpertRecipeSpec, ExpertState};

use crate::protocol::parse_action_name;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AdapterEngine {
    PureRl,
    ShDet,
    Puct,
    Heuristic,
}

impl AdapterEngine {
    pub fn parse(raw: &str) -> Result<Self, String> {
        let norm: String = raw
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
            .map(|c| c.to_ascii_lowercase())
            .collect();
        match norm.as_str() {
            "pure-rl" | "pure_rl" | "purerl" => Ok(Self::PureRl),
            "sh-det" | "sh_det" | "shdet" | "rl-sh-det" | "rl_sh_det" => Ok(Self::ShDet),
            "puct" | "rl-puct" | "rl_puct" => Ok(Self::Puct),
            "heuristic" | "heuristic-mcts" | "heuristic_mcts" => Ok(Self::Heuristic),
            _ => Err(format!(
                "invalid --engine '{raw}', expected one of: pure-rl | sh-det | puct | heuristic"
            )),
        }
    }

    pub const fn solver_id(self) -> &'static str {
        match self {
            Self::PureRl => "icexiv-pure-rl",
            Self::ShDet => "icexiv-sh-det",
            Self::Puct => "icexiv-puct",
            Self::Heuristic => "icexiv-heuristic",
        }
    }

    pub const fn solver_name(self) -> &'static str {
        match self {
            Self::PureRl => "icexiv-craft (Pure RL)",
            Self::ShDet => "icexiv-craft (RL + SH-Det)",
            Self::Puct => "icexiv-craft (RL + PUCT)",
            Self::Heuristic => "icexiv-craft (Heuristic MCTS)",
        }
    }

    pub const fn requires_weights(self) -> bool {
        matches!(self, Self::PureRl | Self::ShDet | Self::Puct)
    }

    pub const fn to_craft_rl(self) -> ExpertSolverEngine {
        match self {
            Self::PureRl => ExpertSolverEngine::PureRl,
            Self::ShDet => ExpertSolverEngine::RlShDet,
            Self::Puct => ExpertSolverEngine::RlPuct,
            Self::Heuristic => ExpertSolverEngine::HeuristicMcts,
        }
    }
}

pub fn parse_speed_pref(raw: &str) -> Result<SpeedPreferenceMode, String> {
    let trimmed = raw.trim();
    if trimmed.eq_ignore_ascii_case("auto") {
        return Ok(SpeedPreferenceMode::Auto);
    }
    let v: f32 = trimmed.parse().map_err(|_| {
        format!("invalid --speed-pref '{raw}', expected 'auto' or a float in 0.0..=1.0")
    })?;
    if !v.is_finite() || !(0.0..=1.0).contains(&v) {
        return Err(format!(
            "invalid --speed-pref '{raw}', expected 'auto' or a float in 0.0..=1.0"
        ));
    }
    Ok(SpeedPreferenceMode::Manual(v))
}

pub fn parse_collectible_goal(raw: &str) -> Result<CollectibleGoalMode, String> {
    let norm: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
        .map(|c| c.to_ascii_lowercase())
        .collect();
    match norm.as_str() {
        "multi-tier" | "multi_tier" | "multitier" => Ok(CollectibleGoalMode::MultiTier),
        "top-tier" | "top_tier" | "toptier" => Ok(CollectibleGoalMode::TopTier),
        _ => Err(format!(
            "invalid --collectible-goal '{raw}', expected one of: multi-tier | top-tier"
        )),
    }
}

#[derive(Debug, Clone)]
pub struct SolveRequestParams {
    pub engine: AdapterEngine,
    pub budget_ms: u64,
    pub max_sims: Option<u32>,
    pub threads: usize,
    pub speed_pref: SpeedPreferenceMode,
    pub max_steps_limit: Option<u16>,
    pub collectible_goal: CollectibleGoalMode,
    pub enable_tree_reuse: bool,
    pub enable_adaptive_time: bool,
    pub reset_seed_each_step: bool,
    pub sh_det_c_scale: Option<f32>,
    pub seed: u64,
}

impl Default for SolveRequestParams {
    fn default() -> Self {
        Self {
            engine: AdapterEngine::ShDet,
            budget_ms: 50,
            max_sims: None,
            threads: 1,
            speed_pref: SpeedPreferenceMode::Auto,
            max_steps_limit: None,
            collectible_goal: CollectibleGoalMode::MultiTier,
            enable_tree_reuse: true,
            enable_adaptive_time: true,
            reset_seed_each_step: true,
            sh_det_c_scale: None,
            seed: 0x5EED_CAFE_1234_5678,
        }
    }
}

pub struct CachedSolver {
    pub solver: ExpertOnlineSolver,
    pub sh_det_c_scale_override: Option<f32>,
}

#[derive(Debug, Clone)]
pub struct StepDecision {
    pub action: String,
    pub solve_wall_us: u64,
    pub iterations: u64,
}

/// Build an `ExpertOnlineSolver` WITHOUT blindly overriding `ShDetConfig`:
/// calling `with_sh_det_config(ShDetConfig::default())` sets `sh_det_explicit = true`
/// and would clobber `ICXV abi=1`'s automatic `c_scale = 0.30` back to `1.0`!
/// Only patch `effective_sh_det_config()` when `max_sims` or `sh_det_c_scale` is explicitly set.
pub fn build_solver(
    effective_engine: ExpertSolverEngine,
    neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    config: ExpertSolverConfig,
    params: &SolveRequestParams,
) -> ExpertOnlineSolver {
    let mut solver = ExpertOnlineSolver::with_engine(effective_engine, neural.cloned(), config);
    if effective_engine == ExpertSolverEngine::RlShDet
        && (params.max_sims.is_some() || params.sh_det_c_scale.is_some())
    {
        let mut eff = solver.effective_sh_det_config();
        if let Some(ms) = params.max_sims {
            eff.max_sims = Some(ms);
        }
        if let Some(cs) = params.sh_det_c_scale {
            eff.c_scale = cs;
        }
        solver = solver.with_sh_det_config(eff);
    }
    solver
}

fn solver_matches_config(
    cached: &CachedSolver,
    effective_engine: ExpertSolverEngine,
    config: &ExpertSolverConfig,
    params: &SolveRequestParams,
) -> bool {
    let existing = &cached.solver;
    let cfg = existing.config();
    let sh_match = if effective_engine == ExpertSolverEngine::RlShDet {
        let eff = existing.effective_sh_det_config();
        let c_scale_match = match (cached.sh_det_c_scale_override, params.sh_det_c_scale) {
            (None, None) => true,
            (Some(a), Some(b)) => (a - b).abs() < 1e-6,
            _ => false,
        };
        eff.max_sims == params.max_sims && c_scale_match
    } else {
        true
    };
    existing.effective_engine() == effective_engine
        && cfg.budget_ms == config.budget_ms
        && cfg.num_threads == config.num_threads
        && cfg.top_k == config.top_k
        && cfg.speed_preference == config.speed_preference
        && cfg.max_steps_limit == config.max_steps_limit
        && cfg.collectible_goal_mode == config.collectible_goal_mode
        && cfg.enable_tree_reuse == config.enable_tree_reuse
        && cfg.enable_adaptive_time == config.enable_adaptive_time
        && sh_match
}

pub fn solve_step(
    state: &ExpertState,
    spec: &ExpertRecipeSpec,
    legal_actions_raw: &[String],
    neural: Option<&Arc<MlpPolicyValueEvaluator>>,
    params: &SolveRequestParams,
    persistent_solver: &mut Option<CachedSolver>,
) -> Result<StepDecision, String> {
    let start = Instant::now();

    // Build stack-allocated mapping from ExpertAction -> exact legal action string provided by the runner.
    // All 38 actions (including FinalAppraisal / TrainedEye / MaterialMiracle) are mapped with 0 heap allocs.
    let mut allowed_names: [Option<&str>; EXPERT_ACTION_COUNT] = [None; EXPERT_ACTION_COUNT];
    let mut allowed_actions: [ExpertAction; EXPERT_ACTION_COUNT] =
        [ExpertAction::MuscleMemory; EXPERT_ACTION_COUNT];
    let mut allowed_len: usize = 0;
    for raw in legal_actions_raw {
        if let Some(act) = parse_action_name(raw) {
            let idx = act.bit_index() as usize;
            if allowed_names[idx].is_none() {
                allowed_names[idx] = Some(raw.as_str());
                allowed_actions[allowed_len] = act;
                allowed_len += 1;
            }
        }
    }
    let allowed_slice = &allowed_actions[..allowed_len];

    // If runner didn't send legal_actions (defensive), fall back to craft-sim legal actions.
    let enforce_runner_legal = !legal_actions_raw.is_empty();

    // Trivial single-action shortcut when only 1 intersected action is legal.
    if enforce_runner_legal && allowed_len == 1 {
        let act = allowed_actions[0];
        let name = resolve_output_name(act, &allowed_names);
        return Ok(StepDecision {
            action: name,
            solve_wall_us: start.elapsed().as_micros() as u64,
            iterations: 0,
        });
    }

    // Extreme fallback: runner's legal_actions has ZERO overlap with our 38 actions.
    if enforce_runner_legal && allowed_len == 0 {
        return Ok(StepDecision {
            action: legal_actions_raw[0].clone(),
            solve_wall_us: start.elapsed().as_micros() as u64,
            iterations: 0,
        });
    }

    let zero_budget =
        (params.budget_ms == 0 && params.max_sims.is_none()) || params.max_sims == Some(0);

    // Zero-budget fast path:
    // - For PureRl / ShDet(0ms) / Puct(0ms): run PureRl (0 search, <50us).
    // - For Heuristic(0ms): evaluate HeuristicEvaluator directly (0 search).
    if params.engine == AdapterEngine::Heuristic && zero_budget {
        let fallback_legal;
        let legal_for_eval: &[ExpertAction] = if enforce_runner_legal {
            allowed_slice
        } else {
            fallback_legal = craft_sim::ExpertSim::legal_actions(state, spec);
            &fallback_legal
        };
        let eval = HeuristicEvaluator.evaluate(state, spec, legal_for_eval);
        let best_act = eval
            .priors
            .into_iter()
            .max_by(|a, b| a.1.total_cmp(&b.1))
            .map(|(a, _)| a)
            .or_else(|| legal_for_eval.first().copied())
            .ok_or_else(|| "no_legal_actions_available".to_string())?;
        let action_name = resolve_output_name(best_act, &allowed_names);
        return Ok(StepDecision {
            action: action_name,
            solve_wall_us: start.elapsed().as_micros() as u64,
            iterations: 0,
        });
    }

    let is_temporary_zero_budget_override =
        zero_budget && params.engine.requires_weights() && params.engine != AdapterEngine::PureRl;
    let effective_engine = if zero_budget && params.engine.requires_weights() {
        ExpertSolverEngine::PureRl
    } else {
        params.engine.to_craft_rl()
    };

    let config = ExpertSolverConfig {
        budget_ms: params.budget_ms,
        num_threads: params.threads.max(1),
        top_k: EXPERT_ACTION_COUNT,
        seed: params.seed,
        speed_preference: params.speed_pref.normalized(),
        max_steps_limit: params.max_steps_limit,
        collectible_goal_mode: params.collectible_goal,
        enable_tree_reuse: params.enable_tree_reuse,
        enable_adaptive_time: params.enable_adaptive_time,
        ..ExpertSolverConfig::default()
    };

    let out = if is_temporary_zero_budget_override {
        // Keep any persistent search tree intact when a single step overrides budget_ms=0.
        let tmp_solver = build_solver(effective_engine, neural, config, params);
        tmp_solver.solve(state, spec)
    } else {
        let need_rebuild = !matches!(
            persistent_solver.as_ref(),
            Some(existing) if solver_matches_config(existing, effective_engine, &config, params)
        );
        if need_rebuild {
            *persistent_solver = Some(CachedSolver {
                solver: build_solver(effective_engine, neural, config, params),
                sh_det_c_scale_override: params.sh_det_c_scale,
            });
        } else if params.reset_seed_each_step
            && let Some(existing) = persistent_solver.as_mut()
        {
            existing.solver.set_seed(params.seed);
        }
        persistent_solver
            .as_ref()
            .expect("persistent solver initialized")
            .solver
            .solve(state, spec)
    };

    // Strictly filter recommendations to the intersection with runner's `legal_actions`.
    for rec in &out.recommendations {
        if !enforce_runner_legal || allowed_names[rec.action.bit_index() as usize].is_some() {
            return Ok(StepDecision {
                action: resolve_output_name(rec.action, &allowed_names),
                solve_wall_us: start.elapsed().as_micros() as u64,
                iterations: out.simulations,
            });
        }
    }

    // Fallback if solver recommendations had no overlap with runner's `legal_actions`
    // (e.g., subtle rule boundary difference): directly score `allowed_slice`.
    if let Some(net) = neural {
        let u_eff = match params.speed_pref.normalized() {
            SpeedPreferenceMode::Auto => {
                let probe = net.evaluate_detailed_with_speed(
                    state,
                    spec,
                    allowed_slice,
                    AUTO_SPEED_PREF_FLOOR,
                );
                compute_auto_speed_pref(probe.value)
            }
            SpeedPreferenceMode::Manual(u) => u,
        };
        let eval = net.evaluate_detailed_with_speed(state, spec, allowed_slice, u_eff);
        if let Some((best_act, _)) = eval
            .priors
            .into_iter()
            .max_by(|a, b| a.1.total_cmp(&b.1))
        {
            return Ok(StepDecision {
                action: resolve_output_name(best_act, &allowed_names),
                solve_wall_us: start.elapsed().as_micros() as u64,
                iterations: out.simulations,
            });
        }
    }

    let heur = HeuristicEvaluator.evaluate(state, spec, allowed_slice);
    let best_act = heur
        .priors
        .into_iter()
        .max_by(|a, b| a.1.total_cmp(&b.1))
        .map(|(a, _)| a)
        .or_else(|| allowed_slice.first().copied())
        .ok_or_else(|| "no_legal_actions_available".to_string())?;

    Ok(StepDecision {
        action: resolve_output_name(best_act, &allowed_names),
        solve_wall_us: start.elapsed().as_micros() as u64,
        iterations: out.simulations,
    })
}

#[inline]
fn resolve_output_name(
    action: ExpertAction,
    allowed_names: &[Option<&str>; EXPERT_ACTION_COUNT],
) -> String {
    allowed_names[action.bit_index() as usize]
        .map(str::to_owned)
        .unwrap_or_else(|| action_canonical_name(action).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use craft_sim::{CrafterProfile, damaged_waterway_component_preset};
    use std::path::PathBuf;

    #[test]
    fn parses_collectible_goal_modes() {
        assert_eq!(
            parse_collectible_goal("multi-tier").unwrap(),
            CollectibleGoalMode::MultiTier
        );
        assert_eq!(
            parse_collectible_goal("multi_tier").unwrap(),
            CollectibleGoalMode::MultiTier
        );
        assert_eq!(
            parse_collectible_goal("top-tier").unwrap(),
            CollectibleGoalMode::TopTier
        );
        assert_eq!(
            parse_collectible_goal("top_tier").unwrap(),
            CollectibleGoalMode::TopTier
        );
        assert!(parse_collectible_goal("invalid").is_err());
    }

    #[test]
    fn legal_actions_preserves_all_38_actions_including_extended_3() {
        let prof = CrafterProfile {
            level: 100,
            craftsmanship: 5855,
            control: 5424,
            cp: 776,
            manipulation: true,
            heart_and_soul: true,
            quick_innovation: true,
            food: None,
            potion: None,
            splendorous_good_bonus: false,
        };
        let mut spec = damaged_waterway_component_preset(&prof);
        spec.is_expert = false;
        spec.recipe_job_level = 90;
        spec.material_miracle_charges = 2;
        let state = ExpertState::initial(&spec);

        // Restrict legal actions strictly to the 3 newly added 38-action extensions
        let legal = vec![
            "FinalAppraisal".to_string(),
            "TrainedEye".to_string(),
            "MaterialMiracle".to_string(),
        ];
        let params = SolveRequestParams {
            engine: AdapterEngine::Heuristic,
            budget_ms: 0,
            max_sims: None,
            threads: 1,
            speed_pref: SpeedPreferenceMode::Auto,
            max_steps_limit: None,
            collectible_goal: CollectibleGoalMode::MultiTier,
            enable_tree_reuse: true,
            enable_adaptive_time: true,
            reset_seed_each_step: true,
            sh_det_c_scale: None,
            seed: 42,
        };
        let mut solver = None;
        let dec = solve_step(&state, &spec, &legal, None, &params, &mut solver).unwrap();
        assert_eq!(
            dec.action, "TrainedEye",
            "expected TrainedEye to be preserved and selected on Lv100 vs Lv90 non-expert, got {}",
            dec.action
        );
    }

    #[test]
    fn persistent_solver_reuses_instance_and_rebuilds_only_on_config_change() {
        let prof = CrafterProfile {
            level: 100,
            craftsmanship: 5855,
            control: 5424,
            cp: 776,
            manipulation: true,
            heart_and_soul: true,
            quick_innovation: true,
            food: None,
            potion: None,
            splendorous_good_bonus: false,
        };
        let spec = damaged_waterway_component_preset(&prof);
        let state = ExpertState::initial(&spec);
        let legal = vec![
            "MuscleMemory".to_string(),
            "Reflect".to_string(),
            "BasicSynthesis".to_string(),
        ];

        let mut params = SolveRequestParams {
            engine: AdapterEngine::Heuristic,
            budget_ms: 10,
            max_sims: None,
            threads: 1,
            speed_pref: SpeedPreferenceMode::Auto,
            max_steps_limit: None,
            collectible_goal: CollectibleGoalMode::MultiTier,
            enable_tree_reuse: true,
            enable_adaptive_time: true,
            reset_seed_each_step: true,
            sh_det_c_scale: None,
            seed: 101,
        };

        let mut solver: Option<CachedSolver> = None;
        let _ = solve_step(&state, &spec, &legal, None, &params, &mut solver).unwrap();
        let first_seed = solver.as_ref().expect("created").solver.config().seed;
        assert_eq!(first_seed, 101);
        assert_eq!(
            solver.as_ref().unwrap().solver.config().max_steps_limit,
            None
        );
        assert_eq!(
            solver
                .as_ref()
                .unwrap()
                .solver
                .config()
                .collectible_goal_mode,
            CollectibleGoalMode::MultiTier
        );
        assert!(solver.as_ref().unwrap().solver.config().enable_tree_reuse);
        assert!(solver.as_ref().unwrap().solver.config().enable_adaptive_time);

        // Seed-only change must reuse without rebuilding
        params.seed = 202;
        let same_cfg = ExpertSolverConfig {
            budget_ms: params.budget_ms,
            num_threads: params.threads,
            top_k: EXPERT_ACTION_COUNT,
            seed: params.seed,
            speed_preference: params.speed_pref.normalized(),
            max_steps_limit: None,
            collectible_goal_mode: params.collectible_goal,
            enable_tree_reuse: params.enable_tree_reuse,
            enable_adaptive_time: params.enable_adaptive_time,
            ..ExpertSolverConfig::default()
        };
        assert!(
            solver_matches_config(
                solver.as_ref().unwrap(),
                ExpertSolverEngine::HeuristicMcts,
                &same_cfg,
                &params,
            ),
            "seed-only change should not trigger solver rebuild"
        );
        let _ = solve_step(&state, &spec, &legal, None, &params, &mut solver).unwrap();
        assert_eq!(solver.as_ref().unwrap().solver.config().seed, 202);

        // Changing collectible_goal / speed_pref / adaptive_time must trigger rebuild
        params.collectible_goal = CollectibleGoalMode::TopTier;
        params.speed_pref = SpeedPreferenceMode::Manual(0.75);
        params.enable_adaptive_time = false;
        params.seed = 404;
        let _ = solve_step(&state, &spec, &legal, None, &params, &mut solver).unwrap();
        let cfg = solver.as_ref().unwrap().solver.config();
        assert_eq!(cfg.seed, 404);
        assert_eq!(cfg.collectible_goal_mode, CollectibleGoalMode::TopTier);
        assert_eq!(cfg.speed_preference, SpeedPreferenceMode::Manual(0.75));
        assert!(!cfg.enable_adaptive_time);
    }

    #[test]
    fn icxv_sh_det_preserves_c_scale_030_by_default_and_with_max_sims() {
        let model_path = std::env::var("ICEXIV_CRAFT_WEIGHTS")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .join("../../solvers/icexiv-craft/weights/craft-rl-v1-1231.icxv")
            });
        if !model_path.is_file() {
            return;
        }
        let eval = Arc::new(
            MlpPolicyValueEvaluator::load_from_file(&model_path).expect("load ICXV model"),
        );

        let base_cfg = ExpertSolverConfig {
            budget_ms: 20,
            num_threads: 1,
            top_k: EXPERT_ACTION_COUNT,
            ..ExpertSolverConfig::default()
        };

        // Case 1: default SH-Det (max_sims=None, sh_det_c_scale=None) => c_scale == 0.30
        let params_default = SolveRequestParams {
            engine: AdapterEngine::ShDet,
            budget_ms: 20,
            max_sims: None,
            sh_det_c_scale: None,
            ..SolveRequestParams::default()
        };
        let s1 = build_solver(
            ExpertSolverEngine::RlShDet,
            Some(&eval),
            base_cfg.clone(),
            &params_default,
        );
        assert!(
            (s1.effective_sh_det_config().c_scale - 0.30).abs() < 1e-6,
            "expected ICXV default c_scale=0.30, got {}",
            s1.effective_sh_det_config().c_scale
        );
        assert_eq!(s1.effective_sh_det_config().max_sims, None);

        // Case 2: SH-Det with max_sims=Some(64), sh_det_c_scale=None => MUST STILL keep c_scale == 0.30!
        let params_sims = SolveRequestParams {
            engine: AdapterEngine::ShDet,
            budget_ms: 20,
            max_sims: Some(64),
            sh_det_c_scale: None,
            ..SolveRequestParams::default()
        };
        let s2 = build_solver(
            ExpertSolverEngine::RlShDet,
            Some(&eval),
            base_cfg.clone(),
            &params_sims,
        );
        assert!(
            (s2.effective_sh_det_config().c_scale - 0.30).abs() < 1e-6,
            "expected ICXV c_scale=0.30 even with max_sims=Some(64), got {}",
            s2.effective_sh_det_config().c_scale
        );
        assert_eq!(s2.effective_sh_det_config().max_sims, Some(64));

        // Case 3: explicit c_scale override
        let params_override = SolveRequestParams {
            engine: AdapterEngine::ShDet,
            budget_ms: 20,
            max_sims: None,
            sh_det_c_scale: Some(0.45),
            ..SolveRequestParams::default()
        };
        let s3 = build_solver(
            ExpertSolverEngine::RlShDet,
            Some(&eval),
            base_cfg,
            &params_override,
        );
        assert!(
            (s3.effective_sh_det_config().c_scale - 0.45).abs() < 1e-6,
            "expected explicit c_scale=0.45, got {}",
            s3.effective_sh_det_config().c_scale
        );
    }
}
