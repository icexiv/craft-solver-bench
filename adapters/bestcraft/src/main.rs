use app_libs::ffxiv_crafting::{
    self, Actions, Attributes, Caches, Condition, Recipe, RecipeLevel, Status,
};
use app_libs::solver::{depth_first_search_solver, reflect_solver};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::env;
use std::io::{self, BufRead, Write};
use std::process;
use std::time::Instant;

const VERSION: &str = "28a119f";
const DEFAULT_MAX_DP_MIB: u64 = 6144; // 6 GiB hard OOM guard
const MAX_DFS_DEPTH: usize = 5;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SolverMode {
    ReflectDp,
    ReflectDpLite,
    Dfs,
}

impl SolverMode {
    fn parse(s: &str) -> Result<Self, String> {
        match s {
            "reflect-dp" | "reflect" => Ok(Self::ReflectDp),
            "reflect-dp-lite" | "reflect-lite" => Ok(Self::ReflectDpLite),
            "dfs" => Ok(Self::Dfs),
            other => Err(format!(
                "unknown mode '{other}' (expected reflect-dp, reflect-dp-lite, or dfs)"
            )),
        }
    }

    fn solver_id(self) -> &'static str {
        match self {
            Self::ReflectDp => "bestcraft-reflect-dp",
            Self::ReflectDpLite => "bestcraft-reflect-dp-lite",
            Self::Dfs => "bestcraft-dfs",
        }
    }

    fn solver_name(self) -> &'static str {
        match self {
            Self::ReflectDp => "BestCraft (Reflect DP)",
            Self::ReflectDpLite => "BestCraft (Reflect DP Lite)",
            Self::Dfs => "BestCraft (DFS)",
        }
    }
}

#[derive(Clone, Debug)]
struct Config {
    mode: SolverMode,
    max_dp_mib: u64,
    use_waste_not: usize,
    use_observe: bool,
    dfs_depth: usize,
    reject_expert: bool,
    solver_id_override: Option<String>,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            mode: SolverMode::ReflectDp,
            max_dp_mib: DEFAULT_MAX_DP_MIB,
            use_waste_not: 0,
            use_observe: true,
            dfs_depth: MAX_DFS_DEPTH,
            reject_expert: false,
            solver_id_override: None,
        }
    }
}

#[derive(Debug, Deserialize)]
struct CaseInput {
    #[serde(default)]
    #[allow(dead_code)]
    id: Option<String>,
    recipe: RecipeInput,
    crafter: CrafterInput,
}

#[derive(Debug, Deserialize)]
struct RecipeInput {
    recipe_level: i32,
    class_job_level: u8,
    #[serde(default)]
    stars: u8,
    max_progress: u64,
    max_quality: u32,
    #[serde(default)]
    target_quality: Option<u32>,
    #[serde(default)]
    min_quality: Option<u32>,
    #[serde(default)]
    initial_quality: u32,
    #[serde(alias = "durability")]
    max_durability: u64,
    #[serde(default = "default_u32_100")]
    progress_divider: u32,
    #[serde(default = "default_u32_100")]
    quality_divider: u32,
    #[serde(default = "default_u32_100")]
    progress_modifier: u32,
    #[serde(default = "default_u32_100")]
    quality_modifier: u32,
    #[serde(default)]
    is_expert: bool,
    #[serde(default = "default_conditions_flag")]
    conditions_flag: u16,
    #[serde(default)]
    stellar_steady_hand_charges: u8,
}

#[derive(Debug, Deserialize)]
struct CrafterInput {
    level: u8,
    craftsmanship: i32,
    control: i32,
    #[serde(alias = "cp")]
    max_cp: i32,
    #[serde(default)]
    manipulation: bool,
    #[serde(default)]
    specialist: bool,
    #[serde(default)]
    base_progress: Option<f32>,
    #[serde(default)]
    base_quality: Option<f32>,
}

fn default_u32_100() -> u32 {
    100
}

fn default_conditions_flag() -> u16 {
    15
}

fn action_to_protocol_name(action: Actions) -> &'static str {
    match action {
        Actions::BasicSynthesis => "BasicSynthesis",
        Actions::BasicTouch => "BasicTouch",
        Actions::MastersMend => "MasterMend",
        Actions::HastyTouch => "HastyTouch",
        Actions::RapidSynthesis => "RapidSynthesis",
        Actions::Observe => "Observe",
        Actions::TricksOfTheTrade => "TricksOfTheTrade",
        Actions::WasteNot => "WasteNot",
        Actions::Veneration => "Veneration",
        Actions::StandardTouch => "StandardTouch",
        Actions::GreatStrides => "GreatStrides",
        Actions::Innovation => "Innovation",
        Actions::FinalAppraisal => "FinalAppraisal",
        Actions::WasteNotII => "WasteNot2",
        Actions::ByregotsBlessing => "ByregotsBlessing",
        Actions::PreciseTouch => "PreciseTouch",
        Actions::MuscleMemory => "MuscleMemory",
        Actions::CarefulSynthesis => "CarefulSynthesis",
        Actions::Manipulation => "Manipulation",
        Actions::PrudentTouch => "PrudentTouch",
        Actions::AdvancedTouch => "AdvancedTouch",
        Actions::Reflect => "Reflect",
        Actions::PreparatoryTouch => "PreparatoryTouch",
        Actions::Groundwork => "Groundwork",
        Actions::DelicateSynthesis => "DelicateSynthesis",
        Actions::IntensiveSynthesis => "IntensiveSynthesis",
        Actions::TrainedEye => "TrainedEye",
        Actions::PrudentSynthesis => "PrudentSynthesis",
        Actions::TrainedFinesse => "TrainedFinesse",
        Actions::CarefulObservation => "CarefulObservation",
        Actions::HeartAndSoul => "HeartAndSoul",
        Actions::RefinedTouch => "RefinedTouch",
        Actions::DaringTouch => "DaringTouch",
        Actions::QuickInnovation => "QuickInnovation",
        Actions::ImmaculateMend => "ImmaculateMend",
        Actions::TrainedPerfection => "TrainedPerfection",
        Actions::StellarSteadyHand => "StellarSteadyHand",
        Actions::RapidSynthesisFail => "RapidSynthesis",
        Actions::HastyTouchFail => "HastyTouch",
        Actions::DaringTouchFail => "DaringTouch",
    }
}

fn supported_actions_for_config(cfg: &Config) -> Vec<&'static str> {
    match cfg.mode {
        SolverMode::ReflectDp | SolverMode::ReflectDpLite => {
            let mut list = vec![
                "Reflect",
                "BasicSynthesis",
                "CarefulSynthesis",
                "Groundwork",
                "DelicateSynthesis",
                "IntensiveSynthesis",
                "PrudentSynthesis",
                "BasicTouch",
                "StandardTouch",
                "AdvancedTouch",
                "PrudentTouch",
                "PreparatoryTouch",
                "RefinedTouch",
                "ByregotsBlessing",
                "TrainedFinesse",
                "Veneration",
                "Innovation",
                "GreatStrides",
                "MasterMend",
                "ImmaculateMend",
                "TrainedPerfection",
            ];
            if cfg.mode == SolverMode::ReflectDp {
                list.push("Manipulation");
            }
            if cfg.use_waste_not >= 4 {
                list.push("WasteNot");
            }
            if cfg.use_waste_not >= 8 {
                list.push("WasteNot2");
            }
            if cfg.use_observe {
                list.push("Observe");
            }
            list
        }
        SolverMode::Dfs => vec![
            "BasicSynthesis",
            "BasicTouch",
            "RefinedTouch",
            "MasterMend",
            "Observe",
            "TricksOfTheTrade",
            "WasteNot",
            "Veneration",
            "StandardTouch",
            "GreatStrides",
            "Innovation",
            "FinalAppraisal",
            "WasteNot2",
            "ByregotsBlessing",
            "PreciseTouch",
            "MuscleMemory",
            "CarefulSynthesis",
            "Manipulation",
            "PrudentTouch",
            "Reflect",
            "PreparatoryTouch",
            "Groundwork",
            "DelicateSynthesis",
            "IntensiveSynthesis",
            "TrainedEye",
            "AdvancedTouch",
            "PrudentSynthesis",
            "TrainedFinesse",
            "HeartAndSoul",
            "ImmaculateMend",
            "TrainedPerfection",
            "QuickInnovation",
        ],
    }
}

fn estimate_reflect_dp_bytes(
    du: u16,
    cp: i32,
    use_manipulation: bool,
    use_waste_not: usize,
    use_observe: bool,
) -> u128 {
    // Matches reflect_solver::solve() exact dimension calculation:
    // wn_passed = (0 + 1).max(use_waste_not + 1) = use_waste_not + 1
    // QualitySolver dim[5] = wn_passed + 1 = use_waste_not + 2
    let mn_dim = if use_manipulation { 9u128 } else { 1u128 };
    let wn_dim = (use_waste_not as u128) + 2;
    let du_dim = (du as u128) / 5 + 1;
    let cp_dim = (cp as u128) + 1;
    let obz_dim = if use_observe { 2u128 } else { 1u128 };

    // QualitySolver: [4, 11, 5, 4, mn_dim, wn_dim, 3, du_dim, cp_dim] * 8 bytes
    let q_bytes = 4u128 * 11 * 5 * 4 * mn_dim * wn_dim * 3 * du_dim * cp_dim * 8;
    // ProgressSolver: [obz_dim, 5, mn_dim, wn_dim, 3, du_dim, cp_dim] * 6 bytes
    let p_bytes = obz_dim * 5 * mn_dim * wn_dim * 3 * du_dim * cp_dim * 6;
    q_bytes + p_bytes
}

#[derive(Serialize)]
struct HelloCapabilities {
    mission_context: bool,
    time_budget_aware: bool,
    supports_stellar_steady_hand: bool,
    supports_material_miracle: &'static str,
    macro_reads_good_bonus: bool,
    timing_sensitive: bool,
    compute_profile: &'static str,
    memory_profile: &'static str,
    prefers_isolated_process: bool,
}

#[derive(Serialize)]
struct HelloResp {
    #[serde(skip_serializing_if = "Option::is_none")]
    req_id: Option<Value>,
    ok: bool,
    solver_id: String,
    solver_name: String,
    mode: &'static str,
    device: &'static str,
    supported_actions: Vec<&'static str>,
    version: &'static str,
    capabilities: HelloCapabilities,
}

#[derive(Serialize)]
struct MacroSupportedResp {
    req_id: Value,
    ok: bool,
    supported: bool,
    actions: Vec<&'static str>,
    solve_wall_ms: f64,
    iterations: u64,
    notes: String,
}

#[derive(Serialize)]
struct MacroUnsupportedResp {
    req_id: Value,
    ok: bool,
    supported: bool,
    reason: &'static str,
    actions: Vec<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    notes: Option<String>,
}

fn write_json<T: Serialize>(out: &mut impl Write, val: &T) {
    let line = serde_json::to_string(val).expect("serialize response");
    writeln!(out, "{line}").expect("write stdout");
    out.flush().expect("flush stdout");
}

fn print_usage() {
    eprintln!(
        "Usage: adapter-bestcraft [options]\n\
         Options:\n\
           --mode <reflect-dp|reflect-dp-lite|dfs>  Solver mode (default: reflect-dp)\n\
           --max-dp-mib <u64>                       Hard virtual DP table OOM guard in MiB (default: 6144)\n\
           --use-waste-not <0|4|8>                  WasteNot dimension for reflect DP (default: 0)\n\
           --no-observe                             Disable Observe dimension in reflect DP\n\
           --depth <usize>                          Max DFS depth, capped at <= 5 (default: 5)\n\
           --reject-expert                          Return supported:false on is_expert recipes\n\
           --solver-id <id>                         Override solver_id reported in hello"
    );
}

fn next_arg(args: &[String], i: &mut usize, flag: &str) -> String {
    *i += 1;
    if *i >= args.len() {
        eprintln!("Missing value for {flag}");
        process::exit(2);
    }
    args[*i].clone()
}

fn parse_cli() -> Config {
    let args: Vec<String> = env::args().collect();
    let mut cfg = Config::default();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--mode" => {
                let val = next_arg(&args, &mut i, "--mode");
                cfg.mode = SolverMode::parse(&val).unwrap_or_else(|e| {
                    eprintln!("{e}");
                    process::exit(2);
                });
            }
            "--max-dp-mib" => {
                cfg.max_dp_mib = next_arg(&args, &mut i, "--max-dp-mib")
                    .parse()
                    .expect("invalid --max-dp-mib");
            }
            "--use-waste-not" => {
                cfg.use_waste_not = next_arg(&args, &mut i, "--use-waste-not")
                    .parse()
                    .expect("invalid --use-waste-not");
            }
            "--no-observe" => cfg.use_observe = false,
            "--depth" => {
                let d: usize = next_arg(&args, &mut i, "--depth")
                    .parse()
                    .expect("invalid --depth");
                cfg.dfs_depth = d.min(MAX_DFS_DEPTH);
            }
            "--reject-expert" => cfg.reject_expert = true,
            "--allow-expert-static" => cfg.reject_expert = false,
            "--solver-id" => cfg.solver_id_override = Some(next_arg(&args, &mut i, "--solver-id")),
            "-h" | "--help" => {
                print_usage();
                process::exit(0);
            }
            other => {
                eprintln!("Unknown argument: {other}");
                process::exit(2);
            }
        }
        i += 1;
    }
    cfg
}

fn apply_solver_args(cfg: &mut Config, solver_args: &Value) -> Result<(), String> {
    let Some(obj) = solver_args.as_object() else {
        return Ok(());
    };
    if let Some(m) = obj.get("mode").and_then(|v| v.as_str()) {
        cfg.mode = SolverMode::parse(m)?;
    }
    if let Some(mib) = obj.get("max_dp_mib").and_then(|v| v.as_u64()) {
        cfg.max_dp_mib = mib;
    }
    if let Some(wn) = obj.get("use_waste_not").and_then(|v| v.as_u64()) {
        cfg.use_waste_not = wn as usize;
    }
    if let Some(obz) = obj.get("use_observe").and_then(|v| v.as_bool()) {
        cfg.use_observe = obz;
    }
    if let Some(d) = obj.get("depth").and_then(|v| v.as_u64()) {
        cfg.dfs_depth = (d as usize).min(MAX_DFS_DEPTH);
    }
    if let Some(rej) = obj.get("reject_expert").and_then(|v| v.as_bool()) {
        cfg.reject_expert = rej;
    }
    Ok(())
}

fn handle_solve_macro(req_id: Value, case: CaseInput, cfg: &Config, out: &mut impl Write) {
    let r = &case.recipe;
    let c = &case.crafter;

    if cfg.reject_expert && r.is_expert {
        write_json(
            out,
            &MacroUnsupportedResp {
                req_id,
                ok: true,
                supported: false,
                reason: "deterministic_white_orb_only",
                actions: vec![],
                notes: Some("reject_expert enabled; BestCraft native solvers only model static Normal condition".to_string()),
            },
        );
        return;
    }

    if r.max_progress == 0 || r.max_progress > u16::MAX as u64 {
        write_json(
            out,
            &MacroUnsupportedResp {
                req_id,
                ok: true,
                supported: false,
                reason: if r.max_progress > u16::MAX as u64 {
                    "max_progress_exceeds_u16"
                } else {
                    "invalid_recipe_parameters"
                },
                actions: vec![],
                notes: Some(format!("max_progress={}", r.max_progress)),
            },
        );
        return;
    }

    if r.max_durability == 0 || r.max_durability > u16::MAX as u64 || c.max_cp < 0 {
        write_json(
            out,
            &MacroUnsupportedResp {
                req_id,
                ok: true,
                supported: false,
                reason: "invalid_recipe_parameters",
                actions: vec![],
                notes: Some(format!(
                    "max_durability={}, max_cp={}",
                    r.max_durability, c.max_cp
                )),
            },
        );
        return;
    }

    let difficulty = r.max_progress as u16;
    let durability = r.max_durability as u16;
    let target_quality = r
        .target_quality
        .or(r.min_quality)
        .filter(|&q| q > 0)
        .unwrap_or(r.max_quality)
        .min(r.max_quality);

    // Construct RecipeLevel directly from authoritative case.recipe fields (with table fallback for suggested_craftsmanship)
    // so 7.55+ placeholder rows (e.g. rlv=776) in ffxiv-crafting v7.4.5 never corrupt parameters.
    let base_rlv = ffxiv_crafting::data::recipe_level_table(r.recipe_level);
    let rlv = RecipeLevel {
        id: r.recipe_level,
        class_job_level: r.class_job_level,
        stars: r.stars,
        suggested_craftsmanship: base_rlv.suggested_craftsmanship,
        difficulty,
        quality: target_quality,
        progress_divider: r.progress_divider.clamp(1, u32::from(u8::MAX)) as u8,
        quality_divider: r.quality_divider.clamp(1, u32::from(u8::MAX)) as u8,
        progress_modifier: r.progress_modifier.min(u32::from(u8::MAX)) as u8,
        quality_modifier: r.quality_modifier.min(u32::from(u8::MAX)) as u8,
        durability,
        conditions_flag: r.conditions_flag,
    };

    let recipe = Recipe {
        rlv,
        job_level: r.class_job_level,
        difficulty,
        quality: target_quality,
        durability,
        conditions_flag: r.conditions_flag,
    };

    let attrs = Attributes {
        level: c.level,
        craftsmanship: c.craftsmanship,
        control: c.control,
        craft_points: c.max_cp,
    };

    let mut status = Status::new(attrs, recipe);
    if let (Some(bp), Some(bt)) = (c.base_progress, c.base_quality)
        && bp > 0.0
        && bt > 0.0
    {
        status.caches = Caches {
            base_synth: bp,
            base_touch: bt,
        };
    }
    status.quality = r.initial_quality.min(target_quality);
    // Always solve under static Normal condition to prevent Condition::Primed array-index panic in reflect_solver
    status.condition = Condition::Normal;
    status.limits.stellar_steady_hand_charged = r.stellar_steady_hand_charges;

    match cfg.mode {
        SolverMode::ReflectDp | SolverMode::ReflectDpLite => {
            if !durability.is_multiple_of(5) {
                write_json(
                    out,
                    &MacroUnsupportedResp {
                        req_id,
                        ok: true,
                        supported: false,
                        reason: "durability_not_multiple_of_5",
                        actions: vec![],
                        notes: Some(format!("durability={durability}")),
                    },
                );
                return;
            }

            let want_mn = cfg.mode == SolverMode::ReflectDp;
            // Only allocate Manipulation DP dimension when crafter actually has Manipulation unlocked
            let eff_mn = want_mn && c.manipulation && c.level >= 65;
            let eff_wn = if c.level < 15 {
                0
            } else if c.level < 47 {
                cfg.use_waste_not.min(4)
            } else {
                cfg.use_waste_not
            };
            let eff_obz = cfg.use_observe && c.level >= 13;

            let dp_bytes =
                estimate_reflect_dp_bytes(durability, c.max_cp, eff_mn, eff_wn, eff_obz);
            let max_dp_bytes = (cfg.max_dp_mib as u128) * 1024 * 1024;
            let dp_mib = (dp_bytes as f64) / (1024.0 * 1024.0);

            if dp_bytes > max_dp_bytes {
                write_json(
                    out,
                    &MacroUnsupportedResp {
                        req_id,
                        ok: true,
                        supported: false,
                        reason: "dp_table_exceeds_memory_limit",
                        actions: vec![],
                        notes: Some(format!(
                            "estimated_dp_mib={dp_mib:.1} > limit_mib={} (mn={eff_mn}, wn={eff_wn}, obz={eff_obz}, du={durability}, cp={})",
                            cfg.max_dp_mib, c.max_cp
                        )),
                    },
                );
                return;
            }

            let t0 = Instant::now();
            let raw_actions = reflect_solver::solve(status.clone(), eff_mn, eff_wn, eff_obz);
            let wall_ms = (t0.elapsed().as_secs_f64() * 1000.0 * 1000.0).round() / 1000.0;

            let sim = app_libs::simulate(status.clone(), raw_actions.clone());
            let completed = sim.status.progress >= difficulty;
            let actions: Vec<&'static str> = raw_actions
                .iter()
                .map(|&a| action_to_protocol_name(a))
                .collect();

            let notes = format!(
                "mode={}; mn={eff_mn}, wn={eff_wn}, obz={eff_obz}, dp_virtual_mib={dp_mib:.1}, expert_static={}, sim_completed={completed}, sim_progress={}/{difficulty}, sim_quality={}/{target_quality}, sim_errors={}",
                cfg.mode.solver_id(),
                r.is_expert,
                sim.status.progress,
                sim.status.quality,
                sim.errors.len(),
            );

            write_json(
                out,
                &MacroSupportedResp {
                    req_id,
                    ok: true,
                    supported: true,
                    actions,
                    solve_wall_ms: wall_ms,
                    iterations: 0,
                    notes,
                },
            );
        }
        SolverMode::Dfs => {
            let depth = cfg.dfs_depth.min(MAX_DFS_DEPTH);
            let t0 = Instant::now();
            let raw_actions = depth_first_search_solver::solve(status.clone(), depth, c.specialist);
            let wall_ms = (t0.elapsed().as_secs_f64() * 1000.0 * 1000.0).round() / 1000.0;

            let sim = app_libs::simulate(status.clone(), raw_actions.clone());
            let completed = sim.status.progress >= difficulty;
            let actions: Vec<&'static str> = raw_actions
                .iter()
                .map(|&a| action_to_protocol_name(a))
                .collect();

            let mut notes = format!(
                "mode=bestcraft-dfs; depth={depth}, specialist={}, expert_static={}, sim_completed={completed}, sim_progress={}/{difficulty}, sim_quality={}/{target_quality}, sim_errors={}",
                c.specialist,
                r.is_expert,
                sim.status.progress,
                sim.status.quality,
                sim.errors.len(),
            );
            if !c.manipulation && c.level >= 65 {
                notes.push_str("; upstream_dfs_cannot_disable_manipulation");
            }

            write_json(
                out,
                &MacroSupportedResp {
                    req_id,
                    ok: true,
                    supported: true,
                    actions,
                    solve_wall_ms: wall_ms,
                    iterations: 0,
                    notes,
                },
            );
        }
    }
}

fn main() {
    let mut cfg = parse_cli();
    let stdin = io::stdin();
    let mut stdout = io::BufWriter::new(io::stdout().lock());

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[adapter-bestcraft] stdin read error: {e}");
                break;
            }
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let msg: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                write_json(
                    &mut stdout,
                    &serde_json::json!({"ok": false, "error": format!("invalid_json: {e}")}),
                );
                continue;
            }
        };

        let op = msg.get("op").and_then(|v| v.as_str()).unwrap_or("");
        let req_id_opt = msg.get("req_id").cloned();
        let req_id = req_id_opt.clone().unwrap_or(Value::Null);

        match op {
            "hello" => {
                if let Some(sa) = msg.get("solver_args")
                    && let Err(e) = apply_solver_args(&mut cfg, sa)
                {
                    let mut resp = serde_json::json!({"ok": false, "error": e});
                    if let Some(id) = req_id_opt {
                        resp["req_id"] = id;
                    }
                    write_json(&mut stdout, &resp);
                    continue;
                }
                let solver_id = cfg
                    .solver_id_override
                    .clone()
                    .unwrap_or_else(|| cfg.mode.solver_id().to_string());
                write_json(
                    &mut stdout,
                    &HelloResp {
                        req_id: req_id_opt,
                        ok: true,
                        solver_id,
                        solver_name: cfg.mode.solver_name().to_string(),
                        mode: "macro",
                        device: "cpu",
                        supported_actions: supported_actions_for_config(&cfg),
                        version: VERSION,
                        capabilities: HelloCapabilities {
                            mission_context: false,
                            time_budget_aware: false,
                            supports_stellar_steady_hand: false,
                            supports_material_miracle: "none",
                            macro_reads_good_bonus: false,
                            timing_sensitive: true,
                            compute_profile: "memory_heavy",
                            memory_profile: "high",
                            prefers_isolated_process: true,
                        },
                    },
                );
            }
            "solve_macro" => {
                let Some(case_val) = msg.get("case") else {
                    write_json(
                        &mut stdout,
                        &serde_json::json!({"req_id": req_id, "ok": false, "error": "missing_case"}),
                    );
                    continue;
                };
                match serde_json::from_value::<CaseInput>(case_val.clone()) {
                    Ok(case) => handle_solve_macro(req_id, case, &cfg, &mut stdout),
                    Err(e) => {
                        write_json(
                            &mut stdout,
                            &serde_json::json!({"req_id": req_id, "ok": false, "error": format!("invalid_case: {e}")}),
                        );
                    }
                }
            }
            "shutdown" => {
                let mut resp = serde_json::json!({"ok": true});
                if let Some(id) = req_id_opt {
                    resp["req_id"] = id;
                }
                write_json(&mut stdout, &resp);
                break;
            }
            other => {
                let mut resp = serde_json::json!({"ok": false, "error": format!("unknown_op:{other}")});
                if !req_id.is_null() {
                    resp["req_id"] = req_id;
                }
                write_json(&mut stdout, &resp);
            }
        }
    }
}
