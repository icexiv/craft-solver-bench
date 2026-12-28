use app_libs::ffxiv_crafting::{
    self, Actions, Attributes, Caches, Condition, Recipe, RecipeLevel, Status,
};
use app_libs::solver::{
    depth_first_search_solver, normal_progress_solver, reflect_solver,
};
use serde::{Deserialize, Serialize};
use std::env;
use std::fs;
use std::mem::size_of;
use std::process;
use std::time::Instant;

#[derive(Debug, Deserialize)]
struct SpecJson {
    #[serde(default)]
    name: Option<String>,
    recipe_level: i32,
    job_level: u8,
    max_progress: u16,
    max_quality: u32,
    max_durability: u16,
    #[serde(default)]
    base_progress: Option<f32>,
    #[serde(default)]
    base_quality: Option<f32>,
    #[serde(default = "default_level")]
    crafter_level: u8,
    #[serde(default)]
    craftsmanship: i32,
    #[serde(default)]
    control: i32,
    max_cp: i32,
    #[serde(default)]
    initial_quality: u32,
    #[serde(default = "default_conditions_flag")]
    conditions_flag: u16,
    #[serde(default)]
    stellar_steady_hand_charges: u8,
}

fn default_level() -> u8 {
    100
}
fn default_conditions_flag() -> u16 {
    15
}

#[derive(Debug, Serialize)]
struct RunReport {
    solver: String,
    case_name: String,
    recipe: RecipeSummary,
    attributes: Attributes,
    params: serde_json::Value,
    predicted_dp_bytes: Option<DpMemoryEstimate>,
    elapsed_ms: f64,
    action_count: usize,
    actions: Vec<String>,
    final_progress: u16,
    target_progress: u16,
    final_quality: u32,
    target_quality: u32,
    final_durability: u16,
    cp_used: i32,
    max_cp: i32,
    completed: bool,
    hq_probability: Option<i32>,
    sim_error_count: usize,
}

#[derive(Debug, Serialize)]
struct RecipeSummary {
    rlv: i32,
    job_level: u8,
    difficulty: u16,
    quality: u32,
    durability: u16,
    conditions_flag: u16,
    base_synth: f32,
    base_touch: f32,
}

#[derive(Debug, Serialize)]
struct DpMemoryEstimate {
    quality_slot_bytes: usize,
    progress_slot_bytes: usize,
    quality_table_dims: [usize; 9],
    progress_table_dims: [usize; 7],
    quality_table_bytes: usize,
    progress_table_bytes: usize,
    total_table_bytes: usize,
}

fn estimate_reflect_dp_bytes(
    du: u16,
    cp: i32,
    use_manipulation: bool,
    use_waste_not: usize,
    use_observe: bool,
) -> DpMemoryEstimate {
    // Matches reflect_solver::solve() exact dimension calculation:
    // wn_passed = (0 + 1).max(use_waste_not + 1) = use_waste_not + 1
    // QualitySolver dim[5] = wn_passed + 1 = use_waste_not + 2
    let wn_passed = use_waste_not + 1;
    let q_dims = [
        4,
        11,
        5,
        4,
        use_manipulation as usize * 8 + 1,
        wn_passed + 1,
        3,
        du as usize / 5 + 1,
        cp as usize + 1,
    ];
    let p_dims = [
        use_observe as usize + 1,
        5,
        use_manipulation as usize * 8 + 1,
        wn_passed + 1,
        3,
        du as usize / 5 + 1,
        cp as usize + 1,
    ];
    // SolverSlot<u32> = { value: u32 (4), step: u16 (2), action: Option<Actions> (1), is_some: bool (1) } = 8 B
    // SolverSlot<u16> = { value: u16 (2), step: u16 (2), action: Option<Actions> (1), is_some: bool (1) } = 6 B
    let q_slot = 8usize;
    let p_slot = 6usize;
    let q_cells: usize = q_dims.iter().product();
    let p_cells: usize = p_dims.iter().product();
    let q_bytes = q_cells * q_slot;
    let p_bytes = p_cells * p_slot;
    DpMemoryEstimate {
        quality_slot_bytes: q_slot,
        progress_slot_bytes: p_slot,
        quality_table_dims: q_dims,
        progress_table_dims: p_dims,
        quality_table_bytes: q_bytes,
        progress_table_bytes: p_bytes,
        total_table_bytes: q_bytes + p_bytes,
    }
}

fn print_usage() {
    eprintln!(
        "Usage: bestcraft-cli --solver <dfs|nq|reflect|info> [options]\n\
         Options:\n\
           --case <name>            Label for report output\n\
           --spec-json <path>       Load recipe/crafter spec from JSON file\n\
           --rlv <i32>              RecipeLevelTable ID (default: 740)\n\
           --job-level <u8>         Override recipe job_level\n\
           --difficulty <u16>       Override recipe difficulty\n\
           --quality <u32>          Override recipe max quality\n\
           --durability <u16>       Override recipe durability\n\
           --base-synth <f32>       Override precomputed base_synth\n\
           --base-touch <f32>       Override precomputed base_touch\n\
           --level <u8>             Crafter level (default: 100)\n\
           --craftsmanship <i32>    Crafter craftsmanship (default: 5380)\n\
           --control <i32>          Crafter control (default: 5100)\n\
           --cp <i32>               Crafter CP (default: 650)\n\
           --initial-quality <u32>  Initial quality (default: 0)\n\
           --depth <usize>          Max depth for dfs/nq (default: 5)\n\
           --specialist             Enable specialist (HeartAndSoul) for dfs/nq\n\
           --manipulation           Enable Manipulation in reflect DP\n\
           --waste-not <usize>      WasteNot depth in reflect DP: 0, 4, or 8 (default: 0)\n\
           --observe                Enable Observe in reflect DP\n\
           --json                   Print JSON summary"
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

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() <= 1 {
        print_usage();
        process::exit(2);
    }

    let mut solver = String::new();
    let mut case_name = String::from("custom");
    let mut spec_json_path: Option<String> = None;
    let mut rlv_id: i32 = 740;
    let mut job_level_opt: Option<u8> = None;
    let mut difficulty_opt: Option<u16> = None;
    let mut quality_opt: Option<u32> = None;
    let mut durability_opt: Option<u16> = None;
    let mut base_synth_opt: Option<f32> = None;
    let mut base_touch_opt: Option<f32> = None;
    let mut level: u8 = 100;
    let mut craftsmanship: i32 = 5380;
    let mut control: i32 = 5100;
    let mut cp: i32 = 650;
    let mut initial_quality: u32 = 0;
    let mut depth: usize = 5;
    let mut specialist = false;
    let mut use_manipulation = false;
    let mut use_waste_not: usize = 0;
    let mut use_observe = false;
    let mut json_out = false;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--solver" => solver = next_arg(&args, &mut i, "--solver"),
            "--case" => case_name = next_arg(&args, &mut i, "--case"),
            "--spec-json" => spec_json_path = Some(next_arg(&args, &mut i, "--spec-json")),
            "--rlv" => rlv_id = next_arg(&args, &mut i, "--rlv").parse().unwrap(),
            "--job-level" => job_level_opt = Some(next_arg(&args, &mut i, "--job-level").parse().unwrap()),
            "--difficulty" => difficulty_opt = Some(next_arg(&args, &mut i, "--difficulty").parse().unwrap()),
            "--quality" => quality_opt = Some(next_arg(&args, &mut i, "--quality").parse().unwrap()),
            "--durability" => durability_opt = Some(next_arg(&args, &mut i, "--durability").parse().unwrap()),
            "--base-synth" => base_synth_opt = Some(next_arg(&args, &mut i, "--base-synth").parse().unwrap()),
            "--base-touch" => base_touch_opt = Some(next_arg(&args, &mut i, "--base-touch").parse().unwrap()),
            "--level" => level = next_arg(&args, &mut i, "--level").parse().unwrap(),
            "--craftsmanship" => craftsmanship = next_arg(&args, &mut i, "--craftsmanship").parse().unwrap(),
            "--control" => control = next_arg(&args, &mut i, "--control").parse().unwrap(),
            "--cp" => cp = next_arg(&args, &mut i, "--cp").parse().unwrap(),
            "--initial-quality" => initial_quality = next_arg(&args, &mut i, "--initial-quality").parse().unwrap(),
            "--depth" => depth = next_arg(&args, &mut i, "--depth").parse().unwrap(),
            "--specialist" => specialist = true,
            "--manipulation" => use_manipulation = true,
            "--waste-not" => use_waste_not = next_arg(&args, &mut i, "--waste-not").parse().unwrap(),
            "--observe" => use_observe = true,
            "--json" => json_out = true,
            "-h" | "--help" => {
                print_usage();
                return;
            }
            other => {
                eprintln!("Unknown argument: {other}");
                process::exit(2);
            }
        }
        i += 1;
    }

    if solver == "info" {
        println!("size_of::<Actions>() = {}", size_of::<Actions>());
        println!("size_of::<Option<Actions>>() = {}", size_of::<Option<Actions>>());
        println!("size_of::<Status>() = {}", size_of::<Status>());
        for &(du, cp_val, mn, wn, obz) in &[
            (40u16, 250i32, false, 0usize, false),
            (40, 300, false, 4, false),
            (40, 300, false, 8, false),
            (40, 300, true, 0, false),
            (70, 500, false, 0, true),
            (70, 650, false, 0, true),
            (70, 650, false, 8, true),
            (70, 650, true, 0, true),
            (70, 650, true, 8, true),
            (70, 700, true, 8, true),
            (80, 750, true, 8, true),
        ] {
            let est = estimate_reflect_dp_bytes(du, cp_val, mn, wn, obz);
            println!(
                "du={du:2} cp={cp_val:3} mn={mn:<5} wn={wn} obz={obz:<5} => Q={:.2} MiB, P={:.2} MiB, Total={:.2} MiB ({:.2} GiB)",
                est.quality_table_bytes as f64 / (1024.0 * 1024.0),
                est.progress_table_bytes as f64 / (1024.0 * 1024.0),
                est.total_table_bytes as f64 / (1024.0 * 1024.0),
                est.total_table_bytes as f64 / (1024.0 * 1024.0 * 1024.0),
            );
        }
        return;
    }

    let mut status = if let Some(path) = spec_json_path {
        let content = fs::read_to_string(&path).expect("failed to read spec json");
        let spec: SpecJson = serde_json::from_str(&content).expect("failed to parse spec json");
        if case_name == "custom" {
            if let Some(n) = spec.name {
                case_name = n;
            }
        }
        let rlv: RecipeLevel = ffxiv_crafting::data::recipe_level_table(spec.recipe_level);
        let recipe = Recipe {
            rlv,
            job_level: spec.job_level,
            difficulty: spec.max_progress,
            quality: spec.max_quality,
            durability: spec.max_durability,
            conditions_flag: spec.conditions_flag,
        };
        let attrs = Attributes {
            level: spec.crafter_level,
            craftsmanship: spec.craftsmanship,
            control: spec.control,
            craft_points: spec.max_cp,
        };
        let mut s = Status::new(attrs, recipe);
        if let (Some(bs), Some(bt)) = (spec.base_progress, spec.base_quality) {
            s.caches = Caches {
                base_synth: bs,
                base_touch: bt,
            };
        }
        s.quality = spec.initial_quality;
        s.limits.stellar_steady_hand_charged = spec.stellar_steady_hand_charges;
        s
    } else {
        let rlv = ffxiv_crafting::data::recipe_level_table(rlv_id);
        let mut recipe = Recipe::new(rlv, 100, 100, 100);
        if let Some(jl) = job_level_opt {
            recipe.job_level = jl;
        }
        if let Some(d) = difficulty_opt {
            recipe.difficulty = d;
        }
        if let Some(q) = quality_opt {
            recipe.quality = q;
        }
        if let Some(du) = durability_opt {
            recipe.durability = du;
        }
        let attrs = Attributes {
            level,
            craftsmanship,
            control,
            craft_points: cp,
        };
        let mut s = Status::new(attrs, recipe);
        if let Some(bs) = base_synth_opt {
            s.caches.base_synth = bs;
        }
        if let Some(bt) = base_touch_opt {
            s.caches.base_touch = bt;
        }
        s.quality = initial_quality;
        s
    };

    // Ensure clean Normal initial condition
    status.condition = Condition::Normal;

    let (actions, elapsed_ms, params, dp_est) = match solver.as_str() {
        "dfs" => {
            let t0 = Instant::now();
            let actions = depth_first_search_solver::solve(status.clone(), depth, specialist);
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
            (
                actions,
                elapsed_ms,
                serde_json::json!({ "depth": depth, "specialist": specialist }),
                None,
            )
        }
        "nq" => {
            let t0 = Instant::now();
            let actions = normal_progress_solver::solve(status.clone(), depth, specialist);
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
            (
                actions,
                elapsed_ms,
                serde_json::json!({ "depth": depth, "specialist": specialist }),
                None,
            )
        }
        "reflect" => {
            let est = estimate_reflect_dp_bytes(
                status.recipe.durability,
                status.attributes.craft_points,
                use_manipulation,
                use_waste_not,
                use_observe,
            );
            let t0 = Instant::now();
            let actions = reflect_solver::solve(
                status.clone(),
                use_manipulation,
                use_waste_not,
                use_observe,
            );
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
            (
                actions,
                elapsed_ms,
                serde_json::json!({
                    "use_manipulation": use_manipulation,
                    "use_waste_not": use_waste_not,
                    "use_observe": use_observe
                }),
                Some(est),
            )
        }
        other => {
            eprintln!("Unknown solver: {other} (expected dfs, nq, reflect, info)");
            process::exit(2);
        }
    };

    let sim = app_libs::simulate(status.clone(), actions.clone());
    let final_s = sim.status;
    let action_names: Vec<String> = actions
        .iter()
        .map(|a| {
            let name: &str = a.into();
            name.to_string()
        })
        .collect();

    let report = RunReport {
        solver: solver.clone(),
        case_name,
        recipe: RecipeSummary {
            rlv: status.recipe.rlv.id,
            job_level: status.recipe.job_level,
            difficulty: status.recipe.difficulty,
            quality: status.recipe.quality,
            durability: status.recipe.durability,
            conditions_flag: status.recipe.conditions_flag,
            base_synth: status.caches.base_synth,
            base_touch: status.caches.base_touch,
        },
        attributes: status.attributes,
        params,
        predicted_dp_bytes: dp_est,
        elapsed_ms,
        action_count: actions.len(),
        actions: action_names,
        final_progress: final_s.progress,
        target_progress: status.recipe.difficulty,
        final_quality: final_s.quality,
        target_quality: status.recipe.quality,
        final_durability: final_s.durability,
        cp_used: status.attributes.craft_points - final_s.craft_points,
        max_cp: status.attributes.craft_points,
        completed: final_s.progress >= status.recipe.difficulty,
        hq_probability: final_s.high_quality_probability(),
        sim_error_count: sim.errors.len(),
    };

    if json_out {
        println!("{}", serde_json::to_string_pretty(&report).unwrap());
    } else {
        println!(
            "[{}] case={} elapsed={:.2}ms steps={} progress={}/{} quality={}/{} ({}% HQ) dur={} cp_used={}/{} completed={} errs={}",
            report.solver,
            report.case_name,
            report.elapsed_ms,
            report.action_count,
            report.final_progress,
            report.target_progress,
            report.final_quality,
            report.target_quality,
            report.hq_probability.map(|p| p.to_string()).unwrap_or_else(|| "N/A".into()),
            report.final_durability,
            report.cp_used,
            report.max_cp,
            report.completed,
            report.sim_error_count,
        );
        if let Some(est) = &report.predicted_dp_bytes {
            println!(
                "  dp_alloc: Q={:.2} MiB ({:?}) + P={:.2} MiB ({:?}) = {:.2} MiB",
                est.quality_table_bytes as f64 / (1024.0 * 1024.0),
                est.quality_table_dims,
                est.progress_table_bytes as f64 / (1024.0 * 1024.0),
                est.progress_table_dims,
                est.total_table_bytes as f64 / (1024.0 * 1024.0),
            );
        }
        println!("  actions: {}", report.actions.join(" -> "));
    }
}
