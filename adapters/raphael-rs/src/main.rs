use std::fs;
use std::io::{self, BufRead, BufWriter, Write};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::atomic::{AtomicU8, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use clap::Parser;
use raphael_sim::{Action, ActionMask, Settings};
use raphael_solver::{AtomicFlag, MacroSolver, SolverException, SolverSettings};
use rayon::{ThreadPool, ThreadPoolBuilder};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;
use strum::IntoEnumIterator;

const RAPHAEL_VERSION: &str = "0.2.2";
const DEFAULT_THREADS: usize = 4;

const INTERRUPT_NONE: u8 = 0;
const INTERRUPT_TIMEOUT: u8 = 1;
const INTERRUPT_MEMORY_LIMIT: u8 = 2;

#[derive(Parser, Debug, Clone)]
#[command(name = "adapter-raphael", about = "NDJSON v1 adapter for Raphael-RS")]
struct CliArgs {
    /// Enable backload_progress low-memory mode (default: false, exact optimal mode)
    #[arg(long, alias = "backload-progress", default_value_t = false)]
    backload: bool,

    /// Enable adversarial (anti-Poor) mode (default: false)
    #[arg(long, default_value_t = false)]
    adversarial: bool,

    /// Limit Rayon worker threads (default: 4 or follow hello.threads)
    #[arg(long)]
    threads: Option<usize>,

    /// Optional RSS memory limit in MiB enforced via AtomicFlag monitor thread
    #[arg(long)]
    memory_limit_mib: Option<u64>,
}

#[derive(Debug, Default, Deserialize)]
struct SolverArgs {
    #[serde(default)]
    backload: Option<bool>,
    #[serde(default)]
    backload_progress: Option<bool>,
    #[serde(default)]
    adversarial: Option<bool>,
    #[serde(default)]
    threads: Option<usize>,
    #[serde(default)]
    memory_limit_mib: Option<u64>,
}

#[derive(Debug, Deserialize)]
struct HelloRequest {
    #[serde(default)]
    req_id: Option<Value>,
    #[serde(default)]
    #[allow(dead_code)]
    protocol_version: Option<u32>,
    #[serde(default)]
    threads: Option<usize>,
    #[serde(default)]
    budget_ms: Option<u64>,
    #[serde(default)]
    solver_args: Option<SolverArgs>,
}

#[derive(Debug, Deserialize)]
struct SolveMacroRequest {
    req_id: Value,
    case: CaseInput,
    #[serde(default, deserialize_with = "deserialize_double_option")]
    budget_ms: Option<Option<u64>>,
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
    class_job_level: u64,
    max_progress: u64,
    max_quality: u64,
    #[serde(default)]
    target_quality: Option<u64>,
    #[serde(default)]
    initial_quality: u64,
    #[serde(alias = "durability")]
    max_durability: u64,
    #[serde(default)]
    is_expert: bool,
    #[serde(default)]
    stellar_steady_hand_charges: u64,
}

#[derive(Debug, Deserialize)]
struct CrafterInput {
    level: u64,
    #[serde(alias = "cp")]
    max_cp: u64,
    #[serde(default)]
    manipulation: bool,
    #[serde(default)]
    specialist: bool,
    base_progress: u64,
    base_quality: u64,
}

#[derive(Debug, Serialize)]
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

#[derive(Debug, Serialize)]
struct HelloResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    req_id: Option<Value>,
    ok: bool,
    solver_id: &'static str,
    solver_name: &'static str,
    mode: &'static str,
    device: &'static str,
    supported_actions: Vec<&'static str>,
    version: &'static str,
    capabilities: HelloCapabilities,
}

#[derive(Debug, Serialize)]
struct SolveMacroResponse {
    req_id: Value,
    ok: bool,
    supported: bool,
    actions: Vec<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reason: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    truncated: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    solve_wall_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    iterations: Option<usize>,
}

#[derive(Debug, Serialize)]
struct OkResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    req_id: Option<Value>,
    ok: bool,
}

#[derive(Debug, Serialize)]
struct ErrorResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    req_id: Option<Value>,
    ok: bool,
    error: String,
}

fn deserialize_double_option<'de, T, D>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    T: Deserialize<'de>,
    D: Deserializer<'de>,
{
    Deserialize::deserialize(deserializer).map(Some)
}

const fn action_to_protocol_name(action: Action) -> &'static str {
    match action {
        Action::BasicSynthesis => "BasicSynthesis",
        Action::BasicTouch => "BasicTouch",
        Action::MasterMend => "MasterMend",
        Action::Observe => "Observe",
        Action::TricksOfTheTrade => "TricksOfTheTrade",
        Action::WasteNot => "WasteNot",
        Action::Veneration => "Veneration",
        Action::StandardTouch => "StandardTouch",
        Action::GreatStrides => "GreatStrides",
        Action::Innovation => "Innovation",
        Action::WasteNot2 => "WasteNot2",
        Action::ByregotsBlessing => "ByregotsBlessing",
        Action::PreciseTouch => "PreciseTouch",
        Action::MuscleMemory => "MuscleMemory",
        Action::CarefulSynthesis => "CarefulSynthesis",
        Action::Manipulation => "Manipulation",
        Action::PrudentTouch => "PrudentTouch",
        Action::AdvancedTouch => "AdvancedTouch",
        Action::Reflect => "Reflect",
        Action::PreparatoryTouch => "PreparatoryTouch",
        Action::Groundwork => "Groundwork",
        Action::DelicateSynthesis => "DelicateSynthesis",
        Action::IntensiveSynthesis => "IntensiveSynthesis",
        Action::TrainedEye => "TrainedEye",
        Action::HeartAndSoul => "HeartAndSoul",
        Action::PrudentSynthesis => "PrudentSynthesis",
        Action::TrainedFinesse => "TrainedFinesse",
        Action::RefinedTouch => "RefinedTouch",
        Action::QuickInnovation => "QuickInnovation",
        Action::ImmaculateMend => "ImmaculateMend",
        Action::TrainedPerfection => "TrainedPerfection",
        Action::StellarSteadyHand => "StellarSteadyHand",
        Action::RapidSynthesis => "RapidSynthesis",
        Action::HastyTouch => "HastyTouch",
        Action::DaringTouch => "DaringTouch",
    }
}

fn all_supported_actions() -> Vec<&'static str> {
    Action::iter().map(action_to_protocol_name).collect()
}

fn solver_identity(backload: bool, adversarial: bool) -> (&'static str, &'static str) {
    match (backload, adversarial) {
        (false, false) => ("raphael-rs-optimal", "Raphael-RS (Optimal)"),
        (true, false) => ("raphael-rs-backload", "Raphael-RS (Backload)"),
        (false, true) => ("raphael-rs-adversarial", "Raphael-RS (Adversarial)"),
        (true, true) => (
            "raphael-rs-backload-adversarial",
            "Raphael-RS (Backload + Adversarial)",
        ),
    }
}

/// Read current process VmRSS in KiB from /proc/self/status.
fn read_rss_kib() -> Option<u64> {
    let status = fs::read_to_string("/proc/self/status").ok()?;
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            let value_str = rest.split_whitespace().next()?;
            return value_str.parse::<u64>().ok();
        }
    }
    None
}

struct MonitorHandle {
    stop_signal: Arc<(Mutex<bool>, Condvar)>,
    join_handle: Option<thread::JoinHandle<()>>,
}

impl MonitorHandle {
    fn spawn(
        budget_ms: Option<u64>,
        memory_limit_mib: Option<u64>,
        interrupt_flag: AtomicFlag,
        interrupt_reason: Arc<AtomicU8>,
    ) -> Option<Self> {
        let has_timeout = budget_ms.is_some_and(|ms| ms > 0);
        let has_mem_limit = memory_limit_mib.is_some_and(|mib| mib > 0);
        if !has_timeout && !has_mem_limit {
            return None;
        }

        let deadline = budget_ms
            .filter(|&ms| ms > 0)
            .map(|ms| Instant::now() + Duration::from_millis(ms));
        let mem_limit_kib = memory_limit_mib
            .filter(|&mib| mib > 0)
            .map(|mib| mib.saturating_mul(1024));

        let stop_signal = Arc::new((Mutex::new(false), Condvar::new()));
        let stop_signal_clone = Arc::clone(&stop_signal);

        let join_handle = thread::Builder::new()
            .name("raphael-monitor".to_string())
            .spawn(move || {
                let (lock, cvar) = &*stop_signal_clone;
                let poll_interval = Duration::from_millis(25);
                let mut done = lock.lock().unwrap();
                while !*done {
                    let now = Instant::now();
                    if let Some(dl) = deadline
                        && now >= dl
                    {
                        interrupt_reason.compare_exchange(
                            INTERRUPT_NONE,
                            INTERRUPT_TIMEOUT,
                            Ordering::SeqCst,
                            Ordering::Relaxed,
                        ).ok();
                        interrupt_flag.set();
                        break;
                    }

                    if let Some(limit_kib) = mem_limit_kib
                        && let Some(rss_kib) = read_rss_kib()
                        && rss_kib >= limit_kib
                    {
                        interrupt_reason.compare_exchange(
                            INTERRUPT_NONE,
                            INTERRUPT_MEMORY_LIMIT,
                            Ordering::SeqCst,
                            Ordering::Relaxed,
                        ).ok();
                        interrupt_flag.set();
                        break;
                    }

                    let wait_dur = match (deadline, mem_limit_kib) {
                        (Some(dl), Some(_)) => dl.saturating_duration_since(now).min(poll_interval),
                        (Some(dl), None) => dl.saturating_duration_since(now),
                        (None, Some(_)) => poll_interval,
                        (None, None) => break,
                    };

                    if wait_dur.is_zero() {
                        continue;
                    }
                    let (guard, _) = cvar.wait_timeout(done, wait_dur).unwrap();
                    done = guard;
                }
            })
            .ok()?;

        Some(Self {
            stop_signal,
            join_handle: Some(join_handle),
        })
    }

    fn stop(mut self) {
        let (lock, cvar) = &*self.stop_signal;
        if let Ok(mut done) = lock.lock() {
            *done = true;
            cvar.notify_all();
        }
        if let Some(handle) = self.join_handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for MonitorHandle {
    fn drop(&mut self) {
        let (lock, cvar) = &*self.stop_signal;
        if let Ok(mut done) = lock.lock() {
            *done = true;
            cvar.notify_all();
        }
        if let Some(handle) = self.join_handle.take() {
            let _ = handle.join();
        }
    }
}

struct AdapterState {
    cli: CliArgs,
    backload: bool,
    adversarial: bool,
    threads: usize,
    memory_limit_mib: Option<u64>,
    default_budget_ms: Option<u64>,
    pool: Option<ThreadPool>,
    pool_threads: usize,
}

impl AdapterState {
    fn new(cli: CliArgs) -> Self {
        let threads = cli.threads.unwrap_or(DEFAULT_THREADS).max(1);
        let backload = cli.backload;
        let adversarial = cli.adversarial;
        let memory_limit_mib = cli.memory_limit_mib;
        Self {
            cli,
            backload,
            adversarial,
            threads,
            memory_limit_mib,
            default_budget_ms: None,
            pool: None,
            pool_threads: 0,
        }
    }

    fn ensure_pool(&mut self) -> Result<&ThreadPool, String> {
        if self.pool.is_none() || self.pool_threads != self.threads {
            let pool = ThreadPoolBuilder::new()
                .num_threads(self.threads)
                .build()
                .map_err(|e| format!("failed to build rayon thread pool: {e}"))?;
            self.pool = Some(pool);
            self.pool_threads = self.threads;
        }
        Ok(self.pool.as_ref().unwrap())
    }

    fn handle_hello(&mut self, req: HelloRequest) -> Result<HelloResponse, String> {
        let solver_args = req.solver_args.unwrap_or_default();
        self.backload = self.cli.backload
            || solver_args.backload.unwrap_or(false)
            || solver_args.backload_progress.unwrap_or(false);
        self.adversarial = self.cli.adversarial || solver_args.adversarial.unwrap_or(false);
        self.threads = self
            .cli
            .threads
            .or(solver_args.threads)
            .or(req.threads)
            .unwrap_or(DEFAULT_THREADS)
            .max(1);
        self.memory_limit_mib = self.cli.memory_limit_mib.or(solver_args.memory_limit_mib);
        self.default_budget_ms = req.budget_ms.filter(|&ms| ms > 0);

        self.ensure_pool()?;

        let (solver_id, solver_name) = solver_identity(self.backload, self.adversarial);
        Ok(HelloResponse {
            req_id: req.req_id,
            ok: true,
            solver_id,
            solver_name,
            mode: "macro",
            device: "cpu",
            supported_actions: all_supported_actions(),
            version: RAPHAEL_VERSION,
            capabilities: HelloCapabilities {
                mission_context: false,
                time_budget_aware: false,
                supports_stellar_steady_hand: true,
                supports_material_miracle: "none",
                macro_reads_good_bonus: false,
                timing_sensitive: true,
                compute_profile: "memory_heavy",
                memory_profile: "high",
                prefers_isolated_process: true,
            },
        })
    }

    fn handle_solve_macro(&mut self, req: SolveMacroRequest) -> SolveMacroResponse {
        let req_id = req.req_id;
        let recipe = &req.case.recipe;
        let crafter = &req.case.crafter;

        // Validate u16 limits for all u16 fields in raphael_sim::Settings.
        let fits_u16 = |v: u64| u16::try_from(v).ok();
        let (
            Some(max_progress),
            Some(raw_max_quality),
            Some(max_durability),
            Some(max_cp),
            Some(base_progress),
            Some(base_quality),
        ) = (
            fits_u16(recipe.max_progress),
            fits_u16(recipe.max_quality),
            fits_u16(recipe.max_durability),
            fits_u16(crafter.max_cp),
            fits_u16(crafter.base_progress),
            fits_u16(crafter.base_quality),
        )
        else {
            return unsupported_response(req_id, "exceeds_u16_limit");
        };

        if recipe.target_quality.is_some_and(|tq| tq > u64::from(u16::MAX))
            || recipe.initial_quality > u64::from(u16::MAX)
        {
            return unsupported_response(req_id, "exceeds_u16_limit");
        }

        let Ok(job_level) = u8::try_from(crafter.level) else {
            return unsupported_response(req_id, "exceeds_u8_limit");
        };
        let Ok(stellar_steady_hand_charges) = u8::try_from(recipe.stellar_steady_hand_charges)
        else {
            return unsupported_response(req_id, "exceeds_u8_limit");
        };

        // Effective quality target: if target_quality is specified, map via
        // target_quality.saturating_sub(initial_quality) (clamped to max_quality) to avoid oversolving.
        let target_quality = match recipe.target_quality {
            Some(tq) => (tq as u16).min(raw_max_quality),
            None => raw_max_quality,
        };
        let initial_quality = (recipe.initial_quality as u16).min(raw_max_quality);
        let max_quality = target_quality.saturating_sub(initial_quality);

        // Construct allowed_actions strictly per crafter/recipe flags.
        let mut allowed_actions = ActionMask::all();
        if !crafter.manipulation {
            allowed_actions = allowed_actions.remove(Action::Manipulation);
        }
        if !crafter.specialist {
            allowed_actions = allowed_actions
                .remove(Action::HeartAndSoul)
                .remove(Action::QuickInnovation);
        }
        if recipe.is_expert || crafter.level < recipe.class_job_level.saturating_add(10) {
            allowed_actions = allowed_actions.remove(Action::TrainedEye);
        }

        // Guard degenerate zero-progress cases cleanly.
        if max_progress == 0 {
            return SolveMacroResponse {
                req_id,
                ok: true,
                supported: true,
                actions: Vec::new(),
                reason: None,
                truncated: None,
                error: None,
                solve_wall_ms: Some(0.0),
                iterations: Some(0),
            };
        }
        if base_progress == 0 || max_durability == 0 {
            return SolveMacroResponse {
                req_id,
                ok: true,
                supported: true,
                actions: Vec::new(),
                reason: Some("no_solution"),
                truncated: None,
                error: None,
                solve_wall_ms: Some(0.0),
                iterations: Some(0),
            };
        }

        let simulator_settings = Settings {
            max_cp,
            max_durability,
            max_progress,
            max_quality,
            base_progress,
            base_quality,
            job_level,
            allowed_actions,
            adversarial: self.adversarial,
            backload_progress: self.backload,
            stellar_steady_hand_charges,
        };

        let solver_settings = SolverSettings {
            simulator_settings,
            allow_non_max_quality_solutions: true,
        };

        let effective_budget_ms = match req.budget_ms {
            Some(explicit) => explicit.filter(|&ms| ms > 0),
            None => self.default_budget_ms,
        };
        let memory_limit_mib = self.memory_limit_mib;

        if let Err(err) = self.ensure_pool() {
            return SolveMacroResponse {
                req_id,
                ok: false,
                supported: true,
                actions: Vec::new(),
                reason: None,
                truncated: None,
                error: Some(err),
                solve_wall_ms: Some(0.0),
                iterations: Some(0),
            };
        }
        let pool = self.pool.as_ref().unwrap();

        let interrupt_flag = AtomicFlag::new();
        let interrupt_reason = Arc::new(AtomicU8::new(INTERRUPT_NONE));
        let best_solution: Arc<Mutex<Option<Vec<Action>>>> = Arc::new(Mutex::new(None));
        let processed_nodes = Arc::new(AtomicUsize::new(0));

        let best_solution_cb = Arc::clone(&best_solution);
        let processed_nodes_cb = Arc::clone(&processed_nodes);

        let monitor = MonitorHandle::spawn(
            effective_budget_ms,
            memory_limit_mib,
            interrupt_flag.clone(),
            Arc::clone(&interrupt_reason),
        );

        let start = Instant::now();
        let solve_outcome = catch_unwind(AssertUnwindSafe(|| {
            pool.install(|| {
                let mut solver = MacroSolver::new(
                    solver_settings,
                    Box::new(move |actions| {
                        if let Ok(mut guard) = best_solution_cb.lock() {
                            *guard = Some(actions.to_vec());
                        }
                    }),
                    Box::new(move |nodes| {
                        processed_nodes_cb.store(nodes, Ordering::Relaxed);
                    }),
                    interrupt_flag.clone(),
                );
                let result = solver.solve();
                let stats_nodes = solver.runtime_stats().search_queue_stats.processed_nodes;
                (result, stats_nodes)
            })
        }));
        let solve_wall_ms = round_ms(start.elapsed().as_secs_f64() * 1000.0);

        if let Some(m) = monitor {
            m.stop();
        }

        let callback_nodes = processed_nodes.load(Ordering::Relaxed);

        match solve_outcome {
            Ok((Ok(actions), stats_nodes)) => SolveMacroResponse {
                req_id,
                ok: true,
                supported: true,
                actions: actions.into_iter().map(action_to_protocol_name).collect(),
                reason: None,
                truncated: None,
                error: None,
                solve_wall_ms: Some(solve_wall_ms),
                iterations: Some(stats_nodes.max(callback_nodes)),
            },
            Ok((Err(SolverException::NoSolution), stats_nodes)) => SolveMacroResponse {
                req_id,
                ok: true,
                supported: true,
                actions: Vec::new(),
                reason: Some("no_solution"),
                truncated: None,
                error: None,
                solve_wall_ms: Some(solve_wall_ms),
                iterations: Some(stats_nodes.max(callback_nodes)),
            },
            Ok((Err(SolverException::Interrupted), stats_nodes)) => {
                let reason = match interrupt_reason.load(Ordering::SeqCst) {
                    INTERRUPT_MEMORY_LIMIT => "memory_limit",
                    _ => "timeout",
                };
                let actions = best_solution
                    .lock()
                    .ok()
                    .and_then(|g| g.clone())
                    .unwrap_or_default()
                    .into_iter()
                    .map(action_to_protocol_name)
                    .collect();
                SolveMacroResponse {
                    req_id,
                    ok: true,
                    supported: true,
                    actions,
                    reason: Some(reason),
                    truncated: Some(true),
                    error: None,
                    solve_wall_ms: Some(solve_wall_ms),
                    iterations: Some(stats_nodes.max(callback_nodes)),
                }
            }
            Ok((Err(SolverException::SearchQueueCapacityExceeded), stats_nodes)) => {
                let actions = best_solution
                    .lock()
                    .ok()
                    .and_then(|g| g.clone())
                    .unwrap_or_default()
                    .into_iter()
                    .map(action_to_protocol_name)
                    .collect();
                SolveMacroResponse {
                    req_id,
                    ok: true,
                    supported: true,
                    actions,
                    reason: Some("search_queue_capacity_exceeded"),
                    truncated: Some(true),
                    error: None,
                    solve_wall_ms: Some(solve_wall_ms),
                    iterations: Some(stats_nodes.max(callback_nodes)),
                }
            }
            Ok((Err(SolverException::InternalError(msg)), stats_nodes)) => SolveMacroResponse {
                req_id,
                ok: false,
                supported: true,
                actions: Vec::new(),
                reason: None,
                truncated: None,
                error: Some(msg),
                solve_wall_ms: Some(solve_wall_ms),
                iterations: Some(stats_nodes.max(callback_nodes)),
            },
            Err(panic_payload) => {
                let panic_msg = if let Some(s) = panic_payload.downcast_ref::<&str>() {
                    (*s).to_string()
                } else if let Some(s) = panic_payload.downcast_ref::<String>() {
                    s.clone()
                } else {
                    "unknown panic in raphael-solver".to_string()
                };
                SolveMacroResponse {
                    req_id,
                    ok: false,
                    supported: true,
                    actions: Vec::new(),
                    reason: None,
                    truncated: None,
                    error: Some(format!("solver_panic: {panic_msg}")),
                    solve_wall_ms: Some(solve_wall_ms),
                    iterations: Some(callback_nodes),
                }
            }
        }
    }
}

fn unsupported_response(req_id: Value, reason: &'static str) -> SolveMacroResponse {
    SolveMacroResponse {
        req_id,
        ok: true,
        supported: false,
        actions: Vec::new(),
        reason: Some(reason),
        truncated: None,
        error: None,
        solve_wall_ms: None,
        iterations: None,
    }
}

fn round_ms(ms: f64) -> f64 {
    (ms * 1000.0).round() / 1000.0
}

fn write_json_line<W: Write, T: Serialize>(writer: &mut W, value: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *writer, value).map_err(io::Error::other)?;
    writer.write_all(b"\n")?;
    writer.flush()
}

fn main() {
    let cli = CliArgs::parse();
    let mut state = AdapterState::new(cli);

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[adapter-raphael] stdin read error: {e}");
                break;
            }
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let raw: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let _ = write_json_line(
                    &mut out,
                    &ErrorResponse {
                        req_id: None,
                        ok: false,
                        error: format!("invalid_json: {e}"),
                    },
                );
                continue;
            }
        };

        let req_id_opt = raw.get("req_id").cloned();
        let op = match raw.get("op").and_then(Value::as_str) {
            Some(op) => op,
            None => {
                let _ = write_json_line(
                    &mut out,
                    &ErrorResponse {
                        req_id: req_id_opt,
                        ok: false,
                        error: "missing_op".to_string(),
                    },
                );
                continue;
            }
        };

        match op {
            "hello" => match serde_json::from_value::<HelloRequest>(raw) {
                Ok(req) => match state.handle_hello(req) {
                    Ok(resp) => {
                        if write_json_line(&mut out, &resp).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        let _ = write_json_line(
                            &mut out,
                            &ErrorResponse {
                                req_id: req_id_opt,
                                ok: false,
                                error: e,
                            },
                        );
                    }
                },
                Err(e) => {
                    let _ = write_json_line(
                        &mut out,
                        &ErrorResponse {
                            req_id: req_id_opt,
                            ok: false,
                            error: format!("invalid_hello: {e}"),
                        },
                    );
                }
            },
            "solve_macro" => match serde_json::from_value::<SolveMacroRequest>(raw) {
                Ok(req) => {
                    let resp = state.handle_solve_macro(req);
                    if write_json_line(&mut out, &resp).is_err() {
                        break;
                    }
                }
                Err(e) => {
                    let _ = write_json_line(
                        &mut out,
                        &ErrorResponse {
                            req_id: req_id_opt,
                            ok: false,
                            error: format!("invalid_solve_macro: {e}"),
                        },
                    );
                }
            },
            "shutdown" => {
                let _ = write_json_line(
                    &mut out,
                    &OkResponse {
                        req_id: req_id_opt,
                        ok: true,
                    },
                );
                break;
            }
            other => {
                let _ = write_json_line(
                    &mut out,
                    &ErrorResponse {
                        req_id: req_id_opt,
                        ok: false,
                        error: format!("unsupported_op: {other}"),
                    },
                );
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use raphael_sim::SimulationState;
    use std::collections::HashSet;

    fn sample_case() -> CaseInput {
        CaseInput {
            id: Some("test_case".to_string()),
            recipe: RecipeInput {
                class_job_level: 100,
                max_progress: 180,
                max_quality: 2000,
                target_quality: Some(1500),
                initial_quality: 500,
                max_durability: 80,
                is_expert: false,
                stellar_steady_hand_charges: 0,
            },
            crafter: CrafterInput {
                level: 100,
                max_cp: 400,
                manipulation: true,
                specialist: false,
                base_progress: 100,
                base_quality: 100,
            },
        }
    }

    #[test]
    fn all_35_actions_mapped_uniquely() {
        let names = all_supported_actions();
        assert_eq!(names.len(), 35);
        let unique: HashSet<&str> = names.iter().copied().collect();
        assert_eq!(unique.len(), 35);
    }

    #[test]
    fn rejects_u16_overflow() {
        let mut state = AdapterState::new(CliArgs {
            backload: false,
            adversarial: false,
            threads: Some(2),
            memory_limit_mib: None,
        });
        let mut case = sample_case();
        case.recipe.max_quality = u64::from(u16::MAX) + 1;
        let resp = state.handle_solve_macro(SolveMacroRequest {
            req_id: Value::from(1),
            case,
            budget_ms: Some(Some(5000)),
        });
        assert!(resp.ok);
        assert!(!resp.supported);
        assert_eq!(resp.reason, Some("exceeds_u16_limit"));
        assert!(resp.actions.is_empty());
    }

    #[test]
    fn unclamped_ssh_4_charges_solves_and_replays() {
        let mut state = AdapterState::new(CliArgs {
            backload: false,
            adversarial: false,
            threads: Some(2),
            memory_limit_mib: None,
        });
        // Needs 4 charges of StellarSteadyHand (0 CP, 130 dur, 5000 progress, 100 base_progress):
        // 3 charges max -> 9*500 + 4*120 = 4980 < 5000 (impossible if clamped to 3).
        // 4 charges -> 10*500 = 5000 (solvable in 14 steps using 4 StellarSteadyHand).
        let case = CaseInput {
            id: Some("ssh4_unclamped".to_string()),
            recipe: RecipeInput {
                class_job_level: 100,
                max_progress: 5000,
                max_quality: 0,
                target_quality: Some(0),
                initial_quality: 0,
                max_durability: 130,
                is_expert: true,
                stellar_steady_hand_charges: 4,
            },
            crafter: CrafterInput {
                level: 100,
                max_cp: 0,
                manipulation: false,
                specialist: false,
                base_progress: 100,
                base_quality: 100,
            },
        };
        let resp = state.handle_solve_macro(SolveMacroRequest {
            req_id: Value::from(2),
            case,
            budget_ms: Some(Some(10000)),
        });
        assert!(resp.ok);
        assert!(resp.supported);
        assert_eq!(resp.truncated, None);
        let ssh_count = resp
            .actions
            .iter()
            .filter(|&&a| a == "StellarSteadyHand")
            .count();
        assert_eq!(ssh_count, 4, "expected 4 StellarSteadyHand uses, got {:?}", resp.actions);

        // Verify legal replay via raphael-sim directly.
        let sim_actions: Vec<Action> = resp
            .actions
            .iter()
            .map(|&name| {
                Action::iter()
                    .find(|&a| action_to_protocol_name(a) == name)
                    .unwrap()
            })
            .collect();
        let settings = Settings {
            max_cp: 0,
            max_durability: 130,
            max_progress: 5000,
            max_quality: 0,
            base_progress: 100,
            base_quality: 100,
            job_level: 100,
            allowed_actions: ActionMask::regular().remove(Action::Manipulation),
            adversarial: false,
            backload_progress: false,
            stellar_steady_hand_charges: 4,
        };
        let final_state = SimulationState::from_macro(&settings, &sim_actions).unwrap();
        assert!(final_state.progress >= 5000);
    }
}
