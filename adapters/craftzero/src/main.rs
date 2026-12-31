mod engine;
mod protocol;

use std::io::{self, BufRead, BufWriter, Write};
use std::path::PathBuf;
use std::process::ExitCode;

use anyhow::{Context, Result, bail};
use clap::Parser;
use serde::Serialize;

use crate::engine::CraftZeroAdapter;
use crate::protocol::{ErrorResponse, Request, ShutdownResponse};

const DEFAULT_WEIGHT_NAMES: [&str; 2] = [
    "craftzero-v2-1230.safetensors",
    "exit44_soup.safetensors",
];

#[derive(Parser, Debug)]
#[command(
    name = "adapter-craftzero",
    about = "Unified Craft Solver Benchmark NDJSON v1 adapter for CraftZero (step mode)"
)]
struct Cli {
    /// MCTS simulations per step (0 = pure neural network + legal mask argmax matching upstream Mode::Pure; default: 512 for cz-policy-v2, 192 for cz-v4.1).
    #[arg(long)]
    sims: Option<usize>,

    /// Enable or disable table-free mode (default: auto by model schema — true for cz-policy-v2, false for cz-v4.1).
    #[arg(long, num_args = 0..=1, default_missing_value = "true")]
    table_free: Option<bool>,

    /// Simulated-outcome node budget per table-free handoff probe (default: 200000; range 1000..=2000000).
    #[arg(long, default_value_t = 200_000)]
    table_free_nodes: u64,

    /// In-memory ScenarioOracle LRU cache slot count for table-free mode (default: 128; 0 = single-slot).
    #[arg(long, default_value_t = crate::engine::DEFAULT_TABLE_FREE_CACHE_SLOTS)]
    table_free_cache_slots: u64,

    /// Default thread count for legacy Raphael PersistentSolver precomputation (default: 1 in table-free mode, 4 in table mode).
    #[arg(long)]
    threads: Option<usize>,

    /// Force CLI --threads to override hello.threads from the benchmark runner.
    #[arg(long, default_value_t = false)]
    force_threads: bool,

    /// In-memory ScenarioOracle LRU cache budget in MiB for legacy table mode (default: 2560; 0 = single-slot).
    #[arg(long, default_value_t = 2560)]
    oracle_cache_mib: u64,

    /// Path to CraftZero safetensors weights file.
    #[arg(long)]
    weights: Option<PathBuf>,

    /// Optional directory for persistent disk cache (.czcache in table mode; opening certificates in table-free mode).
    #[arg(long)]
    cache_dir: Option<PathBuf>,
}

fn resolve_weights_path(explicit: Option<PathBuf>) -> Result<PathBuf> {
    if let Some(p) = explicit {
        if p.is_file() {
            return Ok(p);
        }
        bail!("weights file not found: {}", p.display());
    }

    let mut base_dirs = Vec::new();
    if let Ok(root) = std::env::var("BENCH_ROOT") {
        base_dirs.push(PathBuf::from(root).join("solvers/craftzero/weights"));
    }
    if let Ok(exe) = std::env::current_exe()
        && let Some(target_dir) = exe.parent().and_then(|p| p.parent())
        && let Some(adapter_dir) = target_dir.parent()
    {
        base_dirs.push(adapter_dir.join("../../solvers/craftzero/weights"));
    }
    base_dirs.push(PathBuf::from("../../solvers/craftzero/weights"));
    base_dirs.push(PathBuf::from("solvers/craftzero/weights"));

    let mut checked = Vec::new();
    for weight_name in DEFAULT_WEIGHT_NAMES {
        for dir in &base_dirs {
            let cand = dir.join(weight_name);
            if cand.is_file() {
                return Ok(cand);
            }
            checked.push(cand);
        }
    }

    bail!(
        "could not locate CraftZero weights ({:?}); pass --weights <path> (checked: {:?})",
        DEFAULT_WEIGHT_NAMES,
        checked
    );
}

fn write_json_line<W: Write, T: Serialize>(out: &mut W, value: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *out, value).map_err(io::Error::other)?;
    out.write_all(b"\n")?;
    out.flush()
}

fn run() -> Result<()> {
    let cli = Cli::parse();
    if !(1_000..=2_000_000).contains(&cli.table_free_nodes) {
        bail!(
            "--table-free-nodes must be in 1000..=2000000 (got {})",
            cli.table_free_nodes
        );
    }

    let weights_path = resolve_weights_path(cli.weights)?;
    let mut adapter = CraftZeroAdapter::new(
        &weights_path,
        cli.sims,
        cli.table_free,
        cli.table_free_nodes,
        cli.table_free_cache_slots,
        cli.threads,
        cli.force_threads,
        cli.oracle_cache_mib,
        cli.cache_dir.as_deref(),
    )
    .with_context(|| format!("failed to initialize CraftZero with {}", weights_path.display()))?;

    let stdin = io::stdin();
    let mut stdin_lock = stdin.lock();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let mut line = String::with_capacity(4096);

    loop {
        line.clear();
        let bytes_read = stdin_lock
            .read_line(&mut line)
            .context("failed to read from stdin")?;
        if bytes_read == 0 {
            break;
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        match serde_json::from_str::<Request>(trimmed) {
            Ok(Request::Hello(req)) => {
                let resp = adapter.handle_hello(req);
                write_json_line(&mut out, &resp)?;
            }
            Ok(Request::EpisodeStart(req)) => {
                let resp = adapter.handle_episode_start(*req);
                write_json_line(&mut out, &resp)?;
            }
            Ok(Request::Step(req)) => {
                let resp = adapter.handle_step(req);
                write_json_line(&mut out, &resp)?;
            }
            Ok(Request::EpisodeEnd(req)) => {
                let resp = adapter.handle_episode_end(req);
                write_json_line(&mut out, &resp)?;
            }
            Ok(Request::Shutdown(req)) => {
                adapter.shutdown();
                let resp = ShutdownResponse {
                    ok: true,
                    req_id: req.req_id,
                };
                write_json_line(&mut out, &resp)?;
                break;
            }
            Err(err) => {
                let req_id = serde_json::from_str::<serde_json::Value>(trimmed)
                    .ok()
                    .and_then(|v| v.get("req_id").and_then(serde_json::Value::as_u64));
                let resp = ErrorResponse {
                    req_id,
                    ok: false,
                    error: format!("invalid request JSON: {err}"),
                };
                write_json_line(&mut out, &resp)?;
            }
        }
    }

    adapter.shutdown();
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("[adapter-craftzero] FATAL: {err:#}");
            ExitCode::FAILURE
        }
    }
}
