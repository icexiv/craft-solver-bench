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

#[derive(Parser, Debug)]
#[command(
    name = "adapter-craftzero",
    about = "Unified Craft Solver Benchmark NDJSON v1 adapter for CraftZero (step mode)"
)]
struct Cli {
    /// MCTS simulations per step (default: 192; supports 512, etc.).
    #[arg(long)]
    sims: Option<usize>,

    /// Default thread count for Raphael PersistentSolver precomputation (default: 4; overridden by hello.threads unless --force-threads is set).
    #[arg(long)]
    threads: Option<usize>,

    /// Force CLI --threads to override hello.threads from the benchmark runner.
    #[arg(long, default_value_t = false)]
    force_threads: bool,

    /// In-memory ScenarioOracle LRU cache budget in MiB (default: 2560; 0 = single-slot).
    #[arg(long, default_value_t = 2560)]
    oracle_cache_mib: u64,

    /// Path to CraftZero safetensors weights file.
    #[arg(long)]
    weights: Option<PathBuf>,

    /// Optional directory for persistent Raphael solver disk cache (.czcache).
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

    let mut candidates = Vec::new();
    if let Ok(root) = std::env::var("BENCH_ROOT") {
        candidates.push(PathBuf::from(root).join("solvers/craftzero/weights/exit44_soup.safetensors"));
    }
    if let Ok(exe) = std::env::current_exe()
        && let Some(target_dir) = exe.parent().and_then(|p| p.parent())
        && let Some(adapter_dir) = target_dir.parent()
    {
        candidates.push(
            adapter_dir.join("../../solvers/craftzero/weights/exit44_soup.safetensors"),
        );
    }
    candidates.push(PathBuf::from(
        "../../solvers/craftzero/weights/exit44_soup.safetensors",
    ));
    candidates.push(PathBuf::from(
        "solvers/craftzero/weights/exit44_soup.safetensors",
    ));

    for cand in &candidates {
        if cand.is_file() {
            return Ok(cand.clone());
        }
    }

    bail!(
        "could not locate exit44_soup.safetensors; pass --weights <path> (checked: {:?})",
        candidates
    );
}

fn write_json_line<W: Write, T: Serialize>(out: &mut W, value: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *out, value).map_err(io::Error::other)?;
    out.write_all(b"\n")?;
    out.flush()
}

fn run() -> Result<()> {
    let cli = Cli::parse();
    if let Some(s) = cli.sims
        && s == 0
    {
        bail!("--sims must be >= 1");
    }

    let weights_path = resolve_weights_path(cli.weights)?;
    let mut adapter = CraftZeroAdapter::new(
        &weights_path,
        cli.sims,
        cli.threads,
        cli.force_threads,
        cli.oracle_cache_mib,
        cli.cache_dir.as_deref(),
    )
    .with_context(|| format!("failed to initialize CraftZero with {}", weights_path.display()))?;

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let line = line_res.context("failed to read from stdin")?;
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
