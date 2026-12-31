mod mapping;
mod mission_planner;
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
use crate::mission_planner::{
    ActiveMissionState, CraftExecutionPlan, MappedMissionRecipe, MissionPlannerConfig,
    MissionStrategy, SlotSolverPool, SolverCapabilitiesOutput, StepMissionTimingInput,
    infer_scoring_class_from_case, solve_native_step,
};
use crate::protocol::{
    EpisodeStartResponse, ErrorResponse, HelloResponse, IncomingMessage, MissionStartResponse,
    ReqId, SimpleOkResponse, StepResponse, parse_action_name,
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
    fix_step_seed: bool,
    mission_planner: MissionPlannerConfig,
    mission_strategy_explicit: bool,
    dualbox_tau_explicit: bool,
    dualbox_save_ratio_explicit: bool,
    timed_speed_u_explicit: bool,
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
         \x20 --fix-step-seed                            Keep fixed episode seed across steps in non-native mode (preserves search tree)\n\
         \x20 --mission-context, --native-mission        Enable Protocol v2 native Cosmic mission planning (advertises capabilities.mission_context=true)\n\
         \x20 --time-budget-aware                        Enable mission time-horizon max_steps_limit & speed preference control\n\
         \x20 --no-time-budget-aware                     Disable mission time-budget awareness\n\
         \x20 --mission-strategy <dualbox|bellman|even_cap>  Native mission charge policy (default: dualbox)\n\
         \x20 --dualbox-tau <f32>                        DualBox value-gain threshold tau (default: 0.12)\n\
         \x20 --dualbox-save-ratio <f32>                 DualBox budget ratio for save tree (default: 0.35)\n\
         \x20 --timed-speed-u <f32>                      SpeedPreference manual u when timed speed-up unlocks an extra craft (default: 0.72)\n\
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
        fix_step_seed: false,
        mission_planner: MissionPlannerConfig::default(),
        mission_strategy_explicit: false,
        dualbox_tau_explicit: false,
        dualbox_save_ratio_explicit: false,
        timed_speed_u_explicit: false,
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
            "--fix-step-seed" => {
                cfg.fix_step_seed = true;
            }
            "--mission-context" | "--native-mission" => {
                cfg.mission_planner.enabled = true;
                cfg.mission_planner.time_budget_aware = true;
            }
            "--time-budget-aware" => {
                cfg.mission_planner.time_budget_aware = true;
            }
            "--no-time-budget-aware" => {
                cfg.mission_planner.time_budget_aware = false;
            }
            "--mission-strategy" => {
                let val = args.next().ok_or("--mission-strategy requires a value")?;
                cfg.mission_planner.strategy = MissionStrategy::parse(&val)?;
                cfg.mission_strategy_explicit = true;
            }
            "--dualbox-tau" => {
                let val = args.next().ok_or("--dualbox-tau requires a value")?;
                let v: f32 = val
                    .parse()
                    .map_err(|_| format!("invalid --dualbox-tau '{val}'"))?;
                cfg.mission_planner.dualbox_tau = v.clamp(0.0, 1.0);
                cfg.dualbox_tau_explicit = true;
            }
            "--dualbox-save-ratio" => {
                let val = args.next().ok_or("--dualbox-save-ratio requires a value")?;
                let v: f32 = val
                    .parse()
                    .map_err(|_| format!("invalid --dualbox-save-ratio '{val}'"))?;
                cfg.mission_planner.dualbox_save_ratio = v.clamp(0.15, 0.70);
                cfg.dualbox_save_ratio_explicit = true;
            }
            "--timed-speed-u" => {
                let val = args.next().ok_or("--timed-speed-u requires a value")?;
                let v: f32 = val
                    .parse()
                    .map_err(|_| format!("invalid --timed-speed-u '{val}'"))?;
                cfg.mission_planner.timed_speed_u = v.clamp(0.0, 1.0);
                cfg.timed_speed_u_explicit = true;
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
                } else if let Some(v) = other.strip_prefix("--mission-strategy=") {
                    cfg.mission_planner.strategy = MissionStrategy::parse(v)?;
                    cfg.mission_strategy_explicit = true;
                } else if let Some(v) = other.strip_prefix("--dualbox-tau=") {
                    let x: f32 = v
                        .parse()
                        .map_err(|_| format!("invalid --dualbox-tau '{v}'"))?;
                    cfg.mission_planner.dualbox_tau = x.clamp(0.0, 1.0);
                    cfg.dualbox_tau_explicit = true;
                } else if let Some(v) = other.strip_prefix("--dualbox-save-ratio=") {
                    let x: f32 = v
                        .parse()
                        .map_err(|_| format!("invalid --dualbox-save-ratio '{v}'"))?;
                    cfg.mission_planner.dualbox_save_ratio = x.clamp(0.15, 0.70);
                    cfg.dualbox_save_ratio_explicit = true;
                } else if let Some(v) = other.strip_prefix("--timed-speed-u=") {
                    let x: f32 = v
                        .parse()
                        .map_err(|_| format!("invalid --timed-speed-u '{v}'"))?;
                    cfg.mission_planner.timed_speed_u = x.clamp(0.0, 1.0);
                    cfg.timed_speed_u_explicit = true;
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
    native_plan: Option<CraftExecutionPlan>,
    last_mission_elapsed_sec: f64,
    last_action_duration_sec: f64,
}

fn action_duration_sec_from_name(action: &str, timing: &StepMissionTimingInput) -> f64 {
    match action {
        "Veneration"
        | "Innovation"
        | "GreatStrides"
        | "Manipulation"
        | "WasteNot"
        | "WasteNot2"
        | "MasterMend"
        | "ImmaculateMend"
        | "Observe"
        | "TricksOfTheTrade"
        | "HeartAndSoul"
        | "CarefulObservation"
        | "TrainedPerfection"
        | "QuickInnovation"
        | "StellarSteadyHand"
        | "FinalAppraisal"
        | "MaterialMiracle" => timing.buff_sec,
        _ => timing.action_sec,
    }
}

fn write_json_line<W: Write, T: Serialize>(out: &mut W, msg: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *out, msg).map_err(io::Error::other)?;
    out.write_all(b"\n")?;
    out.flush()
}

fn extract_req_id_raw(line: &str) -> Option<ReqId> {
    serde_json::from_str::<Value>(line)
        .ok()
        .and_then(|v| v.get("req_id").cloned())
        .map(ReqId::from_value)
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
    let mut fix_step_seed = cli.fix_step_seed;
    let mut planner_cfg = cli.mission_planner.clone();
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
    let mut active_mission: Option<ActiveMissionState> = None;
    let mut slot_pool = SlotSolverPool::new(session_seed);
    let mut warned_puct_max_sims = false;

    let stdin = io::stdin();
    let mut stdin_lock = stdin.lock();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let mut line = String::with_capacity(4096);

    loop {
        line.clear();
        match stdin_lock.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {}
            Err(e) => {
                eprintln!("[adapter-icexiv] stdin read error: {e}");
                break;
            }
        }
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

                if let Some(v) = req.solver_args.get("fix_step_seed").and_then(|v| v.as_bool()) {
                    fix_step_seed = v;
                }
                if let Some(v) = req
                    .solver_args
                    .get("mission_context")
                    .or_else(|| req.solver_args.get("native_mission"))
                    .and_then(|v| v.as_bool())
                {
                    planner_cfg.enabled = v;
                    if v {
                        planner_cfg.time_budget_aware = true;
                    }
                }
                if let Some(v) = req
                    .solver_args
                    .get("time_budget_aware")
                    .and_then(|v| v.as_bool())
                {
                    planner_cfg.time_budget_aware = v;
                }
                if !cli.mission_strategy_explicit
                    && let Some(v) = req
                        .solver_args
                        .get("mission_strategy")
                        .and_then(|v| v.as_str())
                    && let Ok(st) = MissionStrategy::parse(v)
                {
                    planner_cfg.strategy = st;
                }
                if !cli.dualbox_tau_explicit
                    && let Some(v) = req.solver_args.get("dualbox_tau").and_then(|v| v.as_f64())
                    && v.is_finite()
                {
                    planner_cfg.dualbox_tau = (v as f32).clamp(0.0, 1.0);
                }
                if !cli.dualbox_save_ratio_explicit
                    && let Some(v) = req
                        .solver_args
                        .get("dualbox_save_ratio")
                        .and_then(|v| v.as_f64())
                    && v.is_finite()
                {
                    planner_cfg.dualbox_save_ratio = (v as f32).clamp(0.15, 0.70);
                }
                if !cli.timed_speed_u_explicit
                    && let Some(v) = req
                        .solver_args
                        .get("timed_speed_u")
                        .and_then(|v| v.as_f64())
                    && v.is_finite()
                {
                    planner_cfg.timed_speed_u = (v as f32).clamp(0.0, 1.0);
                }

                let supported_actions: Vec<&'static str> = ExpertAction::ALL
                    .iter()
                    .map(|&a| action_canonical_name(a))
                    .collect();

                let capabilities = Some(SolverCapabilitiesOutput {
                    mission_context: planner_cfg.enabled,
                    time_budget_aware: planner_cfg.enabled && planner_cfg.time_budget_aware,
                    supports_stellar_steady_hand: true,
                    supports_material_miracle: "full",
                    macro_reads_good_bonus: true,
                    timing_sensitive: engine != AdapterEngine::PureRl,
                    compute_profile: if engine.requires_weights() {
                        "heavy_simd"
                    } else {
                        "standard"
                    },
                    memory_profile: "low",
                    prefers_isolated_process: false,
                });

                let resp = HelloResponse {
                    req_id: req.req_id,
                    ok: true,
                    solver_id: engine.solver_id().to_string(),
                    solver_name: engine.solver_name().to_string(),
                    mode: "step",
                    device: "cpu",
                    supported_actions,
                    version: ADAPTER_VERSION,
                    capabilities,
                };
                if let Err(e) = write_json_line(&mut out, &resp) {
                    eprintln!("[adapter-icexiv] stdout write error: {e}");
                    break;
                }
            }
            IncomingMessage::MissionStart(req) => {
                let req = *req;
                let t0 = Instant::now();
                let spec = req.mission_spec;
                let mut mapped_recipes = Vec::with_capacity(spec.recipes.len());
                let mut err_reason: Option<String> = None;

                for entry in &spec.recipes {
                    match check_and_map_case(&entry.case) {
                        Ok(mapped) => {
                            let scoring_class = infer_scoring_class_from_case(
                                entry.case.recipe.is_collectable,
                                entry.case.recipe.can_hq,
                                entry.case.recipe.required_quality,
                                &mapped.spec,
                                &entry.role,
                            );
                            let rid = entry.case.recipe_id.unwrap_or(0);
                            mapped_recipes.push(MappedMissionRecipe {
                                recipe_id: rid,
                                role: entry.role.clone(),
                                ingredients: entry.ingredients.clone(),
                                scoring_class,
                                base_spec: mapped.spec,
                            });
                        }
                        Err(reason) => {
                            err_reason = Some(reason);
                            break;
                        }
                    }
                }

                let resp = if let Some(reason) = err_reason {
                    active_mission = None;
                    MissionStartResponse {
                        req_id: req.req_id,
                        ok: true,
                        supported: false,
                        prepare_wall_ms: None,
                        reason: Some(reason),
                    }
                } else {
                    let prev_calib = active_mission
                        .take()
                        .map(|m| m.calib_cache)
                        .unwrap_or_default();
                    let mut st = ActiveMissionState::new(
                        spec.id,
                        spec.mission_id,
                        &spec.mission_type,
                        &spec.duty_action,
                        spec.total_duty_charges,
                        spec.time_limit_sec,
                        spec.bronze_score,
                        spec.silver_score,
                        spec.gold_score,
                        spec.stages.unwrap_or_default(),
                        spec.timing_model,
                        mapped_recipes,
                        neural.as_ref(),
                    );
                    if !prev_calib.is_empty() {
                        for (k, v) in prev_calib {
                            st.calib_cache.entry(k).or_insert(v);
                        }
                    }
                    active_mission = Some(st);
                    slot_pool.clear_trees();
                    MissionStartResponse {
                        req_id: req.req_id,
                        ok: true,
                        supported: true,
                        prepare_wall_ms: Some(t0.elapsed().as_secs_f64() * 1000.0),
                        reason: None,
                    }
                };
                if let Err(e) = write_json_line(&mut out, &resp) {
                    eprintln!("[adapter-icexiv] stdout write error: {e}");
                    break;
                }
            }
            IncomingMessage::MissionEnd(req) => {
                let _ = (req.mission_episode_id, req.mission_id, req.outcome, req.summary);
                slot_pool.clear_trees();
                let resp = SimpleOkResponse {
                    req_id: Some(req.req_id),
                    ok: true,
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
                        let native_plan = if planner_cfg.enabled
                            && let Some(ctx) = req.mission_context.as_ref()
                            && let Some(mission_st) = active_mission.as_mut()
                        {
                            slot_pool.begin_episode(ep_seed);
                            Some(mission_st.plan_episode_start(
                                &mapped.spec,
                                ctx,
                                &planner_cfg,
                                neural.as_ref(),
                            ))
                        } else {
                            None
                        };
                        let last_mission_elapsed_sec = req
                            .mission_context
                            .as_ref()
                            .map(|c| c.mission_elapsed_sec)
                            .unwrap_or(0.0);
                        let mut solver = if native_plan.is_some() {
                            None
                        } else {
                            recycled_solver.take()
                        };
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
                                native_plan,
                                last_mission_elapsed_sec,
                                last_action_duration_sec: 0.0,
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

                if let Some(ctx) = req.mission_context.as_ref() {
                    ep.last_mission_elapsed_sec = ctx.mission_elapsed_sec;
                }

                // Native Protocol v2 mission-aware path (slot-isolated search trees, zero mid-craft set_seed reset).
                if planner_cfg.enabled
                    && let Some(ctx) = req.mission_context.as_ref()
                    && let Some(plan) = ep.native_plan.as_mut()
                {
                    let duty_action = active_mission
                        .as_ref()
                        .map(|m| m.duty_action)
                        .unwrap_or(ctx.duty_action);
                    let zero_budget = (effective_budget_ms == 0 && effective_max_sims.is_none())
                        || effective_max_sims == Some(0);
                    let eff_engine = if zero_budget && engine.requires_weights() {
                        ExpertSolverEngine::PureRl
                    } else {
                        engine.to_craft_rl()
                    };
                    match solve_native_step(
                        &state,
                        ctx,
                        plan,
                        &planner_cfg,
                        duty_action,
                        eff_engine,
                        effective_budget_ms,
                        effective_max_sims,
                        sh_det_c_scale,
                        effective_threads,
                        enable_tree_reuse,
                        enable_adaptive_time,
                        &req.legal_actions,
                        parse_action_name,
                        neural.as_ref(),
                        &mut slot_pool,
                    ) {
                        Ok(dec) => {
                            ep.last_action_duration_sec =
                                action_duration_sec_from_name(&dec.action, &ctx.timing_model);
                            let resp = StepResponse {
                                req_id: req.req_id,
                                ok: true,
                                action: dec.action,
                                solve_wall_us: dec.solve_wall_us,
                                iterations: dec.iterations,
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
                    continue;
                }

                let params = SolveRequestParams {
                    engine,
                    budget_ms: effective_budget_ms,
                    max_sims: effective_max_sims,
                    threads: effective_threads,
                    speed_pref,
                    max_steps_limit: None,
                    collectible_goal,
                    enable_tree_reuse,
                    enable_adaptive_time,
                    reset_seed_each_step: !fix_step_seed,
                    sh_det_c_scale,
                    seed: if fix_step_seed {
                        ep.episode_seed
                    } else {
                        step_seed
                    },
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
                if let Some(ep) = episodes.remove(&req.episode_id) {
                    if ep.native_plan.is_some() {
                        if let Some(m) = active_mission.as_mut() {
                            m.record_craft_finished(
                                ep.last_mission_elapsed_sec + ep.last_action_duration_sec,
                            );
                        }
                        slot_pool.clear_trees();
                    }
                    if let Some(solver) = ep.solver {
                        solver.solver.reset_search_cache();
                        recycled_solver = Some(solver);
                    }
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
                let _ = active_mission.take();
                slot_pool.clear_trees();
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
