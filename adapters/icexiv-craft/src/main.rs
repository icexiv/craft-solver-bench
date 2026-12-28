mod mapping;
mod protocol;
mod solver_bridge;

use std::collections::HashMap;
use std::io::{self, BufRead, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::Arc;
use std::time::Instant;

use craft_rl::{
    CollectibleGoalMode, ExpertOnlineSolver, ExpertSolverConfig, ExpertSolverEngine,
    MlpPolicyValueEvaluator, SpeedPreferenceMode, action_canonical_name,
};
use craft_sim::ExpertAction;
use serde::Serialize;
use serde_json::Value;

use crate::mapping::{MappedEpisode, check_and_map_case, map_step_state};
use crate::protocol::{
    EpisodeStartResponse, ErrorResponse, HelloResponse, IncomingMessage, SimpleOkResponse,
    StepResponse,
};
use crate::solver_bridge::{
    AdapterEngine, CachedSolver, SolveRequestParams, parse_collectible_goal, parse_speed_pref,
    solve_step,
};

const DEFAULT_ICXV_WEIGHTS_REL: &str = "solvers/icexiv-craft/weights/craft-rl-v1.icxv";
const LEGACY_WEIGHTS_REL: &str = "artifacts/v1/craft-rl-v1.bin";
const ADAPTER_VERSION: &str = env!("CARGO_PKG_VERSION");

fn resolve_default_weights_path() -> PathBuf {
    if let Ok(p) = std::env::var("ICEXIV_CRAFT_WEIGHTS")
        && !p.is_empty()
    {
        return PathBuf::from(p);
    }

    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe()
        && let Some(target_dir) = exe.parent().and_then(|p| p.parent())
        && let Some(adapter_dir) = target_dir.parent()
    {
        candidates.push(adapter_dir.join("../..").join(DEFAULT_ICXV_WEIGHTS_REL));
    }
    candidates.push(PathBuf::from(DEFAULT_ICXV_WEIGHTS_REL));
    candidates.push(PathBuf::from("../..").join(DEFAULT_ICXV_WEIGHTS_REL));

    if let Ok(dir) = std::env::var("ICEXIV_CRAFT_DIR")
        && !dir.is_empty()
    {
        let dir_path = PathBuf::from(dir);
        candidates.push(dir_path.join("craft-rl-v1.icxv"));
        candidates.push(dir_path.join(LEGACY_WEIGHTS_REL));
    }

    if let Ok(exe) = std::env::current_exe()
        && let Some(target_dir) = exe.parent().and_then(|p| p.parent())
        && let Some(adapter_dir) = target_dir.parent()
    {
        candidates.push(
            adapter_dir
                .join("../../solvers/icexiv-craft/repo")
                .join(LEGACY_WEIGHTS_REL),
        );
        candidates.push(
            adapter_dir
                .join("../../../icexiv-craft")
                .join(LEGACY_WEIGHTS_REL),
        );
    }
    candidates.push(PathBuf::from("solvers/icexiv-craft/repo").join(LEGACY_WEIGHTS_REL));
    candidates.push(PathBuf::from("../../solvers/icexiv-craft/repo").join(LEGACY_WEIGHTS_REL));
    candidates.push(PathBuf::from("../icexiv-craft").join(LEGACY_WEIGHTS_REL));
    candidates.push(PathBuf::from("../../../icexiv-craft").join(LEGACY_WEIGHTS_REL));

    for cand in &candidates {
        if cand.is_file() {
            return cand.clone();
        }
    }
    PathBuf::from(DEFAULT_ICXV_WEIGHTS_REL)
}

#[derive(Debug, Clone)]
struct CliConfig {
    engine: AdapterEngine,
    weights: PathBuf,
    budget_ms: Option<u64>,
    max_sims: Option<u32>,
    threads: Option<usize>,
    speed_pref: SpeedPreferenceMode,
    speed_pref_explicit: bool,
    collectible_goal: CollectibleGoalMode,
    collectible_goal_explicit: bool,
    enable_adaptive_time: bool,
    enable_adaptive_time_explicit: bool,
    sh_det_c_scale: Option<f32>,
}

fn print_usage() {
    eprintln!(
        "Usage: adapter-icexiv [OPTIONS]\n\
         \n\
         Options:\n\
         \x20 --engine <pure-rl|sh-det|puct|heuristic>   Solver engine (default: sh-det)\n\
         \x20 --weights <path>                           ICXV/EXPV weights path (default: $ICEXIV_CRAFT_WEIGHTS or solvers/icexiv-craft/weights/craft-rl-v1.icxv)\n\
         \x20 --budget-ms <N>                            Default per-step time budget in ms\n\
         \x20 --max-sims <N>                             Default max simulations per step\n\
         \x20 --threads <N>                              Default search threads (default: 1)\n\
         \x20 --speed-pref <auto|0.0..1.0>               Speed preference mode (default: auto)\n\
         \x20 --collectible-goal <multi-tier|top-tier>   Collectible/cosmic goal mode (default: multi-tier)\n\
         \x20 --no-adaptive-time                         Disable adaptive time management (ATM)\n\
         \x20 --c-scale <f32>                            Override SH-Det c_scale (default: auto 0.30 for ICXV / 1.0 for legacy)\n\
         \x20 -h, --help                                 Show this help"
    );
}

fn parse_c_scale(raw: &str) -> Result<f32, String> {
    let v: f32 = raw
        .trim()
        .parse()
        .map_err(|_| format!("invalid --c-scale '{raw}', expected positive float"))?;
    if !v.is_finite() || v <= 0.0 {
        return Err(format!(
            "invalid --c-scale '{raw}', expected finite positive float"
        ));
    }
    Ok(v)
}

fn parse_cli() -> Result<CliConfig, String> {
    let mut cfg = CliConfig {
        engine: AdapterEngine::ShDet,
        weights: resolve_default_weights_path(),
        budget_ms: None,
        max_sims: None,
        threads: None,
        speed_pref: SpeedPreferenceMode::Auto,
        speed_pref_explicit: false,
        collectible_goal: CollectibleGoalMode::MultiTier,
        collectible_goal_explicit: false,
        enable_adaptive_time: true,
        enable_adaptive_time_explicit: false,
        sh_det_c_scale: None,
    };

    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "-h" | "--help" => {
                print_usage();
                process::exit(0);
            }
            "--engine" => {
                let val = args.next().ok_or("--engine requires a value")?;
                cfg.engine = AdapterEngine::parse(&val)?;
            }
            "--weights" => {
                let val = args.next().ok_or("--weights requires a value")?;
                cfg.weights = PathBuf::from(val);
            }
            "--budget-ms" => {
                let val = args.next().ok_or("--budget-ms requires a value")?;
                cfg.budget_ms = Some(
                    val.parse::<u64>()
                        .map_err(|_| format!("invalid --budget-ms '{val}'"))?,
                );
            }
            "--max-sims" => {
                let val = args.next().ok_or("--max-sims requires a value")?;
                cfg.max_sims = Some(
                    val.parse::<u32>()
                        .map_err(|_| format!("invalid --max-sims '{val}'"))?,
                );
            }
            "--threads" => {
                let val = args.next().ok_or("--threads requires a value")?;
                let t = val
                    .parse::<usize>()
                    .map_err(|_| format!("invalid --threads '{val}'"))?;
                if t == 0 {
                    return Err("--threads must be >= 1".to_string());
                }
                cfg.threads = Some(t);
            }
            "--speed-pref" => {
                let val = args.next().ok_or("--speed-pref requires a value")?;
                cfg.speed_pref = parse_speed_pref(&val)?;
                cfg.speed_pref_explicit = true;
            }
            "--collectible-goal" => {
                let val = args.next().ok_or("--collectible-goal requires a value")?;
                cfg.collectible_goal = parse_collectible_goal(&val)?;
                cfg.collectible_goal_explicit = true;
            }
            "--no-adaptive-time" => {
                cfg.enable_adaptive_time = false;
                cfg.enable_adaptive_time_explicit = true;
            }
            "--c-scale" => {
                let val = args.next().ok_or("--c-scale requires a value")?;
                cfg.sh_det_c_scale = Some(parse_c_scale(&val)?);
            }
            other => {
                if let Some(v) = other.strip_prefix("--engine=") {
                    cfg.engine = AdapterEngine::parse(v)?;
                } else if let Some(v) = other.strip_prefix("--weights=") {
                    cfg.weights = PathBuf::from(v);
                } else if let Some(v) = other.strip_prefix("--budget-ms=") {
                    cfg.budget_ms = Some(
                        v.parse::<u64>()
                            .map_err(|_| format!("invalid --budget-ms '{v}'"))?,
                    );
                } else if let Some(v) = other.strip_prefix("--max-sims=") {
                    cfg.max_sims = Some(
                        v.parse::<u32>()
                            .map_err(|_| format!("invalid --max-sims '{v}'"))?,
                    );
                } else if let Some(v) = other.strip_prefix("--threads=") {
                    let t = v
                        .parse::<usize>()
                        .map_err(|_| format!("invalid --threads '{v}'"))?;
                    if t == 0 {
                        return Err("--threads must be >= 1".to_string());
                    }
                    cfg.threads = Some(t);
                } else if let Some(v) = other.strip_prefix("--speed-pref=") {
                    cfg.speed_pref = parse_speed_pref(v)?;
                    cfg.speed_pref_explicit = true;
                } else if let Some(v) = other.strip_prefix("--collectible-goal=") {
                    cfg.collectible_goal = parse_collectible_goal(v)?;
                    cfg.collectible_goal_explicit = true;
                } else if let Some(v) = other.strip_prefix("--c-scale=") {
                    cfg.sh_det_c_scale = Some(parse_c_scale(v)?);
                } else {
                    return Err(format!("unknown argument: {other}"));
                }
            }
        }
    }

    Ok(cfg)
}

#[inline]
fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = x;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

struct ActiveEpisode {
    mapped: MappedEpisode,
    episode_seed: u64,
    step_counter: u64,
    solver: Option<CachedSolver>,
}

fn write_json_line<W: Write, T: Serialize>(out: &mut W, msg: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *out, msg).map_err(io::Error::other)?;
    out.write_all(b"\n")?;
    out.flush()
}

fn extract_req_id_raw(line: &str) -> Option<Value> {
    serde_json::from_str::<Value>(line)
        .ok()
        .and_then(|v| v.get("req_id").cloned())
}

fn log_loaded_weights(
    weights_path: &Path,
    eval: &Arc<MlpPolicyValueEvaluator>,
    sh_det_c_scale: Option<f32>,
) {
    let probe = ExpertOnlineSolver::with_engine(
        ExpertSolverEngine::RlShDet,
        Some(Arc::clone(eval)),
        ExpertSolverConfig::default(),
    );
    let eff_c_scale = sh_det_c_scale.unwrap_or_else(|| probe.effective_sh_det_config().c_scale);
    if let Some(meta) = eval.metadata() {
        eprintln!(
            "[adapter-icexiv] loaded weights: {} ({}) | actions={} | sh_det_c_scale={:.2}",
            weights_path.display(),
            meta.compact_summary(),
            ExpertAction::ALL.len(),
            eff_c_scale
        );
    } else {
        eprintln!(
            "[adapter-icexiv] loaded weights: {} | actions={} | sh_det_c_scale={:.2}",
            weights_path.display(),
            ExpertAction::ALL.len(),
            eff_c_scale
        );
    }
}

fn main() {
    let cli = match parse_cli() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("[adapter-icexiv] CLI error: {e}");
            print_usage();
            process::exit(2);
        }
    };

    let mut engine = cli.engine;
    let mut weights_path = cli.weights.clone();
    let mut hello_budget_ms: Option<u64> = None;
    let mut hello_max_sims: Option<u32> = None;
    let mut hello_threads: Option<usize> = None;
    let mut speed_pref = cli.speed_pref;
    let mut collectible_goal = cli.collectible_goal;
    let mut enable_tree_reuse = true;
    let mut enable_adaptive_time = cli.enable_adaptive_time;
    let mut sh_det_c_scale = cli.sh_det_c_scale;
    let mut session_seed: u64 = 0x5EED_CAFE_1234_5678;

    let mut neural: Option<Arc<MlpPolicyValueEvaluator>> = if engine.requires_weights() {
        match MlpPolicyValueEvaluator::load_from_file(&weights_path) {
            Ok(eval) => {
                let eval = Arc::new(eval);
                log_loaded_weights(&weights_path, &eval, sh_det_c_scale);
                Some(eval)
            }
            Err(e) => {
                eprintln!(
                    "[adapter-icexiv] fatal: failed to load weights {}: {e}\n\
                     hint: pass --weights <path> or set ICEXIV_CRAFT_WEIGHTS=/path/to/craft-rl-v1.icxv",
                    weights_path.display()
                );
                process::exit(1);
            }
        }
    } else {
        None
    };

    let mut episodes: HashMap<String, ActiveEpisode> = HashMap::new();
    let mut recycled_solver: Option<CachedSolver> = None;
    let mut warned_puct_max_sims = false;

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[adapter-icexiv] stdin read error: {e}");
                break;
            }
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let msg: IncomingMessage = match serde_json::from_str(trimmed) {
            Ok(m) => m,
            Err(e) => {
                let err = ErrorResponse {
                    req_id: extract_req_id_raw(trimmed),
                    ok: false,
                    error: format!("invalid_request_json: {e}"),
                };
                let _ = write_json_line(&mut out, &err);
                continue;
            }
        };

        match msg {
            IncomingMessage::Hello(req) => {
                if req.protocol_version != 1 {
                    eprintln!(
                        "[adapter-icexiv] warning: expected protocol_version=1, got {}",
                        req.protocol_version
                    );
                }
                if let Some(s) = req.seed {
                    session_seed = s;
                }
                if let Some(ms) = req.budget_ms {
                    hello_budget_ms = Some(ms);
                }
                if let Some(ms) = req.max_sims {
                    hello_max_sims = Some(ms);
                }
                if let Some(t) = req.threads
                    && t > 0
                {
                    hello_threads = Some(t);
                }

                // Optional overrides via hello.solver_args
                if let Some(v) = req.solver_args.get("engine").and_then(|v| v.as_str()) {
                    match AdapterEngine::parse(v) {
                        Ok(e) => engine = e,
                        Err(err_msg) => {
                            eprintln!("[adapter-icexiv] warning: {err_msg}");
                        }
                    }
                }
                if !cli.speed_pref_explicit
                    && let Some(v) = req.solver_args.get("speed_pref")
                {
                    let parsed = if let Some(s) = v.as_str() {
                        parse_speed_pref(s)
                    } else if let Some(f) = v.as_f64() {
                        parse_speed_pref(&f.to_string())
                    } else {
                        Err("invalid speed_pref type".to_string())
                    };
                    if let Ok(sp) = parsed {
                        speed_pref = sp;
                    }
                }
                if !cli.collectible_goal_explicit
                    && let Some(v) = req
                        .solver_args
                        .get("collectible_goal")
                        .and_then(|v| v.as_str())
                {
                    match parse_collectible_goal(v) {
                        Ok(goal) => collectible_goal = goal,
                        Err(err_msg) => {
                            eprintln!("[adapter-icexiv] warning: {err_msg}");
                        }
                    }
                }
                if let Some(v) = req
                    .solver_args
                    .get("enable_tree_reuse")
                    .and_then(|v| v.as_bool())
                {
                    enable_tree_reuse = v;
                }
                if !cli.enable_adaptive_time_explicit
                    && let Some(v) = req
                        .solver_args
                        .get("enable_adaptive_time")
                        .and_then(|v| v.as_bool())
                {
                    enable_adaptive_time = v;
                }
                if cli.sh_det_c_scale.is_none()
                    && let Some(v) = req.solver_args.get("c_scale").and_then(|v| v.as_f64())
                    && v.is_finite()
                    && v > 0.0
                {
                    sh_det_c_scale = Some(v as f32);
                }
                if let Some(v) = req.solver_args.get("weights").and_then(|v| v.as_str()) {
                    let p = PathBuf::from(v);
                    if p != weights_path {
                        weights_path = p;
                        neural = None;
                        recycled_solver = None;
                        for ep in episodes.values_mut() {
                            ep.solver = None;
                        }
                    }
                }
                if engine.requires_weights() && neural.is_none() {
                    match MlpPolicyValueEvaluator::load_from_file(&weights_path) {
                        Ok(eval) => {
                            let eval = Arc::new(eval);
                            log_loaded_weights(&weights_path, &eval, sh_det_c_scale);
                            neural = Some(eval);
                        }
                        Err(e) => {
                            let err = ErrorResponse {
                                req_id: req.req_id,
                                ok: false,
                                error: format!("failed_to_load_weights: {e}"),
                            };
                            let _ = write_json_line(&mut out, &err);
                            continue;
                        }
                    }
                }

                let supported_actions: Vec<&'static str> = ExpertAction::ALL
                    .iter()
                    .map(|&a| action_canonical_name(a))
                    .collect();

                let resp = HelloResponse {
                    req_id: req.req_id,
                    ok: true,
                    solver_id: engine.solver_id().to_string(),
                    solver_name: engine.solver_name().to_string(),
                    mode: "step",
                    device: "cpu",
                    supported_actions,
                    version: ADAPTER_VERSION,
                };
                if let Err(e) = write_json_line(&mut out, &resp) {
                    eprintln!("[adapter-icexiv] stdout write error: {e}");
                    break;
                }
            }
            IncomingMessage::EpisodeStart(req) => {
                let req = *req;
                let t0 = Instant::now();
                let resp = match check_and_map_case(&req.case) {
                    Ok(mapped) => {
                        if let Some(prev) = episodes.remove(&req.episode_id)
                            && let Some(prev_solver) = prev.solver
                        {
                            prev_solver.solver.reset_search_cache();
                            if recycled_solver.is_none() {
                                recycled_solver = Some(prev_solver);
                            }
                        }
                        let ep_seed = req.episode_seed.unwrap_or_else(|| {
                            splitmix64(session_seed ^ (episodes.len() as u64))
                        });
                        let mut solver = recycled_solver.take();
                        if let Some(s) = solver.as_mut() {
                            s.solver.reset_search_cache();
                            s.solver.set_seed(ep_seed);
                        }
                        episodes.insert(
                            req.episode_id,
                            ActiveEpisode {
                                mapped,
                                episode_seed: ep_seed,
                                step_counter: 0,
                                solver,
                            },
                        );
                        EpisodeStartResponse {
                            req_id: req.req_id,
                            ok: true,
                            supported: true,
                            prepare_wall_ms: Some(t0.elapsed().as_secs_f64() * 1000.0),
                            reason: None,
                        }
                    }
                    Err(reason) => EpisodeStartResponse {
                        req_id: req.req_id,
                        ok: true,
                        supported: false,
                        prepare_wall_ms: None,
                        reason: Some(reason),
                    },
                };
                if let Err(e) = write_json_line(&mut out, &resp) {
                    eprintln!("[adapter-icexiv] stdout write error: {e}");
                    break;
                }
            }
            IncomingMessage::Step(req) => {
                let Some(ep) = episodes.get_mut(&req.episode_id) else {
                    let err = ErrorResponse {
                        req_id: Some(req.req_id),
                        ok: false,
                        error: format!("unknown_episode_id: {}", req.episode_id),
                    };
                    let _ = write_json_line(&mut out, &err);
                    continue;
                };

                let state = match map_step_state(&req.state) {
                    Ok(s) => s,
                    Err(e) => {
                        let err = ErrorResponse {
                            req_id: Some(req.req_id),
                            ok: false,
                            error: e,
                        };
                        let _ = write_json_line(&mut out, &err);
                        continue;
                    }
                };

                let _profile_cp = ep.mapped.profile.cp;
                ep.step_counter = ep.step_counter.wrapping_add(1);
                let step_seed = splitmix64(
                    ep.episode_seed
                        ^ splitmix64(session_seed)
                        ^ (u64::from(state.step).wrapping_mul(0x517C_C1B7_2722_0A95))
                        ^ ep.step_counter,
                );

                let default_budget_ms = match engine {
                    AdapterEngine::PureRl => 0,
                    AdapterEngine::ShDet | AdapterEngine::Puct | AdapterEngine::Heuristic => 50,
                };
                let effective_budget_ms = req
                    .budget_ms
                    .or(cli.budget_ms)
                    .or(hello_budget_ms)
                    .unwrap_or(default_budget_ms);
                let effective_max_sims = if req.budget_ms == Some(0) && req.max_sims.is_none() {
                    None
                } else {
                    req.max_sims.or(cli.max_sims).or(hello_max_sims)
                };
                let effective_threads = cli.threads.or(hello_threads).unwrap_or(1).max(1);

                if engine == AdapterEngine::Puct
                    && effective_max_sims.is_some_and(|n| n > 0)
                    && !warned_puct_max_sims
                {
                    eprintln!(
                        "[adapter-icexiv] note: craft-rl ExpertOnlineSolver::rl_puct uses time budget_ms ({effective_budget_ms}ms); max_sims is honored natively by sh-det (and 0 -> pure-rl)"
                    );
                    warned_puct_max_sims = true;
                }

                let params = SolveRequestParams {
                    engine,
                    budget_ms: effective_budget_ms,
                    max_sims: effective_max_sims,
                    threads: effective_threads,
                    speed_pref,
                    collectible_goal,
                    enable_tree_reuse,
                    enable_adaptive_time,
                    sh_det_c_scale,
                    seed: step_seed,
                };

                match solve_step(
                    &state,
                    &ep.mapped.spec,
                    &req.legal_actions,
                    neural.as_ref(),
                    &params,
                    &mut ep.solver,
                ) {
                    Ok(decision) => {
                        let resp = StepResponse {
                            req_id: req.req_id,
                            ok: true,
                            action: decision.action,
                            solve_wall_us: decision.solve_wall_us,
                            iterations: decision.iterations,
                        };
                        if let Err(e) = write_json_line(&mut out, &resp) {
                            eprintln!("[adapter-icexiv] stdout write error: {e}");
                            break;
                        }
                    }
                    Err(e) => {
                        let err = ErrorResponse {
                            req_id: Some(req.req_id),
                            ok: false,
                            error: e,
                        };
                        let _ = write_json_line(&mut out, &err);
                    }
                }
            }
            IncomingMessage::EpisodeEnd(req) => {
                let _ = (req.outcome, req.final_progress, req.final_quality);
                if let Some(ep) = episodes.remove(&req.episode_id)
                    && let Some(solver) = ep.solver
                {
                    solver.solver.reset_search_cache();
                    recycled_solver = Some(solver);
                }
                let resp = SimpleOkResponse {
                    req_id: Some(req.req_id),
                    ok: true,
                };
                if let Err(e) = write_json_line(&mut out, &resp) {
                    eprintln!("[adapter-icexiv] stdout write error: {e}");
                    break;
                }
            }
            IncomingMessage::Shutdown(req) => {
                episodes.clear();
                drop(recycled_solver.take());
                let resp = SimpleOkResponse {
                    req_id: req.req_id,
                    ok: true,
                };
                let _ = write_json_line(&mut out, &resp);
                break;
            }
        }
    }
}
