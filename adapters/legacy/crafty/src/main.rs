use crafty::{Action, CraftContext, CraftOptions, Player, Recipe, SearchOptions, Simulator};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};
use std::panic::{self, AssertUnwindSafe};
use std::time::Instant;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SearchMode {
    Stepwise,
    Oneshot,
}

#[derive(Debug, Clone)]
struct Config {
    iterations: u32,
    threads: usize,
    allow_expert_static: bool,
    max_steps_override: Option<u8>,
    mode: SearchMode,
    seed: u32,
    threads_cli_set: bool,
    iterations_cli_set: bool,
    allow_expert_cli_set: bool,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            iterations: 100_000,
            threads: 4,
            allow_expert_static: false,
            max_steps_override: None,
            mode: SearchMode::Stepwise,
            seed: 42,
            threads_cli_set: false,
            iterations_cli_set: false,
            allow_expert_cli_set: false,
        }
    }
}

#[derive(Debug, Deserialize)]
struct CaseInput {
    #[serde(default)]
    recipe: RecipeInput,
    #[serde(default)]
    crafter: CrafterInput,
    #[serde(default)]
    max_steps: Option<u32>,
}

#[derive(Debug, Default, Deserialize)]
struct RecipeInput {
    #[serde(default)]
    recipe_level: u32,
    #[serde(default)]
    class_job_level: u32,
    #[serde(default)]
    stars: u32,
    #[serde(default)]
    max_progress: u32,
    #[serde(default)]
    max_quality: u32,
    #[serde(default)]
    target_quality: u32,
    #[serde(default)]
    initial_quality: u32,
    #[serde(default)]
    max_durability: i32,
    #[serde(default = "default_100")]
    progress_divider: u32,
    #[serde(default = "default_100")]
    quality_divider: u32,
    #[serde(default = "default_100")]
    progress_modifier: u32,
    #[serde(default = "default_100")]
    quality_modifier: u32,
    #[serde(default)]
    is_expert: bool,
    #[serde(default = "default_conditions_flag")]
    conditions_flag: u32,
}

#[derive(Debug, Default, Deserialize)]
struct CrafterInput {
    #[serde(default)]
    level: u32,
    #[serde(default)]
    craftsmanship: u32,
    #[serde(default)]
    control: u32,
    #[serde(default)]
    max_cp: u32,
    #[serde(default)]
    manipulation: bool,
    #[serde(default)]
    specialist: bool,
}

fn default_100() -> u32 {
    100
}

fn default_conditions_flag() -> u32 {
    15
}

fn normalize_action(action: Action) -> &'static str {
    use Action::*;
    match action {
        BasicSynthesis | BasicSynthesisTraited => "BasicSynthesis",
        BasicTouch => "BasicTouch",
        MastersMend => "MasterMend",
        Observe => "Observe",
        WasteNot => "WasteNot",
        Veneration => "Veneration",
        StandardTouch => "StandardTouch",
        GreatStrides => "GreatStrides",
        Innovation => "Innovation",
        WasteNotII => "WasteNot2",
        ByregotsBlessing => "ByregotsBlessing",
        MuscleMemory => "MuscleMemory",
        CarefulSynthesis | CarefulSynthesisTraited => "CarefulSynthesis",
        Manipulation => "Manipulation",
        PrudentTouch => "PrudentTouch",
        AdvancedTouch => "AdvancedTouch",
        Reflect => "Reflect",
        PreparatoryTouch => "PreparatoryTouch",
        Groundwork | GroundworkTraited => "Groundwork",
        DelicateSynthesis | DelicateSynthesisTraited => "DelicateSynthesis",
        TrainedEye => "TrainedEye",
        PrudentSynthesis => "PrudentSynthesis",
        TrainedFinesse => "TrainedFinesse",
        RefinedTouch => "RefinedTouch",
        QuickInnovation => "QuickInnovation",
        ImmaculateMend => "ImmaculateMend",
        TrainedPerfection => "TrainedPerfection",
    }
}

fn supported_actions_list() -> Vec<&'static str> {
    let mut list = Vec::new();
    for action in Action::ACTIONS {
        let name = normalize_action(*action);
        if !list.contains(&name) {
            list.push(name);
        }
    }
    list
}

fn parse_cli() -> Config {
    let mut cfg = Config::default();
    let args: Vec<String> = std::env::args().collect();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--iterations" | "-i" => {
                if let Some(v) = args.get(i + 1) {
                    if let Ok(n) = v.parse::<u32>() {
                        cfg.iterations = n.max(100);
                        cfg.iterations_cli_set = true;
                    }
                    i += 1;
                }
            }
            "--threads" | "-t" => {
                if let Some(v) = args.get(i + 1) {
                    if let Ok(n) = v.parse::<usize>() {
                        cfg.threads = n.max(1);
                        cfg.threads_cli_set = true;
                    }
                    i += 1;
                }
            }
            "--allow-expert-static" => {
                cfg.allow_expert_static = true;
                cfg.allow_expert_cli_set = true;
            }
            "--max-steps" => {
                if let Some(v) = args.get(i + 1) {
                    if let Ok(n) = v.parse::<u8>() {
                        cfg.max_steps_override = Some(n.clamp(5, 50));
                    }
                    i += 1;
                }
            }
            "--mode" => {
                if let Some(v) = args.get(i + 1) {
                    if v.eq_ignore_ascii_case("oneshot") {
                        cfg.mode = SearchMode::Oneshot;
                    } else if v.eq_ignore_ascii_case("stepwise") {
                        cfg.mode = SearchMode::Stepwise;
                    }
                    i += 1;
                }
            }
            "--seed" => {
                if let Some(v) = args.get(i + 1) {
                    if let Ok(n) = v.parse::<u32>() {
                        cfg.seed = n;
                    }
                    i += 1;
                }
            }
            _ => {}
        }
        i += 1;
    }
    cfg
}

#[derive(Serialize)]
struct SolveOut {
    req_id: Value,
    ok: bool,
    supported: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    reason: Option<String>,
    actions: Vec<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    solve_wall_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    iterations: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    notes: Option<String>,
}

fn emit(out: &mut impl Write, val: &impl Serialize) {
    if let Ok(s) = serde_json::to_string(val) {
        let _ = writeln!(out, "{s}");
        let _ = out.flush();
    }
}

fn run_single_search(
    context: &CraftContext,
    mode: SearchMode,
    search_options: SearchOptions,
) -> (Vec<Action>, f32, u32, u32, bool) {
    let run_fn = || match mode {
        SearchMode::Stepwise => Simulator::search_stepwise(context, vec![], search_options, None),
        SearchMode::Oneshot => Simulator::search_oneshot(context, vec![], search_options),
    };

    // Guard against upstream panic in search_stepwise when solution_actions is empty on dead-end recipes
    let (actions, state) = match panic::catch_unwind(AssertUnwindSafe(run_fn)) {
        Ok(res) => res,
        Err(_) => Simulator::search_oneshot(context, vec![], search_options),
    };

    let finished = state.progress >= context.progress_target && state.durability > 0;
    (actions, state.max_score, state.progress, state.quality, finished)
}

fn solve_case(case: &CaseInput, cfg: &Config, pool: &rayon::ThreadPool) -> SolveOut {
    let r = &case.recipe;
    let c = &case.crafter;

    if r.is_expert && !cfg.allow_expert_static {
        return SolveOut {
            req_id: Value::Null,
            ok: true,
            supported: false,
            reason: Some("no_condition_or_expert_support".to_string()),
            actions: vec![],
            solve_wall_ms: None,
            iterations: None,
            notes: None,
        };
    }

    if c.level == 0 || c.level > 100 || r.recipe_level == 0 || r.recipe_level > 799 {
        return SolveOut {
            req_id: Value::Null,
            ok: true,
            supported: false,
            reason: Some("unsupported_level_above_100_or_rlvl_799".to_string()),
            actions: vec![],
            solve_wall_ms: None,
            iterations: None,
            notes: None,
        };
    }

    let recipe = Recipe {
        recipe_level: r.recipe_level,
        job_level: if r.class_job_level > 0 {
            r.class_job_level
        } else {
            c.level
        },
        stars: r.stars,
        progress: r.max_progress.max(1),
        quality: r.max_quality,
        durability: r.max_durability.clamp(1, 120) as i8,
        progress_div: r.progress_divider.max(1),
        progress_mod: r.progress_modifier.max(1),
        quality_div: r.quality_divider.max(1),
        quality_mod: r.quality_modifier.max(1),
        is_expert: r.is_expert,
        conditions_flag: r.conditions_flag,
    };

    let player = Player::new(c.level, c.craftsmanship, c.control, c.max_cp);

    let max_steps = cfg
        .max_steps_override
        .unwrap_or_else(|| case.max_steps.unwrap_or(30).min(35) as u8)
        .clamp(5, 50);

    let quality_target = if r.target_quality > 0 {
        r.target_quality
    } else {
        r.max_quality
    };

    let craft_options = CraftOptions {
        max_steps,
        starting_quality: Some(r.initial_quality),
        quality_target: Some(quality_target),
        player_is_specialist: c.specialist,
        use_manipulation: c.manipulation,
        use_delineation: c.specialist,
    };

    let context = CraftContext::new(&player, &recipe, craft_options);

    let workers = cfg.threads.max(1);
    let iters_per_worker = (cfg.iterations / workers as u32).max(100);
    let total_iters = (iters_per_worker as u64) * (workers as u64);

    let t0 = Instant::now();
    let best = pool.install(|| {
        (0..workers)
            .into_par_iter()
            .map(|idx| {
                let search_options = SearchOptions {
                    iterations: iters_per_worker,
                    rng_seed: Some(cfg.seed.wrapping_add(idx as u32)),
                    score_storage_threshold: Some(0.75),
                    max_score_weighting_constant: Some(0.1),
                    exploration_constant: Some(1.5),
                };
                run_single_search(&context, cfg.mode, search_options)
            })
            .max_by(|a, b| {
                a.4.cmp(&b.4)
                    .then_with(|| a.1.total_cmp(&b.1))
                    .then_with(|| a.3.cmp(&b.3))
                    .then_with(|| a.2.cmp(&b.2))
                    .then_with(|| b.0.len().cmp(&a.0.len()))
            })
            .unwrap()
    });
    let wall_ms = t0.elapsed().as_secs_f64() * 1000.0;

    let actions: Vec<&'static str> = best.0.into_iter().map(normalize_action).collect();
    let notes = if r.is_expert && cfg.allow_expert_static {
        Some("allow_expert_static_normal_only".to_string())
    } else {
        None
    };

    SolveOut {
        req_id: Value::Null,
        ok: true,
        supported: true,
        reason: None,
        actions,
        solve_wall_ms: Some((wall_ms * 1000.0).round() / 1000.0),
        iterations: Some(total_iters),
        notes,
    }
}

fn build_pool(threads: usize) -> rayon::ThreadPool {
    rayon::ThreadPoolBuilder::new()
        .num_threads(threads.max(1))
        .build()
        .expect("failed to build rayon thread pool")
}

fn main() {
    let mut cfg = parse_cli();
    let mut pool = build_pool(cfg.threads);

    let stdin = io::stdin();
    let mut stdout = io::stdout().lock();

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let msg: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                emit(&mut stdout, &json!({"ok": false, "error": format!("invalid_json: {e}")}));
                continue;
            }
        };

        let op = msg.get("op").and_then(Value::as_str).unwrap_or("");
        let req_id_opt = msg.get("req_id").cloned();
        let req_id = req_id_opt.clone().unwrap_or(Value::Null);

        match op {
            "hello" => {
                if !cfg.threads_cli_set {
                    if let Some(t) = msg.get("threads").and_then(Value::as_u64) {
                        if t > 0 {
                            cfg.threads = t as usize;
                            pool = build_pool(cfg.threads);
                        }
                    }
                }
                if let Some(s) = msg.get("seed").and_then(Value::as_u64) {
                    cfg.seed = s as u32;
                }
                if let Some(sa) = msg.get("solver_args").and_then(Value::as_object) {
                    if !cfg.iterations_cli_set {
                        if let Some(it) = sa.get("iterations").and_then(Value::as_u64) {
                            cfg.iterations = (it as u32).max(100);
                        }
                    }
                    if !cfg.allow_expert_cli_set {
                        if let Some(ae) = sa.get("allow_expert_static").and_then(Value::as_bool) {
                            cfg.allow_expert_static = ae;
                        }
                    }
                    if let Some(m) = sa.get("mode").and_then(Value::as_str) {
                        if m.eq_ignore_ascii_case("oneshot") {
                            cfg.mode = SearchMode::Oneshot;
                        } else if m.eq_ignore_ascii_case("stepwise") {
                            cfg.mode = SearchMode::Stepwise;
                        }
                    }
                    if let Some(ms) = sa.get("max_steps").and_then(Value::as_u64) {
                        cfg.max_steps_override = Some((ms as u8).clamp(5, 50));
                    }
                }

                let solver_id = if cfg.allow_expert_static {
                    "crafty-macro-static-expert"
                } else {
                    "crafty-macro"
                };

                let mut hello_resp = json!({
                    "ok": true,
                    "solver_id": solver_id,
                    "solver_name": "Crafty (MCTS Macro)",
                    "mode": "macro",
                    "device": "cpu",
                    "supported_actions": supported_actions_list(),
                    "version": "0.1.0-ea4652f-7.5",
                    "capabilities": {
                        "timing_sensitive": false,
                        "compute_profile": "standard",
                        "memory_profile": "low",
                        "prefers_isolated_process": true
                    }
                });
                if let Some(id) = req_id_opt {
                    hello_resp["req_id"] = id;
                }
                emit(&mut stdout, &hello_resp);
            }
            "solve_macro" => {
                let case_val = msg.get("case").cloned().unwrap_or(Value::Null);
                match serde_json::from_value::<CaseInput>(case_val) {
                    Ok(case_input) => {
                        let mut res = solve_case(&case_input, &cfg, &pool);
                        res.req_id = req_id;
                        emit(&mut stdout, &res);
                    }
                    Err(e) => {
                        emit(
                            &mut stdout,
                            &json!({
                                "req_id": req_id,
                                "ok": false,
                                "supported": false,
                                "error": format!("invalid_case: {e}"),
                                "actions": []
                            }),
                        );
                    }
                }
            }
            "shutdown" => {
                let mut resp = json!({"ok": true});
                if let Some(id) = req_id_opt {
                    resp["req_id"] = id;
                }
                emit(&mut stdout, &resp);
                break;
            }
            _ => {
                emit(
                    &mut stdout,
                    &json!({"req_id": req_id, "ok": false, "error": format!("unsupported_op: {op}")}),
                );
            }
        }
    }
}
