use std::path::Path;
use std::sync::Arc;
use std::time::Instant;

use anyhow::Result;
use craftzero_core::{
    Action, ScenarioOracle, SimContext, SimContextKey, SimState, SolveOptions, SolverDiskCache,
};
use craftzero_nn::{NeuralBackend, SafetensorsMlp};
use craftzero_search::{
    HandoffConfig, SearchConfig, StochasticMCTS, StrictHandoffController, fixed_advice,
    robust_dominated,
};
use rand::SeedableRng;
use rand::rngs::StdRng;

use crate::protocol::{
    EpisodeEndRequest, EpisodeEndResponse, EpisodeStartRequest, EpisodeStartResponse,
    HelloRequest, HelloResponse, StepRequest, StepResponse, all_canonical_action_names,
    build_sim_context, format_output_action, map_step_state,
};

struct ActiveScenario {
    key: SimContextKey,
    ctx: SimContext,
    oracle: ScenarioOracle,
    opening_route: Option<Vec<Action>>,
}

struct LiveSession {
    episode_id: String,
    mcts: StochasticMCTS,
    handoff: StrictHandoffController,
    rng: StdRng,
    step_base: Option<i32>,
    last_state: Option<SimState>,
    last_action: Option<Action>,
}

pub struct CraftZeroAdapter {
    backend: Arc<SafetensorsMlp>,
    sims: usize,
    sims_from_cli: bool,
    threads: usize,
    threads_from_cli: bool,
    base_seed: u64,
    step_penalty: f64,
    handoff_cfg: HandoffConfig,
    disk_cache: Option<SolverDiskCache>,
    /// Strictly at most ONE active `ScenarioOracle` in memory at any time.
    /// Dropped immediately before preparing a new recipe to free `BumpPool` RAM.
    active_scenario: Option<ActiveScenario>,
    live_session: Option<LiveSession>,
}

impl CraftZeroAdapter {
    pub fn new(
        weights_path: &Path,
        sims_cli: Option<usize>,
        threads_cli: Option<usize>,
        cache_dir: Option<&Path>,
    ) -> Result<Self> {
        let mlp = SafetensorsMlp::load(weights_path)?;
        let step_penalty = mlp.model_info().step_penalty;
        let disk_cache = cache_dir.map(|d| SolverDiskCache::new(d.to_path_buf(), 2048));
        Ok(Self {
            backend: Arc::new(mlp),
            sims: sims_cli.unwrap_or(192).max(1),
            sims_from_cli: sims_cli.is_some(),
            threads: threads_cli.unwrap_or(4),
            threads_from_cli: threads_cli.is_some(),
            base_seed: 42,
            step_penalty,
            handoff_cfg: HandoffConfig::default(),
            disk_cache,
            active_scenario: None,
            live_session: None,
        })
    }

    pub fn handle_hello(&mut self, req: HelloRequest) -> HelloResponse {
        if !self.sims_from_cli
            && let Some(ms) = req.max_sims
            && ms >= 1
        {
            self.sims = ms;
        }
        if !self.threads_from_cli
            && let Some(t) = req.threads
        {
            self.threads = t;
        }
        if let Some(seed) = req.seed {
            self.base_seed = seed;
        }

        let info = self.backend.model_info();
        HelloResponse {
            ok: true,
            req_id: req.req_id,
            solver_id: "craftzero".to_string(),
            solver_name: format!("CraftZero ({}, sims={})", info.model_name, self.sims),
            mode: "step",
            device: "cpu",
            supported_actions: all_canonical_action_names(),
            version: format!("1.1.0+{}", info.schema),
        }
    }

    pub fn handle_episode_start(&mut self, req: EpisodeStartRequest) -> EpisodeStartResponse {
        // Always drop previous episode's session first.
        self.live_session = None;

        let ctx = match build_sim_context(&req.case) {
            Ok(c) => c,
            Err(reason) => {
                return EpisodeStartResponse {
                    req_id: req.req_id,
                    ok: true,
                    supported: false,
                    prepare_wall_ms: None,
                    reason: Some(reason),
                };
            }
        };

        let new_key = ctx.key();
        let reuse = self
            .active_scenario
            .as_ref()
            .is_some_and(|sc| sc.key == new_key);

        let prepare_wall_ms = if reuse {
            0.0
        } else {
            // CRITICAL: drop previous ScenarioOracle (and its BumpPool) BEFORE building the new one
            // so two heavy Raphael tables never overlap in RAM.
            self.active_scenario = None;

            let t0 = Instant::now();
            let oracle = match ScenarioOracle::new_with_cache(
                ctx.clone(),
                self.step_penalty,
                self.threads,
                self.disk_cache.as_ref(),
            ) {
                Ok(o) => o,
                Err(err) => {
                    return EpisodeStartResponse {
                        req_id: req.req_id,
                        ok: true,
                        supported: false,
                        prepare_wall_ms: None,
                        reason: Some(format!("oracle_init_failed: {err}")),
                    };
                }
            };
            let opening_route = compute_opening_certificate(&ctx, &oracle, &self.handoff_cfg);
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;

            self.active_scenario = Some(ActiveScenario {
                key: new_key,
                ctx,
                oracle,
                opening_route,
            });
            (elapsed_ms * 1000.0).round() / 1000.0
        };

        let scenario = self.active_scenario.as_ref().unwrap();
        let search_cfg = SearchConfig::for_serve(self.sims, self.step_penalty);
        let mcts = StochasticMCTS::new(scenario.ctx.clone(), search_cfg);
        let handoff = StrictHandoffController::new(
            scenario.ctx.clone(),
            self.handoff_cfg,
            None,
            scenario.opening_route.clone(),
        );
        let seed = req.episode_seed.unwrap_or(self.base_seed);

        self.live_session = Some(LiveSession {
            episode_id: req.episode_id,
            mcts,
            handoff,
            rng: StdRng::seed_from_u64(seed),
            step_base: None,
            last_state: None,
            last_action: None,
        });

        EpisodeStartResponse {
            req_id: req.req_id,
            ok: true,
            supported: true,
            prepare_wall_ms: Some(prepare_wall_ms),
            reason: None,
        }
    }

    pub fn handle_step(&mut self, req: StepRequest) -> StepResponse {
        let t0 = Instant::now();
        let (Some(scenario), Some(session)) =
            (self.active_scenario.as_ref(), self.live_session.as_mut())
        else {
            return StepResponse {
                req_id: req.req_id,
                ok: false,
                action: None,
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: 0,
                error: Some("no active episode; call episode_start first".to_string()),
            };
        };

        if session.episode_id != req.episode_id {
            return StepResponse {
                req_id: req.req_id,
                ok: false,
                action: None,
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: 0,
                error: Some(format!(
                    "episode_id mismatch: active='{}', got='{}'",
                    session.episode_id, req.episode_id
                )),
            };
        }

        let step_base = *session
            .step_base
            .get_or_insert(if req.state.step == 0 { 0 } else { 1 });

        let sim_state = match map_step_state(&req.state, &scenario.ctx, step_base) {
            Ok(s) => s,
            Err(err) => {
                return StepResponse {
                    req_id: req.req_id,
                    ok: false,
                    action: None,
                    solve_wall_us: t0.elapsed().as_micros() as u64,
                    iterations: 0,
                    error: Some(err),
                };
            }
        };

        let observed_action = req
            .state
            .previous_action
            .as_deref()
            .and_then(Action::from_name);

        // 1. Terminal check
        if sim_state.is_search_terminal(&scenario.ctx) {
            session.mcts.reset();
            session.handoff.reset();
            session.last_state = None;
            session.last_action = None;
            return StepResponse {
                req_id: req.req_id,
                ok: true,
                action: None,
                solve_wall_us: t0.elapsed().as_micros() as u64,
                iterations: 0,
                error: None,
            };
        }

        // 2. O(1) fixed opener (TrainedEye) & deterministic post-target finish
        let (chosen_action, iterations) =
            if let Some((act, _origin)) = fixed_advice(&sim_state, &scenario.ctx, &scenario.oracle)
            {
                session.last_state = Some(sim_state);
                session.last_action = Some(act);
                (act, 0usize)
            }
            // 3. Track 3 strict lock-win MPC handoff (opening cert + mid-craft probe + compression)
            else if let Some(act) = session.handoff.advise(&sim_state, &scenario.oracle) {
                session.mcts.reset();
                session.last_state = Some(sim_state);
                session.last_action = Some(act);
                (act, 0usize)
            }
            // 4. Gumbel Chance-Node MCTS with cross-step tree reuse
            else {
                let pref_act = observed_action.or(session.last_action);
                let same_root = session.last_state == Some(sim_state)
                    && session
                        .mcts
                        .root
                        .is_some_and(|r| session.mcts.arena.decisions[r].state == sim_state);
                if !same_root
                    && !session
                        .mcts
                        .advance_root_any(sim_state, pref_act, None, true)
                {
                    session.mcts.reset();
                }

                match session.mcts.try_search(
                    sim_state,
                    &scenario.oracle,
                    self.backend.as_ref(),
                    &mut session.rng,
                    0.0,
                    false,
                ) {
                    Ok(res) => {
                        session.last_state = Some(sim_state);
                        session.last_action = Some(res.action);
                        (res.action, res.sims_executed)
                    }
                    Err(err) => {
                        return StepResponse {
                            req_id: req.req_id,
                            ok: false,
                            action: None,
                            solve_wall_us: t0.elapsed().as_micros() as u64,
                            iterations: 0,
                            error: Some(err.to_string()),
                        };
                    }
                }
            };

        let (action_str, in_legal) = format_output_action(chosen_action, &req.legal_actions);
        if !in_legal {
            eprintln!(
                "[adapter-craftzero] WARN episode={} step={}: upstream chose '{}' not in legal_actions ({:?})",
                req.episode_id, req.state.step, action_str, req.legal_actions
            );
        }

        StepResponse {
            req_id: req.req_id,
            ok: true,
            action: Some(action_str),
            solve_wall_us: t0.elapsed().as_micros() as u64,
            iterations,
            error: None,
        }
    }

    pub fn handle_episode_end(&mut self, req: EpisodeEndRequest) -> EpisodeEndResponse {
        // Release per-episode MCTS tree & handoff state while retaining the ScenarioOracle
        // for subsequent episodes of the same recipe.
        self.live_session = None;
        EpisodeEndResponse {
            req_id: req.req_id,
            ok: true,
        }
    }

    pub fn shutdown(&mut self) {
        self.live_session = None;
        self.active_scenario = None;
    }
}

/// Compute a verified deterministic opening certificate reusing the active `oracle.handle_norm`
/// (zero extra `BumpPool` allocation, deterministic, respects `--threads`).
fn compute_opening_certificate(
    ctx: &SimContext,
    oracle: &ScenarioOracle,
    cfg: &HandoffConfig,
) -> Option<Vec<Action>> {
    let handle = oracle.handle_norm.as_ref()?;
    let s0 = SimState::initial(ctx);
    let (can_fin, qub, _) = oracle.query_norm_metrics(&s0);
    if !can_fin || qub < ctx.target_quality {
        return None;
    }
    let opts = SolveOptions {
        min_quality: ctx.target_quality.clamp(0, 65535) as u16,
        allow_non_max_quality_override: Some(false),
        max_nodes: cfg.async_cert_max_nodes,
        timeout_ms: cfg.async_cert_timeout_ms,
        ..SolveOptions::default()
    };
    let sol = handle.solve_from(&s0, &opts, None, 0);
    if sol.reaches_target(ctx.target_quality)
        && !sol.actions.is_empty()
        && robust_dominated(&s0, ctx, &sol.actions, cfg.async_cert_verify_limit, None)
    {
        return Some(sol.actions);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::protocol::{
        BuffsPayload, CasePayload, CrafterPayload, RecipePayload, StepStatePayload,
        canonical_action_name, parse_observable_condition,
    };
    use craftzero_core::Condition;
    use std::collections::HashMap;

    #[test]
    fn action_name_aliases_and_legal_validation() {
        assert_eq!(canonical_action_name(Action::MastersMend), "MasterMend");
        assert_eq!(canonical_action_name(Action::WasteNot2), "WasteNot2");

        let legal_spec = vec!["MasterMend".to_string(), "WasteNot2".to_string()];
        assert_eq!(
            format_output_action(Action::MastersMend, &legal_spec),
            ("MasterMend".to_string(), true)
        );
        assert_eq!(
            format_output_action(Action::WasteNot2, &legal_spec),
            ("WasteNot2".to_string(), true)
        );

        // If upstream picks an action not in legal_actions, return honestly without substitution.
        let legal_lv50 = vec!["BasicSynthesis".to_string(), "BasicTouch".to_string()];
        assert_eq!(
            format_output_action(Action::Groundwork, &legal_lv50),
            ("Groundwork".to_string(), false)
        );
    }

    #[test]
    fn observable_conditions_include_robust() {
        assert_eq!(parse_observable_condition("Sturdy"), Some(Condition::Sturdy));
        assert_eq!(parse_observable_condition("Robust"), Some(Condition::Robust));
    }

    #[test]
    fn custom_condition_probs_are_injected_and_invalid_level_rejected() {
        let mut probs = HashMap::new();
        probs.insert("Normal".to_string(), 0.2);
        probs.insert("Good".to_string(), 0.3);
        probs.insert("Sturdy".to_string(), 0.4);
        probs.insert("Robust".to_string(), 0.1);

        let mut case = CasePayload {
            id: Some("test_waterway".to_string()),
            recipe_id: Some(38246),
            name_zh: None,
            name_en: Some("Crumbling Aqueduct Part".to_string()),
            patch: Some("7.55".to_string()),
            expansion: Some("7.x".to_string()),
            category: Some("expert_aqueduct".to_string()),
            highlight_zone: None,
            recipe: RecipePayload {
                job: Some("CRP".to_string()),
                recipe_level: 776,
                class_job_level: 100,
                stars: 5,
                max_progress: 11250,
                max_quality: 31520,
                target_quality: Some(31500),
                min_quality: Some(31500),
                grade_thresholds: None,
                initial_quality: 0,
                max_durability: 60,
                progress_divider: 180,
                quality_divider: 180,
                progress_modifier: 100,
                quality_modifier: 100,
                is_expert: true,
                is_collectable: false,
                is_cosmic: false,
                can_hq: false,
                conditions_flag: 1523,
                condition_model: Some("expert_markov".to_string()),
                condition_probs: Some(probs),
                stellar_steady_hand_charges: 0,
                material_miracle_charges: 0,
            },
            crafter: CrafterPayload {
                profile_name: Some("era_bis".to_string()),
                level: 100,
                craftsmanship: 5855,
                control: 5424,
                max_cp: 776,
                manipulation: true,
                specialist: true,
                splendorous_good_bonus: false,
                base_progress: Some(324),
                base_quality: Some(344),
            },
            max_steps: Some(80),
        };

        let ctx = build_sim_context(&case).expect("valid case");
        assert!(!ctx.recipe.force_normal);
        assert!((ctx.recipe.condition_probs[Condition::Sturdy as usize] - 0.4).abs() < 1e-9);
        assert!((ctx.recipe.condition_probs[Condition::Robust as usize] - 0.1).abs() < 1e-9);
        assert_eq!(ctx.target_quality, 31500);
        assert_eq!(ctx.base_progress, 324);
        assert_eq!(ctx.base_quality, 344);

        // Verify observable Robust maps directly to Condition::Robust (10) and Sturdy maps to Condition::Sturdy (5).
        let state_payload = StepStatePayload {
            step: 1,
            durability: 60,
            progress: 0,
            quality: 0,
            cp: 776,
            condition: "Robust".to_string(),
            steady_hand_left: 0,
            steady_hand_charges: 0,
            material_miracle_left: 0,
            material_miracle_charges: 0,
            previous_action: None,
            buffs: BuffsPayload {
                trained_perfection_available: true,
                heart_and_soul_available: true,
                quick_innovation_available: true,
                careful_observation_charges: 3,
                ..BuffsPayload::default()
            },
        };
        let st = map_step_state(&state_payload, &ctx, 1).expect("map state");
        assert_eq!(st.step, 0);
        assert_eq!(st.condition, Condition::Robust as u8);
        assert!(!st.trained_perfection_used);
        assert!(!st.heart_and_soul_used);
        assert!(!st.quick_innovation_used);
        assert_eq!(st.careful_obs_used, 0);

        let sturdy_payload = StepStatePayload {
            condition: "Sturdy".to_string(),
            ..state_payload
        };
        let st_sturdy = map_step_state(&sturdy_payload, &ctx, 1).expect("map sturdy state");
        assert_eq!(st_sturdy.condition, Condition::Sturdy as u8);

        // Invalid level < 1 must be rejected.
        case.crafter.level = 0;
        assert!(build_sim_context(&case).is_err());
    }
}
