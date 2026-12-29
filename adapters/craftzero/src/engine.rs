use std::collections::VecDeque;
use std::path::Path;
use std::sync::{Arc, Once, OnceLock};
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

struct CachedScenario {
    ctx: SimContext,
    oracle: ScenarioOracle,
    opening_route: Option<Vec<Action>>,
}

/// Memory-budgeted LRU cache (generic over value so unit tests need no heavy Oracle allocations).
/// Guarantees eviction of oldest entries BEFORE inserting a new entry so two huge tables never overlap.
pub(crate) struct BudgetedLruCache<K, V> {
    budget_bytes: u64,
    used_bytes: u64,
    entries: VecDeque<(K, V, u64)>,
}

impl<K: PartialEq, V> BudgetedLruCache<K, V> {
    pub fn new(budget_bytes: u64) -> Self {
        Self {
            budget_bytes,
            used_bytes: 0,
            entries: VecDeque::new(),
        }
    }

    #[cfg(test)]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    #[cfg(test)]
    pub fn used_bytes(&self) -> u64 {
        self.used_bytes
    }

    /// Look up `key`; on hit promotes entry to MRU (back of deque) and returns a reference.
    pub fn get_and_promote(&mut self, key: &K) -> Option<&V> {
        let pos = self.entries.iter().position(|(k, _, _)| k == key)?;
        if pos + 1 != self.entries.len()
            && let Some(item) = self.entries.remove(pos)
        {
            self.entries.push_back(item);
        }
        self.entries.back().map(|(_, v, _)| v)
    }

    /// Return a reference to the most recently used entry (active scenario).
    pub fn mru(&self) -> Option<&V> {
        self.entries.back().map(|(_, v, _)| v)
    }

    /// Evict oldest entries BEFORE allocating a new entry of estimated size `est_new_bytes`.
    /// Checks BOTH tracked `used_bytes` AND live process RSS (`live_rss_bytes`) so hidden allocator/cache
    /// growth (e.g. `metrics_cache` or glibc arena retention) cannot cause two large tables to overlap OOM.
    /// When `budget_bytes == 0` (single-slot mode) or `est_new_bytes >= budget_bytes`, clears all prior entries.
    pub fn evict_before_alloc(&mut self, est_new_bytes: u64, live_rss_bytes: u64) {
        if self.budget_bytes == 0 || est_new_bytes >= self.budget_bytes {
            self.clear();
            return;
        }
        let mut approx_rss = live_rss_bytes;
        while !self.entries.is_empty()
            && (self.used_bytes.saturating_add(est_new_bytes) > self.budget_bytes
                || approx_rss.saturating_add(est_new_bytes) > self.budget_bytes)
        {
            if let Some((_, _, bytes)) = self.entries.pop_front() {
                self.used_bytes = self.used_bytes.saturating_sub(bytes);
                approx_rss = approx_rss.saturating_sub(bytes);
            }
        }
    }

    /// Insert a newly built entry at the MRU end (evicting oldest if post-build actual size exceeds budget).
    pub fn insert(&mut self, key: K, val: V, actual_bytes: u64) {
        if let Some(pos) = self.entries.iter().position(|(k, _, _)| k == &key)
            && let Some((_, _, old_bytes)) = self.entries.remove(pos)
        {
            self.used_bytes = self.used_bytes.saturating_sub(old_bytes);
        }
        if self.budget_bytes == 0 {
            self.clear();
        } else {
            while !self.entries.is_empty()
                && self.used_bytes.saturating_add(actual_bytes) > self.budget_bytes
            {
                if let Some((_, _, bytes)) = self.entries.pop_front() {
                    self.used_bytes = self.used_bytes.saturating_sub(bytes);
                }
            }
        }
        self.used_bytes = self.used_bytes.saturating_add(actual_bytes);
        self.entries.push_back((key, val, actual_bytes));
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.used_bytes = 0;
    }
}

/// Conservative pre-allocation byte estimate for a `ScenarioOracle`, incorporating
/// `ssh_charges`, `is_expert`, `specialist`, `max_cp`, and `max_durability` to prevent
/// dual-table OOM overlap on high-CP / specialist expert recipes.
fn estimate_oracle_bytes(
    ssh_charges: u8,
    is_expert: bool,
    specialist: bool,
    max_cp: u16,
    max_durability: u16,
) -> u64 {
    const MIB: u64 = 1024 * 1024;
    if is_expert && (specialist || max_cp >= 700) {
        match ssh_charges {
            0 => if specialist && max_cp >= 700 { 2000 * MIB } else { 1800 * MIB },
            1 => if specialist { 2600 * MIB } else { 2400 * MIB },
            2 => 2800 * MIB,
            3 => 3400 * MIB,
            4 => 4000 * MIB,
            5 => 4600 * MIB,
            _ => 5000 * MIB,
        }
    } else if is_expert && max_durability >= 65 {
        match ssh_charges {
            0 => 900 * MIB,
            1 => 1500 * MIB,
            2 => 2400 * MIB,
            3 => 3000 * MIB,
            4 => 3600 * MIB,
            5 => 4400 * MIB,
            _ => 4800 * MIB,
        }
    } else {
        match ssh_charges {
            0 => 500 * MIB,
            1 => 1200 * MIB,
            2 => 2200 * MIB,
            3 => 2800 * MIB,
            4 => 3400 * MIB,
            5 => 4400 * MIB,
            _ => 4800 * MIB,
        }
    }
}

fn system_page_size_bytes() -> u64 {
    static PAGE_SIZE: OnceLock<u64> = OnceLock::new();
    *PAGE_SIZE.get_or_init(|| {
        #[cfg(unix)]
        {
            // SAFETY: `sysconf(_SC_PAGESIZE)` is a standard read-only POSIX query.
            let ps = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
            if ps > 0 {
                return ps as u64;
            }
        }
        4096
    })
}

/// Read current process resident set size in bytes from `/proc/self/statm` (Linux), or 0 if unavailable.
fn read_self_rss_bytes() -> u64 {
    let Ok(text) = std::fs::read_to_string("/proc/self/statm") else {
        return 0;
    };
    let mut parts = text.split_whitespace();
    let _size = parts.next();
    let Some(resident_pages) = parts.next().and_then(|s| s.parse::<u64>().ok()) else {
        return 0;
    };
    resident_pages.saturating_mul(system_page_size_bytes())
}

static RAYON_GLOBAL_INIT: Once = Once::new();

fn ensure_global_rayon_cap(threads: usize, force_threads: bool) {
    RAYON_GLOBAL_INIT.call_once(|| {
        let cap = if force_threads {
            threads.max(1)
        } else {
            std::env::var("RAYON_NUM_THREADS")
                .ok()
                .and_then(|v| v.trim().parse::<usize>().ok())
                .filter(|&n| n >= 1)
                .unwrap_or_else(|| threads.max(1))
        };
        let _ = rayon::ThreadPoolBuilder::new().num_threads(cap).build_global();
    });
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
    force_threads: bool,
    base_seed: u64,
    step_penalty: f64,
    handoff_cfg: HandoffConfig,
    disk_cache: Option<SolverDiskCache>,
    /// Memory-budgeted multi-slot LRU `ScenarioOracle` cache (defaults to 2560 MiB; 0 = single-slot).
    oracle_cache: BudgetedLruCache<SimContextKey, CachedScenario>,
    live_session: Option<LiveSession>,
}

impl CraftZeroAdapter {
    pub fn new(
        weights_path: &Path,
        sims_cli: Option<usize>,
        threads_cli: Option<usize>,
        force_threads: bool,
        oracle_cache_mib: u64,
        cache_dir: Option<&Path>,
    ) -> Result<Self> {
        let mlp = SafetensorsMlp::load(weights_path)?;
        let step_penalty = mlp.model_info().step_penalty;
        let disk_cache = cache_dir.map(|d| SolverDiskCache::new(d.to_path_buf(), 2048));
        let default_threads = threads_cli.unwrap_or(4).max(1);
        if force_threads {
            ensure_global_rayon_cap(default_threads, true);
        }
        Ok(Self {
            backend: Arc::new(mlp),
            sims: sims_cli.unwrap_or(192).max(1),
            sims_from_cli: sims_cli.is_some(),
            threads: default_threads,
            force_threads,
            base_seed: 42,
            step_penalty,
            handoff_cfg: HandoffConfig::default(),
            disk_cache,
            oracle_cache: BudgetedLruCache::new(oracle_cache_mib.saturating_mul(1024 * 1024)),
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
        if !self.force_threads
            && let Some(t) = req.threads
            && t >= 1
        {
            self.threads = t;
        }
        ensure_global_rayon_cap(self.threads, self.force_threads);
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
        let prepare_wall_ms = if self.oracle_cache.get_and_promote(&new_key).is_some() {
            0.0
        } else {
            ensure_global_rayon_cap(self.threads, self.force_threads);
            let est_new_bytes = estimate_oracle_bytes(
                req.case.recipe.stellar_steady_hand_charges,
                req.case.recipe.is_expert,
                req.case.crafter.specialist,
                req.case.crafter.max_cp.clamp(0, u16::MAX as i32) as u16,
                req.case.recipe.max_durability.clamp(0, u16::MAX as i32) as u16,
            );
            // CRITICAL: evict oldest cached oracles BEFORE allocating the new BumpPool,
            // checking both tracked cache bytes and live process RSS so two huge tables never overlap.
            let live_rss = read_self_rss_bytes();
            self.oracle_cache.evict_before_alloc(est_new_bytes, live_rss);
            let rss_before = read_self_rss_bytes();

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
            let rss_after = read_self_rss_bytes();
            let actual_bytes = est_new_bytes.max(rss_after.saturating_sub(rss_before));

            self.oracle_cache.insert(
                new_key,
                CachedScenario {
                    ctx,
                    oracle,
                    opening_route,
                },
                actual_bytes,
            );
            (elapsed_ms * 1000.0).round() / 1000.0
        };

        let scenario = self.oracle_cache.mru().unwrap();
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
            (self.oracle_cache.mru(), self.live_session.as_mut())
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
        self.oracle_cache.clear();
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

    #[test]
    fn lru_oracle_cache_hits_promotes_and_evicts_by_memory_budget() {
        const MIB: u64 = 1024 * 1024;
        // Default-like 2560 MiB budget holds two chain recipes (500 + 1200 = 1700 MiB) with 100% hit rate
        let mut cache = BudgetedLruCache::new(2560 * MIB);
        cache.evict_before_alloc(500 * MIB, 0);
        cache.insert("u1067_inter_c0", 1u32, 500 * MIB);
        cache.evict_before_alloc(1200 * MIB, 500 * MIB);
        cache.insert("u1067_final_c1", 2u32, 1200 * MIB);
        assert_eq!(cache.len(), 2);
        assert_eq!(cache.used_bytes(), 1700 * MIB);

        // Accessing inter promotes it to MRU so final becomes LRU
        assert_eq!(cache.get_and_promote(&"u1067_inter_c0"), Some(&1));
        assert_eq!(cache.mru(), Some(&1));

        // Adding a 1200 MiB entry (1700 + 1200 = 2900 > 2560) must evict LRU (u1067_final_c1) BEFORE alloc
        cache.evict_before_alloc(1200 * MIB, 1700 * MIB);
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.used_bytes(), 500 * MIB);
        assert_eq!(cache.get_and_promote(&"u1067_final_c1"), None);
        assert_eq!(cache.get_and_promote(&"u1067_inter_c0"), Some(&1));
        cache.insert("u1065_final_c1", 3u32, 1200 * MIB);
        assert_eq!(cache.len(), 2);

        // H1/M2/L1: Live RSS exceeding budget (e.g. hidden metrics_cache/arena retention) must trigger
        // pre-eviction even when tracked `used_bytes + est_new <= budget_bytes`.
        let mut rss_guard = BudgetedLruCache::new(2560 * MIB);
        rss_guard.insert("a", 1u32, 600 * MIB);
        rss_guard.evict_before_alloc(600 * MIB, 2200 * MIB);
        assert_eq!(rss_guard.len(), 0, "live_rss (2200) + est (600) > 2560 must evict prior slot");

        // H1: Expert high-CP / specialist estimates must prevent dual-table overlap on 2560 MiB budget
        let est_exp_c0 = estimate_oracle_bytes(0, true, false, 776, 60);
        let est_spec_c0 = estimate_oracle_bytes(0, true, true, 791, 60);
        let est_exp_c1 = estimate_oracle_bytes(1, true, false, 776, 60);
        assert!(est_exp_c0 >= 1800 * MIB);
        assert!(est_spec_c0 >= 1800 * MIB);
        assert!(est_exp_c1 >= 2400 * MIB);
        let mut exp_cache = BudgetedLruCache::new(2560 * MIB);
        exp_cache.insert("waterway_c0", 1u32, est_exp_c0);
        exp_cache.evict_before_alloc(est_spec_c0, est_exp_c0);
        assert_eq!(exp_cache.len(), 0, "two high-CP/specialist expert ssh=0 tables must NOT overlap");

        // Page size query must return a valid power-of-two >= 4096
        let ps = system_page_size_bytes();
        assert!(ps >= 4096 && ps.is_power_of_two());

        // A single entry exceeding the full budget (e.g. ssh=4, 4000 MiB > 2560 MiB) clears ALL prior entries first
        cache.evict_before_alloc(4000 * MIB, 1700 * MIB);
        assert_eq!(cache.len(), 0);
        assert_eq!(cache.used_bytes(), 0);
        cache.insert("u1396_c4", 4u32, 4000 * MIB);
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.get_and_promote(&"u1396_c4"), Some(&4));

        // Budget 0 degenerates to strict single-slot mode
        let mut single = BudgetedLruCache::new(0);
        single.evict_before_alloc(500 * MIB, 0);
        single.insert("a", 10u32, 500 * MIB);
        assert_eq!(single.len(), 1);
        single.evict_before_alloc(500 * MIB, 500 * MIB);
        assert_eq!(single.len(), 0);
        single.insert("b", 20u32, 500 * MIB);
        assert_eq!(single.len(), 1);
        assert_eq!(single.get_and_promote(&"a"), None);
        assert_eq!(single.get_and_promote(&"b"), Some(&20));
    }
}
